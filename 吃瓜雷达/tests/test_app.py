#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import base64
import http.client
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module  # noqa: E402


FLOORS = [
    {"floor": 1, "sub_id": 0, "user_id": 1, "user": "蛋芽",
     "content": "直播面基，他说自己是投行的。", "ts": 1793500000, "is_op": True},
    {"floor": 2, "sub_id": 0, "user_id": 2, "user": "路人A",
     "content": "笑死，投行男不会这么说话", "ts": 1793500300, "likes": 2},
    {"floor": 3, "sub_id": 0, "user_id": 3, "user": "对线B",
     "content": "凭什么说人家假？你自己不也背高仿", "ts": 1793500600},
    {"floor": 4, "sub_id": 0, "user_id": 1, "user": "蛋芽",
     "content": "我报警了，做了笔录。", "ts": 1793501000, "is_op": True},
]

# 最小合法 1x1 PNG 字节
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._prev_handler_app = app_module.Handler.app
        cls.tmp = tempfile.TemporaryDirectory()
        cls.app = app_module.App(
            os.path.join(cls.tmp.name, "api.db"),
            enable_monitor=False,
            auth_token="",
        )
        cls.app.db.upsert_thread({"tid": 7, "title": "测试面基贴", "author": "蛋芽",
                                  "author_id": 1, "forum": "憨批", "reply_num": 4})
        cls.app.db.upsert_floors(7, FLOORS)
        cls.app.db.refresh_thread_counts(7)
        app_module.Handler.app = cls.app
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app_module.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.app.shutdown()
        app_module.Handler.app = cls._prev_handler_app
        cls.tmp.cleanup()

    def call(self, path, method="GET", payload=None, headers=None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req_headers = {"Content-Type": "application/json"}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path),
            data=data,
            method=method,
            headers=req_headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            exc.close()
            raise

    def raw_request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            raw = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, hdrs, raw
        finally:
            conn.close()

    # -------------------------------------------------------- 基础功能（9 项）
    def test_index(self):
        status, body = self.call("/")
        self.assertEqual(status, 200)
        self.assertIn("瓜田雷达", body)
        self.assertIn('sandbox="allow-scripts allow-downloads allow-modals allow-popups"', body)

    def test_state(self):
        status, body = self.call("/api/state")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertTrue(data["ok"])
        tids = [t["tid"] for t in data["threads"]]
        self.assertIn(7, tids)
        t7 = next(t for t in data["threads"] if t["tid"] == 7)
        self.assertEqual(t7["title"], "测试面基贴")
        self.assertFalse(data["monitor"]["running"])

    def test_thread_detail(self):
        status, body = self.call("/api/threads/7?mode=op")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(len(data["floors"]), 2)
        self.assertEqual(data["stats"]["floors"], 4)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.call("/api/threads/999")
        self.assertEqual(ctx.exception.code, 404)

    def test_star(self):
        status, body = self.call("/api/floors/7/2/star", "POST", {"starred": True})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])
        status, body = self.call("/api/threads/7?mode=starred")
        self.assertEqual(len(json.loads(body)["floors"]), 1)
        # 复原，避免影响其他用例
        self.call("/api/floors/7/2/star", "POST", {"starred": False})

    def test_summarize_job_and_report(self):
        status, body = self.call("/api/summarize", "POST",
                                 {"tid": 7, "mode": "daily", "provider": "local"})
        self.assertEqual(status, 200)
        job_id = json.loads(body)["job_id"]
        job = None
        for _ in range(60):
            _, body = self.call("/api/jobs/" + job_id)
            job = json.loads(body)["job"]
            if job["status"] != "running":
                break
            time.sleep(0.15)
        self.assertEqual(job["status"], "done", job)
        report_id = job["result"]["report_id"]

        st, hdrs, raw = self.raw_request("GET", "/api/reports/" + report_id + "/html")
        self.assertEqual(st, 200)
        html_body = raw.decode("utf-8")
        self.assertIn("吃瓜", html_body)
        self.assertIn("保存长图", html_body)
        csp = hdrs.get("content-security-policy", "")
        self.assertRegex(csp, r"script-src 'nonce-[A-Za-z0-9_\-]+'")
        script_part = csp.split("script-src", 1)[1].split(";", 1)[0]
        self.assertNotIn("unsafe-inline", script_part)

        st_md, hdrs_md, raw_md = self.raw_request("GET", "/api/reports/" + report_id + "/md")
        self.assertEqual(st_md, 200)
        self.assertIn("## 时间轴", raw_md.decode("utf-8"))
        self.assertTrue(hdrs_md.get("content-disposition", "").startswith("inline;"))

        st_dl, hdrs_dl, _ = self.raw_request("GET", "/api/reports/" + report_id + "/md?download=1")
        self.assertEqual(st_dl, 200)
        self.assertTrue(hdrs_dl.get("content-disposition", "").startswith("attachment;"))

    def test_media_and_stories_empty(self):
        status, body = self.call("/api/threads/7/media")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])
        self.assertEqual(json.loads(body)["media"], [])
        status, body = self.call("/api/stories")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])
        status, body = self.call("/api/stories/build", "POST", {})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["stories"], [])

    def test_sources_crud(self):
        status, body = self.call("/api/sources", "POST",
                                 {"kind": "thread", "key": "11154226751", "interval": 60})
        self.assertEqual(status, 200)
        source = json.loads(body)["source"]
        self.assertEqual(source["key"], "11154226751")
        status, body = self.call("/api/sources/%d/toggle" % source["id"], "POST", {})
        self.assertFalse(json.loads(body)["enabled"])
        status, body = self.call("/api/sources/%d" % source["id"], "DELETE")
        self.assertTrue(json.loads(body)["ok"])

    def test_config_roundtrip(self):
        status, body = self.call("/api/config", "POST",
                                 {"monitor": {"max_pages": 55,
                                              "keywords": ["反转", "实锤"]}})
        self.assertEqual(status, 200)
        cfg = json.loads(body)["config"]
        self.assertEqual(cfg["monitor"]["max_pages"], 55)
        self.assertEqual(cfg["monitor"]["keywords"], ["反转", "实锤"])

    def test_bad_request(self):
        req = urllib.request.Request("http://127.0.0.1:%d/api/summarize" % self.port,
                                     data=b"not-json", method="POST",
                                     headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        ctx.exception.close()
        self.assertEqual(ctx.exception.code, 400)

    # -------------------------------------------------------- 隔离性检查
    def test_instance_isolation_paths(self):
        tmp_real = os.path.realpath(self.tmp.name)
        self.assertEqual(os.path.realpath(self.app.data_dir), tmp_real)
        self.assertEqual(os.path.realpath(self.app.covers_dir), os.path.join(tmp_real, "covers"))
        self.assertEqual(os.path.realpath(self.app.media_dir), os.path.join(tmp_real, "media"))
        self.assertEqual(os.path.realpath(self.app.media.root), os.path.join(tmp_real, "media"))
        self.assertEqual(os.path.realpath(self.app.monitor.media.root), os.path.join(tmp_real, "media"))

    # -------------------------------------------------------- 安全回归
    def test_cli_command_blocked_by_default_and_validated_when_enabled(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GUATAN_ALLOW_CLI_CONFIG", None)
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.call("/api/config", "POST", {"llm": {"command": "sh -c id"}})
            self.assertEqual(ctx.exception.code, 403)

            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                self.call("/api/config", "POST", {"vision": {"command": ["claude", "-p"]}})
            self.assertEqual(ctx2.exception.code, 403)

            # 空命令（与当前空值一致）不应触发 403
            st, _ = self.call("/api/config", "POST", {"llm": {"command": ""}})
            self.assertEqual(st, 200)

        with mock.patch.dict(os.environ, {"GUATAN_ALLOW_CLI_CONFIG": "1"}):
            with self.assertRaises(urllib.error.HTTPError) as ctx3:
                self.call("/api/config", "POST", {"llm": {"command": "bash -c id"}})
            self.assertEqual(ctx3.exception.code, 400)

            with self.assertRaises(urllib.error.HTTPError) as ctx4:
                self.call("/api/config", "POST",
                          {"llm": {"command": ["claude", "--dangerously-skip-permissions"]}})
            self.assertEqual(ctx4.exception.code, 400)

            st, body = self.call("/api/config", "POST", {"llm": {"command": "claude -p"}})
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body)["config"]["llm"]["command"], ["claude", "-p"])

            # 清理回空命令
            st, body = self.call("/api/config", "POST", {"llm": {"command": ""}})
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body)["config"]["llm"]["command"], [])

    def test_api_key_clear_and_base_url_change_clears_secret(self):
        # 1. 设置 llm key 与本地 base_url
        st, body = self.call("/api/config", "POST", {
            "llm": {"type": "openai", "base_url": "http://127.0.0.1:11434/v1",
                    "model": "qwen", "api_key": "sk-secret-1234"}
        })
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["config"]["llm"]["key_hint"], "***1234")

        # 2. 只改 model（base_url 不变）应保留 key
        st, body = self.call("/api/config", "POST", {
            "llm": {"base_url": "http://127.0.0.1:11434/v1", "model": "qwen2"}
        })
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["config"]["llm"]["key_hint"], "***1234")

        # 3. 更改 base_url 且未传新 api_key -> 自动清除旧 key 防外泄
        st, body = self.call("/api/config", "POST", {
            "llm": {"base_url": "http://127.0.0.1:11435/v1"}
        })
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["config"]["llm"]["key_hint"], "")
        self.assertNotIn("api_key", self.app.db.get_config("llm", {}) or {})

        # 4. 重设 key 后用 "__clear__" 明确清除
        self.call("/api/config", "POST", {
            "llm": {"base_url": "http://127.0.0.1:11435/v1", "api_key": "sk-again-9999"}
        })
        st, body = self.call("/api/config", "POST", {"llm": {"api_key": "__clear__"}})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["config"]["llm"]["key_hint"], "")
        self.assertNotIn("api_key", self.app.db.get_config("llm", {}) or {})

        # 5. vision 与 image 同样满足变更 base_url 自动清 key
        self.call("/api/config", "POST", {
            "vision": {"base_url": "http://127.0.0.1:11434/v1", "api_key": "sk-vis-4321"},
            "image": {"base_url": "http://127.0.0.1:11434/v1", "api_key": "sk-img-5678"},
        })
        st, body = self.call("/api/config", "POST", {
            "vision": {"base_url": "http://127.0.0.1:11436/v1"},
            "image": {"base_url": "http://127.0.0.1:11436/v1"},
        })
        self.assertEqual(st, 200)
        cfg = json.loads(body)["config"]
        self.assertEqual(cfg["vision"]["key_hint"], "")
        self.assertEqual(cfg["image"]["key_hint"], "")

    def test_ssrf_and_file_scheme_base_url_rejected(self):
        for section in ("llm", "vision", "image"):
            for bad_url in (
                "file:///etc/passwd",
                "http://169.254.169.254/latest/meta-data/",
                "ftp://example.com/v1",
            ):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    self.call("/api/config", "POST", {section: {"base_url": bad_url}})
                self.assertEqual(ctx.exception.code, 400, (section, bad_url))

    def test_cookie_parsing_preserves_multi_cookie_string(self):
        self.call("/api/config", "POST", {"tieba": {"cookie": "STOKEN=aaa; BDUSS=bbb"}})
        stored = (self.app.db.get_config("tieba", {}) or {}).get("cookie")
        self.assertEqual(stored, "STOKEN=aaa; BDUSS=bbb")

        self.call("/api/config", "POST", {"tieba": {"cookie": "rawbdussvalue"}})
        stored2 = (self.app.db.get_config("tieba", {}) or {}).get("cookie")
        self.assertEqual(stored2, "BDUSS=rawbdussvalue")

        self.call("/api/config", "POST", {"tieba": {"cookie": "__clear__"}})
        self.assertNotIn("cookie", self.app.db.get_config("tieba", {}) or {})

    def test_csrf_and_host_validation(self):
        # 非 JSON Content-Type 被 POST 拒绝（415）
        st, _, _ = self.raw_request(
            "POST", "/api/stories/build",
            body=b"{}",
            headers={"Host": "127.0.0.1:%d" % self.port, "Content-Type": "text/plain"},
        )
        self.assertEqual(st, 415)

        # 不匹配的 Origin（域名不同）-> 403
        st, _, _ = self.raw_request(
            "POST", "/api/stories/build",
            body=b"{}",
            headers={
                "Host": "127.0.0.1:%d" % self.port,
                "Origin": "http://evil.example:%d" % self.port,
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(st, 403)

        # 不匹配的 Origin（端口不同）-> 403
        st, _, _ = self.raw_request(
            "POST", "/api/stories/build",
            body=b"{}",
            headers={
                "Host": "127.0.0.1:%d" % self.port,
                "Origin": "http://127.0.0.1:9999",
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(st, 403)

        # Sec-Fetch-Site: cross-site -> 403
        st, _, _ = self.raw_request(
            "POST", "/api/stories/build",
            body=b"{}",
            headers={
                "Host": "127.0.0.1:%d" % self.port,
                "Sec-Fetch-Site": "cross-site",
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(st, 403)

        # DNS Rebinding 非法 Host -> 403
        st, _, _ = self.raw_request(
            "GET", "/api/state",
            headers={"Host": "evil.rebind.example"},
        )
        self.assertEqual(st, 403)

        # 同源 Origin + application/json; charset=utf-8 -> 200
        st, _, _ = self.raw_request(
            "POST", "/api/stories/build",
            body=b"{}",
            headers={
                "Host": "127.0.0.1:%d" % self.port,
                "Origin": "http://127.0.0.1:%d" % self.port,
                "Sec-Fetch-Site": "same-origin",
                "Content-Type": "application/json; charset=utf-8",
            },
        )
        self.assertEqual(st, 200)

    def test_import_confinement_and_no_metadata_clobber(self):
        # 1. 越界路径（系统文件 / 上级目录）-> 403
        for bad_path in ("/etc/hosts", "../api.db", "../../etc/passwd"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.call("/api/import", "POST", {"path": bad_path})
            self.assertEqual(ctx.exception.code, 403, bad_path)

        # 2. imports 目录内指向外部的符号链接 -> 403
        os.makedirs(self.app.imports_dir, exist_ok=True)
        outside = os.path.join(self.tmp.name, "outside.jsonl")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write('{"tid": 88, "floor": 1, "content": "secret"}\n')
        link_path = os.path.join(self.app.imports_dir, "escape.jsonl")
        os.symlink(outside, link_path)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.call("/api/import", "POST", {"path": "escape.jsonl"})
        self.assertEqual(ctx.exception.code, 403)

        # 3. 内联 JSONL：跳过非 dict 行、多日期格式容错、不覆盖已有帖子元信息
        jsonl = "\n".join([
            "[1, 2, 3]",
            '"not-an-object"',
            "bad-json-line",
            json.dumps({"tid": 7, "floor": 5, "nickname": "补录甲",
                        "content": "补录楼层一", "date": "2026-11-01 12:34:56"}),
            json.dumps({"tid": 7, "floor": 6, "nickname": "补录乙",
                        "content": "补录楼层二", "date": "2026-11-01"}),
            json.dumps({"tid": 7, "floor": 7, "nickname": "补录丙",
                        "content": "错误日期容错", "date": "invalid-date"}),
        ])
        st, body = self.call("/api/import", "POST", {"jsonl": jsonl})
        self.assertEqual(st, 200)
        res = json.loads(body)
        self.assertEqual(res["threads"], 1)
        self.assertEqual(res["floors"], 3)
        # 已有帖子 7 的 title/author/forum 不应被覆盖
        t7 = self.app.db.get_thread(7)
        self.assertEqual(t7["title"], "测试面基贴")
        self.assertEqual(t7["author"], "蛋芽")
        self.assertEqual(t7["forum"], "憨批")

        # 4. 合法 imports/ 目录文件导入
        good_file = os.path.join(self.app.imports_dir, "ok.jsonl")
        with open(good_file, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"tid": 77, "floor": 1, "nickname": "新人",
                                 "content": "从文件导入", "date": "2026-11-02 08:30"}) + "\n")
        st, body = self.call("/api/import", "POST", {"path": "ok.jsonl"})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["floors"], 1)
        self.assertIsNotNone(self.app.db.get_thread(77))
        # 清理临时导入的 tid 77 与补录楼层 5..7
        self.call("/api/threads/77", "DELETE")
        self.app.db._exec("DELETE FROM floors WHERE tid=7 AND floor>=5")
        self.app.db.refresh_thread_counts(7)

    def test_file_serving_blocks_traversal_and_symlinks_and_sets_headers(self):
        # 合法 cover 与 media 文件
        cover_file = os.path.join(self.app.covers_dir, "ok.png")
        with open(cover_file, "wb") as fh:
            fh.write(TINY_PNG)
        media_file = os.path.join(self.app.media_dir, "sample.png")
        with open(media_file, "wb") as fh:
            fh.write(TINY_PNG)
        self.app.db.upsert_thread({"tid": 708})
        self.addCleanup(self.app.db.delete_thread, 708)
        self.app.db.save_report({"tid": 708, "cover": "/covers/ok.png"})
        self.app.db.add_media([{"tid": 708, "floor": 1, "pic_id": "sample"}])
        sample = self.app.db.media_rows(708)[0]
        self.app.db.update_media(sample["id"], path=media_file)

        # 外部秘密文件 + 目录内符号链接
        secret_file = os.path.join(self.tmp.name, "secret.txt")
        with open(secret_file, "w", encoding="utf-8") as fh:
            fh.write("TOP_SECRET")
        os.symlink(secret_file, os.path.join(self.app.covers_dir, "leak.txt"))
        os.symlink(secret_file, os.path.join(self.app.media_dir, "leak.txt"))

        # 路径穿越与符号链接均返回 404
        for bad in (
            "/static/../app.py",
            "/static/%2e%2e/app.py",
            "/covers/../api.db",
            "/covers/leak.txt",
            "/media/../api.db",
            "/media/leak.txt",
        ):
            st, _, _ = self.raw_request("GET", bad)
            self.assertEqual(st, 404, bad)

        # 非 GET/HEAD 被拒绝（405）
        st, _, _ = self.raw_request("DELETE", "/static/index.html")
        self.assertEqual(st, 405)

        # 合法 /media/* 与 /covers/* 安全响应头和缓存策略
        st, hdrs, raw = self.raw_request("GET", "/media/sample.png")
        self.assertEqual(st, 200)
        self.assertEqual(raw, TINY_PNG)
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs.get("x-frame-options"), "SAMEORIGIN")
        self.assertEqual(hdrs.get("content-security-policy"), "default-src 'none'; sandbox")
        self.assertEqual("private, no-store", hdrs.get("cache-control"))

        st, hdrs, raw = self.raw_request("HEAD", "/covers/ok.png")
        self.assertEqual(st, 200)
        self.assertEqual(raw, b"")
        self.assertEqual(hdrs.get("content-security-policy"), "default-src 'none'; sandbox")

    def test_report_html_csp_nonce_cover_inlining_and_markdown_xss_escaped(self):
        cover_file = os.path.join(self.app.covers_dir, "xss_rep.png")
        with open(cover_file, "wb") as fh:
            fh.write(TINY_PNG)
        rid = self.app.db.save_report({
            "id": "xssrep1",
            "tid": 7,
            "mode": "daily",
            "provider": "local",
            "title": '标题<script>alert(1)</script>',
            "markdown": (
                '# 标题\n\n'
                '恶意链接：[点我](https://example.com"onclick="alert(1))\n\n'
                '脚本：<script>alert(2)</script>\n'
            ),
            "meta": {"floors": 4, "participants": 3},
            "cover": "/covers/xss_rep.png",
        })
        st, hdrs, raw = self.raw_request("GET", "/api/reports/%s/html" % rid)
        self.assertEqual(st, 200)
        body = raw.decode("utf-8")

        csp = hdrs.get("content-security-policy", "")
        m = re.search(r"script-src 'nonce-([A-Za-z0-9_\-]+)'", csp)
        self.assertIsNotNone(m, csp)
        nonce = m.group(1)
        script_directive = csp.split("script-src", 1)[1].split(";", 1)[0]
        self.assertNotIn("unsafe-inline", script_directive)
        self.assertIn('nonce="%s"' % nonce, body)
        self.assertIn("data:image/png;base64,", body)
        self.assertNotIn('"onclick="', body)
        self.assertNotIn("<script>alert(", body)

    # -------------------------------------------------------- 正确性与校验
    def test_limit_clamping_blocks_negative_dump(self):
        for i in range(5):
            self.app.db.add_event("system", "测试事件 %d" % i, tid=7)
        st, body = self.call("/api/events?limit=-1")
        self.assertEqual(st, 200)
        self.assertEqual(len(json.loads(body)["events"]), 1)

        st, body = self.call("/api/threads/7?limit=-1")
        self.assertEqual(st, 200)
        data = json.loads(body)
        self.assertEqual(len(data["floors"]), 1)
        self.assertTrue(data["has_more"])

    def test_body_size_and_json_shape_validation(self):
        # 超过 4 MB -> 413
        st, _, _ = self.raw_request(
            "POST", "/api/import",
            body=b"",
            headers={
                "Host": "127.0.0.1:%d" % self.port,
                "Content-Type": "application/json",
                "Content-Length": str(5 * 1024 * 1024),
            },
        )
        self.assertEqual(st, 413)

        # 负数 Content-Length -> 400
        st, _, _ = self.raw_request(
            "POST", "/api/stories/build",
            body=b"",
            headers={
                "Host": "127.0.0.1:%d" % self.port,
                "Content-Type": "application/json",
                "Content-Length": "-5",
            },
        )
        self.assertEqual(st, 400)

        # 非对象 JSON（数组 / 数字）-> 400
        for raw_json in (b"[1,2,3]", b"123"):
            st, _, _ = self.raw_request(
                "POST", "/api/stories/build",
                body=raw_json,
                headers={
                    "Host": "127.0.0.1:%d" % self.port,
                    "Content-Type": "application/json",
                },
            )
            self.assertEqual(st, 400, raw_json)

    def test_forum_source_name_preservation_and_auto_watch(self):
        created_ids = []
        try:
            for name in ("贴纸", "吧务"):
                st, body = self.call("/api/sources", "POST", {
                    "kind": "forum", "key": name, "auto_watch": True,
                })
                self.assertEqual(st, 200)
                src = json.loads(body)["source"]
                created_ids.append(src["id"])
                self.assertEqual(src["key"], name)
                self.assertIs(src["meta"].get("auto_watch"), True)

            st, body = self.call("/api/sources", "POST", {
                "kind": "forum", "key": "贴吧：nba", "auto_watch": False,
            })
            self.assertEqual(st, 200)
            src = json.loads(body)["source"]
            created_ids.append(src["id"])
            self.assertEqual(src["key"], "nba")
            self.assertIs(src["meta"].get("auto_watch"), False)

            # 字段类型错误返回 400 而非 500
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.call("/api/sources", "POST", {"kind": 123, "key": "abc"})
            self.assertEqual(ctx.exception.code, 400)
        finally:
            for sid in created_ids:
                self.call("/api/sources/%d" % sid, "DELETE")

    def test_strict_routes_and_404_on_missing_rows(self):
        # 畸形 star 路由 -> 404
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.call("/api/floors/7/star", "POST", {"starred": True})
        self.assertEqual(ctx.exception.code, 404)

        # 不存在的楼层标星 -> 404
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.call("/api/floors/7/999/star", "POST", {"starred": True})
        self.assertEqual(ctx.exception.code, 404)

        # 多余后缀 -> 404
        for bad_get in (
            "/api/threads/7/garbage",
            "/api/stories/nonexistent/extra",
            "/api/jobs/nonexistent/extra",
            "/api/reports/nonexistent/badfmt",
        ):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.call(bad_get)
            self.assertEqual(ctx.exception.code, 404, bad_get)

        # 删除不存在的帖 / 源 -> 404
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.call("/api/threads/999", "DELETE")
        self.assertEqual(ctx.exception.code, 404)

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.call("/api/sources/99999", "DELETE")
        self.assertEqual(ctx.exception.code, 404)


class AuthApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.token = "super-secret-token-42"
        cls.app = app_module.App(
            os.path.join(cls.tmp.name, "auth.db"),
            enable_monitor=False,
            auth_token=cls.token,
        )
        cls.server = app_module.GuatanServer(("127.0.0.1", 0), app_module.Handler, app=cls.app)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.app.shutdown()
        cls.tmp.cleanup()

    def _req(self, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", path, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.read().decode("utf-8")
        finally:
            conn.close()

    def test_token_auth_enforcement_and_health_exemption(self):
        # /api/health 豁免鉴权
        st, body = self._req("/api/health")
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body)["ok"])

        # 无 token / 错误 token -> 401
        st, _ = self._req("/api/state")
        self.assertEqual(st, 401)
        st, _ = self._req("/api/state", {"Authorization": "Bearer wrong"})
        self.assertEqual(st, 401)

        # 合法 Bearer token -> 200
        st, body = self._req("/api/state", {"Authorization": "Bearer " + self.token})
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body)["ok"])

        # 合法 X-Guatan-Token -> 200
        st, body = self._req("/api/state", {"X-Guatan-Token": self.token})
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body)["ok"])

    def test_main_refuses_non_loopback_without_token(self):
        import io
        err_buf = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(sys, "stderr", err_buf):
            os.environ.pop("GUATAN_TOKEN", None)
            rc = app_module.main(["--host", "0.0.0.0", "--port", "0", "--no-monitor"])
        self.assertEqual(rc, 2)
        self.assertIn("GUATAN_TOKEN", err_buf.getvalue())


class JobConcurrencyTest(unittest.TestCase):
    def test_job_done_out_atomic_ordering(self):
        """并发调用 done() 与 out() 时绝不能观测到 status=='done' 且 result is None。"""
        for _ in range(300):
            job = app_module.Job("summarize")
            bad = []

            def reader():
                for _ in range(40):
                    snap = job.out()
                    if snap["status"] == "done" and snap["result"] is None:
                        bad.append(snap)

            t = threading.Thread(target=reader)
            t.start()
            job.log("working")
            job.done({"report_id": "abc"})
            t.join()
            self.assertEqual(bad, [])

    def test_running_jobs_not_evicted_beyond_history_limit(self):
        tmp = tempfile.TemporaryDirectory()
        app = app_module.App(os.path.join(tmp.name, "jobs.db"), enable_monitor=False, auth_token="")
        gate = threading.Event()
        started = threading.Event()
        try:
            def long_task(_job):
                started.set()
                gate.wait(timeout=10)
                return {"done": True}

            running_job = app.jobs.submit("long", long_task)
            self.assertTrue(started.wait(timeout=5))

            # 提交 45 个快速完成的任务（超过 40 条历史上限）
            for i in range(45):
                quick = app.jobs.submit("quick", lambda _j, idx=i: {"i": idx})
                deadline = time.monotonic() + 5.0
                while quick.is_running() and time.monotonic() < deadline:
                    time.sleep(0.005)
                self.assertEqual(quick.out()["status"], "done")

            # 运行中的旧任务绝不能被历史裁剪驱逐
            kept = app.jobs.get(running_job.id)
            self.assertIsNotNone(kept)
            self.assertEqual(kept.out()["status"], "running")
        finally:
            gate.set()
            app.shutdown()
            tmp.cleanup()

    def test_active_job_limit_returns_429(self):
        tmp = tempfile.TemporaryDirectory()
        app = app_module.App(os.path.join(tmp.name, "jobs429.db"), enable_monitor=False, auth_token="")
        gate = threading.Event()
        try:
            for _ in range(app.jobs.max_active):
                app.jobs.submit("hold", lambda _j: gate.wait(timeout=10))
            with self.assertRaises(app_module.HttpError) as ctx:
                app.jobs.submit("overflow", lambda _j: None)
            self.assertEqual(ctx.exception.status, 429)
        finally:
            gate.set()
            app.shutdown()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
