# -*- coding: utf-8 -*-
"""Смоук-тесты ключевых узлов панели. Запуск: .venv\\Scripts\\python.exe tests\\test_panel.py"""
import asyncio
import hashlib
import io
import json
import sys
import tempfile
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from publisher import AutoPublisher, DAILY_LIMIT, PublicationRejected, PublicationUnconfirmed, submission_result  # noqa: E402
from proxies import parse_proxy  # noqa: E402
from sessions import Sessions, TikTokNavigationError, netscape_cookies, parse_cookie_file  # noqa: E402
from store import PanelError, Store  # noqa: E402

PASS = []


def ok(name):
    PASS.append(name)
    print(f"PASS {name}")


def expect_raises(exc_type, code):
    try:
        code()
    except exc_type as error:
        return error
    raise AssertionError(f"ожидалось исключение {exc_type.__name__}")


# ---------- 1. Подтверждение публикации ----------
async def confirmation_cases():
    responses = asyncio.Queue()
    responses.put_nowait(types.SimpleNamespace(ok=True, status=200, json=AsyncMock(return_value={"status_code": 5})))
    try:
        await AutoPublisher.wait_for_submission(responses, "user")
    except PublicationRejected:
        pass
    else:
        raise AssertionError("HTTP 200 с отказом в теле принят как успешная публикация")
    responses.put_nowait(types.SimpleNamespace(ok=True, status=200, json=AsyncMock(return_value={"unknown": True})))
    with patch("publisher.CONFIRM_WAIT", 0.02):
        try:
            await AutoPublisher.wait_for_submission(responses, "user")
        except PublicationUnconfirmed:
            pass
        else:
            raise AssertionError("ответ без подтверждения принят как успех")
    responses.put_nowait(types.SimpleNamespace(
        ok=True, status=200, json=AsyncMock(return_value={"status_code": 0, "data": {"item_id": "1234"}})
    ))
    assert await AutoPublisher.wait_for_submission(responses, "user") == "https://www.tiktok.com/@user/video/1234"
    assert submission_result({"status_code": 0, "data": {
        "share_url": "https://www.tiktok.com/@another/video/1234", "item_id": "1234",
    }}, "user") == ("mismatch", "")

asyncio.run(confirmation_cases())
ok("confirmation: отказ в HTTP 200, неопределённый ответ, ссылка на конкретный пост")

assert parse_proxy("proxy.example:1080", "", "", "socks5")[0] == "socks5://proxy.example:1080"
assert parse_proxy("socks5://proxy.example:1080", "test", "test")[0] == "socks5://proxy.example:1080"
expect_raises(PanelError, lambda: parse_proxy("proxy.example:1080", "", ""))
expect_raises(PanelError, lambda: parse_proxy("http://proxy.example:1080", "", "", "socks5"))
ok("proxy: явный протокол в форме или адресе")


# ---------- 2. Выбор правильного input[type=file] ----------
class FakeLocatorList:
    def __init__(self, items):  # items: list of (visible: bool, accept:str)
        self.items = items

    async def count(self):
        return len(self.items)

    def nth(self, index):
        visible, accept = self.items[index]
        proxy = MagicMock()
        proxy.is_visible = AsyncMock(return_value=visible)
        proxy._accept = accept
        return proxy

    @property
    def first(self):
        return self.nth(0)


class FakeChromium:
    """Минимальная имитация page.locator для pick_file_input."""
    def __init__(self):
        self.inputs = FakeLocatorList([
            (False, 'image/*'),                       # обложка/аватар — невидим
            (True,  'video/mp4, video/x-matroska'),   # правильный инпут
            (False, ''),
        ])
        self.queries = []

    def locator(self, selector):
        self.queries.append(selector)
        if 'accept*="video"' in selector:
            return FakeLocatorList([it for it in self.inputs.items if "video" in it[1] or "mp4" in it[1]])
        if 'accept=""' in selector:
            return FakeLocatorList([it for it in self.inputs.items if it[1] in ("", "*/*")])
        return FakeLocatorList([])


async def picker_case():
    page = FakeChromium()
    field = await AutoPublisher.pick_file_input(page)
    assert getattr(field, "_accept", "").startswith("video"), "должен выбрать video-input"
    # без видео-инпутов -> видимый обычный input
    page2 = FakeChromium()
    page2.inputs = FakeLocatorList([(False, 'image/*'), (True, '')])
    field2 = await AutoPublisher.pick_file_input(page2)
    assert getattr(field2, "_accept", "") == ""
    page2.inputs = FakeLocatorList([(True, 'image/*')])
    assert await AutoPublisher.pick_file_input(page2) is None

asyncio.run(picker_case())
ok("pick_file_input: приоритет видео-инпута")


# ---------- 3. Ожидание редактора ----------
async def editor_wait_cases():
    # редактор появляется сразу (locator wait_for мгновенно успешен) — подменяем first_phase
    pub = AutoPublisher(MagicMock(), MagicMock())
    orig_first = AutoPublisher.first_phase

    async def instant(page, base):
        return True
    AutoPublisher.first_phase = staticmethod(instant)
    assert await pub.wait_editor(object()) is True
    ok("wait_editor: редактор появился сразу")

    # первый шанс неудачен, но идёт загрузка -> второй шанс тоже неудачен -> False (без клика кнопки)
    # тяжело эмулировать точную цепочку or_()->first; проверяем только ветку processing
    async def flaky_first(page, base):
        flaky_first.calls += 1
        return False
    flaky_first.calls = 0
    AutoPublisher.first_phase = staticmethod(flaky_first)

    class ProcPage:
        async def inner_text(self, sel):
            return "видео загружается на серверы"
    slow = await pub.wait_editor(ProcPage())
    assert slow is False and flaky_first.calls == 2, "обработка -> два шанса без клика"
    ok("wait_editor: фаза загрузки даёт второй шанс")

    # загрузка НЕ началась -> должен быть выполнен клик по кнопке выбора
    clicked_btn = []
    class NoProcPage:
        async def inner_text(self, sel):
            return ""
        def get_by_role(self, *a, **k):
            return MagicMock()
        def locator(self, selector):
            btn = MagicMock()
            btn.is_visible = AsyncMock(return_value=True)
            async def click_ok(*a, **k):
                clicked_btn.append(selector)
            btn.click = click_ok
            holder = MagicMock()
            holder.or_ = lambda other: holder
            holder.first = btn
            return holder
    await pub.wait_editor(NoProcPage())
    assert clicked_btn, "должен быть повторный клик по кнопке выбора файла"
    ok("wait_editor: ретрай выбора файла при молчании TikTok")
    AutoPublisher.first_phase = orig_first

asyncio.run(editor_wait_cases())


# ---------- 4. Cookies JSON/TXT ----------
NETSCAPE = (
    "# Netscape HTTP Cookie File\n"
    ".tiktok.com\tTRUE\t/\tTRUE\t1800000000\ttt-target-idc\tuseast1a\n"
    "#HttpOnly_.tiktok.com\tTRUE\t/passo\tTRUE\t1900000000\tsid_tt\tSECRET\n"
    "example.com\tTRUE\t/\tTRUE\t1900000000\tignore\tx\n"
)
cookies = netscape_cookies(NETSCAPE)
assert len(cookies) == 2 and cookies[1]["httpOnly"]
out = parse_cookie_file(io.BytesIO(NETSCAPE.encode()).getvalue() if False else NETSCAPE.encode())
assert len(out) == 2
j = json.dumps({"cookies": [{"name": "s", "value": "v", "domain": "www.tiktok.com",
                             "path": "/", "secure": True, "sameSite": "Lax"}]}).encode()
assert parse_cookie_file(j)[0]["domain"] == "www.tiktok.com"
expect_raises(PanelError, lambda: parse_cookie_file(b"not a cookie file"))
ok("cookies: json + netscape txt")


# ---------- 5. Хранилище: статусы и удаление ----------
with tempfile.TemporaryDirectory() as tmp:
    st = Store(tmp)
    acc = st.add_account()
    st.set_session(acc, "p1", "connected")
    import sqlite3
    con = sqlite3.connect(st.database)
    con.execute("INSERT INTO videos(id,name,size,duration,width,height) VALUES ('h','v.mp4',10,5,720,1280)")
    con.execute("INSERT INTO queue(video_id,account_id,caption) VALUES ('h',?,?)", (acc, "cap"))
    con.commit(); con.close()

    st.set_queue_status(1, "publishing", "")
    row = st.queue_row(1)
    assert row["status"] == "publishing"
    st.set_queue_status(1, "queued", "повтор 1: тест")
    row = st.queue_row(1)
    assert row["status"] == "queued" and row["note"] == "повтор 1: тест"
    ok("store: publishing/note")

    vid, orphan = st.delete_queue_item(1)
    assert vid == "h" and orphan is True
    st.drop_video("vid-does-not-exist")  # тихо
    prof = st.delete_account(acc)
    assert prof == "p1"
    assert st.purge_orphan_videos() >= 0
    try:
        st.queue_row(1)
        raise SystemExit("queue_row после удаления должен падать")
    except PanelError:
        pass
    ok("store: удаление записи/аккаунта")

    # миграция старой базы
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as old:
        dbp = Path(old) / "panel.sqlite3"
        legacy = sqlite3.connect(dbp)
        legacy.executescript("""
            CREATE TABLE accounts (id INTEGER PRIMARY KEY, username TEXT, label TEXT NOT NULL DEFAULT '',
              archived INTEGER NOT NULL DEFAULT 0, profile_id TEXT UNIQUE,
              session_status TEXT NOT NULL DEFAULT 'disconnected', checked_at TEXT);
            CREATE TABLE videos (id TEXT PRIMARY KEY, name TEXT NOT NULL, size INTEGER NOT NULL,
              duration REAL NOT NULL, width INTEGER NOT NULL, height INTEGER NOT NULL);
            CREATE TABLE queue (id INTEGER PRIMARY KEY, video_id TEXT NOT NULL REFERENCES videos(id),
              account_id INTEGER NOT NULL REFERENCES accounts(id), caption TEXT NOT NULL,
              status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','published','skipped')),
              post_url TEXT NOT NULL DEFAULT '', UNIQUE(video_id, account_id));
            INSERT INTO accounts(id) VALUES (9);
            INSERT INTO videos VALUES ('k','a.mp4',1,1,1,1);
            INSERT INTO queue(video_id,account_id,caption,status,post_url) VALUES ('k',9,'c','published','u');
        """)
        legacy.commit(); legacy.close()
        Store(old)
        con2 = sqlite3.connect(dbp); con2.row_factory = sqlite3.Row
        cols = [r["name"] for r in con2.execute("PRAGMA table_info(queue)")]
        assert cols[-3:] == ["note", "post_url"] or "note" in cols, cols
        q = dict(con2.execute("SELECT * FROM queue").fetchone())
        assert q["caption"] == "c" and q["post_url"] == "u" and q["note"] == ""
        con2.close()
        ok("store: миграция старой очереди")


# ---------- 6. publish_now guards ----------
class GuardStore:
    def autopilot_enabled(self): return False

    def __init__(self, status):
        self.row = {"id": 3, "video_id": "h", "account_id": 1, "caption": "c", "status": "queued",
                    "name": "v.mp4", "username": "u", "label": ""}
        self.acct = {"id": 1, "username": "u", "label": "", "archived": 0,
                     "session_status": status, "profile_id": "p"}
    def queue_row(self, i): return self.row
    def account(self, i): return self.acct
    def video(self, v): return (None, "C:/x.mp4")


class GuardSessions:
    def lock(self, i):
        class L:
            locked = lambda self: False
            async def acquire(self): pass
            def release(self): pass
        return L()


err = None
try:
    asyncio.run(AutoPublisher(GuardStore("login"), GuardSessions()).publish_now(3))
except PanelError as e:
    err = e
assert err and "не подтверждён" in str(err), err
ok("publish_now: guard неподключённой сессии")


# ---------- 7. Журнал действий автопилота ----------
class HistStore:
    def autopilot_enabled(self): return False

    def accounts(self):
        return [{"id": 1, "archived": 0, "session_status": "connected"}]
    def queue(self, status="", account_id=0):
        return []


pub = AutoPublisher(HistStore(), MagicMock())
assert pub.history.maxlen == 40

# события и дедупликация простоя
pub.report("Опубликовано в @u.")
pub.note_idle("Очередь пуста")
pub.note_idle("Очередь пуста")  # дубликат не пишется
pub.note_idle("другая причина")
assert len(pub.history) == 3, pub.history
assert pub.history[0]["message"] == "другая причина", "новые сверху"
assert all(set(e) == {"time", "message"} and e["time"] for e in pub.history)

# переполнение deque срезает старые
for i in range(50):
    pub.report(f"событие {i}")
assert len(pub.history) == 40 and pub.history[0]["message"] == "событие 49"

# включение/выключение попадает в журнал через report
pub.enabled = False
pub.report("Автопилот выключен вручную.")
assert pub.history[0]["message"].startswith("Автопилот выключен")

ok("publisher: журнал, дедупликация простоя, лимит истории")


async def queue_recovery_cases():
    with tempfile.TemporaryDirectory() as work:
        store = Store(work)
        aid = store.add_account()
        media_file = store.root / "source.mp4"
        media_file.write_bytes(b"x")
        video_id = hashlib.sha256(b"x").hexdigest()
        store.import_video(media_file, (video_id, "v.mp4", 1, 1, 1, 1), [aid], "")
        sessions = Sessions(store)
        pub = AutoPublisher(store, sessions)
        assert "подтверждённым входом" in pub.pick()[1]
        store.set_session(aid, "b" * 32, "connected", "user")
        picked, _ = pub.pick()
        async with sessions.lock(aid):
            assert not await pub.process(picked)
            assert not pub.busy and "заняты" in pub.pick()[1]

        pub.publish = AsyncMock(return_value=("busy", None))
        assert await pub.process(picked)
        assert store.queue_row(1)["status"] == "queued"
        assert "открыто окно" in pub.history[0]["message"]

        pub.publish = AsyncMock(side_effect=RuntimeError("test"))
        try:
            await pub.process(picked)
        except RuntimeError:
            pass
        assert not pub.busy and store.queue_row(1)["status"] == "review"
        assert not pub.pick()[0]

        expect_raises(PanelError, lambda: store.edit_item(1, "", "queued", ""))
        store.edit_item(1, "", "queued", "", confirmed_retry=True)
        store.claim_publication(1)
        expect_raises(PanelError, lambda: store.delete_queue_item(1))
        store.set_autopilot_enabled(True)
        reopened = Store(work)
        assert reopened.queue_row(1)["status"] == "publishing"
        reopened.recover_interrupted_publications()
        assert reopened.queue_row(1)["status"] == "review"
        assert AutoPublisher(reopened, sessions).enabled
        reopened.set_autopilot_enabled(False)
        assert not AutoPublisher(Store(work), sessions).enabled

        store.edit_item(1, "", "queued", "", confirmed_retry=True)
        pub.publish = AsyncMock(return_value=("published", ""))
        await pub.publish_now(1)
        assert store.queue_row(1)["status"] == "published"
        try:
            await pub.publish_now(1)
        except PanelError as error:
            assert error.status == 409
        else:
            raise AssertionError("повторная отправка опубликованной записи разрешена")
        pub.publish.assert_awaited_once()

asyncio.run(queue_recovery_cases())
ok("queue: занятая сессия, ошибка, восстановление, защита от дублей и настройка автопилота")


async def parallel_publication_cases():
    with tempfile.TemporaryDirectory() as work:
        store = Store(work)
        accounts = []
        for i, username in enumerate(("same_account", "SAME_ACCOUNT", "other_account", "third_account"), 1):
            account_id = store.add_account()
            store.set_session(account_id, f"{i:032x}", "connected", username)
            source = store.root / f"{i}.mp4"
            data = bytes([i])
            source.write_bytes(data)
            store.import_video(source, (hashlib.sha256(data).hexdigest(), f"{i}.mp4", 1, 1, 1, 1), [account_id], "")
            accounts.append(account_id)

        publisher = AutoPublisher(store, Sessions(store), parallelism=2)
        picked, _ = publisher.pick_batch(publisher.parallelism)
        assert [item["account_id"] for item, _ in picked] == [accounts[0], accounts[2]]
        started = set()
        both_started = asyncio.Event()
        release = asyncio.Event()

        async def hold(item, account, path):
            started.add(account["username"].lower())
            if len(started) == 2:
                both_started.set()
            await release.wait()
            return "published", ""

        publisher.publish = hold
        task = asyncio.create_task(publisher.process_batch(picked))
        try:
            await asyncio.wait_for(both_started.wait(), 2)
            assert len(publisher.active) == 2
            assert store.queue_row(1)["status"] == store.queue_row(3)["status"] == "publishing"
            assert store.queue_row(2)["status"] == "queued"
            remaining, _ = publisher.pick_batch(3)
            assert [item["account_id"] for item, _ in remaining] == [accounts[3]]
            try:
                await publisher.publish_now(2)
            except PanelError as error:
                assert error.status == 409
            else:
                raise AssertionError("Another session opened a concurrent publication on the same account")
        finally:
            release.set()
            assert await asyncio.wait_for(task, 2) == 2
        assert not publisher.active and not publisher.active_accounts
        assert publisher.posted_today(store.account(accounts[1])) == 1
        assert store.queue_row(1)["status"] == store.queue_row(3)["status"] == "published"

        picked, _ = publisher.pick_batch(2)
        started.clear()
        both_started.clear()
        release.clear()
        task = asyncio.create_task(publisher.process_batch(picked))
        await asyncio.wait_for(both_started.wait(), 2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert not publisher.active and not publisher.active_accounts
        assert store.queue_row(2)["status"] == store.queue_row(4)["status"] == "review"


asyncio.run(parallel_publication_cases())
ok("publisher: параллельные аккаунты, защита повторного входа и отмена группы")


def fixture_video(store, number, account):
    source = store.root / "source.mp4"
    content = bytes([number])
    source.write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()
    store.import_video(source, (digest, f"{number}.mp4", 1, 1, 1, 1), [account], "")
    return digest


async def dispatch_and_limits():
    with tempfile.TemporaryDirectory() as work:
        store = Store(work)
        sessions = Sessions(store)
        for number in range(1, 5):
            account_id = store.add_account()
            store.set_session(account_id, f"{number:032x}", "connected", f"fixture_{number}")
            fixture_video(store, number, account_id)
        publisher = AutoPublisher(store, sessions, parallelism=2)

        def needs_window_closed(profile):
            if int(profile, 16) < 4:
                raise PanelError("Открыто окно", 409)

        with patch.object(sessions, "require_manual_closed", side_effect=needs_window_closed):
            batch, _ = publisher.pick_batch(2)
            assert [item["account_id"] for item, _ in batch] == [4]
        dispatched = set()
        for _ in range(2):
            batch, _ = publisher.pick_batch(2)
            dispatched.update(item["account_id"] for item, _ in batch)
        assert dispatched == {1, 2, 3, 4}

        store.set_queue_status(1, "skipped")
        publisher.publish = AsyncMock(side_effect=PanelError("Ошибка до отправки", 502))
        try:
            await publisher.publish_now(1)
        except PanelError:
            pass
        else:
            raise AssertionError("Ожидался отказ")
        assert store.queue_row(1)["status"] == "skipped"
        publisher.publish = AsyncMock(return_value=("published", ""))
        await publisher.publish_now(1)
        for i in range(DAILY_LIMIT - 1):
            fixture_video(store, 10 + i, 1)
            item = next(row for row in store.queue("queued", 1))
            await publisher.process((item, store.account(1)))
        restarted = AutoPublisher(Store(work), sessions)
        assert restarted.posted_today(store.account(1)) == DAILY_LIMIT
        fixture_video(store, 20, 1)
        assert all(item["account_id"] != 1 for item, _ in restarted.pick_batch(3)[0])
        try:
            await restarted.publish_now(store.queue("queued", 1)[0]["id"])
        except PanelError as error:
            assert "лимит" in str(error)
        else:
            raise AssertionError("Ручной режим проигнорировал сохранённый лимит")


asyncio.run(dispatch_and_limits())
ok("publisher: свободный аккаунт, пропущенная запись, лимит после перезапуска")


async def independent_profile_waits():
    with tempfile.TemporaryDirectory() as work:
        store = Store(work)
        sessions = Sessions(store)
        pub = AutoPublisher(store, sessions, parallelism=2)
        for i in range(1, 4):
            account_id = store.add_account()
            store.set_session(account_id, f"{i:032x}", "connected", f"fixture_{i}")
            fixture_video(store, i, account_id)
        active_profile = store.account(1)["profile_id"]
        visible_context = object()
        sessions.contexts[active_profile] = visible_context
        sessions.interactive_profiles.add(active_profile)
        try:
            await sessions.context(active_profile, headless=True)
        except PanelError as error:
            assert error.status == 409 and "Playwright" in str(error)
        else:
            raise AssertionError("Публикация получила открытый пользовательский профиль")
        try:
            await pub.publish_now(1)
        except PanelError as error:
            assert error.status == 409 and "Playwright" in str(error)
        else:
            raise AssertionError("Принудительная отправка прошла для занятого профиля")
        assert sessions.contexts[active_profile] is visible_context
        assert store.queue_row(1)["status"] == "queued"
        selected, _ = pub.pick_batch(2)
        assert [item["id"] for item, _ in selected] == [2, 3]
        assert "Сессия 1" in pub.history[0]["message"]

        page = types.SimpleNamespace(goto=AsyncMock(return_value=types.SimpleNamespace(
            status=429, headers={"retry-after": "240"},
        )))
        async def submit(item, _account, _path):
            if item["id"] == 2:
                await sessions.navigate(page, "https://www.tiktok.com/tiktokstudio/upload")
            return "published", ""

        pub.publish = submit
        assert await pub.process_batch(selected) == 2
        assert store.queue_row(3)["status"] == "published"
        deferred = store.queue_row(2)
        assert deferred["status"] == "queued" and "HTTP 429" in deferred["note"]
        assert "240 сек" in deferred["note"] and 0 < pub.retry_delay(store.account(2)) <= 240
        assert 2 not in pub.failures
        assert not pub.pick_batch(2)[0]
        sessions.forget(active_profile, visible_context)
        selected, _ = pub.pick_batch(2)
        assert [item["id"] for item, _ in selected] == [1]
        assert TikTokNavigationError(503).temporary and TikTokNavigationError(403).temporary


asyncio.run(independent_profile_waits())
ok("publisher: открытое окно Playwright и HTTP 429 задерживают только свою сессию")


async def reload_after_forbidden():
    url = "https://www.tiktok.com/tiktokstudio/upload"

    def response(status, address=url, method="GET"):
        return types.SimpleNamespace(
            status=status, url=address, headers={}, request=types.SimpleNamespace(method=method),
        )

    page = types.SimpleNamespace(goto=AsyncMock(return_value=response(403)), reload=AsyncMock(return_value=response(200)))
    await Sessions.navigate(page, url)
    page.reload.assert_awaited_once()

    for denied, should_reload in ((response(403), True), (response(403, method="POST"), False),
                                  (response(403, "https://example.test/"), False), (response(429), False)):
        page.goto = AsyncMock(return_value=denied)
        page.reload = AsyncMock(return_value=response(403))
        try:
            await Sessions.navigate(page, url)
        except TikTokNavigationError as error:
            assert error.http_status == denied.status
        else:
            raise AssertionError("Ожидался отказ при открытии страницы")
        assert page.reload.await_count == int(should_reload)

    page.goto = AsyncMock(side_effect=[response(404), response(403)])
    page.reload = AsyncMock(return_value=response(200))
    await Sessions.navigate(page, url, fallback="https://www.tiktok.com/upload")
    assert page.goto.await_count == 2
    page.reload.assert_awaited_once()


asyncio.run(reload_after_forbidden())
ok("navigation: одно обновление TikTok после HTTP 403")


with tempfile.TemporaryDirectory() as work:
    store = Store(work)
    aid = store.add_account()
    digest = fixture_video(store, 1, aid)
    _, path = store.video(digest)
    path.write_bytes(b"\x02")
    assert expect_raises(PanelError, lambda: store.video(digest)).status == 410
    fixture_video(store, 1, aid)
    assert store.video(digest)[1].read_bytes() == b"\x01"
    assert store.delete_queue_item(1) == (digest, True)
    fixture_video(store, 1, aid)
    assert not store.drop_video(digest)
    assert store.video(digest)[1].is_file()
ok("store: контроль SHA-256, восстановление и повторное добавление перед удалением")

print(f"\nВСЕ ТЕСТЫ ПРОЙДЕНЫ: {len(PASS)} групп")
