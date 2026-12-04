# -*- coding: utf-8 -*-
import asyncio
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sessions import Sessions  # noqa: E402
from store import PanelError, Store  # noqa: E402

tmp = tempfile.mkdtemp()
st = Store(tmp)


def make_profile(pid, with_session):
    d = Path(st.profiles) / pid
    (d / "Default" / "Network").mkdir(parents=True)
    con = sqlite3.connect(d / "Default" / "Network" / "Cookies")
    con.execute("CREATE TABLE cookies(host_key TEXT, name TEXT)")
    rows = [(".tiktok.com", "sessionid"), (".tiktok.com", "msToken")] if with_session else [("google.com", "NID")]
    con.executemany("INSERT INTO cookies VALUES (?,?)", rows)
    con.commit()
    con.close()


make_profile("a" * 32, True)
make_profile("b" * 32, False)
acc = st.add_account()
st.set_session(acc, "b" * 32, "connected")

s = Sessions(st)
assert s.find_session_cookie("b" * 32) == 0
assert s.find_session_cookie("a" * 32) == 1, "живой sessionid"
assert s.find_session_cookie("c" * 32) == 0  # несуществующий -> 0 без ошибок

msg = asyncio.run(s.adopt_profile(acc))
assert msg.startswith("Аккаунт перепривязан к профилю a"), msg
row = st.account(acc)
assert row["profile_id"] == "a" * 32 and row["session_status"] == "unchecked"

# все живые профили заняты другими аккаунтами, свой — пустой -> adopt отказывает
st.set_session(acc, "b" * 32, "login")
make_profile("c" * 32, True)
acc2 = st.add_account()
st.set_session(acc2, "c" * 32, "connected")
acc3 = st.add_account()
st.set_session(acc3, "a" * 32, "connected")
try:
    asyncio.run(s.adopt_profile(acc))
    raise SystemExit("должен был отказать: прочие живые профили заняты")
except PanelError as error:
    assert "не найдено" in str(error), error

print("ADOPT/COOKIE UNIT OK")
