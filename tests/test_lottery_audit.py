# -*- coding: utf-8 -*-
"""抽奖审计回归，所有采集、活动和输入都在本地模拟。"""
from __future__ import annotations

import contextlib
import copy
import csv
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import lottery as lt
import tieba_parse as tp
from toolbox import LotteryServiceError
from toolbox import lottery_service as service


def replies(n=24, tid=101):
    return [
        {
            "tid": tid, "floor": i, "post_id": 100 + i, "user_id": i,
            "user_name": "user%d" % i, "nickname": "吧友%d" % i, "portrait": "p%d" % i,
            "content": "合格回复" if i % 2 == 0 else "嗯", "_is_op": i == 1,
        }
        for i in range(1, n + 1)
    ]


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def run_cli(cwd, *args):
    return subprocess.run(
        [sys.executable, "-B", str(ROOT / "lottery.py"), *map(str, args)],
        cwd=cwd, capture_output=True, text=True, timeout=30,
    )


def benchmark_history(root, count=300, size=128 * 1024, repeats=5):
    """在临时目录比较冷启动、热缓存及单文件更新的读取量和耗时。"""
    from statistics import median
    from time import perf_counter

    root = Path(root)
    svc = service.LotteryService(str(root))
    rows = replies(12)
    pool, stats = lt.build_pool(rows, {})
    prizes = [{"name": "联名杯", "count": 3}]
    result = lt.run_draw(pool, prizes, "cafe")
    proof = lt.build_proof(
        tid=101, source="replies.jsonl", prizes=prizes, seed="cafe", allow_repeat=False,
        backup_count=0, opts={}, stats=stats, replies=rows, participants=pool, result=result,
        created_at="2026-01-01T00:00:00+08:00",
    )
    proof["padding"] = "x" * size
    for n in range(count):
        path = root / ("draw_%04d" % n)
        path.mkdir()
        save(path / "proof.json", proof)
    for n in range(count // 10):
        camp = root / ("campaign_%d" % n)
        camp.mkdir()
        rounds = []
        for number in range(1, 5):
            name = "round_%02d" % number
            folder = camp / name
            folder.mkdir()
            save(folder / "proof.json", dict(proof, round=number))
            rounds.append({"round": number, "dir": name, "created_at": proof["created_at"], "drawn": 3})
        save(camp / "state.json", {
            "rounds": rounds, "winners": [], "prize": "茶", "tid": 101, "padding": proof["padding"],
        })

    original = service._read_json_file
    reads = []

    def counting(path, **kwargs):
        reads.append(os.stat(path).st_size)
        return original(path, **kwargs)

    def measure(times):
        durations = []
        reads.clear()
        for _ in range(times):
            start = perf_counter()
            svc.summary()
            svc.list_records(limit=24)
            durations.append((perf_counter() - start) * 1000)
        return (round(median(durations), 2), len(reads), sum(reads))

    with mock.patch.object(service, "_read_json_file", counting):
        cold = measure(1)
        warm = measure(repeats)
        save(root / "draw_0000/proof.json", dict(proof, tid=102))
        changed = measure(1)
        extra = root / "new_draw"
        extra.mkdir()
        save(extra / "proof.json", dict(proof, created_at="2026-02-01T00:00:00+08:00"))
        added = measure(1)
    return {"cold": cold, "warm": warm, "changed": changed, "added": added}


@contextlib.contextmanager
def pages(total, fault=""):
    def page(tid, pn, *args, **kwargs):
        if pn == 2 and fault == "失败":
            raise tp.ParseError("模拟超时")
        info = {"total_page": total, "current_page": pn}
        if fault == "缺页数":
            info.pop("total_page")
        if pn == 2 and fault == "错页":
            info["current_page"] = 1
        post_id = 1 if fault == "重复" else pn
        return {
            "page": info, "thread": {"id": tid, "author": {"id": 999}},
            "post_list": [] if pn == 2 and fault == "空页" else [
                {"id": post_id, "author_id": pn, "floor": pn + 1, "content": []}
            ],
        }

    with mock.patch.object(tp, "pc_sync_tbs", return_value="test"), \
            mock.patch.object(tp, "pc_page", side_effect=page) as call, \
            mock.patch.object(tp, "_sleep_or_abort"):
        yield call


class LotteryAuditTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.results = self.root / "results"
        self.svc = service.LotteryService(str(self.results))
        self.source = self.root / "replies.jsonl"
        tp.write_jsonl(replies(), str(self.source))
        self.camp = self.results / "campaign_101"
        self.payload = {"mode": "round", "tid": 101, "per_round": 2, "total": 0}
        self.draw = {"tid": 101, "count": 2}

    def test_history_benchmark_reads_only_changed_large_files(self):
        sample = benchmark_history(self.root, count=40, size=96 * 1024, repeats=3)
        # 断言文件读取数，耗时只做对照，避免在较慢机器上误报。
        self.assertEqual(sample["warm"][1:], (0, 0))
        self.assertEqual(sample["changed"][1], 1)
        self.assertEqual(sample["added"][1], 1)
        self.assertLess(sample["added"][2], sample["cold"][2] / 10)

    def test_history_cache_replacement_removal_and_live_verification(self):
        with mock.patch.object(tp, "fetch_pc_api", return_value=replies()):
            draw = self.svc.run_draw_job(self.draw)
        draw_id = draw["draw_id"]
        folder = next(self.results.glob("*/proof.json")).parent
        proof_path = folder / "proof.json"
        original = proof_path.read_bytes()
        proof = json.loads(original)
        self.assertEqual(self.svc.summary()["latest"]["tid"], 101)
        cached = self.svc.list_records()
        cached["draws"][0]["prizes"].clear()
        self.assertTrue(self.svc.list_records()["draws"][0]["prizes"])
        # 原子替换后特意保留旧的 mtime 和字节数。
        info = proof_path.stat()
        replacement = folder / ".replacement"
        replacement.write_bytes(lt.proof_text(dict(proof, tid=202)).encode("utf-8"))
        self.assertEqual(replacement.stat().st_size, info.st_size)
        os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
        replacement.replace(proof_path)
        self.assertEqual(self.svc.summary()["latest"]["tid"], 202)
        self.assertEqual(self.svc.list_records()["draws"][0]["tid"], 202)
        self.assertFalse(self.svc.verify({"draw_id": draw_id})["passed"])
        proof_path.write_bytes(original)
        self.assertTrue(self.svc.verify({"draw_id": draw_id})["passed"])
        self.assertEqual(self.svc.summary()["latest"]["tid"], 101)
        local = folder / "replies.jsonl"
        altered = replies()
        altered[1]["content"] = "已变更"
        tp.write_jsonl(altered, str(local))
        with mock.patch.object(service, "_read_json_file", side_effect=AssertionError("目录不应重读凭证")):
            self.assertEqual(self.svc.summary()["latest"]["tid"], 101)
        self.assertFalse(self.svc.verify({"draw_id": draw_id})["passed"])
        hidden = self.results / ".drawing-test"
        folder.rename(hidden)
        self.assertFalse(self.svc.summary()["has_records"])
        self.assertEqual(self.svc.list_records()["total_records"], 0)
        with self.assertRaises(LotteryServiceError):
            self.svc.get_draw("draw:" + hidden.name)
        alias = self.results / "draw_alias"
        alias.symlink_to(hidden, target_is_directory=True)
        self.assertFalse(self.svc.list_records()["draws"])
        with self.assertRaises(LotteryServiceError):
            self.svc.get_draw("draw:draw_alias")
        hidden.rename(folder)
        self.assertEqual(self.svc.summary()["latest"]["draw_id"], draw_id)
        proof_path.write_text("{", encoding="utf-8")
        self.assertEqual(self.svc.list_records()["total_records"], 0)
        proof_path.write_bytes(original)
        self.assertEqual(self.svc.list_records()["total_records"], 1)

    def test_only_committed_rounds_visible_and_rounds_refresh_independently(self):
        with mock.patch.object(tp, "fetch_pc_api", return_value=replies()):
            first = self.svc.run_draw_job(self.payload)
            cid = first["campaign_id"]
            self.assertEqual(self.svc.summary()["total_draws"], 1)
            with mock.patch.object(lt, "_save_campaign_state", side_effect=OSError("模拟提交中断")), \
                    self.assertRaises(OSError):
                self.svc.run_draw_job(dict(self.payload, request_id="restore"))
            pending_id = cid + "/round_02"
            self.assertTrue((self.camp / "round_02/proof.json").exists())
            self.assertEqual(self.svc.summary()["total_draws"], 1)
            self.assertEqual(self.svc.list_records(limit=1)["latest_draw_id"], first["draw_id"])
            self.assertEqual(self.svc.list_records()["campaigns"][0]["round_count"], 1)
            self.assertEqual(len(self.svc.get_campaign(cid)["rounds"]), 1)
            for read in (
                lambda: self.svc.get_draw(pending_id),
                lambda: self.svc.get_draw_report_html(pending_id),
                lambda: self.svc.verify({"draw_id": pending_id}),
                lambda: self.svc.get_draw_csv(pending_id),
                lambda: self.svc.get_draw_csv(cid, "all"),
            ):
                with self.assertRaises(LotteryServiceError):
                    read()
            self.svc.run_draw_job(dict(self.payload, request_id="restore"))
        self.assertEqual(self.svc.summary()["total_draws"], 2)
        self.assertEqual(self.svc.summary()["latest"]["draw_id"], pending_id)
        self.assertTrue(self.svc.verify({"draw_id": pending_id})["passed"])
        latest_file = self.camp / "round_02/proof.json"
        hidden = latest_file.with_name(".hidden")
        latest_file.rename(hidden)
        self.assertEqual(self.svc.summary()["latest"]["draw_id"], first["draw_id"])
        self.assertEqual(self.svc.list_records()["total_records"], 1)
        hidden.rename(latest_file)
        self.assertEqual(self.svc.summary()["latest"]["draw_id"], pending_id)
        raw = load(latest_file)
        raw["winners"][0]["nickname"] = "已变更"
        save(latest_file, raw)
        changed = self.svc.summary()["latest"]["sample_winners"]
        self.assertIn("已变更", {w["nickname"] for w in changed})
        self.assertFalse(self.svc.verify({"draw_id": pending_id})["passed"])

    def test_parallel_refresh_reuses_metadata_and_keeps_proof_out_of_cache(self):
        with mock.patch.object(tp, "fetch_pc_api", return_value=replies()):
            for i in range(12):
                self.svc.run_draw_job(dict(self.draw, request_id="parallel-%d" % i))
        read = service._read_json_file
        with mock.patch.object(service, "_read_json_file", wraps=read) as counted:
            with ThreadPoolExecutor(max_workers=5) as pool:
                snapshots = list(pool.map(lambda _: self.svc.list_records(limit=5), range(10)))
            self.assertTrue(all(snapshot["total_draws"] == 12 for snapshot in snapshots))
            self.assertEqual(counted.call_count, 12)
        for _, cached in self.svc._file_cache.values():
            self.assertNotIn("winners", cached)
            self.assertNotIn("backup", cached)
        with mock.patch.object(tp, "fetch_pc_api", return_value=replies()):
            self.svc.run_draw_job(dict(self.draw, request_id="extra"))
        with mock.patch.object(service, "_read_json_file", wraps=read) as counted:
            self.assertEqual(self.svc.list_records(limit=5, offset=10)["total_draws"], 13)
            self.assertEqual(counted.call_count, 1)

    def test_web_cli_round_scope_requires_matching_snapshot_and_explicit_change(self):
        with pages(4):
            first = self.svc.run_draw_job(dict(self.payload, pages="2,4", per_round=1))
            full = tp.fetch_pc_api(101)
            selected = tp.fetch_pc_api(101, pages="2,4")
        args = ["round", "--input", self.source, "--campaign-dir", self.camp]
        state = (self.camp / "state.json").read_bytes()
        for records, flags in ((full, []), (full, ["--pages", "2,4"]), (replies(), []),
                               (selected, ["--pages", "0"])):
            with self.subTest(flags=flags, scope=tp.collection_info(records)["mode"]):
                tp.write_jsonl(records, str(self.source))
                bad = run_cli(self.root, *args, *flags)
                self.assertNotEqual(bad.returncode, 0)
                self.assertIn("范围", bad.stderr)
                self.assertEqual(state, (self.camp / "state.json").read_bytes())
                self.assertFalse((self.camp / ".pending.json").exists())
        tp.write_jsonl(selected, str(self.source))
        ok = run_cli(self.root, *args)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(self.svc.get_campaign(first["campaign_id"])["pages"], "2,4")
        proof = load(self.camp / "round_02/proof.json")
        self.assertEqual(proof["campaign"]["pages"], "2,4")
        self.assertTrue(lt.verify_proof(proof, selected)["passed"])
        proof["campaign"]["pages"] = ""
        self.assertFalse(lt.verify_proof(proof, selected)["passed"])
        tp.write_jsonl(full, str(self.source))
        adjusted = run_cli(self.root, *args, "--pages", "0")
        self.assertEqual(adjusted.returncode, 0, adjusted.stderr)
        with pages(4):
            last = self.svc.run_draw_job({"mode": "round", "campaign_id": first["campaign_id"]})
        self.assertEqual(last["collection"]["successful_pages"], [1, 2, 3, 4])
        self.assertTrue(self.svc.verify({"draw_id": last["draw_id"]})["passed"])

    def test_page_mode_and_effective_range_are_visible_in_publication(self):
        with pages(4):
            prefix = self.svc.run_draw_job(dict(self.draw, pages=3))
            single = self.svc.run_draw_job(dict(self.draw, pages="3"))
            limited = self.svc.run_draw_job(dict(self.draw, pages="1,6"))
        self.assertEqual(prefix["collection"]["successful_pages"], [1, 2, 3])
        self.assertEqual(single["collection"]["successful_pages"], [3])
        self.assertEqual(limited["collection"]["pages"], "1,6")
        self.assertEqual(limited["effective_pages"], "1")
        self.assertEqual(limited["collection"]["successful_pages"], [1])
        for body in (limited["tieba_post"], self.svc.get_draw_report_html(limited["draw_id"])):
            self.assertIn("指定范围 1,6，实际页码 1", body)
        self.assertTrue(self.svc.verify({"draw_id": limited["draw_id"]})["passed"])

    def test_collect_csv_preserves_explicit_tid_before_deduplication(self):
        source = self.root / "rows.csv"
        args = ["collect", "--csv", source, "--out", self.source]
        before = self.source.read_bytes()
        for text, flags in (
            ("tid,用户名,楼层\n101,甲,2\n202,甲,2\n", ["--tid", 101]),
            ("thread_id,用户名\n101,甲\n202,乙\n", []),
            ("帖子ID,用户名\n202,甲\n", ["--tid", 101]),
            ("TID,用户名\n错误,甲\n", []),
        ):
            source.write_text(text, encoding="utf-8")
            result = run_cli(self.root, *args, *flags)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("tid", result.stderr)
            self.assertEqual(self.source.read_bytes(), before)
        source.write_text("postid,原帖ID,用户ID,用户名\n202,101,9,甲\n", encoding="utf-8")
        result = run_cli(self.root, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        record, = tp.read_jsonl(str(self.source))
        self.assertEqual((record["tid"], record["user_id"]), (101, 9))
        source.write_text("postid,用户名\n202,乙\n", encoding="utf-8")
        self.assertEqual(tp.parse_csv_file(str(source), tid=101)[0]["tid"], 101)

    @unittest.skipIf(lt.fcntl is None, "当前系统没有 flock")
    def test_collect_append_serializes_two_independent_processes(self):
        tp.write_jsonl(replies(1), str(self.source))
        # 读到旧文件后等待另一进程。持锁时首个进程超时后先发布，第二个才能读。
        child = r"""
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import lottery as lt
import tieba_parse as tp
name, output = sys.argv[2:]
original = tp.read_jsonl
def synchronized_read(path):
    rows = original(path)
    Path(name + ".read").touch()
    deadline = time.monotonic() + 0.5
    while len(list(Path(".").glob("*.read"))) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    return rows
tp.read_jsonl = synchronized_read
sys.exit(lt.main(["collect", "--csv", name + ".csv", "--out", output, "--append"]))
"""
        def append(index):
            source = self.root / ("%d.csv" % index)
            source.write_text("tid,用户名,楼层\n101,user%d,%d\n" % (index, index), encoding="utf-8")
            return subprocess.run(
                [sys.executable, "-B", "-c", child, str(ROOT), str(index), str(self.source)],
                cwd=self.root, text=True, capture_output=True, timeout=15,
            )

        with ThreadPoolExecutor(max_workers=2) as workers:
            for result in workers.map(append, [2, 3]):
                self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([row["floor"] for row in tp.read_jsonl(str(self.source))], [1, 2, 3])
        draw = run_cli(self.root, "draw", "--input", self.source, "--prize", "茶=3")
        self.assertEqual(draw.returncode, 0, draw.stderr)
        proof = next(self.results.glob("*/proof.json"))
        self.assertEqual(len(load(proof)["winners"]), 3)
        self.assertEqual(run_cli(self.root, "verify", "--proof", proof).returncode, 0)

    def test_committed_request_never_recovers_another_pending_round(self):
        first, second, third = [dict(self.payload, request_id=k) for k in ("A", "B", "C")]
        pending = self.camp / ".pending.json"
        with mock.patch.object(tp, "fetch_pc_api", return_value=replies()) as fetch:
            done = self.svc.run_draw_job(first)
            with mock.patch("report.render", side_effect=OSError("模拟公示失败")) as render:
                with self.assertRaisesRegex(OSError, "模拟公示失败"):
                    self.svc.run_draw_job(second)
                interrupted = pending.read_bytes()
                self.assertEqual(self.svc.run_draw_job(first), done)
                self.assertEqual(render.call_count, 1)
            self.assertEqual(self.svc.run_draw_job(first), done)
            for request in (third, self.payload, dict(second, backup=9)):
                with self.assertRaisesRegex(LotteryServiceError, "未完成") as conflict:
                    self.svc.run_draw_job(request)
                self.assertEqual(conflict.exception.status_code, 409)
            bad = run_cli(self.root, "round", "--campaign-dir", self.camp, "--input", self.source)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("未完成", bad.stderr)
            self.assertEqual(pending.read_bytes(), interrupted)
            self.assertEqual(len(load(self.camp / "state.json")["rounds"]), 1)
            self.assertFalse((self.camp / "round_02").exists())
            restored = self.svc.run_draw_job(second)
            self.assertEqual(fetch.call_count, 2)
        self.assertEqual(restored["round"], 2)
        self.assertEqual(restored["seed"], json.loads(interrupted)["proof"]["seed"])
        self.assertFalse(pending.exists())

    def test_idless_explicit_new_recovers_across_service_restarts(self):
        for fields in ({"campaign_id": ""}, {"create_new": True}):
            with self.subTest(fields=fields), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(tp, "fetch_pc_api", return_value=replies()) as fetch:
                request = dict(self.payload, total=2, **fields)
                svc = service.LotteryService(tmp)
                with mock.patch.object(lt, "write_all_winners_csv", side_effect=OSError("模拟磁盘故障")), \
                        self.assertRaisesRegex(OSError, "模拟磁盘故障"):
                    svc.run_draw_job(svc.prepare_run_payload(request))
                pending, = Path(tmp).glob("campaign_*/.pending.json")
                original = load(pending)
                self.assertTrue(original["request_id"])
                svc = service.LotteryService(tmp)
                done = svc.run_draw_job(svc.prepare_run_payload(request))
                self.assertEqual(fetch.call_count, 1)
                self.assertEqual(done["seed"], original["proof"]["seed"])
                self.assertEqual(done["result_sha256"], original["proof"]["result_sha256"])
                self.assertEqual(done["job_summary"]["request_id"], original["request_id"])
                self.assertFalse(pending.exists())
                self.assertEqual(len(svc.list_records()["campaigns"]), 1)
                self.assertEqual(svc.run_draw_job(dict(request, request_id=original["request_id"])), done)
                again = svc.run_draw_job(request)
                self.assertNotEqual(again["campaign_id"], done["campaign_id"])
                self.assertEqual(len(svc.list_records()["campaigns"]), 2)
                self.assertFalse(list(Path(tmp).glob(".new-campaign-*.json")))

    def test_web_receipt_survives_independent_cli_round_and_state_replacement(self):
        original = self.svc._job_detail
        def receipt(draw_id, entry):
            cli = run_cli(self.root, "round", "--input", self.source, "--campaign-dir", self.camp)
            self.assertEqual(cli.returncode, 0, cli.stderr)
            with mock.patch.object(self.svc, "_record_for_file", side_effect=AssertionError("回执依赖了目录")):
                return original(draw_id, entry)

        request = dict(self.payload, request_id="web-a")
        with mock.patch.object(tp, "fetch_pc_api", return_value=replies()), \
                mock.patch.object(self.svc, "_job_detail", side_effect=receipt):
            first = self.svc.run_draw_job(request)
        self.assertEqual(first["round"], 1)
        self.assertEqual(first["job_summary"]["drawn_total"], 2)
        self.assertEqual(self.svc.run_draw_job(request), first)
        self.assertEqual(len(load(self.camp / "state.json")["rounds"]), 2)

        read = service._read_json_file
        reads = []
        def replace_during_read(path, **kwargs):
            obj = read(path, **kwargs)
            if Path(path).name == "state.json":
                reads.append(obj["prize"])
                if len(reads) == 1:
                    tp.atomic_write_text(path, json.dumps(dict(obj, prize="更新后的奖品")))
            return obj

        with mock.patch.object(service, "_read_json_file", side_effect=replace_during_read):
            records = self.svc.list_records()
            self.assertEqual(records["campaigns"][0]["prize"], "更新后的奖品")
            self.assertEqual(records["campaigns"][0]["round_count"], 2)
            self.assertEqual(self.svc.get_draw(first["draw_id"])["round"], 1)
        self.assertEqual(len(reads), 2)

    def test_legacy_all_rounds_bind_tid_and_restore_missing_portrait(self):
        initial = dict(replies()[2], portrait="identified?size=60")
        unknown = dict(replies()[3])
        unknown.pop("tid")
        with mock.patch.object(tp, "fetch_pc_api", side_effect=[[initial], [unknown]]):
            first = self.svc.run_draw_job(dict(self.payload, per_round=1))
            self.svc.run_draw_job(dict(self.payload, per_round=1))
        # 还原历史活动格式，首轮只在快照保留 tid，末轮连快照也没有 tid。
        state = load(self.camp / "state.json")
        state.update(version=1, tid=0)
        for k in ("options", "pages", "collection_mode", "delay", "backup"):
            state.pop(k)
        for winner in state["winners"]:
            winner.pop("portrait")
        for entry in state["rounds"]:
            path = self.camp / ("round_%02d" % entry["round"]) / "proof.json"
            proof = load(path)
            proof.update(version=1, tid=0)
            proof.pop("campaign")
            proof.pop("collection")
            proof["options"].pop("previous_winners")
            if entry["round"] == 2:
                proof["options"]["blacklist"] = [str(initial["user_id"])]
            save(path, proof)
            for k in ("target_total", "drawn_total", "request_id", "request_hash"):
                entry.pop(k)
        save(self.camp / "state.json", state)
        cid = first["campaign_id"]
        self.assertEqual(self.svc.get_campaign(cid)["tid"], 101)
        with self.assertRaisesRegex(LotteryServiceError, "tid"):
            self.svc.prepare_run_payload({"mode": "round", "campaign_id": cid, "tid": 202})
        tp.write_jsonl(replies(tid=202), str(self.source))
        bad = run_cli(self.root, "round", "--campaign-dir", self.camp, "--input", self.source)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("tid", bad.stderr)
        self.assertEqual(load(self.camp / "state.json"), state)
        second_path = self.camp / "round_02/proof.json"
        second = load(second_path)
        save(second_path, dict(second, tid=202))
        self.assertIn("tid", self.svc.get_campaign(cid)["settings_error"])
        save(second_path, dict(second, collection={"mode": "snapshot", "tid": 202}))
        self.assertIn("tid", self.svc.get_campaign(cid)["settings_error"])
        save(second_path, second)
        current = [dict(replies()[4], user_id=0, user_name="", portrait="identified"), replies()[5]]
        with mock.patch.object(tp, "fetch_pc_api", return_value=current):
            result = self.svc.run_draw_job({"mode": "round", "campaign_id": cid})
        self.assertEqual(result["stats"]["blacklisted"], 1)
        self.assertEqual(result["winners"][0]["user_id"], 6)
        self.assertEqual(result["options"]["previous_winners"][0]["portrait"], "identified")
        self.assertTrue(self.svc.verify({"draw_id": result["draw_id"]})["passed"])
        updated = load(self.camp / "state.json")
        self.assertEqual(updated["tid"], 101)
        self.assertEqual(updated["winners"][0]["portrait"], "identified")

    def test_current_uid_links_incomplete_replies_before_filtering(self):
        initial = dict(replies()[1], user_id=0, user_name="u", portrait="")
        current = [
            dict(replies()[2], user_id=30, user_name="", portrait="p30"),
            dict(replies()[3], user_id=30, user_name="U", portrait=""),
            dict(replies()[4], user_id=0, user_name="", portrait="p30"),
            replies()[5],
        ]
        with mock.patch.object(tp, "fetch_pc_api", side_effect=[[initial], current]):
            self.svc.run_draw_job(self.payload)
            result = self.svc.run_draw_job(self.payload)
        self.assertEqual(result["stats"]["blacklisted"], 3)
        self.assertEqual([w["user_id"] for w in result["winners"]], [6])
        self.assertTrue(self.svc.verify({"draw_id": result["draw_id"]})["passed"])
        opts = {"previous_winners": [{"user_name": "u"}]}
        for rows in (current, list(reversed(current))):
            pool, _ = lt.build_pool(rows, opts)
            self.assertEqual([p["user_id"] for p in pool], [6])
        # 已经生成的 v2 按逐条匹配规则重放。
        pool, stats = lt.build_pool(current, opts, link_identities=False)
        prizes = [{"name": "茶", "count": 2}]
        result = lt.run_draw(pool, prizes, "ef")
        old = lt.build_proof(
            tid=101, source="replies.jsonl", prizes=prizes, seed="ef", allow_repeat=False,
            backup_count=0, opts=opts, stats=stats, replies=current, participants=pool, result=result,
        )
        old.update(round=2, campaign={"drawn_before": 1, "per_round": 2, "total": 0})
        self.assertTrue(lt.verify_proof(old, current)["passed"])

    def test_round_progress_tampering_blocks_replay_and_publication(self):
        with mock.patch.object(tp, "fetch_pc_api", return_value=replies()):
            self.svc.run_draw_job(dict(self.payload, total=3))
            result = self.svc.run_draw_job({"mode": "round", "tid": 101})
        path = self.camp / "round_02/proof.json"
        original = load(path)
        self.assertEqual(original["campaign"]["previous_draws"], [2])
        self.assertEqual(original["prizes"][0]["count"], 1)
        self.assertTrue(lt.verify_proof(original, replies())["passed"])
        for field, value in (("round", 99), ("round", 3), ("drawn_before", 20), ("drawn_before", 1),
                             ("total", 2), ("total", 4), ("per_round", 0), ("previous_draws", [1, 1])):
            with self.subTest(field=field, value=value):
                bad = copy.deepcopy(original)
                target = bad if field == "round" else bad["campaign"]
                target[field] = value
                self.assertFalse(lt.verify_proof(bad, replies())["passed"])
                with self.assertRaisesRegex(ValueError, "分轮凭证"):
                    lt.format_draw_tieba_post(bad)
        bad = copy.deepcopy(original)
        bad["round"] = 99
        bad["campaign"].update(drawn_before=20, total=2)
        save(path, bad)
        self.assertEqual(run_cli(self.root, "verify", "--proof", path).returncode, 2)
        self.assertFalse(self.svc.verify({"draw_id": result["draw_id"]})["passed"])
        self.assertIn("进度不一致", self.svc.get_draw(result["draw_id"])["tieba_post"])
        with self.assertRaisesRegex(LotteryServiceError, "不一致"):
            self.svc.get_draw_report_html(result["draw_id"])

    def test_web_uses_declared_snapshot_within_draw_directory(self):
        with mock.patch.object(tp, "fetch_pc_api", return_value=replies()):
            result = self.svc.run_draw_job(self.draw)
        path = next(self.results.glob("*/proof.json"))
        proof = load(path)
        custom = path.parent / "custom.jsonl"
        normal = path.parent / "replies.jsonl"
        tp.write_jsonl(replies(), str(custom))
        tp.write_jsonl(replies(tid=202), str(normal))
        for source in (custom.name, str(custom)):
            save(path, dict(proof, source=source))
            self.assertEqual(run_cli(self.root, "verify", "--proof", path).returncode, 0)
            self.assertTrue(self.svc.verify({"draw_id": result["draw_id"]})["passed"])
        alias = path.parent / "outside.jsonl"
        alias.symlink_to(self.source)
        for source in (str(self.source), "../../replies.jsonl", alias.name, "missing.jsonl"):
            save(path, dict(proof, source=source))
            self.assertFalse(self.svc.verify({"draw_id": result["draw_id"]})["passed"])

    def test_real_v1_whitespace_nickname_fallback(self):
        # 固定旧版生成器的原始指纹和中奖名单，避免新算法与测试同时改变。
        rows = [{"tid": 101, "user_id": 8, "user_name": "u", "nickname": "   ", "floor": 2, "post_id": 2}]
        proof = {
            "version": 1, "algorithm": "splitmix64+fisher-yates/v1", "tid": 0, "seed": "b",
            "prizes": [{"name": "茶", "count": 1}], "source": "replies.jsonl",
            "input_sha256": "acbd2b74d33113a26a5f5bcc2c42f52a9f08d24eabdb809fc7108e668024680b",
            "pool_sha256": "277dabf3fea82227d486ab627c30a521ab662eab23ddb65e6febd0cc30dd2658",
            "result_sha256": "8522225a8d77a0d02bfde290970e4a4c7f7bc6689f8b0ac58e5b59fa86637557",
            "winners": [{"prize": "茶", "seq": 1, "key": "uid:8", "floor": 2, "user_name": "u",
                         "nickname": "", "user_id": 8, "replies": 1}],
        }
        folder = self.results / "legacy_v1"
        folder.mkdir(parents=True)
        save(folder / "proof.json", proof)
        tp.write_jsonl(rows, str(folder / "replies.jsonl"))
        result = run_cli(self.root, "verify", "--proof", folder / "proof.json")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertTrue(self.svc.verify({"draw_id": "draw:legacy_v1"})["passed"])
        self.assertEqual(lt.build_pool(rows, {})[0][0]["nickname"], "u")

    def test_cumulative_state_budget_checked_before_publication_and_old_state_readable(self):
        # 单轮快照约 5.6 MB。第三轮凭证约 11.2 MB，累计状态会先越过 16 MiB。
        def sample(index):
            return [dict(replies()[index], portrait=str(index) * 5_600_000)]

        def draw(index):
            with mock.patch.object(tp, "fetch_pc_api", return_value=sample(index)):
                return self.svc.run_draw_job(dict(self.payload, per_round=1, request_id=str(index)))

        first = draw(1)
        second = draw(2)
        state_path = self.camp / "state.json"
        old_bytes = state_path.read_bytes()
        with self.assertRaisesRegex(LotteryServiceError, "state.json"):
            draw(3)
        self.assertEqual(state_path.read_bytes(), old_bytes)
        self.assertFalse((self.camp / ".pending.json").exists())
        self.assertFalse((self.camp / "round_03").exists())
        self.assertEqual(self.svc.list_records()["total_records"], 2)
        self.assertEqual(self.svc.get_campaign(first["campaign_id"])["drawn"], 2)
        self.assertEqual(draw(2)["result_sha256"], second["result_sha256"])
        self.assertTrue(self.svc.verify({"draw_id": second["draw_id"]})["passed"])
        # 模拟旧版已经提交超过写入上限的活动，验证升级后的列表、原件核验和重试。
        with mock.patch.object(service, "_MAX_VERIFY_JSON_BYTES", 32 * 1024 * 1024):
            third = draw(3)
        old = load(state_path)
        old["version"] = 2
        save(state_path, old)
        self.assertGreater(state_path.stat().st_size, service._MAX_VERIFY_JSON_BYTES)
        self.assertLess((self.camp / "round_03/proof.json").stat().st_size, service._MAX_VERIFY_JSON_BYTES)
        self.svc = service.LotteryService(str(self.results))
        self.assertEqual(self.svc.get_campaign(first["campaign_id"])["drawn"], 3)
        self.assertEqual(self.svc.list_records()["total_records"], 3)
        self.assertEqual(self.svc.summary()["total_draws"], 3)
        self.assertEqual(draw(3)["draw_id"], third["draw_id"])
        self.assertTrue(self.svc.verify({"draw_id": third["draw_id"]})["passed"])

    def test_recovery_validates_pending_contract_and_history_before_writing(self):
        with mock.patch.object(tp, "fetch_pc_api", return_value=replies()):
            first = self.svc.run_draw_job(dict(self.payload, request_id="first"))
            second = dict(self.payload, request_id="second")
            with mock.patch("report.render", side_effect=OSError("模拟故障")), self.assertRaises(OSError):
                self.svc.run_draw_job(second)
        path = self.camp / ".pending.json"
        original = load(path)
        previous = load(self.camp / "state.json")
        with mock.patch.object(tp, "fetch_pc_api", side_effect=AssertionError("不应重新抓取")):
            for key, value in (("pages", "2,4"), ("total", 5), ("per_round", 10)):
                save(path, dict(original, **{key: value}))
                with self.assertRaisesRegex(LotteryServiceError, key):
                    self.svc.run_draw_job(second)
                self.assertFalse((self.camp / "round_02").exists())
                self.assertEqual(load(self.camp / "state.json"), previous)
            save(path, original)
            altered = copy.deepcopy(previous)
            altered["winners"][0]["user_id"] += 100
            save(self.camp / "state.json", altered)
            with self.assertRaisesRegex(LotteryServiceError, "往轮中奖身份"):
                self.svc.run_draw_job(second)
            save(self.camp / "state.json", previous)
            with mock.patch.object(lt, "write_all_winners_csv", side_effect=OSError("模拟故障")), \
                    self.assertRaises(OSError):
                self.svc.run_draw_job(second)
            self.assertEqual(self.svc.run_draw_job(dict(self.payload, request_id="first")), first)
            with self.assertRaises(LotteryServiceError) as unavailable:
                self.svc.get_draw_csv(first["campaign_id"], "all")
            self.assertEqual(unavailable.exception.status_code, 409)
            self.assertTrue(path.exists())
            done = self.svc.run_draw_job(second)
            self.assertEqual(done["round"], 2)
            self.assertEqual(done["seed"], original["proof"]["seed"])
            self.assertFalse(path.exists())

    def test_incomplete_fetch_and_range(self):
        for fault in ("失败", "空页", "缺页数", "重复", "错页"):
            with self.subTest(fault=fault), pages(3, fault):
                for payload in (self.draw, self.payload):
                    with self.assertRaises(LotteryServiceError):
                        self.svc.run_draw_job(payload)
                self.assertFalse(list(self.results.rglob("proof.json")))
                self.assertFalse((self.camp / "state.json").exists())
        with pages(201) as calls:
            with self.assertRaisesRegex(LotteryServiceError, "201.*200"):
                self.svc.run_draw_job(dict(self.draw, pages=0))
            self.assertEqual(calls.call_count, 1)
        with pages(201):
            detail = self.svc.run_draw_job(dict(self.draw, pages=200))
        coverage = detail["collection"]
        self.assertEqual(coverage["mode"], "range")
        self.assertEqual(coverage["successful_pages"], list(range(1, 201)))
        self.assertEqual(coverage["failed_pages"], [])
        self.assertEqual(coverage["empty_pages"], [])
        self.assertEqual(coverage["total_pages"], 201)
        self.assertIn("指定范围 1-200", self.svc.get_draw_report_html(detail["draw_id"]))
        self.assertTrue(self.svc.verify({"draw_id": detail["draw_id"]})["passed"])
        with pages(3):
            full = self.svc.run_draw_job(self.payload)
        self.assertEqual(full["collection"]["mode"], "full")
        self.assertEqual(full["collection"]["successful_pages"], [1, 2, 3])
        proof = load(self.camp / "round_01/proof.json")
        records = tp.read_jsonl(str(self.camp / "round_01/replies.jsonl"))
        proof["collection"]["successful_pages"] = [1, 3]
        self.assertFalse(lt.verify_proof(proof, records)["passed"])
        with self.assertRaises(tp.ParseError):
            tp.collection_info([records[0], records[-1]])

    def test_cli_collect_preserves_page_evidence_and_refuses_gaps(self):
        args = ["collect", "--tid", "101", "--out", str(self.source)]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            before = self.source.read_bytes()
            with pages(3, "空页"):
                self.assertNotEqual(lt.main(args), 0)
            self.assertEqual(before, self.source.read_bytes())
            with pages(4):
                self.assertEqual(lt.main(args + ["--pages", "2,4"]), 0)
        res = run_cli(self.root, "draw", "--input", self.source, "--prize", "茶=1")
        self.assertEqual(res.returncode, 0, res.stderr)
        proof = load(next(self.results.glob("*/proof.json")))
        self.assertEqual(proof["collection"]["successful_pages"], [2, 4])
        self.assertEqual(proof["tid"], 101)

    def test_inherited_eligibility_explicit_clear_and_old_state(self):
        first = dict(self.payload, exclude_op=False, floor_range="2-22", require_keyword="合格",
                     min_length=2, blacklist=["2"], weight_by_replies=True, backup=0, pages="2,4", delay=0.8)
        with mock.patch.object(tp, "fetch_pc_api", return_value=replies()) as fetched:
            r1 = self.svc.run_draw_job(first)
            self.assertEqual(r1["stats"]["unique_users"], 10)
            cid = r1["campaign_id"]
            r2 = self.svc.run_draw_job({"mode": "round", "campaign_id": cid})
            self.assertEqual(r2["stats"]["unique_users"], 8)
            self.assertEqual(r2["options"]["blacklist"], ["2"])
            self.assertFalse(r2["options"]["exclude_op"])
            self.assertTrue(r2["options"]["weight_by_replies"])
            self.assertEqual(r2["backup"], [])
            self.assertEqual(fetched.call_args.kwargs["pages"], "2,4")
            self.assertEqual(fetched.call_args.kwargs["delay"], 0.8)
            camp = self.svc.get_campaign(cid)
            self.assertEqual(camp["total"], 0)
            self.assertNotIn("previous_winners", camp["options"])
            self.assertEqual(camp["options"]["blacklist"], ["2"])
            self.assertTrue(self.svc.verify({"draw_id": r2["draw_id"]})["passed"])

            # 还原旧活动快照，旧版第二轮将首轮 UID 混进用户手填黑名单。
            state = load(self.camp / "state.json")
            for field in ("options", "backup", "pages", "delay"):
                state.pop(field)
            state["version"] = 1
            save(self.camp / "state.json", state)
            proof_path = self.camp / "round_02/proof.json"
            old = load(proof_path)
            old["version"] = 1
            old.pop("collection")
            old["options"].pop("previous_winners")
            old["options"]["blacklist"] += [str(w["user_id"]) for w in r1["winners"]]
            save(proof_path, old)
            self.assertTrue(self.svc.verify({"draw_id": r2["draw_id"]})["passed"])
            recovered = self.svc.get_campaign(cid)
            self.assertEqual(recovered["options"], camp["options"])
            self.assertEqual(recovered["backup"], 0)
            r3 = self.svc.run_draw_job({"mode": "round", "tid": 101})
            self.assertEqual(r3["stats"]["unique_users"], 6)
            r4 = self.svc.run_draw_job(dict(self.payload, floor_range="", require_keyword="",
                                            min_length=0, weight_by_replies=False, blacklist=[]))
            self.assertEqual(r4["stats"]["unique_users"], 18)
            self.assertFalse(r4["options"]["weight_by_replies"])
            self.assertIsNone(r4["options"]["floor_range"])

    def test_cross_round_identity_is_typed_and_replayable(self):
        first = dict(replies()[2], user_id=5314, user_name="Alice", portrait="tie.a?size=50")
        second = [
            dict(replies()[3], user_id=7399, nickname="5314"),
            dict(replies()[4], user_id=0, user_name="aLice"),
            dict(replies()[5], user_id=0, user_name="", portrait="tie.a"),
            dict(replies()[6], user_id=5314, user_name="改名"),
            dict(replies()[7], user_id=8000, user_name="Alice"),
        ]
        with mock.patch.object(tp, "fetch_pc_api", side_effect=[[first], second]):
            self.svc.run_draw_job(self.payload)
            detail = self.svc.run_draw_job(self.payload)
        self.assertEqual({w["user_id"] for w in detail["winners"]}, {7399, 8000})
        self.assertEqual(detail["stats"]["blacklisted"], 3)
        self.assertEqual(detail["options"]["blacklist"], [])
        self.assertEqual(detail["options"]["previous_winners"], [
            {"user_id": 5314, "user_name": "alice", "portrait": "tie.a"}
        ])
        self.assertTrue(self.svc.verify({"draw_id": detail["draw_id"]})["passed"])
        manual, _ = lt.build_pool(second, {"blacklist": ["5314"]})
        self.assertNotIn(7399, {p["user_id"] for p in manual})

    def test_weak_identity_notice_and_completed_campaign_tid_check(self):
        rows = replies()
        for row in rows:
            row.update(user_id=0, user_name="", portrait="")
        with mock.patch.object(tp, "fetch_pc_api", return_value=rows):
            self.svc.run_draw_job(dict(self.payload, total=4))
            done = self.svc.run_draw_job({"mode": "round", "tid": 101})
        self.assertIn("仅有昵称", done["tieba_post"])
        self.assertIn("仅有昵称", self.svc.get_draw_report_html(done["draw_id"]))
        self.assertTrue(self.svc.verify({"draw_id": done["draw_id"]})["passed"])
        tp.write_jsonl(replies(tid=202), str(self.source))
        bad = run_cli(self.root, "round", "--campaign-dir", self.camp, "--input", self.source)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("tid", bad.stderr)
        self.assertEqual(len(load(self.camp / "state.json")["rounds"]), 2)

    def test_new_campaign_is_isolated_and_implicit_continuation_keeps_working(self):
        with mock.patch.object(tp, "fetch_pc_api", return_value=replies()):
            a = self.svc.run_draw_job(dict(self.payload, create_new=True, prize="茶", seed="a"))
            b = self.svc.run_draw_job(dict(self.payload, campaign_id="", prize="咖啡", seed="a"))
            self.assertNotEqual(a["campaign_id"], b["campaign_id"])
            self.assertEqual(self.svc.get_campaign(a["campaign_id"])["prize"], "茶")
            self.assertEqual(b["round"], 1)
            self.assertEqual([w["key"] for w in a["winners"]], [w["key"] for w in b["winners"]])
            first = self.svc.run_draw_job(dict(self.payload, total=3))
            last = self.svc.run_draw_job({"mode": "round", "tid": 101})
        self.assertEqual(first["campaign_id"], last["campaign_id"])
        self.assertEqual(last["round"], 2)
        camp = self.svc.get_campaign(last["campaign_id"])
        self.assertEqual((camp["drawn"], camp["remaining"], camp["finished"]), (3, 0, True))
        csv_data, _ = self.svc.get_draw_csv(last["draw_id"], "all")
        self.assertEqual(len(list(csv.reader(io.StringIO(csv_data.decode("utf-8-sig"))))), 4)

    def test_round_recovers_each_interrupted_artifact_without_refetch(self):
        original_replace = os.replace
        names = ("replies.jsonl", "winners.csv", "backup.csv", "participants.csv", "winners.md",
                 "tieba_post.txt", "proof.json", "report.html", "state.json", "won.txt", "all_winners.csv")
        for name in names:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                payload = dict(self.payload, total=2, create_new=True, request_id="retry-" + name)
                svc = service.LotteryService(tmp)

                def replace(src, dst):
                    if Path(dst).name == name:
                        raise OSError("模拟写入中断")
                    original_replace(src, dst)

                with mock.patch.object(tp, "fetch_pc_api", return_value=replies()), \
                        mock.patch.object(os, "replace", side_effect=replace), \
                        self.assertRaisesRegex(OSError, "模拟写入中断"):
                    svc.run_draw_job(payload)
                camp = next(Path(tmp).glob("campaign_*"))
                pending = load(camp / ".pending.json")
                if name not in ("state.json", "won.txt", "all_winners.csv"):
                    self.assertFalse(list(camp.glob("round_*")))
                restored = service.LotteryService(tmp)
                with mock.patch.object(tp, "fetch_pc_api", side_effect=AssertionError("不应重复采集")):
                    done = restored.run_draw_job(payload)
                    again = restored.run_draw_job(payload)
                self.assertEqual(done, again)
                self.assertEqual(done["result_sha256"], pending["proof"]["result_sha256"])
                self.assertEqual(done["seed"], pending["proof"]["seed"])
                self.assertTrue(done["job_summary"]["finished"])
                self.assertFalse((camp / ".pending.json").exists())
                self.assertEqual(len(list(camp.glob("round_*"))), 1)
                self.assertEqual(len(load(camp / "state.json")["winners"]), 2)
                self.assertEqual(len((camp / "won.txt").read_text().splitlines()), 2)
                self.assertEqual(len((camp / "all_winners.csv").read_text().splitlines()), 3)
                self.assertTrue(restored.verify({"draw_id": done["draw_id"]})["passed"])

    def test_request_id_conflict_timeout_and_concurrent_submissions(self):
        for kind, payload in (("draw", self.draw), ("round", self.payload)):
            with self.subTest(kind=kind), mock.patch.object(tp, "fetch_pc_api", return_value=replies()):
                request = dict(payload, request_id="one-" + kind)
                with ThreadPoolExecutor(max_workers=4) as pool:
                    futures = [
                        pool.submit(service.LotteryService(str(self.results)).run_draw_job, request)
                        for _ in range(4)
                    ]
                    draws = [f.result(timeout=10) for f in futures]
                self.assertEqual(len({v["draw_id"] for v in draws}), 1)
                self.assertEqual(len({v["seed"] for v in draws}), 1)
                self.assertEqual(len({v["result_sha256"] for v in draws}), 1)
                with self.assertRaisesRegex(LotteryServiceError, "request_id"):
                    self.svc.run_draw_job(dict(request, backup=3))
                self.svc.run_draw_job(dict(payload, request_id="two-" + kind))
                self.assertEqual(self.svc.run_draw_job(request), draws[0])
        self.assertEqual(len(self.svc.list_records()["draws"]), 2)
        self.assertEqual(len(load(self.camp / "state.json")["rounds"]), 2)

    def test_standalone_retry_after_report_failure_keeps_original_seed(self):
        request = dict(self.draw, request_id="standalone-retry")
        with mock.patch.object(tp, "fetch_pc_api", return_value=replies()), \
                mock.patch("report.render", side_effect=OSError("模拟中断")), self.assertRaises(OSError):
            self.svc.run_draw_job(request)
        pending = next(self.results.glob(".draw_*.pending.json"))
        proof = load(pending)["proof"]
        self.assertEqual(self.svc.list_records()["total_records"], 0)
        with mock.patch.object(tp, "fetch_pc_api", side_effect=AssertionError("不应重复采集")):
            restored = self.svc.run_draw_job(request)
            self.assertEqual(restored, self.svc.run_draw_job(request))
        self.assertFalse(pending.exists())
        self.assertEqual(restored["result_sha256"], proof["result_sha256"])
        self.assertEqual(restored["seed"], proof["seed"])
        self.assertEqual(self.svc.list_records()["total_records"], 1)

    def test_old_campaign_infers_tid_from_stored_snapshot(self):
        with mock.patch.object(tp, "fetch_pc_api", return_value=replies()):
            first = self.svc.run_draw_job(self.payload)
        state = load(self.camp / "state.json")
        state.pop("options")
        state["tid"] = 0
        save(self.camp / "state.json", state)
        path = self.camp / "round_01/proof.json"
        proof = load(path)
        proof["version"] = 1
        proof["tid"] = 0
        proof.pop("collection")
        save(path, proof)
        self.assertEqual(self.svc.get_campaign(first["campaign_id"])["tid"], 101)
        with self.assertRaisesRegex(LotteryServiceError, "tid"):
            self.svc.prepare_run_payload({"mode": "round", "campaign_id": first["campaign_id"], "tid": 202})
        tp.write_jsonl(replies(tid=202), str(self.source))
        bad = run_cli(self.root, "round", "--campaign-dir", self.camp, "--input", self.source)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("tid", bad.stderr)
        self.assertFalse((self.camp / "round_02").exists())

    def test_cli_interruption_implicit_retry_and_repeated_rounds(self):
        args = ["round", "--input", str(self.source), "--campaign-dir", str(self.camp),
                "--per-round", "2", "--require-keyword", "合格", "--blacklist", "2",
                "--min-length", "2", "--exclude-op", "--weight-by-replies", "--backup", "0"]
        with mock.patch.object(lt, "write_all_winners_csv", side_effect=OSError("模拟磁盘故障")), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertNotEqual(lt.main(args), 0)
        old = load(self.camp / "round_01/proof.json")
        for n in (1, 2):
            result = run_cli(self.root, *args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(load(self.camp / "state.json")["rounds"]), n)
        self.assertEqual(old, load(self.camp / "round_01/proof.json"))
        explicit = ["round", "--input", self.source, "--campaign-dir", self.camp, "--request-id", "cli-test"]
        with ThreadPoolExecutor(max_workers=3) as pool:
            attempts = [pool.submit(run_cli, self.root, *explicit) for _ in range(3)]
            for future in attempts:
                result = future.result(timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(load(self.camp / "state.json")["rounds"]), 3)
        proof = load(self.camp / "round_03/proof.json")
        self.assertEqual(proof["stats"]["unique_users"], old["stats"]["unique_users"] - 4)
        self.assertEqual(proof["options"]["blacklist"], ["2"])
        self.assertTrue(proof["options"]["weight_by_replies"])
        self.assertEqual(proof["backup_count"], 0)
        cid = "campaign:campaign_101"
        with mock.patch.object(tp, "fetch_pc_api", return_value=replies()):
            next_draw = self.svc.run_draw_job({"mode": "round", "campaign_id": cid})
        self.assertEqual(next_draw["stats"]["unique_users"], old["stats"]["unique_users"] - 6)

    def test_cli_rejects_mixed_or_conflicting_tid_and_supports_unknown_source(self):
        args = ["round", "--input", self.source, "--campaign-dir", self.camp, "--per-round", "2"]
        bad = run_cli(self.root, *args, "--tid", "202")
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("tid", bad.stderr)
        self.assertFalse(self.camp.exists())
        self.assertEqual(run_cli(self.root, *args).returncode, 0)
        before = (self.camp / "state.json").read_bytes()
        for sample in (replies(tid=202), replies() + replies(tid=202)):
            tp.write_jsonl(sample, str(self.source))
            bad = run_cli(self.root, *args)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("tid", bad.stderr)
            self.assertEqual((self.camp / "state.json").read_bytes(), before)
            self.assertFalse((self.camp / "round_02").exists())
        unknown = replies()
        for rec in unknown:
            rec.pop("tid")
        tp.write_jsonl(unknown, str(self.source))
        done = run_cli(self.root, *args)
        self.assertEqual(done.returncode, 0, done.stderr)
        proof = load(self.camp / "round_02/proof.json")
        self.assertEqual(proof["tid"], 101)
        verified = lt.verify_proof(proof, unknown)
        self.assertTrue(verified["passed"])
        self.assertIn("无法验证原帖", str(verified["checks"]))

    def test_single_draw_snapshot_moved_and_explicit_source_precedence(self):
        args = ["draw", "--input", self.source, "--prize", "茶=2"]
        for tid in (101, 202):
            tp.write_jsonl(replies(tid=tid), str(self.source))
            result = run_cli(self.root, *args)
            self.assertEqual(result.returncode, 0, result.stderr)
        dirs = list(self.results.glob("*/proof.json"))
        self.assertEqual(len(dirs), 2)
        original = next(p for p in dirs if load(p)["tid"] == 101)
        self.assertEqual(load(original)["source"], "replies.jsonl")
        moved = self.results / "moved"
        original.parent.rename(moved)
        check = ["verify", "--proof", moved / "proof.json"]
        self.assertEqual(run_cli(self.root, *check).returncode, 0)
        self.assertEqual(run_cli(self.root, *check, "--input", self.source).returncode, 2)
        self.assertTrue(self.svc.get_draw("draw:moved")["can_verify"])
        self.assertTrue(self.svc.verify({"draw_id": "draw:moved"})["passed"])
        legacy = load(moved / "proof.json")
        legacy["source"] = "external.jsonl"
        save(moved / "proof.json", legacy)
        tp.write_jsonl(replies(), str(self.root / "external.jsonl"))
        self.assertEqual(run_cli(self.root, *check).returncode, 0)

    def test_tampered_stats_source_and_legacy_proofs(self):
        rows = replies()
        with mock.patch.object(tp, "fetch_pc_api", return_value=rows):
            draw_id = self.svc.run_draw_job(self.draw)["draw_id"]
        path = next(self.results.glob("*/proof.json"))
        proof = load(path)
        for name in ("unique_users", "total_replies", "duplicate_hits", "blacklisted", "keymix"):
            bad = copy.deepcopy(proof)
            bad["stats"][name] = 999
            self.assertFalse(lt.verify_proof(bad, rows)["passed"])
        for tid in (0, 202):
            save(path, dict(proof, tid=tid))
            self.assertFalse(self.svc.verify({"draw_id": draw_id})["passed"])
            with self.assertRaisesRegex(LotteryServiceError, "不一致"):
                self.svc.get_draw_report_html(draw_id)
        mixed = copy.deepcopy(rows)
        mixed[0]["tid"] = 202
        amended = dict(proof, input_sha256=lt.input_fingerprint(mixed))
        self.assertFalse(lt.verify_proof(amended, mixed)["passed"])
        proof["version"] = 1
        proof.pop("collection")
        proof["tid"] = 0
        self.assertTrue(lt.verify_proof(proof, rows)["passed"])
        proof.pop("stats")
        self.assertTrue(lt.verify_proof(proof, rows)["passed"])
        proof["tid"] = 202
        self.assertFalse(lt.verify_proof(proof, rows)["passed"])

    def test_legacy_v1_filter_rules(self):
        rows = replies(8)
        rows[1]["user_name"] = rows[0]["user_name"]
        rows[2]["portrait"] = "旧黑名单"
        opts = {"exclude_op": True, "blacklist": ["旧黑名单"]}
        pool, stats = lt.build_pool(rows, opts, legacy_v1=True)
        self.assertEqual(stats["unique_users"], 7)
        prizes = [{"name": "茶", "count": 2}]
        result = lt.run_draw(pool, prizes, "123", legacy_v1=True)
        proof = {
            "version": 1, "algorithm": lt.ALGORITHM_V1, "seed": "123", "tid": 101,
            "prizes": prizes, "options": opts, "winners": result["winners"], "stats": stats,
            "input_sha256": lt.input_fingerprint(rows), "pool_sha256": lt.pool_fingerprint(pool, legacy_v1=True),
            "result_sha256": lt.result_fingerprint(result["winners"], legacy_v1=True),
        }
        self.assertTrue(lt.verify_proof(proof, rows)["passed"])

    def test_snapshot_web_budget_and_old_large_snapshot_cli(self):
        rows = replies(2900)
        for row in rows:
            row["content"] = "抽" * 2200
        with mock.patch.object(tp, "fetch_pc_api", return_value=rows):
            for payload in (self.draw, self.payload):
                with self.assertRaisesRegex(LotteryServiceError, "16 MiB"):
                    self.svc.run_draw_job(payload)
        self.assertFalse(list(self.results.rglob("proof.json")))
        tp.write_jsonl(rows, str(self.source))
        result = run_cli(self.root, "draw", "--input", self.source, "--prize", "茶=1")
        self.assertEqual(result.returncode, 0, result.stderr)
        path = next(self.results.glob("*/proof.json"))
        detail = self.svc.get_draw("draw:" + path.parent.name)
        self.assertFalse(detail["can_verify"])
        self.assertIn("lottery.py verify", detail["verify_unavailable_reason"])
        with self.assertRaisesRegex(LotteryServiceError, "lottery.py verify"):
            self.svc.verify({"draw_id": detail["draw_id"]})
        self.assertNotEqual(run_cli(self.root, "verify", "--proof", path, "--max-input-mib", 8).returncode, 0)
        self.assertEqual(run_cli(self.root, "verify", "--proof", path).returncode, 0)
        with mock.patch.object(service, "_MAX_VERIFY_LINES", 10), \
                mock.patch.object(tp, "fetch_pc_api", return_value=replies()), \
                self.assertRaisesRegex(LotteryServiceError, "行数"):
            self.svc.run_draw_job(self.payload)

    def test_invalid_options_and_verify_code_have_field_errors(self):
        with mock.patch.object(tp, "fetch_pc_api", return_value=replies()):
            draw_id = self.svc.run_draw_job(self.draw)["draw_id"]
        for bad in ("中文", "TL-OOOO-0000", 5, [], {}):
            with self.assertRaisesRegex(LotteryServiceError, "code") as error:
                self.svc.verify({"draw_id": draw_id, "code": bad})
            self.assertEqual(error.exception.status_code, 400)
        self.assertTrue(self.svc.verify({"draw_id": draw_id, "code": ""})["passed"])
        proof = load(next(self.results.glob("*/proof.json")))
        jsonl = self.source.read_text(encoding="utf-8")
        for field, bad in (
            ("require_keyword", 123), ("floor_range", [1, "2"]), ("exclude_op", "true"),
            ("weight_by_replies", 0), ("min_length", -1), ("blacklist", [True]),
            ("previous_winners", [{"user_id": "5"}]),
        ):
            altered = copy.deepcopy(proof)
            altered["options"][field] = bad
            with self.subTest(field=field), self.assertRaisesRegex(LotteryServiceError, field) as error:
                self.svc.verify({"proof": altered, "replies_jsonl": jsonl})
            self.assertEqual(error.exception.status_code, 400)

    @unittest.skipUnless(shutil.which("node"), "本地没有 Node.js")
    def test_history_controls_search_pagination_and_deep_links(self):
        script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const source = require('node:fs').readFileSync('web/js/lottery.js', 'utf8');
const elements = new Map();
function $(id) {
  if (!elements.has(id)) {
    const classes = new Set();
    const events = {};
    elements.set(id, {
      events, dataset: {}, value: '', innerHTML: '',
      classList: {
        add: s => classes.add(s), remove: s => classes.delete(s), contains: s => classes.has(s),
        toggle(s, on) { if (on) classes.add(s); else classes.delete(s); }
      },
      addEventListener(name, cb) { events[name] = cb; },
      querySelectorAll() { return []; }, focus() {}, scrollIntoView() {}
    });
  }
  return elements.get(id);
}
const select = $('#lot-verify-draw');
Object.defineProperty(select, 'value', {
  get() { return this.selected || ''; },
  set(id) { this.selected = this.innerHTML.includes('value="' + id + '"') ? id : ''; }
});
select.appendChild = opt => { select.innerHTML += '<option value="' + opt.value + '"></option>'; };
const draws = Array.from({length:205}, (_, i) => ({
  id: 'draw:item_' + i, tid: 700000 + i, prizes: [{name: i === 204 ? '特别 KFC 奖' : '茶', count:1}]
}));
const campaigns = Array.from({length:201}, (_, i) => ({
  id: 'campaign:campaign_' + i, title: i === 200 ? '跨年活动' : '咖啡', tid: 800000 + i,
  prize_names: i === 200 ? ['早期奖品'] : ['拿铁'],
  rounds: Array.from({length: i === 0 ? 15 : 1}, (_, j) => ({
    round: j + 1, draw_id: 'campaign:campaign_' + i + '/round_' + String(j + 1).padStart(2, '0')
  }))
}));
const requests = [], verifications = [], alerts = [], detailCalls = [];
const winners = [
  {display:'吧友12（user12）', nickname:'吧友12', user_name:'user12'},
  {display:'吧友13 (user13)', nickname:'吧友13', user_name:'user13'},
  {display:'吧友14', nickname:'吧友14', user_name:'user14'},
  {nickname:'吧友15', user_name:'user15'},
  {display:'user16', nickname:'user16', user_name:'user16'},
  {display:'吧友17（别名）', nickname:'吧友17', user_name:'user17'}
];
let deferDetail = false, finishDetail;
let verifyResponse = () => ({passed:true, checks:[]});
let noHistory = false, failPage = false;
const api = async (url, options) => {
  if (url.startsWith('/api/lottery/records')) {
    const params = new URL(url, 'http://localhost').searchParams;
    const offset = Number(params.get('offset'));
    requests.push(offset);
    if (offset && failPage) { failPage = false; throw Error('模拟翻页失败'); }
    if (noHistory) return {campaigns:[], draws:[], total_records:0, total_campaigns:0, total_draws:0};
    return {campaigns:campaigns.slice(offset, offset+200), draws:draws.slice(offset, offset+200),
            total_records:420, total_draws:205, total_campaigns:201, latest_draw_id:draws[0].id, limit:200};
  }
  if (url.includes('/lottery/draw?')) {
    const id = new URL(url, 'http://localhost').searchParams.get('id');
    detailCalls.push(id);
    if (deferDetail) await new Promise(resolve => { finishDetail = resolve; });
    return {draw:{draw_id:id, tid:101, stats:{}, winners, backup:[]}};
  }
  if (url.endsWith('/verify')) {
    verifications.push(options.body.draw_id);
    return verifyResponse(options.body);
  }
  throw Error(url);
};
const routes = [];
const c = vm.createContext({
  $, api, esc:String, fmtIso:String, safeHttpUrl:String, syncSegmented(){}, bindActivate(){},
  replaceRoute(route, params) { routes.push([route, params.tab, params.draw]); },
  document:{createElement:()=>({})}, Option:function(text,value){this.value=value;},
  abortController(){}, makeAbortController:()=>null, isAbortError:()=>false,
  sharedContext:{activeRoute:'lottery'}, withBusy:(el,fn)=>fn(), toast:msg=>alerts.push(msg)
});
vm.runInContext(source.slice(source.indexOf('const RECORD_BATCH')).replace(/export /g, '') +
                '\nglobalThis.state = state;', c);
const settle = () => new Promise(resolve => setImmediate(resolve));
const hidden = id => $(id).classList.contains('hidden');
const chooseRound = drawId => $('#lot-campaigns').events.click({target:{
  closest:selector => selector === '[data-open-draw]' ? {dataset:{openDraw:drawId}} : null
}});
const search = async text => {
  $('#lot-record-search').value = text;
  $('#lot-record-search').events.input();
  await settle();
};
(async () => {
  c.initLottery();
  await c.activateLottery(new URLSearchParams());
  assert.deepEqual(requests, [0]);
  assert.equal(c.state.selectedDrawId, draws[0].id, '首页与记录页应默认选择同一场最新开奖');
  const names = $('#lot-winners-tbody').innerHTML.replace(/<[^>]+>/g, '');
  for (const row of winners) {
    assert.equal(names.split(row.user_name).length - 1, 1, names);
  }
  assert.match(names, /吧友12（user12）/);
  assert.match(names, /吧友13 \(user13\)/);
  assert.match(names, /吧友14 \(user14\)/);
  assert.equal(($('#lot-draws').innerHTML.match(/data-draw-id=/g) || []).length, 24);
  assert.equal(($('#lot-campaigns').innerHTML.match(/data-continue-camp=/g) || []).length, 24);
  assert.ok(!$('#lot-campaigns').innerHTML.includes('campaign_0/round_01"'));
  $('#lot-campaigns').events.click({target:{closest:()=>({dataset:{earlierRounds:campaigns[0].id}})}});
  assert.ok($('#lot-campaigns').innerHTML.includes('campaign_0/round_01"'));
  $('#lot-record-more').events.click();
  assert.equal(($('#lot-draws').innerHTML.match(/data-draw-id=/g) || []).length, 48);
  failPage = true;
  await search('跨年');
  assert.match($('#lot-record-count').textContent, /加载更多/);
  assert.ok(!hidden('#lot-record-more'));
  $('#lot-record-more').events.click();
  await settle();
  assert.deepEqual(requests, [0,200,200]);
  assert.match($('#lot-campaigns').innerHTML, /跨年活动/);
  assert.ok(hidden('#lot-draws-card'));
  await search('早期奖品');
  assert.match($('#lot-campaigns').innerHTML, /跨年活动/);
  await search('kfc');
  assert.match($('#lot-draws').innerHTML, /特别 KFC 奖/);
  assert.ok(hidden('#lot-campaigns-card'));
  await search('https://tieba.baidu.com/p/700204?pn=2');
  assert.match($('#lot-draws').innerHTML, /item_204/);
  await search('#800200');
  assert.match($('#lot-campaigns').innerHTML, /跨年活动/);
  chooseRound('campaign:campaign_200/round_01');
  await settle();
  assert.equal(c.state.selectedDraw.draw_id, 'campaign:campaign_200/round_01');
  assert.deepEqual(routes.at(-1), ['lottery', 'records', 'campaign:campaign_200/round_01']);
  assert.ok(!hidden('#lot-detail'));
  await search('咖啡');
  assert.ok(hidden('#lot-detail'));
  deferDetail = true;
  chooseRound('campaign:campaign_1/round_01');
  await search('#800010');
  deferDetail = false;
  finishDetail();
  await settle();
  assert.ok(hidden('#lot-detail'), '迟到的详情不能覆盖其他活动的搜索结果');
  assert.equal(routes.at(-1)[2], 'campaign:campaign_200/round_01');
  chooseRound('campaign:campaign_10/round_01');
  await settle();
  assert.ok(!hidden('#lot-detail'));
  assert.match($('#lot-detail-sub').innerHTML, /campaign_10\/round_01/);
  await search('咖啡');
  assert.ok(!hidden('#lot-detail'));
  assert.match($('#lot-campaigns').innerHTML, /campaign_10\/round_01" aria-current="true"/);
  await search('#800001');
  assert.ok(hidden('#lot-detail'));
  await c.loadRecords();
  await settle();
  assert.ok(hidden('#lot-detail'));
  const beforeClear = detailCalls.length;
  $('#lot-record-clear').events.click();
  await settle();
  assert.equal(detailCalls.length, beforeClear + 1);
  assert.equal(c.state.selectedDraw.draw_id, 'campaign:campaign_10/round_01');
  assert.ok(!hidden('#lot-detail'));
  await search('没有该奖');
  assert.match($('#lot-record-count').textContent, /未找到/);
  assert.ok(hidden('#lot-records-empty') && hidden('#lot-record-more') && hidden('#lot-detail'));
  $('#lot-record-clear').events.click();
  assert.ok(hidden('#lot-record-clear') && !hidden('#lot-record-more'));
  assert.ok(!hidden('#lot-detail'));
  assert.equal(detailCalls.length, beforeClear + 1, '清空搜索可复用已经载入的详情');
  assert.equal(($('#lot-draws').innerHTML.match(/data-draw-id=/g) || []).length, 24);
  await c.activateLottery(new URLSearchParams({draw:'draw:item_204'}));
  assert.equal(c.state.selectedDraw.draw_id, 'draw:item_204');
  await c.activateLottery(new URLSearchParams({tab:'verify', draw:'campaign:campaign_200/round_01'}));
  await settle();
  assert.equal(select.value, 'campaign:campaign_200/round_01');
  assert.match(select.innerHTML, /draw:item_204/);
  assert.match(select.innerHTML, /campaign_0\/round_01/);
  assert.deepEqual(verifications, ['campaign:campaign_200/round_01']);
  assert.equal(alerts.length, 1, alerts.join(';'));
  const result = $('#lot-verify-result');
  const code = $('#lot-verify-code');
  const hit = {passed:true, code_match:{matched:true, winner:{display:'命中人'}}};
  verifyResponse = () => hit;
  code.value = 'TL-1234-5678';
  await c.runSavedVerify();
  assert.match(result.innerHTML, /命中人/);
  code.value = '中文';
  verifyResponse = () => { throw Error('code 格式无效'); };
  await c.runSavedVerify();
  assert.ok(hidden('#lot-verify-result'));
  assert.equal(result.innerHTML, '');
  assert.equal(alerts.at(-1), 'code 格式无效');
  let completeSaved;
  code.value = '';
  verifyResponse = () => new Promise(resolve => { completeSaved = resolve; });
  const slowSaved = c.runSavedVerify();
  assert.ok($('#lot-verify-saved-btn').disabled);
  c.setVerifyMode('offline');
  assert.ok(!$('#lot-verify-saved-btn').disabled);
  $('#lot-verify-proof').value = '{}';
  $('#lot-verify-jsonl').value = '{"floor": 1}';
  verifyResponse = body => {
    assert.equal(body.replies_jsonl, '{"floor": 1}');
    return {passed:false};
  };
  await c.runOfflineVerify();
  assert.match(result.innerHTML, /复核未通过/);
  completeSaved(hit);
  await slowSaved;
  assert.match(result.innerHTML, /复核未通过/);
  assert.doesNotMatch(result.innerHTML, /命中人/);
  $('#lot-verify-jsonl').events.input();
  assert.equal(result.innerHTML, '');
  let failOffline;
  verifyResponse = () => new Promise((_, reject) => { failOffline = reject; });
  const stale = c.runOfflineVerify();
  $('#lot-verify-proof').events.input();
  assert.ok(!$('#lot-verify-offline-btn').disabled);
  failOffline(Error('过期错误'));
  await stale;
  assert.equal(alerts.length, 2);
  c.setVerifyMode('saved');
  verifyResponse = () => new Promise(resolve => { completeSaved = resolve; });
  const edited = c.runSavedVerify();
  code.value = '不同的输入';
  completeSaved(hit);
  await edited;
  assert.ok(hidden('#lot-verify-result'));
  code.value = '';
  verifyResponse = () => hit;
  await c.runSavedVerify();
  select.events.change({currentTarget:select});
  assert.deepEqual(routes.at(-1), ['lottery', 'verify', select.value]);
  assert.equal(result.innerHTML, '');
  noHistory = true;
  await c.activateLottery(new URLSearchParams({tab:'records'}));
  assert.ok(!hidden('#lot-records-empty') && hidden('#lot-detail'));
})().catch(err=>{console.error(err);process.exitCode=1;});
"""
        proc = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    @unittest.skipUnless(shutil.which("node"), "本地没有 Node.js")
    def test_form_retry_and_campaign_cards_offline(self):
        # 直接运行实际模块的表单逻辑，用内存对象模拟元素和 HTTP 响应。
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('web/js/lottery.js', 'utf8');
const elements = new Map();
function $(id) {
  if (!elements.has(id)) elements.set(id, {
    get value() { return this.text || ''; }, set value(value) { this.text = String(value); },
    classList: {toggle() {}}, scrollIntoView() {}, checked: false
  });
  return elements.get(id);
}
const sent = [];
let tracked;
const memory = new Map();
const sessionStorage = {
  getItem: (key) => memory.get(key),
  setItem: (key, val) => memory.set(key, val),
  removeItem: (key) => memory.delete(key)
};
const campaign = {
  id: 'campaign:campaign_101', tid: 101, prize: '茶', total: 0, per_round: 2, backup: 0,
  pages: '2,4', delay: 0.8, options: {
    blacklist: ['2'], floor_range: [2,22], require_keyword: '合格', min_length: 2,
    weight_by_replies: true, exclude_op: false
  }
};
const api = async (path, opts) => {
  if (path.startsWith('/api/lottery/campaign?')) return {campaign};
  sent.push(opts.body);
  if (sent.length === 1) throw Error('模拟超时');
  return {job_id: 'job'};
};
const context = vm.createContext({
  $, api, sessionStorage, crypto: require('node:crypto').webcrypto,
  esc: String, syncSegmented() {}, replaceRoute() {}, toast() {}, splitTokens: s => s.split('\n').filter(Boolean),
  trackJob(info) { tracked = info; }
});
vm.runInContext(source.slice(source.indexOf('const RECORD_BATCH')).replace(/export /g, '') +
  '\nglobalThis.state = state;', context);
(async () => {
  $('#lot-pages-mode').value = 'prefix';
  $('#lot-pages').value = '3';
  $('#lot-prizes').value = '茶=1';
  await context.prefillContinueCampaign(campaign.id);
  assert.equal($('#lot-pages-mode').value, 'range');
  assert.equal($('#lot-page-range').value, '2,4');
  assert.ok($('#lot-pages').disabled && !$('#lot-page-range').disabled);
  await context.submitLotteryRun();
  context.state.pendingRuns.clear();
  await context.submitLotteryRun();
  assert.equal(sent[0].request_id, sent[1].request_id);
  assert.equal(sent[1].total, 0);
  assert.equal(sent[1].backup, 0);
  assert.equal(sent[1].exclude_op, false);
  assert.equal(sent[1].weight_by_replies, true);
  assert.equal(sent[1].floor_range, '2-22');
  assert.equal(sent[1].require_keyword, '合格');
  assert.equal(sent[1].min_length, 2);
  assert.equal(sent[1].pages, '2,4');
  assert.equal(sent[1].blacklist.join(','), '2');
  await tracked.onDone({result:{}});
  await context.submitLotteryRun();
  assert.notEqual(sent[2].request_id, sent[1].request_id);
  $('#lot-campaign-id').value = '';
  await context.submitLotteryRun();
  assert.equal(sent[3].create_new, true);
  context.setRunMode('draw');
  assert.equal($('#lot-pages-mode').value, 'prefix');
  assert.equal($('#lot-pages').value, '3');
  assert.ok(!$('#lot-pages').disabled && $('#lot-page-range').disabled);
  await context.submitLotteryRun();
  assert.equal(sent[4].pages, 3);
  context.setRunMode('round');
  assert.equal($('#lot-page-range').value, '2,4');
  $('#lot-page-range').value = '3';
  await context.submitLotteryRun();
  assert.equal(sent[5].pages, '3');
  $('#lot-page-range').value = '';
  await context.submitLotteryRun();
  assert.equal(sent.length, 6);
  campaign.pages = '3';
  await context.prefillContinueCampaign(campaign.id);
  assert.equal($('#lot-pages-mode').value, 'range');
  assert.equal($('#lot-page-range').value, '3');
  campaign.pages = '1-3';
  await context.prefillContinueCampaign(campaign.id);
  assert.equal($('#lot-pages-mode').value, 'prefix');
  await context.submitLotteryRun();
  assert.equal(sent[6].pages, 3);
  campaign.pages = '2,4';
  const late = context.prefillContinueCampaign(campaign.id);
  context.setRunMode('draw');
  await late;
  assert.equal(context.state.runMode, 'draw');
  assert.equal($('#lot-pages-mode').value, 'prefix');
  assert.equal($('#lot-pages').value, '3');
  for (const [total, drawn, remaining, status] of [[20,1,19,'余 19'], [2,2,0,'已抽满'], [0,2,0,'已抽 2 人']]) {
    context.state.campaigns = [{...campaign, total, drawn, remaining}];
    context.renderCampaigns();
    const html = $('#lot-campaigns').innerHTML;
    assert.ok(html.includes(status), html);
    if (total) assert.ok(html.includes('value="' + drawn + '" max="' + total + '"'));
    else assert.ok(!html.includes('<progress'));
  }
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
        proc = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
