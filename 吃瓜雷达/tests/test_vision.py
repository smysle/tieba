#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import builtins
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from contextlib import closing
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gossip import db as db_mod, media, util, vision  # noqa: E402


class MediaResponseTest(unittest.TestCase):
    def test_registration_reads_and_writes_in_one_transaction(self):
        with tempfile.TemporaryDirectory() as tmp, closing(db_mod.Db(os.path.join(tmp, "m.db"))) as db:
            store = media.MediaStore(db, tmp)
            db.upsert_thread({"tid": 1})
            db.upsert_floors(1, [{"floor": 1, "media": [{"url": "https://example.com/pic"}]}])
            read, write = db.floors_with_media, db.add_media

            def checked_read(tid):
                self.assertTrue(db.conn.in_transaction)
                return read(tid)

            def checked_write(rows):
                self.assertTrue(db.conn.in_transaction)
                return write(rows)

            with mock.patch.object(db, "floors_with_media", side_effect=checked_read), \
                 mock.patch.object(db, "add_media", side_effect=checked_write):
                self.assertEqual(store.register_thread(1), 1)
                db.delete_thread(1)
                self.assertEqual(store.register_thread(1), 0)
                self.assertEqual(db.media_rows(1), [])

    def test_download_checks_record_under_lock_before_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = mock.Mock(media_lock=threading.Lock())
            store = media.MediaStore(database, tmp)
            row = {"id": 1, "tid": 2, "url": "https://imgsa.baidu.com/a"}

            def fetch(*args, **kwargs):
                self.assertFalse(database.media_lock.locked())
                return b"image", "image/png"

            def get_media(media_id):
                self.assertTrue(database.media_lock.locked())
                self.assertEqual(media_id, 1)
                return None if deleted else row

            def write(*args, **kwargs):
                self.assertTrue(database.media_lock.locked())
                return "", 0, 0

            database.get_media.side_effect = get_media
            database.update_media.side_effect = write
            with mock.patch.object(store, "_fetch", side_effect=fetch), \
                 mock.patch.object(util, "atomic_write", side_effect=write) as save, \
                 mock.patch.object(store, "_make_thumb", side_effect=write) as thumb:
                deleted = True
                with self.assertRaisesRegex(media.MediaError, "已删除"):
                    store.download(row)
                save.assert_not_called()
                thumb.assert_not_called()
                database.update_media.assert_not_called()
                deleted = False
                store.download(row)
                save.assert_called_once()
                thumb.assert_called_once()
                database.update_media.assert_called_once()
                self.assertFalse(database.media_lock.locked())

    def test_http_errors_closed_before_retry_and_return(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = media.MediaStore(mock.Mock(), tmp)
            row = {"id": 1, "tid": 2, "origin_url": "https://imgsa.baidu.com/a",
                   "url": "https://imgsa.baidu.com/b"}
            for retry_ok in (True, False):
                streams = []

                def fetch(req, **kwargs):
                    if streams:
                        self.assertTrue(streams[0].closed)
                        if retry_ok:
                            return 200, {}, b"\x89PNG\r\n\x1a\n" + bytes(16)
                    code = 404 if streams else 403
                    streams.append(io.BytesIO(b"error"))
                    raise urllib.error.HTTPError(req.full_url, code, "失败", {}, streams[-1])

                with self.subTest(retry_ok=retry_ok), \
                     mock.patch.object(util, "safe_urlopen", side_effect=fetch) as request, \
                     mock.patch.object(store, "_make_thumb", return_value=("", 0, 0)):
                    if retry_ok:
                        self.assertEqual(store.download(row)["status"], "downloaded")
                    else:
                        with self.assertRaisesRegex(media.MediaError, "HTTP 404"):
                            store.download(row)
                    self.assertEqual(request.call_count, 2)
                    self.assertTrue(all(stream.closed for stream in streams))


class ExtractJsonTest(unittest.TestCase):
    def test_picks_last_valid_json_from_noise(self):
        text = ('{"delta":{"text":"我会"}}\n'
                '```json\n{"type":"chat","ocr_text":"14:22 好了么","confidence":0.9}\n```')
        out = vision._extract_json(text)
        self.assertEqual(out["type"], "chat")
        self.assertEqual(out["confidence"], 0.9)

    def test_extract_json_handles_braces_inside_strings_and_normalizes(self):
        text = (
            'noise {broken json\n'
            '{"type":"chat","ocr_text":"甲: {收到} 没问题 } 哈哈","description":null,'
            '"scene":123,"entities":"张三","amounts":null,"timestamps":["14:22", 1500],'
            '"confidence":"not-a-float"}'
        )
        out = vision._extract_json(text)
        self.assertEqual(out["type"], "chat")
        self.assertEqual(out["ocr_text"], "甲: {收到} 没问题 } 哈哈")
        self.assertEqual(out["description"], "")
        self.assertEqual(out["scene"], "123")
        self.assertEqual(out["entities"], ["张三"])
        self.assertEqual(out["amounts"], [])
        self.assertEqual(out["timestamps"], ["14:22", "1500"])
        self.assertEqual(out["confidence"], 0.5)

    def test_invalid_model_content_never_becomes_ocr(self):
        for text in (
            "抱歉，图片不清晰，我无法处理这张图片。",
            '{"type":"chat"}', '{"ocr_text":" ","description":null}',
            '{"ocr_text":{"error":"没有图片"}}', '{"description":["说明"]}',
            '{"ocr_text":123,"description":"备注"}', '{"type":[],"ocr_text":"文字"}',
            '{"error":"失败","ocr_text":"错误"}', '{"refusal":"拒绝","description":"拒绝"}',
            '[{"ocr_text":"数组"}]', '{"wrapper":{"ocr_text":"内层"}',
            '{"ocr_text":"截断"}其他内容', '{"ocr_text":"\\ud800"}',
        ):
            with self.subTest(text=text):
                self.assertEqual(vision._extract_json_with_status(text), ({}, False))
                with self.assertRaises(vision.VisionParseError):
                    vision._extract_json(text, allow_logs=False)

    def test_remote_providers_require_valid_image_content(self):
        for provider in ("openai", "anthropic"):
            call = vision._call_openai if provider == "openai" else vision._call_anthropic
            for content in ("无法回答", '{"type":"other"}', '{"ocr_text":["拒绝"]}',
                            '[{"ocr_text":"意外嵌套"}]', '{"description":"无字照片"}',
                            '{"ocr_text":"API Error 500: malformed","ocr_source":"local"}'):
                payload = ({"choices": [{"message": {"content": content}}]} if provider == "openai"
                           else {"content": [{"type": "text", "text": content}]})
                with self.subTest(provider=provider, content=content), \
                     mock.patch.object(vision, "_post_json", return_value=payload):
                    if content.startswith(('{"description"', '{"ocr_text":"API')):
                        result = call({}, "AAAA", "image/png", "")
                        self.assertEqual(result["ocr_source"], "model")
                        self.assertEqual(result["request_status"], "ok")
                        self.assertEqual(result["parse_status"], "ok")
                        self.assertTrue(vision.is_valid_analysis(result))
                    else:
                        with self.assertRaises(vision.VisionParseError):
                            call({}, "AAAA", "image/png", "")

        for call, payload in (
            (vision._call_openai, {"choices": [{"message": {"refusal": "拒绝", "content": '{"ocr_text":"说明"}'}}]}),
            (vision._call_anthropic, {"content": 17}),
            (vision._call_anthropic, {"stop_reason": "refusal", "content": [{"text": '{"ocr_text":"说明"}'}]}),
        ):
            with mock.patch.object(vision, "_post_json", return_value=payload):
                with self.assertRaises(vision.VisionParseError):
                    call({}, "AAAA", "image/png", "")

    def test_guess_type(self):
        self.assertEqual(vision._guess_type("14:22 好了么 按住说话"), "chat")
        self.assertEqual(vision._guess_type("转账 500 元"), "transaction")
        self.assertEqual(vision._guess_type("", 100, 400), "document")


class VisionSafetyAndBehaviorTest(unittest.TestCase):
    def test_analyze_media_saves_local_content_and_separate_model_status(self):
        with tempfile.TemporaryDirectory() as tmp, closing(db_mod.Db(os.path.join(tmp, "media.db"))) as database:
            database.add_media([{"tid": 1, "floor": 1, "pic_id": "abc", "url": "https://example.com/a"}])
            row = database.media_rows(1)[0]
            row["path"] = os.path.join(tmp, "pic.png")
            with open(row["path"], "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\n" + bytes(16))
            cfg = {"enabled": True, "type": "openai", "base_url": "http://127.0.0.1:11434/v1"}
            store = media.MediaStore(database, tmp)
            refusal = "抱歉，图片不清晰，我无法处理这张图片。"
            reply = {"choices": [{"message": {"content": refusal}}]}
            with mock.patch.object(vision, "_post_json", return_value=reply) as request, \
                 mock.patch.object(vision, "local_ocr", return_value="") as local:
                with self.assertRaisesRegex(vision.VisionError, "复核"):
                    vision.analyze_media(store, row, cfg)
                self.assertNotEqual(database.get_media(row["id"])["status"], "done")
                local.return_value = "API Error 500"
                vision.analyze_media(store, row, cfg)
                local.assert_called_with(row["path"], data_dir=tmp)
                saved = database.get_media(row["id"])
                self.assertEqual(saved["status"], "done")
                analysis = saved["analysis"]
                self.assertEqual(analysis["ocr_source"], "local")
                self.assertEqual(analysis["request_status"], "ok")
                self.assertEqual(analysis["parse_status"], "invalid")
                self.assertEqual(analysis["ocr_text"], "API Error 500")
                self.assertNotIn(refusal, str(analysis))
                self.assertTrue(vision.is_valid_analysis(analysis, saved["status"]))
                request.side_effect = vision.VisionError("接口失败")
                failed = vision.analyze(row["path"], cfg=cfg)
                self.assertEqual(failed["request_status"], "failed")
                self.assertEqual(failed["parse_status"], "skipped")
                self.assertTrue(vision.is_valid_analysis(failed))

    def test_default_cli_requires_device_permission_or_explicit_command(self):
        cfg = {"type": "cli", "enabled": True}
        database = mock.Mock()
        database.get_config.return_value = {"type": "cli"}
        result = subprocess.CompletedProcess([], 0, stdout='{"ocr_text":"图中文字"}')
        with mock.patch.object(util, "cli_config_allowed", return_value=False) as allowed, \
             mock.patch.object(subprocess, "run", return_value=result) as run:
            self.assertFalse(vision.config_of(database)["enabled"])
            self.assertFalse(vision.configured(cfg))
            with self.assertRaises(vision.VisionError):
                vision._call_cli(cfg, "pic.png", "")
            run.assert_not_called()
            trusted = dict(cfg, command=["claude", "-p"])
            self.assertTrue(vision.configured(trusted))
            self.assertEqual(vision._call_cli(trusted, "pic.png", "")["ocr_text"], "图中文字")
            allowed.return_value = True
            self.assertTrue(vision.configured(cfg))
            self.assertEqual(vision._call_cli(cfg, "pic.png", "")["ocr_text"], "图中文字")
            with self.assertRaises(vision.VisionError):
                vision._call_cli(dict(trusted, enabled=False), "pic.png", "")
            self.assertEqual(run.call_count, 2)

    def test_mime_of_png_webp_gif_without_pillow(self):
        samples = [
            ("a.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, "image/png"),
            ("b.webp", b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 8, "image/webp"),
            ("c.gif", b"GIF89a" + b"\x00" * 16, "image/gif"),
            ("d.jpg", b"\xff\xd8\xff\xe0" + b"\x00" * 16, "image/jpeg"),
        ]
        real_import = builtins.__import__

        def block_pil(name, *args, **kwargs):
            if name == "PIL" or name.startswith("PIL."):
                raise ImportError("PIL disabled")
            return real_import(name, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(builtins, "__import__", side_effect=block_pil):
                for fname, payload, expected in samples:
                    path = os.path.join(tmp, fname)
                    with open(path, "wb") as fh:
                        fh.write(payload)
                    self.assertEqual(vision._mime_of(path), expected, fname)

    def test_configured_supports_keyless_loopback_openai(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = db_mod.Db(os.path.join(tmp, "v.db"))
            try:
                database.set_config("vision", {
                    "type": "openai",
                    "base_url": "http://127.0.0.1:11434/v1",
                    "model": "llava",
                })
                cfg = vision.config_of(database)
                self.assertTrue(cfg["enabled"])
                self.assertTrue(vision.configured(cfg))

                remote_no_key = {
                    "type": "openai",
                    "base_url": "https://api.openai.com/v1",
                    "model": "gpt-4o-mini",
                    "enabled": True,
                }
                self.assertFalse(vision.configured(remote_no_key))
            finally:
                database.close()

    def test_call_cli_rejects_disallowed_command_and_forbidden_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = os.path.join(tmp, "pic.png")
            with open(img, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)

            for bad_cmd in (
                ["bash", "-c", "echo hi"],
                ["claude", "-p", "{{prompt}}"],
                ["claude", "--dangerously-skip-permissions", "-p"],
            ):
                with mock.patch.object(subprocess, "run") as run_mock:
                    with self.assertRaises(vision.VisionError):
                        vision._call_cli({"type": "cli", "command": bad_cmd}, img, "")
                    run_mock.assert_not_called()

    def test_call_cli_fails_on_nonzero_exit_and_allows_api_error_in_valid_ocr(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = os.path.join(tmp, "pic.png")
            with open(img, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)

            # Non-zero exit must fail even if stdout looks like JSON
            bad_proc = subprocess.CompletedProcess(
                args=["claude", "-p"],
                returncode=1,
                stdout='{"type":"chat","ocr_text":"hi"}',
                stderr="auth failed",
            )
            with mock.patch.object(subprocess, "run", return_value=bad_proc):
                with self.assertRaises(vision.VisionError) as ctx:
                    vision._call_cli({"type": "cli", "command": ["claude", "-p"]}, img, "ctx")
                self.assertIn("退出码 1", str(ctx.exception))

            # Zero exit + valid JSON whose OCR text literally says "API Error" must succeed
            ok_proc = subprocess.CompletedProcess(
                args=["claude", "-p"],
                returncode=0,
                stdout='{"type":"document","ocr_text":"截图里写着 API Error 500","confidence":0.88}',
                stderr="",
            )
            with mock.patch.object(subprocess, "run", return_value=ok_proc) as run_mock:
                out = vision._call_cli({"type": "cli", "command": ["claude", "-p"]}, img, "ctx")
                self.assertEqual(out["type"], "document")
                self.assertIn("API Error 500", out["ocr_text"])
                _, kwargs = run_mock.call_args
                self.assertEqual(kwargs["cwd"], os.path.abspath(tmp))
                self.assertEqual(kwargs["encoding"], "utf-8")

    def test_analyze_preserves_vlm_error_when_local_fallback_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = os.path.join(tmp, "pic.png")
            with open(img, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
            cfg = {
                "type": "openai",
                "base_url": "https://api.openai.com/v1",
                "api_key": "sk-test-secret-123456",
                "model": "gpt-4o-mini",
                "enabled": True,
            }
            with mock.patch.object(vision, "_call_openai", side_effect=vision.VisionError("上游配额不足")), \
                 mock.patch.object(vision, "_local_result", side_effect=vision.VisionError("没有 swiftc")):
                with self.assertRaises(vision.VisionError) as ctx:
                    vision.analyze(img, cfg=cfg)
                self.assertIn("上游配额不足", str(ctx.exception))
                self.assertIn("本地兜底也失败", str(ctx.exception))
                self.assertIn("没有 swiftc", str(ctx.exception))

    def test_openai_and_anthropic_empty_content_raise(self):
        cfg_oa = {"base_url": "https://api.openai.com/v1", "api_key": "sk-test1234567890", "model": "gpt-4o-mini"}
        empty_oa = json.dumps({"choices": [{"message": {"content": None}}]}).encode("utf-8")
        with mock.patch.object(util, "safe_urlopen", return_value=(200, {}, empty_oa)):
            with self.assertRaises(vision.VisionError):
                vision._call_openai(cfg_oa, "AAAA", "image/png", "")

        cfg_an = {"base_url": "https://api.anthropic.com", "api_key": "sk-ant-1234567890", "model": "claude-3-5-sonnet-latest"}
        empty_an = json.dumps({"content": []}).encode("utf-8")
        with mock.patch.object(util, "safe_urlopen", return_value=(200, {}, empty_an)):
            with self.assertRaises(vision.VisionError):
                vision._call_anthropic(cfg_an, "AAAA", "image/png", "")

    def test_analyze_media_redownloads_missing_file_and_sets_done_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = db_mod.Db(os.path.join(tmp, "m.db"))
            try:
                database.add_media([{
                    "tid": 1, "floor": 1, "sub_id": 0, "pic_id": "p1",
                    "url": "https://imgsa.baidu.com/p1.png",
                }])
                row = database.media_rows(1)[0]
                row["path"] = os.path.join(tmp, "missing.png")
                real_path = os.path.join(tmp, "real.png")
                with open(real_path, "wb") as fh:
                    fh.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)

                store = mock.Mock()
                store.db = database
                store.download.return_value = dict(row, path=real_path, status="downloaded")

                fake_analysis = {
                    "engine": "test", "type": "chat", "ocr_text": "你好",
                    "description": "", "entities": [], "amounts": [],
                    "timestamps": [], "confidence": 0.9,
                }
                with mock.patch.object(vision, "analyze", return_value=fake_analysis):
                    out = vision.analyze_media(store, row, cfg={"enabled": False})

                store.download.assert_called_once()
                self.assertEqual(out["status"], "done")
                self.assertEqual(out["analysis"]["ocr_text"], "你好")
                self.assertEqual(database.get_media(row["id"])["status"], "done")
            finally:
                database.close()


if __name__ == "__main__":
    unittest.main()
