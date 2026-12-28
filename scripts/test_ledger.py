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
             "state": "in_progress"},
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
        self.assertEqual(self.invoke("metrics", "--push", "2", "--tokens", "110"),
                         {"push": 2, "tokens": 110, "metrics_events": 1})
        self.append("note", "between metrics")
        self.assertEqual(self.invoke("metrics", "--push", "1", "--tokens", "25"),
                         {"push": 3, "tokens": 135, "metrics_events": 2})
        self.assertEqual(self.invoke("status")["last_type"], "metrics")
        self.assertEqual(self.invoke("status")["events"], 4)
        lines = [json.loads(line) for line in self.path.read_bytes().splitlines()]
        self.assertEqual(lines[-1]["data"], {"push": 1, "tokens": 25})
        result = self.raw("metrics", "--push", "-1", "--tokens", "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.invoke("status")["events"], 4)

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
