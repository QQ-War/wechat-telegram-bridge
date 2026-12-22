"""SQLite state: event cursor, WeChat thread <-> Telegram group or forum topic, message id mapping."""
from __future__ import annotations

import contextlib
import json
import secrets
import sqlite3
import time
from pathlib import Path

SENT_MAX_ROWS = 5_000
MSGMAP_MAX_ROWS = 100_000
ARTICLES_MAX_ROWS = 20_000
HISTORIES_MAX_ROWS = 20_000
RED_PACKETS_MAX_ROWS = 5_000
MOMENT_NOTICES_MAX_ROWS = 2_000
PRUNE_EVERY_WRITES = 200

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS threads (
    wx_thread  TEXT PRIMARY KEY,
    tg_chat    INTEGER NOT NULL UNIQUE,
    title      TEXT,
    created_at INTEGER NOT NULL
);
-- Topics mode: WeChat thread <-> topic in a forum supergroup (or an on-demand standalone group
-- with tg_topic = 0), kept apart from `threads`, so switching modes keeps both sets of bindings.
-- tg_topic = id of the topic's first message, or 0 for a standalone group linked in topics mode.
CREATE TABLE IF NOT EXISTS topics (
    wx_thread  TEXT PRIMARY KEY,
    tg_chat    INTEGER NOT NULL,
    tg_topic   INTEGER NOT NULL,
    title      TEXT,
    created_at INTEGER NOT NULL,
    UNIQUE (tg_chat, tg_topic)
);
-- Message ids in Telegram basic groups are per account: the same message has one id for the bot
-- and another for your account. side = 'bot' (ids the bot uses, e.g. for reply_to) or
-- 'user' (ids your account sees, e.g. the message you replied to).
DROP TABLE IF EXISTS messages;
CREATE TABLE IF NOT EXISTS msgmap (
    tg_chat   INTEGER NOT NULL,
    side      TEXT NOT NULL,
    tg_msg    INTEGER NOT NULL,
    wx_thread TEXT NOT NULL,
    wx_msg    TEXT,
    wx_server TEXT,
    PRIMARY KEY (tg_chat, side, tg_msg)
);
CREATE TABLE IF NOT EXISTS sent (
    wx_thread TEXT NOT NULL,
    wx_server TEXT NOT NULL,
    PRIMARY KEY (wx_thread, wx_server)
);
-- Official Account articles opened through the reader Mini App: id is the start parameter in the card button.
CREATE TABLE IF NOT EXISTS articles (
    id         TEXT PRIMARY KEY,
    url        TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL
);
-- Persistent cache of fetched & sanitized Official Account articles (LRU by accessed_at).
CREATE TABLE IF NOT EXISTS article_cache (
    url         TEXT PRIMARY KEY,
    final_url   TEXT NOT NULL,
    title       TEXT NOT NULL,
    account     TEXT NOT NULL DEFAULT '',
    author      TEXT NOT NULL DEFAULT '',
    published   INTEGER NOT NULL DEFAULT 0,
    cover       TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    content     TEXT NOT NULL DEFAULT '',
    fetched_at  INTEGER NOT NULL,
    accessed_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS article_cache_accessed ON article_cache (accessed_at);
-- Combined chat-history records (`49/19`, `49/40`) opened through the Mini App viewer (`?startapp=h_<id>`).
CREATE TABLE IF NOT EXISTS chat_histories (
    id          TEXT PRIMARY KEY,
    wx_msg      TEXT NOT NULL UNIQUE,
    wx_thread   TEXT NOT NULL,
    wx_server   TEXT NOT NULL DEFAULT '',
    source_json TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_histories_server ON chat_histories (wx_thread, wx_server);
-- Ordinary WeChat red packets (`49/2001`, `sceneid=1002`) opened via inline callbacks or Mini App (`?startapp=p_<id>`).
CREATE TABLE IF NOT EXISTS red_packets (
    id              TEXT PRIMARY KEY,
    wx_msg          TEXT NOT NULL UNIQUE,
    wx_thread       TEXT NOT NULL,
    wx_server       TEXT NOT NULL DEFAULT '',
    claimed_cents   INTEGER NOT NULL DEFAULT 0,
    inline_msg_json TEXT NOT NULL DEFAULT '',
    created_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS red_packets_server ON red_packets (wx_thread, wx_server);
CREATE INDEX IF NOT EXISTS msgmap_wx_msg ON msgmap (wx_msg);
CREATE INDEX IF NOT EXISTS msgmap_wx_server ON msgmap (wx_thread, wx_server);
CREATE INDEX IF NOT EXISTS msgmap_chat_thread ON msgmap (tg_chat, wx_thread, tg_msg);
CREATE INDEX IF NOT EXISTS msgmap_side_tg_msg ON msgmap (side, tg_msg);
-- Metadata index for matching Telegram native Forward messages back to their source WeChat message.
CREATE TABLE IF NOT EXISTS tg_fwd_index (
    tg_chat     INTEGER NOT NULL,
    side        TEXT NOT NULL,
    tg_msg      INTEGER NOT NULL,
    tg_date     INTEGER NOT NULL,
    sender_kind TEXT NOT NULL,
    media_uid   TEXT NOT NULL DEFAULT '',
    text_hash   TEXT NOT NULL DEFAULT '',
    wx_thread   TEXT NOT NULL,
    wx_msg      TEXT,
    wx_server   TEXT,
    PRIMARY KEY (tg_chat, side, tg_msg)
);
CREATE INDEX IF NOT EXISTS tg_fwd_index_date ON tg_fwd_index (tg_date, sender_kind);
CREATE INDEX IF NOT EXISTS tg_fwd_index_media ON tg_fwd_index (media_uid, tg_date);
CREATE INDEX IF NOT EXISTS tg_fwd_index_server ON tg_fwd_index (wx_thread, wx_server);
-- Delivered Moments interaction notifications (agent-wechat >= 4.4.0 `moment_notice.committed` / `.removed`).
CREATE TABLE IF NOT EXISTS moment_notices (
    notice_id  TEXT PRIMARY KEY,
    moment_id  TEXT NOT NULL,
    comment_id TEXT NOT NULL DEFAULT '',
    tg_chat    INTEGER NOT NULL,
    tg_msg     INTEGER NOT NULL,
    tg_text    TEXT NOT NULL DEFAULT '',
    removed    INTEGER NOT NULL DEFAULT 0,
    deleted    INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS moment_notices_comment ON moment_notices (moment_id, comment_id);
-- Durable outbox of WeChat -> Telegram events waiting to be retried after transient Telegram failures.
CREATE TABLE IF NOT EXISTS tg_outbox (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_key   TEXT NOT NULL,
    kind          TEXT NOT NULL,
    dedupe_key    TEXT NOT NULL DEFAULT '',
    payload_json  TEXT NOT NULL,
    created_at    REAL NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL NOT NULL,
    last_error    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS tg_outbox_session ON tg_outbox (session_key, id);
CREATE INDEX IF NOT EXISTS tg_outbox_retry ON tg_outbox (next_retry_at, id);
CREATE INDEX IF NOT EXISTS tg_outbox_dedupe ON tg_outbox (dedupe_key) WHERE dedupe_key != '';
"""


class Store:
    def __init__(self, path: Path, *, max_sent: int = SENT_MAX_ROWS,
                 max_msgmap: int = MSGMAP_MAX_ROWS, max_articles: int = ARTICLES_MAX_ROWS,
                 max_histories: int = HISTORIES_MAX_ROWS,
                 max_red_packets: int = RED_PACKETS_MAX_ROWS,
                 max_moment_notices: int = MOMENT_NOTICES_MAX_ROWS,
                 prune_interval: int = PRUNE_EVERY_WRITES):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.execute("PRAGMA cache_size=-2048")
        self.db.execute("PRAGMA journal_size_limit=4194304")
        self.db.execute("PRAGMA temp_store=FILE")
        self.db.executescript(SCHEMA)
        mn_cols = {r[1] for r in self.db.execute("PRAGMA table_info(moment_notices)").fetchall()}
        if "deleted" not in mn_cols:
            self.db.execute("ALTER TABLE moment_notices ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0")
        rp_cols = {r[1] for r in self.db.execute("PRAGMA table_info(red_packets)").fetchall()}
        if "claimed_cents" not in rp_cols:
            self.db.execute("ALTER TABLE red_packets ADD COLUMN claimed_cents INTEGER NOT NULL DEFAULT 0")
        if "inline_msg_json" not in rp_cols:
            self.db.execute("ALTER TABLE red_packets ADD COLUMN inline_msg_json TEXT NOT NULL DEFAULT ''")
        self._cache_seq = 0
        self._closed = False
        self._max_sent = max(0, int(max_sent))
        self._max_msgmap = max(0, int(max_msgmap))
        self._max_articles = max(0, int(max_articles))
        self._max_histories = max(0, int(max_histories))
        self._max_red_packets = max(0, int(max_red_packets))
        self._max_moment_notices = max(0, int(max_moment_notices))
        self._prune_interval = max(0, int(prune_interval))
        self._write_count = 0
        # Per-table skip watermark: table -> (checked_max_rowid, checked_row_count)
        # Prevents historical rowid gaps from causing repeated full-table OFFSET scans.
        self._prune_skip: dict[str, tuple[int, int]] = {}

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.db.close()
        except Exception:
            pass

    def shrink_memory(self) -> None:
        """Release unused SQLite page-cache memory when idle and outside a transaction."""
        if self._closed or self.db.in_transaction:
            return
        try:
            self.db.execute("PRAGMA shrink_memory")
        except Exception:
            pass

    @contextlib.contextmanager
    def _tx(self):
        if self.db.in_transaction:
            yield
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        else:
            if self.db.in_transaction:
                self.db.execute("COMMIT")

    def _table_may_exceed(self, table: str, keep: int) -> bool:
        if keep <= 0:
            return False
        bounds = self.db.execute(f"SELECT MIN(rowid), MAX(rowid) FROM {table}").fetchone()
        if not bounds or bounds[0] is None:
            self._prune_skip.pop(table, None)
            return False
        min_id, max_id = int(bounds[0]), int(bounds[1])
        if max_id - min_id < keep:
            self._prune_skip.pop(table, None)
            return False
        skip = self._prune_skip.get(table)
        if skip is not None:
            checked_max_id, checked_count = skip
            if checked_count + max(0, max_id - checked_max_id) <= keep:
                return False
        return True

    def _prune_table(self, table: str, keep: int) -> int:
        if not self._table_may_exceed(table, keep):
            return 0
        row = self.db.execute(
            f"SELECT rowid FROM {table} ORDER BY rowid DESC LIMIT 1 OFFSET ?",
            (keep - 1,),
        ).fetchone()
        if not row:
            cnt_row = self.db.execute(f"SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM {table}").fetchone()
            actual_count = int(cnt_row[0]) if cnt_row else 0
            max_id = int(cnt_row[1]) if cnt_row else 0
            self._prune_skip[table] = (max_id, actual_count)
            return 0
        cur = self.db.execute(f"DELETE FROM {table} WHERE rowid < ?", (row[0],))
        deleted = max(0, cur.rowcount)
        max_row = self.db.execute(f"SELECT COALESCE(MAX(rowid), 0) FROM {table}").fetchone()
        max_id = int(max_row[0]) if max_row else 0
        self._prune_skip[table] = (max_id, keep)
        return deleted

    def prune(self, *, max_sent: int | None = None, max_msgmap: int | None = None,
              max_articles: int | None = None, max_histories: int | None = None,
              max_red_packets: int | None = None,
              max_moment_notices: int | None = None) -> dict[str, int]:
        """Trim unbounded history tables down to their latest `rowid` high-water marks."""
        limits = (
            ("sent", self._max_sent if max_sent is None else max(0, int(max_sent))),
            ("msgmap", self._max_msgmap if max_msgmap is None else max(0, int(max_msgmap))),
            ("tg_fwd_index", self._max_msgmap if max_msgmap is None else max(0, int(max_msgmap))),
            ("articles", self._max_articles if max_articles is None else max(0, int(max_articles))),
            ("chat_histories", self._max_histories if max_histories is None else max(0, int(max_histories))),
            ("red_packets", self._max_red_packets if max_red_packets is None else max(0, int(max_red_packets))),
            (
                "moment_notices",
                self._max_moment_notices if max_moment_notices is None else max(0, int(max_moment_notices)),
            ),
        )
        candidates = [(t, k) for t, k in limits if self._table_may_exceed(t, k)]
        removed = {t: 0 for t, _ in limits}
        if not candidates:
            return removed
        with self._tx():
            for table, keep in candidates:
                removed[table] = self._prune_table(table, keep)
        if any(removed.values()):
            self.shrink_memory()
        return removed

    def _maybe_prune(self) -> None:
        self._write_count += 1
        if self._prune_interval > 0 and self._write_count >= self._prune_interval:
            self._write_count = 0
            self.prune()

    # --- kv ---------------------------------------------------------------
    def get(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, value))

    # --- threads ----------------------------------------------------------
    def chat_for_thread(self, wx_thread: str) -> int | None:
        row = self.db.execute("SELECT tg_chat FROM threads WHERE wx_thread=?", (wx_thread,)).fetchone()
        return row[0] if row else None

    def thread_for_chat(self, tg_chat: int) -> str | None:
        row = self.db.execute("SELECT wx_thread FROM threads WHERE tg_chat=?", (tg_chat,)).fetchone()
        return row[0] if row else None

    def link(self, wx_thread: str, tg_chat: int, title: str) -> None:
        with self._tx():
            self.db.execute("DELETE FROM threads WHERE wx_thread=? OR tg_chat=?", (wx_thread, tg_chat))
            self.db.execute("INSERT INTO threads(wx_thread,tg_chat,title,created_at) VALUES(?,?,?,?)",
                            (wx_thread, tg_chat, title, int(time.time())))

    def unlink(self, wx_thread: str) -> None:
        self.db.execute("DELETE FROM threads WHERE wx_thread=?", (wx_thread,))

    def migrate_chat(self, old_chat: int, new_chat: int) -> None:
        with self._tx():
            self.db.execute("UPDATE threads SET tg_chat=? WHERE tg_chat=?", (new_chat, old_chat))
            self.db.execute("UPDATE topics SET tg_chat=? WHERE tg_chat=?", (new_chat, old_chat))
            self.db.execute("UPDATE msgmap SET tg_chat=? WHERE tg_chat=?", (new_chat, old_chat))
            self.db.execute("UPDATE tg_fwd_index SET tg_chat=? WHERE tg_chat=?", (new_chat, old_chat))
            self.db.execute("UPDATE moment_notices SET tg_chat=? WHERE tg_chat=?", (new_chat, old_chat))

    def linked_chats(self) -> set[int]:
        return {r[0] for r in self.db.execute("SELECT tg_chat FROM threads")}

    def list_threads(self) -> list[tuple[str, int, str, int]]:
        return list(self.db.execute(
            "SELECT wx_thread, tg_chat, COALESCE(title, ''), created_at FROM threads ORDER BY created_at DESC"
        ))

    def update_title(self, wx_thread: str, title: str) -> None:
        self.db.execute("UPDATE threads SET title=? WHERE wx_thread=?", (title, wx_thread))

    def thread_title(self, wx_thread: str) -> str | None:
        row = self.db.execute("SELECT COALESCE(title, '') FROM threads WHERE wx_thread=?", (wx_thread,)).fetchone()
        return row[0] if row else None

    # --- forum topics -----------------------------------------------------
    def topic_for_thread(self, wx_thread: str) -> tuple[int, int] | None:
        row = self.db.execute("SELECT tg_chat, tg_topic FROM topics WHERE wx_thread=?", (wx_thread,)).fetchone()
        return (row[0], row[1]) if row else None

    def thread_for_topic(self, tg_chat: int, tg_topic: int) -> str | None:
        row = self.db.execute("SELECT wx_thread FROM topics WHERE tg_chat=? AND tg_topic=?",
                              (tg_chat, tg_topic)).fetchone()
        return row[0] if row else None

    def thread_for_topic_group(self, tg_chat: int) -> str | None:
        return self.thread_for_topic(tg_chat, 0)

    def link_topic(self, wx_thread: str, tg_chat: int, tg_topic: int, title: str) -> None:
        with self._tx():
            self.db.execute("DELETE FROM topics WHERE wx_thread=? OR (tg_chat=? AND tg_topic=?)",
                            (wx_thread, tg_chat, tg_topic))
            self.db.execute("INSERT INTO topics(wx_thread,tg_chat,tg_topic,title,created_at) VALUES(?,?,?,?,?)",
                            (wx_thread, tg_chat, tg_topic, title, int(time.time())))

    def link_topic_group(self, wx_thread: str, tg_chat: int, title: str) -> None:
        self.link_topic(wx_thread, tg_chat, 0, title)

    def unlink_topic(self, wx_thread: str) -> None:
        self.db.execute("DELETE FROM topics WHERE wx_thread=?", (wx_thread,))

    def list_topics(self, tg_chat: int) -> list[tuple[str, int, str, int]]:
        return list(self.db.execute(
            "SELECT wx_thread, tg_topic, COALESCE(title, ''), created_at FROM topics WHERE tg_chat=? AND tg_topic > 0 "
            "ORDER BY created_at DESC", (tg_chat,)))

    def list_topic_groups(self) -> list[tuple[str, int, str, int]]:
        return list(self.db.execute(
            "SELECT wx_thread, tg_chat, COALESCE(title, ''), created_at FROM topics WHERE tg_topic = 0 "
            "ORDER BY created_at DESC"))

    def update_topic_title(self, wx_thread: str, title: str) -> None:
        self.db.execute("UPDATE topics SET title=? WHERE wx_thread=?", (title, wx_thread))

    def topic_title(self, wx_thread: str) -> str | None:
        row = self.db.execute("SELECT COALESCE(title, '') FROM topics WHERE wx_thread=?", (wx_thread,)).fetchone()
        return row[0] if row else None

    def link_title(
        self,
        wx_thread: str,
        *,
        topics: bool,
        forum_chat: int | None = None,
        oa_forum_chat: int | None = None,
        is_official_account: bool = False,
    ) -> str:
        """O(1) primary-key lookup of the stored Telegram title for a WeChat thread."""
        active_forums: set[int] = set()
        if topics and forum_chat:
            active_forums.add(forum_chat)
        if oa_forum_chat:
            active_forums.add(oa_forum_chat)
        if active_forums or topics:
            row = self.db.execute(
                "SELECT tg_chat, tg_topic, COALESCE(title, '') FROM topics WHERE wx_thread=?",
                (wx_thread,),
            ).fetchone()
            if row:
                tg_chat, tg_topic, title = row
                if tg_topic > 0 and tg_chat in active_forums:
                    return title
                if topics and tg_topic == 0 and tg_chat not in active_forums:
                    return title
        if not topics and not (oa_forum_chat and is_official_account):
            title = self.thread_title(wx_thread)
            if title is not None:
                return title
        return ""

    def forget_messages(self, tg_chat: int, wx_thread: str) -> None:
        """Drop message mappings of a thread in a chat (its topic was deleted: those messages are gone)."""
        self.db.execute("DELETE FROM msgmap WHERE tg_chat=? AND wx_thread=?", (tg_chat, wx_thread))

    def unmap_messages(self, tg_chat: int, tg_msgs: list[int], side: str | None = None) -> None:
        """Drop specific Telegram message mappings after their messages were deleted."""
        if not tg_msgs:
            return
        marks = ",".join("?" for _ in tg_msgs)
        if side is None:
            self.db.execute(f"DELETE FROM msgmap WHERE tg_chat=? AND tg_msg IN ({marks})", (tg_chat, *tg_msgs))
        else:
            self.db.execute(
                f"DELETE FROM msgmap WHERE tg_chat=? AND side=? AND tg_msg IN ({marks})",
                (tg_chat, side, *tg_msgs),
            )

    # --- messages ---------------------------------------------------------
    @staticmethod
    def _norm_id(value: str | int | None) -> str | None:
        if value is None:
            return None
        s = str(value).strip()
        return None if s in ("", "0") else s

    def map_message(self, tg_chat: int, side: str, tg_msg: int, wx_thread: str, wx_msg: str | None,
                    wx_server: str | None) -> None:
        wx_msg = self._norm_id(wx_msg)
        wx_server = self._norm_id(wx_server)
        self.db.execute(
            "INSERT INTO msgmap(tg_chat,side,tg_msg,wx_thread,wx_msg,wx_server) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(tg_chat,side,tg_msg) DO UPDATE SET wx_msg=COALESCE(excluded.wx_msg,wx_msg), "
            "wx_server=COALESCE(excluded.wx_server,wx_server)",
            (tg_chat, side, tg_msg, wx_thread, wx_msg, wx_server))
        self._maybe_prune()

    def wx_entry_for_tg(self, tg_chat: int, tg_msg: int, side: str = "user") -> tuple[str, str | None, str | None] | None:
        sides = ("user", "bot") if side == "user" and tg_chat < -1000000000000 else (side,)
        for s in sides:
            row = self.db.execute(
                "SELECT wx_thread, wx_msg, wx_server FROM msgmap WHERE tg_chat=? AND side=? AND tg_msg=?",
                (tg_chat, s, tg_msg)).fetchone()
            if row:
                return row[0], row[1], row[2]
        return None

    def wx_for_tg(self, tg_chat: int, tg_msg: int, side: str = "user") -> tuple[str | None, str | None] | None:
        entry = self.wx_entry_for_tg(tg_chat, tg_msg, side)
        return (entry[1], entry[2]) if entry else None

    def latest_tg_msg(self, tg_chat: int, wx_thread: str | None = None) -> int | None:
        """Latest recorded Telegram message id in `tg_chat` (optionally scoped to one WeChat thread/topic)."""
        if wx_thread is not None:
            row = self.db.execute(
                "SELECT MAX(tg_msg) FROM msgmap WHERE tg_chat=? AND wx_thread=?",
                (tg_chat, wx_thread),
            ).fetchone()
        else:
            row = self.db.execute(
                "SELECT MAX(m) FROM ("
                "  SELECT MAX(tg_msg) AS m FROM msgmap WHERE tg_chat=? AND side='bot'"
                "  UNION ALL"
                "  SELECT MAX(tg_msg) AS m FROM msgmap WHERE tg_chat=? AND side='user'"
                ")",
                (tg_chat, tg_chat),
            ).fetchone()
        return int(row[0]) if row and row[0] is not None else None

    def tg_msgs_for_wx(self, wx_thread: str, wx_msg: str | None, wx_server: str | None,
                       side: str = "bot", tg_chat: int | None = None) -> tuple[int, list[int]] | None:
        """All Telegram message IDs (ordered ascending) mapped to a WeChat message in one chat."""
        in_chat, chat_args = ("", ()) if tg_chat is None else (" AND tg_chat=?", (tg_chat,))
        for col, val in (("wx_msg", self._norm_id(wx_msg)), ("wx_server", self._norm_id(wx_server))):
            if not val:
                continue
            rows = self.db.execute(
                f"SELECT tg_chat, tg_msg FROM msgmap WHERE wx_thread=? AND {col}=? AND side=?{in_chat} "
                "ORDER BY tg_msg",
                (wx_thread, val, side, *chat_args)).fetchall()
            if rows:
                target_chat = rows[0][0]
                return target_chat, [r[1] for r in rows if r[0] == target_chat]
            if side == "bot":
                rows = self.db.execute(
                    f"SELECT tg_chat, tg_msg FROM msgmap WHERE wx_thread=? AND {col}=? AND side='user' "
                    f"AND tg_chat < -1000000000000{in_chat} ORDER BY tg_msg",
                    (wx_thread, val, *chat_args)).fetchall()
                if rows:
                    target_chat = rows[0][0]
                    return target_chat, [r[1] for r in rows if r[0] == target_chat]
        return None

    def tg_for_wx(self, wx_thread: str, wx_msg: str | None, wx_server: str | None,
                  side: str = "bot", tg_chat: int | None = None) -> tuple[int, int] | None:
        """Telegram copy of a WeChat message; `tg_chat` limits it to one chat (e.g. after switching modes)."""
        hit = self.tg_msgs_for_wx(wx_thread, wx_msg, wx_server, side=side, tg_chat=tg_chat)
        return (hit[0], hit[1][0]) if hit else None

    def add_sent(self, wx_thread: str, wx_server: str) -> None:
        wx_server = self._norm_id(wx_server)
        if not wx_server:
            return
        self.db.execute("INSERT OR IGNORE INTO sent(wx_thread,wx_server) VALUES(?,?)", (wx_thread, wx_server))
        self._maybe_prune()

    def is_sent(self, wx_thread: str, wx_server: str) -> bool:
        wx_server = self._norm_id(wx_server)
        if not wx_server:
            return False
        return self.db.execute("SELECT 1 FROM sent WHERE wx_thread=? AND wx_server=?",
                               (wx_thread, wx_server)).fetchone() is not None

    def lookup_tg_delete(self, tg_chat: int | None, tg_msg: int,
                         side: str = "user") -> tuple[int, str, str | None, str | None] | None:
        """Find (tg_chat, wx_thread, wx_msg, wx_server) for a deleted Telegram message."""
        if tg_chat is not None:
            return self.db.execute(
                "SELECT tg_chat, wx_thread, wx_msg, wx_server FROM msgmap WHERE tg_chat=? AND side=? AND tg_msg=?",
                (tg_chat, side, tg_msg)).fetchone()
        rows = self.db.execute(
            "SELECT tg_chat, wx_thread, wx_msg, wx_server FROM msgmap "
            "WHERE side=? AND tg_msg=? AND tg_chat < 0 AND tg_chat > -1000000000000",
            (side, tg_msg)).fetchall()
        return rows[0] if len(rows) == 1 else None

    def claim_echo(self, wx_thread: str, wx_server: str, wx_msg: str) -> bool:
        """True if this outgoing WeChat message is one we sent from Telegram (and links its saved id)."""
        wx_server = self._norm_id(wx_server)
        if not wx_server:
            return False
        if not self.db.execute("SELECT 1 FROM sent WHERE wx_thread=? AND wx_server=?",
                               (wx_thread, wx_server)).fetchone():
            return False
        with self._tx():
            self.db.execute("UPDATE msgmap SET wx_msg=? WHERE wx_thread=? AND wx_server=? AND wx_msg IS NULL",
                            (wx_msg, wx_thread, wx_server))
            self.db.execute("UPDATE tg_fwd_index SET wx_msg=? WHERE wx_thread=? AND wx_server=? AND wx_msg IS NULL",
                            (wx_msg, wx_thread, wx_server))
            if wx_msg:
                self.db.execute(
                    "UPDATE OR IGNORE chat_histories SET wx_msg=? WHERE wx_thread=? AND wx_server=? AND wx_msg LIKE 'srv:%'",
                    (wx_msg, wx_thread, wx_server),
                )
        return True

    def index_tg_forward(
        self,
        tg_chat: int,
        side: str,
        tg_msg: int,
        *,
        tg_date: int,
        sender_kind: str,
        media_uid: str = "",
        text_hash: str = "",
        wx_thread: str,
        wx_msg: str | None,
        wx_server: str | None,
    ) -> None:
        """Record fingerprint metadata for a bridged Telegram message so native Telegram Forwards can resolve it."""
        if tg_date <= 0 or not (media_uid or text_hash):
            return
        self.db.execute(
            "INSERT INTO tg_fwd_index("
            "tg_chat, side, tg_msg, tg_date, sender_kind, media_uid, text_hash, wx_thread, wx_msg, wx_server"
            ") VALUES(?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(tg_chat, side, tg_msg) DO UPDATE SET "
            "tg_date=excluded.tg_date, sender_kind=excluded.sender_kind, "
            "media_uid=excluded.media_uid, text_hash=excluded.text_hash, "
            "wx_thread=excluded.wx_thread, "
            "wx_msg=COALESCE(excluded.wx_msg, wx_msg), "
            "wx_server=COALESCE(excluded.wx_server, wx_server)",
            (
                tg_chat, side, tg_msg, int(tg_date), sender_kind,
                media_uid or "", text_hash or "", wx_thread,
                self._norm_id(wx_msg), self._norm_id(wx_server),
            ),
        )
        self._maybe_prune()

    def lookup_native_forward(
        self,
        *,
        tg_date: int,
        sender_kind: str,
        media_uid: str = "",
        text_hash: str = "",
    ) -> list[tuple[int, int, str, str | None, str | None]]:
        """Find bridged WeChat source message candidates `(tg_chat, tg_msg, wx_thread, wx_msg, wx_server)`."""
        if tg_date <= 0 or not (media_uid or text_hash):
            return []
        kinds = ("bot",) if sender_kind == "bot" else (("user",) if sender_kind == "user" else ("bot", "user"))
        placeholders = ",".join("?" for _ in kinds)

        def _dedup(rows: list[tuple]) -> list[tuple[int, int, str, str | None, str | None]]:
            out: list[tuple[int, int, str, str | None, str | None]] = []
            seen: set[tuple[str, str, str]] = set()
            for r in rows:
                key = (r[2], r[3] or "", r[4] or "")
                if key in seen:
                    continue
                seen.add(key)
                out.append((r[0], r[1], r[2], r[3], r[4]))
            return out

        if media_uid:
            if text_hash:
                rows = self.db.execute(
                    f"SELECT tg_chat, tg_msg, wx_thread, wx_msg, wx_server FROM tg_fwd_index "
                    f"WHERE tg_date=? AND sender_kind IN ({placeholders}) AND media_uid=? AND text_hash=? "
                    f"ORDER BY rowid DESC",
                    (int(tg_date), *kinds, media_uid, text_hash),
                ).fetchall()
                if rows:
                    return _dedup(rows)
            rows = self.db.execute(
                f"SELECT tg_chat, tg_msg, wx_thread, wx_msg, wx_server FROM tg_fwd_index "
                f"WHERE tg_date=? AND sender_kind IN ({placeholders}) AND media_uid=? "
                f"ORDER BY rowid DESC",
                (int(tg_date), *kinds, media_uid),
            ).fetchall()
            if rows:
                return _dedup(rows)
            rows = self.db.execute(
                f"SELECT tg_chat, tg_msg, wx_thread, wx_msg, wx_server FROM tg_fwd_index "
                f"WHERE tg_date BETWEEN ? AND ? AND sender_kind IN ({placeholders}) AND media_uid=? "
                f"ORDER BY rowid DESC",
                (int(tg_date) - 1, int(tg_date) + 1, *kinds, media_uid),
            ).fetchall()
            if rows:
                return _dedup(rows)
            if sender_kind == "bot":
                rows = self.db.execute(
                    f"SELECT tg_chat, tg_msg, wx_thread, wx_msg, wx_server FROM tg_fwd_index "
                    f"WHERE tg_date BETWEEN ? AND ? AND sender_kind IN ({placeholders}) AND media_uid=? "
                    f"ORDER BY rowid DESC",
                    (int(tg_date) - 5, int(tg_date) + 5, *kinds, media_uid),
                ).fetchall()
                if rows:
                    return _dedup(rows)
            # Telegram can surface a different document/photo ID across bot upload vs user copy/forward
            # (notably for freshly uploaded raw video/webm stickers). Match same timestamp + media class
            # when caption text_hash matches or when sender_kind is our own bridge bot.
            prefix = media_uid.split(":", 1)[0] if ":" in media_uid else ""
            media_like = f"{prefix}:%" if prefix in ("doc", "photo", "geo") else "%"
            if text_hash:
                rows = self.db.execute(
                    f"SELECT tg_chat, tg_msg, wx_thread, wx_msg, wx_server FROM tg_fwd_index "
                    f"WHERE tg_date=? AND sender_kind IN ({placeholders}) "
                    f"AND media_uid != '' AND media_uid LIKE ? AND text_hash=? "
                    f"ORDER BY rowid DESC",
                    (int(tg_date), *kinds, media_like, text_hash),
                ).fetchall()
                if rows:
                    return _dedup(rows)
            if sender_kind == "bot":
                rows = self.db.execute(
                    f"SELECT tg_chat, tg_msg, wx_thread, wx_msg, wx_server FROM tg_fwd_index "
                    f"WHERE tg_date=? AND sender_kind IN ({placeholders}) "
                    f"AND media_uid != '' AND media_uid LIKE ? AND text_hash=? "
                    f"ORDER BY rowid DESC",
                    (int(tg_date), *kinds, media_like, text_hash),
                ).fetchall()
                if rows:
                    return _dedup(rows)
                rows = self.db.execute(
                    f"SELECT tg_chat, tg_msg, wx_thread, wx_msg, wx_server FROM tg_fwd_index "
                    f"WHERE tg_date BETWEEN ? AND ? AND sender_kind IN ({placeholders}) "
                    f"AND media_uid != '' AND media_uid LIKE ? AND text_hash=? "
                    f"ORDER BY rowid DESC",
                    (int(tg_date) - 1, int(tg_date) + 1, *kinds, media_like, text_hash),
                ).fetchall()
                if rows:
                    return _dedup(rows)
            return []

        rows = self.db.execute(
            f"SELECT tg_chat, tg_msg, wx_thread, wx_msg, wx_server FROM tg_fwd_index "
            f"WHERE tg_date=? AND sender_kind IN ({placeholders}) AND media_uid='' AND text_hash=? "
            f"ORDER BY rowid DESC",
            (int(tg_date), *kinds, text_hash),
        ).fetchall()
        if rows:
            return _dedup(rows)
        rows = self.db.execute(
            f"SELECT tg_chat, tg_msg, wx_thread, wx_msg, wx_server FROM tg_fwd_index "
            f"WHERE tg_date BETWEEN ? AND ? AND sender_kind IN ({placeholders}) AND media_uid='' AND text_hash=? "
            f"ORDER BY rowid DESC",
            (int(tg_date) - 1, int(tg_date) + 1, *kinds, text_hash),
        ).fetchall()
        return _dedup(rows)

    def seen_wx_msg(self, wx_msg: str) -> bool:
        return self.db.execute("SELECT 1 FROM msgmap WHERE wx_msg=? LIMIT 1", (wx_msg,)).fetchone() is not None

    # --- reader articles --------------------------------------------------
    def article_id(self, url: str) -> str:
        """Stable short id for an article URL (created on first use)."""
        row = self.db.execute("SELECT id FROM articles WHERE url=?", (url,)).fetchone()
        if row:
            return row[0]
        while True:
            # [A-Za-z0-9] only: it travels in a Mini App start parameter and must not clash with call tokens
            aid = "".join(secrets.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789")
                          for _ in range(16))
            try:
                self.db.execute("INSERT INTO articles(id,url,created_at) VALUES(?,?,?)",
                                (aid, url, int(time.time())))
                self._maybe_prune()
                return aid
            except sqlite3.IntegrityError:
                row = self.db.execute("SELECT id FROM articles WHERE url=?", (url,)).fetchone()
                if row:
                    return row[0]

    def article_url(self, aid: str) -> str | None:
        row = self.db.execute("SELECT url FROM articles WHERE id=?", (aid,)).fetchone()
        return row[0] if row else None

    def _next_cache_ts(self) -> int:
        self._cache_seq = max(self._cache_seq + 1, int(time.time() * 1_000_000))
        return self._cache_seq

    def get_cached_article(self, url: str) -> dict | None:
        row = self.db.execute(
            "SELECT final_url, title, account, author, published, cover, description, content "
            "FROM article_cache WHERE url=?",
            (url,),
        ).fetchone()
        if not row:
            return None
        self.db.execute("UPDATE article_cache SET accessed_at=? WHERE url=?", (self._next_cache_ts(), url))
        return {
            "url": row[0],
            "title": row[1],
            "account": row[2],
            "author": row[3],
            "published": row[4],
            "cover": row[5],
            "description": row[6],
            "content": row[7],
        }

    def save_cached_article(self, url: str, data: dict, *, max_entries: int = 500) -> None:
        now_s = int(time.time())
        now_seq = self._next_cache_ts()
        with self._tx():
            self.db.execute(
                "INSERT INTO article_cache(url, final_url, title, account, author, published, cover, description, content, "
                "fetched_at, accessed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(url) DO UPDATE SET final_url=excluded.final_url, title=excluded.title, "
                "account=excluded.account, author=excluded.author, published=excluded.published, cover=excluded.cover, "
                "description=excluded.description, content=excluded.content, fetched_at=excluded.fetched_at, "
                "accessed_at=excluded.accessed_at",
                (
                    url,
                    data.get("url") or url,
                    data.get("title") or "",
                    data.get("account") or "",
                    data.get("author") or "",
                    int(data.get("published") or 0),
                    data.get("cover") or "",
                    data.get("description") or "",
                    data.get("content") or "",
                    now_s,
                    now_seq,
                ),
            )
            if max_entries > 0:
                self.db.execute(
                    "DELETE FROM article_cache WHERE url IN ("
                    "SELECT url FROM article_cache ORDER BY accessed_at DESC LIMIT -1 OFFSET ?)",
                    (max_entries,),
                )

    def delete_cached_article(self, url: str) -> None:
        self.db.execute("DELETE FROM article_cache WHERE url=?", (url,))

    # --- combined chat-history records (`49/19`, `49/40`) -----------------
    def _mint_history_id(self, wx_msg: str, wx_thread: str, wx_server: str = "", source_json: str = "") -> str:
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
        while True:
            hid = "".join(secrets.choice(alphabet) for _ in range(16))
            try:
                self.db.execute(
                    "INSERT INTO chat_histories(id, wx_msg, wx_thread, wx_server, source_json, created_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (hid, wx_msg, wx_thread, wx_server, source_json, int(time.time())),
                )
                self._maybe_prune()
                return hid
            except sqlite3.IntegrityError:
                row = self.db.execute("SELECT id FROM chat_histories WHERE wx_msg=?", (wx_msg,)).fetchone()
                if row:
                    return row[0]

    def find_history_id(self, wx_msg: str, wx_thread: str, wx_server: str | int | None = None) -> str | None:
        """Look up an existing chat-history ID without creating a new row."""
        row = self.db.execute("SELECT id FROM chat_histories WHERE wx_msg=?", (wx_msg,)).fetchone()
        if row:
            return row[0]
        norm_srv = self._norm_id(wx_server) or ""
        if norm_srv:
            srv_row = self.db.execute(
                "SELECT id FROM chat_histories WHERE wx_thread=? AND wx_server=? LIMIT 1",
                (wx_thread, norm_srv),
            ).fetchone()
            if srv_row:
                return srv_row[0]
        return None

    def history_id(self, wx_msg: str, wx_thread: str, wx_server: str | int | None = None) -> str:
        """Stable 16-char alphanumeric ID for a WeChat `49/19` or `49/40` message."""
        norm_srv = self._norm_id(wx_server) or ""
        row = self.db.execute("SELECT id, wx_server FROM chat_histories WHERE wx_msg=?", (wx_msg,)).fetchone()
        if row:
            if norm_srv and not row[1]:
                self.db.execute("UPDATE chat_histories SET wx_server=? WHERE id=?", (norm_srv, row[0]))
            return row[0]
        if norm_srv:
            srv_row = self.db.execute(
                "SELECT id, wx_msg FROM chat_histories WHERE wx_thread=? AND wx_server=? LIMIT 1",
                (wx_thread, norm_srv),
            ).fetchone()
            if srv_row:
                if wx_msg and not wx_msg.startswith("srv:") and srv_row[1] != wx_msg:
                    with contextlib.suppress(sqlite3.IntegrityError):
                        self.db.execute("UPDATE chat_histories SET wx_msg=? WHERE id=?", (wx_msg, srv_row[0]))
                return srv_row[0]
        return self._mint_history_id(wx_msg, wx_thread, norm_srv)

    def save_history_sources(
        self,
        wx_thread: str,
        *,
        wx_msg: str | None = None,
        wx_server: str | int | None = None,
        sources: list[dict],
    ) -> str | None:
        """Attach local source-message metadata to a combine-forwarded `49/19` record."""
        norm_msg = self._norm_id(wx_msg)
        norm_srv = self._norm_id(wx_server) or ""
        if not (norm_msg or norm_srv):
            return None
        payload = json.dumps(sources or [], ensure_ascii=False, separators=(",", ":"))
        key_msg = norm_msg or f"srv:{wx_thread}:{norm_srv}"
        hid = self.history_id(key_msg, wx_thread, norm_srv)
        self.db.execute(
            "UPDATE chat_histories SET source_json=?, wx_server=CASE WHEN ?!='' THEN ? ELSE wx_server END WHERE id=?",
            (payload, norm_srv, norm_srv, hid),
        )
        return hid

    def get_history(self, hid: str) -> dict | None:
        row = self.db.execute(
            "SELECT id, wx_msg, wx_thread, wx_server, source_json, created_at FROM chat_histories WHERE id=?",
            (hid,),
        ).fetchone()
        if not row:
            return None
        sources: list[dict] = []
        if row[4]:
            try:
                parsed = json.loads(row[4])
                if isinstance(parsed, list):
                    sources = [x for x in parsed if isinstance(x, dict)]
            except ValueError:
                sources = []
        return {
            "id": row[0],
            "wx_msg": "" if str(row[1]).startswith("srv:") else row[1],
            "wx_thread": row[2],
            "wx_server": row[3],
            "sources": sources,
            "created_at": row[5],
        }

    # --- ordinary red packets (`49/2001`, `sceneid=1002`) -----------------
    def _mint_red_packet_id(self, wx_msg: str, wx_thread: str, wx_server: str = "") -> str:
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
        while True:
            rpid = "".join(secrets.choice(alphabet) for _ in range(16))
            try:
                self.db.execute(
                    "INSERT INTO red_packets(id, wx_msg, wx_thread, wx_server, created_at) "
                    "VALUES(?,?,?,?,?)",
                    (rpid, wx_msg, wx_thread, wx_server, int(time.time())),
                )
                self._maybe_prune()
                return rpid
            except sqlite3.IntegrityError:
                row = self.db.execute("SELECT id FROM red_packets WHERE wx_msg=?", (wx_msg,)).fetchone()
                if row:
                    return row[0]

    def find_red_packet_id(self, wx_msg: str, wx_thread: str, wx_server: str | int | None = None) -> str | None:
        """Look up an existing red-packet short ID without creating a new row."""
        row = self.db.execute("SELECT id FROM red_packets WHERE wx_msg=?", (wx_msg,)).fetchone()
        if row:
            return row[0]
        norm_srv = self._norm_id(wx_server) or ""
        if norm_srv:
            srv_row = self.db.execute(
                "SELECT id FROM red_packets WHERE wx_thread=? AND wx_server=? LIMIT 1",
                (wx_thread, norm_srv),
            ).fetchone()
            if srv_row:
                return srv_row[0]
        return None

    def red_packet_id(self, wx_msg: str, wx_thread: str, wx_server: str | int | None = None) -> str:
        """Stable 16-char alphanumeric ID for an ordinary WeChat red-packet message."""
        norm_srv = self._norm_id(wx_server) or ""
        row = self.db.execute("SELECT id, wx_server FROM red_packets WHERE wx_msg=?", (wx_msg,)).fetchone()
        if row:
            if norm_srv and not row[1]:
                self.db.execute("UPDATE red_packets SET wx_server=? WHERE id=?", (norm_srv, row[0]))
            return row[0]
        if norm_srv:
            srv_row = self.db.execute(
                "SELECT id, wx_msg FROM red_packets WHERE wx_thread=? AND wx_server=? LIMIT 1",
                (wx_thread, norm_srv),
            ).fetchone()
            if srv_row:
                if wx_msg and srv_row[1] != wx_msg:
                    with contextlib.suppress(sqlite3.IntegrityError):
                        self.db.execute("UPDATE red_packets SET wx_msg=? WHERE id=?", (wx_msg, srv_row[0]))
                return srv_row[0]
        return self._mint_red_packet_id(wx_msg, wx_thread, norm_srv)

    def get_red_packet(self, rpid: str) -> dict | None:
        row = self.db.execute(
            "SELECT id, wx_msg, wx_thread, wx_server, created_at, claimed_cents, inline_msg_json "
            "FROM red_packets WHERE id=?",
            (rpid,),
        ).fetchone()
        if not row:
            return None
        return {
            "id": row[0],
            "wx_msg": row[1],
            "wx_thread": row[2],
            "wx_server": row[3],
            "created_at": row[4],
            "claimed_cents": int(row[5] or 0),
            "inline_msg_json": str(row[6] or ""),
        }

    def set_red_packet_claimed_cents(
        self,
        wx_msg: str,
        amount_cents: int,
        *,
        wx_thread: str = "",
        wx_server: str | int | None = None,
    ) -> None:
        """Persist the claimed amount (in fen) for a red packet so later updates keep it on the card."""
        cents = int(amount_cents or 0)
        if cents <= 0 or not wx_msg:
            return
        rpid = self.find_red_packet_id(wx_msg, wx_thread, wx_server)
        if not rpid and wx_thread:
            rpid = self.red_packet_id(wx_msg, wx_thread, wx_server)
        if rpid:
            self.db.execute("UPDATE red_packets SET claimed_cents=? WHERE id=?", (cents, rpid))

    def get_red_packet_claimed_cents(
        self,
        wx_msg: str,
        wx_thread: str = "",
        wx_server: str | int | None = None,
    ) -> int:
        rpid = self.find_red_packet_id(wx_msg, wx_thread, wx_server)
        if not rpid:
            return 0
        row = self.db.execute("SELECT claimed_cents FROM red_packets WHERE id=?", (rpid,)).fetchone()
        return int(row[0] or 0) if row else 0

    def set_red_packet_inline_msg(
        self,
        wx_msg: str,
        inline_msg_json: str,
        *,
        wx_thread: str = "",
        wx_server: str | int | None = None,
    ) -> None:
        """Persist serialized `InputBotInlineMessageID` for in-place editing of right-aligned via-bot cards."""
        raw = str(inline_msg_json or "").strip()
        if not raw or not wx_msg:
            return
        rpid = self.find_red_packet_id(wx_msg, wx_thread, wx_server)
        if not rpid and wx_thread:
            rpid = self.red_packet_id(wx_msg, wx_thread, wx_server)
        if rpid:
            self.db.execute("UPDATE red_packets SET inline_msg_json=? WHERE id=?", (raw, rpid))

    def get_red_packet_inline_msg(
        self,
        wx_msg: str,
        wx_thread: str = "",
        wx_server: str | int | None = None,
    ) -> str:
        rpid = self.find_red_packet_id(wx_msg, wx_thread, wx_server)
        if not rpid:
            return ""
        row = self.db.execute("SELECT inline_msg_json FROM red_packets WHERE id=?", (rpid,)).fetchone()
        return str(row[0] or "") if row else ""

    # --- Moments real-time interaction notifications (agent-wechat >= 4.4.0) ---
    @staticmethod
    def _moment_notice_row(row) -> dict | None:
        if not row:
            return None
        return {
            "notice_id": row[0],
            "moment_id": row[1],
            "comment_id": row[2],
            "tg_chat": row[3],
            "tg_msg": row[4],
            "tg_text": row[5],
            "removed": bool(row[6]),
            "created_at": row[7],
            "deleted": bool(row[8]),
        }

    def get_moment_notice(self, notice_id: str) -> dict | None:
        nid = str(notice_id or "").strip()
        if not nid:
            return None
        row = self.db.execute(
            "SELECT notice_id, moment_id, comment_id, tg_chat, tg_msg, tg_text, removed, created_at, deleted "
            "FROM moment_notices WHERE notice_id=?",
            (nid,),
        ).fetchone()
        return self._moment_notice_row(row)

    def find_moment_notice(
        self, *, notice_id: str = "", moment_id: str = "", comment_id: str = "",
    ) -> dict | None:
        if notice_id and (hit := self.get_moment_notice(notice_id)):
            return hit
        mid = str(moment_id or "").strip()
        cid = str(comment_id or "").strip()
        if mid and cid:
            row = self.db.execute(
                "SELECT notice_id, moment_id, comment_id, tg_chat, tg_msg, tg_text, removed, created_at, deleted "
                "FROM moment_notices WHERE moment_id=? AND comment_id=? ORDER BY rowid DESC LIMIT 1",
                (mid, cid),
            ).fetchone()
            return self._moment_notice_row(row)
        return None

    def save_moment_notice(
        self,
        notice_id: str,
        moment_id: str,
        comment_id: str,
        tg_chat: int,
        tg_msg: int,
        tg_text: str,
    ) -> None:
        self.db.execute(
            "INSERT INTO moment_notices(notice_id, moment_id, comment_id, tg_chat, tg_msg, tg_text, removed, deleted, created_at) "
            "VALUES(?, ?, ?, ?, ?, ?, 0, 0, ?) "
            "ON CONFLICT(notice_id) DO UPDATE SET tg_chat=excluded.tg_chat, tg_msg=excluded.tg_msg, "
            "tg_text=excluded.tg_text, deleted=0",
            (
                str(notice_id).strip(),
                str(moment_id).strip(),
                str(comment_id or "").strip(),
                int(tg_chat),
                int(tg_msg),
                str(tg_text or ""),
                int(time.time()),
            ),
        )
        self._maybe_prune()

    def mark_moment_notice_removed(self, notice_id: str, tg_text: str | None = None) -> None:
        nid = str(notice_id or "").strip()
        if not nid:
            return
        if tg_text is not None:
            self.db.execute(
                "UPDATE moment_notices SET removed=1, tg_text=? WHERE notice_id=?",
                (str(tg_text), nid),
            )
        else:
            self.db.execute("UPDATE moment_notices SET removed=1 WHERE notice_id=?", (nid,))

    def mark_moment_notice_deleted(self, notice_id: str) -> None:
        nid = str(notice_id or "").strip()
        if not nid:
            return
        self.db.execute("UPDATE moment_notices SET deleted=1 WHERE notice_id=?", (nid,))

    def pending_moment_notices(self, *, max_age_seconds: int = 48 * 3600) -> list[dict]:
        cutoff = int(time.time()) - max(0, int(max_age_seconds))
        rows = self.db.execute(
            "SELECT notice_id, moment_id, comment_id, tg_chat, tg_msg, tg_text, removed, created_at, deleted "
            "FROM moment_notices WHERE deleted=0 AND created_at >= ? ORDER BY created_at ASC",
            (cutoff,),
        ).fetchall()
        return [rec for r in rows if (rec := self._moment_notice_row(r)) is not None]

    # --- Telegram delivery outbox (Issue #6) --------------------------------
    _OUTBOX_DROP_STATS_KEY = "tg_outbox_drop_stats"

    @staticmethod
    def _outbox_row(row) -> dict | None:
        if not row:
            return None
        try:
            payload = json.loads(row[4])
        except (TypeError, ValueError):
            payload = {}
        return {
            "id": int(row[0]),
            "session_key": str(row[1]),
            "kind": str(row[2]),
            "dedupe_key": str(row[3] or ""),
            "payload": payload if isinstance(payload, dict) else {},
            "created_at": float(row[5]),
            "attempts": int(row[6]),
            "next_retry_at": float(row[7]),
            "last_error": str(row[8] or ""),
        }

    def _add_outbox_drop_stats(self, *, expired: int = 0, overflow: int = 0, now: float | None = None) -> None:
        exp = max(0, int(expired))
        ovf = max(0, int(overflow))
        if exp <= 0 and ovf <= 0:
            return
        cur = self.get_outbox_drop_stats() or {"expired": 0, "overflow": 0, "since": float(time.time() if now is None else now)}
        cur["expired"] = int(cur.get("expired", 0)) + exp
        cur["overflow"] = int(cur.get("overflow", 0)) + ovf
        if not cur.get("since"):
            cur["since"] = float(time.time() if now is None else now)
        self.set(self._OUTBOX_DROP_STATS_KEY, json.dumps(cur, separators=(",", ":")))

    def get_outbox_drop_stats(self) -> dict | None:
        raw = self.get(self._OUTBOX_DROP_STATS_KEY)
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        exp = max(0, int(data.get("expired") or 0))
        ovf = max(0, int(data.get("overflow") or 0))
        if exp <= 0 and ovf <= 0:
            return None
        return {"expired": exp, "overflow": ovf, "since": float(data.get("since") or 0.0)}

    def clear_outbox_drop_stats(self) -> None:
        self.db.execute("DELETE FROM kv WHERE key=?", (self._OUTBOX_DROP_STATS_KEY,))

    def enqueue_outbox(
        self,
        session_key: str,
        kind: str,
        payload: dict,
        *,
        dedupe_key: str = "",
        replace_on_dedupe: bool = False,
        merge_payload=None,
        created_at: float | None = None,
        next_retry_at: float | None = None,
        last_error: str = "",
        max_items: int = 2000,
    ) -> tuple[int, int]:
        now = float(time.time()) if created_at is None else float(created_at)
        retry_at = now if next_retry_at is None else float(next_retry_at)
        skey = str(session_key or kind or "default")
        dk = str(dedupe_key or "").strip()
        pjson = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        err_s = str(last_error or "")[:500]
        limit = max(0, int(max_items))
        with self._tx():
            if dk:
                existing = self.db.execute(
                    "SELECT id, payload_json FROM tg_outbox WHERE dedupe_key=? ORDER BY id ASC LIMIT 1",
                    (dk,),
                ).fetchone()
                if existing is not None:
                    eid = int(existing[0])
                    if replace_on_dedupe:
                        new_json = pjson
                        if callable(merge_payload):
                            try:
                                old_obj = json.loads(existing[1])
                            except (TypeError, ValueError):
                                old_obj = {}
                            if isinstance(old_obj, dict):
                                merged_obj = merge_payload(old_obj, payload)
                                new_json = json.dumps(merged_obj, ensure_ascii=False, separators=(",", ":"))
                        if err_s:
                            self.db.execute(
                                "UPDATE tg_outbox SET kind=?, payload_json=?, last_error=? WHERE id=?",
                                (str(kind), new_json, err_s, eid),
                            )
                        else:
                            self.db.execute(
                                "UPDATE tg_outbox SET kind=?, payload_json=? WHERE id=?",
                                (str(kind), new_json, eid),
                            )
                    return eid, 0
            cur = self.db.execute(
                "INSERT INTO tg_outbox(session_key, kind, dedupe_key, payload_json, created_at, attempts, next_retry_at, last_error) "
                "VALUES(?, ?, ?, ?, ?, 0, ?, ?)",
                (skey, str(kind), dk, pjson, now, retry_at, err_s),
            )
            row_id = int(cur.lastrowid)
            overflow_dropped = 0
            if limit > 0:
                cnt_row = self.db.execute("SELECT COUNT(*) FROM tg_outbox").fetchone()
                total = int(cnt_row[0]) if cnt_row else 0
                excess = total - limit
                if excess > 0:
                    del_cur = self.db.execute(
                        "DELETE FROM tg_outbox WHERE id IN (SELECT id FROM tg_outbox ORDER BY id ASC LIMIT ?)",
                        (excess,),
                    )
                    overflow_dropped = max(0, del_cur.rowcount)
                    if overflow_dropped > 0:
                        self._add_outbox_drop_stats(overflow=overflow_dropped, now=now)
            return row_id, overflow_dropped

    def outbox_sessions(self) -> set[str]:
        rows = self.db.execute("SELECT DISTINCT session_key FROM tg_outbox").fetchall()
        return {str(r[0]) for r in rows}

    def outbox_has_session(self, session_key: str) -> bool:
        row = self.db.execute(
            "SELECT 1 FROM tg_outbox WHERE session_key=? LIMIT 1",
            (str(session_key),),
        ).fetchone()
        return row is not None

    def outbox_count(self) -> int:
        row = self.db.execute("SELECT COUNT(*) FROM tg_outbox").fetchone()
        return int(row[0]) if row else 0

    def outbox_get(self, row_id: int) -> dict | None:
        row = self.db.execute(
            "SELECT id, session_key, kind, dedupe_key, payload_json, "
            "       created_at, attempts, next_retry_at, last_error "
            "FROM tg_outbox WHERE id=?",
            (int(row_id),),
        ).fetchone()
        return self._outbox_row(row)

    def outbox_due_heads(self, now: float, limit: int = 32) -> list[dict]:
        rows = self.db.execute(
            "SELECT o.id, o.session_key, o.kind, o.dedupe_key, o.payload_json, "
            "       o.created_at, o.attempts, o.next_retry_at, o.last_error "
            "FROM tg_outbox o "
            "JOIN (SELECT session_key, MIN(id) AS min_id FROM tg_outbox GROUP BY session_key) h "
            "  ON o.id = h.min_id "
            "WHERE o.next_retry_at <= ? "
            "ORDER BY o.id ASC "
            "LIMIT ?",
            (float(now), max(1, int(limit))),
        ).fetchall()
        return [rec for r in rows if (rec := self._outbox_row(r)) is not None]

    def outbox_next_retry_at(self) -> float | None:
        row = self.db.execute(
            "SELECT MIN(o.next_retry_at) "
            "FROM tg_outbox o "
            "JOIN (SELECT session_key, MIN(id) AS min_id FROM tg_outbox GROUP BY session_key) h "
            "  ON o.id = h.min_id",
        ).fetchone()
        if not row or row[0] is None:
            return None
        return float(row[0])

    def outbox_complete(self, row_id: int) -> None:
        self.db.execute("DELETE FROM tg_outbox WHERE id=?", (int(row_id),))

    def outbox_reschedule(self, row_id: int, *, next_retry_at: float, last_error: str = "") -> None:
        self.db.execute(
            "UPDATE tg_outbox SET attempts = attempts + 1, next_retry_at = ?, last_error = ? WHERE id = ?",
            (float(next_retry_at), str(last_error or "")[:500], int(row_id)),
        )

    def prune_outbox(self, now: float, *, max_age_seconds: float, max_items: int) -> tuple[int, int]:
        cutoff = float(now) - max(0.0, float(max_age_seconds))
        limit = max(0, int(max_items))
        with self._tx():
            exp_cur = self.db.execute("DELETE FROM tg_outbox WHERE created_at < ?", (cutoff,))
            expired = max(0, exp_cur.rowcount)
            overflow = 0
            if limit > 0:
                cnt_row = self.db.execute("SELECT COUNT(*) FROM tg_outbox").fetchone()
                total = int(cnt_row[0]) if cnt_row else 0
                excess = total - limit
                if excess > 0:
                    ovf_cur = self.db.execute(
                        "DELETE FROM tg_outbox WHERE id IN (SELECT id FROM tg_outbox ORDER BY id ASC LIMIT ?)",
                        (excess,),
                    )
                    overflow = max(0, ovf_cur.rowcount)
            if expired > 0 or overflow > 0:
                self._add_outbox_drop_stats(expired=expired, overflow=overflow, now=now)
        return expired, overflow
