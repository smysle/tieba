#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import csv
import io
import json
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import lottery as lt          # noqa: E402
import report as rp           # noqa: E402
import tieba_parse as tp      # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"


def make_replies(n=1000, users=800):
    out = []
    for i in range(1, n + 1):
        out.append({
            "floor": i,
            "user_id": 10000 + (i % users),
            "user_name": "user%03d" % (i % users),
            "nickname": "昵称%03d" % (i % users),
            "portrait": "",
            "date": "",
            "content": "我要KFC",
            "tid": 11256017820,
            "post_id": i,
            "src": "gen",
            "_is_op": i == 1,
        })
    return out


class ParseHtmlTest(unittest.TestCase):
    def test_basic(self):
        recs = tp.parse_html_file(str(FIX / "thread_p1.html"), tid=42)
        self.assertEqual([r["floor"] for r in recs], [1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(recs[0]["user_name"], "op_user")
        self.assertTrue(recs[0]["_is_op"])
        self.assertEqual(recs[1]["user_name"], "alice")
        self.assertEqual(recs[1]["nickname"], "爱丽丝")
        self.assertEqual(recs[1]["user_id"], 2002)
        self.assertEqual(recs[1]["post_id"], 90002)
        self.assertEqual(recs[1]["content"], "我要KFC")
        # d_name 里的重复 data-field 不该变成额外记录
        self.assertEqual(sum(1 for r in recs if r["user_name"] == "alice"), 2)
        self.assertEqual(recs[2]["content"], "抽我抽我\n前排")
        self.assertEqual(recs[3]["_is_op"], False)

    def test_entities(self):
        recs = tp.parse_html_file(str(FIX / "thread_p1.html"))
        carol = [r for r in recs if r["user_name"] == "carol"][0]
        self.assertEqual(carol["nickname"], "卡罗尔")
        self.assertEqual(carol["floor"], 5)

    def test_no_floor_fallback(self):
        recs = tp.parse_html_file(str(FIX / "thread_nofloor.html"))
        self.assertEqual([r["floor"] for r in recs], [1, 2, 3])
        self.assertTrue(recs[0]["_is_op"])

    def test_blocked_page(self):
        page = "<html><head><title>百度安全验证</title></head><body>请输入验证码</body></html>"
        with self.assertRaises(tp.ParseError):
            tp.parse_html_text(page)

    def test_gbk_encoding(self):
        html = "<html><body>" + (
            '<div class="l_post lz" data-field=\'{"author":{"user_id":9,"user_name":"张三"},'
            '"content":{"post_id":1,"content":"我要KFC"}}\'></div>'
            '<div class="tail-info">1楼</div>'
        ) + "</body></html>"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "gbk.html"
            path.write_bytes(html.encode("gb18030"))
            recs = tp.parse_html_file(str(path))
        self.assertEqual(recs[0]["user_name"], "张三")
        self.assertEqual(recs[0]["floor"], 1)

    def test_merge_same_page_twice(self):
        a = tp.parse_html_file(str(FIX / "thread_p1.html"))
        merged = tp.dedupe_records(a + a)
        self.assertEqual(len(merged), len(a))


class ParseTextCsvTest(unittest.TestCase):
    def test_text(self):
        recs = tp.parse_text_text((FIX / "replies.txt").read_text(encoding="utf-8"))
        names = [r["user_name"] for r in recs]
        self.assertIn("alice", names)
        self.assertIn("bob", names)
        self.assertIn("carol", names)
        self.assertIn("dave", names)
        self.assertIn("eve", names)
        self.assertEqual(len(recs), 6)
        self.assertTrue(recs[0]["_is_op"])

    def test_csv(self):
        recs = tp.parse_csv_file(str(FIX / "replies.csv"))
        self.assertEqual(len(recs), 5)
        self.assertEqual(recs[1]["user_name"], "alice")
        self.assertEqual(recs[1]["nickname"], "爱丽丝")
        self.assertEqual(recs[1]["floor"], 2)


class PoolTest(unittest.TestCase):
    def setUp(self):
        self.recs = tp.parse_html_file(str(FIX / "thread_p1.html"))

    def test_dedupe_by_uid(self):
        pool, stats = lt.build_pool(self.recs, {"exclude_op": False})
        self.assertEqual(stats["total_replies"], 7)
        self.assertEqual(stats["unique_users"], 5)   # op/alice/bob/carol/匿名
        self.assertEqual(stats["duplicate_hits"], 2)  # alice 第2次 + 匿名第2次
        alice = [p for p in pool if p["user_name"] == "alice"][0]
        self.assertEqual(alice["replies"], 2)
        self.assertEqual(alice["floor"], 2)

    def test_exclude_op(self):
        pool, stats = lt.build_pool(self.recs, {"exclude_op": True})
        self.assertEqual(stats["excluded_op"], 1)
        self.assertEqual(stats["unique_users"], 4)
        self.assertNotIn("op_user", [p["user_name"] for p in pool])

    def test_keyword(self):
        pool, stats = lt.build_pool(self.recs, {"require_keyword": "KFC"})
        self.assertEqual(stats["keyword_miss"], 5)
        self.assertEqual(len(pool), 2)  # op_user + alice 的内容含 KFC

    def test_floor_range(self):
        pool, stats = lt.build_pool(self.recs, {"floor_range": (2, 3)})
        self.assertEqual(stats["kept_replies"], 2)

    def test_blacklist(self):
        pool, stats = lt.build_pool(self.recs, {"blacklist": ["bob"]})
        self.assertEqual(stats["blacklisted"], 1)
        self.assertNotIn("bob", [p["user_name"] for p in pool])

    def test_dedupe_key_priority(self):
        self.assertEqual(lt.dedupe_key({"user_id": 7, "user_name": "x"})[0], "uid:7")
        self.assertEqual(lt.dedupe_key({"user_id": 0, "user_name": "X"})[0], "un:x")
        self.assertEqual(lt.dedupe_key({"user_name": "", "portrait": "p1"})[0], "pt:p1")
        self.assertEqual(lt.dedupe_key({"user_name": "", "nickname": "n"})[0], "nk:n")


class DrawTest(unittest.TestCase):
    def setUp(self):
        self.replies = make_replies()
        self.pool, self.stats = lt.build_pool(self.replies, {"exclude_op": True})

    def test_deterministic(self):
        a = lt.run_draw(self.pool, [{"name": "KFC", "count": 150}], "00ff", 50, False, False)
        b = lt.run_draw(self.pool, [{"name": "KFC", "count": 150}], "00ff", 50, False, False)
        self.assertEqual([w["key"] for w in a["winners"]], [w["key"] for w in b["winners"]])
        self.assertEqual(lt.result_fingerprint(a["winners"]), lt.result_fingerprint(b["winners"]))

    def test_different_seed_differs(self):
        a = lt.run_draw(self.pool, [{"name": "KFC", "count": 150}], "aa", 0, False, False)
        b = lt.run_draw(self.pool, [{"name": "KFC", "count": 150}], "bb", 0, False, False)
        self.assertNotEqual([w["key"] for w in a["winners"]], [w["key"] for w in b["winners"]])

    def test_no_duplicates_and_count(self):
        res = lt.run_draw(self.pool, [{"name": "KFC", "count": 150}], "1234", 50, False, False)
        keys = [w["key"] for w in res["winners"]]
        self.assertEqual(len(keys), 150)
        self.assertEqual(len(set(keys)), 150)
        self.assertEqual(res["shortfall"], 0)
        self.assertEqual(len(res["backup"]), 50)
        self.assertFalse(set(keys) & {b["key"] for b in res["backup"]})

    def test_multi_prize_no_repeat(self):
        prizes = [{"name": "KFC", "count": 100}, {"name": "可乐", "count": 50}]
        res = lt.run_draw(self.pool, prizes, "beef", 10, False, False)
        keys = [w["key"] for w in res["winners"]]
        self.assertEqual(len(keys), 150)
        self.assertEqual(len(set(keys)), 150)

    def test_allow_repeat(self):
        prizes = [{"name": "A", "count": 300}, {"name": "B", "count": 300}]
        res = lt.run_draw(self.pool, prizes, "cafe", 0, True, False)
        self.assertEqual(len(res["winners"]), 600)
        self.assertGreater(len({w["key"] for w in res["winners"]}), 300)

    def test_shortfall(self):
        res = lt.run_draw(self.pool, [{"name": "KFC", "count": 1000}], "d00d", 0, False, False)
        self.assertEqual(len(res["winners"]), len(self.pool))
        self.assertEqual(res["shortfall"], 1000 - len(self.pool))

    def test_weighted(self):
        res = lt.run_draw(self.pool, [{"name": "KFC", "count": 5}], "feed", 0, False, True)
        self.assertEqual(len(res["winners"]), 5)
        self.assertEqual(len({w["key"] for w in res["winners"]}), 5)

    def test_fingerprints(self):
        f1 = lt.pool_fingerprint(self.pool)
        f2 = lt.pool_fingerprint(list(reversed(self.pool)))
        self.assertEqual(f1, f2)
        self.assertEqual(len(lt.input_fingerprint(self.replies)), 64)


class RandomTest(unittest.TestCase):
    def test_randbelow_uniform(self):
        rng = lt.SplitMix64("c0ffee")
        bins = [0] * 200
        for _ in range(200000):
            bins[rng.randbelow(200)] += 1
        expected = 1000.0
        chi2 = sum((b - expected) ** 2 / expected for b in bins)
        self.assertLess(chi2, 300, "chi2=%s 分布异常" % chi2)
        self.assertTrue(all(600 < b < 1400 for b in bins))

    def test_shuffle_coverage(self):
        pool = [{"key": "k%02d" % i, "floor": i, "user_name": "u%d" % i,
                 "nickname": "", "user_id": i, "replies": 1, "key_kind": "uid"}
                for i in range(60)]
        seen = set()
        for i in range(1200):
            res = lt.run_draw(pool, [{"name": "x", "count": 1}], "seed%04d" % i, 0, False, False)
            seen.add(res["winners"][0]["key"])
        self.assertEqual(len(seen), 60)

    def test_randbelow_rejects_bad(self):
        with self.assertRaises(ValueError):
            lt.SplitMix64("01").randbelow(0)



class PcApiSignTest(unittest.TestCase):
    """逆向出来的签名算法必须和线上抓到的请求逐字节一致。"""

    def test_sign_matches_captured_request(self):
        params = {
            "pn": "1", "lz": "0", "r": "2", "mark_type": "0", "back": "0", "fr": "frs",
            "kz": "11154226751", "session_request_times": "1",
            "tbs": "3128d62bec7373df1793644775", "subapp_type": "pc", "_client_type": "20",
        }
        self.assertEqual(tp.pc_sign(params), "e4e93d5905a2b4a311d495189355c484")

    def test_sign_depends_on_every_param(self):
        base = {"pn": "1", "kz": "1", "subapp_type": "pc", "_client_type": "20"}
        a = tp.pc_sign(base)
        b = tp.pc_sign(dict(base, pn="2"))
        self.assertNotEqual(a, b)

    def test_client_salt_differs(self):
        base = {"a": "1"}
        self.assertNotEqual(tp.pc_sign(base), tp.pc_sign(base, "tiebaclient!!!"))

    def test_content_text_shapes(self):
        self.assertEqual(tp._content_text([{"type": 0, "text": "a"}, {"type": 0, "text": "b"}]), "ab")
        self.assertEqual(tp._content_text("x<br/>y"), "x\ny")
        self.assertEqual(tp._content_text(None), "")
        # 接口真实分段：2 表情（文本在 c）、3 图片、4 @人、10 语音
        self.assertEqual(tp._content_text([{"type": 2, "text": "image_emoticon16", "c": "阴险"}]), "阴险")
        self.assertEqual(tp._content_text([{"type": 3, "cdn_src": "https://x/y.png"}]), "[图片]")
        self.assertEqual(tp._content_text([{"type": 4, "text": "@信仰", "uid": 1}]), "@信仰")
        self.assertEqual(tp._content_text([{"type": 10, "voice_md5": "abc"}]), "[语音]")
        # 未知类型 / 脏数据不能炸，也不能把表情代码漏进正文
        self.assertEqual(tp._content_text([{"type": 99}, "raw", None, {"type": 0}]), "raw")



class ReportTest(unittest.TestCase):
    def test_render(self):
        replies = make_replies(60, 40)
        pool, _ = lt.build_pool(replies, {"exclude_op": True})
        res = lt.run_draw(pool, [{"name": "KFC", "count": 5}], "ab12", 3, False, False)
        proof = {
            "created_at": "2026-11-03T02:30:00+08:00", "tid": 123, "source": "x",
            "prizes": [{"name": "KFC", "count": 5}], "seed": "ab12",
            "algorithm": lt.ALGORITHM, "stats": {"total_replies": 60, "unique_users": 39,
                                                 "duplicate_hits": 0, "keymix": {"user_id": 60}},
            "input_sha256": "a" * 64, "result_sha256": "b" * 64,
            "winners": res["winners"], "backup": res["backup"], "shortfall": 0,
        }
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "r.html"
            rp.render(proof, out)
            text = out.read_text(encoding="utf-8")
        self.assertIn("中奖名单", text)
        self.assertIn(res["winners"][0]["user_name"], text)
        self.assertIn("ab12", text)


class CliTest(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-B", str(ROOT / "lottery.py")] + list(args),
                              cwd=str(ROOT), capture_output=True, text=True)

    def test_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "replies.jsonl"
            r = self.run_cli("collect", "--html", str(FIX / "thread_p1.html"),
                             "--tid", "123", "--out", str(data))
            self.assertEqual(r.returncode, 0, r.stderr)

            r = self.run_cli("stats", "--input", str(data), "--exclude-op")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("去重后参与人", r.stdout)

            r = self.run_cli("draw", "--input", str(data), "--prize", "KFC=3",
                             "--backup", "1", "--exclude-op", "--out", str(Path(tmp) / "res"),
                             "--tid", "123", "--seed", "deadbeef")
            self.assertEqual(r.returncode, 0, r.stderr)
            dirs = list((Path(tmp) / "res").iterdir())
            self.assertEqual(len(dirs), 1)
            for name in ("winners.csv", "backup.csv", "participants.csv", "proof.json",
                         "winners.md", "report.html"):
                self.assertTrue((dirs[0] / name).exists(), name)

            proof = json.loads((dirs[0] / "proof.json").read_text(encoding="utf-8"))
            self.assertEqual(len(proof["winners"]), 3)
            self.assertEqual(proof["seed"], "deadbeef")
            self.assertEqual(proof["algorithm"], lt.ALGORITHM)

            r = self.run_cli("verify", "--proof", str(dirs[0] / "proof.json"), "--input", str(data))
            self.assertEqual(r.returncode, 0, r.stdout)
            self.assertIn("复核通过", r.stdout)

    def test_verify_detects_tamper(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "replies.jsonl"
            self.run_cli("collect", "--html", str(FIX / "thread_p1.html"), "--out", str(data))
            self.run_cli("draw", "--input", str(data), "--prize", "KFC=2", "--exclude-op",
                         "--out", str(Path(tmp) / "res"), "--seed", "1234")
            proof_path = next((Path(tmp) / "res").glob("*/proof.json"))

            lines = data.read_text(encoding="utf-8").splitlines()
            rec = json.loads(lines[1])
            rec["user_id"] = 999999
            lines[1] = json.dumps(rec, ensure_ascii=False, sort_keys=True)
            data.write_text("\n".join(lines) + "\n", encoding="utf-8")

            r = self.run_cli("verify", "--proof", str(proof_path), "--input", str(data))
            self.assertEqual(r.returncode, 2, r.stdout)
            self.assertIn("复核失败", r.stdout)


class PerfTest(unittest.TestCase):
    def test_1000_replies_fast(self):
        import time
        replies = make_replies(1000, 800)
        t0 = time.time()
        pool, stats = lt.build_pool(replies, {"exclude_op": True})
        res = lt.run_draw(pool, [{"name": "KFC", "count": 150}], "perf", 50, False, False)
        elapsed = time.time() - t0
        # 800 个用户里 1 楼楼主（user001，同时在 801 楼有回复）被完整剔除
        self.assertEqual(stats["unique_users"], 799)
        self.assertEqual(stats["excluded_op"], 2)
        self.assertEqual(len(res["winners"]), 150)
        self.assertLess(elapsed, 0.5, "1000 条耗时 %.3fs" % elapsed)


class SeedAndVersionRegressionTest(unittest.TestCase):
    def test_v2_long_hex_seeds_are_distinct(self):
        # 128-bit (new_seed 长度) 与 256-bit hex，低 64 位相同、高位不同
        s128_a = "1111111111111111" + "0" * 16
        s128_b = "2222222222222222" + "0" * 16
        self.assertNotEqual(lt.SplitMix64(s128_a).state, lt.SplitMix64(s128_b).state)
        self.assertEqual(
            lt.SplitMix64(s128_a, legacy_v1=True).state,
            lt.SplitMix64(s128_b, legacy_v1=True).state,
        )

        s256_a = "a" * 48 + "0" * 16
        s256_b = "b" * 48 + "0" * 16
        self.assertNotEqual(lt.SplitMix64(s256_a).state, lt.SplitMix64(s256_b).state)

        pool = [{"key": "uid:%d" % i, "floor": i, "user_name": "u%d" % i,
                 "nickname": "n%d" % i, "user_id": i, "replies": 1, "key_kind": "user_id"}
                for i in range(1, 51)]
        r_a = lt.run_draw(pool, [{"name": "P", "count": 10}], s256_a)
        r_b = lt.run_draw(pool, [{"name": "P", "count": 10}], s256_b)
        self.assertNotEqual([w["key"] for w in r_a["winners"]], [w["key"] for w in r_b["winners"]])

    def test_randbelow_upper_bound(self):
        rng = lt.SplitMix64("01")
        with self.assertRaises(ValueError):
            rng.randbelow(1 << 64)
        with self.assertRaises(ValueError):
            rng.randbelow(-5)

    def test_v2_pool_fingerprint_binds_replies_and_no_delimiter_collision(self):
        p1 = [{"key": "a|1", "floor": 2, "replies": 1}]
        p2 = [{"key": "a", "floor": 12, "replies": 1}]
        self.assertNotEqual(lt.pool_fingerprint(p1), lt.pool_fingerprint(p2))

        p_low = [{"key": "uid:1", "floor": 2, "replies": 1}]
        p_high = [{"key": "uid:1", "floor": 2, "replies": 9}]
        self.assertNotEqual(lt.pool_fingerprint(p_low), lt.pool_fingerprint(p_high))
        # v1 不包含 replies
        self.assertEqual(
            lt.pool_fingerprint(p_low, legacy_v1=True),
            lt.pool_fingerprint(p_high, legacy_v1=True),
        )

    def test_v2_allow_repeat_duplicate_prize_and_backup_name_distinct(self):
        pool = [{"key": "uid:%d" % i, "floor": i, "user_name": "u%d" % i,
                 "nickname": "n%d" % i, "user_id": i, "replies": 1, "key_kind": "user_id"}
                for i in range(1, 41)]
        prizes = [{"name": "backup", "count": 10}, {"name": "backup", "count": 10}]
        res = lt.run_draw(pool, prizes, "deadbeef", backup_count=5, allow_repeat=True)
        first_10 = [w["key"] for w in res["winners"][:10]]
        next_10 = [w["key"] for w in res["winners"][10:]]
        self.assertNotEqual(first_10, next_10)

    def test_verify_v1_legacy_proof_compat(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "replies.jsonl"
            recs = tp.parse_html_file(str(FIX / "thread_p1.html"))
            tp.write_jsonl(recs, str(data))

            opts = {
                "exclude_op": True,
                "floor_range": None,
                "require_keyword": "",
                "min_length": 0,
                "blacklist": [],
                "weight_by_replies": False,
            }
            participants, stats = lt.build_pool(recs, opts)
            # 32 位 hex seed：v1 截断低 64 位，v2 走 SHA-256，用于验证版本分派正确
            seed = "1234567890abcdef" + "fedcba0987654321"
            prizes = [{"name": "KFC", "count": 2}, {"name": "可乐", "count": 1}]
            res = lt.run_draw(participants, prizes, seed, 1, True, False, legacy_v1=True)
            v1_proof = {
                "version": 1,
                "created_at": "2026-11-01T12:00:00+08:00",
                "tid": 42,
                "source": str(data),
                "prizes": prizes,
                "seed": seed,
                "algorithm": lt.ALGORITHM_V1,
                "allow_repeat": True,
                "backup_count": 1,
                "shortfall": res["shortfall"],
                "options": opts,
                "stats": stats,
                "input_sha256": lt.input_fingerprint(recs),
                "pool_sha256": lt.pool_fingerprint(participants, legacy_v1=True),
                "result_sha256": lt.result_fingerprint(res["winners"], legacy_v1=True),
                "winners": res["winners"],
                "backup": res["backup"],
            }
            proof_path = Path(tmp) / "v1_proof.json"
            proof_path.write_text(json.dumps(v1_proof, ensure_ascii=False), encoding="utf-8")

            r = subprocess.run(
                [sys.executable, "-B", str(ROOT / "lottery.py"), "verify", "--proof", str(proof_path)],
                cwd=str(ROOT), capture_output=True, text=True,
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("复核通过", r.stdout)


class VerifyHardeningTest(unittest.TestCase):
    def _make_valid_draw(self, tmp: Path):
        data = tmp / "replies.jsonl"
        r = subprocess.run(
            [sys.executable, "-B", str(ROOT / "lottery.py"), "collect",
             "--html", str(FIX / "thread_p1.html"), "--out", str(data)],
            cwd=str(ROOT), capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run(
            [sys.executable, "-B", str(ROOT / "lottery.py"), "draw",
             "--input", str(data), "--prize", "KFC=2", "--backup", "2",
             "--exclude-op", "--out", str(tmp / "res"), "--seed", "cafe1234"],
            cwd=str(ROOT), capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        proof_path = next((tmp / "res").glob("*/proof.json"))
        return data, proof_path

    def _run_verify(self, proof_path: Path, data: Path = None):
        cmd = [sys.executable, "-B", str(ROOT / "lottery.py"), "verify", "--proof", str(proof_path)]
        if data is not None:
            cmd.extend(["--input", str(data)])
        return subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)

    def test_verify_detects_winner_field_tampers(self):
        for field, bad_val in [("user_name", "fake_user"), ("floor", 999), ("prize", "FAKE")]:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as tmp:
                data, proof_path = self._make_valid_draw(Path(tmp))
                proof = json.loads(proof_path.read_text(encoding="utf-8"))
                proof["winners"][0][field] = bad_val
                proof_path.write_text(json.dumps(proof, ensure_ascii=False), encoding="utf-8")
                r = self._run_verify(proof_path, data)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("复核失败", r.stdout)

    def test_verify_detects_backup_shortfall_and_algorithm_tamper(self):
        with tempfile.TemporaryDirectory() as tmp:
            data, proof_path = self._make_valid_draw(Path(tmp))
            base = json.loads(proof_path.read_text(encoding="utf-8"))

            # 篡改 backup
            p = json.loads(json.dumps(base))
            p["backup"][0]["user_name"] = "tampered_backup"
            proof_path.write_text(json.dumps(p, ensure_ascii=False), encoding="utf-8")
            r = self._run_verify(proof_path, data)
            self.assertEqual(r.returncode, 2, r.stdout)
            self.assertIn("候补名单", r.stdout)

            # 篡改 shortfall
            p = json.loads(json.dumps(base))
            p["shortfall"] = 3
            proof_path.write_text(json.dumps(p, ensure_ascii=False), encoding="utf-8")
            r = self._run_verify(proof_path, data)
            self.assertEqual(r.returncode, 2, r.stdout)
            self.assertIn("缺口记录", r.stdout)

            # 篡改 algorithm
            p = json.loads(json.dumps(base))
            p["algorithm"] = "unknown/v99"
            proof_path.write_text(json.dumps(p, ensure_ascii=False), encoding="utf-8")
            r = self._run_verify(proof_path, data)
            self.assertEqual(r.returncode, 2, r.stdout)
            self.assertIn("算法版本", r.stdout)

    def test_verify_empty_source_fails_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, proof_path = self._make_valid_draw(Path(tmp))
            proof = json.loads(proof_path.read_text(encoding="utf-8"))
            proof["source"] = ""
            proof_path.write_text(json.dumps(proof, ensure_ascii=False), encoding="utf-8")
            r = self._run_verify(proof_path)
            self.assertNotEqual(r.returncode, 0)
            self.assertNotIn("Traceback", r.stderr)
            self.assertIn("--input", r.stderr)

    def test_verify_corrupt_proof_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "proof.json"
            bad.write_text("{not json", encoding="utf-8")
            r = self._run_verify(bad)
            self.assertNotEqual(r.returncode, 0)
            self.assertNotIn("Traceback", r.stderr)


class OutputSecurityAndCliTest(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-B", str(ROOT / "lottery.py")] + list(args),
                              cwd=str(ROOT), capture_output=True, text=True)

    def test_csv_formula_injection_escaped(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "winners.csv"
            winners = [
                {"seq": 1, "prize": "=1+1", "floor": 2, "user_name": "+cmd|' /C calc'!A0",
                 "nickname": "-2+3", "user_id": 10, "replies": 1},
                {"seq": 2, "prize": "@SUM(A1)", "floor": 3, "user_name": "\tbad",
                 "nickname": "normal", "user_id": 11, "replies": 1},
            ]
            lt.write_winners_csv(p, winners)
            rows = list(csv.reader(io.StringIO(p.read_text(encoding="utf-8-sig"), newline="")))
            self.assertEqual(rows[1][1], "'=1+1")
            self.assertEqual(rows[1][3], "'+cmd|' /C calc'!A0")
            self.assertEqual(rows[1][4], "'-2+3")
            self.assertEqual(rows[2][1], "'@SUM(A1)")
            self.assertEqual(rows[2][3], "'\tbad")
            self.assertEqual(rows[2][4], "normal")

    def test_report_xss_escaped_and_pool_sha_rendered(self):
        proof = {
            "created_at": "2026-11-03T02:30:00+08:00",
            "tid": 123,
            "source": "<script>src()</script>",
            "prizes": [{"name": "<b>KFC</b>", "count": 1}],
            "seed": "ab12<script>",
            "algorithm": lt.ALGORITHM,
            "stats": {
                "total_replies": "<script>alert(1)</script>",
                "unique_users": "<img src=x onerror=alert(2)>",
                "duplicate_hits": 0,
                "keymix": {"user_id": 1},
            },
            "input_sha256": "a" * 64,
            "pool_sha256": "c" * 64,
            "result_sha256": "b" * 64,
            "winners": [{"seq": 1, "prize": "KFC", "floor": 2, "user_name": "<script>u</script>",
                         "nickname": "nick", "user_id": 1, "replies": 1}],
            "backup": [],
            "shortfall": 0,
        }
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "r.html"
            rp.render(proof, str(out))
            html_text = out.read_text(encoding="utf-8")
        self.assertNotIn("<script>alert(1)</script>", html_text)
        self.assertNotIn("<img src=x onerror=alert(2)>", html_text)
        self.assertNotIn("<script>u</script>", html_text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_text)
        self.assertIn("&lt;img src=x onerror=alert(2)&gt;", html_text)
        self.assertIn("c" * 64, html_text)
        self.assertIn('rel="noopener noreferrer"', html_text)

    def test_winners_md_escapes_pipes_backticks_and_has_pool_sha(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "winners.md"
            proof = {
                "created_at": "2026-11-03T02:30:00+08:00",
                "prizes": [{"name": "A|B", "count": 1}],
                "stats": {"total_replies": 5, "unique_users": 3},
                "seed": "my`seed`123",
                "input_sha256": "1" * 64,
                "pool_sha256": "2" * 64,
                "result_sha256": "3" * 64,
            }
            winners = [{"seq": 1, "prize": "A|B", "floor": 2, "user_name": "u|1\nnext", "nickname": "n|1"}]
            lt.write_winners_md(p, winners, proof)
            text = p.read_text(encoding="utf-8")
        self.assertIn("``my`seed`123``", text)
        self.assertIn("1" * 64, text)
        self.assertIn("2" * 64, text)
        self.assertIn("3" * 64, text)
        self.assertIn("| 1 | A\\|B | 2 | u\\|1 next | n\\|1 |", text)

    def test_dry_run_allow_repeat_and_shortfall(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "replies.jsonl"
            out_dir = Path(tmp) / "res"
            self.run_cli("collect", "--html", str(FIX / "thread_p1.html"), "--out", str(data))
            # exclude_op 后仅 4 人；两个奖品各抽 5 份且 allow_repeat=True -> 每个奖品缺 1 份，总缺口 2 份
            r = self.run_cli(
                "draw", "--input", str(data), "--exclude-op", "--dry-run", "--allow-repeat",
                "--prize", "一等奖=5", "--prize", "二等奖=5", "--seed", "MyCaseSeed!",
                "--out", str(out_dir),
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("一等奖", r.stdout)
            self.assertIn("二等奖", r.stdout)
            self.assertIn("缺 2 份", r.stdout)
            self.assertIn("MyCaseSeed!", r.stdout)
            self.assertFalse(out_dir.exists())

    def test_cli_validation_and_tid_url(self):
        self.assertEqual(lt._parse_tid_arg("https://tieba.baidu.com/p/12345"), 12345)
        self.assertEqual(lt._parse_tid_arg("http://tieba.baidu.com/p/98765?pn=2"), 98765)
        self.assertEqual(lt._parse_tid_arg("11154226751"), 11154226751)
        with self.assertRaises(SystemExit):
            lt.parse_prizes(["KFC=0"])
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "replies.jsonl"
            self.run_cli("collect", "--html", str(FIX / "thread_p1.html"),
                         "--tid", "https://tieba.baidu.com/p/12345", "--out", str(data))
            recs = tp.read_jsonl(str(data))
            self.assertEqual(recs[0]["tid"], 12345)

            for bad_args in [
                ("draw", "--input", str(data), "--prize", "KFC=0"),
                ("draw", "--input", str(data), "--backup", "-1"),
                ("draw", "--input", str(data), "--min-length", "-1"),
                ("collect", "--tid", "-5"),
                ("collect", "--tid", "123", "--delay", "-1"),
                ("collect", "--text", str(Path(tmp) / "nope.txt")),
                ("collect", "--csv", str(Path(tmp) / "nope.csv")),
            ]:
                r = self.run_cli(*bad_args)
                self.assertNotEqual(r.returncode, 0, bad_args)

    def test_load_blacklist_and_cookie_and_pool_edge_cases(self):
        with self.assertRaises(SystemExit):
            lt.load_blacklist("nonexistent_black.txt")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                lt.load_blacklist(tmp)
            # 多行/注释裸 BDUSS 不保留换行
            ck = Path(tmp) / "cookie.txt"
            ck.write_text("# comment\r\nMY_BDUSS_PART1\r\nMY_BDUSS_PART2\r\n", encoding="utf-8")
            cookie_val = lt.load_cookie(str(ck))
            self.assertEqual(cookie_val, "BDUSS=MY_BDUSS_PART1MY_BDUSS_PART2")
            self.assertNotIn("\r", cookie_val)
            self.assertNotIn("\n", cookie_val)

            # 目录 collect 支持大写 .HTML
            html_dir = Path(tmp) / "pages"
            html_dir.mkdir()
            (html_dir / "PAGE1.HTML").write_text(
                (FIX / "thread_p1.html").read_text(encoding="utf-8"), encoding="utf-8"
            )
            out_jsonl = Path(tmp) / "out.jsonl"
            r = self.run_cli("collect", "--html", str(html_dir), "--out", str(out_jsonl))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(len(tp.read_jsonl(str(out_jsonl))), 7)

        # build_pool: floor=0 被正楼层替换且更新 first_date；字符串 floor/user_id 不报错；空黑名单项不误杀
        replies = [
            {"floor": "1", "user_id": "10", "user_name": "op", "nickname": "OP", "content": "hi", "date": "2026-01-01", "_is_op": True},
            {"floor": "5", "user_id": "10", "user_name": "op", "nickname": "OP", "content": "again", "date": "2026-01-05", "_is_op": False},
            {"floor": 0, "user_id": "20", "user_name": "alice", "nickname": "A", "content": "c1", "date": "2026-01-09", "_is_op": False},
            {"floor": "3", "user_id": "20", "user_name": "alice", "nickname": "A", "content": "c2", "date": "2026-01-02", "_is_op": False},
            {"floor": 4, "user_id": 0, "user_name": "", "nickname": "anon", "content": "c3", "date": "2026-01-03", "_is_op": False},
        ]
        pool, stats = lt.build_pool(replies, {"exclude_op": True, "blacklist": ["", "   "]})
        self.assertEqual(stats["excluded_op"], 2)
        self.assertEqual(stats["blacklisted"], 0)
        alice = [p for p in pool if p["user_name"] == "alice"][0]
        self.assertEqual(alice["floor"], 3)
        self.assertEqual(alice["first_date"], "2026-01-02")


class TiebaParseRegressionTest(unittest.TestCase):
    def test_fetch_pc_api_string_error_codes_and_no_silent_truncate(self):
        logs = []
        sync_calls = []

        def fake_sync(tid, cookie="", timeout=15.0):
            sync_calls.append(1)
            return "tbs_%d" % len(sync_calls)

        page_calls = []

        def fake_page(tid, pn, tbs, cookie="", r=1, timeout=20.0):
            page_calls.append((pn, tbs))
            if pn == 1:
                return {
                    "error_code": "0",
                    "page": {"total_page": "3"},
                    "thread": {"author": {"id": 100}},
                    "user_list": [{"id": 101, "name": "u1", "name_show": "U1", "portrait": "p1"}],
                    "post_list": [{"id": 1001, "floor": 2, "author_id": 101, "time": 1700000000,
                                   "content": [{"type": "0", "text": "a < b > c"}, {"type": 1, "link": "https://x.cn"}, {"type": 18, "text": "#话题#"}]}],
                }
            if pn == 2:
                # 首次采集刷新 tbs 后仍失败，第二次采集恢复。
                if len(sync_calls) > 2:
                    return {"error_code": "0", "post_list": [{"id": 1003, "floor": 4, "author_id": 103}]}
                if tbs == "tbs_1":
                    return {"error_code": "110001", "error_msg": "tbs expired"}
                return {"error_code": "403001", "error_msg": "rate limit"}
            if pn == 3:
                return {
                    "error_code": "0",
                    "user_list": [{"id": 102, "name": "u2", "name_show": "U2", "portrait": "p2"}],
                    "post_list": [{"id": 1002, "floor": 3, "author_id": 102, "time": 0,
                                   "content": [{"type": 9, "text": "13800000000"}]}],
                }
            return {"error_code": 0, "post_list": []}

        with mock.patch.object(tp, "pc_sync_tbs", side_effect=fake_sync), \
             mock.patch.object(tp, "pc_page", side_effect=fake_page):
            with self.assertRaisesRegex(tp.ParseError, "抓取失败页.*2"):
                tp.fetch_pc_api(999, delay=0.0, log=logs.append)
            self.assertEqual(len(sync_calls), 2)
            self.assertEqual([pn for pn, _ in page_calls], [1, 2, 2, 3])
            recs = tp.fetch_pc_api(999, delay=0.0, log=logs.append)

        # 第 2 页刷新了 tbs 并重试，第 3 页仍被抓取（没有因第 2 页 got==0 截断）
        self.assertEqual([r["user_name"] for r in recs], ["u1", "u2", ""])
        self.assertEqual(recs[0]["content"], "a < b > chttps://x.cn#话题#")
        self.assertEqual(recs[1]["date"], "")
        self.assertEqual(recs[1]["content"], "13800000000")
        self.assertTrue(any("抓取失败" in msg for msg in logs))

    def test_fetch_json_wraps_socket_timeout_and_block_page(self):
        req = urllib.request.Request("https://tieba.baidu.com/c/s/pc/sync")
        with mock.patch.object(tp._HTTP_OPENER, "open", side_effect=socket.timeout("timed out")), \
             mock.patch.object(tp.time, "sleep"):
            with self.assertRaises(tp.ParseError):
                tp._fetch_json(req, retries=2)

        class _FakeResp:
            def __init__(self, body: bytes):
                self._body = body
            def read(self, n=-1):
                return self._body[:n] if n >= 0 else self._body
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        with mock.patch.object(tp._HTTP_OPENER, "open", return_value=_FakeResp("<html>百度安全验证</html>".encode("utf-8"))):
            with self.assertRaises(tp.ParseError) as ctx:
                tp._fetch_json(req, retries=0)
            self.assertIn("百度安全验证", str(ctx.exception))

    def test_safe_redirect_handler_strips_cookie_and_blocks_ssrf_and_schemes(self):
        handler = tp._SafeRedirectHandler()
        req = urllib.request.Request(
            "https://tieba.baidu.com/c/f/pb/page_pc",
            headers={"Cookie": "BDUSS=secret", "Authorization": "Bearer topsecret"},
        )
        # 1) 允许域名的跨子域重定向必须剥离 Cookie 与 Authorization
        fake_pub_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with mock.patch.object(tp.socket, "getaddrinfo", return_value=fake_pub_addr):
            new_req = handler.redirect_request(req, None, 302, "Found", {}, "https://m.baidu.com/other")
        self.assertNotIn("Cookie", new_req.headers)
        self.assertNotIn("Cookie", new_req.unredirected_hdrs)
        self.assertNotIn("Authorization", new_req.headers)
        self.assertNotIn("Authorization", new_req.unredirected_hdrs)

        # 2) 非允许外部域名、非 http/https、私网/回环/云元数据 IP 全部拒绝
        for bad_url in (
            "https://evil.example.com/steal",
            "file:///etc/passwd",
            "http://127.0.0.1/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/secret",
        ):
            with self.subTest(bad_url=bad_url), self.assertRaises(urllib.error.URLError):
                handler.redirect_request(req, None, 302, "Found", {}, bad_url)

        # 3) 白名单域名 DNS 解析到回环/元数据 IP（DNS Rebinding）同样必须拒绝
        for bad_ip in ("127.0.0.1", "169.254.169.254", "10.0.0.5"):
            fake_priv = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (bad_ip, 443))]
            with self.subTest(bad_ip=bad_ip), \
                    mock.patch.object(tp.socket, "getaddrinfo", return_value=fake_priv), \
                    self.assertRaises(urllib.error.URLError):
                handler.redirect_request(req, None, 302, "Found", {}, "https://m.baidu.com/rebind")

    def test_fetch_pc_api_honors_stop_event_and_read_jsonl_limits(self):
        import threading

        stop_ev = threading.Event()
        pages_hit = []

        def fake_sync(tid, cookie="", timeout=15.0, stop_event=None):
            return "tbs1"

        def fake_page(tid, pn, tbs, cookie="", r=1, timeout=20.0, stop_event=None):
            pages_hit.append(pn)
            if pn == 1:
                stop_ev.set()
                return {
                    "error_code": 0,
                    "page": {"total_page": 10},
                    "thread": {"author": {"id": 1}},
                    "user_list": [{"id": 2, "name": "u2"}],
                    "post_list": [{"id": 101, "floor": 2, "author_id": 2, "time": 1700000000, "content": []}],
                }
            raise AssertionError("Should have stopped before page 2")

        with mock.patch.object(tp, "pc_sync_tbs", side_effect=fake_sync), \
             mock.patch.object(tp, "pc_page", side_effect=fake_page):
            with self.assertRaises(tp.ParseError):
                tp.fetch_pc_api(999, delay=0.0, stop_event=stop_ev)
        self.assertEqual(pages_hit, [1])

        # read_jsonl 行数与字节护栏
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "many.jsonl"
            p.write_text('{"floor":1}\n{"floor":2}\n{"floor":3}\n', encoding="utf-8")
            with self.assertRaises(tp.ParseError):
                tp.read_jsonl(str(p), max_lines=2)
            with self.assertRaises(tp.ParseError):
                tp.read_jsonl(str(p), max_bytes=16)

    def test_non_negative_float_rejects_inf_and_pick_out_dir_matches_web_slug(self):
        import argparse
        from toolbox.lottery_service import DRAW_SLUG_RE

        parser_fn = lt._non_negative_float("--delay")
        for bad in ("inf", "-inf", "nan", "-0.1"):
            with self.subTest(bad=bad), self.assertRaises(argparse.ArgumentTypeError):
                parser_fn(bad)

        with tempfile.TemporaryDirectory() as tmp:
            d = lt.pick_out_dir(Path(tmp), [{"name": "Café カフェ 瑞幸", "count": 5}])
            self.assertRegex(d.name, DRAW_SLUG_RE)

    def test_round_inherits_state_params_uses_relative_source_and_campaign_lock(self):
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "replies.jsonl"
            tp.write_jsonl(make_replies(40, 30), str(data))
            camp = Path(tmp) / "camp_inherit"

            # 第 1 轮传 --prize / --total / --per-round
            r1 = subprocess.run(
                [sys.executable, "-B", str(ROOT / "lottery.py"), "round",
                 "--input", str(data), "--tid", "11256017820",
                 "--prize", "生椰拿铁", "--total", "10", "--per-round", "4",
                 "--exclude-op", "--campaign-dir", str(camp)],
                cwd=str(ROOT), capture_output=True, text=True,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            p1 = json.loads((camp / "round_01" / "proof.json").read_text(encoding="utf-8"))
            self.assertEqual(p1["source"], "replies.jsonl")

            # 第 2 轮省略 --prize / --total / --per-round，应沿用 state.json 而非重置为默认值
            r2 = subprocess.run(
                [sys.executable, "-B", str(ROOT / "lottery.py"), "round",
                 "--input", str(data), "--tid", "11256017820",
                 "--exclude-op", "--campaign-dir", str(camp)],
                cwd=str(ROOT), capture_output=True, text=True,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            state = json.loads((camp / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["prize"], "生椰拿铁")
            self.assertEqual(state["total"], 10)
            self.assertEqual(state["per_round"], 4)
            self.assertEqual(len(state["winners"]), 8)

            # 不带 --input 复核相对 source 的 proof.json 应通过
            ver = subprocess.run(
                [sys.executable, "-B", str(ROOT / "lottery.py"), "verify",
                 "--proof", str(camp / "round_01" / "proof.json")],
                cwd=str(ROOT), capture_output=True, text=True,
            )
            self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)

            # campaign_lock 互斥校验
            in_crit = [0]
            overlap = [False]

            def worker():
                with lt.campaign_lock(camp):
                    in_crit[0] += 1
                    if in_crit[0] > 1:
                        overlap[0] = True
                    import time
                    time.sleep(0.03)
                    in_crit[0] -= 1

            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertFalse(overlap[0])

    def test_map_headers_and_multiline_csv(self):
        m = tp._map_headers(["楼层", "用户ID", "昵称", "内容"])
        self.assertEqual(m.get("user_id"), "用户ID")
        self.assertNotIn("user_name", m)
        self.assertEqual(m.get("nickname"), "昵称")

        m2 = tp._map_headers(["post_id", "昵称", "内容"])
        self.assertNotIn("user_name", m2)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "multi.csv"
            p.write_text('楼层,用户名,内容\n2,alice,"第一行\n第二行"\n3,bob,正常\n', encoding="utf-8")
            recs = tp.parse_csv_file(str(p))
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[0]["content"], "第一行\n第二行")

    def test_read_jsonl_bom_and_corrupt_line_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "bom.jsonl"
            good.write_bytes(b"\xef\xbb\xbf" + b'{"floor": 1, "user_name": "a"}\n')
            recs = tp.read_jsonl(str(good))
            self.assertEqual(len(recs), 1)

            bad = Path(tmp) / "bad.jsonl"
            bad.write_text('{"floor": 1}\n{corrupt json\n', encoding="utf-8")
            with self.assertRaises(tp.ParseError) as ctx:
                tp.read_jsonl(str(bad))
            self.assertIn("2", str(ctx.exception))

    def test_parse_pages_spec_clamping_and_validation(self):
        self.assertEqual(tp.parse_pages_spec("1-1000000000", total_if_unknown=5), [1, 2, 3, 4, 5])
        self.assertEqual(tp.parse_pages_spec("2,4-5", total_if_unknown=10), [2, 4, 5])
        for bad in ("abc", "0", "-1", "5-2", "1-2-3", "1,,2", "   "):
            with self.subTest(bad=bad), self.assertRaises(tp.ParseError):
                tp.parse_pages_spec(bad, total_if_unknown=10)

    def test_clean_content_long_img_and_html_floor_rules(self):
        long_img = '<img src="https://example.com/' + ("a" * 300) + '.png" class="BDE_Image"/>'
        self.assertEqual(tp._clean_content("前" + long_img + "<Br />后"), "前\n后")

        # 单引号 tail-info + 共 N 楼不误判 + post_no 优先 + 楼主 _is_op 传播
        html = (
            "<html><body>"
            "<div class='l_post lz' data-field='{\"author\":{\"user_id\":1,\"user_name\":\"lz\"},"
            "\"content\":{\"post_id\":11,\"content\":\"主楼\"}}'></div>"
            "<span class='tail-info'>1楼</span>"
            "<div class='l_post' data-field='{\"author\":{\"user_id\":2,\"user_name\":\"u2\"},"
            "\"content\":{\"post_id\":12,\"post_no\":42,\"content\":\"用post_no\"}}'></div>"
            "<span class='tail-info'>共 7 楼</span>"
            "<div class='l_post' data-field='{\"author\":{\"user_id\":1,\"user_name\":\"lz\"},"
            "\"content\":{\"post_id\":13,\"content\":\"楼主后续\"}}'></div>"
            "<span class='tail-info'>43楼</span>"
            "</body></html>"
        )
        recs = tp.parse_html_text(html)
        self.assertEqual([r["floor"] for r in recs], [1, 42, 43])
        self.assertTrue(recs[0]["_is_op"])
        self.assertFalse(recs[1]["_is_op"])
        self.assertTrue(recs[2]["_is_op"])

    def test_parse_text_src_colon_and_numeric_username(self):
        text = "2楼 alice:\n123456 我要KFC\n5  eve 我也要\n"
        recs = tp.parse_text_text(text, src="clipboard")
        self.assertEqual(recs[0]["src"], "clipboard:1")
        self.assertEqual(recs[0]["floor"], 2)
        self.assertEqual(recs[0]["user_name"], "alice")
        self.assertEqual(recs[0]["content"], "")

        num_rec = [r for r in recs if r["user_name"] == "123456"][0]
        self.assertEqual(num_rec["content"], "我要KFC")
        self.assertEqual(num_rec["floor"], 3)

        eve = [r for r in recs if r["user_name"] == "eve"][0]
        self.assertEqual(eve["floor"], 5)

    def test_fmt_time_zero_and_dedupe_records_distinct_nicknames(self):
        self.assertEqual(tp._fmt_time(0), "")
        self.assertEqual(tp._fmt_time("0"), "")
        self.assertEqual(tp._fmt_time(None), "")

        recs = [
            {"floor": 2, "post_id": 0, "user_id": 0, "user_name": "", "nickname": "甲", "portrait": ""},
            {"floor": 2, "post_id": 0, "user_id": 0, "user_name": "", "nickname": "乙", "portrait": ""},
            {"floor": 2, "post_id": 0, "user_id": 0, "user_name": "", "nickname": "", "portrait": "p1"},
            {"floor": 2, "post_id": 0, "user_id": 0, "user_name": "", "nickname": "", "portrait": "p2"},
        ]
        self.assertEqual(len(tp.dedupe_records(recs)), 4)

        anon_recs = [
            {"floor": 2, "post_id": 0, "user_id": 0, "user_name": "", "nickname": "", "portrait": "", "content": "a"},
            {"floor": 2, "post_id": 0, "user_id": 0, "user_name": "", "nickname": "", "portrait": "", "content": "a"},
        ]
        self.assertEqual(len(tp.dedupe_records(anon_recs, fallback_index=True)), 2)

    def test_fetch_json_retries_5xx_and_enforces_size_limit(self):
        req = urllib.request.Request("https://tieba.baidu.com/c/s/pc/sync")

        class _FakeResp:
            def __init__(self, body: bytes):
                self._body = body
            def read(self, n=-1):
                return self._body[:n] if n >= 0 else self._body
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        err502 = urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b""))
        with mock.patch.object(tp._HTTP_OPENER, "open", side_effect=[err502, _FakeResp(b'{"ok":1}')]), \
             mock.patch.object(tp.time, "sleep"):
            self.assertEqual(tp._fetch_json(req, retries=2), {"ok": 1})

        oversized = _FakeResp(b"x" * (tp._MAX_RESPONSE_BYTES + 2))
        with mock.patch.object(tp._HTTP_OPENER, "open", return_value=oversized):
            with self.assertRaises(tp.ParseError):
                tp._fetch_json(req, retries=0)

    def test_pick_out_dir_slug_truncation_and_collision_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            long_prizes = [{"name": "超长奖品名称" * 20, "count": 10}]
            d1 = lt.pick_out_dir(Path(tmp), long_prizes)
            d2 = lt.pick_out_dir(Path(tmp), long_prizes)
            self.assertTrue(d1.is_dir())
            self.assertTrue(d2.is_dir())
            self.assertNotEqual(d1, d2)
            slug_part = d1.name.split("_", 1)[1]
            self.assertLessEqual(len(slug_part), 40)
            self.assertLessEqual(len(slug_part.encode("utf-8")), 120)


class RoundCampaignTest(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", str(ROOT / "lottery.py")] + list(args),
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )

    def test_multi_round_dedup_final_remainder_and_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "replies.jsonl"
            replies = make_replies(120, 80)
            replies[2]["nickname"] = "=HYPERLINK(\"http://evil\",\"bad\")"
            tp.write_jsonl(replies, str(data))
            camp = Path(tmp) / "camp"

            # 1) dry-run 不创建活动状态也不写文件
            r_dry = self.run_cli(
                "round", "--input", str(data), "--tid", "11256017820",
                "--prize", "瑞幸", "--total", "50", "--per-round", "20",
                "--backup", "3", "--exclude-op", "--campaign-dir", str(camp), "--dry-run",
            )
            self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
            self.assertIn("试运行", r_dry.stdout)
            self.assertFalse((camp / "state.json").exists())

            # 2) 连抽 3 轮：20 + 20 + 10 = 50（零重复）
            for expected_round, expected_count in ((1, 20), (2, 20), (3, 10)):
                res = self.run_cli(
                    "round", "--input", str(data), "--tid", "11256017820",
                    "--prize", "瑞幸", "--total", "50", "--per-round", "20",
                    "--backup", "3", "--exclude-op", "--campaign-dir", str(camp),
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                rdir = camp / ("round_%02d" % expected_round)
                self.assertTrue((rdir / "proof.json").is_file())
                self.assertTrue((rdir / "replies.jsonl").is_file())
                self.assertTrue((rdir / "tieba_post.txt").is_file())
                self.assertTrue((rdir / "report.html").is_file())
                proof = json.loads((rdir / "proof.json").read_text(encoding="utf-8"))
                self.assertEqual(len(proof["winners"]), expected_count)
                # 每一轮都可不传 --input 直接独立复核通过
                ver = self.run_cli("verify", "--proof", str(rdir / "proof.json"))
                self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
                self.assertIn("复核通过", ver.stdout)

            state = json.loads((camp / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(len(state["rounds"]), 3)
            self.assertEqual(len(state["winners"]), 50)
            keys = [w["key"] for w in state["winners"]]
            self.assertEqual(len(set(keys)), 50)

            # 3) 第 4 次运行提示已全部抽完，不再产生 round_04
            r4 = self.run_cli(
                "round", "--input", str(data), "--tid", "11256017820",
                "--prize", "瑞幸", "--total", "50", "--per-round", "20",
                "--exclude-op", "--campaign-dir", str(camp),
            )
            self.assertEqual(r4.returncode, 0, r4.stderr)
            self.assertIn("全部 50 名已抽完", r4.stdout)
            self.assertFalse((camp / "round_04").exists())

            # 4) --status 正常查看进度
            r_st = self.run_cli("round", "--campaign-dir", str(camp), "--status")
            self.assertEqual(r_st.returncode, 0, r_st.stderr)
            self.assertIn("已完成轮次      3 轮", r_st.stdout)
            self.assertIn("已全部抽完", r_st.stdout)

            # 5) all_winners.csv 公式注入已被转义
            csv_text = (camp / "all_winners.csv").read_text(encoding="utf-8-sig")
            self.assertNotIn(",=HYPERLINK", csv_text)

    def test_round_live_fetch_and_anonymous_cross_round_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            camp = Path(tmp) / "live_camp"
            anon_replies = [
                {"floor": i, "user_id": 0, "user_name": "", "nickname": "", "portrait": "",
                 "date": "", "content": "来一杯", "tid": 11256017820, "post_id": i,
                 "src": "pc", "_is_op": i == 1}
                for i in range(1, 8)
            ]
            with mock.patch.object(tp, "fetch_pc_api", return_value=anon_replies), \
                 mock.patch("sys.stdout", new=io.StringIO()):
                args = lt.build_parser().parse_args([
                    "round", "--tid", "https://tieba.baidu.com/p/11256017820?fr=frs",
                    "--prize", "瑞幸", "--total", "5", "--per-round", "3",
                    "--backup", "1", "--exclude-op", "--campaign-dir", str(camp),
                ])
                self.assertEqual(lt.cmd_round(args), 0)
                self.assertEqual(lt.cmd_round(args), 0)

            state = json.loads((camp / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(len(state["winners"]), 5)
            self.assertEqual(len({w["key"] for w in state["winners"]}), 5)


class FloorOrderDisplayTest(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", str(ROOT / "lottery.py")] + list(args),
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )

    def test_sort_winners_by_floor_preserves_prizes_and_does_not_mutate(self):
        raw = [
            {"seq": 1, "prize": "一等奖", "floor": 40, "user_name": "u40", "nickname": "n40", "user_id": 40, "replies": 1},
            {"seq": 2, "prize": "一等奖", "floor": 0, "user_name": "u0", "nickname": "n0", "user_id": 1, "replies": 1},
            {"seq": 3, "prize": "一等奖", "floor": 2, "user_name": "u2", "nickname": "n2", "user_id": 2, "replies": 1},
            {"seq": 4, "prize": "一等奖", "floor": 18, "user_name": "u18", "nickname": "n18", "user_id": 18, "replies": 1},
            {"seq": 1, "prize": "二等奖", "floor": 20, "user_name": "u20", "nickname": "n20", "user_id": 20, "replies": 1},
            {"seq": 2, "prize": "二等奖", "floor": 5, "user_name": "u5", "nickname": "n5", "user_id": 5, "replies": 1},
        ]
        snapshot = json.loads(json.dumps(raw))
        ordered = lt.sort_winners_by_floor(raw)
        # 不修改原输入
        self.assertEqual(raw, snapshot)
        self.assertEqual(
            [(w["prize"], w["seq"], w["floor"]) for w in ordered],
            [
                ("一等奖", 1, 2),
                ("一等奖", 2, 18),
                ("一等奖", 3, 40),
                ("一等奖", 4, 0),
                ("二等奖", 1, 5),
                ("二等奖", 2, 20),
            ],
        )

    def test_draw_and_report_outputs_sorted_by_floor_and_verify_passes(self):
        import re

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "replies.jsonl"
            tp.write_jsonl(make_replies(120, 100), str(data))
            out_base = Path(tmp) / "res"

            r_dry = self.run_cli(
                "draw", "--input", str(data), "--prize", "瑞幸=15", "--backup", "5",
                "--exclude-op", "--seed", "floor-sort-seed", "--dry-run",
            )
            self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
            dry_floors = [int(m.group(1)) for m in re.finditer(r"\s+(\d+)楼\s+", r_dry.stdout)]
            self.assertEqual(len(dry_floors), 10)
            self.assertEqual(dry_floors, sorted(dry_floors))

            r = self.run_cli(
                "draw", "--input", str(data), "--prize", "瑞幸=15", "--backup", "5",
                "--exclude-op", "--seed", "floor-sort-seed", "--out", str(out_base),
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            out_dir = next(out_base.iterdir())
            proof = json.loads((out_dir / "proof.json").read_text(encoding="utf-8"))
            expected_floors = sorted(w["floor"] for w in proof["winners"])
            # 确认随机抽签原始顺序确实非升序（确保测试有效）
            self.assertNotEqual([w["floor"] for w in proof["winners"]], expected_floors)

            # winners.csv 按楼层升序且序号 1..15
            csv_rows = list(csv.reader(io.StringIO((out_dir / "winners.csv").read_text(encoding="utf-8-sig"), newline="")))[1:]
            self.assertEqual([int(row[2]) for row in csv_rows], expected_floors)
            self.assertEqual([int(row[0]) for row in csv_rows], list(range(1, 16)))

            # winners.md 表格和 @ 名单均按楼层升序
            md_text = (out_dir / "winners.md").read_text(encoding="utf-8")
            md_floors = [int(m.group(1)) for m in re.finditer(r"^\|\s*\d+\s*\|\s*瑞幸\s*\|\s*(\d+)\s*\|", md_text, re.M)]
            self.assertEqual(md_floors, expected_floors)
            expected_at = " ".join("@" + w["user_name"] for w in lt.sort_winners_by_floor(proof["winners"]))
            self.assertIn(expected_at, md_text)

            # report.html 表格和 @ 名单均按楼层升序
            html_text = (out_dir / "report.html").read_text(encoding="utf-8")
            html_floors = [int(m.group(1)) for m in re.finditer(r'<td class="floor">(\d+)楼</td>', html_text)]
            self.assertEqual(html_floors, expected_floors)
            self.assertIn(expected_at, html_text)

            # backup.csv 保持顺延抽签优先级顺序（不按楼层重排）
            bk_rows = list(csv.reader(io.StringIO((out_dir / "backup.csv").read_text(encoding="utf-8-sig"), newline="")))[1:]
            self.assertEqual([int(row[1]) for row in bk_rows], [b["floor"] for b in proof["backup"]])

            # proof.json 仍可 100% 复核通过
            ver = self.run_cli("verify", "--proof", str(out_dir / "proof.json"), "--input", str(data))
            self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
            self.assertIn("复核通过", ver.stdout)

    def test_round_tieba_post_and_all_winners_sorted_by_floor(self):
        import re

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "replies.jsonl"
            tp.write_jsonl(make_replies(120, 100), str(data))
            camp = Path(tmp) / "camp"

            # dry-run 按楼层升序
            r_dry = self.run_cli(
                "round", "--input", str(data), "--tid", "11256017820",
                "--prize", "瑞幸", "--total", "40", "--per-round", "20",
                "--backup", "5", "--exclude-op", "--campaign-dir", str(camp),
                "--seed", "round-floor-dry", "--dry-run",
            )
            self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
            dry_floors = [int(m.group(1)) for m in re.finditer(r"^\s+\d+\.\s+(\d+)楼\s+", r_dry.stdout, re.M)]
            self.assertEqual(len(dry_floors), 20)
            self.assertEqual(dry_floors, sorted(dry_floors))

            # 实抽 2 轮
            for rno, seed in ((1, "round-floor-1"), (2, "round-floor-2")):
                res = self.run_cli(
                    "round", "--input", str(data), "--tid", "11256017820",
                    "--prize", "瑞幸", "--total", "40", "--per-round", "20",
                    "--backup", "5", "--exclude-op", "--campaign-dir", str(camp),
                    "--seed", seed,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                rdir = camp / ("round_%02d" % rno)
                proof = json.loads((rdir / "proof.json").read_text(encoding="utf-8"))
                post = (rdir / "tieba_post.txt").read_text(encoding="utf-8")
                winners_part, backup_part = post.split("候补名单", 1)
                post_floors = [int(m.group(1)) for m in re.finditer(r"^\s+\d+\.\s+(\d+)楼\s+", winners_part, re.M)]
                self.assertEqual(post_floors, sorted(w["floor"] for w in proof["winners"]))
                # 候补名单保持抽签顺延顺序
                backup_floors = [int(m.group(1)) for m in re.finditer(r"^\s+\d+\.\s+(\d+)楼\s+", backup_part, re.M)]
                self.assertEqual(backup_floors, [b["floor"] for b in proof["backup"]])
                # 复核通过
                ver = self.run_cli("verify", "--proof", str(rdir / "proof.json"))
                self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)

            # all_winners.csv 每轮内部按楼层升序
            all_rows = list(csv.reader(io.StringIO((camp / "all_winners.csv").read_text(encoding="utf-8-sig"), newline="")))[1:]
            r1_floors = [int(row[3]) for row in all_rows if int(row[0]) == 1]
            r2_floors = [int(row[3]) for row in all_rows if int(row[0]) == 2]
            self.assertEqual(len(r1_floors), 20)
            self.assertEqual(len(r2_floors), 20)
            self.assertEqual(r1_floors, sorted(r1_floors))
            self.assertEqual(r2_floors, sorted(r2_floors))


if __name__ == "__main__":
    unittest.main(verbosity=2)
