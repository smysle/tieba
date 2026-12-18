#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import hashlib
import ipaddress
import json
import os
import smtplib
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gossip import db as db_mod, image, monitor, notifier, prompts, render, summarize, tieba, util, vision  # noqa: E402


class DbAlertsAndMigrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "alerts.db")
        self.db = db_mod.Db(self.db_path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_legacy_floors_ip_address_migration_and_upsert(self):
        legacy_path = os.path.join(self.tmp.name, "legacy.db")
        conn = sqlite3.connect(legacy_path)
        conn.executescript(
            """
            CREATE TABLE floors (
                tid INTEGER NOT NULL,
                floor INTEGER NOT NULL DEFAULT 0,
                sub_id INTEGER NOT NULL DEFAULT 0,
                user_id INTEGER DEFAULT 0,
                user_name TEXT DEFAULT '',
                content TEXT DEFAULT '',
                ts INTEGER DEFAULT 0,
                is_op INTEGER DEFAULT 0,
                likes INTEGER DEFAULT 0,
                sub_count INTEGER DEFAULT 0,
                images INTEGER DEFAULT 0,
                first_seen REAL DEFAULT 0,
                last_seen REAL DEFAULT 0,
                starred INTEGER DEFAULT 0,
                deleted INTEGER DEFAULT 0,
                PRIMARY KEY (tid, floor, sub_id)
            );
            INSERT INTO floors (tid, floor, sub_id, user_id, user_name, content, ts)
            VALUES (100, 1, 0, 11, '老用户', '旧内容', 1700000000);
            """
        )
        conn.commit()
        conn.close()

        migrated = db_mod.Db(legacy_path)
        try:
            cols = [r["name"] for r in migrated._all("PRAGMA table_info(floors)")]
            self.assertIn("ip_address", cols)

            # 更新已有楼层补充 IP 属地，并新增带 IP 的楼层与楼中楼
            new_rows = migrated.upsert_floors(100, [
                {"floor": 1, "sub_id": 0, "user_id": 11, "user": "老用户",
                 "content": "旧内容", "ts": 1700000000, "ip_address": "浙江"},
                {"floor": 2, "sub_id": 0, "user_id": 22, "user": "新用户",
                 "content": "二楼发言", "ts": 1700000100, "ip_address": "广东"},
                {"floor": 2, "sub_id": 901, "user_id": 33, "user": "子楼用户",
                 "content": "楼中楼", "ts": 1700000200, "ip_address": "上海"},
            ])
            self.assertEqual(len(new_rows), 2)

            # 空 ip_address 不覆盖已有非空值
            migrated.upsert_floors(100, [
                {"floor": 1, "sub_id": 0, "user_id": 11, "user": "",
                 "content": "", "ip_address": ""},
            ])
            grouped = migrated.grouped_floors(100)
            self.assertEqual(grouped[0]["ip_address"], "浙江")
            self.assertEqual(grouped[1]["ip_address"], "广东")
            self.assertEqual(grouped[1]["subs"][0]["ip_address"], "上海")

            # 非空新 ip_address 覆盖旧值
            migrated.upsert_floors(100, [
                {"floor": 1, "sub_id": 0, "user_id": 11, "user": "老用户",
                 "content": "旧内容", "ip_address": "北京"},
            ])
            self.assertEqual(migrated.list_floor_rows(100, include_subs=False)[0]["ip_address"], "北京")
        finally:
            migrated.close()

    def test_watch_rules_crud_and_hit_counter(self):
        r1 = self.db.add_watch_rule({
            "name": "浙江IP盯帖",
            "enabled": True,
            "scope_kind": "forum",
            "scope_key": "测试吧",
            "target_events": ["post", "reply"],
            "ip_filters": ["浙江", "广东"],
            "user_filters": [],
            "keyword_filters": ["实锤"],
            "notify_channels": ["in_app", "email"],
            "cooldown_sec": 120,
            "meta": {"note": "vip"},
        })
        self.assertIsInstance(r1["id"], int)
        self.assertIs(r1["enabled"], True)
        self.assertEqual(r1["ip_filters"], ["浙江", "广东"])
        self.assertEqual(r1["keyword_filters"], ["实锤"])
        self.assertEqual(r1["meta"], {"note": "vip"})
        self.assertEqual(r1["hit_count"], 0)

        r2 = self.db.add_watch_rule({
            "name": "禁用规则",
            "enabled": False,
            "scope_kind": "all",
            "ip_filters": ["上海"],
        })
        self.assertIs(r2["enabled"], False)
        self.assertEqual(len(self.db.list_watch_rules()), 2)
        self.assertEqual([r["id"] for r in self.db.list_watch_rules(enabled_only=True)], [r1["id"]])

        updated = self.db.update_watch_rule(
            r1["id"], name="浙江IP盯帖v2", enabled=False, ip_filters=["浙江"], cooldown_sec=30
        )
        self.assertIsNotNone(updated)
        self.assertEqual(updated["name"], "浙江IP盯帖v2")
        self.assertIs(updated["enabled"], False)
        self.assertEqual(updated["ip_filters"], ["浙江"])
        self.assertEqual(updated["cooldown_sec"], 30)
        self.assertIsNone(self.db.update_watch_rule(999999, name="不存在"))

        self.db.bump_rule_hit(r1["id"], ts=1700001234.0)
        reloaded = self.db.get_watch_rule(r1["id"])
        self.assertEqual(reloaded["hit_count"], 1)
        self.assertEqual(reloaded["last_hit_at"], 1700001234.0)

        self.assertTrue(self.db.delete_watch_rule(r2["id"]))
        self.assertFalse(self.db.delete_watch_rule(r2["id"]))
        self.assertIsNone(self.db.get_watch_rule(r2["id"]))

    def test_alerts_crud_dedupe_read_clear_and_prune(self):
        rule = self.db.add_watch_rule({"name": "测试规则", "ip_filters": ["浙江"]})
        a1 = self.db.add_alert({
            "rule_id": rule["id"],
            "rule_name": rule["name"],
            "event_kind": "post",
            "matched_reasons": ["IP属地:浙江"],
            "title": "标题1",
            "summary": "正文1",
            "forum": "测试吧",
            "tid": 1001,
            "author": "张三",
            "author_id": 501,
            "ip_address": "浙江",
            "dedupe_key": "post:1001",
            "delivery_status": "email_preview",
            "payload": {"k": 1},
        })
        a2 = self.db.add_alert({
            "rule_id": rule["id"],
            "rule_name": rule["name"],
            "event_kind": "reply",
            "matched_reasons": ["IP属地:浙江"],
            "title": "标题2",
            "summary": "正文2",
            "tid": 1002,
            "floor": 5,
            "dedupe_key": "reply:1002:5",
        })
        self.assertIs(a1["read"], False)
        self.assertEqual(a1["matched_reasons"], ["IP属地:浙江"])
        self.assertEqual(a1["payload"], {"k": 1})
        self.assertEqual(self.db.count_alerts(), 2)
        self.assertEqual(self.db.count_unread_alerts(), 2)
        self.assertTrue(self.db.recent_alert_exists(rule["id"], "post:1001", 60))
        self.assertFalse(self.db.recent_alert_exists(rule["id"], "post:9999", 60))
        self.assertFalse(self.db.recent_alert_exists(rule["id"], "post:1001", 0))

        # 按 event_kind / rule_id / unread 过滤
        self.assertEqual(len(self.db.list_alerts(event_kind="reply")), 1)
        self.assertEqual(len(self.db.list_alerts(rule_id=rule["id"])), 2)
        self.assertEqual(len(self.db.list_alerts(rule_id=9999)), 0)

        # 投递状态更新与单条已读
        self.db.update_alert_delivery(a1["id"], "email_sent", "发送成功")
        got = self.db.get_alert(a1["id"])
        self.assertEqual(got["delivery_status"], "email_sent")
        self.assertEqual(got["delivery_note"], "发送成功")

        self.assertTrue(self.db.mark_alert_read(a1["id"], True))
        self.assertFalse(self.db.mark_alert_read(99999, True))
        self.assertEqual(self.db.count_unread_alerts(), 1)
        self.assertEqual([x["id"] for x in self.db.list_alerts(unread_only=True)], [a2["id"]])

        # 只清已读，保留未读
        cleared = self.db.clear_alerts(read_only=True)
        self.assertEqual(cleared, 1)
        self.assertEqual(self.db.count_alerts(), 1)

        # 全部标已读 + 单条删除
        self.assertEqual(self.db.mark_all_alerts_read(), 1)
        self.assertEqual(self.db.count_unread_alerts(), 0)
        self.assertTrue(self.db.delete_alert(a2["id"]))
        self.assertFalse(self.db.delete_alert(a2["id"]))

        # prune_history 裁剪超出 max_alerts 的旧告警
        now = time.time()
        for idx in range(8):
            self.db.add_alert({
                "rule_id": rule["id"],
                "title": "告警 %d" % idx,
                "created_at": now + idx,
            })
        self.db.prune_history(max_alerts=3)
        remaining = self.db.list_alerts(limit=20)
        self.assertEqual(len(remaining), 3)
        self.assertEqual([r["title"] for r in remaining], ["告警 7", "告警 6", "告警 5"])

        self.assertEqual(self.db.clear_alerts(read_only=False), 3)
        self.assertEqual(self.db.count_alerts(), 0)


class TiebaIpAndUserApiTest(unittest.TestCase):
    def test_android_sign_and_allowed_hosts(self):
        self.assertIn("c.tieba.baidu.com", tieba.ALLOWED_HOSTS)
        params = {"uid": "123", "_client_type": "2", "sign": "ignored"}
        expected = hashlib.md5(
            ("_client_type=2uid=123" + tieba.CLIENT_SALT).encode("utf-8")
        ).hexdigest().upper()
        self.assertEqual(tieba.sign_client_params(params), expected)

    def test_floor_and_thread_meta_extract_ip_address(self):
        client = tieba.TiebaClient(delay=0)
        payload = {
            "error_code": 0,
            "thread": {
                "title": "带IP的帖子",
                "author": {"id": 100, "name_show": "楼主大大"},
                "create_time": 1700000000,
                "reply_num": 10,
            },
            "forum": {"id": 5, "name": "浙江吧"},
            "page": {"total_page": 1},
            "user_list": [
                {"id": 100, "name": "lz_raw", "name_show": "楼主大大",
                 "ip_address": "浙江", "portrait": "tb.1.lz", "tieba_uid": "88001"},
                {"id": 200, "name": "lr_raw", "name_show": "路人乙",
                 "ip_address": "广东", "portrait": "tb.1.lr", "tieba_uid": "88002"},
            ],
            "post_list": [
                {
                    "id": 1001,
                    "floor": 1,
                    "author_id": 100,
                    "content": [{"type": 0, "text": "主楼内容"}],
                    "time": 1700000000,
                    "sub_post_number": 1,
                    "sub_post_list": {
                        "sub_post_list": [
                            {
                                "id": 9001,
                                "author_id": 200,
                                "content": [{"type": 0, "text": "楼中楼回复"}],
                                "time": 1700000050,
                            }
                        ]
                    },
                },
                {
                    "id": 1002,
                    "floor": 2,
                    "author": {"id": 300, "name_show": "直带IP", "ip_address": "上海"},
                    "content": [{"type": 0, "text": "二楼回复"}],
                    "time": 1700000100,
                    "sub_post_number": 0,
                },
            ],
        }
        meta = client.thread_meta(payload, 999)
        self.assertEqual(meta["author_ip"], "浙江")

        users = {}
        floors = {}
        client._absorb(payload, 999, users, meta["author_id"], floors)
        self.assertEqual(users[100]["ip_address"], "浙江")
        self.assertEqual(users[100]["portrait"], "tb.1.lz")
        self.assertEqual(users[100]["tieba_uid"], "88001")
        self.assertEqual(floors[(1, 0)]["ip_address"], "浙江")
        self.assertEqual(floors[(1, 9001)]["ip_address"], "广东")
        self.assertEqual(floors[(2, 0)]["ip_address"], "上海")

    def test_forum_threads_maps_user_list_and_abstract(self):
        client = tieba.TiebaClient(delay=0)

        def fake_safe_urlopen(req, **_kwargs):
            if "/c/s/pc/sync" in req.full_url:
                return 200, {}, json.dumps({"data": {"anti": {"tbs": "t1"}}}).encode()
            if "/c/f/frs/page" in req.full_url:
                body = {
                    "error_code": 0,
                    "forum": {"name": "吃瓜"},
                    "user_list": [
                        {
                            "id": 7001,
                            "name": "zhangsan_raw",
                            "name_show": "张三展示名",
                            "portrait": "tb.1.zs",
                            "ip_address": "江苏",
                        }
                    ],
                    "thread_list": [
                        {
                            "id": 50001,
                            "title": "大瓜来了",
                            "author_id": 7001,
                            "reply_num": 88,
                            "create_time": 1700000000,
                            "last_time": 1700000500,
                            "abstract": [{"type": 0, "text": "前排吃瓜摘要"}],
                        },
                        {
                            "id": 50002,
                            "title": "无user_list回退帖",
                            "author": {"id": 7002, "name_show": "回退作者", "name": "fb_raw"},
                            "reply_num": 5,
                            "create_time": 1700000100,
                            "time": 1700000200,
                            "abstract": "纯文本摘要",
                        },
                    ],
                }
                return 200, {}, json.dumps(body).encode()
            raise AssertionError("unexpected url: " + req.full_url)

        with mock.patch.object(util, "safe_urlopen", side_effect=fake_safe_urlopen):
            res = client.forum_threads("吃瓜")

        self.assertEqual(res["forum"], "吃瓜")
        t1, t2 = res["threads"]
        self.assertEqual(t1["tid"], 50001)
        self.assertEqual(t1["author"], "张三展示名")
        self.assertEqual(t1["author_id"], 7001)
        self.assertEqual(t1["author_name"], "zhangsan_raw")
        self.assertEqual(t1["author_portrait"], "tb.1.zs")
        self.assertEqual(t1["ip_address"], "江苏")
        self.assertEqual(t1["abstract"], "前排吃瓜摘要")
        self.assertEqual(t2["author"], "回退作者")
        self.assertEqual(t2["author_id"], 7002)
        self.assertEqual(t2["abstract"], "纯文本摘要")

    def test_user_profile_and_user_posts_including_hidden(self):
        import gzip as _gzip

        client = tieba.TiebaClient(cookie="BDUSS=SECRET999", delay=0)
        seen_requests = []

        def _extract_proto_req(raw_body: bytes) -> dict:
            marker = b"\r\n\r\n"
            start = raw_body.index(marker) + len(marker)
            end = raw_body.rindex(b"\r\n--")
            outer = dict((fn, val) for fn, _wt, val in tieba._pb_iter(raw_body[start:end]))
            data_fields = dict((fn, val) for fn, _wt, val in tieba._pb_iter(outer[1]))
            common = dict((fn, val) for fn, _wt, val in tieba._pb_iter(data_fields[27]))
            return {
                "uid": str(data_fields.get(1, 0)),
                "rn": data_fields.get(2, 0),
                "is_thread": str(data_fields.get(4, 0)),
                "need_content": data_fields.get(5, 0),
                "pn": data_fields.get(26, 0),
                "ver": common.get(2, b"").decode("utf-8"),
                "bduss": common.get(10, b"").decode("utf-8"),
            }

        def _build_pb_res(items_bytes: bytes, err_no: int = 0, err_msg: str = "") -> bytes:
            err_pb = tieba._pb_int(1, err_no) + tieba._pb_str(2, err_msg)
            return tieba._pb_bytes(1, err_pb) + tieba._pb_bytes(2, items_bytes)

        def fake_safe_urlopen(req, **_kwargs):
            if "/c/u/user/profile" in req.full_url:
                form = dict(urllib.parse.parse_qsl(req.data.decode("utf-8")))
                seen_requests.append((req.full_url, form, dict(req.headers)))
                expected_sign = tieba.sign_client_params(form)
                self.assertEqual(form["sign"], expected_sign)
                return 200, {}, json.dumps({
                    "error_code": "0",
                    "user": {
                        "id": "8888",
                        "name": "target_user",
                        "name_show": "目标昵称",
                        "tieba_uid": "6600123",
                        "portrait": "tb.1.target",
                        "ip_address": "四川",
                    },
                }).encode()
            if "/c/u/feed/userpost" in req.full_url:
                self.assertIn("cmd=303002", req.full_url)
                self.assertEqual(req.get_header("X_bd_data_type") or req.headers.get("x_bd_data_type"), "protobuf")
                parsed = _extract_proto_req(req.data)
                seen_requests.append((req.full_url, parsed, dict(req.headers)))
                self.assertEqual(parsed["need_content"], 1)
                self.assertEqual(parsed["bduss"], "SECRET999")
                if parsed["uid"] == "8888" and parsed["is_thread"] == "1":
                    self.assertEqual(parsed["ver"], tieba.USERPOST_THREAD_VERSION)
                    first_seg = tieba._pb_int(1, 0) + tieba._pb_str(2, "主题帖内容")
                    agree = tieba._pb_int(1, 33)
                    item = (
                        tieba._pb_int(1, 100)
                        + tieba._pb_int(2, 30001)
                        + tieba._pb_int(3, 40001)
                        + tieba._pb_int(5, 1700001000)
                        + tieba._pb_str(6, "成都")
                        + tieba._pb_str(7, "发一个新主题帖")
                        + tieba._pb_int(17, 12)
                        + tieba._pb_bytes(40, agree)
                        + tieba._pb_bytes(49, first_seg)
                    )
                    return 200, {}, _gzip.compress(_build_pb_res(tieba._pb_bytes(1, item)))
                if parsed["uid"] == "8888" and parsed["is_thread"] == "0":
                    self.assertEqual(parsed["ver"], tieba.USERPOST_REPLY_VERSION)
                    sub1 = (
                        tieba._pb_bytes(1, tieba._pb_int(1, 0) + tieba._pb_str(2, "第一条回复"))
                        + tieba._pb_int(2, 1700002000)
                        + tieba._pb_int(4, 50001)
                    )
                    sub2 = (
                        tieba._pb_bytes(1, tieba._pb_int(1, 0) + tieba._pb_str(2, "第二条回复"))
                        + tieba._pb_int(2, 1700002100)
                        + tieba._pb_int(4, 50002)
                    )
                    item = (
                        tieba._pb_int(2, 30002)
                        + tieba._pb_str(6, "成都")
                        + tieba._pb_str(7, "某讨论帖")
                        + tieba._pb_bytes(8, sub1)
                        + tieba._pb_bytes(8, sub2)
                        + tieba._pb_int(17, 20)
                    )
                    return 200, {}, _build_pb_res(tieba._pb_bytes(1, item))
                if parsed["uid"] == "9991":
                    return 200, {}, json.dumps({"error_code": 0, "hide_post": 1}).encode()
                if parsed["uid"] == "9992":
                    return 200, {}, _build_pb_res(b"", err_no=220034, err_msg="对方已隐藏发帖")
            raise AssertionError("unexpected request: " + req.full_url)

        with mock.patch.object(util, "safe_urlopen", side_effect=fake_safe_urlopen):
            prof = client.user_profile(8888)
            self.assertEqual(prof["uid"], 8888)
            self.assertEqual(prof["username"], "target_user")
            self.assertEqual(prof["nickname"], "目标昵称")
            self.assertEqual(prof["tieba_uid"], "6600123")
            self.assertEqual(prof["ip_address"], "四川")

            threads_res = client.user_posts(8888, is_thread=True)
            self.assertFalse(threads_res["hidden"])
            self.assertEqual(len(threads_res["items"]), 1)
            self.assertEqual(threads_res["items"][0]["tid"], 30001)
            self.assertEqual(threads_res["items"][0]["forum"], "成都")
            self.assertEqual(threads_res["items"][0]["title"], "发一个新主题帖")
            self.assertTrue(threads_res["items"][0]["is_thread"])
            self.assertEqual(threads_res["items"][0]["content"], "主题帖内容")

            replies_res = client.user_posts(8888, is_thread=False)
            self.assertFalse(replies_res["hidden"])
            self.assertEqual(len(replies_res["items"]), 2)
            self.assertEqual([r["pid"] for r in replies_res["items"]], [50001, 50002])
            self.assertFalse(replies_res["items"][0]["is_thread"])
            self.assertEqual(replies_res["items"][1]["content"], "第二条回复")

            # hide_post=1 优雅返回 hidden=True
            hidden1 = client.user_posts(9991, is_thread=True)
            self.assertTrue(hidden1["hidden"])
            self.assertEqual(hidden1["items"], [])

            # Protobuf 错误码指示隐藏优雅返回 hidden=True
            hidden2 = client.user_posts(9992, is_thread=False)
            self.assertTrue(hidden2["hidden"])
            self.assertEqual(hidden2["items"], [])
            self.assertIn("隐藏", hidden2["notice"])


class NotifierEngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = db_mod.Db(os.path.join(self.tmp.name, "notify.db"))
        self.dispatcher = notifier.AlertDispatcher(self.db)

    def tearDown(self):
        self.dispatcher.shutdown()
        self.db.close()
        self.tmp.cleanup()

    def _enable_test_email(self):
        cfg = notifier.normalize_notify_config({"email": {
            "enabled": True, "smtp_host": "smtp.example.test",
            "username": "sender@example.test", "password": "test-password",
            "to_addrs": ["first@example.test", "b@example.test"],
        }})
        self.db.set_config("notify", cfg)
        self.db.add_watch_rule({
            "scope_kind": "user", "scope_key": "777",
            "notify_channels": ["email"], "cooldown_sec": 0,
        })
        return cfg

    def _wait_for_delivery(self):
        with self.dispatcher._pool_cond:
            self.assertTrue(self.dispatcher._pool_cond.wait_for(
                lambda: not self.dispatcher._pending_emails and not self.dispatcher._retries,
                timeout=3,
            ))

    def test_claim_failure_retries_after_outbox_ack_without_duplicate_delivery(self):
        cfg = self._enable_test_email()
        self.db.enqueue_alerts([{"author_id": 777, "tid": 123}])
        item_id, candidate = self.db.pending_alerts()[0]
        execute = self.db._exec

        def locked(sql, args=()):
            if sql.startswith("UPDATE alerts SET delivery_status=") and args[0] == "email_pending":
                raise sqlite3.OperationalError("模拟领取写锁")
            return execute(sql, args)

        with mock.patch.object(self.dispatcher.email_channel, "send", return_value=(True, "已接受")) as send:
            with self.assertLogs("guatan.notifier", level="ERROR"), mock.patch.object(self.db, "_exec", locked):
                alert, = self.dispatcher.evaluate_and_dispatch([dict(candidate, _outbox_id=item_id)])
                self.db.ack_alerts([item_id])
                self._wait_for_delivery()
            self.assertEqual(self.db.pending_alert_count(), 0)
            self.assertEqual(self.db.get_alert(alert["id"])["delivery_status"], "email_queued")
            self.db.set_config("notify", {"email": dict(cfg["email"], enabled=False)})
            self.dispatcher.retry_pending_emails()
            self.assertEqual(self.db.get_alert(alert["id"])["delivery_status"], "email_cancelled")
            send.assert_not_called()

            self.db.set_config("notify", {"email": dict(cfg["email"], password="new-password")})
            with self.dispatcher._pool_cond:
                self.dispatcher.retry_pending_emails()
                self.dispatcher.retry_pending_emails()
                self.assertEqual(self.dispatcher._pending_emails, 1)
            self._wait_for_delivery()
            self.dispatcher.retry_pending_emails()
            self._wait_for_delivery()
            send.assert_called_once()
            self.assertEqual(send.call_args.args[1]["email"]["password"], "new-password")
        self.assertEqual(self.db.get_alert(alert["id"])["delivery_status"], "email_sent")
        self.assertEqual(self.db.count_alerts(), 1)

    def test_retry_delivery_result_never_resends_accepted_mail(self):
        self._enable_test_email()
        with mock.patch.object(self.dispatcher.email_channel, "send", return_value=(True, "已接受")) as send:
            with self.assertLogs("guatan.notifier", level="ERROR"), mock.patch.object(
                self.db, "update_alert_delivery", side_effect=sqlite3.OperationalError("模拟回写失败")
            ):
                alert, = self.dispatcher.evaluate_and_dispatch([{"author_id": 777, "tid": 234}])
                self._wait_for_delivery()
            self.assertEqual(self.db.get_alert(alert["id"])["delivery_status"], "email_pending")
            self.dispatcher.retry_pending_emails()
            self._wait_for_delivery()
            send.assert_called_once()
        self.assertEqual(self.db.get_alert(alert["id"])["delivery_status"], "email_sent")

    def test_two_dispatchers_claim_the_same_queued_message_once(self):
        cfg = self._enable_test_email()
        alert = self.db.add_alert({
            "delivery_status": "email_queued",
            "payload": {"email_route": notifier._email_route_hash(cfg["email"]), "source_id": 42},
        })
        other_db = db_mod.Db(self.db.path)
        other = notifier.AlertDispatcher(other_db, email_channel=self.dispatcher.email_channel)
        with mock.patch.object(self.dispatcher.email_channel, "send", return_value=(True, "已接受")) as send:
            try:
                # 让两个连接先读到同一条待发记录，再放开工作线程竞争领取。
                with self.dispatcher._pool_cond, other._pool_cond:
                    self.dispatcher.retry_pending_emails()
                    other.retry_pending_emails()
                    self.assertEqual((self.dispatcher._pending_emails, other._pending_emails), (1, 1))
                self._wait_for_delivery()
            finally:
                other.shutdown()
                other_db.close()
            send.assert_called_once()
        saved = self.db.get_alert(alert["id"])
        self.assertEqual(saved["delivery_status"], "email_sent")
        self.assertEqual(saved["payload"]["source_id"], 42)

    def test_email_target_is_masked_and_fixed_before_delivery(self):
        cfg = self._enable_test_email()
        with mock.patch.object(self.dispatcher.email_channel, "send", return_value=(True, "已接受")) as send:
            sync = self.dispatcher.send_test_alert(send_email=True)
            alert, = self.dispatcher.evaluate_and_dispatch([{"author_id": 777, "tid": 345}])
            self._wait_for_delivery()
            self.assertEqual(send.call_count, 2)
            for call in send.call_args_list:
                self.assertEqual(call.args[1]["email"]["to_addrs"], cfg["email"]["to_addrs"])
        self.db.set_config("notify", {"email": dict(cfg["email"], to_addrs=["new@example.test"])})
        for row in (alert, sync):
            payload = self.db.get_alert(row["id"])["payload"]
            self.assertEqual(payload["email_target"], {
                "from_addr": "s***@example.test",
                "to_addrs": ["f***@example.test", "***@example.test"],
            })
            self.assertEqual(payload["email_target"], row["payload"]["email_target"])
            for secret in ("sender@example.test", "first@example.test", "b@example.test", "test-password"):
                self.assertNotIn(secret, json.dumps(payload))

    def test_queued_email_rechecks_route_before_claim(self):
        cfg = self._enable_test_email()
        self.dispatcher.shutdown()
        self.dispatcher = notifier.AlertDispatcher(self.db, max_workers=1, max_pending_emails=2)
        started, release = threading.Event(), threading.Event()

        def block(alert, notify_cfg):
            started.set()
            release.wait(4)
            return True, "已接受"

        with mock.patch.object(self.dispatcher.email_channel, "send", side_effect=block) as send:
            try:
                first, second, overflow = self.dispatcher.evaluate_and_dispatch([
                    {"author_id": 777, "tid": tid} for tid in (11, 12, 13)
                ])
                self.assertTrue(started.wait(2))
                self.assertEqual(self.dispatcher._pending_emails, 2)
                self.db.set_config("notify", {"email": dict(cfg["email"], to_addrs=["new@example.test"])})
            finally:
                release.set()
            self._wait_for_delivery()
            self.assertEqual(self.db.get_alert(first["id"])["delivery_status"], "email_sent")
            self.assertEqual(self.db.get_alert(second["id"])["delivery_status"], "email_failed")
            self.assertEqual(self.db.get_alert(overflow["id"])["delivery_status"], "email_queued")
            self.db.set_config("notify", cfg)
            self.dispatcher.retry_pending_emails()
            self._wait_for_delivery()
            self.assertEqual([call.args[0]["id"] for call in send.call_args_list], [first["id"], overflow["id"]])

    def test_sync_tests_detach_before_close_and_ignore_late_results(self):
        self._enable_test_email()
        started = threading.Barrier(3)
        release = threading.Event()

        def block(alert, notify_cfg):
            started.wait(3)
            release.wait(4)
            return True, "迟到的接受结果"

        with mock.patch.object(self.dispatcher.email_channel, "send", side_effect=block) as send, \
             ThreadPoolExecutor(max_workers=2) as pool:
            sync = pool.submit(self.dispatcher.send_test_alert, send_email=True)
            channel = pool.submit(self.dispatcher.test_email_channel)
            try:
                started.wait(3)
                self.assertEqual(self.dispatcher._pending_emails, 2)
                self.dispatcher.shutdown(timeout=0)
                self.assertEqual(self.dispatcher._pending_emails, 2)
                alert, = self.db.list_alerts()
                self.assertEqual(alert["delivery_status"], "email_unknown")
                self.db.close()
                self.dispatcher.retry_pending_emails()
                self.assertEqual(self.dispatcher.test_email_channel()["delivery_status"], "email_cancelled")
                with self.assertRaisesRegex(RuntimeError, "通知服务已停止"):
                    self.dispatcher.send_test_alert(send_email=True)
            finally:
                release.set()
            self.assertEqual(sync.result(timeout=2)["delivery_status"], "email_unknown")
            self.assertEqual(channel.result(timeout=2)["delivery_status"], "email_unknown")
            self.assertEqual(self.dispatcher._pending_emails, 0)
            self.assertEqual(send.call_count, 2)
        self.db = db_mod.Db(os.path.join(self.tmp.name, "notify.db"))
        self.assertEqual(self.db.get_alert(alert["id"])["delivery_status"], "email_unknown")

    def test_shutdown_waits_for_sync_test_result(self):
        self._enable_test_email()
        started, release = threading.Event(), threading.Event()
        condition = self.dispatcher._pool_cond
        wait = condition.wait

        def block(alert, notify_cfg):
            started.set()
            release.wait(4)
            return True, "已接受"

        def release_when_waiting(timeout):
            release.set()
            return wait(timeout)

        with mock.patch.object(self.dispatcher.email_channel, "send", side_effect=block), \
             ThreadPoolExecutor(max_workers=1) as pool:
            sending = pool.submit(self.dispatcher.send_test_alert, send_email=True)
            try:
                self.assertTrue(started.wait(2))
                with mock.patch.object(condition, "wait", side_effect=release_when_waiting) as waiting:
                    self.dispatcher.shutdown(timeout=2)
                    waiting.assert_called()
            finally:
                release.set()
            saved = sending.result(timeout=2)
        self.assertEqual(self.dispatcher._pending_emails, 0)
        self.assertEqual(saved["delivery_status"], "email_sent")
        self.assertEqual(self.db.get_alert(saved["id"])["delivery_status"], "email_sent")

    def test_config_normalization_and_public_redaction(self):
        raw = {
            "browser_notify": False,
            "email": {
                "enabled": False,
                "smtp_host": "smtp.qq.com\r\nX-Bad: 1",
                "smtp_port": "465",
                "security": "starttls",
                "username": "bot@qq.com",
                "password": "super-secret-smtp-password",
                "from_addr": "bot@qq.com",
                "to_addrs": "a@example.com, b@example.com；a@example.com",
                "subject_prefix": "[监控]\r\nInject",
            },
        }
        norm = notifier.normalize_notify_config(raw)
        self.assertFalse(norm["browser_notify"])
        self.assertNotIn("\r", norm["email"]["smtp_host"])
        self.assertEqual(norm["email"]["to_addrs"], ["a@example.com", "b@example.com"])
        self.assertNotIn("\n", norm["email"]["subject_prefix"])

        pub = notifier.public_notify_config(raw)
        self.assertNotIn("password", pub["email"])
        self.assertTrue(pub["email"]["has_password"])
        self.assertEqual(pub["email"]["password_hint"], "***word")
        self.assertTrue(pub["email"]["configured"])

    def test_validate_smtp_host_ssrf_and_syntax(self):
        for bad in ("", "   ", "smtp.qq.com\r\n", "smtp qq.com", "https://smtp.qq.com", "user@smtp.qq.com"):
            with self.assertRaises(util.UrlSafetyError, msg=repr(bad)):
                notifier.validate_smtp_host(bad, 465, resolve_dns=False)

        with self.assertRaises(util.UrlSafetyError):
            notifier.validate_smtp_host("smtp.qq.com", 70000, resolve_dns=False)

        # 云元数据地址无论是否开启私网 SMTP 均必须拦截
        with mock.patch.dict(os.environ, {"GUATAN_ALLOW_PRIVATE_SMTP": "1"}):
            with self.assertRaises(util.UrlSafetyError):
                notifier.validate_smtp_host("169.254.169.254", 465, resolve_dns=True)

        # 默认严格拦截回环和私网 SMTP（不再跟随 allow_private_base_urls）
        with mock.patch.dict(os.environ, {"GUATAN_ALLOW_PRIVATE_SMTP": ""}):
            for priv in ("127.0.0.1", "10.0.0.1", "192.168.1.5"):
                with self.assertRaises(util.UrlSafetyError, msg=priv):
                    notifier.validate_smtp_host(priv, 465, resolve_dns=True)

        # 显式 GUATAN_ALLOW_PRIVATE_SMTP=1 时允许私网/回环
        with mock.patch.dict(os.environ, {"GUATAN_ALLOW_PRIVATE_SMTP": "1"}):
            self.assertEqual(
                notifier.validate_smtp_host("127.0.0.1", 1025, resolve_dns=True),
                "127.0.0.1",
            )

        # 公网 IP 放行
        with mock.patch.object(
            util, "resolve_ips", return_value=[ipaddress.ip_address("93.184.216.34")]
        ):
            self.assertEqual(
                notifier.validate_smtp_host("smtp.example.com", 465, resolve_dns=True),
                "smtp.example.com",
            )

    def test_match_rules_ip_user_keyword_scope_and_combo(self):
        rules = [
            {
                "id": 1, "name": "浙江IP规则", "enabled": True,
                "scope_kind": "forum", "scope_key": "吃瓜吧",
                "target_events": ["post", "reply"],
                "ip_filters": ["浙江省"], "user_filters": [], "keyword_filters": [],
            },
            {
                "id": 2, "name": "精确数字UID规则", "enabled": True,
                "scope_kind": "all", "scope_key": "",
                "target_events": ["post", "reply"],
                "ip_filters": [], "user_filters": ["123"], "keyword_filters": [],
            },
            {
                "id": 3, "name": "昵称大小写无关规则", "enabled": True,
                "scope_kind": "thread", "scope_key": "55555",
                "target_events": ["reply"],
                "ip_filters": [], "user_filters": ["Alice"], "keyword_filters": ["实锤"],
            },
            {
                "id": 4, "name": "盯人空filter默认全命中", "enabled": True,
                "scope_kind": "user", "scope_key": "8888",
                "target_events": ["post", "reply", "ip_change"],
                "ip_filters": [], "user_filters": [], "keyword_filters": [],
            },
            {
                "id": 5, "name": "禁用规则", "enabled": False,
                "scope_kind": "all", "scope_key": "",
                "target_events": ["post"], "ip_filters": ["浙江"],
            },
        ]

        # 命中规则 1（forum "吃瓜" 匹配 "吃瓜吧"，"浙江省" 匹配 "浙江"）；
        # author_id=12345 不应误中纯数字 user_filter="123"
        cand1 = {
            "event_kind": "post", "forum": "吃瓜", "tid": 100,
            "author": "路人", "author_id": 12345, "ip_address": "IP属地:浙江",
            "title": "新帖", "content": "内容",
        }
        hits1 = notifier.match_rules(rules, cand1)
        self.assertEqual([r["id"] for r, _ in hits1], [1])
        self.assertIn("IP属地:浙江", hits1[0][1])

        # 精确匹配 tieba_uid="123"
        cand2 = {
            "event_kind": "post", "forum": "其他吧", "tid": 101,
            "author": "甲", "author_id": 999, "tieba_uid": "123", "ip_address": "广东",
        }
        hits2 = notifier.match_rules(rules, cand2)
        self.assertEqual([r["id"] for r, _ in hits2], [2])

        # 组合条件（范围 thread=55555 + 用户 alice + 关键词 实锤）
        cand3 = {
            "event_kind": "reply", "tid": 55555, "author": "alice", "author_id": 500,
            "content": "这是最新实锤证据",
        }
        hits3 = notifier.match_rules(rules, cand3)
        self.assertEqual([r["id"] for r, _ in hits3], [3])
        self.assertEqual(len(hits3[0][1]), 2)
        # 缺少关键词时不命中规则 3
        cand3_miss = dict(cand3, content="纯水贴")
        self.assertEqual(notifier.match_rules(rules, cand3_miss), [])
        # 帖子不匹配时不命中规则 3
        cand3_wrong_tid = dict(cand3, tid=66666)
        self.assertEqual(notifier.match_rules(rules, cand3_wrong_tid), [])

        # scope_kind="user" 三类 filter 均为空时默认命中
        cand4 = {
            "event_kind": "ip_change", "author": "目标", "author_id": 8888,
            "ip_address": "北京",
        }
        hits4 = notifier.match_rules(rules, cand4)
        self.assertEqual([r["id"] for r, _ in hits4], [4])

    def test_user_scope_only_matches_internal_id_but_filter_accepts_numeric_names(self):
        scope = {"id": 1, "scope_kind": "user", "scope_key": "12345"}
        free_text = {"id": 2, "scope_kind": "all", "user_filters": ["12345"]}
        for field in ("author", "author_name", "user", "tieba_uid"):
            with self.subTest(field=field):
                candidate = {"author_id": 67890, field: "12345"}
                hits = notifier.match_rules([scope, free_text], candidate)
                self.assertEqual([rule["id"] for rule, _ in hits], [2])
        for candidate in ({"author_id": "12345"}, {"user_id": 12345},
                          {"author_id": 0, "user_id": "12345"}):
            self.assertTrue(notifier.match_rules([scope], candidate))
        for candidate in ({"author_id": 12345.5}, {"author_id": 67890, "user_id": 12345},
                          {"author_name": "12345"}, {"tieba_uid": "12345"}):
            self.assertEqual(notifier.match_rules([scope], candidate), [])
        self.assertEqual(notifier.match_rules([dict(scope, scope_key="甲")], {"author": "甲"}), [])

    def test_reply_identity_without_pid_and_across_sources(self):
        self.db.add_watch_rule({
            "name": "回复去重", "scope_kind": "all", "ip_filters": ["浙江"],
            "target_events": ["reply"], "notify_channels": ["in_app"], "cooldown_sec": 60,
        })
        base = {
            "event_kind": "reply", "tid": 1212, "author_id": 10, "ip_address": "浙江",
            "content": "正文  甲", "ts": 1700000000, "dedupe_key": "user_reply:10:1212:1700000000",
        }
        batch = [
            base, dict(base, ts=1700000001), dict(base, content="正文乙"),
            dict(base, author_id=11), dict(base, dedupe_key="更精确的候选标识"),
            dict(base, content="  正文\n甲 ", author="新昵称", source_id=55),
        ]
        saved = self.dispatcher.evaluate_and_dispatch(batch)
        self.assertEqual(len(saved), 5)
        self.assertEqual(len({row["dedupe_key"] for row in saved}), 5)
        self.assertEqual(self.dispatcher.evaluate_and_dispatch(batch), [])

        sub = dict(base, floor=4, pid=100, sub_id=200, dedupe_key="reply:1212:4:200")
        user = dict(base, pid=200, dedupe_key="reply:1212:200", source_id=22)
        parent = dict(base, floor=4, pid=100, dedupe_key="reply:1212:100")
        saved = self.dispatcher.evaluate_and_dispatch([sub, user, parent])
        self.assertEqual([row["dedupe_key"] for row in saved], ["reply:1212:200", "reply:1212:100"])

    def test_outbox_id_is_per_candidate_and_optional_even_without_cooldown(self):
        for name in ("规则甲", "规则乙"):
            self.db.add_watch_rule({
                "name": name, "scope_kind": "user", "scope_key": "123",
                "notify_channels": ["in_app"], "cooldown_sec": 0,
            })
        candidate = {"tid": 1212, "event_kind": "post", "author_id": 123}
        self.db.enqueue_alerts([candidate, candidate])
        pending = [dict(item, _outbox_id=row_id) for row_id, item in self.db.pending_alerts()]
        with mock.patch.object(self.db, "record_alert_atomic", wraps=self.db.record_alert_atomic) as record:
            self.assertEqual(len(self.dispatcher.evaluate_and_dispatch(pending + [candidate])), 6)
            self.assertEqual(
                [call.kwargs.get("outbox_id") for call in record.call_args_list],
                [pending[0]["_outbox_id"]] * 2 + [pending[1]["_outbox_id"]] * 2 + [None, None],
            )
            self.assertNotIn("outbox_id", record.call_args.kwargs)
        self.assertEqual(self.dispatcher.evaluate_and_dispatch(pending), [])
        self.assertEqual(self.db.count_alerts(), 6)

    def test_render_email_preview_crlf_safe(self):
        subject, body = notifier.render_email_preview({
            "rule_name": "规则\r\nBcc: evil@attacker.com",
            "event_kind": "reply",
            "matched_reasons": ["IP属地:浙江", "用户:张三"],
            "author": "张三\r\n",
            "author_id": 1001,
            "ip_address": "浙江",
            "forum": "测试",
            "title": "主贴标题",
            "tid": 778899,
            "floor": 12,
            "summary": "发现最新回复内容",
        })
        self.assertNotIn("\r", subject)
        self.assertNotIn("\n", subject)
        self.assertIn("[贴吧监控]", subject)
        self.assertIn("IP 属地：浙江", body)
        self.assertIn("UID: 1001", body)
        self.assertIn("#12楼", body)
        self.assertIn("https://tieba.baidu.com/p/778899", body)

    def test_dispatcher_cooldown_and_email_preview_without_network(self):
        rule = self.db.add_watch_rule({
            "name": "浙江发帖提醒",
            "scope_kind": "all",
            "ip_filters": ["浙江"],
            "notify_channels": ["in_app", "email"],
            "cooldown_sec": 300,
        })
        cand = {
            "event_kind": "post", "forum": "测试", "tid": 20001,
            "title": "浙江新帖", "content": "测试正文",
            "author": "小王", "author_id": 101, "ip_address": "浙江",
        }
        with mock.patch.object(smtplib, "SMTP_SSL") as ssl_mock, \
             mock.patch.object(smtplib, "SMTP") as smtp_mock:
            first = self.dispatcher.evaluate_and_dispatch([cand])
            # 同 dedupe_key 在冷却期内去重
            second = self.dispatcher.evaluate_and_dispatch([cand])
            ssl_mock.assert_not_called()
            smtp_mock.assert_not_called()

        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        self.assertEqual(first[0]["delivery_status"], "email_preview")
        self.assertIn("浙江", first[0]["email_body"])
        self.assertEqual(self.db.get_watch_rule(rule["id"])["hit_count"], 1)
        events = self.db.list_events(10)
        self.assertTrue(any(e["kind"] == "alert" for e in events))

        # 邮箱未接入时 test_email_channel 返回 preview_only=True 且不联网
        with mock.patch.object(smtplib, "SMTP_SSL") as ssl_mock:
            res = self.dispatcher.test_email_channel()
            ssl_mock.assert_not_called()
        self.assertTrue(res["ok"])
        self.assertTrue(res["preview_only"])
        self.assertIn("邮箱暂未接入", res["message"])

    def test_mock_smtp_real_send_and_secret_scrubbing(self):
        secret_pwd = "MY_SUPER_SECRET_AUTH_CODE_999"
        self.db.set_config("notify", {
            "browser_notify": True,
            "email": {
                "enabled": True,
                "smtp_host": "smtp.example.com",
                "smtp_port": 465,
                "security": "ssl",
                "username": "sender@example.com",
                "password": secret_pwd,
                "from_addr": "sender@example.com",
                "to_addrs": ["dest@example.com"],
                "subject_prefix": "[瓜田]",
            },
        })
        rule = self.db.add_watch_rule({
            "name": "邮件直发规则",
            "scope_kind": "all",
            "ip_filters": ["广东"],
            "notify_channels": ["in_app", "email"],
            "cooldown_sec": 60,
        })

        fake_server = mock.MagicMock()
        fake_cm = mock.MagicMock()
        fake_cm.__enter__.return_value = fake_server

        with mock.patch.object(
            util, "resolve_ips", return_value=[ipaddress.ip_address("93.184.216.34")]
        ), mock.patch.object(smtplib, "SMTP_SSL", return_value=fake_cm) as ssl_ctor:
            # 1. test_email_channel 走真实发信分支
            res = self.dispatcher.test_email_channel()
            self.assertTrue(res["ok"])
            self.assertFalse(res["preview_only"])
            ssl_ctor.assert_called_once()
            fake_server.login.assert_called_once_with("sender@example.com", secret_pwd)
            fake_server.send_message.assert_called_once()
            sent_msg = fake_server.send_message.call_args[0][0]
            self.assertTrue(sent_msg["Date"])
            self.assertTrue(sent_msg["Message-ID"])

            # 2. send_test_alert(send_email=True) 同步发信并回写 email_sent
            alert = self.dispatcher.send_test_alert(rule_id=rule["id"], send_email=True)
            self.assertEqual(alert["delivery_status"], "email_sent")

            # 3. 异步 evaluate_and_dispatch 走后台线程池发送
            dispatched = self.dispatcher.evaluate_and_dispatch([{
                "event_kind": "post", "tid": 77701, "title": "广东发帖",
                "author": "阿粤", "author_id": 222, "ip_address": "广东",
            }])
            self.assertEqual(len(dispatched), 1)
            self.dispatcher.shutdown()
            after = self.db.get_alert(dispatched[0]["id"])
            self.assertEqual(after["delivery_status"], "email_sent")

        # 4. SMTP 报错时密码必须被脱敏，不写入 delivery_note
        self.dispatcher.start()
        with mock.patch.object(
            util, "resolve_ips", return_value=[ipaddress.ip_address("93.184.216.34")]
        ), mock.patch.object(
            smtplib, "SMTP_SSL",
            side_effect=smtplib.SMTPAuthenticationError(535, b"bad auth " + secret_pwd.encode()),
        ):
            failed_res = self.dispatcher.test_email_channel()
            self.assertFalse(failed_res["ok"])
            self.assertNotIn(secret_pwd, failed_res["error"])
            self.assertIn("[REDACTED]", failed_res["error"])

        # 5. STARTTLS 分支验证
        fake_starttls_srv = mock.MagicMock()
        fake_starttls_cm = mock.MagicMock()
        fake_starttls_cm.__enter__.return_value = fake_starttls_srv
        with mock.patch.object(
            util, "resolve_ips", return_value=[ipaddress.ip_address("93.184.216.34")]
        ), mock.patch.object(smtplib, "SMTP", return_value=fake_starttls_cm) as smtp_ctor:
            starttls_res = self.dispatcher.test_email_channel({
                "enabled": True,
                "smtp_host": "smtp.example.com",
                "smtp_port": 587,
                "security": "starttls",
                "username": "sender@example.com",
                "password": secret_pwd,
                "from_addr": "sender@example.com",
                "to_addrs": ["dest@example.com"],
            })
            self.assertTrue(starttls_res["ok"])
            smtp_ctor.assert_called_once()
            fake_starttls_srv.starttls.assert_called_once()
            fake_starttls_srv.send_message.assert_called_once()

    def test_smtp_partial_acceptance_for_test_and_background_alerts(self):
        self.db.add_watch_rule({
            "name": "部分拒收", "scope_kind": "user", "scope_key": "777",
            "notify_channels": ["email"], "cooldown_sec": 0,
        })
        for security, transport in (("ssl", "SMTP_SSL"), ("starttls", "SMTP")):
            self.db.set_config("notify", {"email": {
                "enabled": True, "smtp_host": "smtp.example.com", "security": security,
                "from_addr": "sender@example.com", "to_addrs": ["yes@example.com", "no@example.com"],
            }})
            with self.subTest(security=security), \
                 mock.patch.object(util, "resolve_ips", return_value=[ipaddress.ip_address("93.184.216.34")]), \
                 mock.patch.object(smtplib, transport) as smtp:
                server = smtp.return_value.__enter__.return_value
                server.send_message.return_value = {"no@example.com": (550, b"refused")}
                result = self.dispatcher.test_email_channel()
                self.assertFalse(result["ok"])
                self.assertEqual(result["delivery_status"], "email_partial")
                self.assertIn("1/2", result["error"])
                self.assertIn("no@example.com", result["error"])
                sync = self.dispatcher.send_test_alert(send_email=True)
                self.assertEqual(sync["delivery_status"], "email_partial")
                with self.assertLogs("guatan.notifier", level="WARNING"):
                    alerts = self.dispatcher.evaluate_and_dispatch([{"author_id": 777, "tid": 987}])
                    self.dispatcher.shutdown()
                saved = self.db.get_alert(alerts[0]["id"])
                self.assertEqual(saved["delivery_status"], "email_partial")
                self.assertIn("no@example.com", saved["delivery_note"])
                self.assertEqual(server.send_message.call_count, 3)
                self.assertEqual(self.dispatcher.test_email_channel()["delivery_status"], "email_cancelled")
                self.assertEqual(server.send_message.call_count, 3)
                self.dispatcher.start()
                smtp.return_value.__exit__.side_effect = smtplib.SMTPResponseException(421, b"closing")
                self.assertEqual(self.dispatcher.test_email_channel()["delivery_status"], "email_partial")

    def test_smtp_retries_only_temporary_rejections_once(self):
        recipients = ["accepted@example.com", "busy@example.com", "invalid@example.com"]
        cfg = {"email": {
            "enabled": True, "smtp_host": "smtp.example.com", "security": "ssl",
            "from_addr": "sender@example.com", "to_addrs": recipients,
        }}
        temporary = {"busy@example.com": (450, b"busy")}
        permanent = {"invalid@example.com": (550, b"unknown")}
        for first, second, status in (
            (temporary, {}, "email_sent"),
            (temporary, smtplib.SMTPRecipientsRefused(temporary), "email_partial"),
            ({**temporary, **permanent}, {}, "email_partial"),
            (temporary, smtplib.SMTPServerDisconnected("lost"), "email_partial"),
        ):
            with self.subTest(first=first, second=second), \
                 mock.patch.object(util, "resolve_ips", return_value=[ipaddress.ip_address("93.184.216.34")]), \
                 mock.patch.object(smtplib, "SMTP_SSL") as smtp:
                server = smtp.return_value.__enter__.return_value
                server.send_message.side_effect = [first, second]
                result = self.dispatcher.test_email_channel(cfg)
                self.assertEqual(result["delivery_status"], status)
                self.assertEqual(result["ok"], status == "email_sent")
                self.assertEqual(
                    [call.kwargs["to_addrs"] for call in server.send_message.call_args_list],
                    [recipients, ["busy@example.com"]],
                )
                if status == "email_sent":
                    self.assertIn("SMTP 已接受", result["message"])
                elif permanent.keys() <= first.keys():
                    self.assertIn("invalid@example.com", result["error"])
                    self.assertNotIn("busy@example.com", result["error"])

        with mock.patch.object(util, "resolve_ips", return_value=[ipaddress.ip_address("93.184.216.34")]), \
             mock.patch.object(smtplib, "SMTP_SSL") as smtp:
            server = smtp.return_value.__enter__.return_value
            server.send_message.side_effect = smtplib.SMTPRecipientsRefused(
                {addr: (550, b"refused") for addr in recipients}
            )
            result = self.dispatcher.test_email_channel(cfg)
            self.assertFalse(result["ok"])
            self.assertEqual(result["delivery_status"], "email_failed")
            server.send_message.assert_called_once()

    def test_restart_drains_only_unclaimed_emails_with_same_recipients(self):
        cfg = notifier.normalize_notify_config({"email": {
            "enabled": True, "smtp_host": "smtp.example.com",
            "from_addr": "sender@example.com", "to_addrs": ["current@example.com"],
        }})
        self.db.set_config("notify", cfg)
        route = notifier._email_route_hash(cfg["email"])
        queued = [
            self.db.add_alert({"delivery_status": status, "payload": {"email_route": route}})["id"]
            for status in ("email_queued", "email_cancelled", "email_queued")
        ]
        changed = self.db.add_alert({
            "delivery_status": "email_cancelled", "payload": {"email_route": "old"},
        })
        for status in ("email_partial", "email_sent", "email_unknown"):
            self.db.add_alert({"delivery_status": status, "payload": {"email_route": route}})

        channel = mock.Mock()
        channel.send.return_value = (True, "SMTP 已接受")
        dispatcher = notifier.AlertDispatcher(self.db, email_channel=channel, max_pending_emails=1)
        try:
            dispatcher.start()
            with dispatcher._pool_cond:
                self.assertTrue(dispatcher._pool_cond.wait_for(
                    lambda: dispatcher._pending_emails == 0 and not dispatcher._retries, timeout=2,
                ))
            dispatcher.start()
        finally:
            dispatcher.shutdown()
        self.assertEqual([call.args[0]["id"] for call in channel.send.call_args_list], queued)
        self.assertEqual(self.db.get_alert(changed["id"])["delivery_status"], "email_failed")
        for alert_id in queued:
            alert = self.db.get_alert(alert_id)
            self.assertEqual(alert["delivery_status"], "email_sent")
            self.assertEqual(alert["payload"]["email_target"]["to_addrs"], ["c***@example.com"])


class MonitorAlertsIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = db_mod.Db(os.path.join(self.tmp.name, "mon_alerts.db"))
        self.mon = monitor.Monitor(self.db, workers=1)

    def tearDown(self):
        self.mon.stop()
        self.db.close()
        self.tmp.cleanup()

    def test_poll_forum_lazy_ip_lookup_and_cache_and_cap(self):
        self.db.add_watch_rule({
            "name": "测试吧浙江IP监控",
            "scope_kind": "forum",
            "scope_key": "测试吧",
            "target_events": ["post"],
            "ip_filters": ["浙江"],
            "notify_channels": ["in_app", "email"],
            "cooldown_sec": 60,
        })
        src = self.db.add_source(
            "forum", "测试吧", title="吧：测试吧",
            meta={"seen_tids": ["100"]},
        )

        profile_calls = []

        class FakeForumClient:
            def forum_threads(self, kw, rn=30):
                # 12 个不同作者的新帖 + 1 个复用作者 201 的新帖，验证最多查 10 次且缓存复用
                threads = [
                    {"tid": 100, "title": "旧帖", "reply_num": 5, "author": "老王",
                     "author_id": 99, "author_name": "lw", "ip_address": "", "abstract": ""}
                ]
                for idx in range(1, 13):
                    threads.append({
                        "tid": 200 + idx,
                        "title": "新帖 %d" % idx,
                        "reply_num": 3,
                        "author": "作者%d" % idx,
                        "author_id": 200 + idx,
                        "author_name": "u%d" % idx,
                        "ip_address": "",
                        "abstract": "正文摘要 %d" % idx,
                    })
                # 同作者 201 的第二贴应命中 IP 缓存，不增加 user_profile 调用
                threads.append({
                    "tid": 999,
                    "title": "作者1二帖",
                    "reply_num": 1,
                    "author": "作者1",
                    "author_id": 201,
                    "author_name": "u1",
                    "ip_address": "",
                    "abstract": "二帖摘要",
                })
                return {"forum": "测试吧", "threads": threads}

            def user_profile(self, uid):
                profile_calls.append(uid)
                return {
                    "uid": uid,
                    "username": "u%d" % uid,
                    "nickname": "作者%d" % (uid - 200),
                    "tieba_uid": "",
                    "portrait": "",
                    "ip_address": "浙江" if uid == 201 else "山东",
                }

        with mock.patch.object(self.mon, "_client", return_value=FakeForumClient()):
            new_cnt, _ = self.mon._poll_forum(src)

        self.assertEqual(new_cnt, 13)
        # 严格遵守至多 10 次懒查上限
        self.assertEqual(len(profile_calls), 10)
        # 作者 201 发了 2 个新帖（201 和 999），第 2 帖通过 IP 缓存同样命中浙江规则！
        alerts = self.db.list_alerts(limit=20)
        self.assertEqual(sorted(a["tid"] for a in alerts), [201, 999])
        self.assertTrue(all(a["ip_address"] == "浙江" for a in alerts))
        self.assertTrue(all(a["delivery_status"] == "email_preview" for a in alerts))

    def test_poll_forum_skips_profile_lookup_without_ip_rules_and_honors_stop(self):
        # 仅配置关键词规则（无 ip_filters），不应调用 user_profile
        self.db.add_watch_rule({
            "name": "仅关键词规则",
            "scope_kind": "forum",
            "scope_key": "关键词吧",
            "target_events": ["post"],
            "keyword_filters": ["实锤"],
        })
        src = self.db.add_source("forum", "关键词吧", title="吧：关键词吧", meta={"seen_tids": ["10"]})
        profile_calls = []

        class KwOnlyClient:
            def forum_threads(self, kw, rn=30):
                return {
                    "forum": kw,
                    "threads": [
                        {"tid": 10, "title": "旧帖", "reply_num": 1, "author": "甲",
                         "author_id": 1, "author_name": "a", "ip_address": "", "abstract": ""},
                        {"tid": 11, "title": "重磅实锤爆料", "reply_num": 5, "author": "乙",
                         "author_id": 2, "author_name": "b", "ip_address": "", "abstract": "证据在此"},
                    ],
                }

            def user_profile(self, uid):
                profile_calls.append(uid)
                return {"uid": uid, "ip_address": "浙江"}

        with mock.patch.object(self.mon, "_client", return_value=KwOnlyClient()):
            self.mon._poll_forum(src)

        self.assertEqual(profile_calls, [])
        alerts = self.db.list_alerts(limit=10)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["tid"], 11)

        # 首次抓帖（is_initial=True）不应刷屏告警
        self.db.add_watch_rule({
            "name": "全站北京IP",
            "scope_kind": "all",
            "target_events": ["reply"],
            "ip_filters": ["北京"],
        })
        tsrc = self.db.add_source("thread", "70001", title="新帖", interval=120)

        class InitialThreadClient:
            def fetch_thread_pb(self, _tid, max_pages=40):
                return {
                    "meta": {"tid": _tid, "title": "新帖", "author": "OP", "author_id": 1, "forum": "测试吧"},
                    "floors": [
                        {"floor": 1, "sub_id": 0, "user_id": 1, "user": "OP",
                         "content": "首楼", "ts": 1700000000, "is_op": True, "ip_address": "北京"},
                    ],
                    "pages": 1, "total_pages": 1, "complete": True,
                }

            def hydrate_subs(self, *args, **kwargs):
                return 0

        with mock.patch.object(self.mon, "_client", return_value=InitialThreadClient()):
            self.mon._poll_thread(tsrc)
        # 仍然只有前面那 1 条告警，首次扫楼不触发 reply 告警
        self.assertEqual(self.db.count_alerts(), 1)

    def test_poll_thread_new_floors_trigger_ip_and_user_rules(self):
        tid = 60001
        src = self.db.add_source("thread", str(tid), title="盯帖测试", interval=120)
        self.db.upsert_thread({"tid": tid, "title": "盯帖测试", "author": "OP", "author_id": 1, "forum": "测试吧"})
        self.db.upsert_floors(tid, [
            {"floor": 1, "sub_id": 0, "user_id": 1, "user": "OP", "content": "首楼",
             "ts": 1700000000, "is_op": True, "ip_address": "北京"},
        ])
        self.db.set_thread_scan(tid, True)

        self.db.add_watch_rule({
            "name": "本帖广东IP回复",
            "scope_kind": "thread",
            "scope_key": str(tid),
            "target_events": ["reply"],
            "ip_filters": ["广东"],
        })
        self.db.add_watch_rule({
            "name": "盯特定用户ID回复",
            "scope_kind": "all",
            "target_events": ["reply"],
            "user_filters": ["777"],
        })

        class FakeThreadClient:
            def fetch_new(self, _tid, last_floor, include_first=False):
                return {
                    "meta": {"tid": _tid, "title": "盯帖测试", "author": "OP",
                             "author_id": 1, "forum": "测试吧"},
                    "floors": [
                        {"floor": 1, "sub_id": 0, "user_id": 1, "user": "OP",
                         "content": "首楼", "ts": 1700000000, "is_op": True, "ip_address": "北京"},
                        {"floor": 2, "sub_id": 0, "user_id": 777, "user": "关键人物",
                         "content": "我来爆料了", "ts": 1700000300, "is_op": False, "ip_address": "广东"},
                    ],
                    "pages": 1,
                }

            def hydrate_subs(self, *args, **kwargs):
                return 0

        with mock.patch.object(self.mon, "_client", return_value=FakeThreadClient()):
            new_cnt, _ = self.mon._poll_thread(src)

        self.assertEqual(new_cnt, 1)
        alerts = self.db.list_alerts(limit=10)
        self.assertEqual(len(alerts), 2)
        rule_names = {a["rule_name"] for a in alerts}
        self.assertEqual(rule_names, {"本帖广东IP回复", "盯特定用户ID回复"})
        self.assertTrue(all(a["floor"] == 2 and a["ip_address"] == "广东" for a in alerts))

    def test_thread_and_user_outboxes_share_subpost_identity(self):
        rule = self.db.add_watch_rule({
            "name": "盯人回复", "scope_kind": "user", "scope_key": "12345",
            "target_events": ["reply"], "notify_channels": ["in_app"], "cooldown_sec": 60,
        })
        thread = self.db.add_source("thread", "1212")
        user = self.db.add_source("user", "12345", meta={"initialized": True, "seen_replies": ["199"]})
        meta = {"tid": 1212, "title": "测试帖"}
        self.db.upsert_thread(meta)
        self.db.upsert_floors(1212, [{"floor": 4, "pid": 100, "sub_id": 0}])
        self.db.set_thread_scan(1212, True)
        client = mock.Mock(spec=["fetch_new", "hydrate_subs", "user_profile", "user_posts"])
        client.fetch_new.return_value = {"meta": meta, "floors": [
            {"floor": 4, "pid": 100, "sub_id": 200, "user_id": 12345, "content": "楼中楼"},
            {"floor": 5, "pid": 201, "sub_id": 0, "user_id": 67890, "user": "12345", "content": "同名"},
        ]}
        client.user_profile.return_value = {"username": "甲"}
        client.user_posts.side_effect = [{"items": []}, {"items": [
            {"tid": 1212, "pid": 200, "content": "楼中楼"},
            {"tid": 1212, "ts": 1700000001, "content": "第一条"},
            {"tid": 1212, "ts": 1700000002, "content": "第二条"},
        ]}]
        with mock.patch.object(self.mon, "_client", return_value=client):
            self.mon._run_source(thread)
            self.mon._run_source(user)
        for source in (thread, user):
            self.assertEqual(self.db.get_source(source["id"])["status"], "ok")
        self.assertEqual(self.db.pending_alert_count(), 0)
        self.assertCountEqual([row["summary"] for row in self.db.list_alerts()], ["楼中楼", "第一条", "第二条"])
        self.assertEqual(self.db.get_watch_rule(rule["id"])["hit_count"], 3)

    def test_poll_user_baseline_then_new_post_reply_ip_change_and_hidden(self):
        uid = 50505
        src = self.db.add_source("user", str(uid), title="用户：小盯", interval=120)
        self.db.add_watch_rule({
            "name": "盯小盯全部动态",
            "scope_kind": "user",
            "scope_key": str(uid),
            "target_events": ["post", "reply", "ip_change"],
            "ip_filters": [],
            "user_filters": [],
            "keyword_filters": [],
        })

        state = {
            "ip": "浙江",
            "threads": [{"tid": 1001, "pid": 11, "forum": "杭州", "title": "历史旧帖",
                         "content": "旧帖内容", "ts": 1700000000, "is_thread": True, "reply_num": 3}],
            "replies": [{"tid": 1002, "pid": 21, "forum": "杭州", "title": "旧回帖",
                         "content": "旧回复", "ts": 1700000010, "is_thread": False, "reply_num": 5}],
            "hidden": False,
        }

        class FakeUserClient:
            def user_profile(self, _uid):
                return {
                    "uid": _uid,
                    "username": "xiaoding_raw",
                    "nickname": "小盯",
                    "tieba_uid": "9950505",
                    "portrait": "tb.1.xd",
                    "ip_address": state["ip"],
                }

            def user_posts(self, _uid, is_thread=True, pn=1, rn=15):
                if state["hidden"]:
                    return {"items": [], "hidden": True, "notice": "该用户已隐藏发帖记录"}
                return {
                    "items": list(state["threads"] if is_thread else state["replies"]),
                    "hidden": False,
                    "notice": "",
                }

        with mock.patch.object(self.mon, "_client", return_value=FakeUserClient()):
            # 1. 首次轮询通过 _run_source：建立基线，不触发历史告警，同时写入 profile_snapshots
            self.mon._run_source(src)
            saved_src = self.db.get_source(src["id"])
            self.assertEqual(saved_src["status"], "ok")
            self.assertTrue(saved_src["meta"]["initialized"])
            self.assertEqual(saved_src["meta"]["last_ip"], "浙江")
            self.assertEqual(self.db.count_alerts(), 0)
            hist = self.db.get_profile_history("tieba", str(uid))
            self.assertEqual(hist["count"], 1)

            # 2. 二次轮询：新增主题帖 + 新增回复 + IP 属地变更 -> 触发 3 条告警和对应事件
            state["ip"] = "上海"
            state["threads"].insert(0, {
                "tid": 2001, "pid": 12, "forum": "上海", "title": "刚发的新帖",
                "content": "新帖正文", "ts": 1700000500, "is_thread": True, "reply_num": 0,
            })
            state["replies"].insert(0, {
                "tid": 2002, "pid": 22, "forum": "上海", "title": "某热帖",
                "content": "刚发的新回复", "ts": 1700000600, "is_thread": False, "reply_num": 10,
            })
            self.mon._run_source(saved_src)

            alerts = self.db.list_alerts(limit=10)
            self.assertEqual(len(alerts), 3)
            self.assertEqual({a["event_kind"] for a in alerts}, {"post", "reply", "ip_change"})
            ev_kinds = {e["kind"] for e in self.db.list_events(20)}
            self.assertTrue({"user_post", "user_reply", "user_ip", "alert"}.issubset(ev_kinds))
            hist2 = self.db.get_profile_history("tieba", str(uid))
            self.assertEqual(hist2["count"], 2)

            # 3. 用户开启主页隐藏：优雅记录 posts_hidden / replies_hidden，不标红报错
            state["hidden"] = True
            self.mon._run_source(self.db.get_source(src["id"]))
            after_hidden = self.db.get_source(src["id"])
            self.assertEqual(after_hidden["status"], "ok")
            self.assertEqual(after_hidden["last_error"], "")
            self.assertTrue(after_hidden["meta"]["posts_hidden"])
            self.assertTrue(after_hidden["meta"]["replies_hidden"])
            self.assertIsInstance(after_hidden["meta"]["user"]["uid"], str)


class ReviewFixesRegressionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = db_mod.Db(os.path.join(self.tmp.name, "reg.db"))
        self.mon = monitor.Monitor(self.db, workers=2)

    def tearDown(self):
        self.mon.stop()
        self.db.close()
        self.tmp.cleanup()

    def test_empty_page_does_not_soft_delete_or_mark_complete(self):
        client = tieba.TiebaClient(delay=0)
        empty_payload = {
            "error_code": 0,
            "thread": {"title": "被审核帖", "author": {"id": 1, "name_show": "OP"}},
            "forum": {"id": 2, "name": "测试吧"},
            "page": {},
            "post_list": [],
        }
        with mock.patch.object(client, "page_pb", return_value=empty_payload):
            pb = client.fetch_thread_pb(10001)
            self.assertFalse(pb["complete"])
            self.assertEqual(pb["floors"], [])
        with mock.patch.object(client, "page", return_value=empty_payload):
            ft = client.fetch_thread(10001)
            self.assertFalse(ft["complete"])
            self.assertEqual(ft["floors"], [])

        # DB 层拒绝空集合清空整帖
        self.db.upsert_thread({"tid": 10001, "title": "旧帖", "author": "OP", "author_id": 1})
        self.db.upsert_floors(10001, [
            {"floor": 1, "sub_id": 0, "user_id": 1, "user": "OP", "content": "1楼", "ts": 1700000000},
            {"floor": 2, "sub_id": 0, "user_id": 2, "user": "甲", "content": "2楼", "ts": 1700000100},
        ])
        self.assertEqual(self.db.mark_missing_deleted(10001, []), 0)
        self.assertEqual(len(self.db.list_floor_rows(10001)), 2)

        # Monitor 遇到空页或 aborted=True 时既不软删也不标记 full_scanned
        src = self.db.add_source("thread", "10001", title="旧帖", interval=120)

        class EmptyClient:
            def fetch_thread_pb(self, _tid, max_pages=40):
                return {
                    "meta": {"tid": _tid, "title": "旧帖", "author": "OP", "author_id": 1},
                    "floors": [], "pages": 1, "total_pages": 1, "aborted": False, "complete": True,
                }

            def hydrate_subs(self, *args, **kwargs):
                return 0

        with mock.patch.object(self.mon, "_client", return_value=EmptyClient()):
            self.mon._poll_thread(src)
        self.assertEqual(len(self.db.list_floor_rows(10001)), 2)
        self.assertEqual(self.db.get_thread(10001)["full_scanned"], 0)

        class AbortedClient:
            def fetch_thread_pb(self, _tid, max_pages=40):
                return {
                    "meta": {"tid": _tid, "title": "旧帖", "author": "OP", "author_id": 1},
                    "floors": [{"floor": 1, "sub_id": 0, "user_id": 1, "user": "OP", "content": "1楼", "ts": 1700000000}],
                    "pages": 1, "total_pages": 3, "aborted": True, "complete": False,
                }

            def hydrate_subs(self, *args, **kwargs):
                return 0

        with mock.patch.object(self.mon, "_client", return_value=AbortedClient()):
            self.mon._poll_thread(src)
        self.assertEqual(self.db.get_thread(10001)["full_scanned"], 0)

    def test_user_posts_wrapped_replies_with_top_post_id_and_thread_filter(self):
        client = tieba.TiebaClient(delay=0)

        def fake_urlopen(req, **_kwargs):
            return 200, {}, json.dumps({
                "error_code": "0",
                "post_list": [
                    {
                        "thread_id": "40001",
                        "post_id": "99999",
                        "is_thread": "0",
                        "forum_name": "测试吧",
                        "title": "热帖",
                        "content": [
                            {"post_id": "51001", "create_time": "1700001000",
                             "post_content": [{"type": 0, "text": "回复A"}]},
                            {"post_id": "51002", "create_time": "1700001100",
                             "post_content": [{"type": 0, "text": "回复B"}]},
                        ],
                    },
                    {
                        "thread_id": "40002",
                        "post_id": "52001",
                        "is_thread": "1",
                        "forum_name": "测试吧",
                        "title": "新主题帖",
                        "content": [{"type": 0, "text": "主题正文"}],
                        "create_time": "1700001200",
                    },
                ],
            }).encode("utf-8")

        with mock.patch.object(util, "safe_urlopen", side_effect=fake_urlopen):
            res = client.user_posts(7001, is_thread=False)
        self.assertEqual(len(res["items"]), 3)
        self.assertEqual([it["pid"] for it in res["items"][:2]], [51001, 51002])
        self.assertTrue(res["items"][2]["is_thread"])

        # _poll_user 必须过滤掉 replies_res 中的 is_thread=True，不误报 user_reply
        src = self.db.add_source(
            "user", "7001", title="用户：小测",
            meta={"initialized": True, "seen_threads": ["1"], "seen_replies": ["1"], "last_ip": "浙江"},
        )
        self.db.add_watch_rule({
            "name": "盯小测", "scope_kind": "user", "scope_key": "7001",
            "target_events": ["post", "reply"],
        })

        class MixedReplyClient:
            def user_profile(self, _uid):
                return {"uid": 7001, "username": "u7001", "nickname": "小测",
                        "intro": "我的签名", "tieba_uid": "", "portrait": "", "ip_address": "浙江"}

            def user_posts(self, _uid, is_thread=True, pn=1, rn=15):
                if is_thread:
                    return {"items": [{"tid": 40002, "pid": 52001, "forum": "测试吧",
                                       "title": "新主题帖", "content": "主题正文",
                                       "ts": 1700001200, "is_thread": True}], "hidden": False, "notice": ""}
                return {"items": [{"tid": 40002, "pid": 52001, "forum": "测试吧",
                                   "title": "新主题帖", "content": "主题正文",
                                   "ts": 1700001200, "is_thread": True}], "hidden": False, "notice": ""}

        with mock.patch.object(self.mon, "_client", return_value=MixedReplyClient()):
            new_cnt, _ = self.mon._poll_user(src)
        self.assertEqual(new_cnt, 1)
        alerts = self.db.list_alerts(limit=10)
        self.assertEqual([a["event_kind"] for a in alerts], ["post"])
        ev_kinds = [e["kind"] for e in self.db.list_events(20)]
        self.assertIn("user_post", ev_kinds)
        self.assertNotIn("user_reply", ev_kinds)

    def test_profile_history_newest_limit_intro_preservation_and_prune(self):
        for i in range(1, 6):
            self.assertTrue(self.db.record_profile_snapshot({
                "platform": "tieba",
                "uid": "12345",
                "username": "u_%d" % i,
                "nickname": "nick_%d" % i,
                "intro": "固定签名",
                "ip_address": "浙江",
                "observed_at": 1700000000 + i * 10,
            }))
        # 局部快照省略 intro 时应沿用最新快照的 intro，不产生假变更
        self.assertFalse(self.db.record_profile_snapshot({
            "platform": "tieba",
            "uid": "12345",
            "username": "u_5",
            "nickname": "nick_5",
            "ip_address": "浙江",
            "observed_at": 1700000100,
        }))
        self.assertEqual(self.db.count_profile_snapshots("tieba", "12345"), 5)

        hist = self.db.get_profile_history("tieba", "12345", limit=2)
        self.assertEqual([s["nickname"] for s in hist["snapshots"]], ["nick_5", "nick_4"])
        self.assertEqual([c["nickname"] for c in hist["nickname_changes"]], ["nick_5", "nick_4"])

        # prune_history 全局裁剪 profile_snapshots
        self.db.prune_history(max_snapshots=2)
        self.assertEqual(self.db.count_profile_snapshots("tieba", "12345"), 2)

    def test_atomic_cooldown_dedupe_cross_source_and_concurrent_threads(self):
        rule = self.db.add_watch_rule({
            "name": "全站浙江",
            "scope_kind": "all",
            "target_events": ["post", "reply"],
            "ip_filters": ["浙江"],
            "cooldown_sec": 300,
        })
        dispatcher = notifier.AlertDispatcher(self.db)
        try:
            # 1) 4 线程并发投递同一新帖，仅允许入库 1 条告警且 hit_count == 1
            import threading as _th
            cand = {
                "event_kind": "post", "tid": 88001, "forum": "测试吧",
                "title": "并发测试", "content": "正文",
                "author": "甲", "author_id": 10, "ip_address": "浙江",
            }
            barrier = _th.Barrier(4)
            results = []
            lock = _th.Lock()

            def _worker():
                barrier.wait()
                got = dispatcher.evaluate_and_dispatch([cand])
                with lock:
                    results.extend(got)

            threads = [_th.Thread(target=_worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(len(results), 1)
            self.assertEqual(self.db.get_watch_rule(rule["id"])["hit_count"], 1)

            # 2) 盯吧与盯人对同一 tid 发帖统一为 post:<tid>，不会重复告警
            dup_from_user = dict(cand, dedupe_key="user_post:10:88001")
            self.assertEqual(dispatcher.evaluate_and_dispatch([dup_from_user]), [])

            # 3) 盯帖与盯人对同一 (tid, pid) 回复统一为 reply:<tid>:<pid>
            r_from_thread = {
                "event_kind": "reply", "tid": 88002, "floor": 5, "sub_id": 0, "pid": 99005,
                "content": "主楼回复", "author": "甲", "author_id": 10, "ip_address": "浙江",
            }
            r_from_user = {
                "event_kind": "reply", "tid": 88002, "floor": 0, "sub_id": 0, "pid": 99005,
                "content": "主楼回复", "author": "甲", "author_id": 10, "ip_address": "浙江",
                "dedupe_key": "user_reply:10:99005",
            }
            self.assertEqual(len(dispatcher.evaluate_and_dispatch([r_from_thread])), 1)
            self.assertEqual(dispatcher.evaluate_and_dispatch([r_from_user]), [])

            # 4) 同主楼下的两条不同楼中楼不互相碰撞去重
            sub1 = {
                "event_kind": "reply", "tid": 88002, "floor": 5, "sub_id": 7001, "pid": 99005,
                "content": "楼中楼1", "author": "乙", "author_id": 11, "ip_address": "浙江",
            }
            sub2 = {
                "event_kind": "reply", "tid": 88002, "floor": 5, "sub_id": 7002, "pid": 99005,
                "content": "楼中楼2", "author": "丙", "author_id": 12, "ip_address": "浙江",
            }
            self.assertEqual(len(dispatcher.evaluate_and_dispatch([sub1, sub2])), 2)
        finally:
            dispatcher.shutdown()

    def test_email_queue_bound_shutdown_timeout_and_addr_and_password_whitespace(self):
        # 1) 严格单邮箱校验拒绝逗号多地址与非法地址
        for bad in ("a@b.com,evil@c.com", "@", "foo@@bar.com", "Bob <bob@example.com>", "a@b\r\n"):
            self.assertFalse(notifier.is_valid_email_addr(bad), bad)
        self.assertEqual(notifier.validate_email_addr("user@example.com"), "user@example.com")

        # 2) password 保留首尾空格（仅剥离 \r\n\x00），且有 username 无 password 时 configured=False
        norm = notifier.normalize_notify_config({
            "email": {
                "enabled": True, "smtp_host": "smtp.example.com",
                "username": "u@example.com", "password": "  pw with space \r\n",
                "from_addr": "u@example.com", "to_addrs": ["to@example.com"],
            }
        })
        self.assertEqual(norm["email"]["password"], "  pw with space ")
        pub_no_pwd = notifier.public_notify_config({
            "email": {
                "enabled": True, "smtp_host": "smtp.example.com",
                "username": "u@example.com", "password": "",
                "from_addr": "u@example.com", "to_addrs": ["to@example.com"],
            }
        })
        self.assertFalse(pub_no_pwd["email"]["configured"])

        # 3) 待发队列上限 + shutdown(timeout=...) 快速退出不阻塞
        import threading as _th
        started = _th.Event()
        release = _th.Event()
        done_evt = _th.Event()

        class BlockingChannel:
            def send(self, alert, notify_cfg):
                started.set()
                release.wait(timeout=5.0)
                done_evt.set()
                return True, "ok"

        self.db.set_config("notify", {
            "email": {
                "enabled": True, "smtp_host": "smtp.example.com", "smtp_port": 465,
                "security": "ssl", "username": "u@example.com", "password": "secret",
                "from_addr": "u@example.com", "to_addrs": ["to@example.com"],
            }
        })
        self.db.add_watch_rule({
            "name": "队列测试", "scope_kind": "all", "ip_filters": ["浙江"],
            "notify_channels": ["in_app", "email"], "cooldown_sec": 0,
        })
        disp = notifier.AlertDispatcher(
            self.db, email_channel=BlockingChannel(), max_workers=1, max_pending_emails=2,
        )
        cands = [
            {"event_kind": "post", "tid": 91000 + i, "title": "帖%d" % i, "ip_address": "浙江"}
            for i in range(4)
        ]
        created = disp.evaluate_and_dispatch(cands)
        self.assertEqual(len(created), 4)
        self.assertTrue(started.wait(timeout=2.0))
        self.assertEqual(disp._pending_emails, 2)
        for alert in created[2:]:
            self.assertEqual(self.db.get_alert(alert["id"])["delivery_status"], "email_queued")

        t0 = time.monotonic()
        disp.shutdown(timeout=0.1)
        elapsed = time.monotonic() - t0
        running_id, queued_id = created[0]["id"], created[1]["id"]
        try:
            self.assertLess(elapsed, 1.5)
            self.assertEqual(disp._pending_emails, 1)
            self.assertEqual(self.db.get_alert(running_id)["delivery_status"], "email_unknown")
            self.assertEqual(self.db.get_alert(queued_id)["delivery_status"], "email_cancelled")
            legacy_id = self.db.add_alert({"delivery_status": "email_pending"})["id"]
            self.db.close()
        finally:
            release.set()
        self.assertTrue(done_evt.wait(timeout=2.0))
        with disp._pool_cond:
            self.assertTrue(disp._pool_cond.wait_for(lambda: disp._pending_emails == 0, timeout=2))

        # 模拟进程重新启动，旧版待发与关停时在途的邮件均无法安全重发。
        self.db = db_mod.Db(os.path.join(self.tmp.name, "reg.db"))
        self.assertEqual(self.db.recover_pending_emails(), 1)
        self.assertEqual(self.db.recover_pending_emails(), 0)
        channel = mock.Mock()
        channel.send.return_value = (True, "SMTP 已接受")
        restarted = notifier.AlertDispatcher(self.db, email_channel=channel)
        try:
            restarted.start()
            restarted.start()
        finally:
            restarted.shutdown()
        self.assertCountEqual(
            [call.args[0]["id"] for call in channel.send.call_args_list],
            [alert["id"] for alert in created[1:]],
        )
        for alert_id in (legacy_id, running_id):
            self.assertEqual(self.db.get_alert(alert_id)["delivery_status"], "email_unknown")
        for alert in created[1:]:
            self.assertEqual(self.db.get_alert(alert["id"])["delivery_status"], "email_sent")

    def test_util_safe_int_sqlite_overflow_cookie_tokens_and_db_helpers(self):
        self.assertEqual(util.safe_int(True, 60), 60)
        self.assertEqual(util.safe_int(False, 60), 60)
        self.assertEqual(util.safe_int(1700000000.9, 0), 1700000000)
        self.assertEqual(util.safe_int(float("inf"), 7), 7)
        self.assertIsNone(util.parse_tid("99999999999999999999999999"))
        self.assertIsNone(util.parse_tid("１２３４５６７８"))
        self.assertEqual(util.safe_sqlite_int(10**30, -1), -1)
        self.assertEqual(util.normalize_cookie("RAWTOKEN\r\n"), "BDUSS=RAWTOKEN")
        self.assertEqual(util.normalize_cookie("BDUSS=abc; STOKEN=def"), "BDUSS=abc; STOKEN=def")
        self.assertEqual(util.split_tokens("a, b；c，a\nd"), ["a", "b", "c", "d"])

        # 超大 64 位整数不触发 SQLite OverflowError
        huge = 10**30
        self.assertIsNone(self.db.get_alert(huge))
        self.assertFalse(self.db.delete_alert(huge))
        self.assertEqual(self.db.list_alerts(rule_id=huge), [])

        # count_watch_rules / set_configs_atomic / update_watch_rule 非空守卫 / list_alerts offset
        r1 = self.db.add_watch_rule({"name": "R1", "enabled": True, "ip_filters": ["浙江"]})
        self.db.add_watch_rule({"name": "R2", "enabled": False, "ip_filters": ["上海"]})
        self.assertEqual(self.db.count_watch_rules(), (2, 1))
        upd = self.db.update_watch_rule(r1["id"], target_events=[], notify_channels=[])
        self.assertEqual(upd["target_events"], ["post", "reply"])
        self.assertEqual(upd["notify_channels"], ["in_app"])

        self.db.set_configs_atomic({"k1": {"a": 1}, "k2": [1, 2]})
        self.assertEqual(self.db.get_config("k1"), {"a": 1})
        self.assertEqual(self.db.get_config("k2"), [1, 2])

        for idx in range(5):
            self.db.add_alert({"rule_id": r1["id"], "title": "A%d" % idx, "created_at": 1700000000 + idx})
        page2 = self.db.list_alerts(limit=2, offset=2)
        self.assertEqual([a["title"] for a in page2], ["A2", "A1"])

    def test_forum_ad_tid_filter_tbs_cookie_race_and_digit_nickname_match(self):
        # 1) forum_threads 过滤广告 tid <= 0 并保留 tieba_uid
        client = tieba.TiebaClient(delay=0)

        def fake_urlopen(req, **_kwargs):
            if "/c/s/pc/sync" in req.full_url:
                return 200, {}, json.dumps({"data": {"anti": {"tbs": "t1"}}}).encode()
            return 200, {}, json.dumps({
                "error_code": 0,
                "forum": {"name": "测试吧"},
                "user_list": [{"id": 99, "name": "raw_u", "name_show": "9527", "tieba_uid": "778899"}],
                "thread_list": [
                    {"id": 0, "title": "广告卡片"},
                    {"title": "缺ID直播间"},
                    {"id": 60001, "title": "正常帖", "author_id": 99, "reply_num": 3},
                ],
            }).encode()

        with mock.patch.object(util, "safe_urlopen", side_effect=fake_urlopen):
            res = client.forum_threads("测试吧")
        self.assertEqual([t["tid"] for t in res["threads"]], [60001])
        self.assertEqual(res["threads"][0]["tieba_uid"], "778899")

        # 2) sync_tbs 并发更新 Cookie 时旧请求不覆写新缓存
        shared = {"cookie": "BDUSS=OLD", "tbs": "", "ts": 0.0}
        c_old = tieba.TiebaClient(cookie="BDUSS=OLD", tbs_cache=shared)

        def switch_cookie_during_sync(req, **_kwargs):
            shared["cookie"] = "BDUSS=NEW"
            shared["tbs"] = ""
            return 200, {}, json.dumps({"data": {"anti": {"tbs": "stale_tbs"}}}).encode()

        with mock.patch.object(util, "safe_urlopen", side_effect=switch_cookie_during_sync):
            self.assertEqual(c_old.sync_tbs(force=True), "stale_tbs")
        self.assertEqual(shared["cookie"], "BDUSS=NEW")
        self.assertEqual(shared["tbs"], "")

        # 3) 纯数字昵称与 author_id=0 回退 user_id
        rules = [
            {"id": 1, "enabled": True, "scope_kind": "all", "target_events": ["reply"], "user_filters": ["9527"]},
            {"id": 2, "enabled": True, "scope_kind": "all", "target_events": ["reply"], "user_filters": ["4321"]},
        ]
        self.assertEqual(
            [r["id"] for r, _ in notifier.match_rules(rules, {"event_kind": "reply", "author": "9527", "author_id": 1})],
            [1],
        )
        self.assertEqual(
            [r["id"] for r, _ in notifier.match_rules(rules, {"event_kind": "reply", "author": "甲", "author_id": 0, "user_id": 4321})],
            [2],
        )

    def test_vision_image_summarize_prompts_render_and_monitor_perf_fixes(self):
        # 1) vision 超过 MAX_VISION_IMAGE_BYTES 拒读并走本地兜底；anthropic 不拼 /v1/v1/messages
        with tempfile.TemporaryDirectory() as tmp:
            big_img = os.path.join(tmp, "big.png")
            with open(big_img, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
            cfg = {"type": "openai", "base_url": "https://api.openai.com/v1", "api_key": "sk-1234567890", "enabled": True}
            with mock.patch.object(os.path, "getsize", return_value=vision.MAX_VISION_IMAGE_BYTES + 1), \
                 mock.patch.object(vision, "_local_result", return_value={"engine": "macos-vision", "type": "other", "ocr_text": "ok"}):
                out = vision.analyze(big_img, cfg=cfg)
            self.assertIn("模型失败兜底", out["engine"])
            self.assertIn("超过上限", out["error"])

        seen_urls = []

        def capture_url(req, **_kwargs):
            seen_urls.append(req.full_url)
            if "/messages" in req.full_url:
                return 200, {}, json.dumps({"content": [{"text": '{"type":"chat","ocr_text":"hi"}'}]}).encode()
            return 200, {}, json.dumps({"data": [{"b64_json": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="}]}).encode()

        with mock.patch.object(util, "safe_urlopen", side_effect=capture_url):
            vision._call_anthropic({"base_url": "https://api.anthropic.com/v1", "api_key": "sk-ant-12345"}, "AAAA", "image/png", "")
            image.generate_cover(
                {"enabled": True, "api_key": "sk-123456", "base_url": "https://api.openai.com/v1/images/generations"},
                "p", os.path.join(self.tmp.name, "c.png"),
            )
        self.assertEqual(seen_urls[0], "https://api.anthropic.com/v1/messages")
        self.assertEqual(seen_urls[1], "https://api.openai.com/v1/images/generations")

        # 2) summarize classified=0 不假充 1；generate_story 不重复查 list_floor_rows
        plain_floors = [{"floor": 1, "sub_id": 0, "user_id": 1, "user_name": "甲",
                         "content": "今天天气不错，记录一下日常经过。", "ts": 1700000000, "is_op": True}]
        self.assertEqual(summarize.analyze(plain_floors)["classified"], 0)
        q_md = summarize.offline_report("quick", {"tid": 1, "title": "日常"}, plain_floors)
        self.assertIn("0 楼", q_md)
        self.assertNotIn("明确表态的 1 楼", q_md)

        self.db.upsert_thread({"tid": 301, "title": "故事1", "author": "A", "author_id": 1, "forum": "测试吧"})
        self.db.upsert_floors(301, [{"floor": 1, "sub_id": 0, "user_id": 1, "user": "A", "content": "内容1", "ts": 1700000000}])
        self.db.save_story({"id": "st_perf", "title": "故事1", "forum": "测试吧", "status": "manual"}, [{"tid": 301, "role": "主贴"}])
        with mock.patch.object(self.db, "list_floor_rows", side_effect=AssertionError("不应重复全表读楼层")):
            rep = summarize.generate_story(self.db, "st_perf", mode="daily", provider="local")
        self.assertEqual(rep["meta"]["floors"], 1)

        # 3) prompts.format_story_thread 包含楼中楼识图
        block = prompts.format_story_thread(
            "T1", {"title": "主帖", "author": "A"},
            [{"floor": 2, "sub_id": 0, "user_name": "B", "content": "二楼",
              "subs": [{"floor": 2, "sub_id": 99, "user_name": "C", "content": "附图"}]}],
            {(2, 99): [{"analysis": {"type": "chat", "ocr_text": "楼中楼证据123", "description": "聊天"}}]},
            {"floors": 2, "participants": 2},
        )
        self.assertIn("楼中楼证据123", block)

        # 4) render.report_page 不再硬编码 postMessage(..., '*')
        html_out = render.report_page({"id": "r1", "tid": 1, "title": "测试", "markdown": "# hi"})
        self.assertIn("window.location.origin", html_out)
        self.assertNotIn("postMessage({type:'guatan-copy-md',text:text},'*')", html_out)

        # 5) 增量盯帖无图时不调 register_thread；_run_source 停止信号直接返回
        self.db.upsert_thread({"tid": 401, "title": "无图帖", "author": "OP", "author_id": 1})
        self.db.upsert_floors(401, [{"floor": 1, "sub_id": 0, "user_id": 1, "user": "OP", "content": "1楼", "ts": 1700000000}])
        self.db.set_thread_scan(401, True)
        tsrc = self.db.add_source("thread", "401", title="无图帖", interval=120)

        class NoImgClient:
            def fetch_new(self, _tid, _last, include_first=False):
                return {
                    "meta": {"tid": _tid, "title": "无图帖", "author": "OP", "author_id": 1},
                    "floors": [{"floor": 2, "sub_id": 0, "user_id": 2, "user": "甲",
                                "content": "纯文字回复", "ts": 1700000100, "images": 0, "media": []}],
                    "pages": 1,
                }

            def hydrate_subs(self, *args, **kwargs):
                return 0

        with mock.patch.object(self.mon, "_client", return_value=NoImgClient()), \
             mock.patch.object(self.mon.media, "register_thread") as reg_mock:
            self.mon._poll_thread(tsrc)
            reg_mock.assert_not_called()

        self.mon._stop.set()
        with mock.patch.object(self.mon, "_poll_thread", side_effect=AssertionError("停止后不应轮询")):
            self.mon._run_source(tsrc)

    def test_proto_is_thread_fn4_gunzip_pb_iter_limits_and_find_user_replies(self):
        import gzip as _gzip
        import inspect

        # 1) Protobuf fn==4 (is_thread=1) 混入回复不误报，同时覆盖补码还原、_pb_varint 极负值与 type=4 回退 un
        sub_reply = (
            tieba._pb_bytes(1, tieba._pb_int(1, 4) + tieba._pb_str(5, "被艾特用户"))
            + tieba._pb_int(2, 1797001000)
            + tieba._pb_int(4, 61001)
        )
        pb_reply_item = (
            tieba._pb_int(2, 50001)
            + tieba._pb_int(4, 0)
            + tieba._pb_str(6, "测试吧")
            + tieba._pb_str(7, "普通回复帖")
            + tieba._pb_bytes(8, sub_reply)
            + tieba._pb_bytes(40, tieba._pb_int(1, -5))
        )
        pb_mixed_thread = (
            tieba._pb_int(2, 50002)
            + tieba._pb_int(3, 62001)
            + tieba._pb_int(4, 1)
            + tieba._pb_int(5, 1797001200)
            + tieba._pb_str(6, "测试吧")
            + tieba._pb_str(7, "混入回复流的主题帖")
            + tieba._pb_bytes(49, tieba._pb_int(1, 0) + tieba._pb_str(2, "一楼主题正文"))
        )
        raw_pb = tieba._pb_bytes(
            2,
            tieba._pb_bytes(1, pb_reply_item) + tieba._pb_bytes(1, pb_mixed_thread),
        )
        parsed = tieba.parse_userpost_proto_response(raw_pb, is_thread=False)
        self.assertEqual(parsed["post_list"][0]["is_thread"], 0)
        self.assertEqual(parsed["post_list"][0]["agree_num"], -5)
        self.assertEqual(parsed["post_list"][1]["is_thread"], 1)

        # 负错误码补码还原、极负 varint 不死循环、大小写 bduss 提取
        err_neg_pb = tieba._pb_bytes(1, tieba._pb_int(1, -123) + tieba._pb_str(2, "neg err"))
        self.assertEqual(tieba.parse_userpost_proto_response(err_neg_pb)["error_code"], -123)
        self.assertTrue(len(tieba._pb_varint(-(1 << 70))) > 0)
        self.assertEqual(tieba.extract_bduss("stoken=1; bduss=LowerCaseToken; foo=bar"), "LowerCaseToken")

        # user_posts 解析 Protobuf 响应后正确标出 is_thread=True，monitor._poll_user 过滤不误报
        client = tieba.TiebaClient(delay=0)
        with mock.patch.object(util, "safe_urlopen", return_value=(200, {}, raw_pb)):
            up_res = client.user_posts(7002, is_thread=False)
        self.assertEqual(len(up_res["items"]), 2)
        self.assertFalse(up_res["items"][0]["is_thread"])
        self.assertEqual(up_res["items"][0]["content"], "被艾特用户")
        self.assertTrue(up_res["items"][1]["is_thread"])

        src_pb = self.db.add_source(
            "user", "7002", title="用户：PB测试",
            meta={"initialized": True, "seen_threads": ["50002"], "seen_replies": ["61001"], "last_ip": "浙江"},
        )
        self.db.add_watch_rule({
            "name": "盯PB用户", "scope_kind": "user", "scope_key": "7002",
            "target_events": ["reply"],
        })

        raw_pb_threads_only = tieba._pb_bytes(2, tieba._pb_bytes(1, pb_mixed_thread))

        def fake_poll_urlopen(req, **_kwargs):
            if "/c/u/user/profile" in req.full_url:
                return 200, {}, json.dumps({
                    "error_code": "0",
                    "user": {"id": 7002, "name": "u7002", "name_show": "PB测试", "ip_address": "浙江"},
                }).encode("utf-8")
            if "/c/u/feed/userpost" in req.full_url:
                if b"\x20\x01" in (req.data or b""):
                    return 200, {}, raw_pb_threads_only
                return 200, {}, raw_pb
            raise AssertionError("unexpected url: " + req.full_url)

        with mock.patch.object(util, "safe_urlopen", side_effect=fake_poll_urlopen):
            new_cnt, _ = self.mon._poll_user(src_pb)
        self.assertEqual(new_cnt, 0)
        self.assertEqual(self.db.list_alerts(limit=10), [])

        # 2) maybe_gunzip 坏流/截断流与炸弹均抛 ValueError，user_posts 转为 TiebaError
        trunc_gz = _gzip.compress(b"hello world" * 20)[:12]
        with self.assertRaises(ValueError):
            tieba.maybe_gunzip(trunc_gz)
        with self.assertRaises(ValueError):
            tieba.maybe_gunzip(b"\x1f\x8bnot-valid-gzip")
        bomb_gz = _gzip.compress(b"A" * 4096)
        with self.assertRaises(ValueError):
            tieba.maybe_gunzip(bomb_gz, max_bytes=128)
        with mock.patch.object(util, "safe_urlopen", return_value=(200, {}, trunc_gz)):
            with self.assertRaises(tieba.TiebaError):
                client.user_posts(7002, is_thread=False)

        # 3) _pb_iter 惰性生成器 + 单消息字段数上限保护 + BLOCK_MARKERS 8KB 窗口
        gen = tieba._pb_iter(b"\x08\x01\x08\x02")
        self.assertTrue(inspect.isgenerator(gen))
        self.assertEqual(list(gen), [(1, 0, 1), (1, 0, 2)])
        with self.assertRaises(ValueError):
            list(tieba._pb_iter(b"\x08\x01" * 11, max_fields=10))
        with self.assertRaises(ValueError):
            list(tieba._pb_iter(b"\x08\x01" * (tieba.PB_MAX_FIELDS + 1)))

        html_block = ("<html><head>" + ("x" * 1000) + "</head><body>百度安全验证</body></html>").encode("utf-8")
        with self.assertRaises(tieba.TiebaError):
            tieba.parse_userpost_proto_response(html_block)

        # 4) db.find_user_replies 自回复不误标 parent_author、忽略已删楼层并返回 thread_author_uid
        self.db.upsert_thread({
            "tid": 88010,
            "title": "主帖标题",
            "author": "楼主昵称",
            "author_id": 10001,
            "forum": "测试吧",
            "create_ts": 1797000000,
            "reply_num": 10,
        })
        self.db.upsert_floors(88010, [
            {"floor": 1, "sub_id": 0, "pid": 1, "user_id": 10001, "user": "楼主昵称", "content": "1楼正文", "ts": 1797000000},
            {"floor": 2, "sub_id": 0, "pid": 2, "user_id": 20002, "user": "用户本人", "content": "本人2楼", "ts": 1797000100},
            {"floor": 2, "sub_id": 201, "pid": 2, "user_id": 20002, "user": "用户本人", "content": "回复自己主楼", "ts": 1797000200},
            {"floor": 3, "sub_id": 0, "pid": 3, "user_id": 30003, "user": "他人三楼", "content": "他人发言", "ts": 1797000300},
            {"floor": 3, "sub_id": 301, "pid": 3, "user_id": 20002, "user": "用户本人", "content": "回复他人楼中楼", "ts": 1797000400},
        ])
        rows = self.db.find_user_replies(20002, limit=10)
        by_sub = {(r["floor"], r["sub_id"]): r for r in rows}
        self.assertEqual(by_sub[(2, 0)]["parent_author"], "")
        self.assertEqual(by_sub[(2, 201)]["parent_author"], "")
        self.assertEqual(by_sub[(3, 301)]["parent_author"], "他人三楼")
        self.assertEqual(by_sub[(3, 301)]["thread_author_uid"], 10001)
        self.assertEqual(by_sub[(3, 301)]["thread_excerpt"], "1楼正文")

        # 已删除父楼层与已删除 1 楼不回显
        self.db._exec("UPDATE floors SET deleted=1 WHERE tid=88010 AND floor IN (1, 3) AND sub_id=0")
        rows_after_del = self.db.find_user_replies(20002, limit=10)
        by_sub2 = {(r["floor"], r["sub_id"]): r for r in rows_after_del}
        self.assertEqual(by_sub2[(3, 301)]["parent_author"], "")
        self.assertIsNone(by_sub2[(3, 301)]["thread_excerpt"])


if __name__ == "__main__":
    unittest.main()
