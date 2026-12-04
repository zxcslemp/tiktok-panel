import hashlib
import os
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path


class PanelError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


ACCOUNT_COLUMNS = """
    id INTEGER PRIMARY KEY,
    username TEXT,
    label TEXT NOT NULL DEFAULT '',
    archived INTEGER NOT NULL DEFAULT 0,
    profile_id TEXT UNIQUE,
    session_status TEXT NOT NULL DEFAULT 'disconnected',
    checked_at TEXT
"""

QUEUE_COLUMNS = """
    id INTEGER PRIMARY KEY,
    video_id TEXT NOT NULL REFERENCES videos(id),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    caption TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK(status IN ('queued', 'publishing', 'published', 'skipped', 'review')),
    note TEXT NOT NULL DEFAULT '',
    post_url TEXT NOT NULL DEFAULT '',
    UNIQUE(video_id, account_id)
"""

REVIEW_AFTER_RESTART = "Публикация прервалась. Проверьте TikTok Studio, прежде чем вернуть запись в очередь."


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.media = self.root / "media"
        self.verified_media = {}
        self.profiles = self.root / "profiles"
        for path in (self.media, self.profiles):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.database = self.root / "panel.sqlite3"
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(f"""
                CREATE TABLE IF NOT EXISTS accounts ({ACCOUNT_COLUMNS});
                CREATE TABLE IF NOT EXISTS videos (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    duration REAL NOT NULL,
                    width INTEGER NOT NULL,
                    height INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS account_proxies (
                    account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
                    server TEXT NOT NULL,
                    credentials BLOB
                );
                CREATE TABLE IF NOT EXISTS queue ({QUEUE_COLUMNS});
                CREATE TABLE IF NOT EXISTS panel_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS publication_totals (
                    account_key TEXT NOT NULL,
                    day TEXT NOT NULL,
                    total INTEGER NOT NULL,
                    PRIMARY KEY (account_key, day)
                );
            """)
            self.migrate_queue(db)
            self.migrate_optional_username(db)

    @contextmanager
    def exclusive_panel(self):
        with (self.root / ".panel.lock").open("a+b") as lock:
            lock.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise RuntimeError("Эту папку данных уже использует другая панель.") from None
            yield

    @staticmethod
    def migrate_queue(db):
        """Переносит старую очередь на схему с отдельным статусом проверки."""
        db.execute("PRAGMA foreign_keys=OFF")
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                schema = db.execute("SELECT sql FROM sqlite_master WHERE name='queue'").fetchone()["sql"]
                if "'review'" not in schema:
                    columns = {row["name"] for row in db.execute("PRAGMA table_info(queue)")}
                    note = "note" if "note" in columns else "''"
                    db.execute(f"CREATE TABLE queue_migration ({QUEUE_COLUMNS})")
                    db.execute(
                        f"""INSERT INTO queue_migration (id, video_id, account_id, caption, status, note, post_url)
                            SELECT id, video_id, account_id, caption, status, {note}, post_url FROM queue"""
                    )
                    db.execute("DROP TABLE queue")
                    db.execute("ALTER TABLE queue_migration RENAME TO queue")
                if db.execute("PRAGMA foreign_key_check").fetchone():
                    raise sqlite3.IntegrityError("Queue migration would break database references")
        finally:
            db.execute("PRAGMA foreign_keys=ON")

    def recover_interrupted_publications(self):
        with self.connect() as db:
            db.execute(
                "UPDATE queue SET status='review', note=? WHERE status='publishing'",
                (REVIEW_AFTER_RESTART,),
            )

    @staticmethod
    def migrate_optional_username(db):
        db.execute("PRAGMA foreign_keys=OFF")
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                if not any(row["name"] == "username" and row["notnull"] for row in db.execute("PRAGMA table_info(accounts)")):
                    return
                db.execute(f"CREATE TABLE accounts_with_optional_username ({ACCOUNT_COLUMNS})")
                fields = "id, username, label, archived, profile_id, session_status, checked_at"
                db.execute(
                    f"INSERT INTO accounts_with_optional_username ({fields}) SELECT {fields} FROM accounts"
                )
                db.execute("DROP TABLE accounts")
                db.execute("ALTER TABLE accounts_with_optional_username RENAME TO accounts")
                if db.execute("PRAGMA foreign_key_check").fetchone():
                    raise sqlite3.IntegrityError("Account migration would break database references")
        finally:
            db.execute("PRAGMA foreign_keys=ON")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.database, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def accounts(self):
        with self.connect() as db:
            return db.execute("""
                SELECT a.*, p.server AS proxy_server, p.credentials IS NOT NULL AS proxy_authenticated
                FROM accounts a LEFT JOIN account_proxies p ON p.account_id=a.id
                ORDER BY a.archived, a.id
            """).fetchall()

    def account(self, account_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        if row is None:
            raise PanelError("Аккаунт не найден.", 404)
        return row

    def add_account(self):
        with self.connect() as db:
            return db.execute("INSERT INTO accounts DEFAULT VALUES").lastrowid

    def archive(self, account_id, archived):
        self.account(account_id)
        with self.connect() as db:
            db.execute("UPDATE accounts SET archived=? WHERE id=?", (archived, account_id))

    def set_session(self, account_id, profile_id, status, username=None):
        with self.connect() as db:
            db.execute(
                """UPDATE accounts SET profile_id=?, session_status=?, checked_at=CURRENT_TIMESTAMP,
                   username=COALESCE(?, username) WHERE id=?""",
                (profile_id, status, username, account_id),
            )

    def proxy(self, account_id):
        with self.connect() as db:
            return db.execute(
                "SELECT server, credentials FROM account_proxies WHERE account_id=?", (account_id,)
            ).fetchone()

    def set_proxy(self, account_id, server, credentials):
        with self.connect() as db:
            if server:
                db.execute(
                    """INSERT INTO account_proxies VALUES (?, ?, ?)
                       ON CONFLICT(account_id) DO UPDATE SET
                           server=excluded.server, credentials=excluded.credentials""",
                    (account_id, server, credentials),
                )
            else:
                db.execute("DELETE FROM account_proxies WHERE account_id=?", (account_id,))
            db.execute(
                """UPDATE accounts SET session_status='unchecked', checked_at=NULL
                   WHERE id=? AND profile_id IS NOT NULL""",
                (account_id,),
            )

    def import_video(self, temporary, details, account_ids, caption):
        digest, _, size, *_ = details
        target = self.media / f"{digest}.mp4"
        account_ids = tuple(dict.fromkeys(account_ids))
        if not account_ids:
            raise PanelError("Выберите хотя бы один аккаунт.")
        try:
            existing_stat = target.stat()
        except FileNotFoundError:
            existing_stat = None
        verified = self.media_matches(target, size, digest)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            slots = ",".join("?" for _ in account_ids)
            existing = db.execute(
                f"SELECT count(*) FROM accounts WHERE archived=0 AND id IN ({slots})",
                account_ids,
            ).fetchone()[0]
            if existing != len(account_ids):
                raise PanelError("Выберите действующие аккаунты.")
            video_inserted = db.execute(
                """INSERT INTO videos (id, name, size, duration, width, height)
                   VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING""",
                details,
            ).rowcount
            added = 0
            for account in account_ids:
                added += db.execute(
                    """INSERT INTO queue(video_id, account_id, caption)
                       VALUES (?, ?, ?) ON CONFLICT(video_id, account_id) DO NOTHING""",
                    (digest, account, caption),
                ).rowcount
            try:
                try:
                    current_stat = target.stat()
                except FileNotFoundError:
                    current_stat = None
                replaced = not (verified and existing_stat == current_stat)
                if replaced:
                    os.replace(temporary, target)
                    self.verified_media.pop(digest, None)
            except OSError:
                raise PanelError("Не удалось сохранить видео. Закройте файл, проверьте свободное место и повторите.", 503) from None
            try:
                db.commit()
            except sqlite3.Error:
                # Only discard a new file while the failed transaction still holds its write lock.
                if replaced and video_inserted and db.in_transaction:
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise
        return added

    def media_matches(self, path, size, digest):
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                return False
            signature = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            if self.verified_media.get(digest) == signature:
                return True
            checksum = hashlib.sha256()
            with path.open("rb") as media_file:
                while block := media_file.read(1024 * 1024):
                    checksum.update(block)
            updated = path.lstat()
        except OSError:
            return False
        if checksum.hexdigest() != digest or signature != (
            updated.st_ino, updated.st_size, updated.st_mtime_ns, updated.st_ctime_ns
        ):
            return False
        self.verified_media[digest] = signature
        return True

    def queue(self, status="", account_id=0):
        with self.connect() as db:
            return db.execute(
                """SELECT q.*, v.name, v.duration, v.width, v.height, v.size,
                          a.username, a.label
                   FROM queue q JOIN videos v ON v.id=q.video_id
                   JOIN accounts a ON a.id=q.account_id
                   WHERE (?='' OR q.status=?) AND (?=0 OR q.account_id=?)
                   ORDER BY q.id""",
                (status, status, account_id, account_id),
            ).fetchall()

    def queue_counts(self):
        with self.connect() as db:
            return dict(db.execute("SELECT status, COUNT(*) FROM queue GROUP BY status"))

    def autopilot_enabled(self):
        return self.panel_setting("autopilot_enabled", "0") == "1"

    def set_autopilot_enabled(self, enabled):
        self.set_panel_setting("autopilot_enabled", "1" if enabled else "0")

    def panel_setting(self, key, default):
        with self.connect() as db:
            row = db.execute("SELECT value FROM panel_settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_panel_setting(self, key, value):
        with self.connect() as db:
            db.execute(
                """INSERT INTO panel_settings VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (key, value),
            )

    def claim_publication(self, item, *, manual=False, caption=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM queue WHERE id=?", (item,)).fetchone()
            if row is None:
                raise PanelError("Запись не найдена.", 404)
            original_status = row["status"]
            if original_status != "queued" and not (manual and original_status == "skipped"):
                raise PanelError("Отправка недоступна для текущего статуса записи.", 409)
            duplicate = db.execute(
                """SELECT 1 FROM queue q JOIN accounts a ON a.id=q.account_id
                   JOIN queue current ON current.id=? JOIN accounts b ON b.id=current.account_id
                   WHERE q.id<>current.id AND q.video_id=current.video_id
                     AND q.status IN ('published', 'review', 'publishing')
                     AND a.username IS NOT NULL AND lower(a.username)=lower(b.username)""",
                (item,),
            ).fetchone()
            if duplicate:
                message = "Этот ролик уже отправлен в тот же аккаунт или ожидает проверки в другой сессии."
                db.execute("UPDATE queue SET status='skipped', note=? WHERE id=?", (message, item))
                db.commit()
                raise PanelError(message, 409)
            db.execute("UPDATE queue SET status='publishing', note='', caption=COALESCE(?, caption) WHERE id=?", (caption, item))
        return {**self.queue_row(item), "original_status": original_status}

    def publications_on(self, day):
        with self.connect() as db:
            return dict(db.execute("SELECT account_key, total FROM publication_totals WHERE day=?", (day,)))

    def record_publication(self, item, caption, post_url, account_key, day):
        with self.connect() as db:
            changed = db.execute(
                """UPDATE queue SET caption=?, status='published', post_url=?, note=''
                   WHERE id=? AND status='publishing'""", (caption, post_url, item),
            ).rowcount
            if not changed:
                raise PanelError("Не удалось сохранить результат публикации.", 409)
            db.execute(
                """INSERT INTO publication_totals (account_key, day, total) VALUES (?, ?, 1)
                   ON CONFLICT(account_key, day) DO UPDATE SET total=total + 1""", (account_key, day),
            )

    def edit_item(self, item, caption, status, post_url, confirmed_retry=False):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status, note FROM queue WHERE id=?", (item,)).fetchone()
            if row is None:
                raise PanelError("Запись не найдена.", 404)
            if row["status"] == "publishing":
                raise PanelError("Дождитесь завершения публикации.", 409)
            if status == "queued" and row["status"] in {"review", "published"} and not confirmed_retry:
                raise PanelError("Проверьте публикацию в TikTok и подтвердите возврат в очередь.", 409)
            note = row["note"] if status == "review" else ""
            db.execute(
                "UPDATE queue SET caption=?, status=?, post_url=?, note=? WHERE id=?",
                (caption, status, post_url, note, item),
            )
        return note

    def update_item(self, item, caption, status, post_url, note=""):
        with self.connect() as db:
            if not db.execute(
                "UPDATE queue SET caption=?, status=?, post_url=?, note=? WHERE id=?",
                (caption, status, post_url, note, item),
            ).rowcount:
                raise PanelError("Запись не найдена.", 404)

    def set_queue_status(self, item, status, note=None):
        with self.connect() as db:
            if not db.execute(
                "UPDATE queue SET status=?, note=COALESCE(?, note) WHERE id=?",
                (status, note, item),
            ).rowcount:
                raise PanelError("Запись не найдена.", 404)

    def mark_publication_review(self, item, message):
        with self.connect() as db:
            return bool(db.execute(
                "UPDATE queue SET status='review', note=? WHERE id=? AND status='publishing'",
                (message, item),
            ).rowcount)

    def queue_row(self, item):
        with self.connect() as db:
            row = db.execute(
                """SELECT q.*, v.name, v.duration, v.width, v.height, v.size,
                          a.username, a.label
                   FROM queue q JOIN videos v ON v.id=q.video_id
                   JOIN accounts a ON a.id=q.account_id
                   WHERE q.id=?""",
                (item,),
            ).fetchone()
        if row is None:
            raise PanelError("Запись не найдена.", 404)
        return row

    def delete_queue_item(self, item):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT video_id, status FROM queue WHERE id=?", (item,)).fetchone()
            if row is None:
                raise PanelError("Запись не найдена.", 404)
            if row["status"] == "publishing":
                raise PanelError("Дождитесь завершения публикации.", 409)
            db.execute("DELETE FROM queue WHERE id=?", (item,))
            remaining = db.execute(
                "SELECT count(*) FROM queue WHERE video_id=?", (row["video_id"],)
            ).fetchone()[0]
        return row["video_id"], remaining == 0

    def drop_video(self, video_id):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            orphan = db.execute(
                """SELECT 1 FROM videos WHERE id=?
                   AND NOT EXISTS (SELECT 1 FROM queue WHERE video_id=videos.id)""", (video_id,),
            ).fetchone()
            if orphan is None:
                return False
            try:
                (self.media / f"{video_id}.mp4").unlink(missing_ok=True)
            except OSError:
                return False
            db.execute("DELETE FROM videos WHERE id=?", (video_id,))
            self.verified_media.pop(video_id, None)
            return True

    def delete_account(self, account_id):
        """Удаляет аккаунт вместе с очередью и прокси. Возвращает profile_id до удаления."""
        with self.connect() as db:
            row = db.execute("SELECT profile_id FROM accounts WHERE id=?", (account_id,)).fetchone()
            if row is None:
                raise PanelError("Аккаунт не найден.", 404)
            db.execute("DELETE FROM queue WHERE account_id=?", (account_id,))
            db.execute("DELETE FROM account_proxies WHERE account_id=?", (account_id,))
            db.execute("DELETE FROM accounts WHERE id=?", (account_id,))
        return row["profile_id"]

    def purge_orphan_videos(self):
        """Стирает видео без ссылок из очереди. Возвращает количество удалённых."""
        with self.connect() as db:
            rows = db.execute(
                """SELECT v.id FROM videos v
                   LEFT JOIN queue q ON q.video_id=v.id WHERE q.video_id IS NULL"""
            ).fetchall()
        return sum(self.drop_video(row["id"]) for row in rows)

    def video(self, video_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM videos WHERE id=?", (video_id,)).fetchone()
        if row is None:
            raise PanelError("Видео не найдено.", 404)
        path = self.media / f"{video_id}.mp4"
        if not self.media_matches(path, row["size"], video_id):
            raise PanelError("Файл видео отсутствует или повреждён. Загрузите тот же файл повторно.", 410)
        return row, path
