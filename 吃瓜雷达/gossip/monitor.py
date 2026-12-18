#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""监控引擎：盯帖 / 盯吧 / 盯人 / 盯热榜。

线程池 + 每个源自己的 next_due。发现新楼层/新帖/用户动态就入库、跑关键词、跑告警规则、记事件；
帖子里连续冒新楼时自动进入「直播加速」模式（15 秒一拉，持续 5 分钟）。
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Set, Tuple

from . import notifier as notifier_mod, tieba, util
from .media import MediaStore

DEFAULT_KEYWORDS = [
    "反转", "打脸", "实锤", "锤", "破防", "笑死", "绷不住", "离谱", "逆天",
    "急了", "删帖", "封号", "锁帖", "道歉", "澄清", "回应", "证据", "截图",
    "律师函", "报警", "起诉", "网暴", "瓜", "就这", "典",
]

BURST_SECONDS = 300
BURST_INTERVAL = 15
MAX_BACKOFF = 900
PRUNE_INTERVAL = 3600
IP_CACHE_TTL = 600.0
IP_CACHE_MAX = 500
FORUM_LAZY_IP_LIMIT = 10
ALERT_RETRY_INTERVAL = 30
ALERT_FAILURE = "告警分发失败"


class Monitor:
    def __init__(
        self,
        db,
        logger: Optional[logging.Logger] = None,
        workers: int = 4,
        media_store=None,
        notifier=None,
    ) -> None:
        self.db = db
        self.log = logger or logging.getLogger("guatan.monitor")
        self._workers = max(1, util.safe_int(workers, 4))
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._dispatch_lock = threading.Lock()
        self._alert_errors: Dict[int, str] = {}
        self._next: Dict[int, float] = {}
        self._kick_gen: Dict[int, int] = {}
        self._inflight: Set[int] = set()
        self._tbs_lock = threading.Lock()
        self._tbs_state: Dict[str, object] = {"cookie": "", "tbs": "", "ts": 0.0}
        self._ip_cache_lock = threading.Lock()
        self._ip_cache: OrderedDict[int, Tuple[float, str]] = OrderedDict()
        self._last_prune = 0.0
        self.pool: Optional[ThreadPoolExecutor] = ThreadPoolExecutor(
            max_workers=self._workers, thread_name_prefix="poll"
        )
        if media_store is not None:
            self.media = media_store
        else:
            root = os.path.join(os.path.dirname(os.path.abspath(db.path)), "media")
            self.media = MediaStore(db, root)
        if notifier is not None:
            self.notifier = notifier
        else:
            self.notifier = notifier_mod.AlertDispatcher(db, logger=self.log)
        self.thread: Optional[threading.Thread] = None
        self.started_at = 0.0
        self.last_error = ""

    # ---------------------------------------------------------------- 生命周期
    def start(self) -> None:
        with self._lifecycle_lock:
            if self.thread and self.thread.is_alive():
                return
            self._stop.clear()
            if self.pool is None or getattr(self.pool, "_shutdown", False):
                self.pool = ThreadPoolExecutor(
                    max_workers=self._workers, thread_name_prefix="poll"
                )
            if self.notifier is not None and hasattr(self.notifier, "start"):
                self.notifier.start()
            self.started_at = time.time()
            self.thread = threading.Thread(target=self._loop, name="monitor", daemon=True)
            self.thread.start()
            self.log.info("监控引擎启动")

    def stop(self) -> None:
        with self._lifecycle_lock:
            self._stop.set()
            thread = self.thread
            if thread and thread is not threading.current_thread():
                thread.join(timeout=10)
            self.thread = None
            pool = self.pool
            self.pool = None
            if pool is not None:
                try:
                    pool.shutdown(wait=True, cancel_futures=True)
                except TypeError:
                    pool.shutdown(wait=True)
            if self.notifier is not None and hasattr(self.notifier, "shutdown"):
                self.notifier.shutdown()
            self.log.info("监控引擎停止")

    def running(self) -> bool:
        return bool(self.thread and self.thread.is_alive() and not self._stop.is_set())

    def forget_source(self, sid: int) -> None:
        key = int(sid)
        with self._lock:
            self._next.pop(key, None)
            self._kick_gen.pop(key, None)

    # -------------------------------------------------------- 作者 IP 属地缓存
    def _get_cached_ip(self, uid: int) -> Tuple[bool, str]:
        uid_i = util.safe_int(uid, 0)
        if uid_i <= 0:
            return False, ""
        now = time.monotonic()
        with self._ip_cache_lock:
            entry = self._ip_cache.get(uid_i)
            if entry is None:
                return False, ""
            expires_at, ip_val = entry
            if now >= expires_at:
                self._ip_cache.pop(uid_i, None)
                return False, ""
            self._ip_cache.move_to_end(uid_i)
            return True, ip_val

    def _set_cached_ip(self, uid: int, ip_address: str) -> None:
        uid_i = util.safe_int(uid, 0)
        if uid_i <= 0:
            return
        now = time.monotonic()
        expires_at = now + IP_CACHE_TTL
        ip_clean = str(ip_address or "").strip()[:64]
        with self._ip_cache_lock:
            self._ip_cache[uid_i] = (expires_at, ip_clean)
            self._ip_cache.move_to_end(uid_i)
            expired = [k for k, (exp, _) in self._ip_cache.items() if now >= exp]
            for k in expired:
                self._ip_cache.pop(k, None)
            while len(self._ip_cache) > IP_CACHE_MAX:
                self._ip_cache.popitem(last=False)

    # ---------------------------------------------------------------- 配置读取
    def _monitor_cfg(self) -> dict:
        cfg = self.db.get_config("monitor", {}) or {}
        cfg.setdefault("max_pages", 40)
        cfg.setdefault("keywords", DEFAULT_KEYWORDS)
        cfg.setdefault("sub_pids", 40)
        cfg.setdefault("inc_sub_pids", 8)
        return cfg

    def _client(self) -> tieba.TiebaClient:
        tieba_cfg = self.db.get_config("tieba", {}) or {}
        cookie = util.normalize_cookie(tieba_cfg.get("cookie", ""))
        with self._tbs_lock:
            if self._tbs_state.get("cookie") != cookie:
                self._tbs_state["cookie"] = cookie
                self._tbs_state["tbs"] = ""
                self._tbs_state["ts"] = 0.0
        return tieba.TiebaClient(
            cookie=cookie,
            delay=util.safe_float(tieba_cfg.get("delay", 0.35), 0.35),
            log=lambda msg: self.log.info(msg),
            stop_event=self._stop,
            tbs_cache=self._tbs_state,
            tbs_lock=self._tbs_lock,
        )

    def _client_sleep(self, client) -> bool:
        """在两次贴吧外网请求间做节流等待；若监控已请求停止返回 True。"""
        if self._stop.is_set():
            return True
        sleep_fn = getattr(client, "_sleep", None)
        if callable(sleep_fn):
            delay = util.safe_float(getattr(client, "delay", 0.35), 0.35)
            return bool(sleep_fn(delay))
        return False

    # ------------------------------------------------------------------ 调度
    def kick(self, source_id: Optional[int] = None) -> None:
        with self._lock:
            if source_id is None:
                targets = set(self._next.keys()) | set(self._inflight)
                for sid in targets:
                    self._next[sid] = 0
                    self._kick_gen[sid] = self._kick_gen.get(sid, 0) + 1
            else:
                sid = int(source_id)
                self._next[sid] = 0
                self._kick_gen[sid] = self._kick_gen.get(sid, 0) + 1

    def _loop(self) -> None:
        next_retry = 0.0
        while not self._stop.is_set():
            try:
                now = time.time()
                if now >= next_retry:
                    next_retry = now + ALERT_RETRY_INTERVAL
                    try:
                        self._dispatch_pending()
                    except Exception as exc:
                        self.last_error = "%s：%s" % (ALERT_FAILURE, exc)
                        self.log.exception("补发告警失败")
                    try:
                        if hasattr(self.notifier, "retry_pending_emails"):
                            self.notifier.retry_pending_emails()
                    except Exception:
                        self.log.exception("重试待发送邮件失败")
                if now - self._last_prune >= PRUNE_INTERVAL:
                    try:
                        self.db.prune_history()
                    except Exception:
                        self.log.exception("清理历史记录失败")
                    self._last_prune = now

                enabled = self.db.enabled_sources()
                enabled_ids = {int(s["id"]) for s in enabled}
                with self._lock:
                    for stale in list(self._next.keys()):
                        if stale not in enabled_ids and stale not in self._inflight:
                            self._next.pop(stale, None)
                            self._kick_gen.pop(stale, None)

                for src in enabled:
                    if self._stop.is_set():
                        break
                    sid = int(src["id"])
                    with self._lock:
                        due = self._next.get(sid)
                        if due is None:
                            due = now + (2 if src["kind"] in ("thread", "user") else 10)
                            self._next[sid] = due
                        if due > now or sid in self._inflight:
                            continue
                        self._inflight.add(sid)
                        kick_gen = self._kick_gen.get(sid, 0)
                        self._next[sid] = now + 120  # 占位，成功后覆盖
                    try:
                        pool = self.pool
                        if self._stop.is_set() or pool is None:
                            with self._lock:
                                self._inflight.discard(sid)
                            break
                        pool.submit(self._run_source, src, kick_gen)
                    except Exception:
                        with self._lock:
                            self._inflight.discard(sid)
                        if self._stop.is_set():
                            break
                        raise
            except Exception as exc:  # 调度器自身不能死
                self.last_error = "%s: %s" % (type(exc).__name__, exc)
                self.log.exception("调度异常")
            self._stop.wait(1.5)

    def _dispatch_pending(self) -> None:
        """提交后逐项分发。按 ID 翻页，失败项保留到下轮，避免队首失败阻塞后续消息。"""
        with self._dispatch_lock:
            if self._stop.is_set():
                return
            remaining = self.db.pending_alert_count()
            after_id = 0
            errors: Dict[int, str] = {}
            sources = set(self._alert_errors)
            while remaining > 0 and not self._stop.is_set():
                batch = self.db.pending_alerts(limit=min(100, remaining), after_id=after_id)
                if not batch:
                    break
                for item_id, candidate in batch:
                    if self._stop.is_set():
                        return
                    sid = util.safe_int(candidate.get("source_id")) if isinstance(candidate, dict) else 0
                    sources.add(sid)
                    try:
                        if not isinstance(candidate, dict) or not candidate:
                            raise ValueError("待发候选内容无效")
                        self.notifier.evaluate_and_dispatch([dict(candidate, _outbox_id=item_id)])
                        self.db.ack_alerts([item_id])
                    except Exception as exc:
                        message = "%s：%s" % (ALERT_FAILURE, str(exc) or type(exc).__name__)
                        if sid not in errors:
                            self.log.warning("源 %s 待发记录 %s %s", sid, item_id, message)
                            errors[sid] = message
                    after_id = item_id
                remaining -= len(batch)

            # 重启补发可能发生在源的下次轮询之前。只恢复分发错误，保留采集错误。
            if self.last_error in self._alert_errors.values():
                self.last_error = ""
            self._alert_errors = errors
            for sid in sources:
                with self.db.atomic():
                    source = self.db.get_source(sid)
                    if not source or not source.get("enabled") or source["status"] == "fetching":
                        continue
                    previous = str(source.get("last_error") or "")
                    if previous and not previous.startswith(ALERT_FAILURE):
                        continue
                    if sid in errors:
                        self.db.update_source(sid, status="error", last_error=errors[sid][:300])
                    elif previous:
                        self.db.update_source(sid, status="ok", last_error="")

    def _active_source(self, src: dict) -> Optional[dict]:
        """仅在写事务中调用，旧轮询不得覆盖新请求、暂停或重建后的源。"""
        current = self.db.get_source(src["id"])
        if not current or not current.get("enabled"):
            return None
        if any(key in src and src[key] != current.get(key) for key in ("kind", "key", "created_at")):
            return None
        if "_generation" in src:
            if src["_generation"] != current["meta"].get("poll_generation"):
                return None
            if src.get("_scheduled") and current["status"] != "fetching":
                return None
        return current

    def _begin_poll(self, src: dict, scheduled: bool = False) -> Optional[dict]:
        if "_generation" in src:
            return src
        with self.db.atomic():
            current = self._active_source(src)
            if not current:
                return None
            meta = current["meta"]
            generation = util.safe_int(meta.get("poll_generation")) + 1
            meta["poll_generation"] = generation
            current["_generation"] = generation
            current["_scheduled"] = scheduled
            fields = {"meta": meta}
            if scheduled:
                fields["status"] = "fetching"
            self.db.update_source(current["id"], **fields)
            return current

    def _run_source(self, src: dict, kick_gen: Optional[int] = None) -> None:
        sid = int(src["id"])
        started = time.time()
        if kick_gen is None:
            with self._lock:
                kick_gen = self._kick_gen.get(sid, 0)
        try:
            if self._stop.is_set():
                return
            current = self._begin_poll(src, scheduled=True)
            if not current:
                self.forget_source(sid)
                return
            new_count = total = 0
            try:
                if current["kind"] == "thread":
                    new_count, total = self._poll_thread(current)
                elif current["kind"] == "forum":
                    new_count, total = self._poll_forum(current)
                elif current["kind"] == "user":
                    new_count, total = self._poll_user(current)
                else:
                    new_count, total = self._poll_hot(current)
                message = current.get("_poll_error") or self._alert_errors.get(sid, "")
            except Exception as exc:
                message = str(exc) or type(exc).__name__
            now = time.time()
            ms = int((now - started) * 1000)
            with self.db.atomic():
                latest = self._active_source(current)
                if not latest:
                    return
                if self._stop.is_set():
                    # 主动停机中断的轮询在重启时重试，保留停机前的状态。
                    self.db.update_source(sid, status=current["status"])
                    self.kick(sid)
                    return
                self.db.add_poll(sid, not message, ms, new_count, total, note=message)
                if message:
                    meta = dict(latest["meta"])
                    fails = util.safe_int(meta.get("fails")) + 1
                    meta["fails"] = fails
                    backoff = min(
                        MAX_BACKOFF,
                        max(60, util.safe_int(latest.get("interval"), 120) * (2 ** min(fails, 4))),
                    )
                    due = now + backoff
                    self.db.update_source(sid, status="error", last_poll=now,
                                          last_error=message[:300], meta=meta)
                    if current.get("status") != "error":
                        self.db.add_event("error", "监控失败：%s" % message,
                                          source_id=sid, tid=self._tid_of(current))
                else:
                    meta, due = self._compute_next_schedule(latest, new_count, now)
                    self.db.update_source(sid, status="ok", last_poll=now, last_ok=now,
                                          last_error="", meta=meta)
            with self._lock:
                if self._kick_gen.get(sid, 0) == kick_gen:
                    self._next[sid] = due
            if message:
                self.last_error = message
                self.log.warning("源 %s 失败（第 %d 次，%ds 后重试）：%s", sid, fails, backoff, message)
            else:
                self.log.info("源 %s(%s) 完成：新增 %d，共 %d，%dms",
                              sid, current["kind"], new_count, total, ms)
        except Exception as exc:
            self.last_error = str(exc) or type(exc).__name__
            self.log.exception("记录源 %s 轮询状态失败", sid)
        finally:
            with self._lock:
                self._inflight.discard(sid)

    @staticmethod
    def _compute_next_schedule(current: dict, new_count: int, now: float) -> Tuple[dict, float]:
        meta = dict(current.get("meta") or {})
        meta["fails"] = 0
        burst_until = util.safe_float(meta.get("burst_until"), 0.0)
        if new_count:
            burst_until = max(burst_until, now + BURST_SECONDS)
        meta["burst_until"] = burst_until
        interval = util.safe_int(current.get("interval"), 120)
        due = now + (BURST_INTERVAL if burst_until > now or meta.get("gap") else interval)
        if burst_until and burst_until <= now:
            meta["burst_until"] = 0
        return meta, due

    @staticmethod
    def _tid_of(src: dict) -> Optional[int]:
        if src.get("kind") == "thread":
            return util.safe_int(src.get("key")) or None
        return None

    # -------------------------------------------------------------- 盯帖流程
    def _emit_floor_events(self, src: dict, tid: int, meta: dict,
                           new_floors: List[dict]) -> None:
        mains = [f for f in new_floors if not f.get("sub_id")]
        subs = [f for f in new_floors if f.get("sub_id")]
        if not (mains or subs):
            return
        sid = int(src["id"])
        title = meta.get("title") or ("帖子 %d" % tid)
        if mains:
            numbers = sorted(util.safe_int(f.get("floor"), 0) for f in mains)
            span = "#%d" % numbers[0] if len(numbers) == 1 else "#%d–#%d" % (numbers[0], numbers[-1])
            text = "《%s》新增 %d 楼（%s）" % (title, len(mains), span)
            if subs:
                text += "，%d 条楼中楼" % len(subs)
            payload = {"floors": numbers[:50], "subs": len(subs)}
        else:
            sub_floors = sorted({util.safe_int(f.get("floor"), 0) for f in subs})
            span = "#%d" % sub_floors[0] if len(sub_floors) == 1 else "#%d–#%d" % (sub_floors[0], sub_floors[-1])
            text = "《%s》新增 %d 条楼中楼（%s）" % (title, len(subs), span)
            payload = {"floors": sub_floors[:50], "subs": len(subs)}
        self.db.add_event("new_floors", text, source_id=sid, tid=tid, payload=payload)
        self._keyword_scan(src, tid, mains + subs)
        op_new = [f for f in (mains + subs) if f.get("is_op")]
        if op_new:
            self.db.add_event(
                "op",
                "楼主更新了：%s" % util.one_line(op_new[-1].get("content"), 80),
                source_id=sid, tid=tid,
                payload={"floor": op_new[-1].get("floor")},
            )
        self._enqueue_floor_alerts(src, tid, meta, new_floors)

    def _enqueue_floor_alerts(self, src: dict, tid: int, meta: dict,
                              new_floors: List[dict]) -> None:
        if not new_floors or self.notifier is None:
            return
        sid = int(src["id"])
        title = meta.get("title") or ("帖子 %d" % tid)
        forum_name = str(meta.get("forum") or "").strip()
        if not forum_name:
            saved = self.db.get_thread(tid)
            forum_name = str((saved or {}).get("forum") or "").strip()
        url = "https://tieba.baidu.com/p/%d" % tid
        candidates: List[dict] = []
        for f in new_floors:
            floor_no = util.safe_int(f.get("floor"), 0)
            sub_id = util.safe_int(f.get("sub_id"), 0)
            pid = util.safe_int(f.get("pid"), 0)
            uid = util.safe_int(f.get("user_id"), 0)
            ip_addr = str(f.get("ip_address") or "").strip()
            if uid > 0 and ip_addr:
                self._set_cached_ip(uid, ip_addr)
            content = str(f.get("content") or "")
            author_disp = str(f.get("user") or "").strip()
            author_raw = str(f.get("author_name") or author_disp).strip()
            reply_id = sub_id if sub_id > 0 else pid
            dedupe_key = (
                "reply:%d:%d" % (tid, reply_id)
                if reply_id > 0
                else "reply:%d:%d:%d" % (tid, floor_no, sub_id)
            )
            candidates.append({
                "event_kind": "reply",
                "source_id": sid,
                "forum": forum_name,
                "tid": tid,
                "floor": floor_no,
                "sub_id": sub_id,
                "pid": pid,
                "title": title,
                "content": content,
                "summary": content,
                "author": author_disp,
                "author_name": author_raw,
                "author_id": uid,
                "tieba_uid": str(f.get("tieba_uid") or "").strip(),
                "ip_address": ip_addr,
                "url": url,
                "ts": util.safe_int(f.get("ts"), 0),
                "dedupe_key": dedupe_key,
            })
        self.db.enqueue_alerts(candidates)

    def _register_floor_media(self, tid: int, floors: List[dict], full: bool = False) -> int:
        """增量路径只为新增带图楼层登记媒体，避免高频全帖扫库。"""
        if not floors:
            return 0
        if full:
            if any(f.get("media") or util.safe_int(f.get("images"), 0) > 0 for f in floors):
                return self.media.register_thread(tid)
            return 0
        rows: List[dict] = []
        needs_fallback = False
        for floor in floors:
            items = floor.get("media")
            if isinstance(items, list) and items:
                for item in items:
                    if not isinstance(item, dict) or not item.get("url"):
                        continue
                    rows.append({
                        "tid": tid,
                        "floor": floor.get("floor") or 0,
                        "sub_id": floor.get("sub_id") or 0,
                        "pid": floor.get("pid") or 0,
                        "pic_id": item.get("pic_id") or "",
                        "url": item.get("url") or "",
                        "origin_url": item.get("origin_url") or "",
                        "width": item.get("width") or 0,
                        "height": item.get("height") or 0,
                    })
            elif util.safe_int(floor.get("images"), 0) > 0:
                needs_fallback = True
        if needs_fallback:
            return self.media.register_thread(tid)
        return self.db.add_media(rows) if rows else 0

    def _finish_thread_poll(
        self,
        src: dict,
        tid: int,
        meta: dict,
        old_meta: dict,
        floors: List[dict],
        new_floors: List[dict],
        pages: int,
        is_initial: bool,
    ) -> Tuple[int, int]:
        sid = int(src["id"])
        if is_initial:
            if meta.get("title"):
                self.db.update_source(sid, title=meta["title"])
            if new_floors:
                self.db.add_event(
                    "import",
                    "入库《%s》：%d 楼（%d 页）" % (meta["title"], len(floors), pages),
                    source_id=sid, tid=tid,
                    payload={"floors": len(floors), "pages": pages},
                )
            return 0, len(floors)
        if meta.get("title") and meta["title"] != old_meta.get("title"):
            self.db.update_source(sid, title=meta["title"])
            self.db.add_event(
                "title",
                "标题改了：《%s》→《%s》" % (old_meta.get("title"), meta["title"]),
                source_id=sid, tid=tid,
            )
        self._emit_floor_events(src, tid, meta, new_floors)
        return len(new_floors), len(floors)

    def _record_scan(self, src: dict, state: dict, tid: int, bundle: dict,
                     attempted_at: float, max_pages: int) -> None:
        floors = bundle["floors"]
        mains = [f["floor"] for f in floors if not f.get("sub_id")]
        pages = util.safe_int(bundle.get("pages"))
        total = util.safe_int(bundle.get("total_pages"))
        valid = bool(mains and not bundle.get("aborted") and not self._stop.is_set())
        complete = valid and bundle.get("complete") is True and pages == total and total > 0
        capped = valid and 0 < pages < total and pages >= max_pages
        state["scan"] = {
            "attempted_at": attempted_at, "pages": pages, "total_pages": total,
            "min_floor": min(mains, default=0), "max_floor": max(mains, default=0),
            "pending": not complete, "capped": capped,
        }
        self.db.record_scan(tid, complete, pages)
        if not complete:
            if capped:
                # 正序前缀达到上限，下一轮从倒序页补齐余下区间。
                state["last_floor"] = max(mains)
            else:
                src["_poll_error"] = bundle.get("error") or "全量采集不完整，等待补抓"
            return

        deleted = self.db.mark_missing_deleted(tid, [(n, 0) for n in mains])
        if deleted:
            self.db.add_event(
                "deleted", "《%s》发现 %d 个已删除楼层" % (bundle["meta"]["title"], deleted),
                source_id=src["id"], tid=tid, payload={"count": deleted},
            )
        state["last_floor"] = max(mains)
        state.pop("gap", None)

    def _poll_thread(self, src: dict):
        src = self._begin_poll(src)
        if not src:
            return 0, 0
        sid = int(src["id"])
        tid = util.safe_int(src["key"])
        if not tid:
            raise tieba.TiebaError("监控源的 tid 不合法")
        row = self.db.get_thread(tid)
        state = src["meta"]
        cfg = self._monitor_cfg()
        client = self._client()
        max_pages = max(1, util.safe_int(cfg.get("max_pages"), 40))
        attempted_at = time.time()
        full_scanned = util.safe_float((row or {}).get("full_scanned"))
        scan = state.get("scan") or {}
        gap = state.get("gap")
        # 超长帖先补尾部，避免每轮反复抓取同一段正序前缀。上限提高后立即重扫。
        capped = (scan.get("capped") and max_pages <= util.safe_int(scan.get("pages"))
                  and attempted_at - util.safe_float(scan.get("attempted_at")) < 6 * 3600)
        deep = not row or (not gap and not capped and (
            row.get("scan_pending") or scan.get("pending") or not full_scanned
            or attempted_at - full_scanned > 6 * 3600
        ))
        if deep:
            try:
                bundle = client.fetch_thread_pb(tid, max_pages=max_pages)
            except Exception:
                # 首页失败也要保留尝试时间和零页覆盖，不能推进最后一次完整扫描。
                with self.db.atomic():
                    latest = self._active_source(src)
                    if latest:
                        self._record_scan(src, latest["meta"], tid, {"floors": []},
                                          attempted_at, max_pages)
                        self.db.update_source(sid, meta=latest["meta"])
                raise
        else:
            last_floor = util.safe_int(state.get("last_floor")) or self._max_floor(tid)
            has_first = self.db._one(
                "SELECT 1 AS ok FROM floors WHERE tid=? AND floor=1 AND sub_id=0 AND deleted=0",
                (tid,),
            )
            options = {"resume": gap} if gap else {}
            bundle = client.fetch_new(tid, last_floor, include_first=not has_first, **options)
        floors = bundle["floors"]
        meta = bundle["meta"]
        if util.safe_int(meta.get("tid")) != tid:
            raise tieba.TiebaError("返回的帖子与监控源不匹配")
        client.hydrate_subs(
            tid, floors, op_id=meta.get("author_id") or 0,
            max_pids=(util.safe_int(cfg.get("sub_pids"), 40) if deep
                      else util.safe_int(cfg.get("inc_sub_pids"), 8)),
            log=self.log.info,
        )

        with self.db.atomic():
            latest = self._active_source(src)
            if not latest:
                return 0, 0
            state = latest["meta"]
            if deep and not floors:
                self._record_scan(src, state, tid, bundle, attempted_at, max_pages)
                self.db.update_source(sid, meta=state)
                return 0, 0
            self.db.upsert_thread(meta)
            new_floors = self.db.upsert_floors(tid, floors)
            if deep:
                self._record_scan(src, state, tid, bundle, attempted_at, max_pages)
            else:
                state["last_floor"] = bundle.get("last_floor") or self._max_floor(tid)
                if bundle.get("gap"):
                    state["gap"] = bundle["gap"]
                else:
                    state.pop("gap", None)
                if bundle.get("error"):
                    src["_poll_error"] = bundle["error"]
            self.db.refresh_thread_counts(tid)
            self._register_floor_media(tid, floors if deep else new_floors, full=deep)
            if state.get("importing"):
                # 分批建立基线时，后续批次仍属于首次入库。
                result = 0, len(floors)
            else:
                result = self._finish_thread_poll(
                    latest, tid, meta, row or {}, floors, new_floors,
                    util.safe_int(bundle.get("pages"), 1), not row,
                )
            if not row or state.get("importing"):
                if (deep and state["scan"]["pending"]) or state.get("gap"):
                    state["importing"] = True
                else:
                    state.pop("importing", None)
            self.db.update_source(sid, meta=state)
        self._dispatch_pending()
        return result

    def _max_floor(self, tid: int) -> int:
        row = self.db._one(
            "SELECT MAX(floor) AS f FROM floors WHERE tid=? AND sub_id=0 AND deleted=0",
            (tid,),
        )
        return int((row or {}).get("f") or 0)

    def _keyword_scan(self, src: dict, tid: int, floors: List[dict]) -> None:
        raw_keywords = (src.get("meta") or {}).get("keywords")
        if raw_keywords is None:
            raw_keywords = self._monitor_cfg().get("keywords")
        if raw_keywords is None:
            raw_keywords = DEFAULT_KEYWORDS
        keywords = [str(item or "").strip() for item in raw_keywords if str(item or "").strip()]
        if not keywords:
            return
        hits = []
        for floor in floors:
            content = floor.get("content") or ""
            for kw in keywords:
                if kw in content:
                    hits.append((kw, floor))
                    break
        for kw, floor in hits[:5]:
            self.db.add_event(
                "keyword",
                "关键词「%s」命中 #%s @%s：%s" % (
                    kw, floor.get("floor"), floor.get("user") or "匿名",
                    util.clip(floor.get("content"), 90)),
                source_id=src["id"], tid=tid,
                payload={"keyword": kw, "floor": floor.get("floor")},
            )

    # -------------------------------------------------------------- 盯吧流程
    def _needs_forum_ip_lookup(self, forum_name: str, kw: str) -> bool:
        try:
            rules = self.db.list_watch_rules(enabled_only=True)
        except Exception:
            return False
        for rule in rules:
            if not rule.get("ip_filters"):
                continue
            events = [str(e).strip().lower() for e in (rule.get("target_events") or ["post", "reply"])]
            if "post" not in events:
                continue
            sk = str(rule.get("scope_kind") or "all").strip().lower()
            if sk == "all":
                return True
            if sk == "forum":
                rkey = str(rule.get("scope_key") or "").strip()
                if notifier_mod.forum_matches(rkey, forum_name) or notifier_mod.forum_matches(rkey, kw):
                    return True
        return False

    def _enrich_forum_ips(self, client, fresh: List[dict]) -> None:
        queried = 0
        for thread in fresh:
            if self._stop.is_set():
                break
            if str(thread.get("ip_address") or "").strip():
                uid_known = util.safe_int(thread.get("author_id"), 0)
                if uid_known > 0:
                    self._set_cached_ip(uid_known, str(thread["ip_address"]))
                continue
            author_id = util.safe_int(thread.get("author_id"), 0)
            if author_id <= 0:
                continue
            hit, cached_ip = self._get_cached_ip(author_id)
            if hit:
                thread["ip_address"] = cached_ip
                continue
            if queried >= FORUM_LAZY_IP_LIMIT:
                continue
            if queried > 0 and self._client_sleep(client):
                break
            queried += 1
            try:
                prof = client.user_profile(author_id)
            except Exception as exc:
                self.log.debug("补查吧新帖作者 %d IP 失败：%s", author_id, exc)
                continue
            ip_addr = str(prof.get("ip_address") or "").strip()
            self._set_cached_ip(author_id, ip_addr)
            thread["ip_address"] = ip_addr
            if not thread.get("author"):
                thread["author"] = str(prof.get("nickname") or prof.get("username") or "").strip()
            if not thread.get("author_name") and prof.get("username"):
                thread["author_name"] = str(prof.get("username") or "").strip()
            if not thread.get("tieba_uid") and prof.get("tieba_uid"):
                thread["tieba_uid"] = str(prof.get("tieba_uid") or "").strip()

    def _enqueue_forum_alerts(self, sid: int, forum_name: str, fresh: List[dict]) -> None:
        if self.notifier is None or not fresh:
            return
        candidates: List[dict] = []
        for thread in fresh:
            tid_i = util.safe_int(thread.get("tid"), 0)
            if tid_i <= 0:
                continue
            title = str(thread.get("title") or "").strip()
            abstract = str(thread.get("abstract") or "").strip()
            candidates.append({
                "event_kind": "post",
                "source_id": sid,
                "forum": forum_name,
                "tid": tid_i,
                "floor": 0,
                "sub_id": 0,
                "title": title,
                "content": abstract or title,
                "summary": abstract or title,
                "author": str(thread.get("author") or "").strip(),
                "author_name": str(thread.get("author_name") or "").strip(),
                "author_id": util.safe_int(thread.get("author_id"), 0),
                "tieba_uid": str(thread.get("tieba_uid") or "").strip(),
                "ip_address": str(thread.get("ip_address") or "").strip(),
                "url": "https://tieba.baidu.com/p/%d" % tid_i,
                "ts": util.safe_int(thread.get("create_ts") or thread.get("last_ts"), 0),
                "dedupe_key": "post:%d" % tid_i,
            })
        self.db.enqueue_alerts(candidates)

    def _auto_watch_forum_threads(self, src: dict, kw: str, meta: dict,
                                  threads: List[dict], fresh: List[dict]) -> None:
        sid = int(src["id"])
        min_replies = util.safe_int(meta.get("min_replies"), 30)
        want = (meta.get("keyword") or "").strip()
        known = {s["key"] for s in self.db.list_sources() if s["kind"] == "thread"}
        candidates = set(meta.get("watch_pending") or [])
        candidates.update(str(t["tid"]) for t in fresh)
        pending = []
        added = 0
        for thread in threads:
            tid_str = str(thread["tid"])
            if tid_str not in candidates or tid_str in known:
                continue
            if (added >= 3 or (want and want not in thread["title"])
                    or thread["reply_num"] < min_replies):
                pending.append(tid_str)
                continue
            known.add(tid_str)
            added += 1
            self.db.add_source(
                "thread", tid_str, title=thread["title"],
                note="由盯吧「%s」自动转入" % kw,
                interval=util.safe_int(src.get("interval"), 300),
            )
            self.db.add_event(
                "auto_watch",
                "自动开盯《%s》（%d 回复）" % (util.clip(thread["title"], 30), thread["reply_num"]),
                source_id=sid, tid=thread["tid"],
            )
        # 只重评仍在列表中的候选，已转入或手工移除的监控源不重复创建。
        meta["watch_pending"] = pending

    def _poll_forum(self, src: dict):
        src = self._begin_poll(src)
        if not src:
            return 0, 0
        sid = int(src["id"])
        kw = str(src["key"])
        client = self._client()
        data = client.forum_threads(kw, rn=30)
        forum_name = str(data.get("forum") or kw).strip()
        meta = src["meta"]
        initialized = meta.get("initialized", "seen_tids" in meta)
        seen = {str(x) for x in (meta.get("seen_tids") or []) if str(x)}
        threads = [
            t for t in (data.get("threads") or [])
            if isinstance(t, dict) and util.safe_int(t.get("tid"), 0) > 0
        ]
        fresh = [t for t in threads if initialized and str(t["tid"]) not in seen]
        if fresh and self._needs_forum_ip_lookup(forum_name, kw):
            self._enrich_forum_ips(client, fresh)

        with self.db.atomic():
            latest = self._active_source(src)
            if not latest:
                return 0, 0
            meta = latest["meta"]
            if fresh:
                top = sorted(fresh, key=lambda t: -t["reply_num"])[:3]
                self.db.add_event(
                    "forum",
                    "吧「%s」冒出新帖 %d 个：%s" % (
                        forum_name, len(fresh),
                        "、".join("《%s》" % util.clip(t["title"], 22) for t in top)),
                    source_id=sid, payload={"tids": [t["tid"] for t in fresh]})
                self._enqueue_forum_alerts(sid, forum_name, fresh)
            if initialized and meta.get("auto_watch"):
                self._auto_watch_forum_threads(latest, kw, meta, threads, fresh)
            new_items = [str(t["tid"]) for t in threads]
            old_items = [str(x) for x in (meta.get("seen_tids") or []) if str(x)]
            meta["seen_tids"] = list(dict.fromkeys(new_items + old_items))[:300]
            meta["initialized"] = True
            self.db.update_source(sid, meta=meta, title="吧：%s" % forum_name)
        self._dispatch_pending()
        return len(fresh), len(threads)

    # -------------------------------------------------------------- 盯人流程
    @staticmethod
    def _user_thread_key(item: dict) -> str:
        tid = util.safe_int(item.get("tid"), 0)
        if tid > 0:
            return str(tid)
        pid = util.safe_int(item.get("pid"), 0)
        return str(pid) if pid > 0 else ""

    @staticmethod
    def _user_reply_key(item: dict) -> str:
        pid = util.safe_int(item.get("pid"), 0)
        if pid > 0:
            return str(pid)
        tid = util.safe_int(item.get("tid"), 0)
        ts = util.safe_int(item.get("ts"), 0)
        if tid > 0:
            return "%d:%d:%s" % (tid, ts, notifier_mod.reply_content_hash(item))
        return ""

    def _fetch_user_feeds(self, client, uid: int, previous: dict) -> Optional[Tuple[dict, dict, dict]]:
        try:
            profile = client.user_profile(uid)
            profile_error = ""
        except Exception as exc:
            profile = previous
            profile_error = str(exc) or type(exc).__name__
        username = str(profile.get("username") or "").strip()
        nickname = str(profile.get("nickname") or username).strip()
        info = {
            "uid": uid,
            "username": username,
            "nickname": nickname,
            "tieba_uid": str(profile.get("tieba_uid") or "").strip(),
            "portrait": str(profile.get("portrait") or "").strip(),
            "ip_address": "" if profile_error else str(profile.get("ip_address") or "").strip(),
            "display_name": nickname or username or ("用户 %d" % uid),
            "error": profile_error,
        }
        if "intro" in profile:
            info["intro"] = str(profile.get("intro") or "").strip()

        results = []
        for is_thread in (True, False):
            if self._client_sleep(client):
                return None
            try:
                result = client.user_posts(uid, is_thread=is_thread, pn=1, rn=15)
                if not result.get("hidden") and not isinstance(result.get("items"), list):
                    raise tieba.TiebaError("动态列表缺失")
            except Exception as exc:
                result = {"error": str(exc) or type(exc).__name__}
            results.append(result)
        return info, results[0], results[1]

    def _emit_user_updates(
        self,
        sid: int,
        info: dict,
        new_threads: List[dict],
        new_replies: List[dict],
        old_ip: str,
        ip_changed: bool,
    ) -> int:
        uid = info["uid"]
        display_name = info["display_name"]
        username = info["username"]
        tieba_uid = info["tieba_uid"]
        ip_address = info["ip_address"]
        new_count = 0
        candidates: List[dict] = []

        if new_threads:
            new_count += len(new_threads)
            self.db.add_event(
                "user_post",
                "用户「%s」发布新帖 %d 个：%s" % (
                    display_name, len(new_threads),
                    "、".join(
                        "《%s》" % util.clip(it.get("title") or it.get("content") or "无题", 24)
                        for it in new_threads[:3]
                    ),
                ),
                source_id=sid,
                tid=util.safe_int(new_threads[0].get("tid"), 0) or None,
                payload={
                    "uid": uid,
                    "tids": [util.safe_int(it.get("tid"), 0) for it in new_threads[:10]],
                    "ip_address": ip_address,
                },
            )
            for it in new_threads:
                tid_i = util.safe_int(it.get("tid"), 0)
                tkey = self._user_thread_key(it)
                title = str(it.get("title") or "").strip()
                content = str(it.get("content") or "").strip()
                candidates.append({
                    "event_kind": "post",
                    "source_id": sid,
                    "forum": str(it.get("forum") or "").strip(),
                    "tid": tid_i,
                    "floor": 0,
                    "sub_id": 0,
                    "pid": util.safe_int(it.get("pid"), 0),
                    "title": title,
                    "content": content or title,
                    "summary": content or title,
                    "author": display_name,
                    "author_name": username,
                    "author_id": uid,
                    "tieba_uid": tieba_uid,
                    "ip_address": ip_address,
                    "url": ("https://tieba.baidu.com/p/%d" % tid_i) if tid_i > 0 else "",
                    "ts": util.safe_int(it.get("ts"), 0),
                    "dedupe_key": ("post:%d" % tid_i) if tid_i > 0 else ("user_post:%d:%s" % (uid, tkey)),
                })

        if new_replies:
            new_count += len(new_replies)
            self.db.add_event(
                "user_reply",
                "用户「%s」发表新回复 %d 条：%s" % (
                    display_name, len(new_replies),
                    util.one_line(new_replies[0].get("content") or new_replies[0].get("title") or "", 80),
                ),
                source_id=sid,
                tid=util.safe_int(new_replies[0].get("tid"), 0) or None,
                payload={
                    "uid": uid,
                    "count": len(new_replies),
                    "ip_address": ip_address,
                },
            )
            for it in new_replies:
                tid_i = util.safe_int(it.get("tid"), 0)
                pid_i = util.safe_int(it.get("pid"), 0)
                rkey = self._user_reply_key(it)
                title = str(it.get("title") or "").strip()
                content = str(it.get("content") or "").strip()
                dedupe_key = (
                    "reply:%d:%d" % (tid_i, pid_i)
                    if (tid_i > 0 and pid_i > 0)
                    else "user_reply:%d:%s" % (uid, rkey)
                )
                candidates.append({
                    "event_kind": "reply",
                    "source_id": sid,
                    "forum": str(it.get("forum") or "").strip(),
                    "tid": tid_i,
                    "floor": 0,
                    "sub_id": 0,
                    "pid": pid_i,
                    "title": title,
                    "content": content,
                    "summary": content or title,
                    "author": display_name,
                    "author_name": username,
                    "author_id": uid,
                    "tieba_uid": tieba_uid,
                    "ip_address": ip_address,
                    "url": ("https://tieba.baidu.com/p/%d" % tid_i) if tid_i > 0 else "",
                    "ts": util.safe_int(it.get("ts"), 0),
                    "dedupe_key": dedupe_key,
                })

        if ip_changed:
            new_count += 1
            self.db.add_event(
                "user_ip",
                "用户「%s」IP 属地变更：%s → %s" % (display_name, old_ip, ip_address),
                source_id=sid,
                payload={"uid": uid, "old_ip": old_ip, "new_ip": ip_address},
            )
            candidates.append({
                "event_kind": "ip_change",
                "source_id": sid,
                "forum": "",
                "tid": 0,
                "floor": 0,
                "sub_id": 0,
                "title": "用户「%s」IP 属地变更" % display_name,
                "content": "IP 属地由「%s」变更为「%s」" % (old_ip, ip_address),
                "summary": "IP 属地由「%s」变更为「%s」" % (old_ip, ip_address),
                "author": display_name,
                "author_name": username,
                "author_id": uid,
                "tieba_uid": tieba_uid,
                "ip_address": ip_address,
                "old_ip": old_ip,
                "new_ip": ip_address,
                "url": "",
                "ts": int(time.time()),
                "dedupe_key": "ip_change:%d:%s->%s" % (uid, old_ip, ip_address),
            })

        if candidates and self.notifier is not None:
            self.db.enqueue_alerts(candidates)
        return new_count

    def _update_user_feed(self, meta: dict, result: dict, is_thread: bool) -> Tuple[List[dict], int]:
        """主题和回复独立建立基线。可见的空列表也算成功，失败时保留原进度。"""
        prefix = "posts" if is_thread else "replies"
        seen_key = "seen_threads" if is_thread else "seen_replies"
        key_for = self._user_thread_key if is_thread else self._user_reply_key
        old = [str(x) for x in (meta.get(seen_key) or []) if str(x)]
        hidden_key = prefix + "_hidden"
        ready_key = prefix + "_initialized"
        # 老库共用 initialized，隐藏且无记录时不能据此断言该路曾经可见。
        ready = meta.setdefault(ready_key, bool(meta.get("initialized") and
                                               (old or not meta.get(hidden_key))))
        if result.get("error"):
            meta[prefix + "_error"] = result["error"]
            return [], 0
        meta.pop(prefix + "_error", None)
        if result.get("notice"):
            meta[prefix + "_notice"] = str(result["notice"])
        else:
            meta.pop(prefix + "_notice", None)
        was_hidden = meta.get(hidden_key)
        meta[hidden_key] = bool(result.get("hidden"))
        if meta[hidden_key]:
            meta.setdefault(prefix + "_hidden_since", meta.get(prefix + "_visible_at") or time.time())
            return [], 0

        since = meta.pop(prefix + "_hidden_since", None)
        seen = set(old)
        fresh = []
        keys = []
        for item in result["items"]:
            if not isinstance(item, dict) or (not is_thread and item.get("is_thread")):
                continue
            key = key_for(item)
            if not key:
                continue
            keys.append(key)
            if key in seen:
                continue
            seen.add(key)
            if not is_thread and ":" in key:
                legacy = key.rsplit(":", 1)[0]
                if legacy in seen:
                    # 旧标记缺少正文，只抵扣一条并立即换成带摘要的键。
                    seen.remove(legacy)
                    continue
            if was_hidden:
                # 仅在有明确的时间边界时补报隐藏期间的新动态。
                if since and util.safe_int(item.get("ts")) > since:
                    fresh.append(item)
            elif ready:
                fresh.append(item)
        retained = [key for key in old if key in seen]
        meta[seen_key] = list(dict.fromkeys(keys + retained))[:200 if is_thread else 300]
        meta[ready_key] = True
        meta[prefix + "_visible_at"] = time.time()
        return fresh, len(keys)

    def _poll_user(self, src: dict):
        src = self._begin_poll(src)
        if not src:
            return 0, 0
        sid = int(src["id"])
        uid = util.safe_int(src.get("key"), 0)
        if uid <= 0:
            raise tieba.TiebaError("监控源的用户 ID 不合法")

        fetched = self._fetch_user_feeds(self._client(), uid, src["meta"].get("user") or {})
        if fetched is None:
            return 0, 0
        info, posts_res, replies_res = fetched
        errors = [
            "%s：%s" % (name, result["error"])
            for name, result in (("资料", info), ("主题", posts_res), ("回复", replies_res))
            if result.get("error")
        ]
        if errors:
            src["_poll_error"] = "，".join(errors)
        with self.db.atomic():
            latest = self._active_source(src)
            if not latest:
                return 0, 0
            meta = latest["meta"]
            old_ip = str(meta.get("last_ip") or (meta.get("user") or {}).get("ip_address") or "").strip()
            ip_ready = meta.get("ip_initialized", bool(meta.get("initialized") and old_ip))
            ip = info["ip_address"]
            ip_changed = bool(ip_ready and ip and old_ip and ip != old_ip)
            if info["error"]:
                meta["ip_error"] = info["error"]
            else:
                meta.pop("ip_error", None)
                user = {k: info[k] for k in ("username", "nickname", "tieba_uid", "portrait", "ip_address")}
                user["uid"] = str(uid)
                meta["user"] = user
                if ip:
                    meta["last_ip"] = ip
                    meta["ip_initialized"] = True
                self._set_cached_ip(uid, ip)
                snap = dict(user, platform="tieba")
                if "intro" in info:
                    snap["intro"] = info["intro"]
                self.db.record_profile_snapshot(snap)
            new_threads, n_threads = self._update_user_feed(meta, posts_res, True)
            new_replies, n_replies = self._update_user_feed(meta, replies_res, False)
            meta["initialized"] = bool(meta["posts_initialized"] or meta["replies_initialized"])
            new_count = self._emit_user_updates(sid, info, new_threads, new_replies, old_ip, ip_changed)
            title = str(latest.get("title") or "").strip()
            if not info["error"] and (not title or title.startswith("用户：")):
                title = "用户：%s" % info["display_name"]
            self.db.update_source(sid, meta=meta, title=title)
        self._dispatch_pending()
        return new_count, n_threads + n_replies

    # ------------------------------------------------------------- 热榜流程
    def _poll_hot(self, src: dict):
        src = self._begin_poll(src)
        if not src:
            return 0, 0
        sid = int(src["id"])
        topics = self._client().hot_topics(limit=20)
        with self.db.atomic():
            latest = self._active_source(src)
            if not latest:
                return 0, 0
            meta = latest["meta"]
            old_list = [str(x) for x in (meta.get("seen") or []) if str(x)]
            seen = set(old_list)
            fresh = [t for t in topics if str(t["tid"]) not in seen]
            if seen and fresh:
                self.db.add_event(
                    "hot",
                    "热榜上新：%s" % "、".join(util.clip(t["title"], 18) for t in fresh[:3]),
                    source_id=sid, payload={"topics": [t["title"] for t in fresh[:10]]})
            new_items = [str(t["tid"]) for t in topics]
            meta["seen"] = list(dict.fromkeys(new_items + old_list))[:150]
            meta["hot"] = topics[:20]
            self.db.update_source(sid, meta=meta, title="贴吧热榜")
        return (len(fresh) if seen else 0), len(topics)

    # ---------------------------------------------------------------- 状态
    def status(self, *, compact: bool = False) -> dict:
        now = time.time()
        with self._lock:
            inflight = sorted(self._inflight)
            nxt = {} if compact else {str(k): round(v - now, 1) for k, v in self._next.items()}
        return {
            "running": self.running(),
            "started_at": self.started_at,
            "uptime": int(now - self.started_at) if self.started_at else 0,
            "inflight": inflight,
            "next_in": nxt,
            "pending_alerts": self.db.pending_alert_count(),
            "pending_emails": self.db.pending_email_count(),
            "last_error": next(iter(self._alert_errors.values()), self.last_error),
        }
