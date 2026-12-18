#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""贴吧监控告警规则匹配、站内分发与邮件预留通知器（零第三方依赖，Python 3.8+ 标准库）。

默认邮箱通道处于未接入（enabled=False）状态：命中规则时写入站内提醒并生成标准中文邮件预览，
绝不发起任何 SMTP 网络连接；日后填写 SMTP 参数并开启 enabled=True 即可自动异步发信。
"""
from __future__ import annotations

import email.utils
import ipaddress
import logging
import os
import re
import smtplib
import sqlite3
import ssl
import threading
import time
import uuid
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Deque, Dict, List, NamedTuple, Optional, Set, Tuple

from . import util

VALID_SECURITY = frozenset({"ssl", "starttls", "none"})
MAX_PENDING_EMAILS = 64

_DIGITS_RE = re.compile(r"^[0-9]+$")
_ADDR_SPLIT_RE = re.compile(r"[,，;；\s]+")
_CTRL_PWD_RE = re.compile(r"[\r\n\x00]+")
_HOSTNAME_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)
_EMAIL_ADDR_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
_IP_PREFIX_RE = re.compile(r"^\s*ip\s*属地\s*[:：]?\s*", re.IGNORECASE)
_ADMIN_SUFFIXES = ("特别行政区", "自治区", "省", "市")
_EVENT_LABELS = {
    "post": "新主题帖",
    "reply": "新回复",
    "ip_change": "IP 属地变更",
}


# ------------------------------------------------------------ 配置规范化与脱敏
def _sanitize_password(raw) -> str:
    """清理密码中的 CR/LF/NUL，但保留合法首尾空格。"""
    if raw is None:
        return ""
    return _CTRL_PWD_RE.sub("", str(raw))


def _parse_addr_list(raw) -> List[str]:
    tokens = util.split_tokens(
        raw,
        max_items=50,
        max_len=254,
        split_re=_ADDR_SPLIT_RE,
        split_items=True,
    )
    out: List[str] = []
    seen: Set[str] = set()
    for tok in tokens:
        cleaned = util.sanitize_header(tok)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def _is_email_configured(email_cfg: dict) -> bool:
    return bool(
        email_cfg.get("smtp_host")
        and email_cfg.get("to_addrs")
        and (email_cfg.get("from_addr") or email_cfg.get("username"))
        and (bool(email_cfg.get("password")) or not email_cfg.get("username"))
    )


def normalize_notify_config(raw: Optional[dict]) -> dict:
    """规范化提醒与邮箱配置，补齐默认键并清理非法控制字符。"""
    src = raw if isinstance(raw, dict) else {}
    email_src = src.get("email") if isinstance(src.get("email"), dict) else {}
    if not email_src and any(
        k in src for k in ("smtp_host", "smtp_port", "security", "from_addr", "to_addrs")
    ):
        email_src = src

    sec = str(email_src.get("security") or "ssl").strip().lower()
    if sec not in VALID_SECURITY:
        sec = "ssl"

    port = util.safe_int(email_src.get("smtp_port"), 465)
    if port < 1 or port > 65535:
        port = 465

    raw_prefix = email_src.get("subject_prefix")
    if raw_prefix is None:
        prefix = "[贴吧监控]"
    else:
        prefix = util.sanitize_header(str(raw_prefix))[:80]

    return {
        "browser_notify": bool(src.get("browser_notify", True)),
        "email": {
            "enabled": bool(email_src.get("enabled", False)),
            "smtp_host": util.sanitize_header(str(email_src.get("smtp_host") or "")),
            "smtp_port": port,
            "security": sec,
            "username": util.sanitize_header(str(email_src.get("username") or "")),
            "password": _sanitize_password(email_src.get("password")),
            "from_addr": util.sanitize_header(str(email_src.get("from_addr") or "")),
            "to_addrs": _parse_addr_list(email_src.get("to_addrs")),
            "subject_prefix": prefix,
        },
    }


def public_notify_config(raw: Optional[dict]) -> dict:
    """脱敏回显提醒配置：绝不暴露明文 password，仅返回 has_password 与 password_hint。"""
    cfg = normalize_notify_config(raw)
    email_cfg = cfg["email"]
    pwd = email_cfg["password"]
    hint = ""
    if pwd:
        hint = util.mask_secret(pwd) or ("*" * min(len(pwd), 8))
    return {
        "browser_notify": cfg["browser_notify"],
        "email": {
            "enabled": email_cfg["enabled"],
            "smtp_host": email_cfg["smtp_host"],
            "smtp_port": email_cfg["smtp_port"],
            "security": email_cfg["security"],
            "username": email_cfg["username"],
            "has_password": bool(pwd),
            "password_hint": hint,
            "from_addr": email_cfg["from_addr"],
            "to_addrs": list(email_cfg["to_addrs"]),
            "subject_prefix": email_cfg["subject_prefix"],
            "configured": _is_email_configured(email_cfg),
        },
    }


# ------------------------------------------------------------ SMTP 与邮箱校验
def allow_private_smtp() -> bool:
    """默认严格拦截内网/回环 SMTP，仅在显式设置 GUATAN_ALLOW_PRIVATE_SMTP=1 时放行。"""
    val = os.environ.get("GUATAN_ALLOW_PRIVATE_SMTP", "").strip().lower()
    return val in ("1", "true", "yes", "on")


def validate_email_addr(addr: str) -> str:
    """严格校验单个邮箱地址，拒绝控制字符、空白、逗号多地址注入及非法格式。"""
    raw = "" if addr is None else str(addr)
    if re.search(r"[\r\n\x00\t]", raw):
        raise ValueError("邮箱地址包含非法控制字符")
    stripped = raw.strip()
    if not stripped or len(stripped) > 254:
        raise ValueError("邮箱地址为空或过长")
    if any(ch.isspace() for ch in stripped) or any(sep in stripped for sep in (",", ";", "，", "；")):
        raise ValueError("邮箱地址格式非法：%s" % stripped[:80])
    realname, parsed = email.utils.parseaddr(stripped)
    if realname or parsed != stripped or not _EMAIL_ADDR_RE.fullmatch(parsed):
        raise ValueError("邮箱地址格式非法：%s" % stripped[:80])
    return parsed


def is_valid_email_addr(addr: str) -> bool:
    try:
        validate_email_addr(addr)
        return True
    except ValueError:
        return False


def validate_smtp_host(
    host: str,
    port: int = 465,
    resolve_dns: bool = True,
    allow_private: Optional[bool] = None,
) -> str:
    """校验 SMTP 主机名与端口，防止控制字符注入与 SSRF 指向保留/私网地址。"""
    raw = "" if host is None else str(host)
    if re.search(r"[\r\n\x00\t]", raw):
        raise util.UrlSafetyError("SMTP 主机包含非法控制字符")
    stripped = raw.strip()
    if not stripped:
        raise util.UrlSafetyError("SMTP 主机不能为空")
    if any(ch.isspace() for ch in stripped):
        raise util.UrlSafetyError("SMTP 主机不能包含空白字符")
    if any(tok in stripped for tok in ("://", "/", "\\", "@", "?", "#")):
        raise util.UrlSafetyError("SMTP 主机格式非法，请仅填写域名或 IP")

    port_i = util.safe_int(port, 0)
    if port_i < 1 or port_i > 65535:
        raise util.UrlSafetyError("SMTP 端口必须在 1 到 65535 之间")

    candidate = stripped.lower().rstrip(".")
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if not candidate:
        raise util.UrlSafetyError("SMTP 主机不能为空")

    try:
        ipaddress.ip_address(candidate)
    except ValueError:
        if not _HOSTNAME_RE.fullmatch(candidate):
            raise util.UrlSafetyError("SMTP 主机格式非法：%s" % stripped)

    if resolve_dns:
        allow_priv = allow_private_smtp() if allow_private is None else bool(allow_private)
        ips = util.resolve_ips(candidate, port_i)
        for ip in ips:
            if util.is_forbidden_always(ip):
                raise util.UrlSafetyError("禁止连接保留或云元数据 SMTP 地址：%s" % ip)
            if not allow_priv and not util.is_public_ip(ip):
                raise util.UrlSafetyError("禁止连接内网或回环 SMTP 地址：%s" % ip)

    return candidate


# ------------------------------------------------------------ 规则匹配引擎
def _norm_ip(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return _IP_PREFIX_RE.sub("", text).strip()


def _ip_matches(filter_token: str, cand_ip: str) -> bool:
    f_raw = _norm_ip(filter_token)
    c_raw = _norm_ip(cand_ip)
    if not f_raw or not c_raw:
        return False
    f_low = f_raw.lower()
    c_low = c_raw.lower()
    if f_low in c_low:
        return True
    for suffix in _ADMIN_SUFFIXES:
        if f_low.endswith(suffix) and len(f_low) > len(suffix):
            stem = f_low[:-len(suffix)]
            if len(stem) >= 2 and stem in c_low:
                return True
    return False


def forum_matches(scope_key: str, forum: str) -> bool:
    """比较吧名是否匹配（忽略大小写与末尾单字「吧」）。"""
    sk = str(scope_key or "").strip().lower()
    fm = str(forum or "").strip().lower()
    if not sk or not fm:
        return False
    if sk == fm:
        return True
    if sk.endswith("吧") and len(sk) > 1 and sk[:-1] == fm:
        return True
    if fm.endswith("吧") and len(fm) > 1 and fm[:-1] == sk:
        return True
    return False


def _author_id(candidate: dict) -> int:
    """取内部数字 ID，兼容只带 user_id 的历史候选。"""
    raw = str(candidate.get("author_id") or "").strip()
    if raw in ("", "0"):
        raw = str(candidate.get("user_id") or "").strip()
    return util.safe_sqlite_int(raw) if _DIGITS_RE.fullmatch(raw) else 0


def _user_token_matches(token: str, candidate: dict) -> bool:
    tok = str(token or "").strip()
    if not tok:
        return False
    cand_uid = _author_id(candidate)
    cand_uid_str = str(cand_uid) if cand_uid > 0 else ""
    cand_tuid = str(candidate.get("tieba_uid") or "").strip()
    if _DIGITS_RE.fullmatch(tok):
        if (cand_uid_str and tok == cand_uid_str) or (cand_tuid and tok == cand_tuid):
            return True
    tok_low = tok.lower()
    cand_author = str(candidate.get("author") or candidate.get("user") or "").strip().lower()
    cand_name = str(candidate.get("author_name") or "").strip().lower()
    return bool((cand_author and tok_low == cand_author) or (cand_name and tok_low == cand_name))


def _clean_filters(raw) -> List[str]:
    return util.split_tokens(raw, max_items=0, max_len=0)


def _scope_matches(scope_kind: str, scope_key: str, candidate: dict,
                   cand_forum: str, cand_tid: int) -> bool:
    if scope_kind == "all":
        return True
    if scope_kind == "forum":
        return forum_matches(scope_key, cand_forum)
    if scope_kind == "thread":
        rule_tid = util.parse_tid(scope_key) or util.safe_int(scope_key, 0)
        return bool(rule_tid and cand_tid == rule_tid)
    if scope_kind == "user":
        uid = _author_id(candidate)
        return uid > 0 and bool(_DIGITS_RE.fullmatch(scope_key)) and util.safe_sqlite_int(scope_key) == uid
    return False


def _collect_match_reasons(
    rule: dict,
    candidate: dict,
    ev: str,
    scope_kind: str,
    scope_key: str,
    cand_ip: str,
    cand_author: str,
    cand_author_name: str,
    haystack: str,
) -> Optional[List[str]]:
    ip_filters = _clean_filters(rule.get("ip_filters"))
    user_filters = _clean_filters(rule.get("user_filters"))
    keyword_filters = _clean_filters(rule.get("keyword_filters"))
    reasons: List[str] = []

    if ip_filters:
        matched_ip = next((cand_ip or tok for tok in ip_filters if _ip_matches(tok, cand_ip)), None)
        if not matched_ip:
            return None
        reasons.append("IP属地:%s" % matched_ip)

    if user_filters:
        matched_user = next(
            (cand_author or cand_author_name or tok for tok in user_filters if _user_token_matches(tok, candidate)),
            None,
        )
        if not matched_user:
            return None
        reasons.append("用户:%s" % matched_user)

    if keyword_filters:
        matched_kw = next((kw for kw in keyword_filters if kw.lower() in haystack), None)
        if not matched_kw:
            return None
        reasons.append("关键词:%s" % matched_kw)

    if not reasons:
        if scope_kind == "user":
            if ev == "ip_change":
                reasons.append("盯人IP变更:%s" % (cand_ip or "未知"))
            else:
                reasons.append("盯人动态:%s" % (cand_author or cand_author_name or scope_key))
        elif ev == "ip_change":
            reasons.append("IP属地变更:%s" % (cand_ip or "未知"))
        else:
            return None
    return reasons


def match_rules(rules: List[dict], candidate: dict) -> List[Tuple[dict, List[str]]]:
    """将单条发帖/回复/IP变更候选与规则列表匹配，返回 [(rule, reasons), ...]。"""
    if not rules or not isinstance(candidate, dict):
        return []

    ev = str(candidate.get("event_kind") or "post").strip().lower()
    cand_forum = str(candidate.get("forum") or "").strip()
    cand_tid = util.safe_int(candidate.get("tid"), 0)
    cand_ip = _norm_ip(str(candidate.get("ip_address") or candidate.get("new_ip") or ""))
    cand_author = str(candidate.get("author") or candidate.get("user") or "").strip()
    cand_author_name = str(candidate.get("author_name") or "").strip()
    haystack = "\n".join(
        part for part in (
            str(candidate.get("title") or ""),
            str(candidate.get("content") or ""),
            str(candidate.get("summary") or ""),
        )
        if part
    ).lower()

    hits: List[Tuple[dict, List[str]]] = []
    for rule in rules:
        if not isinstance(rule, dict) or not rule.get("enabled", True):
            continue
        target_events = [
            e.lower() for e in _clean_filters(rule.get("target_events") or ["post", "reply"])
        ]
        if ev not in target_events:
            continue
        scope_kind = str(rule.get("scope_kind") or "all").strip().lower()
        scope_key = str(rule.get("scope_key") or "").strip()
        if not _scope_matches(scope_kind, scope_key, candidate, cand_forum, cand_tid):
            continue
        reasons = _collect_match_reasons(
            rule, candidate, ev, scope_kind, scope_key,
            cand_ip, cand_author, cand_author_name, haystack,
        )
        if reasons:
            hits.append((rule, reasons))
    return hits


# ------------------------------------------------------------ 邮件渲染与通道
def render_email_preview(
    alert: dict,
    email_cfg: Optional[dict] = None,
) -> Tuple[str, str]:
    """生成防 CRLF 注入的标准中文邮件主题与结构化纯文本正文。"""
    wrapped = (
        {"email": email_cfg}
        if isinstance(email_cfg, dict) and "email" not in email_cfg
        else email_cfg
    )
    cfg = normalize_notify_config(wrapped)["email"]
    prefix = util.sanitize_header(cfg.get("subject_prefix") or "[贴吧监控]")

    ev = str(alert.get("event_kind") or "post").strip().lower()
    ev_label = _EVENT_LABELS.get(ev, ev or "动态提醒")
    rule_name = util.sanitize_header(str(alert.get("rule_name") or "未命名规则"))
    author = util.sanitize_header(str(alert.get("author") or ""))
    author_id = util.safe_int(alert.get("author_id"), 0)
    ip_addr = util.sanitize_header(str(alert.get("ip_address") or ""))
    forum = util.sanitize_header(str(alert.get("forum") or ""))
    title = util.sanitize_header(str(alert.get("title") or ""))
    tid = util.safe_int(alert.get("tid"), 0)
    floor_no = util.safe_int(alert.get("floor"), 0)
    sub_id = util.safe_int(alert.get("sub_id"), 0)
    url = util.sanitize_header(str(alert.get("url") or ""))
    if not url and tid > 0:
        url = "https://tieba.baidu.com/p/%d" % tid

    reasons = alert.get("matched_reasons")
    if isinstance(reasons, list):
        reason_text = " / ".join(util.sanitize_header(str(r)) for r in reasons if str(r).strip())
    else:
        reason_text = util.sanitize_header(str(reasons or ""))
    if not reason_text:
        reason_text = "规则命中"

    created_at = util.safe_float(alert.get("created_at"), 0.0) or time.time()
    time_text = util.fmt_full(created_at) or util.fmt_full(time.time())

    raw_summary = (
        str(alert.get("summary") or alert.get("content") or title or "")
        .replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    )
    summary = raw_summary.strip() or "（无正文摘要）"

    subject_parts = [p for p in (prefix, ev_label, rule_name) if p]
    if author:
        subject_parts.append("@%s" % author)
    elif title:
        subject_parts.append(util.one_line(title, 40))
    subject = util.sanitize_header(" · ".join(subject_parts))[:180]

    author_line = author or "匿名"
    if author_id > 0:
        author_line += " (UID: %d)" % author_id

    loc_parts: List[str] = []
    if forum:
        loc_parts.append("%s吧" % forum if not forum.endswith("吧") else forum)
    if title:
        loc_parts.append("《%s》" % title)
    if tid > 0:
        loc_parts.append("TID:%d" % tid)
    if floor_no > 0:
        loc_parts.append("#%d楼%s" % (floor_no, " (楼中楼)" if sub_id > 0 else ""))
    loc_line = " / ".join(loc_parts) if loc_parts else "全站监控"

    lines = [
        "【贴吧监控提醒】",
        "----------------------------------------",
        "触发时间：%s" % time_text,
        "命中规则：%s" % rule_name,
        "动态类型：%s" % ev_label,
        "命中依据：%s" % reason_text,
        "发帖用户：%s" % author_line,
        "IP 属地：%s" % (ip_addr or "未知"),
        "位置信息：%s" % loc_line,
        "----------------------------------------",
        "内容摘要：",
        summary,
    ]
    if url:
        lines.extend(["", "原帖链接：%s" % url])
    lines.extend(["", "-- 由瓜田雷达本地贴吧监控引擎生成"])
    body = "\n".join(lines).replace("\r", "").replace("\x00", "")
    return subject, body


class _PartialAcceptance(NamedTuple):
    """保持通道原有的 (ok, note) 解包格式，供分发器单独记录部分接受。"""
    ok: bool
    note: str


class EmailChannel:
    """标准库 SMTP 邮件通知通道（默认未启用时不建立任何网络连接）。"""

    def __init__(self, timeout: float = 15.0) -> None:
        self.timeout = max(3.0, float(timeout))

    @staticmethod
    def _send_message(server, msg: EmailMessage, sender: str, recipients: List[str]) -> Tuple[bool, str]:
        def submit(addresses: List[str]) -> dict:
            try:
                refused = server.send_message(msg, from_addr=sender, to_addrs=addresses)
            except smtplib.SMTPRecipientsRefused as exc:
                return {addr: exc.recipients.get(addr, (0, b"")) for addr in addresses}
            return {addr: refused[addr] for addr in addresses if addr in refused}

        rejected = submit(recipients)
        # 同一信封中已被接受的地址不能再次投递。临时拒收只重试一次，保留 Message-ID。
        retry = [addr for addr, (code, _) in rejected.items() if 400 <= code < 500]
        retry_unknown = False
        if retry:
            msg.replace_header("To", ", ".join(retry))
            try:
                remaining = submit(retry)
            except (smtplib.SMTPException, OSError):
                retry_unknown = True
            else:
                for addr in retry:
                    if addr not in remaining:
                        del rejected[addr]

        if not rejected:
            return True, "SMTP 已接受全部 %d 个收件地址，最终送达以收件箱为准" % len(recipients)
        accepted = len(recipients) - len(rejected)
        reason = "重试结果未知或被拒收" if retry_unknown else "拒收"
        note = "SMTP 接受 %d/%d 个收件地址，%s：%s" % (
            accepted, len(recipients), reason, ", ".join(rejected),
        )
        if accepted:
            return _PartialAcceptance(False, "部分接受，" + note)
        return False, note

    def send(self, alert: dict, notify_cfg: dict) -> Tuple[bool, str]:
        cfg = normalize_notify_config(notify_cfg)
        email_cfg = cfg["email"]
        if not email_cfg["enabled"]:
            return False, "邮箱暂未接入"

        password = email_cfg["password"]
        secrets = [password] if password else ()
        host = email_cfg["smtp_host"]
        port = email_cfg["smtp_port"]
        security = email_cfg["security"]
        username = email_cfg["username"]
        from_addr = email_cfg["from_addr"] or username
        to_addrs = list(email_cfg["to_addrs"])

        if not _is_email_configured(email_cfg):
            return False, "邮箱配置不完整（需填写 SMTP 主机、发件人、收件人及认证密码）"

        try:
            clean_host = validate_smtp_host(host, port, resolve_dns=True)
        except util.UrlSafetyError as exc:
            return False, util.scrub_secrets(str(exc), secrets)

        try:
            clean_from = validate_email_addr(from_addr)
        except ValueError:
            return False, "发件人邮箱地址格式非法"

        clean_to: List[str] = []
        for addr in to_addrs:
            try:
                clean_to.append(validate_email_addr(addr))
            except ValueError:
                return False, "收件人邮箱地址格式非法：%s" % util.sanitize_header(addr)[:80]

        subject = util.sanitize_header(str(alert.get("email_subject") or ""))
        body = str(alert.get("email_body") or "")
        if not subject or not body:
            subject, body = render_email_preview(alert, email_cfg)

        msg = EmailMessage()
        msg["Subject"] = util.sanitize_header(subject)
        msg["From"] = clean_from
        msg["To"] = ", ".join(clean_to)
        msg["Date"] = email.utils.formatdate(localtime=True)
        msg["Message-ID"] = email.utils.make_msgid()
        msg.set_content(body.replace("\r\n", "\n").replace("\r", "\n"), subtype="plain", charset="utf-8")

        delivery = None
        try:
            if security == "ssl":
                session = smtplib.SMTP_SSL(
                    clean_host, port, timeout=self.timeout, context=ssl.create_default_context(),
                )
            else:
                session = smtplib.SMTP(clean_host, port, timeout=self.timeout)
            with session as server:
                if security != "ssl":
                    server.ehlo()
                    if security == "starttls":
                        server.starttls(context=ssl.create_default_context())
                        server.ehlo()
                if username:
                    server.login(username, password)
                delivery = self._send_message(server, msg, clean_from, clean_to)
        except Exception as exc:
            # QUIT 失败时仍以已收到的 SMTP 接受结果为准。
            if delivery is not None:
                return delivery
            err = util.scrub_secrets("%s: %s" % (type(exc).__name__, exc), secrets)
            return False, err[:400]
        return delivery


# ------------------------------------------------------------ 告警分发器
def reply_content_hash(item: dict) -> str:
    """盯人已见记录与告警共用完整正文摘要，折叠空白以兼容不同接口的排版。"""
    return util.sha1(util.one_line(item.get("content") or item.get("summary") or "", limit=0))


def _email_route_hash(email_cfg: dict) -> str:
    """恢复队列时核对原始收发配置，密码轮换不改变投递目标。"""
    return util.sha1(util.json_dumps([
        email_cfg["smtp_host"], email_cfg["smtp_port"], email_cfg["security"],
        email_cfg["username"], email_cfg["from_addr"], sorted(email_cfg["to_addrs"]),
    ]))


def _email_target(email_cfg: dict) -> dict:
    """历史预览只保存脱敏地址，实际信封始终使用核对过的配置。"""
    def masked(address: str) -> str:
        if not address:
            return ""
        if not _EMAIL_ADDR_RE.fullmatch(address):
            return "***"
        local, domain = address.split("@")
        return (local[:1] if len(local) > 1 else "") + "***@" + domain

    return {
        "from_addr": masked(email_cfg["from_addr"] or email_cfg["username"]),
        "to_addrs": [masked(addr) for addr in email_cfg["to_addrs"]],
    }


_UNKNOWN_DELIVERY = ("email_unknown", "关停超时，SMTP 接受结果未知")


@dataclass(eq=False)
class _EmailTask:
    alert_id: Optional[int]
    started: bool = False
    detached: bool = False


class AlertDispatcher:
    """规则评估、去重防刷屏、站内入库与有界异步邮件分发器。"""

    def __init__(
        self,
        db,
        logger: Optional[logging.Logger] = None,
        email_channel: Optional[EmailChannel] = None,
        max_workers: int = 2,
        max_pending_emails: int = MAX_PENDING_EMAILS,
    ) -> None:
        self.db = db
        self.log = logger or logging.getLogger("guatan.notifier")
        self.email_channel = email_channel or EmailChannel()
        self._max_workers = max(1, min(4, util.safe_int(max_workers, 2)))
        self._max_pending_emails = max(1, util.safe_int(max_pending_emails, MAX_PENDING_EMAILS))
        self._pool_lock = threading.RLock()
        self._pool_cond = threading.Condition(self._pool_lock)
        self._shutdown_flag = False
        self._futures: Dict[Future, _EmailTask] = {}
        self._test_emails: Set[_EmailTask] = set()
        self._delivery_results: Dict[int, Tuple[str, str]] = {}
        self._retries: Deque[int] = deque()
        self._pool: Optional[ThreadPoolExecutor] = ThreadPoolExecutor(
            max_workers=self._max_workers,
            thread_name_prefix="notify",
        )

    @property
    def _pending_emails(self) -> int:
        return len(self._futures) + len(self._test_emails)

    def start(self) -> None:
        with self._pool_cond:
            self._shutdown_flag = False
            if self._pool is None or getattr(self._pool, "_shutdown", False):
                self._pool = ThreadPoolExecutor(
                    max_workers=self._max_workers,
                    thread_name_prefix="notify",
                )
            self.retry_pending_emails()

    def retry_pending_emails(self) -> None:
        """启动及监控循环定期调用。每轮只扫描一次，领取失败留给下一轮。"""
        with self._pool_cond:
            if self._shutdown_flag:
                return
            self._flush_delivery_results()
            if self._retries:
                return
            rows = self.db._all(
                "SELECT id, delivery_status FROM alerts"
                " WHERE delivery_status IN ('email_queued', 'email_cancelled') ORDER BY id"
            )
            if not rows:
                return
            email_cfg = self._notify_cfg()["email"]
            if not email_cfg["enabled"] or not _is_email_configured(email_cfg):
                if any(row["delivery_status"] == "email_queued" for row in rows):
                    self.db._exec(
                        "UPDATE alerts SET delivery_status='email_cancelled', delivery_note=?"
                        " WHERE delivery_status='email_queued'",
                        ("邮箱未启用或配置不完整，暂缓补发",),
                    )
                return
            registered = {task.alert_id for task in self._futures.values() if not task.detached}
            self._retries = deque(row["id"] for row in rows if row["id"] not in registered)
            self._resume_emails()

    def _update_queued_email(self, alert_id: int, status: str, note: str, payload: Optional[dict] = None) -> bool:
        """只转换尚未发送的记录，避免重复启动、删除或并发领取后重复投递。"""
        return bool(self.db._exec(
            "UPDATE alerts SET delivery_status=?, delivery_note=?, payload=COALESCE(?, payload) WHERE id=?"
            " AND delivery_status IN ('email_queued', 'email_cancelled')",
            (status, note, util.json_dumps(payload) if payload is not None else None, alert_id),
        ).rowcount)

    def _save_delivery_result(self, alert_id: int, status: str, note: str) -> None:
        """SMTP 已经执行，写库失败时只补写结果，不能再发一次。"""
        try:
            self.db.update_alert_delivery(alert_id, status, note)
        except sqlite3.Error:
            self._delivery_results[alert_id] = (status, note)
            self.log.exception("告警 #%d 邮件结果待补写", alert_id)
        else:
            self._delivery_results.pop(alert_id, None)

    def _flush_delivery_results(self) -> None:
        for alert_id, result in list(self._delivery_results.items()):
            self._save_delivery_result(alert_id, *result)
            if alert_id in self._delivery_results:
                break

    def _resume_emails(self) -> None:
        """持有队列锁时按空闲容量补发，防止积压超过线程池上限。"""
        while self._retries and not self._shutdown_flag and self._pending_emails < self._max_pending_emails:
            if not self._submit_email(self._retries.popleft()):
                self._retries.clear()
                break

    def shutdown(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + max(0.0, util.safe_float(timeout, 5.0))
        with self._pool_cond:
            self._shutdown_flag = True
            self._retries.clear()
            pool = self._pool
            self._pool = None
            while any(not task.detached for task in self._futures.values()) or any(
                not task.detached for task in self._test_emails
            ):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._pool_cond.wait(timeout=remaining)
            timed_out = self._pending_emails > 0
            for fut, task in list(self._futures.items()):
                if task.detached or fut.cancel():
                    continue
                if fut.done():
                    self._on_email_done(fut)
                    continue
                # 关库前持久化结果。超时任务保留计数，返回后仅释放队列名额。
                task.detached = True
                if task.started:
                    self._save_delivery_result(task.alert_id, *_UNKNOWN_DELIVERY)
                else:
                    self._update_queued_email(task.alert_id, "email_cancelled", "服务停止，邮件尚未发送")
            for task in self._test_emails:
                if not task.detached:
                    task.detached = True
                    if task.alert_id is not None:
                        self._save_delivery_result(task.alert_id, *_UNKNOWN_DELIVERY)
            self._flush_delivery_results()
        if pool is not None:
            wait_pool = not timed_out
            try:
                pool.shutdown(wait=wait_pool, cancel_futures=True)
            except TypeError:
                pool.shutdown(wait=wait_pool)

    def _notify_cfg(self) -> dict:
        raw = self.db.get_config("notify", {}) or {}
        return normalize_notify_config(raw)

    @staticmethod
    def _dedupe_key_for(candidate: dict) -> str:
        ev = str(candidate.get("event_kind") or "post").strip().lower()
        tid = util.safe_int(candidate.get("tid"), 0)
        floor_no = util.safe_int(candidate.get("floor"), 0)
        sub_id = util.safe_int(candidate.get("sub_id"), 0)
        pid = util.safe_int(candidate.get("pid"), 0)
        author_id = _author_id(candidate)
        explicit = str(candidate.get("dedupe_key") or "").strip()

        if ev == "post" and tid > 0:
            return "post:%d" % tid
        if ev == "reply":
            # 盯帖的楼中楼 pid 指向父楼，盯人接口则直接给出该回复自身的 ID。
            reply_id = sub_id if sub_id > 0 else pid
            if tid > 0 and reply_id > 0:
                return "reply:%d:%d" % (tid, reply_id)
            identity = author_id or str(
                candidate.get("tieba_uid") or candidate.get("author_name")
                or candidate.get("author") or candidate.get("user") or ""
            ).strip()
            fields = [
                identity, util.safe_int(candidate.get("ts")), reply_content_hash(candidate),
                floor_no, reply_id, explicit,
            ]
            return "reply:%d:fallback:%s" % (tid, util.sha1(util.json_dumps(fields)))
        if explicit:
            return explicit[:200]
        ip = _norm_ip(str(candidate.get("ip_address") or ""))
        if ev == "ip_change":
            old_ip = _norm_ip(str(candidate.get("old_ip") or ""))
            if old_ip:
                return "ip_change:%d:%s->%s" % (author_id, old_ip, ip)
            return "ip:%d:%s" % (author_id, ip)
        if pid > 0:
            return "%s:%d:%d" % (ev, tid, pid)
        return "%s:%d:%d" % (ev, tid, author_id)

    @staticmethod
    def _resolve_delivery(channels: Set[str], email_cfg: dict, email_ready: bool) -> Tuple[str, str]:
        if "email" not in channels:
            return "in_app_only", "仅站内提醒"
        if not email_cfg["enabled"]:
            return "email_preview", "邮箱暂未接入，已生成标准邮件预览"
        if not email_ready:
            return "email_failed", "邮箱配置不完整，无法发送邮件"
        return "email_queued", "邮件排队发送中"

    @staticmethod
    def _finalize_draft(draft: dict, email_cfg: dict) -> dict:
        subject, body = render_email_preview(draft, email_cfg)
        draft["email_subject"] = subject
        draft["email_body"] = body
        if draft.get("delivery_status") in ("email_queued", "email_pending"):
            draft["payload"]["email_target"] = _email_target(email_cfg)
        return draft

    def _send_email(self, alert: dict, notify_cfg: dict) -> Tuple[str, str]:
        try:
            result = self.email_channel.send(alert, notify_cfg)
            ok, note = result
            if isinstance(result, _PartialAcceptance):
                return "email_partial", note
            return ("email_sent" if ok else "email_failed"), note
        except Exception as exc:
            pwd = str((notify_cfg.get("email") or {}).get("password") or "")
            note = util.scrub_secrets("%s: %s" % (type(exc).__name__, exc), [pwd] if pwd else ())
            return "email_failed", note[:400]

    def _claim_email(self, alert_id: int) -> Optional[Tuple[dict, dict]]:
        """同一事务核对配置并领取，事务提交后才允许访问 SMTP。"""
        with self.db.atomic():
            alert = self.db.get_alert(alert_id)
            if not alert or alert["delivery_status"] not in ("email_queued", "email_cancelled"):
                return None
            notify_cfg = self._notify_cfg()
            email_cfg = notify_cfg["email"]
            if not email_cfg["enabled"] or not _is_email_configured(email_cfg):
                self._update_queued_email(alert_id, "email_cancelled", "邮箱未启用或配置不完整，暂缓补发")
                return None
            payload = alert["payload"]
            if payload.get("email_route") != _email_route_hash(email_cfg):
                self._update_queued_email(alert_id, "email_failed", "收发配置已变更，已停止自动补发")
                return None
            # 只有路由摘要的旧队列在领取时补齐脱敏快照。
            updated_payload = None
            if "email_target" not in payload:
                payload["email_target"] = _email_target(email_cfg)
                updated_payload = payload
            if not self._update_queued_email(alert_id, "email_pending", "正在通过 SMTP 发送", updated_payload):
                return None
        return alert, notify_cfg

    def _deliver_email_async(self, task: _EmailTask) -> Optional[Tuple[str, str]]:
        with self._pool_cond:
            if task.detached:
                return None
            claimed = self._claim_email(task.alert_id)
            if not claimed:
                return None
            task.started = True
        return self._send_email(*claimed)

    def _on_email_done(self, fut: Future) -> None:
        with self._pool_cond:
            task = self._futures.pop(fut, None)
            if task is None:
                return
            try:
                if task.detached:
                    return
                if fut.cancelled():
                    self._update_queued_email(task.alert_id, "email_cancelled", "服务停止，邮件尚未发送")
                    return
                result = fut.result()
                if result is not None:
                    status, note = result
                    self._save_delivery_result(task.alert_id, status, note)
                    if status != "email_sent":
                        self.log.warning("告警 #%d 邮件未全部接受：%s", task.alert_id, note)
            except Exception:
                self.log.exception("告警 #%d 邮件状态更新失败", task.alert_id)
            finally:
                self._pool_cond.notify_all()
                self._resume_emails()

    def _submit_email(self, alert_id: int) -> bool:
        with self._pool_cond:
            if self._shutdown_flag or self._pool is None:
                return False
            if any(task.alert_id == alert_id and not task.detached for task in self._futures.values()):
                return True
            if self._pending_emails >= self._max_pending_emails:
                return False
            task = _EmailTask(alert_id)
            try:
                fut = self._pool.submit(self._deliver_email_async, task)
            except RuntimeError:
                return False
            self._futures[fut] = task
            fut.add_done_callback(self._on_email_done)
        return True

    def evaluate_and_dispatch(self, candidates: List[dict]) -> List[dict]:
        """匹配启用规则、原子冷却去重落库并按通道分发通知，返回新生成的告警列表。"""
        if not candidates:
            return []
        rules = self.db.list_watch_rules(enabled_only=True)
        if not rules:
            return []

        notify_cfg = self._notify_cfg()
        email_cfg = notify_cfg["email"]
        email_ready = bool(email_cfg["enabled"] and _is_email_configured(email_cfg))

        created: List[dict] = []
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            matches = match_rules(rules, cand)
            if not matches:
                continue

            dedupe_key = self._dedupe_key_for(cand)
            outbox_id = cand.get("_outbox_id")
            outbox_args = {"outbox_id": outbox_id} if outbox_id is not None else {}
            tid = util.safe_int(cand.get("tid"), 0)
            floor_no = util.safe_int(cand.get("floor"), 0)
            sub_id = util.safe_int(cand.get("sub_id"), 0)
            author_id = _author_id(cand)
            author = str(cand.get("author") or cand.get("user") or cand.get("author_name") or "").strip()
            forum = str(cand.get("forum") or "").strip()
            title = str(cand.get("title") or "").strip()
            summary = util.clip(cand.get("summary") or cand.get("content") or title or "", 400)
            ip_address = _norm_ip(str(cand.get("ip_address") or ""))
            url = str(cand.get("url") or "").strip()
            if not url and tid > 0:
                url = "https://tieba.baidu.com/p/%d" % tid
            ev = str(cand.get("event_kind") or "post").strip().lower()

            for rule, reasons in matches:
                rule_id = int(rule["id"])
                cooldown = max(0, util.safe_int(rule.get("cooldown_sec"), 60))
                channels = {str(c).strip().lower() for c in (rule.get("notify_channels") or ["in_app"])}
                delivery_status, delivery_note = self._resolve_delivery(channels, email_cfg, email_ready)

                now = time.time()
                rule_name = str(rule.get("name") or ("规则 #%d" % rule_id)).strip()
                draft = self._finalize_draft({
                    "rule_id": rule_id,
                    "rule_name": rule_name,
                    "event_kind": ev,
                    "matched_reasons": reasons,
                    "title": title,
                    "summary": summary,
                    "forum": forum,
                    "tid": tid,
                    "floor": floor_no,
                    "sub_id": sub_id,
                    "author": author,
                    "author_id": author_id,
                    "ip_address": ip_address,
                    "url": url,
                    "read": False,
                    "delivery_status": delivery_status,
                    "delivery_note": delivery_note,
                    "dedupe_key": dedupe_key,
                    "created_at": now,
                    "payload": {
                        "source_id": cand.get("source_id"),
                        "ts": util.safe_int(cand.get("ts"), 0),
                        "old_ip": str(cand.get("old_ip") or ""),
                        "new_ip": str(cand.get("new_ip") or ""),
                    },
                }, email_cfg)
                if delivery_status == "email_queued":
                    draft["payload"]["email_route"] = _email_route_hash(email_cfg)

                event_desc = "命中规则「%s」：%s" % (
                    rule_name,
                    util.one_line(
                        " ".join(
                            p for p in (
                                "、".join(reasons[:3]),
                                ("@%s" % author) if author else "",
                                summary or title,
                            )
                            if p
                        ),
                        160,
                    ),
                )
                event_payload = {
                    "source_id": cand.get("source_id"),
                    "rule_id": rule_id,
                    "event_kind": ev,
                    "ip_address": ip_address,
                    "author": author,
                    "author_id": author_id,
                    "reasons": reasons,
                }
                saved = self.db.record_alert_atomic(
                    rule_id,
                    dedupe_key,
                    cooldown,
                    draft,
                    event_text=event_desc,
                    event_payload=event_payload,
                    **outbox_args,
                )
                if saved is None:
                    continue

                if delivery_status == "email_queued" and not self._submit_email(saved["id"]):
                    # 线程池满时保留数据库中的排队记录，下一轮按原目标补发。
                    if self._shutdown_flag:
                        self._update_queued_email(saved["id"], "email_cancelled", "服务停止，邮件尚未发送")
                        saved = self.db.get_alert(saved["id"]) or saved

                created.append(saved)

        return created

    def send_test_alert(self, rule_id: Optional[int] = None, send_email: bool = False) -> dict:
        """生成一条模拟提醒入库并附完整邮件预览；send_email=True 且邮箱启用时同步尝试发信。"""
        with self._pool_cond:
            if self._shutdown_flag:
                raise RuntimeError("通知服务已停止")
            saved, notify_cfg = self._create_test_alert(rule_id, send_email)
            if saved["delivery_status"] != "email_pending":
                return saved
            task = _EmailTask(saved["id"], started=True)
            self._test_emails.add(task)

        status, note = self._deliver_test_email(task, saved, notify_cfg)
        return dict(saved, delivery_status=status, delivery_note=note)

    def _create_test_alert(self, rule_id: Optional[int], send_email: bool) -> Tuple[dict, dict]:
        rule = self.db.get_watch_rule(int(rule_id)) if rule_id else None
        notify_cfg = self._notify_cfg()
        email_cfg = notify_cfg["email"]

        rule_name = (rule.get("name") or ("规则 #%s" % rule["id"])) if rule else "模拟监控规则"
        sample_ip = (rule.get("ip_filters") or ["浙江"])[0] if rule else "浙江"
        sample_author = (rule.get("user_filters") or ["瓜田测试员"])[0] if rule else "瓜田测试员"
        sample_forum = (
            rule["scope_key"]
            if rule and rule.get("scope_kind") == "forum" and rule.get("scope_key")
            else "吃瓜测试"
        )
        reasons = ["模拟测试触发"]
        if sample_ip:
            reasons.append("IP属地:%s" % sample_ip)

        channels = {str(c).strip().lower() for c in (rule.get("notify_channels") or ["in_app", "email"])} if rule else {"in_app", "email"}
        if send_email and email_cfg["enabled"]:
            delivery_status = "email_pending"
            delivery_note = "正在尝试发送测试邮件"
        elif "email" in channels:
            delivery_status = "email_preview"
            delivery_note = (
                "邮箱暂未接入，已生成标准邮件预览"
                if not email_cfg["enabled"]
                else "模拟测试提醒（未勾选发送真实邮件）"
            )
        else:
            delivery_status = "in_app_only"
            delivery_note = "仅站内提醒"

        draft = self._finalize_draft({
            "rule_id": int(rule["id"]) if rule else None,
            "rule_name": rule_name,
            "event_kind": "post",
            "matched_reasons": reasons,
            "title": "【模拟测试】来自 %s IP 的新动态提醒" % sample_ip,
            "summary": "这是一条用于验证站内提醒收件箱与邮件模板渲染效果的模拟动态，未访问外部网络。",
            "forum": sample_forum,
            "tid": 0,
            "floor": 0,
            "sub_id": 0,
            "author": sample_author,
            "author_id": 0,
            "ip_address": sample_ip,
            "url": "",
            "read": False,
            "delivery_status": delivery_status,
            "delivery_note": delivery_note,
            "dedupe_key": "test:%s" % uuid.uuid4().hex[:10],
            "created_at": time.time(),
            "payload": {"test": True},
        }, email_cfg)

        with self.db.atomic():
            saved = self.db.add_alert(draft)
            self.db.add_event(
                "alert",
                "模拟提醒测试：%s" % rule_name,
                payload={"alert_id": saved["id"], "rule_id": draft["rule_id"], "test": True},
            )
        return saved, notify_cfg

    def _deliver_test_email(self, task: _EmailTask, alert: dict, notify_cfg: dict) -> Tuple[str, str]:
        """同步测试和后台发送共用关停计数，超时返回后只释放名额。"""
        result = _UNKNOWN_DELIVERY
        try:
            result = self._send_email(alert, notify_cfg)
        finally:
            with self._pool_cond:
                self._test_emails.remove(task)
                self._pool_cond.notify_all()
                if task.detached:
                    result = _UNKNOWN_DELIVERY
                elif task.alert_id is not None:
                    self._save_delivery_result(task.alert_id, *result)
                self._resume_emails()
        return result

    def _test_email_sample(self, email_cfg: dict) -> dict:
        return self._finalize_draft({
            "rule_name": "邮件通道连通性测试",
            "event_kind": "post",
            "matched_reasons": ["通道测试", "IP属地:浙江"],
            "title": "【连通性测试】贴吧监控邮件模板预览",
            "summary": "当您启用 SMTP 邮箱并命中监控规则时，系统将按此标准模板自动发送告警邮件。",
            "forum": "测试吧",
            "tid": 0,
            "floor": 0,
            "author": "瓜田雷达",
            "author_id": 0,
            "ip_address": "浙江",
            "url": "",
            "created_at": time.time(),
        }, email_cfg)

    def test_email_channel(self, cfg: Optional[dict] = None) -> dict:
        """测试邮件通道：未启用邮箱返回模拟预览，启用时实际发送测试邮件。"""
        with self._pool_cond:
            if self._shutdown_flag:
                return {"ok": False, "delivery_status": "email_cancelled", "error": "通知服务已停止"}
            notify_cfg = self._notify_cfg() if cfg is None else normalize_notify_config(cfg)
            email_cfg = notify_cfg["email"]
            sample = self._test_email_sample(email_cfg)
            subject = sample["email_subject"]
            body = sample["email_body"]
            if not email_cfg["enabled"]:
                return {
                    "ok": True,
                    "preview_only": True,
                    "message": "邮箱暂未接入，以下为模拟邮件预览",
                    "subject": subject,
                    "body": body,
                }
            task = _EmailTask(None, started=True)
            self._test_emails.add(task)
        status, note = self._deliver_test_email(task, sample, notify_cfg)
        result = {
            "ok": status == "email_sent",
            "preview_only": False,
            "delivery_status": status,
            "message": note,
            "subject": subject,
            "body": body,
        }
        if status != "email_sent":
            result["error"] = note
        return result
