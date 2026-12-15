"""Optional, size-bounded Mini App avatar cache, independent of the bridge state DB."""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path

log = logging.getLogger(__name__)


class AvatarDiskCache:
    def __init__(self, directory: Path, max_mb: int):
        self.path = directory / "avatars.sqlite3"
        self.limit = max_mb * 1024 * 1024
        self.lock = threading.Lock()
        self.retry_after = 0.0

    @staticmethod
    def key(account: str, uid: str) -> str:
        return hashlib.sha256(json.dumps([account, uid]).encode()).hexdigest()

    @contextmanager
    def _open(self):
        # Only called via asyncio.to_thread. Independent connections also allow clean restarts.
        with self.lock:
            if time.monotonic() < self.retry_after:
                yield None
                return
            entered = False
            try:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
                    db.execute("PRAGMA auto_vacuum=FULL")
                    page = db.execute("PRAGMA page_size").fetchone()[0]
                    db.execute(f"PRAGMA max_page_count={self.limit // page}")
                    db.execute("""CREATE TABLE IF NOT EXISTS avatars (
                        key TEXT PRIMARY KEY, image BLOB, mime TEXT, expires REAL, used REAL
                    )""")
                    db.execute("CREATE INDEX IF NOT EXISTS expiry ON avatars(expires)")
                    db.execute("CREATE INDEX IF NOT EXISTS recent ON avatars(used)")
                    entered = True
                    yield db
            except (OSError, sqlite3.Error):
                self.retry_after = time.monotonic() + 60
                log.warning("Avatar disk cache unavailable, using memory for 60 seconds", exc_info=True)
                # Opening the DB can fail before the caller has entered the context.
                if not entered:
                    yield None

    def get(self, key: str):
        with self._open() as db:
            if db is None:
                return None
            now = time.time()
            row = db.execute("SELECT image,mime,expires FROM avatars WHERE key=?", (key,)).fetchone()
            if row and row[2] > now:
                db.execute("UPDATE avatars SET used=? WHERE key=?", (now, key))
                return row
            if row:
                db.execute("DELETE FROM avatars WHERE key=?", (key,))
        return None

    def put(self, key: str, image: bytes | None, mime: str | None, ttl: int):
        size = len(image or b"")
        if size > self.limit // 2:
            return
        with self._open() as db:
            if db is None:
                return
            now = time.time()
            db.execute("DELETE FROM avatars WHERE expires<=? OR key=?", (now, key))
            page = db.execute("PRAGMA page_size").fetchone()[0]
            # Leave room for page splits in the table and indexes. SQLite enforces the hard cap.
            while True:
                pages = db.execute("PRAGMA page_count").fetchone()[0]
                free = db.execute("PRAGMA freelist_count").fetchone()[0]
                if (pages - free + 12) * page + size <= self.limit:
                    break
                if not db.execute("""DELETE FROM avatars WHERE rowid IN
                                     (SELECT rowid FROM avatars ORDER BY used LIMIT 8)""").rowcount:
                    break
            db.execute("INSERT INTO avatars VALUES(?,?,?,?,?)", (key, image, mime, now + ttl, now))
