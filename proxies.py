import ctypes
import ipaddress
import json
import re
from ctypes import wintypes
from urllib.parse import unquote, urlsplit

from store import PanelError


def parse_proxy(server, login, password, protocol=""):
    server = server.strip()
    invalid = "Введите адрес прокси с портом, например http://proxy.example:8080."
    if not server or re.search(r"\s|[\x00-\x1f\x7f]", server):
        raise PanelError(invalid)
    if "://" not in server:
        if not protocol:
            raise PanelError("Выберите протокол прокси или укажите его в адресе, например socks5://proxy.example:1080.")
        server = f"{protocol}://{server}"
    try:
        parts = urlsplit(server)
        hostname, port = parts.hostname, parts.port
    except ValueError:
        raise PanelError(invalid) from None
    if parts.scheme not in {"http", "https", "socks5"}:
        raise PanelError("Выберите прокси HTTP, HTTPS или SOCKS5.")
    if protocol and parts.scheme != protocol:
        raise PanelError("Протокол в адресе должен совпадать с выбранным типом прокси.")
    if not hostname or not port or parts.path not in ("", "/") or parts.query or parts.fragment:
        raise PanelError(invalid)
    try:
        address = ipaddress.ip_address(hostname)
        host = f"[{address}]" if address.version == 6 else str(address)
    except ValueError:
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", hostname, re.I) or ".." in hostname:
            raise PanelError(invalid) from None
        host = hostname.lower()
    if parts.username is not None:
        if login or password:
            raise PanelError("Укажите авторизацию либо в адресе, либо в отдельных полях.")
        login = unquote(parts.username)
        password = unquote(parts.password or "")
    if password and not login:
        raise PanelError("Укажите логин для пароля прокси.")
    if login and parts.scheme == "socks5" and (
        len(login.encode()) > 255 or not 1 <= len(password.encode()) <= 255
    ):
        raise PanelError("Для SOCKS5 укажите логин и пароль длиной до 255 байт.")
    if len(login) > 256 or len(password) > 512 or any(re.search(r"[\x00-\x1f\x7f]", field) for field in (login, password)):
        raise PanelError("Проверьте логин и пароль прокси.")
    return f"{parts.scheme}://{host}:{port}", login, password


class DataBlob(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def dpapi(data, *, encrypt):
    if not hasattr(ctypes, "WinDLL"):
        raise PanelError("Хранилище авторизации прокси доступно в Windows.", 503)
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    function = crypt.CryptProtectData if encrypt else crypt.CryptUnprotectData
    function.argtypes = [
        ctypes.POINTER(DataBlob), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob),
    ]
    function.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source = DataBlob(len(data), buffer)
    target = DataBlob()
    # CRYPTPROTECT_UI_FORBIDDEN keeps browser launch non-interactive.
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise PanelError("Windows не смог открыть хранилище прокси. Сохраните настройки прокси заново.", 503)
    try:
        return ctypes.string_at(target.data, target.length)
    finally:
        kernel.LocalFree(target.data)


def protect_credentials(login, password):
    return dpapi(json.dumps([login, password]).encode(), encrypt=True) if login else None


def browser_proxy(server, credentials):
    proxy = {"server": server}
    if credentials is not None:
        proxy["username"], proxy["password"] = json.loads(dpapi(credentials, encrypt=False))
    return proxy
