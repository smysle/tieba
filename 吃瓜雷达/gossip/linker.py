#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多贴合并：把「主贴 / 回应 / 反转」串成同一个事件。

打分 = 参与者重合 + 时间邻近 + 共同词（IDF 加权）+ 互链 + 文本相似；
同吧且共享特征词额外加权，阈值默认 0.55。
"""
from __future__ import annotations

import hashlib
import math
import re
from typing import Dict, Iterable, List, Optional, Set, Tuple

from . import util

STOP = set("""的 了 是 我 你 他 她 它 我们 你们 他们 在 就 都 也 和 与 这 那 有 没 不
一个 什么 怎么 为什么 因为 所以 但是 如果 已经 还是 就是 不是 可以 自己 现在 真的
楼主 回复 图片 帖子 贴吧 吧友 大家 感觉 觉得 知道 时候 一样 这样 那样 东西 事情
""".split())

REF_RE = re.compile(r"(?:tieba\.baidu\.com/p/|/p/|tid=|kz=)(\d{5,})")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fa5]{2,}")
_ASCII_TOK_RE = re.compile(r"[a-z0-9]{2,}")
_EDGE_PARTICLES = frozenset("的了")

MAX_CLUSTER_SIZE = 12


def _tokens(text: str) -> Set[str]:
    text = (text or "").lower()
    out: Set[str] = set()
    for tok in _ASCII_TOK_RE.findall(text):
        if tok not in STOP:
            out.add(tok)
    for run in _CJK_RUN_RE.findall(text):
        n = len(run)
        for size in (2, 3):
            if n < size:
                continue
            for idx in range(n - size + 1):
                gram = run[idx:idx + size]
                if gram in STOP:
                    continue
                if gram[0] in _EDGE_PARTICLES or gram[-1] in _EDGE_PARTICLES:
                    continue
                out.add(gram)
    return out


def _compute_token_weights(feats: List[dict]) -> Dict[str, float]:
    """按语料文档频率计算平滑 IDF 权重，抑制高频泛词导致的误合并。"""
    n = len(feats)
    if n <= 2:
        return {}
    df: Dict[str, int] = {}
    for feat in feats:
        for tok in feat["tokens"]:
            df[tok] = df.get(tok, 0) + 1
    weights: Dict[str, float] = {}
    if n == 3:
        for tok, freq in df.items():
            weights[tok] = 1.0 if freq <= 2 else 0.25
        return weights
    denom = math.log(n / 2.0)
    for tok, freq in df.items():
        if freq <= 2:
            weights[tok] = 1.0
        elif freq >= n:
            weights[tok] = 0.02
        else:
            raw = math.log(float(n) / float(freq)) / denom
            weights[tok] = min(1.0, max(0.02, raw))
    return weights


def thread_features(db, tid: int) -> Optional[dict]:
    thread = db.get_thread(tid)
    if not thread:
        return None
    floors = db.list_floor_rows(tid, include_subs=False)
    if not floors:
        return None
    participants: Set[str] = set()
    op_text: List[str] = []
    text_all: List[str] = []
    for floor in floors:
        if floor.get("user_id"):
            participants.add("u%d" % util.safe_int(floor["user_id"], 0))
        elif floor.get("user_name"):
            participants.add("n" + str(floor["user_name"]).strip())
        content = floor.get("content") or ""
        if len(text_all) < 80:
            text_all.append(content)
        if (floor.get("floor") == 1 or floor.get("is_op")) and len(op_text) < 3:
            op_text.append(content)
    title = thread.get("title") or ""
    tokens = _tokens(title) | _tokens("\n".join(op_text))
    refs = {int(m) for m in REF_RE.findall("\n".join(text_all))}
    refs.discard(int(tid))
    times = [util.safe_int(f.get("ts"), 0) for f in floors if util.safe_int(f.get("ts"), 0) > 0]
    first_ts = min(times) if times else max(0, util.safe_int(thread.get("create_ts"), 0))
    return {
        "tid": int(tid),
        "title": title,
        "forum": thread.get("forum") or "",
        "author": thread.get("author") or "",
        "author_id": util.safe_int(thread.get("author_id"), 0),
        "participants": participants,
        "tokens": tokens,
        "refs": refs,
        "create_ts": first_ts,
        "last_ts": max(times) if times else 0,
        "floors": len(floors),
        "reply_num": util.safe_int(thread.get("reply_num"), 0),
    }


def pair_score(a: dict, b: dict,
               token_weights: Optional[Dict[str, float]] = None) -> Tuple[float, dict]:
    pa, pb = a["participants"], b["participants"]
    inter = len(pa & pb)
    denom = max(1, min(len(pa), len(pb)))
    p_score = min(1.0, inter / denom * 2.0)

    ts_a = util.safe_int(a.get("create_ts"), 0)
    ts_b = util.safe_int(b.get("create_ts"), 0)
    if ts_a > 0 and ts_b > 0:
        delta = abs(ts_a - ts_b)
        t_score = math.exp(-delta / (72 * 3600.0)) if delta else 1.0
    else:
        t_score = 0.0

    ta, tb = a["tokens"], b["tokens"]
    shared = ta & tb
    weights = token_weights or {}
    shared_weight = sum(weights.get(tok, 1.0) for tok in shared)
    e_score = min(1.0, shared_weight / 3.0)

    link = 0.0
    if int(b["tid"]) in a["refs"] or int(a["tid"]) in b["refs"]:
        link = 1.0

    union = ta | tb
    union_weight = sum(weights.get(tok, 1.0) for tok in union) if union else 0.0
    text_score = (shared_weight / union_weight) if union_weight > 0.0 else 0.0

    score = 0.30 * p_score + 0.25 * t_score + 0.20 * e_score + 0.15 * link + 0.10 * text_score
    same_forum = bool(a["forum"]) and a["forum"] == b["forum"]
    if same_forum:
        score += 0.05
    if same_forum and len(shared) >= 2 and shared_weight >= 1.2:
        score += 0.18
    return min(1.0, score), {
        "participants": round(p_score, 3), "time": round(t_score, 3),
        "entities": round(e_score, 3), "link": link,
        "text": round(text_score, 3), "shared": sorted(shared)[:8],
        "same_forum": same_forum,
    }


class _UF:
    def __init__(self, items: Iterable[int]) -> None:
        self.parent = {x: x for x in items}
        self.members: Dict[int, List[int]] = {x: [x] for x in items}

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if len(self.members[ra]) < len(self.members[rb]):
            ra, rb = rb, ra
        self.parent[rb] = ra
        self.members[ra].extend(self.members.pop(rb))


def _can_merge_clusters(
    c1: List[int],
    c2: List[int],
    adj: Dict[int, Dict[int, float]],
    is_direct_link: bool,
) -> bool:
    """防止单链滚雪球：限制簇规模并校验跨簇边比例与内部边密度。"""
    merged_size = len(c1) + len(c2)
    if merged_size > MAX_CLUSTER_SIZE:
        return False
    if merged_size <= 2:
        return True
    if is_direct_link:
        return True
    c2_set = set(c2)
    cross_edges = sum(1 for u in c1 for v in adj[u] if v in c2_set)
    cross_ratio = cross_edges / float(len(c1) * len(c2))
    if cross_ratio < 0.5:
        return False
    combined = set(c1) | c2_set
    internal_edges = sum(
        1 for u in combined for v in adj[u] if v in combined and u < v
    )
    possible = merged_size * (merged_size - 1) / 2.0
    return (internal_edges / possible) >= 0.55


def build_stories(db, tids: Optional[List[int]] = None, threshold: float = 0.55,
                  min_threads: int = 2) -> List[dict]:
    scoped_tids: Optional[List[int]] = None
    if tids is not None:
        seen_tids: Set[int] = set()
        deduped: List[int] = []
        for raw_tid in tids:
            t_int = util.safe_sqlite_int(raw_tid, 0)
            if t_int <= 0 or isinstance(raw_tid, (bool, float)):
                raise ValueError("tids 必须只包含有效的正整数帖子 ID")
            if t_int not in seen_tids:
                seen_tids.add(t_int)
                deduped.append(t_int)
        if not deduped:
            return []
        scoped_tids = deduped
        target_tids = deduped
    else:
        target_tids = [int(t["tid"]) for t in db.list_threads()]

    feats = [f for f in (thread_features(db, tid) for tid in target_tids) if f]
    if len(feats) < min_threads:
        db.replace_auto_stories([], scoped_tids=scoped_tids)
        return []

    token_weights = _compute_token_weights(feats)
    adj: Dict[int, Dict[int, float]] = {f["tid"]: {} for f in feats}
    qual_edges: List[Tuple[float, bool, int, int]] = []
    for i in range(len(feats)):
        for j in range(i + 1, len(feats)):
            score, detail = pair_score(feats[i], feats[j], token_weights=token_weights)
            if score >= threshold:
                ta, tb = feats[i]["tid"], feats[j]["tid"]
                adj[ta][tb] = score
                adj[tb][ta] = score
                qual_edges.append((score, bool(detail.get("link")), ta, tb))

    qual_edges.sort(key=lambda item: (-item[0], item[2], item[3]))
    uf = _UF([f["tid"] for f in feats])
    for _score, is_link, ta, tb in qual_edges:
        ra, rb = uf.find(ta), uf.find(tb)
        if ra == rb:
            continue
        if _can_merge_clusters(uf.members[ra], uf.members[rb], adj, is_link):
            uf.union(ra, rb)

    feat_by_tid = {f["tid"]: f for f in feats}
    groups: Dict[int, List[dict]] = {}
    for root, members in uf.members.items():
        groups[root] = [feat_by_tid[tid] for tid in members]

    items: List[Tuple[dict, List[dict]]] = []
    for group in groups.values():
        if len(group) < min_threads:
            continue
        group.sort(key=lambda f: (f["create_ts"] <= 0, f["create_ts"] or 0, f["tid"]))
        ids = sorted(int(f["tid"]) for f in group)
        id_set = set(ids)
        story_id = hashlib.sha1(",".join(map(str, ids)).encode()).hexdigest()[:12]
        forum = next((f["forum"] for f in group if f["forum"]), "")
        title = group[0]["title"] or "多贴事件"

        cluster_max_score = 0.0
        thread_max_scores: Dict[int, float] = {}
        for tid in ids:
            scores_in_cluster = [s for nb, s in adj[tid].items() if nb in id_set]
            best = max(scores_in_cluster) if scores_in_cluster else 0.0
            thread_max_scores[tid] = round(best, 3)
            if best > cluster_max_score:
                cluster_max_score = best

        story = {
            "id": story_id,
            "title": title,
            "forum": forum,
            "status": "auto",
            "meta": {"tids": ids, "threads": len(group),
                     "score": round(cluster_max_score, 3)},
        }
        threads = []
        op0 = group[0].get("author_id") or 0
        op0_name = (group[0].get("author") or "").strip()
        base_users = group[0]["participants"]
        for index, feat in enumerate(group):
            aid = feat.get("author_id") or 0
            aname = (feat.get("author") or "").strip()
            if index == 0:
                role = "主贴"
            elif (op0 and aid == op0) or (not op0 and op0_name and aname == op0_name):
                role = "楼主再回应"
            elif (aid and ("u%d" % aid) in base_users) or (aname and ("n" + aname) in base_users):
                role = "当事人回应"
            else:
                role = "相关帖"
            threads.append({
                "tid": feat["tid"],
                "role": role,
                "score": thread_max_scores.get(feat["tid"], 0.0),
            })
        items.append((story, threads))

    saved = db.replace_auto_stories(items, scoped_tids=scoped_tids)
    stories = []
    for story in saved:
        out = dict(story)
        out["threads"] = db.story_threads(story["id"])
        stories.append(out)
    return stories


def story_timeline(
    db,
    story_id: str,
    limit: int = 80,
    story: Optional[dict] = None,
    raw_floors_by_tid: Optional[Dict[int, List[dict]]] = None,
) -> List[dict]:
    story_obj = story if story is not None else db.get_story(story_id)
    if not story_obj:
        return []
    labels = {t["tid"]: "T%d" % (i + 1) for i, t in enumerate(story_obj["threads"])}
    rows = []
    for thread in story_obj["threads"]:
        tid = int(thread["tid"])
        label = labels[tid]
        if raw_floors_by_tid is not None and tid in raw_floors_by_tid:
            mains = [f for f in raw_floors_by_tid[tid] if not f.get("sub_id")]
        else:
            mains = db.list_floor_rows(tid, include_subs=False)
        if not mains:
            continue
        valid_ts = [util.safe_int(f.get("ts"), 0) for f in mains if util.safe_int(f.get("ts"), 0) > 0]
        first_ts = min(valid_ts) if valid_ts else max(0, util.safe_int(thread.get("create_ts"), 0))
        rows.append({
            "ts": first_ts,
            "label": label, "tid": tid, "floor": 0, "user": thread.get("author") or "",
            "text": "开贴：《%s》" % (thread.get("title") or ""),
            "kind": "thread", "is_op": True, "media": 0,
        })
        ranked = sorted(mains, key=lambda f: (-(f.get("likes") or 0),
                                              -(f.get("sub_count") or 0),
                                              f.get("floor") or 0))
        picks = mains[:2] + ranked[:6]
        seen = set()
        for floor in picks:
            key = floor.get("floor")
            if key in seen:
                continue
            seen.add(key)
            rows.append({
                "ts": util.safe_int(floor.get("ts"), 0),
                "label": label, "tid": tid, "floor": key,
                "user": floor.get("user_name") or "",
                "text": util.clip(floor.get("content") or "", 120),
                "kind": "post", "is_op": bool(floor.get("is_op")),
                "media": len(util.json_loads(floor.get("media_json"), []) or []),
            })
    rows.sort(key=lambda r: (r["ts"] == 0, r["ts"], r["tid"], r["floor"]))
    return rows[:limit]


def story_stats(
    db,
    story_id: str,
    story: Optional[dict] = None,
    raw_floors_by_tid: Optional[Dict[int, List[dict]]] = None,
) -> dict:
    story_obj = story if story is not None else db.get_story(story_id)
    if not story_obj:
        return {}
    users = set()
    floors = subs = 0
    first = last = 0
    active_threads = 0

    def _consume(item: dict) -> None:
        nonlocal floors, subs, first, last
        if item.get("sub_id"):
            subs += 1
        else:
            floors += 1
        users.add(util.participant_key(item.get("user_id"), item.get("user_name")))
        ts = util.safe_int(item.get("ts"), 0)
        if ts > 0:
            first = min(first or ts, ts)
            last = max(last, ts)

    for thread in story_obj["threads"]:
        tid = int(thread["tid"])
        active_threads += 1
        if raw_floors_by_tid is not None and tid in raw_floors_by_tid:
            for floor in raw_floors_by_tid[tid]:
                _consume(floor)
                for sub in floor.get("subs") or []:
                    _consume(sub)
        else:
            for floor in db.list_floor_rows(tid, include_subs=True):
                _consume(floor)
    return {"threads": active_threads, "floors": floors, "subs": subs,
            "participants": len(users), "first_ts": first, "last_ts": last,
            "span": (last - first) if first and last else 0}
