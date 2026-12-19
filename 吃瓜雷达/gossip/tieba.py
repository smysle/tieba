#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""贴吧接口客户端：只看帖子，不做登录态以外的任何操作。

接口细节沿用本项目 `docs/tieba-api.md` 的逆向结论：
  sign = md5(按 key 排序拼接 + PC 盐)
  page_pc: r=1 倒序可匿名翻到底，r=2 正序匿名只给第一页
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections import Counter
from html import unescape
from typing import Dict, Iterator, List, Optional, Tuple

from . import util

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
PC_SALT = "36770b1f34c9bbf2e7d1a99d2b82fa9e"
BASE = "https://tieba.baidu.com"
CLIENT_BASE = "https://c.tieba.baidu.com"
PROTO_BASE = "https://tiebac.baidu.com"
CLIENT_SALT = "tiebaclient!!!"
CLIENT_UA = "bdtb for Android 12.50.1.1"
USERPOST_PROTO_CMD = 303002
USERPOST_REPLY_VERSION = "8"
USERPOST_THREAD_VERSION = "22.15.1.0"
PROTO_BOUNDARY = "-*endfield-"
ALLOWED_HOSTS = ("tieba.baidu.com", "c.tieba.baidu.com", "tiebac.baidu.com", "baidu.com")
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
PB_MAX_FIELDS = 200000
BLOCK_MARKERS = ("百度安全验证", "wappass.baidu.com", "请开启JavaScript并刷新此页面")
HIDDEN_ERROR_CODES = frozenset({220034, 300001, 220013, 199901, 240001})
HIDDEN_KEYWORDS = ("隐藏", "隐私", "权限", "可见", "屏蔽", "禁止查看", "hide", "private", "privacy")

_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][^>]{0,400}>")
_BDUSS_RE = re.compile(r"(?:^|;\s*)BDUSS=([^;\r\n]+)", re.IGNORECASE)


class TiebaError(RuntimeError):
    """抓取失败，带人话提示。"""


def sign_params(params: Dict[str, str], salt: str = PC_SALT) -> str:
    raw = "".join("%s=%s" % (k, params[k]) for k in sorted(params)) + salt
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def build_pc_sync_url() -> str:
    """构造贴吧 PC 端 tbs 同步接口的签名 URL。"""
    params = {"subapp_type": "pc", "_client_type": "20"}
    params["sign"] = sign_params(params)
    return BASE + "/c/s/pc/sync?" + urllib.parse.urlencode(params)


def is_hidden_error(code: int, msg: str = "") -> bool:
    """判定贴吧接口错误码或错误文案是否表示用户隐私/隐藏限制。"""
    err_code = util.safe_int(code, 0)
    err_msg = str(msg or "").strip().lower()
    return err_code in HIDDEN_ERROR_CODES or any(w in err_msg for w in HIDDEN_KEYWORDS)


def sign_client_params(params: Dict[str, str], salt: str = CLIENT_SALT) -> str:
    """Android 客户端签名：按 key 排序拼接 k=v + salt 取大写 MD5。"""
    items = [(str(k), "" if v is None else str(v)) for k, v in params.items() if str(k) != "sign"]
    items.sort(key=lambda kv: kv[0])
    raw = "".join("%s=%s" % (k, v) for k, v in items) + salt
    return hashlib.md5(raw.encode("utf-8")).hexdigest().upper()


def extract_bduss(cookie: str) -> str:
    """从 Cookie 字符串中提取 BDUSS 值（无则返回空串）。"""
    cleaned = util.normalize_cookie(cookie)
    if not cleaned:
        return ""
    match = _BDUSS_RE.search(cleaned)
    return match.group(1).strip() if match else ""


# ----------------------------------------------------------- Protobuf 工具
def _pb_varint(n: int) -> bytes:
    if n < 0:
        n &= (1 << 64) - 1
    out = bytearray()
    while True:
        chunk = n & 0x7F
        n >>= 7
        out.append((chunk | 0x80) if n else chunk)
        if not n:
            break
    return bytes(out)


def _pb_signed_int(val: int) -> int:
    """将 Protobuf 64 位无符号 varint 按补码还原为有符号整数。"""
    iv = int(val)
    return iv - (1 << 64) if iv >= (1 << 63) else iv


def _pb_int(field: int, value: int) -> bytes:
    return (_pb_varint((field << 3) | 0) + _pb_varint(value)) if value else b""


def _pb_bytes(field: int, data: bytes) -> bytes:
    return (_pb_varint((field << 3) | 2) + _pb_varint(len(data)) + data) if data else b""


def _pb_str(field: int, text: str) -> bytes:
    return _pb_bytes(field, text.encode("utf-8")) if text else b""


def _pb_read_varint(buf: bytes, pos: int, end: int) -> Tuple[int, int]:
    val = 0
    shift = 0
    while pos < end and shift < 70:
        byte = buf[pos]
        pos += 1
        val |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return val, pos
        shift += 7
    raise ValueError("Protobuf varint 数据截断或损坏")


def _pb_iter(buf: bytes, max_fields: int = PB_MAX_FIELDS) -> Iterator[Tuple[int, int, object]]:
    """惰性安全解析 Protobuf 字段流，防截断、非法 wire_type 与畸形密集载荷 OOM。"""
    pos = 0
    end = len(buf)
    count = 0
    limit = max(1, int(max_fields)) if max_fields else 0
    while pos < end:
        count += 1
        if limit and count > limit:
            raise ValueError("Protobuf 字段数超过上限（%d）" % limit)
        tag, pos = _pb_read_varint(buf, pos, end)
        field_no = tag >> 3
        wire_type = tag & 0x7
        if field_no <= 0:
            raise ValueError("Protobuf 字段号非法")
        if wire_type == 0:
            val, pos = _pb_read_varint(buf, pos, end)
            yield field_no, wire_type, val
        elif wire_type == 2:
            length, pos = _pb_read_varint(buf, pos, end)
            if length < 0 or pos + length > end:
                raise ValueError("Protobuf 长度字段越界")
            yield field_no, wire_type, buf[pos:pos + length]
            pos += length
        elif wire_type == 1:
            if pos + 8 > end:
                raise ValueError("Protobuf fixed64 越界")
            yield field_no, wire_type, buf[pos:pos + 8]
            pos += 8
        elif wire_type == 5:
            if pos + 4 > end:
                raise ValueError("Protobuf fixed32 越界")
            yield field_no, wire_type, buf[pos:pos + 4]
            pos += 4
        else:
            raise ValueError("不支持的 Protobuf wire_type=%d" % wire_type)


def maybe_gunzip(raw: bytes, max_bytes: int = MAX_RESPONSE_BYTES) -> bytes:
    """若载荷以 gzip 魔数开头则受限解压（防 gzip 炸弹 OOM，坏流转 ValueError）。"""
    if len(raw) >= 2 and raw[:2] == b"\x1f\x8b":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                return util.read_limited(gz, max_bytes)
        except (OSError, EOFError, zlib.error) as exc:
            raise ValueError("gzip 响应解压失败：%s" % exc)
    return raw


def build_userpost_proto_request(
    uid: int,
    is_thread: bool,
    pn: int = 1,
    rn: int = 15,
    bduss: str = "",
) -> Tuple[str, bytes, Dict[str, str]]:
    """构造贴吧客户端 UserPostReqIdl（cmd=303002）Protobuf multipart 请求。"""
    ver = USERPOST_THREAD_VERSION if is_thread else USERPOST_REPLY_VERSION
    common = _pb_str(2, ver) + _pb_str(10, bduss)
    data_req = (
        _pb_int(1, int(uid))
        + _pb_int(2, int(rn))
        + (_pb_int(4, 1) if is_thread else b"")
        + _pb_int(5, 1)  # need_content=1
        + _pb_int(26, int(pn))
        + _pb_bytes(27, common)
        + (_pb_int(33, 1) if is_thread else b"")  # is_view_card=1
    )
    payload = _pb_bytes(1, data_req)
    boundary_b = PROTO_BOUNDARY.encode("ascii")
    body = (
        b"--" + boundary_b + b"\r\n"
        b'Content-Disposition: form-data; name="data"; filename="file"\r\n\r\n'
        + payload
        + b"\r\n--" + boundary_b + b"--\r\n"
    )
    headers = {
        "User-Agent": CLIENT_UA,
        "x_bd_data_type": "protobuf",
        "Accept-Encoding": "gzip",
        "Content-Type": "multipart/form-data; boundary=" + PROTO_BOUNDARY,
    }
    url = "%s/c/u/feed/userpost?cmd=%d" % (PROTO_BASE, USERPOST_PROTO_CMD)
    return url, body, headers


def _pb_parse_content_seg(raw: bytes) -> dict:
    """解析 PostInfoContent.Abstract 或 PbContent 分段为统一 dict。"""
    seg: Dict[str, object] = {"type": 0, "text": "", "link": "", "c": "", "src": "", "un": ""}
    for fn, wt, val in _pb_iter(raw):
        if fn == 1 and wt == 0:
            seg["type"] = int(val)
        elif fn == 2 and wt == 2:
            seg["text"] = val.decode("utf-8", "replace")
        elif fn == 3 and wt == 2:
            seg["link"] = val.decode("utf-8", "replace")
        elif fn == 4 and wt == 2:
            seg["src"] = val.decode("utf-8", "replace")
        elif fn == 5 and wt == 2:
            seg["un"] = val.decode("utf-8", "replace")
        elif fn == 11 and wt == 2:
            seg["c"] = val.decode("utf-8", "replace")
    if seg["src"] and seg["type"] == 0 and not seg["text"]:
        seg["type"] = 3
    return seg


def _pb_parse_post_info_item(raw: bytes, is_thread: bool) -> dict:
    entry: Dict[str, object] = {
        "forum_id": 0,
        "thread_id": "",
        "post_id": "",
        "create_time": 0,
        "forum_name": "",
        "title": "",
        "user_name": "",
        "user_id": 0,
        "user_portrait": "",
        "name_show": "",
        "reply_num": 0,
        "agree_num": 0,
        "is_thread": 1 if is_thread else 0,
        "content": [],
        "first_post_content": [],
    }
    content_list: List[dict] = []
    first_segs: List[dict] = []
    for fn, wt, val in _pb_iter(raw):
        if fn == 1 and wt == 0:
            entry["forum_id"] = int(val)
        elif fn == 2 and wt == 0:
            entry["thread_id"] = str(int(val))
        elif fn == 3 and wt == 0:
            entry["post_id"] = str(int(val))
        elif fn == 4 and wt == 0:
            entry["is_thread"] = int(val)
        elif fn == 5 and wt == 0:
            entry["create_time"] = int(val)
        elif fn == 6 and wt == 2:
            entry["forum_name"] = val.decode("utf-8", "replace")
        elif fn == 7 and wt == 2:
            entry["title"] = val.decode("utf-8", "replace")
        elif fn == 8 and wt == 2:
            sub_segs: List[dict] = []
            sub_ts = 0
            sub_type = 0
            sub_pid = 0
            for sfn, swt, sval in _pb_iter(val):
                if sfn == 1 and swt == 2:
                    sub_segs.append(_pb_parse_content_seg(sval))
                elif sfn == 2 and swt == 0:
                    sub_ts = int(sval)
                elif sfn == 3 and swt == 0:
                    sub_type = int(sval)
                elif sfn == 4 and swt == 0:
                    sub_pid = int(sval)
            content_list.append({
                "post_content": sub_segs,
                "create_time": sub_ts,
                "post_type": sub_type,
                "post_id": str(sub_pid) if sub_pid else "",
            })
        elif fn == 10 and wt == 2:
            entry["user_name"] = val.decode("utf-8", "replace")
        elif fn == 17 and wt == 0:
            entry["reply_num"] = int(val)
        elif fn == 18 and wt == 0:
            entry["user_id"] = int(val)
        elif fn == 19 and wt == 2:
            entry["user_portrait"] = val.decode("utf-8", "replace")
        elif fn == 35 and wt == 2:
            entry["name_show"] = val.decode("utf-8", "replace")
        elif fn == 40 and wt == 2:
            for afn, awt, aval in _pb_iter(val):
                if afn == 1 and awt == 0:
                    entry["agree_num"] = _pb_signed_int(aval)
        elif fn == 49 and wt == 2:
            first_segs.append(_pb_parse_content_seg(val))
    entry["content"] = content_list
    entry["first_post_content"] = first_segs
    return entry


def parse_userpost_proto_response(
    raw: bytes,
    *,
    is_thread: bool = False,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> dict:
    """解析 UserPostResIdl Protobuf（兼容 JSON 响应与 gzip 压缩）为统一 dict。"""
    data_bytes = maybe_gunzip(raw, max_bytes=max_bytes)
    stripped = data_bytes.lstrip()
    if not stripped:
        raise ValueError("动态响应为空")
    if stripped[:1] == b"{":
        parsed = json.loads(data_bytes.decode("utf-8", "replace"))
        if not isinstance(parsed, dict):
            raise ValueError("接口返回非 JSON 对象")
        return parsed
    if stripped[:1] == b"<":
        if any(m in stripped[:8192].decode("utf-8", "replace") for m in BLOCK_MARKERS):
            raise TiebaError("被百度安全验证拦了，换个网络或带 BDUSS cookie")
    elif any(m in stripped[:256].decode("utf-8", "replace") for m in BLOCK_MARKERS):
        raise TiebaError("被百度安全验证拦了，换个网络或带 BDUSS cookie")
    err_no = 0
    err_msg = ""
    hide_post = 0
    mask_type = 0
    post_list: List[dict] = []
    try:
        for fn, wt, val in _pb_iter(data_bytes):
            if fn == 1 and wt == 2:
                for efn, ewt, ev in _pb_iter(val):
                    if efn == 1 and ewt == 0:
                        err_no = _pb_signed_int(ev)
                    elif efn == 2 and ewt == 2:
                        err_msg = ev.decode("utf-8", "replace")
            elif fn == 2 and wt == 2:
                for dfn, dwt, dv in _pb_iter(val):
                    if dfn == 1 and dwt == 2:
                        post_list.append(_pb_parse_post_info_item(dv, is_thread=is_thread))
                    elif dfn == 2 and dwt == 0:
                        hide_post = int(dv)
                    elif dfn == 6 and dwt == 0:
                        mask_type = int(dv)
    except ValueError:
        if any(m in stripped[:8192].decode("utf-8", "replace") for m in BLOCK_MARKERS):
            raise TiebaError("被百度安全验证拦了，换个网络或带 BDUSS cookie")
        raise
    return {
        "error_code": err_no,
        "error_msg": err_msg,
        "hide_post": "1" if (hide_post or (mask_type in (2, 3) and not post_list)) else "0",
        "mask_type": mask_type,
        "post_list": post_list,
    }


_REPLY_PREFIX_RE = re.compile(
    r"^回复(?:\s+@?|@)\s*([^:：\r\n]{1,40}?)\s*[:：]\s*(.*)$",
    re.DOTALL,
)


def split_reply_prefix(text: str) -> Tuple[str, str]:
    """分离楼中楼的被回复人和正文，保留正文内部冒号。"""
    raw = str(text or "").strip()
    match = _REPLY_PREFIX_RE.match(raw)
    if not match or not match.group(1).strip():
        return "", raw
    return match.group(1).strip(), match.group(2).strip()


def clean_html(text) -> str:
    """清理贴吧接口文本中的 <br>/HTML 标签并还原 HTML 实体。"""
    s = str(text or "")
    s = _BR_RE.sub("\n", s)
    s = _HTML_TAG_RE.sub("", s)
    return unescape(s).strip()


_clean = clean_html


def _segment_text(seg: dict) -> str:
    kind = util.safe_int(seg.get("type"), -1)
    if kind == 4:
        return str(seg.get("text") or seg.get("un") or "")
    if kind in (0, 18):
        return str(seg.get("text") or "")
    if kind == 1:
        return str(seg.get("text") or seg.get("link") or "")
    if kind == 2:
        return str(seg.get("c") or seg.get("text") or "")
    if kind == 3:
        return "[图片]"
    if kind == 5:
        return "[视频]"
    if kind == 10:
        return "[语音]"
    if "type" not in seg:
        return str(seg.get("text") or seg.get("c") or "")
    return ""


def _content_text(content) -> str:
    if isinstance(content, str):
        return clean_html(content)
    if not isinstance(content, list):
        return ""
    parts: List[str] = []
    for seg in content:
        if isinstance(seg, str):
            parts.append(seg)
            continue
        if isinstance(seg, dict):
            parts.append(_segment_text(seg))
    return clean_html("".join(parts))


def flatten_content(content) -> str:
    """解析贴吧嵌套 content（兼容字符串、段列表与 post_content 包装层）。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return clean_html(content)
    if isinstance(content, dict):
        if "post_content" in content:
            return flatten_content(content.get("post_content"))
        if "content" in content:
            return flatten_content(content.get("content"))
        return clean_html(_segment_text(content))
    if isinstance(content, list):
        if any(isinstance(seg, dict) and "post_content" in seg for seg in content):
            parts = [flatten_content(seg) for seg in content]
            return " / ".join(p for p in parts if p)
        return _content_text(content)
    return clean_html(str(content))


def parse_user_list(user_list) -> Dict[int, dict]:
    """将贴吧接口的 user_list 列表解析为按 uid 索引的规范化字典。"""
    users: Dict[int, dict] = {}
    for user in user_list or []:
        if not isinstance(user, dict):
            continue
        uid = util.safe_int(user.get("id"), 0)
        if uid > 0:
            users[uid] = {
                "name": str(user.get("name") or "").strip(),
                "name_show": str(user.get("name_show") or "").strip(),
                "ip_address": str(user.get("ip_address") or "").strip(),
                "portrait": str(user.get("portrait") or "").strip(),
                "tieba_uid": str(user.get("tieba_uid") or "").strip(),
            }
    return users


def _content_media(content) -> list:
    """把 content 里的图片段解析成可下载的 media 列表。"""
    media = []
    if not isinstance(content, list):
        return media
    for seg in content:
        if not isinstance(seg, dict) or util.safe_int(seg.get("type"), -1) != 3:
            continue
        url = seg.get("origin_src") or seg.get("big_cdn_src") or seg.get("cdn_src") or ""
        if not url:
            continue
        size = str(seg.get("bsize") or "")
        width = height = 0
        if "," in size:
            try:
                width, height = [int(x) for x in size.split(",")[:2]]
            except ValueError:
                width = height = 0
        media.append({
            "pic_id": str(seg.get("pic_id") or ""),
            "url": url,
            "origin_url": seg.get("origin_src") or "",
            "width": width,
            "height": height,
            "is_long": bool(seg.get("is_long_pic")),
        })
    return media


def _count_images(content) -> int:
    if not isinstance(content, list):
        return 0
    return sum(1 for seg in content
               if isinstance(seg, dict) and util.safe_int(seg.get("type"), -1) == 3)


def fmt_time(ts) -> str:
    return util.fmt_ts(ts, "%Y-%m-%d %H:%M")


class TiebaClient:
    def __init__(
        self,
        cookie: str = "",
        timeout: float = 20.0,
        delay: float = 0.35,
        log=None,
        stop_event: Optional[threading.Event] = None,
        tbs_cache: Optional[dict] = None,
        tbs_lock: Optional[threading.Lock] = None,
    ) -> None:
        self.cookie = util.normalize_cookie(cookie)
        self.timeout = timeout
        self.delay = max(0.0, delay)
        self.log = log or (lambda *_: None)
        self.stop_event = stop_event
        self._tbs_lock = tbs_lock if tbs_lock is not None else threading.Lock()
        if tbs_cache is not None:
            self._tbs_cache = tbs_cache
        else:
            self._tbs_cache = {"cookie": self.cookie, "tbs": "", "ts": 0.0}

    def _should_stop(self) -> bool:
        return bool(self.stop_event is not None and self.stop_event.is_set())

    def _sleep(self, seconds: float) -> bool:
        """等待指定秒数；若 stop_event 已触发则返回 True。"""
        if self.stop_event is not None:
            if self.stop_event.is_set():
                return True
            if seconds > 0:
                return self.stop_event.wait(seconds)
            return False
        if seconds > 0:
            time.sleep(seconds)
        return False

    def _invalidate_tbs(self) -> None:
        with self._tbs_lock:
            if self._tbs_cache.get("cookie") == self.cookie:
                self._tbs_cache["tbs"] = ""
                self._tbs_cache["ts"] = 0.0

    # ------------------------------------------------------------- 基础请求
    def headers(self, tid: int = 0) -> Dict[str, str]:
        headers = {
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "x-requested-with": "XMLHttpRequest",
        }
        if tid:
            headers["Referer"] = "%s/p/%d?fr=frs" % (BASE, tid)
        cookie = util.sanitize_header(self.cookie)
        if cookie:
            headers["Cookie"] = cookie
        return headers

    def _open(self, req, timeout: Optional[float] = None) -> bytes:
        secrets = [self.cookie] if self.cookie else ()
        try:
            _, _, body = util.safe_urlopen(
                req,
                timeout=timeout or self.timeout,
                max_bytes=MAX_RESPONSE_BYTES,
                allow_private=False,
                allowed_hosts=ALLOWED_HOSTS,
                allow_redirects=True,
                strip_auth_on_redirect=True,
            )
            return body
        except urllib.error.HTTPError as exc:
            try:
                if exc.code in (403, 412):
                    raise TiebaError("百度安全验证（HTTP %d）：换网络或配置 BDUSS 后再试" % exc.code)
                reason = util.scrub_secrets(str(exc.reason), secrets)
                raise TiebaError("HTTP %d：%s" % (exc.code, reason))
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
        except (util.UrlSafetyError,) + util.HTTP_EXCEPTIONS + (ValueError,) as exc:
            if isinstance(exc, (TimeoutError, socket.timeout)):
                raise TiebaError("请求超时")
            if isinstance(exc, urllib.error.URLError):
                if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                    raise TiebaError("请求超时")
                reason = util.scrub_secrets(str(exc.reason), secrets)
                raise TiebaError("网络不可用：%s" % reason)
            msg = util.scrub_secrets(str(exc), secrets)
            raise TiebaError("请求失败：%s" % msg)

    def _json(self, req, timeout: Optional[float] = None) -> dict:
        raw = self._open(req, timeout)
        text = raw.decode("utf-8", "replace")
        if text[:1] != "{" and any(m in text for m in BLOCK_MARKERS):
            raise TiebaError("被百度安全验证拦了，换个网络或带 BDUSS cookie")
        try:
            data = json.loads(text)
        except ValueError:
            snippet = util.scrub_secrets(text[:120], [self.cookie] if self.cookie else ())
            raise TiebaError("接口返回的不是 JSON：%s" % snippet)
        if not isinstance(data, dict):
            raise TiebaError("接口返回非 JSON 对象")
        return data

    def sync_tbs(self, force: bool = False) -> str:
        """tbs 会过期，批量抓之前刷新一次；110001 时再刷。"""
        if not force:
            with self._tbs_lock:
                cached = self._tbs_cache
                if (
                    cached.get("cookie") == self.cookie
                    and cached.get("tbs")
                    and (time.time() - float(cached.get("ts") or 0.0)) < 240
                ):
                    return str(cached["tbs"])
        url = build_pc_sync_url()
        payload = self._json(urllib.request.Request(url, headers=self.headers()))
        tbs = ((payload.get("data") or {}).get("anti") or {}).get("tbs")
        if not tbs:
            snippet = util.scrub_secrets(
                json.dumps(payload, ensure_ascii=False)[:160],
                [self.cookie] if self.cookie else (),
            )
            raise TiebaError("拿不到 tbs：%s" % snippet)
        now = time.time()
        with self._tbs_lock:
            if "cookie" not in self._tbs_cache or self._tbs_cache.get("cookie") == self.cookie:
                self._tbs_cache["cookie"] = self.cookie
                self._tbs_cache["tbs"] = str(tbs)
                self._tbs_cache["ts"] = now
        return str(tbs)

    def _signed_post(
        self,
        endpoint: str,
        params: Dict[str, str],
        tid: int = 0,
        label: str = "",
    ) -> dict:
        """附带 tbs 与 sign 发起 POST 请求；遇 110001 刷新一次 tbs 并重试同一请求。"""
        err_label = label or endpoint.strip("/").split("/")[-1]
        tbs = self.sync_tbs()
        for attempt in (1, 2):
            body_params = dict(params)
            body_params["tbs"] = tbs
            body_params.setdefault("subapp_type", "pc")
            body_params.setdefault("_client_type", "20")
            body_params["sign"] = sign_params(body_params)
            headers = self.headers(tid)
            headers["Content-Type"] = "application/x-www-form-urlencoded;charset=UTF-8"
            req = urllib.request.Request(
                BASE + endpoint,
                data=urllib.parse.urlencode(body_params).encode("utf-8"),
                headers=headers,
            )
            payload = self._json(req)
            code = util.safe_int(payload.get("error_code"), 0)
            if code == 110001 and attempt == 1:
                self._invalidate_tbs()
                tbs = self.sync_tbs(force=True)
                continue
            if code:
                raise TiebaError(
                    "%s 报错 %s：%s"
                    % (err_label, code, payload.get("error_msg") or "未知")
                )
            return payload
        raise TiebaError("%s 连续失败" % err_label)

    def page(self, tid: int, pn: int = 1, r: int = 1) -> dict:
        return self._signed_post(
            "/c/f/pb/page_pc",
            {
                "pn": str(pn), "lz": "0", "r": str(r), "mark_type": "0", "back": "0",
                "fr": "frs", "kz": str(tid), "session_request_times": "1",
            },
            tid=tid,
            label="page_pc",
        )

    # ------------------------------------------------------------- 帖子数据
    @staticmethod
    def _floor_from_post(post: dict, users: Dict[int, dict], op_id: int, tid: int,
                         parent_floor: int = 0, parent_pid: int = 0) -> dict:
        author = post.get("author") if isinstance(post.get("author"), dict) else {}
        uid = util.safe_int(post.get("author_id"), 0) or util.safe_int(author.get("id"), 0)
        user = users.get(uid) or {}
        raw_name = str(author.get("name") or user.get("name") or "").strip()
        name = (author.get("name_show") or author.get("name")
                or user.get("name_show") or user.get("name") or "").strip()
        tieba_uid = str(author.get("tieba_uid") or user.get("tieba_uid") or "").strip()
        agree = post.get("agree") if isinstance(post.get("agree"), dict) else {}
        media = _content_media(post.get("content"))
        ip_address = str(
            author.get("ip_address")
            or user.get("ip_address")
            or post.get("ip_address")
            or ""
        ).strip()
        return {
            "floor": util.safe_int(post.get("floor"), 0) if not parent_floor else parent_floor,
            "sub_id": util.safe_int(post.get("id"), 0) if parent_floor else 0,
            "pid": parent_pid if parent_floor else util.safe_int(post.get("id"), 0),
            "user_id": uid,
            "user": name or "匿名",
            "author_name": raw_name,
            "tieba_uid": tieba_uid,
            "ip_address": ip_address,
            "content": _content_text(post.get("content")),
            "ts": util.safe_int(post.get("time"), 0),
            "is_op": bool(op_id and uid == op_id),
            "likes": util.safe_int(agree.get("agree_num"), 0),
            "sub_count": util.safe_int(post.get("sub_post_number"), 0),
            "images": len(media) or _count_images(post.get("content")),
            "media": media,
        }

    def _absorb(self, payload: dict, tid: int, users: Dict[int, dict],
                op_id: int, floors: Dict[Tuple[int, int], dict]) -> None:
        users.update(parse_user_list(payload.get("user_list")))
        first_floor = payload.get("first_floor")
        if isinstance(first_floor, dict) and util.safe_int(first_floor.get("floor"), 0):
            row = self._floor_from_post(first_floor, users, op_id, tid)
            if row["floor"]:
                floors[(row["floor"], 0)] = row
        for post in payload.get("post_list") or []:
            main = self._floor_from_post(post, users, op_id, tid)
            if main["floor"]:
                floors[(main["floor"], 0)] = main
            subs = ((post.get("sub_post_list") or {}).get("sub_post_list") or [])
            for sub in subs:
                row = self._floor_from_post(sub, users, op_id, tid,
                                            parent_floor=main["floor"] or 0,
                                            parent_pid=main.get("pid") or 0)
                if row["sub_id"] and row["floor"]:
                    floors[(row["floor"], row["sub_id"])] = row

    @staticmethod
    def _page_numbers(payload: dict) -> List[int]:
        """只取翻页主体的主楼号，置顶正文和内嵌回复都不能证明翻页进展。"""
        return [
            util.safe_sqlite_int(post.get("floor")) if isinstance(post, dict) else 0
            for post in (payload.get("post_list") or [])
        ]

    @staticmethod
    def _page_info(payload: dict) -> dict:
        page = payload.get("page")
        return page if isinstance(page, dict) else {}

    @staticmethod
    def _page_total(page: dict) -> int:
        raw = page.get("total_page")
        if isinstance(raw, float) and not raw.is_integer():
            return 0
        return max(0, util.safe_sqlite_int(raw))

    def thread_meta(self, payload: dict, tid: int) -> dict:
        thread = payload.get("thread") or {}
        author = thread.get("author") if isinstance(thread.get("author"), dict) else {}
        forum = payload.get("forum") or {}
        author_id = util.safe_int(author.get("id"), 0) or util.safe_int(thread.get("author_id"), 0)
        author_ip = str(author.get("ip_address") or "").strip()
        if not author_ip and author_id:
            for user in payload.get("user_list") or []:
                if isinstance(user, dict) and util.safe_int(user.get("id"), 0) == author_id:
                    author_ip = str(user.get("ip_address") or "").strip()
                    if author_ip:
                        break
        return {
            "tid": tid,
            "title": (thread.get("title") or "").strip() or "帖子 %d" % tid,
            "author": (author.get("name_show") or author.get("name") or "").strip(),
            "author_id": author_id,
            "author_ip": author_ip,
            "forum": (forum.get("name") or "").strip(),
            "forum_id": util.safe_int(forum.get("id"), 0),
            "create_ts": util.safe_int(thread.get("create_time"), 0),
            "reply_num": util.safe_int(thread.get("reply_num"), 0),
        }

    def fetch_thread(self, tid: int, max_pages: int = 40,
                     on_page=None) -> dict:
        """倒序抓取，另取正序首页补齐正文。"""
        return self._fetch_full(tid, util.safe_int(max_pages, 40), self.page,
                                descending=True, on_page=on_page)

    def _fetch_full(self, tid: int, max_pages: int, fetch_page,
                    descending: bool = False, on_page=None) -> dict:
        first = fetch_page(tid, 1)
        meta = self.thread_meta(first, tid)
        users: Dict[int, dict] = {}
        floors: Dict[Tuple[int, int], dict] = {}
        total_pages = self._page_total(self._page_info(first))
        # 缺失总页数时仍保留首页，不能用这一页证明整帖已扫完。
        limit = min(total_pages or 1, max(1, max_pages))
        pages = 0
        error = ""
        previous = []
        for pn in range(1, limit + 1):
            if pn > 1 and self._sleep(self.delay):
                error = "已停止抓取"
                break
            try:
                payload = first if pn == 1 else fetch_page(tid, pn)
            except TiebaError as exc:
                error = "第 %d 页失败：%s" % (pn, exc)
                self.log(error)
                break

            page = self._page_info(payload)
            numbers = self._page_numbers(payload)
            if util.safe_int((payload.get("thread") or {}).get("id"), tid) != tid:
                raise TiebaError("第 %d 页返回了其他帖子" % pn)
            if not numbers or min(numbers) <= 0 or len(set(numbers)) != len(numbers):
                if not numbers and pn == 1:
                    self._absorb(payload, tid, users, meta["author_id"], floors)
                error = "第 %d 页为空或含异常楼号" % pn
                break
            if previous:
                overlap = (max(numbers) >= min(previous) if descending
                           else min(numbers) <= max(previous))
                if overlap:
                    error = "第 %d 页楼层重复或乱序" % pn
                    break
            self._absorb(payload, tid, users, meta["author_id"], floors)
            pages = pn
            if on_page:
                on_page(pn, total_pages, len(floors))
            if not total_pages or self._page_total(page) != total_pages:
                error = "第 %d 页总页数缺失或发生变化" % pn
                break
            if "current_page" in page and util.safe_int(page["current_page"]) != pn:
                error = "第 %d 页页码不符" % pn
                break
            if "has_more" in page and str(page["has_more"]).lower() not in (
                ("1", "true") if pn < total_pages else ("0", "false")
            ):
                error = "第 %d 页后续页标记异常" % pn
                break
            expected = util.safe_int(page.get("page_size") or page.get("rn"), len(previous))
            if pn < total_pages and expected > 0 and len(numbers) < expected:
                error = "第 %d 页提前截断" % pn
                break
            previous = numbers

        if descending and not self._should_stop():
            try:
                self._absorb(self.page(tid, 1, r=2), tid, users, meta["author_id"], floors)
            except TiebaError as exc:
                error = "补抓 1 楼失败：%s" % exc
                self.log(error)
        if self._should_stop():
            error = "已停止抓取"
        if not error and (1, 0) not in floors and (not descending or pages == total_pages):
            error = "缺少帖子正文"
        expected_total = util.safe_int(self._page_info(first).get("total_count"))
        if not error and pages == total_pages and expected_total > sum(sub == 0 for _, sub in floors):
            error = "实际主楼数量低于分页声明的总数"
        rows = sorted(floors.values(), key=lambda f: (f["floor"], f["sub_id"]))
        return {
            "meta": meta,
            "floors": rows,
            "pages": pages,
            "total_pages": total_pages,
            "aborted": bool(error),
            "error": error,
            "complete": not error and pages == total_pages and total_pages > 0 and bool(rows),
        }

    def fetch_new(self, tid: int, last_floor: int, max_pages: int = 6,
                  include_first: bool = False, resume: Optional[dict] = None) -> dict:
        """从倒序页接回已知楼层，跨轮补抓时重读上轮末页，校验翻页偏移。"""
        resume = resume or {}
        last_floor = util.safe_int(resume.get("after_floor"), last_floor)
        pn = max(1, util.safe_int(resume.get("page"), 1))
        boundary = util.safe_int(resume.get("before_floor"))
        target = util.safe_int(resume.get("target_floor"))
        limit = max(1, util.safe_int(max_pages, 6))
        users: Dict[int, dict] = {}
        floors: Dict[Tuple[int, int], dict] = {}
        previous_min = 0
        pages = 0
        error = ""
        connected = False
        while pages < limit:
            if pages and self._sleep(self.delay):
                error = "已停止抓取"
                break
            payload = self.page(tid, pn)
            if not pages:
                meta = self.thread_meta(payload, tid)
            pages += 1
            page = self._page_info(payload)
            numbers = self._page_numbers(payload)
            if util.safe_int((payload.get("thread") or {}).get("id"), tid) != tid:
                raise TiebaError("第 %d 页返回了其他帖子" % pn)
            if "current_page" in page and util.safe_int(page["current_page"]) != pn:
                error = "第 %d 页页码不符" % pn
                break
            if not numbers and pn == 1 and not resume and last_floor == 1:
                # 倒序接口可能省略唯一的正文，此时没有需要推进的增量边界。
                self._absorb(payload, tid, users, meta["author_id"], floors)
                connected = True
                break
            # 补抓期间发生删楼，原页码可能已落到缺口下方，先往前找回衔接页。
            if limit > 1 and not previous_min and boundary and pn > 1 and (
                not numbers or max(numbers) < boundary - 1
            ):
                pn -= 1
                continue
            if not numbers or min(numbers) <= 0 or len(set(numbers)) != len(numbers):
                error = "第 %d 页为空或含异常楼号" % pn
                break
            lowest = min(numbers)
            if previous_min and lowest >= previous_min:
                error = "第 %d 页楼层重复或乱序" % pn
                break
            self._absorb(payload, tid, users, meta["author_id"], floors)
            if not target:
                target = max(numbers)
            previous_min = lowest
            boundary = min(boundary, lowest) if boundary else lowest
            # 恢复时只推进到本次补抓原定的上界，期间冒出的新楼留给下一轮衔接。
            at_end = (pn == self._page_total(page)
                      and str(page.get("has_more")).lower() in ("0", "false"))
            if not last_floor or lowest <= last_floor + 1 or at_end:
                connected = True
                break
            if pages < limit:
                pn += 1

        if include_first and not self._should_stop():
            try:
                self._absorb(self.page(tid, 1, r=2), tid, users, meta["author_id"], floors)
            except TiebaError as exc:
                self.log("补抓 1 楼失败：%s" % exc)
        gap = None
        if not connected:
            if error and previous_min:
                pn = max(1, pn - 1)
            # 单页预算无法同时重读末页和推进，按页码续抓，允许服务端已有缺楼。
            elif limit == 1 and previous_min:
                pn += 1
            gap = {"page": pn, "after_floor": last_floor, "before_floor": boundary,
                   "target_floor": target}
        return {
            "meta": meta,
            "floors": sorted(floors.values(), key=lambda f: (f["floor"], f["sub_id"])),
            "pages": pages,
            "gap": gap,
            "last_floor": max(last_floor, target) if connected else last_floor,
            "error": error,
        }

    # ------------------------------------------------------- pb/page 系列
    def page_pb(self, tid: int, pn: int = 1, rn: int = 30, r: int = 1,
                lz: int = 0) -> dict:
        """客户端风格接口：实测每页 30 楼，r=1 为正序（第 1 页是 1 楼起）。"""
        return self._signed_post(
            "/c/f/pb/page",
            {
                "kz": str(tid), "pn": str(pn), "rn": str(rn),
                "r": str(r), "lz": str(lz),
            },
            tid=tid,
            label="pb/page",
        )

    def fetch_thread_pb(self, tid: int, max_pages: int = 60) -> dict:
        """正序全量，默认每页 30 楼，首页包含正文。"""
        return self._fetch_full(tid, util.safe_int(max_pages, 60), self.page_pb)

    def floor_subs(self, tid: int, pid: int, parent_floor: int,
                   op_id: int = 0, rn: int = 50, max_pages: int = 8) -> List[dict]:
        """楼中楼专用接口，返回完整 subpost 列表。"""
        if not pid:
            return []
        out: Dict[int, dict] = {}
        limit_pages = max(1, util.safe_int(max_pages, 8))
        for pn in range(1, limit_pages + 1):
            if pn == 1:
                if self._should_stop():
                    break
            elif self._sleep(self.delay * 0.6):
                break
            payload = self._signed_post(
                "/c/f/pb/floor",
                {"kz": str(tid), "pid": str(pid), "pn": str(pn), "rn": str(rn)},
                tid=tid,
                label="floor",
            )
            items = payload.get("subpost_list") or []
            if not items:
                break
            users = parse_user_list(payload.get("user_list"))
            for item in items:
                row = self._floor_from_post(item, users, op_id, tid,
                                            parent_floor=parent_floor, parent_pid=pid)
                if row["sub_id"]:
                    out[row["sub_id"]] = row
            total = util.safe_int(payload.get("subpost_num"), 0)
            if total and len(out) >= total:
                break
        return sorted(out.values(), key=lambda r: r["ts"])

    def hydrate_subs(self, tid: int, floors: List[dict], op_id: int = 0,
                     max_pids: int = 60, log=None) -> int:
        """给主楼层补齐楼中楼（只补内嵌数量不足的）。"""
        mains = [f for f in floors if not f.get("sub_id") and (f.get("sub_count") or 0)]
        sub_counts = Counter(f.get("floor") for f in floors if f.get("sub_id"))
        have = {(f.get("floor"), f.get("sub_id")) for f in floors}
        done = 0
        for floor in mains:
            if done >= max_pids or self._should_stop():
                break
            pid = floor.get("pid")
            if not pid:
                continue
            floor_no = floor["floor"]
            if sub_counts.get(floor_no, 0) >= (floor.get("sub_count") or 0):
                continue
            if done > 0 and self._sleep(self.delay * 0.6):
                break
            try:
                subs = self.floor_subs(tid, pid, floor_no, op_id or 0)
            except TiebaError as exc:
                if log:
                    log("楼中楼 #%s 失败：%s" % (floor_no, exc))
                continue
            for sub in subs:
                key = (sub["floor"], sub["sub_id"])
                if key not in have:
                    have.add(key)
                    sub_counts[sub["floor"]] += 1
                    floors.append(sub)
            done += 1
        return done

    def search_threads(self, word: str, fname: str = "", pn: int = 1) -> dict:
        """全站/吧内搜索：/mo/q/search/thread，匿名可用，20 条/页。"""
        query = {"word": word, "pn": str(pn)}
        if fname:
            query["fname"] = fname
        url = BASE + "/mo/q/search/thread?" + urllib.parse.urlencode(query)
        req = urllib.request.Request(url, headers={
            "User-Agent": UA, "x-requested-with": "XMLHttpRequest",
            "Accept-Language": "zh-CN,zh;q=0.9",
        })
        payload = self._json(req)
        data = payload.get("data") or {}
        items = []
        for post in data.get("post_list") or []:
            user = post.get("user") or {}
            media = []
            for item in post.get("media") or []:
                if isinstance(item, dict) and item.get("big_pic"):
                    media.append({"url": item["big_pic"], "pic_id": str(item.get("id") or "")})
            items.append({
                "tid": util.safe_int(post.get("tid"), 0),
                "pid": util.safe_int(post.get("pid"), 0),
                "title": (post.get("title") or "").strip(),
                "content": _content_text(post.get("content")),
                "author": (user.get("show_nickname") or user.get("user_name") or "").strip(),
                "author_id": util.safe_int(user.get("user_id"), 0),
                "create_ts": util.safe_int(post.get("create_time"), 0),
                "last_ts": util.safe_int(post.get("time"), 0),
                "reply_num": util.safe_int(post.get("post_num"), 0),
                "forum_id": util.safe_int(post.get("forum_id"), 0),
                "media": media,
            })
        return {"threads": items, "has_more": bool(data.get("has_more")),
                "page": util.safe_int(data.get("current_page"), 0) or pn}

    # ------------------------------------------------------------- 吧 / 热榜 / 用户
    def forum_threads(self, kw: str, pn: int = 1, rn: int = 30) -> dict:
        payload = self._signed_post(
            "/c/f/frs/page",
            {"kw": kw, "pn": str(pn), "rn": str(rn)},
            tid=0,
            label="吧列表",
        )
        user_map = parse_user_list(payload.get("user_list"))
        items = []
        for thread in payload.get("thread_list") or []:
            if not isinstance(thread, dict):
                continue
            tid = util.safe_int(thread.get("id") or thread.get("tid"), 0)
            if tid <= 0:
                continue
            author_obj = thread.get("author") if isinstance(thread.get("author"), dict) else {}
            author_id = util.safe_int(thread.get("author_id"), 0) or util.safe_int(author_obj.get("id"), 0)
            mapped = user_map.get(author_id) or {}
            author_display = (
                mapped.get("name_show")
                or mapped.get("name")
                or author_obj.get("name_show")
                or author_obj.get("name")
                or thread.get("author_name")
                or ""
            ).strip()
            author_name = (
                mapped.get("name")
                or author_obj.get("name")
                or thread.get("author_name")
                or ""
            ).strip()
            author_portrait = str(
                mapped.get("portrait") or author_obj.get("portrait") or ""
            ).strip()
            tieba_uid = str(
                mapped.get("tieba_uid") or author_obj.get("tieba_uid") or ""
            ).strip()
            ip_address = str(
                mapped.get("ip_address")
                or author_obj.get("ip_address")
                or thread.get("ip_address")
                or ""
            ).strip()
            items.append({
                "tid": tid,
                "title": (thread.get("title") or "").strip(),
                "reply_num": util.safe_int(thread.get("reply_num"), 0),
                "author": author_display,
                "author_id": author_id,
                "author_name": author_name,
                "author_portrait": author_portrait,
                "tieba_uid": tieba_uid,
                "ip_address": ip_address,
                "abstract": _content_text(thread.get("abstract")),
                "create_ts": util.safe_int(thread.get("create_time"), 0),
                "last_ts": util.safe_int(thread.get("last_time") or thread.get("time"), 0),
            })
        forum = payload.get("forum") or {}
        return {"forum": forum.get("name") or kw, "threads": items}

    def _client_post(self, endpoint: str, params: Dict[str, str]) -> dict:
        """发起 Android 客户端签名 POST 请求（走 _open/_json 安全通道）。"""
        body_params: Dict[str, str] = {
            "_client_type": "2",
            "_client_version": "12.50.1.1",
        }
        for key, value in params.items():
            if value is not None:
                body_params[str(key)] = str(value)
        body_params["sign"] = sign_client_params(body_params, CLIENT_SALT)
        headers: Dict[str, str] = {
            "User-Agent": CLIENT_UA,
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        cookie = util.sanitize_header(self.cookie)
        if cookie:
            headers["Cookie"] = cookie
        req = urllib.request.Request(
            CLIENT_BASE + endpoint,
            data=urllib.parse.urlencode(body_params).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        return self._json(req)

    def user_profile(self, uid: int) -> dict:
        """获取指定贴吧用户的资料与 IP 属地（Android 客户端接口）。"""
        uid_i = util.safe_int(uid, 0)
        if uid_i <= 0:
            raise TiebaError("用户 ID 不合法")
        payload = self._client_post(
            "/c/u/user/profile",
            {"uid": str(uid_i), "need_post_count": "1", "has_plist": "1"},
        )
        code = util.safe_int(payload.get("error_code"), 0)
        if code:
            raise TiebaError(
                "user/profile 报错 %s：%s" % (code, payload.get("error_msg") or "未知")
            )
        user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
        username = str(user.get("name") or "").strip()
        nickname = str(
            user.get("name_show") or user.get("show_nickname") or username
        ).strip()
        return {
            "uid": util.safe_int(user.get("id"), 0) or uid_i,
            "username": username,
            "nickname": nickname,
            "intro": str(user.get("intro") or "").strip(),
            "tieba_uid": str(user.get("tieba_uid") or "").strip(),
            "portrait": str(user.get("portrait") or "").strip(),
            "ip_address": str(user.get("ip_address") or "").strip(),
        }

    def user_posts(self, uid: int, is_thread: bool = True,
                   pn: int = 1, rn: int = 15) -> dict:
        """获取指定贴吧用户的公开主题帖或回复（Protobuf cmd=303002）；隐藏态优雅返回 hidden=True。"""
        uid_i = util.safe_int(uid, 0)
        if uid_i <= 0:
            raise TiebaError("用户 ID 不合法")
        page_pn = max(1, util.safe_int(pn, 1))
        page_rn = max(1, min(30, util.safe_int(rn, 15)))
        bduss = extract_bduss(self.cookie)
        url, body, headers = build_userpost_proto_request(
            uid_i, is_thread=bool(is_thread), pn=page_pn, rn=page_rn, bduss=bduss,
        )
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        raw = self._open(req)
        try:
            payload = parse_userpost_proto_response(raw, is_thread=bool(is_thread))
        except ValueError as exc:
            secrets = [s for s in (self.cookie, bduss) if s]
            raise TiebaError("userpost 响应解析失败：%s" % util.scrub_secrets(str(exc), secrets))
        code = util.safe_int(payload.get("error_code"), 0)
        err_msg = str(payload.get("error_msg") or "").strip()
        hide_flag = str(payload.get("hide_post") or "").strip().lower() in ("1", "true")
        is_hidden_err = code != 0 and is_hidden_error(code, err_msg)
        if hide_flag or is_hidden_err:
            notice = err_msg or "该用户已隐藏发帖记录"
            return {"items": [], "hidden": True, "notice": notice}
        if code:
            raise TiebaError("userpost 报错 %s：%s" % (code, err_msg or "未知"))

        raw_list = payload.get("post_list")
        if not isinstance(raw_list, list):
            raise TiebaError("userpost 响应缺少动态列表")

        items: List[dict] = []
        for entry in raw_list:
            if not isinstance(entry, dict):
                continue
            tid = util.safe_int(entry.get("thread_id") or entry.get("tid"), 0)
            forum = str(entry.get("forum_name") or entry.get("fname") or "").strip()
            title = clean_html(entry.get("title") or "")
            reply_num = util.safe_int(entry.get("reply_num"), 0)
            raw_is_thread = entry.get("is_thread")
            if raw_is_thread is not None and str(raw_is_thread).strip() != "":
                item_is_thread = str(raw_is_thread).strip().lower() in ("1", "true")
            else:
                item_is_thread = bool(is_thread)

            raw_content = entry.get("content")
            has_wrapped_replies = (
                not item_is_thread
                and isinstance(raw_content, list)
                and len(raw_content) > 0
                and all(isinstance(seg, dict) and "post_content" in seg for seg in raw_content)
            )
            if has_wrapped_replies:
                fallback_pid = util.safe_int(entry.get("post_id"), 0) if len(raw_content) == 1 else 0
                for sub in raw_content:
                    items.append({
                        "tid": tid,
                        "pid": util.safe_int(sub.get("post_id"), 0) or fallback_pid,
                        "forum": forum,
                        "title": title,
                        "content": flatten_content(sub.get("post_content")),
                        "ts": util.safe_int(sub.get("create_time") or entry.get("create_time") or entry.get("time"), 0),
                        "is_thread": False,
                        "reply_num": reply_num,
                    })
                continue

            first_sub = (
                raw_content[0]
                if isinstance(raw_content, list) and raw_content and isinstance(raw_content[0], dict)
                else {}
            )
            pid = util.safe_int(entry.get("post_id") or first_sub.get("post_id"), 0)
            ts = util.safe_int(entry.get("create_time") or first_sub.get("create_time") or entry.get("time"), 0)
            content_src = (
                raw_content
                if raw_content not in (None, "", [])
                else entry.get("first_post_content")
            )
            items.append({
                "tid": tid,
                "pid": pid,
                "forum": forum,
                "title": title,
                "content": flatten_content(content_src),
                "ts": ts,
                "is_thread": item_is_thread,
                "reply_num": reply_num,
            })
        return {"items": items, "hidden": False, "notice": ""}

    def hot_topics(self, limit: int = 20) -> List[dict]:
        req = urllib.request.Request(
            BASE + "/hottopic/browse/topicList?res_type=1",
            headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
        )
        raw = self._open(req)
        text = raw.decode("utf-8", "replace")
        if any(m in text for m in BLOCK_MARKERS):
            raise TiebaError("热榜被安全验证拦了")
        pattern = re.compile(
            r'topic_id=(\d+)[^"]*"[^>]*class="topic-text"[^>]*>(.*?)</a>'
            r'(?:<span class="topic-num">(.*?)</span>)?', re.S)
        topics = []
        for match in pattern.finditer(text):
            tid, title, num = match.group(1), clean_html(match.group(2)), match.group(3) or ""
            if not title:
                continue
            desc_match = re.search(
                r'<p class="topic-top-item-desc">(.*?)</p>', text[match.end():match.end() + 600], re.S)
            topics.append({
                "tid": tid,
                "title": title,
                "hot": clean_html(num),
                "desc": clean_html(desc_match.group(1)) if desc_match else "",
            })
            if len(topics) >= limit:
                break
        return topics
