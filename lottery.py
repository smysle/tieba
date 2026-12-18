#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""贴吧抽奖：回复去重 → 抽奖 → 可复核凭证。

用法速览
  python3 lottery.py stats  --input data/replies.jsonl
  python3 lottery.py draw   --input data/replies.jsonl --prize "KFC=150" --backup 50
  python3 lottery.py round  --tid "https://tieba.baidu.com/p/12345" --prize "瑞幸" --total 150 --per-round 20 --exclude-op
  python3 lottery.py verify --proof results/xxx/proof.json --input data/replies.jsonl
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import datetime
import hashlib
import io
import json
import math
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows 回退进程锁
    fcntl = None  # type: ignore

import tieba_parse as tp

ALGORITHM_V1 = "splitmix64+fisher-yates/v1"
ALGORITHM = "splitmix64+fisher-yates/v2"
MASK64 = (1 << 64) - 1
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
SAFE_DIR_CHAR_RE = re.compile(r"[^A-Za-z0-9._\u4e00-\u9fff-]+")
_TIEBA_URL_RE = re.compile(
    r"^(?:https?://)?(?:[A-Za-z0-9_-]+\.)?tieba\.baidu\.com/p/([0-9]+)(?:[/?#].*)?$",
    re.IGNORECASE,
)
_FALLBACK_CAMPAIGN_LOCK = threading.Lock()
REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")


@contextlib.contextmanager
def _file_lock(lock_path: Path):
    """锁定独立文件，原子替换数据文件时锁仍然有效。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_symlink():
        raise ValueError("锁路径不能是符号链接")
    if fcntl is None:
        with _FALLBACK_CAMPAIGN_LOCK:
            yield
        return
    fh = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def campaign_lock(campaign_dir: Path):
    return _file_lock(Path(campaign_dir) / ".lock")


class SplitMix64:
    """自实现 PRNG，保证跨平台、跨 Python 版本结果一致，抽奖可复现。"""

    __slots__ = ("state",)

    def __init__(self, seed_hex: str, *, legacy_v1: bool = False) -> None:
        seed = (seed_hex or "").strip()
        if not seed:
            raise ValueError("seed 不能为空")
        max_hex_len = 64 if legacy_v1 else 16
        if re.fullmatch(r"[0-9a-fA-F]{1,%d}" % max_hex_len, seed):
            self.state = int(seed, 16) & MASK64
        else:
            digest = hashlib.sha256(seed.encode("utf-8")).digest()
            self.state = int.from_bytes(digest[:8], "big") & MASK64

    def next_u64(self) -> int:
        self.state = (self.state + 0x9E3779B97F4A7C15) & MASK64
        z = self.state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & MASK64
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & MASK64
        return (z ^ (z >> 31)) & MASK64

    def randbelow(self, n: int) -> int:
        if n <= 0 or n >= (1 << 64):
            raise ValueError("randbelow 要求 1 <= n < 2^64")
        bits = n.bit_length()
        while True:
            r = self.next_u64() >> (64 - bits)
            if r < n:
                return r


def shuffle(seq: List, rng: SplitMix64) -> None:
    for i in range(len(seq) - 1, 0, -1):
        j = rng.randbelow(i + 1)
        seq[i], seq[j] = seq[j], seq[i]


def new_seed() -> str:
    return secrets.token_hex(16)


def dedupe_key(rec: dict) -> Tuple[str, str]:
    uid = tp._int(rec.get("user_id"))
    if uid:
        return "uid:%d" % uid, "user_id"
    name = str(rec.get("user_name") or "").strip()
    if name:
        return "un:%s" % name.lower(), "user_name"
    portrait = str(rec.get("portrait") or "").strip()
    if portrait:
        return "pt:%s" % portrait, "portrait"
    nick = str(rec.get("nickname") or "").strip()
    if nick:
        return "nk:%s" % nick, "nickname"
    floor = tp._int(rec.get("floor"))
    pid = tp._int(rec.get("post_id"))
    return "anon:%s" % (floor or pid), "anonymous"


def parse_floor_range(spec: Optional[str]) -> Optional[Tuple[int, int]]:
    if not spec:
        return None
    m = re.match(r"^\s*([0-9]+)\s*[-~,]\s*([0-9]+)\s*$", str(spec))
    if not m:
        raise SystemExit("--floor-range 格式应为 A-B，例如 2-1010")
    lo, hi = int(m.group(1)), int(m.group(2))
    return (min(lo, hi), max(lo, hi))


def _looks_like_path(spec: str) -> bool:
    s = spec.strip()
    if "/" in s or "\\" in s:
        return True
    return s.lower().endswith((".txt", ".csv", ".list"))


def load_blacklist(spec: Optional[str]) -> List[str]:
    if not spec:
        return []
    raw = str(spec).strip()
    if not raw:
        return []
    path = Path(raw)
    if path.exists():
        if path.is_dir():
            raise SystemExit("黑名单路径是目录而不是文件：%s" % raw)
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            raise SystemExit("读取黑名单失败：%s（%s）" % (raw, exc))
        items: List[str] = []
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                items.append(line)
        return items
    if _looks_like_path(raw):
        raise SystemExit("找不到黑名单文件：%s" % raw)
    return [s.strip() for s in raw.split(",") if s.strip()]


def winner_identity(winner: dict) -> dict:
    """保留可跨轮匹配的同类型标识，兼容旧名单中只剩 key 的情况。"""
    key = str(winner.get("key") or "")
    uid = tp._int(winner.get("user_id")) or (tp._int(key[4:]) if key.startswith("uid:") else 0)
    name = str(winner.get("user_name") or winner.get("identity_name") or "").strip().lower()
    portrait = str(winner.get("portrait") or "").strip().split("?")[0]
    if not name and key.startswith("un:"):
        name = key[3:].lower()
    if not portrait and key.startswith("pt:"):
        portrait = key[3:]
    identity = {}
    if uid:
        identity["user_id"] = uid
    if name:
        identity["user_name"] = name
    if portrait:
        identity["portrait"] = portrait
    if not identity:
        identity["key"] = key or dedupe_key(winner)[0]
    return identity


def _previous_winner_matcher(winners: Sequence[dict], replies: Sequence[dict]):
    # 两边均有 UID 时只认 UID。任一侧缺少 UID 才退回用户名或 portrait。
    uids = set()
    aliases = set()
    without_uid = set()
    for winner in winners:
        identity = winner_identity(winner)
        uid = identity.pop("user_id", 0)
        aliases.update(identity.items())
        if uid:
            uids.add(uid)
        else:
            without_uid.update(identity.items())

    # 同一 UID 可能只在某一条回复中携带用户名。先找出全部命中者，
    # 再收集这些人的别名供无 UID 的回复匹配，避免为全帖用户建立身份表。
    if without_uid:
        for rec in replies:
            uid = tp._int(rec.get("user_id"))
            if uid and not without_uid.isdisjoint(winner_identity(rec).items()):
                uids.add(uid)
    if uids:
        for rec in replies:
            if tp._int(rec.get("user_id")) in uids:
                identity = winner_identity(rec)
                identity.pop("user_id", None)
                aliases.update(identity.items())

    def matches(rec: dict) -> bool:
        identity = winner_identity(rec)
        uid = identity.pop("user_id", 0)
        if uid:
            return uid in uids or not without_uid.isdisjoint(identity.items())
        return not aliases.isdisjoint(identity.items())

    return matches


def identity_notice(proof: dict) -> str:
    opts = proof.get("options") or {}
    previous = opts.get("previous_winners") if isinstance(opts, dict) else None
    if not isinstance(previous, list) or not previous:
        return ""
    stats = proof.get("stats") or {}
    mix = stats.get("keymix") if isinstance(stats, dict) else None
    weak_now = isinstance(mix, dict) and (mix.get("nickname") or mix.get("anonymous"))
    if weak_now or any(isinstance(w, dict) and "key" in w for w in previous):
        return "部分用户仅有昵称或匿名楼层，跨轮去重无法确认同名或更名者的身份"
    return ""


def _filter_replies(
    replies: Sequence[dict], opts: dict, *, legacy_v1: bool = False, link_identities: bool = True,
) -> Tuple[List[dict], dict]:
    stats = {
        "total_replies": len(replies),
        "excluded_op": 0,
        "out_of_range": 0,
        "keyword_miss": 0,
        "too_short": 0,
        "blacklisted": 0,
    }
    floor_range = opts.get("floor_range")
    keyword = (opts.get("require_keyword") or "").strip().lower()
    min_length = tp._int(opts.get("min_length"))
    blacklist = {
        str(b).strip().lower()
        for b in (opts.get("blacklist") or [])
        if b is not None and str(b).strip()
    }
    exclude_op = bool(opts.get("exclude_op"))
    previous = opts.get("previous_winners")
    already_won = _previous_winner_matcher(previous, replies if link_identities else ()) if previous else None

    op_uids = set()
    op_names = set()
    if exclude_op and not legacy_v1:
        for rec in replies:
            if rec.get("_is_op") or tp._int(rec.get("floor")) == 1:
                uid = tp._int(rec.get("user_id"))
                uname = str(rec.get("user_name") or "").strip().lower()
                if uid:
                    op_uids.add(uid)
                if uname:
                    op_names.add(uname)

    filtered: List[dict] = []
    for rec in replies:
        floor = tp._int(rec.get("floor"))
        uid = tp._int(rec.get("user_id"))
        uname = str(rec.get("user_name") or "").strip()
        if exclude_op:
            is_op = (
                bool(rec.get("_is_op"))
                or (uid != 0 and uid in op_uids)
                or (bool(uname) and uname.lower() in op_names)
            )
            if is_op:
                stats["excluded_op"] += 1
                continue
        if floor_range and not (floor_range[0] <= floor <= floor_range[1]):
            stats["out_of_range"] += 1
            continue
        content = str(rec.get("content") or "")
        if keyword and keyword not in content.lower():
            stats["keyword_miss"] += 1
            continue
        if min_length and len(content.strip()) < min_length:
            stats["too_short"] += 1
            continue
        if already_won and already_won(rec):
            stats["blacklisted"] += 1
            continue
        if blacklist and legacy_v1:
            ident = {str(rec.get(k) or "").lower() for k in ("user_name", "nickname", "user_id")}
            if ident & blacklist:
                stats["blacklisted"] += 1
                continue
        elif blacklist:
            rec_key, rec_kind = dedupe_key(rec)
            ident = {
                s
                for s in (
                    uname.lower(),
                    str(rec.get("nickname") or "").strip().lower(),
                    str(rec.get("portrait") or "").strip().lower(),
                    str(uid) if uid else "",
                    rec_key.lower() if rec_kind == "anonymous" else "",
                )
                if s
            }
            if ident & blacklist:
                stats["blacklisted"] += 1
                continue
        filtered.append(rec)
    return filtered, stats


def build_pool(
    replies: Sequence[dict], opts: dict, *, legacy_v1: bool = False, link_identities: bool = True,
) -> Tuple[List[dict], dict]:
    filtered, stats = _filter_replies(replies, opts, legacy_v1=legacy_v1, link_identities=link_identities)
    stats["kept_replies"] = len(filtered)
    stats["duplicate_hits"] = 0
    stats["keymix"] = {}

    pool: Dict[str, dict] = {}
    for rec in filtered:
        key, kind = dedupe_key(rec)
        if legacy_v1 and kind == "anonymous":
            key = "anon:%s" % (rec.get("floor") or rec.get("post_id"))
        stats["keymix"][kind] = stats["keymix"].get(kind, 0) + 1
        rec_floor = tp._int(rec.get("floor"))
        rec_uid = tp._int(rec.get("user_id"))
        rec_date = str(rec.get("date") or "")
        if key in pool:
            stats["duplicate_hits"] += 1
            entry = pool[key]
            entry["replies"] += 1
            cur_floor = entry["floor"]
            if rec_floor > 0 and ((cur_floor <= 0 and not legacy_v1) or rec_floor < cur_floor):
                entry["floor"] = rec_floor
                if rec_date:
                    entry["first_date"] = rec_date
            if not entry["portrait"] and rec.get("portrait"):
                entry["portrait"] = str(rec["portrait"]).strip()
            if not legacy_v1 and not entry["user_name"] and rec.get("user_name"):
                entry["identity_name"] = str(rec["user_name"]).strip()
        else:
            uname = str(rec.get("user_name") or "").strip()
            if legacy_v1:
                nick = str(rec.get("nickname") or rec.get("user_name") or "").strip()
            else:
                nick = str(rec.get("nickname") or "").strip() or uname
            pool[key] = {
                "key": key,
                "floor": rec_floor,
                "user_id": rec_uid,
                "user_name": uname,
                "nickname": nick,
                "portrait": str(rec.get("portrait") or "").strip(),
                "replies": 1,
                "first_date": rec_date,
                "key_kind": kind,
            }

    participants = sorted(pool.values(), key=lambda p: p["key"])
    stats["unique_users"] = len(participants)
    stats["anonymous"] = sum(1 for p in participants if p["key_kind"] == "anonymous")
    return participants, stats


def parse_prizes(specs: Optional[Sequence[str]]) -> List[dict]:
    specs = list(specs or [])
    if not specs:
        specs = ["奖品=150"]
    prizes = []
    for spec in specs:
        m = re.match(r"^\s*(?P<name>.+?)\s*[=:：]\s*(?P<num>[0-9]+)\s*$", spec)
        if not m:
            raise SystemExit('--prize 格式应为 "名称=数量"，例如 --prize "KFC=150"')
        count = int(m.group("num"))
        if count <= 0:
            raise SystemExit("--prize 数量必须大于 0：%s" % spec)
        prizes.append({"name": m.group("name").strip(), "count": count})
    return prizes


def make_order(
    participants: Sequence[dict],
    seed: str,
    weight_by_replies: bool = False,
    *,
    legacy_v1: bool = False,
) -> List[str]:
    rng = SplitMix64(seed, legacy_v1=legacy_v1)
    if weight_by_replies:
        idx_pool: List[int] = []
        for i, p in enumerate(participants):
            idx_pool.extend([i] * max(1, tp._int(p.get("replies"), 1)))
        shuffle(idx_pool, rng)
        order: List[str] = []
        seen = set()
        for i in idx_pool:
            if i in seen:
                continue
            seen.add(i)
            order.append(participants[i]["key"])
        return order
    order = [p["key"] for p in participants]
    shuffle(order, rng)
    return order


def run_draw(
    participants: Sequence[dict],
    prizes: Sequence[dict],
    seed: str,
    backup_count: int = 0,
    allow_repeat: bool = False,
    weight_by_replies: bool = False,
    *,
    legacy_v1: bool = False,
) -> dict:
    by_key = {p["key"]: p for p in participants}
    winners: List[dict] = []
    shortfall = 0

    if allow_repeat:
        for idx, prize in enumerate(prizes):
            name = str(prize["name"])
            prize_seed = (seed + ":" + name) if legacy_v1 else ("%s:prize:%d:%s" % (seed, idx, name))
            order = make_order(participants, prize_seed, weight_by_replies, legacy_v1=legacy_v1)
            for n in range(1, int(prize["count"]) + 1):
                if n > len(order):
                    shortfall += 1
                    continue
                key = order[n - 1]
                winners.append(_winner_row(name, n, by_key[key]))
        order = make_order(participants, seed + ":backup", weight_by_replies, legacy_v1=legacy_v1)
    else:
        order = make_order(participants, seed, weight_by_replies, legacy_v1=legacy_v1)
        cursor = 0
        for prize in prizes:
            name = str(prize["name"])
            for n in range(1, int(prize["count"]) + 1):
                if cursor >= len(order):
                    shortfall += 1
                    continue
                key = order[cursor]
                cursor += 1
                winners.append(_winner_row(name, n, by_key[key]))

    won = {w["key"] for w in winners}
    backup_keys = [k for k in order if k not in won][: max(0, int(backup_count))]
    backup = [_backup_row(i + 1, by_key[k]) for i, k in enumerate(backup_keys)]

    return {
        "seed": seed,
        "order": order,
        "winners": winners,
        "backup": backup,
        "shortfall": shortfall,
    }


def _winner_row(prize: str, seq: int, p: dict) -> dict:
    return {
        "prize": prize,
        "seq": seq,
        "key": p["key"],
        "floor": p["floor"],
        "user_name": p["user_name"],
        "nickname": p["nickname"],
        "user_id": p["user_id"],
        "replies": p["replies"],
    }


def _backup_row(seq: int, p: dict) -> dict:
    return {
        "seq": seq,
        "key": p["key"],
        "floor": p["floor"],
        "user_name": p["user_name"],
        "nickname": p["nickname"],
        "user_id": p["user_id"],
    }


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def input_fingerprint(replies: Sequence[dict]) -> str:
    h = hashlib.sha256()
    for rec in sorted(replies, key=lambda r: (tp._int(r.get("floor")), tp._int(r.get("post_id")))):
        h.update(tp.jsonl_line(rec).encode("utf-8"))
    return h.hexdigest()


def pool_fingerprint(participants: Sequence[dict], *, legacy_v1: bool = False) -> str:
    ordered = sorted(participants, key=lambda x: str(x["key"]))
    if legacy_v1:
        payload = "\n".join("%s|%s" % (p["key"], p["floor"]) for p in ordered)
        return sha256_text(payload)
    payload = "\n".join(
        json.dumps(
            [str(p["key"]), tp._int(p.get("floor")), tp._int(p.get("replies"), 1)],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        for p in ordered
    )
    return sha256_text(payload)


def result_fingerprint(winners: Sequence[dict], *, legacy_v1: bool = False) -> str:
    if legacy_v1:
        payload = "\n".join("%s|%s|%s" % (w["prize"], w["seq"], w["key"]) for w in winners)
        return sha256_text(payload)
    payload = "\n".join(
        json.dumps(
            [
                str(w["prize"]),
                tp._int(w.get("seq")),
                str(w["key"]),
                tp._int(w.get("floor")),
                tp._int(w.get("user_id")),
                str(w.get("user_name") or ""),
                str(w.get("nickname") or ""),
                tp._int(w.get("replies")),
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        for w in winners
    )
    return sha256_text(payload)


def _atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    tp.atomic_write_text(path, text, encoding=encoding)


def _csv_cell(val):
    if isinstance(val, str) and val.startswith(_CSV_FORMULA_PREFIXES):
        return "'" + val
    return val


def _write_csv(path: Path, headers: list, rows: list) -> None:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow([_csv_cell(c) for c in headers])
    for row in rows:
        w.writerow([_csv_cell(c) for c in row])
    _atomic_write_text(path, buf.getvalue(), encoding="utf-8-sig")


def _floor_sort_key(w: dict) -> Tuple[int, int, int]:
    floor = tp._int(w.get("floor"))
    return (0 if floor > 0 else 1, floor, tp._int(w.get("seq")))


def sort_winners_by_floor(winners: Sequence[dict]) -> List[dict]:
    """按奖品分组保序，每组内按楼层升序排列（未知楼层置后），并重排展示序号 1..N（不修改原列表）。"""
    groups: Dict[str, List[dict]] = {}
    order: List[str] = []
    for w in winners:
        if not isinstance(w, dict):
            continue
        prize = str(w.get("prize") or "")
        if prize not in groups:
            groups[prize] = []
            order.append(prize)
        groups[prize].append(w)
    out: List[dict] = []
    for prize in order:
        for display_seq, w in enumerate(sorted(groups[prize], key=_floor_sort_key), start=1):
            item = dict(w)
            item["seq"] = display_seq
            out.append(item)
    return out


def write_winners_csv(path: Path, winners: Sequence[dict]) -> None:
    ordered = sort_winners_by_floor(winners)
    rows = [[w["seq"], w["prize"], w["floor"], w["user_name"], w["nickname"], w["user_id"], w["replies"]]
            for w in ordered]
    _write_csv(path, ["序号", "奖品", "楼层", "用户名", "昵称", "用户ID", "回复次数"], rows)


def write_backup_csv(path: Path, backup: Sequence[dict]) -> None:
    rows = [[b["seq"], b["floor"], b["user_name"], b["nickname"], b["user_id"]] for b in backup]
    _write_csv(path, ["候补序号", "楼层", "用户名", "昵称", "用户ID"], rows)


def write_participants_csv(path: Path, participants: Sequence[dict]) -> None:
    rows = [[i, p["floor"], p["user_name"], p["nickname"], p["user_id"], p["replies"], p["key_kind"]]
            for i, p in enumerate(participants, start=1)]
    _write_csv(path, ["序号", "楼层", "用户名", "昵称", "用户ID", "回复次数", "去重键类型"], rows)


def _md_cell(value) -> str:
    text = str(value if value is not None else "")
    text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return text.replace("|", "\\|")


def _md_code_span(value) -> str:
    text = str(value if value is not None else "").replace("\r", " ").replace("\n", " ")
    runs = [len(m.group(0)) for m in re.finditer(r"`+", text)]
    fence = "`" * (max(runs, default=0) + 1)
    if text.startswith("`") or text.endswith("`"):
        return "%s %s %s" % (fence, text, fence)
    return "%s%s%s" % (fence, text, fence)


def write_winners_md(path: Path, winners: Sequence[dict], proof: dict) -> None:
    ordered = sort_winners_by_floor(winners)
    at_list = " ".join(
        "@" + (w["user_name"] or w["nickname"]).replace("\r", " ").replace("\n", " ")
        for w in ordered
        if (w["user_name"] or w["nickname"])
    )
    lines = [
        "# 抽奖结果 · %s" % proof["created_at"],
        "",
        "- 奖品：%s" % "、".join("%s × %d" % (p["name"], p["count"]) for p in proof["prizes"]),
        "- 总回复：%d 条 → 去重后 %d 人参与" % (proof["stats"]["total_replies"], proof["stats"]["unique_users"]),
        "- 随机种子：%s" % _md_code_span(proof["seed"]),
        "- 输入指纹：%s" % _md_code_span(proof.get("input_sha256", "")),
        "- 名单指纹：%s" % _md_code_span(proof.get("pool_sha256", "")),
        "- 结果指纹：%s" % _md_code_span(proof.get("result_sha256", "")),
        "",
        "## @ 名单（可直接粘贴）",
        "",
        at_list or "（无）",
        "",
        "## 中奖明细（按楼层排序）",
        "",
        "| 序号 | 奖品 | 楼层 | 用户名 | 昵称 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for w in ordered:
        lines.append(
            "| %d | %s | %d | %s | %s |"
            % (
                tp._int(w.get("seq")),
                _md_cell(w.get("prize")),
                tp._int(w.get("floor")),
                _md_cell(w.get("user_name")),
                _md_cell(w.get("nickname")),
            )
        )
    _atomic_write_text(path, "\n".join(lines) + "\n", encoding="utf-8")


def _truncate_slug(slug: str, max_chars: int = 40, max_bytes: int = 120) -> str:
    slug = slug[:max_chars]
    while len(slug.encode("utf-8")) > max_bytes:
        slug = slug[:-1]
    return slug.rstrip("_-") or "prize"


def pick_out_dir(base: Path, prizes: Sequence[dict]) -> Path:
    base = Path(base)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M")
    raw_slug = "_".join(
        "%s%d" % (SAFE_DIR_CHAR_RE.sub("", str(p["name"])).strip(".") or "prize", p["count"])
        for p in prizes
    )
    slug = _truncate_slug(raw_slug, max_chars=40, max_bytes=120)
    n = 1
    while True:
        name = ("%s_%s" % (stamp, slug)) if n == 1 else ("%s_%s-%d" % (stamp, slug, n))
        target = base / name
        try:
            target.mkdir(parents=True, exist_ok=False)
            return target
        except FileExistsError:
            n += 1


def resolve_tid(replies: Sequence[dict], *claims: int) -> int:
    """用明确的帖子 ID 约束本次输入，旧快照允许缺失 tid。"""
    tids = {tid for tid in claims if tid}
    for rec in replies:
        value = rec.get("tid")
        if value is None or value == "":
            continue
        tid = tp._int(value, -1)
        if tid < 0:
            raise ValueError("回复快照包含无效 tid")
        if tid:
            tids.add(tid)
    if len(tids) > 1:
        raise ValueError("帖子 tid 不一致，无法混用不同帖子：%s" % sorted(tids))
    return next(iter(tids), 0)


def snapshot_info(replies: Sequence[dict]) -> dict:
    return {**tp.collection_info(replies), "tid": resolve_tid(replies)}


def check_page_scope(pages: str, coverage: dict) -> None:
    """按原帖当时的总页数，比较请求和快照实际覆盖的页码集合。"""
    if coverage.get("mode") not in ("range", "full"):
        raise ValueError("快照缺少可核对的分页记录，请按活动范围重新采集")
    total = coverage["total_pages"]
    actual = coverage["successful_pages"]
    wanted = tp.parse_pages_spec(pages, total, max_pages=tp.MAX_JSONL_LINES)
    if wanted != actual:
        raise ValueError(
            "抽奖页码范围不一致：约定 %s，快照实际 %s。请提供匹配的快照，"
            "或明确指定与快照一致的 --pages（0 为全量）" % (pages or "全量", tp.page_ranges(actual))
        )


def build_proof(
    *,
    tid: int,
    source: str,
    prizes: Sequence[dict],
    seed: str,
    allow_repeat: bool,
    backup_count: int,
    opts: dict,
    stats: dict,
    replies: Sequence[dict],
    participants: Sequence[dict],
    result: dict,
    round_no: Optional[int] = None,
    created_at: Optional[str] = None,
) -> dict:
    """组装标准可复核公证凭证（CLI 与 Web 共用）。"""
    stamp = created_at or datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    proof: dict = {
        "version": 2,
        "created_at": stamp,
        "tid": resolve_tid(replies, tid),
        "collection": snapshot_info(replies),
    }
    if round_no is not None and int(round_no) > 0:
        proof["version"] = 3
        proof["round"] = int(round_no)
    proof.update({
        "source": str(source or ""),
        "prizes": list(prizes),
        "seed": seed,
        "algorithm": ALGORITHM,
        "allow_repeat": bool(allow_repeat),
        "backup_count": int(backup_count),
        "shortfall": int(result["shortfall"]),
        "options": {
            "exclude_op": bool(opts.get("exclude_op")),
            "floor_range": list(opts["floor_range"]) if opts.get("floor_range") else None,
            "require_keyword": str(opts.get("require_keyword") or ""),
            "min_length": tp._int(opts.get("min_length")),
            "blacklist": list(opts.get("blacklist") or []),
            "weight_by_replies": bool(opts.get("weight_by_replies")),
        },
        "stats": stats,
        "input_sha256": input_fingerprint(replies),
        "pool_sha256": pool_fingerprint(participants),
        "result_sha256": result_fingerprint(result["winners"]),
        "python": sys.version.split()[0],
        "winners": result["winners"],
        "backup": result["backup"],
    })
    if "previous_winners" in opts:
        proof["options"]["previous_winners"] = opts["previous_winners"]
    return proof


def proof_text(proof: dict) -> str:
    return json.dumps(proof, ensure_ascii=False, indent=2) + "\n"


def write_draw_artifacts(
    out_dir: Path,
    *,
    proof: dict,
    participants: Sequence[dict],
    post_text: Optional[str] = None,
    strict_report: bool = False,
) -> None:
    """原子写出单次/单轮抽奖全套产物（CSV / MD / 可选贴吧文案 / proof.json / report.html）。"""
    out_path = Path(out_dir)
    winners = proof.get("winners") or []
    backup = proof.get("backup") or []
    write_winners_csv(out_path / "winners.csv", winners)
    write_backup_csv(out_path / "backup.csv", backup)
    write_participants_csv(out_path / "participants.csv", participants)
    write_winners_md(out_path / "winners.md", winners, proof)
    if post_text is not None:
        _atomic_write_text(out_path / "tieba_post.txt", post_text, encoding="utf-8")
    _atomic_write_text(
        out_path / "proof.json",
        proof_text(proof),
        encoding="utf-8",
    )
    if strict_report:
        import report as rp
        rp.render(proof, out_path / "report.html")
    else:
        try:
            import report as rp
            rp.render(proof, out_path / "report.html")
        except (ImportError, OSError, ValueError, KeyError, TypeError) as exc:
            print("（报告渲染跳过：%s）" % exc)


def _parse_tid_arg(value) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise argparse.ArgumentTypeError("--tid 无效：%r" % (value,))
    if isinstance(value, int):
        if value < 0:
            raise argparse.ArgumentTypeError("--tid 不能为负数：%d" % value)
        return value
    s = str(value).strip()
    if not s:
        return 0
    if re.fullmatch(r"-?[0-9]+", s):
        num = int(s)
        if num < 0:
            raise argparse.ArgumentTypeError("--tid 不能为负数：%s" % s)
        return num
    m = _TIEBA_URL_RE.match(s)
    if m:
        num = int(m.group(1))
        if num <= 0:
            raise argparse.ArgumentTypeError("--tid 链接中的帖子 ID 必须大于 0：%s" % s)
        return num
    parsed = urllib.parse.urlsplit(s if "://" in s else "https://" + s)
    if parsed.hostname and parsed.hostname.lower().endswith("tieba.baidu.com"):
        qs = urllib.parse.parse_qs(parsed.query)
        kz = (qs.get("kz") or [""])[0].strip()
        if re.fullmatch(r"[0-9]+", kz) and int(kz) > 0:
            return int(kz)
    raise argparse.ArgumentTypeError("--tid 必须是正整数或贴吧帖子链接，收到：%s" % s)


def _normalize_tid(value) -> int:
    try:
        return _parse_tid_arg(value)
    except argparse.ArgumentTypeError as exc:
        raise SystemExit(str(exc))


def _non_negative_int(name: str):
    def _parse(value) -> int:
        try:
            n = int(value)
        except (TypeError, ValueError):
            raise argparse.ArgumentTypeError("%s 必须是整数：%s" % (name, value))
        if n < 0:
            raise argparse.ArgumentTypeError("%s 不能为负数：%d" % (name, n))
        return n
    return _parse


def _positive_int(name: str):
    def _parse(value) -> int:
        try:
            n = int(value)
        except (TypeError, ValueError):
            raise argparse.ArgumentTypeError("%s 必须是正整数：%s" % (name, value))
        if n <= 0:
            raise argparse.ArgumentTypeError("%s 必须大于 0：%d" % (name, n))
        return n
    return _parse


def _non_negative_float(name: str):
    def _parse(value) -> float:
        try:
            v = float(value)
        except (TypeError, ValueError):
            raise argparse.ArgumentTypeError("%s 必须是数字：%s" % (name, value))
        if not math.isfinite(v) or v < 0:
            raise argparse.ArgumentTypeError("%s 必须是非负有限数字：%s" % (name, value))
        return v
    return _parse


def cmd_collect(args) -> int:
    tid = _normalize_tid(args.tid)
    if float(args.delay) < 0:
        raise SystemExit("--delay 不能为负数")
    records: List[dict] = []

    if args.html:
        files = []
        for path in args.html:
            pth = Path(path)
            if not pth.exists():
                raise SystemExit("找不到文件：%s" % path)
            if pth.is_dir():
                dir_files = sorted(
                    (f for f in pth.iterdir() if f.is_file() and f.suffix.lower() in (".htm", ".html")),
                    key=lambda f: f.name,
                )
                files.extend(dir_files)
            elif pth.is_file():
                files.append(pth)
            else:
                raise SystemExit("不是有效文件：%s" % path)
        if not files:
            raise SystemExit("目录里没有 .html 文件：%s" % ", ".join(args.html))
        for path in files:
            got = tp.parse_html_file(str(path), tid=tid)
            records.extend(got)
            print("解析 %s → %d 条" % (path.name, len(got)))
    elif args.clipboard:
        try:
            text = subprocess.check_output(["pbpaste"]).decode("utf-8", "replace")
        except (subprocess.CalledProcessError, FileNotFoundError, OSError) as exc:
            raise SystemExit("读剪贴板失败：%s" % exc)
        if not text.strip():
            raise SystemExit("剪贴板是空的")
        records.extend(tp.parse_text_text(text, src="clipboard", tid=tid))
        print("解析剪贴板 → %d 条" % len(records))
    elif args.text:
        text_path = Path(args.text)
        if not text_path.is_file():
            raise SystemExit("找不到文本文件：%s" % args.text)
        records.extend(tp.parse_text_text(tp.read_text(str(text_path)), src="text:%s" % text_path.name, tid=tid))
        print("解析 %s → %d 条" % (args.text, len(records)))
    elif args.csv:
        csv_path = Path(args.csv)
        if not csv_path.is_file():
            raise SystemExit("找不到 CSV 文件：%s" % args.csv)
        records.extend(tp.parse_csv_file(str(csv_path), tid=tid))
        print("解析 %s → %d 条" % (args.csv, len(records)))
    elif tid:
        cookie = load_cookie(args.cookie_file) if args.cookie_file else ""
        if not cookie:
            print("（未带 cookie：走 r=1 倒序匿名也能翻完；结果偏少时再补 --cookie-file）")
        print("走网页端接口 /c/f/pb/page_pc 抓取 tid=%s …" % tid)
        records.extend(tp.fetch_pc_api(tid, cookie=cookie, pages=args.pages,
                                       delay=args.delay, log=print))
        print("抓取完成 → %d 条" % len(records))
    else:
        raise SystemExit("collect 需要 --html / --text / --csv / --clipboard / --tid 之一")

    out = Path(args.out)
    if out.exists() and out.is_dir():
        raise SystemExit("输出路径是目录而不是文件：%s" % out)
    tp.collection_info(records)
    lock_path = out.parent / (".collect-" + sha256_text(out.name) + ".lock")
    with _file_lock(lock_path):
        previous = tp.read_jsonl(str(out)) if args.append and out.exists() else []
        combined = previous + records
        resolve_tid(combined, tid)
        if previous:
            tp.collection_info(previous)
            # 追加是多批次合并，任何一批的全量声明都不能代表合并后的快照。
            for rec in combined:
                rec.pop("_collection", None)
        merged = tp.dedupe_records(combined)
        count = tp.write_jsonl(merged, str(out))
    print("写入 %s → %d 条（去重后）" % (out, count))
    return 0


def load_cookie(path: str) -> str:
    p = Path(path)
    if not p.is_file():
        raise SystemExit("找不到 Cookie 文件：%s" % path)
    try:
        raw = p.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        raise SystemExit("读取 Cookie 文件失败：%s（%s）" % (path, exc))
    lines = []
    for line in raw.splitlines():
        s = line.replace("\x00", "").strip()
        if not s or s.startswith("#"):
            continue
        lines.append(s)
    if not lines:
        return ""
    if all("=" not in line for line in lines):
        token = "".join("".join(line.split()) for line in lines)
        return ("BDUSS=" + token) if token else ""
    parts = []
    for line in lines:
        cleaned = " ".join(line.split()).strip(";")
        if cleaned:
            parts.append(cleaned)
    return "; ".join(parts)


def _opts_from_args(args) -> dict:
    floor_range = parse_floor_range(args.floor_range)
    min_length = tp._int(args.min_length)
    if min_length < 0:
        raise SystemExit("--min-length 不能为负数")
    options = {
        "exclude_op": bool(args.exclude_op),
        "floor_range": tuple(floor_range) if floor_range else None,
        "require_keyword": args.require_keyword or "",
        "min_length": min_length,
        "blacklist": load_blacklist(args.blacklist),
        "weight_by_replies": bool(args.weight_by_replies),
    }
    if args.cmd == "round":
        return {key: value for key, value in options.items() if getattr(args, key) is not None}
    return options


def _load_and_pool(args):
    path = Path(args.input)
    if not path.is_file():
        raise SystemExit("找不到输入：%s（先跑 collect）" % path)
    replies = tp.read_jsonl(str(path))
    if not replies:
        raise SystemExit("输入为空：%s" % path)
    opts = _opts_from_args(args)
    participants, stats = build_pool(replies, opts)
    return replies, opts, participants, stats


def cmd_stats(args) -> int:
    replies, opts, participants, stats = _load_and_pool(args)
    print("=" * 56)
    print("输入文件        %s" % args.input)
    print("抓到的回复      %d 条" % stats["total_replies"])
    if stats["excluded_op"]:
        print("剔除楼主        %d 条" % stats["excluded_op"])
    if stats["out_of_range"]:
        print("楼层区间外      %d 条" % stats["out_of_range"])
    if stats["keyword_miss"]:
        print("不含关键词      %d 条" % stats["keyword_miss"])
    if stats["too_short"]:
        print("过短            %d 条" % stats["too_short"])
    if stats["blacklisted"]:
        print("黑名单          %d 条" % stats["blacklisted"])
    print("-" * 56)
    print("有效回复        %d 条" % stats["kept_replies"])
    print("重复回复        %d 条（同一人多回）" % stats["duplicate_hits"])
    print("去重后参与人    %d 人" % stats["unique_users"])
    if stats["anonymous"]:
        print("其中匿名/无ID   %d 人" % stats["anonymous"])
    print("去重依据        %s" % ", ".join("%s×%d" % (k, v) for k, v in sorted(stats["keymix"].items())))
    if participants:
        multi = sum(1 for p in participants if p["replies"] > 1)
        top = sorted(participants, key=lambda p: -p["replies"])[:3]
        print("多次回复的人    %d 人" % multi)
        print("最活跃          %s" % "；".join("%s(%d次)" % (p["user_name"] or p["nickname"], p["replies"]) for p in top))
    print("=" * 56)
    return 0


def cmd_draw(args) -> int:
    if int(args.backup) < 0:
        raise SystemExit("--backup 不能为负数")
    tid = _normalize_tid(args.tid)
    replies, opts, participants, stats = _load_and_pool(args)
    tid = resolve_tid(replies, tid)
    tp.collection_info(replies)
    prizes = parse_prizes(args.prize)
    need = sum(p["count"] for p in prizes)
    seed = (args.seed or "").strip() or new_seed()
    if re.fullmatch(r"[0-9a-fA-F]+", seed):
        seed = seed.lower()

    print("去重后 %d 人参与，奖品共 %d 份" % (len(participants), need))
    if not participants:
        raise SystemExit("没有有效参与人，先检查过滤条件")

    if args.dry_run:
        sample = run_draw(participants, prizes, seed, args.backup, args.allow_repeat, opts["weight_by_replies"])
        display_winners = sort_winners_by_floor(sample["winners"])
        print("试运行 seed=%s" % seed)
        for w in display_winners[:10]:
            print("  %3d. %-6s %5d楼  %s" % (w["seq"], w["prize"], w["floor"], w["user_name"] or w["nickname"]))
        if len(display_winners) > 10:
            print("  … 共 %d 名" % len(display_winners))
        if sample["shortfall"]:
            print("警告：参与人数不足，缺 %d 份" % sample["shortfall"])
        return 0

    result = run_draw(participants, prizes, seed, args.backup, args.allow_repeat,
                      opts["weight_by_replies"])
    if result["shortfall"]:
        print("警告：参与人数 %d < 奖品 %d，缺 %d 份未抽出（已记录 shortfall）"
              % (len(participants), need, result["shortfall"]))

    proof = build_proof(
        tid=tid,
        source="replies.jsonl",
        prizes=prizes,
        seed=seed,
        allow_repeat=bool(args.allow_repeat),
        backup_count=int(args.backup),
        opts=opts,
        stats=stats,
        replies=replies,
        participants=participants,
        result=result,
    )
    out_dir = pick_out_dir(Path(args.out), prizes)
    publish_draw(out_dir, proof, participants, replies)

    print("-" * 56)
    display_winners = sort_winners_by_floor(result["winners"])
    for w in display_winners[:10]:
        print("  %3d. %-6s %5d楼  %s" % (w["seq"], w["prize"], w["floor"], w["user_name"] or w["nickname"]))
    if len(display_winners) > 10:
        print("  … 共 %d 名中奖（完整名单见目录）" % len(display_winners))
    print("-" * 56)
    print("seed        %s" % seed)
    print("指纹        %s" % proof["result_sha256"][:32])
    print("输出目录    %s" % out_dir)
    return 0


def _winner_tuple(w) -> Optional[Tuple]:
    if not isinstance(w, dict):
        return None
    return (
        str(w.get("prize") or ""),
        tp._int(w.get("seq")),
        str(w.get("key") or ""),
        tp._int(w.get("floor")),
        tp._int(w.get("user_id")),
        str(w.get("user_name") or ""),
        str(w.get("nickname") or ""),
        tp._int(w.get("replies")),
    )


def _backup_tuple(b) -> Optional[Tuple]:
    if not isinstance(b, dict):
        return None
    return (
        tp._int(b.get("seq")),
        str(b.get("key") or ""),
        tp._int(b.get("floor")),
        tp._int(b.get("user_id")),
        str(b.get("user_name") or ""),
        str(b.get("nickname") or ""),
    )


def validate_options(raw: dict) -> dict:
    """凭证和续抽配置共用字段校验，避免把错误值隐式转换成有效条件。"""
    if not isinstance(raw, dict):
        raise ValueError("options 必须是对象")
    opts = dict(raw)
    for key in ("exclude_op", "weight_by_replies"):
        if key in opts and not isinstance(opts[key], bool):
            raise ValueError("options.%s 必须是布尔值" % key)
    if not isinstance(opts.get("require_keyword", ""), str):
        raise ValueError("options.require_keyword 必须是字符串")
    length = opts.get("min_length", 0)
    if type(length) is not int or length < 0:
        raise ValueError("options.min_length 必须是非负整数")
    fr = opts.get("floor_range")
    if fr is not None:
        if (not isinstance(fr, (list, tuple)) or len(fr) != 2
                or not all(type(v) is int for v in fr) or not 0 <= fr[0] <= fr[1]):
            raise ValueError("options.floor_range 必须是两个按升序排列的非负整数")
        opts["floor_range"] = tuple(fr)
    blacklist = opts.get("blacklist", [])
    if not isinstance(blacklist, list) or not all(isinstance(v, str) for v in blacklist):
        raise ValueError("options.blacklist 必须是字符串列表")
    previous = opts.get("previous_winners", [])
    if not isinstance(previous, list):
        raise ValueError("options.previous_winners 必须是列表")
    for entry in previous:
        if (not isinstance(entry, dict) or not entry
                or not entry.keys() <= {"user_id", "user_name", "portrait", "key"}
                or ("user_id" in entry and type(entry["user_id"]) is not int)
                or any(not isinstance(v, str) or not v.strip()
                       for k, v in entry.items() if k != "user_id")):
            raise ValueError("options.previous_winners 含无效身份标识")
    return opts


def validate_proof(
    proof,
    *,
    max_seed_len: Optional[int] = None,
    max_prizes: Optional[int] = None,
    max_total_prizes: Optional[int] = None,
    max_backup: Optional[int] = None,
) -> Tuple[dict, int, dict]:
    """校验 proof.json 结构合法性，返回 (proof, backup_count, opts)；非法抛出 ValueError。"""
    if not isinstance(proof, dict):
        raise ValueError("proof.json 格式错误：顶层不是 JSON 对象")
    required = ("seed", "prizes", "input_sha256", "pool_sha256", "result_sha256", "winners")
    missing = [k for k in required if k not in proof]
    if missing:
        raise ValueError("proof.json 缺少必要字段：%s" % ", ".join(missing))
    if not isinstance(proof["seed"], str) or not proof["seed"].strip():
        raise ValueError("proof.json 的 seed 无效")
    if max_seed_len is not None and len(proof["seed"]) > max_seed_len:
        raise ValueError("proof.json 的 seed 长度超出限制")
    prizes = proof["prizes"]
    if (
        not isinstance(prizes, list)
        or (max_prizes is not None and len(prizes) > max_prizes)
        or not all(
            isinstance(p, dict)
            and isinstance(p.get("name"), str)
            and isinstance(p.get("count"), int)
            and not isinstance(p.get("count"), bool)
            and p["count"] >= 0
            for p in prizes
        )
    ):
        raise ValueError("proof.json 的 prizes 格式无效")
    if max_total_prizes is not None and sum(p["count"] for p in prizes) > max_total_prizes:
        raise ValueError("proof.json 的奖品总份数超出核验上限")
    if not isinstance(proof["winners"], list):
        raise ValueError("proof.json 的 winners 格式无效")
    if proof.get("backup") is not None and not isinstance(proof.get("backup"), list):
        raise ValueError("proof.json 的 backup 格式无效")
    if "allow_repeat" in proof and not isinstance(proof["allow_repeat"], bool):
        raise ValueError("proof.json 的 allow_repeat 必须是布尔值")
    if proof.get("tid") is not None and tp._int(proof["tid"], -1) < 0:
        raise ValueError("proof.json 的 tid 格式无效")

    raw_backup_count = proof.get("backup_count", 0)
    if (
        isinstance(raw_backup_count, bool)
        or not isinstance(raw_backup_count, int)
        or raw_backup_count < 0
        or (max_backup is not None and raw_backup_count > max_backup)
    ):
        raise ValueError("proof.json 的 backup_count 无效")

    opts = validate_options(proof.get("options", {}))
    return proof, raw_backup_count, opts


def campaign_proof_error(proof: dict) -> str:
    """核对本轮请求、历史身份及额度，允许旧凭证没有活动进度字段。"""
    version = tp._int(proof.get("version"))
    options = proof.get("options") or {}
    if not isinstance(options, dict):
        return "options 格式错误"
    if "round" not in proof and "campaign" not in proof and "previous_winners" not in options:
        return "缺少分轮记录" if version >= 3 else ""
    number = proof.get("round")
    if type(number) is not int or number < 1:
        return "round 必须为正整数"
    if "campaign" not in proof and version < 2:
        return ""
    campaign = proof.get("campaign")
    if not isinstance(campaign, dict):
        return "缺少 campaign 活动进度"
    if version >= 3 and not isinstance(campaign.get("pages"), str):
        return "缺少有效的 campaign.pages 活动范围"
    before = campaign.get("drawn_before")
    total = campaign.get("total")
    per_round = campaign.get("per_round")
    if any(type(v) is not int or v < 0 for v in (before, total, per_round)) or not per_round:
        return "campaign 名额或累计人数无效"
    if (number == 1) != (before == 0) or number > before + 1:
        return "round 与 campaign.drawn_before 不一致"
    previous = options.get("previous_winners")
    if version >= 2 or previous is not None:
        if not isinstance(previous, list) or len(previous) != before:
            return "campaign.drawn_before 与往轮中奖身份数量不一致"
    counts = campaign.get("previous_draws")
    if version >= 3 or counts is not None:
        if (not isinstance(counts, list) or len(counts) != number - 1
                or any(type(n) is not int or n <= 0 for n in counts) or sum(counts) != before):
            return "round、往轮人数与累计人数不一致"
    if total and before >= total:
        return "campaign.total 小于或等于本轮前已抽人数"
    requested = min(per_round, total - before) if total else per_round
    prizes = proof.get("prizes")
    if (not isinstance(prizes, list) or len(prizes) != 1 or not isinstance(prizes[0], dict)
            or prizes[0].get("count") != requested or proof.get("allow_repeat")):
        return "本轮奖品数量与活动名额不一致"
    winners = proof.get("winners")
    shortfall = proof.get("shortfall", 0)
    if (not isinstance(winners, list) or not winners or type(shortfall) is not int
            or shortfall < 0 or len(winners) + shortfall != requested):
        return "本轮中奖人数和缺口与申请名额不一致"
    return ""


def verify_proof(
    proof,
    replies: Sequence[dict],
    *,
    max_seed_len: Optional[int] = None,
    max_prizes: Optional[int] = None,
    max_total_prizes: Optional[int] = None,
    max_backup: Optional[int] = None,
) -> dict:
    """按凭证版本重放，历史快照无法交叉核实的项目单独标注。"""
    valid_proof, raw_backup_count, opts = validate_proof(
        proof,
        max_seed_len=max_seed_len,
        max_prizes=max_prizes,
        max_total_prizes=max_total_prizes,
        max_backup=max_backup,
    )
    alg = valid_proof.get("algorithm")
    alg_ok = alg in (ALGORITHM, ALGORITHM_V1)
    legacy_v1 = (alg == ALGORITHM_V1)
    participants, stats = build_pool(
        replies, opts, legacy_v1=legacy_v1, link_identities=tp._int(valid_proof.get("version")) >= 3,
    )

    checks: List[dict] = []
    checks.append({
        "name": "算法版本",
        "passed": bool(alg_ok),
        "detail": str(alg or "(缺失)"),
    })

    fp_in = input_fingerprint(replies)
    checks.append({
        "name": "输入指纹",
        "passed": fp_in == valid_proof["input_sha256"],
        "detail": "%s…" % fp_in[:16],
    })

    modern = tp._int(valid_proof.get("version")) >= 2
    declared_tid = tp._int(valid_proof.get("tid"))
    try:
        source_tid = resolve_tid(replies)
        if not source_tid:
            tid_ok, tid_detail = None, "快照缺少 tid，无法验证原帖"
        elif not declared_tid and not modern:
            tid_ok, tid_detail = None, "旧凭证缺少 tid，快照原帖为 %d" % source_tid
        else:
            tid_ok = source_tid == declared_tid
            tid_detail = "快照 tid %d，凭证 tid %d" % (source_tid, declared_tid)
    except ValueError as exc:
        tid_ok, tid_detail = False, str(exc)
    checks.append({"name": "原帖来源", "passed": tid_ok, "detail": tid_detail})

    recorded = valid_proof.get("stats")
    if recorded is None and not modern:
        stats_ok, stats_detail = None, "旧凭证缺少统计，无法核对"
    else:
        unequal = [
            key for key, value in stats.items()
            if not isinstance(recorded, dict)
            or json.dumps(recorded.get(key), sort_keys=True) != json.dumps(value, sort_keys=True)
        ]
        stats_ok = not unequal
        stats_detail = "%d 条回复，去重后 %d 人" % (len(replies), len(participants))
        if unequal:
            stats_detail += "，不一致字段 " + ", ".join(unequal)
    checks.append({"name": "参与统计", "passed": stats_ok, "detail": stats_detail})

    try:
        coverage = snapshot_info(replies)
        contract = valid_proof.get("campaign")
        if isinstance(contract, dict) and "pages" in contract and coverage["mode"] != "snapshot":
            if not isinstance(contract["pages"], str):
                raise ValueError("campaign.pages 格式无效")
            check_page_scope(contract["pages"], coverage)
        if (modern or "collection" in valid_proof) and coverage != valid_proof.get("collection"):
            coverage_ok, coverage_detail = False, "凭证采集范围与快照不一致"
        else:
            coverage_ok = True if coverage["mode"] != "snapshot" else None
            coverage_detail = tp.collection_summary(coverage)
    except (tp.ParseError, ValueError) as exc:
        coverage_ok, coverage_detail = False, str(exc)
    checks.append({"name": "采集范围", "passed": coverage_ok, "detail": coverage_detail})
    progress_error = campaign_proof_error(valid_proof)
    if progress_error or "round" in valid_proof:
        has_progress = "campaign" in valid_proof
        checks.append({
            "name": "分轮进度",
            "passed": not progress_error if progress_error or has_progress else None,
            "detail": progress_error or ("轮次与累计名额一致" if has_progress else "旧凭证缺少累计进度"),
        })
    notice = identity_notice(valid_proof)
    if notice:
        checks.append({"name": "跨轮身份", "passed": None, "detail": notice})

    fp_pool = pool_fingerprint(participants, legacy_v1=legacy_v1)
    checks.append({
        "name": "名单指纹",
        "passed": fp_pool == valid_proof["pool_sha256"],
        "detail": "%d 人" % len(participants),
    })

    replay = run_draw(
        participants,
        valid_proof["prizes"],
        valid_proof["seed"],
        raw_backup_count,
        bool(valid_proof.get("allow_repeat", False)),
        bool(opts.get("weight_by_replies")),
        legacy_v1=legacy_v1,
    )

    proof_winners = valid_proof.get("winners") or []
    fp_res = result_fingerprint(replay["winners"], legacy_v1=legacy_v1)
    try:
        fp_proof_winners = (
            result_fingerprint(proof_winners, legacy_v1=legacy_v1)
            if all(isinstance(w, dict) and "prize" in w and "seq" in w and "key" in w for w in proof_winners)
            else ""
        )
    except (KeyError, TypeError, ValueError):
        fp_proof_winners = ""
    res_fp_ok = (fp_res == valid_proof["result_sha256"]) and (fp_proof_winners == valid_proof["result_sha256"])
    checks.append({
        "name": "结果指纹",
        "passed": bool(res_fp_ok),
        "detail": "%s…" % fp_res[:16],
    })

    same_winners = (
        len(replay["winners"]) == len(proof_winners)
        and all(_winner_tuple(a) == _winner_tuple(b) for a, b in zip(replay["winners"], proof_winners))
    )
    checks.append({
        "name": "中奖名单",
        "passed": bool(same_winners),
        "detail": "%d 名" % len(replay["winners"]),
    })

    proof_backup = valid_proof.get("backup") or []
    same_backup = (
        len(replay["backup"]) == len(proof_backup)
        and all(_backup_tuple(a) == _backup_tuple(b) for a, b in zip(replay["backup"], proof_backup))
    )
    checks.append({
        "name": "候补名单",
        "passed": bool(same_backup),
        "detail": "%d 名" % len(replay["backup"]),
    })

    raw_shortfall = valid_proof.get("shortfall", 0)
    same_shortfall = (
        isinstance(raw_shortfall, int)
        and not isinstance(raw_shortfall, bool)
        and replay["shortfall"] == raw_shortfall
    )
    checks.append({
        "name": "缺口记录",
        "passed": bool(same_shortfall),
        "detail": "%d 份" % replay["shortfall"],
    })

    passed = all(c["passed"] is not False for c in checks)
    return {
        "passed": passed,
        "checks": checks,
        "algorithm": str(alg or ""),
        "seed": str(valid_proof["seed"]),
        "result_sha256": str(valid_proof["result_sha256"]),
        "winner_count": len(proof_winners),
        "proof": valid_proof,
    }


def cmd_verify(args) -> int:
    proof_path = Path(args.proof)
    if not proof_path.is_file():
        raise SystemExit("找不到凭证文件：%s" % proof_path)
    try:
        proof = json.loads(proof_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise SystemExit("读取或解析 %s 失败：%s" % (proof_path, exc))

    try:
        validate_proof(proof)
    except ValueError as exc:
        raise SystemExit(str(exc))

    raw_src = str(args.input or proof.get("source") or "").strip()
    if not raw_src:
        raise SystemExit("proof.json 缺少原始数据路径，请用 --input 指定")
    src = Path(raw_src)
    if not args.input and not src.is_absolute():
        rel_candidate = proof_path.parent / src
        if rel_candidate.is_file():
            src = rel_candidate
    if not src.is_file():
        raise SystemExit("找不到原始数据：%s（用 --input 指定）" % src)

    replies = tp.read_jsonl(str(src), max_bytes=args.max_input_mib * 1024 * 1024, max_lines=args.max_input_lines)
    try:
        ver = verify_proof(proof, replies)
    except ValueError as exc:
        raise SystemExit(str(exc))

    print("=" * 56)
    for item in ver["checks"]:
        mark = {True: "✓", False: "✗", None: "—"}[item["passed"]]
        print("%s %-8s %s" % (mark, item["name"], item["detail"]))
    print("-" * 56)
    if ver["passed"]:
        print("复核通过：数据、seed、结果三者完全一致。")
    else:
        print("复核失败：输入、凭证或算法与公证记录不一致（帖子或凭证可能被篡改）。")
    print("=" * 56)
    return 0 if ver["passed"] else 2


def _winner_blacklist_token(w: dict) -> str:
    """为跨轮去重生成精确黑名单标识（有 user_id 时优先用纯数字 ID，避免误伤重名）。"""
    uid = tp._int(w.get("user_id"))
    if uid > 0:
        return str(uid)
    uname = str(w.get("user_name") or "").strip()
    if uname:
        return uname
    key = str(w.get("key") or "").strip()
    if key.startswith("pt:") and len(key) > 3:
        return key[3:]
    nick = str(w.get("nickname") or "").strip()
    if nick:
        return nick
    return key


def _resolve_campaign_dir(args, tid: int) -> Path:
    if getattr(args, "campaign_dir", None):
        return Path(args.campaign_dir)
    if tid > 0:
        return Path("results") / ("campaign_%d" % tid)
    return Path("results") / "campaign"


def _load_campaign_state(state_path: Path) -> dict:
    if not state_path.exists():
        return {"version": 1, "rounds": [], "winners": []}
    if not state_path.is_file():
        raise SystemExit("活动状态路径不是文件：%s" % state_path)
    try:
        data = json.loads(state_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise SystemExit("读取活动状态失败：%s（%s）" % (state_path, exc))
    if not isinstance(data, dict) or not isinstance(data.get("rounds"), list) or not isinstance(data.get("winners"), list):
        raise SystemExit("活动状态文件损坏：%s" % state_path)
    return data


def _save_campaign_state(campaign_dir: Path, state: dict) -> None:
    campaign_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(campaign_dir / "state.json", proof_text(state), encoding="utf-8")
    tokens: List[str] = []
    seen = set()
    for w in state.get("winners") or []:
        tok = _winner_blacklist_token(w)
        if tok and tok.lower() not in seen:
            seen.add(tok.lower())
            tokens.append(tok)
    _atomic_write_text(
        campaign_dir / "won.txt",
        ("\n".join(tokens) + "\n") if tokens else "",
        encoding="utf-8",
    )
    write_all_winners_csv(campaign_dir / "all_winners.csv", state.get("winners") or [])


def write_all_winners_csv(path: Path, winners: Sequence[dict]) -> None:
    by_round: Dict[int, List[dict]] = {}
    for w in winners:
        if not isinstance(w, dict):
            continue
        rno = tp._int(w.get("round"))
        by_round.setdefault(rno, []).append(w)
    rows = []
    for rno in sorted(by_round):
        for idx, w in enumerate(sort_winners_by_floor(by_round[rno]), start=1):
            rows.append([
                rno,
                idx,
                str(w.get("prize") or ""),
                tp._int(w.get("floor")),
                str(w.get("user_name") or ""),
                str(w.get("nickname") or ""),
                tp._int(w.get("user_id")),
                tp._int(w.get("replies")),
            ])
    _write_csv(path, ["轮次", "轮内序号", "奖品", "楼层", "用户名", "昵称", "用户ID", "回复次数"], rows)


def _display_user(w: dict) -> str:
    uname = str(w.get("user_name") or "").strip()
    nick = str(w.get("nickname") or "").strip()
    if nick and uname and nick != uname:
        return "%s（%s）" % (nick, uname)
    return nick or uname or ("UID:%d" % tp._int(w.get("user_id")))


def local_snapshot_path(draw_dir: Path, proof: dict) -> Optional[Path]:
    """优先使用凭证指定且实际位于场次内的文件，再查找默认快照。"""
    root = draw_dir.resolve()
    for source in (str(proof.get("source") or "").strip(), "replies.jsonl"):
        if not source or "\x00" in source:
            continue
        try:
            candidate = (root / source).resolve()
            if candidate.is_relative_to(root) and candidate.suffix.lower() == ".jsonl" and candidate.is_file():
                return candidate
        except (OSError, RuntimeError, ValueError):
            continue
    return None


def _restore_identities(winners: dict, replies: Sequence[dict]) -> None:
    """只对已重放的中奖身份补回快照中唯一确定的别名。"""
    portraits = {}
    names = {}
    for rec in replies:
        key, _ = dedupe_key(rec)
        if key not in winners:
            continue
        identity = winner_identity(rec)
        if identity.get("portrait"):
            portraits.setdefault(key, set()).add(identity["portrait"])
        if identity.get("user_name"):
            names.setdefault(key, set()).add(identity["user_name"])
    for key, row in winners.items():
        if not row.get("portrait") and len(portraits.get(key, ())) == 1:
            row["portrait"] = next(iter(portraits[key]))
        if not row.get("user_name") and len(names.get(key, ())) == 1:
            row["identity_name"] = next(iter(names[key]))


def _migrate_campaign(campaign_dir: Path, state: dict) -> None:
    """逐轮核对旧活动；只更新内存，下一次成功提交时才一起落盘。"""
    tid = tp._int(state.get("tid"))
    by_round = {}
    for winner in state["winners"]:
        if not isinstance(winner, dict) or not isinstance(winner.get("key"), str):
            raise ValueError("旧活动的累计中奖身份无效")
        number = tp._int(winner.get("round"))
        group = by_round.setdefault(number, {})
        if not 1 <= number <= len(state["rounds"]) or winner["key"] in group:
            raise ValueError("旧活动的中奖轮次无效或同轮身份重复")
        group[winner["key"]] = winner
    for number, entry in enumerate(state["rounds"], 1):
        if not isinstance(entry, dict):
            raise ValueError("第 %d 轮记录格式错误" % number)
        rno = tp._int(entry.get("round"), number)
        slug = Path(str(entry.get("dir") or "").replace("\\", "/")).name
        if not re.fullmatch(r"round_[0-9]+(?:_[0-9]+)?", slug):
            slug = "round_%02d" % rno
        proof_path = campaign_dir / slug / "proof.json"
        if proof_path.parent.is_symlink() or proof_path.is_symlink() or not proof_path.is_file():
            raise ValueError("找不到第 %d 轮凭证，无法核对旧活动" % rno)
        if proof_path.stat().st_size > tp.MAX_JSONL_BYTES:
            raise ValueError("第 %d 轮凭证过大，无法核对旧活动" % rno)
        proof = json.loads(proof_path.read_text(encoding="utf-8-sig"))
        if not isinstance(proof, dict) or not isinstance(proof.get("options"), dict):
            raise ValueError("第 %d 轮凭证缺少有效的 options" % rno)
        if rno != number or tp._int(proof.get("round"), rno) != rno:
            raise ValueError("第 %d 轮的轮次信息不一致" % number)
        if entry.get("result_sha256") and entry["result_sha256"] != proof.get("result_sha256"):
            raise ValueError("第 %d 轮凭证与活动结果指纹不一致" % number)
        winners = proof.get("winners")
        group = by_round.get(rno, {})
        if (not isinstance(winners, list) or not winners or len(group) != len(winners)
                or any(not isinstance(w, dict) or not isinstance(w.get("key"), str) for w in winners)
                or {w["key"] for w in winners} != group.keys()
                or tp._int(entry.get("drawn"), len(winners)) != len(winners)):
            raise ValueError("第 %d 轮凭证与活动累计中奖名单不一致" % number)
        entry["drawn"] = len(winners)
        collection = proof.get("collection") if isinstance(proof.get("collection"), dict) else {}
        tid = resolve_tid([], tid, tp._int(entry.get("tid")), tp._int(proof.get("tid")),
                          tp._int(collection.get("tid")))
        snapshot = local_snapshot_path(proof_path.parent, proof)
        if snapshot:
            try:
                previous = tp.read_jsonl(str(snapshot))
            except tp.ParseError as exc:
                raise ValueError("无法核对第 %d 轮的回复快照" % rno) from exc
            tid = resolve_tid(previous, tid)
            if not verify_proof(proof, previous)["passed"]:
                raise ValueError("第 %d 轮的凭证与快照复核不一致，无法续抽" % rno)
            _restore_identities(group, previous)

    # 末轮配置决定续抽条件，旧式黑名单中的自动 UID 仅对应更早的轮次。
    if "options" not in state:
        opts = validate_options(proof["options"])
        if "previous_winners" not in opts:
            auto = {
                _winner_blacklist_token(w).lower() for w in state["winners"]
                if 0 < tp._int(w.get("round")) < rno
            }
            opts["blacklist"] = [v for v in opts.get("blacklist", []) if v.lower() not in auto]
        opts.pop("previous_winners", None)
        state["options"] = opts
    state.setdefault("backup", proof.get("backup_count", 5))
    collection = proof.get("collection")
    if isinstance(collection, dict):
        state.setdefault("pages", collection.get("pages") or "")
        state.setdefault("collection_mode", collection.get("mode"))
    state["tid"] = tid
    state["version"] = 3


def campaign_settings(campaign_dir: Path, state: dict) -> dict:
    """只返回可继承的用户设置，不将往轮自动排除并入手填黑名单。"""
    if state.get("rounds") and (tp._int(state.get("version")) < 3 or "options" not in state):
        _migrate_campaign(campaign_dir, state)
    opts = validate_options(state.get("options", {}))
    opts.pop("previous_winners", None)
    return {
        "tid": tp._int(state.get("tid")),
        "options": opts,
        "backup": state.get("backup", 5),
        "pages": state.get("pages") or "",
        "delay": state.get("delay", 0.5),
    }


def round_options(settings: dict, overrides: dict, winners: Sequence[dict]) -> dict:
    opts = {**settings["options"], **overrides}
    opts["previous_winners"] = [winner_identity(w) for w in winners]
    return opts


def request_digest(payload: dict) -> str:
    return sha256_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def committed_round(state: dict, request_id: str, digest: str) -> Optional[dict]:
    if not request_id:
        return None
    for entry in reversed(state["rounds"]):
        if entry.get("request_id") == request_id:
            if entry.get("request_hash") != digest:
                raise ValueError("request_id 已用于其他参数，请为新请求使用新的标识")
            return entry
    return None


def publish_draw(
    target: Path, proof: dict, participants: Sequence[dict], replies: Sequence[dict]
) -> None:
    """在同一文件系统写齐产物后一次发布整个目录。"""
    with tempfile.TemporaryDirectory(prefix=".drawing-", dir=target.parent) as tmp:
        staging = Path(tmp)
        tp.write_jsonl(replies, str(staging / "replies.jsonl"))
        write_draw_artifacts(
            staging, proof=proof, participants=participants, post_text=format_draw_tieba_post(proof),
            strict_report=True,
        )
        staging.rename(target)


def _next_campaign_state(
    campaign_dir: Path, state: dict, pending: dict, participants: Sequence[dict],
) -> dict:
    """生成下一版状态，发布前即可检查真实序列化大小，失败不改变原状态。"""
    proof = pending["proof"]
    number = proof["round"]
    by_key = {p["key"]: p for p in participants}
    winners = list(state["winners"])
    for winner in proof["winners"]:
        participant = by_key[winner["key"]]
        row = dict(winner, round=number, portrait=participant["portrait"])
        if not row["user_name"] and participant.get("identity_name"):
            row["identity_name"] = participant["identity_name"]
        winners.append(row)
    entry = {
        "round": number, "created_at": proof["created_at"],
        "requested": proof["prizes"][0]["count"], "drawn": len(proof["winners"]),
        "drawn_total": len(winners), "target_total": pending["total"],
        "shortfall": proof["shortfall"], "seed": proof["seed"],
        "result_sha256": proof["result_sha256"],
        "dir": str(campaign_dir / ("round_%02d" % number)),
        "request_id": pending["request_id"], "request_hash": pending["request_hash"],
    }
    options = dict(proof["options"])
    options.pop("previous_winners", None)
    return {
        **state,
        "version": 3, "tid": resolve_tid([], proof["tid"], tp._int(state.get("tid"))),
        "prize": proof["prizes"][0]["name"],
        "total": pending["total"], "per_round": pending["per_round"], "options": options,
        "backup": proof["backup_count"], "pages": pending["pages"], "delay": pending["delay"],
        "collection_mode": (proof.get("collection") or {}).get("mode", "snapshot"),
        "rounds": [*state["rounds"], entry], "winners": winners,
    }


def _finish_round(
    campaign_dir: Path, state: dict, pending: dict, participants: Sequence[dict],
    *, new_submission: bool = False, max_bytes: Optional[int] = None,
) -> dict:
    proof = pending["proof"]
    number = proof["round"]
    round_dir = campaign_dir / ("round_%02d" % number)
    pending_path = campaign_dir / ".pending.json"
    if len(state["rounds"]) == number:
        # 状态已经提交，仅重建尚未完成的累计文件。
        entry = state["rounds"][-1]
        if (entry.get("request_id") != pending["request_id"]
                or entry.get("request_hash") != pending["request_hash"]
                or entry.get("result_sha256") != proof["result_sha256"]):
            raise ValueError("中断的抽奖与已提交轮次冲突")
        updated = state
    elif len(state["rounds"]) + 1 == number:
        updated = _next_campaign_state(campaign_dir, state, pending, participants)
        if max_bytes and len(proof_text(updated).encode("utf-8")) > max_bytes:
            raise ValueError("累计活动状态 state.json 将超过 Web 写入上限（%d MiB），请减少本轮人数"
                             % (max_bytes // (1024 * 1024)))
        if round_dir.is_symlink() or (round_dir / "proof.json").is_symlink():
            raise ValueError("轮次路径异常")
        if new_submission:
            save_pending_draw(pending_path, pending)
        if round_dir.exists():
            saved = round_dir / "proof.json"
            if not saved.is_file() or json.loads(saved.read_text(encoding="utf-8")) != proof:
                raise ValueError("轮次目录已存在且凭证不一致，暂停开奖")
        else:
            publish_draw(round_dir, proof, participants, pending["replies"])
    else:
        raise ValueError("中断的抽奖与活动轮次不一致")
    _save_campaign_state(campaign_dir, updated)
    pending_path.unlink()
    state.update(updated)
    return updated["rounds"][-1]


def save_pending_draw(path: Path, pending: dict) -> None:
    if path.exists() or path.is_symlink():
        raise ValueError("还有待恢复的抽奖")
    with tp._atomic_open_text(str(path)) as fh:
        json.dump(pending, fh, ensure_ascii=False)


def _read_pending_draw(path: Path) -> dict:
    if path.is_symlink() or path.stat().st_size > 3 * tp.MAX_JSONL_BYTES:
        raise ValueError("抽奖恢复记录路径或体积异常")
    pending = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(pending, dict) or not isinstance(pending.get("replies"), list):
        raise ValueError("抽奖恢复记录格式异常")
    return pending


def load_pending_draw(path: Path) -> dict:
    pending = _read_pending_draw(path)
    if not verify_proof(pending.get("proof"), pending["replies"])["passed"]:
        raise ValueError("中断的抽奖凭证与原快照不一致，暂停开奖")
    return pending


def commit_campaign_round(
    campaign_dir: Path, state: dict, *, proof: dict, replies: Sequence[dict],
    participants: Sequence[dict], target_total: int, per_round: int, pages: Optional[str],
    delay: float, request_id: str, digest: str, max_proof_bytes: Optional[int] = None,
) -> dict:
    """持锁写入恢复记录，直到本轮目录、活动状态及累计文件全部发布。"""
    round_dir = campaign_dir / ("round_%02d" % proof["round"])
    if round_dir.exists() or round_dir.is_symlink():
        raise ValueError("存在未登记的同轮目录 %s，请核对活动记录" % round_dir.name)
    proof["campaign"] = {
        "total": target_total, "per_round": per_round, "drawn_before": len(state["winners"]),
        "previous_draws": [entry["drawn"] for entry in state["rounds"]], "pages": pages or "",
        "request_id": request_id, "request_hash": digest,
    }
    error = campaign_proof_error(proof)
    if error:
        raise ValueError("活动进度与新凭证不一致：" + error)
    if max_proof_bytes and len(proof_text(proof).encode("utf-8")) > max_proof_bytes:
        raise ValueError("分轮凭证体积超过 Web 核验上限")
    pending = {
        "request_id": request_id, "request_hash": digest, "proof": proof, "replies": replies,
        "total": target_total, "per_round": per_round, "pages": pages or "", "delay": delay,
    }
    return _finish_round(
        campaign_dir, state, pending, participants, new_submission=True, max_bytes=max_proof_bytes,
    )


class PendingRoundConflict(ValueError):
    """本活动存在需要原请求重试的未完成轮次。"""


def matching_pending_round(path: Path, request_id: str, digest: str) -> dict:
    pending = _read_pending_draw(path)
    if pending.get("request_id") != request_id or pending.get("request_hash") != digest:
        raise PendingRoundConflict("活动有其他未完成的请求，请先用该请求的原 request_id 和原参数重试")
    return pending


def _check_pending_campaign(state: dict, pending: dict) -> None:
    """恢复前核对日志、凭证和磁盘已登记的往轮，防止写回错误的额度或页段。"""
    proof = pending["proof"]
    campaign = proof.get("campaign")
    if not isinstance(campaign, dict):
        raise ValueError("中断的分轮凭证缺少活动进度")
    for key in ("total", "per_round", "pages", "request_id", "request_hash"):
        if key in campaign and campaign[key] != pending.get(key):
            raise ValueError("恢复记录中的 %s 与分轮凭证不一致" % key)
    preceding = proof["round"] - 1
    counts = [entry["drawn"] for entry in state["rounds"][:preceding]]
    if len(counts) != preceding or sum(counts) != campaign["drawn_before"]:
        raise ValueError("恢复记录与活动累计人数不一致")
    if tp._int(proof.get("version")) >= 3:
        previous = state["winners"][:campaign["drawn_before"]]
        if (counts != campaign["previous_draws"]
                or [winner_identity(w) for w in previous] != proof["options"]["previous_winners"]):
            raise ValueError("恢复记录与往轮中奖身份不一致")


def recover_campaign_round(
    campaign_dir: Path, state: dict, request_id: str, digest: str, tid: int,
    *, max_bytes: Optional[int] = None,
) -> Optional[dict]:
    """持锁恢复上一次中断的提交。无请求 ID 时只合并尚未完成的同参重试。"""
    cached = committed_round(state, request_id, digest)
    pending_path = campaign_dir / ".pending.json"
    if cached and cached is not state["rounds"][-1]:
        return cached
    if pending_path.is_symlink():
        raise ValueError("活动恢复记录路径异常")
    if pending_path.is_file():
        try:
            pending = matching_pending_round(pending_path, request_id, digest)
        except PendingRoundConflict:
            if cached:
                return cached
            raise
        campaign_settings(campaign_dir, state)
        proof = pending.get("proof")
        if not isinstance(proof, dict):
            raise ValueError("中断的抽奖凭证格式错误")
        replies = pending["replies"]
        resolve_tid(replies, tid, tp._int(state.get("tid")), tp._int(proof.get("tid")))
        if not verify_proof(proof, replies)["passed"]:
            raise ValueError("中断的抽奖凭证与原快照不一致，暂停开奖")
        _check_pending_campaign(state, pending)
        participants, _ = build_pool(replies, proof["options"], link_identities=tp._int(proof.get("version")) >= 3)
        return _finish_round(campaign_dir, state, pending, participants, max_bytes=max_bytes)
    return cached


def _format_at_names(ordered: Sequence[dict]) -> str:
    at_names = [
        "@" + str(w.get("user_name") or w.get("nickname") or "").replace("\r", " ").replace("\n", " ").strip()
        for w in ordered
        if str(w.get("user_name") or w.get("nickname") or "").strip()
    ]
    return " ".join(at_names) if at_names else "（无）"


def _append_post_body_lines(
    lines: List[str],
    ordered: Sequence[dict],
    backup: Sequence[dict],
    proof: dict,
    *,
    multi_prize: bool = False,
) -> None:
    if proof.get("collection"):
        lines.append("采集范围：" + tp.collection_summary(proof["collection"]))
    notice = identity_notice(proof)
    if notice:
        lines.append(notice)
    lines.extend(["", _format_at_names(ordered), "", "中奖明细（按楼层排序）："])
    for w in ordered:
        if multi_prize:
            lines.append("  %2d. [%s] %d楼  %s" % (
                tp._int(w.get("seq")),
                str(w.get("prize") or ""),
                tp._int(w.get("floor")),
                _display_user(w),
            ))
        else:
            lines.append("  %2d. %d楼  %s" % (
                tp._int(w.get("seq")),
                tp._int(w.get("floor")),
                _display_user(w),
            ))
    if backup:
        lines.append("")
        lines.append("候补名单（如联系不上按序顺延）：")
        for b in backup:
            lines.append("  %2d. %d楼  %s" % (
                tp._int(b.get("seq")),
                tp._int(b.get("floor")),
                _display_user(b),
            ))
    lines.append("")
    lines.append("公证种子：%s｜结果指纹：%s" % (
        str(proof.get("seed") or ""),
        str(proof.get("result_sha256") or "")[:16],
    ))


def format_tieba_post(
    round_no: int,
    est_total_rounds: int,
    prize_name: str,
    winners: Sequence[dict],
    backup: Sequence[dict],
    proof: dict,
    drawn_total: int,
    target_total: int,
    prev_won_count: int,
) -> str:
    """生成可直接复制到贴吧回帖的分轮开奖正文。"""
    round_tag = (
        "第 %d/%d 轮" % (round_no, est_total_rounds)
        if est_total_rounds > 0
        else ("第 %d 轮" % round_no)
    )
    progress_tag = (
        "累计 %d/%d" % (drawn_total, target_total)
        if target_total > 0
        else ("累计 %d 人" % drawn_total)
    )
    ordered = sort_winners_by_floor(winners)
    stats = proof.get("stats") if isinstance(proof.get("stats"), dict) else {}
    lines = [
        "【%s开奖｜%s × %d（%s）】" % (round_tag, prize_name, len(ordered), progress_tag),
        "本轮有效参与 %d 人（共抓 %d 条回复%s）" % (
            tp._int(stats.get("unique_users")),
            tp._int(stats.get("total_replies")),
            "，已排除往轮已中奖 %d 人" % prev_won_count if prev_won_count else "",
        ),
    ]
    _append_post_body_lines(lines, ordered, backup, proof, multi_prize=False)
    return "\n".join(lines) + "\n"


def format_draw_tieba_post(
    proof: dict,
    winners: Optional[Sequence[dict]] = None,
    backup: Optional[Sequence[dict]] = None,
) -> str:
    """根据 proof 统一生成单次或分轮开奖的贴吧文案（CLI 与 Web 共用）。"""
    error = campaign_proof_error(proof)
    if error:
        raise ValueError("分轮凭证无效：" + error)
    ordered = sort_winners_by_floor(winners if winners is not None else (proof.get("winners") or []))
    bk = list(backup if backup is not None else (proof.get("backup") or []))
    raw_prizes = proof.get("prizes") if isinstance(proof.get("prizes"), list) else []
    prizes = [
        {"name": str(p.get("name") or ""), "count": tp._int(p.get("count"))}
        for p in raw_prizes
        if isinstance(p, dict)
    ]
    round_no = tp._int(proof.get("round"))
    if round_no > 0:
        prize_name = (prizes[0]["name"] if prizes else "") or "奖品"
        campaign = proof.get("campaign") or {}
        before = tp._int(campaign.get("drawn_before"))
        target = tp._int(campaign.get("total"))
        per_round = max(1, tp._int(campaign.get("per_round")))
        est_rounds = round_no - 1 + math.ceil((target - before) / per_round) if target else 0
        return format_tieba_post(
            round_no=round_no,
            est_total_rounds=est_rounds,
            prize_name=prize_name,
            winners=ordered,
            backup=bk,
            proof=proof,
            drawn_total=before + len(ordered),
            target_total=target,
            prev_won_count=before,
        )

    stats = proof.get("stats") if isinstance(proof.get("stats"), dict) else {}
    prize_desc = (
        "、".join("%s × %d" % (p["name"], p["count"]) for p in prizes)
        if prizes
        else ("奖品 × %d" % len(ordered))
    )
    lines = [
        "【贴吧开奖｜%s】" % prize_desc,
        "有效参与 %d 人（共抓 %d 条回复）" % (
            tp._int(stats.get("unique_users")),
            tp._int(stats.get("total_replies")),
        ),
    ]
    _append_post_body_lines(lines, ordered, bk, proof, multi_prize=len(prizes) > 1)
    return "\n".join(lines) + "\n"


def _print_campaign_status(campaign_dir: Path, state: dict, target_total: int, per_round: int) -> None:
    rounds = state.get("rounds") or []
    winners = state.get("winners") or []
    drawn = len(winners)
    print("=" * 56)
    print("活动目录        %s" % campaign_dir)
    if state.get("tid"):
        print("帖子 tid        %s" % state["tid"])
    print("已完成轮次      %d 轮" % len(rounds))
    if target_total > 0:
        remaining = max(0, target_total - drawn)
        next_cnt = min(per_round, remaining) if remaining > 0 else 0
        rem_rounds = math.ceil(remaining / per_round) if remaining > 0 else 0
        print("已抽出 / 目标   %d / %d 人（剩余 %d 人）" % (drawn, target_total, remaining))
        if remaining > 0:
            print("下一轮安排      第 %d 轮抽 %d 人（预计还需 %d 轮）" % (len(rounds) + 1, next_cnt, rem_rounds))
        else:
            print("活动状态        已全部抽完")
    else:
        print("已抽出人数      %d 人（未设上限，每轮 %d 人）" % (drawn, per_round))
    if rounds:
        last = rounds[-1]
        print("最近一轮        第 %d 轮 @ %s（%d 人，%s）" % (
            tp._int(last.get("round")),
            last.get("created_at", ""),
            tp._int(last.get("drawn")),
            last.get("dir", ""),
        ))
    print("=" * 56)


def _resolve_round_params(args, state: dict) -> Tuple[int, int, str]:
    """解析分轮参数：未显式传入时继承 state.json 中已保存配置。"""
    has_state = bool(state.get("rounds") or state.get("prize") or state.get("total"))
    if args.total is not None:
        target_total = int(args.total)
    else:
        target_total = tp._int(state.get("total")) if has_state else 0

    if args.per_round is not None:
        per_round = int(args.per_round)
    else:
        stored_pr = tp._int(state.get("per_round")) if has_state else 0
        per_round = stored_pr if stored_pr > 0 else 20

    if args.prize is not None:
        prize_name = str(args.prize).strip() or "奖品"
    else:
        prize_name = str(state.get("prize") or "").strip() or "奖品"

    return target_total, max(1, per_round), prize_name


def _run_single_round_unlocked(
    args, tid: int, campaign_dir: Path, offline: Optional[List[dict]] = None,
) -> Tuple[int, bool]:
    state_path = campaign_dir / "state.json"
    state = _load_campaign_state(state_path)
    eff_tid = resolve_tid([], tid, tp._int(state.get("tid")))
    digest = request_digest({k: v for k, v in vars(args).items() if k not in ("func", "request_id")})
    if not args.dry_run:
        cached = recover_campaign_round(campaign_dir, state, args.request_id, digest, eff_tid)
        if cached:
            saved_dir = campaign_dir / ("round_%02d" % cached["round"])
            print("已恢复第 %d 轮的原开奖结果：%s" % (cached["round"], saved_dir))
            print((saved_dir / "tieba_post.txt").read_text(encoding="utf-8"))
            return 0, 0 < cached["target_total"] <= cached["drawn_total"]
        eff_tid = resolve_tid([], tid, tp._int(state.get("tid")))
    target_total, per_round, prize_name = _resolve_round_params(args, state)
    settings = campaign_settings(campaign_dir, state)
    eff_tid = resolve_tid([], eff_tid, settings["tid"])
    if args.input:
        if offline is None:
            offline = tp.read_jsonl(args.input)
        eff_tid = resolve_tid(offline, eff_tid)
    pages = settings["pages"] if args.pages is None else args.pages
    if pages == "0":
        pages = ""
    delay = settings["delay"] if args.delay is None else args.delay
    backup = settings["backup"] if args.backup is None else args.backup

    prev_winners = list(state.get("winners") or [])
    drawn_before = len(prev_winners)
    if target_total > 0 and drawn_before >= target_total:
        print("全部 %d 名已抽完（共 %d 轮），总名单见 %s" % (
            drawn_before, len(state.get("rounds") or []), campaign_dir / "all_winners.csv"
        ))
        return 0, True

    this_count = min(per_round, target_total - drawn_before) if target_total > 0 else per_round
    round_no = len(state.get("rounds") or []) + 1
    est_total_rounds = (
        len(state.get("rounds") or []) + math.ceil((target_total - drawn_before) / per_round)
        if target_total > 0
        else 0
    )

    # 1) 采集本轮最新楼层快照（在线抓贴或离线 --input）
    if offline is not None:
        replies = offline
    elif eff_tid > 0:
        cookie = load_cookie(args.cookie_file) if args.cookie_file else ""
        if not cookie:
            print("（未带 cookie：走 r=1 倒序匿名抓全楼）")
        print("第 %d 轮：抓取 tid=%d 最新回复…" % (round_no, eff_tid))
        fetched = tp.fetch_pc_api(eff_tid, cookie=cookie, pages=pages, delay=delay, log=print)
        resolve_tid(fetched, eff_tid)
        replies = tp.dedupe_records(fetched)
        print("抓取完成 → %d 条（去重后）" % len(replies))
    else:
        raise SystemExit("round 需要提供 --tid（帖子链接或数字）或 --input（本地 jsonl）")

    if not replies:
        raise SystemExit("没有抓到任何回复，本轮取消")

    coverage = tp.collection_info(replies)
    if args.input and args.pages is None and not state["rounds"]:
        pages = coverage.get("pages", "")
    if coverage["mode"] in ("range", "full"):
        check_page_scope(pages, coverage)
    elif args.input and (pages or args.pages is not None or state.get("collection_mode") in ("range", "full")):
        raise ValueError("快照缺少分页记录，无法核对活动页码范围，请按约定范围重新采集")
    opts = round_options(settings, _opts_from_args(args), prev_winners)

    participants, stats = build_pool(replies, opts)
    prizes = [{"name": prize_name, "count": this_count}]
    seed = (args.seed or "").strip() or new_seed()
    if re.fullmatch(r"[0-9a-fA-F]+", seed):
        seed = seed.lower()

    round_header = (
        "第 %d/%d 轮" % (round_no, est_total_rounds)
        if est_total_rounds > 0
        else ("第 %d 轮" % round_no)
    )
    print("%s：剩余可参与 %d 人（已排除往轮中奖 %d 人），本轮抽 %d 人 + 候补 %d 人" % (
        round_header, len(participants), len(prev_winners), this_count, backup
    ))
    if not participants:
        raise SystemExit("没有剩余有效参与人（都抽完或被过滤掉了）")

    result = run_draw(participants, prizes, seed, backup, False, bool(opts.get("weight_by_replies")))
    if result["shortfall"]:
        print("警告：剩余参与人 %d < 本轮名额 %d，缺 %d 份" % (
            len(participants), this_count, result["shortfall"]
        ))

    if args.dry_run:
        print("试运行（未写入活动状态）seed=%s" % seed)
        for w in sort_winners_by_floor(result["winners"]):
            print("  %2d. %5d楼  %s" % (w["seq"], w["floor"], _display_user(w)))
        return 0, False

    proof = build_proof(
        tid=eff_tid,
        source="replies.jsonl",
        prizes=prizes,
        seed=seed,
        allow_repeat=False,
        backup_count=backup,
        opts=opts,
        stats=stats,
        replies=replies,
        participants=participants,
        result=result,
        round_no=round_no,
    )

    entry = commit_campaign_round(
        campaign_dir, state, proof=proof, replies=replies, participants=participants,
        target_total=target_total, per_round=per_round, pages=pages, delay=delay,
        request_id=args.request_id, digest=digest,
    )
    drawn_after = entry["drawn_total"]
    round_dir = Path(entry["dir"])

    print("=" * 56)
    print(format_draw_tieba_post(proof).rstrip())
    print("=" * 56)
    print("本轮目录    %s" % round_dir)
    print("贴吧文案    %s" % (round_dir / "tieba_post.txt"))
    print("公示网页    %s" % (round_dir / "report.html"))
    print("累计名单    %s" % (campaign_dir / "all_winners.csv"))
    print("复核命令    python3 lottery.py verify --proof %s" % (round_dir / "proof.json"))
    finished = target_total > 0 and drawn_after >= target_total
    if target_total > 0:
        if finished:
            print("进度        %d/%d 已全部抽完！" % (drawn_after, target_total))
        else:
            rem = target_total - drawn_after
            print("进度        %d/%d（还剩 %d 人，下次再跑同一条命令自动抽第 %d 轮）" % (
                drawn_after, target_total, rem, round_no + 1
            ))
    return 0, finished


def _run_single_round(args, tid: int, campaign_dir: Path) -> Tuple[int, bool]:
    """执行单轮分批抽奖（实抽受跨进程文件锁保护），返回 (exit_code, is_finished)。"""
    if args.dry_run:
        return _run_single_round_unlocked(args, tid, campaign_dir)
    offline = None
    if args.input and not campaign_dir.exists():
        # 活动锁会创建目录，先拒绝首次离线开奖时已知的原帖冲突。
        offline = tp.read_jsonl(args.input)
        resolve_tid(offline, tid)
    with campaign_lock(campaign_dir):
        return _run_single_round_unlocked(args, tid, campaign_dir, offline)


def cmd_round(args) -> int:
    tid = _normalize_tid(args.tid)
    if args.request_id and not REQUEST_ID_RE.fullmatch(args.request_id):
        raise SystemExit("--request-id 需为 1 至 128 位字母、数字、点、横线或下划线")
    campaign_dir = _resolve_campaign_dir(args, tid)
    if args.status:
        state = _load_campaign_state(campaign_dir / "state.json")
        target_total, per_round, _ = _resolve_round_params(args, state)
        _print_campaign_status(campaign_dir, state, target_total, per_round)
        return 0

    every_min = float(args.every)
    if every_min > 0:
        if args.request_id:
            raise SystemExit("--request-id 仅用于单轮重试，不能与 --every 同时使用")
        if args.dry_run:
            raise SystemExit("--every 不能与 --dry-run 同时使用")
        eff_total = (
            int(args.total)
            if args.total is not None
            else tp._int(_load_campaign_state(campaign_dir / "state.json").get("total"))
        )
        if eff_total <= 0:
            raise SystemExit("使用 --every 自动循环时必须指定 --total（总中奖人数）")
        if args.seed:
            raise SystemExit("使用 --every 自动循环时不能固定单个 --seed")

    while True:
        code, finished = _run_single_round(args, tid, campaign_dir)
        if code != 0 or every_min <= 0 or finished:
            return code
        wait_sec = every_min * 60.0
        next_at = datetime.datetime.now() + datetime.timedelta(seconds=wait_sec)
        print("下一轮将在 %s 自动开始（等待 %.1f 分钟，按 Ctrl+C 随时停止）…" % (
            next_at.strftime("%H:%M:%S"), every_min
        ))
        time.sleep(wait_sec)


def add_filter_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--exclude-op", action="store_true", help="剔除楼主楼层")
    p.add_argument("--floor-range", default=None, help="只统计楼层区间，如 2-1010")
    p.add_argument("--require-keyword", default=None, help="回复必须包含的关键词，如 KFC")
    p.add_argument("--min-length", type=_non_negative_int("--min-length"), default=0, help="回复最短字数")
    p.add_argument("--blacklist", default=None, help="黑名单文件（一行一个用户名/ID）或逗号分隔名单")
    p.add_argument("--weight-by-replies", action="store_true", help="按回复次数加权（默认一人一票）")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="lottery.py", description="贴吧抽奖：去重 → 抽奖 → 可复核凭证")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("collect", help="采集回复到 data/replies.jsonl")
    g = c.add_mutually_exclusive_group()
    g.add_argument("--html", nargs="+", help="已保存的帖子网页（可多个，也可直接给目录）")
    g.add_argument("--text", help="纯文本回复列表")
    g.add_argument("--csv", help="CSV，表头含 楼层/用户名/内容")
    g.add_argument("--clipboard", action="store_true", help="直接从剪贴板读取（macOS pbpaste）")
    c.add_argument("--tid", type=_parse_tid_arg, default=0, help="帖子 tid 或贴吧帖子链接（如 https://tieba.baidu.com/p/12345）")
    c.add_argument("--cookie-file", default=None, help="Cookie 文件（BDUSS=... 或裸 BDUSS）")
    c.add_argument("--pages", default=None, help="抓取页范围，如 1-34")
    c.add_argument("--delay", type=_non_negative_float("--delay"), default=1.2, help="翻页间隔秒")
    c.add_argument("--out", default="data/replies.jsonl")
    c.add_argument("--append", action="store_true", help="追加合并到已有 jsonl")
    c.set_defaults(func=cmd_collect)

    s = sub.add_parser("stats", help="只看去重结果，不抽奖")
    s.add_argument("--input", default="data/replies.jsonl")
    add_filter_args(s)
    s.set_defaults(func=cmd_stats)

    d = sub.add_parser("draw", help="抽奖并生成名单/凭证/报告")
    d.add_argument("--input", default="data/replies.jsonl")
    d.add_argument("--prize", action="append", help='奖品，可多次：--prize "KFC=150"')
    d.add_argument("--backup", type=_non_negative_int("--backup"), default=20, help="候补人数")
    d.add_argument("--seed", default=None, help="指定随机种子（复现用）")
    d.add_argument("--allow-repeat", action="store_true", help="允许同一人跨奖品重复中奖")
    d.add_argument("--dry-run", action="store_true", help="只预演，不写文件")
    d.add_argument("--out", default="results")
    d.add_argument("--tid", type=_parse_tid_arg, default=0, help="帖子 tid 或贴吧帖子链接")
    add_filter_args(d)
    d.set_defaults(func=cmd_draw)

    r = sub.add_parser("round", help="一键分轮抽奖：抓楼 → 排除往轮已中奖 → 抽奖 → 记录状态")
    r.add_argument("--tid", type=_parse_tid_arg, default=0, help="帖子 tid 或贴吧帖子链接")
    r.add_argument("--input", default=None, help="可选：使用本地 jsonl 代替在线抓取")
    r.add_argument("--cookie-file", default=None, help="Cookie 文件（BDUSS=... 或裸 BDUSS）")
    r.add_argument("--pages", default=None, help="指定或调整活动页段，如 2,4-6，0 为全量。离线快照须覆盖相同页码")
    r.add_argument("--delay", type=_non_negative_float("--delay"), help="翻页间隔秒（默认 0.5）")
    r.add_argument("--prize", default=None, help='奖品名称，如 --prize "瑞幸"（续抽默认沿用已有活动设置）')
    r.add_argument("--total", type=_non_negative_int("--total"), default=None, help="总中奖名额（0 表示不限，如 150；续抽默认沿用已有活动设置）")
    r.add_argument("--per-round", type=_positive_int("--per-round"), default=None, help="每轮抽取人数（默认 20；续抽默认沿用已有活动设置）")
    r.add_argument("--backup", type=_non_negative_int("--backup"), help="每轮候补人数（默认 5）")
    r.add_argument("--request-id", default="", help="同一抽奖请求重试时复用，新的轮次须换用新值")
    r.add_argument("--seed", default=None, help="指定本轮随机种子（单轮复现用）")
    r.add_argument("--campaign-dir", default=None, help="活动保存目录（默认 results/campaign_<tid>）")
    r.add_argument("--dry-run", action="store_true", help="试运行本轮，不写入文件也不推进轮次")
    r.add_argument("--status", action="store_true", help="只查看当前活动进度，不抓楼不抽奖")
    r.add_argument("--every", type=_non_negative_float("--every"), default=0.0,
                   help="可选：自动间隔分钟数循环抽完（如 --every 30）")
    add_filter_args(r)
    r.add_argument("--no-exclude-op", dest="exclude_op", action="store_false", help="续抽时恢复楼主资格")
    r.add_argument("--no-weight-by-replies", dest="weight_by_replies", action="store_false", help="续抽时恢复一人一票")
    r.set_defaults(func=cmd_round, exclude_op=None, weight_by_replies=None, min_length=None)

    v = sub.add_parser("verify", help="用 proof.json 复核结果")
    v.add_argument("--proof", required=True)
    v.add_argument("--input", default=None)
    v.add_argument("--max-input-mib", type=_positive_int("--max-input-mib"), default=tp.MAX_JSONL_BYTES // (1024 * 1024),
                   help="核验本地大快照时指定读取上限，单位 MiB")
    v.add_argument("--max-input-lines", type=_positive_int("--max-input-lines"), default=tp.MAX_JSONL_LINES,
                   help="核验本地大快照时指定最大行数")
    v.set_defaults(func=cmd_verify)

    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = build_parser().parse_args(argv)
        return int(args.func(args) or 0)
    except tp.ParseError as exc:
        print("采集失败：%s" % exc, file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print("操作失败：%s" % exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
