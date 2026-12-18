#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gossip import db, linker  # noqa: E402


def add_thread(database, tid, title, ts, forum="憨批", users=(99, 100),
               body="笑死 这也能叫 C8", op_text=None, author_id=None, author=None):
    op_uid = (tid * 10) if author_id is None else author_id
    op_name = ("楼主%d" % tid) if author is None else author
    database.upsert_thread({"tid": tid, "title": title, "author": op_name,
                            "author_id": op_uid, "forum": forum, "reply_num": 3,
                            "create_ts": ts})
    database.upsert_floors(tid, [
        {"floor": 1, "sub_id": 0, "user_id": op_uid, "user": op_name,
         "content": (title + " 直播") if op_text is None else op_text, "ts": ts, "is_op": True},
        {"floor": 2, "sub_id": 0, "user_id": users[0], "user": "路人%d" % users[0],
         "content": body, "ts": (ts + 60) if ts else 0},
        {"floor": 3, "sub_id": 0, "user_id": users[1], "user": "另一个%d" % users[1],
         "content": "蹲后续 等更新", "ts": (ts + 120) if ts else 0},
    ])
    database.refresh_thread_counts(tid)


class LinkerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = db.Db(os.path.join(self.tmp.name, "l.db"))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_merges_related_threads(self):
        add_thread(self.db, 1, "直播和C8男面基", 1700000000, users=(2, 3))
        add_thread(self.db, 2, "吧里C8男很火", 1700003600, users=(2, 5),
                   body="C8 男 太典了")
        add_thread(self.db, 3, "周末去哪玩", 1700007200, forum="旅游",
                   users=(11, 12), body="爬山 露营 攻略")
        stories = linker.build_stories(self.db, threshold=0.5)
        self.assertEqual(len(stories), 1, stories)
        story = self.db.get_story(stories[0]["id"])
        tids = [t["tid"] for t in story["threads"]]
        self.assertEqual(tids, [1, 2])
        self.assertEqual(story["threads"][0]["role"], "主贴")
        # 每个成员都记录实际簇内最大边分而非硬编码 0.0
        self.assertGreater(story["threads"][0]["score"], 0.5)
        self.assertGreater(story["threads"][1]["score"], 0.5)

    def test_timeline_is_merged_and_sorted(self):
        add_thread(self.db, 1, "直播和C8男面基", 1700000000, users=(2, 3))
        add_thread(self.db, 2, "吧里C8男很火", 1700003600, users=(2, 5),
                   body="C8 男 太典了")
        story = linker.build_stories(self.db, threshold=0.5)[0]
        rows = linker.story_timeline(self.db, story["id"])
        self.assertTrue(any(r["label"] == "T1" for r in rows))
        self.assertTrue(any(r["label"] == "T2" for r in rows))
        times = [r["ts"] for r in rows]
        self.assertEqual(times, sorted(times))

    def test_unrelated_not_merged(self):
        add_thread(self.db, 1, "直播和C8男面基", 1700000000, users=(2, 3))
        add_thread(self.db, 2, "周末去哪玩", 1700003600, forum="旅游",
                   users=(11, 12), body="爬山 露营 攻略")
        stories = linker.build_stories(self.db, threshold=0.5)
        self.assertEqual(stories, [])

    def test_ref_re_int_cross_thread_citation_boost(self):
        add_thread(self.db, 10001, "前情提要甲", 1700000000, forum="甲吧",
                   users=(101, 102), op_text="独自发帖记录经历", body="无链接")
        add_thread(self.db, 20002, "回应贴乙", 1700000000, forum="乙吧",
                   users=(201, 202), op_text="回应一下隔壁帖子",
                   body="原帖看 https://tieba.baidu.com/p/10001 或者 kz=10001")
        fa = linker.thread_features(self.db, 10001)
        fb = linker.thread_features(self.db, 20002)
        self.assertIn(10001, fb["refs"])
        self.assertTrue(all(isinstance(x, int) for x in fb["refs"]))
        _score, detail = linker.pair_score(fa, fb)
        self.assertEqual(detail["link"], 1.0)

    def test_pure_chinese_ngram_merges_without_ascii(self):
        add_thread(self.db, 31, "直播和面基翻车", 1700000000, forum="生活吧",
                   users=(301, 302), op_text="昨天和网友面基翻车现场记录", body="太离谱了")
        add_thread(self.db, 32, "关于面基翻车的事情", 1700003600, forum="生活吧",
                   users=(303, 304), op_text="面基翻车后续来了各位", body="蹲个后续")
        stories = linker.build_stories(self.db, threshold=0.55)
        self.assertEqual(len(stories), 1)
        self.assertEqual(sorted(t["tid"] for t in stories[0]["threads"]), [31, 32])

    def test_missing_timestamp_gives_zero_time_score(self):
        add_thread(self.db, 41, "测试甲", 0, forum="甲吧", users=(401, 402), op_text="完全无关甲")
        add_thread(self.db, 42, "测试乙", 0, forum="乙吧", users=(403, 404), op_text="完全无关乙")
        fa = linker.thread_features(self.db, 41)
        fb = linker.thread_features(self.db, 42)
        _score, detail = linker.pair_score(fa, fb)
        self.assertEqual(detail["time"], 0.0)

    def test_idf_prevents_common_words_snowballing(self):
        # 6 篇不同主题的同吧帖子都包含“今天”“朋友”“公司”，不应因高频泛词聚在一起
        topics = [
            (51, "今天朋友公司食堂涨价了", "今天去朋友公司吃饭发现食堂涨价"),
            (52, "今天朋友公司裁员赔偿", "今天听说朋友公司裁员给补偿"),
            (53, "今天朋友公司团建爬山", "今天跟着朋友公司去郊区爬山"),
            (54, "今天朋友公司空调坏了", "今天朋友公司办公室热得不行"),
            (55, "今天朋友公司搬新大楼", "今天帮朋友公司搬电脑设备"),
            (56, "今天朋友公司宠物日", "今天朋友公司允许带猫上班"),
        ]
        for idx, (tid, title, op_text) in enumerate(topics):
            add_thread(self.db, tid, title, 1700000000 + idx * 600, forum="上班吧",
                       users=(5000 + idx * 2, 5001 + idx * 2), op_text=op_text, body="围观")
        stories = linker.build_stories(self.db, threshold=0.55)
        self.assertEqual(stories, [])

    def test_single_linkage_chain_does_not_snowball(self):
        # 构造单链 A-B-C-D-E：仅相邻两帖共享唯一主题词，非相邻帖无关，不应滚成一个 5 贴大簇
        chain = [
            (81, "独角兽事件甲乙", "独角兽事件开端"),
            (82, "独角兽事件和蓝鲸事件", "独角兽事件转蓝鲸事件"),
            (83, "蓝鲸事件和火星事件", "蓝鲸事件转火星事件"),
            (84, "火星事件和潜艇事件", "火星事件转潜艇事件"),
            (85, "潜艇事件尾声", "潜艇事件完结"),
        ]
        for idx, (tid, title, op_text) in enumerate(chain):
            add_thread(self.db, tid, title, 1700000000 + idx * 300, forum="链条吧",
                       users=(8000 + idx * 2, 8001 + idx * 2), op_text=op_text, body="吃瓜")
        stories = linker.build_stories(self.db, threshold=0.55)
        max_size = max((len(s["threads"]) for s in stories), default=0)
        self.assertLess(max_size, 5, stories)

    def test_subset_dedup_cleanup_and_manual_story_preserved(self):
        # 两组关联贴 + 1 个手动事件
        add_thread(self.db, 1, "直播和面基翻车", 1700000000, forum="甲吧",
                   users=(11, 12), op_text="面基翻车实录")
        add_thread(self.db, 2, "关于面基翻车的事情", 1700001800, forum="甲吧",
                   users=(11, 13), op_text="面基翻车后续")
        add_thread(self.db, 10, "直播和奶茶店维权", 1700000000, forum="乙吧",
                   users=(21, 22), op_text="奶茶店维权记录")
        add_thread(self.db, 11, "关于奶茶店维权后续", 1700001800, forum="乙吧",
                   users=(21, 23), op_text="奶茶店维权进展")
        all_stories = linker.build_stories(self.db, threshold=0.55)
        self.assertEqual(len(all_stories), 2)

        # 保存一个手动事件，不应被自动重建覆盖或删除
        self.db.save_story(
            {"id": "manual01", "title": "手动事件", "forum": "甲吧", "status": "manual"},
            [{"tid": 1, "role": "主贴", "score": 1.0}],
        )

        # 仅对 [1, 1]（去重后 < min_threads）重建：应清理涉及 tid=1 的旧 auto 事件，
        # 但保留 [10, 11] 的 auto 事件及 manual01 手动事件
        res = linker.build_stories(self.db, tids=[1, 1], threshold=0.55)
        self.assertEqual(res, [])
        remaining = {s["id"]: s for s in self.db.list_stories()}
        self.assertIn("manual01", remaining)
        auto_remaining = [s for s in remaining.values() if s["status"] == "auto"]
        self.assertEqual(len(auto_remaining), 1)
        self.assertEqual(auto_remaining[0]["meta"]["tids"], [10, 11])

    def test_author_id_zero_party_response_role(self):
        # 主贴里有 author_id=0、名为“小红”的参与用户，第二贴由 author_id=0 的“小红”发帖
        self.db.upsert_thread({"tid": 61, "title": "直播和面基翻车", "author": "大明",
                               "author_id": 0, "forum": "吃瓜吧", "create_ts": 1700000000})
        self.db.upsert_floors(61, [
            {"floor": 1, "sub_id": 0, "user_id": 0, "user": "大明",
             "content": "面基翻车全过程", "ts": 1700000000, "is_op": True},
            {"floor": 2, "sub_id": 0, "user_id": 0, "user": "小红",
             "content": "我就是当事人", "ts": 1700000100},
        ])
        self.db.upsert_thread({"tid": 62, "title": "关于面基翻车的事情", "author": "小红",
                               "author_id": 0, "forum": "吃瓜吧", "create_ts": 1700001000})
        self.db.upsert_floors(62, [
            {"floor": 1, "sub_id": 0, "user_id": 0, "user": "小红",
             "content": "面基翻车我来回应", "ts": 1700001000, "is_op": True},
            {"floor": 2, "sub_id": 0, "user_id": 0, "user": "路人",
             "content": "围观回应", "ts": 1700001100},
        ])
        stories = linker.build_stories(self.db, threshold=0.5)
        self.assertEqual(len(stories), 1)
        roles = {t["tid"]: t["role"] for t in stories[0]["threads"]}
        self.assertEqual(roles[61], "主贴")
        self.assertEqual(roles[62], "当事人回应")

    def test_story_timeline_zero_ts_sorted_last_and_stats_filters_deleted(self):
        add_thread(self.db, 71, "直播和C8男面基", 1700000000, users=(2, 3))
        add_thread(self.db, 72, "吧里C8男很火", 1700003600, users=(2, 5), body="C8 男 太典了")
        # 插入一条缺失时间戳的楼层
        self.db.upsert_floors(71, [
            {"floor": 9, "sub_id": 0, "user_id": 99, "user": "无时间戳",
             "content": "高赞无时间楼层", "ts": 0, "likes": 50},
        ])
        story = linker.build_stories(self.db, threshold=0.5)[0]
        rows = linker.story_timeline(self.db, story["id"])
        non_zero_indices = [i for i, r in enumerate(rows) if r["ts"] > 0]
        zero_indices = [i for i, r in enumerate(rows) if r["ts"] == 0]
        self.assertTrue(zero_indices)
        self.assertLess(max(non_zero_indices), min(zero_indices))

        # 若 threads 中某个 tid 被删除，story_stats 只计存活帖
        self.db.delete_thread(72)
        stats = linker.story_stats(self.db, story["id"])
        self.assertEqual(stats["threads"], 1)


if __name__ == "__main__":
    unittest.main()
