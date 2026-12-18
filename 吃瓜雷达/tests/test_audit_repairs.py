"""审计回归。每个用例独立建库，与实际服务使用相同的 HTTP 入口。"""
import gzip
import http.client
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from contextlib import closing, redirect_stderr
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app
from gossip import db, image, llm, summarize, util, vision


class RepairApiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.app = app.App(str(self.root / "test.db"), enable_monitor=False, auth_token="")
        self.addCleanup(self.app.shutdown)
        self.db = self.app.db
        self.server = app.GuatanServer(("127.0.0.1", 0), app.Handler, app=self.app)
        self.addCleanup(self.server.server_close)
        worker = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.server.shutdown)
        offline = mock.patch.object(util, "safe_urlopen", side_effect=AssertionError("意外联网"))
        offline.start()
        self.addCleanup(offline.stop)

    def request(self, path, payload=None, *, method=None, status=200):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            data = json.dumps(payload).encode() if payload is not None else None
            method = method or ("POST" if data is not None else "GET")
            conn.request(method, path, body=data, headers={"Content-Type": "application/json"})
            response = conn.getresponse()
            raw = response.read()
            self.assertEqual(response.status, status, (path, raw[:300]))
            return json.loads(raw) if "json" in response.getheader("Content-Type", "") else raw
        finally:
            conn.close()

    def job(self, path, payload):
        result = self.request(path, payload)
        job = self.app.jobs.get(result["job_id"])
        deadline = time.monotonic() + 5
        while job.is_running() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(job.status, "done", job.out())
        return job.result

    def test_duplicate_source_and_unavailable_poll(self):
        src = self.db.add_source("forum", "树洞", title="自定义", note="重要", interval=555,
                                 meta={"seen_tids": [8], "auto_watch": True})
        path = "/api/sources/%d" % src["id"]
        with mock.patch.object(self.app.monitor, "kick") as kick:
            self.request(path + "/poll", {}, status=409)
            self.request(path + "/toggle", {})
            result = self.request("/api/sources", {"kind": "forum", "key": "树洞吧", "interval": 120})
            new = result["source"]
            self.assertEqual(new["interval"], 120)
            for key in ("id", "note", "title", "meta"):
                self.assertEqual(new[key], src[key])
            self.assertFalse(new["enabled"])
            self.assertEqual(new["status"], "paused")
            with mock.patch.object(self.app.monitor, "running", return_value=True):
                self.request(path + "/poll", {}, status=409)
            kick.assert_not_called()
        self.assertEqual(self.db.list_events(), [])

    def test_missing_thread_keeps_source(self):
        src = self.db.add_source("thread", "71")
        self.db.add_poll(src["id"], True, 1, 0, 0)
        self.request("/api/threads/71", method="DELETE", status=404)
        self.assertEqual(self.db.get_source(src["id"]), src)
        self.assertEqual(len(self.db.poll_series(src["id"])), 1)

    def test_busy_port_does_not_start_another_database_or_scheduler(self):
        another = self.root / "second" / "data.db"
        with redirect_stderr(io.StringIO()) as output, mock.patch.object(app, "App") as start:
            result = app.main(["--port", str(self.server.server_port), "--db", str(another), "--seed"])
        self.assertEqual(result, 2)
        self.assertIn("无法监听", output.getvalue())
        start.assert_not_called()
        self.assertFalse(another.parent.exists())

    def test_late_smtp_response_can_finish_request_after_shutdown(self):
        self.db.set_config("notify", {"email": {
            "enabled": True, "smtp_host": "smtp.example.test", "from_addr": "a@example.test",
            "to_addrs": ["b@example.test"], "username": "sample", "password": "sample",
        }})
        sent = threading.Event()
        release = threading.Event()
        dispatcher = self.app.monitor.notifier
        shutdown = dispatcher.shutdown

        def slow_response(*_args):
            sent.set()
            release.wait(3)
            return "email_sent", "模拟 SMTP 已接受"

        with mock.patch.object(dispatcher, "_send_email", side_effect=slow_response), \
                mock.patch.object(dispatcher, "shutdown", side_effect=lambda: shutdown(timeout=0)), \
                mock.patch.object(self.db, "close", wraps=self.db.close) as close_db, \
                ThreadPoolExecutor(max_workers=1) as pool:
            reply = pool.submit(self.request, "/api/alerts/test", {"send_email": True})
            try:
                self.assertTrue(sent.wait(2))
                self.app.shutdown()
                close_db.assert_not_called()
                self.request("/api/state", status=503)
            finally:
                release.set()
            body = reply.result(timeout=3)
            self.assertEqual(body["alert"]["delivery_status"], "email_unknown")
            self.assertEqual(body["unread"], 1)
            deadline = time.monotonic() + 2
            while not close_db.called and time.monotonic() < deadline:
                time.sleep(0.005)
            close_db.assert_called_once()
        with closing(db.Db(self.app.db_path)) as reopened:
            self.assertEqual(reopened.get_alert(body["alert"]["id"])["delivery_status"], "email_unknown")

    def test_media_last_reference_cleanup_and_retry(self):
        original = self.root / "media" / "img.png"
        thumb = self.root / "media" / "thumb" / "tiny.png"
        cover = self.root / "covers" / "one.png"
        external = self.root / "external.png"
        for path in (original, thumb, cover, external):
            path.write_bytes(b"sample")
        link = self.root / "media" / "linked.png"
        link.symlink_to(external)
        self.request("/media/img.png", status=404)
        for tid in (71, 72):
            self.db.upsert_thread({"tid": tid})
            self.db.add_media([{"tid": tid, "floor": 1, "pic_id": "a"}])
            row = self.db.media_rows(tid)[0]
            self.db.update_media(row["id"], path=str(original), thumb=str(thumb))
        self.db.add_media([{"tid": 71, "floor": 2, "pic_id": "b"}])
        self.db.update_media(self.db.media_rows(71)[1]["id"], path=str(link), thumb=str(external))
        self.db.save_report({"tid": 71, "cover": "/covers/one.png"})
        self.db.enqueue_alerts([{"tid": 71}, {"tid": 72}])
        self.assertEqual(self.request("/covers/one.png"), b"sample")
        self.request("/media/linked.png", status=404)
        self.request("/api/threads/71", method="DELETE")
        self.assertFalse(cover.exists())
        self.assertTrue(external.exists())
        self.assertTrue(link.is_symlink())
        self.assertEqual(self.db.pending_alert_count(), 1)
        self.request("/covers/one.png", status=404)
        self.assertEqual(self.request("/media/img.png"), b"sample")
        self.assertEqual(self.request("/media/thumb/tiny.png"), b"sample")
        with mock.patch("os.unlink", side_effect=PermissionError("模拟暂时占用")), \
                self.assertLogs("guatan", level="WARNING"):
            self.request("/api/threads/72", method="DELETE")
        self.assertEqual(self.db.pending_alert_count(), 0)
        self.assertTrue(original.exists())
        self.request("/media/img.png", status=404)
        self.request("/media/thumb/tiny.png", status=404)
        self.assertEqual(len(self.db.pending_files()), 2)
        self.app.collect_deleted_files()
        self.assertFalse(original.exists())
        self.assertFalse(thumb.exists())
        self.assertEqual(self.db.pending_files(), [])

    def test_rule_creation_and_update_rollback(self):
        payload = {"scope_kind": "all", "keyword_filters": ["锚点"], "watch_forum": "树洞",
                   "watch_user": "12345", "id_type": "uid", "auto_add_source": True}
        self.app.profiles = None
        real_add = self.db.add_source

        def fail_second(kind, key, **options):
            if kind == "user":
                raise RuntimeError("模拟第二个监控源写入失败")
            return real_add(kind, key, **options)

        with mock.patch.object(self.app.monitor, "kick") as kick:
            with mock.patch.object(self.db, "add_source", side_effect=fail_second), \
                    self.assertLogs("guatan", level="ERROR"):
                self.request("/api/rules", payload, status=500)
            self.assertEqual(self.db.list_watch_rules(), [])
            self.assertEqual(self.db.list_sources(), [])
            self.assertEqual(self.db.list_events(), [])
            kick.assert_not_called()
            result = self.request("/api/rules", payload)
            self.assertEqual(kick.call_count, 2)
        self.assertEqual(len(result["sources"]), 2)
        self.assertEqual(len(self.db.list_watch_rules()), 1)
        rule = result["rule"]
        with mock.patch.object(self.db, "add_source", side_effect=fail_second), \
                self.assertLogs("guatan", level="ERROR"):
            self.request("/api/rules/%s" % rule["id"],
                         {**payload, "watch_forum": "新吧名", "watch_user": "456", "name": "改名"},
                         status=500)
        self.assertEqual(self.db.get_watch_rule(rule["id"]), rule)
        self.assertIsNone(self.db.source_by_key("forum", "新吧名"))

    def test_ambiguous_user_id_never_becomes_a_rule(self):
        target = {"scope_kind": "user", "scope_key": "2244", "id_type": "tieba_uid",
                  "auto_add_source": True}
        self.app.profiles = mock.Mock()
        self.app.profiles.lookup.return_value = {"tieba_uid": "2244", "uid": ""}
        self.request("/api/rules", target, status=502)
        self.assertEqual(self.db.list_sources(), [])
        self.assertEqual(self.db.list_watch_rules(), [])
        self.app.profiles.lookup.return_value = {"tieba_uid": "2244", "uid": "1133"}
        created = self.request("/api/rules", target)
        self.assertEqual(created["source"]["key"], "1133")
        self.assertEqual(created["rule"]["scope_key"], "1133")
        self.app.profiles.lookup.return_value = {"tieba_uid": "1133", "uid": "9900"}
        updated = self.request("/api/rules/%s" % created["rule"]["id"], {**target, "scope_key": "1133"})
        self.assertEqual(updated["source"]["key"], "9900")
        self.assertEqual(updated["rule"]["meta"]["user"]["uid"], "9900")

    def test_filtered_alert_pagination_and_restart(self):
        for i in range(86):
            self.db.add_alert({"title": str(i), "event_kind": "reply"})
        self.db.add_alert({"title": "另一个类型", "event_kind": "post"})
        first = self.request("/api/alerts?kind=reply&limit=80")
        self.assertTrue(first["has_more"])
        self.assertEqual(first["filtered_total"], 86)
        self.assertEqual(first["total"], 87)
        last = self.request("/api/alerts?kind=reply&limit=80&offset=80")
        self.assertFalse(last["has_more"])
        self.assertEqual(len({item["id"] for item in first["alerts"] + last["alerts"]}), 86)
        path = str(self.root / "restarted.db")
        stale = db.Db(path)
        pending = stale.add_alert({"delivery_status": "email_pending"})
        stale.close()
        restarted = app.App(path, enable_monitor=False, auth_token="")
        self.addCleanup(restarted.shutdown)
        self.assertEqual(restarted.db.get_alert(pending["id"])["delivery_status"], "email_unknown")

    def test_import_skips_conflicts_and_reports_invalid_lines(self):
        self.db.upsert_thread({"tid": 8, "title": "已有", "create_ts": 300})
        self.db.upsert_floors(8, [{"floor": 1, "user": "甲", "content": "旧正文"}])
        self.db._exec("UPDATE floors SET deleted=1 WHERE tid=8")
        lines = [
            '{"tid":8,"floor":1,"content":"覆盖"}',
            '{"tid":8,"floor":2,"is_op":"false","ts":100}',
            '{"tid":8,"floor":2,"content":"同批重复"}',
            '{"tid":8,"floor":3,"sub_id":9223372036854775808}',
            '{"tid":8,"floor":9223372036854775808}',
            '{"tid":8,"floor":4,"is_op":"x"}',
            '[]', '{', '{"tid":9,"floor":1,"_is_op":true}',
            '{"tid":8,"floor":1.5}', '{"tid":true,"floor":1}',
        ]
        payload = {"jsonl": "\n".join(lines)}
        result = self.request("/api/import", payload)
        self.assertEqual((result["inserted"], result["updated"], result["skipped"], result["failed"]),
                         (2, 0, 2, 7))
        self.assertEqual([r["line"] for r in result["errors"]], [4, 5, 6, 7, 8, 10, 11])
        rows = self.db._all("SELECT * FROM floors WHERE tid=8 ORDER BY floor")
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[0]["user_name"], rows[0]["content"], rows[0]["deleted"]),
                         ("甲", "旧正文", 1))
        self.assertEqual((rows[1]["is_op"], rows[1]["content"]), (0, ""))
        self.assertEqual(self.db.get_thread(8)["create_ts"], 300)
        self.assertEqual(self.db.get_thread(9)["full_scanned"], 0)
        again = self.request("/api/import", payload)
        self.assertEqual((again["inserted"], again["skipped"]), (0, 4))
        self.assertEqual(self.db._all("SELECT * FROM floors WHERE tid=8 ORDER BY floor"), rows)

    def test_explicit_story_scope_and_participants(self):
        self.db.upsert_thread({"tid": 21})
        self.db.save_story({"id": "old", "status": "auto"}, [{"tid": 21}])
        self.assertEqual(self.request("/api/stories/build", {"tids": []})["stories"], [])
        for invalid in (None, "21", [0], [21, "x"], [False], [2 ** 63], [7.1]):
            self.request("/api/stories/build", {"tids": invalid}, status=400)
        self.assertIsNotNone(self.db.get_story("old"))
        self.db.upsert_floors(21, [
            {"floor": 1, "user_id": 13, "user": "甲"}, {"floor": 2, "user": "13"},
            {"floor": 3, "user": "乙"}, {"floor": 4, "user": ""}, {"floor": 5, "user": ""},
        ])
        self.db.refresh_thread_counts(21)
        self.assertEqual(self.db.get_thread(21)["participants"], 4)
        self.assertEqual(self.db.thread_stats(21)["participants"], 4)
        self.assertEqual(summarize.compute_stats(self.db.grouped_floors(21))["participants"], 4)

    def test_media_paging_failure_backoff_and_claims(self):
        self.db.upsert_thread({"tid": 77, "title": "有图"})
        self.db.add_media([{"tid": 77, "floor": i, "pic_id": str(i)}
                           for i in range(1, 604)])
        self.db._exec("UPDATE media SET analysis=?,status='done' WHERE floor<=600",
                      (json.dumps({"ocr_text": "图片"}),))
        first = self.request("/api/threads/77/media")
        self.assertEqual(len(first["media"]), 600)
        self.assertTrue(first["has_more"])
        last = self.request("/api/threads/77/media?offset=600&limit=6")
        self.assertEqual([r["floor"] for r in last["media"]], [601, 602, 603])
        self.assertFalse(last["has_more"])
        self.db.upsert_floors(77, [{"floor": 1}, {"floor": 601}])
        file = self.root / "media" / "test.png"
        self.db.update_media(last["media"][0]["id"], path=str(file))
        start = self.request("/api/threads/77?with_media=1&limit=1")
        self.assertEqual(start["media"], [])
        self.assertEqual(start["media_total"], 603)
        end = self.request("/api/threads/77?with_media=1&limit=1&offset=1")
        self.assertEqual(end["media"][0]["floor"], 601)
        self.assertNotIn("path", end["media"][0])
        self.assertNotIn("analysis", end["media"][0])
        direct = self.request("/api/threads/77/media?id=%s&compact=1" % end["media"][0]["id"])
        self.assertEqual((direct["offset"], direct["limit"]), (600, 1))
        self.assertNotIn("path", direct["media"][0])
        self.db.upsert_thread({"tid": 123})
        self.request("/api/threads/123/media?id=%s" % end["media"][0]["id"], status=404)
        picked = self.db.claim_vision(77, 2)
        self.assertEqual([r["floor"] for r in picked], [601, 602])
        concurrent = self.db.claim_vision(77, 2)
        self.assertEqual([r["floor"] for r in concurrent], [603])
        self.db.release_vision(picked + concurrent)
        with mock.patch.object(self.app.media, "download", side_effect=ValueError("模拟失败")):
            result = self.job("/api/threads/77/vision", {"limit": 1})
        self.assertEqual((result["total"], result["failed"]), (1, 1))
        retry = self.db.claim_vision(77, 60)
        self.assertEqual([r["floor"] for r in retry], [602, 603])
        self.db.release_vision(retry)
        with mock.patch.object(self.app.media, "download", side_effect=lambda row: row), \
                mock.patch.object(vision, "analyze_media", return_value={"analysis": {}}) as analyze:
            result = self.job("/api/threads/77/vision", {"limit": 1, "force": True, "offset": 600})
            self.assertEqual(analyze.call_args.args[1]["floor"], 601)
            self.assertEqual(result["done"], 1)
        self.db.update_media(picked[0]["id"], last_attempt=time.time() - 61)
        retry = self.db.claim_vision(77, 60)
        self.assertEqual([r["floor"] for r in retry], [602, 603, 601])
        self.db.release_vision(retry)

    def test_local_report_never_requests_remote_cover(self):
        self.db.upsert_thread({"tid": 77, "title": "本地标题"})
        self.db.upsert_floors(77, [{"floor": 1, "user": "小张", "content": "正文"}])
        self.db.set_config("image", {"enabled": True, "api_key": "sample", "base_url": "https://example.test"})
        with mock.patch.object(image, "generate_cover") as cover, \
                mock.patch.object(llm, "chat") as chat, mock.patch.object(llm, "from_env", return_value=None):
            for settings in ({"provider": "local"}, {"provider": "offline"}, {"remote_cover": False}):
                result = self.job("/api/summarize", {"tid": 77, **settings})
                self.assertFalse(result["cover"])
                self.assertEqual(self.db.get_report(result["report_id"])["provider"], "local")
            cover.assert_not_called()
            chat.assert_not_called()

    def test_partial_forum_crawl_does_not_move_full_scan_time(self):
        self.db.upsert_thread({"tid": 78})
        self.db.set_thread_scan(78)
        previous = self.db.get_thread(78)["full_scanned"]
        client = mock.Mock()
        client.forum_threads.return_value = {"threads": [{"tid": 78, "reply_num": 60}]}
        client.fetch_thread_pb.return_value = {
            "meta": {"tid": 78}, "floors": [{"floor": 2, "user": "回复者"}],
            "complete": False, "pages": 1, "total_pages": 5, "aborted": False,
        }
        with mock.patch.object(self.app.monitor, "_client", return_value=client):
            self.job("/api/forum/crawl", {"kw": "树洞", "pages": 1})
        now = self.db.get_thread(78)
        self.assertEqual(now["full_scanned"], previous)
        self.assertEqual((now["scan_pending"], now["scan_pages"]), (1, 1))
        self.assertGreaterEqual(now["scan_attempt"], previous)

    def test_model_settings_round_trip_offline(self):
        for key in ("vision", "image"):
            self.db.set_config(key, {"enabled": False, "api_key": "sample-key",
                                     "base_url": "https://example.test/v1"})
        with mock.patch.object(util, "resolve_ips", side_effect=util.UrlSafetyError("离线")) as dns:
            result = self.request("/api/config", {
                "vision": {"model": "修改", "enabled": False, "base_url": "https://example.test/v1"},
                "image": {"model": "修改"}, "tieba": {"delay": 1.5}, "monitor": {"keywords": []},
            })
            dns.assert_not_called()
            self.assertEqual(result["config"]["monitor"]["keywords"], [])
            self.assertEqual(result["config"]["tieba"]["delay"], 1.5)
            for key in ("vision", "image"):
                self.assertFalse(result["config"][key]["enabled"])
                self.assertEqual(self.db.get_config(key)["api_key"], "sample-key")
                self.request("/api/config", {key: {"enabled": True}, "tieba": {"delay": 1}}, status=400)
                self.assertFalse(self.db.get_config(key)["enabled"])
                self.assertEqual(self.db.get_config("tieba")["delay"], 1.5)
        self.db.set_config("vision", {"enabled": True, "base_url": "http://127.0.0.1:9000/v1"})
        self.request("/api/config", {"vision": {"model": "本地"}})
        self.assertTrue(self.db.get_config("vision")["enabled"])
        self.request("/api/config", {"vision": {"api_key": "__clear__"}})
        self.assertTrue(self.db.get_config("vision")["enabled"])

    def test_public_config_and_endpoint_query(self):
        url = "https://example.test/v1?param=sample-value"
        for key in ("vision", "image", "llm"):
            self.db.set_config(key, {"base_url": url, "type": "openai", "enabled": True, "api_key": "sample"})
        state = self.request("/api/state")
        self.assertNotIn("sample-value", json.dumps(state))
        for key in ("vision", "image", "llm"):
            visible = state["config"][key]["base_url"]
            self.assertEqual(visible, "https://example.test/v1")
            self.request("/api/config", {key: {"base_url": visible, "model": "更名"}})
            self.assertEqual(self.db.get_config(key)["base_url"], url)
            self.assertEqual(self.db.get_config(key)["api_key"], "sample")
            self.request("/api/config", {key: {"base_url": url + "2"}}, status=400)
        for endpoint, path in ((llm._openai_url, "/v1/chat/completions"),
                               (llm._anthropic_url, "/v1/messages")):
            actual = urllib.parse.urlsplit(endpoint(url))
            self.assertEqual((actual.path, actual.query), (path, "param=sample-value"))
            self.assertEqual(endpoint(endpoint(url)), endpoint(url))
        with mock.patch.object(util, "safe_urlopen", return_value=(200, {}, b"{}")) as send:
            with self.assertRaises(image.ImageError):
                image.generate_cover(self.db.get_config("image"), "封面", str(self.root / "out.png"))
            self.assertEqual(send.call_args.args[0].full_url,
                             "https://example.test/v1/images/generations?param=sample-value")

    def test_disabled_cli_does_not_launch_default(self):
        with mock.patch.dict(os.environ, {"GUATAN_ALLOW_CLI_CONFIG": "0"}), \
                mock.patch("subprocess.run") as spawn, mock.patch("shutil.which", return_value="/mock/claude"):
            for cfg in ({"llm": {"type": "cli"}}, {"llm": {"preset": "cli"}},
                        {"vision": {"type": "cli", "enabled": True}}):
                self.request("/api/config", cfg, status=403)
            self.db.set_config("llm", {"type": "cli"})
            self.assertFalse(self.request("/api/config/test", {})["result"]["ok"])
            self.assertFalse(llm.cli_available([]))
            with self.assertRaises(llm.LlmError):
                llm.chat({"type": "cli"}, "系统", "内容")
            self.db.set_config("vision", {"type": "cli", "enabled": False, "command": ["claude", "-p"]})
            self.request("/api/config", {"vision": {"enabled": True}}, status=403)
            self.db.set_config("llm", {"type": "cli", "command": ["claude", "-p"]})
            self.request("/api/config", {"llm": {"model": "保留命令"}})
            self.assertEqual(llm.resolve(self.db)["command"], ["claude", "-p"])
            spawn.assert_not_called()

    def test_test_email_uses_confirmed_recipient_snapshot(self):
        email = {"enabled": True, "smtp_host": "smtp.example.test", "from_addr": "a@example.test",
                 "to_addrs": ["b@example.test"], "username": "ab", "password": "sample"}
        self.db.set_config("notify", {"email": email})
        with mock.patch.object(self.app.monitor.notifier, "test_email_channel", return_value={"ok": True}) as send:
            self.request("/api/notify/test-email", {}, status=409)
            self.request("/api/notify/test-email", {"confirmed_to": ["c@example.test"]}, status=409)
            send.assert_not_called()
            self.request("/api/notify/test-email", {"confirmed_to": email["to_addrs"]})
            self.assertEqual(send.call_args.kwargs["cfg"]["email"]["to_addrs"], email["to_addrs"])

    def test_summary_cursor_does_not_download_inbox_or_lose_bursts(self):
        self.db.add_alert({"title": "历史提醒"})
        first = self.request("/api/alerts/summary")
        self.assertEqual(first["new_unread"], 0)
        url = "/api/alerts/summary?after_id=%s" % first["cursor"]
        with self.db.atomic():
            for i in range(350):
                self.db.add_alert({"title": "突发 %d" % i, "matched_reasons": ["条件"],
                                   "email_body": "邮件内容", "payload": {"关联": i}})
            self.db.add_alert({"title": "新记录已读", "read": True})
        with mock.patch.object(self.db, "list_alerts", side_effect=AssertionError("不应查询明细页")):
            batch = self.request(url)
            self.assertEqual(batch["new_unread"], 350)
            self.assertEqual(batch["latest"]["title"], "突发 349")
            self.assertEqual(batch["latest"]["matched_reasons"], ["条件"])
            self.assertNotIn("email_body", batch["latest"])
            self.assertNotIn("payload", batch["latest"])
            self.assertEqual(self.request(url)["new_unread"], 350)
            self.db.clear_alerts()
            ack = self.request("/api/alerts/summary?after_id=%s" % batch["cursor"])
            self.assertEqual(ack["cursor"], batch["cursor"])
            self.assertEqual(ack["new_unread"], 0)
        self.request("/api/alerts/summary?after_id=-1", status=400)

    def test_config_revision_checks_save_and_both_test_channels(self):
        old = self.request("/api/config")["config"]["revision"]
        changed = self.request("/api/config", {
            "revision": old, "monitor": {"keywords": ["新值"]},
        })["config"]
        self.assertNotEqual(changed["revision"], old)
        self.assertEqual(self.request("/api/state?compact=1")["config"]["revision"], changed["revision"])
        self.request("/api/config", {"revision": old, "monitor": {"keywords": []}}, status=409)
        self.assertEqual(self.db.get_config("monitor")["keywords"], ["新值"])
        with mock.patch.object(llm, "test") as model, \
                mock.patch.object(self.app.monitor.notifier, "test_email_channel") as email:
            for route in ("/api/config/test", "/api/notify/test-email"):
                self.request(route, {"revision": old}, status=409)
            model.assert_not_called()
            email.assert_not_called()
        revision = changed["revision"]
        self.db.set_config("llm", {"type": "openai", "api_key": "sample", "model": "原模型"})
        self.request("/api/config", {"revision": revision, "llm": {"api_key": "__clear__"}}, status=409)
        current = self.request("/api/config")["config"]["revision"]

        def slow_test(snapshot):
            self.db.set_config("llm", {"type": "openai", "model": "其他窗口"})
            return {"model": snapshot.get_config("llm")["model"]}

        with mock.patch.object(llm, "test", side_effect=slow_test):
            result = self.request("/api/config/test", {"revision": current})
            self.assertEqual(result["result"]["model"], "原模型")

    def test_compact_dashboard_keeps_visible_fields(self):
        meta = {"seen_tids": list(range(300)), "posts_hidden": True, "last_ip": "广东",
                "user": {"username": "甲", "ip_address": "上海"}}
        self.db.add_source("user", "300", "甲", meta=meta)
        self.db.add_event("watch", "测试", payload={"text": "隐藏字段"})
        full = self.request("/api/state")
        lite = self.request("/api/state?compact=1")
        self.assertEqual(full["sources"][0]["meta"], meta)
        self.assertNotIn("seen_tids", lite["sources"][0]["meta"])
        self.assertEqual(lite["sources"][0]["meta"]["user"], {"ip_address": "上海"})
        self.assertNotIn("payload", lite["events"][0])
        inbox = self.request("/api/alerts?compact=1")
        self.assertEqual(inbox["sources"][0]["meta"], lite["sources"][0]["meta"])
        self.assertEqual(self.db.source_by_key("user", "300")["meta"], meta)

    def test_unchanged_polls_skip_heavy_queries_and_detect_external_updates(self):
        radar = "/api/state?compact=1"
        inbox = "/api/alerts?compact=1&kind=reply"
        r1 = self.request(radar)["snapshot"]
        a1 = self.request(inbox)["snapshot"]
        with mock.patch.object(self.db, "list_threads", side_effect=AssertionError("不应查询长帖")), \
                mock.patch.object(self.db, "list_alerts", side_effect=AssertionError("不应查询提醒正文")):
            self.assertTrue(self.request(radar + "&if_snapshot=" + r1)["unchanged"])
            self.assertTrue(self.request(inbox + "&if_snapshot=" + a1)["unchanged"])
        new_filter = self.request("/api/alerts?compact=1&kind=post&if_snapshot=" + a1)
        self.assertIn("alerts", new_filter)
        self.db.upsert_thread({"tid": 123, "title": "本进程写入"})
        r2 = self.request(radar + "&if_snapshot=" + r1)
        self.assertNotEqual(r1, r2["snapshot"])
        self.assertEqual(r2["threads"][0]["tid"], 123)
        a2 = self.request(inbox)["snapshot"]
        with closing(db.Db(self.app.db_path)) as other:
            other.add_alert({"title": "跨进程写入", "event_kind": "reply"})
        changed = self.request(inbox + "&if_snapshot=" + a2)
        self.assertNotEqual(changed["snapshot"], a2)
        self.assertEqual(changed["alerts"][0]["title"], "跨进程写入")
        # 进程重启后即使 SQLite 计数相同，也必须刷新缓存。
        marker = self.app.dashboard_snapshot("radar")
        with mock.patch.object(self.app, "_session_salt", b"different-process"):
            self.assertIn("threads", self.request(radar + "&if_snapshot=" + marker))

    def test_rule_receipt_survives_schedule_failure_replay_and_reopen(self):
        data = {"scope_kind": "forum", "scope_key": "树洞", "keyword_filters": ["测试"],
                "auto_add_source": True, "request_id": "create-72"}
        with mock.patch.object(self.app.monitor, "kick", side_effect=RuntimeError("模拟调度异常")), \
                self.assertLogs("guatan", level="ERROR"):
            saved = self.request("/api/rules", data)
        self.assertIn("schedule_warning", saved)
        with ThreadPoolExecutor(max_workers=5) as pool:
            responses = list(pool.map(lambda _: self.request("/api/rules", data), range(10)))
        self.assertTrue(all(r["rule"] == saved["rule"] and r["replayed"] for r in responses))
        self.assertEqual(self.db.count_watch_rules(), (1, 1))
        self.assertEqual(len(self.db.list_sources()), 1)
        self.assertEqual(len(self.db.list_events()), 1)
        with closing(db.Db(self.app.db_path)) as reopened:
            self.assertEqual(reopened.rule_request("create-72")["rule_id"], saved["rule"]["id"])
        self.request("/api/rules", dict(data, name="另一个请求"), status=409)
        self.db.delete_watch_rule(saved["rule"]["id"])
        self.request("/api/rules", data, status=409)
        fresh = dict(data, request_id="concurrent-33")
        with ThreadPoolExecutor(max_workers=4) as pool:
            created = list(pool.map(lambda _: self.request("/api/rules", fresh), range(6)))
        self.assertEqual(len({r["rule"]["id"] for r in created}), 1)
        self.assertEqual(sum(not r["replayed"] for r in created), 1)

    def test_auto_lookup_does_not_confuse_an_existing_numeric_id(self):
        self.db.record_profile_snapshot({"platform": "tieba", "uid": "12345", "username": "同值用户"})
        self.app.profiles = mock.Mock()
        self.app.profiles.lookup.return_value = {"uid": "67890", "tieba_uid": "12345", "username": "目标"}
        result = self.request("/api/rules", {"scope_kind": "user", "scope_key": "12345", "auto_add_source": True})
        self.app.profiles.lookup.assert_called_once_with("12345", id_type="auto")
        self.assertEqual(result["rule"]["scope_key"], "67890")
        self.assertEqual(result["source"]["key"], "67890")
        self.app.profiles = None
        self.request("/api/sources", {"kind": "user", "key": "12345"}, status=400)
        self.assertIsNone(self.db.source_by_key("user", "12345"))

    def test_same_size_inbox_mutation_and_pending_delivery_retention(self):
        for status in ("email_pending", "email_queued", "email_cancelled"):
            self.db.add_alert({"delivery_status": status})
        for i in range(5):
            self.db.add_alert({"title": str(i)})
        before = self.request("/api/alerts?limit=4")
        self.db.delete_alert(before["alerts"][0]["id"])
        self.db.add_alert({"title": "新提醒"})
        after = self.request("/api/alerts?limit=4")
        self.assertEqual(after["total"], before["total"])
        self.assertNotEqual(after["inbox_revision"], before["inbox_revision"])
        self.db.prune_history(max_alerts=1)
        self.assertEqual(self.db.pending_email_count(), 3)
        self.assertEqual(self.db.count_alerts(), 4)
        self.assertEqual(self.request("/api/alerts/summary")["pending_emails"], 3)

    def test_disabled_model_and_effective_env_target(self):
        effective = {"base_url": "https://env.example.test/v1?param=test-value",
                     "model": "测试模型", "source": "env:TEST", "type": "openai", "api_key": "sample"}
        self.db.set_config("llm", {"type": "openai", "base_url": "https://web.example.test/v1"})
        with mock.patch.object(llm, "from_env", return_value=effective):
            view = self.request("/api/config")["config"]["llm"]["effective"]
            self.assertEqual(view["source"], "env:TEST")
            self.assertEqual(view["base_url"], "https://env.example.test/v1")
            self.assertNotIn("api_key", view)
            self.db.set_config("llm", {"type": "cli", "command": ["claude", "-p"]})
            config = self.request("/api/config", {"llm": {"enabled": "false"}})["config"]["llm"]
            self.assertFalse(config["enabled"])
            self.assertFalse(config["effective"]["configured"])
            self.assertEqual(llm.resolve(self.db)["type"], "none")
            with mock.patch.dict(os.environ, {"GUATAN_ALLOW_CLI_CONFIG": "0"}):
                self.request("/api/config", {"llm": {"enabled": True}}, status=403)
        self.db.set_config("monitor", {"keywords": None})
        self.assertEqual(self.request("/api/config")["config"]["monitor"]["keywords"],
                         app.monitor.DEFAULT_KEYWORDS)

    def test_effective_http_activation_rechecks_dns_and_redacts_relative_query(self):
        self.db.set_config("llm", {"type": "openai", "base_url": "https://model.example.test/v1"})
        self.db.set_config("vision", {"enabled": True, "type": "cli", "command": ["claude", "-p"],
                                      "base_url": "https://vision.example.test/v1"})
        with mock.patch.object(util, "resolve_ips", side_effect=util.UrlSafetyError("模拟离线")) as resolver:
            self.request("/api/config", {"llm": {"api_key": "test-key"}}, status=400)
            self.request("/api/config", {"vision": {"type": "openai"}}, status=400)
        self.assertEqual(resolver.call_count, 2)
        self.assertNotIn("api_key", self.db.get_config("llm"))
        self.assertEqual(self.db.get_config("vision")["type"], "cli")
        self.assertNotIn("sensitive", util.scrub_secrets("请求失败 /v1/chat/completions?param=sensitive"))

    def test_implicit_provider_addresses_match_the_selected_model(self):
        self.db.set_config("vision", {"api_key": "sample", "enabled": False})
        self.db.set_config("llm", {"type": "openai", "enabled": False, "api_key": "sample"})
        with mock.patch.object(util, "resolve_ips", side_effect=util.UrlSafetyError("模拟离线")) as resolver:
            updated = self.request("/api/config", {"vision": {"type": "anthropic"}})["config"]["vision"]
            self.assertEqual(updated["base_url"], llm.PRESETS["anthropic"]["base_url"])
            self.assertEqual(updated["model"], llm.PRESETS["anthropic"]["model"])
            self.assertFalse(updated["key_hint"])
            resolver.assert_not_called()
            self.request("/api/config", {"llm": {"enabled": True}}, status=400)
            self.request("/api/config", {"vision": {"enabled": True, "api_key": "sample"}}, status=400)
            hosts = [item.args[0] for item in resolver.call_args_list]
            self.assertEqual(hosts, ["api.openai.com", "api.anthropic.com"])
        self.assertFalse(self.db.get_config("llm")["enabled"])
        self.assertFalse(self.db.get_config("vision")["enabled"])
        self.db.set_config("llm", {"type": "anthropic", "api_key": "sample"})
        active = self.request("/api/config")["config"]["llm"]["effective"]
        self.assertEqual(active["base_url"], llm.PRESETS["anthropic"]["base_url"])
        self.assertEqual(active["model"], llm.PRESETS["anthropic"]["model"])

    def test_inbox_literal_search_combines_filters_and_count(self):
        for field in ("summary", "title", "author", "forum", "rule_name"):
            self.db.add_alert({field: "AbC%_ 茶馆", "event_kind": "reply", "tid": 1278})
        self.db.add_alert({"title": "abcxy", "event_kind": "reply"})
        self.db.add_alert({"title": "abc%_", "event_kind": "reply", "read": True})
        self.db.add_alert({"title": "abc%_", "event_kind": "post"})
        results = self.request("/api/alerts?unread=1&kind=reply&q=abc%25_&offset=3&limit=2")
        self.assertEqual(results["filtered_total"], 5)
        self.assertEqual(len(results["alerts"]), 2)
        self.assertFalse(results["has_more"])
        self.assertEqual(self.request("/api/alerts?q=1278")["filtered_total"], 5)
        self.request("/api/alerts?q=" + "x" * 101, status=400)

    def test_static_compression_revalidation_and_refresh(self):
        def fetch(path, accept, tag="", method="GET"):
            with closing(http.client.HTTPConnection(*self.server.server_address, timeout=5)) as conn:
                conn.request(method, path, headers={"Accept-Encoding": accept, "If-None-Match": tag})
                with conn.getresponse() as resp:
                    return resp.status, resp.headers, resp.read()

        page = self.root / "index.html"
        page.write_bytes(b"abcdef" * 2048)
        with mock.patch.object(app, "STATIC_DIR", str(self.root)):
            status, headers, raw = fetch("/", "gzip;q=0, *;q=1")
            self.assertEqual(status, 200)
            self.assertEqual(raw, page.read_bytes())
            self.assertNotIn("Content-Encoding", headers)
            status, encoded, body = fetch("/", "gzip, deflate", headers["ETag"])
            self.assertEqual(status, 200)
            self.assertEqual(gzip.decompress(body), raw)
            self.assertEqual(encoded["Vary"], "Accept-Encoding")
            self.assertNotEqual(encoded["ETag"], headers["ETag"])
            status, cached, body = fetch("/", "gzip", "W/" + encoded["ETag"])
            self.assertEqual((status, body), (304, b""))
            self.assertIn("Content-Security-Policy", cached)
            page.write_bytes(b"fedcba" * 2048)
            status, changed, body = fetch("/", "gzip", encoded["ETag"])
            self.assertEqual(status, 200)
            self.assertEqual(gzip.decompress(body), page.read_bytes())
            self.assertNotEqual(changed["ETag"], encoded["ETag"])
            status, head, body = fetch("/", "gzip", method="HEAD")
            self.assertEqual((status, body), (200, b""))
            self.assertEqual(head["Content-Length"], changed["Content-Length"])
        status, headers, raw = fetch("/api/config", "gzip", "*")
        self.assertEqual(status, 200)
        self.assertNotIn("ETag", headers)
        self.assertEqual(headers["Cache-Control"], "no-store")
