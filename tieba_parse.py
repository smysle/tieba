#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""贴吧回复采集与解析。

三种入口，统一输出 reply dict：
  1. 网页端签名接口 /c/f/pb/page_pc（r=1 倒序可匿名翻完，可选 BDUSS Cookie）
  2. 已保存的帖子网页 (thread page HTML, data-field JSON)
  3. 纯文本 / CSV（手动粘贴、Excel 整理）
"""
from __future__ import annotations

import contextlib
import csv
import hashlib
import html as htmllib
import http.client
import io
import ipaddress
import json
import os
import re
import socket
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from bisect import bisect_left
from html.parser import HTMLParser
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

FLOOR_TAIL_RE = re.compile(
    r"""class=(?P<q>["'])[^"']*tail-info[^"']*(?P=q)[^>]*>(?P<body>[^<]{0,80})<"""
)
FLOOR_NUM_RE = re.compile(r"^\s*(\d{1,6})\s*楼\s*$")
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")

BLOCK_MARKERS = ("百度安全验证", "wappass.baidu.com", "请开启JavaScript并刷新此页面")
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_JSONL_BYTES = 32 * 1024 * 1024
MAX_JSONL_LINES = 300000
ALLOWED_REDIRECT_HOSTS = ("tieba.baidu.com", "baidu.com")
_METADATA_NETS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("fd00:ec2::/32"),
    ipaddress.ip_network("100.100.100.200/32"),
)
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_SENSITIVE_REDIRECT_HEADERS = frozenset({"cookie", "authorization", "x-api-key"})


class ParseError(RuntimeError):
    """解析/抓取失败，带可操作提示。"""


# ---------------------------------------------------------------- 基础工具

def decode_bytes(data: bytes) -> str:
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def read_text(path: str) -> str:
    with open(path, "rb") as fh:
        return decode_bytes(fh.read())


def _int(value, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    s = str(value).strip()
    if not s:
        return default
    try:
        return int(s)
    except (TypeError, ValueError):
        return default


def _clean_content(raw: str) -> str:
    if not raw:
        return ""
    text = str(raw)
    text = _BR_RE.sub("\n", text)
    text = _HTML_TAG_RE.sub("", text)
    text = htmllib.unescape(text)
    return text.strip()


def _is_block_page(text: str) -> bool:
    return ("l_post" not in text) and any(m in text for m in BLOCK_MARKERS)


class _ThreadHTML(HTMLParser):
    """抓取所有带 data-field 的元素，记下它在原文里的绝对偏移。"""

    def __init__(self, text: str) -> None:
        super().__init__(convert_charrefs=True)
        self._line_starts = [0]
        for m in re.finditer(r"\n", text):
            self._line_starts.append(m.end())
        self.hits: List[Tuple[int, dict, str]] = []

    def _abs_offset(self) -> int:
        line, col = self.getpos()
        idx = line - 1
        if 0 <= idx < len(self._line_starts):
            return self._line_starts[idx] + col
        return 0

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        raw = data.get("data-field")
        if not raw:
            return
        try:
            obj = json.loads(raw)
        except (ValueError, TypeError):
            return
        if not isinstance(obj, dict):
            return
        if "author" not in obj and "id" not in obj:
            return
        self.hits.append((self._abs_offset(), obj, data.get("class") or ""))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)


def _tail_floors(text: str) -> List[Tuple[int, int]]:
    """从 tail-info 片段里取「N楼」，返回 (绝对偏移, 楼层号)。"""
    out: List[Tuple[int, int]] = []
    for m in FLOOR_TAIL_RE.finditer(text):
        num = FLOOR_NUM_RE.match(m.group("body"))
        if num:
            out.append((m.start(), _int(num.group(1))))
    return out


def _record_from(obj: dict, is_op: bool, floor: Optional[int], tid: Optional[int], src: str) -> Optional[dict]:
    author = obj.get("author") or {}
    content = obj.get("content") or {}
    user_id = _int(author.get("user_id") or obj.get("id") or 0)
    user_name = str(author.get("user_name") or obj.get("name") or "").strip()
    nickname = str(author.get("user_nickname") or "").strip()
    portrait = str(author.get("portrait") or "").strip()
    if not user_id and not user_name and not nickname:
        return None
    return {
        "floor": floor,
        "user_id": user_id,
        "user_name": user_name,
        "nickname": nickname or user_name,
        "portrait": portrait,
        "date": str(content.get("date") or "").strip(),
        "content": _clean_content(content.get("content") or ""),
        "tid": tid or 0,
        "post_id": _int(content.get("post_id") or 0),
        "src": src,
        "_is_op": bool(is_op),
    }


def parse_html_text(text: str, src: str = "html", tid: Optional[int] = None) -> List[dict]:
    if not text:
        raise ParseError("%s：文件是空的" % src)
    if _is_block_page(text):
        raise ParseError(
            "%s：抓到的是百度安全验证页（未登录 / 被风控）。"
            "请在浏览器里登录后打开帖子，用 ⌘S 保存「网页，仅 HTML」，再用 --html 导入。" % src
        )
    if "l_post" not in text and "d_name" not in text:
        raise ParseError("%s：没有找到楼层数据（l_post / d_name），确认保存的是帖子详情页而非列表页" % src)

    parser = _ThreadHTML(text)
    try:
        parser.feed(text)
    except (ValueError, TypeError, AttributeError):
        pass

    hits = sorted(parser.hits, key=lambda h: h[0])
    primary = [h for h in hits if "author" in h[1]]
    if not primary:
        primary = hits

    # 同一 data-field 被内外层重复读到，按偏移去重
    seen_offsets = set()
    deduped = []
    for off, obj, cls in primary:
        if off in seen_offsets:
            continue
        seen_offsets.add(off)
        deduped.append((off, obj, cls))

    floors = _tail_floors(text)
    floor_offsets = [foff for foff, _ in floors]
    records: List[dict] = []
    for i, (off, obj, cls) in enumerate(deduped):
        end = deduped[i + 1][0] if i + 1 < len(deduped) else len(text)
        content_obj = obj.get("content")
        post_no = _int(content_obj.get("post_no")) if isinstance(content_obj, dict) else 0
        floor: Optional[int] = post_no if post_no > 0 else None
        if floor is None:
            idx = bisect_left(floor_offsets, off)
            if idx < len(floors) and floors[idx][0] < end:
                floor = floors[idx][1]
        is_op = "lz" in cls.split() or floor == 1
        rec = _record_from(obj, is_op, floor, tid, src)
        if rec:
            records.append(rec)

    if not records:
        raise ParseError("%s：解析出 0 条回复，页面结构可能变了" % src)

    # 没有任何楼层号时按顺序补
    if all(r["floor"] is None for r in records):
        for idx, rec in enumerate(records, start=1):
            rec["floor"] = idx
            if idx == 1:
                rec["_is_op"] = True
    else:
        last = 0
        for rec in records:
            if rec["floor"] is None:
                rec["floor"] = last + 1
            last = rec["floor"]

    # 按 1 楼（或已标记 lz 的楼层）身份把 _is_op 传播到楼主所有后续楼层
    op_uids = set()
    op_names = set()
    for rec in records:
        if rec.get("floor") == 1:
            rec["_is_op"] = True
        if rec.get("_is_op"):
            uid = _int(rec.get("user_id"))
            uname = str(rec.get("user_name") or "").strip().lower()
            if uid:
                op_uids.add(uid)
            if uname:
                op_names.add(uname)
    if op_uids or op_names:
        for rec in records:
            uid = _int(rec.get("user_id"))
            uname = str(rec.get("user_name") or "").strip().lower()
            if (uid and uid in op_uids) or (uname and uname in op_names):
                rec["_is_op"] = True

    return dedupe_records(records)


def parse_html_file(path: str, tid: Optional[int] = None) -> List[dict]:
    return parse_html_text(read_text(path), src="html:%s" % _basename(path), tid=tid)


def _basename(path: str) -> str:
    return str(path).replace("\\", "/").rsplit("/", 1)[-1]


# ---------------------------------------------------------------- 文本 / CSV

_LINE_FLOOR_RE = re.compile(r"^\s*(\d{1,6})\s*楼\s*[:：、.,，|\-]?\s*(?P<rest>.+)$")
_LINE_FLOOR_BARE_RE = re.compile(r"^\s*(\d{1,6})\s+(?P<rest>\S.*)$")
_LINE_USER_RE = re.compile(r"^\s*@?(?P<u>[^\s@:：]{1,40})\s*[:：]\s*(?P<c>.*)$")
_LINE_SPLIT_RE = re.compile(r"^\s*@?(?P<u>[^\s@]{1,40})\s+(?P<c>.+)$")


def _split_user_content(rest: str) -> Tuple[Optional[str], str]:
    rest = rest.strip()
    if not rest:
        return None, ""
    m = _LINE_USER_RE.match(rest)
    if m:
        return m.group("u").strip(), m.group("c").strip()
    m = _LINE_SPLIT_RE.match(rest)
    if m:
        return m.group("u").strip(), m.group("c").strip()
    return None, rest


def parse_text_text(text: str, src: str = "text", tid: Optional[int] = None) -> List[dict]:
    records: List[dict] = []
    floor_hint = 0
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip().lstrip("\ufeff")
        if not line or line.startswith("#"):
            continue
        floor = None
        rest = line
        m = _LINE_FLOOR_RE.match(line)
        if m:
            floor = _int(m.group(1))
            rest = m.group("rest")
            floor_hint = max(floor_hint, floor)
        else:
            mb = _LINE_FLOOR_BARE_RE.match(line)
            if mb:
                cand_rest = mb.group("rest")
                cand_user, cand_content = _split_user_content(cand_rest)
                if cand_user is not None and (cand_content or _LINE_USER_RE.match(cand_rest)):
                    floor = _int(mb.group(1))
                    rest = cand_rest
                    floor_hint = max(floor_hint, floor)
        user, content = _split_user_content(rest)
        if not user and not content:
            continue
        if floor is None:
            floor_hint += 1
            floor = floor_hint
        records.append(
            {
                "floor": floor,
                "user_id": 0,
                "user_name": user or "",
                "nickname": user or "",
                "portrait": "",
                "date": "",
                "content": content,
                "tid": tid or 0,
                "post_id": 0,
                "src": "%s:%d" % (src, lineno),
                "_is_op": floor == 1,
            }
        )
    if not records:
        raise ParseError("%s：一行有效回复都没解析出来" % src)
    return dedupe_records(records, fallback_index=True)


_HEADER_MAP = (
    ("tid", ("tid", "thread_id", "threadid", "帖子id", "主题帖id", "原帖id", "帖子编号")),
    ("user_id", ("user_id", "uid", "用户id", "用户编号")),
    ("user_name", ("user_name", "username", "用户名", "用户", "账号", "id")),
    ("nickname", ("nickname", "昵称", "name", "名字")),
    ("floor", ("floor", "楼层", "楼", "层", "楼号")),
    ("content", ("content", "内容", "回复", "正文", "评论")),
    ("date", ("date", "时间", "日期")),
)
_EXACT_ONLY_ALIASES = frozenset({"id", "tid"})


def _map_headers(fieldnames: Sequence[str]) -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    used_cols = set()
    cols = [(str(f).strip().lower(), f) for f in fieldnames if f is not None]

    # 第一轮：先在全部目标字段上跑精确匹配，避免短别名抢占精确列
    for target, aliases in _HEADER_MAP:
        for alias in aliases:
            key = alias.lower()
            for low, orig in cols:
                if orig not in used_cols and low == key:
                    mapping[target] = orig
                    used_cols.add(orig)
                    break
            if target in mapping:
                break

    # 第二轮：对尚未绑定的字段做子串回退匹配（裸 "id" 仅允许精确匹配）
    for target, aliases in _HEADER_MAP:
        if target in mapping:
            continue
        for alias in aliases:
            key = alias.lower()
            if key in _EXACT_ONLY_ALIASES:
                continue
            for low, orig in cols:
                if orig not in used_cols and key in low:
                    mapping[target] = orig
                    used_cols.add(orig)
                    break
            if target in mapping:
                break

    return mapping


def parse_csv_file(path: str, tid: Optional[int] = None) -> List[dict]:
    text = read_text(path)
    try:
        reader = csv.DictReader(io.StringIO(text, newline=""))
        fieldnames = [f for f in (reader.fieldnames or []) if f is not None]
        if not fieldnames:
            raise ParseError("%s：CSV 是空的" % path)
        rows = list(reader)
    except csv.Error as exc:
        raise ParseError("%s：CSV 格式错误：%s" % (path, exc)) from exc
    if not rows:
        raise ParseError("%s：CSV 是空的" % path)
    mapping = _map_headers(fieldnames)
    if "user_name" not in mapping and "nickname" not in mapping:
        raise ParseError("%s：CSV 里找不到「用户名/昵称」列，表头是 %s" % (path, fieldnames))

    def pick(row: dict, name: str) -> str:
        col = mapping.get(name)
        return str(row.get(col) or "").strip() if col else ""

    records: List[dict] = []
    known_tid = tid or 0
    for idx, row in enumerate(rows, start=1):
        raw_tid = pick(row, "tid")
        row_tid = _int(raw_tid, -1) if raw_tid else 0
        if row_tid < 0:
            raise ParseError("CSV 第 %d 行的 tid 无效" % (idx + 1))
        if known_tid and row_tid and row_tid != known_tid:
            raise ParseError("CSV 第 %d 行 tid %d 与原帖 %d 不一致" % (idx + 1, row_tid, known_tid))
        known_tid = known_tid or row_tid
        user = pick(row, "user_name") or pick(row, "nickname")
        if not user:
            continue
        floor = _int(pick(row, "floor")) or idx
        records.append({
            "floor": floor,
            "user_id": _int(pick(row, "user_id")),
            "user_name": pick(row, "user_name"),
            "nickname": pick(row, "nickname") or user,
            "portrait": "",
            "date": pick(row, "date"),
            "content": pick(row, "content"),
            "tid": row_tid or tid or 0,
            "post_id": 0,
            "src": "csv:%d" % (idx + 1),
            "_is_op": floor == 1,
        })
    if not records:
        raise ParseError("%s：CSV 里没有有效行" % path)
    return dedupe_records(records, fallback_index=True)


def dedupe_records(records: Iterable[dict], fallback_index: bool = False) -> List[dict]:
    """按 post_id 去重，缺失时按楼层+用户组合去重。"""
    out: List[dict] = []
    seen = set()
    for idx, rec in enumerate(records):
        pid = _int(rec.get("post_id"))
        if pid:
            sig = ("pid", pid)
        else:
            floor = _int(rec.get("floor")) if rec.get("floor") is not None else None
            uid = _int(rec.get("user_id"))
            uname = str(rec.get("user_name") or "").strip().lower()
            nick = str(rec.get("nickname") or "").strip().lower()
            portrait = str(rec.get("portrait") or "").strip()
            if not uid and not uname and not nick and not portrait and fallback_index:
                sig = ("anon", floor, str(rec.get("content") or ""), idx)
            else:
                sig = ("f", floor, uid, uname, nick, portrait)
        if sig not in seen:
            seen.add(sig)
            out.append(rec)
    out.sort(key=lambda r: (_int(r.get("floor")), _int(r.get("post_id"))))
    return out


# 逆向自 pc-common/base：sign = md5(params 按 key 排序拼接 + 盐)
PC_SALT = "36770b1f34c9bbf2e7d1a99d2b82fa9e"


def _unwrap_ip(ip_obj):
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return ip_obj.ipv4_mapped
    return ip_obj


def _is_public_ip(ip_obj) -> bool:
    ip = _unwrap_ip(ip_obj)
    if ip.is_multicast or ip.is_unspecified:
        return False
    for net in _METADATA_NETS:
        if ip.version == net.version and ip in net:
            return False
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
        return False
    if ip.version == 4 and ip in _CGNAT_NET:
        return False
    return bool(ip.is_global)


def _host_matches(host: str, allowed_hosts: Iterable[str]) -> bool:
    h = host.lower().rstrip(".")
    for suffix in allowed_hosts:
        s = str(suffix or "").lower().strip().lstrip(".").rstrip(".")
        if not s:
            continue
        if h == s or h.endswith("." + s):
            return True
    return False


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """仅允许白名单域名的公网 http/https 重定向，跨源时剥离敏感认证头。"""

    def __init__(
        self,
        allowed_hosts: Optional[Sequence[str]] = ALLOWED_REDIRECT_HOSTS,
        resolve_dns: bool = True,
    ) -> None:
        super().__init__()
        self.allowed_hosts = tuple(allowed_hosts) if allowed_hosts is not None else None
        self.resolve_dns = bool(resolve_dns)

    @staticmethod
    def _origin(parsed: urllib.parse.SplitResult) -> Tuple[str, str, int]:
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
        if port is None:
            port = 443 if scheme == "https" else 80
        return (scheme, host, port)

    def _validate_target(self, parsed_new: urllib.parse.SplitResult) -> None:
        scheme = (parsed_new.scheme or "").lower()
        if scheme not in ("http", "https"):
            raise urllib.error.URLError("不允许重定向到非 HTTP 协议：%s" % scheme)
        if parsed_new.username or parsed_new.password:
            raise urllib.error.URLError("禁止重定向到携带凭据的地址")
        host = (parsed_new.hostname or "").strip().lower().rstrip(".")
        if not host:
            raise urllib.error.URLError("禁止重定向到空主机名")
        try:
            port = parsed_new.port or (443 if scheme == "https" else 80)
        except ValueError:
            raise urllib.error.URLError("禁止重定向到非法端口")

        if self.allowed_hosts is not None and not _host_matches(host, self.allowed_hosts):
            raise urllib.error.URLError("不允许重定向到非允许域名：%s" % host)

        # 字面量 IP 始终校验公网性；域名在 resolve_dns=True 时解析并校验全部结果 IP
        ips = []
        try:
            ips = [ipaddress.ip_address(host)]
        except ValueError:
            if self.resolve_dns:
                try:
                    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
                except OSError as exc:
                    raise urllib.error.URLError("无法解析重定向域名 %s：%s" % (host, exc)) from exc
                for info in infos:
                    addr = info[4][0]
                    if "%" in addr:
                        addr = addr.split("%", 1)[0]
                    try:
                        ips.append(ipaddress.ip_address(addr))
                    except ValueError:
                        continue
                if not ips:
                    raise urllib.error.URLError("无法解析重定向域名 %s：无有效 IP" % host)

        for ip in ips:
            if not _is_public_ip(ip):
                raise urllib.error.URLError("禁止重定向到内网或保留地址：%s" % ip)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        parsed_old = urllib.parse.urlsplit(req.full_url)
        parsed_new = urllib.parse.urlsplit(resolved)
        self._validate_target(parsed_new)
        new_req = super().redirect_request(req, fp, code, msg, headers, resolved)
        if new_req is None:
            return None
        if self._origin(parsed_old) != self._origin(parsed_new):
            for hdr_dict in (new_req.headers, new_req.unredirected_hdrs):
                for k in list(hdr_dict.keys()):
                    if k.lower() in _SENSITIVE_REDIRECT_HEADERS:
                        del hdr_dict[k]
        return new_req


def _build_http_opener() -> urllib.request.OpenerDirector:
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler(),
        urllib.request.UnknownHandler(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        _SafeRedirectHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


_HTTP_OPENER = _build_http_opener()


def pc_sign(params: Dict[str, str], salt: str = PC_SALT) -> str:
    raw = "".join("%s=%s" % (k, params[k]) for k in sorted(params)) + salt
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def _pc_headers(tid: int, cookie: str = "") -> Dict[str, str]:
    headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "x-requested-with": "XMLHttpRequest",
        "Referer": "https://tieba.baidu.com/p/%d?fr=frs" % tid,
    }
    clean_cookie = re.sub(r"[\r\n\x00]+", "", str(cookie or "")).strip()
    if clean_cookie:
        headers["Cookie"] = clean_cookie
    return headers


def _sleep_or_abort(seconds: float, stop_event=None) -> None:
    wait = max(0.0, float(seconds))
    if stop_event is not None:
        if stop_event.is_set() or (wait > 0 and stop_event.wait(wait)):
            raise ParseError("抓取已中止")
        return
    if wait > 0:
        time.sleep(wait)


def _fetch_json(
    req: urllib.request.Request,
    timeout: float = 20.0,
    retries: int = 2,
    stop_event=None,
) -> dict:
    last_exc: Optional[BaseException] = None
    for attempt in range(max(0, retries) + 1):
        if stop_event is not None and stop_event.is_set():
            raise ParseError("抓取已中止")
        try:
            with _HTTP_OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read(_MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read(4096).decode("utf-8", "replace")
            except Exception:
                pass
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            if 500 <= exc.code < 600 and attempt < retries:
                last_exc = exc
                _sleep_or_abort(0.2 * (attempt + 1), stop_event)
                continue
            if any(m in err_body for m in BLOCK_MARKERS):
                raise ParseError("接口返回 HTTP %d（百度安全验证/被风控），请尝试 --cookie-file" % exc.code) from exc
            raise ParseError("接口请求失败 HTTP %d：%s" % (exc.code, exc.reason)) from exc
        except (
            urllib.error.URLError,
            socket.timeout,
            TimeoutError,
            http.client.HTTPException,
            OSError,
        ) as exc:
            msg = str(exc)
            if any(
                marker in msg
                for marker in (
                    "非 HTTP 协议",
                    "unknown url type",
                    "不允许重定向",
                    "禁止重定向",
                    "无法解析重定向域名",
                )
            ):
                raise ParseError("接口重定向被安全策略拒绝：%s" % exc) from exc
            last_exc = exc
            if attempt < retries:
                _sleep_or_abort(0.2 * (attempt + 1), stop_event)
                continue
            raise ParseError("接口网络请求失败：%s" % exc) from exc

        if len(raw) > _MAX_RESPONSE_BYTES:
            raise ParseError("接口响应体积超过 16MB 上限")

        body = raw.decode("utf-8", "replace")
        try:
            data = json.loads(body)
        except ValueError as exc:
            if any(m in body for m in BLOCK_MARKERS):
                raise ParseError(
                    "接口返回百度安全验证页（未登录 / 被风控），请用 --cookie-file 带登录态或改用 --html 导入"
                ) from exc
            raise ParseError("接口返回非 JSON 数据：%s（前 200 字：%s）" % (exc, body[:200])) from exc
        if not isinstance(data, dict):
            raise ParseError("接口返回的 JSON 不是对象")
        return data

    raise ParseError("接口网络请求失败：%s" % last_exc)


def pc_sync_tbs(tid: int, cookie: str = "", timeout: float = 15.0, stop_event=None) -> str:
    """取 tbs（每次请求前都必须刷新，过期会 110001）。"""
    params = {"subapp_type": "pc", "_client_type": "20"}
    params["sign"] = pc_sign(params)
    url = "https://tieba.baidu.com/c/s/pc/sync?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=_pc_headers(tid, cookie))
    data = _fetch_json(req, timeout=timeout, stop_event=stop_event)
    tbs = ((data.get("data") or {}).get("anti") or {}).get("tbs")
    if not tbs:
        raise ParseError("拿不到 tbs：%s" % json.dumps(data, ensure_ascii=False)[:200])
    return str(tbs)


def pc_page(tid: int, pn: int, tbs: str, cookie: str = "", r: int = 1,
            timeout: float = 20.0, stop_event=None) -> dict:
    """POST /c/f/pb/page_pc —— 网页端帖子接口。r=1 为倒序（新→旧），r=2 为正序。"""
    params = {
        "pn": str(pn), "lz": "0", "r": str(r), "mark_type": "0", "back": "0",
        "fr": "frs", "kz": str(tid), "session_request_times": "1",
        "tbs": tbs, "subapp_type": "pc", "_client_type": "20",
    }
    params["sign"] = pc_sign(params)
    body = urllib.parse.urlencode(params).encode("utf-8")
    headers = _pc_headers(tid, cookie)
    headers["Content-Type"] = "application/x-www-form-urlencoded;charset=UTF-8"
    req = urllib.request.Request("https://tieba.baidu.com/c/f/pb/page_pc", data=body, headers=headers)
    return _fetch_json(req, timeout=timeout, stop_event=stop_event)


def _content_text(content) -> str:
    """接口的 content 是分段数组：0 文本 / 1 链接 / 2 表情 / 3 图片 / 4 @人 / 9 号码 / 10 语音 / 18 话题。"""
    if isinstance(content, str):
        return _clean_content(content)
    if not isinstance(content, list):
        return ""
    parts: List[str] = []
    for seg in content:
        if isinstance(seg, str):
            parts.append(seg)
            continue
        if not isinstance(seg, dict):
            continue
        seg_type = _int(seg.get("type"), -1)
        if seg_type in (0, 4, 9, 18):
            parts.append(str(seg.get("text") or ""))
        elif seg_type == 1:
            parts.append(str(seg.get("text") or seg.get("link") or ""))
        elif seg_type == 2:
            parts.append(str(seg.get("c") or ""))
        elif seg_type == 3:
            parts.append("[图片]")
        elif seg_type == 10:
            parts.append("[语音]")
    return "".join(parts).strip()


def _fmt_time(ts) -> str:
    if not ts or isinstance(ts, bool):
        return ""
    try:
        val = int(ts)
    except (TypeError, ValueError):
        try:
            val = int(str(ts).strip())
        except (TypeError, ValueError):
            return ""
    if val <= 0:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(val))
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _error_code(payload: dict) -> int:
    raw = payload.get("error_code")
    if raw is None or raw == "":
        return 0
    return _int(raw, -1)


def fetch_pc_api(
    tid: int,
    cookie: str = "",
    pages: Optional[str] = None,
    delay: float = 0.5,
    log=None,
    stop_event=None,
    *,
    max_pages: Optional[int] = None,
) -> List[dict]:
    """走网页端 /c/f/pb/page_pc 翻楼层。

    实测 r=1（倒序）匿名就能翻到底；r=2（正序）匿名只给第 1 页，
    页面上那句「登录后查看全部评论内容」就是 r=2 的分页门槛。
    带 BDUSS（--cookie-file）更稳，也能补回被截断的页。
    """
    if stop_event is not None and stop_event.is_set():
        raise ParseError("抓取已中止")

    def _call_sync() -> str:
        if stop_event is not None:
            return pc_sync_tbs(tid, cookie, stop_event=stop_event)
        return pc_sync_tbs(tid, cookie)

    def _call_page(pn: int, tbs_val: str) -> dict:
        if stop_event is not None:
            return pc_page(tid, pn, tbs_val, cookie, stop_event=stop_event)
        return pc_page(tid, pn, tbs_val, cookie)

    try:
        tbs = _call_sync()
        first = _call_page(1, tbs)
        first_code = _error_code(first)
        if first_code == 110001:
            tbs = _call_sync()
            first = _call_page(1, tbs)
            first_code = _error_code(first)
    except ParseError:
        raise
    except (
        urllib.error.URLError,
        socket.timeout,
        TimeoutError,
        http.client.HTTPException,
        OSError,
        ValueError,
    ) as exc:
        raise ParseError("接口网络请求失败：%s" % exc) from exc

    if first_code != 0:
        raise ParseError("接口报错 %s：%s" % (first.get("error_code"), first.get("error_msg")))

    page_info = first.get("page")
    total_pages = _int(page_info.get("total_page")) if isinstance(page_info, dict) else 0
    if total_pages <= 0:
        raise ParseError("接口缺少有效总页数，无法确认采集范围")
    wanted = parse_pages_spec(pages, total_if_unknown=total_pages, max_pages=max_pages)
    if not wanted:
        raise ParseError("指定范围没有可采集的页面（共 %d 页）" % total_pages)
    coverage = {
        "mode": "range" if pages else "full",
        "pages": pages or "",
        "total_pages": total_pages,
        "successful_pages": [],
        "empty_pages": [],
        "failed_pages": [],
    }
    first_thread = first.get("thread") or {}
    if not isinstance(first_thread, dict) or any(_int(first_thread.get(k)) not in (0, tid) for k in ("id", "tid")):
        raise ParseError("首页帖子信息异常或原帖 tid 与请求不一致")
    author = first_thread.get("author")
    op_id = _int(author.get("id")) if isinstance(author, dict) else 0
    users: Dict[int, dict] = {}
    records: List[dict] = []

    def absorb(payload: dict, pn: int) -> int:
        info = payload.get("page") or {}
        thread = payload.get("thread") or {}
        if not isinstance(info, dict) or not isinstance(thread, dict):
            raise ParseError("第 %d 页分页或帖子信息异常" % pn)
        if "total_page" in info and _int(info["total_page"]) != total_pages:
            raise ParseError("第 %d 页总页数发生变化，请重新采集" % pn)
        for key in ("current_page", "cur_page"):
            if key in info and _int(info[key]) != pn:
                raise ParseError("接口返回的页码与请求的第 %d 页不一致" % pn)
        if any(_int(thread.get(k)) not in (0, tid) for k in ("id", "tid")):
            raise ParseError("第 %d 页原帖 tid 与请求不一致" % pn)
        posts = payload.get("post_list") or []
        if not isinstance(posts, list) or not all(isinstance(p, dict) for p in posts):
            raise ParseError("第 %d 页回复格式异常" % pn)
        for u in payload.get("user_list") or []:
            if not isinstance(u, dict):
                raise ParseError("第 %d 页用户信息格式异常" % pn)
            uid = _int(u.get("id"))
            if uid:
                users[uid] = {
                    "name": (u.get("name") or "").strip(),
                    "name_show": (u.get("name_show") or "").strip(),
                    "portrait": (u.get("portrait") or "").split("?")[0],
                }
        n = 0
        for post in posts:
            if _int(post.get("tid")) not in (0, tid):
                raise ParseError("第 %d 页含其他帖子的回复" % pn)
            uid = _int(post.get("author_id"))
            u = users.get(uid) or {}
            records.append({
                "floor": _int(post.get("floor")) or None,
                "user_id": uid,
                "user_name": u.get("name") or "",
                "nickname": u.get("name_show") or u.get("name") or "",
                "portrait": u.get("portrait") or "",
                "date": _fmt_time(post.get("time")),
                "content": _content_text(post.get("content")),
                "tid": tid,
                "post_id": _int(post.get("id")),
                "src": "pc:pn%d" % pn,
                "_is_op": bool(op_id and uid == op_id),
            })
            n += 1
        coverage["successful_pages" if n else "empty_pages"].append(pn)
        return n

    if 1 in wanted:  # 第 1 页无论如何都要请求（拿 total_page / 楼主 ID），但只有用户要了才计入
        absorb(first, 1)
    if log:
        log("第 1/%d 页 → %d 条" % (total_pages, len(records)))

    failed = coverage["failed_pages"]
    for pn in wanted:
        if stop_event is not None and stop_event.is_set():
            raise ParseError("抓取已中止")
        if pn == 1 or pn > total_pages:
            continue
        try:
            payload = _call_page(pn, tbs)
            code = _error_code(payload)
            if code == 110001:  # tbs 过期，换一个重试
                tbs = _call_sync()
                payload = _call_page(pn, tbs)
                code = _error_code(payload)
        except ParseError as exc:
            if stop_event is not None and stop_event.is_set():
                raise
            failed.append(pn)
            if log:
                log("第 %d 页失败：%s" % (pn, exc))
            continue
        except (
            urllib.error.URLError,
            socket.timeout,
            TimeoutError,
            http.client.HTTPException,
            OSError,
            ValueError,
            KeyError,
        ) as exc:
            failed.append(pn)
            if log:
                log("第 %d 页失败：%s" % (pn, exc))
            continue
        if code != 0:
            failed.append(pn)
            if log:
                log("第 %d 页接口报错 %s：%s" % (pn, payload.get("error_code"), payload.get("error_msg")))
            continue
        got = absorb(payload, pn)
        if log and (pn % 5 == 0 or got == 0):
            log("第 %d/%d 页 → 累计 %d 条" % (pn, total_pages, len(records)))
        _sleep_or_abort(delay, stop_event)

    if log:
        log(collection_summary(coverage))
    if not records:
        raise ParseError("接口一条回复都没返回，暂停开奖：" + collection_summary(coverage))

    # 标记楼主：楼主本人发的所有楼层，含 1 楼正文
    op_ids = {op_id} if op_id else set()
    for rec in records:
        if rec.get("floor") == 1:
            rec["_is_op"] = True
            if rec.get("user_id"):
                op_ids.add(rec["user_id"])
    if op_ids:
        for rec in records:
            if rec.get("user_id") in op_ids:
                rec["_is_op"] = True
    replies = dedupe_records(records)
    # 元数据随第一条回复落盘，collect 后单独移动 JSONL 仍能核对覆盖范围。
    replies[0]["_collection"] = coverage
    collection_info(replies)
    return replies


def page_ranges(numbers: Sequence[int]) -> str:
    """按页码顺序压缩连续区间，保留离散页。"""
    if not isinstance(numbers, Sequence):
        return ""
    ranges = []
    start = end = None
    for number in numbers:
        if type(number) is not int or number < 1:
            return ""
        if start is not None and number != end + 1:
            ranges.append(str(start) if start == end else "%d-%d" % (start, end))
            start = None
        if start is None:
            start = number
        end = number
    if start is not None:
        ranges.append(str(start) if start == end else "%d-%d" % (start, end))
    return ",".join(ranges)


def collection_summary(coverage: dict) -> str:
    if not isinstance(coverage, dict):
        return "采集记录格式异常，请核对原始快照"
    if coverage.get("mode") not in ("full", "range"):
        return "本地快照，无法核实原帖分页覆盖范围"
    successful = coverage.get("successful_pages", [])
    if not isinstance(successful, list):
        return "采集页码格式异常，请核对原始快照"
    scope = "全量" if coverage["mode"] == "full" else "指定范围 %s" % coverage.get("pages")
    if coverage["mode"] == "range":
        scope += "，实际页码 %s" % (page_ranges(successful) or "无")
    return "%s（原帖共 %d 页，成功 %d 页，异常空页 %s，抓取失败页 %s）" % (
        scope, _int(coverage.get("total_pages")), len(successful),
        coverage.get("empty_pages") or "无", coverage.get("failed_pages") or "无",
    )


def collection_info(replies: Sequence[dict]) -> dict:
    """重新核对采集声明、请求范围和去重后每页实际留下的回复。"""
    declarations = [r["_collection"] for r in replies if "_collection" in r]
    if not declarations:
        return {"mode": "snapshot"}
    info = declarations[0]
    if len(declarations) != 1 or not isinstance(info, dict):
        raise ParseError("快照中的采集记录格式异常")
    pages = info.get("pages")
    total = info.get("total_pages")
    if (type(total) is not int or total <= 0 or not isinstance(pages, str)
            or info.get("mode") != ("range" if pages else "full")):
        raise ParseError("快照中的采集范围或总页数异常")
    for key in ("successful_pages", "empty_pages", "failed_pages"):
        if not isinstance(info.get(key), list) or any(type(n) is not int or n < 1 for n in info[key]):
            raise ParseError("采集记录 %s 格式异常" % key)
    if info["empty_pages"] or info["failed_pages"]:
        raise ParseError("采集不完整，暂停开奖：" + collection_summary(info))
    expected = parse_pages_spec(pages, total, max_pages=len(replies))
    actual = {r.get("src") for r in replies if isinstance(r.get("src"), str)}
    if (not expected or expected != info["successful_pages"]
            or actual != {"pc:pn%d" % n for n in expected}
            or any(not isinstance(r.get("src"), str) for r in replies)):
        raise ParseError("采集不完整，快照中的实际页码与约定范围不一致")
    return info


def parse_pages_spec(
    spec: Optional[str], total_if_unknown: int = 1, *, max_pages: Optional[int] = None
) -> List[int]:
    upper = max(1, _int(total_if_unknown, 1))
    if spec is None or spec == "":
        if max_pages is not None and upper > max_pages:
            raise ParseError("全量共 %d 页，超过 %d 页上限，请指定范围" % (upper, max_pages))
        return list(range(1, upper + 1))
    raw = str(spec).strip()
    if not raw:
        raise ParseError("--pages 格式无效：%r（示例：1-10 或 1,3,5-8）" % (spec,))
    pages = set()
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            raise ParseError("--pages 包含空项：%r" % (spec,))
        if "-" in chunk:
            parts = chunk.split("-")
            if len(parts) != 2:
                raise ParseError("--pages 区间格式无效：%r" % (chunk,))
            a, b = parts[0].strip(), parts[1].strip()
            if not (a.isascii() and a.isdigit() and b.isascii() and b.isdigit()):
                raise ParseError("--pages 区间必须为正整数：%r" % (chunk,))
            lo, hi = int(a), int(b)
            if lo <= 0 or hi <= 0:
                raise ParseError("--pages 页码必须大于 0：%r" % (chunk,))
            if lo > hi:
                raise ParseError("--pages 区间起止倒置：%r（%d > %d）" % (chunk, lo, hi))
            hi = min(hi, upper)
            if lo <= hi:
                if max_pages is not None and hi - lo + 1 > max_pages:
                    raise ParseError("指定范围超过 %d 页上限" % max_pages)
                pages.update(range(lo, hi + 1))
        else:
            if not (chunk.isascii() and chunk.isdigit()):
                raise ParseError("--pages 页码必须为正整数：%r" % (chunk,))
            num = int(chunk)
            if num <= 0:
                raise ParseError("--pages 页码必须大于 0：%r" % (chunk,))
            if num <= upper:
                pages.add(num)
        if max_pages is not None and len(pages) > max_pages:
            raise ParseError("指定范围超过 %d 页上限" % max_pages)
    return sorted(pages)


@contextlib.contextmanager
def _atomic_open_text(
    path: str,
    *,
    encoding: str = "utf-8",
    newline: str = "",
    default_suffix: str = ".tmp",
):
    """在目标目录创建临时文本文件，正常退出时 fsync 并 os.replace 原子落盘。"""
    target = os.path.abspath(str(path))
    parent = os.path.dirname(target) or "."
    os.makedirs(parent, exist_ok=True)
    _, ext = os.path.splitext(target)
    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding=encoding,
            newline=newline,
            dir=parent,
            prefix=".tmp_",
            suffix=ext or default_suffix,
            delete=False,
        ) as fh:
            tmp_path = fh.name
            yield fh
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def atomic_write_text(
    path,
    text: str,
    *,
    encoding: str = "utf-8",
    newline: str = "",
    default_suffix: str = ".tmp",
) -> None:
    """原子写出文本文件（供 lottery / report / tieba_parse 共用）。"""
    with _atomic_open_text(
        str(path), encoding=encoding, newline=newline, default_suffix=default_suffix
    ) as fh:
        fh.write(text)


def jsonl_line(record: dict) -> str:
    return json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"


def write_jsonl(records: Iterable[dict], path: str) -> int:
    count = 0
    with _atomic_open_text(path, encoding="utf-8", newline="\n", default_suffix=".jsonl") as fh:
        for rec in records:
            fh.write(jsonl_line(rec))
            count += 1
    return count


def read_jsonl(
    path: str,
    *,
    max_bytes: int = MAX_JSONL_BYTES,
    max_lines: int = MAX_JSONL_LINES,
) -> List[dict]:
    out: List[dict] = []
    byte_cap = max(1, int(max_bytes)) if max_bytes else 0
    line_cap = max(1, int(max_lines)) if max_lines else 0
    seen_bytes = 0
    try:
        with open(path, "rb") as fh:
            if byte_cap:
                try:
                    st = os.fstat(fh.fileno())
                    if st.st_size > byte_cap:
                        raise ParseError(
                            "%s 体积超过上限（%d MB）" % (path, max(1, byte_cap // (1024 * 1024)))
                        )
                except OSError:
                    pass
            for lineno, raw_bytes in enumerate(fh, start=1):
                if line_cap and lineno > line_cap:
                    raise ParseError("%s 行数超过 %d 上限" % (path, line_cap))
                seen_bytes += len(raw_bytes)
                if byte_cap and seen_bytes > byte_cap:
                    raise ParseError(
                        "%s 体积超过上限（%d MB）" % (path, max(1, byte_cap // (1024 * 1024)))
                    )
                try:
                    raw_line = raw_bytes.decode("utf-8-sig" if lineno == 1 else "utf-8")
                except UnicodeDecodeError as exc:
                    raise ParseError("%s 第 %d 行 UTF-8 解码失败：%s" % (path, lineno, exc)) from exc
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError as exc:
                    raise ParseError("%s 第 %d 行 JSON 解析失败：%s" % (path, lineno, exc)) from exc
                if not isinstance(obj, dict):
                    raise ParseError("%s 第 %d 行不是 JSON 对象" % (path, lineno))
                out.append(obj)
    except OSError as exc:
        raise ParseError("读取 %s 失败：%s" % (path, exc)) from exc
    return out
