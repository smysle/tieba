#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""贴吧创意工坊后端工具：空白代码生成、每日运势/节日倒计时、批量头像拼图解析（零第三方依赖）。"""
from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple, Union

from . import ToolboxError

_MAX_COLLAGE_INPUT_CHARS = 4096
_MAX_COLLAGE_RAW_ITEMS = 200

TZ_CN = timezone(timedelta(hours=8))

LUNAR_NEW_YEAR_DATES: Dict[int, Tuple[int, int]] = {
    2025: (1, 29),
    2026: (2, 17),
    2027: (2, 6),
    2028: (1, 26),
    2029: (2, 13),
    2030: (2, 3),
    2031: (1, 23),
    2032: (2, 11),
    2033: (1, 31),
    2034: (2, 19),
    2035: (2, 8),
}

_CHINESE_ANIMALS: Tuple[str, ...] = (
    "猴", "鸡", "狗", "猪", "鼠", "牛", "虎", "兔", "龙", "蛇", "马", "羊",
)

_WEEKDAY_CN: Tuple[str, ...] = (
    "星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日",
)

ZODIAC_SIGNS: Tuple[dict, ...] = (
    {"key": "aries", "name": "白羊座", "symbol": "♈", "date_range": "03.21 - 04.19", "start": (3, 21), "end": (4, 19)},
    {"key": "taurus", "name": "金牛座", "symbol": "♉", "date_range": "04.20 - 05.20", "start": (4, 20), "end": (5, 20)},
    {"key": "gemini", "name": "双子座", "symbol": "♊", "date_range": "05.21 - 06.21", "start": (5, 21), "end": (6, 21)},
    {"key": "cancer", "name": "巨蟹座", "symbol": "♋", "date_range": "06.22 - 07.22", "start": (6, 22), "end": (7, 22)},
    {"key": "leo", "name": "狮子座", "symbol": "♌", "date_range": "07.23 - 08.22", "start": (7, 23), "end": (8, 22)},
    {"key": "virgo", "name": "处女座", "symbol": "♍", "date_range": "08.23 - 09.22", "start": (8, 23), "end": (9, 22)},
    {"key": "libra", "name": "天秤座", "symbol": "♎", "date_range": "09.23 - 10.23", "start": (9, 23), "end": (10, 23)},
    {"key": "scorpio", "name": "天蝎座", "symbol": "♏", "date_range": "10.24 - 11.22", "start": (10, 24), "end": (11, 22)},
    {"key": "sagittarius", "name": "射手座", "symbol": "♐", "date_range": "11.23 - 12.21", "start": (11, 23), "end": (12, 21)},
    {"key": "capricorn", "name": "摩羯座", "symbol": "♑", "date_range": "12.22 - 01.19", "start": (12, 22), "end": (1, 19)},
    {"key": "aquarius", "name": "水瓶座", "symbol": "♒", "date_range": "01.20 - 02.18", "start": (1, 20), "end": (2, 18)},
    {"key": "pisces", "name": "双鱼座", "symbol": "♓", "date_range": "02.19 - 03.20", "start": (2, 19), "end": (3, 20)},
)

_YI_POOL: Tuple[str, ...] = (
    "签到水经验 · 偶遇神评",
    "理性吃瓜 · 存档精品贴",
    "整理收藏夹 · 翻旧帖怀旧",
    "参与吧内抽奖 · 分享梗图",
    "早睡早起 · 摸鱼读长帖",
    "结交同好 · 友善盖楼",
    "备份重要帖 · 清理关注列表",
    "发原创干货 · 收获点赞",
    "静心刷热榜 · 记录灵感",
    "换张新头像 · 刷新好心情",
    "回复老吧友 · 续写神楼",
    "晒出日常 · 轻松互动",
)

_JI_POOL: Tuple[str, ...] = (
    "冲动对线 · 熬夜刷屏",
    "轻信截图 · 跟风带节奏",
    "挖陈年坟贴 · 反复刷楼",
    "泄露隐私 · 随意点陌生链接",
    "情绪上头 · 盲目站队",
    "连发广告 · 刷屏水回复",
    "拖延正事 · 过度刷手机",
    "断章取义 · 急于下结论",
    "乱填 Cookie · 忽视账号安全",
    "杠精附体 · 较真小事",
    "半夜吃宵夜 · 久坐不动",
    "未核实消息就转发",
)

_LUCKY_COLORS: Tuple[str, ...] = (
    "霁青蓝",
    "松烟墨",
    "暖杏黄",
    "薄荷绿",
    "琥珀橙",
    "樱花粉",
    "雾霭紫",
    "象牙白",
    "朱砂红",
    "月光银",
    "湖水青",
    "焦糖棕",
)

_SUMMARY_HIGH: Tuple[str, ...] = (
    "今日气场全开，灵感与人气同步走高，发帖互动容易收获意外好评与神回复。",
    "运势处于高光区间，无论是逛吧吃瓜还是推进手头计划，都能顺水推舟、事半功倍。",
    "贵人运与表达欲并旺，适合主动分享干货或参与互动活动，好运正在向你靠拢。",
    "整体状态清朗通透，容易刷到宝藏内容或遇到投缘同好，保持从容节奏即可。",
)

_SUMMARY_MID: Tuple[str, ...] = (
    "今日运势稳中有升，按部就班处理日常事务最为顺手，闲暇逛吧也能收获轻松笑点。",
    "节奏平和舒展，适合整理资料、复盘细节或和老友闲聊，不必急于求成。",
    "直觉敏锐度在线，遇到热闹话题不妨先观望两分钟，冷静判断会让你更有收获。",
    "小确幸藏在细节里，适度放松心态、少些内耗，下午至晚间状态会更佳。",
)

_SUMMARY_STEADY: Tuple[str, ...] = (
    "今日宜稳字当头，远离无意义争执，把精力留给真正值得投入的事情与兴趣。",
    "节奏略偏慢热，适合低调度过、蓄力充电，刷帖保持佛系心态就能避开大半烦恼。",
    "容易受外界杂音干扰，遇到情绪化讨论及时划走，早点休息会明显提振明天状态。",
    "平淡中也藏着转机，先完成一件明确的小事，你会很快找回掌控感。",
)

_SPLIT_NAMES_RE = re.compile(r"[\s,，、;；]+")
_ZERO_WIDTH_CATS = frozenset({"Mn", "Me", "Cf", "Cc", "Cs"})


def _char_display_width(ch: str) -> int:
    if unicodedata.category(ch) in _ZERO_WIDTH_CATS:
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def _display_width(text: str) -> int:
    return sum(_char_display_width(ch) for ch in text)


def generate_blank_code(text: str, mode: str = "fe00") -> dict:
    """生成贴吧空白/隐形变体代码，并计算显示宽度与 Unicode 码点。"""
    if text is None:
        raw = ""
    elif isinstance(text, str):
        raw = text
    else:
        raise ToolboxError("输入文本必须是字符串", status_code=400, code="invalid_input")

    if mode is None:
        norm_mode = "fe00"
    elif isinstance(mode, str):
        norm_mode = (mode.strip().lower() or "fe00")
    else:
        raise ToolboxError("mode 必须是字符串", status_code=400, code="invalid_mode")
    if norm_mode not in ("fe00", "zwj", "wj", "blank"):
        raise ToolboxError(
            "不支持的模式：%s（仅支持 fe00 / zwj / wj / blank）" % mode,
            status_code=400,
            code="invalid_mode",
        )

    if len(raw) > 80:
        raise ToolboxError("输入文本过长（最多 80 个字符）", status_code=400, code="text_too_long")

    if norm_mode != "blank" and not raw.strip():
        raise ToolboxError("请输入非空文本内容", status_code=400, code="empty_text")

    cleaned = raw.strip() if norm_mode != "blank" else raw

    if norm_mode == "fe00":
        output = "\uFE00" + cleaned
        hint = "已置入隐形变体前缀 (U+FE00)，可用于贴吧 ID / 文本占位"
    elif norm_mode == "zwj":
        output = "\u200D".join(cleaned) if len(cleaned) > 1 else ("\u200D" + cleaned)
        hint = "已嵌入零宽连接符 (U+200D)"
    elif norm_mode == "wj":
        output = "\u2060" + cleaned
        hint = "已置入零宽不换行符 (U+2060)"
    else:  # blank
        repeat = max(1, min(8, len(raw) or 2))
        output = "\uFE00\u2060" * repeat
        hint = "纯隐形空白代码，可直接复制粘贴"

    return {
        "input": cleaned,
        "mode": norm_mode,
        "output": output,
        "display_width": _display_width(output),
        "char_count": len(output),
        "codepoints": ["U+%04X" % ord(c) for c in output],
        "hint": hint,
    }


def _infer_zodiac(month: int, day: int) -> dict:
    md = (month, day)
    for item in ZODIAC_SIGNS:
        start, end = item["start"], item["end"]
        if start <= end:
            if start <= md <= end:
                return item
        else:
            if md >= start or md <= end:
                return item
    return ZODIAC_SIGNS[0]


def _resolve_zodiac(zodiac: str, now_dt: datetime) -> dict:
    raw = str(zodiac or "").strip().lower()
    if raw:
        for item in ZODIAC_SIGNS:
            if raw == item["key"] or raw == item["name"] or raw + "座" == item["name"]:
                return item
    return _infer_zodiac(now_dt.month, now_dt.day)


def _countdown_obj(now_dt: datetime, target_dt: datetime, label: str, noun: str) -> dict:
    delta_sec = max(0, int((target_dt - now_dt).total_seconds()))
    days = delta_sec // 86400
    hours = (delta_sec % 86400) // 3600
    minutes = (delta_sec % 3600) // 60
    if days == 0 and hours == 0:
        tagline = "距离%s不到 1 小时，倒计时开始！" % noun
    elif days == 0:
        tagline = "距离%s仅剩 %d 小时 %d 分！" % (noun, hours, minutes)
    elif days <= 7:
        tagline = "距离%s只剩 %d 天，准备迎接新气象！" % (noun, days)
    else:
        tagline = "距离%s还有 %d 天 %d 小时" % (noun, days, hours)
    return {
        "target_iso": target_dt.isoformat(),
        "days": days,
        "hours": hours,
        "minutes": minutes,
        "label": label,
        "tagline": tagline,
    }


def _next_spring_festival(now_dt: datetime) -> datetime:
    for year in sorted(LUNAR_NEW_YEAR_DATES):
        month, day = LUNAR_NEW_YEAR_DATES[year]
        candidate = datetime(year, month, day, 0, 0, 0, tzinfo=TZ_CN)
        if candidate > now_dt:
            return candidate
    return datetime(now_dt.year + 1, 2, 1, 0, 0, 0, tzinfo=TZ_CN)


def daily_widget(zodiac: str = "", now_ts: Optional[int] = None) -> dict:
    """本地零外网请求：计算东八区元旦/春节倒计时与确定性 12 星座每日运势。"""
    if now_ts is None:
        now_dt = datetime.now(TZ_CN)
    elif isinstance(now_ts, bool):
        raise ToolboxError("无效的时间戳参数：不能为布尔值", status_code=400, code="invalid_timestamp")
    else:
        try:
            ts_val = float(now_ts)
            if not math.isfinite(ts_val):
                raise ValueError("non-finite timestamp")
            now_dt = datetime.fromtimestamp(ts_val, TZ_CN)
        except (TypeError, ValueError, OSError, OverflowError) as exc:
            raise ToolboxError("无效的时间戳参数：%s" % exc, status_code=400, code="invalid_timestamp")

    ny_target = datetime(now_dt.year + 1, 1, 1, 0, 0, 0, tzinfo=TZ_CN)
    sf_target = _next_spring_festival(now_dt)
    sf_animal = _CHINESE_ANIMALS[sf_target.year % 12]

    new_year = _countdown_obj(
        now_dt, ny_target, "%d 元旦" % ny_target.year, "%d 年元旦" % ny_target.year
    )
    spring_festival = _countdown_obj(
        now_dt,
        sf_target,
        "%d %s年春节" % (sf_target.year, sf_animal),
        "%d %s年春节" % (sf_target.year, sf_animal),
    )

    sign_info = _resolve_zodiac(zodiac, now_dt)
    date_str = now_dt.strftime("%Y-%m-%d")
    digest = hashlib.sha256(("%s:%s" % (date_str, sign_info["key"])).encode("utf-8")).digest()

    score = 66 + (int.from_bytes(digest[0:2], "big") % 34)  # 66..99 inclusive
    yi = _YI_POOL[int.from_bytes(digest[2:4], "big") % len(_YI_POOL)]
    ji = _JI_POOL[int.from_bytes(digest[4:6], "big") % len(_JI_POOL)]
    lucky_color = _LUCKY_COLORS[int.from_bytes(digest[6:8], "big") % len(_LUCKY_COLORS)]
    lucky_number = 1 + (digest[8] % 9)

    if score >= 90:
        summary_pool = _SUMMARY_HIGH
    elif score >= 80:
        summary_pool = _SUMMARY_MID
    else:
        summary_pool = _SUMMARY_STEADY
    summary = summary_pool[int.from_bytes(digest[9:11], "big") % len(summary_pool)]

    all_signs = [
        {
            "key": item["key"],
            "name": item["name"],
            "symbol": item["symbol"],
            "date_range": item["date_range"],
        }
        for item in ZODIAC_SIGNS
    ]

    horoscope = {
        "sign": sign_info["key"],
        "name": sign_info["name"],
        "symbol": sign_info["symbol"],
        "date_range": sign_info["date_range"],
        "date": date_str,
        "score": score,
        "yi": yi,
        "ji": ji,
        "lucky_color": lucky_color,
        "lucky_number": lucky_number,
        "summary": summary,
        "all_signs": list(all_signs),
    }

    return {
        "now_iso": now_dt.isoformat(),
        "date": date_str,
        "weekday": _WEEKDAY_CN[now_dt.weekday()],
        "new_year": new_year,
        "spring_festival": spring_festival,
        "horoscope": horoscope,
    }


def _extract_names(names: Union[str, Sequence[str], None]) -> List[str]:
    if names is None:
        return []
    raw_chunks: List[str] = []
    total_chars = 0
    if isinstance(names, str):
        if len(names) > _MAX_COLLAGE_INPUT_CHARS:
            raise ToolboxError(
                "输入内容过长（最多 %d 个字符）" % _MAX_COLLAGE_INPUT_CHARS,
                status_code=400,
                code="input_too_long",
            )
        raw_chunks.append(names)
    elif isinstance(names, (list, tuple)):
        if len(names) > _MAX_COLLAGE_RAW_ITEMS:
            raise ToolboxError(
                "输入列表过长（最多 %d 项）" % _MAX_COLLAGE_RAW_ITEMS,
                status_code=400,
                code="input_too_long",
            )
        for item in names:
            if not isinstance(item, str):
                raise ToolboxError("names 列表元素必须是字符串", status_code=400, code="invalid_names")
            total_chars += len(item)
            if total_chars > _MAX_COLLAGE_INPUT_CHARS:
                raise ToolboxError(
                    "输入内容过长（最多 %d 个字符）" % _MAX_COLLAGE_INPUT_CHARS,
                    status_code=400,
                    code="input_too_long",
                )
            raw_chunks.append(item)
    else:
        raise ToolboxError("names 必须是用户名列表或字符串", status_code=400, code="invalid_names")

    unique: List[str] = []
    seen: set = set()
    for chunk in raw_chunks:
        for tok in _SPLIT_NAMES_RE.split(chunk.strip()):
            name = tok.strip()
            if not name or name in seen:
                continue
            seen.add(name)
            unique.append(name)
    return unique


def resolve_collage_batch(
    profile_svc,
    names: Union[str, Sequence[str]],
    max_items: int = 16,
) -> dict:
    """批量解析贴吧用户名资料用于头像拼图；去重、硬上限 16 个、单条失败不中断批次。"""
    if isinstance(max_items, bool):
        cap = 16
    else:
        try:
            cap = max(1, min(16, int(max_items)))
        except (TypeError, ValueError):
            cap = 16
    unique_names = _extract_names(names)
    total_requested = len(unique_names)
    selected = unique_names[:cap]
    truncated = max(0, total_requested - len(selected))
    bind = getattr(type(profile_svc), "bind_username_lookup", None)
    lookup = bind(profile_svc) if selected and callable(bind) else None

    def _lookup_one(name: str) -> Tuple[Optional[dict], Optional[dict]]:
        try:
            result = lookup(name) if lookup is not None else profile_svc.lookup(name, "username")
            return result, None
        except ToolboxError as exc:
            return None, {"name": name, "error": exc.message}

    if len(selected) <= 1:
        outcomes = [_lookup_one(name) for name in selected]
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(selected)), thread_name_prefix="collage") as pool:
            outcomes = list(pool.map(_lookup_one, selected))

    items: List[dict] = []
    errors: List[dict] = []
    for prof, err in outcomes:
        if prof is not None:
            items.append(prof)
        elif err is not None:
            errors.append(err)

    return {
        "items": items,
        "errors": errors,
        "truncated": truncated,
        "total_requested": total_requested,
    }


__all__ = [
    "LUNAR_NEW_YEAR_DATES",
    "TZ_CN",
    "ZODIAC_SIGNS",
    "daily_widget",
    "generate_blank_code",
    "resolve_collage_batch",
]
