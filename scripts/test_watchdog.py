import functools
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest


SCRIPT = Path(__file__).resolve().with_name("watchdog.py")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/ready")
        else:
            self.send_response(204 if self.path == "/ready" else 404)
        self.end_headers()

    def log_message(self, *args):
        pass


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.registry = self.root / "registry.json"
        self.state = self.root / "state.json"
        self.report = self.root / "report.json"

    def task(self, ident, marker, **overrides):
        return dict(
            id=ident, title=ident, period_hours=24, marker=marker,
            marker_status="measured", escalate_after=2, **{}
        ) | overrides

    def invoke(self, tasks, expected_code, explicit_state=True):
        self.registry.write_text(json.dumps({"tasks": tasks}), encoding="utf-8")
        cmd = [sys.executable, str(SCRIPT), str(self.registry), "--report", str(self.report),
               "--heartbeat", str(self.root / "heartbeat.json")]
        if explicit_state:
            cmd += ["--state", str(self.state)]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, expected_code, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report, json.loads(self.report.read_text(encoding="utf-8")))
        self.assertIn("checked_at", report)
        return report

    def test_four_markers(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(
            target=functools.partial(server.serve_forever, poll_interval=0.01),
            daemon=True,
        )
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}"
        ready = self.root / "ready.txt"
        ready.write_text("hello world", encoding="utf-8")
        old = self.root / "old.txt"
        old.touch()
        timestamp = time.time() - 48 * 3600
        os.utime(old, (timestamp, timestamp))

        def fresh(path):
            return {"type": "file_fresh", "path": path, "max_age_hours": 26}

        def contains(text):
            return {"type": "file_contains", "path": "ready.txt", "text": text}

        def http(path, expected):
            return {"type": "http_status", "url": url + path, "expected_status": expected}

        def cmd(code):
            return {"type": "cmd_exit0", "argv": [sys.executable, "-c", code, "a; b"]}

        tasks = [
            self.task("fresh", fresh("ready.txt")),
            self.task("old", fresh("old.txt")),
            self.task("missing", fresh("missing")),
            self.task("contains", contains("world")),
            self.task("absent", contains("missing")),
            self.task("cmd-ok", cmd("import sys; sys.exit(sys.argv[1] != 'a; b')")),
            self.task("cmd-fail", cmd("raise SystemExit(5)")),
            self.task("http-ok", http("/ready", 204)),
            self.task("http-404", http("/missing", 404)),
            self.task("http-fail", http("/missing", 200)),
            self.task("http-redirect", http("/redirect", 302)),
        ]
        report = self.invoke(tasks, 1, explicit_state=False)
        self.assertEqual(
            [row["status"] for row in report["tasks"]],
            ["OK", "STALE", "FAIL", "OK", "FAIL", "OK", "FAIL",
             "OK", "OK", "FAIL", "OK"],
        )
        summary = report["summary"]
        self.assertEqual(
            {k: summary[k] for k in ("ok", "stale", "fail", "pending", "escalate")},
            dict(ok=6, stale=1, fail=4, pending=0, escalate=0))
        self.assertEqual(summary["unclassified_pending"], 0)
        self.assertEqual(summary["coverage"]["verified_over_total"], [6, 11])
        self.assertEqual(summary["coverage"]["due_unobserved"], 5)
        self.assertTrue(self.state.is_file())

    def test_persistence_escalation_pending_and_reset(self):
        marker = {"type": "file_contains", "path": "done", "text": "ready"}
        task = self.task("job", marker, escalate_after=3)

        for expected in (1, 2):
            row = self.invoke([task], 1)["tasks"][0]
            self.assertEqual(row["consecutive_failures"], expected)
            self.assertFalse(row["escalate"])
            stored = json.loads(self.state.read_text(encoding="utf-8"))
            self.assertEqual(stored["consecutive_failures"], {"job": expected})

        pending = dict(task, marker_status="pending", marker=None,
                       pending_class="OBSERVATION_GAP",
                       pending_reason="ran but marker not collected")
        for _ in range(2):
            row = self.invoke([pending], 0)["tasks"][0]
            self.assertEqual(row["status"], "PENDING")
            self.assertEqual(row["consecutive_failures"], 2)
            self.assertFalse(row["escalate"])
            self.assertFalse(row["heal_attempted"])

        report = self.invoke([task], 2)
        self.assertEqual(report["tasks"][0]["consecutive_failures"], 3)
        self.assertTrue(report["tasks"][0]["escalate"])
        self.assertEqual(report["summary"]["escalate"], 1)
        self.assertFalse(self.invoke([pending], 0)["tasks"][0]["escalate"])

        path = self.root / "done"
        path.write_text("ready", encoding="utf-8")
        row = self.invoke([task], 0)["tasks"][0]
        self.assertEqual((row["status"], row["consecutive_failures"]), ("OK", 0))
        path.unlink()
        self.assertEqual(self.invoke([task], 1)["tasks"][0]["consecutive_failures"], 1)

    def test_first_pending_run_keeps_zero(self):
        row = self.invoke([self.task(
            "p", None, marker_status="pending", pending_class="NOT_DUE",
            pending_reason="not due yet")], 0)["tasks"][0]
        self.assertEqual(row["pending_class"], "NOT_DUE")
        self.assertEqual((row["status"], row["consecutive_failures"]), ("PENDING", 0))

    def test_heal_success_once_and_not_when_healthy(self):
        marker = {"type": "file_contains", "path": "result", "text": "ready"}
        code = "from pathlib import Path; Path('result').open('a').write('ready\\n')"
        task = self.task("heal", marker, self_heal={
            "type": "cmd", "argv": [sys.executable, "-c", code],
        })
        row = self.invoke([task], 0)["tasks"][0]
        self.assertTrue(row["heal_attempted"])
        self.assertTrue(row["heal_result"]["command_ok"])
        self.assertEqual(row["heal_result"]["before"]["status"], "FAIL")
        self.assertEqual(row["heal_result"]["recheck_status"], "OK")
        self.assertEqual(row["consecutive_failures"], 0)
        row = self.invoke([task], 0)["tasks"][0]
        self.assertFalse(row["heal_attempted"])
        self.assertIsNone(row["heal_result"])
        self.assertEqual((self.root / "result").read_text(encoding="utf-8"), "ready\n")

    def test_heal_failure_rechecked_and_counted_once(self):
        marker = {"type": "file_contains", "path": "missing", "text": "ready"}
        for exit_code in (7, 0):
            with self.subTest(exit_code=exit_code):
                task = self.task(f"heal-{exit_code}", marker, self_heal={
                    "type": "cmd",
                    "argv": [sys.executable, "-c", f"raise SystemExit({exit_code})"],
                })
                row = self.invoke([task], 1)["tasks"][0]
                self.assertTrue(row["heal_attempted"])
                self.assertEqual(row["heal_result"]["command_ok"], exit_code == 0)
                self.assertEqual(row["heal_result"]["recheck_status"], "FAIL")
                self.assertEqual(row["consecutive_failures"], 1)

    def test_retry_hint_does_not_run_a_command(self):
        task = self.task("hint", {"type": "file_contains", "path": "none", "text": "x"},
                         self_heal="retry_hint")
        row = self.invoke([task], 1)["tasks"][0]
        self.assertFalse(row["heal_attempted"])
        self.assertIn("retry", row["detail"])

    def test_stale_can_escalate(self):
        f = self.root / "old.txt"
        f.touch()
        past = time.time() - 3600
        os.utime(f, (past, past))
        task = self.task("stale", {
            "type": "file_fresh", "path": "old.txt", "max_age_hours": 0,
        }, escalate_after=1)
        row = self.invoke([task], 2)["tasks"][0]
        self.assertEqual(row["status"], "STALE")
        self.assertTrue(row["escalate"])


    def test_heartbeat_written_and_check_modes(self):
        hb = self.root / "heartbeat.json"
        task = self.task("ok", {"type": "cmd_exit0",
                                "argv": [sys.executable, "-c", "pass"]})
        self.invoke([task], 0)
        self.assertTrue(hb.exists())
        data = json.loads(hb.read_text(encoding="utf-8"))
        self.assertEqual(data["tasks"], 1)
        self.assertIn("checked_at", data)
        # fresh -> exit 0
        r = subprocess.run([sys.executable, str(SCRIPT), "--check-heartbeat",
                            "--heartbeat", str(hb)],
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["status"], "OK")
        # stale -> exit 1 FAIL
        from datetime import datetime, timedelta, timezone
        data["checked_at"] = (datetime.now(timezone.utc)
                              - timedelta(hours=30)).isoformat()
        hb.write_text(json.dumps(data), encoding="utf-8")
        r = subprocess.run([sys.executable, str(SCRIPT), "--check-heartbeat",
                            "--heartbeat", str(hb), "--max-age-hours", "26"],
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout)["status"], "FAIL")
        # missing -> exit 1 FAIL
        r = subprocess.run([sys.executable, str(SCRIPT), "--check-heartbeat",
                            "--heartbeat", str(self.root / "nope.json")],
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout)["status"], "FAIL")


class PendingClassTests(WatchdogTests):
    def pending_task(self, ident, cls):
        return self.task(ident, None, marker_status="pending",
                         pending_class=cls, pending_reason="reason " + ident)

    def test_five_classes_counted_and_dual_denominators(self):
        ready = self.root / "ready.txt"
        ready.write_text("x", encoding="utf-8")
        tasks = [self.task("ok1", {"type": "file_fresh", "path": "ready.txt",
                                   "max_age_hours": 26})]
        tasks += [self.pending_task("p%d" % i, cls) for i, cls in enumerate(
            ["NOT_DUE", "NO_SIGNAL", "NOT_EXERCISED",
             "EXTERNAL_BLOCKED", "OBSERVATION_GAP", "NOT_DUE"])]
        report = self.invoke(tasks, 0)
        summary = report["summary"]
        self.assertEqual(summary["pending"], 6)
        self.assertEqual(summary["pending_by_class"], {
            "NOT_DUE": 2, "NO_SIGNAL": 1, "NOT_EXERCISED": 1,
            "EXTERNAL_BLOCKED": 1, "OBSERVATION_GAP": 1})
        self.assertEqual(summary["unclassified_pending"], 0)
        self.assertEqual(summary["coverage"]["verified_over_total"], [1, 7])
        self.assertEqual(summary["coverage"]["due_executable_total"], 5)
        self.assertEqual(summary["coverage"]["verified_over_due"], [1, 5])
        self.assertEqual(summary["coverage"]["due_unobserved"], 4)

    def test_unclassified_pending_rejected(self):
        bad = self.task("bad", None, marker_status="pending",
                        pending_reason="no class")
        self.registry.write_text(json.dumps({"tasks": [bad]}),
                                 encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(SCRIPT), str(self.registry),
             "--state", str(self.state), "--no-heartbeat"],
            capture_output=True, text=True, timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("pending_class", result.stderr)


if __name__ == "__main__":
    unittest.main()
