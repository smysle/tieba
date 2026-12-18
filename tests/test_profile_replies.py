"""查档身份、分栏、回复标识和上游错误流的离线回归。"""
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from toolbox import ProfileError, profile  # noqa: E402
from gossip import db as db_mod  # noqa: E402


class ProfileIdentityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = db_mod.Db(str(Path(tmp.name) / "identity.db"))
        self.addCleanup(self.db.close)
        self.service = profile.ProfileService(db=self.db, min_interval=0)
        offline = mock.patch.object(profile.util, "safe_urlopen", side_effect=AssertionError("意外联网"))
        self.open = offline.start()
        self.addCleanup(offline.stop)

    def assert_lookup_failure(self, query, kind, status, code):
        with self.assertRaises(ProfileError) as caught:
            self.service.lookup(query, kind)
        self.assertEqual((caught.exception.status_code, caught.exception.code), (status, code))
        self.assertEqual(self.db.recent_profile_lookups(), [])
        self.assertFalse(self.service._cache._data)

    def test_auto_prefers_tieba_mapping_despite_same_value_uid_history_and_cache(self):
        def details(uid, cookie):
            return {"user": {"id": uid, "name": "甲" if uid == "67890" else "乙"}}

        mapping = {"user": {"id": 67890, "tieba_uid": "12345"}}
        with mock.patch.object(self.service, "_tieba_client_post", return_value=mapping) as resolve, \
             mock.patch.object(self.service, "_fetch_tieba_profile_by_uid", side_effect=details):
            self.assertEqual(self.service.lookup("12345", "uid")["username"], "乙")
            self.assertEqual(self.db.count_profile_snapshots("tieba", "12345"), 1)
            result = self.service.lookup("12345", "auto")
            self.assertEqual((result["uid"], result["tieba_uid"], result["username"]),
                             ("67890", "12345", "甲"))
            self.assertEqual(self.service.lookup("贴吧号：12345")["uid"], "67890")
            resolve.assert_called_once()
            self.assertEqual(self.db.count_profile_snapshots("tieba", "67890"), 1)

    def test_busy_blocked_and_malformed_mapping_never_try_same_numeric_uid(self):
        cases = [
            ({"error_code": "50001", "error_msg": "busy"}, 502, "upstream_error"),
            ({"error_code": 1, "error_msg": "接口不存在"}, 502, "upstream_error"),
            ({"error_code": 1130032}, 404, "blocked"),
            ({"error_code": "bad", "user": {"id": 12345}}, 502, "invalid_response"),
            ({"error_code": 0, "user": {}}, 502, "invalid_response"),
            ({"user": {"id": 0, "name": "未知"}}, 502, "invalid_response"),
            ({"user": {"id": 76543, "tieba_uid": 99999}}, 502, "identity_mismatch"),
        ]
        with mock.patch.object(self.service, "_tieba_client_post") as mapping, \
             mock.patch.object(self.service, "_fetch_tieba_profile_by_uid") as detail:
            for response, status, code in cases:
                with self.subTest(response=response):
                    mapping.return_value = response
                    self.assert_lookup_failure("12345", "auto", status, code)
            detail.assert_not_called()

    def test_http_404_is_not_a_negative_user_mapping(self):
        stream = io.BytesIO(b"missing")
        self.open.side_effect = urllib.error.HTTPError("https://example.com", 404, "missing", {}, stream)
        self.assert_lookup_failure("12345", "auto", 404, "not_found")
        self.open.assert_called_once()
        self.assertTrue(stream.closed)

    def test_only_confirmed_absence_allows_auto_fallback(self):
        with mock.patch.object(self.service, "_tieba_client_post") as mapping, \
             mock.patch.object(self.service, "_fetch_tieba_profile_by_uid") as detail:
            mapping.return_value = {"error_code": 1, "error_msg": "用户不存在"}
            self.assert_lookup_failure("12345", "tieba_uid", 404, "not_found")
            detail.assert_not_called()
            detail.return_value = {"user": {"id": 76543}}
            self.assert_lookup_failure("12345", "auto", 502, "identity_mismatch")
            detail.return_value = {"user": {"id": 12345, "tieba_uid": 76543}}
            profile_data = self.service.lookup("12345")
            self.assertEqual((profile_data["uid"], profile_data["id_type"]), ("12345", "uid"))

    def test_portrait_only_mapping_requires_confirmation_without_second_fallback(self):
        mapping = {"user": {"portrait": "token1", "tieba_uid": 12345}}
        with mock.patch.object(self.service, "_tieba_client_post", return_value=mapping), \
             mock.patch.object(self.service, "_fetch_tieba_profile_by_portrait") as portrait, \
             mock.patch.object(self.service, "_fetch_tieba_profile_by_uid") as detail:
            portrait.return_value = {"error_code": 50001, "error_msg": "busy"}
            self.assert_lookup_failure("12345", "auto", 502, "upstream_error")
            portrait.return_value = {"error_code": 1, "error_msg": "not found"}
            self.assert_lookup_failure("12345", "auto", 404, "not_found")
            portrait.return_value = {"user": {"id": 76543, "portrait": "token2"}}
            self.assert_lookup_failure("12345", "auto", 502, "identity_mismatch")
            portrait.return_value = {"user": {"id": 76543, "portrait": "token1?t=1700000000"}}
            self.assertEqual(self.service.lookup("12345")["uid"], "76543")
            detail.assert_not_called()

    def test_optional_detail_failure_keeps_confirmed_mapping(self):
        mapping = {"user": {"id": 76543, "tieba_uid": 12345}}
        with mock.patch.object(self.service, "_tieba_client_post", return_value=mapping), \
             mock.patch.object(self.service, "_fetch_tieba_profile_by_uid") as detail:
            detail.return_value = {"error_code": 50001, "error_msg": "busy"}
            self.assert_lookup_failure("76543", "uid", 502, "upstream_error")
            profile_data = self.service.lookup("12345")
            self.assertEqual(profile_data["uid"], "76543")
            self.assertIn("50001", profile_data["extra"]["enrichment_notice"])
            self.assertEqual(self.db.count_profile_snapshots("tieba", "12345"), 0)

    def test_mapping_or_input_conflicts_stop_before_caching_and_can_retry(self):
        mapping = {"user": {"id": 76543, "tieba_uid": "12345"}}
        with mock.patch.object(self.service, "_tieba_client_post", return_value=mapping), \
             mock.patch.object(self.service, "_fetch_tieba_profile_by_uid") as detail:
            detail.return_value = {"user": {"id": 11111, "portrait": "wrong1?t=1700000000"}}
            for kind in ("auto", "tieba_uid", "uid"):
                self.assert_lookup_failure("12345", kind, 502, "identity_mismatch")
            self.assertEqual(self.service._get_portrait_ts("wrong1"), "")
            detail.return_value = {"user": {"id": 76543, "tieba_uid": 77777}}
            self.assert_lookup_failure("12345", "auto", 502, "identity_mismatch")
            detail.return_value = {"user": {"id": "76543", "tieba_uid": 12345}}
            self.assertEqual(self.service.lookup("12345")["uid"], "76543")
            self.assertEqual(self.db.count_profile_snapshots("tieba", "76543"), 1)
            self.assertEqual(self.db.count_profile_snapshots("tieba", "11111"), 0)

    def test_conflicting_username_and_portrait_enrichment_are_rejected(self):
        svc = self.service
        with mock.patch.object(svc, "_tieba_panel_get") as panel, \
             mock.patch.object(svc, "_fetch_tieba_profile_by_portrait") as portrait, \
             mock.patch.object(svc, "_fetch_tieba_profile_by_uid") as detail:
            panel.return_value = {"data": {"id": 76543, "name": "乙"}}
            self.assert_lookup_failure("甲", "username", 502, "identity_mismatch")
            detail.assert_not_called()
            detail.return_value = {"user": {"id": 11111}}
            panel.return_value = {"data": {"id": 76543, "name": "甲"}}
            self.assert_lookup_failure("甲", "username", 502, "identity_mismatch")
            panel.return_value = {"data": {"portrait": "token1", "name": "甲"}}
            portrait.return_value = {"user": {"id": 76543, "portrait": "token1?t=1700000000"}}
            self.assert_lookup_failure("甲", "auto", 502, "identity_mismatch")
            home = "https://tieba.baidu.com/home/main?id=token1"
            self.assert_lookup_failure(home, "auto", 502, "identity_mismatch")
            portrait.return_value = {"user": {"id": 76543, "portrait": "token2"}}
            self.assert_lookup_failure(home, "auto", 502, "identity_mismatch")


class ProfileRepliesTest(unittest.TestCase):
    def setUp(self):
        self.service = profile.ProfileService(cache_ttl=0, min_interval=0)

    def test_mixed_entries_and_wrapped_reply_ids(self):
        payload = {
            "post_list": [
                {"is_thread": 1, "thread_id": 11, "post_id": 101, "content": "主题正文"},
                {"is_thread": "0", "thread_id": 12, "post_id": 102, "content": [
                    {"post_content": "回复甲"},
                    {"post_content": "回复乙", "post_id": "0"},
                    {"post_content": "回复丙", "post_id": "12345678901234567"},
                ]},
                {"is_thread": False, "thread_id": 13, "post_id": 103,
                 "content": [{"post_content": "回复 张三：单条", "post_type": 1}]},
                {"is_thread": "true", "thread_id": 14, "post_id": 104, "content": "主题二"},
                {"thread_id": 15, "post_id": 105, "content": "兼容旧响应"},
            ],
            "has_more": 1,
        }
        response = (200, {}, json.dumps(payload).encode())
        with mock.patch.object(profile.util, "safe_urlopen", return_value=response):
            replies = self.service.get_posts("777", "reply")
            threads = self.service.get_posts("777", "thread")

        self.assertTrue(replies["has_more"])
        self.assertEqual(
            [(item["post_id"], item["excerpt"]) for item in replies["items"]],
            [("", "回复甲"), ("", "回复乙"), ("12345678901234567", "回复丙"),
             ("103", "单条"), ("105", "兼容旧响应")],
        )
        self.assertEqual(replies["items"][3]["reply_to"], "张三")
        self.assertEqual([item["post_id"] for item in threads["items"]], ["101", "104", "105"])

    def test_hidden_fallback_scans_threads_only(self):
        responses = [
            {"hide_post": 1},
            {"post_list": [{"is_thread": 0, "thread_id": 11}, {"is_thread": 1, "thread_id": 12}]},
        ]
        with mock.patch.object(self.service, "_tieba_userpost_proto", side_effect=responses), \
             mock.patch.object(self.service, "_fetch_page_pc_thread", return_value={}) as fetch:
            self.assertTrue(self.service.get_posts("777", "reply")["hidden"])
        self.assertEqual([call.args[0] for call in fetch.call_args_list], [12])

    def test_http_errors_close_before_propagation(self):
        for code, status, error in (
            (403, 503, "rate_limited"), (412, 503, "rate_limited"),
            (404, 404, "not_found"), (502, 502, "upstream_http_error"),
        ):
            with self.subTest(code=code):
                stream = io.BytesIO(b"upstream")
                failure = urllib.error.HTTPError("https://example.com", code, "error", {}, stream)
                with mock.patch.object(profile.util, "safe_urlopen", side_effect=failure):
                    with self.assertRaises(ProfileError) as caught:
                        self.service.get_posts("777", "reply")
                self.assertTrue(stream.closed)
                self.assertEqual(caught.exception.status_code, status)
                self.assertEqual(caught.exception.code, error)

    def test_avatar_fallback_closes_first_response_before_retry(self):
        stream = io.BytesIO(b"missing")
        image = b"\x89PNG\r\n\x1a\n"

        def fake_open(request, **kwargs):
            if "/portraitl/" in request.full_url:
                raise urllib.error.HTTPError(request.full_url, 404, "missing", {}, stream)
            self.assertTrue(stream.closed)
            return 200, {}, image

        with mock.patch.object(profile.util, "safe_urlopen", side_effect=fake_open):
            self.assertEqual(self.service.fetch_avatar("portrait123"), (image, "image/png"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
