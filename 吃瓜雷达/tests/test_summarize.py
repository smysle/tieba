#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gossip import db, llm, summarize  # noqa: E402


def F(no, user, text, ts, op=False, likes=0, subs=None, images=0, media_json="[]"):
    return {"floor": no, "sub_id": 0, "user_id": sum(ord(c) for c in user), "user_name": user,
            "content": text, "ts": ts, "is_op": op, "likes": likes,
            "sub_count": len(subs or []), "images": images, "media_json": media_json,
            "subs": [{"floor": no, "sub_id": 1000 + i, "user_name": "路人%d" % i,
                      "content": s, "ts": ts, "is_op": False} for i, s in enumerate(subs or [])]}


FLOORS = [
    F(1, "蛋芽", "直播一下和自称C8男的面基，他今天约我在国贸见面，说自己是做投行的。", 1793500000, op=True),
    F(2, "围观A", "蹲，记得更新", 1793500300),
    F(3, "路人B", "笑死，投行男一般不会自称C8", 1793500400, likes=3),
    F(4, "蛋芽", "他到了，穿得像卖保险的，还带了个假劳力士。", 1793500800, op=True),
    F(5, "吃瓜C", "有没有截图？没图说个锤子", 1793500900),
    F(6, "对线D", "凭什么说人家假表？你自己不也背个高仿包", 1793501000),
    F(7, "围观E", "听说他是某平台的运营，同事说他经常这样约人", 1793501200),
    F(8, "蛋芽", "我报警了，警察来了做了笔录。", 1793502000, op=True),
    F(9, "路人F", "支持楼主，安全第一", 1793502100),
    F(10, "吃瓜G", "反转了？前面不是说只是吃饭吗", 1793502600),
    F(11, "对线D", "别带节奏了，人家已经道歉了", 1793502800),
    F(12, "围观H", "等一个官方通报，先别站队", 1793503400, subs=["+1", "让子弹飞"]),
]


class AnalyzeTest(unittest.TestCase):
    def test_stats_keeps_numeric_username_distinct_from_id(self):
        rows = [
            {"user_id": 42, "user_name": "甲"},
            {"user_id": 42, "user_name": "改名"},
            {"user_id": 0, "user_name": "42"},
            {"user_id": 0, "user_name": "乙"},
            {"user_id": 0, "user_name": ""},
            {},
        ]
        stats = summarize.compute_stats(rows)
        self.assertEqual(stats["participants"], 4)
        self.assertCountEqual(stats["top_users"], [
            {"uid": "42", "count": 2}, {"uid": "42", "count": 1},
            {"uid": "乙", "count": 1}, {"uid": "匿名", "count": 2},
        ])

    def test_stats_counts_nested_subs(self):
        stats = summarize.compute_stats(FLOORS)
        self.assertEqual(stats["floors"], 12)
        self.assertEqual(stats["subs"], 2)
        self.assertEqual(stats["op_floors"], 3)
        self.assertEqual(stats["participants"], 9)
        self.assertGreater(stats["span"], 0)

    def test_cross_year_series_sorted_chronologically(self):
        # 2025-12-31 23:10 CST (1767193800) vs 2026-01-01 00:10 CST (1767197400)
        cross = [
            F(1, "甲", "跨年前开贴", 1767193800, op=True),
            F(2, "乙", "跨年后回复", 1767197400),
        ]
        stats = summarize.compute_stats(cross)
        labels = [item["label"] for item in stats["series"]]
        self.assertEqual(labels, ["12-31 23:00", "01-01 00:00"])

    def test_water_and_score_and_media_protection(self):
        self.assertTrue(summarize.is_water("顶"))
        self.assertTrue(summarize.is_water("哈哈哈"))
        self.assertFalse(summarize.is_water({"content": "[图片]", "images": 1}))
        self.assertFalse(summarize.is_water({"content": "", "media_json": '[{"url":"https://a.jpg"}]'}))
        good = summarize.score_floor(FLOORS[5])
        bad = summarize.score_floor(FLOORS[1])
        self.assertGreater(good, bad)

    def test_select_floors_respects_budget_and_keeps_huge_first(self):
        picked = summarize.select_floors(FLOORS, budget_chars=400)
        self.assertIn(1, [f["floor"] for f in picked])
        self.assertLess(len(picked), len(FLOORS))

        huge_first = [
            F(1, "楼主", "长文证据" * 1000, 1793500000, op=True),
            F(2, "水军", "顶", 1793500100),
            F(3, "路人", "这里有实锤证据和聊天截图", 1793500200),
        ]
        picked_huge = summarize.select_floors(huge_first, budget_chars=300)
        self.assertEqual([f["floor"] for f in picked_huge], [1])
        self.assertLessEqual(summarize._floor_budget_cost(picked_huge[0]), 300)
        self.assertEqual(huge_first[0]["content"], "长文证据" * 1000)
        self.assertEqual(summarize.select_floors(huge_first, budget_chars=0), [])

    def test_select_floors_zero_floor_no_collision_and_skips_water(self):
        rows = [
            F(1, "楼主", "主楼内容很重要", 1793500000, op=True),
            F(0, "路人A", "零号楼甲的实锤证据内容", 1793500100),
            F(0, "路人B", "零号楼乙的实锤证据内容", 1793500200),
            F(4, "水军", "顶", 1793500300),
        ]
        picked = summarize.select_floors(rows, budget_chars=2000)
        contents = [f["content"] for f in picked]
        self.assertIn("零号楼甲的实锤证据内容", contents)
        self.assertIn("零号楼乙的实锤证据内容", contents)
        self.assertNotIn("顶", contents)

    def test_analysis_shape_and_camps_reversal_key(self):
        analysis = summarize.analyze(FLOORS)
        self.assertTrue(analysis["timeline"])
        self.assertTrue(analysis["quotes"])
        self.assertIn("开撕", analysis["camps"])
        self.assertGreater(analysis["camps"]["反转/吃瓜"], 0)
        self.assertIsNotNone(analysis["peak"])

    def test_offline_modes_and_no_double_qian(self):
        thread = {"tid": 1, "title": "面基翻车实录 | 含管道符", "author": "蛋芽",
                  "forum": "憨批", "mode_name": "吃瓜日报"}
        checks = {
            "daily": ["## 时间轴", "## 阵营分布", "## 证据强弱", "一句话吃瓜"],
            "structured": ["【一句话总结】", "【时间线】", "【核心争议点】", "【网友阵营分布】"],
            "review": ["## 事件时间线全景图", "## 多维信息汇总", "## 争议焦点与事实核查"],
            "quick": ["1. 一句话概括", "反转/吃瓜", "5. 反转或神回复"],
        }
        for mode, needles in checks.items():
            text = summarize.offline_report(mode, thread, FLOORS)
            for needle in needles:
                self.assertIn(needle, text, "%s 缺少 %s" % (mode, needle))
            self.assertIn("本地规则", text)
            self.assertNotIn("前前", text)

    def test_markdown_table_pipe_escaping(self):
        pipe_floors = [
            F(1, "甲|乙", "开楼内容 | 带竖线\n换行", 1793500000, op=True),
            F(2, "丙|丁", "凭什么 | 说这个\n换行", 1793500100),
        ]
        thread = {"tid": 2, "title": "标题|竖线", "author": "甲|乙", "forum": "测试"}
        text = summarize.offline_report("daily", thread, pipe_floors)
        for line in text.splitlines():
            if line.startswith("| ") and "| --- |" not in line and "| 时间 |" not in line and "| 阵营 |" not in line:
                # 3 列矩阵每行应恰好 4 个竖线分隔符
                self.assertEqual(line.count("|"), 4, line)

    def test_timeline_has_source_and_short_span_no_collapse(self):
        analysis = summarize.analyze(FLOORS)
        for row in analysis["timeline"]:
            self.assertTrue(row["source"].startswith("#"))
            self.assertTrue(row["time"])

        burst = [
            F(i, "" if i % 2 == 0 else "用户%d" % i, "短时间高频讨论内容第%d楼" % i, 1793500000 + i * 10)
            for i in range(1, 13)
        ]
        burst_analysis = summarize.analyze(burst)
        self.assertGreater(len(burst_analysis["timeline"]), 2)

    def test_strip_wrapper_preamble_and_fences(self):
        raw = "好的，以下是切瓜日报：\r\n```markdown\r\n# 标题\r\n正文内容\r\n```\r\n"
        self.assertEqual(summarize._strip_wrapper(raw), "# 标题\n正文内容")
        raw_md = "以下是报告：\n```md\n## 小节\n内容\n```"
        self.assertEqual(summarize._strip_wrapper(raw_md), "## 小节\n内容")


class GenerateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = db.Db(os.path.join(self.tmp.name, "t.db"))
        self.db.upsert_thread({"tid": 7, "title": "测试帖", "author": "蛋芽",
                               "author_id": 1, "reply_num": len(FLOORS)})
        self.db.upsert_floors(7, [dict(f, sub_id=0, user=f["user_name"]) for f in FLOORS])
        self.db.upsert_floors(7, [
            dict(sub, floor=f["floor"], user=sub["user_name"])
            for f in FLOORS for sub in f["subs"]
        ])

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_deleted_or_recreated_thread_cannot_receive_inflight_report(self):
        def remove_thread(*args, **kwargs):
            self.assertFalse(self.db.conn.in_transaction)
            self.db.delete_thread(7)
            if recreate:
                self.db.upsert_thread({"tid": 7, "title": "新入库"})
            return "旧帖报告"

        with mock.patch.object(summarize, "offline_report", side_effect=remove_thread):
            for recreate in (True, False):
                self.db.upsert_floors(7, [{"floor": 1, "content": "原内容"}])
                with self.subTest(recreate=recreate), self.assertRaisesRegex(ValueError, "已删除"):
                    summarize.generate(self.db, 7, provider="local")
                self.assertEqual(self.db.list_reports(7), [])

    def test_report_rechecks_thread_and_saves_in_one_transaction(self):
        get_thread = self.db.get_thread
        save_report = self.db.save_report
        checks = []

        def read(tid):
            checks.append(("读", self.db.conn.in_transaction))
            return get_thread(tid)

        def save(report):
            checks.append(("写", self.db.conn.in_transaction))
            return save_report(report)

        with mock.patch.object(self.db, "get_thread", side_effect=read), \
             mock.patch.object(self.db, "save_report", side_effect=save):
            summarize.generate(self.db, 7, provider="local")
        self.assertEqual(checks, [("读", False), ("读", True), ("写", True)])

    def test_generate_local(self):
        report = summarize.generate(self.db, 7, mode="daily", provider="local")
        self.assertIn("markdown", report)
        self.assertTrue(report["id"])
        self.assertIn("本地", report["meta"]["engine"])
        self.assertEqual(report["model"], "规则引擎")
        stored = self.db.get_report(report["id"])
        self.assertIn("时间轴", stored["markdown"])
        self.assertIn("蛋芽", stored["markdown"])
        self.assertEqual(len(self.db.list_reports(7)), 1)

    def test_local_neutral_modes_only_quote_sources_and_disclose_unsupported_notes(self):
        note = "只列第一个楼层，不要其他内容"
        for mode in ("daily", "structured", "quick", "review"):
            with self.subTest(mode=mode):
                report = summarize.generate(self.db, 7, mode=mode, provider="offline",
                                            neutral=True, extra_note=note)
                saved = self.db.get_report(report["id"])
                text = saved["markdown"]
                self.assertIn("中立模式", text)
                self.assertIn("额外要求未执行", text)
                self.assertIn("#1 @蛋芽", text)
                self.assertIn("#12 @围观H", text)
                self.assertNotIn(note, text)
                for phrase in ("神回复", "锐评", "阵营", "火力", "围着这句话吵"):
                    self.assertNotIn(phrase, text)
                self.assertTrue(saved["meta"]["neutral"])
                self.assertTrue(saved["meta"]["extra_note_requested"])
                self.assertFalse(saved["meta"]["extra_note_applied"])
        plain = summarize.generate(self.db, 7, provider="local", extra_note=note)
        self.assertFalse(plain["meta"]["neutral"])
        self.assertIn("额外要求未执行", plain["markdown"])
        self.assertIn("锐评", plain["markdown"])

    def test_model_note_and_neutral_fallback_settings(self):
        self.db.set_config("llm", {"type": "openai", "base_url": "http://127.0.0.1:11434/v1"})
        opts = {"neutral": True, "extra_note": "仅列第一楼"}
        with mock.patch.object(llm, "chat", return_value=("正文", {"model": "测试"})) as chat:
            report = summarize.generate(self.db, 7, **opts)
            self.assertIn("仅列第一楼", chat.call_args.args[2])
            self.assertTrue(report["meta"]["extra_note_applied"])
            chat.return_value = ("```md\n\n```", {})
            empty = summarize.generate(self.db, 7, **opts)
            self.assertEqual(empty["provider"], "local")
            self.assertIn("额外要求未执行", empty["markdown"])
            chat.side_effect = llm.LlmError()
            fallback = summarize.generate(self.db, 7, **opts)
        self.assertEqual(fallback["provider"], "local")
        self.assertTrue(fallback["meta"]["neutral"])
        self.assertFalse(fallback["meta"]["extra_note_applied"])
        self.assertIn("模型调用失败", fallback["markdown"])
        self.assertIn("额外要求未执行", fallback["markdown"])
        self.assertNotIn("锐评", fallback["markdown"])

    def test_generate_llm_fallback_scrubs_secrets_and_sets_model(self):
        self.db.set_config("llm", {
            "type": "openai",
            "base_url": "https://api.openai.com/v1",
            "api_key": "sk-secret1234567890",
            "model": "gpt-4o-mini",
        })
        logs = []
        with mock.patch.object(
            llm, "chat", side_effect=llm.LlmError("HTTP 401 Bearer sk-secret1234567890")
        ):
            report = summarize.generate(self.db, 7, mode="daily", provider="auto", progress=logs.append)
        self.assertEqual(report["provider"], "local")
        self.assertEqual(report["model"], "规则引擎")
        self.assertNotIn("sk-secret1234567890", report["markdown"])
        self.assertNotIn("sk-secret1234567890", report["meta"]["error"])
        self.assertTrue(any("模型失败" in line for line in logs))

    def test_generate_unknown_thread(self):
        with self.assertRaises(ValueError):
            summarize.generate(self.db, 999, provider="local")


if __name__ == "__main__":
    unittest.main()
