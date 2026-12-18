#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""贴吧与网易云用户公开资料查询服务（零第三方依赖，Python 3.9+ 标准库）。"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from . import ProfileError

try:
    from gossip import tieba as gtieba, util
except ModuleNotFoundError:  # pragma: no cover - 支持从仓库根目录直接导入
    _gossip_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "吃瓜雷达",
    )
    if os.path.isdir(_gossip_dir) and _gossip_dir not in sys.path:
        sys.path.insert(0, _gossip_dir)
    from gossip import tieba as gtieba, util

CLIENT_SALT = gtieba.CLIENT_SALT
CLIENT_TYPE = "2"
CLIENT_VERSION = "12.50.1.1"
sign_client_params = gtieba.sign_client_params

WEB_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
CLIENT_UA = gtieba.CLIENT_UA

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_AVATAR_CACHE_BYTES = 16 * 1024 * 1024
DEFAULT_TIMEOUT = 15.0
AVATAR_TIMEOUT = 8.0
FALLBACK_REQ_TIMEOUT = 6.0
FALLBACK_BUDGET_SEC = 10.0
# 查档可能依次请求面板、头像标识资料和 UID 补全。跟随者超时后仅退出等待。
SHARED_REQUEST_TIMEOUT = DEFAULT_TIMEOUT * 3 + FALLBACK_BUDGET_SEC

TIEBA_PANEL_HOSTS = ("tieba.baidu.com", "baidu.com")
TIEBA_CLIENT_HOSTS = ("tiebac.baidu.com", "c.tieba.baidu.com", "tieba.baidu.com", "baidu.com")
TIEBA_AVATAR_HOSTS = ("bdstatic.com", "bdimg.com", "baidu.com")
NETEASE_API_HOSTS = ("music.163.com",)
NETEASE_AVATAR_HOSTS = ("126.net", "163.com")

BLOCK_MARKERS = ("百度安全验证", "wappass.baidu.com", "请开启JavaScript并刷新此页面")
VALID_ID_TYPES = frozenset({"auto", "username", "uid", "tieba_uid", "netease_id"})

_DIGITS_RE = re.compile(r"^[0-9]{1,16}$")
_PORTRAIT_RE = re.compile(r"^[A-Za-z0-9._-]{4,128}$")
_PORTRAIT_TS_RE = re.compile(r"[?&]t=([0-9]{6,16})(?=[&#]|$)")
_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_FOLD_RE = re.compile(r"[\r\n\t]+")
_REPLY_PREFIX_RE = re.compile(
    r"^回复(?:\s+@?|@)\s*([^:：\r\n]{1,40}?)\s*[:：]\s*(.*)$",
    re.DOTALL,
)
_SHARE_TIEBA_UID_RE = re.compile(
    r"(?:贴吧号|tieba_uid|(?<![A-Za-z0-9_])UID)\s*[:：=\s]\s*([0-9]{4,16})",
    re.IGNORECASE,
)
_SHARE_HOME_URL_ASCII_RE = re.compile(
    r"(?<![A-Za-z0-9._/-])(?:https?://)?tieba\.baidu\.com/home/main\?[A-Za-z0-9._~:/?#\[\]@!$&()*+,;=%-]+",
    re.IGNORECASE,
)
_SHARE_HOME_URL_RAW_RE = re.compile(
    r"(?<![A-Za-z0-9._/-])(?:https?://)?tieba\.baidu\.com/home/main\?[^\s\"'<>，。！？；：【】（）《》]+",
    re.IGNORECASE,
)

_BLOCKED_MSG = (
    "该账号可能处于封禁或隐私屏蔽状态，贴吧公开接口返回：被屏蔽"
    "（可尝试改用数字 ID / 用户 UID 查询，或在设置中配置贴吧 Cookie）"
)


def _extract_home_url_params(text: str) -> Tuple[str, str]:
    """从分享文案或主页链接中用 urlsplit + parse_qs 提取精确的 id / un 参数。"""
    for pat in (_SHARE_HOME_URL_ASCII_RE, _SHARE_HOME_URL_RAW_RE):
        m = pat.search(text)
        if not m:
            continue
        candidate = m.group(0)
        if not candidate.lower().startswith(("http://", "https://")):
            candidate = "https://" + candidate
        try:
            parts = urllib.parse.urlsplit(candidate)
        except ValueError:
            continue
        if (parts.hostname or "").lower() != "tieba.baidu.com":
            continue
        qs = urllib.parse.parse_qs(parts.query, keep_blank_values=False)
        raw_id = (qs.get("id") or [""])[0]
        raw_un = (qs.get("un") or [""])[0]
        if raw_id or raw_un:
            return raw_id, raw_un
    return "", ""


def _is_empty_or_zero(val: Any) -> bool:
    if val is None or val == "" or val == {} or val == []:
        return True
    if isinstance(val, bool):
        return False
    if isinstance(val, (int, float)):
        return val == 0
    if isinstance(val, str):
        return val.strip() in ("", "0", "0.0")
    return False


def _merge_subdict_nonzero(base: Any, incoming: Any) -> dict:
    out: Dict[str, Any] = dict(base) if isinstance(base, dict) else {}
    if isinstance(incoming, dict):
        for k, v in incoming.items():
            if not _is_empty_or_zero(v) or k not in out:
                out[k] = v
    return out


def _merge_tieba_user_dicts(base: dict, extra_user: dict) -> dict:
    """合并两份贴吧 user 资料字典：对 vipInfo / user_growth 等嵌套字典做子键合并并保留非零值。"""
    merged = dict(base)
    for k, v in extra_user.items():
        if k in ("vipInfo", "vip_info", "user_growth") and isinstance(v, dict):
            merged[k] = _merge_subdict_nonzero(merged.get(k), v)
        elif isinstance(v, dict):
            if v:
                if isinstance(merged.get(k), dict):
                    merged[k] = _merge_subdict_nonzero(merged.get(k), v)
                else:
                    merged[k] = dict(v)
        elif not _is_empty_or_zero(v) or k not in merged:
            merged[k] = v
    return merged


def _parse_count(value: Any, default: int = 0) -> int:
    """解析贴吧/网易云计数字段（兼容整型、带逗号字符串及 '1.2万' 等缩写）。"""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value)) if math.isfinite(value) else default
    s = str(value).strip().replace(",", "").replace(" ", "")
    if not s:
        return default
    mult = 1.0
    if s.endswith(("万", "w", "W")):
        mult = 10000.0
        s = s[:-1]
    elif s.endswith("亿"):
        mult = 100000000.0
        s = s[:-1]
    if mult != 1.0:
        try:
            num = float(s)
            if math.isfinite(num):
                return max(0, int(round(num * mult)))
        except ValueError:
            return default
        return default
    return max(0, util.safe_int(s, default))


def _clean_uid(value: Any) -> str:
    s = str(value or "").strip()
    if _DIGITS_RE.fullmatch(s) and int(s) > 0:
        return s
    return ""


def _consistent_id(label: str, *values: Any) -> str:
    """校验同一类数字标识，兼容旧接口用零表示缺失的字段。"""
    found = ""
    for value in values:
        if value is None or str(value).strip() in ("", "0"):
            continue
        current = _clean_uid(value)
        if not current:
            raise ProfileError("上游返回的%s格式异常" % label, status_code=502, code="invalid_response")
        if found and int(current) != int(found):
            raise ProfileError("查档返回的%s与查询或已有资料不一致" % label,
                               status_code=502, code="identity_mismatch")
        found = found or current
    return found


def _lookup_user_data(payload: dict, *, panel: bool = False) -> dict:
    """解析用户接口的业务结果。空结构、非数字错误码及未知失败均不能证明用户不存在。"""
    if not isinstance(payload, dict):
        raise ProfileError("上游用户资料结构异常", status_code=502, code="invalid_response")
    raw_code = payload.get("error_code", 0)
    if panel:
        raw_code = payload.get("no", raw_code)
    if not re.fullmatch(r"-?[0-9]{1,16}", str(raw_code).strip()):
        raise ProfileError("上游用户资料状态码异常", status_code=502, code="invalid_response")
    code = int(raw_code)
    message = str(payload.get("error_msg") or payload.get("error") or payload.get("errmsg")
                  or payload.get("msg") or "").strip()
    if code == 1130032 or "屏蔽" in message or "封禁" in message:
        raise ProfileError(_BLOCKED_MSG, status_code=404, code="blocked")
    if code:
        missing = re.fullmatch(
            r"(?:(?:该|此)?(?:贴吧用户|用户|账号|帐号|贴吧号|UID)不存在|"
            r"(?:未找到|找不到|没有)(?:该|此)?(?:贴吧用户|用户|账号|帐号|贴吧号)|"
            r"查无此人|(?:user )?not found|no (?:such )?user)[。.!！]?",
            message, re.I,
        )
        if missing or (not message and code in (220001, 220002)):
            raise ProfileError("未找到对应的贴吧用户", status_code=404, code="not_found")
        detail = util.clip(util.scrub_secrets(message), 120) or "未知错误"
        raise ProfileError("上游用户资料接口返回异常（error_code=%d）：%s" % (code, detail),
                           status_code=502, code="upstream_error")
    user = payload.get("data" if panel else "user")
    if not isinstance(user, dict) or not user:
        raise ProfileError("上游未返回有效用户资料", status_code=502, code="invalid_response")
    return user


def _matches_post_kind(entry: dict, is_thread: bool) -> bool:
    """沿用监控侧的 is_thread 判定，兼容缺少类型标记的旧响应。"""
    flag = entry.get("is_thread")
    if flag is None or not str(flag).strip():
        return True
    return (str(flag).strip().lower() in ("1", "true")) == is_thread


def _post_id(value: Any) -> str:
    raw = str(value or "").strip()
    return raw if re.fullmatch(r"[0-9]+", raw) and raw.strip("0") else ""


def _clean_portrait(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    s = s.split("?", 1)[0].split("#", 1)[0].strip()
    if not s or ".." in s or not _PORTRAIT_RE.fullmatch(s):
        return ""
    return s


def _parse_sex(raw: Any) -> Tuple[int, str]:
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("1", "male", "m", "男"):
            return 1, "♂"
        if low in ("2", "female", "f", "女"):
            return 2, "♀"
        return 0, ""
    val = util.safe_int(raw, 0)
    if val == 1:
        return 1, "♂"
    if val == 2:
        return 2, "♀"
    return 0, ""


def _extract_portrait_ts(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    m = _PORTRAIT_TS_RE.search(s)
    return m.group(1) if m else ""


def _tieba_avatar_url(portrait: str, raw_portrait: Any = "", version: str = "") -> str:
    token = _clean_portrait(portrait)
    if not token:
        return ""
    ver_arg = str(version or "").strip()
    if ver_arg and not _DIGITS_RE.fullmatch(ver_arg):
        ver_arg = ""
    versions = (_extract_portrait_ts(raw_portrait), _extract_portrait_ts(portrait), ver_arg)
    ver = max(versions, key=lambda item: int(item or 0)) or "2"
    return "/api/profile/avatar?portrait=%s&v=%s" % (urllib.parse.quote(token, safe="._-"), ver)


def _netease_avatar_proxy_url(uid: str) -> str:
    uid_s = str(uid or "").strip()
    if not _DIGITS_RE.fullmatch(uid_s):
        return ""
    return "/api/profile/netease-avatar?uid=" + uid_s


def _split_reply_prefix(text: str) -> Tuple[str, str]:
    """拆分贴吧楼中楼「回复 某人 :正文」或「回复@某人:正文」前缀为 (reply_to, body)。"""
    raw = str(text or "").strip()
    if not raw:
        return "", ""
    m = _REPLY_PREFIX_RE.match(raw)
    if not m:
        return "", raw
    target = m.group(1).strip()
    if not target:
        return "", raw
    body = m.group(2).strip()
    return target, body


def _merge_vip(panel_vip: Any, profile_vip: Any) -> dict:
    merged: Dict[str, Any] = {}
    if isinstance(panel_vip, dict):
        merged.update(panel_vip)
    if isinstance(profile_vip, dict):
        for k, v in profile_vip.items():
            if not _is_empty_or_zero(v) or k not in merged:
                merged[k] = v

    level = util.safe_int(merged.get("v_level"), 0)
    status = util.safe_int(merged.get("v_status"), 0)
    e_ts = util.safe_int(merged.get("e_time"), 0)
    ext_score = _parse_count(merged.get("ext_score"), 0)
    expires_at = util.fmt_date(e_ts) if e_ts > 0 else ""
    expires_at_full = util.fmt_ts(e_ts, "%Y.%m.%d %H:%M") if e_ts > 0 else ""
    now_ts = time.time()
    days_left = (
        0
        if status == 2
        else (max(0, int(math.ceil((e_ts - now_ts) / 86400.0))) if e_ts > now_ts else 0)
    )
    is_year = bool(
        status == 3
        or str(merged.get("is_year") or "").strip().lower() in ("1", "true", "yes")
    )

    if status == 3:
        label = ("年费会员 Lv.%d" % level) if level > 0 else "年费会员"
        short_label = ("VIP%d" % level) if level > 0 else "VIP"
    elif status == 1:
        label = ("贴吧会员 Lv.%d" % level) if level > 0 else "贴吧会员"
        short_label = ("VIP%d" % level) if level > 0 else "VIP"
    elif status == 2:
        label = ("历史会员 Lv.%d（已过期）" % level) if level > 0 else "会员已过期"
        short_label = "已过期"
    elif status > 3:
        label = ("超级会员 Lv.%d" % level) if level > 0 else "超级会员"
        short_label = ("SVIP%d" % level) if level > 0 else "SVIP"
    elif level > 0 and e_ts > 0:
        label = "历史会员 Lv.%d" % level
        short_label = "历史 VIP%d" % level
    else:
        label = "非会员"
        short_label = ""

    return {
        "level": max(0, level),
        "status": max(0, status),
        "label": label,
        "short_label": short_label,
        "ext_score": ext_score,
        "expires_at": expires_at,
        "expires_at_full": expires_at_full,
        "days_left": days_left,
        "is_year": is_year,
    }


def _parse_privacy(priv_sets: Any) -> dict:
    if not isinstance(priv_sets, dict):
        return {
            "posts_hidden": False,
            "forums_hidden": False,
            "follows_hidden": False,
        }
    post_val = util.safe_int(priv_sets.get("post"), 0)
    like_val = util.safe_int(priv_sets.get("like"), 0)
    friend_raw = priv_sets.get("friend")
    if friend_raw is None:
        friend_raw = priv_sets.get("follow")
    friend_val = util.safe_int(friend_raw, 0)
    return {
        "posts_hidden": post_val in (2, 3),
        "forums_hidden": like_val in (2, 3),
        "follows_hidden": friend_val in (2, 3),
    }


class _TTLCache:
    """线程安全有界 LRU + TTL 缓存（可选总字节上限）。"""

    def __init__(
        self,
        max_size: int = 256,
        ttl: float = 120.0,
        *,
        max_bytes: Optional[int] = None,
        size_fn: Optional[Callable[[Any], int]] = None,
    ) -> None:
        self.max_size = max(1, int(max_size))
        self.ttl = max(0.0, float(ttl))
        self.max_bytes = max(1, int(max_bytes)) if max_bytes is not None else None
        self._size_fn = size_fn
        self._lock = threading.Lock()
        self._data: OrderedDict[Any, Tuple[float, Any, int]] = OrderedDict()
        self._total_bytes = 0

    def _entry_size(self, value: Any) -> int:
        if self._size_fn is None:
            return 0
        try:
            return max(0, int(self._size_fn(value)))
        except Exception:
            return 0

    def get(self, key: Any) -> Tuple[bool, Any]:
        if self.ttl <= 0:
            return False, None
        now = time.monotonic()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return False, None
            expires_at, value, sz = entry
            if now >= expires_at:
                self._data.pop(key, None)
                self._total_bytes = max(0, self._total_bytes - sz)
                return False, None
            self._data.move_to_end(key)
            return True, value

    def set(self, key: Any, value: Any, ttl: Optional[float] = None) -> None:
        eff_ttl = self.ttl if ttl is None else max(0.0, float(ttl))
        if eff_ttl <= 0:
            return
        sz = self._entry_size(value)
        if self.max_bytes is not None and sz > self.max_bytes:
            return
        now = time.monotonic()
        expires_at = now + eff_ttl
        with self._lock:
            old = self._data.pop(key, None)
            if old is not None:
                self._total_bytes = max(0, self._total_bytes - old[2])
            self._data[key] = (expires_at, value, sz)
            self._total_bytes += sz
            self._data.move_to_end(key)
            expired = [k for k, (exp, _, _) in self._data.items() if now >= exp]
            for k in expired:
                rem = self._data.pop(k, None)
                if rem is not None:
                    self._total_bytes = max(0, self._total_bytes - rem[2])
            while len(self._data) > self.max_size or (
                self.max_bytes is not None and self._total_bytes > self.max_bytes and len(self._data) > 0
            ):
                _, (_, _, evicted_sz) = self._data.popitem(last=False)
                self._total_bytes = max(0, self._total_bytes - evicted_sz)

    def delete(self, key: Any) -> bool:
        with self._lock:
            rem = self._data.pop(key, None)
            if rem is None:
                return False
            self._total_bytes = max(0, self._total_bytes - rem[2])
            return True

    def get_first_matching(self, predicate: Callable[[Any], bool]) -> Tuple[bool, Any]:
        if self.ttl <= 0:
            return False, None
        now = time.monotonic()
        with self._lock:
            for key, entry in reversed(list(self._data.items())):
                if not predicate(key):
                    continue
                expires_at, value, sz = entry
                if now >= expires_at:
                    self._data.pop(key, None)
                    self._total_bytes = max(0, self._total_bytes - sz)
                    continue
                self._data.move_to_end(key)
                return True, value
        return False, None

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._total_bytes = 0


class _PendingRequest:
    def __init__(self) -> None:
        self.owner = threading.get_ident()
        self.done = threading.Event()
        self.result: Any = None
        self.error: Optional[BaseException] = None


class _SingleFlight:
    """同一服务内按请求键共享本次结果，失败或完成后立即解除登记。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: Dict[tuple, _PendingRequest] = {}
        self._waiting: Dict[int, _PendingRequest] = {}

    def run(self, key: tuple, load: Callable[[], Any], *,
            cache: Optional[_TTLCache] = None, timeout: Optional[float] = None) -> Any:
        caller = threading.get_ident()
        with self._lock:
            if cache is not None:
                hit, value = cache.get(key)
                if hit:
                    return value
            request = self._pending.get(key)
            leader = request is None
            if leader:
                request = _PendingRequest()
                self._pending[key] = request
            else:
                # 允许嵌套请求，沿等待关系检查同线程重入和跨线程互等。
                dependency = request
                while dependency is not None and not dependency.done.is_set():
                    if dependency.owner == caller:
                        raise ProfileError("查档请求出现循环等待", status_code=503, code="request_cycle")
                    dependency = self._waiting.get(dependency.owner)
                self._waiting[caller] = request

        if not leader:
            try:
                wait = SHARED_REQUEST_TIMEOUT if timeout is None else min(timeout, SHARED_REQUEST_TIMEOUT)
                if not request.done.wait(wait):
                    raise ProfileError("等待上游请求超时，请稍后重试", status_code=504, code="timeout")
                if request.error is not None:
                    # 每个调用者独立抛错，避免并发修改同一个异常的回溯。
                    raise copy.copy(request.error)
                return request.result
            finally:
                with self._lock:
                    self._waiting.pop(caller, None)

        try:
            request.result = load()
            if cache is not None:
                cache.set(key, request.result)
            return request.result
        except BaseException as exc:
            request.error = exc
            raise
        finally:
            with self._lock:
                self._pending.pop(key, None)
                request.done.set()


class ProfileService:
    """贴吧与网易云用户资料查询、发帖/关注吧抓取、历史快照与头像代理服务。"""

    def __init__(
        self,
        db=None,
        get_cookie: Optional[Callable[[], str]] = None,
        cache_ttl: float = 120.0,
        min_interval: float = 0.25,
    ) -> None:
        self.db = db
        self._get_cookie_fn = get_cookie
        self.cache_ttl = max(0.0, float(cache_ttl))
        self.min_interval = max(0.0, float(min_interval))

        self._requests = _SingleFlight()
        self._cache = _TTLCache(max_size=256, ttl=self.cache_ttl)
        self._avatar_cache = _TTLCache(
            max_size=64,
            ttl=600.0,
            max_bytes=MAX_AVATAR_CACHE_BYTES,
            size_fn=lambda pair: len(pair[0]),
        )

        self._avatar_lock = threading.Lock()
        self._netease_avatar_urls: OrderedDict[str, Tuple[str, int]] = OrderedDict()
        self._portrait_ts: OrderedDict[str, str] = OrderedDict()

        self._tbs_lock = threading.Lock()
        self._tbs_cache: OrderedDict[str, Tuple[str, float]] = OrderedDict()

        self._throttle_lock = threading.Lock()
        self._host_last_ts: Dict[str, float] = {}

    # ------------------------------------------------------------- 内部辅助

    def _get_cookie(self) -> str:
        if self._get_cookie_fn is None:
            return ""
        try:
            raw = self._get_cookie_fn() if callable(self._get_cookie_fn) else self._get_cookie_fn
        except Exception:
            return ""
        return util.normalize_cookie(raw)

    @staticmethod
    def _cookie_tag(cookie: str) -> str:
        if not cookie:
            return ""
        return hashlib.sha256(cookie.encode("utf-8", "replace")).hexdigest()

    def _cached_result(self, key: tuple, load: Callable[[], dict]) -> dict:
        # 发起者与等待者都只拿副本，调用方修改嵌套字段不会污染共享结果。
        return copy.deepcopy(self._requests.run(key, load, cache=self._cache))

    def _throttle(self, host: str) -> None:
        if self.min_interval <= 0:
            return
        h = str(host or "").strip().lower()
        if not h:
            return
        wait = 0.0
        with self._throttle_lock:
            now = time.monotonic()
            last = self._host_last_ts.get(h, 0.0)
            next_slot = last + self.min_interval
            if next_slot > now:
                wait = next_slot - now
                self._host_last_ts[h] = next_slot
            else:
                self._host_last_ts[h] = now
            if len(self._host_last_ts) > 64:
                oldest = min(self._host_last_ts, key=self._host_last_ts.get)
                self._host_last_ts.pop(oldest, None)
        if wait > 0:
            time.sleep(wait)

    def _remember_netease_avatar(self, uid: str, avatar_url: str,
                                 requested_at: Optional[int] = None) -> None:
        uid_s = str(uid or "").strip()
        url_s = str(avatar_url or "").strip()
        if not _DIGITS_RE.fullmatch(uid_s) or not url_s:
            return
        started = time.monotonic_ns() if requested_at is None else requested_at
        with self._avatar_lock:
            previous = self._netease_avatar_urls.get(uid_s)
            if previous and previous[1] > started:
                return
            if previous and previous[0] != url_s:
                self._avatar_cache.delete(("netease", uid_s, previous[0]))
            self._netease_avatar_urls[uid_s] = (url_s, started)
            self._netease_avatar_urls.move_to_end(uid_s)
            while len(self._netease_avatar_urls) > 512:
                self._netease_avatar_urls.popitem(last=False)

    def _get_netease_avatar_url(self, uid: str) -> str:
        with self._avatar_lock:
            entry = self._netease_avatar_urls.get(uid)
            if entry:
                self._netease_avatar_urls.move_to_end(uid)
                return entry[0]
            return ""

    def _remember_portrait_ts(self, portrait: str, raw_portrait: Any = "") -> str:
        """记录贴吧 portrait 最新时间戳版本；若检测到版本变化则淘汰旧头像缓存。"""
        token = _clean_portrait(portrait)
        if not token:
            return ""
        new_ts = _extract_portrait_ts(raw_portrait) or _extract_portrait_ts(portrait)
        with self._avatar_lock:
            old_ts = self._portrait_ts.get(token, "")
            if not new_ts or (old_ts and int(new_ts) <= int(old_ts)):
                if old_ts:
                    self._portrait_ts.move_to_end(token)
                return old_ts
            self._portrait_ts[token] = new_ts
            self._portrait_ts.move_to_end(token)
            while len(self._portrait_ts) > 512:
                self._portrait_ts.popitem(last=False)
            self._avatar_cache.delete(("tieba", token, old_ts))
            return new_ts

    def _get_portrait_ts(self, portrait: str) -> str:
        token = _clean_portrait(portrait)
        if not token:
            return ""
        with self._avatar_lock:
            ver = self._portrait_ts.get(token, "")
            if ver:
                self._portrait_ts.move_to_end(token)
            return ver

    def _invalidate_pc_tbs(self, cookie: str) -> None:
        tag = self._cookie_tag(cookie)
        with self._tbs_lock:
            self._tbs_cache.pop(tag, None)

    def _sync_pc_tbs(
        self,
        cookie: str,
        *,
        force: bool = False,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> str:
        """获取并缓存贴吧 PC 端 tbs（按 Cookie 隔离、TTL 240s），供 page_pc 签名使用。"""
        tag = self._cookie_tag(cookie)
        now = time.monotonic()
        if not force:
            with self._tbs_lock:
                entry = self._tbs_cache.get(tag)
                if entry is not None and entry[0] and (now - entry[1]) < 240.0:
                    self._tbs_cache.move_to_end(tag)
                    return entry[0]
        headers: Dict[str, str] = {
            "User-Agent": WEB_UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "x-requested-with": "XMLHttpRequest",
        }
        if cookie:
            headers["Cookie"] = cookie
        req = urllib.request.Request(gtieba.build_pc_sync_url(), headers=headers, method="GET")
        payload = self._open_json(
            req,
            allowed_hosts=TIEBA_PANEL_HOSTS,
            secrets=[cookie] if cookie else (),
            timeout=timeout,
        )
        tbs = str(((payload.get("data") or {}).get("anti") or {}).get("tbs") or "").strip()
        if not tbs:
            raise ProfileError("上游未返回有效 tbs", status_code=502, code="invalid_response")
        with self._tbs_lock:
            self._tbs_cache[tag] = (tbs, time.monotonic())
            self._tbs_cache.move_to_end(tag)
            while len(self._tbs_cache) > 16:
                self._tbs_cache.popitem(last=False)
        return tbs

    def _open_bytes(
        self,
        req: urllib.request.Request,
        *,
        allowed_hosts: Tuple[str, ...],
        secrets: Iterable[str] = (),
        timeout: float = DEFAULT_TIMEOUT,
        max_bytes: int = MAX_RESPONSE_BYTES,
    ) -> bytes:
        parsed = urllib.parse.urlsplit(req.full_url)
        self._throttle(parsed.hostname or "")
        try:
            _, _, body = util.safe_urlopen(
                req,
                timeout=timeout,
                max_bytes=max_bytes,
                allow_private=False,
                allowed_hosts=allowed_hosts,
                allow_redirects=True,
                strip_auth_on_redirect=True,
            )
            return body
        except urllib.error.HTTPError as exc:
            try:
                if exc.code == 404:
                    raise ProfileError("上游接口未找到目标资源（HTTP 404）", status_code=404, code="not_found")
                if exc.code in (403, 412):
                    raise ProfileError(
                        "上游触发安全限制（HTTP %d），请稍后重试或在设置中配置贴吧 Cookie" % exc.code,
                        status_code=503,
                        code="rate_limited",
                    )
                reason = util.scrub_secrets(str(exc.reason), secrets)
                raise ProfileError(
                    "上游接口返回 HTTP %d：%s" % (exc.code, reason),
                    status_code=502,
                    code="upstream_http_error",
                )
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
        except util.UrlSafetyError as exc:
            msg = util.scrub_secrets(str(exc), secrets)
            raise ProfileError("请求地址未通过安全校验：%s" % msg, status_code=400, code="unsafe_url")
        except (TimeoutError, socket.timeout):
            raise ProfileError("请求上游接口超时，请稍后重试", status_code=504, code="timeout")
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                raise ProfileError("请求上游接口超时，请稍后重试", status_code=504, code="timeout")
            reason = util.scrub_secrets(str(exc.reason), secrets)
            raise ProfileError("网络不可用：%s" % reason, status_code=502, code="network_error")
        except util.HTTP_EXCEPTIONS + (ValueError,) as exc:
            msg = util.scrub_secrets(str(exc), secrets)
            raise ProfileError("请求失败：%s" % msg, status_code=502, code="upstream_error")

    def _open_json(
        self,
        req: urllib.request.Request,
        *,
        allowed_hosts: Tuple[str, ...],
        secrets: Iterable[str] = (),
        timeout: float = DEFAULT_TIMEOUT,
    ) -> dict:
        raw = self._open_bytes(
            req,
            allowed_hosts=allowed_hosts,
            secrets=secrets,
            timeout=timeout,
            max_bytes=MAX_RESPONSE_BYTES,
        )
        text = raw.decode("utf-8", "replace")
        if text[:1] != "{" and any(marker in text for marker in BLOCK_MARKERS):
            raise ProfileError(
                "触发百度安全验证，请稍后重试或在设置中配置贴吧 Cookie",
                status_code=503,
                code="captcha",
            )
        try:
            data = json.loads(text)
        except ValueError:
            snippet = util.scrub_secrets(text[:120], secrets)
            raise ProfileError("上游返回非 JSON 数据：%s" % snippet, status_code=502, code="invalid_json")
        if not isinstance(data, dict):
            raise ProfileError("上游返回数据结构异常", status_code=502, code="invalid_json")
        return data

    def _tieba_panel_get(self, username: str, cookie: str) -> dict:
        url = (
            "https://tieba.baidu.com/home/get/panel?ie=utf-8&un="
            + urllib.parse.quote(username, safe="")
        )
        headers: Dict[str, str] = {
            "User-Agent": WEB_UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": "https://tieba.baidu.com/",
        }
        if cookie:
            headers["Cookie"] = cookie
        req = urllib.request.Request(url, headers=headers, method="GET")
        return self._open_json(
            req,
            allowed_hosts=TIEBA_PANEL_HOSTS,
            secrets=[cookie] if cookie else (),
        )

    def _tieba_client_post(self, endpoint: str, params: Dict[str, Any], cookie: str) -> dict:
        body_params: Dict[str, str] = {
            "_client_type": CLIENT_TYPE,
            "_client_version": CLIENT_VERSION,
        }
        for k, v in params.items():
            if v is not None:
                body_params[str(k)] = str(v)
        body_params["sign"] = sign_client_params(body_params)
        encoded = urllib.parse.urlencode(body_params).encode("utf-8")
        headers: Dict[str, str] = {
            "User-Agent": CLIENT_UA,
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        if cookie:
            headers["Cookie"] = cookie
        url = "https://c.tieba.baidu.com" + endpoint
        req = urllib.request.Request(url, data=encoded, headers=headers, method="POST")
        # 用户名补全与直接按 UID 查询可能同时请求同一份资料。
        key = ("client", endpoint, encoded, self._cookie_tag(cookie))
        return self._requests.run(
            key,
            lambda: self._open_json(req, allowed_hosts=TIEBA_CLIENT_HOSTS,
                                    secrets=[cookie] if cookie else ()),
        )

    def _tieba_pc_post(
        self,
        endpoint: str,
        params: Dict[str, Any],
        cookie: str,
        base: str = gtieba.PROTO_BASE,
        *,
        extra_headers: Optional[Dict[str, str]] = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> dict:
        """PC 签名（_client_type=20 + PC_SALT）表单 POST 请求，供 forum/like 与 page_pc 使用。"""
        body_params: Dict[str, str] = {"_client_type": "20"}
        for k, v in params.items():
            if v is not None:
                body_params[str(k)] = str(v)
        body_params["sign"] = gtieba.sign_params(body_params, gtieba.PC_SALT)
        encoded = urllib.parse.urlencode(body_params).encode("utf-8")
        headers: Dict[str, str] = {
            "User-Agent": WEB_UA,
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        if extra_headers:
            headers.update(extra_headers)
        if cookie:
            headers["Cookie"] = cookie
        url = base + endpoint
        req = urllib.request.Request(url, data=encoded, headers=headers, method="POST")
        return self._open_json(
            req,
            allowed_hosts=TIEBA_CLIENT_HOSTS,
            secrets=[cookie] if cookie else (),
            timeout=timeout,
        )

    def _post_payload(self, uid: int, is_thread: bool, pn: int, rn: int, cookie: str,
                      *, timeout: Optional[float] = None) -> dict:
        """同参数的主题页和隐藏回复补查共享原始响应，补查仍受剩余时间限制。"""
        key = ("userpost", uid, is_thread, pn, rn, self._cookie_tag(cookie))
        options = {} if timeout is None else {"timeout": timeout}
        return self._requests.run(
            key, lambda: self._tieba_userpost_proto(
                uid, is_thread=is_thread, pn=pn, rn=rn, cookie=cookie, **options,
            ),
            timeout=timeout,
        )

    def _tieba_userpost_proto(
        self,
        uid: int,
        is_thread: bool,
        pn: int,
        rn: int,
        cookie: str,
        *,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> dict:
        """通过贴吧客户端 Protobuf 协议（cmd=303002）拉取用户发帖/回复，兼容 JSON 响应。"""
        bduss = gtieba.extract_bduss(cookie)
        url, body, headers = gtieba.build_userpost_proto_request(
            uid, is_thread=is_thread, pn=pn, rn=rn, bduss=bduss,
        )
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        secrets = [s for s in (cookie, bduss) if s]
        raw = self._open_bytes(
            req,
            allowed_hosts=TIEBA_CLIENT_HOSTS,
            secrets=secrets,
            timeout=timeout,
            max_bytes=MAX_RESPONSE_BYTES,
        )
        try:
            return gtieba.parse_userpost_proto_response(
                raw, is_thread=is_thread, max_bytes=MAX_RESPONSE_BYTES,
            )
        except gtieba.TiebaError as exc:
            raise ProfileError(str(exc), status_code=503, code="captcha")
        except ValueError as exc:
            msg = util.scrub_secrets(str(exc), secrets)
            raise ProfileError("上游发帖数据解析失败：%s" % msg, status_code=502, code="invalid_response")

    def _fetch_tieba_profile_by_portrait(self, portrait: str, cookie: str) -> dict:
        return self._tieba_client_post(
            "/c/u/user/profile",
            {
                "need_post_count": "1",
                "has_plist": "1",
                "friend_uid_portrait": portrait,
            },
            cookie,
        )

    def _fetch_tieba_profile_by_uid(self, uid: str, cookie: str) -> dict:
        return self._tieba_client_post(
            "/c/u/user/profile",
            {
                "need_post_count": "1",
                "has_plist": "1",
                "uid": uid,
            },
            cookie,
        )

    def _normalize_tieba_profile(
        self,
        *,
        query: str,
        id_type: str,
        panel_data: Optional[dict] = None,
        profile_user: Optional[dict] = None,
        stub_user: Optional[dict] = None,
        extra: Optional[dict] = None,
    ) -> dict:
        panel = panel_data if isinstance(panel_data, dict) else {}
        prof = profile_user if isinstance(profile_user, dict) else {}
        stub = stub_user if isinstance(stub_user, dict) else {}

        uid = _consistent_id("内部 UID", stub.get("id"), panel.get("id"), prof.get("id"))
        if id_type in ("uid", "tieba_uid") and not uid:
            raise ProfileError("上游未确认内部 UID", status_code=502, code="invalid_response")
        if id_type == "uid":
            _consistent_id("内部 UID", query, uid)
        tieba_uid = _consistent_id(
            "贴吧号", query if id_type == "tieba_uid" else "",
            stub.get("tieba_uid"), panel.get("tieba_uid"), prof.get("tieba_uid"),
        )
        username = str(
            prof.get("name") or stub.get("name") or panel.get("name") or ""
        ).strip()
        nickname = str(
            prof.get("name_show")
            or prof.get("show_nickname")
            or stub.get("name_show")
            or stub.get("show_nickname")
            or panel.get("show_nickname")
            or panel.get("name_show")
            or username
        ).strip()
        portrait = (
            _clean_portrait(prof.get("portrait"))
            or _clean_portrait(stub.get("portrait"))
            or _clean_portrait(panel.get("portrait"))
        )
        candidates = (prof.get("portrait"), panel.get("portrait"), stub.get("portrait"))
        raw_portrait_with_ts = max(
            (raw for raw in candidates if _clean_portrait(raw) == portrait),
            key=lambda raw: int(_extract_portrait_ts(raw) or 0),
            default="",
        )

        sex, sex_label = _parse_sex(prof.get("sex"))
        if sex == 0:
            sex, sex_label = _parse_sex(panel.get("sex"))
        if sex == 0:
            sex, sex_label = _parse_sex(stub.get("sex"))

        tb_age = str(
            prof.get("tb_age") or panel.get("tb_age") or stub.get("tb_age") or ""
        ).strip()
        ip_address = str(prof.get("ip_address") or stub.get("ip_address") or "").strip()
        intro = str(prof.get("intro") or stub.get("intro") or "").strip()

        posts = _parse_count(prof.get("post_num"), 0) or _parse_count(panel.get("post_num"), 0)
        threads = _parse_count(prof.get("thread_num"), 0)
        likes = _parse_count(prof.get("total_agree_num"), 0)
        follows = _parse_count(prof.get("concern_num"), 0)
        fans = _parse_count(prof.get("fans_num"), 0)
        forums = _parse_count(prof.get("my_like_num"), 0) or _parse_count(
            prof.get("like_forum_num"), 0
        )

        ug = prof.get("user_growth") if isinstance(prof.get("user_growth"), dict) else {}
        growth = {
            "level": _parse_count(
                ug.get("level_id") if ug.get("level_id") is not None else ug.get("level"), 0
            ),
            "score": _parse_count(ug.get("score"), 0),
            "target": _parse_count(
                ug.get("target_score") if ug.get("target_score") is not None else ug.get("target"),
                0,
            ),
        }

        vip = _merge_vip(
            panel.get("vipInfo") or panel.get("vip_info"),
            prof.get("vipInfo") or prof.get("vip_info"),
        )
        privacy = _parse_privacy(prof.get("priv_sets"))

        is_blocked = bool(
            util.safe_int(prof.get("is_blocked"), 0)
            or util.safe_int(prof.get("is_mask"), 0)
            or util.safe_int(panel.get("is_black"), 0) == 2
        )
        if is_blocked:
            status = "blocked"
            status_label = "账号受限/屏蔽"
        elif privacy["posts_hidden"] and privacy["forums_hidden"]:
            status = "private"
            status_label = "已开启隐私隐藏"
        elif privacy["posts_hidden"] or privacy["forums_hidden"] or privacy["follows_hidden"]:
            status = "private"
            status_label = "部分资料隐藏"
        else:
            status = "normal"
            status_label = "正常"

        extra_out: Dict[str, Any] = dict(extra or {})
        if prof.get("is_guanfang"):
            extra_out["is_official"] = True

        portrait_ver = self._remember_portrait_ts(portrait, raw_portrait_with_ts)

        return {
            "platform": "tieba",
            "query": query,
            "id_type": id_type,
            "uid": uid,
            "tieba_uid": tieba_uid,
            "username": username,
            "nickname": nickname,
            "portrait": portrait,
            "avatar_url": _tieba_avatar_url(portrait, version=portrait_ver),
            "sex": sex,
            "sex_label": sex_label,
            "tb_age": tb_age,
            "ip_address": ip_address,
            "intro": intro,
            "status": status,
            "status_label": status_label,
            "stats": {
                "posts": posts,
                "threads": threads,
                "likes": likes,
                "follows": follows,
                "fans": fans,
                "forums": forums,
            },
            "growth": growth,
            "vip": vip,
            "privacy": privacy,
            "history_count": 0,
            "extra": extra_out,
        }

    def _enrich_profile_growth_by_uid(self, profile_user: dict, cookie: str) -> dict:
        """通过 portrait 拉取的资料缺失有效成长值进度时，用 uid 二次补查并做非零合并。"""
        resolved_uid = _clean_uid(profile_user.get("id"))
        ug_raw = profile_user.get("user_growth") if isinstance(profile_user.get("user_growth"), dict) else {}
        if (
            not resolved_uid
            or _parse_count(ug_raw.get("target_score"), 0) > 0
            or _parse_count(ug_raw.get("score"), 0) > 0
        ):
            return profile_user
        try:
            uid_payload = self._fetch_tieba_profile_by_uid(resolved_uid, cookie)
            extra = _lookup_user_data(uid_payload)
        except ProfileError as exc:
            if exc.code == "identity_mismatch":
                raise
            return profile_user
        # 合并前核对，防止补全接口覆写已有的身份字段。
        _consistent_id("内部 UID", resolved_uid, extra.get("id"))
        _consistent_id("贴吧号", profile_user.get("tieba_uid"), extra.get("tieba_uid"))
        return _merge_tieba_user_dicts(profile_user, extra)

    def _lookup_portrait(
        self,
        portrait: str,
        cookie: str,
        *,
        query: str,
        id_type: str = "auto",
    ) -> dict:
        """按 portrait 查档：保留 blocked/5xx 真实错误码，并走统一的 uid 成长值二次补全。"""
        prof_payload = self._fetch_tieba_profile_by_portrait(portrait, cookie)
        user_obj = _lookup_user_data(prof_payload)
        self._check_portrait(portrait, user_obj)
        user_obj = self._enrich_profile_growth_by_uid(user_obj, cookie)
        return self._normalize_tieba_profile(query=query, id_type=id_type, profile_user=user_obj)

    @staticmethod
    def _check_portrait(expected: str, user: dict) -> None:
        """仅按头像标识查档时核对归属，忽略头像 URL 的版本参数。"""
        if user.get("portrait") and _clean_portrait(user["portrait"]) != expected:
            raise ProfileError("查档返回的头像标识与查询不一致", status_code=502, code="identity_mismatch")

    def _supplement_user(self, primary: dict, cookie: str, extra: dict, *,
                         require_uid: bool = False) -> Optional[dict]:
        """补全基础资料。已确认的 UID 可独立使用，身份冲突必须在合并前报告。"""
        uid = _consistent_id("内部 UID", primary.get("id"))
        portrait = _clean_portrait(primary.get("portrait"))
        if not uid and not portrait:
            return None
        try:
            if uid:
                payload = self._fetch_tieba_profile_by_uid(uid, cookie)
            else:
                payload = self._fetch_tieba_profile_by_portrait(portrait, cookie)
            user = _lookup_user_data(payload)
        except ProfileError as exc:
            if exc.code == "identity_mismatch" or (require_uid and not uid):
                raise
            extra["enrichment_notice"] = exc.message
            return None
        if not uid:
            self._check_portrait(portrait, user)
            _consistent_id("贴吧号", primary.get("tieba_uid"), user.get("tieba_uid"))
        return user

    def _lookup_username(self, query: str, cookie: str) -> dict:
        panel_data = _lookup_user_data(self._tieba_panel_get(query, cookie), panel=True)
        username = str(panel_data.get("name") or "").strip()
        if username and username.casefold() != query.casefold():
            raise ProfileError("查档返回的用户名与查询不一致", status_code=502, code="identity_mismatch")
        extra: Dict[str, Any] = {}
        profile_user = self._supplement_user(panel_data, cookie, extra)
        if profile_user and not _clean_uid(panel_data.get("id")):
            profile_user = self._enrich_profile_growth_by_uid(profile_user, cookie)
        return self._normalize_tieba_profile(
            query=query,
            id_type="username",
            panel_data=panel_data,
            profile_user=profile_user,
            extra=extra,
        )

    def _lookup_tieba_uid(self, query: str, cookie: str, *, auto: bool = False) -> dict:
        if not _DIGITS_RE.fullmatch(query):
            raise ProfileError("用户 UID 必须是 1~16 位纯数字", status_code=400, code="invalid_query")
        if int(query) <= 0:
            raise ProfileError("未找到该用户 UID 对应的贴吧用户", status_code=404, code="not_found")
        stub_payload = self._tieba_client_post(
            "/c/u/user/getUserByTiebaUid",
            {"tieba_uid": query},
            cookie,
        )
        # 只接受映射接口的业务级「用户不存在」。HTTP 404 和后续补全失败均不能改查同值 UID。
        try:
            stub_user = _lookup_user_data(stub_payload)
        except ProfileError as exc:
            if auto and exc.code == "not_found":
                return self._lookup_uid(query, cookie)
            raise

        _consistent_id("贴吧号", query, stub_user.get("tieba_uid"))
        extra: Dict[str, Any] = {}
        profile_user = self._supplement_user(stub_user, cookie, extra, require_uid=True)
        return self._normalize_tieba_profile(
            query=query,
            id_type="tieba_uid",
            profile_user=profile_user,
            stub_user=stub_user,
            extra=extra,
        )

    def _lookup_digits_auto(self, digits: str, cookie: str) -> dict:
        return self._lookup_tieba_uid(digits, cookie, auto=True)

    def _lookup_uid(self, query: str, cookie: str) -> dict:
        if not _DIGITS_RE.fullmatch(query):
            raise ProfileError("数字 ID 必须是 1~16 位纯数字", status_code=400, code="invalid_query")
        if int(query) <= 0:
            raise ProfileError("未找到该数字 ID 对应的贴吧用户", status_code=404, code="not_found")

        user = _lookup_user_data(self._fetch_tieba_profile_by_uid(query, cookie))
        return self._normalize_tieba_profile(
            query=query,
            id_type="uid",
            profile_user=user,
        )

    def _netease_detail(self, query: str, *, avatar_only: bool = False) -> dict:
        """查档和头像共用一次资料请求，历史记录仅由主动查档写入。"""
        key = ("netease-detail", query)

        def load():
            # 头像下载比资料请求结束得晚，期间到达的查档可复用刚取得的资料。
            hit, detail = self._cache.get(key)
            if hit and self._get_netease_avatar_url(query):
                return detail
            detail = self._lookup_netease(query)
            if avatar_only and detail.get("avatar_url"):
                self._cache.set(key, detail)
            return detail

        return self._requests.run(key, load)

    def _lookup_netease(self, query: str) -> dict:
        if not _DIGITS_RE.fullmatch(query):
            raise ProfileError("网易云 ID 必须是 1~16 位纯数字", status_code=400, code="invalid_query")
        if int(query) <= 0:
            raise ProfileError("未找到该网易云音乐用户", status_code=404, code="not_found")

        url = "https://music.163.com/api/v1/user/detail/%s" % query
        headers = {
            "User-Agent": WEB_UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": "https://music.163.com/",
        }
        req = urllib.request.Request(url, headers=headers, method="GET")
        requested_at = time.monotonic_ns()
        payload = self._open_json(req, allowed_hosts=NETEASE_API_HOSTS)

        code = util.safe_int(payload.get("code"), 0)
        profile = payload.get("profile")
        if code == 404 or not isinstance(profile, dict) or not profile:
            raise ProfileError("未找到该网易云音乐用户", status_code=404, code="not_found")
        if code not in (0, 200):
            msg = str(payload.get("message") or payload.get("msg") or "").strip()
            suffix = ("：%s" % msg) if msg else ""
            raise ProfileError(
                "网易云接口返回异常（code=%d）%s" % (code, suffix),
                status_code=502,
                code="upstream_error",
            )

        uid_str = _clean_uid(profile.get("userId")) or query
        nickname = str(profile.get("nickname") or "").strip()
        signature = str(profile.get("signature") or "").strip()
        avatar_raw = str(profile.get("avatarUrl") or "").strip()
        if avatar_raw:
            self._remember_netease_avatar(uid_str, avatar_raw, requested_at)
            if uid_str != query:
                self._remember_netease_avatar(query, avatar_raw, requested_at)

        sex, sex_label = _parse_sex(profile.get("gender"))
        follows = _parse_count(profile.get("follows"), 0)
        fans = _parse_count(profile.get("followeds"), 0)
        playlist_count = _parse_count(profile.get("playlistCount"), 0)
        vip_type = _parse_count(profile.get("vipType"), 0)
        level = _parse_count(payload.get("level"), 0)
        listen_songs = _parse_count(payload.get("listenSongs"), 0)
        create_days = _parse_count(payload.get("createDays"), 0)
        event_count = _parse_count(profile.get("eventCount"), 0)
        be_subscribed = _parse_count(profile.get("playlistBeSubscribedCount"), 0)

        if vip_type == 11:
            vip_label = "黑胶 VIP"
            vip_short_label = "黑胶 VIP"
        elif vip_type > 0:
            vip_label = "VIP (%d)" % vip_type
            vip_short_label = "VIP"
        else:
            vip_label = "普通用户"
            vip_short_label = ""

        tb_age = ("%d 天" % create_days) if create_days > 0 else ""

        return {
            "platform": "netease",
            "query": query,
            "id_type": "netease_id",
            "uid": uid_str,
            "tieba_uid": "",
            "username": "",
            "nickname": nickname,
            "portrait": "",
            "avatar_url": _netease_avatar_proxy_url(uid_str) if avatar_raw else "",
            "sex": sex,
            "sex_label": sex_label,
            "tb_age": tb_age,
            "ip_address": "",
            "intro": signature,
            "status": "normal",
            "status_label": "正常",
            "stats": {
                "posts": listen_songs,
                "threads": event_count,
                "likes": be_subscribed,
                "follows": follows,
                "fans": fans,
                "forums": playlist_count,
            },
            "growth": {
                "level": level,
                "score": listen_songs,
                "target": 0,
            },
            "vip": {
                "level": 1 if vip_type > 0 else 0,
                "status": vip_type,
                "label": vip_label,
                "short_label": vip_short_label,
                "ext_score": 0,
                "expires_at": "",
                "expires_at_full": "",
                "days_left": 0,
                "is_year": False,
            },
            "privacy": {
                "posts_hidden": False,
                "forums_hidden": False,
                "follows_hidden": False,
            },
            "history_count": 0,
            "extra": {
                "level": level,
                "listen_songs": listen_songs,
                "create_days": create_days,
                "playlist_count": playlist_count,
                "vip_type": vip_type,
            },
        }

    def _record_and_attach_history(self, result: dict) -> None:
        if self.db is None or not result.get("uid"):
            return
        try:
            self.db.record_profile_snapshot(result)
            result["history_count"] = util.safe_int(
                self.db.count_profile_snapshots(result["platform"], result["uid"]),
                0,
            )
        except Exception:
            result["history_count"] = 0

    # ------------------------------------------------------------- 公开接口

    def lookup(self, query: str, id_type: str = "auto") -> dict:
        """查询贴吧（username / uid / tieba_uid / auto）或网易云（netease_id）用户资料。"""
        return self._lookup(query, id_type, cookie=None)

    def bind_username_lookup(self) -> Callable[[str], dict]:
        """拼图在调用线程读取一次 Cookie，使整个批次使用相同的身份。"""
        cookie = self._get_cookie()
        return lambda name: self._lookup(name, "username", cookie)

    def _lookup(self, query: str, id_type: str, cookie: Optional[str]) -> dict:
        norm_type = str(id_type or "auto").strip().lower()
        if norm_type not in VALID_ID_TYPES:
            raise ProfileError(
                "不支持的查询类型：%s（支持 auto / username / uid / tieba_uid / netease_id）" % id_type,
                status_code=400,
                code="invalid_id_type",
            )

        raw_q = "" if query is None else str(query)
        if "\x00" in raw_q:
            raise ProfileError("查询内容包含非法控制字符", status_code=400, code="invalid_query")
        if norm_type == "auto":
            cleaned = _WHITESPACE_FOLD_RE.sub(" ", raw_q).strip()
            max_raw_len = 512
        else:
            cleaned = raw_q.strip()
            max_raw_len = 120
        if not cleaned:
            raise ProfileError("查询内容不能为空", status_code=400, code="invalid_query")
        if len(cleaned) > max_raw_len:
            raise ProfileError(
                "查询内容过长（最多 %d 个字符）" % max_raw_len,
                status_code=400,
                code="invalid_query",
            )
        if _CTRL_CHAR_RE.search(cleaned):
            raise ProfileError("查询内容包含非法控制字符", status_code=400, code="invalid_query")

        target, value = self._lookup_target(cleaned, norm_type)
        if cookie is None:
            cookie = "" if target == "netease_id" else self._get_cookie()
        key = ("lookup", target, value, self._cookie_tag(cookie))

        def load():
            if target == "netease_id":
                result = dict(self._netease_detail(value))
                self._cache.delete(("netease-detail", value))
            elif target == "username":
                result = self._lookup_username(value, cookie)
            elif target == "tieba_uid":
                result = self._lookup_tieba_uid(value, cookie)
            elif target == "uid":
                result = self._lookup_uid(value, cookie)
            elif target == "portrait":
                result = self._lookup_portrait(value, cookie, query=cleaned)
            else:
                result = self._lookup_digits_auto(value, cookie)
            self._record_and_attach_history(result)
            return result

        result = self._cached_result(key, load)
        if target == "portrait":
            # 同一头像标识可出现在不同分享文案中，仍向调用方返回其原查询。
            result["query"] = cleaned
        portrait = result.get("portrait")
        if portrait:
            version = self._get_portrait_ts(portrait)
            if version:
                result["avatar_url"] = _tieba_avatar_url(portrait, version=version)
        return result

    @staticmethod
    def _lookup_target(cleaned: str, norm_type: str) -> Tuple[str, str]:
        """自动识别后按实际查询方式合并。数字自动查询保留贴吧号转 UID 的回退语义。"""
        if norm_type != "auto":
            return norm_type, cleaned
        home_id, home_un = _extract_home_url_params(cleaned)
        if home_id:
            if _CTRL_CHAR_RE.search(home_id):
                raise ProfileError("主页链接中的用户标识包含非法控制字符", status_code=400, code="invalid_query")
            token = _clean_portrait(home_id)
            if not token:
                raise ProfileError("主页链接中的用户标识格式非法", status_code=400, code="invalid_query")
            return "portrait", token
        if home_un:
            if _CTRL_CHAR_RE.search(home_un):
                raise ProfileError("主页链接用户名包含非法控制字符", status_code=400, code="invalid_query")
            cleaned = home_un.strip()
            if not cleaned:
                raise ProfileError("主页链接缺少有效用户名", status_code=400, code="invalid_query")
        else:
            shared_uid = _SHARE_TIEBA_UID_RE.search(cleaned)
            if shared_uid:
                return "auto", shared_uid.group(1)
            if _DIGITS_RE.fullmatch(cleaned):
                return "auto", cleaned
        if len(cleaned) > 120:
            raise ProfileError("查询内容过长（最多 120 个字符）", status_code=400, code="invalid_query")
        return "username", cleaned

    def _fetch_page_pc_thread(
        self,
        tid: int,
        cookie: str,
        *,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> dict:
        """PC 签名拉取单帖最新一页（对齐 page_pc 协议：subapp_type=pc + tbs + 110001 重试）。"""
        tbs = ""
        try:
            tbs = self._sync_pc_tbs(cookie, force=False, timeout=timeout)
        except ProfileError:
            tbs = ""

        extra_headers = {
            "Referer": "%s/p/%d?fr=frs" % (gtieba.BASE, int(tid)),
            "x-requested-with": "XMLHttpRequest",
        }
        payload: dict = {}
        for attempt in (1, 2):
            params: Dict[str, str] = {
                "pn": "1",
                "lz": "0",
                "r": "1",
                "mark_type": "0",
                "back": "0",
                "fr": "frs",
                "kz": str(tid),
                "session_request_times": "1",
                "subapp_type": "pc",
                "tbs": tbs,
            }
            payload = self._tieba_pc_post(
                "/c/f/pb/page_pc",
                params,
                cookie,
                base=gtieba.BASE,
                extra_headers=extra_headers,
                timeout=timeout,
            )
            if util.safe_int(payload.get("error_code"), 0) == 110001 and attempt == 1:
                self._invalidate_pc_tbs(cookie)
                try:
                    tbs = self._sync_pc_tbs(cookie, force=True, timeout=timeout)
                except ProfileError:
                    return payload
                continue
            return payload
        return payload

    def _collect_fallback_replies(self, uid_int: int, cookie: str, limit: int = 15) -> List[dict]:
        """当用户主页隐藏回复时，从本地雷达已收录楼层及其公开主题帖最新页检索公开可见互动。"""
        merged: List[dict] = []
        seen_pid: set = set()
        seen_no_pid: set = set()
        deadline = time.monotonic() + FALLBACK_BUDGET_SEC

        def _rem_timeout() -> float:
            rem = deadline - time.monotonic()
            if rem <= 0.2:
                return 0.0
            return min(FALLBACK_REQ_TIMEOUT, rem)

        def _add_item(item: dict, *, has_real_pid: bool) -> None:
            tid_k = str(item.get("thread_id") or "")
            pid_k = str(item.get("post_id") or "")
            ts_k = util.safe_int(item.get("create_time"), 0)
            ex_k = str(item.get("excerpt") or "")[:40]
            ts_key = (tid_k, ts_k, ex_k)
            if has_real_pid and pid_k:
                pid_key = (tid_k, pid_k)
                if pid_key in seen_pid or (ts_k > 0 and ts_key in seen_no_pid):
                    return
                seen_pid.add(pid_key)
            else:
                if ts_key in seen_no_pid:
                    return
                seen_no_pid.add(ts_key)
            merged.append(item)

        # 1) 本地雷达 SQLite 已收录楼层（零外网开销）
        if self.db is not None and hasattr(self.db, "find_user_replies"):
            try:
                local_rows = self.db.find_user_replies(uid_int, limit=max(10, limit))
            except Exception:
                local_rows = []
            for row in local_rows:
                tid = str(row.get("tid") or "").strip()
                if not tid:
                    continue
                sub_id = util.safe_int(row.get("sub_id"), 0)
                raw_pid = util.safe_int(row.get("pid"), 0)
                has_real_pid = sub_id > 0 or raw_pid > 0
                pid = str(sub_id or raw_pid or row.get("floor") or "").strip()
                raw_text = str(row.get("content") or "").strip()
                reply_to, body = _split_reply_prefix(raw_text)
                if sub_id > 0 and not reply_to:
                    parent_author = str(row.get("parent_author") or "").strip()
                    if parent_author:
                        reply_to = parent_author
                ts = util.safe_int(row.get("ts"), 0)
                t_ts = util.safe_int(row.get("thread_create_ts"), 0)
                _add_item(
                    {
                        "thread_id": tid,
                        "post_id": pid,
                        "forum_name": str(row.get("thread_forum") or "").strip(),
                        "title": str(row.get("thread_title") or ("帖子 %s" % tid)).strip(),
                        "excerpt": util.clip(body, 260),
                        "is_subpost": sub_id > 0,
                        "reply_to": reply_to,
                        "thread_author": str(row.get("thread_author") or "").strip(),
                        "thread_author_uid": _clean_uid(row.get("thread_author_uid")),
                        "thread_author_name": "",
                        "thread_create_time": t_ts,
                        "thread_create_time_text": util.fmt_full(t_ts),
                        "thread_excerpt": util.clip(str(row.get("thread_excerpt") or ""), 160),
                        "create_time": ts,
                        "create_time_text": util.fmt_full(ts),
                        "reply_num": util.safe_int(row.get("thread_reply_num"), 0),
                        "agree_num": util.safe_int(row.get("likes"), 0),
                        "url": "https://tieba.baidu.com/p/%s" % tid,
                        "source": "local_archive",
                    },
                    has_real_pid=has_real_pid,
                )

        # 2) 从该用户近期公开主题帖（最多 4 帖）最新页扫描其楼层与楼中楼（优先复用已缓存主题帖）
        uid_s = str(uid_int)
        ctag = self._cookie_tag(cookie)
        hit_th, cached_threads = self._cache.get_first_matching(
            lambda k: (
                isinstance(k, tuple)
                and len(k) == 6
                and k[0] == "posts"
                and k[1] == uid_s
                and k[2] == "thread"
                and k[3] == 1
                and k[5] == ctag
            )
        )
        raw_threads: List[Any] = []
        if hit_th and isinstance(cached_threads, dict):
            if not cached_threads.get("hidden") and isinstance(cached_threads.get("items"), list):
                raw_threads = cached_threads["items"]
        else:
            req_to = _rem_timeout()
            if req_to > 0:
                try:
                    threads_payload = self._post_payload(
                        uid_int, is_thread=True, pn=1, rn=5, cookie=cookie, timeout=req_to,
                    )
                    cand = threads_payload.get("post_list") if isinstance(threads_payload, dict) else []
                    if isinstance(cand, list):
                        raw_threads = cand
                except Exception:
                    raw_threads = []

        scanned = 0
        for th in raw_threads:
            if scanned >= 4:
                break
            if not isinstance(th, dict) or not _matches_post_kind(th, is_thread=True):
                continue
            req_to = _rem_timeout()
            if req_to <= 0:
                break
            tid_s = str(th.get("thread_id") or th.get("tid") or "").strip()
            if not _DIGITS_RE.fullmatch(tid_s):
                continue
            scanned += 1
            try:
                page = self._requests.run(
                    ("page-pc", int(tid_s), ctag),
                    lambda: self._fetch_page_pc_thread(int(tid_s), cookie, timeout=req_to),
                    timeout=req_to,
                )
            except Exception:
                continue
            if util.safe_int(page.get("error_code"), 0) != 0:
                continue

            users = gtieba.parse_user_list(page.get("user_list"))
            th_info = page.get("thread") if isinstance(page.get("thread"), dict) else {}
            th_author_obj = th_info.get("author") if isinstance(th_info.get("author"), dict) else {}
            th_author_id = (
                util.safe_int(th_author_obj.get("id"), 0)
                or util.safe_int(th_info.get("author_id"), 0)
                or util.safe_int(th.get("thread_author_uid") or th.get("user_id"), 0)
            )
            th_author_u = users.get(th_author_id) or {}
            th_author_uid = _clean_uid(th_author_id)
            th_author_name = str(
                th_author_obj.get("name")
                or th_author_u.get("name")
                or th.get("thread_author_name")
                or th.get("user_name")
                or ""
            ).strip()
            th_author = str(
                th_author_obj.get("name_show")
                or th_author_obj.get("name")
                or th_author_u.get("name_show")
                or th_author_u.get("name")
                or th.get("thread_author")
                or th.get("name_show")
                or th.get("user_name")
                or ""
            ).strip()
            forum_obj = page.get("forum") if isinstance(page.get("forum"), dict) else {}
            forum_name = str(forum_obj.get("name") or th.get("forum_name") or "").strip()
            title = gtieba.clean_html(th_info.get("title") or th.get("title") or "")
            th_create_ts = util.safe_int(
                th.get("thread_create_time") or th.get("create_time") or th_info.get("create_time"), 0
            )
            th_reply_num = _parse_count(th_info.get("reply_num"), 0) or _parse_count(th.get("reply_num"), 0)
            first_floor = page.get("first_floor") if isinstance(page.get("first_floor"), dict) else {}
            th_excerpt = util.clip(
                gtieba.flatten_content(
                    th.get("first_post_content")
                    or th.get("thread_excerpt")
                    or th.get("excerpt")
                    or first_floor.get("content")
                    or ""
                ),
                160,
            )
            url = "https://tieba.baidu.com/p/%s" % tid_s

            for post in page.get("post_list") or []:
                if not isinstance(post, dict):
                    continue
                floor_no = util.safe_int(post.get("floor"), 0)
                p_author = post.get("author") if isinstance(post.get("author"), dict) else {}
                p_uid = util.safe_int(post.get("author_id"), 0) or util.safe_int(p_author.get("id"), 0)
                p_u = users.get(p_uid) or {}
                p_name = str(
                    p_author.get("name_show") or p_author.get("name")
                    or p_u.get("name_show") or p_u.get("name") or ""
                ).strip()

                if p_uid == uid_int and floor_no > 1:
                    ts = util.safe_int(post.get("time"), 0)
                    agree_obj = post.get("agree") if isinstance(post.get("agree"), dict) else {}
                    post_id_s = str(post.get("id") or "").strip()
                    _add_item(
                        {
                            "thread_id": tid_s,
                            "post_id": post_id_s,
                            "forum_name": forum_name,
                            "title": title,
                            "excerpt": util.clip(gtieba.flatten_content(post.get("content")), 260),
                            "is_subpost": False,
                            "reply_to": "",
                            "thread_author": th_author,
                            "thread_author_uid": th_author_uid,
                            "thread_author_name": th_author_name,
                            "thread_create_time": th_create_ts,
                            "thread_create_time_text": util.fmt_full(th_create_ts),
                            "thread_excerpt": th_excerpt,
                            "create_time": ts,
                            "create_time_text": util.fmt_full(ts),
                            "reply_num": th_reply_num,
                            "agree_num": _parse_count(agree_obj.get("agree_num"), 0),
                            "url": url,
                            "source": "public_thread",
                        },
                        has_real_pid=bool(post_id_s),
                    )

                subs = ((post.get("sub_post_list") or {}).get("sub_post_list") or [])
                for sub in subs:
                    if not isinstance(sub, dict):
                        continue
                    s_author = sub.get("author") if isinstance(sub.get("author"), dict) else {}
                    s_uid = util.safe_int(sub.get("author_id"), 0) or util.safe_int(s_author.get("id"), 0)
                    if s_uid != uid_int:
                        continue
                    s_text = gtieba.flatten_content(sub.get("content"))
                    reply_to, body = _split_reply_prefix(s_text)
                    if not reply_to and p_name and p_uid != uid_int:
                        reply_to = p_name
                    s_ts = util.safe_int(sub.get("time"), 0)
                    sub_pid_s = str(sub.get("id") or "").strip()
                    _add_item(
                        {
                            "thread_id": tid_s,
                            "post_id": sub_pid_s,
                            "forum_name": forum_name,
                            "title": title,
                            "excerpt": util.clip(body, 260),
                            "is_subpost": True,
                            "reply_to": reply_to,
                            "thread_author": th_author,
                            "thread_author_uid": th_author_uid,
                            "thread_author_name": th_author_name,
                            "thread_create_time": th_create_ts,
                            "thread_create_time_text": util.fmt_full(th_create_ts),
                            "thread_excerpt": th_excerpt,
                            "create_time": s_ts,
                            "create_time_text": util.fmt_full(s_ts),
                            "reply_num": th_reply_num,
                            "agree_num": 0,
                            "url": url,
                            "source": "public_thread",
                        },
                        has_real_pid=bool(sub_pid_s),
                    )

        merged.sort(key=lambda x: util.safe_int(x.get("create_time"), 0), reverse=True)
        return merged[:limit]

    def get_posts(
        self,
        uid: str,
        kind: str = "thread",
        pn: int = 1,
        rn: int = 15,
    ) -> dict:
        """获取贴吧用户的公开主题帖（thread）或回复（reply）。"""
        uid_s = str(uid or "").strip()
        if not _DIGITS_RE.fullmatch(uid_s) or int(uid_s) <= 0:
            raise ProfileError("数字 ID 必须是 1~16 位正整数", status_code=400, code="invalid_uid")
        kind_s = str(kind or "thread").strip().lower()
        if kind_s not in ("thread", "reply"):
            raise ProfileError("kind 参数仅支持 thread 或 reply", status_code=400, code="invalid_kind")
        raw_pn = util.safe_int(pn, 1)
        if raw_pn > 50:
            return {
                "uid": uid_s,
                "kind": kind_s,
                "pn": raw_pn,
                "items": [],
                "has_more": False,
                "hidden": False,
                "partial": False,
                "source": "official",
                "notice": "",
            }
        page_no = max(1, raw_pn)
        page_rn = max(1, min(30, util.safe_int(rn, 15)))

        cookie = self._get_cookie()
        cache_key = ("posts", uid_s, kind_s, page_no, page_rn, self._cookie_tag(cookie))
        return self._cached_result(
            cache_key, lambda: self._load_posts(uid_s, kind_s, page_no, page_rn, cookie),
        )

    def _load_posts(self, uid_s: str, kind_s: str, page_no: int, page_rn: int, cookie: str) -> dict:
        is_thread = kind_s == "thread"
        payload = self._post_payload(
            int(uid_s),
            is_thread=is_thread,
            pn=page_no,
            rn=page_rn,
            cookie=cookie,
        )

        err_code = util.safe_int(payload.get("error_code"), 0)
        err_msg = str(payload.get("error_msg") or "").strip()
        hide_post = str(payload.get("hide_post") or "").strip().lower() in ("1", "true")

        if hide_post or (err_code != 0 and gtieba.is_hidden_error(err_code, err_msg)):
            if kind_s == "reply" and page_no == 1:
                fallback_items = self._collect_fallback_replies(int(uid_s), cookie, limit=page_rn)
                if fallback_items:
                    return {
                        "uid": uid_s,
                        "kind": kind_s,
                        "pn": page_no,
                        "items": fallback_items,
                        "has_more": False,
                        "hidden": False,
                        "partial": True,
                        "source": "public_fallback",
                        "notice": "该用户已开启回复隐私隐藏 · 以下为从其公开主题帖与本地雷达收录中检索到的近期公开回复",
                    }
            notice = (
                "该用户已在贴吧隐私设置中隐藏发帖/回复记录"
                if cookie
                else "该用户已隐藏发帖记录（或需要配置贴吧 Cookie）"
            )
            return {
                "uid": uid_s,
                "kind": kind_s,
                "pn": page_no,
                "items": [],
                "has_more": False,
                "hidden": True,
                "partial": False,
                "source": "official",
                "notice": notice,
            }
        if err_code != 0:
            raise ProfileError(
                "上游发帖接口返回异常（error_code=%d）：%s" % (err_code, err_msg or "未知错误"),
                status_code=502,
                code="upstream_error",
            )

        raw_list = payload.get("post_list")
        if not isinstance(raw_list, list):
            raw_list = []

        items: List[dict] = []
        for entry in raw_list:
            if not isinstance(entry, dict) or not _matches_post_kind(entry, is_thread):
                continue
            tid = str(entry.get("thread_id") or entry.get("tid") or "").strip()
            forum_name = str(entry.get("forum_name") or "").strip()
            title = gtieba.clean_html(entry.get("title") or "")
            thread_author = str(entry.get("name_show") or entry.get("user_name") or "").strip()
            thread_author_uid = _clean_uid(
                entry.get("user_id")
                or entry.get("author_id")
                or (uid_s if kind_s == "thread" else "")
            )
            thread_author_name = str(entry.get("user_name") or "").strip()
            thread_create_time = util.safe_int(entry.get("create_time"), 0)
            thread_excerpt = util.clip(gtieba.flatten_content(entry.get("first_post_content")), 160)
            reply_num = _parse_count(entry.get("reply_num"), 0)
            agree_obj = entry.get("agree") if isinstance(entry.get("agree"), dict) else {}
            agree_num = _parse_count(
                entry.get("agree_num")
                if entry.get("agree_num") is not None
                else agree_obj.get("agree_num"),
                0,
            )
            url = ("https://tieba.baidu.com/p/%s" % tid) if tid and _DIGITS_RE.fullmatch(tid) else ""
            raw_content = entry.get("content")

            has_wrapped_replies = (
                kind_s == "reply"
                and isinstance(raw_content, list)
                and len(raw_content) > 0
                and all(isinstance(seg, dict) and "post_content" in seg for seg in raw_content)
            )
            if has_wrapped_replies:
                fallback_pid = _post_id(entry.get("post_id")) if len(raw_content) == 1 else ""
                for sub in raw_content:
                    sub_time = util.safe_int(
                        sub.get("create_time") or entry.get("create_time"), 0
                    )
                    sub_type = util.safe_int(sub.get("post_type"), 0)
                    raw_body = gtieba.flatten_content(sub.get("post_content"))
                    reply_to, clean_body = _split_reply_prefix(raw_body)
                    items.append({
                        "thread_id": tid,
                        "post_id": _post_id(sub.get("post_id")) or fallback_pid,
                        "forum_name": forum_name,
                        "title": title,
                        "excerpt": util.clip(clean_body, 260),
                        "is_subpost": sub_type == 1 or bool(reply_to),
                        "reply_to": reply_to,
                        "thread_author": thread_author,
                        "thread_author_uid": thread_author_uid,
                        "thread_author_name": thread_author_name,
                        "thread_create_time": thread_create_time,
                        "thread_create_time_text": util.fmt_full(thread_create_time),
                        "thread_excerpt": thread_excerpt,
                        "create_time": sub_time,
                        "create_time_text": util.fmt_full(sub_time),
                        "reply_num": reply_num,
                        "agree_num": agree_num,
                        "url": url,
                        "source": "official",
                    })
                continue

            first_sub = (
                raw_content[0]
                if isinstance(raw_content, list) and raw_content and isinstance(raw_content[0], dict)
                else {}
            )
            post_id = _post_id(entry.get("post_id")) or _post_id(first_sub.get("post_id"))
            create_time = util.safe_int(
                entry.get("create_time") or first_sub.get("create_time"), 0
            )
            excerpt_src = (
                raw_content
                if raw_content not in (None, "", [])
                else entry.get("first_post_content")
            )
            raw_excerpt = gtieba.flatten_content(excerpt_src)
            reply_to, clean_excerpt = _split_reply_prefix(raw_excerpt) if kind_s == "reply" else ("", raw_excerpt)
            items.append({
                "thread_id": tid,
                "post_id": post_id,
                "forum_name": forum_name,
                "title": title,
                "excerpt": util.clip(clean_excerpt, 260),
                "is_subpost": bool(reply_to),
                "reply_to": reply_to,
                "thread_author": thread_author,
                "thread_author_uid": thread_author_uid,
                "thread_author_name": thread_author_name,
                "thread_create_time": thread_create_time,
                "thread_create_time_text": util.fmt_full(thread_create_time),
                "thread_excerpt": thread_excerpt,
                "create_time": create_time,
                "create_time_text": util.fmt_full(create_time),
                "reply_num": reply_num,
                "agree_num": agree_num,
                "url": url,
                "source": "official",
            })

        if "has_more" in payload:
            has_more = str(payload.get("has_more") or "").strip().lower() not in ("", "0", "false")
        else:
            has_more = len(raw_list) > 0 and len(raw_list) >= min(page_rn, 10)
        has_more = bool(has_more) and page_no < 50

        return {
            "uid": uid_s,
            "kind": kind_s,
            "pn": page_no,
            "items": items,
            "has_more": has_more,
            "hidden": False,
            "partial": False,
            "source": "official",
            "notice": "",
        }

    def get_forums(self, uid: str, pn: int = 1, page_size: int = 30) -> dict:
        """获取贴吧用户关注的贴吧列表。"""
        uid_s = str(uid or "").strip()
        if not _DIGITS_RE.fullmatch(uid_s) or int(uid_s) <= 0:
            raise ProfileError("数字 ID 必须是 1~16 位正整数", status_code=400, code="invalid_uid")
        raw_pn = util.safe_int(pn, 1)
        if raw_pn > 50:
            return {
                "uid": uid_s,
                "pn": raw_pn,
                "items": [],
                "has_more": False,
                "hidden": False,
                "notice": "",
            }
        page_no = max(1, raw_pn)
        size = max(1, min(100, util.safe_int(page_size, 30)))

        cookie = self._get_cookie()
        cache_key = ("forums", uid_s, page_no, size, self._cookie_tag(cookie))
        return self._cached_result(
            cache_key, lambda: self._load_forums(uid_s, page_no, size, cookie),
        )

    def _load_forums(self, uid_s: str, page_no: int, size: int, cookie: str) -> dict:
        payload = self._tieba_pc_post(
            "/c/f/forum/like",
            {
                "friend_uid": uid_s,
                "page_no": str(page_no),
                "page_size": str(size),
            },
            cookie,
        )

        err_code = util.safe_int(payload.get("error_code"), 0)
        err_msg = str(payload.get("error_msg") or "").strip()
        hide_forum = str(payload.get("hide_forum") or "").strip().lower() in ("1", "true")
        if err_code == 1 and (not cookie or "登录" in err_msg):
            return {
                "uid": uid_s,
                "pn": page_no,
                "items": [],
                "has_more": False,
                "hidden": True,
                "notice": "获取关注的吧需要在设置中配置有效的贴吧 Cookie",
            }
        if hide_forum or (err_code != 0 and gtieba.is_hidden_error(err_code, err_msg)):
            return {
                "uid": uid_s,
                "pn": page_no,
                "items": [],
                "has_more": False,
                "hidden": True,
                "notice": "该用户已在贴吧隐私设置中隐藏关注的吧",
            }
        if err_code != 0:
            raise ProfileError(
                "上游关注吧接口返回异常（error_code=%d）：%s" % (err_code, err_msg or "未知错误"),
                status_code=502,
                code="upstream_error",
            )

        raw_forums: List[dict] = []
        fl = payload.get("forum_list")
        if fl is None and page_no == 1:
            return {
                "uid": uid_s,
                "pn": page_no,
                "items": [],
                "has_more": False,
                "hidden": True,
                "notice": "该用户已在贴吧隐私设置中隐藏关注的吧",
            }
        if isinstance(fl, list):
            raw_forums = [x for x in fl if isinstance(x, dict)]
        elif isinstance(fl, dict):
            for key in ("non-gconforum", "gconforum"):
                bucket = fl.get(key)
                if isinstance(bucket, list):
                    raw_forums.extend(x for x in bucket if isinstance(x, dict))

        items: List[dict] = []
        seen: set = set()
        for f in raw_forums:
            fid = str(f.get("id") or f.get("forum_id") or "").strip()
            name = str(f.get("name") or f.get("forum_name") or "").strip()
            if not name and not fid:
                continue
            dedup_key = (fid, name)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            items.append({
                "id": fid,
                "name": name,
                "level": _parse_count(
                    f.get("level_id") if f.get("level_id") is not None else f.get("level"), 0
                ),
                "exp": _parse_count(
                    f.get("cur_score") if f.get("cur_score") is not None else f.get("exp"), 0
                ),
                "slogan": gtieba.clean_html(f.get("slogan") or ""),
            })

        if "has_more" in payload:
            has_more = str(payload.get("has_more") or "").strip().lower() not in ("", "0", "false")
        else:
            has_more = len(items) >= size
        has_more = bool(has_more) and page_no < 50

        return {
            "uid": uid_s,
            "pn": page_no,
            "items": items,
            "has_more": has_more,
            "hidden": False,
            "notice": "",
        }

    def get_history(self, platform: str, uid: str, limit: int = 30) -> dict:
        """读取用户在本地 SQLite 中保存的历史快照与改名轨迹。"""
        if self.db is None:
            return {"snapshots": [], "nickname_changes": [], "count": 0}
        plat = str(platform or "tieba").strip().lower()
        uid_s = str(uid or "").strip()
        lim = max(1, min(100, util.safe_int(limit, 30)))
        return self.db.get_profile_history(plat, uid_s, limit=lim)

    def recent_lookups(self, limit: int = 12) -> List[dict]:
        """读取最近查询过的用户摘要列表，并补全头像代理路径。"""
        if self.db is None:
            return []
        lim = max(1, min(30, util.safe_int(limit, 12)))
        rows = self.db.recent_profile_lookups(limit=lim) or []
        out: List[dict] = []
        for row in rows:
            item = dict(row)
            plat = str(item.get("platform") or "tieba").strip().lower()
            if plat == "netease":
                item["avatar_url"] = _netease_avatar_proxy_url(str(item.get("uid") or ""))
            else:
                raw_p = str(item.get("portrait") or "")
                item["avatar_url"] = _tieba_avatar_url(raw_p, version=self._get_portrait_ts(raw_p))
            item["observed_text"] = util.fmt_ts(item.get("observed_at"))
            out.append(item)
        return out

    def _cached_avatar(self, platform: str, identifier: str, version: str,
                       download: Callable[[], Tuple[bytes, str]]) -> Tuple[bytes, str]:
        key = (platform, identifier, version)
        hit, cached = self._avatar_cache.get(key)
        if hit:
            return cached

        def load():
            hit, cached = self._avatar_cache.get(key)
            if hit:
                return cached
            pair = download()
            # 下载期间可能换头像。旧请求可完成，只有当前版本可以写缓存。
            with self._avatar_lock:
                if platform == "tieba":
                    current = self._portrait_ts.get(identifier, "")
                else:
                    current = self._netease_avatar_urls.get(identifier, ("", 0))[0]
                if current == version:
                    self._avatar_cache.set(key, pair)
            return pair

        return self._requests.run(key, load, timeout=AVATAR_TIMEOUT * 2 + DEFAULT_TIMEOUT)

    def fetch_avatar(self, portrait: str) -> Tuple[bytes, str]:
        """安全代理拉取贴吧用户头像（严格校验 portrait、无 Cookie、校验图片魔数、有界缓存）。"""
        token = "" if portrait is None else str(portrait).strip()
        if not token or ".." in token or not _PORTRAIT_RE.fullmatch(token):
            raise ProfileError("portrait 参数格式非法", status_code=400, code="invalid_portrait")

        return self._cached_avatar("tieba", token, self._get_portrait_ts(token),
                                   lambda: self._download_tieba_avatar(token))

    def _download_tieba_avatar(self, token: str) -> Tuple[bytes, str]:
        headers = {
            "User-Agent": WEB_UA,
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        }
        # 优先使用 himg.bdimg.com 高清实时源（gss0 节点易返回陈旧缓存旧头像），失败时降级标准尺寸
        candidates = (
            "https://himg.bdimg.com/sys/portraitl/item/%s" % token,
            "https://himg.bdimg.com/sys/portrait/item/%s" % token,
        )
        blob = b""
        mime = ""
        last_err: Optional[ProfileError] = None
        for idx, url in enumerate(candidates):
            req = urllib.request.Request(url, headers=headers, method="GET")
            try:
                cand_blob = self._open_bytes(
                    req,
                    allowed_hosts=TIEBA_AVATAR_HOSTS,
                    timeout=AVATAR_TIMEOUT,
                    max_bytes=MAX_RESPONSE_BYTES,
                )
            except ProfileError as exc:
                last_err = exc
                if idx + 1 < len(candidates):
                    continue
                raise
            cand_mime = util.detect_image_mime(cand_blob)
            if cand_mime:
                blob = cand_blob
                mime = cand_mime
                break
            last_err = ProfileError("头像响应不是有效图片", status_code=502, code="invalid_image")

        if not mime:
            raise (last_err or ProfileError("头像响应不是有效图片", status_code=502, code="invalid_image"))

        return blob, mime

    def fetch_netease_avatar(self, uid: str) -> Tuple[bytes, str]:
        """安全代理拉取网易云用户头像（仅接受数字 UID，不接受任意 URL，无 Cookie，校验魔数）。"""
        uid_s = "" if uid is None else str(uid).strip()
        if not _DIGITS_RE.fullmatch(uid_s) or int(uid_s) <= 0:
            raise ProfileError("网易云 UID 必须是 1~16 位正整数", status_code=400, code="invalid_uid")

        avatar_url = self._get_netease_avatar_url(uid_s)
        if not avatar_url:
            # 仅查资料补全头像 URL，不写 profile_snapshots 避免污染最近查档排序
            self._netease_detail(uid_s, avatar_only=True)
            avatar_url = self._get_netease_avatar_url(uid_s)
        if not avatar_url:
            raise ProfileError("该网易云用户暂无可用头像", status_code=404, code="no_avatar")
        return self._cached_avatar("netease", uid_s, avatar_url,
                                   lambda: self._download_netease_avatar(avatar_url))

    def _download_netease_avatar(self, avatar_url: str) -> Tuple[bytes, str]:
        try:
            avatar_url = util.validate_http_url(
                avatar_url,
                allow_private=False,
                allowed_hosts=NETEASE_AVATAR_HOSTS,
                resolve_dns=False,
            )
        except util.UrlSafetyError:
            raise ProfileError(
                "网易云头像地址不在允许域名内",
                status_code=400,
                code="invalid_avatar_url",
            )

        headers = {
            "User-Agent": WEB_UA,
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        }
        req = urllib.request.Request(avatar_url, headers=headers, method="GET")
        blob = self._open_bytes(
            req,
            allowed_hosts=NETEASE_AVATAR_HOSTS,
            timeout=AVATAR_TIMEOUT,
            max_bytes=MAX_RESPONSE_BYTES,
        )
        mime = util.detect_image_mime(blob)
        if not mime:
            raise ProfileError("头像响应不是有效图片", status_code=502, code="invalid_image")

        return blob, mime


__all__ = [
    "CLIENT_SALT",
    "ProfileService",
    "sign_client_params",
]
