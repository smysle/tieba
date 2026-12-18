#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import hashlib
import http.client
import io
import json
import os
import socket
import sys
import threading
import unittest
import urllib.error
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gossip import tieba, util  # noqa: E402


class SignTest(unittest.TestCase):
    def test_sign_matches_formula(self):
        params = {"a": "1", "b": "2", "_client_type": "20"}
        expected = hashlib.md5(
            ("_client_type=20" + "a=1" + "b=2" + tieba.PC_SALT).encode()).hexdigest()
        self.assertEqual(tieba.sign_params(params), expected)

    def test_sign_is_order_independent(self):
        one = tieba.sign_params({"kw": "nba", "pn": "1"})
        two = tieba.sign_params({"pn": "1", "kw": "nba"})
        self.assertEqual(one, two)


class ParseHelpersTest(unittest.TestCase):
    def test_parse_tid(self):
        cases = {
            "11154226751": 11154226751,
            "https://tieba.baidu.com/p/11154226751": 11154226751,
            "https://tieba.baidu.com/p/11154226751?pn=2": 11154226751,
            "tid=11154226751": 11154226751,
            "": None,
            "nba": None,
        }
        for raw, expected in cases.items():
            self.assertEqual(util.parse_tid(raw), expected, raw)

    def test_content_text(self):
        content = [{"type": 0, "text": "hello "}, {"type": 3}, {"type": 2, "c": "[笑]"}]
        self.assertEqual(tieba._content_text(content), "hello [图片][笑]")

    def test_content_text_links_video_hashtag_and_string_types(self):
        content = [
            {"type": "0", "text": "看这个 "},
            {"type": 1, "text": "官网", "link": "https://example.com"},
            {"type": "1", "link": " https://fallback.example"},
            {"type": "5"},
            {"type": 18, "text": " #大瓜#"},
            {"type": "10"},
        ]
        self.assertEqual(
            tieba._content_text(content),
            "看这个 官网 https://fallback.example[视频] #大瓜#[语音]",
        )

    def test_clean_preserves_comparisons_and_strips_real_html(self):
        self.assertEqual(tieba._clean("a < b && c > d"), "a < b && c > d")
        self.assertEqual(
            tieba._clean("<b>标题</b><BR />第一行<br>第二行<span class='x'>尾</span>"),
            "标题\n第一行\n第二行尾",
        )

    def test_fmt_time_empty_and_east8(self):
        self.assertEqual(tieba.fmt_time(0), "")
        # 1970-01-01 00:00:00 UTC == 1970-01-01 08:00 East-8
        self.assertEqual(tieba.fmt_time(3600), "1970-01-01 09:00")


class StableHashTest(unittest.TestCase):
    def test_stable(self):
        self.assertEqual(util.stable_hash("abc", 4), util.stable_hash("abc", 4))
        self.assertLess(util.stable_hash("abc", 4), 4)


def _mk_page_payload(tid: int, floors, total_page: int = 1, title: str = "测试贴"):
    return {
        "error_code": 0,
        "thread": {
            "title": title,
            "author": {"id": 100, "name_show": "楼主"},
            "create_time": 1700000000,
            "reply_num": 50,
        },
        "forum": {"id": 9, "name": "测试吧"},
        "page": {"total_page": total_page},
        "user_list": [{"id": 100, "name_show": "楼主"}, {"id": 200, "name_show": "路人"}],
        "post_list": [
            {
                "id": 1000 + f,
                "floor": f,
                "author_id": 100 if f == 1 else 200,
                "content": [{"type": 0, "text": "楼层 %d" % f}],
                "time": 1700000000 + f * 60,
                "sub_post_number": 0,
            }
            for f in floors
        ],
    }


class TiebaClientPipelineTest(unittest.TestCase):
    def test_full_fetch_requires_consistent_main_pages(self):
        client = tieba.TiebaClient(delay=0)
        for method, page_method in ((client.fetch_thread_pb, "page_pb"), (client.fetch_thread, "page")):
            for total in (None, 0, -1, "异常", 1.5):
                with self.subTest(method=page_method, total=total):
                    first = _mk_page_payload(123, [1, 2], total_page=total)
                    with mock.patch.object(client, page_method, return_value=first):
                        result = method(123)
                    self.assertFalse(result["complete"])
                    self.assertEqual(result["total_pages"], 0)
                    self.assertEqual(len(result["floors"]), 2)

        first = _mk_page_payload(123, [1, 2], total_page=2)
        for numbers, page in (
            ([], {"total_page": 2}),
            ([1, 2], {"total_page": 2}),
            ([2, 3], {"total_page": 2}),
            ([3, 4], {}),
            ([3, 4], {"total_page": 3}),
            ([3, 4], {"total_page": 2, "current_page": 1}),
            ([3, 4], {"total_page": 2, "has_more": 1}),
        ):
            with self.subTest(numbers=numbers, page=page):
                last = _mk_page_payload(123, numbers)
                last["page"] = page
                last["first_floor"] = {"floor": 1, "id": 1001}
                with mock.patch.object(client, "page_pb", side_effect=[first, last]):
                    self.assertFalse(client.fetch_thread_pb(123)["complete"])

        first["page"]["page_size"] = 3
        with mock.patch.object(client, "page_pb", return_value=first):
            self.assertFalse(client.fetch_thread_pb(123)["complete"])
        first["page"] = {"total_page": 1, "total_count": 3}
        with mock.patch.object(client, "page_pb", return_value=first):
            self.assertFalse(client.fetch_thread_pb(123)["complete"])

    def test_user_posts_distinguishes_empty_list_and_missing_response(self):
        client = tieba.TiebaClient(delay=0)
        for raw in (b"", b"{}", b'{"post_list":null}'):
            with mock.patch.object(client, "_open", return_value=raw):
                with self.assertRaises(tieba.TiebaError):
                    client.user_posts(123)
        with mock.patch.object(client, "_open", return_value=b'{"post_list":[]}'):
            self.assertEqual(client.user_posts(123), {"hidden": False, "items": [], "notice": ""})

    def test_one_page_incremental_budget_still_advances(self):
        client = tieba.TiebaClient(delay=0)

        def page(tid, pn=1):
            return _mk_page_payload(tid, [[7, 6], [4, 3], [2, 1]][pn - 1], total_page=3)

        with mock.patch.object(client, "page", side_effect=page):
            gap = None
            numbers = []
            for _ in range(3):
                result = client.fetch_new(123, 1, max_pages=1, resume=gap)
                gap = result["gap"]
                numbers.extend(floor["floor"] for floor in result["floors"])
        self.assertIsNone(gap)
        self.assertEqual(sorted(numbers), [1, 2, 3, 4, 6, 7])
        self.assertEqual(result["last_floor"], 7)

    def test_descending_pages_ignore_overlap_with_supplementary_first_page(self):
        client = tieba.TiebaClient(delay=0)

        def page(tid, pn=1, r=1):
            if r == 2:
                return _mk_page_payload(tid, [1, 2, 3])
            return _mk_page_payload(tid, [5, 4] if pn == 1 else [3, 2], total_page=2)

        with mock.patch.object(client, "page", side_effect=page):
            result = client.fetch_thread(123)
        self.assertTrue(result["complete"])
        self.assertEqual([f["floor"] for f in result["floors"]], [1, 2, 3, 4, 5])

    def test_http_error_closed_on_security_failure_and_fallback(self):
        client = tieba.TiebaClient(delay=0)
        for code in (403, 412, 404):
            with self.subTest(code=code):
                stream = io.BytesIO(b"error")
                exc = urllib.error.HTTPError("https://tieba.baidu.com/", code, "失败", {}, stream)
                with mock.patch.object(util, "safe_urlopen", side_effect=exc):
                    with self.assertRaisesRegex(tieba.TiebaError, str(code)):
                        client._open("https://tieba.baidu.com/")
                    self.assertTrue(stream.closed)

        stream = io.BytesIO(b"error")
        exc = urllib.error.HTTPError("https://tieba.baidu.com/", 404, "失败", {}, stream)
        with mock.patch.object(client, "sync_tbs", return_value="test"), \
             mock.patch.object(util, "safe_urlopen", side_effect=[
                 (200, {}, json.dumps(_mk_page_payload(123, [3, 2])).encode()), exc,
             ]):
            result = client.fetch_thread(123)
        self.assertFalse(result["complete"])
        self.assertTrue(stream.closed)

    def test_fetch_thread_pb_complete_flag(self):
        client = tieba.TiebaClient(delay=0)

        def fake_page_pb(tid, pn=1, **_kwargs):
            return _mk_page_payload(tid, [pn * 2 - 1, pn * 2], total_page=4)

        with mock.patch.object(client, "page_pb", side_effect=fake_page_pb):
            partial = client.fetch_thread_pb(12345, max_pages=2)
            self.assertEqual(partial["pages"], 2)
            self.assertEqual(partial["total_pages"], 4)
            self.assertFalse(partial["complete"])

            full = client.fetch_thread_pb(12345, max_pages=10)
            self.assertEqual(full["pages"], 4)
            self.assertEqual(full["total_pages"], 4)
            self.assertTrue(full["complete"])

    def test_fetch_thread_pb_error_marks_incomplete(self):
        client = tieba.TiebaClient(delay=0)

        def fake_page_pb(tid, pn=1, **_kwargs):
            if pn == 2:
                raise tieba.TiebaError("第2页超时")
            return _mk_page_payload(tid, [1, 2], total_page=2)

        with mock.patch.object(client, "page_pb", side_effect=fake_page_pb):
            res = client.fetch_thread_pb(12345, max_pages=10)
            self.assertEqual(res["pages"], 1)
            self.assertFalse(res["complete"])

    def test_fetch_thread_pb_stop_event_marks_incomplete(self):
        stop = threading.Event()
        client = tieba.TiebaClient(delay=0, stop_event=stop)

        def fake_page_pb(tid, pn=1, **_kwargs):
            if pn == 1:
                stop.set()
            return _mk_page_payload(tid, [pn], total_page=3)

        with mock.patch.object(client, "page_pb", side_effect=fake_page_pb):
            res = client.fetch_thread_pb(12345, max_pages=10)
            self.assertEqual(res["pages"], 1)
            self.assertFalse(res["complete"])

    def test_fetch_new_include_first_does_not_abort_after_page_1(self):
        client = tieba.TiebaClient(delay=0)
        calls = []

        def fake_page(tid, pn=1, r=1):
            calls.append((pn, r))
            if r == 2:
                return _mk_page_payload(tid, [1, 2], total_page=5)
            if pn == 1:
                return _mk_page_payload(tid, [12, 11, 10], total_page=5)
            if pn == 2:
                return _mk_page_payload(tid, [9, 8, 7], total_page=5)
            if pn == 3:
                return _mk_page_payload(tid, [6, 5, 4], total_page=5)
            return _mk_page_payload(tid, [], total_page=5)

        with mock.patch.object(client, "page", side_effect=fake_page):
            res = client.fetch_new(12345, last_floor=5, max_pages=6, include_first=True)

        # Must fetch descending pages 1, 2, 3 BEFORE fetching r=2 page 1 for floor 1
        self.assertEqual(calls, [(1, 1), (2, 1), (3, 1), (1, 2)])
        self.assertEqual(res["pages"], 3)
        floor_nums = [f["floor"] for f in res["floors"]]
        self.assertIn(1, floor_nums)
        self.assertIn(7, floor_nums)
        self.assertIn(12, floor_nums)

    def test_floor_subs_and_forum_threads_retry_110001_on_same_page(self):
        client = tieba.TiebaClient(delay=0)
        tbs_counter = {"n": 0}
        seen_floor_pns = []
        seen_forum_tbs = []

        def fake_safe_urlopen(req, **_kwargs):
            url = req.full_url
            if "/c/s/pc/sync" in url:
                tbs_counter["n"] += 1
                body = json.dumps({"data": {"anti": {"tbs": "tbs_%d" % tbs_counter["n"]}}}).encode()
                return 200, {}, body
            form = dict(urllib.parse.parse_qsl(req.data.decode("utf-8")))
            if "/c/f/pb/floor" in url:
                seen_floor_pns.append((form["pn"], form["tbs"]))
                if len(seen_floor_pns) == 1:
                    return 200, {}, json.dumps({"error_code": "110001", "error_msg": "tbs expired"}).encode()
                body = json.dumps({
                    "error_code": 0,
                    "subpost_num": 1,
                    "subpost_list": [{
                        "id": 9001,
                        "author_id": 200,
                        "author": {"id": 200, "name_show": "路人"},
                        "content": [{"type": 0, "text": "楼中楼回复"}],
                        "time": 1700000100,
                    }],
                }).encode()
                return 200, {}, body
            if "/c/f/frs/page" in url:
                seen_forum_tbs.append(form["tbs"])
                if len(seen_forum_tbs) == 1:
                    return 200, {}, json.dumps({"error_code": 110001, "error_msg": "tbs expired"}).encode()
                body = json.dumps({
                    "error_code": 0,
                    "forum": {"name": "测试吧"},
                    "thread_list": [{"id": 555, "title": "新瓜", "reply_num": 12}],
                }).encode()
                return 200, {}, body
            raise AssertionError("unexpected url: " + url)

        with mock.patch.object(util, "safe_urlopen", side_effect=fake_safe_urlopen):
            subs = client.floor_subs(12345, pid=888, parent_floor=2, max_pages=3)
            self.assertEqual(len(subs), 1)
            self.assertEqual(subs[0]["sub_id"], 9001)
            # Retried the exact same pn="1" with refreshed tbs_2
            self.assertEqual(seen_floor_pns, [("1", "tbs_1"), ("1", "tbs_2")])

            forum = client.forum_threads("测试吧")
            self.assertEqual(forum["forum"], "测试吧")
            self.assertEqual(len(forum["threads"]), 1)
            self.assertEqual(seen_forum_tbs, ["tbs_2", "tbs_3"])

    def test_hydrate_subs_skips_complete_and_deduplicates(self):
        client = tieba.TiebaClient(delay=0)
        floors = [
            {"floor": 2, "sub_id": 0, "pid": 20, "sub_count": 1},
            {"floor": 2, "sub_id": 201, "pid": 20, "content": "已有"},
            {"floor": 3, "sub_id": 0, "pid": 30, "sub_count": 2},
            {"floor": 3, "sub_id": 301, "pid": 30, "content": "已有1"},
        ]
        fetched = []

        def fake_floor_subs(tid, pid, parent_floor, op_id=0):
            fetched.append((pid, parent_floor))
            return [
                {"floor": 3, "sub_id": 301, "pid": 30, "content": "已有1"},
                {"floor": 3, "sub_id": 302, "pid": 30, "content": "新补2"},
            ]

        with mock.patch.object(client, "floor_subs", side_effect=fake_floor_subs):
            done = client.hydrate_subs(12345, floors, op_id=1, max_pids=10)

        self.assertEqual(done, 1)
        self.assertEqual(fetched, [(30, 3)])
        sub_ids = [f["sub_id"] for f in floors if f["floor"] == 3 and f["sub_id"]]
        self.assertEqual(sub_ids, [301, 302])

    def test_socket_timeout_and_http_exception_wrapped_and_scrubbed(self):
        secret_cookie = "BDUSS=SUPERSECRETCOOKIE123456"
        client = tieba.TiebaClient(cookie=secret_cookie + "\r\nX-Inject: 1", delay=0)
        self.assertNotIn("\r", client.cookie)
        self.assertNotIn("\n", client.cookie)

        with mock.patch.object(util, "safe_urlopen", side_effect=socket.timeout("timed out")):
            with self.assertRaises(tieba.TiebaError) as ctx:
                client.sync_tbs(force=True)
            self.assertIn("超时", str(ctx.exception))

        with mock.patch.object(
            util, "safe_urlopen",
            side_effect=http.client.RemoteDisconnected("closed " + secret_cookie),
        ):
            with self.assertRaises(tieba.TiebaError) as ctx:
                client.sync_tbs(force=True)
            self.assertNotIn("SUPERSECRETCOOKIE123456", str(ctx.exception))

    def test_hot_topics_no_double_unescape(self):
        client = tieba.TiebaClient(delay=0)
        html = (
            '<a href="/hottopic?topic_id=42" class="topic-text">'
            'A &amp; B &amp;lt;tag&amp;gt;</a>'
            '<span class="topic-num">123万</span>'
            '<p class="topic-top-item-desc">说明 &amp; 详情</p>'
        ).encode("utf-8")
        with mock.patch.object(util, "safe_urlopen", return_value=(200, {}, html)):
            topics = client.hot_topics(limit=5)
        self.assertEqual(len(topics), 1)
        self.assertEqual(topics[0]["title"], "A & B &lt;tag&gt;")
        self.assertEqual(topics[0]["desc"], "说明 & 详情")


if __name__ == "__main__":
    unittest.main()
