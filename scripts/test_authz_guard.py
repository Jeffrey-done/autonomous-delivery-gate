#!/usr/bin/env python3
"""Tests for authz_guard + guarded_push deny path (SKILL §20.2)."""
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import authz_guard  # noqa: E402

NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)
REQ = {"action": "repo-push", "target": "owner/name",
       "environment": "local-machine", "scope": "commit:abc123"}


def approval(**over):
    rec = dict(REQ, approved_by="owner",
               approved_at=(NOW - timedelta(hours=1)).isoformat(),
               expires_at=(NOW + timedelta(days=1)).isoformat())
    rec.update(over)
    return rec


class EvaluateTest(unittest.TestCase):
    def check(self, recs):
        return authz_guard.evaluate(REQ, recs, NOW)[0]

    def test_valid_allows(self):
        self.assertTrue(self.check([approval()]))

    def test_no_approval_denies(self):
        self.assertFalse(self.check([]))

    def test_expired_denies(self):
        self.assertFalse(self.check([approval(
            expires_at=(NOW - timedelta(seconds=1)).isoformat())]))

    def test_not_yet_effective_denies(self):
        self.assertFalse(self.check([approval(
            approved_at=(NOW + timedelta(hours=1)).isoformat(),
            expires_at=(NOW + timedelta(days=2)).isoformat())]))

    def test_wildcard_denies(self):
        self.assertFalse(self.check([approval(scope="*")]))

    def test_scope_mismatch_denies(self):
        # content changed after approval -> different commit sha -> deny
        self.assertFalse(self.check([approval(scope="commit:other")]))

    def test_target_mismatch_denies(self):
        self.assertFalse(self.check([approval(target="owner/other")]))

    def test_revoked_denies(self):
        self.assertFalse(self.check([approval(revoked=True)]))

    def test_revoked_string_denies(self):
        # strict type: only boolean False means not revoked
        self.assertFalse(self.check([approval(revoked="false")]))

    def test_missing_approver_denies(self):
        self.assertFalse(self.check([approval(approved_by="  ")]))

    def test_naive_time_denies(self):
        self.assertFalse(self.check([approval(approved_at="2027-01-01T00:00:00")]))


class CliTest(unittest.TestCase):
    def run_guard(self, approvals_text, ledger):
        with tempfile.TemporaryDirectory() as td:
            ap = Path(td) / "approvals.json"
            if approvals_text is not None:
                ap.write_text(approvals_text)
            return subprocess.run(
                [sys.executable, str(HERE / "authz_guard.py"),
                 "--action", REQ["action"], "--target", REQ["target"],
                 "--environment", REQ["environment"], "--scope", REQ["scope"],
                 "--approvals", str(ap), "--ledger", str(ledger)],
                capture_output=True, text=True)

    def test_missing_file_denies_and_ledgers(self):
        with tempfile.TemporaryDirectory() as td:
            ledger = Path(td) / "ledger.jsonl"
            r = self.run_guard(None, ledger)
            self.assertEqual(r.returncode, 3)
            self.assertIn("DENY", r.stdout)
            self.assertIn("approval_file_missing", ledger.read_text())

    def test_malformed_json_denies(self):
        with tempfile.TemporaryDirectory() as td:
            r = self.run_guard("{not json", Path(td) / "l.jsonl")
            self.assertEqual(r.returncode, 3)

    def test_ledger_write_failure_downgrades_allow(self):
        # no audit, no pass: ledger path is a directory -> OSError
        with tempfile.TemporaryDirectory() as td:
            now = datetime.now(timezone.utc)
            rec = dict(REQ, approved_by="owner",
                       approved_at=(now - timedelta(hours=1)).isoformat(),
                       expires_at=(now + timedelta(days=1)).isoformat())
            r = self.run_guard(json.dumps({"approvals": [rec]}), Path(td))
            self.assertEqual(r.returncode, 2)
            self.assertIn("ledger_write_failed", r.stdout)


if __name__ == "__main__":
    unittest.main()
