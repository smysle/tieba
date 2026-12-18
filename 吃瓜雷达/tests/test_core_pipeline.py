#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import base64
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gossip import db as db_mod, image, media, monitor, util  # noqa: E402

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


class MediaStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = db_mod.Db(os.path.join(self.tmp.name, "media.db"))
        self.store = media.MediaStore(self.db, os.path.join(self.tmp.name, "media"))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _add_row(self, url, origin_url="", width=0, height=0, pic_id="p1"):
        self.db.add_media([{
            "tid": 100, "floor": 1, "sub_id": 0, "pic_id": pic_id,
            "url": url, "origin_url": origin_url, "width": width, "height": height,
        }])
        return self.db.media_rows(100)[-1]

    def test_rejects_file_loopback_and_non_baidu_hosts(self):
        for idx, bad_url in enumerate((
            "file:///etc/passwd",
            "http://127.0.0.1/secret.png",
            "http://169.254.169.254/latest/meta-data/",
            "https://evil.example.com/pic.png",
        )):
            row = self._add_row(bad_url, pic_id="bad_%d" % idx)
            with self.assertRaises(media.MediaError):
                self.store.download(row)
            saved = self.db.get_media(row["id"])
            self.assertEqual(saved["status"], "error")

    def test_rejects_html_antibot_payload_on_http_200(self):
        row = self._add_row("https://imgsa.baidu.com/forum/pic/item/abc.jpg")
        html_blob = b"<!DOCTYPE html><html><body>verify</body></html>"
        with mock.patch.object(util, "safe_urlopen", return_value=(200, {"content-type": "image/jpeg"}, html_blob)):
            with self.assertRaises(media.MediaError) as ctx:
                self.store.download(row)
        self.assertIn("非有效图片内容", str(ctx.exception))

    def test_cached_downloaded_skips_network_and_preserves_dimensions_without_pillow(self):
        row = self._add_row(
            "https://imgsa.baidu.com/forum/pic/item/ok.png",
            origin_url="https://imgsa.baidu.com/forum/pic/item/ok.png",
            width=640, height=480,
        )
        with mock.patch.object(util, "safe_urlopen", return_value=(200, {}, PNG_BYTES)) as open_mock, \
             mock.patch.object(self.store, "_make_thumb", return_value=("", 0, 0)):
            first = self.store.download(row)
            self.assertEqual(open_mock.call_count, 1)
            self.assertEqual(first["status"], "downloaded")
            self.assertEqual(first["width"], 640)
            self.assertEqual(first["height"], 480)
            self.assertTrue(os.path.isfile(first["path"]))

            # Second download with status="downloaded" and existing file skips network
            second = self.store.download(first)
            self.assertEqual(open_mock.call_count, 1)
            self.assertEqual(second["path"], first["path"])

    def test_download_pending_without_pillow_does_not_refetch_downloaded(self):
        row = self._add_row("https://imgsa.baidu.com/forum/pic/item/cached.png")
        local_file = os.path.join(self.tmp.name, "cached.png")
        with open(local_file, "wb") as fh:
            fh.write(PNG_BYTES)
        self.db.update_media(row["id"], status="downloaded", path=local_file, thumb="")

        with mock.patch.object(media, "_has_pillow", return_value=False), \
             mock.patch.object(self.store, "download") as dl_mock:
            res = self.store.download_pending(100)
            dl_mock.assert_not_called()
            self.assertEqual(res, {"downloaded": 0, "failed": 0, "total": 0})


class ImageCoverTest(unittest.TestCase):
    def test_rejects_file_and_private_returned_urls(self):
        cfg = {
            "enabled": True,
            "api_key": "sk-cover-secret-999999",
            "base_url": "https://api.openai.com/v1",
            "model": "gpt-image-1",
        }
        for bad_url in ("file:///etc/passwd", "http://127.0.0.1:8080/internal.png"):
            api_resp = json.dumps({"data": [{"url": bad_url}]}).encode("utf-8")
            real_safe_urlopen = util.safe_urlopen

            def fake_safe_urlopen(req_or_url, **kwargs):
                if not isinstance(req_or_url, str) and "/images/generations" in req_or_url.full_url:
                    return 200, {}, api_resp
                return real_safe_urlopen(req_or_url, **kwargs)

            with tempfile.TemporaryDirectory() as tmp:
                out_path = os.path.join(tmp, "cover.png")
                with mock.patch.object(util, "safe_urlopen", side_effect=fake_safe_urlopen):
                    with self.assertRaises(image.ImageError):
                        image.generate_cover(cfg, "prompt", out_path)
                self.assertFalse(os.path.exists(out_path))

    def test_gpt_image_omits_response_format_and_dalle_keeps_it(self):
        seen_payloads = []
        ok_resp = json.dumps({
            "data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]
        }).encode("utf-8")

        def fake_safe_urlopen(req, **_kwargs):
            seen_payloads.append(json.loads(req.data.decode("utf-8")))
            return 200, {}, ok_resp

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(util, "safe_urlopen", side_effect=fake_safe_urlopen):
                res1 = image.generate_cover(
                    {"enabled": True, "api_key": "sk-1234567890",
                     "base_url": "https://api.openai.com/v1", "model": "gpt-image-1"},
                    "p1", os.path.join(tmp, "c1.png"),
                )
                self.assertTrue(res1["ok"])
                res2 = image.generate_cover(
                    {"enabled": True, "api_key": "sk-1234567890",
                     "base_url": "https://api.openai.com/v1", "model": "dall-e-3"},
                    "p2", os.path.join(tmp, "c2.png"),
                )
                self.assertTrue(res2["ok"])

        self.assertNotIn("response_format", seen_payloads[0])
        self.assertEqual(seen_payloads[1].get("response_format"), "b64_json")

    def test_rejects_invalid_base64_and_non_image_magic_bytes(self):
        cfg = {
            "enabled": True, "api_key": "sk-1234567890",
            "base_url": "https://api.openai.com/v1", "model": "gpt-image-1",
        }
        with tempfile.TemporaryDirectory() as tmp:
            bad_b64 = json.dumps({"data": [{"b64_json": "!!!not-base64!!!"}]}).encode("utf-8")
            with mock.patch.object(util, "safe_urlopen", return_value=(200, {}, bad_b64)):
                with self.assertRaises(image.ImageError):
                    image.generate_cover(cfg, "p", os.path.join(tmp, "a.png"))

            not_img = json.dumps({
                "data": [{"b64_json": base64.b64encode(b"<html>fake</html>").decode("ascii")}]
            }).encode("utf-8")
            with mock.patch.object(util, "safe_urlopen", return_value=(200, {}, not_img)):
                with self.assertRaises(image.ImageError) as ctx:
                    image.generate_cover(cfg, "p", os.path.join(tmp, "b.png"))
                self.assertIn("不是有效图片", str(ctx.exception))


class MonitorPipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = db_mod.Db(os.path.join(self.tmp.name, "mon.db"))

    def tearDown(self):
        try:
            self.db.close()
        except Exception:
            pass
        self.tmp.cleanup()

    def test_media_store_injection_and_default_path_and_forget_source(self):
        custom = media.MediaStore(self.db, os.path.join(self.tmp.name, "custom_media"))
        mon1 = monitor.Monitor(self.db, media_store=custom)
        self.assertIs(mon1.media, custom)
        mon1.stop()

        mon2 = monitor.Monitor(self.db)
        expected_root = os.path.abspath(os.path.join(self.tmp.name, "media"))
        self.assertEqual(mon2.media.root, expected_root)
        mon2.kick(99)
        self.assertIn(99, mon2._next)
        mon2.forget_source(99)
        self.assertNotIn(99, mon2._next)
        self.assertNotIn(99, mon2._kick_gen)
        mon2.stop()

    def test_stop_waits_cleanly_without_closed_db_race_and_can_restart(self):
        src = self.db.add_source("thread", "777", title="测试贴", interval=60)
        mon = monitor.Monitor(self.db, workers=2)
        entered = threading.Event()
        release = threading.Event()
        errors = []

        orig_run = mon._run_source

        def tracked_run(s, kick_gen=None):
            try:
                orig_run(s, kick_gen)
            except Exception as exc:
                errors.append(exc)

        class SlowClient:
            def fetch_thread_pb(self, tid, max_pages=40):
                entered.set()
                release.wait(timeout=2.0)
                return {
                    "meta": {"tid": tid, "title": "测试贴", "author": "OP", "author_id": 1},
                    "floors": [{"floor": 1, "sub_id": 0, "user_id": 1, "user": "OP",
                                "content": "首楼", "ts": 1700000000, "is_op": True}],
                    "pages": 1, "total_pages": 1, "complete": True,
                }

            def hydrate_subs(self, *args, **kwargs):
                return 0

        with mock.patch.object(mon, "_client", return_value=SlowClient()), \
             mock.patch.object(mon, "_run_source", side_effect=tracked_run):
            mon.start()
            mon.kick(src["id"])
            self.assertTrue(entered.wait(timeout=5.0))
            stopper = threading.Thread(target=mon.stop)
            stopper.start()
            time.sleep(0.1)
            # Worker is still running, so stop() must still be waiting
            self.assertTrue(stopper.is_alive())
            release.set()
            stopper.join(timeout=5.0)
            self.assertFalse(stopper.is_alive())
            # Restart works because pool is recreated
            mon.start()
            self.assertTrue(mon.running())
            mon.stop()
            # Closing DB immediately after stop() produces no race errors
            self.db.close()

        self.assertEqual(errors, [])

    def test_kick_during_inflight_is_preserved(self):
        src = self.db.add_source("thread", "888", title="踢我", interval=300)
        sid = int(src["id"])
        mon = monitor.Monitor(self.db, workers=1)
        try:
            class FakeClient:
                def fetch_thread_pb(self, tid, max_pages=40):
                    # Simulate user kicking while this poll is in flight
                    mon.kick(sid)
                    return {
                        "meta": {"tid": tid, "title": "踢我", "author": "OP", "author_id": 1},
                        "floors": [{"floor": 1, "sub_id": 0, "user_id": 1, "user": "OP",
                                    "content": "首楼", "ts": 1700000000, "is_op": True}],
                        "pages": 1, "total_pages": 1, "complete": True,
                    }

                def hydrate_subs(self, *args, **kwargs):
                    return 0

            with mock.patch.object(mon, "_client", return_value=FakeClient()):
                mon._run_source(src)
            self.assertEqual(mon._next.get(sid), 0)
        finally:
            mon.stop()

    def test_pause_race_does_not_overwrite_paused_status(self):
        src = self.db.add_source("forum", "testbar", title="吧：testbar", interval=300)
        sid = int(src["id"])
        mon = monitor.Monitor(self.db, workers=1)
        try:
            class FakeClient:
                def forum_threads(self, kw, rn=30):
                    # Source is paused mid-flight
                    mon.db.update_source(sid, enabled=0, status="paused")
                    return {"forum": kw, "threads": [{"tid": 101, "title": "新帖", "reply_num": 5}]}

            with mock.patch.object(mon, "_client", return_value=FakeClient()):
                mon._run_source(src)
            saved = self.db.get_source(sid)
            self.assertEqual(saved["status"], "paused")
            self.assertEqual(saved["enabled"], 0)
            self.assertEqual(saved["meta"].get("seen_tids"), None)
        finally:
            mon.stop()

    def test_deep_rescan_no_duplicate_import_and_no_soft_delete_when_incomplete(self):
        tid = 9001
        src = self.db.add_source("thread", str(tid), title="老帖", interval=120)
        self.db.upsert_thread({"tid": tid, "title": "老帖", "author": "OP", "author_id": 1})
        self.db.upsert_floors(tid, [
            {"floor": 1, "sub_id": 0, "user_id": 1, "user": "OP", "content": "首楼", "ts": 1700000000, "is_op": True},
            {"floor": 2, "sub_id": 0, "user_id": 2, "user": "路人", "content": "二楼", "ts": 1700000100},
        ])
        # Mark full_scanned > 6 hours ago so deep re-scan triggers
        self.db._exec("UPDATE threads SET full_scanned=? WHERE tid=?", (time.time() - 7 * 3600, tid))
        mon = monitor.Monitor(self.db, workers=1)
        try:
            class IncompleteClient:
                def fetch_thread_pb(self, _tid, max_pages=40):
                    # Missing floor 2, but complete=False!
                    return {
                        "meta": {"tid": _tid, "title": "老帖", "author": "OP", "author_id": 1},
                        "floors": [
                            {"floor": 1, "sub_id": 0, "user_id": 1, "user": "OP",
                             "content": "首楼", "ts": 1700000000, "is_op": True},
                            {"floor": 3, "sub_id": 0, "user_id": 1, "user": "OP",
                             "content": "反转来了！", "ts": 1700000300, "is_op": True},
                        ],
                        "pages": 1, "total_pages": 3, "complete": False,
                    }

                def hydrate_subs(self, *args, **kwargs):
                    return 0

            with mock.patch.object(mon, "_client", return_value=IncompleteClient()):
                new_cnt, total = mon._poll_thread(src)

            self.assertEqual(new_cnt, 1)
            self.assertEqual(total, 2)
            # Floor 2 must NOT be soft-deleted because complete=False
            active_floors = [r["floor"] for r in self.db.list_floor_rows(tid, include_subs=False)]
            self.assertEqual(active_floors, [1, 2, 3])
            kinds = [e["kind"] for e in self.db.list_events(20, tid=tid)]
            self.assertNotIn("import", kinds)
            self.assertIn("new_floors", kinds)
            self.assertIn("keyword", kinds)
            self.assertIn("op", kinds)
        finally:
            mon.stop()

    def test_incremental_subpost_only_emits_events_and_skips_empty_keywords(self):
        tid = 9002
        src = self.db.add_source("thread", str(tid), title="子楼贴", interval=120,
                                 meta={"keywords": ["", "   ", "实锤"]})
        self.db.upsert_thread({"tid": tid, "title": "子楼贴", "author": "OP", "author_id": 1})
        self.db.upsert_floors(tid, [
            {"floor": 1, "sub_id": 0, "user_id": 1, "user": "OP", "content": "首楼", "ts": 1700000000, "is_op": True},
        ])
        self.db.set_thread_scan(tid, True)
        self.db.set_config("monitor", {"inc_sub_pids": 5, "sub_pids": 40})
        mon = monitor.Monitor(self.db, workers=1)
        try:
            seen_max_pids = []

            class SubOnlyClient:
                def fetch_new(self, _tid, last_floor, include_first=False):
                    return {
                        "meta": {"tid": _tid, "title": "子楼贴", "author": "OP", "author_id": 1},
                        "floors": [
                            {"floor": 1, "sub_id": 0, "user_id": 1, "user": "OP",
                             "content": "首楼", "ts": 1700000000, "is_op": True},
                            {"floor": 1, "sub_id": 5001, "user_id": 1, "user": "OP",
                             "content": "补充实锤证据", "ts": 1700000500, "is_op": True},
                        ],
                        "pages": 1,
                    }

                def hydrate_subs(self, _tid, floors, op_id=0, max_pids=60, log=None):
                    seen_max_pids.append(max_pids)
                    return 0

            with mock.patch.object(mon, "_client", return_value=SubOnlyClient()):
                new_cnt, _ = mon._poll_thread(src)

            self.assertEqual(new_cnt, 1)
            self.assertEqual(seen_max_pids, [5])
            kinds = [e["kind"] for e in self.db.list_events(20, tid=tid)]
            self.assertIn("new_floors", kinds)
            self.assertIn("keyword", kinds)
            self.assertIn("op", kinds)
        finally:
            mon.stop()

    def test_shared_tbs_cache_invalidates_on_cookie_change(self):
        mon = monitor.Monitor(self.db, workers=1)
        try:
            sync_calls = []

            def fake_safe_urlopen(req, **_kwargs):
                sync_calls.append(req.headers.get("Cookie", ""))
                return 200, {}, json.dumps({
                    "data": {"anti": {"tbs": "tbs_%d" % len(sync_calls)}}
                }).encode("utf-8")

            with mock.patch.object(util, "safe_urlopen", side_effect=fake_safe_urlopen):
                c1 = mon._client()
                self.assertEqual(c1.sync_tbs(), "tbs_1")
                # Second client with same cookie reuses cached tbs without calling /sync again
                c2 = mon._client()
                self.assertEqual(c2.sync_tbs(), "tbs_1")
                self.assertEqual(len(sync_calls), 1)
                # Changing cookie invalidates shared tbs cache
                self.db.set_config("tieba", {"cookie": "BDUSS=NEWCOOKIE999"})
                c3 = mon._client()
                self.assertEqual(c3.sync_tbs(), "tbs_2")
                self.assertEqual(len(sync_calls), 2)
        finally:
            mon.stop()


if __name__ == "__main__":
    unittest.main()
