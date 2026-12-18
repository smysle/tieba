"""查档和拼图并发回归。用事件控制模拟响应顺序，按实际调用次数验收。"""
import sys
import threading
import time
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from toolbox import ProfileError, profile, workshop  # noqa: E402


PNG = b"\x89PNG\r\n\x1a\n"


class ProfileConcurrencyTest(unittest.TestCase):
    def setUp(self):
        offline = mock.patch.object(profile.util, "safe_urlopen", side_effect=AssertionError("意外联网"))
        self.open = offline.start()
        self.addCleanup(offline.stop)
        self.release = threading.Event()
        self.service = profile.ProfileService(min_interval=0)

    def wait_for_followers(self, count):
        deadline = time.monotonic() + 3
        requests = self.service._requests
        while time.monotonic() < deadline:
            with requests._lock:
                if len(requests._waiting) == count:
                    return
            time.sleep(0.001)
        self.fail("等待者未达到预期人数 %d" % count)

    def overlap(self, calls, followers):
        with ThreadPoolExecutor(max_workers=len(calls)) as pool:
            pending = [pool.submit(call) for call in calls]
            try:
                self.wait_for_followers(followers)
            finally:
                self.release.set()
            return [item.result(timeout=3) for item in pending]

    def test_lookup_equivalent_inputs_one_snapshot_and_independent_results(self):
        db = mock.Mock()
        db.count_profile_snapshots.return_value = 1
        self.service = profile.ProfileService(db=db, cache_ttl=0, min_interval=0)

        def lookup(name, cookie):
            self.assertTrue(self.release.wait(4))
            return {"uid": "21", "platform": "tieba", "username": name, "stats": {"posts": 5}}

        self.service._lookup_username = mock.Mock(side_effect=lookup)
        calls = [
            partial(self.service.lookup, " 同名 ", "auto"),
            partial(self.service.lookup, "同名", "username"),
            partial(self.service.lookup, "https://tieba.baidu.com/home/main?un=%E5%90%8C%E5%90%8D"),
        ] * 2
        results = self.overlap(calls, followers=5)
        self.service._lookup_username.assert_called_once_with("同名", "")
        db.record_profile_snapshot.assert_called_once()
        results[0]["stats"]["posts"] = 100
        self.assertEqual(results[1]["stats"]["posts"], 5)
        self.assertTrue(all(r["history_count"] == 1 for r in results))
        self.service.lookup("同名")
        self.assertEqual(self.service._lookup_username.call_count, 2)

    def test_cookie_query_kind_and_effective_paging_are_isolated(self):
        session = threading.local()
        self.service = profile.ProfileService(get_cookie=lambda: session.cookie, min_interval=0)
        seen = []

        def fetch(key):
            seen.append(key)
            self.assertTrue(self.release.wait(4))
            return {"post_list": [{"thread_id": 1, "content": key[1]}],
                    "forum_list": [{"id": 2, "name": key[1]}], "username": key[1]}

        def posts(uid, is_thread, pn, rn, cookie, **kwargs):
            return fetch(("thread" if is_thread else "reply", cookie, uid, pn, rn))

        def forums(endpoint, params, cookie):
            return fetch(("forum", cookie, int(params["friend_uid"]),
                          int(params["page_no"]), int(params["page_size"])))

        def call(cookie, action):
            session.cookie = cookie
            return action()

        svc = self.service
        svc._tieba_userpost_proto = posts
        svc._tieba_pc_post = forums
        svc._lookup_username = lambda name, cookie: fetch(("lookup", cookie, name))
        actions = [
            partial(svc.get_posts, "7", "thread", 0, 90),
            partial(svc.get_posts, "7", " THREAD ", 1, 30),
            partial(svc.get_posts, "7", "reply", 1, 30),
            partial(svc.get_posts, "7", "thread", 2, 30),
            partial(svc.get_posts, "7", "thread", 1, 15),
            partial(svc.get_forums, "7", 0, 101),
            partial(svc.get_forums, "7", 1, 100),
            partial(svc.get_forums, "7", 2, 100),
            partial(svc.get_forums, "7", 1, 30),
            partial(svc.lookup, "同名"),
        ]
        cookies = ["session=a", "session=b"]
        out = self.overlap([partial(call, c, a) for c in cookies for a in actions], followers=4)
        self.assertEqual(len(seen), 16)
        self.assertEqual(len(set(seen)), 16)
        for index, result in enumerate(out):
            expected = cookies[index // len(actions)]
            if "items" in result:
                item = result["items"][0]
                self.assertEqual(item.get("excerpt") or item.get("name"), expected)
            else:
                self.assertEqual(result["username"], expected)
        out[0]["items"].clear()
        self.assertTrue(out[1]["items"])
        self.assertTrue(call(cookies[0], actions[0])["items"])
        self.assertEqual(len(seen), 16)

    def test_failed_wave_not_cached_and_retry_succeeds(self):
        def fetch(*args):
            self.assertTrue(self.release.wait(4))
            raise ProfileError("上游繁忙", status_code=503, code="rate_limited")

        def call():
            with self.assertRaises(ProfileError) as caught:
                self.service.get_forums("31")
            return caught.exception

        with mock.patch.object(self.service, "_tieba_pc_post", side_effect=fetch) as request:
            errors = self.overlap([call] * 8, followers=7)
            self.assertEqual(request.call_count, 1)
            self.assertEqual(len({id(e) for e in errors}), 8)
            for error in errors:
                self.assertEqual((error.message, error.status_code, error.code),
                                 ("上游繁忙", 503, "rate_limited"))
            request.side_effect = None
            request.return_value = {"forum_list": [{"name": "恢复"}]}
            self.assertEqual(self.service.get_forums("31")["items"][0]["name"], "恢复")
            self.service.get_forums("31")
            self.assertEqual(request.call_count, 2)

    def test_shared_wrong_uid_never_reaches_snapshot_or_cache(self):
        db = mock.Mock()
        db.count_profile_snapshots.return_value = 1
        self.service = profile.ProfileService(db=db, min_interval=0)
        calls = Counter()

        def upstream(req, **kwargs):
            if "getUserByTiebaUid" in req.full_url:
                calls["映射"] += 1
                return {"user": {"id": 76543, "tieba_uid": 12345}}
            self.assertIn(b"uid=76543", req.data)
            calls["资料"] += 1
            self.assertTrue(self.release.wait(4))
            return {"user": {"id": 11111 if calls["资料"] == 1 else 76543}}

        def lookup(query, kind):
            with self.assertRaises(ProfileError) as caught:
                self.service.lookup(query, kind)
            return caught.exception.status_code, caught.exception.code

        with mock.patch.object(self.service, "_open_json", side_effect=upstream):
            wave = [partial(lookup, "12345", "auto"), partial(lookup, "76543", "uid")] * 4
            self.assertEqual(self.overlap(wave, followers=7), [(502, "identity_mismatch")] * 8)
            self.assertEqual(calls, {"映射": 1, "资料": 1})
            db.record_profile_snapshot.assert_not_called()
            self.assertFalse(self.service._cache._data)
            self.assertFalse(self.service._requests._pending)
            self.assertEqual(self.service.lookup("12345")["uid"], "76543")
            self.assertEqual(calls, {"映射": 2, "资料": 2})
            db.record_profile_snapshot.assert_called_once()

    def test_timeout_does_not_cancel_leader_or_start_another_download(self):
        started = threading.Event()

        def download(*args, **kwargs):
            started.set()
            self.assertTrue(self.release.wait(4))
            return PNG

        svc = self.service
        with mock.patch.object(svc, "_open_bytes", side_effect=download) as request, \
             ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(svc.fetch_avatar, "avatar1")
            try:
                self.assertTrue(started.wait(2))
                with mock.patch.object(profile, "SHARED_REQUEST_TIMEOUT", 0.02), \
                     self.assertRaises(ProfileError) as caught:
                    svc.fetch_avatar("avatar1")
                self.assertEqual((caught.exception.code, caught.exception.status_code), ("timeout", 504))
                self.assertFalse(svc._requests._waiting)
            finally:
                self.release.set()
            self.assertEqual(first.result(timeout=3), (PNG, "image/png"))
            self.assertEqual(svc.fetch_avatar("avatar1"), (PNG, "image/png"))
            request.assert_called_once()

    def test_recursive_and_cross_thread_waits_stop_before_timeout(self):
        svc = self.service
        barrier = threading.Barrier(2, timeout=2)

        def lookup(name, cookie):
            if name == "重入":
                return svc.lookup(name)
            barrier.wait()
            return svc.lookup("乙" if name == "甲" else "甲")

        def call(name):
            with self.assertRaises(ProfileError) as caught:
                svc.lookup(name)
            return caught.exception.code

        with mock.patch.object(svc, "_lookup_username", side_effect=lookup), \
             mock.patch.object(profile, "SHARED_REQUEST_TIMEOUT", 1), \
             ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(call("重入"), "request_cycle")
            self.assertEqual(list(pool.map(call, ("甲", "乙"))), ["request_cycle", "request_cycle"])
        self.assertFalse(svc._requests._pending)
        self.assertFalse(svc._requests._waiting)

    def test_duplicate_collages_keep_order_and_capture_one_cookie_per_batch(self):
        read_cookie = mock.Mock(return_value="session=a")
        self.service = profile.ProfileService(get_cookie=read_cookie, min_interval=0)
        seen = []

        def lookup(name, cookie):
            seen.append((name, cookie))
            self.assertTrue(self.release.wait(4))
            if name == "失败":
                raise ProfileError("未找到", status_code=404)
            return {"username": name}

        self.service._lookup_username = lookup
        first, second = self.overlap([
            partial(workshop.resolve_collage_batch, self.service, ["乙", "甲，乙", "失败", "失败"]),
            partial(workshop.resolve_collage_batch, self.service, "甲 失败 乙 甲"),
        ], followers=3)
        self.assertEqual(read_cookie.call_count, 2)
        self.assertCountEqual(seen, [(name, "session=a") for name in ("甲", "乙", "失败")])
        self.assertEqual([item["username"] for item in first["items"]], ["乙", "甲"])
        self.assertEqual([item["username"] for item in second["items"]], ["甲", "乙"])
        for result in (first, second):
            self.assertEqual(result["errors"], [{"name": "失败", "error": "未找到"}])
            self.assertEqual((result["total_requested"], result["truncated"]), (3, 0))

    def test_legacy_collage_lookup_only_resolves_each_name_once(self):
        service = mock.Mock()
        service.lookup.side_effect = lambda name, kind: {"username": name}
        result = workshop.resolve_collage_batch(service, "乙 甲 乙 甲 丙", max_items=2)
        self.assertEqual(result["items"], [{"username": "乙"}, {"username": "甲"}])
        self.assertEqual((result["total_requested"], result["truncated"]), (3, 1))
        service.lookup.assert_has_calls([mock.call("乙", "username"), mock.call("甲", "username")],
                                        any_order=True)
        self.assertEqual(service.lookup.call_count, 2)

    def test_username_enrichment_and_uid_share_only_identical_client_request(self):
        def open_json(*args, **kwargs):
            self.assertTrue(self.release.wait(4))
            return {"user": {"id": 7, "name": "用户"}}

        svc = self.service
        svc._tieba_panel_get = mock.Mock(return_value={"data": {"name": "用户", "id": 7}})
        with mock.patch.object(svc, "_open_json", side_effect=open_json) as request:
            user, uid = self.overlap([
                partial(svc.lookup, "用户", "username"), partial(svc.lookup, "7", "uid"),
            ], followers=1)
        request.assert_called_once()
        self.assertEqual((user["id_type"], user["query"]), ("username", "用户"))
        self.assertEqual((uid["id_type"], uid["query"]), ("uid", "7"))

    def test_cold_netease_avatar_shares_profile_without_recording_extra_history(self):
        db = mock.Mock()
        db.count_profile_snapshots.return_value = 1
        self.service = profile.ProfileService(db=db, min_interval=0)
        svc = self.service

        def detail(*args, **kwargs):
            self.assertTrue(self.release.wait(4))
            return {"code": 200, "profile": {"userId": 7, "avatarUrl": "https://p1.music.126.net/a"}}

        with mock.patch.object(svc, "_open_json", side_effect=detail) as request, \
             mock.patch.object(svc, "_open_bytes", return_value=PNG) as image:
            calls = [partial(svc.fetch_netease_avatar, "7")] * 4
            calls += [partial(svc.lookup, "7", "netease_id")] * 4
            results = self.overlap(calls, followers=7)
            request.assert_called_once()
            image.assert_called_once()
            db.record_profile_snapshot.assert_called_once()
            self.assertEqual(results[:4], [(PNG, "image/png")] * 4)
            self.assertTrue(all(r["history_count"] == 1 for r in results[4:]))

    def test_lookup_during_netease_image_download_reuses_prefetched_detail(self):
        db = mock.Mock()
        db.count_profile_snapshots.return_value = 1
        svc = profile.ProfileService(db=db, min_interval=0)
        started = threading.Event()

        def download(*args, **kwargs):
            started.set()
            self.assertTrue(self.release.wait(4))
            return PNG

        data = {"code": 200, "profile": {"userId": 7, "avatarUrl": "https://p1.music.126.net/a"}}
        with mock.patch.object(svc, "_open_json", return_value=data) as request, \
             mock.patch.object(svc, "_open_bytes", side_effect=download), \
             ThreadPoolExecutor(max_workers=1) as pool:
            avatar = pool.submit(svc.fetch_netease_avatar, "7")
            try:
                self.assertTrue(started.wait(2))
                db.record_profile_snapshot.assert_not_called()
                self.assertEqual(svc.lookup("7", "netease_id")["history_count"], 1)
                db.record_profile_snapshot.assert_called_once()
                request.assert_called_once()
            finally:
                self.release.set()
            self.assertEqual(avatar.result(timeout=2), (PNG, "image/png"))

    def test_old_avatar_download_and_metadata_cannot_replace_new_version(self):
        svc = self.service
        for platform in ("tieba", "netease"):
            started = threading.Event()
            release = threading.Event()
            old_url = "https://p1.music.126.net/old"
            new_url = "https://p1.music.126.net/new"
            if platform == "tieba":
                svc._remember_portrait_ts("token1?t=1700000001")
                fetch = partial(svc.fetch_avatar, "token1")
            else:
                svc._remember_netease_avatar("7", old_url, requested_at=1)
                fetch = partial(svc.fetch_netease_avatar, "7")

            def download(*args, **kwargs):
                if not started.is_set():
                    started.set()
                    self.assertTrue(release.wait(4))
                    return PNG + b"old"
                return PNG + b"new"

            with self.subTest(platform=platform), ThreadPoolExecutor(max_workers=2) as pool, \
                 mock.patch.object(svc, "_open_bytes", side_effect=download) as request:
                first = pool.submit(fetch)
                try:
                    self.assertTrue(started.wait(2))
                    if platform == "tieba":
                        svc._remember_portrait_ts("token1?t=1700000002")
                    else:
                        svc._remember_netease_avatar("7", new_url, requested_at=2)
                    self.assertEqual(pool.submit(fetch).result(timeout=2)[0], PNG + b"new")
                finally:
                    release.set()
                self.assertEqual(first.result(timeout=2)[0], PNG + b"old")
                if platform == "tieba":
                    stale = svc._normalize_tieba_profile(
                        query="甲", id_type="username", profile_user={"portrait": "token1?t=1700000001"})
                    self.assertTrue(stale["avatar_url"].endswith("&v=1700000002"))
                    svc.db = mock.Mock()
                    svc.db.recent_profile_lookups.return_value = [{"portrait": "token1?t=1700000001"}]
                    self.assertTrue(svc.recent_lookups()[0]["avatar_url"].endswith("&v=1700000002"))
                else:
                    svc._remember_netease_avatar("7", old_url, requested_at=1)
                    self.assertEqual(svc._get_netease_avatar_url("7"), new_url)
                self.assertEqual(fetch()[0], PNG + b"new")
                self.assertEqual(request.call_count, 2)

    def test_one_throttle_per_actual_avatar_request(self):
        def respond(req, **kwargs):
            self.assertTrue(self.release.wait(4))
            self.assertIsNone(req.get_header("Cookie"))
            return 200, {}, PNG

        self.open.side_effect = respond
        with mock.patch.object(self.service, "_throttle") as throttle:
            fetch = partial(self.service.fetch_avatar, "avatar1")
            self.assertEqual(self.overlap([fetch] * 8, followers=7), [(PNG, "image/png")] * 8)
            self.assertEqual(fetch(), (PNG, "image/png"))
            self.open.assert_called_once()
            throttle.assert_called_once_with("himg.bdimg.com")

    def test_hidden_reply_and_direct_thread_page_share_identical_fetch(self):
        count = Counter()

        def posts(uid, is_thread, pn, rn, cookie, **kwargs):
            count[(is_thread, pn, rn)] += 1
            if not is_thread:
                return {"hide_post": 1}
            self.assertTrue(self.release.wait(4))
            return {"post_list": [{"thread_id": 55, "is_thread": 1, "title": "主题"}]}

        self.service._tieba_userpost_proto = posts
        with mock.patch.object(self.service, "_fetch_page_pc_thread", return_value={}) as page:
            direct, fallback = self.overlap([
                partial(self.service.get_posts, "7", "thread", 1, 5),
                partial(self.service.get_posts, "7", "reply", 1, 10),
            ], followers=1)
            self.assertEqual(direct["items"][0]["title"], "主题")
            self.assertTrue(fallback["hidden"])
            self.assertEqual(count, {(True, 1, 5): 1, (False, 1, 10): 1})
            page.assert_called_once()


if __name__ == "__main__":
    unittest.main()
