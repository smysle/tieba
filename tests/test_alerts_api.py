#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""监控规则、提醒收件箱、盯人监控源、邮箱预留配置与安全边界集成测试。"""
from __future__ import annotations

import http.client
import json
import os
import smtplib
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
RADAR_DIR = ROOT / "吃瓜雷达"
for _p in (str(ROOT), str(RADAR_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import app as radar_app          # noqa: E402
from gossip import util as gutil # noqa: E402
from toolbox import ProfileError # noqa: E402


def _make_fake_urlopen():
    def fake_urlopen(req, **kwargs):
        url = req.full_url if hasattr(req, "full_url") else str(req)

        if "home/get/panel" in url:
            payload = {
                "no": 0,
                "error": "成功",
                "data": {
                    "name": "测试吧友",
                    "show_nickname": "测试昵称",
                    "portrait": "tb.1.aabbccdd.EeFfGg12?t=1700000000",
                    "tb_age": "8.5",
                    "post_num": "1024",
                    "sex": "male",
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
                    "tb_age": "8.5",
                    "post_num": 1024,
                    "thread_num": 12,
                    "fans_num": 66,
                    "concern_num": 15,
                    "my_like_num": 8,
                    "intro": "测试签名",
                    "ip_address": "浙江",
                    "total_agree_num": 320,
                    "priv_sets": {"like": 1, "post": 1, "follow": 1},
                },
            }
            return 200, {"Content-Type": "application/json"}, json.dumps(payload, ensure_ascii=False).encode("utf-8")

        if "music.163.com/api/v1/user/detail/" in url:
            payload = {
                "code": 200,
                "profile": {
                    "userId": 1,
                    "nickname": "网易云音乐",
                    "signature": "听见好时光",
                },
            }
            return 200, {"Content-Type": "application/json"}, json.dumps(payload, ensure_ascii=False).encode("utf-8")

        raise AssertionError("Unexpected outbound URL in test: %s" % url)

    return fake_urlopen


class AlertsApiIntegrationTest(unittest.TestCase):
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
        if self.app.profiles is not None:
            self.app.profiles.min_interval = 0.0
            self.app.profiles.cache_ttl = 0.0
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
        hdrs = {"Host": f"127.0.0.1:{self.port}"}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8") if isinstance(body, (dict, list)) else body
            hdrs["Content-Type"] = "application/json"
        elif method == "POST":
            data = b"{}"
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

    def _json_req(self, method: str, path: str, body=None, headers=None):
        st, hdrs, raw = self._req(method, path, body=body, headers=headers)
        return st, hdrs, json.loads(raw.decode("utf-8"))

    # -------------------------------------------------------- 盯人监控源与状态
    def test_explicit_uid_conflict_cannot_use_an_old_profile_snapshot(self):
        uid = "197252"
        self.app.db.record_profile_snapshot({"platform": "tieba", "uid": uid, "username": "历史昵称"})
        conflict = ProfileError("上游返回的身份信息冲突", status_code=502, code="identity_mismatch")
        with mock.patch.object(self.app.profiles, "lookup", side_effect=conflict):
            for route, payload in (
                ("/api/sources", {"kind": "user", "key": uid, "id_type": "uid"}),
                ("/api/rules", {"scope_kind": "user", "scope_key": uid,
                                "id_type": "uid", "auto_add_source": True}),
            ):
                status, _, response = self._json_req("POST", route, payload)
                self.assertEqual(status, 502, response)
                self.assertIn("冲突", response["error"])
        self.assertIsNone(self.app.db.source_by_key("user", uid))
        self.assertEqual(self.app.db.list_watch_rules(), [])

    def test_user_source_creation_lookup_fallback_and_netease_rejected(self):
        with mock.patch.object(gutil, "safe_urlopen", side_effect=_make_fake_urlopen()):
            # 1) 用户名解析为规范数字 uid 并写入 meta["user"]
            st, _, data = self._json_req("POST", "/api/sources", {
                "kind": "user",
                "key": "测试吧友",
                "interval": 180,
            })
            self.assertEqual(st, 200, data)
            self.assertTrue(data["ok"])
            src = data["source"]
            self.assertEqual(src["kind"], "user")
            self.assertEqual(src["key"], "245113693")
            self.assertEqual(src["title"], "用户：测试昵称")
            self.assertEqual(src["interval"], 180)
            umeta = src["meta"]["user"]
            self.assertEqual(umeta["uid"], "245113693")
            self.assertEqual(umeta["username"], "测试吧友")
            self.assertEqual(umeta["nickname"], "测试昵称")
            self.assertEqual(umeta["tieba_uid"], "38426303")
            self.assertEqual(umeta["portrait"], "tb.1.aabbccdd.EeFfGg12")
            self.assertEqual(umeta["ip_address"], "浙江")

            # watch 事件同步写入
            events = self.app.db.list_events(10)
            self.assertTrue(any(e["kind"] == "watch" and "用户：测试昵称" in e["text"] for e in events))

            # 2) 使用 tieba_uid + 自定义标题
            st, _, data = self._json_req("POST", "/api/sources", {
                "kind": "user",
                "key": "38426303",
                "id_type": "tieba_uid",
                "title": "重点关注对象",
            })
            self.assertEqual(st, 200, data)
            self.assertEqual(data["source"]["key"], "245113693")
            self.assertEqual(data["source"]["title"], "重点关注对象")

            # 3) 显式 netease_id -> 400
            st, _, err = self._json_req("POST", "/api/sources", {
                "kind": "user",
                "key": "1",
                "id_type": "netease_id",
            })
            self.assertEqual(st, 400)
            self.assertFalse(err["ok"])
            self.assertIn("贴吧", err["error"])

        # 4) lookup 返回 platform == "netease" -> 400
        with mock.patch.object(
            self.app.profiles,
            "lookup",
            return_value={"platform": "netease", "uid": "1", "nickname": "网易云音乐"},
        ):
            st, _, err = self._json_req("POST", "/api/sources", {
                "kind": "user",
                "key": "1",
            })
            self.assertEqual(st, 400)
            self.assertIn("贴吧", err["error"])

        # 5) 解析失败时只有明确的内部数字 ID 可以直接使用。
        with mock.patch.object(
            self.app.profiles,
            "lookup",
            side_effect=ProfileError("上游限流", status_code=503, code="rate_limited"),
        ):
            for id_type in ("auto", "tieba_uid", "username"):
                st, _, data = self._json_req("POST", "/api/sources", {
                    "kind": "user", "key": "12345678", "id_type": id_type,
                })
                self.assertEqual(st, 503, data)
                self.assertIsNone(self.app.db.source_by_key("user", "12345678"))
            st, _, data = self._json_req("POST", "/api/sources", {
                "id_type": "uid",
                "kind": "user",
                "key": "99887766",
            })
            self.assertEqual(st, 200, data)
            self.assertEqual(data["source"]["key"], "99887766")
            self.assertEqual(data["source"]["meta"]["user"]["uid"], "99887766")

        # 6) 离线时只接受明确的内部数字 ID。
        prev_profiles = self.app.profiles
        try:
            self.app.profiles = None
            for id_type in ("auto", "tieba_uid", "username"):
                st, _, _ = self._json_req("POST", "/api/sources", {
                    "kind": "user", "key": "12345678", "id_type": id_type,
                })
                self.assertEqual(st, 400)
            st, _, data = self._json_req("POST", "/api/sources", {
                "id_type": "uid",
                "kind": "user",
                "key": "88776655",
            })
            self.assertEqual(st, 200, data)
            self.assertEqual(data["source"]["key"], "88776655")

            st, _, err = self._json_req("POST", "/api/sources", {
                "kind": "user",
                "key": "非数字用户名",
            })
            self.assertEqual(st, 400)
            self.assertFalse(err["ok"])
        finally:
            self.app.profiles = prev_profiles

        # 7) 空 key 报 400
        st, _, _ = self._json_req("POST", "/api/sources", {"kind": "user", "key": "   "})
        self.assertEqual(st, 400)

        # 8) GET /api/state 增量暴露 unread_alerts / rules_count / config.notify
        st, _, state = self._json_req("GET", "/api/state")
        self.assertEqual(st, 200)
        self.assertTrue(state["ok"])
        self.assertEqual(state["unread_alerts"], 0)
        self.assertEqual(state["rules_count"], 0)
        self.assertIn("notify", state["config"])
        self.assertIn("email", state["config"]["notify"])
        self.assertIn("stats", state)
        self.assertIn("sources", state)

    # -------------------------------------------------------- 规则 CRUD 与联动建源
    def test_rules_crud_validation_and_auto_add_source(self):
        # 1) 非法 scope_kind -> 400
        st, _, _ = self._json_req("POST", "/api/rules", {
            "scope_kind": "galaxy",
            "ip_filters": ["浙江"],
        })
        self.assertEqual(st, 400)

        # 2) 非 all 范围缺少 scope_key -> 400
        for bad_scope in ("forum", "thread", "user"):
            st, _, _ = self._json_req("POST", "/api/rules", {
                "scope_kind": bad_scope,
                "scope_key": "",
                "ip_filters": ["浙江"],
            })
            self.assertEqual(st, 400, bad_scope)

        # 3) 非 user 范围且三类筛选条件均空（非纯 ip_change）-> 400
        st, _, err = self._json_req("POST", "/api/rules", {
            "scope_kind": "all",
            "target_events": ["post", "reply"],
            "ip_filters": [],
            "user_filters": [],
            "keyword_filters": [],
        })
        self.assertEqual(st, 400)
        self.assertFalse(err["ok"])

        st, _, _ = self._json_req("POST", "/api/rules", {
            "scope_kind": "forum",
            "scope_key": "憨批",
            "target_events": ["post"],
        })
        self.assertEqual(st, 400)

        # 4) 非法 target_events / notify_channels -> 400
        st, _, _ = self._json_req("POST", "/api/rules", {
            "scope_kind": "all",
            "ip_filters": ["浙江"],
            "target_events": ["unknown_ev"],
        })
        self.assertEqual(st, 400)

        st, _, _ = self._json_req("POST", "/api/rules", {
            "scope_kind": "all",
            "ip_filters": ["浙江"],
            "notify_channels": ["sms"],
        })
        self.assertEqual(st, 400)

        # 5) 仅监听 ip_change 允许无 filter 创建
        st, _, ip_only = self._json_req("POST", "/api/rules", {
            "scope_kind": "all",
            "target_events": ["ip_change"],
            "cooldown_sec": 999999,
        })
        self.assertEqual(st, 200, ip_only)
        self.assertEqual(ip_only["rule"]["target_events"], ["ip_change"])
        self.assertEqual(ip_only["rule"]["cooldown_sec"], 86400)

        # 6) auto_add_source=True 联动创建 forum 监控源 + 字符串筛选清洗去重
        st, _, res_forum = self._json_req("POST", "/api/rules", {
            "scope_kind": "forum",
            "scope_key": "贴吧：憨批",
            "target_events": ["post", "reply"],
            "ip_filters": "浙江, 广东，浙江",
            "keyword_filters": ["抽奖", "抽奖", " 瑞幸 "],
            "cooldown_sec": 30,
            "auto_add_source": True,
        })
        self.assertEqual(st, 200, res_forum)
        rule1 = res_forum["rule"]
        self.assertEqual(rule1["scope_kind"], "forum")
        self.assertEqual(rule1["scope_key"], "憨批")
        self.assertEqual(rule1["ip_filters"], ["浙江", "广东"])
        self.assertEqual(rule1["keyword_filters"], ["抽奖", "瑞幸"])
        self.assertTrue(rule1["name"])
        self.assertIn("source", res_forum)
        forum_src = res_forum["source"]
        self.assertEqual(forum_src["kind"], "forum")
        self.assertEqual(forum_src["key"], "憨批")

        # 7) 已有源被用户自定义并暂停后，新规则 auto_add_source=True 不覆盖原配置，仅启用并 kick
        self.app.db.update_source(
            int(forum_src["id"]),
            title="自定义吧名",
            note="保留备注",
            interval=600,
            enabled=0,
            status="paused",
        )
        with mock.patch.object(self.app.monitor, "kick") as mock_kick:
            st, _, res_forum2 = self._json_req("POST", "/api/rules", {
                "name": "二号规则",
                "scope_kind": "forum",
                "scope_key": "憨批",
                "ip_filters": ["上海"],
                "auto_add_source": True,
            })
            self.assertEqual(st, 200, res_forum2)
            mock_kick.assert_called_once_with(int(forum_src["id"]))
        reloaded_src = self.app.db.get_source(int(forum_src["id"]))
        self.assertEqual(reloaded_src["title"], "自定义吧名")
        self.assertEqual(reloaded_src["note"], "保留备注")
        self.assertEqual(reloaded_src["interval"], 600)
        self.assertEqual(reloaded_src["enabled"], 1)

        # 8) scope_kind="thread" 解析贴吧 URL + auto_add_source
        st, _, res_thread = self._json_req("POST", "/api/rules", {
            "scope_kind": "thread",
            "scope_key": "https://tieba.baidu.com/p/1122334455",
            "user_filters": "路人甲, 12345",
            "auto_add_source": True,
        })
        self.assertEqual(st, 200, res_thread)
        self.assertEqual(res_thread["rule"]["scope_key"], "1122334455")
        self.assertEqual(res_thread["source"]["kind"], "thread")
        self.assertEqual(res_thread["source"]["key"], "1122334455")

        # 9) scope_kind="user" 无筛选条件允许 + 用户名解析 + auto_add_source
        with mock.patch.object(gutil, "safe_urlopen", side_effect=_make_fake_urlopen()):
            st, _, res_user = self._json_req("POST", "/api/rules", {
                "scope_kind": "user",
                "scope_key": "测试吧友",
                "target_events": ["post", "reply", "ip_change"],
                "auto_add_source": True,
            })
            self.assertEqual(st, 200, res_user)
            self.assertEqual(res_user["rule"]["scope_key"], "245113693")
            self.assertEqual(res_user["source"]["kind"], "user")
            self.assertEqual(res_user["source"]["key"], "245113693")

        # 10) scope_kind="all" + watch_forum / watch_user 便捷建源，以及 watch_user 网易云拦截不落脏规则
        st, _, res_all_wf = self._json_req("POST", "/api/rules", {
            "scope_kind": "all",
            "ip_filters": ["北京"],
            "auto_add_source": True,
            "watch_forum": "贴吧：nba",
        })
        self.assertEqual(st, 200, res_all_wf)
        self.assertEqual(res_all_wf["source"]["kind"], "forum")
        self.assertEqual(res_all_wf["source"]["key"], "nba")

        st_bad_wu, _, _ = self._json_req("POST", "/api/rules", {
            "scope_kind": "all",
            "ip_filters": ["北京"],
            "auto_add_source": True,
            "watch_user": "1",
            "id_type": "netease_id",
        })
        self.assertEqual(st_bad_wu, 400)

        with mock.patch.object(gutil, "safe_urlopen", side_effect=_make_fake_urlopen()):
            st, _, res_all_wu = self._json_req("POST", "/api/rules", {
                "scope_kind": "all",
                "ip_filters": ["四川"],
                "auto_add_source": True,
                "watch_user": "测试吧友",
            })
            self.assertEqual(st, 200, res_all_wu)
            self.assertEqual(res_all_wu["source"]["kind"], "user")
            self.assertEqual(res_all_wu["source"]["key"], "245113693")

        # 11) GET /api/rules（被拦截的 netease watch_user 未留下孤儿规则）
        st, _, listed = self._json_req("GET", "/api/rules")
        self.assertEqual(st, 200)
        self.assertEqual(len(listed["rules"]), 7)

        # 12) POST /api/rules/<id> 更新、清空全部筛选条件报 400 及 404
        st_empty_upd, _, _ = self._json_req("POST", f"/api/rules/{rule1['id']}", {
            "ip_filters": [],
            "user_filters": [],
            "keyword_filters": [],
        })
        self.assertEqual(st_empty_upd, 400)

        st, _, upd = self._json_req("POST", f"/api/rules/{rule1['id']}", {
            "name": "更新后规则",
            "ip_filters": ["江苏", "浙江"],
            "cooldown_sec": 120,
            "enabled": False,
        })
        self.assertEqual(st, 200, upd)
        self.assertEqual(upd["rule"]["name"], "更新后规则")
        self.assertEqual(upd["rule"]["ip_filters"], ["江苏", "浙江"])
        self.assertEqual(upd["rule"]["cooldown_sec"], 120)
        self.assertFalse(upd["rule"]["enabled"])

        st_404, _, _ = self._json_req("POST", "/api/rules/999999", {"name": "不存在"})
        self.assertEqual(st_404, 404)

        # 13) POST /api/rules/<id>/toggle 启停 + 404
        st, _, tog = self._json_req("POST", f"/api/rules/{rule1['id']}/toggle", {})
        self.assertEqual(st, 200)
        self.assertTrue(tog["enabled"])
        self.assertTrue(tog["rule"]["enabled"])

        st, _, tog2 = self._json_req("POST", f"/api/rules/{rule1['id']}/toggle", {})
        self.assertEqual(st, 200)
        self.assertFalse(tog2["enabled"])

        st_t404, _, _ = self._json_req("POST", "/api/rules/999999/toggle", {})
        self.assertEqual(st_t404, 404)

        # 14) DELETE /api/rules/<id> 删除 + 404
        st, _, del_res = self._json_req("DELETE", f"/api/rules/{rule1['id']}")
        self.assertEqual(st, 200)
        self.assertTrue(del_res["ok"])

        st_d404, _, _ = self._json_req("DELETE", f"/api/rules/{rule1['id']}")
        self.assertEqual(st_d404, 404)

    # -------------------------------------------------------- 提醒收件箱全流程
    def test_alerts_inbox_lifecycle_filtering_and_summary(self):
        # 初始 summary
        st, _, summary0 = self._json_req("GET", "/api/alerts/summary")
        self.assertEqual(st, 200)
        self.assertEqual(summary0["unread"], 0)
        self.assertEqual(summary0["total"], 0)
        self.assertEqual(summary0["rules_count"], 0)
        self.assertEqual(summary0["enabled_rules"], 0)
        self.assertFalse(summary0["email_enabled"])
        self.assertFalse(summary0["email_configured"])
        self.assertTrue(summary0["browser_notify"])
        self.assertFalse(summary0["monitor_running"])

        # 创建两条规则（1 启用、1 停用）
        _, _, r1_res = self._json_req("POST", "/api/rules", {
            "name": "浙江发帖规则",
            "scope_kind": "forum",
            "scope_key": "憨批",
            "ip_filters": ["浙江"],
        })
        r1 = r1_res["rule"]
        _, _, r2_res = self._json_req("POST", "/api/rules", {
            "name": "上海回帖规则",
            "scope_kind": "all",
            "ip_filters": ["上海"],
            "enabled": False,
        })
        r2 = r2_res["rule"]

        # POST /api/alerts/test（不存在规则 -> 404）
        st_nf, _, _ = self._json_req("POST", "/api/alerts/test", {"rule_id": 99999})
        self.assertEqual(st_nf, 404)

        # 触发两条测试提醒（指定 r1 + 不指定规则）
        st, _, t1 = self._json_req("POST", "/api/alerts/test", {"rule_id": r1["id"]})
        self.assertEqual(st, 200, t1)
        a1 = t1["alert"]
        self.assertEqual(a1["rule_id"], r1["id"])
        self.assertFalse(a1["read"])
        self.assertTrue(a1["email_subject"])
        self.assertTrue(a1["email_body"])
        self.assertEqual(t1["unread"], 1)

        st, _, t2 = self._json_req("POST", "/api/alerts/test", {})
        self.assertEqual(st, 200, t2)
        a2 = t2["alert"]
        self.assertEqual(t2["unread"], 2)

        # summary 检查
        st, _, summary1 = self._json_req("GET", "/api/alerts/summary")
        self.assertEqual(st, 200)
        self.assertEqual(summary1["unread"], 2)
        self.assertEqual(summary1["total"], 2)
        self.assertEqual(summary1["rules_count"], 2)
        self.assertEqual(summary1["enabled_rules"], 1)

        # GET /api/alerts 全量与筛选
        st, _, inbox = self._json_req("GET", "/api/alerts?limit=50")
        self.assertEqual(st, 200)
        self.assertEqual(len(inbox["alerts"]), 2)
        self.assertEqual(inbox["unread"], 2)
        self.assertEqual(inbox["total"], 2)
        self.assertEqual(len(inbox["rules"]), 2)
        self.assertIn("sources", inbox)
        self.assertIn("notify", inbox)
        self.assertIn("monitor", inbox)

        st, _, by_rule = self._json_req("GET", f"/api/alerts?rule_id={r1['id']}")
        self.assertEqual(st, 200)
        self.assertEqual(len(by_rule["alerts"]), 1)
        self.assertEqual(by_rule["alerts"][0]["id"], a1["id"])

        st, _, by_limit = self._json_req("GET", "/api/alerts?limit=1")
        self.assertEqual(st, 200)
        self.assertEqual(len(by_limit["alerts"]), 1)

        st, _, by_kind_hit = self._json_req("GET", "/api/alerts?kind=post")
        self.assertEqual(st, 200)
        self.assertEqual(len(by_kind_hit["alerts"]), 2)

        st, _, by_kind_miss = self._json_req("GET", "/api/alerts?kind=ip_change")
        self.assertEqual(st, 200)
        self.assertEqual(by_kind_miss["alerts"], [])

        # 畸形路径严格 404
        for method, bad_path, payload in (
            ("GET", "/api/alerts/unknown", None),
            ("POST", "/api/alerts/1/unknown", {}),
            ("DELETE", "/api/alerts/abc", None),
            ("DELETE", "/api/rules/abc", None),
        ):
            st_bad, _, _ = self._req(method, bad_path, body=payload)
            self.assertEqual(st_bad, 404, (method, bad_path))

        # 单条标已读 / 未读 + 404
        st, _, mr = self._json_req("POST", f"/api/alerts/{a1['id']}/read", {"read": True})
        self.assertEqual(st, 200)
        self.assertTrue(mr["read"])
        self.assertEqual(mr["unread"], 1)

        st, _, unread_list = self._json_req("GET", "/api/alerts?unread=1")
        self.assertEqual(st, 200)
        self.assertEqual([x["id"] for x in unread_list["alerts"]], [a2["id"]])

        st, _, mu = self._json_req("POST", f"/api/alerts/{a1['id']}/read", {"read": False})
        self.assertEqual(st, 200)
        self.assertFalse(mu["read"])
        self.assertEqual(mu["unread"], 2)

        st_mr404, _, _ = self._json_req("POST", "/api/alerts/999999/read", {"read": True})
        self.assertEqual(st_mr404, 404)

        # 全部已读
        st, _, ra = self._json_req("POST", "/api/alerts/read-all", {})
        self.assertEqual(st, 200)
        self.assertEqual(ra["updated"], 2)
        self.assertEqual(ra["unread"], 0)

        # 再生成 1 条未读，清空已读（read_only=True）只删 2 条已读、保留 1 条未读
        _, _, t3 = self._json_req("POST", "/api/alerts/test", {"rule_id": r2["id"]})
        a3 = t3["alert"]
        st, _, clr_read = self._json_req("POST", "/api/alerts/clear", {"read_only": True})
        self.assertEqual(st, 200)
        self.assertEqual(clr_read["deleted"], 2)
        self.assertEqual(clr_read["unread"], 1)

        # 删除单条 + 重复删 404
        st, _, da = self._json_req("DELETE", f"/api/alerts/{a3['id']}")
        self.assertEqual(st, 200)
        self.assertEqual(da["unread"], 0)
        st_da404, _, _ = self._json_req("DELETE", f"/api/alerts/{a3['id']}")
        self.assertEqual(st_da404, 404)

        # 再生成 2 条后清空全部（read_only=False）
        self._json_req("POST", "/api/alerts/test", {})
        self._json_req("POST", "/api/alerts/test", {})
        st, _, clr_all = self._json_req("POST", "/api/alerts/clear", {"read_only": False})
        self.assertEqual(st, 200)
        self.assertEqual(clr_all["deleted"], 2)
        self.assertEqual(clr_all["unread"], 0)

    # -------------------------------------------------------- 邮箱预留配置与安全
    def test_notify_config_secret_protection_ssrf_and_test_email_preview(self):
        # 1) 保存邮箱配置：密码脱敏回显、不回显明文、subject_prefix 清洗 CRLF
        st, _, cfg_res = self._json_req("POST", "/api/config", {
            "notify": {
                "browser_notify": False,
                "email": {
                    "enabled": False,
                    "smtp_host": "smtp.qq.com",
                    "smtp_port": 465,
                    "security": "ssl",
                    "username": "bot@qq.com",
                    "password": "smtp-secret-pass-9876",
                    "from_addr": "bot@qq.com",
                    "to_addrs": "alice@example.com, bob@example.com, alice@example.com",
                    "subject_prefix": "[吃瓜提醒]\r\nBcc: evil@attacker.test",
                },
            }
        })
        self.assertEqual(st, 200, cfg_res)
        notify_pub = cfg_res["config"]["notify"]
        self.assertFalse(notify_pub["browser_notify"])
        email_pub = notify_pub["email"]
        self.assertNotIn("password", email_pub)
        self.assertNotIn("smtp-secret-pass-9876", json.dumps(cfg_res))
        self.assertTrue(email_pub["has_password"])
        self.assertEqual(email_pub["password_hint"], "***9876")
        self.assertEqual(email_pub["smtp_host"], "smtp.qq.com")
        self.assertEqual(email_pub["smtp_port"], 465)
        self.assertEqual(email_pub["to_addrs"], ["alice@example.com", "bob@example.com"])
        self.assertNotIn("\r", email_pub["subject_prefix"])
        self.assertNotIn("\n", email_pub["subject_prefix"])

        # 2) password 留空且 host/username 未变 -> 保留旧密码
        st, _, cfg2 = self._json_req("POST", "/api/config", {
            "notify": {
                "browser_notify": True,
                "email": {
                    "smtp_host": "smtp.qq.com",
                    "username": "bot@qq.com",
                    "password": "",
                },
            }
        })
        self.assertEqual(st, 200)
        self.assertTrue(cfg2["config"]["notify"]["browser_notify"])
        self.assertTrue(cfg2["config"]["notify"]["email"]["has_password"])
        self.assertEqual(cfg2["config"]["notify"]["email"]["password_hint"], "***9876")

        # 3) 更改 smtp_host 且未传新 password -> 自动清除旧密码防窃取
        st, _, cfg3 = self._json_req("POST", "/api/config", {
            "notify": {
                "email": {
                    "smtp_host": "smtp.163.com",
                },
            }
        })
        self.assertEqual(st, 200)
        self.assertFalse(cfg3["config"]["notify"]["email"]["has_password"])
        self.assertEqual(cfg3["config"]["notify"]["email"]["password_hint"], "")
        stored = self.app.db.get_config("notify", {}) or {}
        self.assertEqual((stored.get("email") or {}).get("password", ""), "")

        # 4) 更改 username 且未传新 password -> 同样自动清除旧密码
        self._json_req("POST", "/api/config", {
            "notify": {"email": {"password": "another-secret-4321"}},
        })
        st, _, cfg4 = self._json_req("POST", "/api/config", {
            "notify": {"email": {"username": "other@163.com"}},
        })
        self.assertEqual(st, 200)
        self.assertFalse(cfg4["config"]["notify"]["email"]["has_password"])

        # 5) __clear__ 显式清除密码
        self._json_req("POST", "/api/config", {
            "notify": {"email": {"password": "clear-me-1111"}},
        })
        st, _, cfg5 = self._json_req("POST", "/api/config", {
            "notify": {"email": {"password": "__clear__"}},
        })
        self.assertEqual(st, 200)
        self.assertFalse(cfg5["config"]["notify"]["email"]["has_password"])
        self.assertEqual(cfg5["config"]["notify"]["email"]["password_hint"], "")

        # 6) CRLF 头部注入与非法端口/安全模式拦截 400
        for bad_email in (
            {"from_addr": "bot@qq.com\r\nBcc: evil@example.com"},
            {"to_addrs": "ok@example.com\nCc: evil@example.com"},
            {"to_addrs": ["ok@example.com", "bad@example.com\r\nBcc: x@y.com"]},
            {"smtp_host": "smtp.qq.com evil"},
            {"smtp_port": 0},
            {"smtp_port": 70000},
            {"smtp_port": "not-a-port"},
            {"security": "plain"},
        ):
            st, _, _ = self._json_req("POST", "/api/config", {"notify": {"email": bad_email}})
            self.assertEqual(st, 400, bad_email)

        # 7) 私网 / 云元数据 SMTP 主机拦截 400
        # 云元数据地址始终拦截 400
        st_meta, _, _ = self._json_req("POST", "/api/config", {
            "notify": {"email": {"enabled": True, "smtp_host": "169.254.169.254"}},
        })
        self.assertEqual(st_meta, 400)

        # 开启 GUATAN_BLOCK_PRIVATE_BASE_URL=1 时，回环/内网地址严格拦截 400
        with mock.patch.dict(os.environ, {"GUATAN_BLOCK_PRIVATE_BASE_URL": "1"}):
            for priv_host in ("127.0.0.1", "10.0.0.1", "192.168.1.10"):
                st_priv, _, _ = self._json_req("POST", "/api/config", {
                    "notify": {"email": {"enabled": True, "smtp_host": priv_host}},
                })
                self.assertEqual(st_priv, 400, priv_host)

        # 8) POST /api/notify/test-email 在邮箱未启用时返回 preview_only=True，绝不发起 SMTP 连接
        with mock.patch.object(smtplib, "SMTP", side_effect=AssertionError("SMTP should not be called")), \
                mock.patch.object(smtplib, "SMTP_SSL", side_effect=AssertionError("SMTP_SSL should not be called")):
            st, _, res = self._json_req("POST", "/api/notify/test-email", {})
            self.assertEqual(st, 200, res)
            self.assertTrue(res["ok"])
            result = res["result"]
            self.assertTrue(result["ok"])
            self.assertTrue(result["preview_only"])
            self.assertTrue(result.get("subject"))
            self.assertTrue(result.get("body"))

    # -------------------------------------------------------- 鉴权与 CSRF 安全边界
    def test_auth_token_and_csrf_guards_new_routes(self):
        # 1) 跨站 Sec-Fetch-Site: cross-site -> 403
        for method, path, body in (
            ("POST", "/api/rules", {"scope_kind": "all", "ip_filters": ["浙江"]}),
            ("POST", "/api/alerts/test", {}),
            ("POST", "/api/alerts/read-all", {}),
            ("POST", "/api/alerts/clear", {"read_only": True}),
            ("POST", "/api/alerts/1/read", {"read": True}),
            ("POST", "/api/rules/1/toggle", {}),
            ("POST", "/api/notify/test-email", {}),
            ("DELETE", "/api/alerts/1", None),
            ("DELETE", "/api/rules/1", None),
        ):
            st, _, _ = self._req(
                method, path, body=body,
                headers={"Sec-Fetch-Site": "cross-site"},
            )
            self.assertEqual(st, 403, (method, path))

        # 2) 不匹配 Origin -> 403；非 JSON Content-Type -> 415；非法 Host -> 403
        st_orig, _, _ = self._req(
            "POST", "/api/alerts/test", {},
            headers={"Origin": "http://evil.example:9999"},
        )
        self.assertEqual(st_orig, 403)

        st_ct, _, _ = self._req(
            "POST", "/api/alerts/test", b"{}",
            headers={"Content-Type": "text/plain"},
        )
        self.assertEqual(st_ct, 415)

        st_host, _, _ = self._req(
            "GET", "/api/alerts/summary",
            headers={"Host": "evil.rebind.example"},
        )
        self.assertEqual(st_host, 403)

        # 3) 开启 GUATAN_TOKEN 时新接口全部严格受 401 保护
        self.app.auth_token = "alerts-secret-token"
        guarded = (
            ("GET", "/api/alerts/summary", None),
            ("GET", "/api/alerts", None),
            ("GET", "/api/rules", None),
            ("POST", "/api/rules", {"scope_kind": "all", "ip_filters": ["浙江"]}),
            ("POST", "/api/alerts/test", {}),
            ("POST", "/api/alerts/read-all", {}),
            ("POST", "/api/alerts/clear", {"read_only": True}),
            ("POST", "/api/notify/test-email", {}),
            ("DELETE", "/api/alerts/1", None),
            ("DELETE", "/api/rules/1", None),
        )
        for method, path, body in guarded:
            st_no, _, _ = self._req(method, path, body=body)
            self.assertEqual(st_no, 401, ("no-token", method, path))
            st_bad, _, _ = self._req(
                method, path, body=body,
                headers={"Authorization": "Bearer wrong-token"},
            )
            self.assertEqual(st_bad, 401, ("wrong-token", method, path))

        # 合法令牌通过鉴权
        st_ok, _, data = self._json_req(
            "GET", "/api/alerts/summary",
            headers={"X-Guatan-Token": "alerts-secret-token"},
        )
        self.assertEqual(st_ok, 200)
        self.assertTrue(data["ok"])

        st_ok2, _, data2 = self._json_req(
            "POST", "/api/alerts/test", {},
            headers={"Authorization": "Bearer alerts-secret-token"},
        )
        self.assertEqual(st_ok2, 200)
        self.assertTrue(data2["ok"])

        # 4) /covers/* 与 /media/* 同样受 Token 保护；通过 POST /api/auth/session 换取 HttpOnly Cookie 后可只读访问
        png = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
            b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        with open(os.path.join(self.app.covers_dir, "guard.png"), "wb") as fh:
            fh.write(png)
        with open(os.path.join(self.app.media_dir, "guard.png"), "wb") as fh:
            fh.write(png)
        self.app.db.upsert_thread({"tid": 101})
        self.app.db.save_report({"tid": 101, "cover": "/covers/guard.png"})
        self.app.db.add_media([{"tid": 101, "floor": 1, "pic_id": "guard"}])
        self.app.db.update_media(self.app.db.media_rows(101)[0]["id"],
                                 path=os.path.join(self.app.media_dir, "guard.png"))

        for asset_path in ("/covers/guard.png", "/media/guard.png"):
            st_no, _, _ = self._req("GET", asset_path)
            self.assertEqual(st_no, 401, asset_path)

        # POST /api/auth/session 无令牌 401；有令牌签发 HttpOnly; SameSite=Strict Cookie（HTTPS 追加 Secure）
        st_ses_no, _, _ = self._req("POST", "/api/auth/session", {})
        self.assertEqual(st_ses_no, 401)

        st_ses, ses_hdrs, ses_data = self._json_req(
            "POST",
            "/api/auth/session",
            {},
            headers={"X-Guatan-Token": "alerts-secret-token", "X-Forwarded-Proto": "https"},
        )
        self.assertEqual(st_ses, 200)
        self.assertTrue(ses_data["ok"])
        set_cookie = ses_hdrs.get("Set-Cookie") or ses_hdrs.get("set-cookie") or ""
        self.assertIn("guatan_session=", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)
        self.assertIn("Secure", set_cookie)
        cookie_pair = set_cookie.split(";", 1)[0]

        # 会话 Cookie 允许 GET/HEAD 加载受保护静态资源与只读 API
        for ok_path in ("/covers/guard.png", "/media/guard.png", "/api/alerts/summary"):
            st_ck, _, _ = self._req("GET", ok_path, headers={"Cookie": cookie_pair})
            self.assertEqual(st_ck, 200, ok_path)
        st_hd, _, _ = self._req("HEAD", "/covers/guard.png", headers={"Cookie": cookie_pair})
        self.assertEqual(st_hd, 200)

        # 写操作（POST / DELETE）拒绝仅凭会话 Cookie，仍强制要求 Token 请求头
        st_post_ck, _, _ = self._req("POST", "/api/alerts/test", {}, headers={"Cookie": cookie_pair})
        self.assertEqual(st_post_ck, 401)
        st_del_ck, _, _ = self._req("DELETE", "/api/alerts/1", headers={"Cookie": cookie_pair})
        self.assertEqual(st_del_ck, 401)

        # POST /api/auth/logout 清除会话 Cookie（Max-Age=0）
        st_out, out_hdrs, out_data = self._json_req("POST", "/api/auth/logout", {})
        self.assertEqual(st_out, 200)
        self.assertTrue(out_data["ok"])
        clr_cookie = out_hdrs.get("Set-Cookie") or out_hdrs.get("set-cookie") or ""
        self.assertIn("Max-Age=0", clr_cookie)

    def test_config_atomicity_smtp_downgrade_strict_types_and_rules_pagination(self):
        # 1) 非 dict 配置段报 400
        for bad_cfg in ({"llm": "bad"}, {"monitor": []}, {"tieba": 123}):
            st, _, _ = self._json_req("POST", "/api/config", bad_cfg)
            self.assertEqual(st, 400, bad_cfg)

        # 2) 原子写：同一请求后段校验失败，前段配置绝不落库
        self._json_req("POST", "/api/config", {"monitor": {"max_pages": 40}})
        st_fail, _, _ = self._json_req("POST", "/api/config", {
            "monitor": {"max_pages": 99},
            "notify": {"email": {"smtp_port": 70000}},
        })
        self.assertEqual(st_fail, 400)
        self.assertEqual((self.app.db.get_config("monitor", {}) or {}).get("max_pages"), 40)

        # 3) SMTP 改端口或降级为 security=none 未传新密码时自动清除旧密码；合法换行 to_addrs 通过，非法邮箱 400
        st_ok, _, cfg_ok = self._json_req("POST", "/api/config", {
            "notify": {
                "email": {
                    "enabled": "false",
                    "smtp_host": "smtp.qq.com",
                    "smtp_port": 465,
                    "security": "ssl",
                    "username": "bot@qq.com",
                    "password": "secret-pass-001",
                    "from_addr": "bot@qq.com",
                    "to_addrs": "a@example.com\nb@example.com",
                }
            }
        })
        self.assertEqual(st_ok, 200, cfg_ok)
        self.assertFalse(cfg_ok["config"]["notify"]["email"]["enabled"])
        self.assertEqual(cfg_ok["config"]["notify"]["email"]["to_addrs"], ["a@example.com", "b@example.com"])
        self.assertTrue(cfg_ok["config"]["notify"]["email"]["has_password"])

        # 改 smtp_port 清旧密码
        st_p, _, cfg_p = self._json_req("POST", "/api/config", {"notify": {"email": {"smtp_port": 587}}})
        self.assertEqual(st_p, 200)
        self.assertFalse(cfg_p["config"]["notify"]["email"]["has_password"])

        # 降级 security 为 none 清旧密码
        self._json_req("POST", "/api/config", {"notify": {"email": {"password": "secret-pass-002"}}})
        st_d, _, cfg_d = self._json_req("POST", "/api/config", {"notify": {"email": {"security": "none"}}})
        self.assertEqual(st_d, 200)
        self.assertFalse(cfg_d["config"]["notify"]["email"]["has_password"])

        # 非法邮箱地址报 400；默认禁用私网 SMTP
        for bad_addr in ({"from_addr": "not-an-email"}, {"to_addrs": "bad-addr"}, {"enabled": True, "smtp_host": "127.0.0.1"}):
            st_ba, _, _ = self._json_req("POST", "/api/config", {"notify": {"email": bad_addr}})
            self.assertEqual(st_ba, 400, bad_addr)

        # 4) 严格 bool 校验：{"rule_id": false} 报 400
        st_bool, _, _ = self._json_req("POST", "/api/alerts/test", {"rule_id": False})
        self.assertEqual(st_bool, 400)

        # 5) 吧名自动剥离尾部「吧」且禁止 forum/thread 仅勾选 ip_change
        st_f, _, res_f = self._json_req("POST", "/api/rules", {
            "scope_kind": "forum",
            "scope_key": "贴吧：孙笑川吧",
            "ip_filters": ["四川"],
        })
        self.assertEqual(st_f, 200, res_f)
        self.assertEqual(res_f["rule"]["scope_key"], "孙笑川")
        self.assertNotIn("吧吧", res_f["rule"]["name"])

        for bad_scope in ("forum", "thread"):
            st_ip, _, _ = self._json_req("POST", "/api/rules", {
                "scope_kind": bad_scope,
                "scope_key": "12345" if bad_scope == "thread" else "测试",
                "target_events": ["ip_change"],
            })
            self.assertEqual(st_ip, 400, bad_scope)

        # 6) GET /api/alerts?rule_id=invalid 报 400，支持 offset 分页
        st_inv, _, _ = self._json_req("GET", "/api/alerts?rule_id=invalid")
        self.assertEqual(st_inv, 400)

        _, _, t1 = self._json_req("POST", "/api/alerts/test", {})
        _, _, t2 = self._json_req("POST", "/api/alerts/test", {})
        st_p0, _, p0 = self._json_req("GET", "/api/alerts?limit=1&offset=0")
        st_p1, _, p1 = self._json_req("GET", "/api/alerts?limit=1&offset=1")
        self.assertEqual(st_p0, 200)
        self.assertEqual(st_p1, 200)
        self.assertEqual(len(p0["alerts"]), 1)
        self.assertEqual(len(p1["alerts"]), 1)
        self.assertNotEqual(p0["alerts"][0]["id"], p1["alerts"][0]["id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
