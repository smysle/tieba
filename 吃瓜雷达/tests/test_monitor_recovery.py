#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""监控轮询、扫描续抓、事务撤销与告警补发的离线回归。"""
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gossip import db, monitor, tieba, util  # noqa: E402


def page(numbers, total=1, title="长帖"):
    return {
        "thread": {"title": title},
        "post_list": [
            {"floor": n, "id": 1000 + n, "content": [{"type": 0, "text": "实锤"}]}
            for n in numbers
        ],
        "page": {} if total is None else {"total_page": total},
    }


class MonitorRecoveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = db.Db(os.path.join(tmp.name, "monitor.db"))
        self.addCleanup(self.db.close)
        network = mock.patch.object(util, "safe_urlopen", side_effect=AssertionError("禁止联网"))
        network.start()
        self.addCleanup(network.stop)
        self.client = tieba.TiebaClient(delay=0)
        self.mon = self.new_monitor()

    def new_monitor(self):
        mon = monitor.Monitor(self.db, logger=mock.Mock())
        mon._client = mock.Mock(return_value=self.client)
        self.addCleanup(mon.stop)
        return mon

    def thread(self, n=1, full=True):
        src = self.db.add_source("thread", "123", title="长帖")
        self.db.upsert_thread({"tid": 123, "title": "长帖"})
        self.db.upsert_floors(123, [{"floor": i, "sub_id": 0} for i in range(1, n + 1)])
        self.db.set_thread_scan(123, full)
        return src

    def floors(self):
        return [r["floor"] for r in self.db.list_floor_rows(123)]

    def events(self, kind):
        return [e for e in self.db.list_events() if e["kind"] == kind]

    def test_incomplete_41_floor_scan_then_real_deletion_once(self):
        src = self.thread(41)
        self.db.record_scan(123, False, 0)
        before = self.db.get_thread(123)["full_scanned"]
        self.client.page_pb = mock.Mock(return_value=page(range(1, 31), None))
        self.mon._run_source(src)
        partial = self.db.get_thread(123)
        self.assertEqual(partial["full_scanned"], before)
        self.assertEqual(partial["scan_pending"], 1)
        self.assertEqual(partial["scan_pages"], 1)
        self.assertGreater(partial["scan_attempt"], 0)
        self.assertEqual(self.floors(), list(range(1, 42)))
        saved = self.db.get_source(src["id"])
        self.assertEqual(saved["status"], "error")
        self.assertIn("总页数", saved["last_error"])
        scan = saved["meta"]["scan"]
        self.assertEqual((scan["min_floor"], scan["max_floor"]), (1, 30))
        self.assertFalse(self.events("deleted"))

        self.client.page_pb = mock.Mock(side_effect=[
            page(range(1, 31), 2), page(range(32, 42), 2),
        ] * 2)
        self.mon._run_source(src)
        self.assertNotIn(31, self.floors())
        self.assertEqual(len(self.floors()), 40)
        complete = self.db.get_thread(123)
        self.assertEqual(complete["scan_pending"], 0)
        self.assertGreater(complete["full_scanned"], before)
        self.db.record_scan(123, False, 0)
        self.mon._run_source(src)
        self.assertEqual([e["payload"]["count"] for e in self.events("deleted")], [1])

    def test_seven_pages_resume_after_restart_and_catch_up_to_new_head(self):
        src = self.thread()
        numbers = list(range(106, 1, -1))
        calls = []

        def descending(tid, pn=1, r=1):
            self.assertFalse(self.db.conn.in_transaction)
            calls.append(pn)
            return page(numbers[(pn - 1) * 15:pn * 15], (len(numbers) + 14) // 15)

        self.client.page = descending
        self.mon._run_source(src)
        state = self.db.get_source(src["id"])["meta"]
        self.assertEqual(calls, [1, 2, 3, 4, 5, 6])
        self.assertEqual(state["last_floor"], 1)
        self.assertEqual(state["gap"]["before_floor"], 17)
        self.assertNotIn(16, self.floors())
        self.mon.stop()
        restored = self.new_monitor()
        numbers.insert(0, 107)
        restored._run_source(src)
        self.assertEqual(self.floors(), list(range(1, 107)))
        self.assertNotIn("gap", self.db.get_source(src["id"])["meta"])
        restored._run_source(src)
        self.assertEqual(self.floors(), list(range(1, 108)))
        self.assertEqual(self.db.get_thread(123)["scan_attempt"], 0)

    def test_failed_first_page_records_zero_coverage_and_keeps_last_complete_time(self):
        src = self.thread(2)
        old = self.db.get_thread(123)["full_scanned"]
        self.db.record_scan(123, False, 4)
        self.client.page_pb = mock.Mock(side_effect=tieba.TiebaError("首页超时"))
        self.mon._run_source(src)
        row = self.db.get_thread(123)
        self.assertEqual(row["scan_pages"], 0)
        self.assertEqual(row["scan_pending"], 1)
        self.assertEqual(row["full_scanned"], old)
        saved = self.db.get_source(src["id"])
        self.assertIn("首页超时", saved["last_error"])
        self.assertEqual(saved["meta"]["scan"]["max_floor"], 0)
        self.assertEqual(self.floors(), [1, 2])

    def test_capped_first_scan_resumes_very_long_thread_without_historical_alerts(self):
        src = self.db.add_source("thread", "123")
        self.db.set_config("monitor", {"max_pages": 1})
        self.client.page_pb = mock.Mock(return_value=page(range(1, 31), 13))
        numbers = list(range(361, 1, -1))
        calls = []

        def descending(tid, pn=1, r=1):
            calls.append(pn)
            return page(numbers[(pn - 1) * 15:pn * 15], 24)

        self.client.page = descending
        self.mon._run_source(src)
        first = self.db.get_thread(123)
        self.assertEqual(first["scan_pending"], 1)
        self.assertEqual(first["full_scanned"], 0)
        for _ in range(5):
            calls.clear()
            self.mon._run_source(src)
            self.assertLessEqual(len(calls), 6)
        self.client.page_pb.assert_called_once()
        self.assertEqual(self.floors(), list(range(1, 362)))
        self.assertFalse(self.events("new_floors"))
        self.assertEqual(len(self.events("import")), 1)
        self.assertEqual(self.db.get_thread(123)["scan_attempt"], first["scan_attempt"])
        self.assertNotIn("importing", self.db.get_source(src["id"])["meta"])

    def test_delete_and_recreate_during_fetch_cannot_restore_old_data(self):
        src = self.thread()
        replacement = []

        def replace(tid, pn=1, r=1):
            self.assertFalse(self.db.conn.in_transaction)
            self.assertTrue(self.db.delete_thread(tid))
            replacement.append(self.db.add_source("thread", "123", title="新订阅"))
            return page([2, 1], title="过期结果")

        self.client.page = replace
        self.mon._run_source(src)
        self.assertNotEqual(replacement[0]["id"], src["id"])
        self.assertIsNone(self.db.get_thread(123))
        self.assertEqual(self.floors(), [])
        self.assertEqual(self.db.list_events(), [])
        self.assertEqual(self.db.pending_alert_count(), 0)
        self.assertIsNone(self.db.latest_poll(src["id"]))

    def test_old_response_loses_to_newer_poll_and_pause_resume(self):
        src = self.thread()
        sid = src["id"]

        def interleaved(*args, **kwargs):
            self.client.page = mock.Mock(return_value=page([2, 1], title="新结果"))
            self.mon._run_source(src)
            return page([3, 2, 1], title="旧结果")

        self.client.page = interleaved
        self.mon._run_source(src)
        self.assertEqual(self.db.get_thread(123)["title"], "新结果")
        self.assertEqual(len(self.db.poll_series(sid)), 1)

        def paused(*args, **kwargs):
            self.db.update_source(sid, enabled=0, status="paused")
            self.db.update_source(sid, enabled=1, status="idle")
            return page([3, 2], title="暂停前结果")

        self.client.page = paused
        self.mon._run_source(src)
        self.assertEqual(self.floors(), [1, 2])
        self.assertEqual(self.db.get_source(sid)["status"], "idle")
        self.assertEqual(len(self.db.poll_series(sid)), 1)

    def test_paused_forum_user_and_hot_source_cannot_write(self):
        def pause(src, result):
            self.assertFalse(self.db.conn.in_transaction)
            self.db.update_source(src["id"], enabled=0, status="paused")
            return result

        forum = self.db.add_source("forum", "测试", meta={"initialized": True, "auto_watch": True})
        self.client.forum_threads = lambda *a, **kw: pause(forum, {
            "threads": [{"tid": 123, "title": "新帖", "reply_num": 50}],
        })
        self.mon._run_source(forum)
        self.assertEqual(self.db.subscribed_tids(), [])

        user = self.db.add_source("user", "321", meta={"initialized": True})
        self.client.user_profile = lambda uid: {"username": "甲", "ip_address": "北京"}
        self.client.user_posts = lambda *a, **kw: pause(user, {"items": [{"tid": 123}]})
        self.mon._run_source(user)
        self.assertEqual(self.db.count_profile_snapshots("tieba", "321"), 0)

        hot = self.db.add_source("hot", "hot", meta={"seen": ["1"]})
        self.client.hot_topics = lambda **kw: pause(hot, [{"tid": 123, "title": "热榜"}])
        self.mon._run_source(hot)
        self.assertEqual(self.db.get_source(hot["id"])["meta"]["seen"], ["1"])
        self.assertEqual(self.db.list_events(), [])
        self.assertEqual(self.db.pending_alert_count(), 0)

    def test_empty_forum_baseline_later_threshold_and_overflow(self):
        src = self.db.add_source("forum", "测试", meta={"auto_watch": True})
        threads = []
        self.client.forum_threads = lambda *args, **kw: {"threads": threads}
        self.mon._run_source(src)
        self.assertTrue(self.db.get_source(src["id"])["meta"]["initialized"])
        threads.append({"tid": 1, "title": "低回复帖", "reply_num": 1})
        self.mon._run_source(src)
        self.assertEqual(len(self.events("forum")), 1)
        self.assertEqual(self.db.subscribed_tids(), [])
        threads[0]["reply_num"] = 50
        threads.extend({"tid": n, "title": "热门帖", "reply_num": 30} for n in range(2, 6))
        self.mon._run_source(src)
        self.assertEqual(sorted(self.db.subscribed_tids()), [1, 2, 3])
        self.mon._run_source(src)
        self.assertEqual(sorted(self.db.subscribed_tids()), [1, 2, 3, 4, 5])
        self.assertEqual(len(self.events("forum")), 2)
        self.assertEqual(len(self.events("auto_watch")), 5)
        self.db.delete_source(self.db.source_by_key("thread", "1")["id"])
        self.mon._run_source(src)
        self.assertEqual(sorted(self.db.subscribed_tids()), [2, 3, 4, 5])

    def test_hidden_feeds_and_empty_visible_baseline_are_independent(self):
        src = self.db.add_source("user", "321")
        profile = {"username": "甲", "ip_address": "北京"}
        self.client.user_profile = lambda uid: profile
        feeds = {True: {"items": [], "hidden": True}, False: {"items": [], "hidden": True}}
        self.client.user_posts = lambda uid, is_thread, **kw: feeds[is_thread]
        self.mon._run_source(src)
        state = self.db.get_source(src["id"])["meta"]
        self.assertFalse(state["initialized"])
        self.assertTrue(state["ip_initialized"])
        feeds[False] = {"items": []}
        profile["ip_address"] = "天津"
        self.mon._run_source(src)
        self.assertEqual(len(self.events("user_ip")), 1)
        feeds[True] = {"items": [{"tid": 88, "ts": 1640995200}]}
        feeds[False] = {"items": [{"tid": 88, "pid": 99, "ts": 1700000000}]}
        self.mon._run_source(src)
        self.assertFalse(self.events("user_post"))
        self.assertEqual(len(self.events("user_reply")), 1)
        feeds[True]["items"].append({"tid": 89})
        self.mon._run_source(src)
        self.assertEqual(self.events("user_post")[0]["payload"]["tids"], [89])

    def test_legacy_hidden_and_failed_feed_do_not_establish_visible_baseline(self):
        src = self.db.add_source("user", "321", meta={
            "initialized": True, "posts_hidden": True, "seen_threads": [],
            "seen_replies": ["99"], "last_ip": "北京",
        })
        self.client.user_profile = lambda uid: {"username": "甲", "ip_address": "上海"}
        self.client.user_posts = mock.Mock(side_effect=[
            tieba.TiebaError("主题超时"), {"items": [{"tid": 123, "pid": 100}]},
            {"items": [{"tid": 88, "ts": 1640995200}]}, {"items": []},
        ])
        self.mon._run_source(src)
        saved = self.db.get_source(src["id"])
        self.assertEqual(saved["status"], "error")
        self.assertIn("主题超时", saved["last_error"])
        self.assertFalse(saved["meta"]["posts_initialized"])
        self.assertEqual(len(self.events("user_reply")), 1)
        self.assertEqual(len(self.events("user_ip")), 1)
        self.mon._run_source(src)
        self.assertFalse(self.events("user_post"))
        self.assertEqual(self.db.get_source(src["id"])["status"], "ok")

    def test_keywords_absent_empty_and_source_override(self):
        src = self.thread()
        self.db.set_config("monitor", {"keywords": []})
        self.client.page = mock.Mock(side_effect=[page([2, 1]), page([3, 2]), page([4, 3])])
        self.mon._run_source(src)
        self.assertFalse(self.events("keyword"))
        self.db.set_config("monitor", {})
        self.mon._run_source(src)
        self.assertEqual(len(self.events("keyword")), 1)
        self.db.add_source("thread", "123", meta={"keywords": []})
        self.mon._run_source(src)
        self.assertEqual(len(self.events("keyword")), 1)
        self.assertEqual(len(self.events("new_floors")), 3)

    def test_reply_without_pid_uses_content_and_migrates_old_seen_key(self):
        src = self.db.add_source("user", "321", meta={
            "initialized": True, "seen_replies": ["123:1700000000", "999:1600000000"],
        })
        self.db.add_watch_rule({
            "name": "盯回复", "scope_kind": "user", "scope_key": "321",
            "target_events": ["reply"], "notify_channels": ["in_app"], "cooldown_sec": 60,
        })
        self.client.user_profile = lambda uid: {"username": "甲"}
        replies = [
            {"tid": 123, "ts": 1700000000, "content": "历史正文"},
            {"tid": 123, "ts": 1700000001, "content": "正文  甲"},
            {"tid": 123, "ts": 1700000001, "content": "正文乙"},
            {"tid": 123, "ts": 1700000001, "content": " 正文\n甲 "},
        ]
        self.client.user_posts = lambda uid, is_thread, **kw: {"items": [] if is_thread else replies}
        self.mon._run_source(src)
        self.assertEqual(self.events("user_reply")[0]["payload"]["count"], 2)
        self.assertCountEqual([a["summary"] for a in self.db.list_alerts()], ["正文 甲", "正文乙"])
        seen = self.db.get_source(src["id"])["meta"]["seen_replies"]
        self.assertNotIn("123:1700000000", seen)
        self.assertIn("999:1600000000", seen)
        self.assertIn(self.mon._user_reply_key(replies[0]), seen)
        self.assertEqual(len(seen), 4)
        replies.reverse()
        self.mon._run_source(src)
        self.assertEqual(len(self.events("user_reply")), 1)
        replies.append({"tid": 123, "ts": 1700000000, "content": "同秒另一条"})
        self.mon._run_source(src)
        self.assertEqual(self.db.count_alerts(), 3)
        self.assertEqual(self.events("user_reply")[0]["payload"]["count"], 1)

    def test_outbox_failure_rolls_back_floors_seen_events_and_snapshots(self):
        thread = self.thread()
        forum = self.db.add_source("forum", "测试", meta={"seen_tids": ["1"]})
        user = self.db.add_source("user", "321", meta={"initialized": True, "seen_threads": ["1"]})
        self.client.page = mock.Mock(return_value=page([2, 1]))
        self.client.forum_threads = mock.Mock(return_value={
            "threads": [{"tid": 2, "title": "新帖", "reply_num": 50}],
        })
        self.client.user_profile = mock.Mock(return_value={"username": "甲"})
        self.client.user_posts = mock.Mock(side_effect=[{"items": [{"tid": 2}]}, {"items": []}])
        enqueue = self.db.enqueue_alerts

        def fail_after_enqueue(candidates):
            self.assertTrue(self.db.conn.in_transaction)
            enqueue(candidates)
            raise RuntimeError("待发队列写入失败")

        with mock.patch.object(self.db, "enqueue_alerts", side_effect=fail_after_enqueue):
            for src in (thread, forum, user):
                self.mon._run_source(src)
                self.assertIn("待发队列写入失败", self.db.get_source(src["id"])["last_error"])
        self.assertEqual(self.db.pending_alert_count(), 0)
        self.assertEqual(self.floors(), [1])
        self.assertEqual(self.db.get_source(forum["id"])["meta"]["seen_tids"], ["1"])
        self.assertEqual(self.db.get_source(user["id"])["meta"]["seen_threads"], ["1"])
        self.assertEqual(self.db.count_profile_snapshots("tieba", "321"), 0)
        self.assertEqual({e["kind"] for e in self.db.list_events()}, {"error"})

    def test_partial_dispatch_restarts_with_zero_cooldown_and_no_duplicate_rules(self):
        src = self.thread()
        for name in ("甲", "乙"):
            self.db.add_watch_rule({
                "name": name, "keyword_filters": ["实锤"], "target_events": ["reply"],
                "notify_channels": ["in_app"], "cooldown_sec": 0,
            })
        self.client.page = mock.Mock(return_value=page([3, 2, 1]))
        save = self.db.record_alert_atomic

        def fail_second_rule(rule_id, dedupe_key, cooldown, draft, **kwargs):
            self.assertFalse(self.db.conn.in_transaction)
            self.assertGreater(kwargs["outbox_id"], 0)
            if draft["floor"] == 2 and draft["rule_name"] == "甲":
                raise RuntimeError("首次告警写入失败")
            return save(rule_id, dedupe_key, cooldown, draft, **kwargs)

        with mock.patch.object(self.db, "record_alert_atomic", side_effect=fail_second_rule):
            self.mon._run_source(src)
        saved = self.db.get_source(src["id"])
        self.assertEqual(saved["status"], "error")
        self.assertIn("首次告警写入失败", saved["last_error"])
        self.assertFalse(self.db.latest_poll(src["id"])["ok"])
        self.assertEqual(self.mon.status()["pending_alerts"], 1)
        self.assertEqual(self.db.count_alerts(), 3)
        self.assertEqual(self.floors(), [1, 2, 3])
        self.mon.stop()

        restored = self.new_monitor()
        completed = threading.Event()
        drain = restored._dispatch_pending

        def run_once():
            drain()
            completed.set()

        with mock.patch.object(restored, "_dispatch_pending", side_effect=run_once):
            restored.start()
            self.assertTrue(completed.wait(3))
            restored.stop()
        self.assertEqual(self.db.get_source(src["id"])["status"], "ok")
        self.assertEqual(self.db.pending_alert_count(), 0)
        self.assertEqual(self.db.count_alerts(), 4)
        self.assertEqual(sorted(a["floor"] for a in self.db.list_alerts()), [2, 2, 3, 3])
        self.assertEqual([r["hit_count"] for r in self.db.list_watch_rules()], [2, 2])

    def test_ack_failure_retries_next_poll_preserving_receipt_and_cooldown(self):
        src = self.thread()
        self.client.page = mock.Mock(return_value=page([2, 1]))
        self.db.add_watch_rule({
            "name": "冷却", "keyword_filters": ["实锤"], "target_events": ["reply"],
            "notify_channels": ["in_app"], "cooldown_sec": 60,
        })
        with mock.patch.object(self.db, "ack_alerts", side_effect=RuntimeError("确认失败")):
            self.mon._run_source(src)
        self.assertEqual(self.db.count_alerts(), 1)
        self.assertIn("确认失败", self.db.get_source(src["id"])["last_error"])
        item_id, candidate = self.db.pending_alerts()[0]
        self.db.enqueue_alerts([candidate])
        with mock.patch.object(self.mon.notifier, "evaluate_and_dispatch",
                               wraps=self.mon.notifier.evaluate_and_dispatch) as notify:
            self.mon._run_source(src)
        self.assertEqual(notify.call_args_list[0].args[0][0]["_outbox_id"], item_id)
        self.assertEqual(self.db.count_alerts(), 1)
        self.assertEqual(self.db.pending_alert_count(), 0)
        self.assertEqual(self.db.get_source(src["id"])["status"], "ok")
        self.assertEqual(self.mon.status()["last_error"], "")

    def test_failed_page_does_not_block_later_candidates_or_duplicate_dispatch(self):
        src = self.thread()
        self.db.enqueue_alerts([{"source_id": src["id"], "floor": n} for n in range(101)])
        received = []

        def dispatch(items):
            n = items[0]["floor"]
            if n < 100:
                raise RuntimeError("首批失败")
            received.append(n)

        with mock.patch.object(self.mon.notifier, "evaluate_and_dispatch", side_effect=dispatch):
            with ThreadPoolExecutor(max_workers=2) as pool:
                jobs = [pool.submit(self.mon._dispatch_pending) for _ in range(2)]
                for job in jobs:
                    job.result(timeout=3)
        self.assertEqual(received, [100])
        self.assertEqual(self.db.pending_alert_count(), 100)
        self.assertIn("首批失败", self.db.get_source(src["id"])["last_error"])
