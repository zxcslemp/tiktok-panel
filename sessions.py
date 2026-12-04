import asyncio
import ctypes
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import subprocess
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

from playwright.async_api import Error as BrowserError, async_playwright

from proxies import browser_proxy, protect_credentials
from proxy_relay import ProxyRelay, SocksRelay
from store import PanelError


TIKTOK = "https://www.tiktok.com"
LOGIN = f"{TIKTOK}/login"
UPLOAD = f"{TIKTOK}/upload"
COOKIE_LIMIT = 256 * 1024
logger = logging.getLogger(__name__)


class TikTokNavigationError(PanelError):
    def __init__(self, http_status, retry_after=None, *, detail=None):
        super().__init__(detail or f"TikTok не открыл страницу (HTTP {http_status}).", 503)
        self.http_status = http_status
        self.retry_after = self._delay(retry_after)

    @property
    def temporary(self):
        return self.http_status in (403, 408, 429) or 500 <= self.http_status <= 599

    @staticmethod
    def _delay(value):
        if not value:
            return 0
        if re.fullmatch(r"[0-9]{1,10}", value):
            return int(value)
        try:
            instant = parsedate_to_datetime(value)
            if instant.tzinfo is None:
                instant = instant.replace(tzinfo=timezone.utc)
            return max(0, math.ceil((instant - datetime.now(timezone.utc)).total_seconds()))
        except (ValueError, TypeError, OverflowError):
            return 0


BROWSERS = {
    "chrome": ("Google Chrome", "Google/Chrome/Application/chrome.exe"),
    "msedge": ("Microsoft Edge", "Microsoft/Edge/Application/msedge.exe"),
}
ENGINE_FILE = ".panel-browser"
PROCESS_FILE = ".panel-browser-process"
HANDLE_PATH = re.compile(r"/@([a-z0-9._]{1,24})/?", re.I)
PROFILE_LINKS = (
    '[data-e2e="profile-icon"] a[href], a[data-e2e="profile-icon"][href], '
    '[data-e2e="nav-profile"] a[href], a[data-e2e="nav-profile"][href], '
    '[data-e2e="view-profile"] a[href], a[data-e2e="view-profile"][href], '
    'a[aria-label="Profile"][href], a[aria-label="Профиль"][href]'
)


@dataclass
class ManualWindow:
    process: subprocess.Popen
    monitor: asyncio.Task
    server: str | None
    relay: ProxyRelay | None


def tiktok_host(host):
    return bool(host and (host == "tiktok.com" or host.endswith(".tiktok.com")))


STUDIO_IDENTITY_FIELDS = {
    "/tiktokstudio/api/web/user": ("userBaseInfo", "UserProfile", "UserBase", "UniqId"),
    "/api/v1/user/profile/upload": ("user", "unique_id"),
}


def studio_identity(payload, path):
    if not isinstance(payload, dict) or payload.get("success") is False:
        return None
    if any(key in payload and payload[key] not in (0, "0") for key in ("status_code", "statusCode")):
        return None
    for key in STUDIO_IDENTITY_FIELDS[path]:
        if not isinstance(payload, dict):
            return None
        payload = payload.get(key)
    if isinstance(payload, str) and re.fullmatch(r"[a-z0-9._]{1,24}", payload, re.I):
        return payload.lower()
    return None


def installed_browser(channel=None):
    channels = [channel] if channel else BROWSERS
    for candidate in channels:
        _, relative = BROWSERS[candidate]
        for folder in ("PROGRAMW6432", "PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            directory = os.environ.get(folder)
            if directory:
                executable = Path(directory) / relative
                if executable.is_file():
                    return candidate, executable
    name = BROWSERS[channel][0] if channel else "Google Chrome или Microsoft Edge"
    raise PanelError(f"Для браузера этой сессии установите {name}.", 503)


def process_creation_time(pid):
    if not hasattr(ctypes, "WinDLL"):
        return None
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        created, exited, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
        if kernel.GetProcessTimes(handle, *(ctypes.byref(part) for part in (created, exited, kernel_time, user_time))):
            if not (exited.dwHighDateTime or exited.dwLowDateTime):
                return (created.dwHighDateTime << 32) | created.dwLowDateTime
        return None
    finally:
        kernel.CloseHandle(handle)


def netscape_cookies(text):
    """Разбирает cookie-файл в формате Netscape (одна строка = 7 колонок через таб)."""
    cookies = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        http_only = line.startswith("#HttpOnly_")
        if http_only:
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _flag, path, secure, expires, name, value = parts[:7]
        domain = domain.lower()
        if not tiktok_host(domain.removeprefix(".")):
            continue
        name = name.strip()
        value = value.strip()
        if not name or not path.startswith("/") and path not in ("",):
            continue
        cookie = dict(name=name, value=value, domain=domain, path=path or "/")
        if secure.upper() == "TRUE":
            cookie["secure"] = True
        if http_only:
            cookie["httpOnly"] = True
        try:
            deadline = float(expires)
        except ValueError:
            deadline = -1
        if deadline > 0:
            cookie["expires"] = deadline
        cookies.append(cookie)
    return cookies


def parse_cookie_file(data):
    invalid = "Выберите JSON или TXT (Netscape) файл с cookies TikTok."
    decoded = data.decode("utf-8-sig", errors="replace")
    try:
        content = json.loads(decoded)
    except (ValueError, RecursionError):
        content = None
    if isinstance(content, dict | list):
        records = content.get("cookies") if isinstance(content, dict) else content
        if isinstance(records, list) and records and len(records) <= 500:
            cookies = browser_cookies(records, invalid)
            if cookies:
                return cookies
        raise PanelError("В файле нет cookies TikTok.")
    cookies = netscape_cookies(decoded)
    if not cookies:
        raise PanelError(invalid)
    return cookies


def browser_cookies(records, invalid):
    cookies = []
    for record in records:
        if not isinstance(record, dict):
            raise PanelError(invalid)
        name, value = record.get("name"), record.get("value")
        domain, path = record.get("domain"), record.get("path")
        if not isinstance(domain, str) or not tiktok_host(domain.lower().removeprefix(".")):
            continue
        if not re.fullmatch(r"\.?[a-z0-9.-]+", domain, re.I):
            raise PanelError(invalid)
        if not all(isinstance(item, str) for item in (name, value, path)) or not name or not path.startswith("/"):
            raise PanelError(invalid)
        cookie = dict(name=name, value=value, domain=domain.lower(), path=path)
        for field in ("httpOnly", "secure"):
            if isinstance(record.get(field), bool):
                cookie[field] = record[field]
        same_site = record.get("sameSite")
        if isinstance(same_site, str):
            same_site = {"strict": "Strict", "lax": "Lax", "none": "None", "no_restriction": "None"}.get(
                same_site.lower()
            )
            if same_site:
                cookie["sameSite"] = same_site
        expires = record.get("expires", record.get("expirationDate"))
        if type(expires) in (int, float) and -1 <= expires <= 253402300799 and math.isfinite(expires):
            cookie["expires"] = expires
        if isinstance(record.get("partitionKey"), str):
            cookie["partitionKey"] = record["partitionKey"]
        cookies.append(cookie)
    if not cookies:
        raise PanelError("В файле нет cookies TikTok.")
    return cookies


class Sessions:
    def __init__(self, store):
        self.store = store
        self.playwright = None
        self.contexts = {}
        self.context_relays = {}
        self.context_modes = {}
        self.interactive_profiles = set()
        self.manual_windows = {}
        self.account_locks = {}
        self.start_lock = asyncio.Lock()

    def lock(self, account_id):
        return self.account_locks.setdefault(account_id, asyncio.Lock())

    def profile_path(self, profile):
        if not re.fullmatch(r"[a-f0-9]{32}", profile):
            raise PanelError("Недопустимый идентификатор профиля.")
        path = self.store.profiles / profile
        if path.resolve() != path:
            raise PanelError("Недопустимая папка профиля.")
        return path

    def profile_channel(self, profile):
        try:
            channel = (self.profile_path(profile) / ENGINE_FILE).read_text(encoding="ascii").strip()
        except FileNotFoundError:
            return None
        if channel not in BROWSERS:
            raise PanelError("Панель не распознала браузер этого профиля.", 409)
        return channel

    def find_session_cookie(self, profile):
        """Сколько cookies TikTok с sessionid лежит в Cookie-базе профиля (0 = не залогинен)."""
        path = self.profile_path(profile)
        for sub in (Path("Default") / "Network" / "Cookies", Path("Default") / "Cookies"):
            database = path / sub
            if not database.is_file():
                continue
            uri = f"file:{database.as_posix()}?immutable=1"
            try:
                con = sqlite3.connect(uri, uri=True)
                rows = con.execute(
                    "SELECT count(*) FROM cookies WHERE host_key LIKE '%tiktok.com' AND name='sessionid'"
                ).fetchone()[0]
                con.close()
                return rows
            except sqlite3.Error:
                continue
        return 0

    def create_native_profile(self, profile, channel=None):
        channel, _ = installed_browser(channel)
        directory = self.profile_path(profile)
        directory.mkdir(mode=0o700, exist_ok=True)
        (directory / ENGINE_FILE).write_text(channel, encoding="ascii")

    def require_manual_closed(self, profile):
        saved = self.manual_windows.get(profile)
        if saved and saved.process.poll() is None:
            raise PanelError("Закройте окно Chrome или Edge этой сессии и повторите действие.", 409)
        marker = self.profile_path(profile) / PROCESS_FILE
        try:
            pid, created = (int(value) for value in marker.read_text(encoding="ascii").split())
        except (FileNotFoundError, ValueError):
            return
        if process_creation_time(pid) == created:
            raise PanelError("Закройте окно Chrome или Edge этой сессии и повторите действие.", 409)
        marker.unlink(missing_ok=True)

    def require_publication_profile_available(self, profile):
        self.require_manual_closed(profile)
        if profile in self.interactive_profiles and profile in self.contexts:
            raise PanelError("Закройте окно Playwright этой сессии, чтобы продолжить публикацию.", 409)

    async def playwright_instance(self):
        async with self.start_lock:
            if self.playwright is None or self.playwright._impl_obj._connection._closed_error:
                self.playwright = await async_playwright().start()
        return self.playwright

    async def context(self, profile, proxy=None, *, headless=False):
        if headless:
            self.require_publication_profile_available(profile)
        else:
            self.require_manual_closed(profile)
        if profile in self.contexts:
            if self.context_modes.get(profile) == (headless, proxy):
                return self.contexts[profile]
            await self.close_profile(profile)
        relay = None
        playwright = None
        try:
            # Движок всегда — Chromium от Playwright: предсказуемый отпечаток и
            # честное «вход через Playwright». Маркер .panel-browser влияет только
            # на ручной запуск engine="native" (spawn_browser с системным браузером).
            playwright = await self.playwright_instance()
            logger.info("Запуск Chromium: %s", self.playwright.chromium.executable_path)
            browser_proxy_config = proxy
            if proxy and proxy["server"].startswith("socks5://") and proxy.get("username"):
                relay = SocksRelay(proxy)
                await relay.start()
                browser_proxy_config = {"server": relay.server}
            context = await playwright.chromium.launch_persistent_context(
                str(self.profile_path(profile)),
                headless=headless,
                chromium_sandbox=True,
                no_viewport=True,
                timeout=15000,
                proxy=browser_proxy_config,
                ignore_default_args=["--enable-automation"],
                args=["--disable-blink-features=AutomationControlled"],
            )
        except BrowserError as error:
            if relay:
                await relay.close()
            if self.playwright is playwright and "connection closed" in str(error).lower():
                async with self.start_lock:
                    if self.playwright is playwright:
                        self.playwright = None
            if "Executable doesn't exist" in str(error):
                raise PanelError("Chromium не установлен. Запустите start.cmd.", 503) from None
            if re.search(r"ProcessSingleton|profile.{0,50}(?:in use|locked|already open)", str(error), re.I):
                raise PanelError("Chromium сообщает, что папка профиля занята другим окном.", 409) from None
            raise PanelError("Не удалось запустить Chromium для этой сессии.", 503) from None
        except (OSError, asyncio.CancelledError):
            if relay:
                await relay.close()
            raise
        self.contexts[profile] = context
        if relay:
            self.context_relays[profile] = relay
        self.context_modes[profile] = (headless, proxy)
        context.on("close", lambda _: self.forget(profile, context))
        return context

    def forget(self, profile, context):
        if self.contexts.get(profile) is context:
            self.contexts.pop(profile, None)
            self.context_modes.pop(profile, None)
            self.interactive_profiles.discard(profile)
            relay = self.context_relays.pop(profile, None)
            if relay:
                asyncio.create_task(relay.close())

    async def close_profile(self, profile):
        context = self.contexts.get(profile)
        if context:
            relay = self.context_relays.pop(profile, None)
            try:
                await context.close()
            finally:
                if relay:
                    await relay.close()
            self.forget(profile, context)

    async def delete_profile(self, profile):
        self.require_manual_closed(profile)
        await self.close_profile(profile)
        path = self.profile_path(profile)
        for attempt in range(5):
            try:
                await asyncio.to_thread(shutil.rmtree, path)
                return
            except FileNotFoundError:
                if not path.exists():
                    return
                if attempt == 4:
                    raise
            except PermissionError:
                if attempt == 4:
                    raise
            await asyncio.sleep(0.25)

    async def shutdown(self):
        windows = tuple(self.manual_windows.values())
        for window in windows:
            if window.relay and window.process.poll() is None:
                try:
                    window.process.terminate()
                    await asyncio.to_thread(window.process.wait, 5)
                except (OSError, subprocess.TimeoutExpired):
                    logger.warning("Не удалось закрыть браузер, использующий прокси панели.")
        for window in windows:
            window.monitor.cancel()
        await asyncio.gather(*(window.monitor for window in windows), return_exceptions=True)
        await asyncio.gather(*(window.relay.close() for window in windows if window.relay), return_exceptions=True)
        await asyncio.gather(
            *(self.close_profile(profile) for profile in tuple(self.contexts)),
            return_exceptions=True,
        )
        if self.playwright:
            await self.playwright.stop()

    def proxy_for(self, account_id):
        stored = self.store.proxy(account_id)
        return browser_proxy(stored["server"], stored["credentials"]) if stored else None

    async def watch_manual(self, profile, process, relay):
        try:
            while process.poll() is None:
                await asyncio.sleep(0.25)
        finally:
            try:
                if relay:
                    await relay.close()
                if process.poll() is not None:
                    (self.profile_path(profile) / PROCESS_FILE).unlink(missing_ok=True)
            finally:
                self.manual_windows.pop(profile, None)

    @staticmethod
    def spawn_browser(executable, directory, url, server=None, *, new_window=True):
        command = [str(executable), f"--user-data-dir={directory}"]
        if new_window:
            command.append("--new-window")
        if server:
            command.append(f"--proxy-server={server}")
        return subprocess.Popen(
            [*command, url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

    async def launch_manual(self, profile, proxy, url, *, upload=False):
        directory = self.profile_path(profile)
        channel = self.profile_channel(profile)
        _, executable = installed_browser(channel)
        browser = BROWSERS[channel][0]
        previous = self.manual_windows.get(profile)
        if previous and previous.process.poll() is None:
            if upload:
                try:
                    self.spawn_browser(executable, directory, url, previous.server, new_window=False)
                except OSError:
                    raise PanelError(f"Не удалось открыть страницу загрузки в {browser}.", 503) from None
            return browser
        await self.close_profile(profile)
        self.require_manual_closed(profile)
        if previous:
            await previous.monitor
        relay = None
        server = proxy["server"] if proxy else None
        try:
            if proxy and proxy.get("username"):
                relay = SocksRelay(proxy) if server.startswith("socks5://") else ProxyRelay(proxy)
                await relay.start()
                server = relay.server
            process = self.spawn_browser(executable, directory, url, server)
        except (OSError, ValueError):
            if relay:
                await relay.close()
            raise PanelError(f"Не удалось открыть {browser}. Проверьте браузер и настройки прокси.", 503) from None
        except asyncio.CancelledError:
            if relay:
                await relay.close()
            raise
        monitor = asyncio.create_task(self.watch_manual(profile, process, relay))
        self.manual_windows[profile] = ManualWindow(process, monitor, server, relay)
        created = process_creation_time(process.pid)
        if created:
            try:
                (directory / PROCESS_FILE).write_text(f"{process.pid} {created}", encoding="ascii")
            except OSError:
                logger.warning("Не удалось сохранить сведения об открытом окне браузера.")
        return browser

    async def configure_proxy(self, account_id, server, login="", password="", *, keep_credentials=False):
        async with self.lock(account_id):
            account = self.store.account(account_id)
            stored = self.store.proxy(account_id)
            if not login and not password:
                if server is None and stored is None:
                    return False
                if stored and stored["server"] == server and (keep_credentials or stored["credentials"] is None):
                    return False
            credentials = protect_credentials(login, password)
            if account["profile_id"]:
                self.require_manual_closed(account["profile_id"])
                await self.close_profile(account["profile_id"])
            self.store.set_proxy(account_id, server, credentials)
            return True

    @staticmethod
    async def navigate(page, url, *, fallback=None):
        try:
            response = await page.goto(url, wait_until="domcontentloaded", timeout=14000)
            if fallback and response and response.status == 404:
                response = await page.goto(fallback, wait_until="domcontentloaded", timeout=14000)
            if (
                response and response.status == 403
                and tiktok_host(urlparse(response.url).hostname)
                and response.request.method == "GET"
            ):
                response = await page.reload(wait_until="domcontentloaded", timeout=14000)
        except BrowserError as error:
            if re.search(r"ERR_(?:PROXY|SOCKS|TUNNEL|NO_SUPPORTED_PROXIES|INVALID_AUTH_CREDENTIALS)", str(error)):
                raise PanelError("Chromium не смог подключиться через прокси. Проверьте адрес и авторизацию.", 503) from None
            raise PanelError("Не удалось загрузить TikTok. Проверьте соединение и повторите.", 503) from None
        if response and response.status == 407:
            raise PanelError("Прокси требует авторизации. Проверьте логин и пароль прокси.", 503)
        if response is None:
            raise PanelError("Chromium не получил HTTP-ответ от TikTok.", 503)
        if response.status >= 400:
            raise TikTokNavigationError(response.status, response.headers.get("retry-after"))

    async def open_chromium_window(self, account_id, profile, proxy, *, upload):
        if not profile:
            # Профиль без движкового маркера => управляемый Playwright-Chromium.
            profile = uuid4().hex
            self.profile_path(profile).mkdir(mode=0o700, exist_ok=True)
            self.store.set_session(account_id, profile, "unchecked")
        status = self.store.account(account_id)["session_status"]
        context = await self.context(profile, proxy)
        self.interactive_profiles.add(profile)
        pages = context.pages
        page = next((tab for tab in reversed(pages) if tiktok_host(urlparse(tab.url).hostname)), None)
        if page is None:
            page = pages[-1] if pages else await context.new_page()
        await page.bring_to_front()
        url = UPLOAD if upload else LOGIN if status in {"login", "unchecked"} else TIKTOK
        await self.navigate(page, url)
        if url == LOGIN:
            return "Окно Chromium (Playwright) открыто. Войдите в TikTok прямо в нём и нажмите «Проверить вход», не закрывая окно."
        return "Страница загрузки TikTok открыта." if url == UPLOAD else "Окно TikTok открыто."

    async def open(self, account_id, upload=False, engine="playwright"):
        if engine not in ("native", "playwright"):
            raise PanelError("Неизвестный тип браузера для сессии.", 422)
        async with self.lock(account_id):
            account = self.store.account(account_id)
            profile = account["profile_id"]
            proxy = self.proxy_for(account_id)
            if engine == "playwright":
                return await self.open_chromium_window(account_id, profile, proxy, upload=upload)
            channel = self.profile_channel(profile) if profile else None
            fresh = not profile or (not channel and account["session_status"] in {"disconnected", "unchecked", "login"})
            if fresh:
                # Профиль с живой сессией не пересоздаём: иначе потеряем вход.
                if profile and self.find_session_cookie(profile):
                    await self.close_profile(profile)
                    opened = await self.launch_manual(profile, proxy, UPLOAD if upload else LOGIN, upload=upload)
                    return f"Открыт {opened} в существующем профиле (вход сохранён)."
                if profile:
                    await self.close_profile(profile)
                candidate = uuid4().hex
                self.create_native_profile(candidate)
                opened = await self.launch_manual(candidate, proxy, UPLOAD if upload else LOGIN, upload=upload)
                self.store.set_session(account_id, candidate, "unchecked")
                return f"Открыт {opened}. Войдите в TikTok и закройте окно перед проверкой входа."
            if channel:
                url = UPLOAD if upload else LOGIN if account["session_status"] in {"login", "unchecked"} else TIKTOK
                opened = await self.launch_manual(profile, proxy, url, upload=upload)
                if upload:
                    return f"Загрузка открыта в {opened}. Проверьте аккаунт в окне TikTok перед публикацией."
                return f"Открыт {opened}. Закройте его окно перед проверкой входа."
            context = await self.context(profile, proxy)
            self.interactive_profiles.add(profile)
            pages = context.pages
            page = next((tab for tab in reversed(pages) if tiktok_host(urlparse(tab.url).hostname)), None)
            if page is None:
                page = pages[-1] if pages else await context.new_page()
            await page.bring_to_front()
            if upload:
                result = await self.verify(context, account["username"])
                if result[0] == "login":
                    self.store.set_session(account_id, profile, "login")
                    await self.navigate(page, LOGIN)
                    return "TikTok просит войти заново. Выполните вход в открытом окне и повторите публикацию."
                self.apply_check(account, profile, result)
                await self.navigate(page, UPLOAD)
            elif not any(tiktok_host(urlparse(tab.url).hostname) for tab in pages):
                await self.navigate(page, TIKTOK)
            return "Окно TikTok открыто."

    async def verify(self, context, expected):
        page = await context.new_page()
        responses = asyncio.Queue()

        def observe(response):
            address = urlparse(response.url)
            path = address.path.rstrip("/")
            if address.scheme == "https" and address.hostname == "www.tiktok.com" and response.ok and path in STUDIO_IDENTITY_FIELDS:
                responses.put_nowait((path, response))

        try:
            page.on("response", observe)
            try:
                await self.navigate(page, UPLOAD)
                async with asyncio.timeout(6):
                    while True:
                        path, response = await responses.get()
                        try:
                            actual = studio_identity(await response.json(), path)
                        except (BrowserError, ValueError):
                            continue
                        if actual:
                            return ("connected", actual) if not expected or actual == expected.lower() else ("mismatch", actual)
            except (TimeoutError, PanelError):
                pass
            finally:
                page.remove_listener("response", observe)
            if expected:
                await self.navigate(page, f"{TIKTOK}/@{expected}", fallback=TIKTOK)
            else:
                await self.navigate(page, TIKTOK)
            login_visible = False
            menu_opened = False
            for _ in range(22):
                current = urlparse(page.url)
                if not tiktok_host(current.hostname):
                    break
                if current.path == "/login" or current.path.startswith("/login/"):
                    return ("login", None)
                hrefs = await page.locator(PROFILE_LINKS).evaluate_all(
                    "(links) => links.filter(link => link.getClientRects().length).map(link => link.href)"
                )
                for href in hrefs:
                    url = urlparse(href)
                    handle = HANDLE_PATH.fullmatch(url.path)
                    if tiktok_host(url.hostname) and handle:
                        actual = handle[1].lower()
                        return ("connected", actual) if not expected or actual == expected else ("mismatch", actual)
                edit = page.locator('[data-e2e="edit-profile-entrance"]').or_(
                    page.get_by_role("button", name=re.compile(r"^(Edit profile|Редактировать профиль|Изменить профиль)$", re.I))
                )
                handle = HANDLE_PATH.fullmatch(current.path)
                if handle and await edit.first.is_visible():
                    actual = handle[1].lower()
                    return ("connected", actual) if not expected or actual == expected else ("mismatch", actual)
                if not menu_opened:
                    avatar = page.locator('[data-e2e="profile-icon"]').first
                    if await avatar.is_visible():
                        try:
                            await avatar.hover(timeout=700)
                        except BrowserError:
                            pass
                        menu_opened = True
                login_visible = await page.locator(
                    '[data-e2e="top-login-button"], [data-e2e="nav-login"]'
                ).first.is_visible()
                await asyncio.sleep(0.4)
            return ("login" if login_visible else "unchecked", None)
        finally:
            if not page.is_closed():
                await page.close()

    def apply_check(self, account, profile, result):
        status, actual = result
        self.store.set_session(account["id"], profile, status, actual if status == "connected" else None)
        self.require_connected(status, actual)

    @staticmethod
    def require_connected(status, actual):
        if status == "mismatch":
            raise PanelError(f"В TikTok открыт @{actual}. Переключитесь на нужный аккаунт.", 409)
        if status == "login":
            raise PanelError("TikTok просит войти. Откройте окно TikTok и выполните вход.", 409)
        if status != "connected":
            raise PanelError("Не удалось подтвердить аккаунт в TikTok. Проверьте открытое окно.", 409)

    async def check(self, account_id, *, accept_username=None):
        async with self.lock(account_id):
            account = self.store.account(account_id)
            profile = account["profile_id"]
            if not profile:
                raise PanelError("Сначала подключите браузер или импортируйте cookies.", 409)
            context = await self.context(profile, self.proxy_for(account_id))
            try:
                result = await self.verify(context, account["username"])
            finally:
                if profile not in self.interactive_profiles:
                    await self.close_profile(profile)
            if accept_username and account["session_status"] == "mismatch" and result == ("mismatch", accept_username.lower()):
                result = ("connected", result[1])
            self.apply_check(account, profile, result)
            return f"Вход в @{result[1]} подтверждён."

    async def import_cookies(self, account_id, cookies):
        async with self.lock(account_id):
            account = self.store.account(account_id)
            former = account["profile_id"]
            if former:
                self.require_manual_closed(former)
            candidate = uuid4().hex
            proxy = self.proxy_for(account_id)
            try:
                directory = self.profile_path(candidate)
                directory.mkdir(mode=0o700, exist_ok=True)
                try:
                    self.create_native_profile(candidate, self.profile_channel(former) if former else None)
                except PanelError:
                    # The managed Chromium does not require Chrome or Edge.
                    pass
                context = await self.context(candidate, proxy)
                try:
                    deadline = datetime.now(timezone.utc).timestamp() + 7 * 86400
                    persistent = [
                        {**cookie, "expires": deadline} if cookie.get("expires", -1) <= 0 else cookie
                        for cookie in cookies
                    ]
                    await context.add_cookies(persistent)
                except BrowserError:
                    raise PanelError("Chromium отклонил формат cookies из этого файла.") from None
                status, actual = await self.verify(context, account["username"])
                self.require_connected(status, actual)
                await self.close_profile(candidate)
                reopened = await self.context(candidate, proxy)
                self.require_connected(*(await self.verify(reopened, actual)))
                await self.close_profile(candidate)
                if former:
                    await self.close_profile(former)
                self.store.set_session(account_id, candidate, "connected", actual)
            except (Exception, asyncio.CancelledError):
                try:
                    await self.delete_profile(candidate)
                except (OSError, BrowserError, PanelError):
                    logger.warning("Не удалось удалить временный профиль Chromium после прерванного импорта.")
                raise
            if former:
                try:
                    await self.delete_profile(former)
                except (OSError, BrowserError):
                    return "Новый профиль подключён. Windows пока удерживает файлы предыдущего профиля."
            return f"Cookies импортированы. Вход в @{actual} восстановлен после перезапуска браузера."

    async def adopt_profile(self, account_id, requested=None):
        """Перепривязывает аккаунт к локальному профилю, где уже есть вход TikTok."""
        async with self.lock(account_id):
            account = self.store.account(account_id)
            taken = {
                row["profile_id"]
                for row in self.store.accounts()
                if row["profile_id"] and row["id"] != account_id
            }
            base = self.store.profiles
            scores = {}
            for directory in base.iterdir():
                candidate = directory.name
                if not re.fullmatch(r"[a-f0-9]{32}", candidate):
                    continue
                if candidate in taken:
                    continue
                count = self.find_session_cookie(candidate)
                if count:
                    scores[candidate] = count
            chosen = requested if requested and self.find_session_cookie(requested) else (
                max(scores, key=scores.get) if scores else None
            )
            if not chosen or not scores.get(chosen):
                raise PanelError(
                    "Профилей с живым входом TikTok не найдено. Войдите заново через «Окно Playwright».", 409
                )
            self.require_manual_closed(chosen)
            await self.close_profile(chosen)
            self.store.set_session(account_id, chosen, "unchecked")
            return f"Аккаунт перепривязан к профилю {chosen[:8]}. Нажмите «Проверить вход», чтобы подтвердить."

    async def disconnect(self, account_id):
        async with self.lock(account_id):
            account = self.store.account(account_id)
            if account["profile_id"]:
                try:
                    await self.delete_profile(account["profile_id"])
                except (OSError, BrowserError):
                    raise PanelError("Windows удерживает файлы профиля. Закройте его окно и повторите.", 409) from None
            self.store.set_session(account_id, None, "disconnected")
            return "Локальный профиль отключён."

    async def purge_profile(self, profile):
        """Полная зачистка профиля перед удалением аккаунта: окно, процесс, файлы."""
        window = self.manual_windows.get(profile)
        try:
            if window and window.process.poll() is None:
                window.process.terminate()
                await asyncio.to_thread(window.process.wait, timeout=5)
            await self.delete_profile(profile)
        except (OSError, BrowserError, subprocess.TimeoutExpired):
            raise PanelError("Файлы профиля заняты. Закройте браузер этой сессии и повторите удаление.", 409) from None
