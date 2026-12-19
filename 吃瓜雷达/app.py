#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""贴吧工具箱 · 瓜田雷达本地服务。

零依赖（Python 3.9+ 标准库），`python3 app.py` 或根目录 `python3 server.py` 即可启动：
  - 贴吧/网易云查档、历史快照追踪与安全头像代理
  - 创意工坊（旧版主页名片、批量 ID 拼图、空白代码、岁时倒数与星语）
  - 福利抽奖与可复核公证（单次 / 分轮 / TL 核验码 / 离线重放）
  - 瓜田雷达（盯帖 / 盯吧 / 盯人 / 热榜、识图、多贴聚类、四种切瓜报告）
  - 提醒监控（IP 属地 / 用户 / 关键词组合规则、站内收件箱、桌面通知与邮件预留）
"""
from __future__ import annotations

import argparse
import base64
import functools
import gzip
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import mimetypes
import os
import re
import secrets
import shlex
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional, Set, Tuple

from gossip import claw, db, embed, image, linker, llm, media, monitor, notifier, prompts, render, replybot
from gossip import summarize, util, vision

ROOT = os.path.dirname(os.path.abspath(__file__))
_PARENT_ROOT = os.path.dirname(ROOT)
REPO_ROOT = (
    _PARENT_ROOT
    if os.path.isdir(os.path.join(_PARENT_ROOT, "toolbox")) and not os.path.isdir(os.path.join(ROOT, "toolbox"))
    else ROOT
)
for _sys_p in (REPO_ROOT, ROOT):
    if _sys_p not in sys.path:
        sys.path.insert(0, _sys_p)

try:
    from toolbox import ToolboxError, confine_path, safe_confined_path
    from toolbox import workshop as tb_workshop
    from toolbox.lottery_service import LotteryService
    from toolbox.profile import ProfileService
    TOOLBOX_AVAILABLE = True
except ImportError as _tb_exc:  # 允许在仅含吃瓜雷达子目录的最小环境中独立运行
    if os.path.isdir(os.path.join(REPO_ROOT, "toolbox")):
        logging.getLogger("guatan").warning("工具箱模块加载失败，相关路由将返回 503：%s", _tb_exc)
    ToolboxError = ()  # type: ignore
    confine_path = None  # type: ignore
    safe_confined_path = None  # type: ignore
    tb_workshop = None  # type: ignore
    LotteryService = None  # type: ignore
    ProfileService = None  # type: ignore
    TOOLBOX_AVAILABLE = False

STATIC_DIR = (
    os.path.join(REPO_ROOT, "web")
    if os.path.isdir(os.path.join(REPO_ROOT, "web"))
    else os.path.join(ROOT, "static")
)
DATA_DIR = os.path.join(ROOT, "data")
VERSION = "2.0.0"

INDEX_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data: blob:; "
    "connect-src 'self'; "
    "frame-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'self'"
)

MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_IMPORT_BYTES = 16 * 1024 * 1024
MAX_COVER_INLINE_BYTES = 10 * 1024 * 1024
CLI_CACHE_TTL = 60.0
JOB_HISTORY_TTL = 1800.0
MAX_JOB_RESULT_BYTES = 256 * 1024
MAX_RULE_META_BYTES = 16 * 1024
MAX_RULE_META_KEYS = 50

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_VALID_RULE_SCOPES = frozenset({"all", "forum", "thread", "user"})
_VALID_RULE_EVENTS = frozenset({"post", "reply", "ip_change"})
_VALID_NOTIFY_CHANNELS = frozenset({"in_app", "email"})
_VALID_EMAIL_SECURITY = frozenset({"ssl", "starttls", "none"})
_VALID_USER_ID_TYPES = frozenset({"auto", "username", "uid", "tieba_uid"})
_DIGITS_UID_RE = re.compile(r"^[0-9]{1,16}$")
_INT_RE = re.compile(r"^-?[0-9]+$")
_RULE_SPLIT_RE = re.compile(r"[,，;；\n]+")
_EMAIL_ADDR_SPLIT_RE = re.compile(r"[,，;；\s]+")
_CTRL_NO_NL_RE = re.compile(r"[\r\n\x00]")
_CTRL_WS_RE = re.compile(r"[\s\x00-\x1f\x7f]")
_FORUM_PREFIX_RE = re.compile(r"^贴吧[:：]?\s*")
_SESSION_COOKIE_NAME = "guatan_session"
_COMPACT_JOB_KEYS = (
    "draw_id", "campaign_id", "round", "tid", "created_at", "seed", "result_sha256",
    "job_summary", "report_id", "title", "cover", "meta", "threads", "stories",
    "done", "failed", "total", "engine",
)


class HttpError(Exception):
    """可控 HTTP 错误，路由层直接映射为指定状态码。"""

    def __init__(self, status: int, message: str, headers: Optional[dict] = None) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)
        self.headers = dict(headers or {})


def _is_loopback_host(host: str) -> bool:
    h = str(host or "").strip().lower().strip("[]")
    if not h:
        return False
    if h in _LOOPBACK_HOSTS:
        return True
    try:
        return bool(ipaddress.ip_address(h).is_loopback)
    except ValueError:
        return False


def _cli_config_allowed() -> bool:
    return util.cli_config_allowed()


def _check_cli_activation(previous: dict, updated: dict) -> None:
    if _cli_config_allowed() or str(updated.get("type") or "").lower() != "cli":
        return
    if not updated.get("enabled", True):
        return
    if (str(previous.get("type") or "").lower() != "cli" or not previous.get("enabled", True)
            or not previous.get("command")):
        raise HttpError(403, "通过网页启用本地 CLI 需要设置 GUATAN_ALLOW_CLI_CONFIG=1")


def _normalize_existing_cmd(cmd) -> List[str]:
    if not cmd:
        return []
    if isinstance(cmd, list):
        return [str(x) for x in cmd if str(x)]
    if isinstance(cmd, str):
        try:
            return shlex.split(cmd)
        except ValueError:
            return cmd.split()
    return []


def _parse_incoming_command(raw_cmd, current_cmd) -> List[str]:
    """校验通过 Web API 传入的 CLI 命令：默认禁止修改，允许时强制走白名单。"""
    cur_list = _normalize_existing_cmd(current_cmd)
    parse_err: Optional[Exception] = None
    if raw_cmd in (None, "", []):
        inc_list: Optional[List[str]] = []
    elif isinstance(raw_cmd, str):
        try:
            inc_list = shlex.split(raw_cmd)
        except ValueError as exc:
            inc_list = None
            parse_err = exc
    elif isinstance(raw_cmd, list):
        if not all(isinstance(x, str) for x in raw_cmd):
            raise HttpError(400, "CLI 参数必须为字符串")
        inc_list = list(raw_cmd)
    else:
        raise HttpError(400, "CLI 命令必须是字符串或参数列表")

    changed = (inc_list is None) or (inc_list != cur_list)
    if not changed:
        return cur_list
    if not _cli_config_allowed():
        raise HttpError(403, "默认禁止通过 Web 接口修改 CLI 命令（需设置 GUATAN_ALLOW_CLI_CONFIG=1）")
    if parse_err is not None:
        raise HttpError(400, "CLI 命令语法非法：%s" % parse_err)
    if not inc_list:
        return []
    try:
        return util.validate_cli_command(inc_list)
    except ValueError as exc:
        raise HttpError(400, str(exc))


def _parse_host_header(raw_host: str) -> Tuple[str, Optional[int]]:
    text = str(raw_host or "").strip()
    if not text or re.search(r"[\s\r\n\x00/@?#]", text):
        raise HttpError(403, "Host 请求头非法")
    try:
        parsed = urllib.parse.urlsplit("http://" + text)
        port = parsed.port
    except ValueError:
        raise HttpError(403, "Host 请求头非法")
    if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        raise HttpError(403, "Host 请求头非法")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise HttpError(403, "Host 请求头非法")
    return host, port


def _parse_import_date(val) -> int:
    if not val:
        return 0
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return max(0, int(val))
    text = str(val).strip()
    if not text:
        return 0
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=util.TZ_INFO)
            return int(dt.timestamp())
        except ValueError:
            continue
    return 0


def _ensure_str(val, field: str, default: str = "") -> str:
    if val is None:
        return default
    if not isinstance(val, str):
        raise HttpError(400, "%s 必须是字符串" % field)
    return val


def _parse_bool(val, field: str, default: Optional[bool] = None) -> bool:
    if val is None:
        return False if default is None else bool(default)
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
        if not low and default is not None:
            return bool(default)
    raise HttpError(400, "%s 必须是布尔值" % field)


def _parse_int(
    val,
    field: str,
    *,
    default: Optional[int] = None,
    min_val: Optional[int] = None,
    max_val: Optional[int] = None,
    clamp: bool = False,
) -> int:
    if val is None or (isinstance(val, str) and not val.strip()):
        if default is not None:
            num = int(default)
        else:
            raise HttpError(400, "%s 不能为空" % field)
    elif isinstance(val, bool):
        raise HttpError(400, "%s 必须是整数" % field)
    elif isinstance(val, int):
        num = val
    elif isinstance(val, str):
        s = val.strip()
        if not _INT_RE.fullmatch(s):
            raise HttpError(400, "%s 必须是整数" % field)
        try:
            num = int(s)
        except ValueError:
            raise HttpError(400, "%s 整数过长" % field)
    else:
        raise HttpError(400, "%s 必须是整数" % field)

    if clamp:
        if min_val is not None and num < min_val:
            num = min_val
        if max_val is not None and num > max_val:
            num = max_val
        return num
    if min_val is not None and num < min_val:
        raise HttpError(400, "%s 不能小于 %d" % (field, min_val))
    if max_val is not None and num > max_val:
        raise HttpError(400, "%s 不能大于 %d" % (field, max_val))
    return num


def _parse_float(
    val,
    field: str,
    *,
    default: Optional[float] = None,
    min_val: Optional[float] = None,
    max_val: Optional[float] = None,
    clamp: bool = False,
) -> float:
    if val is None or (isinstance(val, str) and not val.strip()):
        if default is not None:
            num = float(default)
        else:
            raise HttpError(400, "%s 不能为空" % field)
    elif isinstance(val, bool):
        raise HttpError(400, "%s 必须是数字" % field)
    else:
        try:
            num = float(val)
        except (TypeError, ValueError):
            raise HttpError(400, "%s 必须是数字" % field)
    if not math.isfinite(num):
        raise HttpError(400, "%s 必须是有限数字" % field)
    if clamp:
        if min_val is not None and num < min_val:
            num = min_val
        if max_val is not None and num > max_val:
            num = max_val
        return num
    if min_val is not None and num < min_val:
        raise HttpError(400, "%s 不能小于 %s" % (field, min_val))
    if max_val is not None and num > max_val:
        raise HttpError(400, "%s 不能大于 %s" % (field, max_val))
    return num


def _normalize_forum_name(raw: str) -> str:
    """规范化吧名：去除前导「贴吧：」和尾部多余「吧」（保留单字与「吧务」「贴纸」）。"""
    name = _FORUM_PREFIX_RE.sub("", str(raw or "").strip()).strip()
    if len(name) > 1 and name.endswith("吧"):
        stripped = name[:-1].strip()
        if stripped:
            name = stripped
    return name


def _parse_import_row(line: str) -> Tuple[int, dict]:
    row = json.loads(line)
    if not isinstance(row, dict):
        raise HttpError(400, "每行必须是一个 JSON 对象")
    tid = _parse_int(row.get("tid"), "tid", min_val=1, max_val=util.SQLITE_INT_MAX)
    floor = _parse_int(row.get("floor"), "floor", min_val=1, max_val=util.SQLITE_INT_MAX)
    fields = {
        key: _parse_int(row.get(key), key, default=0, min_val=0, max_val=util.SQLITE_INT_MAX)
        for key in ("sub_id", "user_id", "pid", "ts", "likes", "sub_count")
    }
    if not fields["ts"] and row.get("date"):
        raw_date = row["date"]
        if isinstance(raw_date, (int, float)):
            fields["ts"] = _parse_int(raw_date, "date", min_val=0, max_val=util.SQLITE_INT_MAX)
        else:
            fields["ts"] = max(0, _parse_import_date(raw_date))
    user = row.get("nickname") or row.get("user_name") or row.get("user") or "匿名"
    fields.update(
        floor=floor, user=_ensure_str(user, "user"),
        content=_ensure_str(row.get("content"), "content"),
        is_op=_parse_bool(row.get("_is_op", row.get("is_op")), "is_op", default=False),
    )
    # JSON 转义可以生成无法写入 SQLite 的孤立代理字符，按坏行报告。
    fields["user"].encode("utf-8")
    fields["content"].encode("utf-8")
    return tid, fields


def _confine_rel_path(base_dir: str, rel_path: str) -> Optional[str]:
    if safe_confined_path is not None:
        return safe_confined_path(base_dir, rel_path)
    if not base_dir or not isinstance(rel_path, str) or not rel_path or "\x00" in rel_path or os.path.isabs(rel_path):
        return None
    base_real = os.path.realpath(base_dir)
    target_real = os.path.realpath(os.path.join(base_real, rel_path))
    try:
        common = os.path.commonpath([base_real, target_real])
    except ValueError:
        return None
    if common != base_real or target_real == base_real:
        return None
    return target_real


def _confine_path(base_dir: str, path: str) -> Optional[str]:
    if confine_path is not None:
        return confine_path(base_dir, path)
    if not base_dir or not isinstance(path, str) or not path or "\x00" in path:
        return None
    base_real = os.path.realpath(base_dir)
    candidate = path if os.path.isabs(path) else os.path.join(base_real, path)
    target_real = os.path.realpath(candidate)
    try:
        common = os.path.commonpath([base_real, target_real])
    except ValueError:
        return None
    if common != base_real or target_real == base_real:
        return None
    return target_real


def _parse_str_list(
    raw,
    field: str,
    *,
    split_re=None,
    max_items: int = 50,
    max_len: int = 80,
    reject_crlf: bool = False,
) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        if reject_crlf and _CTRL_NO_NL_RE.search(raw):
            raise HttpError(400, "%s 包含非法换行或控制字符" % field)
        if "\x00" in raw:
            raise HttpError(400, "%s 包含非法控制字符" % field)
        parts = (split_re or _RULE_SPLIT_RE).split(raw)
        items = [p.strip() for p in parts]
    elif isinstance(raw, list):
        items = []
        for entry in raw:
            if isinstance(entry, bool) or not isinstance(entry, (str, int)):
                raise HttpError(400, "%s 列表元素必须是字符串" % field)
            text = str(entry)
            if reject_crlf and _CTRL_NO_NL_RE.search(text):
                raise HttpError(400, "%s 包含非法换行或控制字符" % field)
            if "\x00" in text:
                raise HttpError(400, "%s 包含非法控制字符" % field)
            items.append(text.strip())
    else:
        raise HttpError(400, "%s 必须是数组或逗号分隔字符串" % field)

    cleaned: List[str] = []
    seen: Set[str] = set()
    for text in items:
        if not text:
            continue
        if len(text) > max_len:
            text = text[:max_len]
        if text not in seen:
            seen.add(text)
            cleaned.append(text)
            if len(cleaned) >= max_items:
                break
    return cleaned


def _auto_rule_name(
    scope_kind: str,
    scope_key: str,
    ip_filters: List[str],
    user_filters: List[str],
    keyword_filters: List[str],
    target_events: List[str],
    user_display: str = "",
) -> str:
    scope_part = ""
    if scope_kind == "forum":
        scope_part = "%s吧" % scope_key
    elif scope_kind == "thread":
        scope_part = "帖 %s" % scope_key
    elif scope_kind == "user":
        scope_part = "盯人：%s" % (user_display or scope_key)

    cond_parts: List[str] = []
    if ip_filters:
        label = "/".join(ip_filters[:2]) + ("等" if len(ip_filters) > 2 else "")
        cond_parts.append("%s IP" % label)
    if user_filters and scope_kind != "user":
        label = "/".join(user_filters[:2]) + ("等" if len(user_filters) > 2 else "")
        cond_parts.append("用户 %s" % label)
    if keyword_filters:
        label = "/".join(keyword_filters[:2]) + ("等" if len(keyword_filters) > 2 else "")
        cond_parts.append("词:%s" % label)
    if not cond_parts:
        if target_events == ["ip_change"]:
            cond_parts.append("IP属地变更")
        elif scope_kind == "user":
            cond_parts.append("发帖动态")
        else:
            cond_parts.append("发帖")

    if scope_part:
        return util.clip("%s · %s提醒" % (scope_part, " + ".join(cond_parts)), 80)
    return util.clip("%s提醒" % (" + ".join(cond_parts)), 80)


# --------------------------------------------------------------------- 任务
def _compact_job_result(result):
    """裁剪超大后台任务结果，避免 Jobs._items 长期驻留大体积 winners/blacklist。"""
    if result is None:
        return None
    try:
        encoded = json.dumps(result, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        return result
    if len(encoded) <= MAX_JOB_RESULT_BYTES:
        return result
    if isinstance(result, dict):
        slim = {k: result[k] for k in _COMPACT_JOB_KEYS if k in result}
        slim["result_truncated"] = True
        return slim
    return {"result_truncated": True}


def _accepts_gzip(header: str) -> bool:
    """显式的 gzip 权重优先于通配符。"""
    wildcard = False
    for item in header.lower().split(","):
        name, *params = [part.strip() for part in item.split(";")]
        if name not in ("gzip", "*"):
            continue
        enabled = all(util.safe_float(p[2:], 0) > 0 for p in params if p.startswith("q="))
        if name == "gzip":
            return enabled
        wildcard = enabled
    return wildcard


@functools.lru_cache(maxsize=32)
def _static_payload(path: str, version: tuple, compressed: bool) -> Tuple[bytes, str]:
    """资源替换或原地编辑后由文件版本触发重读。缓存只覆盖公开静态文件。"""
    with open(path, "rb") as fh:
        body = fh.read()
    if compressed:
        body = gzip.compress(body, compresslevel=6, mtime=0)
    return body, '"%s"' % hashlib.sha256(body).hexdigest()


class Job:
    def __init__(self, kind: str) -> None:
        self._lock = threading.Lock()
        self.id = uuid.uuid4().hex[:10]
        self.kind = kind
        self.status = "running"
        self.logs: List[dict] = []
        self.result = None
        self.error = ""
        self.created_at = time.time()
        self.finished_at = 0.0
        self.stop_event = threading.Event()

    def is_running(self) -> bool:
        with self._lock:
            return self.status == "running"

    def log(self, message: str) -> None:
        entry = {"ts": time.time(), "text": str(message)}
        with self._lock:
            self.logs.append(entry)
            if len(self.logs) > 60:
                self.logs = self.logs[-60:]

    def done(self, result) -> None:
        compact = _compact_job_result(result)
        with self._lock:
            self.result = compact
            self.finished_at = time.time()
            self.status = "done"

    def fail(self, error: str) -> None:
        with self._lock:
            self.error = str(error)
            self.finished_at = time.time()
            self.status = "error"

    def out(self) -> dict:
        with self._lock:
            return {
                "id": self.id,
                "kind": self.kind,
                "status": self.status,
                "logs": list(self.logs),
                "result": self.result,
                "error": self.error,
                "created_at": self.created_at,
                "finished_at": self.finished_at,
            }


class Jobs:
    def __init__(
        self,
        app,
        max_workers: int = 4,
        max_active: int = 12,
        max_history: int = 40,
        history_ttl: float = JOB_HISTORY_TTL,
    ) -> None:
        self.app = app
        self.max_active = max(1, int(max_active))
        self.max_history = max(1, int(max_history))
        self.history_ttl = max(0.0, float(history_ttl))
        self._lock = threading.Lock()
        self._items: Dict[str, Job] = {}
        self._futures: Set[Future] = set()
        self._shutdown = False
        self._stop_event = threading.Event()
        self._pool = ThreadPoolExecutor(max_workers=max(1, int(max_workers)),
                                        thread_name_prefix="job")

    def _prune_locked(self, now: Optional[float] = None) -> None:
        ts = time.time() if now is None else now
        if self.history_ttl > 0:
            expired = [
                k for k, item in self._items.items()
                if (not item.is_running())
                and (ts - (item.finished_at or item.created_at) >= self.history_ttl)
            ]
            for key in expired:
                self._items.pop(key, None)

        if len(self._items) > self.max_history:
            finished = [
                k for k, item in self._items.items()
                if not item.is_running()
            ]
            finished.sort(key=lambda k: self._items[k].finished_at or self._items[k].created_at)
            to_drop = len(self._items) - self.max_history
            for key in finished[:to_drop]:
                self._items.pop(key, None)

    def submit(self, kind: str, fn) -> Job:
        job = Job(kind)

        def runner():
            if self._stop_event.is_set() or job.stop_event.is_set() or not self.app.begin_activity():
                job.fail("服务正在关闭")
                return
            try:
                job.done(fn(job))
            except Exception as exc:
                self.app.log.exception("任务失败")
                err = util.scrub_secrets("%s: %s" % (type(exc).__name__, exc))
                job.fail(err)
            finally:
                self.app.end_activity()

        with self._lock:
            if self._shutdown:
                raise HttpError(503, "服务正在关闭")
            self._prune_locked()
            active = sum(1 for item in self._items.values() if item.is_running())
            if active >= self.max_active:
                raise HttpError(429, "后台任务排队过多，请稍后再试")
            self._items[job.id] = job
            self._prune_locked()
            try:
                fut = self._pool.submit(runner)
            except RuntimeError:
                self._items.pop(job.id, None)
                raise HttpError(503, "任务线程池已关闭")
            self._futures.add(fut)
            if len(self._futures) > 64:
                self._futures = {f for f in self._futures if not f.done()}

        def _cleanup(done_fut: Future) -> None:
            with self._lock:
                self._futures.discard(done_fut)

        fut.add_done_callback(_cleanup)
        return job

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            self._prune_locked()
            return self._items.get(job_id)

    def shutdown(self, timeout: float = 5.0) -> bool:
        with self._lock:
            self._shutdown = True
            self._stop_event.set()
            for item in self._items.values():
                item.stop_event.set()
            futures = list(self._futures)
        for fut in futures:
            fut.cancel()
        deadline = time.monotonic() + max(0.0, timeout)
        for fut in futures:
            if fut.done():
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                fut.result(timeout=remaining)
            except Exception:
                pass
        all_done = all(f.done() for f in futures)
        try:
            self._pool.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            self._pool.shutdown(wait=False)
        return all_done


# --------------------------------------------------------------------- 应用
class ConfigSnapshot:
    """一次读出各配置段，生成只对当前服务进程有效的并发校验值。"""
    def __init__(self, database, salt: bytes) -> None:
        self._values = database.config_all()
        self._values.pop("replybot", None)  # Bot 有独立的保存入口和版本号。
        payload = json.dumps(self._values, sort_keys=True, separators=(",", ":")).encode()
        self.revision = hmac.new(salt, b"settings\0" + payload, hashlib.sha256).hexdigest()

    def get_config(self, key: str, default=None):
        value = self._values.get(key, default)
        return dict(value) if isinstance(value, dict) else value


class App:
    def __init__(self, db_path: str, enable_monitor: bool = True,
                 auth_token: Optional[str] = None,
                 results_dir: Optional[str] = None) -> None:
        self.log = logging.getLogger("guatan")
        self.db_path = os.path.abspath(db_path)
        self.data_dir = os.path.dirname(self.db_path) or os.path.abspath(DATA_DIR)
        self.covers_dir = os.path.join(self.data_dir, "covers")
        self.media_dir = os.path.join(self.data_dir, "media")
        self.imports_dir = os.path.join(self.data_dir, "imports")
        self.results_dir = (
            os.path.abspath(results_dir)
            if results_dir
            else os.path.join(self.data_dir, "results")
        )
        util.ensure_dir(self.covers_dir)
        util.ensure_dir(self.media_dir)

        self.db = db.Db(self.db_path)
        self.db.recover_pending_emails()
        self.collect_deleted_files()
        self.media = media.MediaStore(self.db, self.media_dir)
        self.monitor = monitor.Monitor(self.db, logger=self.log, media_store=self.media)
        self.jobs = Jobs(self)
        self.profiles = (
            ProfileService(db=self.db, get_cookie=self._get_tieba_cookie)
            if TOOLBOX_AVAILABLE and ProfileService is not None
            else None
        )
        self.lottery = (
            LotteryService(results_dir=self.results_dir, get_cookie=self._get_tieba_cookie)
            if TOOLBOX_AVAILABLE and LotteryService is not None
            else None
        )
        self.enable_monitor = enable_monitor
        if auth_token is None:
            auth_token = os.environ.get("GUATAN_TOKEN", "")
        self.auth_token = str(auth_token).strip()
        self._session_salt = secrets.token_bytes(32)
        self._config_lock = threading.RLock()
        self._activity_lock = threading.Lock()
        self._stopping = False
        self._active = 1  # 服务自身持有一次引用，关停后由最后一个请求或任务关闭数据库。
        self._cli_cache_lock = threading.Lock()
        self._cli_cache: Dict[str, Tuple[float, bool]] = {}
        self.replybot = replybot.ReplyBot(self)

        if enable_monitor:
            self.monitor.start()
            self.replybot.start()
        self.log.info("数据文件：%s", self.db_path)

    def managed_file(self, kind: str, name: str) -> Optional[Tuple[str, str]]:
        """返回数据库中的引用值与真实文件名，拒绝通过目录内的软链接跳转。"""
        base = self.covers_dir if kind == "covers" else self.media_dir
        if kind not in ("covers", "media") or os.path.islink(base):
            return None
        real = _confine_rel_path(base, name)
        if not real or real != os.path.join(os.path.realpath(base), name):
            return None
        key = "/covers/" + name if kind == "covers" else os.path.join(base, name)
        return key, real

    def collect_deleted_files(self) -> None:
        """仅处理已提交的删帖清单，失败条目留待下一次删除或启动重试。"""
        with self.db.media_lock:
            finished = []
            for entry in self.db.pending_files():
                kind, path = entry["kind"], entry["path"]
                if kind == "covers":
                    name = path[len("/covers/"):] if path.startswith("/covers/") else ""
                elif os.path.isabs(path) and "\x00" not in path:
                    name = os.path.relpath(path, self.media_dir)
                    if name.startswith(".." + os.sep):
                        name = os.path.relpath(path, os.path.realpath(self.media_dir))
                else:
                    name = ""
                file = self.managed_file(kind, name)
                if file and not self.db.file_referenced(kind, *file):
                    try:
                        os.unlink(file[1])
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        self.log.warning("稍后重试回收%s文件：%s", kind, exc.strerror)
                        continue
                finished.append((kind, path))
            self.db.finish_file_deletions(finished)

    def config_snapshot(self, revision=None) -> ConfigSnapshot:
        snapshot = ConfigSnapshot(self.db, self._session_salt)
        if revision is not None and revision != snapshot.revision:
            raise HttpError(409, "设置已在其他窗口更新，请重新打开设置核对后再操作")
        return snapshot

    def dashboard_snapshot(self, view: str, filters: Optional[dict] = None) -> str:
        payload = json.dumps((view, filters, self.db.change_token()), sort_keys=True).encode()
        return hashlib.blake2s(payload, key=self._session_salt, digest_size=12).hexdigest()

    def session_cookie_value(self) -> str:
        """基于进程密钥与当前 auth_token 派生同源只读会话 Cookie 签名值。"""
        token = str(self.auth_token or "").strip()
        if not token:
            return ""
        return hmac.new(
            self._session_salt,
            token.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def verify_session_cookie(self, supplied: str) -> bool:
        expected = self.session_cookie_value()
        if not expected or not supplied:
            return False
        return hmac.compare_digest(supplied, expected)

    def _get_tieba_cookie(self) -> str:
        cfg = self.db.get_config("tieba", {}) or {}
        return str(cfg.get("cookie") or "").strip()

    def cli_available_cached(self, command) -> bool:
        key = json.dumps(command, ensure_ascii=False, sort_keys=True) if command else ""
        now = time.monotonic()
        with self._cli_cache_lock:
            cached = self._cli_cache.get(key)
            if cached and (now - cached[0]) < CLI_CACHE_TTL:
                return cached[1]
        avail = bool(llm.cli_available(command))
        with self._cli_cache_lock:
            self._cli_cache[key] = (now, avail)
        return avail

    def clear_cli_cache(self) -> None:
        with self._cli_cache_lock:
            self._cli_cache.clear()

    def begin_activity(self) -> bool:
        with self._activity_lock:
            if self._stopping:
                return False
            self._active += 1
            return True

    def end_activity(self) -> None:
        with self._activity_lock:
            self._active -= 1
            close = self._active == 0
        if close:
            self.db.close()

    def shutdown(self) -> None:
        with self._activity_lock:
            if self._stopping:
                return
            self._stopping = True
        try:
            try:
                self.replybot.stop()
            finally:
                self.monitor.stop()
        finally:
            try:
                if not self.jobs.shutdown(timeout=5.0):
                    self.log.warning("仍有后台任务运行，待最后一个任务结束时关闭数据库")
            finally:
                self.end_activity()


class GuatanServer(ThreadingHTTPServer):
    request_queue_size = 64
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, RequestHandlerClass, app: Optional[App] = None) -> None:
        self.app = app
        super().__init__(server_address, RequestHandlerClass)


# -------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    app: App = None  # type: ignore
    server_version = "Guatan/" + VERSION
    timeout = 30

    def _app(self) -> App:
        app = getattr(self.server, "app", None) or self.app
        if app is None:
            raise RuntimeError("Handler 未绑定 App 实例")
        return app

    # ------------------------------------------------------------- 安全检查
    def _allowed_hosts(self) -> Set[str]:
        allowed = set(_LOOPBACK_HOSTS)
        bind_addr = getattr(self.server, "server_address", None)
        if isinstance(bind_addr, tuple) and bind_addr:
            bind_host = str(bind_addr[0] or "").strip().lower().strip("[]").rstrip(".")
            if bind_host and bind_host not in ("0.0.0.0", "::"):
                allowed.add(bind_host)
        raw_env = os.environ.get("GUATAN_ALLOWED_HOSTS", "")
        for item in raw_env.split(","):
            entry = item.strip()
            if not entry:
                continue
            if entry == "*":
                allowed.add("*")
                continue
            try:
                host, _ = _parse_host_header(entry)
                allowed.add(host)
            except HttpError:
                continue
        return allowed

    def _get_cookie(self, name: str) -> str:
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            if k.strip() == name:
                return v.strip().strip('"')
        return ""

    def _is_https_request(self) -> bool:
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",", 1)[0].strip().lower()
        return proto == "https"

    def _session_cookie_header(self, value: str, *, max_age: Optional[int] = None) -> str:
        parts = [
            "%s=%s" % (_SESSION_COOKIE_NAME, value),
            "Path=/",
            "HttpOnly",
            "SameSite=Strict",
        ]
        if max_age is not None:
            parts.append("Max-Age=%d" % int(max_age))
        if self._is_https_request():
            parts.append("Secure")
        return "; ".join(parts)

    def _check_security(self, method: str, path: str) -> None:
        # 1. Host 校验（防 DNS Rebinding）
        host_header = self.headers.get("Host") or ""
        host_name, host_port = _parse_host_header(host_header)
        allowed = self._allowed_hosts()
        if "*" not in allowed and host_name not in allowed and not _is_loopback_host(host_name):
            raise HttpError(403, "Host 不在允许列表")

        # 2. 写请求 CSRF 与 Content-Type 校验
        if method in ("POST", "DELETE"):
            sec_fetch = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_fetch == "cross-site":
                raise HttpError(403, "禁止跨站请求")
            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                if origin.lower() == "null":
                    raise HttpError(403, "Origin 不匹配")
                try:
                    orig = urllib.parse.urlsplit(origin)
                    orig_scheme = (orig.scheme or "").lower()
                    orig_host = (orig.hostname or "").strip().lower().rstrip(".")
                    orig_port = orig.port or (443 if orig_scheme == "https" else 80)
                except ValueError:
                    raise HttpError(403, "Origin 非法")
                if orig_scheme not in ("http", "https") or not orig_host:
                    raise HttpError(403, "Origin 非法")
                if orig_host != host_name:
                    raise HttpError(403, "Origin 与 Host 不匹配")
                if host_port is not None:
                    if orig_port != host_port:
                        raise HttpError(403, "Origin 端口与 Host 不匹配")
                else:
                    default_port = 443 if orig_scheme == "https" else 80
                    if orig_port != default_port:
                        raise HttpError(403, "Origin 端口与 Host 不匹配")
            if method == "POST":
                ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ctype != "application/json":
                    raise HttpError(415, "POST 请求必须使用 Content-Type: application/json")

        # 3. 可选访问令牌鉴权（/api/*、/covers/*、/media/*，豁免 /api/health 与 /api/auth/logout）
        app = self._app()
        token = app.auth_token
        needs_auth = (
            (path.startswith("/api/") and path not in ("/api/health", "/api/auth/logout"))
            or path.startswith("/covers/")
            or path.startswith("/media/")
        )
        if token and needs_auth:
            supplied = ""
            auth_hdr = (self.headers.get("Authorization") or "").strip()
            if auth_hdr.lower().startswith("bearer "):
                supplied = auth_hdr[7:].strip()
            if not supplied:
                supplied = (self.headers.get("X-Guatan-Token") or "").strip()
            authed = bool(supplied) and hmac.compare_digest(supplied, token)
            if not authed and method in ("GET", "HEAD"):
                authed = app.verify_session_cookie(self._get_cookie(_SESSION_COOKIE_NAME))
            if not authed:
                raise HttpError(
                    401,
                    "需要有效的访问令牌",
                    headers={"WWW-Authenticate": "Bearer"},
                )

    # ------------------------------------------------------------- 基础输出
    def log_message(self, fmt, *args):  # noqa: A003
        logging.getLogger("guatan.http").debug(fmt, *args)

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "same-origin")

    def _send(self, code: int, body: bytes, content_type: str,
              extra: Optional[dict] = None, cache_control: str = "no-store") -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self._send_security_headers()
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, code: int = 200, extra: Optional[dict] = None) -> None:
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8", extra=extra)

    def _error(self, code: int, message: str, extra: Optional[dict] = None) -> None:
        self._json({"ok": False, "error": message}, code, extra=extra)

    def _text(self, text: str, content_type: str = "text/plain; charset=utf-8",
              filename: str = "", download: bool = False) -> None:
        headers = {}
        if filename:
            safe_name = re.sub(r'[^A-Za-z0-9._-]', "_", filename)
            disp = "attachment" if download else "inline"
            headers["Content-Disposition"] = '%s; filename="%s"' % (disp, safe_name)
        self._send(200, text.encode("utf-8"), content_type, headers)

    def _body(self, max_bytes: int = MAX_BODY_BYTES) -> dict:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or not raw_len.strip():
            return {}
        try:
            length = int(raw_len.strip())
        except ValueError:
            raise HttpError(400, "Content-Length 非法")
        if length < 0:
            raise HttpError(400, "Content-Length 不能为负数")
        if length == 0:
            return {}
        limit = max(1, int(max_bytes))
        if length > limit:
            raise HttpError(413, "请求体太大（上限 %d MB）" % max(1, limit // (1024 * 1024)))
        raw = self.rfile.read(length)
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise HttpError(400, "请求体不是合法 JSON")
        if not isinstance(data, dict):
            raise HttpError(400, "请求体必须是 JSON 对象")
        return data

    # ------------------------------------------------------------- 路由入口
    def do_GET(self):  # noqa: N802
        self._dispatch("GET")

    def do_POST(self):  # noqa: N802
        self._dispatch("POST")

    def do_DELETE(self):  # noqa: N802
        self._dispatch("DELETE")

    def do_HEAD(self):  # noqa: N802
        self._dispatch("HEAD")

    def _dispatch(self, method: str) -> None:
        app = self._app()
        if not app.begin_activity():
            return self._error(503, "服务正在关闭")
        path = ""
        try:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)
            self._check_security(method, path)
            if path.startswith("/api/"):
                api_method = "GET" if method == "HEAD" else method
                self._api(api_method, path, query)
            elif path == "/" or path == "/index.html":
                if method not in ("GET", "HEAD"):
                    return self._error(405, "方法不支持")
                self._static("index.html")
            elif path.startswith("/static/"):
                if method not in ("GET", "HEAD"):
                    return self._error(405, "方法不支持")
                self._static(path[len("/static/"):])
            elif path.startswith(("/covers/", "/media/")):
                if method not in ("GET", "HEAD"):
                    return self._error(405, "方法不支持")
                _, kind, name = path.split("/", 2)
                app = self._app()
                file = app.managed_file(kind, urllib.parse.unquote(name))
                if not file or not app.db.file_referenced(kind, *file):
                    return self._error(404, "文件不存在")
                self._stream_file(
                    file[1], cache_control="private, no-store",
                    extra={"Content-Security-Policy": "default-src 'none'; sandbox"},
                )
            elif path == "/favicon.ico":
                if method not in ("GET", "HEAD"):
                    return self._error(405, "方法不支持")
                self._send(204, b"", "image/x-icon")
            else:
                self._error(404, "没有这个页面")
        except HttpError as exc:
            self._error(exc.status, exc.message, extra=exc.headers)
        except replybot.Conflict as exc:
            self._error(409, str(exc))
        except claw.ClawError as exc:
            self._error(429 if exc.retry_after else 502, str(exc))
        except ToolboxError as exc:
            self._error(exc.status_code, util.scrub_secrets(exc.message))
        except ValueError as exc:
            self._error(400, str(exc))
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception:
            self._app().log.exception("请求处理失败 %s %s", method, path)
            self._error(500, "服务器内部错误")
        finally:
            app.end_activity()

    def _static(self, name: str) -> None:
        path = _confine_rel_path(STATIC_DIR, urllib.parse.unquote(name))
        if not path:
            return self._error(404, "文件不存在")
        extra = {}
        ext = os.path.splitext(path)[1].lower()
        if ext == ".html":
            extra["Content-Security-Policy"] = INDEX_CSP
        try:
            info = os.stat(path)
            if not stat.S_ISREG(info.st_mode):
                return self._error(404, "文件不存在")
            if info.st_size > 2 * 1024 * 1024:
                return self._stream_file(path, extra=extra)
            compressible = ext in (".html", ".css", ".js", ".json", ".svg")
            compressed = compressible and _accepts_gzip(self.headers.get("Accept-Encoding", ""))
            version = (info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size)
            body, etag = _static_payload(path, version, compressed)
        except OSError:
            return self._error(404, "文件不存在")
        extra["ETag"] = etag
        if compressible:
            extra["Vary"] = "Accept-Encoding"
        if compressed:
            extra["Content-Encoding"] = "gzip"
        validators = self.headers.get("If-None-Match", "").split(",")
        if any(tag.strip().removeprefix("W/") in ("*", etag) for tag in validators):
            self.send_response(304)
            self.send_header("Cache-Control", "public, no-cache")
            self._send_security_headers()
            for key, value in extra.items():
                self.send_header(key, value)
            self.end_headers()
            return
        ctype = "image/webp" if ext == ".webp" else mimetypes.guess_type(path)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ext in (".js", ".json"):
            ctype += "; charset=utf-8"
        self._send(200, body, ctype, extra=extra, cache_control="public, no-cache")

    def _stream_file(
        self,
        target_real: str,
        *,
        cache_control: str = "no-store",
        extra: Optional[dict] = None,
        content_type: Optional[str] = None,
    ) -> None:
        try:
            fh = open(target_real, "rb")
        except OSError:
            self._error(404, "文件不存在")
            return
        try:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                self._error(404, "文件不存在")
                return
            if content_type:
                ctype = content_type
            else:
                ctype = mimetypes.guess_type(target_real)[0] or "application/octet-stream"
                if ctype == "application/octet-stream":
                    head = fh.read(16)
                    fh.seek(0)
                    sniffed = util.detect_image_mime(head)
                    if sniffed:
                        ctype = sniffed
                if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                    ctype += "; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(st.st_size))
            self.send_header("Cache-Control", cache_control)
            self._send_security_headers()
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                shutil.copyfileobj(fh, self.wfile, length=65536)
        finally:
            fh.close()

    # ---------------------------------------------------------------- API
    def _api(self, method: str, path: str, query: dict) -> None:
        parts = [p for p in path.strip("/").split("/") if p]
        if parts[:1] != ["api"]:
            self._error(404, "未知接口")
            return
        parts = parts[1:]
        route = "/".join(parts)
        app = self._app()

        if method == "GET":
            if route == "bot":
                before = _parse_int((query.get("before") or [0])[0], "before",
                                    min_val=0, max_val=util.SQLITE_INT_MAX)
                return self._json({"ok": True, **app.replybot.view(before)})
            if route == "bot/memory":
                limit = _parse_int((query.get("limit") or [25])[0], "limit", min_val=1, max_val=100)
                return self._json({"ok": True, **app.replybot.memory_view(limit)})
            if route == "bot/memory/export":
                md = app.replybot.memory_export().encode("utf-8")
                return self._send(
                    200, md, "text/markdown; charset=utf-8",
                    extra={
                        "Cache-Control": "private, no-store",
                        "Content-Disposition": 'attachment; filename="bot-memory.md"',
                    },
                )
            if route == "state":
                compact = query.get("compact") == ["1"]
                marker = app.dashboard_snapshot("radar") if compact else ""
                if marker and query.get("if_snapshot") == [marker]:
                    return self._json({"ok": True, "unchanged": True, "snapshot": marker,
                                       "monitor": app.monitor.status(compact=True)})
                result = self._state(compact=compact)
                if compact:
                    result["snapshot"] = marker
                return self._json(result)
            if route == "health":
                return self._json({"ok": True, "version": VERSION, "ts": time.time()})
            if route == "modes":
                return self._json({"ok": True, "modes": prompts.mode_meta()})
            if route == "hot":
                hot_src = next((s for s in app.db.list_sources()
                                if s["kind"] == "hot"), None)
                topics = (hot_src or {}).get("meta", {}).get("hot") or []
                return self._json({"ok": True, "updated": (hot_src or {}).get("last_ok", 0),
                                   "topics": topics})
            if route == "stories":
                return self._json({"ok": True, "stories": app.db.list_stories()})
            if len(parts) == 2 and parts[0] == "stories":
                return self._story_detail(parts[1])
            if len(parts) == 3 and parts[0] == "threads" and parts[2] == "media":
                return self._thread_media(parts[1], query)
            if len(parts) == 2 and parts[0] == "threads":
                return self._thread_detail(parts[1], query)
            if route == "events":
                limit = max(1, min(util.safe_int((query.get("limit") or ["60"])[0], 60), 300))
                return self._json({"ok": True, "events": app.db.list_events(limit)})
            if route == "reports":
                tid = util.safe_int((query.get("tid") or ["0"])[0], 0) or None
                limit = max(1, min(util.safe_int((query.get("limit") or ["20"])[0], 20), 100))
                return self._json({"ok": True, "reports": app.db.list_reports(tid, limit=limit)})
            if len(parts) == 2 and parts[0] == "reports":
                return self._report(parts[1], "", query)
            if len(parts) == 3 and parts[0] == "reports" and parts[2] in ("html", "md", "markdown"):
                return self._report(parts[1], parts[2], query)
            if len(parts) == 2 and parts[0] == "jobs":
                job = app.jobs.get(parts[1])
                if not job:
                    return self._error(404, "任务不存在或已过期")
                return self._json({"ok": True, "job": job.out()})
            if route == "config":
                return self._json({"ok": True, "config": self._config_view()})
            if route == "alerts/summary":
                return self._alerts_summary(query)
            if route == "alerts":
                return self._list_alerts(query)
            if route == "rules":
                return self._json({"ok": True, "rules": app.db.list_watch_rules()})
            if parts and parts[0] in ("profile", "workshop", "lottery"):
                return self._api_toolbox_get(route, query)
            self._error(404, "未知接口 GET /api/%s" % route)
            return

        if method == "POST":
            body_limit = MAX_IMPORT_BYTES if route in ("lottery/verify", "bot/preview") else MAX_BODY_BYTES
            body = self._body(max_bytes=body_limit)
            if route == "auth/session":
                return self._auth_session()
            if route == "auth/logout":
                return self._auth_logout()
            if parts and parts[0] == "bot":
                return self._bot_action(parts[1:], body)
            if route == "sources":
                return self._add_source(body)
            if len(parts) == 3 and parts[0] == "sources" and parts[2] in ("toggle", "poll"):
                return self._source_action(parts[1], parts[2])
            if len(parts) == 3 and parts[0] == "threads" and parts[2] == "vision":
                return self._vision(parts[1], body)
            if len(parts) == 3 and parts[0] == "stories" and parts[2] == "summarize":
                return self._story_summarize(parts[1], body)
            if route == "stories/build":
                return self._stories_build(body)
            if route == "forum/crawl":
                return self._forum_crawl(body)
            if len(parts) == 4 and parts[0] == "floors" and parts[3] == "star":
                return self._star(parts, body)
            if route == "summarize":
                return self._summarize(body)
            if route == "config":
                return self._save_config(body)
            if route == "config/test":
                snapshot = app.config_snapshot(body.get("revision"))
                return self._json({"ok": True, "result": llm.test(snapshot)})
            if route == "config/test-embedding":
                snapshot = app.config_snapshot(body.get("revision"))
                return self._json({"ok": True, "result": embed.test(snapshot)})
            if route == "notify/test-email":
                return self._notify_test_email(body)
            if route == "alerts/read-all":
                return self._alerts_read_all()
            if route == "alerts/clear":
                return self._alerts_clear(body)
            if route == "alerts/test":
                return self._alerts_test(body)
            if len(parts) == 3 and parts[0] == "alerts" and parts[2] == "read":
                return self._alert_mark_read(parts[1], body)
            if route == "rules":
                return self._create_rule(body)
            if len(parts) == 3 and parts[0] == "rules" and parts[2] == "toggle":
                return self._toggle_rule(parts[1])
            if len(parts) == 2 and parts[0] == "rules":
                return self._update_rule(parts[1], body)
            if route == "import":
                return self._import(body)
            if parts and parts[0] in ("workshop", "lottery"):
                return self._api_toolbox_post(route, body)
            self._error(404, "未知接口 POST /api/%s" % route)
            return

        if method == "DELETE":
            if len(parts) == 2 and parts[0] == "threads":
                tid = util.safe_int(parts[1], 0)
                if tid <= 0:
                    return self._error(404, "这个帖不在库里")
                with app.db.media_lock:
                    with app.db.atomic():
                        source = app.db.source_by_key("thread", str(tid))
                        removed = app.db.delete_thread(tid)
                    if removed:
                        app.collect_deleted_files()
                if not removed:
                    return self._error(404, "这个帖不在库里")
                if source and hasattr(app.monitor, "forget_source"):
                    app.monitor.forget_source(int(source["id"]))
                return self._json({"ok": True})
            if len(parts) == 2 and parts[0] == "sources":
                sid = util.safe_int(parts[1], 0)
                if sid <= 0 or not app.db.delete_source(sid):
                    return self._error(404, "监控源不存在")
                if hasattr(app.monitor, "forget_source"):
                    app.monitor.forget_source(sid)
                return self._json({"ok": True})
            if len(parts) == 2 and parts[0] == "alerts":
                aid = util.safe_int(parts[1], 0)
                if aid <= 0 or not app.db.delete_alert(aid):
                    return self._error(404, "提醒不存在")
                return self._json({"ok": True, "unread": app.db.count_unread_alerts()})
            if len(parts) == 2 and parts[0] == "rules":
                rid = util.safe_int(parts[1], 0)
                if rid <= 0 or not app.db.delete_watch_rule(rid):
                    return self._error(404, "监控规则不存在")
                return self._json({"ok": True})
            self._error(404, "未知接口 DELETE")
            return

        self._error(405, "方法不支持")

    # ------------------------------------------------------------ 会话鉴权
    def _auth_session(self) -> None:
        app = self._app()
        sig = app.session_cookie_value()
        extra = {"Set-Cookie": self._session_cookie_header(sig)} if sig else None
        self._json({"ok": True}, extra=extra)

    def _auth_logout(self) -> None:
        extra = {"Set-Cookie": self._session_cookie_header("", max_age=0)}
        self._json({"ok": True}, extra=extra)

    # ------------------------------------------------------------ 状态接口
    def _state(self, *, compact: bool = False) -> dict:
        app = self._app()
        database = app.db
        threads = database.list_threads()
        stories = database.list_stories()
        thread_map = {int(t["tid"]): t for t in threads}
        sources = database.list_sources(compact=compact)
        series_map, latest_map = database.poll_summary_by_source(24)
        for src in sources:
            sid = int(src["id"])
            series = series_map.get(sid) or []
            src["spark"] = [int(p.get("new_floors") or 0) for p in series][-24:]
            if not compact:
                src["latest"] = latest_map.get(sid)
            src["new_recent"] = sum(src["spark"][-12:])
            if src["kind"] == "thread":
                src["thread"] = thread_map.get(util.safe_int(src["key"]))
                if src["thread"]:
                    src["title"] = src["thread"].get("title") or src["title"]
        events = database.list_events(60)
        if compact:
            for event in events:
                event.pop("payload", None)
            for row in threads + stories:
                row.pop("meta", None)
        floor_total = sum(int(t.get("floors_now") or 0) for t in threads)
        settings = app.config_snapshot()
        cfg = llm.resolve(settings)
        unread_alerts = database.count_unread_alerts()
        rules_count, _ = database.count_watch_rules()
        return {
            "ok": True,
            "monitor": app.monitor.status(compact=compact),
            "sources": sources,
            "threads": threads,
            "stories": stories,
            "events": events,
            "modes": prompts.mode_meta(),
            "config": self._config_view(settings),
            "llm": llm.public_status(cfg, app.cli_available_cached(cfg.get("command"))),
            "unread_alerts": unread_alerts,
            "rules_count": rules_count,
            "stats": {
                "sources": len(sources),
                "threads": len(threads),
                "floors": floor_total,
                "reports": database.count_reports(),
                "stories": len(stories),
                "events": len(events),
            },
            "version": VERSION,
        }

    def _config_view(self, database: Optional[ConfigSnapshot] = None) -> dict:
        database = database or self._app().config_snapshot()
        tieba_cfg = database.get_config("tieba", {}) or {}
        llm_cfg = database.get_config("llm", {}) or {}
        image_cfg = image.config_of(database)
        vision_cfg = vision.config_of(database)
        embed_cfg = embed.config_of(database)
        mon_cfg = database.get_config("monitor", {}) or {}
        notify_cfg = database.get_config("notify", {}) or {}
        resolved = llm.resolve(database)
        available = resolved.get("type") == "cli" and self._app().cli_available_cached(resolved.get("command"))
        effective = llm.public_status(resolved, available)
        keywords = mon_cfg.get("keywords")
        return {
            "revision": database.revision,
            "tieba": {
                "has_cookie": bool(tieba_cfg.get("cookie")),
                "cookie_hint": util.mask_secret(tieba_cfg.get("cookie", "")),
                "delay": tieba_cfg.get("delay", 0.35),
            },
            "llm": {
                "enabled": bool(llm_cfg.get("enabled", True)),
                "effective": {key: effective[key] for key in ("type", "source", "base_url", "model", "configured")},
                "type": llm_cfg.get("type", ""),
                "base_url": llm._sanitize_public_url(llm_cfg.get("base_url", "")),
                "model": llm_cfg.get("model", ""),
                "key_hint": util.mask_secret(llm_cfg.get("api_key", "")),
                "command": llm_cfg.get("command") or [],
                "temperature": llm_cfg.get("temperature", 0.8),
                "presets": {k: {"base_url": v["base_url"], "model": v["model"], "type": v["type"]}
                            for k, v in llm.PRESETS.items()},
            },
            "image": {
                "enabled": bool(image_cfg.get("enabled")),
                "base_url": llm._sanitize_public_url(image_cfg.get("base_url", "")),
                "model": image_cfg.get("model", ""),
                "size": image_cfg.get("size", "1024x1024"),
                "key_hint": util.mask_secret(image_cfg.get("api_key", "")),
                "configured": image.configured(image_cfg),
            },
            "monitor": {
                "max_pages": mon_cfg.get("max_pages", 40),
                "keywords": monitor.DEFAULT_KEYWORDS if keywords is None else keywords,
            },
            "vision": {
                "type": vision_cfg.get("type", "openai"),
                "base_url": llm._sanitize_public_url(vision_cfg.get("base_url", "")),
                "model": vision_cfg.get("model", ""),
                "command": vision_cfg.get("command") or [],
                "enabled": bool(vision_cfg.get("enabled")),
                "configured": vision.configured(vision_cfg),
                "key_hint": util.mask_secret(vision_cfg.get("api_key", "")),
                "presets": {k: {"base_url": v["base_url"], "model": v["model"], "type": v["type"]}
                            for k, v in vision.PRESETS.items()},
            },
            "embedding": {
                "type": embed_cfg.get("type", "volcengine"),
                "base_url": llm._sanitize_public_url(embed_cfg.get("base_url", "")),
                "model": embed_cfg.get("model", ""),
                "enabled": bool(embed_cfg.get("enabled")),
                "configured": embed.configured(embed_cfg),
                "key_hint": util.mask_secret(embed_cfg.get("api_key", "")),
                "rerank_url": llm._sanitize_public_url(embed_cfg.get("rerank_url", "")),
                "rerank_model": embed_cfg.get("rerank_model", ""),
                "presets": {k: {"base_url": v["base_url"], "model": v["model"], "type": v["type"]}
                            for k, v in embed.PRESETS.items()},
            },
            "notify": notifier.public_notify_config(notify_cfg),
            "cli_config_allowed": _cli_config_allowed(),
        }

    # ------------------------------------------------------------ 监控源
    def _resolve_user_target(self, raw_key: str, id_type: str = "auto") -> dict:
        """解析贴吧盯人目标，返回 {uid, display_name, meta}；拒绝网易云账号。"""
        app = self._app()
        text = str(raw_key or "").strip()
        if not text:
            raise HttpError(400, "用户名、数字 ID 或用户 UID 不能为空")
        if len(text) > 120 or _CTRL_NO_NL_RE.search(text):
            raise HttpError(400, "用户标识格式非法")

        norm_type = str(id_type or "auto").strip().lower() or "auto"
        if norm_type == "netease_id":
            raise HttpError(400, "盯人目前仅支持贴吧账号")
        if norm_type not in _VALID_USER_ID_TYPES:
            raise HttpError(400, "id_type 只能是 auto / username / uid / tieba_uid")

        is_digits = bool(_DIGITS_UID_RE.fullmatch(text)) and int(text) > 0

        def _from_local_snapshot(uid_str: str) -> dict:
            snap: dict = {}
            try:
                hist = app.db.get_profile_history("tieba", uid_str, limit=1)
                snaps = (hist or {}).get("snapshots") or []
                if snaps and isinstance(snaps[0], dict):
                    snap = snaps[0]
            except Exception:
                snap = {}
            username = str(snap.get("username") or "").strip()
            nickname = str(snap.get("nickname") or "").strip()
            display_name = nickname or username or uid_str
            return {
                "uid": uid_str,
                "display_name": display_name,
                "meta": {
                    "uid": uid_str,
                    "username": username,
                    "nickname": nickname,
                    "tieba_uid": str(snap.get("tieba_uid") or "").strip(),
                    "portrait": str(snap.get("portrait") or "").strip(),
                    "ip_address": str(snap.get("ip_address") or "").strip(),
                },
            }

        known_uid = norm_type == "uid" and is_digits
        if norm_type == "uid" and not is_digits:
            raise HttpError(400, "贴吧内部数字 ID 格式非法")
        if app.profiles is None:
            if known_uid:
                return _from_local_snapshot(text)
            raise HttpError(400, "查档解析模块未启用，请明确选择贴吧内部数字 ID")

        try:
            prof = app.profiles.lookup(text, id_type=norm_type)
        except ToolboxError as exc:
            if known_uid and exc.status_code >= 500 and exc.code != "identity_mismatch":
                return _from_local_snapshot(text)
            raise

        if not isinstance(prof, dict):
            if known_uid:
                return _from_local_snapshot(text)
            raise HttpError(502, "查档服务未能确认该贴吧用户")

        platform = str(prof.get("platform") or "tieba").strip().lower()
        if platform == "netease" or (platform and platform != "tieba"):
            raise HttpError(400, "盯人目前仅支持贴吧账号")

        uid_str = str(prof.get("uid") or "").strip()
        if not uid_str or not _DIGITS_UID_RE.fullmatch(uid_str) or int(uid_str) <= 0:
            if known_uid:
                return _from_local_snapshot(text)
            raise HttpError(502, "查档服务未能确认该贴吧账号的内部数字 ID")
        if known_uid and int(uid_str) != int(text):
            raise HttpError(502, "查档返回的内部数字 ID 与查询不一致")
        if norm_type == "tieba_uid" and prof.get("tieba_uid") and str(prof["tieba_uid"]) != text:
            raise HttpError(502, "查档返回的贴吧号与查询不一致")

        username = str(prof.get("username") or "").strip()
        nickname = str(prof.get("nickname") or "").strip()
        display_name = nickname or username or uid_str
        return {
            "uid": uid_str,
            "display_name": display_name,
            "meta": {
                "uid": uid_str,
                "username": username,
                "nickname": nickname,
                "tieba_uid": str(prof.get("tieba_uid") or "").strip(),
                "portrait": str(prof.get("portrait") or "").strip(),
                "ip_address": str(prof.get("ip_address") or "").strip(),
            },
        }

    def _ensure_watch_source(
        self,
        kind: str,
        key: str,
        *,
        user_info: Optional[dict] = None,
    ) -> dict:
        """在规则事务中确保源已启用，调度留到提交后。"""
        app = self._app()
        key_str = str(key).strip()
        existing = app.db.source_by_key(kind, key_str)
        if existing:
            sid = int(existing["id"])
            if not existing.get("enabled"):
                app.db.update_source(sid, enabled=1, status="idle")
                existing = app.db.get_source(sid) or existing
            return existing

        meta: dict = {}
        if kind == "forum":
            title = "吧：%s" % key_str
            interval = 300
        elif kind == "thread":
            title = "帖 %s" % key_str
            interval = 120
        elif kind == "user":
            display = (user_info or {}).get("display_name") or key_str
            title = "用户：%s" % display
            interval = 300
            if user_info and isinstance(user_info.get("meta"), dict):
                meta["user"] = dict(user_info["meta"])
        else:
            raise HttpError(400, "不支持自动创建的监控源类型：%s" % kind)

        src = app.db.add_source(kind, key_str, title=title, interval=interval, meta=meta)
        app.db.add_event(
            "watch",
            "开始盯：%s" % title,
            source_id=src["id"],
            tid=util.safe_int(key_str) if kind == "thread" else None,
        )
        return src

    def _add_source(self, body: dict) -> None:
        app = self._app()
        kind = _ensure_str(body.get("kind"), "kind", "thread").strip() or "thread"
        raw_key_val = body.get("key")
        if raw_key_val is None:
            raw_key = ""
        elif isinstance(raw_key_val, bool) or not isinstance(raw_key_val, (str, int)):
            raise HttpError(400, "key 必须是字符串或整数")
        else:
            raw_key = str(raw_key_val).strip()

        if kind not in ("thread", "forum", "hot", "user"):
            raise HttpError(400, "kind 只能是 thread / forum / hot / user")

        meta: dict = {}
        user_info: Optional[dict] = None
        if kind == "thread":
            tid = util.parse_tid(raw_key)
            if not tid:
                raise HttpError(400, "给个贴吧链接或 tid，比如 https://tieba.baidu.com/p/11154226751")
            key = str(tid)
        elif kind == "forum":
            key = _normalize_forum_name(raw_key)[:80]
            if not key:
                raise HttpError(400, "吧名不能为空")
        elif kind == "user":
            id_type = _ensure_str(body.get("id_type"), "id_type", "auto").strip() or "auto"
            user_info = self._resolve_user_target(raw_key, id_type=id_type)
            key = user_info["uid"]
            meta["user"] = dict(user_info["meta"])
        else:
            key = "hot"

        if body.get("keyword") is not None:
            meta["keyword"] = _ensure_str(body.get("keyword"), "keyword").strip()[:80]
        if body.get("min_replies") not in (None, ""):
            meta["min_replies"] = _parse_int(body.get("min_replies"), "min_replies", default=0, min_val=0, max_val=1000000, clamp=True)
        if body.get("keywords") is not None:
            raw_kws = body.get("keywords")
            if not isinstance(raw_kws, list):
                raise HttpError(400, "keywords 必须是数组")
            kws: List[str] = []
            seen_kw: Set[str] = set()
            for entry in raw_kws:
                if not isinstance(entry, str):
                    raise HttpError(400, "keywords 列表元素必须是字符串")
                cleaned_kw = entry.strip()[:80]
                if cleaned_kw and cleaned_kw not in seen_kw:
                    seen_kw.add(cleaned_kw)
                    kws.append(cleaned_kw)
                    if len(kws) >= 50:
                        break
            meta["keywords"] = kws
        if "auto_watch" in body and body.get("auto_watch") is not None:
            meta["auto_watch"] = _parse_bool(body.get("auto_watch"), "auto_watch")

        default_iv = 120 if kind == "thread" else 300
        interval_raw = body.get("interval")
        if interval_raw is None or (isinstance(interval_raw, str) and not interval_raw.strip()):
            interval = None
        else:
            interval = _parse_int(interval_raw, "interval", min_val=15, max_val=3600, clamp=True)
        custom_title = _ensure_str(body.get("title"), "title").strip()[:120]
        note = _ensure_str(body["note"], "note")[:500] if body.get("note") is not None else None
        if custom_title:
            title = custom_title
        elif kind == "hot":
            title = "贴吧热榜"
        elif kind == "forum":
            title = "吧：%s" % key
        elif kind == "user":
            title = "用户：%s" % ((user_info or {}).get("display_name") or key)
        else:
            title = "帖 %s" % key
        with app.db.atomic():
            existing = app.db.source_by_key(kind, key)
            if existing:
                title = custom_title or None
                if "user" in meta:
                    meta["user"] = {**(existing["meta"].get("user") or {}),
                                    **{k: v for k, v in meta["user"].items() if v}}
            elif interval is None:
                interval = default_iv
            src = app.db.add_source(kind, key, title=title, note=note,
                                    interval=interval, meta=meta)
            if not existing:
                app.db.add_event("watch", "开始盯：%s" % title, source_id=src["id"],
                                 tid=util.safe_int(key) if kind == "thread" else None)
        if src.get("enabled"):
            app.monitor.kick(int(src["id"]))
        self._json({"ok": True, "source": src})

    def _source_action(self, sid: str, action: str) -> None:
        app = self._app()
        source_id = util.safe_int(sid, 0)
        with app.db.atomic():
            src = app.db.get_source(source_id) if source_id > 0 else None
            if not src:
                raise HttpError(404, "监控源不存在")
            if action == "toggle":
                enabled = 0 if src.get("enabled") else 1
                app.db.update_source(source_id, enabled=enabled,
                                     status="idle" if enabled else "paused")
            elif not src.get("enabled"):
                raise HttpError(409, "监控源已暂停，请先启用")
        if action == "toggle":
            if enabled:
                app.monitor.kick(source_id)
            self._json({"ok": True, "enabled": bool(enabled)})
            return
        if not app.monitor.running():
            raise HttpError(409, "自动监控已关闭，无法安排立即抓取")
        app.monitor.kick(source_id)
        self._json({"ok": True, "message": "已排队，马上抓"})

    # ------------------------------------------------------------- 楼层
    def _thread_detail(self, tid_raw: str, query: dict) -> None:
        app = self._app()
        tid = util.safe_int(tid_raw, 0)
        thread = app.db.get_thread(tid) if tid > 0 else None
        if not thread:
            return self._error(404, "这个帖还没入库")
        mode = (query.get("mode") or ["all"])[0]
        text = (query.get("q") or [""])[0]
        limit = max(1, min(util.safe_int((query.get("limit") or ["80"])[0], 80), 400))
        offset = max(util.safe_int((query.get("offset") or ["0"])[0], 0), 0)
        floors = app.db.grouped_floors(tid, limit=limit + 1, offset=offset,
                                       mode=mode, query=text)
        has_more = len(floors) > limit
        floors = floors[:limit]
        previews = {}
        if query.get("with_media") == ["1"]:
            rows = app.db.media_previews(tid, [floor["floor"] for floor in floors])
            previews["media"] = [
                {"id": row["id"], "floor": row["floor"], "sub_id": row["sub_id"],
                 "thumb_url": self._media_url(row["thumb"] or row["path"])}
                for row in rows
            ]
            previews["media_total"] = app.db.media_count(tid)["total"]
        self._json({
            "ok": True,
            "thread": thread,
            "stats": app.db.thread_stats(tid),
            "floors": floors,
            "has_more": has_more,
            "reports": app.db.list_reports(tid, limit=10),
            **previews,
        })

    def _star(self, parts, body: dict) -> None:
        # /api/floors/<tid>/<floor>/star
        tid = util.safe_int(parts[1], 0)
        floor = util.safe_int(parts[2], 0)
        sub_id = _parse_int(body.get("sub_id"), "sub_id", default=0, min_val=0, clamp=True)
        starred = _parse_bool(body.get("starred"), "starred", default=False)
        if tid <= 0 or floor <= 0:
            return self._error(404, "楼层不存在")
        if not self._app().db.set_star(tid, floor, sub_id, starred):
            return self._error(404, "楼层不存在")
        self._json({"ok": True, "tid": tid, "floor": floor, "sub_id": sub_id,
                    "starred": starred})

    # ------------------------------------------------------------- 切瓜
    def _summarize(self, body: dict) -> None:
        tid = _parse_int(body.get("tid"), "tid", default=0, min_val=0)
        if tid <= 0:
            raise HttpError(400, "缺少 tid")
        mode = _ensure_str(body.get("mode"), "mode", "daily").strip() or "daily"
        if mode not in prompts.MODES:
            raise HttpError(400, "未知模式：%s" % mode)
        provider = _ensure_str(body.get("provider"), "provider", "auto").strip().lower() or "auto"
        remote_cover = _parse_bool(body.get("remote_cover"), "remote_cover", default=True)
        neutral = _parse_bool(body.get("neutral"), "neutral", default=False)
        extra = _ensure_str(body.get("extra"), "extra")[:500]
        app = self._app()

        def work(job: Job):
            job.log("读取楼层…")
            report = summarize.generate(app.db, tid, mode, provider, neutral, extra,
                                        progress=job.log)
            job.log("报告生成完成：%s" % report["title"])
            cover_path = ""
            img_cfg = image.config_of(app.db)
            if remote_cover and provider not in ("local", "offline") and image.configured(img_cfg):
                job.log("调用生图 API 做封面…")
                try:
                    thread = app.db.get_thread(tid) or {}
                    stats = summarize.compute_stats(app.db.grouped_floors(tid))
                    name = report["id"] + ".png"
                    with tempfile.TemporaryDirectory(dir=app.covers_dir) as staging:
                        out = os.path.join(staging, name)
                        res = image.generate_cover(img_cfg, prompts.build_cover_prompt(thread, stats), out)
                        with app.db.media_lock:
                            if res.get("ok") and app.db.get_report(report["id"]):
                                os.replace(out, os.path.join(app.covers_dir, name))
                                cover_path = "/covers/" + name
                                app.db.set_report_cover(report["id"], cover_path)
                                job.log("封面已生成")
                except Exception as exc:
                    job.log("封面失败（用本地封面兜底）：%s" % util.scrub_secrets(str(exc)))
            return {
                "report_id": report["id"],
                "title": report["title"],
                "cover": cover_path,
                "meta": report["meta"],
                "preview": report["markdown"][:1200],
            }

        job = app.jobs.submit("summarize", work)
        self._json({"ok": True, "job_id": job.id})

    def _inline_local_cover(self, cover: str) -> str:
        """将本地 /covers/<name> 封面内联为 data: URI，供 sandbox iframe 与长图导出使用。"""
        if not cover or not isinstance(cover, str):
            return ""
        if cover.startswith("data:image/"):
            return cover
        if not cover.startswith("/covers/"):
            return ""
        name = urllib.parse.unquote(cover[len("/covers/"):])
        app = self._app()
        file = app.managed_file("covers", name)
        if not file or not app.db.file_referenced("covers", *file):
            return ""
        target_real = file[1]
        try:
            if os.path.getsize(target_real) > MAX_COVER_INLINE_BYTES:
                return ""
            with open(target_real, "rb") as fh:
                blob = fh.read(MAX_COVER_INLINE_BYTES + 1)
        except OSError:
            return ""
        if not blob or len(blob) > MAX_COVER_INLINE_BYTES:
            return ""
        mime = util.detect_image_mime(blob)
        if not mime:
            return ""
        encoded = base64.b64encode(blob).decode("ascii")
        return "data:%s;base64,%s" % (mime, encoded)

    def _report(self, report_id: str, fmt: str, query: Optional[dict] = None) -> None:
        app = self._app()
        report = app.db.get_report(report_id)
        if not report:
            return self._error(404, "报告不存在")
        thread = app.db.get_thread(util.safe_int(report.get("tid"), 0))
        if fmt == "html":
            cover = self._inline_local_cover(report.get("cover") or "")
            nonce = secrets.token_urlsafe(16)
            page = render.report_page(report, thread, cover, nonce=nonce)
            csp = (
                "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; "
                "script-src 'nonce-%s'; base-uri 'none'; form-action 'none'; object-src 'none'"
                % nonce
            )
            return self._send(
                200,
                page.encode("utf-8"),
                "text/html; charset=utf-8",
                extra={"Content-Security-Policy": csp},
            )
        if fmt in ("md", "markdown"):
            dl = ((query or {}).get("download") or [""])[0].strip().lower() in ("1", "true", "yes")
            return self._text(
                report.get("markdown") or "",
                "text/markdown; charset=utf-8",
                filename="guatan-%s.md" % report_id,
                download=dl,
            )
        self._json({"ok": True, "report": {k: v for k, v in report.items() if k != "markdown"},
                    "markdown": report.get("markdown")})

    # ------------------------------------------------------------- 配置
    def _validate_base_url(self, raw_url: str, label: str, *, resolve_dns: bool = True) -> str:
        url = raw_url.strip()
        if not url:
            return ""
        try:
            return util.validate_http_url(url, allow_private=util.allow_private_base_urls(),
                                          resolve_dns=resolve_dns)
        except util.UrlSafetyError as exc:
            raise HttpError(400, "%s base_url 不合法：%s" % (label, exc))

    def _apply_secret_and_base_url(self, current: dict, incoming: dict, label: str,
                                   *, default_base: str = "", enabling: bool = False) -> None:
        """统一处理 api_key 的 __clear__、base_url 安全校验及改 base_url 自动清旧 key 防窃取。"""
        old_base_url = str(current.get("base_url", default_base) or "").strip()
        new_base_url = old_base_url
        if "base_url" in incoming and incoming["base_url"] is not None:
            raw_base = _ensure_str(incoming["base_url"], "%s.base_url" % label).strip()
            if raw_base != old_base_url and raw_base != llm._sanitize_public_url(old_base_url):
                if "?" in raw_base:
                    raise HttpError(400, "%s 地址请勿携带查询参数，请单独配置密钥" % label)
                new_base_url = raw_base
            new_base_url = self._validate_base_url(
                new_base_url, label, resolve_dns=enabling or new_base_url != old_base_url
            )
            incoming["base_url"] = new_base_url
        elif enabling:
            self._validate_base_url(old_base_url, label)

        raw_key = incoming.get("api_key")
        if raw_key is not None and not isinstance(raw_key, str):
            raise HttpError(400, "%s.api_key 必须是字符串" % label)
        explicit_new_key = False
        if raw_key == "__clear__":
            incoming.pop("api_key", None)
            current.pop("api_key", None)
        elif isinstance(raw_key, str) and raw_key.strip():
            incoming["api_key"] = raw_key.strip()
            explicit_new_key = True
        else:
            incoming.pop("api_key", None)

        if new_base_url != old_base_url and not explicit_new_key:
            current.pop("api_key", None)

    def _parse_email_list(self, raw, field: str) -> List[str]:
        if raw is None:
            return []
        raw_items: List[str] = []
        if isinstance(raw, str):
            if "\x00" in raw:
                raise HttpError(400, "%s 包含非法控制字符" % field)
            for chunk in _EMAIL_ADDR_SPLIT_RE.split(raw):
                tok = chunk.strip()
                if tok:
                    raw_items.append(tok)
        elif isinstance(raw, list):
            for entry in raw:
                if not isinstance(entry, str):
                    raise HttpError(400, "%s 列表元素必须是字符串" % field)
                if _CTRL_NO_NL_RE.search(entry):
                    raise HttpError(400, "%s 包含非法换行或控制字符" % field)
                tok = entry.strip()
                if tok:
                    raw_items.append(tok)
        else:
            raise HttpError(400, "%s 必须是数组或逗号/换行分隔字符串" % field)

        cleaned: List[str] = []
        seen: Set[str] = set()
        for tok in raw_items:
            if len(tok) > 160:
                raise HttpError(400, "%s 邮箱地址过长" % field)
            try:
                valid = notifier.validate_email_addr(tok)
            except ValueError as exc:
                raise HttpError(400, "%s 包含无效邮箱地址：%s" % (field, exc))
            if valid not in seen:
                seen.add(valid)
                cleaned.append(valid)
                if len(cleaned) >= 30:
                    break
        return cleaned

    def _prepare_llm_config(self, database, raw_section: dict) -> dict:
        incoming = dict(raw_section)
        current = dict(database.get_config("llm", {}) or {})
        preset = _ensure_str(incoming.pop("preset", ""), "llm.preset").strip()
        if preset and preset in llm.PRESETS:
            for key, value in llm.PRESETS[preset].items():
                incoming.setdefault(key, value)
        if "command" in incoming and incoming["command"] is not None:
            incoming["command"] = _parse_incoming_command(
                incoming["command"], current.get("command")
            )
        for str_field in ("type", "model"):
            if str_field in incoming and incoming[str_field] is not None:
                incoming[str_field] = _ensure_str(incoming[str_field], "llm." + str_field).strip()
        if incoming.get("enabled") is not None:
            incoming["enabled"] = _parse_bool(incoming["enabled"], "llm.enabled")
        if incoming.get("type") is not None:
            incoming["type"] = incoming["type"].lower()
        old_type = str(current.get("type") or "").lower()
        kind = incoming.get("type") if incoming.get("type") is not None else old_type
        was_http = old_type in ("openai", "anthropic") and current.get("enabled", True)
        enabled = incoming.get("enabled") if incoming.get("enabled") is not None else current.get("enabled", True)
        adding_key = bool(incoming.get("api_key") and incoming["api_key"] != "__clear__")
        activating = enabled and kind in ("openai", "anthropic") and (
            not was_http or kind != old_type or (adding_key and not current.get("api_key"))
        )
        if old_type != kind and not current.get("base_url") and old_type in ("openai", "anthropic"):
            current.pop("api_key", None)
        self._apply_secret_and_base_url(current, incoming, "llm", enabling=activating)
        if "temperature" in incoming and incoming["temperature"] is not None:
            incoming["temperature"] = _parse_float(
                incoming["temperature"], "llm.temperature", default=0.8, min_val=0.0, max_val=2.0, clamp=True
            )
        merged = dict(current)
        for field in ("type", "base_url", "model", "api_key", "command", "temperature", "enabled"):
            if field in incoming and incoming[field] is not None:
                merged[field] = incoming[field]
        if (enabled and kind in ("openai", "anthropic") and merged.get("api_key")
                and not merged.get("base_url") and (activating or current.get("base_url"))):
            # 未填写地址时，执行层会使用所选服务的默认地址。
            self._validate_base_url(llm.PRESETS[kind]["base_url"], "llm")
        _check_cli_activation(current, merged)
        return merged

    def _prepare_tieba_config(self, database, raw_section: dict) -> dict:
        incoming = dict(raw_section)
        current = dict(database.get_config("tieba", {}) or {})
        raw_cookie = incoming.get("cookie")
        if raw_cookie is not None and not isinstance(raw_cookie, str):
            raise HttpError(400, "tieba.cookie 必须是字符串")
        if raw_cookie == "__clear__":
            current.pop("cookie", None)
        elif raw_cookie and raw_cookie.strip():
            cookie = util.normalize_cookie(raw_cookie)
            if cookie:
                current["cookie"] = cookie
        if incoming.get("delay") is not None:
            current["delay"] = _parse_float(
                incoming["delay"], "tieba.delay", default=0.35, min_val=0.0, max_val=3.0, clamp=True
            )
        return current

    def _prepare_monitor_config(self, database, raw_section: dict) -> dict:
        incoming = dict(raw_section)
        current = dict(database.get_config("monitor", {}) or {})
        if incoming.get("max_pages") is not None:
            current["max_pages"] = _parse_int(
                incoming["max_pages"], "monitor.max_pages", default=40, min_val=5, max_val=200, clamp=True
            )
        if "keywords" in incoming and incoming["keywords"] is not None:
            raw_kws = incoming["keywords"]
            if not isinstance(raw_kws, list):
                raise HttpError(400, "monitor.keywords 必须是数组")
            kws: List[str] = []
            seen_kw: Set[str] = set()
            for entry in raw_kws:
                if not isinstance(entry, str):
                    raise HttpError(400, "monitor.keywords 列表元素必须是字符串")
                cleaned_kw = entry.strip()[:80]
                if cleaned_kw and cleaned_kw not in seen_kw:
                    seen_kw.add(cleaned_kw)
                    kws.append(cleaned_kw)
                    if len(kws) >= 100:
                        break
            current["keywords"] = kws
        return current

    def _prepare_vision_config(self, database, raw_section: dict) -> dict:
        return self._prepare_visual_config(database, raw_section, "vision")

    def _prepare_image_config(self, database, raw_section: dict) -> dict:
        return self._prepare_visual_config(database, raw_section, "image")

    def _prepare_visual_config(self, database, raw_section: dict, label: str) -> dict:
        incoming = dict(raw_section)
        current = dict(database.get_config(label, {}) or {})
        is_vision = label == "vision"
        previous = vision.config_of(database) if is_vision else image.config_of(database)
        fields = ("model", "type") if is_vision else ("model", "size")
        for key in fields:
            if incoming.get(key) is not None:
                current[key] = _ensure_str(incoming[key], label + "." + key).strip()
        if is_vision and incoming.get("command") is not None:
            current["command"] = _parse_incoming_command(incoming["command"], current.get("command"))
        kind = str(current.get("type") or "openai").lower() if is_vision else ""
        cli = kind == "cli"
        defaults = llm.PRESETS.get(kind, {}).get("base_url", "")
        type_changed = is_vision and kind != previous.get("type")
        if type_changed and not current.get("base_url"):
            current.pop("api_key", None)
        if incoming.get("enabled") is not None:
            enabled = _parse_bool(incoming["enabled"], label + ".enabled")
        elif database.get_config(label):
            enabled = bool(previous.get("enabled"))
        else:
            key = incoming.get("api_key")
            enabled = (cli or bool(isinstance(key, str) and key.strip() and key != "__clear__")
                       or (kind == "openai" and util.is_loopback_url(incoming.get("base_url") or "")))
        current["enabled"] = enabled
        if is_vision:
            _check_cli_activation(previous, current)
        adding_key = bool(incoming.get("api_key") and incoming["api_key"] != "__clear__"
                          and not previous.get("api_key"))
        self._apply_secret_and_base_url(
            current, incoming, label, default_base=defaults,
            enabling=enabled and not cli and (type_changed or not previous.get("enabled") or adding_key),
        )
        for field in ("base_url", "api_key"):
            if incoming.get(field) is not None:
                current[field] = incoming[field]
        return current

    def _prepare_notify_config(self, database, raw_section: dict) -> dict:
        incoming = dict(raw_section)
        current = notifier.normalize_notify_config(database.get_config("notify", {}) or {})
        if "browser_notify" in incoming and incoming["browser_notify"] is not None:
            current["browser_notify"] = _parse_bool(incoming["browser_notify"], "notify.browser_notify")
        if "email" in incoming and incoming["email"] is not None:
            if not isinstance(incoming["email"], dict):
                raise HttpError(400, "notify.email 必须是对象")
            inc_email = dict(incoming["email"])
            cur_email = dict(current.get("email") or {})
            old_host = str(cur_email.get("smtp_host") or "").strip().lower()
            old_port = util.safe_int(cur_email.get("smtp_port"), 465)
            old_user = str(cur_email.get("username") or "").strip()
            old_sec = str(cur_email.get("security") or "ssl").strip().lower()

            if "enabled" in inc_email and inc_email["enabled"] is not None:
                cur_email["enabled"] = _parse_bool(inc_email["enabled"], "notify.email.enabled")

            if "smtp_host" in inc_email and inc_email["smtp_host"] is not None:
                raw_host = _ensure_str(inc_email["smtp_host"], "notify.email.smtp_host").strip()
                if raw_host and _CTRL_WS_RE.search(raw_host):
                    raise HttpError(400, "notify.email.smtp_host 包含非法空白或控制字符")
                cur_email["smtp_host"] = raw_host

            if "smtp_port" in inc_email and inc_email["smtp_port"] is not None:
                cur_email["smtp_port"] = _parse_int(
                    inc_email["smtp_port"], "notify.email.smtp_port", min_val=1, max_val=65535
                )

            if "security" in inc_email and inc_email["security"] is not None:
                sec = _ensure_str(inc_email["security"], "notify.email.security").strip().lower()
                if sec not in _VALID_EMAIL_SECURITY:
                    raise HttpError(400, "notify.email.security 只能是 ssl / starttls / none")
                cur_email["security"] = sec

            if "username" in inc_email and inc_email["username"] is not None:
                raw_user = _ensure_str(inc_email["username"], "notify.email.username")
                if _CTRL_NO_NL_RE.search(raw_user):
                    raise HttpError(400, "notify.email.username 包含非法控制字符")
                cur_email["username"] = raw_user.strip()

            if "from_addr" in inc_email and inc_email["from_addr"] is not None:
                raw_from = _ensure_str(inc_email["from_addr"], "notify.email.from_addr")
                if _CTRL_NO_NL_RE.search(raw_from):
                    raise HttpError(400, "notify.email.from_addr 包含非法换行或控制字符")
                cleaned_from = raw_from.strip()
                if cleaned_from:
                    try:
                        cleaned_from = notifier.validate_email_addr(cleaned_from)
                    except ValueError as exc:
                        raise HttpError(400, "notify.email.from_addr 邮箱格式不合法：%s" % exc)
                cur_email["from_addr"] = cleaned_from

            if "to_addrs" in inc_email and inc_email["to_addrs"] is not None:
                cur_email["to_addrs"] = self._parse_email_list(
                    inc_email["to_addrs"], "notify.email.to_addrs"
                )

            if "subject_prefix" in inc_email and inc_email["subject_prefix"] is not None:
                raw_prefix = _ensure_str(inc_email["subject_prefix"], "notify.email.subject_prefix")
                cleaned_prefix = util.sanitize_header(raw_prefix)[:60]
                cur_email["subject_prefix"] = cleaned_prefix or "[贴吧监控]"

            raw_pwd = inc_email.get("password")
            if raw_pwd is not None and not isinstance(raw_pwd, str):
                raise HttpError(400, "notify.email.password 必须是字符串")
            explicit_new_pwd = False
            if raw_pwd == "__clear__":
                cur_email["password"] = ""
            elif isinstance(raw_pwd, str) and raw_pwd != "":
                if _CTRL_NO_NL_RE.search(raw_pwd):
                    raise HttpError(400, "notify.email.password 包含非法控制字符")
                if raw_pwd.strip():
                    cur_email["password"] = raw_pwd
                    explicit_new_pwd = True

            new_host = str(cur_email.get("smtp_host") or "").strip().lower()
            new_port = util.safe_int(cur_email.get("smtp_port"), 465)
            new_user = str(cur_email.get("username") or "").strip()
            new_sec = str(cur_email.get("security") or "ssl").strip().lower()
            if (
                new_host != old_host
                or new_port != old_port
                or new_user != old_user
                or (new_sec == "none" and old_sec != "none")
            ) and not explicit_new_pwd:
                cur_email["password"] = ""

            host_val = str(cur_email.get("smtp_host") or "").strip()
            port_val = util.safe_int(cur_email.get("smtp_port"), 465)
            if host_val:
                is_literal_ip = False
                try:
                    ipaddress.ip_address(host_val.strip("[]"))
                    is_literal_ip = True
                except ValueError:
                    is_literal_ip = False
                try:
                    cur_email["smtp_host"] = notifier.validate_smtp_host(
                        host_val,
                        port_val,
                        resolve_dns=bool(cur_email.get("enabled")) or is_literal_ip,
                    )
                except (ValueError, util.UrlSafetyError) as exc:
                    raise HttpError(400, "SMTP 主机不合法：%s" % exc)

            current["email"] = cur_email

        return notifier.normalize_notify_config(current)

    def _prepare_embedding_config(self, database, raw_section: dict) -> dict:
        incoming = dict(raw_section)
        current = dict(database.get_config("embedding", {}) or {})
        previous = embed.config_of(database)
        for key in ("type", "model", "rerank_model"):
            if incoming.get(key) is not None:
                current[key] = _ensure_str(incoming[key], "embedding." + key).strip()
        kind = str(current.get("type") or previous.get("type") or "volcengine").strip().lower()
        if kind not in ("volcengine", "openai", "local"):
            raise HttpError(400, "embedding.type 只能是 volcengine / openai / local")
        current["type"] = kind
        if incoming.get("enabled") is not None:
            enabled = _parse_bool(incoming["enabled"], "embedding.enabled")
        else:
            enabled = bool(previous.get("enabled"))
        current["enabled"] = enabled
        is_local = kind == "local"
        defaults = embed.PRESETS.get(kind, {}).get("base_url", "")
        type_changed = kind != previous.get("type")
        if is_local:
            current["base_url"] = ""
            if incoming.get("api_key") == "__clear__":
                current.pop("api_key", None)
        else:
            adding_key = bool(incoming.get("api_key") and incoming["api_key"] != "__clear__"
                              and not previous.get("api_key"))
            self._apply_secret_and_base_url(
                current, incoming, "embedding", default_base=defaults,
                enabling=enabled and (type_changed or not previous.get("enabled") or adding_key),
            )
            for field in ("base_url", "api_key"):
                if incoming.get(field) is not None:
                    current[field] = incoming[field]
        if incoming.get("rerank_url") is not None:
            raw_rr = _ensure_str(incoming["rerank_url"], "embedding.rerank_url").strip()
            if raw_rr:
                if "?" in raw_rr:
                    raise HttpError(400, "embedding.rerank_url 请勿携带查询参数")
                raw_rr = self._validate_base_url(raw_rr, "embedding.rerank_url", resolve_dns=enabled)
            current["rerank_url"] = raw_rr
        return current

    def _save_config(self, body: dict) -> None:
        app = self._app()
        database = app.db
        section_handlers = (
            ("llm", self._prepare_llm_config),
            ("tieba", self._prepare_tieba_config),
            ("monitor", self._prepare_monitor_config),
            ("vision", self._prepare_vision_config),
            ("embedding", self._prepare_embedding_config),
            ("image", self._prepare_image_config),
            ("notify", self._prepare_notify_config),
        )
        with app._config_lock:
            snapshot = app.config_snapshot(body.get("revision"))
            pending: Dict[str, dict] = {}
            for section, builder in section_handlers:
                if section not in body or body.get(section) is None:
                    continue
                raw_sec = body.get(section)
                if not isinstance(raw_sec, dict):
                    raise HttpError(400, "%s 配置必须是对象" % section)
                pending[section] = builder(snapshot, raw_sec)

            if pending:
                with database.atomic():
                    app.config_snapshot(snapshot.revision)
                    database.set_configs_atomic(pending)
                    snapshot = app.config_snapshot()
                if "llm" in pending:
                    app.clear_cli_cache()

            cfg_view = self._config_view(snapshot)

        self._json({"ok": True, "config": cfg_view})

    def _bot_action(self, parts: list, body: dict) -> None:
        bot = self._app().replybot
        if parts == ["preview"]:
            return self._json({"ok": True, **bot.preview(body)})
        if parts == ["context"]:
            return self._json({"ok": True, "context": bot.context(body)})
        if parts == ["configure"]:
            bot.configure(body)
        elif parts == ["sync"]:
            bot.sync()
        elif parts == ["browse"]:
            summary = bot.browse_once(manual=True)
            return self._json({"ok": True, "summary": summary, **bot.view()})
        elif parts == ["memory", "delete"]:
            kind = _ensure_str(body.get("kind"), "记忆类型")
            key = _ensure_str(body.get("key"), "记忆标识")
            memory = bot.delete_memory(kind, key)
            return self._json({"ok": True, "memory": memory, **bot.view()})
        elif parts == ["memory", "clear"]:
            scope = _ensure_str(body.get("scope") or "all", "清理范围")
            memory = bot.clear_memory(scope)
            return self._json({"ok": True, "memory": memory, **bot.view()})
        elif len(parts) == 2 and parts[1] in ("write", "dismiss", "send"):
            item_id = _parse_int(parts[0], "消息编号", min_val=1, max_val=util.SQLITE_INT_MAX)
            revision = _parse_int(body.get("revision"), "消息版本", min_val=1)
            if parts[1] == "write":
                bot.write(item_id, revision, manual=True)
            elif parts[1] == "dismiss":
                bot.dismiss(item_id, revision)
            else:
                if body.get("confirm") is not True:
                    raise HttpError(400, "请确认回复内容和发送目标")
                bot.send(item_id, revision, text=_ensure_str(body.get("text"), "回复"))
        else:
            raise HttpError(404, "未找到此 Bot 操作")
        return self._json({"ok": True, **bot.view()})

    # -------------------------------------------------------- 提醒与监控规则
    def _alerts_summary(self, query: dict) -> None:
        app = self._app()
        after = None
        if query.get("after_id"):
            after = _parse_int(query["after_id"][0], "after_id", min_val=0, max_val=util.SQLITE_INT_MAX)
        notify_pub = notifier.public_notify_config(app.db.get_config("notify", {}) or {})
        email_pub = notify_pub.get("email") or {}
        rules_count, enabled_rules = app.db.count_watch_rules()
        mon_status = app.monitor.status(compact=True)
        self._json({
            "ok": True,
            "unread": app.db.count_unread_alerts(),
            "total": app.db.count_alerts(),
            "rules_count": rules_count,
            "enabled_rules": enabled_rules,
            "email_enabled": bool(email_pub.get("enabled")),
            "email_configured": bool(email_pub.get("configured")),
            "browser_notify": bool(notify_pub.get("browser_notify", True)),
            "monitor_running": bool(mon_status.get("running")),
            "pending_alerts": mon_status.get("pending_alerts", 0),
            "pending_emails": mon_status.get("pending_emails", 0),
            **app.db.alert_changes(after),
        })

    def _list_alerts(self, query: dict) -> None:
        app = self._app()
        limit = max(1, min(util.safe_int((query.get("limit") or ["80"])[0], 80), 200))
        raw_offset = (query.get("offset") or [""])[0].strip()
        offset = _parse_int(raw_offset, "offset", min_val=0, max_val=100000) if raw_offset else 0
        unread_raw = (query.get("unread") or [""])[0].strip().lower()
        unread_only = unread_raw in ("1", "true", "yes", "on")
        raw_rule_id = (query.get("rule_id") or [""])[0].strip()
        rule_id: Optional[int] = None
        if raw_rule_id:
            rule_id = _parse_int(raw_rule_id, "rule_id", min_val=1)
        kind = (query.get("kind") or [""])[0].strip().lower()
        search = (query.get("q") or [""])[0].strip()
        if len(search) > 100:
            raise HttpError(400, "搜索内容不能超过 100 个字符")
        filters = {"unread_only": unread_only, "rule_id": rule_id, "event_kind": kind, "query": search}
        compact = query.get("compact") == ["1"]
        marker = app.dashboard_snapshot("inbox", filters) if compact else ""
        if marker and query.get("if_snapshot") == [marker]:
            return self._json({"ok": True, "unchanged": True, "snapshot": marker,
                               "monitor": app.monitor.status(compact=True)})
        inbox = app.db.inbox_page(limit, offset, **filters)
        self._json({
            "ok": True,
            **inbox,
            "snapshot": marker,
            "offset": offset,
            "limit": limit,
            "rules": app.db.list_watch_rules(),
            "sources": app.db.list_sources(compact=compact),
            "notify": notifier.public_notify_config(app.db.get_config("notify", {}) or {}),
            "monitor": app.monitor.status(compact=compact),
        })

    def _alerts_read_all(self) -> None:
        app = self._app()
        updated = app.db.mark_all_alerts_read()
        self._json({
            "ok": True,
            "updated": updated,
            "unread": app.db.count_unread_alerts(),
        })

    def _alert_mark_read(self, aid_raw: str, body: dict) -> None:
        app = self._app()
        alert_id = util.safe_int(aid_raw, 0)
        if alert_id <= 0:
            return self._error(404, "提醒不存在")
        read_flag = (
            True
            if "read" not in body or body.get("read") is None
            else _parse_bool(body.get("read"), "read")
        )
        if not app.db.mark_alert_read(alert_id, read=read_flag):
            return self._error(404, "提醒不存在")
        self._json({
            "ok": True,
            "id": alert_id,
            "read": read_flag,
            "unread": app.db.count_unread_alerts(),
        })

    def _alerts_clear(self, body: dict) -> None:
        app = self._app()
        read_only = _parse_bool(body.get("read_only"), "read_only", default=False)
        deleted = app.db.clear_alerts(read_only=read_only)
        self._json({
            "ok": True,
            "deleted": deleted,
            "unread": app.db.count_unread_alerts(),
        })

    def _alerts_test(self, body: dict) -> None:
        app = self._app()
        raw_rid = body.get("rule_id")
        rule_id: Optional[int] = None
        if isinstance(raw_rid, bool):
            raise HttpError(400, "rule_id 必须是正整数")
        if raw_rid is not None and raw_rid != "" and raw_rid != 0:
            rid_val = _parse_int(raw_rid, "rule_id", min_val=1)
            if not app.db.get_watch_rule(rid_val):
                return self._error(404, "监控规则不存在")
            rule_id = rid_val
        send_email = _parse_bool(body.get("send_email"), "send_email", default=False)
        alert = app.monitor.notifier.send_test_alert(rule_id=rule_id, send_email=send_email)
        self._json({
            "ok": True,
            "alert": alert,
            "unread": app.db.count_unread_alerts(),
        })

    def _notify_test_email(self, body: dict) -> None:
        app = self._app()
        snapshot = app.config_snapshot(body.get("revision"))
        cfg = notifier.normalize_notify_config(snapshot.get_config("notify", {}))
        email = cfg["email"]
        if email["enabled"] and body.get("confirmed_to") != email["to_addrs"]:
            raise HttpError(409, "请核对已保存的收件人后再发送测试邮件")
        result = app.monitor.notifier.test_email_channel(cfg=cfg)
        self._json({"ok": True, "result": result})

    def _validate_rule_payload(
        self,
        body: dict,
        existing: Optional[dict] = None,
    ) -> Tuple[dict, Optional[dict]]:
        """校验并规范化监控规则创建/更新负载，返回 (fields, resolved_user)。"""
        base = dict(existing or {})
        resolved_user: Optional[dict] = None

        if "scope_kind" in body and body.get("scope_kind") is not None:
            scope_kind = _ensure_str(body.get("scope_kind"), "scope_kind").strip().lower()
        else:
            scope_kind = str(base.get("scope_kind") or "all").strip().lower()
        if scope_kind not in _VALID_RULE_SCOPES:
            raise HttpError(400, "scope_kind 只能是 all / forum / thread / user")

        if "scope_key" in body and body.get("scope_key") is not None:
            raw_sk = body.get("scope_key")
            if isinstance(raw_sk, bool) or not isinstance(raw_sk, (str, int)):
                raise HttpError(400, "scope_key 必须是字符串或整数")
            raw_scope_key = str(raw_sk).strip()
        elif existing is not None and scope_kind == str(base.get("scope_kind") or "all").strip().lower():
            raw_scope_key = str(base.get("scope_key") or "").strip()
        else:
            raw_scope_key = ""

        if scope_kind == "all":
            scope_key = ""
        elif scope_kind == "forum":
            scope_key = _normalize_forum_name(raw_scope_key)[:80]
            if not scope_key:
                raise HttpError(400, "指定贴吧范围时吧名不能为空")
        elif scope_kind == "thread":
            tid = util.parse_tid(raw_scope_key)
            if not tid:
                raise HttpError(400, "指定帖子范围时请提供合法的贴吧链接或 tid")
            scope_key = str(tid)
        else:
            if not raw_scope_key:
                raise HttpError(400, "指定用户范围时用户名、数字 ID 或 UID 不能为空")
            same_existing_user = (
                existing is not None
                and _ensure_str(body.get("id_type"), "id_type", "uid").strip().lower() in ("", "uid")
                and str(base.get("scope_kind") or "").strip().lower() == "user"
                and raw_scope_key == str(base.get("scope_key") or "").strip()
                and bool(_DIGITS_UID_RE.fullmatch(raw_scope_key))
            )
            if same_existing_user:
                scope_key = raw_scope_key
                existing_umeta = (base.get("meta") or {}).get("user")
                if isinstance(existing_umeta, dict):
                    disp = (
                        str(existing_umeta.get("nickname") or "").strip()
                        or str(existing_umeta.get("username") or "").strip()
                        or scope_key
                    )
                    resolved_user = {
                        "uid": scope_key,
                        "display_name": disp,
                        "meta": dict(existing_umeta),
                    }
            else:
                id_type = _ensure_str(body.get("id_type"), "id_type", "auto").strip() or "auto"
                resolved_user = self._resolve_user_target(raw_scope_key, id_type=id_type)
                scope_key = resolved_user["uid"]

        if "target_events" in body and body.get("target_events") is not None:
            raw_events = _parse_str_list(body.get("target_events"), "target_events", max_items=10)
            target_events = [e.lower() for e in raw_events]
        elif existing is not None:
            target_events = [
                str(e).strip().lower()
                for e in (base.get("target_events") or [])
                if str(e).strip()
            ]
        else:
            target_events = ["post", "reply"]
        if not target_events:
            raise HttpError(400, "target_events 不能为空，请至少选择 post / reply / ip_change 之一")
        invalid_events = [e for e in target_events if e not in _VALID_RULE_EVENTS]
        if invalid_events:
            raise HttpError(400, "target_events 仅允许 post / reply / ip_change")
        target_events = list(dict.fromkeys(target_events))

        if "ip_filters" in body:
            ip_filters = _parse_str_list(body.get("ip_filters"), "ip_filters", max_items=50, max_len=64)
        else:
            ip_filters = list(base.get("ip_filters") or [])

        if "user_filters" in body:
            user_filters = _parse_str_list(body.get("user_filters"), "user_filters", max_items=50, max_len=80)
        else:
            user_filters = list(base.get("user_filters") or [])

        if "keyword_filters" in body:
            keyword_filters = _parse_str_list(body.get("keyword_filters"), "keyword_filters", max_items=50, max_len=80)
        else:
            keyword_filters = list(base.get("keyword_filters") or [])

        if scope_kind in ("forum", "thread") and set(target_events) == {"ip_change"}:
            raise HttpError(400, "按贴吧或帖子范围监控时，不能仅勾选 IP 属地变更")

        if (
            scope_kind != "user"
            and not ip_filters
            and not user_filters
            and not keyword_filters
            and set(target_events) != {"ip_change"}
        ):
            raise HttpError(400, "请至少设置一项 IP 属地、目标用户或关键词条件，避免无条件刷屏")

        if "notify_channels" in body and body.get("notify_channels") is not None:
            raw_ch = _parse_str_list(body.get("notify_channels"), "notify_channels", max_items=10)
            notify_channels = [c.lower() for c in raw_ch]
        elif existing is not None:
            notify_channels = [
                str(c).strip().lower()
                for c in (base.get("notify_channels") or [])
                if str(c).strip()
            ]
        else:
            notify_channels = ["in_app", "email"]
        if not notify_channels:
            raise HttpError(400, "notify_channels 不能为空，仅允许 in_app / email")
        invalid_ch = [c for c in notify_channels if c not in _VALID_NOTIFY_CHANNELS]
        if invalid_ch:
            raise HttpError(400, "notify_channels 仅允许 in_app / email")
        notify_channels = list(dict.fromkeys(notify_channels))

        if "cooldown_sec" in body and body.get("cooldown_sec") is not None:
            cooldown_sec = _parse_int(
                body.get("cooldown_sec"), "cooldown_sec", min_val=0, max_val=86400, clamp=True
            )
        elif existing is not None:
            cooldown_sec = max(0, min(86400, util.safe_int(base.get("cooldown_sec"), 60)))
        else:
            cooldown_sec = 60

        if "enabled" in body and body.get("enabled") is not None:
            enabled = _parse_bool(body.get("enabled"), "enabled")
        elif existing is not None:
            enabled = bool(base.get("enabled", True))
        else:
            enabled = True

        if "meta" in body and body.get("meta") is not None:
            raw_meta = body.get("meta")
            if not isinstance(raw_meta, dict):
                raise HttpError(400, "meta 必须是对象")
            if len(raw_meta) > MAX_RULE_META_KEYS:
                raise HttpError(400, "meta 字段数量过多（上限 %d 项）" % MAX_RULE_META_KEYS)
            try:
                encoded_meta = json.dumps(raw_meta, ensure_ascii=False).encode("utf-8")
            except (TypeError, ValueError):
                raise HttpError(400, "meta 必须是可序列化的 JSON 对象")
            if len(encoded_meta) > MAX_RULE_META_BYTES:
                raise HttpError(400, "meta 体积超过上限（16 KB）")
            meta = dict(raw_meta)
        else:
            meta = dict(base.get("meta") or {})
        if scope_kind == "user" and resolved_user is not None:
            meta["user"] = dict(resolved_user["meta"])
        elif scope_kind != "user":
            meta.pop("user", None)

        if "name" in body and body.get("name") is not None:
            name = _ensure_str(body.get("name"), "name").strip()[:100]
        elif existing is not None:
            name = str(base.get("name") or "").strip()[:100]
        else:
            name = ""
        if not name:
            user_disp = (
                (resolved_user or {}).get("display_name")
                or (meta.get("user") or {}).get("nickname")
                or (meta.get("user") or {}).get("username")
                or scope_key
            )
            name = _auto_rule_name(
                scope_kind,
                scope_key,
                ip_filters,
                user_filters,
                keyword_filters,
                target_events,
                user_display=str(user_disp or ""),
            )

        fields = {
            "name": name,
            "enabled": enabled,
            "scope_kind": scope_kind,
            "scope_key": scope_key,
            "target_events": target_events,
            "ip_filters": ip_filters,
            "user_filters": user_filters,
            "keyword_filters": keyword_filters,
            "notify_channels": notify_channels,
            "cooldown_sec": cooldown_sec,
            "meta": meta,
        }
        return fields, resolved_user

    def _prepare_auto_sources(
        self,
        body: dict,
        scope_kind: str,
        scope_key: str,
        resolved_user: Optional[dict],
    ) -> List[Tuple[str, str, Optional[dict]]]:
        """解析并校验 auto_add_source 对应的待确保监控源列表（写 DB 前先校验）。"""
        if not _parse_bool(body.get("auto_add_source"), "auto_add_source", default=False):
            return []
        targets: List[Tuple[str, str, Optional[dict]]] = []
        if scope_kind in ("forum", "thread", "user"):
            targets.append((scope_kind, scope_key, resolved_user))
        elif scope_kind == "all":
            watch_forum_raw = body.get("watch_forum")
            if watch_forum_raw not in (None, ""):
                wf = _normalize_forum_name(_ensure_str(watch_forum_raw, "watch_forum"))[:80]
                if wf:
                    targets.append(("forum", wf, None))
            watch_user_raw = body.get("watch_user")
            if watch_user_raw not in (None, ""):
                if isinstance(watch_user_raw, bool) or not isinstance(watch_user_raw, (str, int)):
                    raise HttpError(400, "watch_user 必须是字符串或整数")
                wu = str(watch_user_raw).strip()
                if wu:
                    id_type = _ensure_str(body.get("id_type"), "id_type", "auto").strip() or "auto"
                    uinfo = self._resolve_user_target(wu, id_type=id_type)
                    targets.append(("user", uinfo["uid"], uinfo))
        return targets

    def _replay_rule(self, request_id: str, fingerprint: str) -> Optional[Tuple[dict, list]]:
        database = self._app().db
        receipt = database.rule_request(request_id)
        if not receipt:
            return None
        if receipt["fingerprint"] != fingerprint:
            raise HttpError(409, "同一请求 ID 已用于不同的监控规则")
        rule = database.get_watch_rule(receipt["rule_id"])
        if not rule:
            raise HttpError(409, "该请求创建的规则已经删除，请重新新建")
        sources = [database.get_source(sid) for sid in util.json_loads(receipt["source_ids"], [])]
        return rule, [source for source in sources if source]

    def _write_rule(self, fields: dict, targets: list, existing: Optional[dict],
                    request_id: str, fingerprint: str) -> Tuple[dict, list, bool]:
        database = self._app().db
        with database.atomic():
            # 解析账号期间可能有另一请求已经提交。
            replay = self._replay_rule(request_id, fingerprint) if request_id else None
            if replay:
                return *replay, True
            if existing:
                current = database.get_watch_rule(existing["id"])
                if not current:
                    raise HttpError(404, "监控规则不存在")
                if any(current.get(key) != existing.get(key) for key in fields):
                    raise HttpError(409, "规则已被修改，请刷新后重试")
                rule = database.update_watch_rule(existing["id"], **fields)
            else:
                rule = database.add_watch_rule(fields)
            ensured = [
                self._ensure_watch_source(kind, key, user_info=info)
                for kind, key, info in targets
            ]
            if request_id:
                database.record_rule_request(request_id, fingerprint, rule["id"], ensured)
            return rule, ensured, False

    def _save_rule(
        self,
        body: dict,
        existing: Optional[dict] = None,
    ) -> None:
        app = self._app()
        request_id = fingerprint = ""
        replay = None
        if not existing and "request_id" in body:
            request_id = _ensure_str(body["request_id"], "request_id")
            if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", request_id):
                raise HttpError(400, "request_id 必须是 1 至 128 位的请求标识")
            fingerprint = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
            replay = self._replay_rule(request_id, fingerprint)
        if replay:
            rule, ensured = replay
            replayed = True
        else:
            fields, resolved_user = self._validate_rule_payload(body, existing=existing)
            targets = self._prepare_auto_sources(
                body, fields["scope_kind"], fields["scope_key"], resolved_user
            )
            rule, ensured, replayed = self._write_rule(fields, targets, existing, request_id, fingerprint)
        resp: dict = {"ok": True, "rule": rule, "replayed": replayed}
        if not replayed:
            for source in ensured:
                try:
                    app.monitor.kick(int(source["id"]))
                except Exception:
                    app.log.exception("规则已保存，立即调度监控源 %s 失败", source["id"])
                    resp["schedule_warning"] = "规则和监控源已保存，立即抓取失败，请等待定时轮询"
        if ensured:
            resp["source"] = ensured[0]
            if len(ensured) > 1:
                resp["sources"] = ensured
        self._json(resp)

    def _create_rule(self, body: dict) -> None:
        self._save_rule(body)

    def _update_rule(self, rid_raw: str, body: dict) -> None:
        app = self._app()
        rule_id = util.safe_int(rid_raw, 0)
        existing = app.db.get_watch_rule(rule_id) if rule_id > 0 else None
        if not existing:
            return self._error(404, "监控规则不存在")
        self._save_rule(body, existing)

    def _toggle_rule(self, rid_raw: str) -> None:
        app = self._app()
        rule_id = util.safe_int(rid_raw, 0)
        with app.db.atomic():
            existing = app.db.get_watch_rule(rule_id) if rule_id > 0 else None
            if not existing:
                raise HttpError(404, "监控规则不存在")
            updated = app.db.update_watch_rule(rule_id, enabled=not existing.get("enabled"))
        self._json({"ok": True, "rule": updated, "enabled": bool(updated.get("enabled"))})

    # ------------------------------------------------------------- 媒体
    def _media_url(self, path: str) -> str:
        if not path:
            return ""
        root_real = os.path.realpath(self._app().media_dir)
        path_real = _confine_path(root_real, path)
        if not path_real:
            return ""
        rel = os.path.relpath(path_real, root_real)
        return "/media/" + rel.replace(os.sep, "/")

    def _media_out(self, row: dict, *, compact: bool = False) -> dict:
        if compact:
            out = {k: row[k] for k in ("id", "floor", "sub_id", "status", "error", "analysis")}
        else:
            out = dict(row)
        out["url"] = self._media_url(row.get("path"))
        out["thumb_url"] = self._media_url(row.get("thumb")) or out["url"]
        out["analysis"] = row.get("analysis") or {}
        return out

    def _thread_media(self, tid_raw: str, query: dict) -> None:
        app = self._app()
        tid = util.safe_int(tid_raw, 0)
        if tid <= 0 or not app.db.get_thread(tid):
            return self._error(404, "这个帖还没入库")
        limit = _parse_int((query.get("limit") or [600])[0], "limit", min_val=1, max_val=600, clamp=True)
        offset = _parse_int((query.get("offset") or [0])[0], "offset",
                            min_val=0, max_val=util.SQLITE_INT_MAX)
        if query.get("id"):
            media_id = _parse_int(query["id"][0], "id", min_val=1, max_val=util.SQLITE_INT_MAX)
            offset = app.db.media_position(tid, media_id)
            if offset is None:
                raise HttpError(404, "这张图片不在当前帖子中")
            limit = 1
            item = app.db.get_media(media_id)
            if not item or item["tid"] != tid:
                raise HttpError(404, "图片已被移除")
            rows = [item]
        else:
            rows = app.db.media_rows(tid, limit=limit, offset=offset)
        counts = app.db.media_count(tid)
        compact = query.get("compact") == ["1"]
        self._json({"ok": True, "media": [self._media_out(r, compact=compact) for r in rows],
                    "counts": counts, "limit": limit, "offset": offset,
                    "has_more": offset + len(rows) < counts["total"]})

    def _vision(self, tid_raw: str, body: dict) -> None:
        app = self._app()
        tid = util.safe_int(tid_raw, 0)
        limit = _parse_int(body.get("limit"), "limit", default=6, min_val=1, max_val=60, clamp=True)
        force = _parse_bool(body.get("force"), "force", default=False)
        offset = None
        if "offset" in body:
            offset = _parse_int(body["offset"], "offset", min_val=0, max_val=util.SQLITE_INT_MAX)
        engine = _ensure_str(body.get("engine"), "engine", "auto").strip().lower() or "auto"
        thread = app.db.get_thread(tid) if tid > 0 else None
        if not thread:
            return self._error(404, "帖子不存在")
        cfg = vision.config_of(app.db)
        if engine == "local":
            cfg = dict(cfg)
            cfg["enabled"] = False

        def work(job: Job):
            with app.db.atomic():
                current = app.db.get_thread(tid)
                if not current or current["first_seen"] != thread["first_seen"]:
                    raise ValueError("识图前帖子已删除或重建")
                app.media.register_thread(tid)
            rows = app.db.claim_vision(tid, limit, force, offset)
            try:
                return analyze_rows(job, rows)
            finally:
                app.db.release_vision(rows)

        def analyze_rows(job: Job, rows: List[dict]):
            job.log("待识别 %d 张（引擎：%s）" % (
                len(rows), "多模态 " + (cfg.get("model") or cfg.get("type"))
                if vision.configured(cfg) else "本地 Vision OCR"))
            done = failed = 0
            for index, row in enumerate(rows, 1):
                if job.stop_event.is_set():
                    job.log("服务关闭，识图任务已中止")
                    break
                try:
                    app.db.update_media(int(row["id"]), last_attempt=time.time())
                    row = app.media.download(row)
                    floor_row = app.db._one(
                        "SELECT content FROM floors WHERE tid=? AND floor=? AND sub_id=?",
                        (tid, row.get("floor") or 0, row.get("sub_id") or 0))
                    context = "%s ｜ #%s %s" % (
                        thread.get("title") or "", row.get("floor"),
                        util.clip((floor_row or {}).get("content") or "", 200))
                    out = vision.analyze_media(app.media, row, cfg, context=context)
                    analysis = out.get("analysis") or {}
                    job.log("[%d/%d] #%s %s：%s" % (
                        index, len(rows), row.get("floor"),
                        analysis.get("type") or "?",
                        util.clip((analysis.get("ocr_text") or "").replace("\n", " "), 60)))
                    done += 1
                except Exception as exc:
                    failed += 1
                    err_text = util.scrub_secrets(str(exc))[:300]
                    app.db.update_media(int(row["id"]), status="error", error=err_text,
                                        last_attempt=time.time())
                    job.log("[%d/%d] 失败：%s" % (index, len(rows), err_text))
            with app.db.atomic():
                current = app.db.get_thread(tid)
                if current and current["first_seen"] == thread["first_seen"]:
                    app.db.add_event("vision", "识图完成：%d 张成功 / %d 失败" % (done, failed),
                                     tid=tid)
            return {"done": done, "failed": failed, "total": len(rows),
                    "engine": ("vlm" if vision.configured(cfg) else "macos-vision")}

        job = app.jobs.submit("vision", work)
        self._json({"ok": True, "job_id": job.id})

    # ------------------------------------------------------------- 事件
    def _stories_build(self, body: dict) -> None:
        tids = None
        if "tids" in body:
            if not isinstance(body["tids"], list):
                raise HttpError(400, "tids 必须是帖子 ID 数组")
            tids = [_parse_int(t, "tids[%d]" % i, min_val=1, max_val=util.SQLITE_INT_MAX)
                    for i, t in enumerate(body["tids"])]
        threshold = _parse_float(
            body.get("threshold"), "threshold", default=0.55, min_val=0.1, max_val=0.95, clamp=True
        )
        stories = linker.build_stories(self._app().db, tids, threshold=threshold)
        self._json({"ok": True, "stories": stories})

    def _story_detail(self, story_id: str) -> None:
        app = self._app()
        story = app.db.get_story(story_id)
        if not story:
            return self._error(404, "事件不存在")
        story["timeline"] = linker.story_timeline(app.db, story_id, limit=120)
        story["stats"] = linker.story_stats(app.db, story_id)
        story["reports"] = app.db.list_reports(story_id=story_id, limit=10)
        self._json({"ok": True, "story": story})

    def _story_summarize(self, story_id: str, body: dict) -> None:
        mode = _ensure_str(body.get("mode"), "mode", "daily").strip() or "daily"
        if mode not in prompts.MODES:
            raise HttpError(400, "未知模式：%s" % mode)
        provider = _ensure_str(body.get("provider"), "provider", "auto").strip() or "auto"
        neutral = _parse_bool(body.get("neutral"), "neutral", default=False)
        extra = _ensure_str(body.get("extra"), "extra")[:500]
        app = self._app()
        if not app.db.get_story(story_id):
            return self._error(404, "事件不存在")

        def work(job: Job):
            job.log("合并多贴材料…")
            report = summarize.generate_story(app.db, story_id, mode, provider,
                                              neutral, extra, progress=job.log)
            job.log("事件报告完成：%s" % report["title"])
            return {"report_id": report["id"], "title": report["title"],
                    "meta": report["meta"]}

        job = app.jobs.submit("story", work)
        self._json({"ok": True, "job_id": job.id})

    def _forum_crawl(self, body: dict) -> None:
        kw = _normalize_forum_name(_ensure_str(body.get("kw"), "kw"))[:80]
        if not kw:
            raise HttpError(400, "缺少吧名")
        pages = _parse_int(body.get("pages"), "pages", default=2, min_val=1, max_val=10, clamp=True)
        keyword = _ensure_str(body.get("keyword"), "keyword").strip()[:80]
        min_replies = _parse_int(body.get("min_replies"), "min_replies", default=20, min_val=0, clamp=True)
        limit = _parse_int(body.get("limit"), "limit", default=3, min_val=1, max_val=10, clamp=True)
        app = self._app()

        def work(job: Job):
            client = app.monitor._client()
            found_by_tid: Dict[int, dict] = {}
            for pn in range(1, pages + 1):
                if job.stop_event.is_set():
                    job.log("服务关闭，抓取已中止")
                    return {"threads": [], "stories": []}
                data = client.forum_threads(kw, pn=pn, rn=30)
                job.log("吧列表第 %d 页：%d 帖" % (pn, len(data.get("threads") or [])))
                for thread in data.get("threads") or []:
                    tid = util.safe_int(thread.get("tid"), 0)
                    if tid <= 0:
                        continue
                    if keyword and keyword not in (thread.get("title") or ""):
                        continue
                    if util.safe_int(thread.get("reply_num"), 0) < min_replies:
                        continue
                    prev = found_by_tid.get(tid)
                    if not prev or util.safe_int(thread.get("reply_num"), 0) > util.safe_int(prev.get("reply_num"), 0):
                        found_by_tid[tid] = thread
                if job.stop_event.wait(0.4):
                    job.log("服务关闭，抓取已中止")
                    return {"threads": [], "stories": []}
            found = sorted(found_by_tid.values(), key=lambda t: -util.safe_int(t.get("reply_num"), 0))
            picked = found[:limit]
            job.log("命中 %d 帖（去重），取前 %d 帖抓详情" % (len(found), len(picked)))
            imported = []
            for thread in picked:
                if job.stop_event.is_set():
                    job.log("服务关闭，抓取已中止")
                    break
                try:
                    tid = int(thread["tid"])
                    before = app.db.get_thread(tid)
                    bundle = client.fetch_thread_pb(tid)
                    if job.stop_event.is_set():
                        break
                    if util.safe_sqlite_int(bundle["meta"].get("tid")) != tid:
                        raise ValueError("返回的帖子 ID 与请求不一致")
                    client.hydrate_subs(tid, bundle["floors"],
                                        op_id=bundle["meta"].get("author_id") or 0,
                                        max_pids=20)
                    if job.stop_event.is_set():
                        break
                    fetched = util.safe_int(bundle.get("pages"))
                    complete = (bundle.get("complete") is True and not bundle.get("aborted")
                                and fetched == util.safe_int(bundle.get("total_pages")) and fetched > 0
                                and any(not row.get("sub_id") for row in bundle["floors"]))
                    with app.db.atomic():
                        current = app.db.get_thread(tid)
                        if (current or {}).get("last_seen") != (before or {}).get("last_seen"):
                            job.log("帖子 %d 在抓取期间已变化，跳过旧结果" % tid)
                            continue
                        app.db.upsert_thread(bundle["meta"])
                        app.db.upsert_floors(tid, bundle["floors"])
                        app.db.record_scan(tid, complete, fetched)
                        app.db.refresh_thread_counts(tid)
                        app.media.register_thread(tid)
                    imported.append(tid)
                    job.log("已抓《%s》%d 楼" % (
                        util.clip(thread.get("title") or "", 24), len(bundle["floors"])))
                except Exception as exc:
                    job.log("抓取失败 %s：%s" % (thread.get("tid"), util.scrub_secrets(str(exc))))
            stories = linker.build_stories(app.db, imported) if imported and not job.stop_event.is_set() else []
            job.log("聚类得到 %d 个事件" % len(stories))
            return {"threads": imported, "stories": [s["id"] for s in stories]}

        job = app.jobs.submit("forum", work)
        self._json({"ok": True, "job_id": job.id})

    # ---------------------------------------------------------- 工具箱接口
    def _require_toolbox(self):
        app = self._app()
        if not TOOLBOX_AVAILABLE or app.profiles is None or app.lottery is None or tb_workshop is None:
            raise HttpError(503, "工具箱模块未加载")
        return app

    def _send_avatar(self, app: App, blob: bytes, mime: str) -> None:
        cache_scope = "private" if app.auth_token else "public"
        self._send(
            200,
            blob,
            mime,
            cache_control="%s, max-age=3600" % cache_scope,
            extra={"Content-Security-Policy": "default-src 'none'; sandbox"},
        )

    def _api_toolbox_get(self, route: str, query: dict) -> None:
        app = self._require_toolbox()

        # --- 用户查档 (/api/profile/*) ---
        if route == "profile/lookup":
            q = (query.get("q") or [""])[0]
            id_type = (query.get("type") or ["auto"])[0]
            prof = app.profiles.lookup(q, id_type=id_type)
            return self._json({"ok": True, "profile": prof})

        if route == "profile/posts":
            uid = (query.get("uid") or [""])[0]
            kind = (query.get("kind") or ["thread"])[0]
            pn = util.safe_int((query.get("pn") or ["1"])[0], 1)
            rn = util.safe_int((query.get("rn") or ["15"])[0], 15)
            res = app.profiles.get_posts(uid, kind=kind, pn=pn, rn=rn)
            return self._json({"ok": True, **res})

        if route == "profile/forums":
            uid = (query.get("uid") or [""])[0]
            pn = util.safe_int((query.get("pn") or ["1"])[0], 1)
            page_size = util.safe_int((query.get("page_size") or ["30"])[0], 30)
            res = app.profiles.get_forums(uid, pn=pn, page_size=page_size)
            return self._json({"ok": True, **res})

        if route == "profile/history":
            platform = (query.get("platform") or ["tieba"])[0]
            uid = (query.get("uid") or [""])[0]
            limit = util.safe_int((query.get("limit") or ["30"])[0], 30)
            res = app.profiles.get_history(platform, uid, limit=limit)
            return self._json({"ok": True, **res})

        if route == "profile/recent":
            limit = util.safe_int((query.get("limit") or ["12"])[0], 12)
            items = app.profiles.recent_lookups(limit=limit)
            return self._json({"ok": True, "items": items})

        if route == "profile/avatar":
            portrait = (query.get("portrait") or [""])[0]
            blob, mime = app.profiles.fetch_avatar(portrait)
            return self._send_avatar(app, blob, mime)

        if route == "profile/netease-avatar":
            uid = (query.get("uid") or [""])[0]
            blob, mime = app.profiles.fetch_netease_avatar(uid)
            return self._send_avatar(app, blob, mime)

        # --- 生成工坊 (/api/workshop/*) ---
        if route == "workshop/daily":
            zodiac = (query.get("zodiac") or [""])[0]
            res = tb_workshop.daily_widget(zodiac=zodiac)
            return self._json({"ok": True, **res})

        # --- 福利抽奖 (/api/lottery/*，统一使用 ?id= 查询参数) ---
        if route == "lottery/summary":
            res = app.lottery.summary()
            return self._json({"ok": True, **res})

        if route == "lottery/records":
            raw_lim = (query.get("limit") or [""])[0].strip()
            raw_off = (query.get("offset") or [""])[0].strip()
            lim = _parse_int(raw_lim, "limit", min_val=1, max_val=500, clamp=True) if raw_lim else 200
            off = _parse_int(raw_off, "offset", min_val=0, max_val=100000) if raw_off else 0
            res = app.lottery.list_records(limit=lim, offset=off)
            return self._json({"ok": True, **res})

        if route == "lottery/draw":
            draw_id = (query.get("id") or [""])[0]
            draw = app.lottery.get_draw(draw_id)
            return self._json({"ok": True, "draw": draw})

        if route == "lottery/campaign":
            camp_id = (query.get("id") or [""])[0]
            camp = app.lottery.get_campaign(camp_id)
            return self._json({"ok": True, "campaign": camp})

        if route == "lottery/draw/report":
            draw_id = (query.get("id") or [""])[0]
            nonce = secrets.token_urlsafe(16)
            html_doc = app.lottery.get_draw_report_html(draw_id, csp_nonce=nonce)
            csp = (
                "default-src 'none'; "
                "style-src 'unsafe-inline'; "
                "script-src 'nonce-%s'; "
                "base-uri 'none'; "
                "form-action 'none'; "
                "object-src 'none'"
                % nonce
            )
            return self._send(
                200,
                html_doc.encode("utf-8"),
                "text/html; charset=utf-8",
                extra={"Content-Security-Policy": csp},
            )

        if route == "lottery/draw/csv":
            draw_id = (query.get("id") or [""])[0]
            kind = (query.get("kind") or ["winners"])[0]
            csv_path, filename = app.lottery.resolve_draw_csv_path(draw_id, kind=kind)
            safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename) or "lottery.csv"
            return self._stream_file(
                csv_path,
                content_type="text/csv; charset=utf-8",
                extra={
                    "Content-Disposition": 'attachment; filename="%s"' % safe_name,
                    "Content-Security-Policy": "default-src 'none'; sandbox",
                },
            )

        self._error(404, "未知接口 GET /api/%s" % route)

    def _api_toolbox_post(self, route: str, body: dict) -> None:
        app = self._require_toolbox()

        if route == "workshop/blank-code":
            text = body.get("text")
            if text is None:
                text = ""
            if not isinstance(text, str):
                raise HttpError(400, "text 必须是字符串")
            raw_mode = body.get("mode")
            if raw_mode is None:
                mode = "fe00"
            elif isinstance(raw_mode, str):
                mode = raw_mode.strip() or "fe00"
            else:
                raise HttpError(400, "mode 必须是字符串")
            res = tb_workshop.generate_blank_code(text, mode=mode)
            return self._json({"ok": True, **res})

        if route == "workshop/collage":
            names = body.get("names")
            if not isinstance(names, (list, str)):
                raise HttpError(400, "names 必须是用户名列表或字符串")
            res = tb_workshop.resolve_collage_batch(app.profiles, names, max_items=16)
            return self._json({"ok": True, **res})

        if route == "lottery/run":
            prepared = app.lottery.prepare_run_payload(dict(body))

            def work(job: Job):
                detail = app.lottery.run_draw_job(
                    prepared, log=job.log, stop_event=job.stop_event
                )
                return {
                    "draw_id": detail.get("draw_id", ""),
                    "campaign_id": detail.get("campaign_id"),
                    "round": detail.get("round", 0),
                    "tid": detail.get("tid", 0),
                    "created_at": detail.get("created_at", ""),
                    "seed": detail.get("seed", ""),
                    "result_sha256": detail.get("result_sha256", ""),
                    "job_summary": detail.get("job_summary"),
                }

            job = app.jobs.submit("lottery", work)
            return self._json({"ok": True, "job_id": job.id})

        if route == "lottery/verify":
            res = app.lottery.verify(body)
            return self._json({"ok": True, **res})

        self._error(404, "未知接口 POST /api/%s" % route)

    # ------------------------------------------------------------- 导入
    def _import(self, body: dict) -> None:
        app = self._app()
        lines: List[str] = []
        if "jsonl" in body and body.get("jsonl") is not None:
            raw_jsonl = _ensure_str(body.get("jsonl"), "jsonl")
            lines = raw_jsonl.splitlines()
        else:
            raw_path = _ensure_str(body.get("path"), "path").strip()
            if not raw_path or "\x00" in raw_path:
                raise HttpError(400, "请提供 jsonl 内容或 data/imports 目录内的文件路径")
            target_real = _confine_path(app.imports_dir, raw_path)
            if not target_real:
                raise HttpError(403, "仅允许导入 data/imports 目录内的文件")
            if not os.path.isfile(target_real):
                raise HttpError(404, "导入文件不存在")
            try:
                size = os.path.getsize(target_real)
            except OSError:
                raise HttpError(404, "导入文件不存在")
            if size > MAX_IMPORT_BYTES:
                raise HttpError(413, "导入文件太大（上限 16 MB）")
            with open(target_real, "r", encoding="utf-8", errors="surrogateescape") as fh:
                lines = fh.read().splitlines()

        by_tid: Dict[int, List[dict]] = {}
        errors = []
        failed = 0
        for number, line in enumerate(lines, 1):
            line = line.strip()
            if not line:
                continue
            try:
                tid, floor = _parse_import_row(line)
            except (ValueError, RecursionError, HttpError) as exc:
                failed += 1
                if len(errors) < 50:
                    reason = exc.message if isinstance(exc, HttpError) else "JSON 格式或编码无效"
                    errors.append({"line": number, "reason": reason})
                continue
            by_tid.setdefault(tid, []).append(floor)

        inserted = skipped = 0
        with app.db.atomic():
            for tid, floors in by_tid.items():
                existing = app.db.get_thread(tid)
                if not existing:
                    app.db.upsert_thread({"tid": tid, "title": "导入：tid %s" % tid})
                added = app.db.upsert_floors(tid, floors, insert_only=True)
                inserted += len(added)
                skipped += len(floors) - len(added)
                if added:
                    if not existing:
                        app.db.upsert_thread({"tid": tid, "reply_num": len(added)})
                    app.db.refresh_thread_counts(tid, update_created=not existing)
        self._json({"ok": True, "threads": len(by_tid), "floors": inserted,
                    "inserted": inserted, "updated": 0, "skipped": skipped,
                    "failed": failed, "errors": errors, "errors_truncated": failed > len(errors)})


# --------------------------------------------------------------------- CLI
def seed(app: App) -> None:
    """塞两个演示源：一个正在直播的面基贴 + 贴吧热榜。"""
    database = app.db
    database.add_source("thread", "11154226751", title="直播一下和自称C8男的面基", interval=120)
    database.add_source("hot", "hot", title="贴吧热榜", interval=900)
    database.add_event("system", "已载入演示源，首次全量抓取需要十几秒")
    app.monitor.kick()


def setup_logging(verbose: bool = False, log_dir: str = DATA_DIR) -> None:
    util.ensure_dir(log_dir)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S")
    root = logging.getLogger("guatan")
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.handlers.clear()
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    root.addHandler(stream)
    try:
        fh = logging.FileHandler(os.path.join(log_dir, "guatan.log"), encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except OSError:
        pass
    logging.getLogger("guatan.http").setLevel(logging.WARNING)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="贴吧工具箱 · 查档 / 工坊 / 抽奖 / 瓜田雷达 / 提醒监控")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    default_db = os.path.join(DATA_DIR, "guatan.db")
    parser.add_argument("--db", default=default_db)
    parser.add_argument("--results-dir", default=None, help="抽奖结果目录（开发仓默认根 results/，独立运行默认 data/results）")
    parser.add_argument("--no-monitor", action="store_true", help="只开网页，不自动轮询")
    parser.add_argument("--seed", action="store_true", help="写入演示源")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--token", default=None, help="访问令牌（也可用 GUATAN_TOKEN 环境变量）")
    parser.add_argument("--insecure-no-auth", action="store_true",
                        help="允许在非回环地址无令牌启动（不推荐）")
    args = parser.parse_args(argv)

    token = (args.token if args.token is not None else os.environ.get("GUATAN_TOKEN", "")).strip()
    if not _is_loopback_host(args.host) and not token and not args.insecure_no_auth:
        sys.stderr.write(
            "错误：监听非本机回环地址（%s）时必须启用访问鉴权。\n"
            "请通过 --token 或环境变量 GUATAN_TOKEN 配置访问令牌，或改为 --host 127.0.0.1 "
            "并通过反向代理（Nginx/Caddy）暴露服务；如确需无鉴权开放，请显式传入 --insecure-no-auth。\n"
            % args.host
        )
        return 2

    if args.port < 1 or args.port > 65535:
        sys.stderr.write("错误：--port 必须在 1 到 65535 之间（收到 %d）\n" % args.port)
        return 2

    eff_results_dir = args.results_dir
    if eff_results_dir is None and REPO_ROOT != ROOT and os.path.abspath(args.db) == os.path.abspath(default_db):
        eff_results_dir = os.path.join(REPO_ROOT, "results")

    db_dir = os.path.dirname(os.path.abspath(args.db)) or DATA_DIR
    # 先取得监听端口，避免启动失败的进程提前迁移数据库、恢复邮件或开始轮询。
    try:
        server = GuatanServer((args.host, args.port), Handler)
    except OSError as exc:
        sys.stderr.write("无法监听 %s:%d，%s\n" % (args.host, args.port, exc))
        return 2
    try:
        setup_logging(args.verbose, log_dir=db_dir)
        app = App(args.db, enable_monitor=not args.no_monitor, auth_token=token,
                  results_dir=eff_results_dir)
        server.app = app
    except BaseException:
        server.server_close()
        raise

    if threading.current_thread() is threading.main_thread():
        def _on_sigterm(_signum, _frame):
            threading.Thread(target=server.shutdown, daemon=True, name="sigterm-shutdown").start()

        signal.signal(signal.SIGTERM, _on_sigterm)

    url = "http://%s:%d" % (args.host, args.port)
    print("\n✨  贴吧工具箱 · 瓜田雷达已启动  %s" % url)
    print("    数据文件：%s" % os.path.abspath(args.db))
    print("    抽奖目录：%s" % app.results_dir)
    if token:
        print("    接口鉴权：已启用（Bearer / X-Guatan-Token）")
    print("    停止：Ctrl+C\n")
    try:
        if args.seed:
            seed(app)
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n收工。")
    finally:
        server.server_close()
        app.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
