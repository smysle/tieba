#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小工具：时间、文本、文件、安全 HTTP 与 CLI 校验。"""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import math
import os
import re
import shlex
import shutil
import socket
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Tuple, Union

TZ = 8 * 3600  # 展示统一按东八区
TZ_INFO = timezone(timedelta(seconds=TZ))

HTTP_EXCEPTIONS = (
    urllib.error.URLError,
    TimeoutError,
    socket.timeout,
    http.client.HTTPException,
    OSError,
)

ALLOWED_CLI_BINARIES = frozenset({"claude", "codex", "gemini", "ollama"})
_FORBIDDEN_CLI_FLAGS = frozenset({
    "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions",
    "--dangerously-bypass-approvals-and-sandbox",
})

_METADATA_NETS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("fd00:ec2::/32"),
    ipaddress.ip_network("100.100.100.200/32"),
)
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_SENSITIVE_REDIRECT_HEADERS = frozenset({"cookie", "authorization", "x-api-key"})
SQLITE_INT_MIN = -(1 << 63)
SQLITE_INT_MAX = (1 << 63) - 1
_TOKEN_SPLIT_RE = re.compile(r"[,，;；\r\n]+")


class UrlSafetyError(ValueError):
    """URL 协议、目标主机或解析地址不满足安全策略。"""


def now() -> float:
    return time.time()


def fmt_ts(ts, fmt: str = "%m-%d %H:%M") -> str:
    if not ts:
        return ""
    try:
        val = float(ts)
        if not math.isfinite(val) or val <= 0:
            return ""
        return datetime.fromtimestamp(val, TZ_INFO).strftime(fmt)
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def fmt_full(ts) -> str:
    return fmt_ts(ts, "%Y-%m-%d %H:%M:%S")


def fmt_date(ts) -> str:
    return fmt_ts(ts, "%Y-%m-%d")


def human_ago(ts) -> str:
    try:
        val = float(ts or 0)
        if not math.isfinite(val):
            return ""
        delta = max(0.0, time.time() - val)
    except (TypeError, ValueError):
        return ""
    if delta < 45:
        return "刚刚"
    if delta < 3600:
        return "%d 分钟前" % int(delta // 60)
    if delta < 86400:
        return "%d 小时前" % int(delta // 3600)
    return "%d 天前" % int(delta // 86400)


def human_span(seconds) -> str:
    sec = int(max(0.0, safe_float(seconds, 0.0)))
    if sec < 60:
        return "%d 秒" % sec
    if sec < 3600:
        return "%d 分钟" % (sec // 60)
    if sec < 86400:
        return "%d 小时 %d 分" % (sec // 3600, (sec % 3600) // 60)
    return "%d 天 %d 小时" % (sec // 86400, (sec % 86400) // 3600)


_WS_RE = re.compile(r"[ \t\r\f\v]+")
_NL_RE = re.compile(r"\n{3,}")


def normalize_space(text: str) -> str:
    text = _WS_RE.sub(" ", str(text or ""))
    text = _NL_RE.sub("\n\n", text)
    return text.strip()


def clip(text: str, limit: int = 280, ellipsis: str = "…") -> str:
    text = normalize_space(text)
    if limit <= 0 or len(text) <= limit:
        return text
    return text[: max(0, limit - len(ellipsis))].rstrip() + ellipsis


def one_line(text: str, limit: int = 120) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return clip(text, limit)


def stable_hash(text: str, mod: int = 1000) -> int:
    """跨进程稳定的哈希（Python 内置 hash 带随机盐，不能用来做模板选择）。"""
    digest = hashlib.md5(str(text).encode("utf-8", "replace")).hexdigest()
    return int(digest[:12], 16) % max(1, mod)


def sha1(text: str) -> str:
    return hashlib.sha1(str(text).encode("utf-8", "replace")).hexdigest()


def safe_int(value, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else default
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def safe_sqlite_int(value, default: int = 0) -> int:
    """安全转为 SQLite 有符号 64 位整数，超界返回 default 防止 OverflowError。"""
    val = safe_int(value, default)
    if SQLITE_INT_MIN <= val <= SQLITE_INT_MAX:
        return val
    return default


def participant_key(user_id, user_name) -> Union[int, str]:
    """数字 ID 用整数，缺少 ID 时回退到文本姓名，避免同值数字昵称与 ID 混淆。"""
    uid = safe_sqlite_int(user_id)
    if uid > 0:
        return uid
    return str(user_name or "").strip() or "匿名"


def cli_config_allowed() -> bool:
    return os.environ.get("GUATAN_ALLOW_CLI_CONFIG", "").strip().lower() in ("1", "true", "yes")


def safe_float(value, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        val = float(value)
        return val if math.isfinite(val) else default
    except (TypeError, ValueError):
        return default


def ensure_dir(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    return path


def atomic_write(path: str, data) -> None:
    """线程安全原子写：在目标目录创建唯一临时文件，写完后 os.replace。"""
    if isinstance(data, str):
        data = data.encode("utf-8")
    abs_path = os.path.abspath(path)
    directory = os.path.dirname(abs_path) or "."
    ensure_dir(directory)
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=directory, prefix=".tmp.", delete=False
        ) as fh:
            tmp_path = fh.name
            fh.write(data)
            fh.flush()
        os.replace(tmp_path, abs_path)
        tmp_path = ""
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def read_json(path: str, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_json(path: str, obj) -> None:
    atomic_write(path, json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False))


def json_loads(text, default=None):
    try:
        return json.loads(text) if text else default
    except (TypeError, ValueError):
        return default


def json_dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def mask_secret(secret: str) -> str:
    """只回显尾部 4 位，前端不需要知道完整 key。"""
    secret = (secret or "").strip()
    if not secret:
        return ""
    if len(secret) <= 8:
        return "*" * len(secret)
    return "***" + secret[-4:]


def parse_tid(raw: str):
    """从链接 / tid / 纯数字里抠出合法的 64 位正整数 tid。"""
    text = str(raw or "").strip()
    if not text:
        return None
    val = None
    if re.fullmatch(r"[0-9]+", text):
        val = int(text)
    else:
        match = re.search(r"(?:/p/|tid=|kz=)([0-9]{5,})", text)
        if match:
            val = int(match.group(1))
        else:
            match = re.search(r"\b([0-9]{8,})\b", text)
            if match:
                val = int(match.group(1))
    if val is None or val <= 0 or val > SQLITE_INT_MAX:
        return None
    return val


def parse_interval(raw, default: int = 120) -> int:
    value = safe_int(raw, default)
    return max(15, min(3600, value))


def split_tokens(
    raw,
    max_items: int = 50,
    max_len: int = 120,
    *,
    split_re=None,
    split_items: bool = False,
) -> List[str]:
    """清洗并去重字符串或列表令牌，支持中英文逗号、分号与换行分隔。"""
    if raw is None:
        return []
    pat = split_re if split_re is not None else _TOKEN_SPLIT_RE
    if isinstance(raw, str):
        parts: Iterable = pat.split(raw)
    elif isinstance(raw, (list, tuple, set)):
        if split_items:
            expanded: List[str] = []
            for item in raw:
                if item is None:
                    continue
                expanded.extend(pat.split(str(item)))
            parts = expanded
        else:
            parts = [str(item) for item in raw if item is not None]
    else:
        return []
    cap_items = max(0, safe_int(max_items, 50))
    cap_len = max(0, safe_int(max_len, 120))
    out: List[str] = []
    seen = set()
    for part in parts:
        cleaned = str(part or "").replace("\x00", "").strip()
        if not cleaned:
            continue
        if cap_len > 0 and len(cleaned) > cap_len:
            cleaned = cleaned[:cap_len]
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
            if cap_items > 0 and len(out) >= cap_items:
                break
    return out


# ------------------------------------------------------------ 安全辅助

def sanitize_header(value: str) -> str:
    """移除 HTTP 头中非法的 CR/LF/NUL 字符。"""
    return re.sub(r"[\r\n\x00]+", "", str(value or "")).strip()


def normalize_cookie(raw) -> str:
    """清洗 Cookie 头控制字符；若仅填写裸 BDUSS 值则自动补全 BDUSS= 前缀。"""
    cookie = sanitize_header("" if raw is None else str(raw))
    if not cookie:
        return ""
    if "=" not in cookie:
        return "BDUSS=" + cookie
    return cookie


def collect_header_secrets(
    headers: Optional[Dict[str, str]],
    extra: Iterable[str] = (),
) -> List[str]:
    """从请求头和附加列表收集敏感凭据，供错误日志统一脱敏。"""
    out = [str(s) for s in (extra or ()) if s]
    for key, value in (headers or {}).items():
        lk = str(key or "").lower()
        val = str(value or "").strip()
        if lk == "x-api-key" and val:
            out.append(val)
        elif lk == "authorization" and val:
            out.append(val)
            if val.lower().startswith("bearer "):
                token = val[7:].strip()
                if token:
                    out.append(token)
    return out


def scrub_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    """从错误文本中脱敏已知密钥、Bearer Token、BDUSS 与 URL 凭据。"""
    out = str(text or "")
    for secret in secrets or ():
        s = str(secret or "").strip()
        if len(s) >= 4:
            out = out.replace(s, "[REDACTED]")
    out = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._\-+/=]{8,}", r"\1[REDACTED]", out)
    out = re.sub(r"(?i)(BDUSS=)[^;\s'\"]+", r"\1[REDACTED]", out)
    out = re.sub(r"\bsk-[A-Za-z0-9_\-]{10,}\b", "[REDACTED]", out)
    out = re.sub(r"(https?://)([^/\s:@]+):([^/\s@]+)@", r"\1[REDACTED]:[REDACTED]@", out)
    out = re.sub(r"""(?i)(https?://[^\s?#'"]+)\?[^\s'"]+""", r"\1?[REDACTED]", out)
    out = re.sub(r"""(?<![\w/])(/[^\s?#'"]*)\?[^\s'"]+""", r"\1?[REDACTED]", out)
    return out


def detect_image_mime(data: bytes) -> str:
    """基于文件头魔数识别常见图片 MIME（零依赖）。"""
    if not data or len(data) < 4:
        return ""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def allow_private_base_urls() -> bool:
    """默认允许用户显式配置的本地/局域网模型 base_url（仍禁 file:// 与云元数据），
    可通过 GUATAN_BLOCK_PRIVATE_BASE_URL=1 强制仅允许公网地址。"""
    val = os.environ.get("GUATAN_BLOCK_PRIVATE_BASE_URL", "").strip().lower()
    return val not in ("1", "true", "yes", "on")


def _unwrap_ip(ip_obj):
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return ip_obj.ipv4_mapped
    return ip_obj


def is_forbidden_always(ip_obj) -> bool:
    ip = _unwrap_ip(ip_obj)
    if ip.is_multicast or ip.is_unspecified:
        return True
    for net in _METADATA_NETS:
        if ip.version == net.version and ip in net:
            return True
    return False


def is_public_ip(ip_obj) -> bool:
    ip = _unwrap_ip(ip_obj)
    if is_forbidden_always(ip):
        return False
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
        return False
    if ip.version == 4 and ip in _CGNAT_NET:
        return False
    return bool(ip.is_global)


def resolve_ips(host: str, port: int) -> List:
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UrlSafetyError("无法解析域名 %s：%s" % (host, exc))
    ips = []
    for info in infos:
        addr = info[4][0]
        if "%" in addr:
            addr = addr.split("%", 1)[0]
        try:
            ips.append(ipaddress.ip_address(addr))
        except ValueError:
            continue
    if not ips:
        raise UrlSafetyError("域名 %s 无有效 IP 地址" % host)
    return ips


def host_matches(host: str, allowed_hosts: Iterable[str]) -> bool:
    h = host.lower().rstrip(".")
    for suffix in allowed_hosts:
        s = str(suffix or "").lower().strip().lstrip(".").rstrip(".")
        if not s:
            continue
        if h == s or h.endswith("." + s):
            return True
    return False


def api_endpoint(base_url: str, suffix: str) -> str:
    """仅追加接口路径，保留历史配置的查询参数。"""
    parts = urllib.parse.urlsplit(base_url.strip())
    path = parts.path.rstrip("/")
    if not path.endswith(suffix):
        path += suffix
    return parts._replace(path=path, fragment="").geturl()


def validate_http_url(
    url: str,
    *,
    allow_private: bool = False,
    allowed_hosts: Optional[Iterable[str]] = None,
    reject_fragment: bool = True,
    resolve_dns: bool = True,
) -> str:
    """校验出站 HTTP(S) URL：拒绝非 http/https、凭据、云元数据地址以及（默认）私网/回环地址。"""
    raw = str(url or "").strip()
    if not raw or re.search(r"[\r\n\x00]", raw):
        raise UrlSafetyError("URL 为空或包含非法控制字符")
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        raise UrlSafetyError("URL 格式非法")
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise UrlSafetyError("仅允许 http/https URL（收到 %s）" % (scheme or "空协议"))
    if parsed.username is not None or parsed.password is not None:
        raise UrlSafetyError("URL 不允许携带内嵌凭据")
    if reject_fragment and parsed.fragment:
        raise UrlSafetyError("URL 不允许包含 # 片段")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or re.search(r"\s|\\", parsed.netloc):
        raise UrlSafetyError("URL 缺少主机名")
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        raise UrlSafetyError("URL 端口非法")
    if allowed_hosts is not None and not host_matches(host, allowed_hosts):
        raise UrlSafetyError("域名不在允许列表：%s" % host)
    if resolve_dns:
        ips = resolve_ips(host, port)
    else:
        try:
            ips = [ipaddress.ip_address("127.0.0.1" if host == "localhost" else host)]
        except ValueError:
            ips = []
    for ip in ips:
        if is_forbidden_always(ip):
            raise UrlSafetyError("禁止访问保留/云元数据地址：%s" % ip)
        if not allow_private and not is_public_ip(ip):
            raise UrlSafetyError("禁止访问内网或回环地址：%s" % ip)
    return raw


def is_loopback_url(url: str) -> bool:
    """判断 URL 是否指向本机回环地址（用于允许本地无密钥 Ollama/vLLM）。"""
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        return False
    if (parsed.scheme or "").lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        ip = _unwrap_ip(ipaddress.ip_address(host))
        return bool(ip.is_loopback)
    except ValueError:
        return False


def read_limited(stream, max_bytes: int) -> bytes:
    """从响应流读取至多 max_bytes 字节，超出即报错防 OOM。"""
    limit = max(1, int(max_bytes))
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("响应体积超出限制（> %d bytes）" % limit)
    return data


def _url_origin(url: str) -> Tuple[str, str, int]:
    p = urllib.parse.urlsplit(url)
    scheme = (p.scheme or "").lower()
    host = (p.hostname or "").lower().rstrip(".")
    port = p.port or (443 if scheme == "https" else 80)
    return scheme, host, port


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(
        self,
        *,
        allow_private: bool,
        allowed_hosts: Optional[Iterable[str]],
        allow_redirects: bool,
        strip_auth_on_redirect: bool,
        max_redirects: int = 5,
    ) -> None:
        super().__init__()
        self._allow_private = allow_private
        self._allowed_hosts = list(allowed_hosts) if allowed_hosts is not None else None
        self._allow_redirects = allow_redirects
        self._strip_auth = strip_auth_on_redirect
        self.max_redirections = max_redirects

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self._allow_redirects:
            raise UrlSafetyError("禁止重定向到 %s" % newurl)
        target = urllib.parse.urljoin(req.full_url, newurl)
        validate_http_url(
            target,
            allow_private=self._allow_private,
            allowed_hosts=self._allowed_hosts,
            reject_fragment=False,
        )
        new_req = super().redirect_request(req, fp, code, msg, headers, target)
        if new_req is not None and self._strip_auth:
            if _url_origin(req.full_url) != _url_origin(target):
                for hdr_dict in (new_req.headers, new_req.unredirected_hdrs):
                    for key in list(hdr_dict.keys()):
                        if key.lower() in _SENSITIVE_REDIRECT_HEADERS:
                            hdr_dict.pop(key, None)
        return new_req


def _build_safe_opener(
    *,
    allow_private: bool,
    allowed_hosts: Optional[Iterable[str]],
    allow_redirects: bool,
    strip_auth_on_redirect: bool,
) -> urllib.request.OpenerDirector:
    """仅安装 HTTP/HTTPS 处理器（彻底移除 FileHandler / FTPHandler / DataHandler）。"""
    opener = urllib.request.OpenerDirector()
    proxy_handler = (
        urllib.request.ProxyHandler()
        if allow_private
        else urllib.request.ProxyHandler({})
    )
    for handler in (
        proxy_handler,
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        _SafeRedirectHandler(
            allow_private=allow_private,
            allowed_hosts=allowed_hosts,
            allow_redirects=allow_redirects,
            strip_auth_on_redirect=strip_auth_on_redirect,
        ),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.HTTPDefaultErrorHandler(),
    ):
        opener.add_handler(handler)
    return opener


def safe_urlopen(
    req_or_url,
    *,
    timeout: float = 20,
    max_bytes: int = 8 * 1024 * 1024,
    allow_private: bool = False,
    allowed_hosts: Optional[Iterable[str]] = None,
    allow_redirects: bool = True,
    strip_auth_on_redirect: bool = True,
) -> Tuple[int, Dict[str, str], bytes]:
    """安全发起 HTTP(S) 请求：校验协议/IP、重校验重定向、跨站剥离凭据并限制体积。"""
    if isinstance(req_or_url, str):
        req = urllib.request.Request(req_or_url)
    else:
        req = req_or_url
    validate_http_url(
        req.full_url,
        allow_private=allow_private,
        allowed_hosts=allowed_hosts,
        reject_fragment=True,
    )
    opener = _build_safe_opener(
        allow_private=allow_private,
        allowed_hosts=allowed_hosts,
        allow_redirects=allow_redirects,
        strip_auth_on_redirect=strip_auth_on_redirect,
    )
    with opener.open(req, timeout=timeout) as resp:
        status = getattr(resp, "status", None) or resp.getcode() or 200
        hdrs = {k.lower(): v for k, v in resp.headers.items()} if resp.headers else {}
        body = read_limited(resp, max_bytes)
        return int(status), hdrs, body


def validate_cli_command(raw_cmd) -> List[str]:
    """校验本地 CLI 命令：仅允许白名单工具，禁止路径穿越、危险参数与 {{prompt}} 注入。"""
    if isinstance(raw_cmd, str):
        try:
            tokens = shlex.split(raw_cmd)
        except ValueError as exc:
            raise ValueError("CLI 命令语法非法：%s" % exc)
    elif isinstance(raw_cmd, (list, tuple)):
        tokens = list(raw_cmd)
    else:
        raise ValueError("CLI 命令必须是字符串或参数列表")

    if not tokens:
        raise ValueError("CLI 命令不能为空")

    cleaned: List[str] = []
    for tok in tokens:
        if not isinstance(tok, str):
            raise ValueError("CLI 参数必须为字符串")
        if re.search(r"[\r\n\x00]", tok):
            raise ValueError("CLI 参数包含非法控制字符")
        if "{{prompt}}" in tok:
            raise ValueError("CLI 参数不允许使用 {{prompt}}（提示词统一通过 stdin 传递）")
        if tok in _FORBIDDEN_CLI_FLAGS:
            raise ValueError("CLI 参数包含被禁止的危险选项：%s" % tok)
        cleaned.append(tok)

    exe = cleaned[0]
    base = os.path.basename(exe)
    if base not in ALLOWED_CLI_BINARIES:
        raise ValueError(
            "CLI 命令不在白名单内：%s（仅允许 %s）"
            % (base, ", ".join(sorted(ALLOWED_CLI_BINARIES)))
        )
    if os.path.sep in exe or (os.path.altsep and os.path.altsep in exe):
        resolved = shutil.which(base)
        if not resolved or os.path.realpath(exe) != os.path.realpath(resolved):
            raise ValueError("CLI 路径必须指向 PATH 中受信任的 %s 可执行文件" % base)
    return cleaned
