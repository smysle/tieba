#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SQLite 存储层：监控源、楼层、事件、报告、配置。

单连接 + 互斥锁 + 事务上下文（自动提交/异常回滚），WAL 已开。
"""
from __future__ import annotations

import contextlib
import math
import os
import sqlite3
import threading
import time
import urllib.parse
import uuid
from typing import Dict, Iterable, List, Optional, Tuple

from . import util

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    key         TEXT NOT NULL,
    title       TEXT DEFAULT '',
    note        TEXT DEFAULT '',
    interval    INTEGER DEFAULT 120,
    enabled     INTEGER DEFAULT 1,
    status      TEXT DEFAULT 'idle',
    last_poll   REAL DEFAULT 0,
    last_ok     REAL DEFAULT 0,
    last_error  TEXT DEFAULT '',
    created_at  REAL DEFAULT 0,
    meta        TEXT DEFAULT '{}',
    UNIQUE(kind, key)
);

CREATE TABLE IF NOT EXISTS threads (
    tid          INTEGER PRIMARY KEY,
    title        TEXT DEFAULT '',
    author       TEXT DEFAULT '',
    author_id    INTEGER DEFAULT 0,
    forum        TEXT DEFAULT '',
    forum_id     INTEGER DEFAULT 0,
    create_ts    INTEGER DEFAULT 0,
    reply_num    INTEGER DEFAULT 0,
    floor_count  INTEGER DEFAULT 0,
    participants INTEGER DEFAULT 0,
    first_seen   REAL DEFAULT 0,
    last_seen    REAL DEFAULT 0,
    full_scanned REAL DEFAULT 0,
    meta         TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS floors (
    tid        INTEGER NOT NULL,
    floor      INTEGER NOT NULL DEFAULT 0,
    sub_id     INTEGER NOT NULL DEFAULT 0,
    user_id    INTEGER DEFAULT 0,
    user_name  TEXT DEFAULT '',
    content    TEXT DEFAULT '',
    ts         INTEGER DEFAULT 0,
    is_op      INTEGER DEFAULT 0,
    likes      INTEGER DEFAULT 0,
    sub_count  INTEGER DEFAULT 0,
    images     INTEGER DEFAULT 0,
    first_seen REAL DEFAULT 0,
    last_seen  REAL DEFAULT 0,
    starred    INTEGER DEFAULT 0,
    deleted    INTEGER DEFAULT 0,
    PRIMARY KEY (tid, floor, sub_id)
);
CREATE INDEX IF NOT EXISTS idx_floors_tid_ts ON floors(tid, ts);
CREATE INDEX IF NOT EXISTS idx_floors_uid_ts ON floors(user_id, ts DESC);

CREATE TABLE IF NOT EXISTS polls (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id  INTEGER,
    ts         REAL,
    ok         INTEGER DEFAULT 1,
    ms         INTEGER DEFAULT 0,
    new_floors INTEGER DEFAULT 0,
    total      INTEGER DEFAULT 0,
    note       TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_polls_source ON polls(source_id, ts);

CREATE TABLE IF NOT EXISTS events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        REAL,
    source_id INTEGER,
    tid       INTEGER,
    kind      TEXT,
    text      TEXT,
    payload   TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_tid_id ON events(tid, id);

CREATE TABLE IF NOT EXISTS reports (
    id         TEXT PRIMARY KEY,
    tid        INTEGER,
    mode       TEXT,
    provider   TEXT,
    model      TEXT,
    title      TEXT,
    created_at REAL,
    markdown   TEXT,
    meta       TEXT DEFAULT '{}',
    cover      TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_reports_tid ON reports(tid, created_at);
CREATE INDEX IF NOT EXISTS idx_reports_created ON reports(created_at);

CREATE TABLE IF NOT EXISTS media (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tid         INTEGER NOT NULL,
    floor       INTEGER DEFAULT 0,
    sub_id      INTEGER DEFAULT 0,
    pid         INTEGER DEFAULT 0,
    pic_id      TEXT DEFAULT '',
    url         TEXT DEFAULT '',
    origin_url  TEXT DEFAULT '',
    path        TEXT DEFAULT '',
    thumb       TEXT DEFAULT '',
    sha1        TEXT DEFAULT '',
    mime        TEXT DEFAULT '',
    width       INTEGER DEFAULT 0,
    height      INTEGER DEFAULT 0,
    bytes       INTEGER DEFAULT 0,
    status      TEXT DEFAULT 'new',
    error       TEXT DEFAULT '',
    analysis    TEXT DEFAULT '{}',
    analyzed_at REAL DEFAULT 0,
    created_at  REAL DEFAULT 0,
    UNIQUE(tid, floor, sub_id, pic_id)
);
CREATE INDEX IF NOT EXISTS idx_media_tid ON media(tid, status);
CREATE INDEX IF NOT EXISTS idx_media_tid_id ON media(tid, id);
CREATE INDEX IF NOT EXISTS idx_media_path ON media(path);
CREATE INDEX IF NOT EXISTS idx_media_thumb ON media(thumb);
CREATE INDEX IF NOT EXISTS idx_reports_cover ON reports(cover);

CREATE TABLE IF NOT EXISTS pending_file_deletions (
    kind TEXT NOT NULL,
    path TEXT NOT NULL,
    PRIMARY KEY(kind, path)
);

CREATE TABLE IF NOT EXISTS stories (
    id          TEXT PRIMARY KEY,
    title       TEXT DEFAULT '',
    forum       TEXT DEFAULT '',
    status      TEXT DEFAULT 'auto',
    created_at  REAL DEFAULT 0,
    updated_at  REAL DEFAULT 0,
    meta        TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS story_threads (
    story_id  TEXT NOT NULL,
    tid       INTEGER NOT NULL,
    role      TEXT DEFAULT '',
    score     REAL DEFAULT 0,
    added_at  REAL DEFAULT 0,
    PRIMARY KEY (story_id, tid)
);
CREATE INDEX IF NOT EXISTS idx_story_threads_tid ON story_threads(tid);

CREATE TABLE IF NOT EXISTS config (
    k TEXT PRIMARY KEY,
    v TEXT
);

CREATE TABLE IF NOT EXISTS profile_snapshots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    platform    TEXT NOT NULL,
    uid         TEXT NOT NULL,
    tieba_uid   TEXT DEFAULT '',
    username    TEXT DEFAULT '',
    nickname    TEXT DEFAULT '',
    intro       TEXT DEFAULT '',
    portrait    TEXT DEFAULT '',
    ip_address  TEXT DEFAULT '',
    observed_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_profile_snap_lookup
    ON profile_snapshots(platform, uid, observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_profile_snap_recent
    ON profile_snapshots(observed_at DESC);

CREATE TABLE IF NOT EXISTS watch_rules (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL DEFAULT '',
    enabled         INTEGER DEFAULT 1,
    scope_kind      TEXT NOT NULL DEFAULT 'all',
    scope_key       TEXT DEFAULT '',
    target_events   TEXT DEFAULT '["post","reply"]',
    ip_filters      TEXT DEFAULT '[]',
    user_filters    TEXT DEFAULT '[]',
    keyword_filters TEXT DEFAULT '[]',
    notify_channels TEXT DEFAULT '["in_app","email"]',
    cooldown_sec    INTEGER DEFAULT 60,
    hit_count       INTEGER DEFAULT 0,
    last_hit_at     REAL DEFAULT 0,
    created_at      REAL DEFAULT 0,
    updated_at      REAL DEFAULT 0,
    meta            TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS alerts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_id         INTEGER,
    rule_name       TEXT DEFAULT '',
    event_kind      TEXT NOT NULL DEFAULT 'post',
    matched_reasons TEXT DEFAULT '[]',
    title           TEXT DEFAULT '',
    summary         TEXT DEFAULT '',
    forum           TEXT DEFAULT '',
    tid             INTEGER DEFAULT 0,
    floor           INTEGER DEFAULT 0,
    sub_id          INTEGER DEFAULT 0,
    author          TEXT DEFAULT '',
    author_id       INTEGER DEFAULT 0,
    ip_address      TEXT DEFAULT '',
    url             TEXT DEFAULT '',
    read            INTEGER DEFAULT 0,
    delivery_status TEXT DEFAULT 'in_app_only',
    delivery_note   TEXT DEFAULT '',
    email_subject   TEXT DEFAULT '',
    email_body      TEXT DEFAULT '',
    dedupe_key      TEXT DEFAULT '',
    created_at      REAL DEFAULT 0,
    payload         TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_alerts_created ON alerts(created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_alerts_read ON alerts(read, id DESC);
CREATE INDEX IF NOT EXISTS idx_alerts_rule_dedupe ON alerts(rule_id, dedupe_key, created_at DESC);

CREATE TABLE IF NOT EXISTS alert_outbox (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tid         INTEGER NOT NULL DEFAULT 0,
    candidate   TEXT NOT NULL,
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outbox_tid ON alert_outbox(tid);

CREATE TABLE IF NOT EXISTS bot_inbox (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    account         TEXT NOT NULL,
    tid             INTEGER NOT NULL,
    post_id         INTEGER NOT NULL,
    parent_id       INTEGER NOT NULL,
    title           TEXT NOT NULL,
    author          TEXT NOT NULL,
    content         TEXT NOT NULL,
    quote           TEXT NOT NULL,
    received        REAL NOT NULL,
    status          TEXT NOT NULL,
    auto_epoch      INTEGER NOT NULL DEFAULT 0,
    revision        INTEGER NOT NULL DEFAULT 1,
    draft           TEXT NOT NULL DEFAULT '',
    note            TEXT NOT NULL DEFAULT '',
    attempted       REAL NOT NULL DEFAULT 0,
    receipt         INTEGER NOT NULL DEFAULT 0,
    source          TEXT NOT NULL DEFAULT 'inbox',
    target_kind     TEXT NOT NULL DEFAULT 'post',
    op_content      TEXT NOT NULL DEFAULT '',
    images_json     TEXT NOT NULL DEFAULT '[]',
    context_json    TEXT NOT NULL DEFAULT '{}',
    candidates_json TEXT NOT NULL DEFAULT '[]',
    reason          TEXT NOT NULL DEFAULT '',
    UNIQUE(account, tid, post_id)
);
CREATE INDEX IF NOT EXISTS idx_bot_status ON bot_inbox(account, status, id);
CREATE INDEX IF NOT EXISTS idx_bot_sent ON bot_inbox(account, attempted);
CREATE INDEX IF NOT EXISTS idx_bot_receipt ON bot_inbox(account, receipt) WHERE receipt>0;
CREATE INDEX IF NOT EXISTS idx_bot_history ON bot_inbox(account, tid, draft) WHERE status='sent';

CREATE TABLE IF NOT EXISTS bot_attempts (
    account     TEXT NOT NULL,
    started     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bot_attempts ON bot_attempts(account, started);

CREATE TABLE IF NOT EXISTS bot_sync (
    account     TEXT PRIMARY KEY,
    baseline    INTEGER NOT NULL DEFAULT 0,
    latest_post INTEGER NOT NULL DEFAULT 0,
    last_poll   REAL NOT NULL DEFAULT 0,
    retry_at    REAL NOT NULL DEFAULT 0,
    message     TEXT NOT NULL DEFAULT '',
    last_browse REAL NOT NULL DEFAULT 0,
    browse_note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS bot_thread_memory (
    account     TEXT NOT NULL,
    tid         INTEGER NOT NULL,
    title       TEXT NOT NULL DEFAULT '',
    summary     TEXT NOT NULL DEFAULT '',
    my_stance   TEXT NOT NULL DEFAULT '',
    reply_count INTEGER NOT NULL DEFAULT 0,
    importance  REAL NOT NULL DEFAULT 1.0,
    last_seen   REAL NOT NULL DEFAULT 0,
    updated_at  REAL NOT NULL DEFAULT 0,
    embedding   BLOB DEFAULT NULL,
    PRIMARY KEY (account, tid)
);
CREATE INDEX IF NOT EXISTS idx_bot_tmem_recent ON bot_thread_memory(account, updated_at DESC);

CREATE TABLE IF NOT EXISTS bot_user_memory (
    account      TEXT NOT NULL,
    user_key     TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    persona      TEXT NOT NULL DEFAULT '',
    notes        TEXT NOT NULL DEFAULT '',
    interactions INTEGER NOT NULL DEFAULT 0,
    importance   REAL NOT NULL DEFAULT 1.0,
    last_tid     INTEGER NOT NULL DEFAULT 0,
    last_seen    REAL NOT NULL DEFAULT 0,
    updated_at   REAL NOT NULL DEFAULT 0,
    embedding    BLOB DEFAULT NULL,
    PRIMARY KEY (account, user_key)
);
CREATE INDEX IF NOT EXISTS idx_bot_umem_recent ON bot_user_memory(account, updated_at DESC);

CREATE TABLE IF NOT EXISTS bot_memes (
    account     TEXT NOT NULL,
    term        TEXT NOT NULL,
    meaning     TEXT NOT NULL DEFAULT '',
    usage_count INTEGER NOT NULL DEFAULT 1,
    last_seen   REAL NOT NULL DEFAULT 0,
    updated_at  REAL NOT NULL DEFAULT 0,
    embedding   BLOB DEFAULT NULL,
    PRIMARY KEY (account, term)
);
CREATE INDEX IF NOT EXISTS idx_bot_memes_recent ON bot_memes(account, updated_at DESC);

CREATE TABLE IF NOT EXISTS bot_episodes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    account       TEXT NOT NULL,
    tid           INTEGER NOT NULL DEFAULT 0,
    post_id       INTEGER NOT NULL DEFAULT 0,
    target_author TEXT NOT NULL DEFAULT '',
    target_text   TEXT NOT NULL DEFAULT '',
    my_reply      TEXT NOT NULL DEFAULT '',
    tone          TEXT NOT NULL DEFAULT '',
    source        TEXT NOT NULL DEFAULT 'inbox',
    created_at    REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_bot_episodes_recent ON bot_episodes(account, id DESC);
CREATE INDEX IF NOT EXISTS idx_bot_episodes_tid ON bot_episodes(account, tid, id DESC);

CREATE TABLE IF NOT EXISTS bot_browse_seen (
    account     TEXT NOT NULL,
    tid         INTEGER NOT NULL,
    post_id     INTEGER NOT NULL DEFAULT 0,
    action      TEXT NOT NULL DEFAULT 'skip',
    reason      TEXT NOT NULL DEFAULT '',
    seen_at     REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (account, tid, post_id)
);
CREATE INDEX IF NOT EXISTS idx_bot_browse_recent ON bot_browse_seen(account, seen_at DESC);

CREATE TABLE IF NOT EXISTS bot_image_cache (
    url_hash    TEXT PRIMARY KEY,
    url         TEXT NOT NULL DEFAULT '',
    ocr_text    TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    entities    TEXT NOT NULL DEFAULT '[]',
    analyzed_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS alert_receipts (
    outbox_id   INTEGER NOT NULL,
    rule_id     INTEGER NOT NULL,
    PRIMARY KEY (outbox_id, rule_id)
);
CREATE TABLE IF NOT EXISTS rule_requests (
    request_id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    rule_id INTEGER NOT NULL,
    source_ids TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS inbox_revision (
    id INTEGER PRIMARY KEY CHECK(id=1),
    value INTEGER NOT NULL
);
INSERT OR IGNORE INTO inbox_revision VALUES (1,0);
CREATE TRIGGER IF NOT EXISTS inbox_insert AFTER INSERT ON alerts
BEGIN UPDATE inbox_revision SET value=value+1 WHERE id=1; END;
CREATE TRIGGER IF NOT EXISTS inbox_delete AFTER DELETE ON alerts
BEGIN UPDATE inbox_revision SET value=value+1 WHERE id=1; END;
CREATE TRIGGER IF NOT EXISTS inbox_update AFTER UPDATE ON alerts
BEGIN UPDATE inbox_revision SET value=value+1 WHERE id=1; END;
"""

# 表达式索引和查询共用同一套热度公式，分数相同时按楼号升序。
_HOT_FILTER = "(likes >= 1 OR sub_count >= 3 OR LENGTH(content) >= 60)"
_HOT_ORDER = (
    "(likes * 3 + sub_count * 2"
    " + CAST(MIN(LENGTH(content), 200) AS REAL) / 20.0) DESC, floor ASC"
)
SCHEMA += f"""
CREATE INDEX IF NOT EXISTS idx_floors_visible ON floors(tid, sub_id, floor)
    WHERE deleted=0;
CREATE INDEX IF NOT EXISTS idx_floors_op ON floors(tid, sub_id, floor)
    WHERE deleted=0 AND sub_id=0 AND is_op=1;
CREATE INDEX IF NOT EXISTS idx_floors_starred ON floors(tid, sub_id, floor)
    WHERE deleted=0 AND sub_id=0 AND starred=1;
CREATE INDEX IF NOT EXISTS idx_floors_hot ON floors(tid, sub_id, {_HOT_ORDER})
    WHERE deleted=0 AND sub_id=0 AND {_HOT_FILTER};
CREATE INDEX IF NOT EXISTS idx_floors_main_stats ON floors(tid, user_id, user_name, is_op, ts)
    WHERE deleted=0 AND sub_id=0;
"""


def _opt_sqlite_id(value) -> Optional[int]:
    """将主键/外键 ID 安全转为 SQLite 64 位整数；非法或超界返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        val = value
    elif isinstance(value, float):
        if not math.isfinite(value):
            return None
        val = int(value)
    else:
        try:
            val = int(str(value).strip())
        except (TypeError, ValueError):
            return None
    if val < util.SQLITE_INT_MIN or val > util.SQLITE_INT_MAX:
        return None
    return val


def _fallback_pic_id(url: str, origin_url: str) -> str:
    """当 pic_id 缺失时，基于去除易变 token 参数后的 URL 生成稳定标识。"""
    raw = (origin_url or url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
        qs = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            if k.lower() not in ("tbpicau", "t", "timestamp", "sign")
        ]
        norm = urllib.parse.urlunsplit((
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path,
            urllib.parse.urlencode(qs),
            "",
        ))
    except ValueError:
        norm = raw
    return "u_" + util.sha1(norm)[:16]


class Db:
    def __init__(self, path: str) -> None:
        util.ensure_dir(os.path.dirname(os.path.abspath(path)) or ".")
        self.path = path
        self._lock = threading.RLock()
        self.media_lock = threading.RLock()
        self._vision_claims = set()
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=15)
        self.conn.row_factory = sqlite3.Row
        self.conn.create_function("participant_key", 2, util.participant_key)
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA busy_timeout=15000")
            self.conn.executescript(SCHEMA)
            self._ensure_column("floors", "pid", "INTEGER DEFAULT 0")
            self._ensure_column("floors", "media_json", "TEXT DEFAULT '[]'")
            self._ensure_column("floors", "ip_address", "TEXT DEFAULT ''")
            self._ensure_column("reports", "scope", "TEXT DEFAULT 'thread'")
            self._ensure_column("reports", "story_id", "TEXT DEFAULT ''")
            self._ensure_column("media", "last_attempt", "REAL NOT NULL DEFAULT 0")
            self._ensure_column("threads", "scan_pending", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column("threads", "scan_pages", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column("threads", "scan_attempt", "REAL NOT NULL DEFAULT 0")
            self._ensure_column("bot_inbox", "source", "TEXT NOT NULL DEFAULT 'inbox'")
            self._ensure_column("bot_inbox", "target_kind", "TEXT NOT NULL DEFAULT 'post'")
            self._ensure_column("bot_inbox", "op_content", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column("bot_inbox", "images_json", "TEXT NOT NULL DEFAULT '[]'")
            self._ensure_column("bot_inbox", "context_json", "TEXT NOT NULL DEFAULT '{}'")
            self._ensure_column("bot_inbox", "candidates_json", "TEXT NOT NULL DEFAULT '[]'")
            self._ensure_column("bot_inbox", "reason", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column("bot_sync", "last_browse", "REAL NOT NULL DEFAULT 0")
            self._ensure_column("bot_sync", "browse_note", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column("bot_thread_memory", "importance", "REAL NOT NULL DEFAULT 1.0")
            self._ensure_column("bot_thread_memory", "embedding", "BLOB DEFAULT NULL")
            self._ensure_column("bot_user_memory", "persona", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column("bot_user_memory", "importance", "REAL NOT NULL DEFAULT 1.0")
            self._ensure_column("bot_user_memory", "embedding", "BLOB DEFAULT NULL")
            self.has_fts5 = False
            try:
                with self.conn:
                    self.conn.execute(
                        "CREATE VIRTUAL TABLE IF NOT EXISTS bot_memory_fts USING fts5("
                        " account UNINDEXED, kind UNINDEXED, item_key UNINDEXED, body)"
                    )
                self.has_fts5 = True
            except sqlite3.OperationalError:
                self.has_fts5 = False
            with self.conn:
                self.conn.execute("DROP INDEX IF EXISTS idx_floors_tid_floor")
                self.conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_reports_story ON reports(story_id, created_at)"
                )
                self.conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_reports_scope ON reports(scope, created_at)"
                )
            if self.conn.execute("PRAGMA user_version").fetchone()[0] == 0:
                with self._tx() as conn:
                    conn.execute(
                        "UPDATE threads SET participants=(SELECT COUNT(DISTINCT"
                        " participant_key(user_id, user_name)) FROM floors"
                        " WHERE tid=threads.tid AND sub_id=0 AND deleted=0)"
                    )
                    conn.execute("PRAGMA user_version=1")

    # ------------------------------------------------------------ internals
    @contextlib.contextmanager
    def _tx(self):
        """最外层提前取得写锁，内层用保存点，避免子操作提前提交整个事务。"""
        with self._lock:
            if not self.conn.in_transaction:
                with self.conn:
                    self.conn.execute("BEGIN IMMEDIATE")
                    yield self.conn
                return
            self.conn.execute("SAVEPOINT nested_write")
            try:
                yield self.conn
            except BaseException:
                self.conn.execute("ROLLBACK TO nested_write")
                raise
            finally:
                self.conn.execute("RELEASE nested_write")

    atomic = _tx

    def change_token(self) -> Tuple[int, int]:
        """连接内写入看 total_changes，其他连接提交的写入看 data_version。"""
        with self._lock:
            external = self.conn.execute("PRAGMA data_version").fetchone()[0]
            return self.conn.total_changes, external

    def _exec(self, sql: str, args: Iterable = ()) -> sqlite3.Cursor:
        with self._tx() as conn:
            return conn.execute(sql, tuple(args))

    def _all(self, sql: str, args: Iterable = ()) -> List[dict]:
        with self._lock:
            rows = self.conn.execute(sql, tuple(args)).fetchall()
        return [dict(row) for row in rows]

    def _ensure_column(self, table: str, column: str, decl: str) -> None:
        cols = [row["name"] for row in self._all("PRAGMA table_info(%s)" % table)]
        if column not in cols:
            with self.conn:
                self.conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, decl))

    def _one(self, sql: str, args: Iterable = ()) -> Optional[dict]:
        with self._lock:
            row = self.conn.execute(sql, tuple(args)).fetchone()
        return dict(row) if row else None

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # -------------------------------------------------------------- sources
    def source_by_key(self, kind: str, key: str) -> Optional[dict]:
        return self._source_out(self._one(
            "SELECT * FROM sources WHERE kind=? AND key=?", (kind, str(key))
        ))

    def add_source(self, kind: str, key: str, title: Optional[str] = None,
                   note: Optional[str] = None, interval: Optional[int] = None,
                   meta: Optional[dict] = None) -> dict:
        """重复添加只更新显式字段，沿用轮询基线、暂停状态与用户备注。"""
        with self._tx() as conn:
            existing = self.source_by_key(kind, key)
            if existing:
                fields = {k: v for k, v in (("title", title), ("note", note), ("interval", interval))
                          if v is not None}
                if meta:
                    fields["meta"] = {**existing["meta"], **meta}
                self.update_source(existing["id"], **fields)
                return self.get_source(existing["id"])
            cur = conn.execute(
                "INSERT INTO sources (kind, key, title, note, interval, enabled, status,"
                " created_at, meta) VALUES (?,?,?,?,?,1,'idle',?,?)",
                (kind, str(key), title or "", note or "", util.parse_interval(interval),
                 time.time(), util.json_dumps(meta or {})),
            )
            return self.get_source(cur.lastrowid)

    def get_source(self, source_id: int) -> Optional[dict]:
        sid = _opt_sqlite_id(source_id)
        if sid is None:
            return None
        return self._source_out(self._one("SELECT * FROM sources WHERE id=?", (sid,)))

    def list_sources(self, *, compact: bool = False) -> List[dict]:
        rows = self._all("SELECT * FROM sources ORDER BY created_at ASC")
        if not compact:
            return [self._decode_source(r) for r in rows]
        # 列表不传递热榜全文、已见回复和历史抓取进度。
        for row in rows:
            meta = {}
            if row["kind"] == "user":
                saved = util.json_loads(row["meta"], {}) or {}
                meta = {key: saved[key] for key in ("posts_hidden", "replies_hidden", "last_ip") if key in saved}
                meta["user"] = {"ip_address": (saved.get("user") or {}).get("ip_address", "")}
            row["meta"] = meta
        return rows

    def enabled_sources(self) -> List[dict]:
        rows = self._all("SELECT * FROM sources WHERE enabled=1 ORDER BY id ASC")
        return [self._decode_source(r) for r in rows]

    def update_source(self, source_id: int, **fields) -> None:
        sid = _opt_sqlite_id(source_id)
        if sid is None:
            return
        allowed = {"title", "note", "interval", "enabled", "status", "last_poll",
                   "last_ok", "last_error", "meta"}
        sets, args = [], []
        for name, value in fields.items():
            if name not in allowed:
                continue
            if name == "meta" and not isinstance(value, str):
                value = util.json_dumps(value)
            elif name == "interval":
                value = util.parse_interval(value)
            sets.append("%s=?" % name)
            args.append(value)
        if not sets:
            return
        args.append(sid)
        self._exec("UPDATE sources SET %s WHERE id=?" % ", ".join(sets), args)

    def delete_source(self, source_id: int) -> bool:
        sid = _opt_sqlite_id(source_id)
        if sid is None:
            return False
        with self._tx() as conn:
            conn.execute("DELETE FROM polls WHERE source_id=?", (sid,))
            cur = conn.execute("DELETE FROM sources WHERE id=?", (sid,))
            return cur.rowcount > 0

    @staticmethod
    def _decode_source(row: dict) -> dict:
        out = dict(row)
        out["meta"] = util.json_loads(out.get("meta"), {}) or {}
        return out

    @classmethod
    def _source_out(cls, row: Optional[dict]) -> Optional[dict]:
        return cls._decode_source(row) if row else None

    # -------------------------------------------------------------- threads
    def upsert_thread(self, meta: dict) -> None:
        tid = util.safe_sqlite_int(meta.get("tid"), 0)
        if tid <= 0:
            return
        now = time.time()
        extra_json = util.json_dumps(meta.get("extra") or {})
        self._exec(
            "INSERT INTO threads (tid, title, author, author_id, forum, forum_id,"
            " create_ts, reply_num, first_seen, last_seen, meta)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(tid) DO UPDATE SET"
            " title=CASE WHEN excluded.title != '' THEN excluded.title ELSE threads.title END,"
            " author=CASE WHEN excluded.author != '' THEN excluded.author ELSE threads.author END,"
            " author_id=CASE WHEN excluded.author_id != 0 THEN excluded.author_id ELSE threads.author_id END,"
            " forum=CASE WHEN excluded.forum != '' THEN excluded.forum ELSE threads.forum END,"
            " forum_id=CASE WHEN excluded.forum_id != 0 THEN excluded.forum_id ELSE threads.forum_id END,"
            " create_ts=COALESCE(NULLIF(excluded.create_ts,0), threads.create_ts),"
            " reply_num=MAX(threads.reply_num, excluded.reply_num),"
            " last_seen=excluded.last_seen,"
            " meta=CASE WHEN excluded.meta NOT IN ('', '{}') THEN excluded.meta ELSE threads.meta END",
            (tid, meta.get("title") or "", meta.get("author") or "",
             util.safe_sqlite_int(meta.get("author_id"), 0), meta.get("forum") or "",
             util.safe_sqlite_int(meta.get("forum_id"), 0),
             util.safe_sqlite_int(meta.get("create_ts"), 0),
             util.safe_sqlite_int(meta.get("reply_num"), 0), now, now, extra_json),
        )

    def get_thread(self, tid: int) -> Optional[dict]:
        tid_i = _opt_sqlite_id(tid)
        if tid_i is None:
            return None
        row = self._one("SELECT * FROM threads WHERE tid=?", (tid_i,))
        if not row:
            return None
        row["meta"] = util.json_loads(row.get("meta"), {}) or {}
        return row

    def list_threads(self) -> List[dict]:
        rows = self._all(
            "SELECT t.*,"
            " (SELECT COUNT(*) FROM floors WHERE tid=t.tid AND sub_id=0 AND deleted=0) AS floors_now,"
            " (SELECT COUNT(*) FROM floors WHERE tid=t.tid AND sub_id>0 AND deleted=0) AS subs_now"
            " FROM threads t ORDER BY t.last_seen DESC"
        )
        for row in rows:
            row["meta"] = util.json_loads(row.get("meta"), {}) or {}
        return rows

    def set_thread_scan(self, tid: int, full: bool = True) -> None:
        tid_i = _opt_sqlite_id(tid)
        if tid_i is None:
            return
        now = time.time()
        self._exec("UPDATE threads SET full_scanned=?, last_seen=?, scan_pending=? WHERE tid=?",
                   (now if full else 0, now, int(not full), tid_i))

    def record_scan(self, tid: int, complete: bool, pages: int) -> None:
        """部分抓取保留最后一次完整对账时间，标记下轮需要补抓。"""
        now = time.time()
        self._exec(
            "UPDATE threads SET scan_pending=?, scan_pages=?, scan_attempt=?, last_seen=?,"
            " full_scanned=CASE WHEN ? THEN ? ELSE full_scanned END WHERE tid=?",
            (int(not complete), max(0, util.safe_sqlite_int(pages)), now, now,
             int(bool(complete)), now, _opt_sqlite_id(tid)),
        )

    def refresh_thread_counts(self, tid: int, *, update_created: bool = True) -> None:
        tid_i = _opt_sqlite_id(tid)
        if tid_i is None:
            return
        with self._tx() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n, COUNT(DISTINCT participant_key(user_id, user_name)) AS p FROM floors"
                " WHERE tid=? AND sub_id=0 AND deleted=0", (tid_i,)
            ).fetchone()
            if not row:
                return
            conn.execute(
                "UPDATE threads SET floor_count=?, participants=? WHERE tid=?",
                (row["n"] or 0, row["p"] or 0, tid_i),
            )
            if not update_created:
                return
            first = conn.execute(
                "SELECT MIN(ts) AS ts FROM floors WHERE tid=? AND sub_id=0 AND deleted=0 AND ts>0",
                (tid_i,),
            ).fetchone()
            if first and first["ts"]:
                conn.execute(
                    "UPDATE threads SET create_ts=? WHERE tid=?"
                    " AND (create_ts=0 OR create_ts>?)",
                    (first["ts"], tid_i, first["ts"]),
                )

    # --------------------------------------------------------------- floors
    def upsert_floors(self, tid: int, floors: List[dict], *, insert_only: bool = False) -> List[dict]:
        """写入楼层，返回本次新增的楼层（用于事件与提醒）。"""
        tid_i = _opt_sqlite_id(tid)
        if tid_i is None:
            return []
        now = time.time()
        new_rows: List[dict] = []
        with self._tx() as conn:
            cur = conn.cursor()
            for f in floors:
                floor_no = util.safe_sqlite_int(f.get("floor"), 0)
                sub_id = util.safe_sqlite_int(f.get("sub_id"), 0)
                if floor_no <= 0 or sub_id < 0:
                    raise ValueError("楼层必须是正整数，楼中楼 ID 不能为负数")
                user_id = util.safe_sqlite_int(f.get("user_id"), 0)
                user_name = f.get("user") or ""
                content = f.get("content") or ""
                ts = util.safe_sqlite_int(f.get("ts"), 0)
                is_op = 1 if f.get("is_op") else 0
                likes = util.safe_sqlite_int(f.get("likes"), 0)
                sub_count = util.safe_sqlite_int(f.get("sub_count"), 0)
                images = util.safe_sqlite_int(f.get("images"), 0)
                pid = util.safe_sqlite_int(f.get("pid"), 0)
                media_json = util.json_dumps(f.get("media") or [])
                ip_address = str(f.get("ip_address") or "").strip()[:64]
                cur.execute(
                    "INSERT OR IGNORE INTO floors (tid, floor, sub_id, user_id, user_name,"
                    " content, ts, is_op, likes, sub_count, images, pid, media_json,"
                    " ip_address, first_seen, last_seen)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (tid_i, floor_no, sub_id, user_id, user_name, content, ts,
                     is_op, likes, sub_count, images, pid, media_json, ip_address, now, now),
                )
                if cur.rowcount == 1:
                    new_rows.append(f)
                elif not insert_only:
                    cur.execute(
                        "UPDATE floors SET"
                        " user_id=COALESCE(NULLIF(?, 0), user_id),"
                        " user_name=CASE WHEN ? != '' THEN ? ELSE user_name END,"
                        " content=CASE WHEN ? != '' THEN ? ELSE content END,"
                        " ts=COALESCE(NULLIF(?, 0), ts),"
                        " is_op=MAX(is_op, ?),"
                        " likes=MAX(likes, ?),"
                        " sub_count=MAX(sub_count, ?),"
                        " images=MAX(images, ?),"
                        " pid=COALESCE(NULLIF(?, 0), pid),"
                        " media_json=CASE WHEN ? NOT IN ('', '[]') THEN ? ELSE media_json END,"
                        " ip_address=CASE WHEN ? != '' THEN ? ELSE ip_address END,"
                        " deleted=0, last_seen=?"
                        " WHERE tid=? AND floor=? AND sub_id=?",
                        (user_id, user_name, user_name, content, content, ts,
                         is_op, likes, sub_count, images, pid,
                         media_json, media_json, ip_address, ip_address, now,
                         tid_i, floor_no, sub_id),
                    )
        return new_rows

    def mark_missing_deleted(self, tid: int, seen_pairs: Iterable,
                             include_subs: bool = False) -> int:
        """全量扫描后，把服务端已经不返回的楼层标记为删除。

        默认只对主楼层做对账：楼中楼是分批补的，不全量抓完就标记会误伤；
        拒绝以空集合清空整帖历史楼层。
        """
        tid_i = _opt_sqlite_id(tid)
        if tid_i is None:
            return 0
        seen = {(util.safe_sqlite_int(a, 0), util.safe_sqlite_int(b, 0)) for a, b in seen_pairs}
        if not seen:
            return 0
        sql = "SELECT floor, sub_id FROM floors WHERE tid=? AND deleted=0"
        if not include_subs:
            sql += " AND sub_id=0"
        with self._tx() as conn:
            rows = conn.execute(sql, (tid_i,)).fetchall()
            dead = [
                (r["floor"], r["sub_id"])
                for r in rows
                if (r["floor"], r["sub_id"]) not in seen
            ]
            if dead:
                conn.executemany(
                    "UPDATE floors SET deleted=1 WHERE tid=? AND floor=? AND sub_id=?",
                    [(tid_i, a, b) for a, b in dead],
                )
        return len(dead)

    def list_floor_rows(self, tid: int, include_subs: bool = True) -> List[dict]:
        tid_i = _opt_sqlite_id(tid)
        if tid_i is None:
            return []
        sql = "SELECT * FROM floors WHERE tid=? AND deleted=0"
        if not include_subs:
            sql += " AND sub_id=0"
        sql += " ORDER BY floor ASC, sub_id ASC"
        return self._all(sql, (tid_i,))

    def grouped_floors(self, tid: int, limit: int = 0, offset: int = 0,
                       mode: str = "all", query: str = "") -> List[dict]:
        """两阶段 SQL 查询：先过滤/排序/分页主楼层，再仅为返回页批量挂载楼中楼。"""
        tid_i = _opt_sqlite_id(tid)
        if tid_i is None:
            return []
        limit_i = util.safe_sqlite_int(limit, 0)
        if limit_i < 0:
            limit_i = 1
        offset_i = max(0, util.safe_sqlite_int(offset, 0))
        q = (query or "").strip()

        where = ["tid=?", "sub_id=0", "deleted=0"]
        args: List = [tid_i]
        pagination = " LIMIT ? OFFSET ?" if limit_i or offset_i else ""

        if q:
            q_low = q.lower()
            match = "(INSTR(LOWER(content), ?) > 0 OR INSTR(LOWER(user_name), ?) > 0)"
            if mode == "hot":
                # 按热度逐行查正文会随机读取整帖，先顺序筛出命中的主楼号。
                where.append(
                    "floor IN (SELECT floor FROM floors WHERE tid=? AND deleted=0"
                    " AND sub_id>=0 AND " + match + ")"
                )
                args.extend([tid_i, q_low, q_low])
            elif mode in ("op", "starred"):
                # 先用楼主或星标索引缩小范围，再查这些楼的回复。
                where.append(
                    "(" + match + " OR EXISTS (SELECT 1 FROM floors s WHERE s.tid=floors.tid"
                    " AND s.floor=floors.floor AND s.sub_id>0 AND s.deleted=0 AND " + match + "))"
                )
                args.extend([q_low, q_low, q_low, q_low])
            else:
                # 主楼和回复按楼号一起搜索。分页前排除主楼已删除的回复，并合并同楼命中。
                where.append(
                    "floor IN (SELECT DISTINCT s.floor FROM floors s"
                    " WHERE s.tid=? AND s.deleted=0 AND " + match +
                    " AND CASE WHEN s.sub_id=0 THEN 1 WHEN s.sub_id>0 THEN EXISTS ("
                    " SELECT 1 FROM floors m WHERE m.tid=s.tid AND m.floor=s.floor"
                    " AND m.sub_id=0 AND m.deleted=0) END"
                    " ORDER BY s.floor" + pagination + ")"
                )
                args.extend([tid_i, q_low, q_low])
                pagination = ""

        if mode == "op":
            where.append("is_op=1")
            order = "floor ASC"
        elif mode == "starred":
            where.append("starred=1")
            order = "floor ASC"
        elif mode == "hot":
            where.append(_HOT_FILTER)
            order = _HOT_ORDER
        else:
            order = "floor ASC"

        sql = "SELECT * FROM floors WHERE " + " AND ".join(where) + " ORDER BY " + order + pagination
        if limit_i or offset_i:
            args.extend([limit_i or -1, offset_i])

        with self._lock:
            main_rows = self.conn.execute(sql, tuple(args)).fetchall()
            mains = [dict(r) for r in main_rows]
            subs: Dict[int, List[dict]] = {}
            if mains:
                floor_nums = sorted({m["floor"] for m in mains})
                chunk_size = 500
                for idx in range(0, len(floor_nums), chunk_size):
                    chunk = floor_nums[idx:idx + chunk_size]
                    placeholders = ",".join("?" for _ in chunk)
                    sub_rows = self.conn.execute(
                        "SELECT * FROM floors WHERE tid=? AND sub_id>0 AND deleted=0"
                        " AND floor IN (%s) ORDER BY floor ASC, sub_id ASC" % placeholders,
                        tuple([tid_i] + chunk),
                    ).fetchall()
                    for sr in sub_rows:
                        sdict = dict(sr)
                        sdict["starred"] = bool(sdict.get("starred"))
                        subs.setdefault(sdict["floor"], []).append(sdict)

        for floor in mains:
            floor["starred"] = bool(floor.get("starred"))
            floor["subs"] = subs.get(floor["floor"], [])
        return mains

    def reply_context(self, tid: int, floor: int, sub_id: int) -> dict:
        """按复合主键读取当前发言，附带主楼、周围楼层与已识图线索，只有能唯一确认时才附上被回复者的原话。"""
        from .tieba import split_reply_prefix
        from . import vision

        with self._lock:
            main = self._one(
                "SELECT f.pid,f.user_name,f.content,t.title FROM floors f"
                " JOIN threads t ON t.tid=f.tid WHERE f.tid=? AND f.floor=?"
                " AND f.sub_id=0 AND f.deleted=0", (tid, floor),
            )
            if not main:
                raise ValueError("所选楼层已不存在")
            target = main
            quote = ""
            if sub_id:
                target = self._one(
                    "SELECT * FROM floors WHERE tid=? AND floor=? AND sub_id=? AND deleted=0",
                    (tid, floor, sub_id),
                )
                if not target or (target["pid"] and main["pid"] and target["pid"] != main["pid"]):
                    raise ValueError("楼中楼与所选父楼不一致或已经删除")
                recipient, _ = split_reply_prefix(target["content"])
                if recipient:
                    earlier = self._all(
                        "SELECT content FROM floors WHERE tid=? AND floor=? AND deleted=0"
                        " AND user_name=? AND (sub_id=0 OR (sub_id<? AND (ts=0 OR ?=0 OR ts<=?)))"
                        " LIMIT 2", (tid, floor, recipient, sub_id, target["ts"], target["ts"]),
                    )
                    if len(earlier) == 1:
                        quote = earlier[0]["content"]

            op_content = ""
            if floor != 1:
                op = self._one(
                    "SELECT content FROM floors WHERE tid=? AND floor=1 AND sub_id=0 AND deleted=0",
                    (tid,),
                )
                if op and op.get("content"):
                    op_content = str(op["content"])[:600]

            thread_context: List[str] = []
            if sub_id:
                nearby = self._all(
                    "SELECT user_name, content FROM floors WHERE tid=? AND floor=? AND deleted=0"
                    " AND sub_id>0 AND sub_id<? ORDER BY sub_id DESC LIMIT 6",
                    (tid, floor, sub_id),
                )
                for row in reversed(nearby):
                    txt = str(row.get("content") or "").strip()
                    if txt:
                        who = str(row.get("user_name") or "吧友")[:24]
                        thread_context.append("%s：%s" % (who, txt[:140]))
            else:
                nearby = self._all(
                    "SELECT floor, user_name, content FROM floors WHERE tid=? AND sub_id=0"
                    " AND deleted=0 AND floor>1 AND floor<? ORDER BY floor DESC LIMIT 5",
                    (tid, floor),
                )
                for row in reversed(nearby):
                    txt = str(row.get("content") or "").strip()
                    if txt:
                        who = str(row.get("user_name") or "吧友")[:24]
                        thread_context.append("%d楼 %s：%s" % (row["floor"], who, txt[:140]))

            images: List[str] = []
            media_rows = self._all(
                "SELECT floor, sub_id, status, analysis FROM media WHERE tid=? AND status='done'"
                " AND ((floor=? AND sub_id=?) OR (floor=? AND sub_id=0) OR (floor=1 AND sub_id=0))"
                " ORDER BY CASE WHEN floor=? AND sub_id=? THEN 0 WHEN floor=? AND sub_id=0 THEN 1 ELSE 2 END, id ASC"
                " LIMIT 6",
                (tid, floor, sub_id, floor, floor, sub_id, floor),
            )
            for mrow in media_rows:
                analysis = util.json_loads(mrow.get("analysis"), {}) or {}
                if mrow["floor"] == floor and mrow["sub_id"] == sub_id:
                    label = "[当前楼图]"
                elif mrow["floor"] == floor:
                    label = "[父楼图]"
                else:
                    label = "[主楼图]"
                snippet = vision.summarize_for_prompt(analysis, label=label)
                if snippet and snippet not in images:
                    images.append(snippet)
                if len(images) >= 4:
                    break

            return {
                "tid": str(tid),
                "floor": floor,
                "title": main["title"][:160],
                "author": target["user_name"][:64],
                "op_content": op_content,
                "parent": main["content"][:1000] if sub_id else "",
                "quote": quote[:1000],
                "content": target["content"][:1000],
                "post_id": str(sub_id or main["pid"] or ""),
                "thread_context": thread_context,
                "images": images,
            }

    def set_star(self, tid: int, floor: int, sub_id: int, starred: bool) -> bool:
        tid_i = _opt_sqlite_id(tid)
        floor_i = _opt_sqlite_id(floor)
        sub_i = _opt_sqlite_id(sub_id)
        if tid_i is None or floor_i is None or sub_i is None:
            return False
        cur = self._exec(
            "UPDATE floors SET starred=? WHERE tid=? AND floor=? AND sub_id=?",
            (1 if starred else 0, tid_i, floor_i, sub_i),
        )
        return cur.rowcount > 0

    def thread_stats(self, tid: int) -> dict:
        tid_i = _opt_sqlite_id(tid)
        # 先按原始身份和楼主标志分组，减少跨 SQLite 边界传回的行数。
        # 旧库的空时间排在所有数字之前。MIN 取得最早时间所在行，保留并列用户顺序。
        with self._lock:
            authors = self.conn.execute(
                "SELECT user_id, user_name, is_op, COUNT(*) AS n,"
                " MIN(COALESCE(ts, ?)) AS first_seen, rowid FROM floors"
                " WHERE tid=? AND sub_id=0 AND deleted=0"
                " GROUP BY user_id, user_name, is_op ORDER BY first_seen, rowid",
                (util.SQLITE_INT_MIN, tid_i),
            ).fetchall()
            hours = self.conn.execute(
                "SELECT CAST(ts AS INTEGER)/3600 AS hour, COUNT(*) AS n, MIN(ts), MAX(ts)"
                " FROM floors WHERE tid=? AND sub_id=0 AND deleted=0"
                " AND typeof(ts) IN ('integer', 'real') AND CAST(ts AS INTEGER)>0"
                " GROUP BY hour ORDER BY hour",
                (tid_i,),
            ).fetchall()
        users = {}
        floors = op_floors = 0
        for user_id, name, is_op, count, _, _ in authors:
            key = util.participant_key(user_id, name)
            users[key] = users.get(key, 0) + count
            floors += count
            if is_op:
                op_floors += count
        first_ts = util.safe_int(hours[0][2]) if hours else 0
        last_ts = util.safe_int(hours[-1][3]) if hours else 0
        series = [
            {"label": util.fmt_ts(hour * 3600, "%m-%d %H:00"), "count": count}
            for hour, count, _, _ in hours
        ]
        top_users = sorted(users.items(), key=lambda kv: -kv[1])[:8]
        return {
            "floors": floors,
            "participants": len(users),
            "op_floors": op_floors,
            "first_ts": first_ts,
            "last_ts": last_ts,
            "span": (last_ts - first_ts) if first_ts and last_ts else 0,
            "series": series,
            "top_users": [{"uid": str(k), "count": v} for k, v in top_users],
        }

    def delete_thread(self, tid: int) -> bool:
        tid_i = _opt_sqlite_id(tid)
        if tid_i is None:
            return False
        tid_str = str(tid_i)
        with self._tx() as conn:
            if not conn.execute("SELECT 1 FROM threads WHERE tid=?", (tid_i,)).fetchone():
                return False
            # 回收清单和引用一起提交。事务回滚、文件仍被其他帖子共享时都要保留文件。
            conn.execute(
                "INSERT OR IGNORE INTO pending_file_deletions(kind,path)"
                " SELECT 'media',path FROM media WHERE tid=? AND path<>''"
                " UNION ALL SELECT 'media',thumb FROM media WHERE tid=? AND thumb<>''"
                " UNION ALL SELECT 'covers',cover FROM reports WHERE tid=? AND cover LIKE '/covers/%'",
                (tid_i, tid_i, tid_i),
            )
            conn.execute(
                "DELETE FROM alert_receipts WHERE outbox_id IN"
                " (SELECT id FROM alert_outbox WHERE tid=?)", (tid_i,)
            )
            conn.execute("DELETE FROM alert_outbox WHERE tid=?", (tid_i,))
            conn.execute("DELETE FROM floors WHERE tid=?", (tid_i,))
            conn.execute("DELETE FROM reports WHERE tid=?", (tid_i,))
            conn.execute("DELETE FROM media WHERE tid=?", (tid_i,))
            conn.execute("DELETE FROM events WHERE tid=?", (tid_i,))
            conn.execute("DELETE FROM story_threads WHERE tid=?", (tid_i,))
            conn.execute(
                "DELETE FROM polls WHERE source_id IN"
                " (SELECT id FROM sources WHERE kind='thread' AND key=?)",
                (tid_str,),
            )
            conn.execute("DELETE FROM sources WHERE kind='thread' AND key=?", (tid_str,))
            cur = conn.execute("DELETE FROM threads WHERE tid=?", (tid_i,))
            return cur.rowcount > 0

    def pending_files(self) -> List[dict]:
        return self._all("SELECT kind,path FROM pending_file_deletions")

    def finish_file_deletions(self, files: List[Tuple[str, str]]) -> None:
        if files:
            with self._tx() as conn:
                conn.executemany("DELETE FROM pending_file_deletions WHERE kind=? AND path=?", files)

    def file_referenced(self, kind: str, path: str, real_path: str) -> bool:
        if kind == "covers":
            return bool(self._one("SELECT 1 FROM reports WHERE cover=? LIMIT 1", (path,)))
        return bool(self._one(
            "SELECT 1 FROM media WHERE path IN (?,?) OR thumb IN (?,?) LIMIT 1",
            (path, real_path, path, real_path),
        ))

    def subscribed_tids(self) -> List[int]:
        out: List[int] = []
        for s in self.enabled_sources():
            if s["kind"] == "thread":
                tid = util.safe_int(s.get("key"), 0)
                if tid > 0:
                    out.append(tid)
        return out

    # ---------------------------------------------------------------- polls
    def add_poll(self, source_id: Optional[int], ok: bool, ms: int,
                 new_floors: int, total: int, note: str = "") -> None:
        self._exec(
            "INSERT INTO polls (source_id, ts, ok, ms, new_floors, total, note)"
            " VALUES (?,?,?,?,?,?,?)",
            (_opt_sqlite_id(source_id), time.time(), 1 if ok else 0,
             util.safe_sqlite_int(ms, 0), util.safe_sqlite_int(new_floors, 0),
             util.safe_sqlite_int(total, 0), note[:300]),
        )

    def poll_series(self, source_id: int, limit: int = 60) -> List[dict]:
        sid = _opt_sqlite_id(source_id)
        if sid is None:
            return []
        lim = max(1, util.safe_int(limit, 60))
        rows = self._all(
            "SELECT ts, ok, new_floors, total FROM polls WHERE source_id=?"
            " ORDER BY ts DESC LIMIT ?", (sid, lim))
        return list(reversed(rows))

    def latest_poll(self, source_id: int) -> Optional[dict]:
        sid = _opt_sqlite_id(source_id)
        if sid is None:
            return None
        return self._one("SELECT * FROM polls WHERE source_id=? ORDER BY ts DESC LIMIT 1",
                         (sid,))

    def poll_summary_by_source(
        self, series_limit: int = 24
    ) -> Tuple[Dict[int, List[dict]], Dict[int, dict]]:
        """一次性聚合所有监控源的最近轮询曲线与最新记录（消除 /api/state N+1）。"""
        lim = max(1, util.safe_int(series_limit, 24))
        series_map: Dict[int, List[dict]] = {}
        latest_map: Dict[int, dict] = {}
        # 沿 (source_id, ts) 索引跳到下一个有记录的源，兼容只剩轮询记录的旧库。
        # CROSS JOIN 固定外层为源，每个源逆向取最近的若干行，最后只排序入选的记录。
        sql = """
            WITH RECURSIVE polled(sid) AS (
                SELECT MIN(source_id) FROM polls WHERE source_id IS NOT NULL
                UNION ALL
                SELECT (SELECT MIN(source_id) FROM polls WHERE source_id > polled.sid)
                FROM polled WHERE sid IS NOT NULL
            )
            SELECT p.id, p.source_id, p.ts, p.ok, p.ms, p.new_floors, p.total, p.note
            FROM polled CROSS JOIN polls p
            WHERE p.id IN (
                SELECT id FROM polls WHERE source_id=polled.sid
                ORDER BY ts DESC, id DESC LIMIT ?
            )
            ORDER BY p.source_id, p.ts DESC, p.id DESC
        """
        with self._lock:
            rows = self.conn.execute(sql, (lim,)).fetchall()
        for row in rows:
            sid = row["source_id"]
            if sid not in latest_map:
                latest_map[sid] = dict(row)
                series_map[sid] = []
            series_map[sid].append({
                "ts": row["ts"],
                "ok": row["ok"],
                "new_floors": row["new_floors"],
                "total": row["total"],
            })
        for series in series_map.values():
            series.reverse()
        return series_map, latest_map

    def prune_history(self, max_polls_per_source: int = 500, max_events: int = 5000,
                      max_alerts: int = 2000, max_snapshots: int = 5000) -> None:
        """定期裁剪过旧的 polls、events、alerts 与 profile_snapshots，防止 SQLite 无限增长。"""
        poll_cap = max(20, util.safe_int(max_polls_per_source, 500))
        event_cap = max(100, util.safe_int(max_events, 5000))
        alert_cap = max(1, util.safe_int(max_alerts, 2000))
        snap_cap = max(1, util.safe_int(max_snapshots, 5000))
        with self._tx() as conn:
            if sqlite3.sqlite_version_info >= (3, 25, 0):
                conn.execute(
                    "DELETE FROM polls WHERE id IN ("
                    "  SELECT id FROM ("
                    "    SELECT id, ROW_NUMBER() OVER ("
                    "      PARTITION BY source_id ORDER BY ts DESC, id DESC"
                    "    ) AS rn FROM polls"
                    "  ) WHERE rn > ?"
                    ")",
                    (poll_cap,),
                )
            else:
                sids = [r[0] for r in conn.execute("SELECT DISTINCT source_id FROM polls").fetchall()]
                for sid in sids:
                    if sid is None:
                        continue
                    conn.execute(
                        "DELETE FROM polls WHERE source_id=? AND id NOT IN ("
                        "  SELECT id FROM polls WHERE source_id=? ORDER BY ts DESC, id DESC LIMIT ?"
                        ")",
                        (sid, sid, poll_cap),
                    )
            conn.execute(
                "DELETE FROM events WHERE id NOT IN ("
                "  SELECT id FROM events ORDER BY id DESC LIMIT ?"
                ")",
                (event_cap,),
            )
            conn.execute(
                "DELETE FROM alerts WHERE delivery_status NOT IN"
                " ('email_queued','email_pending','email_cancelled') AND id NOT IN ("
                "  SELECT id FROM alerts ORDER BY created_at DESC, id DESC LIMIT ?"
                ")",
                (alert_cap,),
            )
            conn.execute(
                "DELETE FROM profile_snapshots WHERE id NOT IN ("
                "  SELECT id FROM profile_snapshots ORDER BY observed_at DESC, id DESC LIMIT ?"
                ")",
                (snap_cap,),
            )

    # --------------------------------------------------------------- events
    def add_event(self, kind: str, text: str, source_id: Optional[int] = None,
                  tid: Optional[int] = None, payload: Optional[dict] = None) -> None:
        self._exec(
            "INSERT INTO events (ts, source_id, tid, kind, text, payload)"
            " VALUES (?,?,?,?,?,?)",
            (time.time(), _opt_sqlite_id(source_id), _opt_sqlite_id(tid),
             kind, text[:500], util.json_dumps(payload or {})),
        )

    def list_events(self, limit: int = 80, tid: Optional[int] = None) -> List[dict]:
        lim = max(1, util.safe_int(limit, 80))
        if tid is not None:
            tid_i = _opt_sqlite_id(tid)
            if tid_i is None:
                return []
            rows = self._all("SELECT * FROM events WHERE tid=? ORDER BY id DESC LIMIT ?",
                             (tid_i, lim))
        else:
            rows = self._all("SELECT * FROM events ORDER BY id DESC LIMIT ?", (lim,))
        for row in rows:
            row["payload"] = util.json_loads(row.get("payload"), {}) or {}
        return rows

    def unread_events(self, since_id: int) -> int:
        sid = _opt_sqlite_id(since_id)
        if sid is None:
            return 0
        row = self._one("SELECT COUNT(*) AS n FROM events WHERE id>?", (sid,))
        return int((row or {}).get("n") or 0)

    # --------------------------------------------------------------- reports
    def save_report(self, report: dict) -> str:
        rid = report.get("id") or uuid.uuid4().hex[:12]
        self._exec(
            "INSERT OR REPLACE INTO reports (id, tid, mode, provider, model, title,"
            " created_at, markdown, meta, cover, scope, story_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, _opt_sqlite_id(report.get("tid")), report.get("mode"), report.get("provider"),
             report.get("model", ""), report.get("title", ""), time.time(),
             report.get("markdown", ""), util.json_dumps(report.get("meta") or {}),
             report.get("cover", ""), report.get("scope", "thread"),
             report.get("story_id", "")),
        )
        return rid

    def set_report_cover(self, report_id: str, cover: str) -> None:
        self._exec("UPDATE reports SET cover=? WHERE id=?", (str(cover or ""), report_id))

    def count_reports(self) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM reports")
        return int((row or {}).get("n") or 0)

    def get_report(self, report_id: str) -> Optional[dict]:
        row = self._one("SELECT * FROM reports WHERE id=?", (report_id,))
        if not row:
            return None
        row["meta"] = util.json_loads(row.get("meta"), {}) or {}
        return row

    def list_reports(self, tid: Optional[int] = None, limit: int = 20,
                     story_id: Optional[str] = None, scope: Optional[str] = None) -> List[dict]:
        lim = max(1, util.safe_int(limit, 20))
        where: List[str] = []
        args: List = []
        if story_id is not None and story_id != "":
            where.append("story_id=?")
            args.append(story_id)
        if scope is not None and scope != "":
            where.append("scope=?")
            args.append(scope)
        if tid is not None:
            tid_i = _opt_sqlite_id(tid)
            if tid_i is None:
                return []
            where.append("tid=?")
            args.append(tid_i)
        sql = (
            "SELECT id, tid, mode, provider, model, title, created_at, scope, story_id,"
            " length(markdown) AS chars FROM reports"
        )
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC LIMIT ?"
        args.append(lim)
        return self._all(sql, args)

    # ----------------------------------------------------------------- media
    def add_media(self, rows: List[dict]) -> int:
        now = time.time()
        inserted = 0
        with self._tx() as conn:
            cur = conn.cursor()
            for row in rows:
                tid = util.safe_sqlite_int(row.get("tid"), 0)
                floor_no = util.safe_sqlite_int(row.get("floor"), 0)
                sub_id = util.safe_sqlite_int(row.get("sub_id"), 0)
                url = str(row.get("url") or "")
                origin_url = str(row.get("origin_url") or "")
                pic_id = str(row.get("pic_id") or "").strip()
                if not pic_id:
                    pic_id = _fallback_pic_id(url, origin_url)
                existing = cur.execute(
                    "SELECT id, status FROM media WHERE tid=? AND floor=? AND sub_id=? AND pic_id=?",
                    (tid, floor_no, sub_id, pic_id),
                ).fetchone()
                if existing is None:
                    cur.execute(
                        "INSERT INTO media (tid, floor, sub_id, pid, pic_id, url,"
                        " origin_url, width, height, bytes, created_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (tid, floor_no, sub_id, util.safe_sqlite_int(row.get("pid"), 0),
                         pic_id, url, origin_url,
                         util.safe_sqlite_int(row.get("width"), 0),
                         util.safe_sqlite_int(row.get("height"), 0),
                         util.safe_sqlite_int(row.get("bytes"), 0), now),
                    )
                    inserted += 1
                elif existing["status"] in ("new", "error") and (url or origin_url):
                    cur.execute(
                        "UPDATE media SET"
                        " url=CASE WHEN ? != '' THEN ? ELSE url END,"
                        " origin_url=CASE WHEN ? != '' THEN ? ELSE origin_url END"
                        " WHERE id=?",
                        (url, url, origin_url, origin_url, existing["id"]),
                    )
        return inserted

    def media_previews(self, tid: int, floors: List[int]) -> List[dict]:
        """仅查当前一页楼层可用的缩略图，打开图片时再读取 OCR。"""
        if not floors:
            return []
        marks = ",".join("?" for _ in floors)
        return self._all(
            "SELECT id, floor, sub_id, thumb, path FROM media WHERE tid=?"
            " AND floor IN (%s) AND (thumb<>'' OR path<>'') ORDER BY id" % marks,
            [tid, *floors],
        )

    def media_position(self, tid: int, media_id: int) -> Optional[int]:
        row = self._one(
            "SELECT (SELECT COUNT(*) FROM media WHERE tid=? AND id<?) AS pos"
            " FROM media WHERE tid=? AND id=?", (tid, media_id, tid, media_id),
        )
        return row["pos"] if row else None

    def media_rows(self, tid: Optional[int] = None, status: Optional[str] = None,
                   limit: int = 500, offset: int = 0) -> List[dict]:
        lim = max(1, util.safe_int(limit, 500))
        sql = "SELECT * FROM media WHERE 1=1"
        args: List = []
        if tid is not None:
            tid_i = _opt_sqlite_id(tid)
            if tid_i is None:
                return []
            sql += " AND tid=?"
            args.append(tid_i)
        if status:
            sql += " AND status=?"
            args.append(status)
        sql += " ORDER BY id ASC LIMIT ? OFFSET ?"
        args.extend((lim, max(0, util.safe_sqlite_int(offset))))
        rows = self._all(sql, args)
        for row in rows:
            row["analysis"] = util.json_loads(row.get("analysis"), {}) or {}
        return rows

    def claim_vision(self, tid: int, limit: int, force: bool = False,
                     offset: Optional[int] = None) -> List[dict]:
        """先筛选再分页。进程内认领随任务释放，重启后失败的图片仍有一分钟退避。"""
        with self._tx() as conn:
            sql = "SELECT * FROM media WHERE tid=?"
            args = [_opt_sqlite_id(tid)]
            if not force:
                sql += (" AND (analysis IS NULL OR analysis IN ('', '{}', 'null') OR status='error')"
                        " AND (status<>'error' OR last_attempt<=?)")
                args.append(time.time() - 60)
            if self._vision_claims:
                sql += " AND id NOT IN (%s)" % ",".join("?" for _ in self._vision_claims)
                args.extend(self._vision_claims)
            if force and offset is not None:
                sql += " ORDER BY id"
            else:
                sql += " ORDER BY MAX(last_attempt, COALESCE(analyzed_at,0)), id"
            sql += " LIMIT ? OFFSET ?"
            args.extend((limit, offset or 0))
            rows = [dict(row) for row in conn.execute(sql, args)]
            for row in rows:
                row["analysis"] = util.json_loads(row.get("analysis"), {}) or {}
            self._vision_claims.update(row["id"] for row in rows)
            return rows

    def release_vision(self, rows: List[dict]) -> None:
        with self._lock:
            self._vision_claims.difference_update(row["id"] for row in rows)

    def get_media(self, media_id: int) -> Optional[dict]:
        mid = _opt_sqlite_id(media_id)
        if mid is None:
            return None
        row = self._one("SELECT * FROM media WHERE id=?", (mid,))
        if row:
            row["analysis"] = util.json_loads(row.get("analysis"), {}) or {}
        return row

    def update_media(self, media_id: int, **fields) -> None:
        mid = _opt_sqlite_id(media_id)
        if mid is None:
            return
        allowed = {"path", "thumb", "sha1", "mime", "width", "height", "bytes",
                   "status", "error", "analysis", "analyzed_at", "last_attempt", "url", "origin_url"}
        sets, args = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "analysis" and not isinstance(value, str):
                value = util.json_dumps(value)
            sets.append("%s=?" % key)
            args.append(value)
        if not sets:
            return
        args.append(mid)
        self._exec("UPDATE media SET %s WHERE id=?" % ", ".join(sets), args)

    def media_count(self, tid: int) -> dict:
        tid_i = _opt_sqlite_id(tid)
        if tid_i is None:
            return {"total": 0, "done": 0, "error": 0}
        row = self._one(
            "SELECT COUNT(*) AS n, SUM(status='done') AS ok, SUM(status='error') AS bad"
            " FROM media WHERE tid=?", (tid_i,))
        return {"total": int((row or {}).get("n") or 0),
                "done": int((row or {}).get("ok") or 0),
                "error": int((row or {}).get("bad") or 0)}

    def floors_with_media(self, tid: int) -> List[dict]:
        tid_i = _opt_sqlite_id(tid)
        if tid_i is None:
            return []
        return self._all(
            "SELECT * FROM floors WHERE tid=? AND deleted=0"
            " AND media_json NOT IN ('[]','') ORDER BY floor, sub_id", (tid_i,))

    # ---------------------------------------------------------------- stories
    def save_story(self, story: dict, threads: List[dict]) -> None:
        now = time.time()
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO stories (id, title, forum, status, created_at, updated_at, meta)"
                " VALUES (?,?,?,?,?,?,?)"
                " ON CONFLICT(id) DO UPDATE SET title=excluded.title, forum=excluded.forum,"
                " status=excluded.status, updated_at=excluded.updated_at, meta=excluded.meta",
                (story["id"], story.get("title", ""), story.get("forum", ""),
                 story.get("status", "auto"), now, now, util.json_dumps(story.get("meta") or {})),
            )
            conn.execute("DELETE FROM story_threads WHERE story_id=?", (story["id"],))
            conn.executemany(
                "INSERT OR REPLACE INTO story_threads (story_id, tid, role, score, added_at)"
                " VALUES (?,?,?,?,?)",
                [(story["id"], t["tid"], t.get("role", ""), t.get("score", 0.0), now)
                 for t in threads],
            )

    def replace_auto_stories(
        self,
        items: List[Tuple[dict, List[dict]]],
        scoped_tids: Optional[Iterable[int]] = None,
    ) -> List[dict]:
        """原子替换自动聚类事件：支持局部 tids 范围清理，且不覆盖非 auto 手动事件。"""
        now = time.time()
        saved: List[dict] = []
        with self._tx() as conn:
            if scoped_tids is None:
                conn.execute("DELETE FROM stories WHERE status='auto'")
            else:
                tid_list = sorted({util.safe_int(t, 0) for t in scoped_tids if util.safe_int(t, 0) > 0})
                if tid_list:
                    for idx in range(0, len(tid_list), 500):
                        chunk = tid_list[idx:idx + 500]
                        placeholders = ",".join("?" for _ in chunk)
                        conn.execute(
                            "DELETE FROM stories WHERE status='auto' AND id IN ("
                            "  SELECT DISTINCT story_id FROM story_threads WHERE tid IN (%s)"
                            ")" % placeholders,
                            tuple(chunk),
                        )
            conn.execute(
                "DELETE FROM story_threads WHERE story_id NOT IN (SELECT id FROM stories)"
            )
            for story, threads in items:
                existing = conn.execute(
                    "SELECT status FROM stories WHERE id=?", (story["id"],)
                ).fetchone()
                if existing and existing["status"] != "auto":
                    continue
                conn.execute(
                    "INSERT INTO stories (id, title, forum, status, created_at, updated_at, meta)"
                    " VALUES (?,?,?,?,?,?,?)"
                    " ON CONFLICT(id) DO UPDATE SET title=excluded.title, forum=excluded.forum,"
                    " status=excluded.status, updated_at=excluded.updated_at, meta=excluded.meta",
                    (story["id"], story.get("title", ""), story.get("forum", ""),
                     story.get("status", "auto"), now, now,
                     util.json_dumps(story.get("meta") or {})),
                )
                conn.execute("DELETE FROM story_threads WHERE story_id=?", (story["id"],))
                conn.executemany(
                    "INSERT OR REPLACE INTO story_threads (story_id, tid, role, score, added_at)"
                    " VALUES (?,?,?,?,?)",
                    [(story["id"], t["tid"], t.get("role", ""), t.get("score", 0.0), now)
                     for t in threads],
                )
                saved.append(story)
        return saved

    def list_stories(self) -> List[dict]:
        rows = self._all(
            "SELECT s.*, COALESCE(st_cnt.c, 0) AS thread_count"
            " FROM stories s"
            " LEFT JOIN ("
            "   SELECT st.story_id, COUNT(*) AS c"
            "   FROM story_threads st INNER JOIN threads t ON t.tid=st.tid"
            "   GROUP BY st.story_id"
            " ) st_cnt ON st_cnt.story_id=s.id"
            " ORDER BY s.updated_at DESC"
        )
        for row in rows:
            row["meta"] = util.json_loads(row.get("meta"), {}) or {}
        return rows

    def get_story(self, story_id: str) -> Optional[dict]:
        with self._lock:
            row = self.conn.execute("SELECT * FROM stories WHERE id=?", (story_id,)).fetchone()
            if not row:
                return None
            out = dict(row)
            out["meta"] = util.json_loads(out.get("meta"), {}) or {}
            out["threads"] = self.story_threads(story_id)
            return out

    def story_threads(self, story_id: str) -> List[dict]:
        return self._all(
            "SELECT st.tid, st.role, st.score, t.title, t.author, t.forum,"
            " t.create_ts, t.reply_num, t.floor_count"
            " FROM story_threads st INNER JOIN threads t ON t.tid=st.tid"
            " WHERE st.story_id=? ORDER BY st.rowid ASC", (story_id,))

    def delete_auto_stories(self) -> None:
        """只清聚类结果，保留已生成的事件报告。"""
        with self._tx() as conn:
            conn.execute("DELETE FROM stories WHERE status='auto'")
            conn.execute(
                "DELETE FROM story_threads WHERE story_id NOT IN (SELECT id FROM stories)"
            )

    def delete_story(self, story_id: str) -> None:
        with self._tx() as conn:
            conn.execute("DELETE FROM stories WHERE id=?", (story_id,))
            conn.execute("DELETE FROM story_threads WHERE story_id=?", (story_id,))
            conn.execute("DELETE FROM reports WHERE story_id=?", (story_id,))

    # ---------------------------------------------------------------- config
    def set_config(self, key: str, value) -> None:
        self._exec("INSERT OR REPLACE INTO config (k, v) VALUES (?,?)",
                   (key, util.json_dumps(value)))

    def set_configs_atomic(self, updates: Dict[str, object]) -> None:
        """在单次事务中原子更新多个配置键，避免部分提交。"""
        if not updates:
            return
        with self._tx() as conn:
            for key, value in updates.items():
                conn.execute(
                    "INSERT OR REPLACE INTO config (k, v) VALUES (?,?)",
                    (str(key), util.json_dumps(value)),
                )

    def get_config(self, key: str, default=None):
        row = self._one("SELECT v FROM config WHERE k=?", (key,))
        if not row:
            return default
        return util.json_loads(row.get("v"), default)

    def config_all(self) -> dict:
        rows = self._all("SELECT k, v FROM config")
        return {r["k"]: util.json_loads(r.get("v")) for r in rows}

    # ------------------------------------------------------- profile history
    def record_profile_snapshot(self, snap: dict, max_per_user: int = 50) -> bool:
        """记录用户公开资料快照；仅在首次查询或关键资料变化时新增行，否则更新最近查询时间。"""
        platform = str(snap.get("platform") or "tieba").strip().lower()
        uid = str(snap.get("uid") or "").strip()
        if not platform or not uid:
            return False
        tieba_uid = str(snap.get("tieba_uid") or "").strip()
        username = str(snap.get("username") or "").strip()
        nickname = str(snap.get("nickname") or "").strip()
        has_intro = "intro" in snap
        intro = str(snap.get("intro") or "").strip()[:500]
        portrait = str(snap.get("portrait") or "").strip()
        ip_address = str(snap.get("ip_address") or "").strip()[:64]
        now = util.safe_sqlite_int(snap.get("observed_at"), 0) or int(time.time())
        cap = max(5, util.safe_int(max_per_user, 50))

        with self._tx() as conn:
            latest = conn.execute(
                "SELECT id, tieba_uid, username, nickname, intro, portrait, ip_address"
                " FROM profile_snapshots WHERE platform=? AND uid=?"
                " ORDER BY observed_at DESC, id DESC LIMIT 1",
                (platform, uid),
            ).fetchone()
            if not has_intro and latest is not None:
                intro = str(latest["intro"] or "").strip()[:500]
            changed = latest is None or (
                str(latest["tieba_uid"] or "") != tieba_uid
                or str(latest["username"] or "") != username
                or str(latest["nickname"] or "") != nickname
                or str(latest["intro"] or "") != intro
                or str(latest["portrait"] or "") != portrait
                or str(latest["ip_address"] or "") != ip_address
            )
            if not changed:
                conn.execute(
                    "UPDATE profile_snapshots SET observed_at=? WHERE id=?",
                    (now, latest["id"]),
                )
                return False
            conn.execute(
                "INSERT INTO profile_snapshots"
                " (platform, uid, tieba_uid, username, nickname, intro, portrait, ip_address, observed_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (platform, uid, tieba_uid, username, nickname, intro, portrait, ip_address, now),
            )
            conn.execute(
                "DELETE FROM profile_snapshots WHERE platform=? AND uid=? AND id NOT IN ("
                "  SELECT id FROM profile_snapshots WHERE platform=? AND uid=?"
                "  ORDER BY observed_at DESC, id DESC LIMIT ?"
                ")",
                (platform, uid, platform, uid, cap),
            )
            return True

    def count_profile_snapshots(self, platform: str, uid: str) -> int:
        plat = str(platform or "tieba").strip().lower()
        uid_s = str(uid or "").strip()
        if not plat or not uid_s:
            return 0
        row = self._one(
            "SELECT COUNT(*) AS n FROM profile_snapshots WHERE platform=? AND uid=?",
            (plat, uid_s),
        )
        return int((row or {}).get("n") or 0)

    def get_profile_history(self, platform: str, uid: str, limit: int = 30) -> dict:
        """返回某用户的最新历史快照及昵称/用户名变更记录（均为最新在前）。"""
        plat = str(platform or "tieba").strip().lower()
        uid_s = str(uid or "").strip()
        lim = max(1, min(100, util.safe_int(limit, 30)))
        if not plat or not uid_s:
            return {"snapshots": [], "nickname_changes": [], "count": 0}
        rows_desc = self._all(
            "SELECT id, platform, uid, tieba_uid, username, nickname, intro, portrait, ip_address, observed_at"
            " FROM profile_snapshots WHERE platform=? AND uid=?"
            " ORDER BY observed_at DESC, id DESC LIMIT ?",
            (plat, uid_s, lim),
        )
        changes: List[dict] = []
        seen_names: List[Tuple[str, str]] = []
        for row in reversed(rows_desc):
            pair = (str(row.get("username") or ""), str(row.get("nickname") or ""))
            if not seen_names or seen_names[-1] != pair:
                seen_names.append(pair)
                changes.append({
                    "username": pair[0],
                    "nickname": pair[1],
                    "observed_at": util.safe_int(row.get("observed_at"), 0),
                    "observed_text": util.fmt_ts(row.get("observed_at")),
                })
        return {
            "snapshots": rows_desc,
            "nickname_changes": list(reversed(changes)),
            "count": len(rows_desc),
        }

    def recent_profile_lookups(self, limit: int = 12) -> List[dict]:
        """返回最近查询过的不同用户摘要（去重取最新一条）。"""
        lim = max(1, min(30, util.safe_int(limit, 12)))
        rows = self._all(
            "SELECT p.platform, p.uid, p.tieba_uid, p.username, p.nickname, p.portrait, p.observed_at"
            " FROM profile_snapshots p"
            " INNER JOIN ("
            "   SELECT platform, uid, MAX(id) AS max_id"
            "   FROM profile_snapshots GROUP BY platform, uid"
            " ) latest ON latest.max_id = p.id"
            " ORDER BY p.observed_at DESC, p.id DESC LIMIT ?",
            (lim,),
        )
        return rows

    # ---------------------------------------------------- watch_rules & alerts
    @staticmethod
    def _clean_json_list(val, default: Optional[List[str]] = None) -> List[str]:
        if val is None:
            return list(default) if default is not None else []
        if isinstance(val, str):
            stripped = val.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                parsed = util.json_loads(stripped, None)
                if isinstance(parsed, list):
                    val = parsed
                else:
                    val = [stripped]
        if not isinstance(val, (str, list, tuple, set)):
            return list(default) if default is not None else []
        return util.split_tokens(val, max_items=0, max_len=0)

    @staticmethod
    def _decode_rule(row: dict) -> dict:
        out = dict(row)
        out["enabled"] = bool(out.get("enabled"))
        te = util.json_loads(out.get("target_events"), ["post", "reply"])
        out["target_events"] = te if isinstance(te, list) and te else ["post", "reply"]
        ipf = util.json_loads(out.get("ip_filters"), [])
        out["ip_filters"] = ipf if isinstance(ipf, list) else []
        uf = util.json_loads(out.get("user_filters"), [])
        out["user_filters"] = uf if isinstance(uf, list) else []
        kwf = util.json_loads(out.get("keyword_filters"), [])
        out["keyword_filters"] = kwf if isinstance(kwf, list) else []
        nc = util.json_loads(out.get("notify_channels"), ["in_app", "email"])
        out["notify_channels"] = nc if isinstance(nc, list) and nc else ["in_app"]
        meta = util.json_loads(out.get("meta"), {})
        out["meta"] = meta if isinstance(meta, dict) else {}
        out["cooldown_sec"] = util.safe_int(out.get("cooldown_sec"), 60)
        out["hit_count"] = util.safe_int(out.get("hit_count"), 0)
        out["last_hit_at"] = util.safe_float(out.get("last_hit_at"), 0.0)
        return out

    @classmethod
    def _rule_out(cls, row: Optional[dict]) -> Optional[dict]:
        return cls._decode_rule(row) if row else None

    @staticmethod
    def _decode_alert(row: dict) -> dict:
        out = dict(row)
        out["read"] = bool(out.get("read"))
        reasons = util.json_loads(out.get("matched_reasons"), [])
        out["matched_reasons"] = reasons if isinstance(reasons, list) else []
        payload = util.json_loads(out.get("payload"), {})
        out["payload"] = payload if isinstance(payload, dict) else {}
        return out

    @classmethod
    def _alert_out(cls, row: Optional[dict]) -> Optional[dict]:
        return cls._decode_alert(row) if row else None

    def rule_request(self, request_id: str) -> Optional[dict]:
        return self._one("SELECT * FROM rule_requests WHERE request_id=?", (request_id,))

    def record_rule_request(self, request_id: str, fingerprint: str, rule_id: int,
                            sources: List[dict]) -> None:
        self._exec(
            "INSERT INTO rule_requests(request_id, fingerprint, rule_id, source_ids) VALUES(?,?,?,?)",
            (request_id, fingerprint, rule_id, util.json_dumps([s["id"] for s in sources])),
        )

    def add_watch_rule(self, rule: dict) -> dict:
        now = time.time()
        name = str(rule.get("name") or "").strip()[:120]
        enabled = 1 if rule.get("enabled", True) else 0
        scope_kind = str(rule.get("scope_kind") or "all").strip().lower()[:32]
        scope_key = str(rule.get("scope_key") or "").strip()[:120]
        target_events = self._clean_json_list(rule.get("target_events"), ["post", "reply"])
        if not target_events:
            target_events = ["post", "reply"]
        ip_filters = self._clean_json_list(rule.get("ip_filters"), [])
        user_filters = self._clean_json_list(rule.get("user_filters"), [])
        keyword_filters = self._clean_json_list(rule.get("keyword_filters"), [])
        notify_channels = self._clean_json_list(rule.get("notify_channels"), ["in_app", "email"])
        if not notify_channels:
            notify_channels = ["in_app"]
        cooldown_sec = max(0, min(86400, util.safe_int(rule.get("cooldown_sec"), 60)))
        hit_count = max(0, util.safe_sqlite_int(rule.get("hit_count"), 0))
        last_hit_at = util.safe_float(rule.get("last_hit_at"), 0.0)
        created_at = util.safe_float(rule.get("created_at"), 0.0) or now
        updated_at = util.safe_float(rule.get("updated_at"), 0.0) or now
        raw_meta = rule.get("meta")
        meta_json = raw_meta if isinstance(raw_meta, str) else util.json_dumps(
            raw_meta if isinstance(raw_meta, dict) else {}
        )
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT INTO watch_rules (name, enabled, scope_kind, scope_key,"
                " target_events, ip_filters, user_filters, keyword_filters,"
                " notify_channels, cooldown_sec, hit_count, last_hit_at,"
                " created_at, updated_at, meta)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    name, enabled, scope_kind, scope_key,
                    util.json_dumps(target_events), util.json_dumps(ip_filters),
                    util.json_dumps(user_filters), util.json_dumps(keyword_filters),
                    util.json_dumps(notify_channels), cooldown_sec, hit_count,
                    last_hit_at, created_at, updated_at, meta_json,
                ),
            )
            row = conn.execute(
                "SELECT * FROM watch_rules WHERE id=?", (cur.lastrowid,)
            ).fetchone()
        if row is None:
            raise RuntimeError("写入监控规则失败")
        return self._decode_rule(dict(row))

    def update_watch_rule(self, rule_id: int, **fields) -> Optional[dict]:
        rid = _opt_sqlite_id(rule_id)
        if rid is None:
            return None
        allowed = {
            "name", "enabled", "scope_kind", "scope_key",
            "target_events", "ip_filters", "user_filters", "keyword_filters",
            "notify_channels", "cooldown_sec", "hit_count", "last_hit_at", "meta",
        }
        list_fields = {
            "target_events", "ip_filters", "user_filters",
            "keyword_filters", "notify_channels",
        }
        sets: List[str] = []
        args: List = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "name":
                value = str(value or "").strip()[:120]
            elif key == "enabled":
                value = 1 if value else 0
            elif key == "scope_kind":
                value = str(value or "all").strip().lower()[:32]
            elif key == "scope_key":
                value = str(value or "").strip()[:120]
            elif key in list_fields:
                cleaned = self._clean_json_list(value, [])
                if key == "target_events" and not cleaned:
                    cleaned = ["post", "reply"]
                elif key == "notify_channels" and not cleaned:
                    cleaned = ["in_app"]
                value = util.json_dumps(cleaned)
            elif key == "cooldown_sec":
                value = max(0, min(86400, util.safe_int(value, 60)))
            elif key == "hit_count":
                value = max(0, util.safe_sqlite_int(value, 0))
            elif key == "last_hit_at":
                value = util.safe_float(value, 0.0)
            elif key == "meta" and not isinstance(value, str):
                value = util.json_dumps(value if isinstance(value, dict) else {})
            sets.append("%s=?" % key)
            args.append(value)
        if not sets:
            return self.get_watch_rule(rid)
        sets.append("updated_at=?")
        args.append(time.time())
        args.append(rid)
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE watch_rules SET %s WHERE id=?" % ", ".join(sets), tuple(args)
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM watch_rules WHERE id=?", (rid,)
            ).fetchone()
        return self._rule_out(dict(row) if row else None)

    def get_watch_rule(self, rule_id: int) -> Optional[dict]:
        rid = _opt_sqlite_id(rule_id)
        if rid is None:
            return None
        return self._rule_out(
            self._one("SELECT * FROM watch_rules WHERE id=?", (rid,))
        )

    def list_watch_rules(self, enabled_only: bool = False) -> List[dict]:
        sql = "SELECT * FROM watch_rules"
        if enabled_only:
            sql += " WHERE enabled=1"
        sql += " ORDER BY id DESC"
        return [self._decode_rule(r) for r in self._all(sql)]

    def count_watch_rules(self) -> Tuple[int, int]:
        """返回 (规则总数, 启用规则数)。"""
        row = self._one(
            "SELECT COUNT(*) AS total,"
            " COALESCE(SUM(CASE WHEN enabled=1 THEN 1 ELSE 0 END), 0) AS enabled"
            " FROM watch_rules"
        )
        return int((row or {}).get("total") or 0), int((row or {}).get("enabled") or 0)

    def delete_watch_rule(self, rule_id: int) -> bool:
        rid = _opt_sqlite_id(rule_id)
        if rid is None:
            return False
        cur = self._exec("DELETE FROM watch_rules WHERE id=?", (rid,))
        return cur.rowcount > 0

    def bump_rule_hit(self, rule_id: int, ts: Optional[float] = None) -> None:
        rid = _opt_sqlite_id(rule_id)
        if rid is None:
            return
        now = time.time()
        hit_ts = float(ts) if ts is not None else now
        self._exec(
            "UPDATE watch_rules SET hit_count=hit_count+1, last_hit_at=?, updated_at=?"
            " WHERE id=?",
            (hit_ts, now, rid),
        )

    def _prepare_alert_row(self, alert: dict, now: float) -> Tuple:
        raw_rule_id = alert.get("rule_id")
        rule_id = _opt_sqlite_id(raw_rule_id) if raw_rule_id is not None else None
        rule_name = str(alert.get("rule_name") or "").strip()[:120]
        event_kind = str(alert.get("event_kind") or "post").strip()[:32]
        reasons = self._clean_json_list(alert.get("matched_reasons"), [])
        title = str(alert.get("title") or "").strip()[:300]
        summary = str(alert.get("summary") or "").strip()[:1000]
        forum = str(alert.get("forum") or "").strip()[:120]
        tid = util.safe_sqlite_int(alert.get("tid"), 0)
        floor_no = util.safe_sqlite_int(alert.get("floor"), 0)
        sub_id = util.safe_sqlite_int(alert.get("sub_id"), 0)
        author = str(alert.get("author") or "").strip()[:120]
        author_id = util.safe_sqlite_int(alert.get("author_id"), 0)
        ip_address = str(alert.get("ip_address") or "").strip()[:64]
        url = str(alert.get("url") or "").strip()[:500]
        read = 1 if alert.get("read") else 0
        delivery_status = str(alert.get("delivery_status") or "in_app_only").strip()[:40]
        delivery_note = str(alert.get("delivery_note") or "").strip()[:500]
        email_subject = str(alert.get("email_subject") or "").strip()[:300]
        email_body = str(alert.get("email_body") or "")[:10000]
        dedupe_key = str(alert.get("dedupe_key") or "").strip()[:200]
        created_at = util.safe_float(alert.get("created_at"), 0.0) or now
        raw_payload = alert.get("payload")
        payload_json = raw_payload if isinstance(raw_payload, str) else util.json_dumps(
            raw_payload if isinstance(raw_payload, dict) else {}
        )
        return (
            rule_id, rule_name, event_kind, util.json_dumps(reasons),
            title, summary, forum, tid, floor_no, sub_id, author, author_id,
            ip_address, url, read, delivery_status, delivery_note,
            email_subject, email_body, dedupe_key, created_at, payload_json,
        )

    def add_alert(self, alert: dict) -> dict:
        now = time.time()
        values = self._prepare_alert_row(alert, now)
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT INTO alerts (rule_id, rule_name, event_kind, matched_reasons,"
                " title, summary, forum, tid, floor, sub_id, author, author_id,"
                " ip_address, url, read, delivery_status, delivery_note,"
                " email_subject, email_body, dedupe_key, created_at, payload)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                values,
            )
            row = conn.execute(
                "SELECT * FROM alerts WHERE id=?", (cur.lastrowid,)
            ).fetchone()
        if row is None:
            raise RuntimeError("写入告警失败")
        return self._decode_alert(dict(row))

    def enqueue_alerts(self, candidates: Iterable[dict]) -> int:
        """与楼层和已见进度在同一事务中写入候选，外部通知在提交后分发。"""
        now = time.time()
        rows = [(util.safe_sqlite_int(item.get("tid")), util.json_dumps(item), now)
                for item in candidates]
        if not rows:
            return 0
        with self._tx() as conn:
            conn.executemany(
                "INSERT INTO alert_outbox(tid, candidate, created_at) VALUES (?, ?, ?)", rows
            )
        return len(rows)

    def pending_alerts(self, limit: int = 100, after_id: int = 0) -> List[Tuple[int, dict]]:
        rows = self._all(
            "SELECT id, candidate FROM alert_outbox WHERE id>? ORDER BY id LIMIT ?",
            (max(0, util.safe_sqlite_int(after_id)), max(1, min(500, util.safe_int(limit, 100)))),
        )
        return [(row["id"], util.json_loads(row["candidate"], {})) for row in rows]

    def pending_alert_count(self) -> int:
        return self._one("SELECT COUNT(*) AS n FROM alert_outbox")["n"]

    def pending_email_count(self) -> int:
        return self._one(
            "SELECT COUNT(*) AS n FROM alerts WHERE delivery_status IN"
            " ('email_queued','email_pending','email_cancelled')"
        )["n"]

    def ack_alerts(self, ids: Iterable[int]) -> None:
        rows = [(item,) for item in ids]
        if not rows:
            return
        with self._tx() as conn:
            conn.executemany("DELETE FROM alert_receipts WHERE outbox_id=?", rows)
            conn.executemany("DELETE FROM alert_outbox WHERE id=?", rows)

    def recover_pending_emails(self) -> int:
        """进程重启后无法确定在途邮件是否已被 SMTP 接收，避免自动重发。"""
        return self._exec(
            "UPDATE alerts SET delivery_status='email_unknown', delivery_note=?"
            " WHERE delivery_status='email_pending'",
            ("服务上次停止时邮件尚未确认，请核对收件情况",),
        ).rowcount

    def record_alert_atomic(
        self,
        rule_id: Optional[int],
        dedupe_key: str,
        cooldown_sec: int,
        alert: dict,
        event_text: str = "",
        event_payload: Optional[dict] = None,
        outbox_id: Optional[int] = None,
    ) -> Optional[dict]:
        """单事务完成冷却去重、告警入库、规则命中计数与事件日志；命中冷却返回 None。"""
        now = time.time()
        rid = _opt_sqlite_id(rule_id) if rule_id is not None else None
        key = str(dedupe_key or alert.get("dedupe_key") or "").strip()[:200]
        sec = max(0, util.safe_int(cooldown_sec, 0))
        draft = dict(alert)
        if rid is not None:
            draft["rule_id"] = rid
        if key:
            draft["dedupe_key"] = key
        values = self._prepare_alert_row(draft, now)
        created_at = values[20]

        with self._tx() as conn:
            if outbox_id is not None and rid is not None:
                # 收据覆盖同批部分成功、冷却为零和用户清空收件箱后的重试。
                receipt = conn.execute(
                    "INSERT OR IGNORE INTO alert_receipts(outbox_id, rule_id)"
                    " SELECT o.id, r.id FROM alert_outbox o JOIN watch_rules r"
                    " ON r.id=? AND r.enabled=1 AND r.created_at<=o.created_at WHERE o.id=?",
                    (rid, outbox_id),
                )
                if not receipt.rowcount:
                    return None
            if rid is not None and sec > 0 and key:
                cutoff = now - float(sec)
                hit = conn.execute(
                    "SELECT 1 AS ok FROM alerts WHERE rule_id=? AND dedupe_key=? AND created_at>=? LIMIT 1",
                    (rid, key, cutoff),
                ).fetchone()
                if hit is not None:
                    return None
            cur = conn.execute(
                "INSERT INTO alerts (rule_id, rule_name, event_kind, matched_reasons,"
                " title, summary, forum, tid, floor, sub_id, author, author_id,"
                " ip_address, url, read, delivery_status, delivery_note,"
                " email_subject, email_body, dedupe_key, created_at, payload)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                values,
            )
            row = conn.execute(
                "SELECT * FROM alerts WHERE id=?", (cur.lastrowid,)
            ).fetchone()
            if row is None:
                raise RuntimeError("写入告警失败")
            saved = self._decode_alert(dict(row))
            if rid is not None:
                conn.execute(
                    "UPDATE watch_rules SET hit_count=hit_count+1, last_hit_at=?, updated_at=?"
                    " WHERE id=?",
                    (created_at, now, rid),
                )
            if event_text:
                ev_payload = dict(event_payload or {})
                ev_payload.setdefault("alert_id", saved["id"])
                alert_payload = saved.get("payload") if isinstance(saved.get("payload"), dict) else {}
                ev_sid = _opt_sqlite_id(
                    ev_payload.get("source_id")
                    if ev_payload.get("source_id") is not None
                    else alert_payload.get("source_id")
                )
                ev_tid_raw = util.safe_sqlite_int(saved.get("tid"), 0)
                ev_tid = ev_tid_raw if ev_tid_raw > 0 else None
                conn.execute(
                    "INSERT INTO events (ts, source_id, tid, kind, text, payload)"
                    " VALUES (?,?,?,?,?,?)",
                    (now, ev_sid, ev_tid, "alert", str(event_text)[:500], util.json_dumps(ev_payload)),
                )
        return saved

    def get_alert(self, alert_id: int) -> Optional[dict]:
        aid = _opt_sqlite_id(alert_id)
        if aid is None:
            return None
        return self._alert_out(
            self._one("SELECT * FROM alerts WHERE id=?", (aid,))
        )

    @staticmethod
    def _alert_filter(unread_only: bool, rule_id: Optional[int], event_kind: str,
                      query: str) -> Tuple[str, List]:
        where: List[str] = []
        args: List = []
        if unread_only:
            where.append("read=0")
        if rule_id is not None:
            rid = _opt_sqlite_id(rule_id)
            if rid is None:
                return " WHERE 0", []
            where.append("rule_id=?")
            args.append(rid)
        ev = str(event_kind or "").strip()
        if ev:
            where.append("event_kind=?")
            args.append(ev)
        if query:
            # 使用字面子串匹配，避免把用户输入的 %、_ 当作通配符。
            where.append(
                "instr(lower(title || char(10) || summary || char(10) || author || char(10)"
                " || forum || char(10) || tid || char(10) || rule_name),lower(?))>0"
            )
            args.append(query)
        return (" WHERE " + " AND ".join(where) if where else ""), args

    def list_alerts(self, limit: int = 80, unread_only: bool = False,
                    rule_id: Optional[int] = None, event_kind: str = "",
                    offset: int = 0, query: str = "") -> List[dict]:
        lim = max(1, min(500, util.safe_int(limit, 80)))
        off = max(0, util.safe_sqlite_int(offset, 0))
        where, args = self._alert_filter(unread_only, rule_id, event_kind, query)
        sql = "SELECT * FROM alerts" + where
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        args.append(lim)
        if off > 0:
            sql += " OFFSET ?"
            args.append(off)
        return [self._decode_alert(r) for r in self._all(sql, args)]

    def inbox_page(self, limit: int, offset: int, **filters) -> dict:
        """页数据、过滤数量与版本来自同一快照，避免翻页期间等量增删造成漏项。"""
        with self._lock:
            own_snapshot = not self.conn.in_transaction
            if own_snapshot:
                self.conn.execute("BEGIN")
            try:
                rows = self.list_alerts(limit=limit, offset=offset, **filters)
                total = self.count_alerts()
                matched = self.count_alerts(**filters) if any(filters.values()) else total
                version = self._one("SELECT value FROM inbox_revision WHERE id=1")["value"]
                return {
                    "alerts": rows, "filtered_total": matched, "has_more": offset + len(rows) < matched,
                    "unread": self.count_unread_alerts(), "total": total, "inbox_revision": str(version),
                }
            finally:
                if own_snapshot:
                    self.conn.rollback()

    def count_unread_alerts(self) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM alerts WHERE read=0")
        return int((row or {}).get("n") or 0)

    def count_alerts(self, unread_only: bool = False, rule_id: Optional[int] = None,
                     event_kind: str = "", query: str = "") -> int:
        where, args = self._alert_filter(unread_only, rule_id, event_kind, query)
        row = self._one("SELECT COUNT(*) AS n FROM alerts" + where, args)
        return int((row or {}).get("n") or 0)

    def alert_changes(self, after_id: Optional[int]) -> dict:
        """只返回上次成功轮询后新增的未读数量和最新一条摘要。"""
        with self._lock:
            newest = self._one("SELECT COALESCE(MAX(id),0) AS id FROM alerts")["id"]
            result = {"cursor": max(newest, after_id or 0), "new_unread": 0, "latest": None}
            if after_id is None or newest <= after_id:
                return result
            row = self._one(
                "SELECT COUNT(*) AS n, MAX(id) AS last_id FROM alerts"
                " WHERE read=0 AND id>? AND id<=?", (after_id, newest),
            )
            if row["n"]:
                result["new_unread"] = row["n"]
                result["latest"] = self._one(
                    "SELECT id, rule_name, title, summary, author, ip_address, matched_reasons"
                    " FROM alerts WHERE id=?", (row["last_id"],),
                )
                latest = result["latest"]
                if latest:
                    latest["matched_reasons"] = self._clean_json_list(latest["matched_reasons"])
            return result

    def mark_alert_read(self, alert_id: int, read: bool = True) -> bool:
        aid = _opt_sqlite_id(alert_id)
        if aid is None:
            return False
        cur = self._exec(
            "UPDATE alerts SET read=? WHERE id=?",
            (1 if read else 0, aid),
        )
        return cur.rowcount > 0

    def mark_all_alerts_read(self) -> int:
        cur = self._exec("UPDATE alerts SET read=1 WHERE read=0")
        return cur.rowcount

    def delete_alert(self, alert_id: int) -> bool:
        aid = _opt_sqlite_id(alert_id)
        if aid is None:
            return False
        cur = self._exec("DELETE FROM alerts WHERE id=?", (aid,))
        return cur.rowcount > 0

    def clear_alerts(self, read_only: bool = False) -> int:
        if read_only:
            cur = self._exec("DELETE FROM alerts WHERE read=1")
        else:
            cur = self._exec("DELETE FROM alerts")
        return cur.rowcount

    def update_alert_delivery(self, alert_id: int, status: str, note: str = "") -> None:
        aid = _opt_sqlite_id(alert_id)
        if aid is None:
            return
        self._exec(
            "UPDATE alerts SET delivery_status=?, delivery_note=? WHERE id=?",
            (str(status or "").strip()[:40], str(note or "").strip()[:500], aid),
        )

    def recent_alert_exists(self, rule_id: int, dedupe_key: str, within_seconds: int) -> bool:
        rid = _opt_sqlite_id(rule_id)
        if rid is None:
            return False
        sec = util.safe_int(within_seconds, 0)
        key = str(dedupe_key or "").strip()
        if sec <= 0 or not key:
            return False
        cutoff = time.time() - float(sec)
        row = self._one(
            "SELECT 1 AS ok FROM alerts WHERE rule_id=? AND dedupe_key=? AND created_at>=? LIMIT 1",
            (rid, key, cutoff),
        )
        return bool(row)

    def find_user_replies(self, user_id: int, limit: int = 20) -> List[dict]:
        """从本地雷达已收录的楼层中检索指定用户的近期回复与楼中楼。"""
        uid_i = _opt_sqlite_id(user_id)
        if uid_i is None or uid_i <= 0:
            return []
        lim = max(1, min(60, util.safe_int(limit, 20)))
        rows = self._all(
            "SELECT f.tid, f.floor, f.sub_id, f.pid, f.content, f.ts, f.likes,"
            "       t.title AS thread_title, t.author AS thread_author,"
            "       t.author_id AS thread_author_uid,"
            "       t.forum AS thread_forum, t.create_ts AS thread_create_ts,"
            "       t.reply_num AS thread_reply_num,"
            "       (SELECT f1.content FROM floors f1"
            "         WHERE f1.tid=f.tid AND f1.floor=1 AND f1.sub_id=0 AND f1.deleted=0 LIMIT 1) AS thread_excerpt,"
            "       CASE WHEN f.sub_id > 0 THEN"
            "         COALESCE((SELECT fp.user_name FROM floors fp"
            "                    WHERE fp.tid=f.tid AND fp.floor=f.floor AND fp.sub_id=0"
            "                      AND fp.user_id != f.user_id AND fp.deleted=0 LIMIT 1), '')"
            "       ELSE '' END AS parent_author"
            "  FROM floors f"
            "  LEFT JOIN threads t ON f.tid = t.tid"
            " WHERE f.user_id=? AND f.deleted=0 AND (f.floor > 1 OR f.sub_id > 0)"
            " ORDER BY f.ts DESC, f.floor DESC, f.sub_id DESC LIMIT ?",
            (uid_i, lim),
        )
        return rows
