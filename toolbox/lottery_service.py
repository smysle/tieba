#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""贴吧工具箱 · Web 抽奖与可复核公证服务（零第三方依赖，Python 3.9+ 标准库）。

复用了根目录 lottery.py / tieba_parse.py / report.py 的核心算法与文件格式，
对外提供严格的 ID/路径隔离、确定性核验码（TL-XXXX-YYYY）、在线开奖（单次/分轮）
与离线/在线双重公证核验能力。
"""
from __future__ import annotations

import argparse
import base64
import copy
import datetime
import hashlib
import hmac
import io
import json
import math
import os
import re
import secrets
import stat
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT and _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import lottery  # noqa: E402
import report  # noqa: E402
import tieba_parse as tp  # noqa: E402
from toolbox import LotteryServiceError, confine_path, safe_confined_path  # noqa: E402

try:
    from gossip import util as gutil
except ModuleNotFoundError:  # pragma: no cover - 支持从仓库根目录直接导入
    _gossip_dir = os.path.join(_REPO_ROOT, "吃瓜雷达")
    if os.path.isdir(_gossip_dir) and _gossip_dir not in sys.path:
        sys.path.insert(0, _gossip_dir)
    from gossip import util as gutil

__all__ = [
    "LotteryService",
    "LotteryServiceError",
    "winner_verify_code",
    "mask_verify_code",
    "parse_draw_id",
    "parse_campaign_id",
    "VERIFY_CODE_RE",
    "DRAW_SLUG_RE",
    "CAMPAIGN_SLUG_RE",
    "ROUND_SLUG_RE",
]

VERIFY_CODE_RE = re.compile(r"\ATL-[A-Z2-7]{4}-[A-Z2-7]{4}\Z")
DRAW_SLUG_RE = re.compile(r"\A[A-Za-z0-9._\u4e00-\u9fff-]{1,120}\Z")
CAMPAIGN_SLUG_RE = re.compile(r"\Acampaign(?:_[A-Za-z0-9._-]{1,80})?\Z")
ROUND_SLUG_RE = re.compile(r"\Around_[0-9]{2,10}(?:_[0-9]+)?\Z")
_FLOOR_RANGE_RE = re.compile(r"\A\s*([0-9]+)\s*[-~,]\s*([0-9]+)\s*\Z")
_INT_RE = re.compile(r"\A-?[0-9]+\Z")
_HEX_RE = re.compile(r"\A[0-9a-fA-F]+\Z")
_BL_SPLIT_RE = re.compile(r"[\r\n,，]+")

_INVALID_ID_MSG = "无效的开奖记录标识"
_MAX_BLACKLIST_ITEMS = 2000
_MAX_BLACKLIST_ITEM_LEN = 128
_MAX_PRIZES_PER_DRAW = 20
_MAX_PRIZE_NAME_LEN = 60
_MAX_PRIZE_COUNT_DRAW = 5000
_MAX_TOTAL_ROUND = 10000
_MAX_PER_ROUND = 1000
_MAX_BACKUP = 200
_MAX_KEYWORD_LEN = 100
_MAX_MIN_LENGTH = 500
_MAX_SEED_LEN = 128
_MAX_PAGES_LEN = 64
_MAX_WEB_PAGES = 200
_MAX_WEB_PAGE_NO = 10000
_MIN_DELAY = 0.3
_MAX_DELAY = 5.0
_DEFAULT_DELAY = 0.5
_MAX_VERIFY_JSON_BYTES = 16 * 1024 * 1024
# 旧活动可能已经越过写入预算，留出有限的兼容读取空间。
_MAX_STATE_READ_BYTES = 32 * 1024 * 1024
_MAX_VERIFY_LINES = 200000
_MAX_VERIFY_PRIZES = 100
_MAX_VERIFY_TOTAL_PRIZE_COUNT = 100000
_MAX_VERIFY_BACKUP_COUNT = 10000
_SAMPLE_WINNER_LIMIT = 6


# ------------------------------------------------------------------ 核验码工具

def winner_verify_code(result_sha256: str, winner: dict) -> str:
    """为单个中奖者生成确定性核验码（TL-XXXX-YYYY）。"""
    w = winner if isinstance(winner, dict) else {}
    res_sha = str(result_sha256 or "").strip()
    prize = str(w.get("prize") or "")
    floor = tp._int(w.get("floor"))
    key = str(w.get("key") or "")
    payload = ("%s:%s:%d:%s" % (res_sha, prize, floor, key)).encode("utf-8")
    digest = hashlib.sha256(payload).digest()
    code = base64.b32encode(digest).decode("ascii")[:8]
    return "TL-%s-%s" % (code[:4], code[4:8])


def mask_verify_code(code: str) -> str:
    """脱敏核验码（TL-••••-YYYY），无效格式返回 TL-••••-••••。"""
    text = str(code or "").strip().upper()
    if VERIFY_CODE_RE.fullmatch(text):
        return "TL-••••-" + text[-4:]
    return "TL-••••-••••"


# ------------------------------------------------------------------ ID 校验工具

def parse_campaign_id(campaign_id: str) -> str:
    """校验并返回 campaign:<camp_slug> 中的 <camp_slug>。"""
    if not isinstance(campaign_id, str) or not campaign_id.startswith("campaign:"):
        raise LotteryServiceError(_INVALID_ID_MSG, status_code=400)
    camp_slug = campaign_id[9:]
    if not CAMPAIGN_SLUG_RE.fullmatch(camp_slug):
        raise LotteryServiceError(_INVALID_ID_MSG, status_code=400)
    return camp_slug


def parse_draw_id(draw_id: str) -> Tuple[str, str, Optional[str]]:
    """校验并解析 draw_id。

    返回:
      - ("draw", slug, None)                对应 draw:<slug>
      - ("campaign", camp_slug, round_slug) 对应 campaign:<camp_slug>/<round_slug>
    """
    if not isinstance(draw_id, str):
        raise LotteryServiceError(_INVALID_ID_MSG, status_code=400)
    if draw_id.startswith("draw:"):
        slug = draw_id[5:]
        if slug.startswith(".") or not DRAW_SLUG_RE.fullmatch(slug):
            raise LotteryServiceError(_INVALID_ID_MSG, status_code=400)
        return ("draw", slug, None)
    if draw_id.startswith("campaign:"):
        rest = draw_id[9:]
        parts = rest.split("/")
        if len(parts) != 2:
            raise LotteryServiceError(_INVALID_ID_MSG, status_code=400)
        camp_slug, round_slug = parts
        if not CAMPAIGN_SLUG_RE.fullmatch(camp_slug) or not ROUND_SLUG_RE.fullmatch(round_slug):
            raise LotteryServiceError(_INVALID_ID_MSG, status_code=400)
        return ("campaign", camp_slug, round_slug)
    raise LotteryServiceError(_INVALID_ID_MSG, status_code=400)


# ------------------------------------------------------------------ 参数校验工具

def _parse_bool(value: Any, default: bool, name: str) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off", ""):
            return False
    raise LotteryServiceError("%s 必须是布尔值" % name, status_code=400)


def _parse_int(
    value: Any,
    name: str,
    *,
    default: Optional[int] = None,
    min_val: Optional[int] = None,
    max_val: Optional[int] = None,
) -> int:
    if value is None or (isinstance(value, str) and not value.strip()):
        if default is not None:
            num = default
        else:
            raise LotteryServiceError("缺少参数 %s" % name, status_code=400)
    elif isinstance(value, bool):
        raise LotteryServiceError("%s 必须是整数" % name, status_code=400)
    elif isinstance(value, int):
        num = value
    elif isinstance(value, str):
        s = value.strip()
        if not _INT_RE.fullmatch(s):
            raise LotteryServiceError("%s 必须是整数" % name, status_code=400)
        num = int(s)
    else:
        raise LotteryServiceError("%s 必须是整数" % name, status_code=400)

    if min_val is not None and num < min_val:
        raise LotteryServiceError("%s 不能小于 %d" % (name, min_val), status_code=400)
    if max_val is not None and num > max_val:
        raise LotteryServiceError("%s 不能大于 %d" % (name, max_val), status_code=400)
    return num


def _parse_delay(value: Any) -> float:
    if value is None or (isinstance(value, str) and not value.strip()):
        return _DEFAULT_DELAY
    if isinstance(value, bool):
        raise LotteryServiceError("delay 必须是数字", status_code=400)
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise LotteryServiceError("delay 必须是数字", status_code=400)
    if not math.isfinite(num):
        raise LotteryServiceError("delay 必须是有效数字", status_code=400)
    return max(_MIN_DELAY, min(_MAX_DELAY, num))


def _parse_floor_range_web(value: Any) -> Optional[Tuple[int, int]]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise LotteryServiceError("floor_range 格式应为 起始楼层-结束楼层（例如 2-1010）", status_code=400)
    raw = value.strip()
    if not raw:
        return None
    if len(raw) > 64:
        raise LotteryServiceError("floor_range 长度过长", status_code=400)
    m = _FLOOR_RANGE_RE.fullmatch(raw)
    if not m:
        raise LotteryServiceError("floor_range 格式应为 起始楼层-结束楼层（例如 2-1010）", status_code=400)
    lo, hi = int(m.group(1)), int(m.group(2))
    if lo < 1 or lo > hi:
        raise LotteryServiceError("floor_range 要求 1 <= 起始楼层 <= 结束楼层", status_code=400)
    return (lo, hi)


def _parse_blacklist_web(value: Any) -> List[str]:
    """仅从文本/列表解析黑名单，绝不读取本地文件系统路径。"""
    if value is None:
        return []
    raw_items: List[str] = []
    if isinstance(value, str):
        if not value.strip():
            return []
        for chunk in _BL_SPLIT_RE.split(value):
            s = chunk.strip()
            if s:
                raw_items.append(s)
    elif isinstance(value, list):
        for entry in value:
            if not isinstance(entry, str):
                raise LotteryServiceError("blacklist 中的每一项都必须是字符串", status_code=400)
            s = entry.strip()
            if s:
                raw_items.append(s)
    else:
        raise LotteryServiceError("blacklist 必须是字符串或字符串列表", status_code=400)

    if len(raw_items) > _MAX_BLACKLIST_ITEMS:
        raise LotteryServiceError("黑名单最多支持 %d 项" % _MAX_BLACKLIST_ITEMS, status_code=400)

    deduped: List[str] = []
    seen = set()
    for item in raw_items:
        if len(item) > _MAX_BLACKLIST_ITEM_LEN:
            raise LotteryServiceError(
                "黑名单单项长度不能超过 %d 个字符" % _MAX_BLACKLIST_ITEM_LEN,
                status_code=400,
            )
        low = item.lower()
        if low not in seen:
            seen.add(low)
            deduped.append(item)
    return deduped


def _parse_tid_web(value: Any) -> int:
    if value is None or (isinstance(value, str) and not value.strip()):
        return 0
    try:
        return lottery._parse_tid_arg(value)
    except argparse.ArgumentTypeError as exc:
        raise LotteryServiceError(str(exc), status_code=400) from exc


def _parse_seed_web(value: Any) -> str:
    if value is None:
        return lottery.new_seed()
    if not isinstance(value, str):
        raise LotteryServiceError("seed 必须是字符串", status_code=400)
    s = value.strip()
    if not s:
        return lottery.new_seed()
    if len(s) > _MAX_SEED_LEN:
        raise LotteryServiceError("seed 长度不能超过 %d 个字符" % _MAX_SEED_LEN, status_code=400)
    if _HEX_RE.fullmatch(s):
        return s.lower()
    return s


def _parse_pages_web(value: Any) -> str:
    """校验 Web 在线抓楼页数范围并统一施加最多 _MAX_WEB_PAGES 页的硬上限。"""
    default_spec = ""
    if value is None:
        return default_spec
    if isinstance(value, bool):
        raise LotteryServiceError("pages 必须是页码范围字符串或正整数", status_code=400)
    if isinstance(value, int):
        if value == 0:
            return default_spec
        if value < 0 or value > _MAX_WEB_PAGES:
            raise LotteryServiceError("Web 端单次最多抓取 %d 页" % _MAX_WEB_PAGES, status_code=400)
        return "1-%d" % value
    if not isinstance(value, str):
        raise LotteryServiceError("pages 必须是字符串或整数", status_code=400)
    s = value.strip()
    if not s or s == "0":
        return default_spec
    if len(s) > _MAX_PAGES_LEN:
        raise LotteryServiceError("pages 长度不能超过 %d 个字符" % _MAX_PAGES_LEN, status_code=400)

    selected: set = set()
    for chunk in s.split(","):
        part = chunk.strip()
        if not part:
            raise LotteryServiceError("pages 包含空项：%r" % (s,), status_code=400)
        if "-" in part:
            bounds = part.split("-")
            if len(bounds) != 2:
                raise LotteryServiceError("pages 区间格式无效：%r" % (part,), status_code=400)
            a, b = bounds[0].strip(), bounds[1].strip()
            if not (a.isascii() and a.isdigit() and b.isascii() and b.isdigit()):
                raise LotteryServiceError("pages 区间必须为正整数：%r" % (part,), status_code=400)
            lo, hi = int(a), int(b)
            if lo <= 0 or hi <= 0:
                raise LotteryServiceError("pages 页码必须大于 0：%r" % (part,), status_code=400)
            if lo > hi:
                raise LotteryServiceError("pages 区间起止倒置：%r" % (part,), status_code=400)
            if hi > _MAX_WEB_PAGE_NO:
                raise LotteryServiceError("pages 页码不能超过 %d" % _MAX_WEB_PAGE_NO, status_code=400)
            if (hi - lo + 1) > _MAX_WEB_PAGES:
                raise LotteryServiceError("Web 端单次最多抓取 %d 页" % _MAX_WEB_PAGES, status_code=400)
            selected.update(range(lo, hi + 1))
        else:
            if not (part.isascii() and part.isdigit()):
                raise LotteryServiceError("pages 页码必须为正整数：%r" % (part,), status_code=400)
            num = int(part)
            if num <= 0:
                raise LotteryServiceError("pages 页码必须大于 0：%r" % (part,), status_code=400)
            if num > _MAX_WEB_PAGE_NO:
                raise LotteryServiceError("pages 页码不能超过 %d" % _MAX_WEB_PAGE_NO, status_code=400)
            selected.add(num)
        if len(selected) > _MAX_WEB_PAGES:
            raise LotteryServiceError("Web 端单次最多抓取 %d 页" % _MAX_WEB_PAGES, status_code=400)

    if not selected:
        raise LotteryServiceError("pages 不能为空", status_code=400)
    return s


def _parse_draw_prizes(payload: dict) -> List[dict]:
    raw_prizes = payload.get("prizes")
    if raw_prizes is not None:
        if not isinstance(raw_prizes, list) or not raw_prizes:
            raise LotteryServiceError("prizes 必须是非空列表", status_code=400)
        if len(raw_prizes) > _MAX_PRIZES_PER_DRAW:
            raise LotteryServiceError("单次开奖最多支持 %d 个奖项" % _MAX_PRIZES_PER_DRAW, status_code=400)
        prizes: List[dict] = []
        if all(isinstance(p, str) for p in raw_prizes):
            try:
                parsed = lottery.parse_prizes(raw_prizes)
            except SystemExit as exc:
                raise LotteryServiceError(str(exc), status_code=400) from exc
            for item in parsed:
                name = str(item.get("name") or "").strip()
                count = _parse_int(item.get("count"), "prize.count", min_val=1, max_val=_MAX_PRIZE_COUNT_DRAW)
                if not name or len(name) > _MAX_PRIZE_NAME_LEN:
                    raise LotteryServiceError(
                        "奖品名称长度须在 1 到 %d 个字符之间" % _MAX_PRIZE_NAME_LEN,
                        status_code=400,
                    )
                prizes.append({"name": name, "count": count})
            return prizes
        for item in raw_prizes:
            if not isinstance(item, dict):
                raise LotteryServiceError("prizes 中的每一项都必须是对象（含 name 与 count）", status_code=400)
            raw_name = item.get("name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise LotteryServiceError("奖品名称不能为空", status_code=400)
            name = raw_name.strip()
            if len(name) > _MAX_PRIZE_NAME_LEN:
                raise LotteryServiceError(
                    "奖品名称长度不能超过 %d 个字符" % _MAX_PRIZE_NAME_LEN,
                    status_code=400,
                )
            count = _parse_int(item.get("count"), "prize.count", min_val=1, max_val=_MAX_PRIZE_COUNT_DRAW)
            prizes.append({"name": name, "count": count})
        return prizes

    raw_name = payload.get("prize_name")
    if raw_name is None:
        raw_name = payload.get("prize")
    if raw_name is None:
        name = "奖品"
    else:
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise LotteryServiceError("奖品名称不能为空", status_code=400)
        name = raw_name.strip()
        if len(name) > _MAX_PRIZE_NAME_LEN:
            raise LotteryServiceError("奖品名称长度不能超过 %d 个字符" % _MAX_PRIZE_NAME_LEN, status_code=400)
    count = _parse_int(payload.get("count"), "count", min_val=1, max_val=_MAX_PRIZE_COUNT_DRAW)
    return [{"name": name, "count": count}]


# ------------------------------------------------------------------ 通用辅助

def _parse_iso_ts(value: str) -> float:
    s = str(value or "").strip()
    if not s:
        return 0.0
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(s)
        return dt.timestamp()
    except (ValueError, OverflowError, OSError):
        return 0.0


def _mtime_iso(path: str) -> str:
    try:
        ts = os.path.getmtime(path)
        return datetime.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        return ""


def _read_json_file(path: str, *, max_bytes: int = _MAX_VERIFY_JSON_BYTES) -> Any:
    with open(path, "rb") as fh:
        st = os.fstat(fh.fileno())
        if st.st_size > max_bytes:
            raise ValueError("JSON 文件体积超过 %d MB 上限" % max(1, max_bytes // (1024 * 1024)))
        raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError("JSON 文件体积超过 %d MB 上限" % max(1, max_bytes // (1024 * 1024)))
    return json.loads(raw.decode("utf-8-sig"))


def _file_stamp(path: str) -> Optional[tuple]:
    """同时识别同尺寸原地修改、保留时间戳的替换和路径消失。"""
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or not info.st_size:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _draw_order(record: dict) -> tuple:
    return _parse_iso_ts(record["created_at"]), record["created_at"], record["id"]


def _load_campaign_state_safe(state_path: str, *, for_draw: bool = False) -> dict:
    try:
        data = _read_json_file(state_path, max_bytes=_MAX_STATE_READ_BYTES)
    except (OSError, ValueError) as exc:
        raise LotteryServiceError("读取活动状态失败：%s" % exc, status_code=500) from exc
    if not isinstance(data, dict) or not isinstance(data.get("rounds"), list) or not isinstance(data.get("winners"), list):
        raise LotteryServiceError("活动状态文件损坏：%s" % os.path.basename(state_path), status_code=500)
    if for_draw and data["rounds"] and (tp._int(data.get("version")) < 3 or "options" not in data):
        try:
            data.update(lottery.campaign_settings(Path(state_path).parent, data))
        except (OSError, ValueError) as exc:
            raise LotteryServiceError("恢复原活动配置失败：%s" % exc) from exc
    return data


def _normalize_prizes_for_display(raw: Any) -> List[dict]:
    out: List[dict] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if isinstance(item, dict):
            out.append({
                "name": str(item.get("name") or ""),
                "count": tp._int(item.get("count")),
            })
    return out


def _enrich_winner(w: dict, result_sha256: str) -> dict:
    code = winner_verify_code(result_sha256, w)
    return {
        "seq": tp._int(w.get("seq")),
        "prize": str(w.get("prize") or ""),
        "key": str(w.get("key") or ""),
        "floor": tp._int(w.get("floor")),
        "user_name": str(w.get("user_name") or ""),
        "nickname": str(w.get("nickname") or ""),
        "user_id": tp._int(w.get("user_id")),
        "replies": tp._int(w.get("replies")),
        "display": lottery._display_user(w),
        "verify_code": code,
        "masked_code": mask_verify_code(code),
    }


def _enrich_backup(b: dict) -> dict:
    return {
        "seq": tp._int(b.get("seq")),
        "key": str(b.get("key") or ""),
        "floor": tp._int(b.get("floor")),
        "user_name": str(b.get("user_name") or ""),
        "nickname": str(b.get("nickname") or ""),
        "user_id": tp._int(b.get("user_id")),
        "display": lottery._display_user(b),
    }


def _parse_jsonl_text(text: str) -> List[dict]:
    """逐行流式解析 replies_jsonl，避免整串 UTF-8 编码与 splitlines 双重复制内存。"""
    if not isinstance(text, str):
        raise LotteryServiceError("replies_jsonl 必须是字符串", status_code=400)
    out: List[dict] = []
    seen_bytes = 0
    stream = io.StringIO(text)
    for lineno, raw_line in enumerate(stream, start=1):
        if lineno > _MAX_VERIFY_LINES:
            raise LotteryServiceError("replies_jsonl 行数超过 %d 上限" % _MAX_VERIFY_LINES, status_code=400)
        seen_bytes += len(raw_line.encode("utf-8", errors="ignore"))
        if seen_bytes > _MAX_VERIFY_JSON_BYTES:
            raise LotteryServiceError("replies_jsonl 体积超过 16MB 上限", status_code=400)
        if lineno == 1 and raw_line.startswith("\ufeff"):
            raw_line = raw_line[1:]
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError as exc:
            raise LotteryServiceError("replies.jsonl 第 %d 行 JSON 解析失败：%s" % (lineno, exc), status_code=400) from exc
        if not isinstance(obj, dict):
            raise LotteryServiceError("replies.jsonl 第 %d 行不是 JSON 对象" % lineno, status_code=400)
        out.append(obj)
    if not out:
        raise LotteryServiceError("replies_jsonl 内容为空，无法核验", status_code=400)
    return out


def _check_snapshot_budget(replies: List[dict]) -> None:
    if len(replies) > _MAX_VERIFY_LINES:
        raise LotteryServiceError("回复快照超过核验行数上限，请缩小采集范围")
    size = 0
    for reply in replies:
        size += len(tp.jsonl_line(reply).encode("utf-8"))
        if size > _MAX_VERIFY_JSON_BYTES:
            raise LotteryServiceError("回复快照超过 16 MiB 核验上限，请缩小采集范围")


def _verify_unavailable_reason(path: Optional[str]) -> str:
    if not path:
        return "缺少本地回复快照，请使用原始回复和凭证离线核验"
    command = 'python3 lottery.py verify --proof "场次目录/proof.json"'
    line_hint = "。行数超过 %d 时追加 --max-input-lines 指定实际行数。" % tp.MAX_JSONL_LINES
    try:
        with open(path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            if size > _MAX_VERIFY_JSON_BYTES:
                if size > tp.MAX_JSONL_BYTES:
                    command += " --max-input-mib %d" % math.ceil(size / (1024 * 1024))
                return "快照超过 16 MiB，请使用命令行核验，按实际路径替换场次目录：" + command + line_hint
            if not size:
                return "本地回复快照为空"
            # 只有换行数可能越界时才需要扫描，最多读取核验上限内的数据。
            if size > _MAX_VERIFY_LINES:
                for lineno, _ in enumerate(fh, start=1):
                    if lineno > _MAX_VERIFY_LINES:
                        return "快照超过 Web 核验行数上限，请使用命令行核验：" + command + line_hint
    except OSError:
        return "本地回复快照无法读取，请提供原始回复离线核验"
    return ""


# ------------------------------------------------------------------ 核心服务类

class LotteryService:
    """Web 抽奖与公证核验服务（所有文件访问严格限制在 results_dir 内）。"""

    def __init__(self, results_dir: str, get_cookie: Optional[Callable[[], str]] = None) -> None:
        if not results_dir or not isinstance(results_dir, str):
            raise ValueError("results_dir 不能为空")
        self.results_dir = os.path.abspath(results_dir)
        self._get_cookie = get_cookie
        self._records_lock = threading.Lock()
        self._file_cache: Dict[str, Tuple[tuple, Optional[dict]]] = {}
        self._records_sig: Optional[dict] = None
        self._records_cache: Optional[dict] = None
        self._latest_cache: Optional[Tuple[str, tuple, dict]] = None

    def _resolve_cookie(self) -> str:
        if not callable(self._get_cookie):
            return ""
        return gutil.normalize_cookie(self._get_cookie())

    def _is_confined(self, target_path: Optional[str]) -> bool:
        return bool(target_path and confine_path(self.results_dir, target_path) is not None)

    def _resolve_campaign_dir(self, campaign_id: str) -> Tuple[str, str]:
        camp_slug = parse_campaign_id(campaign_id)
        camp_dir = safe_confined_path(self.results_dir, camp_slug)
        if not camp_dir or os.path.islink(os.path.join(self.results_dir, camp_slug)):
            raise LotteryServiceError(_INVALID_ID_MSG, status_code=400)
        return camp_dir, camp_slug

    def _resolve_draw_dir(self, draw_id: str) -> Tuple[str, Optional[str], str, str, Optional[str]]:
        """解析 draw_id 并返回 (confined_dir, campaign_id_or_none, kind, primary_slug, round_slug)。"""
        kind, first_slug, round_slug = parse_draw_id(draw_id)
        parent = os.path.join(self.results_dir, first_slug)
        if os.path.islink(parent):
            raise LotteryServiceError(_INVALID_ID_MSG, status_code=400)
        if kind == "draw":
            draw_dir = safe_confined_path(self.results_dir, first_slug)
            if not draw_dir:
                raise LotteryServiceError(_INVALID_ID_MSG, status_code=400)
            return draw_dir, None, "draw", first_slug, None
        assert round_slug is not None
        draw_dir = safe_confined_path(self.results_dir, first_slug, round_slug)
        if not draw_dir or os.path.islink(os.path.join(parent, round_slug)):
            raise LotteryServiceError(_INVALID_ID_MSG, status_code=400)
        # 轮次目录先于 state.json 发布。即使用户猜到 ID，也只开放已登记的轮次。
        state_path = os.path.join(parent, "state.json")
        with self._records_lock:
            stamp = _file_stamp(state_path)
            camp, _ = self._record_for_file(first_slug, "campaign", state_path, stamp)
        if not camp or not any(r["draw_id"] == draw_id for r in camp["rounds"]):
            raise LotteryServiceError("找不到已提交的轮次", status_code=404)
        return draw_dir, "campaign:%s" % first_slug, "campaign", first_slug, round_slug

    def _load_proof_from_dir(self, draw_dir: str) -> dict:
        proof_path = safe_confined_path(draw_dir, "proof.json")
        if not proof_path or not _file_stamp(os.path.join(draw_dir, "proof.json")):
            raise LotteryServiceError("找不到对应的开奖记录", status_code=404)
        if not self._is_confined(proof_path):
            raise LotteryServiceError(_INVALID_ID_MSG, status_code=400)
        try:
            proof = _read_json_file(proof_path)
        except (OSError, ValueError) as exc:
            raise LotteryServiceError("读取开奖凭证失败：%s" % exc, status_code=500) from exc
        if not isinstance(proof, dict):
            raise LotteryServiceError("开奖凭证格式已损坏", status_code=500)
        return proof

    def _find_confined_replies_path(self, draw_dir: str, proof: dict) -> Optional[str]:
        """优先采用凭证声明的同场次快照，兼容历史默认文件名。"""
        candidate = lottery.local_snapshot_path(Path(draw_dir), proof)
        return str(candidate) if candidate and self._is_confined(str(candidate)) else None

    @staticmethod
    def _extract_round_slug(round_entry: dict) -> Optional[str]:
        raw_dir = str(round_entry.get("dir") or "").replace("\\", "/").rstrip("/")
        cand = os.path.basename(raw_dir) if raw_dir else ""
        if cand and ROUND_SLUG_RE.fullmatch(cand):
            return cand
        rno = tp._int(round_entry.get("round"))
        if rno > 0:
            fallback = "round_%02d" % rno
            if ROUND_SLUG_RE.fullmatch(fallback):
                return fallback
        return None

    def _summarize_campaign(self, camp_slug: str, state_path: str, state: dict) -> dict:
        raw_rounds = state.get("rounds") if isinstance(state.get("rounds"), list) else []
        raw_winners = state.get("winners") if isinstance(state.get("winners"), list) else []

        rounds_out: List[dict] = []
        for entry in raw_rounds:
            if not isinstance(entry, dict):
                continue
            round_slug = self._extract_round_slug(entry)
            if not round_slug:
                continue
            rounds_out.append({
                "draw_id": "campaign:%s/%s" % (camp_slug, round_slug),
                "round": tp._int(entry.get("round")),
                "created_at": str(entry.get("created_at") or ""),
                "drawn": tp._int(entry.get("drawn")),
                "seed": str(entry.get("seed") or ""),
                "result_sha256": str(entry.get("result_sha256") or ""),
            })
        rounds_out.sort(key=lambda r: (r["round"], _parse_iso_ts(r["created_at"]), r["draw_id"]))

        total = tp._int(state.get("total"))
        per_round = tp._int(state.get("per_round"))
        drawn = len(raw_winners)
        remaining = max(0, total - drawn) if total > 0 else 0
        finished = bool(total > 0 and drawn >= total)

        updated_at = ""
        if rounds_out:
            newest_round = max(rounds_out, key=lambda r: (_parse_iso_ts(r["created_at"]), r["created_at"]))
            updated_at = newest_round["created_at"]
        if not updated_at:
            updated_at = _mtime_iso(state_path)

        prize_names = list(dict.fromkeys(
            str(w["prize"]) for w in raw_winners if isinstance(w, dict) and w.get("prize")
        ))
        return {
            "id": "campaign:%s" % camp_slug,
            "slug": camp_slug,
            "title": str(state.get("title") or state.get("name") or state.get("prize") or ""),
            "prize_names": prize_names,
            "tid": tp._int(state.get("tid")),
            "prize": str(state.get("prize") or ""),
            "total": total,
            "per_round": per_round,
            "drawn": drawn,
            "remaining": remaining,
            "round_count": len(rounds_out),
            "finished": finished,
            "updated_at": updated_at,
            "rounds": rounds_out,
        }

    # -------------------------------------------------------------- 公开查询接口

    def _scan_dir_entries(self):
        """只探测合法目录中的常规文件，跳过临时目录、链接和待恢复日志。"""
        try:
            with os.scandir(self.results_dir) as entries:
                for entry in entries:
                    name = entry.name
                    if name.startswith(".") or not DRAW_SLUG_RE.fullmatch(name):
                        continue
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    if CAMPAIGN_SLUG_RE.fullmatch(name):
                        path = os.path.join(entry.path, "state.json")
                        stamp = _file_stamp(path)
                        if stamp:
                            yield name, "campaign", path, stamp
                            continue
                    path = os.path.join(entry.path, "proof.json")
                    stamp = _file_stamp(path)
                    if stamp:
                        yield name, "draw", path, stamp
        except OSError:
            return

    def _record_for_file(
        self, name: str, kind: str, path: str, stamp: Optional[tuple]
    ) -> Tuple[Optional[dict], Optional[dict]]:
        """持锁读取列表摘要。新读出的单次凭证仅供本轮扫描提取首页样本。"""
        if not stamp:
            return None, None
        cached = self._file_cache.get(path)
        if cached and cached[0] == stamp:
            return cached[1], None
        max_bytes = _MAX_STATE_READ_BYTES if kind == "campaign" else _MAX_VERIFY_JSON_BYTES
        for _ in range(3):
            if not stamp or not self._is_confined(path):
                return None, None
            try:
                data = _read_json_file(path, max_bytes=max_bytes)
            except OSError:
                current = _file_stamp(path)
                if current == stamp:
                    return None, None
                stamp = current
                continue
            except (ValueError, RecursionError):
                data = None
            current = _file_stamp(path)
            if current == stamp:
                break
            stamp = current
        else:
            raise LotteryServiceError("活动记录正在更新，请稍后重试", status_code=409)

        record = None
        if isinstance(data, dict) and isinstance(data.get("winners"), list):
            if kind == "campaign" and isinstance(data.get("rounds"), list):
                record = self._summarize_campaign(name, path, data)
            elif kind == "draw" and isinstance(data.get("prizes"), list):
                stats = data.get("stats") if isinstance(data.get("stats"), dict) else {}
                backup = data.get("backup") if isinstance(data.get("backup"), list) else []
                record = {
                    "id": "draw:%s" % name,
                    "slug": name,
                    "title": str(data.get("title") or data.get("name") or ""),
                    "tid": tp._int(data.get("tid")),
                    "created_at": str(data.get("created_at") or "") or _mtime_iso(path),
                    "prizes": _normalize_prizes_for_display(data.get("prizes")),
                    "winner_count": len(data["winners"]),
                    "backup_count": len(backup),
                    "unique_users": tp._int(stats.get("unique_users")),
                    "total_replies": tp._int(stats.get("total_replies")),
                    "seed": str(data.get("seed") or ""),
                    "result_sha256": str(data.get("result_sha256") or ""),
                }
        self._file_cache[path] = (stamp, record)
        return record, data if record and kind == "draw" else None

    def _published_campaign(self, campaign: dict, signatures: dict) -> dict:
        """列表以已提交轮次为准，缺失的凭证恢复后无需重读整个活动状态。"""
        visible = []
        for entry in campaign["rounds"]:
            slug = entry["draw_id"].rsplit("/", 1)[1]
            folder = os.path.join(self.results_dir, campaign["slug"], slug)
            if os.path.islink(folder):
                continue
            path = os.path.join(folder, "proof.json")
            stamp = _file_stamp(path)
            if stamp:
                signatures[path] = stamp
                visible.append(entry)
        if len(visible) == len(campaign["rounds"]):
            return campaign
        updated_at = max((r["created_at"] for r in visible), key=_parse_iso_ts, default="")
        return dict(campaign, rounds=visible, round_count=len(visible), updated_at=updated_at)

    def _get_records_cached(self) -> dict:
        # 在同一把锁内扫描、更新和发布，避免并发请求重复解析或旧结果覆盖新结果。
        with self._records_lock:
            signatures = {}
            campaigns = []
            draws = []
            newest = None
            for name, kind, path, stamp in self._scan_dir_entries():
                record, fresh_proof = self._record_for_file(name, kind, path, stamp)
                if record:
                    stamp = self._file_cache[path][0]
                signatures[path] = (stamp, record is not None)
                if not record:
                    continue
                if kind == "campaign":
                    campaign = self._published_campaign(record, signatures)
                    if campaign["rounds"]:
                        campaigns.append(campaign)
                else:
                    draws.append(record)
                    if fresh_proof is not None:
                        order = _draw_order(record)
                        if newest is None or order > newest[0]:
                            newest = order, stamp, fresh_proof
            if signatures == self._records_sig and self._records_cache is not None:
                return self._records_cache

            for stale in self._file_cache.keys() - signatures.keys():
                del self._file_cache[stale]
            campaigns.sort(
                key=lambda c: (_parse_iso_ts(c["updated_at"]), c["updated_at"], c["id"]),
                reverse=True,
            )
            draws.sort(key=_draw_order, reverse=True)
            candidates = self._latest_candidates(campaigns, draws)
            if newest and candidates and newest[0] == candidates[0][:3]:
                _, stamp, proof = newest
                _, _, draw_id, title = candidates[0]
                self._latest_cache = (draw_id, stamp, self._latest_preview(draw_id, title, proof))
            self._records_sig = signatures
            self._records_cache = {
                "campaigns": campaigns,
                "draws": draws,
                "total_records": sum(c["round_count"] for c in campaigns) + len(draws),
                "candidates": candidates,
            }
            return self._records_cache

    def list_records(self, *, limit: Optional[int] = None, offset: int = 0) -> dict:
        """只读扫描 results_dir（按目录元数据签名缓存），返回分轮活动与单次开奖记录。"""
        full = self._get_records_cached()
        off = max(0, int(offset)) if offset else 0
        if limit is None and off == 0:
            return {
                "campaigns": copy.deepcopy(full["campaigns"]),
                "draws": copy.deepcopy(full["draws"]),
                "total_records": full["total_records"],
            }
        lim = max(1, min(500, int(limit))) if limit is not None else 200
        camps_all = full["campaigns"]
        draws_all = full["draws"]
        return {
            "campaigns": copy.deepcopy(camps_all[off:off + lim]),
            "draws": copy.deepcopy(draws_all[off:off + lim]),
            "latest_draw_id": full["candidates"][0][2] if full["candidates"] else "",
            "total_records": full["total_records"],
            "total_campaigns": len(camps_all),
            "total_draws": len(draws_all),
            "limit": lim,
            "offset": off,
        }

    def _summarize_latest_draw(self, draw_id: str, title: str) -> Optional[dict]:
        """仅解析最新一条开奖的 proof.json 并按文件签名缓存，避免二次全盘扫描。"""
        try:
            draw_dir, _, _, _, _ = self._resolve_draw_dir(draw_id)
        except LotteryServiceError:
            return None
        proof_path = os.path.join(draw_dir, "proof.json")
        stamp = _file_stamp(proof_path)
        if not stamp or not self._is_confined(proof_path):
            return None

        with self._records_lock:
            if (
                self._latest_cache is not None
                and self._latest_cache[0] == draw_id
                and self._latest_cache[1] == stamp
            ):
                cached_latest = copy.deepcopy(self._latest_cache[2])
                cached_latest["title"] = title
                return cached_latest

        try:
            proof = _read_json_file(proof_path)
        except (OSError, ValueError, RecursionError):
            return None
        if (not isinstance(proof, dict) or not isinstance(proof.get("winners"), list)
                or _file_stamp(proof_path) != stamp):
            return None

        latest = self._latest_preview(draw_id, title, proof)
        with self._records_lock:
            self._latest_cache = (draw_id, stamp, copy.deepcopy(latest))
        return latest

    @staticmethod
    def _latest_preview(draw_id: str, title: str, proof: dict) -> dict:
        result_sha256 = str(proof.get("result_sha256") or "")
        ordered_winners = lottery.sort_winners_by_floor(proof["winners"])
        sample_winners = []
        for w in ordered_winners[:_SAMPLE_WINNER_LIMIT]:
            code = winner_verify_code(result_sha256, w)
            sample_winners.append({
                "floor": tp._int(w.get("floor")),
                "user_name": str(w.get("user_name") or ""),
                "nickname": str(w.get("nickname") or ""),
                "display": lottery._display_user(w),
                "masked_code": mask_verify_code(code),
            })
        stats = proof.get("stats") if isinstance(proof.get("stats"), dict) else {}
        return {
            "draw_id": draw_id,
            "title": title,
            "tid": tp._int(proof.get("tid")),
            "round": tp._int(proof.get("round")),
            "created_at": str(proof.get("created_at") or ""),
            "winner_count": len(ordered_winners),
            "unique_users": tp._int(stats.get("unique_users")),
            "seed": str(proof.get("seed") or ""),
            "result_sha256": result_sha256,
            "sample_winners": sample_winners,
        }

    @staticmethod
    def _latest_candidates(campaigns: List[dict], draws: List[dict]) -> list:
        candidates: List[Tuple[float, str, str, str]] = []
        for camp in campaigns:
            prize_label = camp["title"] or "抽奖活动"
            for r in camp["rounds"]:
                rno = r["round"]
                title = ("%s · 第 %d 轮" % (prize_label, rno)) if rno > 0 else prize_label
                candidates.append((_parse_iso_ts(r["created_at"]), r["created_at"], r["draw_id"], title))
        for d in draws:
            prizes = d.get("prizes") or []
            title = (
                "、".join("%s × %d" % (p["name"], p["count"]) for p in prizes)
                if prizes
                else "贴吧抽奖"
            )
            candidates.append((*_draw_order(d), d.get("title") or title))

        candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        return candidates

    def summary(self) -> dict:
        """首页复用历史目录的排序，只单独检查最新凭证和少量样本。"""
        records = self._get_records_cached()
        latest_payload: Optional[dict] = None
        for _, _, draw_id, title in records["candidates"]:
            latest_payload = self._summarize_latest_draw(draw_id, title)
            if latest_payload is not None:
                break

        return {
            "has_records": latest_payload is not None,
            "total_draws": records["total_records"],
            "campaign_count": len(records["campaigns"]),
            "latest": latest_payload,
        }

    def get_draw(self, draw_id: str) -> dict:
        """读取单次开奖或分轮开奖的完整公证详情（含楼层升序名单与确定性核验码）。"""
        draw_dir, campaign_id, _, _, _ = self._resolve_draw_dir(draw_id)
        return self._draw_detail(draw_id, draw_dir, campaign_id)

    def _draw_detail(self, draw_id: str, draw_dir: str, campaign_id: Optional[str]) -> dict:
        proof = self._load_proof_from_dir(draw_dir)

        result_sha256 = str(proof.get("result_sha256") or "")
        raw_winners = proof.get("winners") if isinstance(proof.get("winners"), list) else []
        ordered_winners = lottery.sort_winners_by_floor(raw_winners)
        winners_out = [_enrich_winner(w, result_sha256) for w in ordered_winners]

        raw_backup = proof.get("backup") if isinstance(proof.get("backup"), list) else []
        backup_out = [_enrich_backup(b) for b in raw_backup if isinstance(b, dict)]

        post_path = safe_confined_path(draw_dir, "tieba_post.txt")
        tieba_post = ""
        if post_path and os.path.isfile(post_path) and self._is_confined(post_path):
            try:
                with open(post_path, "r", encoding="utf-8-sig", errors="replace") as fh:
                    tieba_post = fh.read()
            except OSError:
                tieba_post = ""
        if lottery.campaign_proof_error(proof):
            tieba_post = "分轮凭证进度不一致，请先核验原始记录。"
        elif not tieba_post:
            tieba_post = lottery.format_draw_tieba_post(proof, ordered_winners, raw_backup)

        report_path = safe_confined_path(draw_dir, "report.html")
        has_report_html = bool(
            report_path and os.path.isfile(report_path) and self._is_confined(report_path)
        )
        reason = _verify_unavailable_reason(self._find_confined_replies_path(draw_dir, proof))
        if not reason:
            try:
                lottery.validate_proof(
                    proof, max_seed_len=512, max_prizes=_MAX_VERIFY_PRIZES,
                    max_total_prizes=_MAX_VERIFY_TOTAL_PRIZE_COUNT, max_backup=_MAX_VERIFY_BACKUP_COUNT,
                )
            except ValueError as exc:
                reason = str(exc) + "，请使用命令行 lottery.py verify 核对原始文件"

        stats = proof.get("stats") if isinstance(proof.get("stats"), dict) else {}
        options = proof.get("options") if isinstance(proof.get("options"), dict) else {}
        collection = proof.get("collection") if isinstance(proof.get("collection"), dict) else {}

        return {
            "draw_id": draw_id,
            "campaign_id": campaign_id,
            "round": tp._int(proof.get("round")),
            "created_at": str(proof.get("created_at") or ""),
            "tid": tp._int(proof.get("tid")),
            "prizes": _normalize_prizes_for_display(proof.get("prizes")),
            "seed": str(proof.get("seed") or ""),
            "algorithm": str(proof.get("algorithm") or ""),
            "shortfall": tp._int(proof.get("shortfall")),
            "stats": stats,
            "options": options,
            "collection": collection or None,
            "effective_pages": tp.page_ranges(collection.get("successful_pages", [])),
            "input_sha256": str(proof.get("input_sha256") or ""),
            "pool_sha256": str(proof.get("pool_sha256") or ""),
            "result_sha256": result_sha256,
            "winners": winners_out,
            "backup": backup_out,
            "tieba_post": tieba_post,
            "has_report_html": has_report_html,
            "can_verify": not reason,
            "verify_unavailable_reason": reason,
        }

    def get_campaign(self, campaign_id: str) -> dict:
        """读取分轮活动总览、各轮列表以及按轮次分组（轮内楼层升序）的累计中奖名单。"""
        camp_dir, camp_slug = self._resolve_campaign_dir(campaign_id)
        state_path = safe_confined_path(camp_dir, "state.json")
        if not state_path or not os.path.isfile(state_path) or not self._is_confined(state_path):
            raise LotteryServiceError("找不到对应的分轮活动", status_code=404)

        state = _load_campaign_state_safe(state_path)
        summary = self._published_campaign(self._summarize_campaign(camp_slug, state_path, state), {})
        try:
            summary.update(lottery.campaign_settings(Path(camp_dir), state))
        except (OSError, ValueError) as exc:
            summary["settings_error"] = str(exc)

        round_sha_map: Dict[int, str] = {}
        round_draw_id_map: Dict[int, str] = {}
        for r in summary["rounds"]:
            rno = r["round"]
            round_draw_id_map[rno] = r["draw_id"]
            if r["result_sha256"]:
                round_sha_map[rno] = r["result_sha256"]

        by_round: Dict[int, List[dict]] = {}
        for w in state.get("winners") or []:
            if not isinstance(w, dict):
                continue
            rno = tp._int(w.get("round"))
            by_round.setdefault(rno, []).append(w)

        all_winners: List[dict] = []
        for rno in sorted(by_round):
            res_sha = round_sha_map.get(rno, "")
            draw_id = round_draw_id_map.get(rno, "")
            if not res_sha and draw_id:
                try:
                    rd_dir, _, _, _, _ = self._resolve_draw_dir(draw_id)
                    rd_proof = self._load_proof_from_dir(rd_dir)
                    res_sha = str(rd_proof.get("result_sha256") or "")
                except LotteryServiceError:
                    res_sha = ""
            for w in lottery.sort_winners_by_floor(by_round[rno]):
                enriched = _enrich_winner(w, res_sha)
                enriched["round"] = rno
                enriched["draw_id"] = draw_id
                all_winners.append(enriched)

        summary["all_winners"] = all_winners
        return summary

    def get_draw_report_html(self, draw_id: str, csp_nonce: str = "") -> str:
        """基于 proof.json 动态渲染公示页 HTML（带当次请求 CSP nonce 与最新楼层排序）。"""
        draw_dir, _, _, _, _ = self._resolve_draw_dir(draw_id)
        proof = self._load_proof_from_dir(draw_dir)
        if lottery.campaign_proof_error(proof):
            raise LotteryServiceError("分轮凭证进度不一致，无法生成公示页", status_code=409)
        render_proof = dict(proof)
        reason = _verify_unavailable_reason(self._find_confined_replies_path(draw_dir, proof))
        if reason:
            render_proof["verify_note"] = reason
        else:
            result = self.verify({"draw_id": draw_id})
            if not result["passed"]:
                raise LotteryServiceError("凭证与快照不一致，无法生成公示页，请先核验", status_code=409)
            render_proof["verify_note"] = "；".join(
                check["detail"] for check in result["checks"]
                if check["passed"] is None and check["name"] != "跨轮身份"
            )
        if tp._int(render_proof.get("tid")) <= 0 and render_proof.get("source"):
            render_proof["source"] = os.path.basename(str(render_proof["source"]))
        return report.render_html(render_proof, csp_nonce=str(csp_nonce or ""))

    def resolve_draw_csv_path(self, draw_id: str, kind: str = "winners") -> Tuple[str, str]:
        """校验并定位受限 CSV 文件路径，返回 (confined_path, filename) 供流式下载。"""
        if not isinstance(kind, str) or kind not in ("winners", "backup", "participants", "all"):
            raise LotteryServiceError("不支持的 CSV 导出类型", status_code=400)

        if kind == "all":
            if isinstance(draw_id, str) and draw_id.startswith("campaign:") and "/" not in draw_id[9:]:
                _, camp_slug = self._resolve_campaign_dir(draw_id)
            else:
                _, _, id_kind, first_slug, _ = self._resolve_draw_dir(draw_id)
                if id_kind != "campaign":
                    raise LotteryServiceError("累计总名单仅适用于分轮抽奖活动", status_code=400)
                camp_slug = first_slug
            camp_dir = os.path.join(self.results_dir, camp_slug)
            if not _file_stamp(os.path.join(camp_dir, "state.json")):
                raise LotteryServiceError("活动尚未提交", status_code=404)
            if os.path.exists(os.path.join(camp_dir, ".pending.json")):
                raise LotteryServiceError("累计名单正在更新，请在抽奖提交完成后再下载", status_code=409)
            csv_path = safe_confined_path(self.results_dir, camp_slug, "all_winners.csv")
            filename = "%s_all_winners.csv" % camp_slug
        else:
            draw_dir, _, id_kind, first_slug, round_slug = self._resolve_draw_dir(draw_id)
            if not _file_stamp(os.path.join(draw_dir, "proof.json")):
                raise LotteryServiceError("场次尚未发布或凭证缺失", status_code=404)
            csv_path = safe_confined_path(draw_dir, "%s.csv" % kind)
            if id_kind == "campaign" and round_slug:
                filename = "%s_%s_%s.csv" % (first_slug, round_slug, kind)
            else:
                filename = "%s_%s.csv" % (first_slug, kind)

        if not csv_path or not os.path.isfile(csv_path) or not self._is_confined(csv_path):
            raise LotteryServiceError("找不到对应的 CSV 文件", status_code=404)
        return csv_path, filename

    def get_draw_csv(self, draw_id: str, kind: str = "winners") -> Tuple[bytes, str]:
        """兼容直读导出 CSV（HTTP 路由优先使用 resolve_draw_csv_path 流式发送）。"""
        csv_path, filename = self.resolve_draw_csv_path(draw_id, kind=kind)
        try:
            with open(csv_path, "rb") as fh:
                return fh.read(), filename
        except OSError as exc:
            raise LotteryServiceError("读取 CSV 文件失败：%s" % exc, status_code=500) from exc

    # -------------------------------------------------------------- 在线开奖执行

    def _resolve_round_target_and_params(
        self,
        payload: dict,
        state: dict,
        has_existing_state: bool,
    ) -> Tuple[int, str, int, int]:
        """解析并校验分轮抽奖的 tid / prize_name / total / per_round。"""
        stored_tid = tp._int(state.get("tid")) if has_existing_state else 0
        raw_tid = payload.get("tid")
        if raw_tid is not None and str(raw_tid).strip():
            tid = _parse_tid_web(raw_tid)
            if has_existing_state and stored_tid > 0 and tid > 0 and tid != stored_tid:
                raise LotteryServiceError(
                    "指定的帖子 tid (%d) 与分轮活动已有 tid (%d) 不一致" % (tid, stored_tid),
                    status_code=400,
                )
        else:
            tid = stored_tid
        if tid <= 0:
            raise LotteryServiceError("请提供有效的贴吧帖子 ID 或帖子链接", status_code=400)

        raw_prize = payload.get("prize_name")
        if raw_prize is None:
            raw_prize = payload.get("prize")
        if raw_prize is None or (isinstance(raw_prize, str) and not raw_prize.strip()):
            inherited_prize = str(state.get("prize") or "").strip()
            if raw_prize is not None and not inherited_prize:
                raise LotteryServiceError("奖品名称不能为空", status_code=400)
            prize_name = inherited_prize or "奖品"
        else:
            if not isinstance(raw_prize, str):
                raise LotteryServiceError("prize_name 必须是字符串", status_code=400)
            prize_name = raw_prize.strip()
        if not prize_name or len(prize_name) > _MAX_PRIZE_NAME_LEN:
            raise LotteryServiceError(
                "奖品名称长度须在 1 到 %d 个字符之间" % _MAX_PRIZE_NAME_LEN,
                status_code=400,
            )

        raw_total = payload.get("total")
        if raw_total is None or (isinstance(raw_total, str) and not raw_total.strip()):
            target_total = tp._int(state.get("total")) if has_existing_state else 0
        else:
            target_total = _parse_int(raw_total, "total", min_val=0, max_val=_MAX_TOTAL_ROUND)

        raw_per_round = payload.get("per_round")
        if raw_per_round is None or (isinstance(raw_per_round, str) and not raw_per_round.strip()):
            stored_pr = tp._int(state.get("per_round")) if has_existing_state else 0
            per_round = stored_pr if stored_pr > 0 else 20
        else:
            per_round = _parse_int(raw_per_round, "per_round", min_val=1, max_val=_MAX_PER_ROUND)

        return tid, prize_name, target_total, per_round

    def prepare_run_payload(self, payload: dict) -> dict:
        """同步校验全部抽奖请求参数（供 HTTP 路由在入队前即时返回 400/404）。"""
        if not isinstance(payload, dict):
            raise LotteryServiceError("请求体必须是 JSON 对象", status_code=400)

        raw_mode_val = payload.get("mode")
        if raw_mode_val is None:
            raw_mode = "draw"
        elif isinstance(raw_mode_val, str):
            raw_mode = (raw_mode_val.strip().lower() or "draw")
        else:
            raise LotteryServiceError("抽奖模式仅支持 draw 或 round", status_code=400)
        if raw_mode not in ("draw", "round"):
            raise LotteryServiceError("抽奖模式仅支持 draw 或 round", status_code=400)

        request_id = payload.get("request_id", "")
        if not isinstance(request_id, str) or (request_id and not lottery.REQUEST_ID_RE.fullmatch(request_id)):
            raise LotteryServiceError("request_id 需为 1 至 128 位字母、数字、点、横线或下划线")
        digest = lottery.request_digest({k: v for k, v in payload.items() if k != "request_id"})
        exclude_op = _parse_bool(payload.get("exclude_op"), True, "exclude_op")
        floor_range = _parse_floor_range_web(payload.get("floor_range"))

        raw_keyword = payload.get("require_keyword")
        if raw_keyword is None:
            require_keyword = ""
        elif isinstance(raw_keyword, str):
            require_keyword = raw_keyword.strip()
            if len(require_keyword) > _MAX_KEYWORD_LEN:
                raise LotteryServiceError("关键词长度不能超过 %d 个字符" % _MAX_KEYWORD_LEN, status_code=400)
        else:
            raise LotteryServiceError("require_keyword 必须是字符串", status_code=400)

        min_length = _parse_int(payload.get("min_length"), "min_length", default=0, min_val=0, max_val=_MAX_MIN_LENGTH)
        blacklist = _parse_blacklist_web(payload.get("blacklist"))
        default_backup = 5 if raw_mode == "round" else 10
        backup_count = _parse_int(payload.get("backup"), "backup", default=default_backup, min_val=0, max_val=_MAX_BACKUP)
        seed = _parse_seed_web(payload.get("seed"))
        weight_by_replies = _parse_bool(payload.get("weight_by_replies"), False, "weight_by_replies")
        pages = _parse_pages_web(payload.get("pages"))
        delay = _parse_delay(payload.get("delay"))

        base_opts = {
            "exclude_op": exclude_op,
            "floor_range": floor_range,
            "require_keyword": require_keyword,
            "min_length": min_length,
            "blacklist": blacklist,
            "weight_by_replies": weight_by_replies,
        }

        if raw_mode == "draw":
            tid = _parse_tid_web(payload.get("tid"))
            if tid <= 0:
                raise LotteryServiceError("请提供有效的贴吧帖子 ID 或帖子链接", status_code=400)
            allow_repeat = _parse_bool(payload.get("allow_repeat"), False, "allow_repeat")
            prizes = _parse_draw_prizes(payload)
            return {
                "_prepared": True,
                "mode": "draw",
                "request_id": request_id,
                "digest": digest,
                "tid": tid,
                "prizes": prizes,
                "opts": base_opts,
                "seed": seed,
                "backup_count": backup_count,
                "allow_repeat": allow_repeat,
                "pages": pages,
                "delay": delay,
            }

        raw_campaign_id = payload.get("campaign_id")
        create_new = _parse_bool(
            payload.get("create_new"), isinstance(raw_campaign_id, str) and not raw_campaign_id.strip(), "create_new"
        )
        implicit_new = create_new and not request_id
        explicit_campaign = False
        if raw_campaign_id is not None and (not isinstance(raw_campaign_id, str) or raw_campaign_id.strip()):
            if create_new:
                raise LotteryServiceError("create_new 与已有 campaign_id 不能同时使用")
            if not isinstance(raw_campaign_id, str):
                raise LotteryServiceError(_INVALID_ID_MSG, status_code=400)
            camp_dir_str, camp_slug = self._resolve_campaign_dir(raw_campaign_id.strip())
            explicit_campaign = True
        else:
            tid_initial = _parse_tid_web(payload.get("tid"))
            if tid_initial <= 0:
                raise LotteryServiceError("请提供有效的贴吧帖子 ID、帖子链接或 campaign_id", status_code=400)
            camp_slug = "campaign_%d" % tid_initial
            if create_new:
                request_id = request_id or secrets.token_hex(16)
                camp_slug = "campaign_new_" + lottery.sha256_text(request_id)[:32]
            if not CAMPAIGN_SLUG_RE.fullmatch(camp_slug):
                raise LotteryServiceError(_INVALID_ID_MSG, status_code=400)
            camp_dir_str, _ = self._resolve_campaign_dir("campaign:" + camp_slug)

        state_path = safe_confined_path(camp_dir_str, "state.json")
        has_existing_state = bool(
            state_path and os.path.isfile(state_path) and self._is_confined(state_path)
        )
        if explicit_campaign and not has_existing_state:
            raise LotteryServiceError("找不到指定的分轮活动", status_code=404)

        state = _load_campaign_state_safe(state_path, for_draw=True) if has_existing_state else {"rounds": [], "winners": []}
        _, _, target_total, _ = self._resolve_round_target_and_params(payload, state, has_existing_state)
        try:
            existing = lottery.committed_round(state, request_id, digest)
        except ValueError as exc:
            raise LotteryServiceError(str(exc), status_code=409) from exc
        if create_new and has_existing_state and not existing:
            raise LotteryServiceError("该活动标识已存在，请使用新的 request_id", status_code=409)
        drawn_before = len(state.get("winners") or [])
        pending = Path(camp_dir_str) / ".pending.json"
        if not existing and pending.is_file():
            try:
                lottery.matching_pending_round(pending, request_id, digest)
            except FileNotFoundError:
                pass  # 已被并发请求恢复，执行阶段持锁复查。
            except (OSError, ValueError) as exc:
                raise LotteryServiceError(str(exc), status_code=409) from exc
        if target_total > 0 and drawn_before >= target_total and not existing and not pending.is_file():
            raise LotteryServiceError(
                "该活动全部 %d/%d 名已抽完，无需继续开奖" % (drawn_before, target_total),
                status_code=400,
            )

        return {
            "_prepared": True,
            "mode": "round",
            "request_id": request_id,
            "digest": digest,
            "create_new": create_new,
            "implicit_new": implicit_new,
            "payload": dict(payload),
            "camp_dir_str": camp_dir_str,
            "camp_slug": camp_slug,
            "explicit_campaign": explicit_campaign,
            "base_opts": base_opts,
            "seed": seed,
            "backup_count": backup_count,
            "pages": pages,
            "delay": delay,
        }

    def run_draw_job(
        self,
        payload: dict,
        log: Optional[Callable[[str], None]] = None,
        stop_event=None,
    ) -> dict:
        """校验参数、抓取贴吧最新楼层并原子写出开奖凭证与公示文件。"""
        prepared = payload if (isinstance(payload, dict) and payload.get("_prepared")) else self.prepare_run_payload(payload)
        try:
            if prepared["mode"] == "draw":
                return self._execute_standalone_draw(prepared, log=log, stop_event=stop_event)
            if prepared["implicit_new"]:
                return self._run_implicit_new_campaign(prepared, log, stop_event)
            return self._execute_campaign_round(prepared, log=log, stop_event=stop_event)
        except lottery.PendingRoundConflict as exc:
            raise LotteryServiceError(str(exc), status_code=409) from exc
        except ValueError as exc:
            raise LotteryServiceError(str(exc), status_code=400) from exc
        except tp.ParseError as exc:
            raise LotteryServiceError("采集快照无效：%s" % exc, status_code=400) from exc

    def _fetch_replies(
        self,
        tid: int,
        pages: Optional[str],
        delay: float,
        log: Optional[Callable[[str], None]],
        stop_event=None,
    ) -> List[dict]:
        cookie = self._resolve_cookie()
        try:
            fetched = tp.fetch_pc_api(
                tid, cookie=cookie, pages=pages or None, delay=delay, log=log,
                stop_event=stop_event, max_pages=_MAX_WEB_PAGES,
            )
        except tp.ParseError as exc:
            raise LotteryServiceError("抓取贴吧回复失败：%s" % exc, status_code=502) from exc
        lottery.resolve_tid(fetched, tid)
        replies = tp.dedupe_records(fetched)
        if not replies:
            raise LotteryServiceError("没有抓到任何回复，本次开奖已取消", status_code=400)
        coverage = tp.collection_info(replies)
        if coverage["mode"] != "snapshot":
            lottery.check_page_scope(pages or "", coverage)
        _check_snapshot_budget(replies)
        return replies

    def _job_detail(self, draw_id: str, entry: Optional[dict] = None) -> dict:
        """首次提交和重试都依据落盘记录返回同一轮进度。"""
        if entry:
            # 已持锁取得提交记录，无须再经过可能正在被下一轮更新的活动目录索引。
            _, slug, round_slug = parse_draw_id(draw_id)
            draw_dir = safe_confined_path(self.results_dir, slug, round_slug)
            if not draw_dir or os.path.islink(os.path.join(self.results_dir, slug, round_slug)):
                raise LotteryServiceError(_INVALID_ID_MSG)
            detail = self._draw_detail(draw_id, draw_dir, "campaign:" + slug)
            if detail["round"] != entry["round"] or detail["result_sha256"] != entry["result_sha256"]:
                raise LotteryServiceError("已提交记录与本轮凭证不一致", status_code=409)
        else:
            detail = self.get_draw(draw_id)
        stats = detail["stats"]
        summary = {
            "mode": "round" if entry else "draw",
            "draw_id": draw_id,
            "tid": detail["tid"],
            "total_replies": stats["total_replies"],
            "unique_users": stats["unique_users"],
            "winner_count": len(detail["winners"]),
            "backup_count": len(detail["backup"]),
            "shortfall": detail["shortfall"],
            "seed": detail["seed"],
            "result_sha256": detail["result_sha256"],
        }
        if entry:
            drawn = entry["drawn_total"]
            target = entry["target_total"]
            summary.update({
                "campaign_id": detail["campaign_id"],
                "request_id": entry.get("request_id", ""),
                "round": entry["round"],
                "prize": detail["prizes"][0]["name"],
                "prev_won_count": drawn - entry["drawn"],
                "drawn_total": drawn,
                "target_total": target,
                "remaining": max(0, target - drawn) if target else 0,
                "finished": bool(target and drawn >= target),
            })
        detail["job_summary"] = summary
        return detail

    def _publish_standalone_request(
        self, target: Path, digest: str, submission: Optional[dict] = None, participants=None,
    ) -> bool:
        """持锁复用已发布场次或继续生成被中断的产物，采集期间释放锁。"""
        pending = target.with_name("." + target.name + ".pending.json")
        with lottery.campaign_lock(target.parent):
            if target.exists():
                saved = self._load_proof_from_dir(str(target))
                if saved.get("request_hash") != digest:
                    raise LotteryServiceError("request_id 已用于其他参数", status_code=409)
                if pending.is_file() and lottery.load_pending_draw(pending)["proof"] == saved:
                    pending.unlink()
                return True
            if pending.is_file():
                submission = lottery.load_pending_draw(pending)
                proof = submission["proof"]
                if proof.get("request_hash") != digest:
                    raise LotteryServiceError("request_id 已用于其他参数", status_code=409)
                participants, _ = lottery.build_pool(submission["replies"], proof["options"])
            elif submission is not None:
                lottery.save_pending_draw(pending, submission)
            else:
                return False
            proof = submission["proof"]
            lottery.publish_draw(target, proof, participants, submission["replies"])
            pending.unlink()
            return True

    def _execute_standalone_draw(
        self, prepared: dict, *, log: Optional[Callable[[str], None]], stop_event=None,
    ) -> dict:
        tid = prepared["tid"]
        prizes = prepared["prizes"]
        opts = prepared["opts"]
        request_id = prepared["request_id"]
        root = Path(self.results_dir)
        target = None
        if request_id:
            slug = "draw_" + lottery.sha256_text(request_id)[:32]
            confined = safe_confined_path(self.results_dir, slug)
            if not confined:
                raise LotteryServiceError("开奖输出目录越界")
            target = Path(confined)
            if self._publish_standalone_request(target, prepared["digest"]):
                return self._job_detail("draw:" + slug)

        replies = self._fetch_replies(tid, prepared["pages"], prepared["delay"], log, stop_event)
        participants, stats = lottery.build_pool(replies, opts)
        if not participants:
            raise LotteryServiceError("过滤后没有有效参与人，请检查过滤条件")
        result = lottery.run_draw(
            participants, prizes, prepared["seed"], prepared["backup_count"],
            prepared["allow_repeat"], opts["weight_by_replies"],
        )
        proof = lottery.build_proof(
            tid=tid, source="replies.jsonl", prizes=prizes, seed=prepared["seed"],
            allow_repeat=prepared["allow_repeat"], backup_count=prepared["backup_count"],
            opts=opts, stats=stats, replies=replies, participants=participants, result=result,
        )
        if request_id:
            proof["request_id"] = request_id
            proof["request_hash"] = prepared["digest"]
        if len(lottery.proof_text(proof).encode("utf-8")) > _MAX_VERIFY_JSON_BYTES:
            raise LotteryServiceError("凭证超过 16 MiB 核验上限，请减少奖项数量")
        if target is None:
            target = lottery.pick_out_dir(root, prizes)
            lottery.publish_draw(target, proof, participants, replies)
        else:
            self._publish_standalone_request(
                target, prepared["digest"], {"proof": proof, "replies": replies}, participants
            )
        return self._job_detail("draw:" + target.name)

    def _run_implicit_new_campaign(self, prepared: dict, log, stop_event) -> dict:
        """兼容未传 request_id 的新建调用，成功回执前保留同参请求的恢复入口。"""
        root = Path(self.results_dir)
        reservation = root / (".new-campaign-" + prepared["digest"] + ".json")
        with lottery.campaign_lock(root):
            if reservation.is_symlink():
                raise LotteryServiceError("新建活动请求记录路径异常")
            if reservation.is_file():
                request_id = _read_json_file(str(reservation), max_bytes=256)
                if not isinstance(request_id, str) or not lottery.REQUEST_ID_RE.fullmatch(request_id):
                    raise LotteryServiceError("新建活动请求记录损坏", status_code=409)
            else:
                request_id = prepared["request_id"]
                tp.atomic_write_text(reservation, json.dumps(request_id))
            slug = "campaign_new_" + lottery.sha256_text(request_id)[:32]
            camp_dir, _ = self._resolve_campaign_dir("campaign:" + slug)
        request = dict(prepared, request_id=request_id, camp_dir_str=camp_dir, camp_slug=slug)
        result = self._execute_campaign_round(request, log=log, stop_event=stop_event)
        # 并发的同参调用可能仍在提交。仅在已取得成功回执且预留仍归本次请求时释放。
        with lottery.campaign_lock(root):
            if reservation.is_symlink():
                raise LotteryServiceError("新建活动请求记录路径异常")
            if reservation.is_file() and _read_json_file(str(reservation), max_bytes=256) == request_id:
                reservation.unlink()
        return result

    def _execute_campaign_round(
        self, prepared: dict, *, log: Optional[Callable[[str], None]], stop_event=None,
    ) -> dict:
        payload = prepared["payload"]
        camp_dir_str = prepared["camp_dir_str"]
        camp_slug = prepared["camp_slug"]
        camp_dir = Path(camp_dir_str)
        request_id = prepared["request_id"]
        digest = prepared["digest"]
        if prepared["explicit_campaign"] and not (camp_dir / "state.json").is_file():
            raise LotteryServiceError("找不到指定的分轮活动", status_code=404)

        with lottery.campaign_lock(camp_dir):
            state_path = safe_confined_path(camp_dir_str, "state.json")
            if not state_path or not self._is_confined(state_path):
                raise LotteryServiceError(_INVALID_ID_MSG)
            if os.path.isfile(state_path):
                state = _load_campaign_state_safe(state_path, for_draw=True)
            elif prepared["explicit_campaign"]:
                raise LotteryServiceError("找不到指定的分轮活动", status_code=404)
            else:
                state = {"rounds": [], "winners": []}

            tid, _, _, _ = self._resolve_round_target_and_params(payload, state, bool(state["rounds"]))
            entry = lottery.recover_campaign_round(
                camp_dir, state, request_id, digest, tid, max_bytes=_MAX_VERIFY_JSON_BYTES,
            )
            if entry is None:
                if prepared["create_new"] and state["rounds"]:
                    raise LotteryServiceError("活动标识已存在，请使用新的 request_id", status_code=409)
                entry = self._draw_next_round(prepared, camp_dir, state, log, stop_event)
        draw_id = "campaign:%s/round_%02d" % (camp_slug, entry["round"])
        return self._job_detail(draw_id, entry)

    def _draw_next_round(
        self, prepared: dict, camp_dir: Path, state: dict, log: Optional[Callable[[str], None]], stop_event,
    ) -> dict:
        payload = prepared["payload"]
        tid, prize_name, target_total, per_round = self._resolve_round_target_and_params(
            payload, state, bool(state["rounds"])
        )
        prev_winners = state["winners"]
        drawn_before = len(prev_winners)
        if target_total > 0 and drawn_before >= target_total:
            raise LotteryServiceError(
                "该活动全部 %d/%d 名已抽完，无需继续开奖" % (drawn_before, target_total)
            )
        this_count = min(per_round, target_total - drawn_before) if target_total > 0 else per_round
        round_no = len(state["rounds"]) + 1
        settings = lottery.campaign_settings(camp_dir, state)
        overrides = {
            k: v for k, v in prepared["base_opts"].items()
            if k in payload or k not in settings["options"]
        }
        opts = lottery.round_options(settings, overrides, prev_winners)
        backup_count = _parse_int(
            payload.get("backup", settings["backup"]), "backup", min_val=0, max_val=_MAX_BACKUP
        )
        pages = _parse_pages_web(payload.get("pages", settings["pages"]))
        delay = _parse_delay(payload.get("delay", settings["delay"]))
        replies = self._fetch_replies(tid, pages, delay, log, stop_event)
        participants, stats = lottery.build_pool(replies, opts)
        if not participants:
            raise LotteryServiceError("没有剩余有效参与人（均已中奖或被过滤）")
        prizes = [{"name": prize_name, "count": this_count}]
        result = lottery.run_draw(
            participants, prizes, prepared["seed"], backup_count, False, opts["weight_by_replies"]
        )
        proof = lottery.build_proof(
            tid=tid, source="replies.jsonl", prizes=prizes, seed=prepared["seed"], allow_repeat=False,
            backup_count=backup_count, opts=opts, stats=stats, replies=replies, participants=participants,
            result=result, round_no=round_no,
        )
        return lottery.commit_campaign_round(
            camp_dir, state, proof=proof, replies=replies, participants=participants,
            target_total=target_total, per_round=per_round, pages=pages, delay=delay,
            request_id=prepared["request_id"], digest=prepared["digest"], max_proof_bytes=_MAX_VERIFY_JSON_BYTES,
        )

    # -------------------------------------------------------------- 公证复核引擎

    def _load_verify_inputs(self, payload: dict) -> Tuple[Any, List[dict]]:
        raw_draw_id = payload.get("draw_id")
        raw_proof = payload.get("proof")
        raw_replies_jsonl = payload.get("replies_jsonl")

        if raw_draw_id is not None and str(raw_draw_id).strip():
            if not isinstance(raw_draw_id, str):
                raise LotteryServiceError(_INVALID_ID_MSG, status_code=400)
            draw_dir, _, _, _, _ = self._resolve_draw_dir(raw_draw_id.strip())
            proof_obj = self._load_proof_from_dir(draw_dir)
            if raw_replies_jsonl is not None and str(raw_replies_jsonl).strip():
                replies = _parse_jsonl_text(raw_replies_jsonl)
            else:
                replies_path = self._find_confined_replies_path(draw_dir, proof_obj)
                if not replies_path:
                    raise LotteryServiceError(
                        "该开奖记录缺少本地回复快照，请提供 replies_jsonl 内容后再核验",
                        status_code=400,
                    )
                try:
                    replies = tp.read_jsonl(
                        replies_path,
                        max_bytes=_MAX_VERIFY_JSON_BYTES,
                        max_lines=_MAX_VERIFY_LINES,
                    )
                except tp.ParseError as exc:
                    reason = _verify_unavailable_reason(replies_path)
                    raise LotteryServiceError(reason or "读取回复快照失败：%s" % exc, status_code=400) from exc
                if not replies:
                    raise LotteryServiceError("本地回复快照为空，无法核验", status_code=400)
            return proof_obj, replies

        if raw_proof is not None:
            if isinstance(raw_proof, str):
                if len(raw_proof.encode("utf-8", errors="ignore")) > _MAX_VERIFY_JSON_BYTES:
                    raise LotteryServiceError("proof 内容体积超过 16MB 上限", status_code=400)
                try:
                    proof_obj = json.loads(raw_proof.lstrip("\ufeff"))
                except ValueError as exc:
                    raise LotteryServiceError("proof JSON 解析失败：%s" % exc, status_code=400) from exc
            elif isinstance(raw_proof, dict):
                proof_obj = raw_proof
            else:
                raise LotteryServiceError("proof 必须是 JSON 对象或 JSON 字符串", status_code=400)
            if raw_replies_jsonl is None or not str(raw_replies_jsonl).strip():
                raise LotteryServiceError("离线核验必须同时提供 proof 与 replies_jsonl", status_code=400)
            return proof_obj, _parse_jsonl_text(raw_replies_jsonl)

        raise LotteryServiceError("请提供 draw_id 或 proof + replies_jsonl", status_code=400)

    def verify(self, payload: dict) -> dict:
        """按 lottery.py 的凭证版本重放复核，并可选校验个人核验码。"""
        if not isinstance(payload, dict):
            raise LotteryServiceError("请求体必须是 JSON 对象", status_code=400)

        raw_code = payload.get("code")
        if raw_code is not None and not isinstance(raw_code, str):
            raise LotteryServiceError("code 核验码必须是字符串")
        normalized = (raw_code or "").strip().upper()
        if normalized and (not raw_code.strip().isascii() or not VERIFY_CODE_RE.fullmatch(normalized)):
            raise LotteryServiceError("code 核验码格式无效，应为 TL-XXXX-YYYY")
        proof_obj, replies = self._load_verify_inputs(payload)
        try:
            ver = lottery.verify_proof(
                proof_obj,
                replies,
                max_seed_len=512,
                max_prizes=_MAX_VERIFY_PRIZES,
                max_total_prizes=_MAX_VERIFY_TOTAL_PRIZE_COUNT,
                max_backup=_MAX_VERIFY_BACKUP_COUNT,
            )
        except ValueError as exc:
            raise LotteryServiceError(str(exc), status_code=400) from exc

        proof = ver["proof"]
        passed = ver["passed"]
        proof_winners = proof.get("winners") or []

        code_match: Optional[dict] = None
        if normalized:
            matched_winner: Optional[dict] = None
            if passed:
                res_sha = str(proof["result_sha256"])
                for w in lottery.sort_winners_by_floor(proof_winners):
                    expected = winner_verify_code(res_sha, w)
                    if hmac.compare_digest(expected, normalized):
                        matched_winner = _enrich_winner(w, res_sha)
                        break
            code_match = {
                "code": normalized,
                "matched": matched_winner is not None,
                "winner": matched_winner,
            }

        return {
            "ok": True,
            "passed": passed,
            "checks": ver["checks"],
            "algorithm": ver["algorithm"],
            "seed": ver["seed"],
            "result_sha256": ver["result_sha256"],
            "winner_count": ver["winner_count"],
            "code_match": code_match,
        }
