#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一贴吧工具箱（查档 / 工坊 / Web 抽奖公证 / 统一服务与安全边界）测试套件。"""
from __future__ import annotations

import http.client
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
RADAR_DIR = ROOT / "吃瓜雷达"
for _p in (str(ROOT), str(RADAR_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import app as radar_app          # noqa: E402
import lottery as lt             # noqa: E402
import server as unified_server  # noqa: E402
import tieba_parse as tp         # noqa: E402
from gossip import db as gdb     # noqa: E402
from gossip import util as gutil # noqa: E402
from toolbox import LotteryServiceError, ProfileError, ToolboxError, safe_confined_path  # noqa: E402
from toolbox import workshop as tb_workshop                                # noqa: E402
from toolbox.lottery_service import (                                      # noqa: E402
    LotteryService,
    mask_verify_code,
)
from toolbox.profile import ProfileService                                 # noqa: E402


_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _sample_replies(n: int = 30, tid: int = 99887766):
    rows = []
    for i in range(1, n + 1):
        rows.append({
            "floor": i,
            "user_id": 20000 + i,
            "user_name": "bar_user_%02d" % i,
            "nickname": "吧友%02d" % i,
            "portrait": "tb.1.abc%02d.xyz" % i,
            "date": "2026-12-06 00:00",
            "content": "抽我一杯瑞幸",
            "tid": tid,
            "post_id": 50000 + i,
            "src": "pc",
            "_is_op": i == 1,
        })
    return rows


def _make_fake_urlopen(cookie_sink=None):
    def fake_urlopen(req, **kwargs):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        hdrs = dict(req.header_items()) if hasattr(req, "header_items") else {}
        if cookie_sink is not None:
            cookie_sink.append((url, hdrs.get("Cookie", "")))

        if "home/get/panel" in url:
            if "%E4%B9%BE%E9%9A%86" in url:
                payload = {"no": 1130032, "error": "被屏蔽", "data": []}
            else:
                payload = {
                    "no": 0,
                    "error": "成功",
                    "data": {
                        "name": "测试吧友",
                        "show_nickname": "测试昵称",
                        "portrait": "tb.1.aabbccdd.EeFfGg12?t=1700000000",
                        "tb_age": "12.3",
                        "post_num": "1.2万",
                        "sex": "male",
                        "vipInfo": {"v_status": "3", "v_level": 5, "e_time": "1822119263", "ext_score": "268100"},
                    },
                }
            return 200, {"Content-Type": "application/json"}, json.dumps(payload, ensure_ascii=False).encode("utf-8")

        if "getUserByTiebaUid" in url:
            payload = {
                "error_code": "0",
                "user": {
                    "id": "245113693",
                    "name": "测试吧友",
                    "name_show": "测试昵称",
                    "portrait": "tb.1.aabbccdd.EeFfGg12",
                    "tieba_uid": "38426303",
                },
            }
            return 200, {"Content-Type": "application/json"}, json.dumps(payload, ensure_ascii=False).encode("utf-8")

        if "c/u/user/profile" in url:
            payload = {
                "error_code": "0",
                "user": {
                    "id": 245113693,
                    "name": "测试吧友",
                    "name_show": "测试昵称",
                    "tieba_uid": "38426303",
                    "portrait": "tb.1.aabbccdd.EeFfGg12",
                    "sex": 1,
                    "tb_age": "12.3",
                    "post_num": 12034,
                    "thread_num": 15,
                    "fans_num": 88,
                    "concern_num": 12,
                    "my_like_num": 9,
                    "intro": "热爱ID的你从未离开",
                    "ip_address": "浙江",
                    "total_agree_num": 560,
                    "vipInfo": {"v_status": 3, "v_level": 5, "e_time": 1822119263, "ext_score": 268100},
                    "user_growth": {"level_id": 9, "score": 16800, "target_score": 20000},
                    "priv_sets": {"like": 1, "post": 1, "follow": 1},
                },
            }
            return 200, {"Content-Type": "application/json"}, json.dumps(payload, ensure_ascii=False).encode("utf-8")

        if "c/u/feed/userpost" in url:
            payload = {
                "error_code": "0",
                "post_list": [
                    {
                        "thread_id": "11256017820",
                        "post_id": "9001",
                        "forum_name": "憨批",
                        "title": "新ID 抽150杯瑞幸",
                        "content": [{"type": 0, "text": "大家好来抽奖"}],
                        "create_time": "1764900000",
                        "reply_num": "246",
                        "agree": {"agree_num": 33},
                    }
                ],
            }
            return 200, {"Content-Type": "application/json"}, json.dumps(payload, ensure_ascii=False).encode("utf-8")

        if "c/f/forum/like" in url:
            payload = {
                "error_code": "0",
                "forum_list": {
                    "non-gconforum": [
                        {"id": "101", "name": "憨批", "level_id": "12", "cur_score": "5200", "slogan": "欢迎"}
                    ]
                },
            }
            return 200, {"Content-Type": "application/json"}, json.dumps(payload, ensure_ascii=False).encode("utf-8")

        if "music.163.com/api/v1/user/detail/" in url:
            payload = {
                "code": 200,
                "level": 10,
                "listenSongs": 12345,
                "createDays": 2000,
                "profile": {
                    "userId": 1,
                    "nickname": "网易云音乐",
                    "signature": "听见好时光",
                    "avatarUrl": "https://p1.music.126.net/demo_avatar.png",
                    "gender": 1,
                    "follows": 42,
                    "followeds": 9999,
                    "playlistCount": 18,
                    "vipType": 11,
                },
            }
            return 200, {"Content-Type": "application/json"}, json.dumps(payload, ensure_ascii=False).encode("utf-8")

        if "sys/portraitl/item/" in url or "sys/portrait/item/" in url or "p1.music.126.net/" in url:
            return 200, {"Content-Type": "image/png"}, _PNG_1X1

        raise AssertionError("Unexpected URL in test: %s" % url)

    return fake_urlopen


class ProfileAndWorkshopUnitTest(unittest.TestCase):
    def test_safe_confined_path_blocks_traversal_and_absolute(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNotNone(safe_confined_path(tmp, "a", "b.txt"))
            self.assertIsNone(safe_confined_path(tmp, "..", "etc", "passwd"))
            self.assertIsNone(safe_confined_path(tmp, "/etc/passwd"))
            self.assertIsNone(safe_confined_path(tmp, "bad\x00name"))
            self.assertIsNone(safe_confined_path(tmp, "."))

    def test_profile_lookup_history_posts_forums_and_cookie_isolation(self):
        cookies_seen = []
        with tempfile.TemporaryDirectory() as tmp:
            database = gdb.Db(os.path.join(tmp, "guatan.db"))
            try:
                svc = ProfileService(
                    db=database,
                    get_cookie=lambda: "BDUSS=SECRET_TEST_COOKIE",
                    cache_ttl=0.0,
                    min_interval=0.0,
                )
                with mock.patch.object(gutil, "safe_urlopen", side_effect=_make_fake_urlopen(cookies_seen)):
                    p_user = svc.lookup("测试吧友", "username")
                    self.assertEqual(p_user["platform"], "tieba")
                    self.assertEqual(p_user["uid"], "245113693")
                    self.assertEqual(p_user["tieba_uid"], "38426303")
                    self.assertEqual(p_user["ip_address"], "浙江")
                    self.assertEqual(p_user["avatar_url"], "/api/profile/avatar?portrait=tb.1.aabbccdd.EeFfGg12&v=1700000000")
                    self.assertEqual(p_user["vip"]["ext_score"], 268100)
                    self.assertEqual(p_user["vip"]["short_label"], "VIP5")
                    self.assertIn("2027.09.28", p_user["vip"]["expires_at_full"])
                    self.assertEqual(p_user["history_count"], 1)

                    # 第二次记录昵称变化，历史快照应递增至 2
                    database.record_profile_snapshot({
                        "platform": "tieba",
                        "uid": "245113693",
                        "tieba_uid": "38426303",
                        "username": "测试吧友",
                        "nickname": "改名后昵称",
                        "intro": "新签名",
                        "portrait": "tb.1.aabbccdd.EeFfGg12",
                        "ip_address": "上海",
                        "observed_at": int(time.time()) + 10,
                    })
                    hist = svc.get_history("tieba", "245113693")
                    self.assertEqual(hist["count"], 2)
                    self.assertEqual(len(hist["nickname_changes"]), 2)

                    recent = svc.recent_lookups(limit=5)
                    self.assertEqual(len(recent), 1)
                    self.assertEqual(recent[0]["uid"], "245113693")
                    self.assertEqual(
                        recent[0]["avatar_url"],
                        "/api/profile/avatar?portrait=tb.1.aabbccdd.EeFfGg12&v=1700000000",
                    )

                    # 用户 UID 查询
                    p_tuid = svc.lookup("38426303", "tieba_uid")
                    self.assertEqual(p_tuid["username"], "测试吧友")

                    # 封禁/屏蔽账号返回结构化 404
                    with self.assertRaises(ProfileError) as ctx:
                        svc.lookup("乾隆", "username")
                    self.assertEqual(ctx.exception.status_code, 404)
                    self.assertEqual(ctx.exception.code, "blocked")

                    # 发言与关注的吧
                    posts = svc.get_posts("245113693", kind="thread", pn=1, rn=10)
                    self.assertEqual(len(posts["items"]), 1)
                    self.assertEqual(posts["items"][0]["forum_name"], "憨批")
                    self.assertEqual(posts["items"][0]["thread_author_uid"], "245113693")
                    self.assertIn("thread_author_name", posts["items"][0])

                    forums = svc.get_forums("245113693", pn=1, page_size=20)
                    self.assertEqual(len(forums["items"]), 1)
                    self.assertEqual(forums["items"][0]["name"], "憨批")

                    # 网易云 ID + 头像代理不得泄露贴吧 Cookie（且 vip schema 与贴吧对齐）
                    p_ne = svc.lookup("1", "netease_id")
                    self.assertEqual(p_ne["platform"], "netease")
                    self.assertEqual(p_ne["nickname"], "网易云音乐")
                    self.assertEqual(p_ne["avatar_url"], "/api/profile/netease-avatar?uid=1")
                    for vip_key in ("short_label", "ext_score", "expires_at_full", "days_left"):
                        self.assertIn(vip_key, p_ne["vip"])
                    self.assertEqual(p_ne["vip"]["short_label"], "黑胶 VIP")

                    blob, mime = svc.fetch_avatar("tb.1.aabbccdd.EeFfGg12")
                    self.assertEqual(blob, _PNG_1X1)
                    self.assertEqual(mime, "image/png")

                    ne_blob, ne_mime = svc.fetch_netease_avatar("1")
                    self.assertEqual(ne_blob, _PNG_1X1)
                    self.assertEqual(ne_mime, "image/png")

                # 校验网易云和头像 CDN 请求绝对不带 Cookie
                for url, ck in cookies_seen:
                    if "music.163.com" in url or "126.net" in url or "sys/portrait" in url:
                        self.assertEqual(ck, "", "Unexpected cookie sent to %s" % url)

                # 头像参数注入拦截
                for bad in ("../etc/passwd", "tb.1.abc?t=1", "a/b", "a..b", ""):
                    with self.subTest(bad=bad), self.assertRaises(ProfileError) as ctx:
                        svc.fetch_avatar(bad)
                    self.assertEqual(ctx.exception.status_code, 400)
            finally:
                database.close()

    def test_workshop_blank_code_daily_and_collage_cap(self):
        # 空白代码生成（与 tieba.live 一致：乾隆前置 U+FE00，字符宽度 4）
        res = tb_workshop.generate_blank_code("乾隆", "fe00")
        self.assertEqual(res["output"], "\uFE00乾隆")
        self.assertEqual(res["display_width"], 4)
        self.assertEqual(res["codepoints"][0], "U+FE00")

        for mode in ("zwj", "wj", "blank"):
            out = tb_workshop.generate_blank_code("测试", mode)
            self.assertTrue(len(out["output"]) >= 1)

        with self.assertRaises(ToolboxError):
            tb_workshop.generate_blank_code("a" * 81, "fe00")

        # 岁时倒数与星座运势确定性
        d1 = tb_workshop.daily_widget(zodiac="sagittarius", now_ts=1764950400)
        d2 = tb_workshop.daily_widget(zodiac="sagittarius", now_ts=1764950400)
        self.assertEqual(d1, d2)
        self.assertIn("new_year", d1)
        self.assertIn("spring_festival", d1)
        self.assertEqual(len(d1["horoscope"]["all_signs"]), 12)
        self.assertGreaterEqual(d1["horoscope"]["score"], 66)
        self.assertLessEqual(d1["horoscope"]["score"], 99)

        # 拼图批量查询上限 16 + 单条失败隔离
        class _FakeProfileSvc:
            def lookup(self, name, id_type="username"):
                if name == "bad_user":
                    raise ProfileError("封禁", status_code=404, code="blocked")
                return {"username": name, "nickname": name, "uid": "1", "tb_age": "5.0"}

        names = ["u%d" % i for i in range(20)] + ["bad_user"]
        batch = tb_workshop.resolve_collage_batch(_FakeProfileSvc(), names, max_items=16)
        self.assertEqual(len(batch["items"]), 16)
        self.assertEqual(batch["truncated"], 5)

        batch2 = tb_workshop.resolve_collage_batch(_FakeProfileSvc(), ["u1", "bad_user", "u1", "u2"])
        self.assertEqual([x["username"] for x in batch2["items"]], ["u1", "u2"])
        self.assertEqual(len(batch2["errors"]), 1)
        self.assertEqual(batch2["errors"][0]["name"], "bad_user")

        # zwj 单字符不丢弃原字符
        zwj_single = tb_workshop.generate_blank_code("A", "zwj")
        self.assertEqual(zwj_single["output"], "\u200DA")
        self.assertEqual(zwj_single["display_width"], 1)

        # now_ts 拒绝 bool；collage 拒绝非字符串元素与超长输入
        with self.assertRaises(ToolboxError):
            tb_workshop.daily_widget(now_ts=True)
        with self.assertRaises(ToolboxError):
            tb_workshop.resolve_collage_batch(_FakeProfileSvc(), [123, "u1"])
        with self.assertRaises(ToolboxError):
            tb_workshop.resolve_collage_batch(_FakeProfileSvc(), "a" * 5000)

    def test_profile_hardening_hidden_vs_upstream_wrapped_replies_cold_avatar_and_byte_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = gdb.Db(os.path.join(tmp, "guatan.db"))
            try:
                svc = ProfileService(db=database, cache_ttl=120.0, min_interval=0.0)

                # 1) 全角数字拒绝 400
                with self.assertRaises(ProfileError) as ctx_fw:
                    svc.lookup("１２３", "netease_id")
                self.assertEqual(ctx_fw.exception.status_code, 400)

                # 2) get_posts 区分隐私错误与上游 502（非隐私错误不缓存）
                call_count = [0]

                def fake_posts_upstream(req, **kwargs):
                    call_count[0] += 1
                    if call_count[0] == 1:
                        body = {"error_code": "50001", "error_msg": "internal server error"}
                    else:
                        body = {
                            "error_code": "0",
                            "post_list": [
                                {
                                    "thread_id": "12345",
                                    "post_id": "999",
                                    "forum_name": "测试吧",
                                    "title": "主帖标题",
                                    "content": [
                                        {"post_id": "1001", "create_time": "1764900001", "post_content": [{"type": 0, "text": "回复一"}]},
                                        {"post_id": "1002", "create_time": "1764900002", "post_content": [{"type": 0, "text": "回复二"}]},
                                    ],
                                }
                            ],
                        }
                    return 200, {"Content-Type": "application/json"}, json.dumps(body).encode("utf-8")

                with mock.patch.object(gutil, "safe_urlopen", side_effect=fake_posts_upstream):
                    with self.assertRaises(ProfileError) as ctx_502:
                        svc.get_posts("245113693", kind="reply")
                    self.assertEqual(ctx_502.exception.status_code, 502)
                    # 第二次调用未命中错误缓存，且正确展开两条 post_content 回复
                    res_ok = svc.get_posts("245113693", kind="reply")
                    self.assertFalse(res_ok["hidden"])
                    self.assertEqual(len(res_ok["items"]), 2)
                    self.assertEqual([it["post_id"] for it in res_ok["items"]], ["1001", "1002"])
                    self.assertEqual([it["excerpt"] for it in res_ok["items"]], ["回复一", "回复二"])

                # 3) get_forums 非隐私上游报错抛 502
                def fake_forums_err(req, **kwargs):
                    return 200, {"Content-Type": "application/json"}, json.dumps(
                        {"error_code": "50002", "error_msg": "backend busy"}
                    ).encode("utf-8")

                with mock.patch.object(gutil, "safe_urlopen", side_effect=fake_forums_err):
                    with self.assertRaises(ProfileError) as ctx_f502:
                        svc.get_forums("245113693")
                    self.assertEqual(ctx_f502.exception.status_code, 502)

                # 4) fetch_netease_avatar 冷启动查头像不污染 profile_snapshots
                with mock.patch.object(gutil, "safe_urlopen", side_effect=_make_fake_urlopen()):
                    blob, mime = svc.fetch_netease_avatar("1")
                    self.assertEqual(blob, _PNG_1X1)
                    self.assertEqual(mime, "image/png")
                self.assertEqual(svc.recent_lookups(limit=10), [])

                # 5) _avatar_cache 总字节上限 LRU 淘汰
                from toolbox.profile import _TTLCache
                bc = _TTLCache(max_size=10, ttl=60.0, max_bytes=10, size_fn=lambda p: len(p[0]))
                bc.set("k1", (b"123456", "image/png"))
                bc.set("k2", (b"abcdef", "image/png"))
                self.assertEqual(bc.get("k1")[0], False)
                self.assertEqual(bc.get("k2")[0], True)

                # 6) Protobuf userpost 回复与 PC 签名 forum/like 完整路径
                from gossip import tieba as gtieba

                def fake_pb_and_pc(req, **kwargs):
                    if "c/u/feed/userpost" in req.full_url:
                        self.assertIn("cmd=303002", req.full_url)
                        sub = (
                            gtieba._pb_bytes(1, gtieba._pb_int(1, 0) + gtieba._pb_str(2, "Protobuf 实测回复"))
                            + gtieba._pb_int(2, 1797000000)
                            + gtieba._pb_int(4, 778899)
                        )
                        item = (
                            gtieba._pb_int(2, 112233)
                            + gtieba._pb_str(6, "憨批")
                            + gtieba._pb_str(7, "回复测试帖")
                            + gtieba._pb_bytes(8, sub)
                            + gtieba._pb_int(17, 9)
                        )
                        raw = gtieba._pb_bytes(2, gtieba._pb_bytes(1, item))
                        return 200, {}, raw
                    if "c/f/forum/like" in req.full_url:
                        form = dict(urllib.parse.parse_qsl(req.data.decode("utf-8")))
                        self.assertEqual(form["_client_type"], "20")
                        self.assertEqual(form["sign"], gtieba.sign_params({k: v for k, v in form.items() if k != "sign"}, gtieba.PC_SALT))
                        if form["friend_uid"] == "99999":
                            return 200, {}, json.dumps({"error_code": "1", "error_msg": "用户未登录"}).encode("utf-8")
                        return 200, {}, json.dumps({"error_code": "0", "forum_list": None}).encode("utf-8")
                    raise AssertionError("unexpected url: " + req.full_url)

                with mock.patch.object(gutil, "safe_urlopen", side_effect=fake_pb_and_pc):
                    pb_r = svc.get_posts("245113693", kind="reply", pn=1, rn=10)
                    self.assertFalse(pb_r["hidden"])
                    self.assertEqual(len(pb_r["items"]), 1)
                    self.assertEqual(pb_r["items"][0]["post_id"], "778899")
                    self.assertEqual(pb_r["items"][0]["forum_name"], "憨批")
                    self.assertEqual(pb_r["items"][0]["excerpt"], "Protobuf 实测回复")

                    f_nologin = svc.get_forums("99999")
                    self.assertTrue(f_nologin["hidden"])
                    self.assertIn("Cookie", f_nologin["notice"])

                    f_priv = svc.get_forums("245113693")
                    self.assertTrue(f_priv["hidden"])
                    self.assertIn("隐私", f_priv["notice"])

                # 7) 隐藏回复兜底：官方返回 hide_post=1 时从公开主题帖 + 本地雷达提取楼中楼并解析 reply_to
                database.upsert_thread({
                    "tid": 990011,
                    "title": "本地收录帖",
                    "author": "吧主",
                    "author_id": 10001,
                    "forum": "测试吧",
                    "forum_id": 1,
                    "create_ts": 1796900000,
                    "reply_num": 5,
                })
                database.upsert_floors(990011, [
                    {"floor": 1, "sub_id": 0, "pid": 1, "user_id": 10001, "user": "吧主", "content": "主楼正文", "ts": 1796900000},
                    {"floor": 2, "sub_id": 0, "pid": 2, "user_id": 10002, "user": "路人甲", "content": "二楼评论", "ts": 1796900100},
                    {"floor": 2, "sub_id": 88001, "pid": 2, "user_id": 245113693, "user": "特别", "content": "回复 路人甲 :本地命中回复", "ts": 1796900200},
                ])

                def fake_hidden_fallback(req, **kwargs):
                    if "/c/s/pc/sync" in req.full_url:
                        qs = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(req.full_url).query))
                        self.assertEqual(qs.get("subapp_type"), "pc")
                        self.assertEqual(qs.get("_client_type"), "20")
                        expected_sign = gtieba.sign_params(
                            {k: v for k, v in qs.items() if k != "sign"}, gtieba.PC_SALT
                        )
                        self.assertEqual(qs.get("sign"), expected_sign)
                        return 200, {}, json.dumps({"data": {"anti": {"tbs": "tbs_fb_01"}}}).encode("utf-8")
                    if "c/u/feed/userpost" in req.full_url:
                        body = req.data or b""
                        # is_thread=True 时字段 4 = 0x20 0x01 存在
                        if b"\x20\x01" in body:
                            item = (
                                gtieba._pb_int(2, 11281128029)
                                + gtieba._pb_int(5, 1796975404)
                                + gtieba._pb_str(6, "憨批")
                                + gtieba._pb_str(7, "又被真实了")
                                + gtieba._pb_str(35, "特别")
                                + gtieba._pb_int(17, 28)
                                + gtieba._pb_bytes(49, gtieba._pb_int(1, 0) + gtieba._pb_str(2, "原帖一楼正文"))
                            )
                            return 200, {}, gtieba._pb_bytes(2, gtieba._pb_bytes(1, item))
                        # is_thread=False 返回 hide_post=1, mask_type=3
                        return 200, {}, gtieba._pb_bytes(2, gtieba._pb_int(2, 1) + gtieba._pb_int(6, 3))
                    if "c/f/pb/page_pc" in req.full_url:
                        form = dict(urllib.parse.parse_qsl((req.data or b"").decode("utf-8")))
                        self.assertEqual(form.get("subapp_type"), "pc")
                        self.assertEqual(form.get("_client_type"), "20")
                        self.assertEqual(form.get("tbs"), "tbs_fb_01")
                        expected_sign = gtieba.sign_params(
                            {k: v for k, v in form.items() if k != "sign"}, gtieba.PC_SALT
                        )
                        self.assertEqual(form.get("sign"), expected_sign)
                        hdrs_low = {k.lower(): v for k, v in req.header_items()}
                        self.assertEqual(hdrs_low.get("x-requested-with"), "XMLHttpRequest")
                        self.assertIn("/p/11281128029", hdrs_low.get("referer", ""))
                        payload = {
                            "error_code": 0,
                            "forum": {"name": "憨批"},
                            "thread": {
                                "title": "又被真实了",
                                "create_time": 1796975404,
                                "reply_num": 28,
                                "author": {"id": 245113693, "name": "tebie_raw", "name_show": "特别"},
                            },
                            "user_list": [
                                {"id": 245113693, "name": "tebie_raw", "name_show": "特别"},
                                {"id": 8888, "name": "我没那么聪明", "name_show": "我没那么聪明"},
                            ],
                            "post_list": [
                                {
                                    "id": 50001,
                                    "floor": 15,
                                    "author_id": 8888,
                                    "time": 1796990000,
                                    "content": [{"type": 0, "text": "真的假的"}],
                                    "sub_post_list": {
                                        "sub_post_list": [
                                            {
                                                "id": 90009,
                                                "author_id": 245113693,
                                                "time": 1796996595,
                                                "content": [{"type": 0, "text": "回复 我没那么聪明 :那我没招了"}],
                                            }
                                        ]
                                    },
                                }
                            ],
                        }
                        return 200, {}, json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    if "sys/portraitl/item/" in req.full_url:
                        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
                    if "sys/portrait/item/" in req.full_url:
                        return 200, {"Content-Type": "image/png"}, _PNG_1X1
                    raise AssertionError("unexpected url: " + req.full_url)

                svc_fb = ProfileService(db=database, cache_ttl=0.0, min_interval=0.0)
                with mock.patch.object(gutil, "safe_urlopen", side_effect=fake_hidden_fallback):
                    fb_res = svc_fb.get_posts("245113693", kind="reply", pn=1, rn=10)
                    self.assertFalse(fb_res["hidden"])
                    self.assertTrue(fb_res["partial"])
                    self.assertEqual(fb_res["source"], "public_fallback")
                    self.assertEqual(len(fb_res["items"]), 2)
                    self.assertEqual(fb_res["items"][0]["reply_to"], "我没那么聪明")
                    self.assertEqual(fb_res["items"][0]["excerpt"], "那我没招了")
                    self.assertTrue(fb_res["items"][0]["is_subpost"])
                    self.assertEqual(fb_res["items"][0]["thread_author"], "特别")
                    self.assertEqual(fb_res["items"][0]["thread_author_uid"], "245113693")
                    self.assertEqual(fb_res["items"][0]["thread_author_name"], "tebie_raw")
                    self.assertEqual(fb_res["items"][1]["excerpt"], "本地命中回复")
                    self.assertEqual(fb_res["items"][1]["thread_author_uid"], "10001")
                    self.assertEqual(fb_res["items"][1]["thread_author_name"], "")

                    # 头像高清源 404 时平滑降级到标准源
                    b_fb, m_fb = svc_fb.fetch_avatar("tb.1.fallback.test")
                    self.assertEqual(b_fb, _PNG_1X1)
                    self.assertEqual(m_fb, "image/png")

                # 8) auto 模式自动识别贴吧分享口令与个人主页链接
                with mock.patch.object(gutil, "safe_urlopen", side_effect=_make_fake_urlopen()):
                    p_share = svc_fb.lookup("我在百度贴吧，贴吧号：38426303 快来找我", "auto")
                    self.assertEqual(p_share["uid"], "245113693")
                    p_home = svc_fb.lookup("https://tieba.baidu.com/home/main?id=tb.1.aabbccdd.EeFfGg12", "auto")
                    self.assertEqual(p_home["uid"], "245113693")
            finally:
                database.close()

    def test_profile_audit_regressions(self):
        import gzip as _gzip
        from gossip import tieba as gtieba
        from toolbox.profile import _merge_vip, _split_reply_prefix

        with tempfile.TemporaryDirectory() as tmp:
            database = gdb.Db(os.path.join(tmp, "audit_reg.db"))
            try:
                # 1) _split_reply_prefix 兼容 @、空格昵称与空正文不回落 raw
                self.assertEqual(_split_reply_prefix("回复@某人:正文内容"), ("某人", "正文内容"))
                self.assertEqual(_split_reply_prefix("回复 John Doe :hello"), ("John Doe", "hello"))
                self.assertEqual(_split_reply_prefix("回复 某人 :"), ("某人", ""))
                self.assertEqual(_split_reply_prefix("回复一下：普通发言"), ("", "回复一下：普通发言"))

                # 2) _merge_vip 过滤 0/"0" 且 status==2 强制 days_left=0
                future_ts = int(time.time()) + 86400 * 30
                v_keep = _merge_vip(
                    {"v_status": 3, "v_level": 5, "e_time": future_ts, "ext_score": 268100},
                    {"v_status": 3, "v_level": 5, "e_time": 0, "ext_score": "0"},
                )
                self.assertEqual(v_keep["ext_score"], 268100)
                self.assertGreater(v_keep["days_left"], 0)
                v_exp = _merge_vip({"v_status": 2, "v_level": 4, "e_time": future_ts}, {})
                self.assertEqual(v_exp["days_left"], 0)

                # 3) 截断 gzip 响应在 get_posts 中统一映射为 502 invalid_response
                svc_gz = ProfileService(db=database, cache_ttl=0.0, min_interval=0.0)
                bad_gz = _gzip.compress(b'{"error_code":0,"post_list":[]}')[:10]
                with mock.patch.object(gutil, "safe_urlopen", return_value=(200, {}, bad_gz)):
                    with self.assertRaises(ProfileError) as ctx_gz:
                        svc_gz.get_posts("245113693", kind="reply")
                    self.assertEqual(ctx_gz.exception.status_code, 502)
                    self.assertEqual(ctx_gz.exception.code, "invalid_response")

                # 4) pn=50 has_more 强制 False，pn>50 直接返回空页且不发外网请求
                def fake_page50(req, **kwargs):
                    if "c/u/feed/userpost" in req.full_url:
                        return 200, {}, json.dumps({
                            "error_code": "0",
                            "has_more": "1",
                            "post_list": [
                                {"thread_id": "1001", "post_id": "2001", "forum_name": "测试吧", "title": "T50"}
                            ],
                        }).encode("utf-8")
                    if "c/f/forum/like" in req.full_url:
                        return 200, {}, json.dumps({
                            "error_code": "0",
                            "has_more": "1",
                            "forum_list": [{"id": "1", "name": "测试吧", "level_id": "5"}],
                        }).encode("utf-8")
                    raise AssertionError("unexpected url: " + req.full_url)

                with mock.patch.object(gutil, "safe_urlopen", side_effect=fake_page50):
                    p50 = svc_gz.get_posts("245113693", kind="thread", pn=50, rn=15)
                    self.assertFalse(p50["has_more"])
                    f50 = svc_gz.get_forums("245113693", pn=50, page_size=30)
                    self.assertFalse(f50["has_more"])
                with mock.patch.object(gutil, "safe_urlopen", side_effect=AssertionError("pn>50 不应请求上游")):
                    p51 = svc_gz.get_posts("245113693", kind="thread", pn=51, rn=15)
                    self.assertEqual(p51["items"], [])
                    self.assertFalse(p51["has_more"])
                    f51 = svc_gz.get_forums("245113693", pn=51, page_size=30)
                    self.assertEqual(f51["items"], [])
                    self.assertFalse(f51["has_more"])

                # 5) _lookup_username 二次 uid 补全 user_growth（非零子键合并）与 panel_uid 直查快路径
                profile_calls = []

                def fake_enrich_urlopen(req, **kwargs):
                    url = req.full_url
                    if "home/get/panel" in url:
                        if "fast_uid_user" in url:
                            return 200, {}, json.dumps({
                                "no": 0,
                                "data": {"id": "777001", "name": "fast_uid_user", "portrait": "tb.1.fast.1"},
                            }).encode("utf-8")
                        return 200, {}, json.dumps({
                            "no": 0,
                            "data": {
                                "name": "enrich_user",
                                "portrait": "tb.1.enrich.1?t=1700001111",
                                "vipInfo": {"v_status": 3, "v_level": 6, "e_time": future_ts, "ext_score": 8888},
                            },
                        }).encode("utf-8")
                    if "c/u/user/profile" in url:
                        form = dict(urllib.parse.parse_qsl((req.data or b"").decode("utf-8")))
                        profile_calls.append(form)
                        if "friend_uid_portrait" in form:
                            return 200, {}, json.dumps({
                                "error_code": "0",
                                "user": {
                                    "id": 777002,
                                    "name": "enrich_user",
                                    "portrait": "tb.1.enrich.1",
                                    "post_num": 321,
                                    "vipInfo": {"v_status": 3, "v_level": 6, "e_time": future_ts, "ext_score": 8888},
                                    "user_growth": {"level_id": 8, "score": 0, "target_score": 0},
                                },
                            }).encode("utf-8")
                        return 200, {}, json.dumps({
                            "error_code": "0",
                            "user": {
                                "id": int(form["uid"]),
                                "name": "enrich_user" if form["uid"] == "777002" else "fast_uid_user",
                                "portrait": "tb.1.enrich.1",
                                "post_num": 0,
                                "vipInfo": {"v_status": 3, "e_time": 0, "ext_score": "0"},
                                "user_growth": {"level_id": 0, "score": 4500, "target_score": 10000},
                            },
                        }).encode("utf-8")
                    raise AssertionError("unexpected url: " + url)

                with mock.patch.object(gutil, "safe_urlopen", side_effect=fake_enrich_urlopen):
                    p_en = svc_gz.lookup("enrich_user", "username")
                    self.assertEqual(len(profile_calls), 2)
                    self.assertIn("friend_uid_portrait", profile_calls[0])
                    self.assertEqual(profile_calls[1].get("uid"), "777002")
                    self.assertEqual(p_en["growth"], {"level": 8, "score": 4500, "target": 10000})
                    self.assertEqual(p_en["stats"]["posts"], 321)
                    self.assertEqual(p_en["vip"]["ext_score"], 8888)

                    profile_calls.clear()
                    p_fast = svc_gz.lookup("fast_uid_user", "username")
                    self.assertEqual(len(profile_calls), 1)
                    self.assertEqual(profile_calls[0].get("uid"), "777001")
                    self.assertEqual(p_fast["growth"]["target"], 10000)

                # 6) 分享口令正负例（Fluid 2024 / UID 回退 / 超长中文 home/main?un= / home/main?id= 保留错误码）
                seen_auto_routes = []

                def fake_share_urlopen(req, **kwargs):
                    url = req.full_url
                    if "home/get/panel" in url:
                        qs = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
                        seen_auto_routes.append(("panel", qs.get("un", "")))
                        return 200, {}, json.dumps({
                            "no": 0,
                            "data": {"id": "88001", "name": qs.get("un", ""), "portrait": "tb.1.share.1"},
                        }).encode("utf-8")
                    if "getUserByTiebaUid" in url:
                        form = dict(urllib.parse.parse_qsl((req.data or b"").decode("utf-8")))
                        seen_auto_routes.append(("tuid", form.get("tieba_uid", "")))
                        return 200, {}, json.dumps({"error_code": "1", "error_msg": "not found"}).encode("utf-8")
                    if "c/u/user/profile" in url:
                        form = dict(urllib.parse.parse_qsl((req.data or b"").decode("utf-8")))
                        seen_auto_routes.append(("profile", form.get("uid") or form.get("friend_uid_portrait") or ""))
                        if form.get("friend_uid_portrait") == "tb.1.blocked.user":
                            return 200, {}, json.dumps({"error_code": "1130032", "error_msg": "账号已被屏蔽"}).encode("utf-8")
                        if form.get("friend_uid_portrait") == "tb.1.err502.user":
                            return 200, {}, json.dumps({"error_code": "50001", "error_msg": "backend down"}).encode("utf-8")
                        if form.get("friend_uid_portrait") == "tb.1.home.grow":
                            return 200, {}, json.dumps({
                                "error_code": "0",
                                "user": {"id": 99002, "name": "home_grow", "portrait": "tb.1.home.grow",
                                         "user_growth": {"level_id": 6, "score": 0, "target_score": 0}},
                            }).encode("utf-8")
                        return 200, {}, json.dumps({
                            "error_code": "0",
                            "user": {"id": int(form.get("uid") or 99002), "name": "fallback_uid_u",
                                     "portrait": "tb.1.uid.1",
                                     "user_growth": {"level_id": 6, "score": 1200, "target_score": 3000}},
                        }).encode("utf-8")
                    raise AssertionError("unexpected url: " + url)

                with mock.patch.object(gutil, "safe_urlopen", side_effect=fake_share_urlopen):
                    # Fluid 2024 / Squid 12345 不误判为 tieba_uid
                    svc_gz.lookup("Fluid 2024", "auto")
                    self.assertEqual(seen_auto_routes[0], ("panel", "Fluid 2024"))
                    seen_auto_routes.clear()
                    svc_gz.lookup("Squid 12345", "auto")
                    self.assertEqual(seen_auto_routes[0], ("panel", "Squid 12345"))

                    # UID <数字> 先查 tieba_uid 404 再自动回退 uid
                    seen_auto_routes.clear()
                    p_uid_fb = svc_gz.lookup("我的账号\nUID 99001", "auto")
                    self.assertEqual(p_uid_fb["uid"], "99001")
                    self.assertEqual(seen_auto_routes[:2], [("tuid", "99001"), ("profile", "99001")])

                    # 超长 URL 编码中文 home/main?un= (>120 原始字符) 且不吞紧邻中文分享文案
                    long_cn = "一二三四五六七八九十一二三四五"
                    long_url = (
                        "快来看看我的贴吧主页\r\nhttps://tieba.baidu.com/home/main?un="
                        + urllib.parse.quote(long_cn, safe="")
                        + "快来关注我！"
                    )
                    self.assertGreater(len(long_url), 120)
                    seen_auto_routes.clear()
                    svc_gz.lookup(long_url, "auto")
                    self.assertEqual(seen_auto_routes[0], ("panel", long_cn))

                    # foo-id= / my-un= 不误命中主页链接参数
                    seen_auto_routes.clear()
                    svc_gz.lookup("https://tieba.baidu.com/home/main?foo-id=tb.1.fake&my-un=evil", "auto")
                    self.assertEqual(seen_auto_routes[0][0], "panel")

                    # un 解码后含控制字符报 400
                    with self.assertRaises(ProfileError) as ctx_ctrl:
                        svc_gz.lookup("https://tieba.baidu.com/home/main?un=abc%0adef", "auto")
                    self.assertEqual(ctx_ctrl.exception.status_code, 400)

                    # home/main?id= 保留 blocked 与 502 状态码，并执行 uid 二次补全 user_growth
                    with self.assertRaises(ProfileError) as ctx_blk:
                        svc_gz.lookup("https://tieba.baidu.com/home/main?id=tb.1.blocked.user", "auto")
                    self.assertEqual(ctx_blk.exception.status_code, 404)
                    self.assertEqual(ctx_blk.exception.code, "blocked")

                    with self.assertRaises(ProfileError) as ctx_502:
                        svc_gz.lookup("https://tieba.baidu.com/home/main?id=tb.1.err502.user", "auto")
                    self.assertEqual(ctx_502.exception.status_code, 502)

                    p_home_grow = svc_gz.lookup("https://tieba.baidu.com/home/main?id=tb.1.home.grow", "auto")
                    self.assertEqual(p_home_grow["growth"]["target"], 3000)

                # 7) page_pc 遇 110001 自动刷新 tbs 重试 1 次；sync_tbs 失败时平滑降级
                tbs_sync_cnt = [0]
                page_pc_tbs = []

                def fake_page_pc_retry(req, **kwargs):
                    if "/c/s/pc/sync" in req.full_url:
                        tbs_sync_cnt[0] += 1
                        return 200, {}, json.dumps({
                            "data": {"anti": {"tbs": "tbs_v%d" % tbs_sync_cnt[0]}}
                        }).encode("utf-8")
                    if "/c/f/pb/page_pc" in req.full_url:
                        form = dict(urllib.parse.parse_qsl((req.data or b"").decode("utf-8")))
                        page_pc_tbs.append(form.get("tbs"))
                        if len(page_pc_tbs) == 1:
                            return 200, {}, json.dumps({"error_code": 110001, "error_msg": "tbs expired"}).encode("utf-8")
                        return 200, {}, json.dumps({"error_code": 0, "post_list": []}).encode("utf-8")
                    raise AssertionError("unexpected url: " + req.full_url)

                svc_pc = ProfileService(db=database, cache_ttl=120.0, min_interval=0.0)
                with mock.patch.object(gutil, "safe_urlopen", side_effect=fake_page_pc_retry):
                    res_pc = svc_pc._fetch_page_pc_thread(123456, "")
                    self.assertEqual(res_pc["error_code"], 0)
                    self.assertEqual(tbs_sync_cnt[0], 2)
                    self.assertEqual(page_pc_tbs, ["tbs_v1", "tbs_v2"])

                # sync_tbs 502 时降级不抛异常
                def fake_sync_fail(req, **kwargs):
                    if "/c/s/pc/sync" in req.full_url:
                        raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, None)
                    return 200, {}, json.dumps({"error_code": 0, "post_list": []}).encode("utf-8")

                svc_deg = ProfileService(db=database, cache_ttl=0.0, min_interval=0.0)
                with mock.patch.object(gutil, "safe_urlopen", side_effect=fake_sync_fail):
                    self.assertEqual(svc_deg._fetch_page_pc_thread(123456, "")["error_code"], 0)

                # 8) _collect_fallback_replies 复用线程缓存、跳过非 dict、图片回复按 create_time 不误碰撞
                svc_cache = ProfileService(db=database, cache_ttl=120.0, min_interval=0.0)
                database.upsert_thread({"tid": 55501, "title": "缓存帖", "author": "楼主甲", "author_id": 1001, "forum": "测试吧"})
                database.upsert_floors(55501, [
                    {"floor": 2, "sub_id": 0, "pid": 0, "user_id": 245113693, "user": "用户", "content": "同条评论", "ts": 1797000100},
                ])
                svc_cache._cache.set(
                    ("posts", "245113693", "thread", 1, 15, ""),
                    {
                        "uid": "245113693",
                        "kind": "thread",
                        "pn": 1,
                        "hidden": False,
                        "items": [
                            "bad-non-dict",
                            {"thread_id": "55501", "title": "缓存帖", "forum_name": "测试吧", "thread_author": "楼主甲"},
                        ],
                    },
                )

                def fake_fallback_cache(req, **kwargs):
                    if "c/u/feed/userpost" in req.full_url:
                        body = req.data or b""
                        if b"\x20\x01" in body:
                            raise AssertionError("应优先命中已缓存的主题帖列表")
                        return 200, {}, gtieba._pb_bytes(2, gtieba._pb_int(2, 1))
                    if "/c/s/pc/sync" in req.full_url:
                        return 200, {}, json.dumps({"data": {"anti": {"tbs": "t_ok"}}}).encode("utf-8")
                    if "/c/f/pb/page_pc" in req.full_url:
                        return 200, {}, json.dumps({
                            "error_code": 0,
                            "forum": {"name": "测试吧"},
                            "thread": {"title": "缓存帖", "author": {"id": 1001, "name": "lz_raw", "name_show": "楼主甲"}},
                            "post_list": [
                                {"id": 60001, "floor": 2, "author_id": 245113693, "time": 1797000100,
                                 "content": [{"type": 0, "text": "同条评论"}]},
                                {"id": "", "floor": 3, "author_id": 245113693, "time": 1797000200,
                                 "content": [{"type": 3, "src": "a.jpg"}]},
                                {"id": "", "floor": 4, "author_id": 245113693, "time": 1797000300,
                                 "content": [{"type": 3, "src": "b.jpg"}]},
                            ],
                        }, ensure_ascii=False).encode("utf-8")
                    raise AssertionError("unexpected url: " + req.full_url)

                with mock.patch.object(gutil, "safe_urlopen", side_effect=fake_fallback_cache):
                    res_fb2 = svc_cache.get_posts("245113693", kind="reply", pn=1, rn=15)
                # 本地 1 条与 public_thread 同条去重 + 2 条不同时间纯图回复保留 => 共 3 条
                self.assertEqual(len(res_fb2["items"]), 3)
                self.assertEqual([it["excerpt"] for it in res_fb2["items"]], ["[图片]", "[图片]", "同条评论"])

                # 9) 换头像版本号淘汰 _avatar_cache 且 recent_lookups 复用最新版本号
                avatar_ver_state = {"t": "1700000111", "blob": _PNG_1X1}
                avatar_fetches = [0]
                png_v2 = _PNG_1X1 + b"\x00"

                def fake_avatar_ver(req, **kwargs):
                    if "home/get/panel" in req.full_url:
                        return 200, {}, json.dumps({
                            "no": 0,
                            "data": {"id": "33001", "name": "av_user", "portrait": "tb.1.av.ver?t=%s" % avatar_ver_state["t"]},
                        }).encode("utf-8")
                    if "c/u/user/profile" in req.full_url:
                        return 200, {}, json.dumps({
                            "error_code": "0",
                            "user": {"id": 33001, "name": "av_user", "portrait": "tb.1.av.ver"},
                        }).encode("utf-8")
                    if "sys/portrait" in req.full_url:
                        avatar_fetches[0] += 1
                        return 200, {"Content-Type": "image/png"}, avatar_ver_state["blob"]
                    raise AssertionError("unexpected url: " + req.full_url)

                svc_av = ProfileService(db=database, cache_ttl=0.0, min_interval=0.0)
                with mock.patch.object(gutil, "safe_urlopen", side_effect=fake_avatar_ver):
                    p1 = svc_av.lookup("av_user", "username")
                    self.assertTrue(p1["avatar_url"].endswith("&v=1700000111"))
                    b1, _ = svc_av.fetch_avatar("tb.1.av.ver")
                    self.assertEqual(b1, _PNG_1X1)
                    self.assertEqual(avatar_fetches[0], 1)
                    # 缓存命中不重复拉取
                    svc_av.fetch_avatar("tb.1.av.ver")
                    self.assertEqual(avatar_fetches[0], 1)
                    # 更换头像版本后主动淘汰旧缓存并同步 recent_lookups
                    avatar_ver_state["t"] = "1700009999"
                    avatar_ver_state["blob"] = png_v2
                    p2 = svc_av.lookup("av_user", "username")
                    self.assertTrue(p2["avatar_url"].endswith("&v=1700009999"))
                    b2, _ = svc_av.fetch_avatar("tb.1.av.ver")
                    self.assertEqual(b2, png_v2)
                    self.assertEqual(avatar_fetches[0], 2)
                    rec_av = [r for r in svc_av.recent_lookups(limit=10) if r["uid"] == "33001"]
                    self.assertTrue(rec_av and rec_av[0]["avatar_url"].endswith("&v=1700009999"))
            finally:
                database.close()


class LotteryServiceAndServerTest(unittest.TestCase):
    def test_lottery_service_draw_round_verify_and_security(self):
        replies = _sample_replies(40, tid=11223344)
        with tempfile.TemporaryDirectory() as tmp:
            svc = LotteryService(results_dir=tmp)

            # 非法 ID 拦截
            for bad_id in ("../etc", "draw:../x", "campaign:../../x/round_01", "unknown:abc", ""):
                with self.subTest(bad_id=bad_id), self.assertRaises(LotteryServiceError):
                    svc.get_draw(bad_id)

            # 1) 单次抽奖（包含 "名称=数量" 列表 + 整数 pages 兼容）
            with mock.patch.object(tp, "fetch_pc_api", return_value=replies):
                draw_res = svc.run_draw_job({
                    "mode": "draw",
                    "tid": "https://tieba.baidu.com/p/11223344",
                    "prizes": ["瑞幸=5", "周边=3"],
                    "backup": 3,
                    "exclude_op": True,
                    "pages": 10,
                    "seed": "web-test-seed-01",
                    "blacklist": ["bar_user_02", "bar_user_03"],
                })
            draw_id = draw_res["draw_id"]
            self.assertTrue(draw_id.startswith("draw:"))
            self.assertEqual(len(draw_res["winners"]), 8)
            # 奖品分组内楼层升序
            p1_floors = [w["floor"] for w in draw_res["winners"] if w["prize"] == "瑞幸"]
            p2_floors = [w["floor"] for w in draw_res["winners"] if w["prize"] == "周边"]
            self.assertEqual(p1_floors, sorted(p1_floors))
            self.assertEqual(p2_floors, sorted(p2_floors))

            # 核验码与复核通过
            first_winner = draw_res["winners"][0]
            code = first_winner["verify_code"]
            self.assertRegex(code, r"^TL-[A-Z2-7]{4}-[A-Z2-7]{4}$")
            self.assertEqual(mask_verify_code(code), "TL-••••-" + code[-4:])

            ver = svc.verify({"draw_id": draw_id, "code": code.lower()})
            self.assertTrue(ver["passed"])
            self.assertTrue(ver["code_match"]["matched"])
            self.assertEqual(ver["code_match"]["winner"]["floor"], first_winner["floor"])

            # 公示页含 CSP nonce，不含内联 onclick
            html_doc = svc.get_draw_report_html(draw_id, csp_nonce="nonceXYZ123")
            self.assertIn('nonce="nonceXYZ123"', html_doc)
            self.assertNotIn('onclick="cp()"', html_doc)

            # 2) 分轮抽奖 + 续抽跨轮去重
            with mock.patch.object(tp, "fetch_pc_api", return_value=replies):
                r1 = svc.run_draw_job({
                    "mode": "round",
                    "tid": "11223344",
                    "prize_name": "咖啡",
                    "total": 12,
                    "per_round": 7,
                    "backup": 2,
                    "exclude_op": True,
                })
                r2 = svc.run_draw_job({
                    "mode": "round",
                    "campaign_id": r1["campaign_id"],
                    "exclude_op": True,
                })
            self.assertEqual(len(r1["winners"]), 7)
            self.assertEqual(len(r2["winners"]), 5)  # 尾轮自动按剩余名额收尾
            w1_keys = {w["key"] for w in r1["winners"]}
            w2_keys = {w["key"] for w in r2["winners"]}
            self.assertFalse(w1_keys & w2_keys)

            # all_winners.csv 导出
            csv_bytes, csv_name = svc.get_draw_csv(r2["draw_id"], kind="all")
            self.assertTrue(csv_name.endswith("all_winners.csv"), csv_name)
            self.assertIn("咖啡", csv_bytes.decode("utf-8-sig"))

            # 篡改 proof.json 后 verify 失败且 code_match.matched 强制 False
            draw_dir = Path(tmp) / draw_id.split(":", 1)[1]
            proof_path = draw_dir / "proof.json"
            proof = json.loads(proof_path.read_text(encoding="utf-8"))
            # proof.json 不记录服务器绝对路径
            self.assertEqual(proof["source"], "replies.jsonl")
            proof["winners"][0]["floor"] = 999999
            proof_path.write_text(json.dumps(proof, ensure_ascii=False), encoding="utf-8")
            ver_bad = svc.verify({"draw_id": draw_id, "code": code})
            self.assertFalse(ver_bad["passed"])
            self.assertFalse(ver_bad["code_match"]["matched"])

            # 3) 省略页数或 0 表示全量，与主动选择前 200 页区分。
            from toolbox.lottery_service import _parse_pages_web
            self.assertEqual(_parse_pages_web(None), "")
            self.assertEqual(_parse_pages_web(0), "")
            self.assertEqual(_parse_pages_web(200), "1-200")
            for bad_pages in ("1-100000", "1-201", 201, "10001"):
                with self.subTest(bad_pages=bad_pages), self.assertRaises(LotteryServiceError):
                    _parse_pages_web(bad_pages)

            # 4) 续抽已有 campaign_id 传入不同 tid 报 400
            with self.assertRaises(LotteryServiceError) as ctx_tid:
                svc.prepare_run_payload({
                    "mode": "round",
                    "campaign_id": r1["campaign_id"],
                    "tid": "99999999",
                })
            self.assertEqual(ctx_tid.exception.status_code, 400)

            # 5) 无效 campaign_id 不创建目录或 .lock 文件
            ghost_id = "campaign:campaign_999888777"
            with self.assertRaises(LotteryServiceError) as ctx_ghost:
                svc.run_draw_job({"mode": "round", "campaign_id": ghost_id})
            self.assertEqual(ctx_ghost.exception.status_code, 404)
            self.assertFalse((Path(tmp) / "campaign_999888777").exists())

            # 6) list_records 签名缓存生效与分页参数
            rec1 = svc.list_records(limit=1, offset=0)
            self.assertEqual(len(rec1["campaigns"]), 1)
            self.assertEqual(len(rec1["draws"]), 1)
            self.assertEqual(rec1["limit"], 1)
            with mock.patch("toolbox.lottery_service._read_json_file", side_effect=AssertionError("should use cache")):
                rec_cached = svc.list_records()
                self.assertEqual(rec_cached["total_records"], 3)

    def test_server_and_app_port_range_validation(self):
        import io
        for bad_port in ("0", "65536", "-1"):
            buf = io.StringIO()
            with mock.patch.object(sys, "stderr", buf):
                rc = unified_server.main(["--port", bad_port, "--no-monitor"])
            self.assertEqual(rc, 2, bad_port)

            buf2 = io.StringIO()
            with mock.patch.object(sys, "stderr", buf2):
                rc2 = radar_app.main(["--host", "127.0.0.1", "--port", bad_port, "--no-monitor"])
            self.assertEqual(rc2, 2, bad_port)

    def test_server_resolve_defaults_dev_vs_flat(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 扁平部署目录（无 吃瓜雷达/ 子目录）
            db_p, res_p, is_dev = unified_server.resolve_defaults(repo_root=tmp)
            self.assertFalse(is_dev)
            self.assertEqual(db_p, os.path.join(os.path.abspath(tmp), "data", "guatan.db"))
            self.assertEqual(res_p, os.path.join(os.path.abspath(tmp), "data", "results"))

            # 开发仓库（含 吃瓜雷达/ 子目录）
            os.makedirs(os.path.join(tmp, "吃瓜雷达"))
            db_d, res_d, is_dev2 = unified_server.resolve_defaults(repo_root=tmp)
            self.assertTrue(is_dev2)
            self.assertEqual(db_d, os.path.join(os.path.abspath(tmp), "吃瓜雷达", "data", "guatan.db"))
            self.assertEqual(res_d, os.path.join(os.path.abspath(tmp), "results"))


class UnifiedHttpIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "guatan.db")
        self.results_dir = os.path.join(self.tmp.name, "results")
        self.app = radar_app.App(
            self.db_path,
            enable_monitor=False,
            auth_token="",
            results_dir=self.results_dir,
        )
        self.server = radar_app.GuatanServer(("127.0.0.1", 0), radar_app.Handler, app=self.app)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.app.shutdown()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = {"Host": "127.0.0.1:%d" % self.port}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8") if isinstance(body, (dict, list)) else body
            hdrs["Content-Type"] = "application/json"
        if headers:
            hdrs.update(headers)
        try:
            conn.request(method, path, body=data, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, dict(resp.getheaders()), raw
        finally:
            conn.close()

    def test_index_csp_static_and_traversal_blocked(self):
        st, hdrs, raw = self._req("GET", "/")
        self.assertEqual(st, 200)
        html_text = raw.decode("utf-8")
        self.assertIn("瓜田雷达", html_text)
        self.assertIn('sandbox="allow-scripts allow-downloads allow-modals allow-popups"', html_text)
        csp = hdrs.get("Content-Security-Policy", "")
        self.assertIn("script-src 'self'", csp)
        self.assertIn("style-src 'self'", csp)
        self.assertIn("object-src 'none'", csp)

        st_js, hdrs_js, _ = self._req("GET", "/static/js/main.js")
        self.assertEqual(st_js, 200)
        self.assertIn("javascript", hdrs_js.get("Content-Type", "").lower())

        st_bad, _, _ = self._req("GET", "/static/../server.py")
        self.assertEqual(st_bad, 404)

    def test_profile_workshop_and_lottery_http_end_to_end(self):
        # 1) Workshop daily & blank-code
        st, _, raw = self._req("GET", "/api/workshop/daily?zodiac=aries")
        self.assertEqual(st, 200)
        daily = json.loads(raw)
        self.assertTrue(daily["ok"])
        self.assertEqual(daily["horoscope"]["sign"], "aries")

        st, _, raw = self._req("POST", "/api/workshop/blank-code", {"text": "乾隆", "mode": "fe00"})
        self.assertEqual(st, 200)
        bc = json.loads(raw)
        self.assertEqual(bc["output"], "\uFE00乾隆")
        self.assertEqual(bc["display_width"], 4)

        # 2) Profile lookup + avatar proxy + recent + collage
        with mock.patch.object(gutil, "safe_urlopen", side_effect=_make_fake_urlopen()):
            st, _, raw = self._req("GET", "/api/profile/lookup?q=" + urllib.parse.quote("测试吧友") + "&type=username")
            self.assertEqual(st, 200)
            prof = json.loads(raw)["profile"]
            self.assertEqual(prof["uid"], "245113693")

            st, hdrs, blob = self._req("GET", prof["avatar_url"])
            self.assertEqual(st, 200)
            self.assertEqual(blob, _PNG_1X1)
            self.assertIn("sandbox", hdrs.get("Content-Security-Policy", ""))
            self.assertEqual(hdrs.get("Cache-Control"), "public, max-age=3600")

            st_ne_av, hdrs_ne_av, blob_ne = self._req("GET", "/api/profile/netease-avatar?uid=1")
            self.assertEqual(st_ne_av, 200)
            self.assertEqual(blob_ne, _PNG_1X1)
            self.assertEqual(hdrs_ne_av.get("Cache-Control"), "public, max-age=3600")

            st_bad_av, _, _ = self._req("GET", "/api/profile/avatar?portrait=../etc/passwd")
            self.assertEqual(st_bad_av, 400)

            st, _, raw = self._req("GET", "/api/profile/recent")
            self.assertEqual(st, 200)
            self.assertEqual(len(json.loads(raw)["items"]), 1)

            st, _, raw = self._req("POST", "/api/workshop/collage", {"names": ["测试吧友"]})
            self.assertEqual(st, 200)
            self.assertEqual(len(json.loads(raw)["items"]), 1)

        # 3) Lottery run async job -> poll -> detail -> report CSP -> CSV -> verify
        replies = _sample_replies(25, tid=88776655)
        with mock.patch.object(tp, "fetch_pc_api", return_value=replies):
            st, _, raw = self._req("POST", "/api/lottery/run", {
                "mode": "draw",
                "tid": "88776655",
                "prizes": ["瑞幸=4"],
                "backup": 2,
                "exclude_op": True,
                "seed": "http-lottery-seed",
            })
            self.assertEqual(st, 200)
            job_id = json.loads(raw)["job_id"]

            job = None
            for _ in range(50):
                jst, _, jraw = self._req("GET", "/api/jobs/%s" % job_id)
                self.assertEqual(jst, 200)
                job = json.loads(jraw)["job"]
                if job["status"] in ("done", "error"):
                    break
                time.sleep(0.05)
            self.assertIsNotNone(job)
            self.assertEqual(job["status"], "done", job.get("error"))
            draw_id = job["result"]["draw_id"]

        enc = urllib.parse.quote(draw_id, safe="")
        st, _, raw = self._req("GET", "/api/lottery/draw?id=%s" % enc)
        self.assertEqual(st, 200)
        draw = json.loads(raw)["draw"]
        self.assertEqual(len(draw["winners"]), 4)
        code = draw["winners"][0]["verify_code"]

        st, hdrs, raw = self._req("GET", "/api/lottery/draw/report?id=%s" % enc)
        self.assertEqual(st, 200)
        csp = hdrs.get("Content-Security-Policy", "")
        m = re.search(r"script-src 'nonce-([A-Za-z0-9_\-]+)'", csp)
        self.assertIsNotNone(m, csp)
        self.assertIn('nonce="%s"' % m.group(1), raw.decode("utf-8"))

        st, hdrs, raw = self._req("GET", "/api/lottery/draw/csv?id=%s&kind=winners" % enc)
        self.assertEqual(st, 200)
        self.assertIn("attachment;", hdrs.get("Content-Disposition", ""))
        self.assertIn("瑞幸", raw.decode("utf-8-sig"))

        st, _, raw = self._req("POST", "/api/lottery/verify", {"draw_id": draw_id, "code": code})
        self.assertEqual(st, 200)
        v = json.loads(raw)
        self.assertTrue(v["passed"])
        self.assertTrue(v["code_match"]["matched"])

        for code in ("中文核验码", "TL-1234-ABCD", 42):
            st_invalid, _, raw_invalid = self._req(
                "POST", "/api/lottery/verify", {"draw_id": draw_id, "code": code}
            )
            self.assertEqual(st_invalid, 400, raw_invalid)
            self.assertIn("code", raw_invalid.decode("utf-8"))
        st_empty, _, raw_empty = self._req("POST", "/api/lottery/verify", {"draw_id": draw_id, "code": " "})
        self.assertEqual(st_empty, 200, raw_empty)
        self.assertIsNone(json.loads(raw_empty)["code_match"])

        # 4) CSRF & Content-Type gates apply to new toolbox POST routes
        st_csrf, _, _ = self._req(
            "POST", "/api/workshop/blank-code", {"text": "x"},
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(st_csrf, 403)
        st_ct, _, _ = self._req(
            "POST", "/api/workshop/blank-code", b'{"text":"x"}',
            headers={"Content-Type": "text/plain"},
        )
        self.assertEqual(st_ct, 415)

    def test_auth_token_guards_toolbox_routes(self):
        self.app.auth_token = "top-secret-token"
        st, _, _ = self._req("GET", "/api/workshop/daily")
        self.assertEqual(st, 401)
        st_ok, _, _ = self._req(
            "GET", "/api/workshop/daily",
            headers={"X-Guatan-Token": "top-secret-token"},
        )
        self.assertEqual(st_ok, 200)
        with mock.patch.object(gutil, "safe_urlopen", side_effect=_make_fake_urlopen()):
            st_av, hdrs_av, blob_av = self._req(
                "GET",
                "/api/profile/avatar?portrait=tb.1.aabbccdd.EeFfGg12",
                headers={"X-Guatan-Token": "top-secret-token"},
            )
            self.assertEqual(st_av, 200)
            self.assertEqual(blob_av, _PNG_1X1)
            self.assertEqual(hdrs_av.get("Cache-Control"), "private, max-age=3600")

    def test_sync_lottery_run_validation_blank_code_mode_and_large_verify_body(self):
        # 1) POST /api/lottery/run 非法参数在入队前即同步返回 400 / 404
        st_bad, _, raw_bad = self._req("POST", "/api/lottery/run", {"mode": "draw", "tid": ""})
        self.assertEqual(st_bad, 400, raw_bad)
        st_nf, _, raw_nf = self._req("POST", "/api/lottery/run", {
            "mode": "round", "campaign_id": "campaign:campaign_404404",
        })
        self.assertEqual(st_nf, 404, raw_nf)

        # 2) blank-code 传非字符串 falsy mode（0 / False / []）报 400
        for bad_mode in (0, False, []):
            st_m, _, _ = self._req("POST", "/api/workshop/blank-code", {"text": "x", "mode": bad_mode})
            self.assertEqual(st_m, 400, bad_mode)

        # 3) POST /api/lottery/verify 支持超过 4MB 的请求体（至 16MB 上限）
        replies = _sample_replies(10, tid=776655)
        replies[0]["content"] = "A" * (4 * 1024 * 1024 + 50000)
        opts = {
            "exclude_op": True, "floor_range": None, "require_keyword": "",
            "min_length": 0, "blacklist": [], "weight_by_replies": False,
        }
        participants, stats = lt.build_pool(replies, opts)
        res = lt.run_draw(participants, [{"name": "P", "count": 2}], "big-verify-seed", 1, False, False)
        proof = lt.build_proof(
            tid=776655, source="replies.jsonl", prizes=[{"name": "P", "count": 2}],
            seed="big-verify-seed", allow_repeat=False, backup_count=1, opts=opts,
            stats=stats, replies=replies, participants=participants, result=res,
        )
        jsonl_text = "\n".join(json.dumps(r, ensure_ascii=False, sort_keys=True) for r in replies)
        st_big, _, raw_big = self._req(
            "POST", "/api/lottery/verify", {"proof": proof, "replies_jsonl": jsonl_text},
        )
        self.assertEqual(st_big, 200, raw_big[:200])
        self.assertTrue(json.loads(raw_big)["passed"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
