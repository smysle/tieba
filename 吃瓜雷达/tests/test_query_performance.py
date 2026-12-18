#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线验证状态页及楼层查询，按 SQLite 指令量检验查询规模。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gossip import db  # noqa: E402


class QueryPerformanceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "query.db")
        self.db = db.Db(self.path)
        self.addCleanup(self.db.close)

    def measured(self, call):
        """比较同一查询在数据量变化前后的工作量，避免不同机器的计时误差。"""
        ticks = 0

        def count():
            nonlocal ticks
            ticks += 1
            return 0

        self.db.conn.set_progress_handler(count, 100)
        try:
            result = call()
        finally:
            self.db.conn.set_progress_handler(None, 0)
        return result, ticks

    def test_poll_summary_reads_recent_rows_per_source(self):
        with self.db.atomic() as conn:
            conn.executemany(
                "INSERT INTO sources(id, kind, key) VALUES (?, 'thread', ?)",
                [(sid, str(sid)) for sid in range(1, 121)],
            )
            # 120 号源没有轮询，999 号是历史遗留记录，空源不参与汇总。
            conn.executemany(
                "INSERT INTO polls(source_id, ts, new_floors) VALUES (?,?,?)",
                [(None, 5, 9), (999, 5, 1), (999, 5, 2), (999, 4, 3)],
            )
            conn.executemany(
                "INSERT INTO polls(source_id, ts, new_floors, note) VALUES (?,?,?,?)",
                ((sid, seq // 2, seq, "备注") for seq in range(30) for sid in range(1, 120)),
            )
        before, small = self.measured(self.db.poll_summary_by_source)
        with self.db.atomic() as conn:
            conn.executemany(
                "INSERT INTO polls(source_id, ts, new_floors) VALUES (?,?,?)",
                ((sid, -seq, 999) for seq in range(1, 301) for sid in range(1, 120)),
            )
        after, large = self.measured(self.db.poll_summary_by_source)
        self.assertEqual(before, after)
        self.assertLess(large, small * 2)
        series, latest = after
        self.assertEqual(set(series), set(range(1, 120)) | {999})
        self.assertEqual([r["new_floors"] for r in series[999]], [3, 1, 2])
        self.assertEqual([r["new_floors"] for r in series[1]], list(range(6, 30)))
        self.assertEqual(latest[1], self.db.latest_poll(1))
        self.assertEqual(latest[1]["note"], "备注")
        self.assertEqual(self.db.poll_summary_by_source(0)[0][999], series[999][-1:])

    def test_paged_hot_op_and_starred_do_not_sort_or_scan_whole_thread(self):
        def insert(start, end):
            with self.db.atomic() as conn:
                conn.executemany(
                    "INSERT INTO floors(tid, floor, is_op, likes, starred, content)"
                    " VALUES (1, ?, ?, ?, ?, '楼层')",
                    ((i, i % 13 == 0, i % 5, i % 17 == 0) for i in range(start, end)),
                )

        def pages():
            return [self.db.grouped_floors(1, 20, 30, mode)
                    for mode in ("all", "hot", "op", "starred")]

        insert(1, 1001)
        first, small = self.measured(pages)
        insert(1001, 15001)
        second, large = self.measured(pages)
        self.assertEqual(first, second)
        self.assertLess(large, small * 2)
        self.assertEqual([r["floor"] for r in second[1]], list(range(154, 254, 5)))
        self.assertEqual(self.db.grouped_floors(1, 81, 14999)[0]["floor"], 15000)
        self.db.set_star(1, 1, 0, True)
        self.assertTrue(self.db.grouped_floors(1, 1, mode="starred")[0]["starred"])
        self.db.upsert_floors(1, [{"floor": 1, "likes": 1000}])
        self.assertEqual(self.db.grouped_floors(1, 1, mode="hot")[0]["floor"], 1)

    def test_search_pages_keep_visible_parents_and_all_visible_replies(self):
        self.db.upsert_floors(1, [
            {"floor": 1, "user": "甲", "likes": 9},
            {"floor": 1, "sub_id": 11, "content": "xyz"},
            {"floor": 2, "user": "乙", "likes": 5, "is_op": True},
            {"floor": 2, "sub_id": 23, "content": "XyZ"},
            {"floor": 2, "sub_id": 21, "user": "XYZ"},
            {"floor": 2, "sub_id": 22, "content": "同楼未命中回复"},
            {"floor": 3, "user": "丙", "likes": 4},
            {"floor": 3, "sub_id": 31, "content": "xyz"},
            {"floor": 4, "user": "丁", "likes": 8, "content": "XYZ"},
            {"floor": 5, "user": "XYZ"},
        ])
        self.db._exec("UPDATE floors SET deleted=1 WHERE (floor=1 AND sub_id=0) OR sub_id=31")
        self.db.set_star(1, 2, 0, True)
        self.db.set_star(1, 2, 22, True)
        self.db.upsert_floors(2, [{"floor": 3, "sub_id": 31, "content": "xyz"}])
        for mode, expected in (("all", [2, 4, 5]), ("op", [2]), ("starred", [2]), ("hot", [4, 2])):
            with self.subTest(mode=mode):
                result = self.db.grouped_floors(1, mode=mode, query=" xYz ")
                self.assertEqual([r["floor"] for r in result], expected)
                page = self.db.grouped_floors(1, 1, expected.index(2), mode, "xyz")
                self.assertEqual(len(page), 1)
                self.assertEqual([r["sub_id"] for r in page[0]["subs"]], [21, 22, 23])
                self.assertIs(page[0]["subs"][1]["starred"], True)
                self.assertEqual(self.db.grouped_floors(1, 0, 1, mode, "xyz"), result[1:])

    def test_visible_counts_follow_deletion_restoration_and_rollback(self):
        self.db.upsert_thread({"tid": 1, "extra": {"tag": "原数据"}})
        self.db.upsert_thread({"tid": 2})
        self.db._exec("UPDATE threads SET last_seen=tid, floor_count=99")
        self.db.upsert_floors(1, [
            {"floor": 1}, {"floor": 2}, {"floor": 2, "sub_id": 12},
            {"floor": 2, "sub_id": 15}, {"floor": 3},
        ])

        def counts():
            return [(t["tid"], t["floors_now"], t["subs_now"]) for t in self.db.list_threads()]

        self.assertEqual(counts(), [(2, 0, 0), (1, 3, 2)])
        self.assertEqual(self.db.list_threads()[1]["meta"], {"tag": "原数据"})
        self.db.mark_missing_deleted(1, [(1, 0), (2, 0), (2, 15)], include_subs=True)
        self.assertEqual(counts(), [(2, 0, 0), (1, 2, 1)])
        with self.assertRaisesRegex(RuntimeError, "回滚"):
            with self.db.atomic():
                self.db.upsert_floors(1, [{"floor": 2, "sub_id": 12}, {"floor": 3}])
                self.assertEqual(counts(), [(2, 0, 0), (1, 3, 2)])
                raise RuntimeError("回滚")
        self.assertEqual(counts(), [(2, 0, 0), (1, 2, 1)])
        self.db.upsert_floors(1, [{"floor": 3}])
        self.assertEqual(counts(), [(2, 0, 0), (1, 3, 1)])

    def test_stats_preserve_legacy_identities_and_tie_order(self):
        self.db.upsert_thread({"tid": 1})
        with self.db.atomic() as conn:
            conn.executemany(
                "INSERT INTO floors(tid, floor, user_id, user_name, ts, is_op, deleted, sub_id)"
                " VALUES (1, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (7, 0, " 乙 ", None, 0, 0, 0),
                    (3, 13, "旧名", 1735660800, 1, 0, 0),
                    (1, 0, "13", 1735657200, 0, 0, 0),
                    (6, 0, "", 1735657200, 0, 0, 0),
                    (4, 13, "新名", 1735664400, 1, 0, 0),
                    (2, 0, " 乙 ", 1735664400, 0, 0, 0),
                    (8, 0, "13", 1735660800, 0, 0, 0),
                    (5, 0, "  ", 1735660800, 0, 0, 0),
                    (9, 0, "已删除", 1735668000, 1, 1, 0),
                    (3, 0, "楼中楼", 1735653600, 1, 0, 123),
                    (10, 12, "无时间", 0, 0, 0, 0),
                ],
            )
        self.db.refresh_thread_counts(1)
        self.assertEqual(self.db.list_threads()[0]["participants"], 5)
        stats = self.db.thread_stats(1)
        self.assertEqual((stats["floors"], stats["participants"], stats["op_floors"]), (9, 5, 2))
        self.assertEqual((stats["first_ts"], stats["last_ts"], stats["span"]),
                         (1735657200, 1735664400, 7200))
        self.assertEqual(stats["series"], [
            {"label": "12-31 23:00", "count": 2}, {"label": "01-01 00:00", "count": 3},
            {"label": "01-01 01:00", "count": 2},
        ])
        self.assertEqual([(u["uid"], u["count"]) for u in stats["top_users"]],
                         [("乙", 2), ("13", 2), ("匿名", 2), ("13", 2), ("12", 1)])
        self.assertEqual(self.db.thread_stats(999), self.db.thread_stats(2 ** 64))
        other = db.Db(self.path)
        self.addCleanup(other.close)
        self.assertEqual(other.thread_stats(1), stats)
        self.assertEqual(other.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
