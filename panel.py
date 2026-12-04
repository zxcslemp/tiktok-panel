import argparse
import asyncio
import hashlib
import json
import logging
import math
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Timer
from typing import Annotated, Literal
from urllib.parse import urlparse

import uvicorn
from fastapi import FastAPI, Path as PathParam, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from playwright.async_api import Error as BrowserError
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.requests import ClientDisconnect

from proxies import parse_proxy
from sessions import COOKIE_LIMIT, Sessions, parse_cookie_file, tiktok_host
from publisher import MAX_PARALLEL_PUBLICATIONS, AutoPublisher
from store import PanelError, Store


ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local" / "share")) / "TikTokPanel"
VIDEO_LIMIT = 500 * 1024 * 1024
PORT = 8787
RowId = Annotated[int, PathParam(ge=1, le=2**63 - 1)]
QUEUE_STATES = {
    "queued": "В очереди", "publishing": "Публикуется…",
    "published": "Опубликовано", "skipped": "Пропущено", "review": "Нужно проверить",
}
SESSION_STATES = {
    "disconnected": "Не подключён",
    "unchecked": "Ожидает проверки",
    "connected": "Вход подтверждён",
    "login": "Требуется вход",
    "mismatch": "Другой аккаунт",
}


class ArchiveInput(BaseModel):
    archived: bool


class OpenInput(BaseModel):
    upload: bool = False
    # Вход и открытие TikTok по умолчанию идут через управляемый Playwright-браузер;
    # engine="native" остаётся доступен для реального Chrome/Edge.
    engine: Literal["native", "playwright"] = "playwright"


class ProxyInput(BaseModel):
    server: str = Field(max_length=1800)
    protocol: Literal["", "http", "https", "socks5"] = ""
    username: str = Field(default="", max_length=256)
    password: str = Field(default="", max_length=512)
    remove_auth: bool = False


class ItemInput(BaseModel):
    caption: str = Field(max_length=2200)
    status: str
    post_url: str = Field(default="", max_length=1000)
    confirmed_retry: bool = False


class AutopilotInput(BaseModel):
    enabled: bool


class PublishInput(BaseModel):
    caption: str | None = Field(default=None, max_length=2200)


class AutopilotParallelism(BaseModel):
    parallelism: int = Field(strict=True, ge=1, le=MAX_PARALLEL_PUBLICATIONS)


class AdoptInput(BaseModel):
    profile: str | None = Field(default=None, max_length=64)


def probe_video(ffprobe, path, *options):
    result = subprocess.run(
        [ffprobe, "-v", "error", "-protocol_whitelist", "file", "-f", "mov", *options, "-of", "json", str(path)],
        capture_output=True,
        check=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.stderr:
        raise ValueError("ffprobe reported a media error")
    return json.loads(result.stdout)


def video_details(path):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        import static_ffmpeg

        try:
            static_ffmpeg.add_paths()
        except Exception:
            raise PanelError("Не удалось подготовить ffprobe. Проверьте соединение и повторите.", 503) from None
        ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise PanelError("ffprobe недоступен. Перезапустите панель.", 503)
    try:
        meta = probe_video(
            ffprobe, path, "-show_entries",
            "format=duration:stream=codec_name,codec_type,width,height:stream_disposition=attached_pic",
        )
        video = next(
            stream for stream in meta["streams"]
            if stream["codec_type"] == "video" and not stream.get("disposition", {}).get("attached_pic")
        )
        sound = [stream for stream in meta["streams"] if stream["codec_type"] == "audio"]
        duration = float(meta["format"]["duration"])
        width, height = video["width"], video["height"]
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, StopIteration):
        raise PanelError("Не удалось прочитать видео. Проверьте, что это исправный MP4.") from None
    if video.get("codec_name") != "h264" or any(stream.get("codec_name") != "aac" for stream in sound):
        raise PanelError("Выберите MP4 с видео H.264. Для звука используйте AAC.")
    if not math.isfinite(duration) or duration <= 0 or width <= 0 or height <= 0:
        raise PanelError("Файл не содержит воспроизводимого видео.")
    try:
        first_frames = probe_video(
            ffprobe, path, "-read_intervals", "%+#32", "-select_streams", "V:0", "-show_entries", "frame=media_type"
        )
    except (subprocess.SubprocessError, OSError, ValueError):
        raise PanelError("Начало видео повреждено. Выберите исправный MP4.") from None
    if not first_frames.get("frames"):
        raise PanelError("Файл не содержит читаемых кадров.")
    return duration, width, height


def import_upload(store, upload, accounts, caption):
    descriptor, filename = tempfile.mkstemp(suffix=".part", dir=store.media)
    temporary = Path(filename)
    try:
        digest = hashlib.sha256()
        with os.fdopen(descriptor, "wb") as stream:
            while chunk := upload.file.read(1024 * 1024):
                digest.update(chunk)
                stream.write(chunk)
        name = Path(upload.filename.replace("\\", "/")).name[:255]
        duration, width, height = video_details(temporary)
        details = (digest.hexdigest(), name, upload.size, duration, width, height)
        return store.import_video(temporary, details, accounts, caption)
    finally:
        temporary.unlink(missing_ok=True)


def create_app(root=DATA, port=PORT):
    store = Store(root)
    sessions = Sessions(store)
    parallelism_options = range(1, MAX_PARALLEL_PUBLICATIONS + 1)
    parallelism = {str(value): value for value in parallelism_options}.get(
        store.panel_setting("autopilot_parallelism", "1"), 1
    )
    publisher = AutoPublisher(store, sessions, parallelism=parallelism)
    csrf_token = secrets.token_urlsafe(32)
    hosts = {f"{host}:{port}" for host in ("127.0.0.1", "localhost")}

    log_file = Path(root) / "autopilot.log"
    try:
        handler = logging.FileHandler(log_file, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        logging.getLogger("publisher").addHandler(handler)
        logging.getLogger("publisher").setLevel(logging.INFO)
    except OSError:
        pass

    @asynccontextmanager
    async def lifespan(app):
        with store.exclusive_panel():
            store.recover_interrupted_publications()
            worker = asyncio.create_task(publisher.run())
            try:
                yield
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
                await sessions.shutdown()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
    templates = Jinja2Templates(directory=ROOT / "templates")

    @app.middleware("http")
    async def secure_local_requests(request, call_next):
        host = request.headers.get("host")
        if host not in hosts:
            return JSONResponse({"message": "Откройте панель по локальному адресу."}, status_code=403)
        if request.method not in {"GET", "HEAD"}:
            origin = request.headers.get("origin")
            token = request.headers.get("x-panel-token", "")
            if (origin and origin != f"http://{host}") or not secrets.compare_digest(
                token.encode(), csrf_token.encode()
            ):
                return JSONResponse({"message": "Обновите страницу панели и повторите."}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; "
            "object-src 'none'; img-src 'self' data:; media-src 'self' blob:"
        )
        return response

    @app.exception_handler(PanelError)
    async def error_response(request, error):
        return JSONResponse({"message": str(error)}, status_code=error.status)

    @app.exception_handler(RequestValidationError)
    async def invalid_fields(request, error):
        return JSONResponse({"message": "Проверьте введённые данные и повторите."}, status_code=422)

    @app.exception_handler(BrowserError)
    async def browser_interrupted(request, error):
        return JSONResponse(
            {"message": "Действие в Chromium прервалось. Откройте профиль и повторите."}, status_code=409
        )

    @app.exception_handler(ClientDisconnect)
    async def upload_cancelled(request, error):
        return JSONResponse({"message": "Загрузка прервана. Можно повторить."}, status_code=400)

    @app.get("/")
    def index(request: Request, tab: str = "queue", status: str = "", account: int = 0):
        revision = publisher.publication_revision
        tab = "accounts" if tab == "accounts" else "queue"
        accounts = store.accounts()
        full_queue = store.queue()
        if status not in QUEUE_STATES:
            status = ""
        if account not in {row["id"] for row in accounts}:
            account = 0
        items = [
            item for item in full_queue
            if (not status or item["status"] == status) and (not account or item["account_id"] == account)
        ]
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "tab": tab, "accounts": accounts, "items": items, "status": status, "account": account,
                "active": [row for row in accounts if not row["archived"]],
                "queue_states": QUEUE_STATES, "session_states": SESSION_STATES,
                "autopilot": publisher.enabled, "autopilot_note": publisher.busy or publisher.last_message,
                "publication_revision": revision,
                "parallelism": publisher.parallelism, "parallelism_options": parallelism_options,
                "counts": {key: sum(item["status"] == key for item in full_queue) for key in QUEUE_STATES},
                "total": len(full_queue), "token": csrf_token,
            },
        )

    @app.post("/api/accounts", status_code=201)
    def add_account():
        session_id = store.add_account()
        return {"message": f"Сессия {session_id} создана. Откройте TikTok или импортируйте cookies."}

    @app.post("/api/accounts/{account_id}/archive")
    async def archive(account_id: RowId, payload: ArchiveInput):
        async with sessions.lock(account_id):
            store.archive(account_id, payload.archived)
        return {"message": "Аккаунт архивирован." if payload.archived else "Аккаунт восстановлен."}

    @app.post("/api/accounts/{account_id}/open")
    async def open_profile(account_id: RowId, payload: OpenInput):
        return {"message": await sessions.open(account_id, upload=payload.upload, engine=payload.engine)}

    @app.post("/api/accounts/{account_id}/check")
    async def check_profile(account_id: RowId, accept_username: str | None = None):
        if accept_username is not None and not re.fullmatch(r"[a-zA-Z0-9._]{1,24}", accept_username):
            raise PanelError("Укажите имя аккаунта TikTok.", 422)
        if accept_username is None:
            return {"message": await sessions.check(account_id)}
        return {"message": await sessions.check(account_id, accept_username=accept_username)}

    @app.post("/api/autopilot")
    async def toggle_autopilot(payload: AutopilotInput):
        store.set_autopilot_enabled(payload.enabled)
        publisher.enabled = payload.enabled
        if payload.enabled:
            publisher.report("Автопилот включён вручную.")
            return {"message": "Автопилот включён. Очередь будет публиковаться в фоне."}
        publisher.report("Автопилот выключен вручную.")
        return {"message": "Автопилот выключен. Текущая публикация завершится, новые не начнутся."}

    @app.get("/api/autopilot/status")
    def autopilot_status():
        return {
            "enabled": publisher.enabled,
            "parallelism": publisher.parallelism,
            "publication_revision": publisher.publication_revision,
            "busy": publisher.busy,
            "message": publisher.last_message,
            "history": list(publisher.history),
        }

    @app.post("/api/autopilot/parallelism")
    async def set_autopilot_parallelism(payload: AutopilotParallelism):
        store.set_panel_setting("autopilot_parallelism", str(payload.parallelism))
        publisher.parallelism = payload.parallelism
        message = f"Параллельных публикаций автопилота: {payload.parallelism}."
        publisher.report(message)
        return {"message": message, "parallelism": publisher.parallelism}

    @app.post("/api/accounts/{account_id}/disconnect")
    async def disconnect_profile(account_id: RowId):
        return {"message": await sessions.disconnect(account_id)}

    @app.post("/api/accounts/{account_id}/proxy")
    async def save_proxy(account_id: RowId, payload: ProxyInput):
        config = parse_proxy(payload.server, payload.username, payload.password, payload.protocol)
        if payload.remove_auth and config[1]:
            raise PanelError("Чтобы убрать авторизацию прокси, оставьте логин и пароль пустыми.")
        changed = await sessions.configure_proxy(account_id, *config, keep_credentials=not payload.remove_auth)
        if not changed:
            return {"message": "Настройки прокси уже сохранены."}
        return {"message": "Прокси сохранён. Откройте TikTok, чтобы применить подключение."}

    @app.post("/api/accounts/{account_id}/proxy/clear")
    async def clear_proxy(account_id: RowId):
        await sessions.configure_proxy(account_id, None)
        return {"message": "Восстановлено подключение по умолчанию."}

    @app.post("/api/accounts/{account_id}/cookies")
    async def import_cookies(account_id: RowId, request: Request):
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > COOKIE_LIMIT:
                raise PanelError("Выберите JSON-файл размером до 256 КБ.", 413)
            data.extend(chunk)
        cookies = parse_cookie_file(data)
        return {"message": await sessions.import_cookies(account_id, cookies)}

    @app.post("/api/queue", status_code=201)
    async def add_video(request: Request):
        length = request.headers.get("content-length", "")
        if not length.isascii() or not length.isdigit() or len(length) > 10:
            raise PanelError("Не удалось определить размер загрузки.", 411)
        if int(length) > VIDEO_LIMIT + 64 * 1024:
            raise PanelError("Размер видео должен быть не больше 500 МБ.", 413)
        async with request.form(max_files=1, max_fields=300, max_part_size=16 * 1024) as form:
            upload = form.get("file")
            if not isinstance(upload, UploadFile) or Path(upload.filename or "").suffix.lower() != ".mp4":
                raise PanelError("Выберите видео в формате MP4.")
            if not upload.size or upload.size > VIDEO_LIMIT:
                raise PanelError("Выберите непустое видео размером до 500 МБ.")
            selected = form.getlist("account")
            if not selected or any(
                not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) >= 2**63
                for value in selected
            ):
                raise PanelError("Выберите хотя бы один аккаунт.")
            account_ids = list(dict.fromkeys(int(value) for value in selected))
            caption = form.get("caption", "")
            if not isinstance(caption, str) or len(caption) > 2200:
                raise PanelError("Подпись может содержать до 2200 символов.")
            try:
                created = await run_in_threadpool(import_upload, store, upload, account_ids, caption)
            except OSError:
                raise PanelError("Не удалось сохранить файл. Проверьте свободное место и доступ к папке панели.", 503) from None
        return {"message": f"Добавлено записей: {created}." if created else "Этот ролик уже есть у выбранных аккаунтов."}

    @app.post("/api/queue/{item_id}/publish")
    async def publish_now(item_id: RowId, payload: PublishInput | None = None):
        return {"message": await publisher.publish_now(item_id, caption=payload.caption if payload else None)}

    @app.post("/api/queue/{item_id}")
    def update_item(item_id: RowId, payload: ItemInput):
        if payload.status not in QUEUE_STATES or payload.status == "publishing":
            raise PanelError("Выберите статус публикации.")
        link = payload.post_url.strip() if payload.status == "published" else ""
        if link:
            try:
                url = urlparse(link)
                valid_link = url.scheme == "https" and tiktok_host(url.hostname) and not url.username
            except ValueError:
                valid_link = False
            if not valid_link:
                raise PanelError("Введите HTTPS-ссылку на пост в TikTok.")
        note = store.edit_item(item_id, payload.caption, payload.status, link, payload.confirmed_retry)
        return {
            "message": "Запись обновлена.", "status": payload.status, "counts": store.queue_counts(),
            "post_url": link, "note": note,
        }

    @app.post("/api/accounts/{account_id}/adopt")
    async def adopt_profile(account_id: RowId, payload: AdoptInput):
        if payload.profile and not re.fullmatch(r"[a-f0-9]{32}", payload.profile):
            raise PanelError("Некорректный идентификатор профиля.", 422)
        return {"message": await sessions.adopt_profile(account_id, payload.profile)}

    @app.post("/api/queue/{item_id}/delete")
    async def delete_queue_item(item_id: RowId):
        video_id, orphaned = store.delete_queue_item(item_id)
        if orphaned:
            store.drop_video(video_id)
        return {"message": "Запись удалена из очереди."}

    @app.post("/api/accounts/{account_id}/delete")
    async def delete_account(account_id: RowId):
        async with sessions.lock(account_id):
            account = store.account(account_id)
            if account["profile_id"]:
                await sessions.purge_profile(account["profile_id"])
            store.delete_account(account_id)
            orphans = store.purge_orphan_videos()
        return {"message": f"Аккаунт и его очередь удалены{f'; стёрто видео: {orphans}' if orphans else ''}."}

    @app.get("/media/{video_id}")
    def get_media(video_id: str, download: bool = False):
        if not re.fullmatch(r"[a-f0-9]{64}", video_id):
            raise PanelError("Видео не найдено.", 404)
        row, file = store.video(video_id)
        return FileResponse(file, media_type="video/mp4", filename=row["name"] if download else None)

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Local TikTok publishing queue")
    parser.add_argument("--open", action="store_true")
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args()
    with socket.socket() as listener:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            listener.bind(("127.0.0.1", args.port))
        except OSError as error:
            parser.exit(1, f"Не удалось занять порт {args.port}: {error}\n")
        app = create_app(os.environ.get("TIKTOK_PANEL_DATA", DATA), args.port)
        if args.open:
            Timer(1.0, webbrowser.open, args=(f"http://127.0.0.1:{args.port}/",)).start()
        config = uvicorn.Config(app, host="127.0.0.1", port=args.port, access_log=False, proxy_headers=False)
        uvicorn.Server(config).run(sockets=[listener])
