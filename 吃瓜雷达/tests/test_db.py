#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gossip import db, util  # noqa: E402


def floor(no, user, text, ts=1700000000, op=False, sub=0, likes=0, sub_count=0):
    return {
        "floor": no, "sub_id": sub, "user_id": util.stable_hash(user, 100000) + 1,
        "user": user, "content": text, "ts": ts, "is_op": op,
        "likes": likes, "sub_count": sub_count, "images": 0,
    }


class DbTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = db.Db(os.path.join(self.tmp.name, "test.db"))
        self.db.upsert_thread({"tid": 42, "title": "测试帖", "author": "楼主",
                               "author_id": 1, "reply_num": 10})
        self.db.add_source("thread", "42", title="测试帖", interval=60)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_upsert_new_and_update(self):
        new = self.db.upsert_floors(42, [floor(1, "楼主", "开楼", op=True),
                                        floor(2, "A", "第一")])
        self.assertEqual(len(new), 2)
        again = self.db.upsert_floors(42, [floor(1, "楼主", "开楼（改了）", op=True)])
        self.assertEqual(again, [])
        rows = self.db.list_floor_rows(42)
        self.assertEqual([r["floor"] for r in rows], [1, 2])
        self.assertEqual(rows[0]["content"], "开楼（改了）")
        # 局部字段为空时不覆盖已有正文和元数据
        self.db.upsert_floors(42, [{"floor": 1, "sub_id": 0, "user": "", "content": "", "images": 2}])
        rows = self.db.list_floor_rows(42)
        self.assertEqual(rows[0]["content"], "开楼（改了）")
        self.assertEqual(rows[0]["user_name"], "楼主")
        self.assertEqual(rows[0]["images"], 2)

    def test_mark_missing_deleted(self):
        self.db.upsert_floors(42, [floor(1, "楼主", "a", op=True), floor(2, "B", "b")])
        removed = self.db.mark_missing_deleted(42, [(1, 0)])
        self.assertEqual(removed, 1)
        self.assertEqual([r["floor"] for r in self.db.list_floor_rows(42)], [1])

    def test_grouped_floors_attaches_subs(self):
        self.db.upsert_floors(42, [floor(1, "楼主", "开楼", op=True),
                                   floor(2, "B", "二楼"),
                                   floor(2, "C", "楼中楼", sub=99)])
        rows = self.db.grouped_floors(42)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["subs"][0]["content"], "楼中楼")

    def test_grouped_floors_sql_pushdown_and_sub_search(self):
        self.db.upsert_floors(42, [
            floor(1, "楼主", "开楼", op=True, likes=1),
            floor(2, "B", "普通二楼", likes=5),
            floor(2, "C", "楼中楼藏着暗号XYZ", sub=10),
            floor(3, "D", "长" * 80, likes=0, sub_count=4),
        ])
        # 搜索命中楼中楼时返回对应主楼并挂载楼中楼
        matched = self.db.grouped_floors(42, query="xyz")
        self.assertEqual([r["floor"] for r in matched], [2])
        self.assertEqual(len(matched[0]["subs"]), 1)
        # hot 模式按 likes*3 + sub_count*2 + min(len,200)/20 降序
        hot = self.db.grouped_floors(42, mode="hot", limit=2, offset=0)
        self.assertEqual([r["floor"] for r in hot], [2, 3])
        self.assertEqual(len(hot[0]["subs"]), 1)
        # 负数 limit 钳位到 1，不返回全量
        neg = self.db.grouped_floors(42, limit=-1)
        self.assertEqual(len(neg), 1)

    def test_filters(self):
        self.db.upsert_floors(42, [
            floor(1, "楼主", "开楼", op=True),
            floor(2, "B", "短"),
            floor(3, "C", "长" * 80),
        ])
        self.assertEqual(len(self.db.grouped_floors(42, mode="op")), 1)
        self.assertEqual(len(self.db.grouped_floors(42, mode="hot")), 1)
        self.assertEqual(len(self.db.grouped_floors(42, query="短")), 1)

    def test_stats_and_cross_year_ordering(self):
        self.db.upsert_floors(42, [
            floor(1, "楼主", "a", ts=1735660800, op=True),  # 2024-12-31 24:00 UTC+8 -> 2025-01-01 00:00
            floor(2, "B", "b", ts=1735657200),              # 2024-12-31 23:00 UTC+8
            floor(3, "B", "c", ts=1735664400),              # 2025-01-01 01:00 UTC+8
        ])
        stats = self.db.thread_stats(42)
        self.assertEqual(stats["floors"], 3)
        self.assertEqual(stats["participants"], 2)
        self.assertEqual(stats["span"], 7200)
        labels = [item["label"] for item in stats["series"]]
        self.assertEqual(labels, ["12-31 23:00", "01-01 00:00", "01-01 01:00"])

    def test_events_and_config(self):
        self.db.add_event("new_floors", "新增 3 楼", tid=42)
        self.assertEqual(len(self.db.list_events(10)), 1)
        self.assertEqual(len(self.db.list_events(-5)), 1)
        self.db.set_config("monitor", {"max_pages": 12})
        self.assertEqual(self.db.get_config("monitor")["max_pages"], 12)

    def test_source_roundtrip_and_interval_clamp(self):
        sources = self.db.list_sources()
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["kind"], "thread")
        self.db.update_source(sources[0]["id"], enabled=0, interval=1, meta={"a": 1})
        again = self.db.list_sources()[0]
        self.assertEqual(again["enabled"], 0)
        self.assertEqual(again["interval"], 15)
        self.assertEqual(again["meta"]["a"], 1)
        self.db.add_poll(sources[0]["id"], True, 50, 1, 10)
        series_map, latest_map = self.db.poll_summary_by_source(10)
        self.assertEqual(len(series_map[sources[0]["id"]]), 1)
        self.assertIn(sources[0]["id"], latest_map)
        self.assertTrue(self.db.delete_source(sources[0]["id"]))
        self.assertFalse(self.db.delete_source(sources[0]["id"]))
        self.assertEqual(self.db.list_sources(), [])
        self.assertEqual(self.db.poll_series(sources[0]["id"]), [])

    def test_delete_thread_cascades_story_threads_and_polls(self):
        src = self.db.list_sources()[0]
        self.db.add_poll(src["id"], True, 20, 2, 10)
        self.db.save_story({"id": "st1", "title": "事件", "status": "auto"}, [{"tid": 42, "role": "主贴"}])
        self.assertTrue(self.db.delete_thread(42))
        self.assertFalse(self.db.delete_thread(42))
        self.assertEqual(self.db.story_threads("st1"), [])
        self.assertEqual(self.db.poll_series(src["id"]), [])

    def test_tx_rollback_on_error(self):
        with self.assertRaises(RuntimeError):
            with self.db._tx() as conn:
                conn.execute("INSERT INTO config (k, v) VALUES (?, ?)", ("rolled", "1"))
                raise RuntimeError("boom")
        self.assertIsNone(self.db.get_config("rolled"))

    def test_media_empty_pic_id_and_url_refresh(self):
        inserted = self.db.add_media([
            {"tid": 42, "floor": 1, "sub_id": 0, "pic_id": "",
             "url": "https://imgsa.baidu.com/forum/pic/item/a.jpg?tbpicau=old1"},
            {"tid": 42, "floor": 1, "sub_id": 0, "pic_id": "",
             "url": "https://imgsa.baidu.com/forum/pic/item/b.jpg?tbpicau=old2"},
        ])
        self.assertEqual(inserted, 2)
        # 相同图片带新 token 时应刷新 URL 而不是丢弃或重复插入
        inserted2 = self.db.add_media([
            {"tid": 42, "floor": 1, "sub_id": 0, "pic_id": "",
             "url": "https://imgsa.baidu.com/forum/pic/item/a.jpg?tbpicau=fresh"},
        ])
        self.assertEqual(inserted2, 0)
        rows = self.db.media_rows(tid=42)
        self.assertEqual(len(rows), 2)
        self.assertTrue(any("tbpicau=fresh" in r["url"] for r in rows))

    def test_replace_auto_stories_scoped_and_preserves_manual(self):
        self.db.upsert_thread({"tid": 100, "title": "T100"})
        self.db.upsert_thread({"tid": 101, "title": "T101"})
        self.db.save_story({"id": "manual1", "title": "手动标题", "status": "manual"},
                           [{"tid": 42, "role": "主贴"}])
        self.db.save_story({"id": "other_auto", "title": "其他自动", "status": "auto"},
                           [{"tid": 100, "role": "主贴"}, {"tid": 101, "role": "续贴"}])
        # 仅重建 tid=42 范围，不应删除 other_auto 也不应覆盖 manual1
        self.db.replace_auto_stories(
            [({"id": "manual1", "title": "被覆盖?", "status": "auto"}, [{"tid": 42}])],
            scoped_tids=[42],
        )
        self.assertEqual(self.db.get_story("manual1")["title"], "手动标题")
        self.assertEqual(self.db.get_story("manual1")["status"], "manual")
        self.assertIsNotNone(self.db.get_story("other_auto"))

    def test_reports_count_and_cover(self):
        rid = self.db.save_report({"tid": 42, "mode": "daily", "provider": "local",
                                   "title": "报", "markdown": "# hi"})
        self.assertEqual(self.db.count_reports(), 1)
        self.db.set_report_cover(rid, "/covers/x.png")
        self.assertEqual(self.db.get_report(rid)["cover"], "/covers/x.png")
        listed = self.db.list_reports(tid=42)
        self.assertIn("scope", listed[0])
        self.assertIn("story_id", listed[0])


class UtilSafetyTest(unittest.TestCase):
    def test_atomic_write_concurrent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "shared.bin")
            errors = []

            def worker(idx):
                try:
                    for j in range(15):
                        util.atomic_write(path, ("v-%d-%d" % (idx, j)).encode())
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertTrue(os.path.isfile(path))

    def test_validate_http_url_blocks_schemes_and_metadata(self):
        with self.assertRaises(util.UrlSafetyError):
            util.validate_http_url("file:///etc/hosts")
        with self.assertRaises(util.UrlSafetyError):
            util.validate_http_url("http://169.254.169.254/latest/meta-data", allow_private=True)
        with self.assertRaises(util.UrlSafetyError):
            util.validate_http_url("http://127.0.0.1:8080/api", allow_private=False)
        self.assertEqual(
            util.validate_http_url("http://127.0.0.1:11434/v1", allow_private=True),
            "http://127.0.0.1:11434/v1",
        )
        with self.assertRaises(util.UrlSafetyError):
            util.validate_http_url("https://evil.com/a.jpg", allowed_hosts=("baidu.com",), resolve_dns=False)

    def test_validate_cli_command(self):
        self.assertEqual(util.validate_cli_command("claude -p"), ["claude", "-p"])
        with self.assertRaises(ValueError):
            util.validate_cli_command(["sh", "-c", "id"])
        with self.assertRaises(ValueError):
            util.validate_cli_command(["claude", "-p", "{{prompt}}"])
        with self.assertRaises(ValueError):
            util.validate_cli_command(["claude", "--dangerously-skip-permissions"])

    def test_parse_tid_and_safe_float_and_mime(self):
        self.assertIsNone(util.parse_tid("²³"))
        self.assertIsNone(util.parse_tid("0"))
        self.assertEqual(util.parse_tid("11154226751"), 11154226751)
        self.assertEqual(util.safe_float("nan", 1.5), 1.5)
        self.assertEqual(util.safe_float("inf", 1.5), 1.5)
        self.assertEqual(util.detect_image_mime(b"\x89PNG\r\n\x1a\nxxxx"), "image/png")
        self.assertEqual(util.detect_image_mime(b"\xff\xd8\xff\xe0"), "image/jpeg")
        self.assertEqual(util.detect_image_mime(b"<html>blocked</html>"), "")
        self.assertEqual(util.mask_secret("sk-1234567890abcdef"), "***cdef")


if __name__ == "__main__":
    unittest.main()
