import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ledger  # noqa: E402


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "task"
        ledger.init(self.root, "thin executor test")

    def cli(self, *args):
        result = subprocess.run(
            [sys.executable, str(HERE / "executor.py"), *args],
            capture_output=True, text=True, timeout=20)
        return result

    def check(self):
        result = self.cli("check", str(self.root))
        return result.returncode, json.loads(result.stdout)

    def test_intent_then_result_resumes_clean(self):
        self.assertEqual(self.cli(
            "begin", str(self.root), "--action-id", "a1",
            "--summary", "send message", "--target", "chat").returncode, 0)
        code, out = self.check()
        self.assertEqual((code, out["decision"]), (3, "UNCERTAIN_SIDE_EFFECT"))
        self.assertEqual(out["uncertain_actions"][0]["action_id"], "a1")
        self.assertEqual(out["uncertain_actions"][0]["idempotency_key"], "a1")
        self.assertEqual(self.cli(
            "finish", str(self.root), "--action-id", "a1",
            "--outcome", "ok").returncode, 0)
        code, out = self.check()
        self.assertEqual((code, out["decision"]), (0, "RESUME"))

    def test_interrupted_action_reconciled_not_rerun(self):
        self.cli("begin", str(self.root), "--action-id", "pay1",
                 "--summary", "external write",
                 "--idempotency-key", "k-123")
        # crash here: no finish. resume must demand reconciliation.
        code, out = self.check()
        self.assertEqual(out["decision"], "UNCERTAIN_SIDE_EFFECT")
        self.assertIn("禁止", out["next_steps"][0])
        # duplicate begin with same id refused while open
        dup = self.cli("begin", str(self.root), "--action-id", "pay1",
                       "--summary", "retry blindly")
        self.assertNotEqual(dup.returncode, 0)
        # reconcile with external evidence closes it
        self.assertEqual(self.cli(
            "reconcile", str(self.root), "--action-id", "pay1",
            "--verdict", "happened",
            "--evidence", "target read-back shows k-123 applied"
        ).returncode, 0)
        code, out = self.check()
        self.assertEqual((code, out["decision"]), (0, "RESUME"))

    def test_finish_or_reconcile_without_intent_refused(self):
        self.assertNotEqual(self.cli(
            "finish", str(self.root), "--action-id", "ghost",
            "--outcome", "ok").returncode, 0)
        self.assertNotEqual(self.cli(
            "reconcile", str(self.root), "--action-id", "ghost",
            "--verdict", "not_happened", "--evidence", "checked"
        ).returncode, 0)

    def test_unknown_outcome_stays_uncertain(self):
        self.cli("begin", str(self.root), "--action-id", "u1",
                 "--summary", "maybe applied")
        self.cli("finish", str(self.root), "--action-id", "u1",
                 "--outcome", "unknown")
        code, out = self.check()
        self.assertEqual((code, out["decision"]),
                         (3, "UNCERTAIN_SIDE_EFFECT"))
        self.cli("reconcile", str(self.root), "--action-id", "u1",
                 "--verdict", "not_happened",
                 "--evidence", "target read-back: no record")
        code, out = self.check()
        self.assertEqual((code, out["decision"]), (0, "RESUME"))

    def test_uncertain_beats_done(self):
        self.cli("begin", str(self.root), "--action-id", "a9",
                 "--summary", "side effect")
        ledger.append_event(self.root, ledger.make_event("done", "done"))
        code, out = self.check()
        self.assertEqual(out["decision"], "UNCERTAIN_SIDE_EFFECT")


if __name__ == "__main__":
    unittest.main()
