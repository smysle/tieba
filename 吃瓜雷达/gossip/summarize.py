#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""切瓜引擎：本地规则分析 + 大模型报告。

本地模式是硬需求：没有 API Key 也要能出报告。它只做「楼层结构归纳」——
谁在高频发言、冲突句在哪、时间怎么分布、哪些说法没证据——不做事实认定。
有大模型时，把同一批材料交给模板，输出更像人写的日报。
"""
from __future__ import annotations

import re
import time
from collections import defaultdict
from contextlib import nullcontext
from typing import Dict, List, Optional, Tuple, Union

from . import linker, llm, prompts, util
from .vision import is_valid_analysis as _is_valid_media_analysis

# ---------------------------------------------------------------- 信号词典
SIGNALS: List[Tuple[str, re.Pattern, float]] = [
    ("反转/吃瓜", re.compile(r"反转|打脸|翻车|实锤|锤了|破防|急了|删帖|封号|锁帖|道歉|澄清|"
                            r"回应|证据|截图|律师函|报警|起诉|网暴|爆料|真相|承认"), 2.0),
    ("开撕", re.compile(r"离谱|逆天|下头|洗地|洗白|别装了|你自己|编的|假的|戏真多|矫情|"
                        r"自找|活该|德不配位|恶心|滚|闭嘴|素质"), 1.6),
    ("站队", re.compile(r"支持楼主|站楼主|楼主没错|楼主委屈|理解楼主|心疼|抱抱|加油|"
                        r"说得对|确实|有道理|不怪你|正常"), 1.0),
    ("中立", re.compile(r"中立|路人|别站队|都有问题|观望|不懂|等后续|吃瓜|插眼|"
                        r"让子弹飞|mark"), 0.6),
    ("乐子", re.compile(r"哈哈哈|笑死|绷不住|难绷|乐子|抽象|太典了|典中典|典孝急|"
                        r"卧槽|我草|生草|🤣|😂|🐶"), 1.2),
]

CONFLICT_RE = re.compile(r"凭什么|难道|为什么不|你自己|你说|不是.*吗|敢不敢|有本事|"
                         r"笑死|急了|破防|谁给的|别装了|装什么|装无辜|装傻|洗地|洗白|别洗了")
HEDGE_RE = re.compile(r"听说|据说|据传|网传|朋友说|有人说|好像|似乎|可能|据我了解|"
                      r"不保真|不确定|存疑")
FACT_RE = re.compile(r"\d{1,2}[月日号]|\d{1,2}[:：]\d{2}|\d+\s*(万|块|元|岁|年|楼|次|个)")
WATER_RE = re.compile(r"^(顶|dd|ddd|111|666|哈哈+|hhh+|插眼|mark|打卡|冒泡|路过|"
                      r"支持|赞|好|在|1|2|3|\+1|👀|🐴|🍉)\W*$", re.I)

MEME_TERMS = ["笑死", "绷不住", "离谱", "逆天", "典", "破防", "急了", "下头", "抽象",
              "乐子", "阴阳", "建议", "分手", "报警", "证据", "截图", "删帖", "尊重",
              "祝福", "同情", "佩服", "无语", "瓜", "蹲", "插眼"]


def _has_media(floor: dict) -> bool:
    if util.safe_int(floor.get("images"), 0) > 0:
        return True
    mj = floor.get("media_json")
    if isinstance(mj, str):
        return mj.strip() not in ("", "[]", "null")
    if isinstance(mj, list):
        return len(mj) > 0
    return False


def _md_cell(text: str) -> str:
    """清理 Markdown 表格单元格/单行片段中的换行与管道符。"""
    cleaned = re.sub(r"[\r\n]+", " ", str(text or "")).strip()
    return cleaned.replace("|", "／")


def is_water(text_or_floor) -> bool:
    if isinstance(text_or_floor, dict):
        if _has_media(text_or_floor):
            return False
        text = text_or_floor.get("content") or ""
    else:
        text = text_or_floor or ""
    text = str(text).strip()
    if not text:
        return True
    stripped = re.sub(r"\[图片\]|\[语音\]|\[表情\]", "", text).strip()
    if len(stripped) <= 2:
        return True
    return bool(WATER_RE.match(stripped))


def score_floor(floor: dict) -> float:
    text = floor.get("content") or ""
    if is_water(floor):
        return -5.0
    score = min(len(text), 240) / 50.0
    for _name, pattern, weight in SIGNALS:
        if pattern.search(text):
            score += weight * 1.6
    score += 1.2 * min(util.safe_int(floor.get("likes"), 0), 30)
    score += 0.9 * min(util.safe_int(floor.get("sub_count"), 0), 30)
    if floor.get("is_op"):
        score += 0.6
    if _has_media(floor):
        score += 1.0
    if text.rstrip().endswith(("？", "?")):
        score += 0.3
    if len(text) >= 80:
        score += 0.8
    return score


def camp_of(text: str) -> str:
    best, best_weight = "其他", 0.0
    for name, pattern, weight in SIGNALS:
        if pattern.search(text) and weight > best_weight:
            best, best_weight = name, weight
    return best


def compute_stats(floors: List[dict]) -> dict:
    mains = [f for f in floors if not f.get("sub_id")]
    nested_subs = sum(len(f.get("subs") or []) for f in mains)
    users: Dict[Union[int, str], int] = {}
    first_ts = last_ts = 0
    op_floors = 0
    buckets: Dict[int, int] = {}
    for floor in mains:
        ts = util.safe_int(floor.get("ts"), 0)
        if ts > 0:
            first_ts = min(first_ts or ts, ts)
            last_ts = max(last_ts, ts)
            hour_bucket = ts // 3600
            buckets[hour_bucket] = buckets.get(hour_bucket, 0) + 1
        key = util.participant_key(floor.get("user_id"), floor.get("user_name"))
        users[key] = users.get(key, 0) + 1
        if floor.get("is_op"):
            op_floors += 1
    series = [
        {"label": util.fmt_ts(h * 3600, "%m-%d %H:00"), "count": buckets[h]}
        for h in sorted(buckets)
    ]
    return {
        "floors": len(mains),
        "subs": (len(floors) - len(mains)) + nested_subs,
        "participants": len(users),
        "op_floors": op_floors,
        "first_ts": first_ts,
        "last_ts": last_ts,
        "span": (last_ts - first_ts) if first_ts and last_ts else 0,
        "series": series,
        "top_users": sorted(
            ({"uid": str(k), "count": v} for k, v in users.items()),
            key=lambda x: -x["count"])[:6],
    }


def top_terms(floors: List[dict], limit: int = 8) -> List[Tuple[str, int]]:
    text = "\n".join(f.get("content") or "" for f in floors)
    found = []
    for term in MEME_TERMS:
        count = text.count(term)
        if count >= 2:
            found.append((term, count))
    found.sort(key=lambda kv: -kv[1])
    return found[:limit]


def _floor_budget_cost(floor: dict) -> int:
    body_len = min(len(floor.get("content") or ""), 600)
    sub_len = sum(min(len(s.get("content") or ""), 160) for s in (floor.get("subs") or [])[:3])
    return body_len + sub_len + 80


def select_floors(floors: List[dict], budget_chars: int,
                  max_floors: int = 120) -> List[dict]:
    """按「楼主观感 + 冲突密度 + 信息量」挑料，再按时序排回去。"""
    mains = [f for f in floors if not f.get("sub_id")]
    if not mains or max_floors <= 0 or budget_chars < 80:
        return []
    indexed = list(enumerate(mains))
    first_idx, first = indexed[0]
    starred = [(idx, f) for idx, f in indexed if f.get("starred")]
    ranked = sorted(indexed, key=lambda pair: (-score_floor(pair[1]), util.safe_int(pair[1].get("floor"), 0), pair[0]))

    picked: Dict[Tuple[int, int], Tuple[int, dict]] = {}
    used = 0

    def key_of(idx: int, floor: dict) -> Tuple[int, int]:
        fno = util.safe_int(floor.get("floor"), 0)
        return (fno, 0) if fno > 0 else (0, idx)

    def take(idx: int, floor: dict) -> bool:
        nonlocal used
        key = key_of(idx, floor)
        if key in picked:
            return True
        cost = _floor_budget_cost(floor)
        if used + cost > budget_chars or len(picked) >= max_floors:
            return False
        picked[key] = (idx, floor)
        used += cost
        return True

    if _floor_budget_cost(first) > budget_chars:
        room = budget_chars - 80
        first = dict(first, content=util.clip(first.get("content"), room) if room else "", subs=[])
    take(first_idx, first)
    for idx, floor in starred:
        take(idx, floor)
    for idx, floor in ranked:
        if is_water(floor) and not (floor.get("is_op") or floor.get("starred") or _has_media(floor)):
            continue
        if not take(idx, floor) and len(picked) >= max_floors:
            break
    return [
        floor for _idx, floor in sorted(
            picked.values(),
            key=lambda pair: (util.safe_int(pair[1].get("floor"), 0), pair[0]),
        )
    ]


def _quote(floor: dict, limit: int = 120) -> str:
    text = re.sub(r"[\r\n]+", " ", (floor.get("content") or "").strip())
    text = re.sub(r"\[图片\]|\[语音\]", "", text).strip() or "（只发了图）"
    return util.clip(text, limit)


def _source(floor: dict) -> str:
    return "#%s @%s" % (floor.get("floor"), _md_cell(floor.get("user_name") or "匿名"))


def _timeline_score(floor: dict) -> float:
    """时间轴代表楼层：偏好楼主 / 有赞 / 不太长的现场描述。"""
    score = score_floor(floor)
    if floor.get("is_op"):
        score += 2.5
    score += min(util.safe_int(floor.get("likes"), 0), 10) * 0.25
    score -= max(0, len(floor.get("content") or "") - 160) / 30.0
    return score


def _timeline(floors: List[dict], stats: dict, buckets: int = 10) -> List[dict]:
    timed = [f for f in floors if util.safe_int(f.get("ts"), 0) > 0 and not f.get("sub_id")]
    if not timed:
        return []
    timed.sort(key=lambda f: (util.safe_int(f.get("ts"), 0), util.safe_int(f.get("floor"), 0)))
    first_ts = util.safe_int(stats.get("first_ts"), 0) or util.safe_int(timed[0].get("ts"), 0)
    last_ts = util.safe_int(stats.get("last_ts"), 0) or util.safe_int(timed[-1].get("ts"), 0)
    span = max(0, last_ts - first_ts)

    grouped: Dict[int, List[dict]] = {}
    if span < 600:
        if span >= 60 and len(timed) > 4:
            width = max(60, span // min(buckets, max(2, len(timed) // 2)))
            for floor in timed:
                idx = (util.safe_int(floor.get("ts"), 0) - first_ts) // width
                grouped.setdefault(idx, []).append(floor)
        else:
            n_chunks = min(buckets, max(1, (len(timed) + 1) // 2))
            chunk_size = max(1, (len(timed) + n_chunks - 1) // n_chunks)
            for pos, floor in enumerate(timed):
                grouped.setdefault(pos // chunk_size, []).append(floor)
    else:
        width = max(60, span // max(3, buckets))
        for floor in timed:
            idx = (util.safe_int(floor.get("ts"), 0) - first_ts) // width
            grouped.setdefault(idx, []).append(floor)

    out = []
    for index in sorted(grouped):
        chunk = grouped[index]
        take = sorted(chunk, key=_timeline_score, reverse=True)
        chosen = []
        seen_users = set()
        for floor in take:
            uname = (floor.get("user_name") or "").strip()
            if uname and uname in seen_users:
                continue
            chosen.append(floor)
            if uname:
                seen_users.add(uname)
            if len(chosen) >= 2:
                break
        chosen.sort(key=lambda f: (util.safe_int(f.get("ts"), 0), util.safe_int(f.get("floor"), 0)))
        for floor in chosen:
            out.append({
                "time": util.fmt_ts(floor.get("ts"), "%m-%d %H:%M"),
                "text": _quote(floor, 90),
                "source": _source(floor),
                "is_op": bool(floor.get("is_op")),
            })
    return out


def analyze(floors: List[dict]) -> dict:
    mains = [f for f in floors if not f.get("sub_id")]
    stats = compute_stats(floors)
    scored = [f for f in mains if not is_water(f)]
    ranked = sorted(scored, key=lambda f: (-score_floor(f), util.safe_int(f.get("floor"), 0)))

    quotes: List[dict] = []
    seen_users = set()
    for floor in ranked:
        user = floor.get("user_name") or "匿名"
        if user in seen_users and len(quotes) < 3:
            continue
        quotes.append(floor)
        seen_users.add(user)
        if len(quotes) >= 6:
            break

    conflicts = [f for f in ranked
                 if CONFLICT_RE.search(f.get("content") or "")
                 and len(f.get("content") or "") <= 220][:5]
    used_floors = {f.get("floor") for f in conflicts}
    claims_hedged = [f for f in ranked
                     if HEDGE_RE.search(f.get("content") or "")
                     and len(f.get("content") or "") <= 220
                     and f.get("floor") not in used_floors][:4]
    used_floors |= {f.get("floor") for f in claims_hedged}
    claims_fact = [f for f in ranked
                   if FACT_RE.search(f.get("content") or "")
                   and not HEDGE_RE.search(f.get("content") or "")
                   and len(f.get("content") or "") <= 220
                   and f.get("floor") not in used_floors][:4]
    op_floors = [f for f in mains if f.get("is_op")]

    camps = {"反转/吃瓜": 0, "开撕": 0, "站队": 0, "中立": 0, "乐子": 0, "其他": 0}
    for floor in mains:
        camp = camp_of(floor.get("content") or "")
        camps[camp] = camps.get(camp, 0) + 1
    classified = sum(v for k, v in camps.items() if k != "其他")

    return {
        "stats": stats,
        "quotes": quotes,
        "conflicts": conflicts,
        "hedged": claims_hedged,
        "facts": claims_fact,
        "op_floors": op_floors,
        "camps": camps,
        "classified": classified,
        "timeline": _timeline(mains, stats),
        "terms": top_terms(mains),
        "peak": max(stats["series"], key=lambda x: x["count"]) if stats["series"] else None,
    }


# ---------------------------------------------------------------- 一句话生成
def one_liner(thread: dict, analysis: dict) -> str:
    stats = analysis["stats"]
    peak = analysis.get("peak")
    ops = analysis.get("op_floors") or []
    hook = _quote(ops[0], 34) if ops else _md_cell(thread.get("title") or "这栋楼")
    last_op = max((util.safe_int(f.get("ts"), 0) for f in ops), default=0)
    if last_op and time.time() - last_op < 6 * 3600:
        status = "楼主还在楼里"
    elif last_op:
        status = "楼主已经 %s 没露面" % util.human_span(time.time() - last_op)
    else:
        status = "楼主没怎么露面"
    return ("「%s」——%d 楼里 %d 个 ID 围着这句话吵，%s 最挤，%s。" % (
        hook, stats["floors"], stats["participants"],
        ("「%s」" % peak["label"]) if peak else "开楼那会儿", status))


VERDICTS = [
    "围观可以，别把自己围进去。",
    "瓜是别人的，血压是自己的。",
    "凡是没截图的指控，都先按 50% 打折听。",
    "最响的那一楼，往往不是最有信息量的那一楼。",
    "时间线一拉直，很多「实锤」就自动变成「听说」。",
    "这楼里最稀缺的不是观点，是出处。",
]


def _verdict(thread: dict) -> str:
    return VERDICTS[util.stable_hash("v" + str(thread.get("tid")), len(VERDICTS))]


def _pct(part: int, total: int) -> str:
    if not total:
        return "—"
    return "%d%%" % round(part * 100.0 / total)


# ---------------------------------------------------------------- 本地报告
_NEUTRAL_MODES = {
    "quick": ("中立简报", 5),
    "daily": ("中立日报", 12),
    "structured": ("中立结构化报告", 16),
    "review": ("中立复盘", 24),
}


def _report_settings(mode: str, neutral: bool, extra_note: str, used_llm: bool) -> dict:
    """额外要求按是否传入成功生成正文的模型请求记录，元数据不保留要求原文。"""
    requested = bool((extra_note or "").strip())
    return {
        "mode_name": _NEUTRAL_MODES[mode][0] if neutral and not used_llm else prompts.MODES[mode]["name"],
        "neutral": bool(neutral),
        "extra_note_requested": requested,
        "extra_note_applied": requested and used_llm,
    }


def _local_options(neutral: bool, extra_note: str) -> str:
    lines = ["> 本地模板已启用%s模式。" % ("中立" if neutral else "标准")]
    if (extra_note or "").strip():
        lines.append("> **额外要求未执行**。自由文本要求仅在大模型成功生成报告时可用，本地模板从全部可用楼层取样。")
    return "\n".join(lines) + "\n\n"


def _neutral_report(mode: str, title: str, stats: dict, groups: List[Tuple[str, List[dict]]],
                    extra_note: str, story: Optional[dict] = None,
                    media_items: Optional[List[dict]] = None) -> str:
    """按发言时间等距取样，保留出处，避免按情绪词、立场或冲突分数选句。"""
    name, limit = _NEUTRAL_MODES[prompts.resolve_mode(mode)]
    records = [(label, f) for label, floors in groups for f in floors if not f.get("sub_id")]
    records.sort(key=lambda pair: util.safe_int(pair[1].get("ts")) or float("inf"))
    if len(records) > limit:
        records = [records[i * (len(records) - 1) // (limit - 1)] for i in range(limit)]
    parts = [
        "# %s · %s\n" % (name, _md_cell(title)),
        "> 本地规则引擎 · %d 楼 / %d 人 · 跨度 %s · 生成于 %s" % (
            stats["floors"], stats["participants"], util.human_span(stats["span"]),
            util.fmt_ts(time.time(), "%Y-%m-%d %H:%M")),
        _local_options(True, extra_note),
        "以下为发帖人陈述和材料摘录，相关说法均待核实。\n",
    ]
    if story is not None:
        parts.append("## 帖子来源\n%s" % _story_roles_table(story))
    parts.append("## %s时间线（节选）\n" % ("多贴" if story is not None else ""))
    if records:
        parts.extend(["| 时间 | 原文摘录 | 出处 |", "| --- | --- | --- |"])
        for label, floor in records:
            text = util.clip(_md_cell(floor.get("content")), 70 if mode == "quick" else 160)
            parts.append("| %s | %s | %s%s |" % (
                util.fmt_ts(floor.get("ts"), "%Y-%m-%d %H:%M") or "未知",
                text or "（无文字）", label, _source(floor)))
    else:
        parts.append("暂无可用楼层。")
    if media_items:
        parts.append("\n## 图片识别摘录（待核实）\n%s" % _story_media_table(media_items, limit=min(limit, 12)))
    return "\n".join(parts) + "\n"


def _header(thread: dict, stats: dict, engine: str) -> str:
    return (
        "# 🍉 %s · %s\n\n"
        "> %s · %s · 楼主 @%s · %d 楼 / %d 人 · 跨度 %s\n"
        "> 引擎：%s · 生成于 %s\n\n"
        % (_md_cell(thread.get("mode_name") or "吃瓜报告"),
           _md_cell(thread.get("title") or "无标题"),
           thread.get("tid"),
           _md_cell(thread.get("forum") or "贴吧"),
           _md_cell(thread.get("author") or "未知"),
           stats["floors"], stats["participants"],
           util.human_span(stats["span"]), engine, util.fmt_ts(time.time(), "%Y-%m-%d %H:%M"))
    )


def _timeline_table(analysis: dict, limit: int = 12) -> str:
    rows = analysis["timeline"][:limit]
    if not rows:
        return "_材料里没有可用的时间戳。_\n"
    lines = ["| 时间 | 现场 | 出处 |", "| --- | --- | --- |"]
    for row in rows:
        text = _md_cell(row["text"])
        lines.append("| %s | %s%s | %s |" % (
            _md_cell(row["time"]),
            "**楼主：**" if row["is_op"] else "",
            text,
            _md_cell(row["source"]),
        ))
    return "\n".join(lines) + "\n"


def _quotes_block(analysis: dict) -> str:
    blocks = []
    replies = [f for f in analysis["quotes"] if not f.get("is_op")]
    picks = (replies or analysis["quotes"])[:5]
    for floor in picks:
        meta = []
        if floor.get("likes"):
            meta.append("赞 %d" % floor["likes"])
        if floor.get("sub_count"):
            meta.append("楼中楼 %d" % floor["sub_count"])
        tail = "（%s）" % "，".join(meta) if meta else ""
        blocks.append("> **%s**%s\n> %s\n" % (_source(floor), tail, _quote(floor, 130)))
    return "\n".join(blocks) if blocks else "_暂时没有能被单独摘出来的神回复。_\n"


def _camp_table(analysis: dict) -> str:
    camps = analysis["camps"]
    total = max(1, analysis["stats"]["floors"])
    lines = ["| 阵营 | 楼层占比 | 备注 |", "| --- | --- | --- |"]
    notes = {
        "反转/吃瓜": "在等实锤、复盘时间线",
        "开撕": "直接对线，火力最猛",
        "站队": "明确支持楼主/当事人",
        "中立": "观望、让子弹飞",
        "乐子": "纯看戏，金句产地",
        "其他": "就事论事或纯水",
    }
    for name in ["反转/吃瓜", "开撕", "站队", "中立", "乐子", "其他"]:
        count = camps.get(name, 0)
        label = "未识别" if name == "其他" else name
        lines.append("| %s | %d 楼（%s） | %s |" % (
            label, count, _pct(count, total), notes[name]))
    lines.append("")
    lines.append("_按楼层文本里的情绪词粗分，一个楼层可能同时符合多类；「未识别」= 没命中任何阵营词，占多数很正常。_")
    return "\n".join(lines) + "\n"


def _evidence(analysis: dict) -> str:
    out = []
    if analysis["facts"]:
        out.append("**能对得上号的具体陈述**（带时间/数字/地点，可回楼核对）")
        for floor in analysis["facts"][:3]:
            out.append("- %s：%s" % (_source(floor), _quote(floor, 90)))
    if analysis["hedged"]:
        out.append("\n**单方说法 / 待核实**（有「听说/据说/可能」这类词）")
        for floor in analysis["hedged"][:3]:
            out.append("- %s：%s" % (_source(floor), _quote(floor, 90)))
    if analysis["conflicts"]:
        out.append("\n**冲突最密集的楼层**（情绪浓度高，不等于事实）")
        for floor in analysis["conflicts"][:3]:
            out.append("- %s：%s" % (_source(floor), _quote(floor, 90)))
    return "\n".join(out) + "\n" if out else "_材料里没有可判定的证据型楼层。_\n"


def _op_section(analysis: dict) -> str:
    ops = analysis["op_floors"]
    if not ops:
        return "_楼主没有在这批楼层里发言。_\n"
    first = ops[0]
    out = ["- **开楼**：%s" % _quote(first, 160)]
    if len(ops) > 1:
        last_op_ts = max((util.safe_int(f.get("ts"), 0) for f in ops), default=0)
        out.append("- **后续补充**：%d 次发言，最后一条在 %s" % (
            len(ops), util.fmt_ts(last_op_ts, "%m-%d %H:%M") or "未知"))
        for floor in ops[1:4]:
            out.append("- %s：%s" % (_source(floor), _quote(floor, 100)))
    return "\n".join(out) + "\n"


def _disputes(analysis: dict) -> str:
    if not analysis["conflicts"]:
        return "_没有明显的对线楼层，大家主要在补充信息。_\n"
    out = []
    for index, floor in enumerate(analysis["conflicts"][:4], 1):
        snippet = _md_cell(util.clip(floor.get("content") or "", 46)).replace("**", "")
        out.append("%d. **%s** —— %s" % (index, snippet, _source(floor)))
    out.append("\n_（以上是从冲突密度最高的楼层里抽的，顺序按火力排，不代表本报告立场。）_")
    return "\n".join(out) + "\n"


def _terms_line(analysis: dict) -> str:
    terms = analysis["terms"]
    if not terms:
        return ""
    return "、".join("%s×%d" % (t, c) for t, c in terms)


def offline_report(mode: str, thread: dict, floors: List[dict],
                   neutral: bool = False, extra_note: str = "") -> str:
    if neutral:
        title = "%s · 帖号 %s · 楼主 @%s" % (
            thread.get("title") or "无标题", thread.get("tid"), thread.get("author") or "未知")
        return _neutral_report(mode, title, compute_stats(floors), [("", floors)], extra_note)
    analysis = analyze(floors)
    stats = analysis["stats"]
    head = _header(thread, stats, "本地规则切瓜（楼层结构归纳）") + _local_options(False, extra_note)
    if mode == "quick":
        camps = analysis["camps"]
        classified = analysis["classified"]
        replies = [f for f in analysis["quotes"] if not f.get("is_op")] or analysis["quotes"]
        if classified > 0:
            stance_line = (
                "**4. 站队情况**：明确表态的 %d 楼里，反转/吃瓜 %s ／ 开撕 %s ／ 站队 %s ／ 中立 %s ／ 乐子 %s。"
                % (
                    classified,
                    _pct(camps.get("反转/吃瓜", 0), classified),
                    _pct(camps.get("开撕", 0), classified),
                    _pct(camps.get("站队", 0), classified),
                    _pct(camps.get("中立", 0), classified),
                    _pct(camps.get("乐子", 0), classified),
                )
            )
        else:
            stance_line = "**4. 站队情况**：暂未识别出明显站队楼层（0 楼命中阵营词）。"
        return head + "\n".join([
            "**1. 一句话概括**：%s" % one_liner(thread, analysis),
            "**2. 时间线（简版）**",
            *["- %s · %s（%s）" % (r["time"], r["text"], r["source"])
              for r in analysis["timeline"][:4]],
            "**3. 谁对谁、吵什么**：%d 个ID、%d 楼，冲突最集中在 %s。" % (
                stats["participants"], stats["floors"],
                "、".join(_source(f) for f in analysis["conflicts"][:2]) or "没有明显对线"),
            stance_line,
            "**5. 反转或神回复**：%s" % (_quote(replies[0], 120)
                                      if replies else "暂未出现硬反转"),
            "",
            "> %s" % _verdict(thread),
        ]) + "\n"

    parts = [head]
    if mode == "structured":
        parts.append("**【一句话总结】**\n%s\n" % one_liner(thread, analysis))
        parts.append("**【时间线】**\n%s" % _timeline_table(analysis))
        parts.append("**【关键人物与立场】**\n%s" % _op_section(analysis))
        parts.append("**【核心争议点】**\n%s" % _disputes(analysis))
        parts.append("**【网友阵营分布】**\n%s" % _camp_table(analysis))
        parts.append("**【证据强弱与待核实】**\n%s" % _evidence(analysis))
        parts.append("**【一句话锐评】**\n> %s\n" % _verdict(thread))
        return "\n".join(parts)

    if mode == "review":
        parts.append("## 事件时间线全景图\n")
        parts.append("时间范围：%s → %s（跨度 %s）\n" % (
            util.fmt_ts(stats["first_ts"], "%Y-%m-%d %H:%M") or "未知",
            util.fmt_ts(stats["last_ts"], "%Y-%m-%d %H:%M") or "未知",
            util.human_span(stats["span"])))
        peak = analysis["peak"]
        parts.append("舆论高峰：%s（%d 楼）\n" % (
            peak["label"] if peak else "无明显峰值", peak["count"] if peak else 0))
        parts.append(_timeline_table(analysis, limit=16))
        parts.append("## 多维信息汇总\n")
        parts.append("### 1. 当事人表态\n%s" % _op_section(analysis))
        parts.append("### 2. 各方观点对照\n%s" % _camp_table(analysis))
        parts.append("### 3. 情绪词分布\n%s\n" % (_terms_line(analysis) or "材料太少，统计不出来"))
        parts.append("## 争议焦点与事实核查\n%s" % _evidence(analysis))
        parts.append("## 当前状态 + 待观察点\n")
        last_ts = stats["last_ts"]
        parts.append("- 最后一楼停在 %s（%s）。" % (
            util.fmt_ts(last_ts, "%m-%d %H:%M") or "未知", util.human_ago(last_ts) or "未知"))
        parts.append("- 待观察：楼主是否继续更新、是否有当事人回应、是否出现截图/第三方佐证。")
        parts.append("- 数据缺口：贴吧会吞楼，材料里缺失的楼层号可能永远补不回来。\n")
        parts.append("> %s\n" % _verdict(thread))
        return "\n".join(parts)

    # daily（默认）
    parts.append("## 一句话吃瓜\n%s\n" % one_liner(thread, analysis))
    parts.append("## 时间轴\n%s" % _timeline_table(analysis))
    parts.append("## 楼主到底在经历什么\n%s" % _op_section(analysis))
    parts.append("## 争议焦点\n%s" % _disputes(analysis))
    parts.append("## 神回复 / 反转位\n%s" % _quotes_block(analysis))
    parts.append("## 阵营分布\n%s" % _camp_table(analysis))
    if analysis["terms"]:
        parts.append("## 情绪浓度\n%s\n" % _terms_line(analysis))
    parts.append("## 证据强弱\n%s" % _evidence(analysis))
    parts.append("## 一句话锐评\n> %s\n" % _verdict(thread))
    return "\n".join(parts)


# ---------------------------------------------------------------- 入口
def generate(db, tid: int, mode: str = "daily", provider: str = "auto",
             neutral: bool = False, extra_note: str = "",
             progress=None) -> dict:
    started = time.time()
    thread = db.get_thread(tid)
    if not thread:
        raise ValueError("帖 %s 还没入库，先添加监控" % tid)
    floors = db.grouped_floors(tid)
    if not floors:
        raise ValueError("帖 %s 一条楼层都没有" % tid)
    mode = prompts.resolve_mode(mode)
    meta = prompts.MODES[mode]
    thread = dict(thread)
    thread["mode_name"] = meta["name"]
    stats = compute_stats(floors)

    cfg = llm.resolve(db)
    llm_ready = llm.public_status(cfg, llm.cli_available(cfg.get("command")))["configured"]
    use_llm = provider not in ("local", "offline") and llm_ready

    engine_note = "本地规则引擎"
    llm_meta = {}
    error = ""
    secret_list = [cfg.get("api_key") or ""]
    if use_llm:
        selected = select_floors(floors, meta["budget"])
        prompt = prompts.build_prompt(mode, thread, stats, selected, stats["floors"],
                                      neutral=neutral, extra_note=extra_note)
        if progress:
            progress("已选 %d 楼，%d 字材料，呼叫模型…" % (len(selected), prompt["chars"]))
        try:
            text, llm_meta = llm.chat(cfg, prompt["system"], prompt["user"])
            text = _strip_wrapper(text)
            markdown = "%s\n\n---\n\n_材料：%d 楼节选 ｜ 模型：%s ｜ 用时 %.1fs_" % (
                text, len(selected), llm_meta.get("model") or cfg.get("model"),
                time.time() - started)
            engine_note = "大模型：%s" % (llm_meta.get("model") or cfg.get("model"))
        except Exception as exc:  # 模型挂了也要出东西
            error = util.scrub_secrets(str(exc), secret_list) or "模型调用失败"
            engine_note = "本地兜底（模型失败）"
            if progress:
                progress("模型失败，已切本地：%s" % util.clip(error, 80))
    elif provider not in ("local", "offline"):
        error = "未配置模型，使用本地规则引擎"

    used_llm = bool(use_llm and not error)
    if not used_llm:
        markdown = offline_report(mode, thread, floors, neutral=neutral, extra_note=extra_note)
        if use_llm:
            markdown += "\n\n> ⚠️ 模型调用失败，已退回本地规则报告：%s\n" % util.clip(error, 160)
    settings = _report_settings(mode, neutral, extra_note, used_llm)
    elapsed = round(time.time() - started, 1)
    title = "%s · %s" % (settings["mode_name"], thread.get("title") or "无标题")
    report = {
        "tid": tid,
        "mode": mode,
        "provider": "llm" if used_llm else "local",
        "model": (llm_meta.get("model") or cfg.get("model") or "大模型") if used_llm else "规则引擎",
        "title": title,
        "markdown": markdown,
        "meta": {
            "engine": engine_note,
            **settings,
            "floors": stats["floors"],
            "participants": stats["participants"],
            "span": stats["span"],
            "chars": len(markdown),
            "seconds": elapsed,
            "error": error,
            "thread_title": thread.get("title"),
            "forum": thread.get("forum"),
            "author": thread.get("author"),
        },
    }
    # 生成期间可能删帖并以同一 tid 重新入库，检查与保存必须同处一个事务。
    transaction = getattr(db, "atomic", nullcontext)()
    with transaction if hasattr(transaction, "__enter__") else nullcontext():
        current = db.get_thread(tid)
        if not current or current.get("first_seen") != thread.get("first_seen"):
            raise ValueError("报告生成期间帖子已删除或重新入库")
        report["id"] = db.save_report(report)
    return report


_PREAMBLE_RE = re.compile(r"^(?:好的|没问题|当然|以下是|下面是)[^\n]{0,40}\n+")
_FULL_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_-]*[ \t]*\n(.*)\n```[ \t]*$", re.S)


def _strip_wrapper(text: str) -> str:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    text = _PREAMBLE_RE.sub("", text).strip()
    match = _FULL_FENCE_RE.match(text)
    if match:
        text = match.group(1).strip()
        text = _PREAMBLE_RE.sub("", text).strip()
    if not text:
        raise llm.LlmError("模型未返回报告正文")
    return text


# ---------------------------------------------------------------- 多贴事件
def _read_story_media(db, tid: int) -> List[dict]:
    """按原图顺序分页，包含后续批次识别的图片以及排在它们之前的未识别图片。"""
    page_size = 600
    rows = db.media_rows(tid, limit=page_size)
    while rows and len(rows) % page_size == 0:
        page = db.media_rows(tid, limit=page_size, offset=len(rows))
        if not page or page[0].get("id") == rows[-page_size].get("id"):
            break
        rows.extend(page)
    return rows


def _indexed_media(rows: List[dict]):
    """先按原始顺序编号再筛选，避免未识别的前图改变后图出处。"""
    counters = defaultdict(int)
    for row in rows:
        key = (util.safe_int(row.get("floor")), util.safe_int(row.get("sub_id")))
        counters[key] += 1
        if _is_valid_media_analysis(row.get("analysis"), row.get("status")):
            yield key, counters[key], row


def _story_pack(db, story: dict, total_budget: int = 14000) -> dict:
    """按帖整理标签、楼层、图片分析和统计，一次读取供模型与本地模板共用。"""
    threads = story.get("threads") or []
    labels: Dict[int, str] = {}
    floors_by_tid: Dict[int, List[dict]] = {}
    raw_floors_by_tid: Dict[int, List[dict]] = {}
    media_by_tid: Dict[int, dict] = {}
    raw_media_by_tid: Dict[int, List[dict]] = {}
    stats_by_tid: Dict[int, dict] = {}

    n_threads = max(1, len(threads))
    budget_cap = max(0, util.safe_int(total_budget, 14000))
    per_thread_max_floors = max(12, min(60, 120 // n_threads))
    extra_media_cap = max(2, min(8, 24 // n_threads))

    for index, thread in enumerate(threads, 1):
        tid = int(thread["tid"])
        labels[tid] = "T%d" % index
        floors = db.grouped_floors(tid)
        raw_floors_by_tid[tid] = floors
        stats_by_tid[tid] = compute_stats(floors)

        m_rows = _read_story_media(db, tid)
        raw_media_by_tid[tid] = m_rows
        media_map = defaultdict(list)
        for key, image_index, row in _indexed_media(m_rows):
            media_map[key].append(dict(row, index=image_index))
        media_by_tid[tid] = dict(media_map)

        # 这里只筛候选楼层。总字符预算由提示词拼装时按标题、楼中楼和 OCR 的实际长度统一分配。
        chosen = select_floors(floors, budget_cap, max_floors=per_thread_max_floors)
        have = {util.safe_int(f.get("floor"), 0) for f in chosen}
        with_ocr = {key[0] for key in media_map}
        extra_added = 0
        for floor in floors:
            if extra_added >= extra_media_cap:
                break
            fno = util.safe_int(floor.get("floor"), 0)
            if fno not in have and (fno in with_ocr or _has_media(floor)):
                chosen.append(floor)
                have.add(fno)
                extra_added += 1
        chosen.sort(key=lambda f: util.safe_int(f.get("floor"), 0))
        floors_by_tid[tid] = chosen

    return {
        "labels": labels,
        "floors": floors_by_tid,
        "raw_floors": raw_floors_by_tid,
        "media": media_by_tid,
        "raw_media": raw_media_by_tid,
        "stats": stats_by_tid,
    }


def _story_media_rows(db, story: dict, labels: dict,
                      raw_media_by_tid: Optional[Dict[int, List[dict]]] = None) -> List[dict]:
    items = []
    for thread in story.get("threads") or []:
        tid = int(thread["tid"])
        label = labels.get(tid, "T?")
        rows = (raw_media_by_tid.get(tid)
                if raw_media_by_tid is not None and tid in raw_media_by_tid
                else _read_story_media(db, tid))
        for (fno, sub_id), image_index, row in _indexed_media(rows):
            analysis = row["analysis"]
            items.append({
                "label": label,
                "floor": fno,
                "sub_id": sub_id,
                "index": image_index,
                "type": analysis.get("type") or "other",
                "ocr": analysis.get("ocr_text") or "",
                "desc": analysis.get("description") or "",
                "confidence": util.safe_float(analysis.get("confidence"), 0.0),
            })
    items.sort(key=lambda x: (-x["confidence"], x["label"], x["floor"]))
    return items


def _story_media_table(items: List[dict], limit: int = 8) -> str:
    if not items:
        return "_还没有识图结果：在帖子页点「识图」，或配置多模态 API 后重跑。_\n"
    lines = ["| 出处 | 类型 | 图中内容（OCR / 描述） |", "| --- | --- | --- |"]
    for item in items[:limit]:
        text = util.clip((item["ocr"] or "").replace("\n", " "), 110)
        desc = util.clip(item["desc"] or "", 70)
        content = "；".join(x for x in (text, desc) if x) or "（无文字）"
        lines.append("| %s | %s | %s |" % (
            prompts.story_media_source(item["label"], item["floor"], item.get("sub_id"), item.get("index") or 1),
            _md_cell(item["type"]), _md_cell(content)))
    return "\n".join(lines) + "\n"


def _story_roles_table(story: dict) -> str:
    threads = story.get("threads") or []
    if not threads:
        return "_事件暂未包含帖子。_\n"
    lines = ["| 标签 | 标题 | 楼主 | 楼层 | 角色 |", "| --- | --- | --- | --- | --- |"]
    for index, thread in enumerate(threads, 1):
        lines.append("| T%d | %s | %s | %s | %s |" % (
            index,
            _md_cell(util.clip(thread.get("title") or "", 30) or "无标题"),
            _md_cell(thread.get("author") or "未知"),
            thread.get("floor_count") or 0,
            _md_cell(thread.get("role") or "相关帖")))
    return "\n".join(lines) + "\n"


def _story_timeline_table(timeline: List[dict], limit: int = 18) -> str:
    if not timeline:
        return "_没有可用的时间线。_\n"
    lines = ["| 时间 | 贴子 | 现场 | 出处 |", "| --- | --- | --- | --- |"]
    for row in timeline[:limit]:
        lines.append("| %s | %s | %s | %s#%s @%s |" % (
            _md_cell(util.fmt_ts(row.get("ts"), "%m-%d %H:%M") or "未知"),
            _md_cell(row["label"]),
            _md_cell(util.clip(row.get("text") or "", 90)),
            _md_cell(row["label"]),
            row["floor"],
            _md_cell(row.get("user") or "匿名")))
    return "\n".join(lines) + "\n"


def _story_one_liner_text(story: dict, stats: dict) -> str:
    threads = story.get("threads") or []
    title = _md_cell((threads[0].get("title") if threads else None) or story.get("title") or "多贴事件")
    return "「%s」——围绕这件事有 %d 个帖子、%d 楼、%d 人参与，跨度 %s。" % (
        title, len(threads), stats.get("floors") or 0, stats.get("participants") or 0,
        util.human_span(stats.get("span") or 0))


def _ensure_story_analysis(pack: dict, story: dict) -> List[dict]:
    """惰性计算各贴规则分析，仅在走本地报告或模型失败兜底时触发。"""
    if "thread_analysis" not in pack:
        labels = pack.get("labels") or {}
        raw_floors = pack.get("raw_floors") or pack.get("floors") or {}
        pack["thread_analysis"] = [
            {"label": labels[int(t["tid"])],
             "analysis": analyze(raw_floors.get(int(t["tid"])) or [])}
            for t in (story.get("threads") or [])
            if int(t["tid"]) in labels
        ]
    return pack["thread_analysis"]


def _story_conflicts_text(pack: dict, story: Optional[dict] = None) -> str:
    analyses = (pack.get("thread_analysis")
                if "thread_analysis" in pack
                else (_ensure_story_analysis(pack, story) if story else []))
    lines = []
    for thread in analyses:
        label = thread["label"]
        for floor in thread["analysis"]["conflicts"][:2]:
            lines.append("- **%s#%s @%s**：%s" % (
                label, floor.get("floor"), _md_cell(floor.get("user_name") or "匿名"),
                _quote(floor, 90)))
    return "\n".join(lines) + "\n" if lines else "_没有明显的对线楼层。_\n"


def _story_evidence_text(pack: dict, story: Optional[dict] = None) -> str:
    analyses = (pack.get("thread_analysis")
                if "thread_analysis" in pack
                else (_ensure_story_analysis(pack, story) if story else []))
    lines = []
    media_items = pack.get("media_items") or []
    if media_items:
        lines.append("**图片证据**：%d 张已识别（详见上表）；OCR 与文字对不上的地方需要人工复核。"
                     % len(media_items))
    for thread in analyses:
        label = thread["label"]
        for floor in thread["analysis"]["hedged"][:2]:
            lines.append("- %s#%s 单方说法：%s" % (
                label, floor.get("floor"), _quote(floor, 90)))
    return "\n".join(lines) + "\n" if lines else "_材料不足以判定证据强弱。_\n"


def offline_story_report(mode: str, story: dict, pack: dict, stats: dict,
                         timeline: List[dict], neutral: bool = False, extra_note: str = "") -> str:
    if neutral:
        floors = pack.get("raw_floors") or pack["floors"]
        groups = [(label, floors.get(tid) or []) for tid, label in pack["labels"].items()]
        return _neutral_report(mode, story.get("title") or "多贴事件", stats, groups,
                               extra_note, story, pack.get("media_items"))
    _ensure_story_analysis(pack, story)
    engine = "本地规则引擎（多贴合并）"
    head = ("# 🍉 %s · 事件：%s\n\n"
            "> 合并 %d 贴 ｜ %d 楼 / %d 人 ｜ 跨度 %s ｜ %s\n"
            "> 引擎：%s · 生成于 %s\n\n" % (
                prompts.MODES.get(mode, prompts.MODES["daily"])["name"],
                _md_cell(story.get("title") or "多贴事件"),
                len(story.get("threads") or []),
                stats.get("floors") or 0, stats.get("participants") or 0,
                util.human_span(stats.get("span") or 0),
                _md_cell(story.get("forum") or "贴吧"),
                engine, util.fmt_ts(time.time(), "%Y-%m-%d %H:%M")))
    head += _local_options(False, extra_note)

    if mode == "quick":
        body = [
            "**1. 一句话概括**：%s" % _story_one_liner_text(story, stats),
            "**2. 时间线（简版）**",
        ]
        for row in timeline[:5]:
            body.append("- %s · %s（%s#%s）" % (
                util.fmt_ts(row.get("ts"), "%m-%d %H:%M") or "未知",
                util.clip(row.get("text") or "", 70), row["label"], row["floor"]))
        body.extend([
            "**3. 谁对谁、吵什么**：%d 贴、%d 楼，详见多贴时间线。" % (
                len(story.get("threads") or []), stats.get("floors") or 0),
            "**4. 站队情况**：本地规则不做比例推断，按各贴正文人工判断。",
            "**5. 反转或神回复**：见「图片证据」与「争议焦点」。",
            "",
            "> %s" % VERDICTS[util.stable_hash(story.get("id") or "", len(VERDICTS))],
        ])
        return head + "\n".join(body) + "\n"

    parts = [head]
    if mode == "structured":
        parts.append("**【一句话总结】**\n%s\n" % _story_one_liner_text(story, stats))
        parts.append("**【时间线】**\n%s" % _story_timeline_table(timeline))
        parts.append("**【关键人物与立场】**\n%s" % _story_roles_table(story))
        parts.append("**【核心争议点】**\n%s" % _story_conflicts_text(pack, story))
        parts.append("**【网友阵营分布】**\n_本地规则不做比例推断；见各贴阵营表。_\n")
        parts.append("**【证据强弱与待核实】**\n%s" % _story_evidence_text(pack, story))
        parts.append("**【一句话锐评】**\n> %s\n" % VERDICTS[
            util.stable_hash(story.get("id") or "", len(VERDICTS))])
        return "\n".join(parts)

    if mode == "review":
        parts.append("## 多贴时间线全景图\n")
        parts.append("时间范围：%s → %s（跨度 %s，共 %d 贴）\n" % (
            util.fmt_ts(stats.get("first_ts"), "%Y-%m-%d %H:%M") or "未知",
            util.fmt_ts(stats.get("last_ts"), "%Y-%m-%d %H:%M") or "未知",
            util.human_span(stats.get("span") or 0),
            len(story.get("threads") or [])))
        parts.append(_story_timeline_table(timeline, limit=24))
        parts.append("## 多维信息汇总\n")
        parts.append("### 1. 各贴角色与概览\n%s" % _story_roles_table(story))
        parts.append("### 2. 图片证据核验\n%s" % _story_media_table(pack.get("media_items") or [], limit=12))
        parts.append("### 3. 冲突与对线摘录\n%s" % _story_conflicts_text(pack, story))
        parts.append("## 争议焦点与事实核查\n%s" % _story_evidence_text(pack, story))
        parts.append("## 当前状态 + 待观察点\n")
        last_ts = stats.get("last_ts") or 0
        parts.append("- 最新进展停在 %s（%s）。" % (
            util.fmt_ts(last_ts, "%m-%d %H:%M") or "未知", util.human_ago(last_ts) or "未知"))
        parts.append("- 待观察：是否出现新回应贴、当事人是否补充截图或第三方佐证、关键争议能否落地。")
        parts.append("- 数据缺口：多贴合并基于内容与参与者关联，贴吧吞楼可能导致部分线索缺失。\n")
        parts.append("> %s\n" % VERDICTS[
            util.stable_hash(story.get("id") or "", len(VERDICTS))])
        return "\n".join(parts)

    parts.append("## 一句话吃瓜\n%s\n" % _story_one_liner_text(story, stats))
    parts.append("## 多贴时间线\n%s" % _story_timeline_table(timeline))
    parts.append("## 各方角色\n%s" % _story_roles_table(story))
    parts.append("## 图片证据\n%s" % _story_media_table(pack.get("media_items") or []))
    parts.append("## 争议焦点\n%s" % _story_conflicts_text(pack, story))
    parts.append("## 证据强弱\n%s" % _story_evidence_text(pack, story))
    parts.append("## 一句话锐评\n> %s\n" % VERDICTS[
        util.stable_hash(story.get("id") or "", len(VERDICTS))])
    return "\n".join(parts)


def generate_story(db, story_id: str, mode: str = "daily", provider: str = "auto",
                   neutral: bool = False, extra_note: str = "", progress=None) -> dict:
    story = db.get_story(story_id)
    if not story:
        raise ValueError("事件不存在")
    mode = prompts.resolve_mode(mode)
    mode_cfg = prompts.MODES[mode]
    story_threads = story.get("threads") or []
    pack = _story_pack(db, story, total_budget=mode_cfg["budget"])
    stats = linker.story_stats(
        db, story_id, story=story, raw_floors_by_tid=pack["raw_floors"]
    )
    timeline = linker.story_timeline(
        db, story_id, limit=80, story=story, raw_floors_by_tid=pack["raw_floors"]
    )
    labels = pack["labels"]
    pack["media_items"] = _story_media_rows(
        db, story, labels, raw_media_by_tid=pack["raw_media"]
    )

    cfg = llm.resolve(db)
    llm_ready = llm.public_status(cfg, llm.cli_available(cfg.get("command")))["configured"]
    has_material = bool(story_threads) and (stats.get("floors") or 0) > 0
    use_llm = provider not in ("local", "offline") and llm_ready and has_material
    llm_meta, error, engine = {}, "", "本地规则引擎"
    secret_list = [cfg.get("api_key") or ""]
    started = time.time()
    if use_llm:
        prompt = prompts.build_story_prompt(mode, story, story_threads,
                                            pack["floors"], pack["media"],
                                            pack["stats"], neutral, extra_note)
        if progress:
            progress("多贴材料 %d 字，呼叫模型…" % prompt["chars"])
        try:
            text, llm_meta = llm.chat(cfg, prompt["system"], prompt["user"])
            markdown = _strip_wrapper(text) + "\n\n---\n\n_按预算节选 %d/%d 贴 ｜ 模型：%s_" % (
                prompt["threads_included"], len(story_threads), llm_meta.get("model") or cfg.get("model"))
            engine = "大模型：%s" % (llm_meta.get("model") or cfg.get("model"))
        except Exception as exc:
            error = util.scrub_secrets(str(exc), secret_list) or "模型调用失败"
            engine = "本地兜底（模型失败）"
            if progress:
                progress("模型失败，已切本地：%s" % util.clip(error, 80))
    elif not has_material:
        error = "事件暂无可用楼层，使用本地规则引擎"
    elif provider not in ("local", "offline"):
        error = "未配置模型，使用本地规则引擎"

    used_llm = bool(use_llm and not error)
    if not used_llm:
        markdown = offline_story_report(mode, story, pack, stats, timeline,
                                        neutral=neutral, extra_note=extra_note)
        if use_llm:
            markdown += "\n\n> ⚠️ 模型调用失败，已退回本地规则报告：%s\n" % util.clip(error, 160)
    report = {
        "tid": 0, "story_id": story_id, "scope": "story", "mode": mode,
        "provider": "llm" if used_llm else "local",
        "model": (llm_meta.get("model") or cfg.get("model") or "大模型") if used_llm else "规则引擎",
        "title": "事件 · %s" % (story.get("title") or "多贴事件"),
        "markdown": markdown,
        "meta": {
            "engine": engine,
            **_report_settings(mode, neutral, extra_note, used_llm),
            "threads": len(story_threads), "floors": stats.get("floors") or 0,
            "participants": stats.get("participants") or 0,
            "span": stats.get("span") or 0,
            "chars": len(markdown), "seconds": round(time.time() - started, 1),
            "error": error, "thread_title": story.get("title"),
            "forum": story.get("forum"), "author": "",
            "first_tid": (story_threads[0]["tid"] if story_threads else 0),
            "media": len(pack["media_items"]),
        },
    }
    report["id"] = db.save_report(report)
    return report
