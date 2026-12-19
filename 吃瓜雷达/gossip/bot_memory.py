"""锐评 Bot 的认知混合记忆引擎：SQLite FTS5(BM25) + 可选语义向量(RRF 融合/可选 Rerank) + 认知蒸馏与冲突覆盖。"""

from __future__ import annotations

import math
import re
import time
import urllib.parse
from typing import Dict, List, Optional, Set, Tuple

from . import embed, util, vision


_MAX_THREADS = 400
_MAX_USERS = 400
_MAX_MEMES = 200
_MAX_EPISODES = 300
_MAX_BROWSE_SEEN = 1000
_MAX_IMAGE_CACHE = 500
_CJK_RE = re.compile(r"[\u3400-\u9fff]+")
_ALNUM_RE = re.compile(r"[a-z0-9_]{2,}", re.IGNORECASE)


def normalize_user_key(name: str) -> str:
    return " ".join(str(name or "").strip().lower().split())[:64]


def _compact_ws(text: str, limit: int) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def tokenize_for_fts(text: str) -> str:
    """将中文切分为双字 bigram、英文数字保留词元，让原生 SQLite FTS5 在中文黑话和型号上精准命中。"""
    src = str(text or "").lower()
    tokens: List[str] = []
    for word in _ALNUM_RE.findall(src):
        tokens.append(word[:32])
    for run in _CJK_RE.findall(src):
        if len(run) == 1:
            tokens.append(run)
        else:
            for idx in range(len(run) - 1):
                tokens.append(run[idx:idx + 2])
    return " ".join(tokens[:240])


def _fts_match_expr(text: str) -> str:
    raw_tokens = tokenize_for_fts(text).split()
    unique: List[str] = []
    seen = set()
    for tok in raw_tokens:
        if tok not in seen:
            seen.add(tok)
            unique.append('"' + tok.replace('"', "") + '"')
        if len(unique) >= 16:
            break
    return " OR ".join(unique)


def _normalize_image_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
        qs = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            if k.lower() not in ("tbpicau", "t", "timestamp", "sign")
        ]
        return urllib.parse.urlunsplit((
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path,
            urllib.parse.urlencode(qs),
            "",
        ))
    except ValueError:
        return raw


def _url_hash(url: str) -> str:
    norm = _normalize_image_url(url)
    return util.sha1(norm) if norm else ""


def _append_bounded(existing: str, item: str, *, sep: str = "；",
                    max_items: int = 3, max_chars: int = 280) -> str:
    piece = _compact_ws(item, max_chars)
    if not piece:
        return str(existing or "").strip()[:max_chars]
    parts = [p.strip() for p in str(existing or "").split(sep) if p.strip()]
    if piece in parts:
        parts.remove(piece)
    parts.append(piece)
    joined = sep.join(parts[-max_items:])
    return joined[-max_chars:] if len(joined) > max_chars else joined


def _parse_meme(raw) -> Tuple[str, str]:
    if isinstance(raw, dict):
        term = _compact_ws(raw.get("term") or raw.get("name") or "", 40)
        meaning = _compact_ws(raw.get("meaning") or raw.get("desc") or "", 120)
        return term, meaning
    if isinstance(raw, str):
        text = _compact_ws(raw, 160)
        for sep in ("=", "：", ":", "—", "-"):
            if sep in text:
                left, right = text.split(sep, 1)
                term, meaning = left.strip()[:40], right.strip()[:120]
                if len(term) >= 2 and meaning:
                    return term, meaning
    return "", ""


def _try_embed_blob(text: str, embed_cfg: Optional[dict]) -> Optional[bytes]:
    if not text or not embed.configured(embed_cfg):
        return None
    try:
        vec = embed.embed_text(text, embed_cfg, timeout=15.0)
        return embed.pack_vector(vec)
    except (embed.EmbedError, Exception):
        return None


def _decay_factor(updated_at: float, now: float) -> float:
    age_days = max(0.0, (now - float(updated_at or now)) / 86400.0)
    return 0.55 + 0.45 * math.exp(-age_days / 30.0)


class BotMemory:
    """按 Bot 账号隔离的记忆读写与混合检索层，所有表均设上限防止无限增长。"""

    def __init__(self, db) -> None:
        self.db = db

    def _sync_fts(self, conn, account: str, kind: str, item_key: str, raw_text: str) -> None:
        if not getattr(self.db, "has_fts5", False):
            return
        conn.execute(
            "DELETE FROM bot_memory_fts WHERE account=? AND kind=? AND item_key=?",
            (account, kind, item_key),
        )
        body = tokenize_for_fts(raw_text)
        if body:
            conn.execute(
                "INSERT INTO bot_memory_fts(account,kind,item_key,body) VALUES(?,?,?,?)",
                (account, kind, item_key, body),
            )

    def _delete_fts(self, conn, account: str, kind: str, item_key: str) -> None:
        if not getattr(self.db, "has_fts5", False):
            return
        conn.execute(
            "DELETE FROM bot_memory_fts WHERE account=? AND kind=? AND item_key=?",
            (account, kind, item_key),
        )

    def _evict_overflow(self, conn, account: str, table: str, pk_col: str, kind: str, limit: int) -> None:
        evicted = [
            r[0] for r in conn.execute(
                "SELECT %s FROM %s WHERE account=? ORDER BY updated_at DESC LIMIT -1 OFFSET ?" % (pk_col, table),
                (account, limit),
            ).fetchall()
        ]
        if not evicted:
            return
        placeholders = ",".join("?" for _ in evicted)
        conn.execute(
            "DELETE FROM %s WHERE account=? AND %s IN (%s)" % (table, pk_col, placeholders),
            (account, *evicted),
        )
        if getattr(self.db, "has_fts5", False):
            for key in evicted:
                conn.execute(
                    "DELETE FROM bot_memory_fts WHERE account=? AND kind=? AND item_key=?",
                    (account, kind, str(key)),
                )

    # ------------------------------------------------------------ 精确召回
    def recent_replies(self, account: str, limit: int = 8) -> List[str]:
        if not account:
            return []
        rows = self.db._all(
            "SELECT my_reply FROM bot_episodes WHERE account=? AND my_reply<>''"
            " ORDER BY id DESC LIMIT ?",
            (account, max(1, min(limit * 2, 40))),
        )
        out: List[str] = []
        seen = set()
        for row in rows:
            txt = str(row.get("my_reply") or "").strip()
            if txt and txt not in seen:
                seen.add(txt)
                out.append(txt)
            if len(out) >= limit:
                break
        return out

    def recall_thread(self, account: str, tid: int) -> str:
        if not account or not tid:
            return ""
        row = self.db._one(
            "SELECT summary, my_stance, reply_count FROM bot_thread_memory"
            " WHERE account=? AND tid=?",
            (account, tid),
        )
        if not row:
            return ""
        parts: List[str] = []
        if row.get("summary"):
            parts.append("前情：" + str(row["summary"])[:160])
        if row.get("my_stance"):
            parts.append("我之前说过：" + str(row["my_stance"])[:180])
        if row.get("reply_count"):
            parts.append("我已在此帖回过%d次" % int(row["reply_count"]))
        return "；".join(parts)

    def _format_user_row(self, row: dict) -> str:
        parts: List[str] = []
        if row.get("persona"):
            parts.append("画像：" + str(row["persona"])[:120])
        cnt = int(row.get("interactions") or 0)
        if cnt:
            parts.append("交手%d次" % cnt)
        if row.get("notes"):
            parts.append(str(row["notes"])[:180])
        return "，".join(parts)

    def recall_user(self, account: str, author: str) -> str:
        key = normalize_user_key(author)
        if not account or not key:
            return ""
        row = self.db._one(
            "SELECT persona, notes, interactions FROM bot_user_memory WHERE account=? AND user_key=?",
            (account, key),
        )
        return self._format_user_row(row) if row else ""

    def recall_users(self, account: str, authors: List[str], limit: int = 6) -> Dict[str, str]:
        if not account or not authors:
            return {}
        key_to_display: Dict[str, str] = {}
        for name in authors:
            display = str(name or "").strip()[:64]
            key = normalize_user_key(display)
            if key and key not in key_to_display:
                key_to_display[key] = display
            if len(key_to_display) >= 16:
                break
        if not key_to_display:
            return {}
        keys = list(key_to_display)
        placeholders = ",".join("?" for _ in keys)
        rows = self.db._all(
            "SELECT user_key, persona, notes, interactions FROM bot_user_memory"
            " WHERE account=? AND user_key IN (" + placeholders + ")",
            (account, *keys),
        )
        by_key = {row["user_key"]: self._format_user_row(row) for row in rows}
        out: Dict[str, str] = {}
        for key, display in key_to_display.items():
            memo = by_key.get(key)
            if memo:
                out[display] = memo
                if len(out) >= limit:
                    break
        return out

    # ------------------------------------------------------------ 跨帖混合联想召回
    def _load_candidate_row(self, account: str, kind: str, item_key: str) -> Optional[dict]:
        if kind == "thread":
            tid = util.safe_int(item_key, 0)
            row = self.db._one(
                "SELECT tid, title, summary, my_stance, importance, updated_at FROM bot_thread_memory"
                " WHERE account=? AND tid=?",
                (account, tid),
            )
            if not row:
                return None
            text = "[相关旧瓜] %s：%s" % (
                row.get("title") or str(tid),
                (row.get("summary") or row.get("my_stance") or "")[:140],
            )
            return {"text": text, "importance": float(row.get("importance") or 1.0),
                    "updated_at": float(row.get("updated_at") or 0)}
        if kind == "user":
            row = self.db._one(
                "SELECT display_name, persona, notes, interactions, importance, updated_at"
                " FROM bot_user_memory WHERE account=? AND user_key=?",
                (account, item_key),
            )
            if not row:
                return None
            text = "[相关熟人] %s：%s" % (row.get("display_name") or item_key, self._format_user_row(row)[:140])
            return {"text": text, "importance": float(row.get("importance") or 1.0),
                    "updated_at": float(row.get("updated_at") or 0)}
        if kind == "meme":
            row = self.db._one(
                "SELECT term, meaning, usage_count, updated_at FROM bot_memes"
                " WHERE account=? AND term=?",
                (account, item_key),
            )
            if not row:
                return None
            text = "[吧内热梗] %s：%s" % (row["term"], str(row.get("meaning") or "")[:120])
            imp = min(3.0, 1.0 + 0.25 * int(row.get("usage_count") or 1))
            return {"text": text, "importance": imp, "updated_at": float(row.get("updated_at") or 0)}
        return None

    def recall_related(self, account: str, query_text: str, *,
                       exclude_tid: int = 0, exclude_user: str = "",
                       limit: int = 4, embed_cfg: Optional[dict] = None) -> List[str]:
        """双路混合联想：FTS5(BM25 精确词/黑话) + 可选语义向量(余弦) -> RRF + 时间衰减 + 可选 Rerank。"""
        clean_q = _compact_ws(query_text, 400)
        if not account or not clean_q or limit <= 0:
            return []
        ex_tid = str(int(exclude_tid)) if exclude_tid else ""
        ex_user = normalize_user_key(exclude_user)

        # 外部网络向量化在锁外执行，避免阻塞 SQLite 读写。
        query_vec = None
        if embed.configured(embed_cfg):
            try:
                query_vec = embed.embed_text(clean_q, embed_cfg, timeout=15.0)
            except (embed.EmbedError, Exception):
                query_vec = None

        fts_ranks: Dict[Tuple[str, str], int] = {}
        vec_ranks: Dict[Tuple[str, str], int] = {}
        raw_blobs: List[Tuple[str, str, bytes]] = []
        now = time.time()

        with self.db._lock:
            # 1) FTS5 BM25 通道
            match_expr = _fts_match_expr(clean_q)
            if getattr(self.db, "has_fts5", False) and match_expr:
                try:
                    rows = self.db._all(
                        "SELECT kind, item_key, bm25(bot_memory_fts) AS rank"
                        " FROM bot_memory_fts WHERE account=? AND bot_memory_fts MATCH ?"
                        " ORDER BY rank ASC LIMIT 16",
                        (account, match_expr),
                    )
                    pos = 0
                    for row in rows:
                        key = (row["kind"], row["item_key"])
                        if (key[0] == "thread" and key[1] == ex_tid) or (key[0] == "user" and key[1] == ex_user):
                            continue
                        pos += 1
                        fts_ranks[key] = pos
                except Exception:
                    pass

            # 2) 仅取最近向量字节，释放 DB 锁后再做浮点余弦计算。
            if query_vec is not None:
                for kind, sql, cap in (
                    ("thread", "SELECT CAST(tid AS TEXT), embedding FROM bot_thread_memory"
                               " WHERE account=? AND embedding IS NOT NULL ORDER BY updated_at DESC LIMIT ?", 250),
                    ("user", "SELECT user_key, embedding FROM bot_user_memory"
                             " WHERE account=? AND embedding IS NOT NULL ORDER BY updated_at DESC LIMIT ?", 250),
                    ("meme", "SELECT term, embedding FROM bot_memes"
                             " WHERE account=? AND embedding IS NOT NULL ORDER BY updated_at DESC LIMIT ?", 150),
                ):
                    for k_val, blob in self.db.conn.execute(sql, (account, cap)).fetchall():
                        sk = str(k_val)
                        if (kind == "thread" and sk == ex_tid) or (kind == "user" and sk == ex_user):
                            continue
                        raw_blobs.append((kind, sk, blob))

        if query_vec is not None and raw_blobs:
            scored_vecs: List[Tuple[float, Tuple[str, str]]] = []
            for kind, sk, blob in raw_blobs:
                vec = embed.unpack_vector(blob)
                if not vec:
                    continue
                sim = embed.cosine(query_vec, vec)
                if sim >= 0.32:
                    scored_vecs.append((sim, (kind, sk)))
            scored_vecs.sort(key=lambda item: item[0], reverse=True)
            for rank_idx, (_, key) in enumerate(scored_vecs[:16], 1):
                vec_ranks[key] = rank_idx

        all_keys = set(fts_ranks) | set(vec_ranks)
        if not all_keys:
            return []

        fused: List[Tuple[float, str]] = []
        with self.db._lock:
            for kind, item_key in all_keys:
                meta = self._load_candidate_row(account, kind, item_key)
                if not meta:
                    continue
                rrf = 0.0
                if (kind, item_key) in fts_ranks:
                    rrf += 1.0 / (40.0 + fts_ranks[(kind, item_key)])
                if (kind, item_key) in vec_ranks:
                    rrf += 1.2 / (40.0 + vec_ranks[(kind, item_key)])
                imp_w = 0.8 + 0.2 * min(3.0, max(0.5, meta["importance"]))
                score = rrf * _decay_factor(meta["updated_at"], now) * imp_w
                fused.append((score, meta["text"]))

        fused.sort(key=lambda item: item[0], reverse=True)
        top_docs = [text for _, text in fused[:max(limit * 2, 8)]]

        # 4) 可选外部 Rerank 重排（在锁外）
        if embed_cfg and len(top_docs) > 1:
            reranked = embed.rerank(clean_q, top_docs, embed_cfg, top_n=limit)
            if reranked:
                reranked.sort(key=lambda pair: pair[1], reverse=True)
                return [top_docs[idx] for idx, _ in reranked[:limit]]

        return top_docs[:limit]

    def recall_for_reply(self, account: str, tid: int, author: str = "",
                         query_text: str = "", limit_recent: int = 8,
                         embed_cfg: Optional[dict] = None) -> dict:
        if not account:
            return {"thread_memory": "", "user_memory": "", "recent_replies": [], "related_memories": []}
        related = self.recall_related(
            account, query_text, exclude_tid=tid, exclude_user=author, limit=3, embed_cfg=embed_cfg,
        ) if query_text else []
        return {
            "thread_memory": self.recall_thread(account, tid),
            "user_memory": self.recall_user(account, author),
            "recent_replies": self.recent_replies(account, limit=limit_recent),
            "related_memories": related,
        }

    # ------------------------------------------------------------ 记忆写入与认知蒸馏
    def record_reply(self, account: str, *, tid: int, post_id: int = 0,
                     title: str = "", op_content: str = "", author: str = "",
                     target_text: str = "", my_reply: str = "", tone: str = "",
                     source: str = "inbox", reason: str = "",
                     memo: Optional[dict] = None, embed_cfg: Optional[dict] = None) -> None:
        if not account or not my_reply.strip():
            return
        now = time.time()
        clean_title = _compact_ws(title, 160)
        clean_op = _compact_ws(op_content, 220)
        clean_author = str(author or "").strip()[:64]
        clean_target = _compact_ws(target_text, 260)
        clean_reply = _compact_ws(my_reply, 120)
        clean_reason = _compact_ws(reason, 80)

        distilled = memo if isinstance(memo, dict) else {}
        thread_fact = _compact_ws(distilled.get("thread_fact") or "", 200)
        user_trait = _compact_ws(distilled.get("user_trait") or "", 120)
        meme_term, meme_meaning = _parse_meme(distilled.get("meme"))

        # 先在锁外算向量（可选，失败不影响落库）
        thread_embed_src = " ".join(filter(None, [clean_title, thread_fact or clean_op, clean_reply]))
        thread_blob = _try_embed_blob(thread_embed_src, embed_cfg) if tid else None
        user_key = normalize_user_key(clean_author)
        user_embed_src = " ".join(filter(None, [clean_author, user_trait, clean_target]))
        user_blob = _try_embed_blob(user_embed_src, embed_cfg) if user_key else None
        meme_blob = _try_embed_blob(meme_term + " " + meme_meaning, embed_cfg) if meme_term else None

        with self.db.atomic() as conn:
            conn.execute(
                "INSERT INTO bot_episodes(account,tid,post_id,target_author,target_text,"
                " my_reply,tone,source,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (account, int(tid or 0), int(post_id or 0), clean_author, clean_target,
                 clean_reply, str(tone or "")[:24], str(source or "inbox")[:24], now),
            )
            conn.execute(
                "DELETE FROM bot_episodes WHERE account=? AND id NOT IN ("
                " SELECT id FROM bot_episodes WHERE account=? ORDER BY id DESC LIMIT ?)",
                (account, account, _MAX_EPISODES),
            )

            if tid:
                existing_t = conn.execute(
                    "SELECT title, summary, my_stance, reply_count, importance, embedding"
                    " FROM bot_thread_memory WHERE account=? AND tid=?",
                    (account, int(tid)),
                ).fetchone()
                old_summary = (existing_t["summary"] if existing_t else "") or ""
                # 认知蒸馏产出 thread_fact 时优先覆盖旧摘要（事实反转/冲突消解）。
                if thread_fact:
                    summary = thread_fact
                else:
                    summary = old_summary or clean_op or clean_title
                    if clean_reason and clean_reason not in summary and len(summary) < 180:
                        summary = _append_bounded(summary, clean_reason, max_items=3, max_chars=240)
                old_stance = (existing_t["my_stance"] if existing_t else "") or ""
                stance = _append_bounded(old_stance, clean_reply, max_items=3, max_chars=260)
                count = (int(existing_t["reply_count"]) if existing_t else 0) + 1
                imp = min(3.0, (float(existing_t["importance"]) if existing_t else 1.0) + 0.2)
                final_title = clean_title or (existing_t["title"] if existing_t else "")
                final_blob = thread_blob if thread_blob is not None else (existing_t["embedding"] if existing_t else None)
                conn.execute(
                    "INSERT INTO bot_thread_memory(account,tid,title,summary,my_stance,"
                    " reply_count,importance,last_seen,updated_at,embedding) VALUES(?,?,?,?,?,?,?,?,?,?)"
                    " ON CONFLICT(account,tid) DO UPDATE SET title=excluded.title,"
                    " summary=excluded.summary,my_stance=excluded.my_stance,"
                    " reply_count=excluded.reply_count,importance=excluded.importance,"
                    " last_seen=excluded.last_seen,updated_at=excluded.updated_at,"
                    " embedding=COALESCE(excluded.embedding,bot_thread_memory.embedding)",
                    (account, int(tid), final_title, summary[:260], stance, count, imp, now, now, final_blob),
                )
                self._sync_fts(conn, account, "thread", str(int(tid)),
                               "%s %s %s" % (final_title, summary, stance))
                self._evict_overflow(conn, account, "bot_thread_memory", "tid", "thread", _MAX_THREADS)

            if user_key:
                existing_u = conn.execute(
                    "SELECT persona, notes, interactions, importance, embedding"
                    " FROM bot_user_memory WHERE account=? AND user_key=?",
                    (account, user_key),
                ).fetchone()
                snippet = "在「%s」说：%s" % (clean_title[:24] or str(tid), clean_target[:60])
                old_notes = (existing_u["notes"] if existing_u else "") or ""
                notes = _append_bounded(old_notes, snippet, max_items=3, max_chars=260)
                # 蒸馏出新的 user_trait 时覆盖更新结构化画像（消除陈旧矛盾）。
                persona = user_trait or ((existing_u["persona"] if existing_u else "") or "")
                interactions = (int(existing_u["interactions"]) if existing_u else 0) + 1
                imp = min(3.0, (float(existing_u["importance"]) if existing_u else 1.0) + 0.25)
                final_ublob = user_blob if user_blob is not None else (existing_u["embedding"] if existing_u else None)
                conn.execute(
                    "INSERT INTO bot_user_memory(account,user_key,display_name,persona,notes,"
                    " interactions,importance,last_tid,last_seen,updated_at,embedding)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?)"
                    " ON CONFLICT(account,user_key) DO UPDATE SET display_name=excluded.display_name,"
                    " persona=excluded.persona,notes=excluded.notes,interactions=excluded.interactions,"
                    " importance=excluded.importance,last_tid=excluded.last_tid,"
                    " last_seen=excluded.last_seen,updated_at=excluded.updated_at,"
                    " embedding=COALESCE(excluded.embedding,bot_user_memory.embedding)",
                    (account, user_key, clean_author, persona[:160], notes, interactions,
                     imp, int(tid or 0), now, now, final_ublob),
                )
                self._sync_fts(conn, account, "user", user_key,
                               "%s %s %s" % (clean_author, persona, notes))
                self._evict_overflow(conn, account, "bot_user_memory", "user_key", "user", _MAX_USERS)

            if meme_term and meme_meaning:
                conn.execute(
                    "INSERT INTO bot_memes(account,term,meaning,usage_count,last_seen,updated_at,embedding)"
                    " VALUES(?,?,?,1,?,?,?) ON CONFLICT(account,term) DO UPDATE SET"
                    " meaning=excluded.meaning,usage_count=bot_memes.usage_count+1,"
                    " last_seen=excluded.last_seen,updated_at=excluded.updated_at,"
                    " embedding=COALESCE(excluded.embedding,bot_memes.embedding)",
                    (account, meme_term, meme_meaning, now, now, meme_blob),
                )
                self._sync_fts(conn, account, "meme", meme_term, "%s %s" % (meme_term, meme_meaning))
                self._evict_overflow(conn, account, "bot_memes", "term", "meme", _MAX_MEMES)

    def record_thread_seen(self, account: str, tid: int, *, title: str = "",
                           summary: str = "", embed_cfg: Optional[dict] = None) -> None:
        if not account or not tid:
            return
        now = time.time()
        clean_title = _compact_ws(title, 160)
        clean_summary = _compact_ws(summary, 240)
        blob = _try_embed_blob("%s %s" % (clean_title, clean_summary), embed_cfg) if (clean_title or clean_summary) else None
        with self.db.atomic() as conn:
            existing = conn.execute(
                "SELECT title, summary, my_stance FROM bot_thread_memory WHERE account=? AND tid=?",
                (account, int(tid)),
            ).fetchone()
            if existing:
                new_title = clean_title or existing["title"]
                new_summary = existing["summary"] or clean_summary
                conn.execute(
                    "UPDATE bot_thread_memory SET title=?, summary=?, last_seen=?, updated_at=?,"
                    " embedding=COALESCE(?, embedding) WHERE account=? AND tid=?",
                    (new_title, new_summary, now, now, blob, account, int(tid)),
                )
                self._sync_fts(conn, account, "thread", str(int(tid)),
                               "%s %s %s" % (new_title, new_summary, existing["my_stance"] or ""))
            elif clean_title or clean_summary:
                conn.execute(
                    "INSERT INTO bot_thread_memory(account,tid,title,summary,my_stance,"
                    " reply_count,importance,last_seen,updated_at,embedding)"
                    " VALUES(?,?,?,?,'',0,1.0,?,?,?)",
                    (account, int(tid), clean_title, clean_summary, now, now, blob),
                )
                self._sync_fts(conn, account, "thread", str(int(tid)), "%s %s" % (clean_title, clean_summary))
                self._evict_overflow(conn, account, "bot_thread_memory", "tid", "thread", _MAX_THREADS)

    # ------------------------------------------------------------ 刷吧足迹
    def mark_seen(self, account: str, tid: int, post_id: int = 0, *,
                  action: str = "skip", reason: str = "") -> None:
        if not account or not tid:
            return
        now = time.time()
        with self.db.atomic() as conn:
            conn.execute(
                "INSERT INTO bot_browse_seen(account,tid,post_id,action,reason,seen_at)"
                " VALUES(?,?,?,?,?,?) ON CONFLICT(account,tid,post_id) DO UPDATE SET"
                " action=excluded.action,reason=excluded.reason,seen_at=excluded.seen_at",
                (account, int(tid), int(post_id or 0), str(action or "skip")[:24],
                 _compact_ws(reason, 120), now),
            )
            conn.execute(
                "DELETE FROM bot_browse_seen WHERE account=? AND rowid NOT IN ("
                " SELECT rowid FROM bot_browse_seen WHERE account=? ORDER BY seen_at DESC LIMIT ?)",
                (account, account, _MAX_BROWSE_SEEN),
            )

    def seen_tids(self, account: str, *, ttl_sec: float = 12 * 3600) -> Set[int]:
        if not account:
            return set()
        cutoff = time.time() - max(60.0, float(ttl_sec))
        rows = self.db._all(
            "SELECT DISTINCT tid FROM bot_browse_seen WHERE account=? AND seen_at>?",
            (account, cutoff),
        )
        return {int(row["tid"]) for row in rows if row.get("tid")}

    # ------------------------------------------------------------ 识图缓存
    def get_cached_image(self, url: str) -> Optional[dict]:
        digest = _url_hash(url)
        if not digest:
            return None
        row = self.db._one("SELECT * FROM bot_image_cache WHERE url_hash=?", (digest,))
        if not row:
            return None
        analysis = {
            "ocr_text": row.get("ocr_text") or "",
            "description": row.get("description") or "",
            "entities": util.json_loads(row.get("entities"), []) or [],
            "ocr_source": "model",
            "request_status": "ok",
            "parse_status": "ok",
        }
        return analysis if vision.is_valid_analysis(analysis) else None

    def put_cached_image(self, url: str, analysis: dict) -> None:
        digest = _url_hash(url)
        if not digest or not vision.is_valid_analysis(analysis):
            return
        now = time.time()
        with self.db.atomic() as conn:
            conn.execute(
                "INSERT INTO bot_image_cache(url_hash,url,ocr_text,description,entities,analyzed_at)"
                " VALUES(?,?,?,?,?,?) ON CONFLICT(url_hash) DO UPDATE SET"
                " ocr_text=excluded.ocr_text,description=excluded.description,"
                " entities=excluded.entities,analyzed_at=excluded.analyzed_at",
                (digest, _normalize_image_url(url)[:400],
                 str(analysis.get("ocr_text") or "")[:1200],
                 str(analysis.get("description") or "")[:400],
                 util.json_dumps(analysis.get("entities") or []), now),
            )
            conn.execute(
                "DELETE FROM bot_image_cache WHERE url_hash NOT IN ("
                " SELECT url_hash FROM bot_image_cache ORDER BY analyzed_at DESC LIMIT ?)",
                (_MAX_IMAGE_CACHE,),
            )

    # ------------------------------------------------------------ 面板视图、导出与清理
    def counts(self, account: str) -> Dict[str, int]:
        if not account:
            return {"threads": 0, "users": 0, "memes": 0, "episodes": 0, "browse": 0}
        row = self.db._one(
            "SELECT"
            " (SELECT COUNT(*) FROM bot_thread_memory WHERE account=?) AS threads,"
            " (SELECT COUNT(*) FROM bot_user_memory WHERE account=?) AS users,"
            " (SELECT COUNT(*) FROM bot_memes WHERE account=?) AS memes,"
            " (SELECT COUNT(*) FROM bot_episodes WHERE account=?) AS episodes,"
            " (SELECT COUNT(*) FROM bot_browse_seen WHERE account=?) AS browse",
            (account, account, account, account, account),
        ) or {}
        return {k: int(row.get(k) or 0) for k in ("threads", "users", "memes", "episodes", "browse")}

    def snapshot(self, account: str, limit: int = 25) -> dict:
        if not account:
            return {"threads": [], "users": [], "memes": [], "episodes": [], "browse": [],
                    "counts": self.counts(""), "fts5": bool(getattr(self.db, "has_fts5", False))}
        lim = max(1, min(int(limit), 100))
        with self.db._lock:
            threads = self.db._all(
                "SELECT tid,title,summary,my_stance,reply_count,importance,last_seen,updated_at,"
                " (embedding IS NOT NULL) AS vectorized FROM bot_thread_memory"
                " WHERE account=? ORDER BY updated_at DESC LIMIT ?",
                (account, lim),
            )
            users = self.db._all(
                "SELECT user_key,display_name,persona,notes,interactions,importance,last_tid,last_seen,updated_at,"
                " (embedding IS NOT NULL) AS vectorized FROM bot_user_memory"
                " WHERE account=? ORDER BY updated_at DESC LIMIT ?",
                (account, lim),
            )
            memes = self.db._all(
                "SELECT term,meaning,usage_count,last_seen,updated_at,"
                " (embedding IS NOT NULL) AS vectorized FROM bot_memes"
                " WHERE account=? ORDER BY updated_at DESC LIMIT ?",
                (account, lim),
            )
            episodes = self.db._all(
                "SELECT id,tid,post_id,target_author,target_text,my_reply,tone,source,created_at"
                " FROM bot_episodes WHERE account=? ORDER BY id DESC LIMIT ?",
                (account, lim),
            )
            browse = self.db._all(
                "SELECT tid,post_id,action,reason,seen_at FROM bot_browse_seen"
                " WHERE account=? ORDER BY seen_at DESC LIMIT ?",
                (account, lim),
            )
            counts = self.counts(account)
        for row in threads:
            row["tid"] = str(row["tid"])
            row["vectorized"] = bool(row.get("vectorized"))
        for row in users:
            row["last_tid"] = str(row["last_tid"])
            row["vectorized"] = bool(row.get("vectorized"))
        for row in memes:
            row["vectorized"] = bool(row.get("vectorized"))
        for row in episodes:
            row["tid"] = str(row["tid"])
            row["post_id"] = str(row["post_id"])
        for row in browse:
            row["tid"] = str(row["tid"])
            row["post_id"] = str(row["post_id"])
        return {
            "threads": threads, "users": users, "memes": memes, "episodes": episodes,
            "browse": browse, "counts": counts, "fts5": bool(getattr(self.db, "has_fts5", False)),
        }

    def export_markdown(self, account: str) -> str:
        """导出人类可读的 Markdown 记忆档案（借鉴 ReMe / memU 可观测理念）。"""
        snap = self.snapshot(account, limit=100)
        lines = ["# 锐评 Bot 记忆档案", ""]
        lines.append("## 吧友画像（%d）" % snap["counts"]["users"])
        if snap["users"]:
            for u in snap["users"]:
                persona = (" — " + u["persona"]) if u.get("persona") else ""
                lines.append("- **%s**（交手 %d 次）%s" % (u["display_name"] or u["user_key"], u["interactions"], persona))
                if u.get("notes"):
                    lines.append("  - 历史：%s" % u["notes"])
        else:
            lines.append("- 暂无")
        lines.append("")
        lines.append("## 帖子记忆（%d）" % snap["counts"]["threads"])
        if snap["threads"]:
            for t in snap["threads"]:
                lines.append("- **%s**（tid `%s`，已回 %d 次）" % (t["title"] or t["tid"], t["tid"], t["reply_count"]))
                if t.get("summary"):
                    lines.append("  - 前情：%s" % t["summary"])
                if t.get("my_stance"):
                    lines.append("  - 己方发言：%s" % t["my_stance"])
        else:
            lines.append("- 暂无")
        lines.append("")
        lines.append("## 吧内热梗（%d）" % snap["counts"]["memes"])
        if snap["memes"]:
            for m in snap["memes"]:
                lines.append("- **%s**：%s（出现 %d 次）" % (m["term"], m["meaning"], m["usage_count"]))
        else:
            lines.append("- 暂无")
        lines.append("")
        lines.append("## 近期发言（%d）" % snap["counts"]["episodes"])
        if snap["episodes"]:
            for e in snap["episodes"][:30]:
                lines.append("- 回 `%s`：「%s」 ← 原话：%s" % (
                    e["target_author"] or "吧友", e["my_reply"], (e["target_text"] or "")[:80],
                ))
        else:
            lines.append("- 暂无")
        lines.append("")
        return "\n".join(lines)

    def delete_item(self, account: str, kind: str, key: str) -> bool:
        if not account or not key:
            return False
        with self.db.atomic() as conn:
            if kind == "thread":
                tid = util.safe_int(key, 0)
                if tid <= 0:
                    return False
                cur = conn.execute("DELETE FROM bot_thread_memory WHERE account=? AND tid=?", (account, tid))
                self._delete_fts(conn, account, "thread", str(tid))
                return cur.rowcount > 0
            if kind == "user":
                user_key = normalize_user_key(key)
                if not user_key:
                    return False
                cur = conn.execute("DELETE FROM bot_user_memory WHERE account=? AND user_key=?", (account, user_key))
                self._delete_fts(conn, account, "user", user_key)
                return cur.rowcount > 0
            if kind == "meme":
                term = _compact_ws(key, 40)
                if not term:
                    return False
                cur = conn.execute("DELETE FROM bot_memes WHERE account=? AND term=?", (account, term))
                self._delete_fts(conn, account, "meme", term)
                return cur.rowcount > 0
            if kind == "episode":
                ep_id = util.safe_int(key, 0)
                if ep_id <= 0:
                    return False
                cur = conn.execute("DELETE FROM bot_episodes WHERE account=? AND id=?", (account, ep_id))
                return cur.rowcount > 0
        raise ValueError("不支持的记忆类型")

    def clear(self, account: str, scope: str = "all") -> None:
        if not account:
            return
        if scope not in ("all", "threads", "users", "memes", "episodes", "browse"):
            raise ValueError("不支持的清理范围")
        with self.db.atomic() as conn:
            if scope in ("all", "threads"):
                conn.execute("DELETE FROM bot_thread_memory WHERE account=?", (account,))
                if getattr(self.db, "has_fts5", False):
                    conn.execute("DELETE FROM bot_memory_fts WHERE account=? AND kind='thread'", (account,))
            if scope in ("all", "users"):
                conn.execute("DELETE FROM bot_user_memory WHERE account=?", (account,))
                if getattr(self.db, "has_fts5", False):
                    conn.execute("DELETE FROM bot_memory_fts WHERE account=? AND kind='user'", (account,))
            if scope in ("all", "memes"):
                conn.execute("DELETE FROM bot_memes WHERE account=?", (account,))
                if getattr(self.db, "has_fts5", False):
                    conn.execute("DELETE FROM bot_memory_fts WHERE account=? AND kind='meme'", (account,))
            if scope in ("all", "episodes"):
                conn.execute("DELETE FROM bot_episodes WHERE account=?", (account,))
            if scope in ("all", "browse"):
                conn.execute("DELETE FROM bot_browse_seen WHERE account=?", (account,))
