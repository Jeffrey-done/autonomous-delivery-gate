from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().with_name("ledger.py")


class LedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "task"
        self.path = self.directory / "LEDGER.jsonl"

    def raw(self, command, *args):
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(SCRIPT), command,
             str(self.directory), *args],
            capture_output=True, encoding="utf-8", timeout=20,
        )

    def invoke(self, command, *args):
        result = self.raw(command, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def initialize(self):
        return self.invoke("init", "--goal", "发布日报")

    def append(self, kind, msg, data=None):
        args = ["--type", kind, "--msg", msg]
        if data is not None:
            args.extend(["--data", json.dumps(data)])
        return self.invoke("append", *args)

    def test_init_append_and_status(self):
        self.assertEqual(
            self.initialize(),
            {"goal": "发布日报", "events": 1, "last_type": "init",
             "state": "in_progress", "due_at": None},
        )
        contract = (self.directory / "CONTRACT.md").read_text(encoding="utf-8")
        for text in ("发布日报", "验收判据", "关口"):
            self.assertIn(text, contract)
        first = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(first["type"], "init")
        self.assertEqual(first["data"], {"goal": "发布日报"})
        event = self.append("progress", "数据已收集\n等待验证", {"part": 1})
        self.assertEqual(set(event), {"at", "type", "msg", "data"})
        self.assertEqual(event["data"], {"part": 1})
        self.append("verify", "检查已通过")
        self.assertEqual(self.invoke("status"), {
            "goal": "发布日报", "events": 3, "last_type": "verify",
            "state": "in_progress",
        })
        resume = self.invoke("resume-check")
        self.assertEqual(resume["decision"], "RESUME")
        self.assertEqual(resume["last_progress"]["msg"], "数据已收集\n等待验证")
        self.assertIn("CONTRACT.md", resume["next_steps"][0])
        self.assertIn("闸门", resume["next_steps"][1])

    def test_partial_event_ignored_and_repaired(self):
        self.initialize()
        self.append("progress", "已保存的进度")
        committed = self.path.read_bytes()
        partial = b'{"at":"2026-01-01","type":"done","msg":"\xe5'
        with self.path.open("ab") as out:
            out.write(partial)
            out.flush()
            os.fsync(out.fileno())

        resume = self.invoke("resume-check")
        self.assertEqual(resume["decision"], "RESUME")
        self.assertEqual(resume["events"], 2)
        self.assertEqual(resume["last_progress"]["msg"], "已保存的进度")
        self.assertEqual(self.path.read_bytes(), committed + partial)

        event = self.append("verify", "恢复后重验")
        repaired = self.path.read_bytes()
        self.assertTrue(repaired.startswith(committed))
        self.assertTrue(repaired.endswith(b"\n"))
        lines = [json.loads(line) for line in repaired.splitlines()]
        self.assertEqual([line["type"] for line in lines], ["init", "progress", "verify"])
        self.assertEqual(lines[-1], event)

    def test_complete_json_without_newline_is_uncommitted(self):
        self.initialize()
        with self.path.open("ab") as out:
            out.write(b'{"at":"now","type":"done","msg":"not committed","data":null}')
        resume = self.invoke("resume-check")
        self.assertEqual(resume["decision"], "RESUME")
        self.assertIsNone(resume["last_progress"])
        self.assertEqual(resume["events"], 1)

    def test_committed_corruption_is_not_discarded(self):
        self.initialize()
        with self.path.open("ab") as out:
            out.write(b"not-json\n")
        before = self.path.read_bytes()
        result = self.raw("append", "--type", "note", "--msg", "should fail")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid committed JSON", result.stderr)
        self.assertEqual(self.path.read_bytes(), before)

    def test_human_blocked_done_and_done_is_sticky(self):
        self.initialize()
        for kind, expected_state, expected_decision in (
            ("human", "waiting_human", "WAITING_HUMAN"),
            ("blocked", "blocked", "BLOCKED"),
            ("done", "done", "COMPLETE"),
        ):
            with self.subTest(kind=kind):
                self.append(kind, "reason: " + kind)
                self.assertEqual(self.invoke("status")["state"], expected_state)
                resume = self.invoke("resume-check")
                self.assertEqual(resume["decision"], expected_decision)
                if kind != "done":
                    self.assertEqual(resume["reason"], "reason: " + kind)
        self.append("note", "补写说明")
        resume = self.invoke("resume-check")
        self.assertEqual(resume["decision"], "COMPLETE")
        self.assertEqual(resume["last_type"], "note")

    def test_metrics(self):
        self.initialize()
        # push>0 without --reason is rejected (caliber v1: reason required)
        self.assertNotEqual(
            self.raw("metrics", "--push", "2", "--tokens", "110").returncode, 0)
        # reason counts must sum to push; unknown code rejected
        self.assertNotEqual(self.raw(
            "metrics", "--push", "2", "--tokens", "1",
            "--reason", "M1:1").returncode, 0)
        self.assertNotEqual(self.raw(
            "metrics", "--push", "1", "--tokens", "1",
            "--reason", "X9").returncode, 0)
        first = self.invoke("metrics", "--push", "2", "--tokens", "110",
                            "--reason", "M1:1", "--reason", "E1:1",
                            "--mixed", "1")
        self.assertEqual((first["push"], first["tokens"],
                          first["metrics_events"], first["mixed_review"],
                          first["classification_coverage"]),
                         (2, 110, 1, 1, 1.0))
        self.assertEqual(first["push_by_reason"]["M1"], 1)
        self.append("note", "between metrics")
        second = self.invoke("metrics", "--push", "1", "--tokens", "25",
                             "--reason", "U1")
        self.assertEqual((second["push"], second["tokens"],
                          second["metrics_events"]), (3, 135, 2))
        self.assertEqual(self.invoke("status")["last_type"], "metrics")
        self.assertEqual(self.invoke("status")["events"], 4)
        lines = [json.loads(line) for line in self.path.read_bytes().splitlines()]
        self.assertEqual(lines[-1]["data"],
                         {"push": 1, "tokens": 25, "reasons": {"U1": 1},
                          "mixed": 0, "caliber": "v1", "incremental": True})
        result = self.raw("metrics", "--push", "-1", "--tokens", "1")
        self.assertNotEqual(result.returncode, 0)
        # push=0 with a reason is rejected
        self.assertNotEqual(self.raw(
            "metrics", "--push", "0", "--tokens", "1",
            "--reason", "M1").returncode, 0)
        self.assertEqual(self.invoke("status")["events"], 4)

    def _task(self, name, due_at=None):
        directory = self.directory.parent / name
        args = [sys.executable, "-X", "utf8", str(SCRIPT), "init",
                str(directory), "--goal", name]
        if due_at:
            args += ["--due-at", due_at]
        result = subprocess.run(args, capture_output=True, encoding="utf-8",
                                timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        return directory

    def _run(self, directory, command, *args):
        result = subprocess.run(
            [sys.executable, "-X", "utf8", str(SCRIPT), command,
             str(directory), *args],
            capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_report_sample_matches_hand_computation(self):
        # Same constructed sample as the pre-landing prototype:
        # 4 tasks, push 10, user_messages 84 -> 11.90%, one per 8.4,
        # 250/100 tasks, pushed share 75%, due 2 verified-done 1 -> 50%.
        a = self._task("a", "2020-01-01T00:00:00Z")
        self._run(a, "metrics", "--push", "3", "--tokens", "100",
                  "--reason", "M1:2", "--reason", "E1:1", "--mixed", "1")
        self._run(a, "append", "--type", "verify", "--msg", "ok",
                  "--data", '{"result": "PASS"}')
        self._run(a, "append", "--type", "done", "--msg", "done")
        b = self._task("b", "2020-01-01T00:00:00Z")
        self._run(b, "metrics", "--push", "2", "--tokens", "50",
                  "--reason", "V1:1", "--reason", "U1:1")
        c = self._task("c", "2999-01-01T00:00:00Z")
        self._run(c, "metrics", "--push", "0", "--tokens", "10")
        d = self._task("d")
        self._run(d, "metrics", "--push", "5", "--tokens", "200",
                  "--reason", "E2:3", "--reason", "N1:1", "--reason", "H1:1")
        self._run(d, "append", "--type", "done", "--msg", "self-reported")
        result = subprocess.run(
            [sys.executable, "-X", "utf8", str(SCRIPT), "report",
             str(a), str(b), str(c), str(d), "--user-messages", "84"],
            capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        r = json.loads(result.stdout)
        self.assertEqual(r["caliber"], "v1")
        self.assertEqual((r["tasks"], r["push_total"], r["tokens"],
                          r["mixed_review"]), (4, 10, 360, 1))
        self.assertAlmostEqual(r["push_rate"], 10 / 84)
        self.assertAlmostEqual(r["one_per_user_messages"], 8.4)
        self.assertEqual(r["push_by_reason"],
                         {"M1": 2, "M2": 0, "E1": 1, "E2": 3, "V1": 1,
                          "V2": 0, "N1": 1, "D1": 0, "H1": 1, "U1": 1})
        self.assertEqual(r["classification_coverage"], 1.0)
        self.assertAlmostEqual(r["unknown_share_of_classified"], 0.1)
        ag = r["anti_gaming"]
        self.assertEqual(ag["pushes_per_100_tasks"], 250.0)
        self.assertEqual((ag["pushed_tasks"], ag["pushed_task_share"]),
                         (3, 0.75))
        self.assertEqual((ag["due_tasks"], ag["due_completed_verified"],
                          ag["due_completion_rate"]), (2, 1, 0.5))
        self.assertEqual(ag["due_unknown_tasks"], 1)
        self.assertEqual(ag["due_coverage"], 0.75)
        self.assertAlmostEqual(r["mixed_share_of_push_plus_mixed"], 1 / 11)
        self.assertEqual(r["tasks_without_metrics"], 0)
        # denominator smaller than numerator = window mismatch, rejected
        bad = subprocess.run(
            [sys.executable, "-X", "utf8", str(SCRIPT), "report",
             str(a), "--user-messages", "2"],
            capture_output=True, encoding="utf-8", timeout=20)
        self.assertNotEqual(bad.returncode, 0)
        # duplicate directory rejected (no double counting)
        dup = subprocess.run(
            [sys.executable, "-X", "utf8", str(SCRIPT), "report",
             str(a), str(a), "--user-messages", "84"],
            capture_output=True, encoding="utf-8", timeout=20)
        self.assertNotEqual(dup.returncode, 0)

    def test_report_legacy_unclassified_not_relabelled(self):
        self.initialize()
        with self.path.open("ab") as out:
            out.write(json.dumps(
                {"at": "2026-12-01T00:00:00+00:00", "type": "metrics",
                 "msg": "legacy", "data": {"push": 4, "tokens": 9}}
            ).encode() + b"\n")
        result = subprocess.run(
            [sys.executable, "-X", "utf8", str(SCRIPT), "report",
             str(self.directory), "--user-messages", "40"],
            capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        r = json.loads(result.stdout)
        self.assertEqual(r["legacy_unclassified_push"], 4)
        self.assertEqual(r["classification_coverage"], 0.0)
        self.assertEqual(r["push_by_reason"]["U1"], 0)
        self.assertAlmostEqual(r["push_rate"], 0.1)

    def test_concurrent_appends_do_not_lose_or_mix_lines(self):
        self.initialize()
        count = 32
        body = "x" * 12000

        def writer(index):
            return self.raw("append", "--type", "note", "--msg", f"{index}:{body}")

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(writer, range(count)))
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)

        raw = self.path.read_bytes()
        self.assertTrue(raw.endswith(b"\n"))
        events = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual(len(events), count + 1)
        self.assertEqual(events[0]["type"], "init")
        self.assertTrue(all(event["type"] == "note" for event in events[1:]))
        self.assertCountEqual(
            [event["msg"] for event in events[1:]],
            [f"{index}:{body}" for index in range(count)],
        )
        self.assertEqual(self.invoke("status")["events"], count + 1)


if __name__ == "__main__":
    unittest.main()
