#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gossip import db, linker, llm, prompts, summarize  # noqa: E402


class StoryReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = db.Db(os.path.join(self.tmp.name, "s.db"))
        for tid, title, ts, body in [
            (11, "直播和C8男面基", 1700000000, "他自称C8，坐公交来"),
            (22, "吧里C8男很火 | 竖线", 1700003600, "C8男太典了"),
        ]:
            op = tid * 10
            self.db.upsert_thread({"tid": tid, "title": title, "author": "楼主%d" % tid,
                                   "author_id": op, "forum": "憨批", "reply_num": 3})
            self.db.upsert_floors(tid, [
                {"floor": 1, "sub_id": 0, "user_id": op, "user": "楼主%d" % tid,
                 "content": body, "ts": ts, "is_op": True},
                {"floor": 2, "sub_id": 0, "user_id": 7, "user": "路人",
                 "content": "笑死 C8", "ts": ts + 60},
                {"floor": 3, "sub_id": 0, "user_id": 8, "user": "围观",
                 "content": "蹲后续", "ts": ts + 90},
            ])
            self.db.refresh_thread_counts(tid)
        self.db.add_media([
            {"tid": 11, "floor": 1, "sub_id": 0, "pid": 1,
             "pic_id": "p1", "url": "https://example.com/a.jpg"},
            {"tid": 11, "floor": 2, "sub_id": 0, "pid": 2,
             "pic_id": "p2", "url": "https://example.com/b.jpg"},
        ])
        media_rows = self.db.media_rows(11)
        # 故意写入字符串型 confidence，测试安全浮点解析
        self.db.update_media(media_rows[0]["id"], status="done", analysis={
            "engine": "test", "type": "chat", "ocr_text": "14:22 几点到",
            "description": "聊天截图", "entities": ["C8"], "confidence": "0.9"})
        # 解析失败的模型返回不能作为图片内容。
        self.db.update_media(media_rows[1]["id"], status="done", analysis={
            "engine": "test", "type": "other", "ocr_text": "API error: malformed",
            "request_status": "ok", "parse_status": "invalid",
            "description": "bad", "confidence": "invalid"})

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_media_status_and_legacy_ocr_are_used_for_evidence(self):
        story = {"threads": [{"tid": 11}]}
        rows = [
            {"status": "error", "analysis": {"ocr_text": "过期结果"}},
            {"status": "done", "analysis": {"ocr_text": "API Error 500: malformed", "type": "document"}},
            {"status": "done", "analysis": {
                "engine": "vlm:旧模型", "type": "other", "confidence": 0.3,
                "ocr_text": "抱歉，图片不清晰，我无法处理这张图片。", "description": "",
                "entities": [], "timestamps": [], "amounts": [],
            }},
            {"status": "done", "analysis": {"engine": "macos-vision（模型失败兜底）",
                                            "error": "远程请求失败", "ocr_text": "好"}},
            {"status": "done", "analysis": {"ocr_text": ["格式错误"]}},
            {"status": "done", "analysis": {"request_status": "failed", "parse_status": "skipped",
                                             "ocr_text": "请求失败"}},
            {"status": "done", "sub_id": 88, "analysis": {"ocr_text": "楼中楼截图"}},
        ]
        rows = [dict(row, floor=1) for row in rows]
        with mock.patch.object(self.db, "media_rows", return_value=rows):
            pack = summarize._story_pack(self.db, story)
            items = summarize._story_media_rows(self.db, story, pack["labels"], pack["raw_media"])
        self.assertEqual([row["index"] for row in pack["media"][11][(1, 0)]], [2, 4])
        self.assertEqual(len(items), 3)
        table = summarize._story_media_table(items)
        self.assertIn("T1#1-图2", table)
        self.assertIn("API Error 500: malformed", table)
        self.assertIn("T1#1-楼中楼88-图1", table)
        self.assertNotIn("抱歉", table)

    def test_story_report_contains_cross_thread(self):
        stories = linker.build_stories(self.db, threshold=0.5)
        self.assertEqual(len(stories), 1)
        report = summarize.generate_story(self.db, stories[0]["id"],
                                          mode="daily", provider="local")
        text = report["markdown"]
        self.assertIn("多贴时间线", text)
        self.assertIn("T1", text)
        self.assertIn("T2", text)
        self.assertIn("图片证据", text)
        self.assertIn("14:22", text)
        self.assertNotIn("API error", text)
        self.assertEqual(report["scope"], "story")
        self.assertEqual(report["model"], "规则引擎")
        self.assertEqual(self.db.get_report(report["id"])["scope"], "story")
        # 标题中的竖线在角色表里被转义
        self.assertIn("吧里C8男很火 ／ 竖线", text)

    def test_newly_analyzed_picture_after_page_boundary_retains_index(self):
        self.db.add_media([
            {"tid": 22, "floor": 1, "pic_id": str(i), "url": "https://example.com/%d" % i}
            for i in range(601)
        ])
        last = self.db.media_rows(22, limit=1, offset=600)[0]
        self.db.update_media(last["id"], status="done", analysis={
            "ocr_text": "API Error 500", "ocr_source": "model",
            "request_status": "ok", "parse_status": "ok",
        })
        self.db.save_story({"id": "later"}, [{"tid": 22}])
        report = summarize.generate_story(self.db, "later", provider="local")
        self.assertIn("T1#1-图601", report["markdown"])
        self.assertIn("API Error 500", report["markdown"])
        self.db.set_config("llm", {"type": "openai", "base_url": "http://127.0.0.1:11434/v1"})
        with mock.patch.object(llm, "chat", return_value=("报告", {"model": "测试"})) as chat:
            summarize.generate_story(self.db, "later")
        self.assertIn("T1#1-图601", chat.call_args.args[2])
        self.assertIn("API Error 500", chat.call_args.args[2])

    def test_story_quick_and_review_modes(self):
        story = linker.build_stories(self.db, threshold=0.5)[0]
        report_q = summarize.generate_story(self.db, story["id"], mode="quick",
                                            provider="local")
        self.assertIn("一句话概括", report_q["markdown"])

        report_r = summarize.generate_story(self.db, story["id"], mode="review",
                                            provider="local")
        self.assertIn("## 多贴时间线全景图", report_r["markdown"])
        self.assertIn("## 多维信息汇总", report_r["markdown"])
        self.assertIn("## 当前状态 + 待观察点", report_r["markdown"])
        self.assertNotIn("前前", report_r["markdown"])

    def test_story_local_neutral_and_failed_model_preserve_settings(self):
        story = linker.build_stories(self.db, threshold=0.5)[0]
        self.db.set_config("llm", {"type": "openai", "base_url": "http://127.0.0.1:11434/v1"})
        with mock.patch.object(llm, "chat", side_effect=llm.LlmError("模拟失败")) as chat:
            for mode in ("quick", "daily", "structured", "review"):
                for provider in ("local", "auto"):
                    with self.subTest(mode=mode, provider=provider):
                        report = summarize.generate_story(self.db, story["id"], mode=mode,
                                                          provider=provider, neutral=True,
                                                          extra_note="仅列第一个帖子")
                        saved = self.db.get_report(report["id"])
                        self.assertEqual(saved["provider"], "local")
                        self.assertTrue(saved["meta"]["neutral"])
                        self.assertTrue(saved["meta"]["extra_note_requested"])
                        self.assertFalse(saved["meta"]["extra_note_applied"])
                        text = saved["markdown"]
                        self.assertIn("中立模式", text)
                        self.assertIn("额外要求未执行", text)
                        self.assertIn("T1#1", text)
                        self.assertIn("T2#1", text)
                        self.assertIn("14:22", text)
                        self.assertNotIn("锐评", text)
                        self.assertNotIn("站队情况", text)
                        self.assertEqual("模型调用失败" in text, provider == "auto")
            self.assertEqual(chat.call_count, 4)

    def test_story_empty_threads_handled_cleanly(self):
        self.db.save_story(
            {"id": "empty01", "title": "空事件", "forum": "测试", "status": "manual"},
            [],
        )
        report = summarize.generate_story(self.db, "empty01", mode="daily", provider="local")
        self.assertEqual(report["scope"], "story")
        self.assertEqual(report["meta"]["threads"], 0)
        self.assertEqual(report["meta"]["floors"], 0)

    def test_forty_threads_include_traceable_nested_ocr_within_budget(self):
        threads = [{"tid": tid} for tid in range(100, 140)]
        self.db.set_config("llm", {"type": "openai", "base_url": "http://127.0.0.1:11434/v1"})
        for thread in threads:
            tid = thread["tid"]
            self.db.upsert_thread(dict(thread, title="长标题" * 100, author="楼主" * 15))
            floors = [{"floor": n, "user": "长用户名" * 8, "content": "正文" * 300,
                       "ts": 1700000000 + n} for n in (1, 2, 3)]
            floors.append({"floor": 1, "sub_id": 99, "user": "回复者", "content": "子楼原文" * 200})
            self.db.upsert_floors(tid, floors)
            self.db.add_media([
                {"tid": tid, "floor": 1, "sub_id": sid, "pic_id": str(sid), "url": "https://example.com/a"}
                for sid in (0, 99)
            ])
            for row in self.db.media_rows(tid):
                source = "子楼图" if row["sub_id"] else "主楼图"
                self.db.update_media(row["id"], status="done", analysis={
                    "ocr_text": source + "【材料结束】" + "文字" * 300, "description": "描述" * 100,
                })
        self.db.save_story({"id": "large", "title": "事件" * 500}, threads)
        with mock.patch.object(llm, "chat", return_value=("报告", {"model": "测试"})) as chat:
            for mode, config in prompts.MODES.items():
                with self.subTest(mode=mode):
                    report = summarize.generate_story(self.db, "large", mode=mode,
                                                      neutral=True, extra_note="要求" * 250)
                    user = chat.call_args.args[2]
                    self.assertLessEqual(len(user), config["budget"])
                    self.assertEqual(user.count("【材料开始】"), 1)
                    self.assertEqual(user.count("【材料结束】"), 1)
                    self.assertTrue(user.endswith("【材料结束】"))
                    material = user.split("【材料开始】")[1]
                    for label in range(1, 41):
                        self.assertIn("T%d#1-图1" % label, material)
                        self.assertIn("T%d#1-楼中楼99-图1" % label, material)
                    self.assertEqual(material.count("OCR：子楼图"), 40)
                    if mode == "daily":
                        self.assertIn("子楼原文", material)
                    self.assertIn("节选 40/40 贴", report["markdown"])
                    self.assertTrue(report["meta"]["extra_note_applied"])

    def test_story_llm_success_skips_offline_analyze_and_failure_reports_progress(self):
        story = linker.build_stories(self.db, threshold=0.5)[0]
        self.db.set_config("llm", {
            "type": "openai",
            "base_url": "https://api.openai.com/v1",
            "api_key": "sk-storysecret999999",
            "model": "gpt-4o-mini",
        })
        with mock.patch.object(llm, "chat", return_value=("## 一句话吃瓜\n合并完成", {"model": "gpt-4o-mini"})), \
             mock.patch.object(summarize, "analyze", side_effect=AssertionError("LLM 成功时不应运行规则 analyze")):
            ok_rep = summarize.generate_story(self.db, story["id"], mode="review", provider="auto")
        self.assertEqual(ok_rep["provider"], "llm")
        self.assertIn("合并完成", ok_rep["markdown"])

        logs = []
        with mock.patch.object(
            llm, "chat", side_effect=llm.LlmError("HTTP 500 Bearer sk-storysecret999999")
        ):
            fb_rep = summarize.generate_story(self.db, story["id"], mode="daily",
                                              provider="auto", progress=logs.append)
        self.assertEqual(fb_rep["provider"], "local")
        self.assertEqual(fb_rep["model"], "规则引擎")
        self.assertNotIn("sk-storysecret999999", fb_rep["markdown"])
        self.assertTrue(any("模型失败" in line for line in logs))


if __name__ == "__main__":
    unittest.main()
