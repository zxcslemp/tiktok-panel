import asyncio
import datetime
import logging
import random
import re
import sqlite3
import time
from collections import deque
from math import ceil
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import Error as BrowserError, TimeoutError as WaitTimeout

from sessions import TIKTOK, STUDIO_IDENTITY_FIELDS, studio_identity, TikTokNavigationError, tiktok_host
from store import PanelError


logger = logging.getLogger(__name__)

STUDIO_UPLOAD = f"{TIKTOK}/tiktokstudio/upload"
UPLOAD_FALLBACK = f"{TIKTOK}/upload"
STUDIO_IDENTITY_WAIT = 10
SELECT_BUTTON = '[data-e2e="upload-select-button"]'
SELECT_TEXT = re.compile(r"^(Выбрать файл|Select file|Загрузить видео|Upload video)$", re.I)
FILE_INPUT_PRIORITY = (
    'input[type="file"][accept*="video" i], input[type="file"][accept*="mp4" i]',
    'input[type="file"]:not([accept]), input[type="file"][accept=""], input[type="file"][accept="*/*"]',
)
POSTED_VIDEO_PATH = re.compile(r"/@([a-z0-9._]{1,24})/video/([0-9]+)", re.I)
POST_BUTTON = re.compile(r"^(Post|Publish|Опубликовать|Публиковать)$", re.I)
POST_SELECTORS = '[data-e2e="post-button"], [data-e2e="btn-post"]'
CONTENT_CHECK_PROMPT = re.compile(
    r"^(Turn on automatic content checks|Включить автоматическ(?:ую проверку|ие проверки) контента)\??$", re.I
)
CONTENT_CHECK_CANCEL = re.compile(r"^(Cancel|Отмена|Отменить)$", re.I)
CONTENT_CHECK_TURN_ON = re.compile(r"^(Turn on|Включить)$", re.I)
UPLOAD_HINT = re.compile(r"^(Got it|Понятно|Понял)$", re.I)
STUDIO_DIALOGS = 'dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"]'
STUDIO_MODAL = 'dialog:modal, [role="alertdialog"], [aria-modal="true"]'
STUDIO_DISMISS = re.compile(
    r"^(Skip(?: for now)?|Not now|(?:Maybe )?later|Dismiss|Close|Got it|"
    r"Пропустить(?: пока)?|Не сейчас|Позже|Закрыть|Понятно|Понял|×)$", re.I
)
STUDIO_ACCESS_PROMPT = re.compile(
    r"\b(?:CAPTCHA|security (?:check|verification)|verify (?:your identity|your age|to continue|"
    r"(?:that )?you(?: are|'re) human)|(?:log|sign) in to continue|verification code|"
    r"(?:two-step|2-step|age) verification)\b|"
    r"проверка безопасности|код подтверждения|подтвердите (?:возраст|личность|что вы человек)|"
    r"войдите,? чтобы продолжить",
    re.I,
)
STUDIO_ACCESS_FIELDS = 'iframe[title*="captcha" i], input[type="password"], input[autocomplete="one-time-code"]'
PROCESSING_HINTS = re.compile(r"(загружа|обрабатыва|processing|uploading)", re.I)
SUBMIT_API = re.compile(r"/tiktok/web/project/post/v1/?$", re.I)
UPLOAD_CHECKS = (
    (
        "Проверка авторских прав на музыку",
        re.compile(
            r"^(Проверка авторских прав на музыку|Music copyright check|"
            r"Copyright check for music|(?:Run a )?copyright check)$", re.I
        ),
    ),
    (
        "Быстрая проверка контента",
        re.compile(r"^(Быстрая проверка контента|(?:Run a )?quick content check|Content check lite)$", re.I),
    ),
)
CHECK_CONTROLS = (
    '[role="switch"], [role="checkbox"], input[type="checkbox"], '
    'button[aria-checked], button[aria-pressed], button[data-state="checked"], button[data-state="unchecked"]'
)
STOP_CHECK_TITLES = {
    "Проверка авторских прав на музыку": re.compile(
        r"^(Stop (?:music )?copyright check(?:ing)?|Остановить проверку авторских прав(?: на музыку)?)\??$", re.I,
    ),
    "Быстрая проверка контента": re.compile(
        r"^(Stop (?:the )?(?:quick )?content check(?:ing)?(?: lite)?|Остановить (?:быструю )?проверку контента)\??$", re.I,
    ),
}
STOP_CHECK_BUTTON = re.compile(r"^(Stop|Остановить)$", re.I)
OTHER_CONTROL_NAME = re.compile(r"^(?!(?:on|off|toggle|toggle switch|вкл\.?|выкл\.?|переключатель)$)\S.*$", re.I)

FILE_INPUT_WAIT = 20_000
EDITOR_WAIT = 420_000
POST_BUTTON_WAIT = 30_000
ENABLE_WAIT = 360
CONFIRM_WAIT = 180
DAILY_LIMIT = 6
ATTEMPT_LIMIT = 3
MAX_PARALLEL_PUBLICATIONS = 3
REVIEW_NOTE = "Проверьте, появился ли ролик в TikTok Studio. Затем отметьте его опубликованным или верните в очередь."


class PublicationUnconfirmed(PanelError):
    def __init__(self):
        super().__init__(f"Результат публикации не подтверждён. {REVIEW_NOTE}", 409)


class PublicationRejected(PanelError):
    pass


class StudioAccessRequired(PanelError):
    def __init__(self):
        super().__init__("TikTok Studio требует входа или проверки безопасности. Откройте «Окно Playwright» для этой сессии.", 409)


def submission_result(payload, username):
    """Interprets the response to this submission and extracts only its own post URL."""
    if not isinstance(payload, dict):
        return "unknown", ""
    data = payload.get("data")
    records = (payload, data) if isinstance(data, dict) else (payload,)
    codes = [
        value
        for record in records
        for key in ("status_code", "statusCode")
        if type(value := record.get(key)) in (int, str) and re.fullmatch(r"-?[0-9]{1,12}", str(value))
    ]
    if any(int(code) != 0 for code in codes) or any(row.get("success") is False for row in records):
        return "rejected", ""
    if not codes:
        return "unknown", ""
    if not username or not re.fullmatch(r"[a-z0-9._]{1,24}", username, re.I):
        return "published", ""
    for record in reversed(records):
        for key in ("share_url", "shareUrl", "post_url", "postUrl"):
            raw_url = record.get(key)
            if not isinstance(raw_url, str):
                continue
            try:
                url = urlparse(raw_url)
                post = POSTED_VIDEO_PATH.fullmatch(url.path)
                if url.scheme == "https" and tiktok_host(url.hostname) and post:
                    if post[1].lower() != username.lower():
                        return "mismatch", ""
                    return "published", f"{TIKTOK}{url.path}"
            except ValueError:
                continue
    for record in reversed(records):
        for key in ("item_id", "itemId", "aweme_id", "awemeId", "post_id", "postId"):
            post_id = record.get(key)
            if type(post_id) in (str, int) and re.fullmatch(r"[0-9]{1,25}", str(post_id)):
                return "published", f"{TIKTOK}/@{username}/video/{post_id}"
    return "published", ""


class AutoPublisher:
    """Фоновая публикация очереди через Playwright без видимых окон браузера."""

    def __init__(self, store, sessions, *, parallelism=1):
        self.store = store
        self.sessions = sessions
        self.enabled = store.autopilot_enabled()
        self.parallelism = parallelism
        self.active_accounts = set()
        self.active = {}
        self.publication_revision = 0
        self.last_message = ""
        self.history = deque(maxlen=40)
        self.failures = {}
        self.navigation_retry_at = {}
        self.profile_waits = {}
        self.last_dispatch = {}
        self.next_dispatch_at = {}
        self.dispatch_sequence = 0
        self.posts_since_break = 0
        self.idle_reason = ""

    @property
    def busy(self):
        return " · ".join(self.active.values())

    async def run(self):
        running = set()
        try:
            while True:
                running = {task for task in running if not task.done()}
                slots = self.parallelism - len(running)
                if self.enabled and slots > 0:
                    try:
                        picked, idle = self.pick_batch(slots)
                        if picked:
                            running.update(asyncio.create_task(self.run_dispatched(pair)) for pair in picked)
                        elif idle and not running:
                            self.note_idle(idle)
                    except PanelError as error:
                        logger.warning("Автопилот: %s", error)
                        self.report(str(error))
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("Автопилот наткнулся на непредвиденную ошибку.")
                        self.report("Непредвиденная ошибка автопилота. Подробности в журнале панели.")
                elif not self.enabled:
                    self.note_idle("")
                if running:
                    await asyncio.wait(running, timeout=1, return_when=asyncio.FIRST_COMPLETED)
                else:
                    await asyncio.sleep(1)
        except asyncio.CancelledError:
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)

    async def run_dispatched(self, pair):
        try:
            await self.process(pair, scheduled=True)
        except Exception:
            logger.exception("Ошибка задачи автопилота.")
            self.report("Ошибка отдельной задачи автопилота.")

    async def process_batch(self, picked):
        results = await asyncio.gather(
            *(self.process(pair) for pair in picked), return_exceptions=True
        )
        for result in results:
            if isinstance(result, Exception):
                logger.error("Ошибка задачи автопилота.", exc_info=result)
                self.report(str(result) if isinstance(result, PanelError) else "Ошибка отдельной задачи автопилота.")
        return sum(result is True for result in results)

    def report(self, message):
        self.last_message = message
        stamp = datetime.datetime.now().strftime("%H:%M:%S")
        entry = {"time": stamp, "message": message}
        if not self.history or self.history[0]["message"] != message:
            self.history.appendleft(entry)
        logger.info("Автопилот: %s", message)

    def note_idle(self, reason):
        """Причина бездействия: пишется один раз при смене, не забивает журнал."""
        if self.idle_reason == reason:
            return
        self.idle_reason = reason
        if reason:
            self.report(reason)

    def pause(self, completed):
        if not completed:
            return 10
        pause = random.uniform(45, 130)
        previous_break = self.posts_since_break // 5
        self.posts_since_break += completed
        if self.posts_since_break // 5 > previous_break:
            pause += random.uniform(90, 240)
        return pause

    @staticmethod
    def account_key(account):
        name = (account["username"] or "").strip().lower()
        return f"tiktok:{name}" if name else f"session:{account['id']}"

    def posted_today(self, account):
        return self.store.publications_on(datetime.date.today().isoformat()).get(self.account_key(account), 0)

    def profile_wait_reason(self, account):
        if not account["profile_id"]:
            return "Проверьте вход в браузерный профиль этой сессии."
        try:
            self.sessions.require_publication_profile_available(account["profile_id"])
        except (PanelError, OSError) as error:
            return str(error)
        return ""

    def note_profile_wait(self, account_id, reason):
        if self.profile_waits.get(account_id) != reason:
            self.profile_waits[account_id] = reason
            self.report(f"Сессия {account_id}: {reason}")

    def retry_delay(self, account):
        deadline = self.navigation_retry_at.get(self.account_key(account), 0)
        return max(0, ceil(deadline - time.monotonic()))

    def defer_navigation(self, item, account, error):
        delay = max(error.retry_after, 120 if error.http_status == 429 else 60)
        self.navigation_retry_at[self.account_key(account)] = time.monotonic() + delay
        message = f"Сессия {account['id']}: {error} Повтор не раньше чем через {delay} сек."
        self.store.set_queue_status(item["id"], item["original_status"], message)
        self.report(message)
        return message

    def pick(self):
        picked, idle = self.pick_batch(1)
        return (picked[0] if picked else None), idle

    def pick_batch(self, limit):
        accounts = {
            row["id"]: row
            for row in self.store.accounts()
            if not row["archived"] and row["session_status"] == "connected"
        }
        queued = self.store.queue(status="queued")
        if not queued:
            return [], "Очередь пуста: добавьте видео и выберите аккаунты."
        signed_in = [item for item in queued if item["account_id"] in accounts]
        if not signed_in:
            return [], "В очереди нет записей с подтверждённым входом в активную сессию."
        totals = self.store.publications_on(datetime.date.today().isoformat())
        candidates = [
            item for item in signed_in if totals.get(self.account_key(accounts[item["account_id"]]), 0) < DAILY_LIMIT
        ]
        if not candidates:
            return [], "Суточный лимит публикаций для подключённых сессий исчерпан."
        candidates.sort(key=lambda item: self.last_dispatch.get(self.account_key(accounts[item["account_id"]]), 0))
        picked = []
        reserved = set(self.active_accounts)
        unavailable = set()
        waiting = []
        for item in candidates:
            account = accounts[item["account_id"]]
            key = self.account_key(account)
            if key in reserved or account["id"] in unavailable:
                continue
            if (self.retry_delay(account) or self.next_dispatch_at.get(key, 0) > time.monotonic()
                    or self.sessions.lock(account["id"]).locked()):
                unavailable.add(account["id"])
                continue
            reason = self.profile_wait_reason(account)
            if reason:
                self.note_profile_wait(account["id"], reason)
                waiting.append(f"Сессия {account['id']}: {reason}")
                unavailable.add(account["id"])
                continue
            self.profile_waits.pop(account["id"], None)
            picked.append((item, account))
            reserved.add(key)
            self.dispatch_sequence += 1
            self.last_dispatch[key] = self.dispatch_sequence
            if len(picked) == limit:
                break
        if not picked:
            if waiting:
                return [], waiting[0]
            return [], "Сессии заняты или ждут повторного открытия TikTok. Отправка продолжится позже."
        return picked, ""

    async def process(self, picked, *, scheduled=False):
        item, account = picked
        lock = self.sessions.lock(item["account_id"])
        if lock.locked():
            self.note_idle("Сессия занята, отправка начнётся после её освобождения.")
            return False
        async with lock:
            if scheduled and not self.enabled:
                return False
            account = self.store.account(item["account_id"])
            if account["archived"] or account["session_status"] != "connected":
                return False
            key = self.account_key(account)
            if key in self.active_accounts or self.posted_today(account) >= DAILY_LIMIT or self.retry_delay(account):
                return False
            reason = self.profile_wait_reason(account)
            if reason:
                self.note_profile_wait(account["id"], reason)
                return False
            try:
                item = self.store.claim_publication(item["id"])
            except PanelError as error:
                if error.status in (404, 409):
                    self.publication_revision += 1
                    return False
                raise
            self.active_accounts.add(key)
            try:
                published = await self.process_claimed(item, account)
            finally:
                self.active_accounts.remove(key)
            if scheduled:
                self.next_dispatch_at[key] = time.monotonic() + self.pause(int(bool(published)))
            return True

    async def process_claimed(self, item, account):
        label = f"@{account['username']}" if account["username"] else f"сессия {account['id']}"
        failure_key = (item["id"], item["video_id"], item["account_id"])
        self.active[item["id"]] = f"Публикуем «{item['name']}» в {label}…"
        try:
            _, video_path = await asyncio.to_thread(self.store.video, item["video_id"])
            self.idle_reason = ""
            self.report(f"Начинаю публикацию «{item['name']}» в {label}.")
            result = await self.publish(item, account, video_path)
            status, url = result
            if status == "published":
                try:
                    await self.save_published(item, account, url)
                except PanelError:
                    raise PublicationUnconfirmed() from None
                self.report(f"Опубликовано в {label}{f': {url}' if url else ''}.")
                return True
            elif status == "busy":
                reason = url or "открыто окно браузера этой сессии — автопилот подождёт."
                self.store.set_queue_status(item["id"], "queued", reason)
                self.note_profile_wait(account["id"], reason)
            else:
                self.report(self.record_login_check(item, account, label, status, url))
        except PublicationUnconfirmed as error:
            await self.save_review(item["id"], str(error))
        except PanelError as error:
            if isinstance(error, TikTokNavigationError) and error.temporary:
                self.defer_navigation(item, account, error)
                return
            attempts = self.failures.get(failure_key, 0) + 1
            if attempts >= ATTEMPT_LIMIT:
                self.failures.pop(failure_key, None)
                self.store.update_item(item["id"], item["caption"], "skipped", "", str(error))
                self.report(f"Запись «{item['name']}» ({label}) пропущена: {error}")
            else:
                self.failures[failure_key] = attempts
                self.store.set_queue_status(item["id"], "queued", str(error))
                self.report(f"Повтор {attempts} для «{item['name']}» ({label}): {error}")
        except (BrowserError, OSError) as error:
            message = f"Браузер прервал публикацию: {type(error).__name__}"
            attempts = self.failures.get(failure_key, 0) + 1
            if attempts >= ATTEMPT_LIMIT:
                self.failures.pop(failure_key, None)
                self.store.update_item(item["id"], item["caption"], "skipped", "", message)
                self.report(f"Запись «{item['name']}» ({label}) пропущена: {message}.")
            else:
                self.failures[failure_key] = attempts
                self.store.set_queue_status(item["id"], "queued", message)
                self.report(f"{message}. Запись осталась в очереди.")
        except asyncio.CancelledError:
            await self.save_review(item["id"], f"Публикация прервалась. {REVIEW_NOTE}")
            raise
        except Exception:
            logger.exception("Неожиданная ошибка при обработке публикации %s.", item["id"])
            await self.save_review(item["id"], f"Публикация прервалась. {REVIEW_NOTE}")
        finally:
            self.active.pop(item["id"], None)
            self.publication_revision += 1

    async def save_review(self, item_id, message):
        for attempt in range(3):
            try:
                if not await asyncio.to_thread(self.store.mark_publication_review, item_id, message):
                    return
                break
            except sqlite3.OperationalError as error:
                if attempt == 2 or "locked" not in str(error).lower():
                    raise
                await asyncio.sleep(0.25)
        self.failures = {key: count for key, count in self.failures.items() if key[0] != item_id}
        self.report(message)

    async def save_published(self, item, account, url):
        for attempt in range(3):
            try:
                await asyncio.to_thread(
                    self.store.record_publication, item["id"], item["caption"], url or "",
                    self.account_key(account), datetime.date.today().isoformat()
                )
                self.failures.pop((item["id"], item["video_id"], item["account_id"]), None)
                return
            except sqlite3.OperationalError as error:
                if attempt == 2 or "locked" not in str(error).lower():
                    raise
                await asyncio.sleep(0.25)

    def record_login_check(self, item, account, label, status, actual):
        if status == "mismatch":
            message = f"Вместо {label} в TikTok открыт @{actual}. Проверьте вход в нужный аккаунт."
        elif status == "login":
            message = f"TikTok просит войти в {label}. Войдите и нажмите «Проверить вход»."
        else:
            message = actual or f"TikTok Studio не показала, что открыт {label}. Проверьте вход перед повторной отправкой."
        self.store.set_session(item["account_id"], account["profile_id"], status)
        self.store.set_queue_status(item["id"], item["original_status"], message)
        return message

    async def open_checked_studio(self, page, expected):
        responses = asyncio.Queue()

        def observe(response):
            target = urlparse(response.url)
            path = target.path.rstrip("/")
            if (
                target.scheme == "https" and target.hostname == urlparse(TIKTOK).hostname
                and response.ok and path in STUDIO_IDENTITY_FIELDS
            ):
                responses.put_nowait((path, response))

        page.on("response", observe)
        try:
            await self.sessions.navigate(page, STUDIO_UPLOAD, fallback=UPLOAD_FALLBACK)
            current = urlparse(page.url)
            if not tiktok_host(current.hostname):
                return "unchecked", None
            if current.path == "/login" or current.path.startswith("/login/"):
                return "login", None
            deadline = time.monotonic() + STUDIO_IDENTITY_WAIT
            while (remaining := deadline - time.monotonic()) > 0:
                await self.dismiss_upload_overlays(page)
                try:
                    path, response = await asyncio.wait_for(responses.get(), min(remaining, 0.5))
                except TimeoutError:
                    continue
                try:
                    payload = await asyncio.wait_for(response.json(), max(0, deadline - time.monotonic()))
                except TimeoutError:
                    break
                except (BrowserError, ValueError):
                    continue
                actual = studio_identity(payload, path)
                if actual:
                    return ("connected" if actual == expected.lower() else "mismatch"), actual
            return "unchecked", None
        finally:
            if not page.is_closed():
                page.remove_listener("response", observe)

    async def publish(self, item, account, video_path):
        profile = account["profile_id"]
        proxy = self.sessions.proxy_for(item["account_id"])
        caption = item["caption"].strip()
        try:
            self.sessions.require_publication_profile_available(profile)
            context = await self.sessions.context(profile, proxy, headless=True)
        except PanelError as error:
            logger.warning("Сессия %s, запуск Chromium: %s", item["account_id"], error)
            if error.status == 409:
                return "busy", str(error)
            raise
        page = None
        chooser_listener = None
        submit_listener = None
        submit_started = False
        debug_dir = Path(self.store.root) / "publish-debug"
        stage = "открытие TikTok Studio и проверка аккаунта"
        try:
            if not account["username"]:
                return ("unchecked", None)
            page = await context.new_page()
            await page.set_viewport_size({"width": 1440, "height": 900})
            logger.info("Публикация %s: открываю страницу загрузки", item["name"])
            status, actual = await self.open_checked_studio(page, account["username"])
            if status == "unchecked":
                raise TikTokNavigationError(408, detail="TikTok Studio не ответила на проверку аккаунта.")
            if status != "connected":
                return status, actual

            def on_file_chooser(chooser):
                # Вместо системного окна выбора файла подставляем видео из панели.
                asyncio.ensure_future(chooser.set_files(str(video_path)))

            page.on("filechooser", on_file_chooser)
            chooser_listener = on_file_chooser

            field = None
            stage = "поиск поля загрузки"
            inputs = page.locator(", ".join(FILE_INPUT_PRIORITY)).first
            if await self.wait_for_studio_control(page, inputs, state="attached", timeout=FILE_INPUT_WAIT):
                field = await self.pick_file_input(page)
            if field is None:
                logger.info("Публикация %s: постоянный input не найден, выбираю файл кнопкой", item["name"])
                trigger = await self.upload_trigger(page)
                await trigger.click(timeout=15_000)
                # Событие filechooser поймает наш listener и подставит файл.
                await asyncio.sleep(3.0)
            else:
                stage = "подстановка файла"
                await self.attach_video(page, field, video_path)
            logger.info("Публикация %s: файл передан TikTok", item["name"])
            stage = "ожидание редактора описания"
            if not await self.wait_editor(page):
                raise PanelError(
                    "TikTok не начал обработку видео: возможно, изменился интерфейс загрузки.", 502
                ) from None
            stage = "окна TikTok Studio"
            await self.dismiss_upload_overlays(page)
            stage = "фокус поля описания"
            editor = self.editor_locator(page)
            # Фокус вместо клика: клик требует «стабильности» и падает по таймауту из-за оверлеев.
            try:
                await editor.focus(timeout=20_000)
                await editor.fill("", timeout=5000)
            except (WaitTimeout, BrowserError):
                raise PanelError("Поле описания появилось, но не принимает фокус.", 502) from None
            logger.info("Публикация %s: поле описания в фокусе", item["name"])
            stage = "набор описания"
            if caption:
                await self.type_like_human(page, caption)
                await asyncio.sleep(random.uniform(0.6, 1.8))
            stage = "кнопка публикации"
            # Prefer the upload form's own button if both labels are present.
            button = page.locator(f":is({POST_SELECTORS}):visible").first
            if not await button.is_visible():
                button = button.or_(page.get_by_role("button", name=POST_BUTTON).filter(visible=True)).first
            if not await self.wait_for_studio_control(page, button, state="visible", timeout=POST_BUTTON_WAIT):
                raise PanelError("Кнопка публикации недоступна на странице TikTok.", 502)
            await asyncio.sleep(random.uniform(0.8, 2.4))
            await self.dismiss_upload_overlays(page)
            if not await button.is_enabled():
                stage = "переключатели предварительных проверок"
                await self.disable_upload_checks(page, publish_button=button)
            stage = "кнопка публикации"
            deadline = time.monotonic() + ENABLE_WAIT
            while not await button.is_enabled():
                await self.dismiss_upload_overlays(page)
                if time.monotonic() >= deadline:
                    raise PanelError("TikTok слишком долго обрабатывал видео и публикация не стала доступна.", 504) from None
                await asyncio.sleep(random.uniform(2.0, 4.0))
            responses = asyncio.Queue()

            def on_submit_response(response):
                url = urlparse(response.url)
                if (
                    response.request.method == "POST" and url.scheme == "https"
                    and tiktok_host(url.hostname) and SUBMIT_API.search(url.path)
                ):
                    responses.put_nowait(response)

            page.on("response", on_submit_response)
            submit_listener = on_submit_response
            stage = "нажатие публикации"
            await self.dismiss_upload_overlays(page)
            submit_started = True
            try:
                await button.click(timeout=15_000)
            except (WaitTimeout, BrowserError):
                raise PanelError("Не удалось нажать кнопку публикации.", 502) from None
            confirm_text = re.compile(r"^(Post|Publish|Post now|Publish now|Опубликовать|Опубликовать сейчас|Подтвердить)$", re.I)
            candidates = (
                page.locator(STUDIO_DIALOGS).filter(visible=True).last.get_by_role("button", name=confirm_text).first,
                page.locator("div[class*='modal']:visible, div[class*='Modal']:visible")
                    .last.get_by_role("button", name=confirm_text).first,
            )
            confirmed = False
            for _ in range(12):
                if not responses.empty():
                    break
                for candidate in candidates:
                    try:
                        available = await candidate.is_visible() and await candidate.is_enabled()
                    except BrowserError:
                        continue
                    if not available or await candidate.and_(button).count():
                        continue
                    if not responses.empty():
                        break
                    await candidate.click(timeout=10_000)
                    confirmed = True
                    break
                if confirmed:
                    logger.info("Публикация %s: подтверждён диалог публикации", item["name"])
                    break
                await asyncio.sleep(random.uniform(1.4, 2.6))
            if not confirmed:
                logger.info("Публикация %s: подтверждающий диалог не найден — жду ответ API как есть", item["name"])
            stage = "ожидание ответа TikTok"
            url = await self.wait_for_submission(responses, account["username"])
            logger.info("Публикация %s: TikTok подтвердил отправку", item["name"])
            return ("published", url)
        except StudioAccessRequired as error:
            logger.info("Сессия %s, этап «%s»: %s", item["account_id"], stage, error)
            await self.snapshot(page, debug_dir, item["id"])
            return "unchecked", str(error)
        except TikTokNavigationError as error:
            if not submit_started or error.http_status == 429:
                raise
            raise PublicationUnconfirmed() from None
        except PanelError as error:
            logger.warning("Сессия %s, этап «%s»: %s", item["account_id"], stage, error)
            if page:
                await self.snapshot(page, debug_dir, item["id"])
            if submit_started and not isinstance(error, (PublicationRejected, PublicationUnconfirmed)):
                raise PublicationUnconfirmed() from None
            raise
        except (BrowserError, OSError) as error:
            if page:
                await self.snapshot(page, debug_dir, item["id"])
            if submit_started:
                raise PublicationUnconfirmed() from None
            raise PanelError(f"Браузер прервал публикацию на этапе «{stage}»: {type(error).__name__}", 502) from None
        finally:
            if chooser_listener:
                try:
                    page.remove_listener("filechooser", chooser_listener)
                except (BrowserError, ValueError):
                    pass
            try:
                if submit_listener:
                    page.remove_listener("response", submit_listener)
            except NameError:
                pass
            except (BrowserError, ValueError):
                pass
            try:
                if page and not page.is_closed():
                    await page.close()
            except BrowserError:
                pass
            try:
                await self.sessions.close_profile(profile)
            except (BrowserError, OSError):
                logger.warning("Не удалось закрыть браузер после публикации.")

    @staticmethod
    async def pick_file_input(page):
        """Uses a video input, or a single input without a file type constraint."""
        for index, selector in enumerate(FILE_INPUT_PRIORITY):
            locator = page.locator(selector)
            count = await locator.count()
            if index == 0 and count:
                for position in range(count):
                    candidate = locator.nth(position)
                    if await candidate.is_visible():
                        return candidate
                return locator.first
            if index == 1 and count == 1:
                return locator.first
        return None

    @staticmethod
    def editor_locator(page):
        # Важна видимость: на странице есть скрытые textarea/contenteditable,
        # из-за которых «attached» срабатывает мгновенно и клик падает по таймауту.
        return page.locator('[contenteditable="true"]:visible, textarea:visible').first

    @staticmethod
    async def processing_started(page):
        try:
            return bool(PROCESSING_HINTS.search(await page.inner_text("body")))
        except (BrowserError, WaitTimeout):
            return False

    async def wait_editor(self, page):
        """Ждёт ВИДИМЫЙ редактор описания. True — появился.

        Первый шанс 90 с; если TikTok ещё грузит файл — полный лимит;
        если загрузка не началась вовсе — один безопасный повтор выбора файла."""
        if await self.first_phase(page, base=90_000):
            return True
        if await self.processing_started(page):
            logger.info("Редактор не появился сразу, но TikTok грузит файл — ждём дольше.")
            return await self.first_phase(page, base=EDITOR_WAIT)
        logger.info("Загрузка не началась — пробуем выбрать файл повторно кнопкой.")
        trigger = await self.upload_trigger(page)
        try:
            await trigger.click(timeout=15_000, no_wait_after=True)
        except BrowserError as error:
            logger.warning("Повторный выбор файла прерван: %s", type(error).__name__)
            raise PanelError("TikTok закрыл страницу при повторном выборе файла.", 502) from None
        return await self.first_phase(page, base=EDITOR_WAIT)

    @staticmethod
    async def upload_trigger(page):
        button = page.locator(SELECT_BUTTON).or_(page.get_by_role("button", name=SELECT_TEXT)).first
        if await button.is_visible():
            return button
        return page.locator('[data-e2e="upload-card"]').first

    @staticmethod
    async def first_phase(page, base):
        try:
            locator = AutoPublisher.editor_locator(page)
            return await AutoPublisher.wait_for_studio_control(page, locator, state="visible", timeout=base)
        except BrowserError:
            return False

    @staticmethod
    async def attach_video(page, field, video_path):
        await field.set_input_files(str(video_path))
        await asyncio.sleep(random.uniform(2.0, 5.0))

    @classmethod
    async def wait_for_studio_control(cls, page, control, *, state, timeout):
        deadline = time.monotonic() + timeout / 1000
        while (remaining := deadline - time.monotonic()) > 0:
            await cls.dismiss_upload_overlays(page)
            try:
                await control.wait_for(state=state, timeout=min(remaining * 1000, 500))
            except WaitTimeout:
                continue
            await cls.dismiss_upload_overlays(page)
            return True
        return False

    @classmethod
    async def dismiss_upload_overlays(cls, page):
        # Studio can put up a second prompt as soon as the first one closes.
        for _ in range(6):
            current = urlparse(page.url)
            if current.scheme != "https" or not tiktok_host(current.hostname):
                raise PanelError("TikTok Studio открыла другую страницу вместо формы загрузки.", 502)
            dialogs = page.locator(STUDIO_DIALOGS).filter(visible=True)
            if (
                re.match(r"^/(?:login|captcha|challenge)(?:/|$)", current.path)
                or await page.locator(STUDIO_ACCESS_FIELDS).filter(visible=True).count()
                or await dialogs.filter(has_text=STUDIO_ACCESS_PROMPT).count()
                or await page.get_by_role("heading", name=STUDIO_ACCESS_PROMPT).filter(visible=True).count()
            ):
                raise StudioAccessRequired()
            if await cls.dismiss_content_check_prompt(page):
                continue
            for dialog in reversed(await dialogs.all()):
                dismiss = dialog.get_by_role("button", name=STUDIO_DISMISS).filter(visible=True).first
                if not await dismiss.is_visible() and await dialog.and_(page.locator(STUDIO_MODAL)).count():
                    dismiss = dialog.get_by_role("button", name=CONTENT_CHECK_CANCEL).filter(visible=True).first
                if await dismiss.is_visible():
                    await cls.close_studio_overlay(dismiss)
                    break
            else:
                if await page.locator(STUDIO_MODAL).filter(visible=True).count():
                    raise PanelError(
                        "Окно TikTok Studio требует ручного действия. Откройте «Окно Playwright» для этой сессии.", 409
                    )
                hint = page.get_by_role("button", name=UPLOAD_HINT).filter(visible=True)
                if await hint.count() != 1:
                    return
                await cls.close_studio_overlay(hint)
        raise PanelError("TikTok Studio продолжает открывать окна. Откройте «Окно Playwright» для этой сессии.", 409)

    @staticmethod
    async def close_studio_overlay(button):
        element = None
        try:
            element = await button.element_handle(timeout=3000)
            label = await element.get_attribute("aria-label") or await element.inner_text()
            await element.click(timeout=3000)
            await element.wait_for_element_state("hidden", timeout=3000)
        except WaitTimeout:
            raise PanelError("Не удалось закрыть подсказку TikTok Studio.", 502) from None
        finally:
            if element is not None:
                await element.dispose()
        logger.info("Закрыта подсказка TikTok Studio кнопкой «%s».", label.strip())

    @staticmethod
    async def dismiss_content_check_prompt(page):
        title = page.get_by_text(CONTENT_CHECK_PROMPT).filter(visible=True)
        title_count = await title.count()
        if title_count == 0:
            return False
        if title_count == 1:
            area = title.locator("..")
            for _ in range(6):
                if await area.evaluate("(el) => el.matches('body, html, main, form')", timeout=3000):
                    break
                cancel = area.get_by_role("button", name=CONTENT_CHECK_CANCEL).filter(visible=True)
                turn_on = area.get_by_role("button", name=CONTENT_CHECK_TURN_ON).filter(visible=True)
                if await cancel.count() == 1 and await turn_on.count() == 1:
                    try:
                        await cancel.click(timeout=5_000)
                        await title.wait_for(state="hidden", timeout=5_000)
                        logger.info("Закрыто предложение TikTok включить автоматические проверки.")
                        return True
                    except WaitTimeout:
                        break
                area = area.locator("..")
        raise PanelError("Не удалось закрыть предложение TikTok включить автоматические проверки.", 502)

    @staticmethod
    def named_check_control(page, name):
        return (
            page.get_by_role("switch", name=name)
            .or_(page.get_by_role("checkbox", name=name))
            .or_(page.get_by_role("button", name=name).and_(page.locator(CHECK_CONTROLS)))
        ).filter(visible=True)

    @classmethod
    async def find_upload_check(cls, page, name, label):
        named = cls.named_check_control(page, name)
        named_count = await named.count()
        if named_count == 1:
            return named
        title = page.get_by_text(name).filter(visible=True)
        titles = await title.count()
        if titles == 0 and named_count == 0:
            return None
        if titles == 1 and named_count == 0:
            area = title
            other_name = next(other for other_label, other in UPLOAD_CHECKS if other_label != label)
            for _ in range(5):
                if await area.evaluate("(el) => el.matches('body, html, main, form')"):
                    break
                if await area.get_by_text(other_name).filter(visible=True).count():
                    break
                controls = area.locator(CHECK_CONTROLS)
                visible = controls.filter(visible=True)
                count = await controls.count()
                if count:
                    visible_count = await visible.count()
                    candidate = visible if visible_count == 1 else controls
                    if await candidate.count() == 1:
                        if await candidate.and_(cls.named_check_control(page, OTHER_CONTROL_NAME)).count():
                            break
                        if not visible_count and not await candidate.evaluate(
                            "(el) => Array.from(el.labels ?? []).some(label => label.getClientRects().length && "
                            "getComputedStyle(label).visibility === 'visible')"
                        ):
                            break
                        return candidate
                    break
                area = area.locator("..")
        if named_count > 1 or titles > 1:
            raise PanelError(f"Не удалось однозначно определить переключатель «{label}».", 502)
        return None

    @staticmethod
    async def upload_check_state(control):
        return await control.evaluate(
            """element => {
                if (element.matches('input[type="checkbox"]')) return element.checked;
                const state = element.getAttribute('aria-checked') ??
                    element.getAttribute('aria-pressed') ?? element.getAttribute('data-state');
                if (state === 'true' || state === 'checked') return true;
                if (state === 'false' || state === 'unchecked') return false;
                return null;
            }""",
            timeout=3000,
        )

    @staticmethod
    async def click_upload_check(control):
        labels = await control.evaluate_handle(
            """element => Array.from(element.labels ?? []).find(label => label.getClientRects().length) ?? null""",
            timeout=3000,
        )
        try:
            label = labels.as_element()
            if label is not None:
                await label.click(timeout=5000)
            else:
                await control.click(timeout=5000)
        finally:
            await labels.dispose()

    @classmethod
    async def wait_upload_check_off(cls, page, name, label):
        deadline = time.monotonic() + 3
        confirmed_stop = False
        while time.monotonic() < deadline:
            if not confirmed_stop and await cls.confirm_stop_upload_check(page, label):
                confirmed_stop = True
                deadline = time.monotonic() + 3
            control = await cls.find_upload_check(page, name, label)
            if control is None or await cls.upload_check_state(control) is False:
                return True
            await asyncio.sleep(0.12)
        return False

    @staticmethod
    async def confirm_stop_upload_check(page, label):
        title = page.get_by_text(STOP_CHECK_TITLES[label]).filter(visible=True)
        if await title.count() != 1:
            return False
        area = title.locator("..")
        for _ in range(5):
            if await area.evaluate("(el) => el.matches('body, html, main, form')"):
                return False
            button = area.get_by_role("button", name=STOP_CHECK_BUTTON).filter(visible=True)
            if await button.count() == 1 and await button.is_enabled():
                await button.click(timeout=3000)
                return True
            area = area.locator("..")
        return False

    @classmethod
    async def disable_upload_checks(cls, page, *, wait_for_section=True, publish_button=None):
        if wait_for_section:
            first = None
            for _, name in UPLOAD_CHECKS:
                marker = page.get_by_text(name).filter(visible=True).or_(cls.named_check_control(page, name))
                first = marker if first is None else first.or_(marker)
            try:
                await first.first.wait_for(state="visible", timeout=3000)
            except WaitTimeout:
                return

        for label, name in UPLOAD_CHECKS:
            if publish_button is not None and await publish_button.is_enabled():
                return
            control = await cls.find_upload_check(page, name, label)
            if control is None:
                continue
            try:
                checked = await cls.upload_check_state(control)
                if checked is None:
                    raise PanelError(f"Не удалось прочитать состояние «{label}».", 502)
                if not checked:
                    continue
                if publish_button is not None and await publish_button.is_enabled():
                    return
                try:
                    await cls.click_upload_check(control)
                except BrowserError:
                    logger.info("Обычный клик по «%s» не завершился, проверяю состояние.", label)
                if not await cls.wait_upload_check_off(page, name, label):
                    control = await cls.find_upload_check(page, name, label)
                    if control is not None and await cls.upload_check_state(control) is not False:
                        if publish_button is not None and await publish_button.is_enabled():
                            return
                        if not await control.is_enabled() or not await control.evaluate(
                            "(el) => el.tabIndex >= 0", timeout=3000
                        ):
                            raise PanelError(f"Переключатель «{label}» остался включён.", 502)
                        await control.press("Space", timeout=3000)
                        if not await cls.wait_upload_check_off(page, name, label):
                            raise PanelError(f"Переключатель «{label}» остался включён.", 502)
                logger.info("Отключена предварительная проверка TikTok: %s.", label)
            except BrowserError:
                raise PanelError(f"Не удалось выключить «{label}».", 502) from None

    @staticmethod
    async def snapshot(page, directory, item_id):
        """Скриншот страницы на момент неудачи — упрощает разбор проблем."""
        if page.is_closed():
            return
        try:
            directory.mkdir(mode=0o700, exist_ok=True)
            await page.screenshot(path=str(directory / f"item-{item_id}-{int(time.time())}.png"))
        except (BrowserError, OSError):
            logger.warning("Не удалось сохранить скриншот публикации.")

    async def publish_now(self, item_id, *, caption=None):
        """Разовая публикация конкретной записи по кнопке панели."""
        item = self.store.queue_row(item_id)
        if item["status"] == "published":
            raise PanelError("Эта запись уже опубликована.", 409)
        if item["status"] == "review":
            raise PublicationUnconfirmed()
        account = self.store.account(item["account_id"])
        label = f"@{account['username']}" if account["username"] else f"сессия {account['id']}"
        if account["archived"]:
            raise PanelError("Аккаунт в архиве. Сначала восстановите его.")
        if account["session_status"] != "connected" or not account["profile_id"]:
            raise PanelError(
                f"Вход в {label} не подтверждён. Откройте сессию, войдите и нажмите «Проверить вход».", 409
            )
        lock = self.sessions.lock(item["account_id"])
        if lock.locked():
            raise PanelError(f"{label} уже занят публикацией другой записи.", 409)
        async with lock:
            key = self.account_key(account)
            if key in self.active_accounts:
                raise PanelError(f"{label} уже занят публикацией другой записи.", 409)
            if self.posted_today(account) >= DAILY_LIMIT:
                raise PanelError(f"Исчерпан суточный лимит публикаций панели для {label}.", 409)
            delay = self.retry_delay(account)
            if delay:
                raise PanelError(f"Сессия {account['id']} ждёт повторного открытия TikTok. Осталось {delay} сек.", 429)
            reason = self.profile_wait_reason(account)
            if reason:
                raise PanelError(reason, 409)
            item = self.store.claim_publication(item_id, manual=True, caption=caption)
            self.active_accounts.add(key)
            try:
                return await self.publish_claimed_now(item, account, label)
            finally:
                self.active_accounts.remove(key)

    async def publish_claimed_now(self, item, account, label):
        self.active[item["id"]] = f"Публикуем «{item['name']}» в {label}…"
        try:
            try:
                _, video_path = await asyncio.to_thread(self.store.video, item["video_id"])
                status, url = await self.publish(item, account, video_path)
                if status == "busy":
                    raise PanelError(
                        url or "Закройте окно браузера этой сессии перед публикацией.", 409
                    )
            except PublicationUnconfirmed as error:
                await self.save_review(item["id"], str(error))
                raise
            except PanelError as error:
                if isinstance(error, TikTokNavigationError) and error.temporary:
                    message = self.defer_navigation(item, account, error)
                    raise PanelError(message, error.http_status) from None
                self.store.set_queue_status(item["id"], item["original_status"], str(error))
                raise
            except (BrowserError, OSError):
                message = "Браузер прервал публикацию."
                self.store.set_queue_status(item["id"], item["original_status"], message)
                raise PanelError(message, 502) from None
            if status == "published":
                await self.save_published(item, account, url)
                self.report(f"Опубликовано в {label}{f': {url}' if url else ''}.")
                return f"Опубликовано в {label}." + (f" Ссылка: {url}" if url else "")
            return self.record_login_check(item, account, label, status, url)
        except PanelError:
            raise
        except asyncio.CancelledError:
            await self.save_review(item["id"], f"Публикация прервалась. {REVIEW_NOTE}")
            raise
        except Exception:
            logger.exception("Неожиданная ошибка при обработке публикации %s.", item["id"])
            error = PublicationUnconfirmed()
            await self.save_review(item["id"], str(error))
            raise error from None
        finally:
            self.active.pop(item["id"], None)
            self.publication_revision += 1

    @staticmethod
    async def type_like_human(page, text):
        position = 0
        while position < len(text):
            size = random.randint(6, 18)
            chunk = text[position:position + size]
            position += len(chunk)
            await page.keyboard.type(chunk, delay=random.randint(14, 42))
            if random.random() < 0.12:
                await asyncio.sleep(random.uniform(0.6, 2.2))
            else:
                await asyncio.sleep(random.uniform(0.05, 0.2))

    @staticmethod
    async def wait_for_submission(responses, username):
        deadline = time.monotonic() + CONFIRM_WAIT
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                response = await asyncio.wait_for(responses.get(), remaining)
                if response.status == 429:
                    raise TikTokNavigationError(
                        429, response.headers.get("retry-after"), detail="TikTok ограничил публикацию (HTTP 429)."
                    )
                payload = await asyncio.wait_for(response.json(), max(0, deadline - time.monotonic()))
            except TimeoutError:
                break
            except (BrowserError, ValueError):
                continue
            status, url = submission_result(payload, username)
            if status == "mismatch":
                raise PublicationUnconfirmed()
            if status == "rejected" and response.status < 500:
                raise PublicationRejected("TikTok отклонил публикацию.", 502)
            if response.ok and status == "published":
                return url
        raise PublicationUnconfirmed()
