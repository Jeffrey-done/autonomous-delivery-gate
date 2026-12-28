#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Tests for gate2.py.

Run:
    python -m unittest -v test_gate2.py

All tests use temporary task directories.
HTTP tests use a loopback-only local HTTP server.
No third-party packages or external network access are needed.
"""

import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import gate2


class LocalHTTPHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.request_count += 1

        if self.path == "/health":
            code = 200
            body = b'{"status":"healthy","ready":true}'

        elif self.path == "/missing":
            code = 404
            body = b"not found"

        elif self.path == "/error":
            code = 503
            body = b"healthy but unavailable"

        elif self.path == "/redirect":
            code = 302
            body = b"redirect"

        else:
            code = 400
            body = b"bad request"

        self.send_response(code)

        if self.path == "/redirect":
            self.send_header("Location", "/health")

        self.send_header(
            "Content-Type",
            "application/json; charset=utf-8",
        )

        self.send_header(
            "Content-Length",
            str(len(body)),
        )

        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        # Keep unittest output deterministic.
        pass


@contextlib.contextmanager
def local_http_server():
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        LocalHTTPHandler,
    )

    server.daemon_threads = True
    server.request_count = 0

    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.02},
        daemon=True,
    )

    thread.start()

    try:
        host, port = server.server_address
        yield server, "http://{}:{}".format(host, port)

    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


class Gate2Tests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)

        self.root = Path(self.temporary.name)

    def write(self, name, text):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return path

    def write_json(self, name, obj):
        return self.write(
            name,
            json.dumps(
                obj,
                ensure_ascii=False,
                indent=2,
            ),
        )

    def read_json(self, name):
        return json.loads(
            (self.root / name).read_text(encoding="utf-8")
        )

    def contract(self, checks, human=None, goal="test delivery"):
        obj = {
            "goal": goal,
            "checks": checks,
            "human": [] if human is None else human,
        }

        self.write_json("contract.json", obj)
        return obj

    def invoke(self, mode, **kwargs):
        return gate2.run(self.root, mode, **kwargs)

    def expect(self, mode, status, code, **kwargs):
        result, actual_code = self.invoke(mode, **kwargs)

        self.assertEqual(
            actual_code,
            code,
            msg=json.dumps(result, ensure_ascii=False, indent=2),
        )

        self.assertEqual(
            result.get("status"),
            status,
            msg=json.dumps(result, ensure_ascii=False, indent=2),
        )

        return result

    def init(self):
        return self.expect("init", "FROZEN", 0)

    def check_by_id(self, result, identifier):
        return next(
            item
            for item in result["checks"]
            if item["id"] == identifier
        )

    def python_check(self, identifier, source, kind="cmd_exit0", **extra):
        rule = {
            "id": identifier,
            "type": kind,
            "cmd": [sys.executable, "-c", source],
            "timeout": 10,
        }

        rule.update(extra)
        return rule

    def make_basic_contract(self):
        self.write("report.txt", "ready")

        self.contract(
            [
                {
                    "id": "report",
                    "type": "file_contains",
                    "path": "report.txt",
                    "text": "ready",
                }
            ]
        )

    def test_legacy_contains_equals_ids_and_human_strings(self):
        self.write("report.txt", "ready\naccepted\n")

        self.write_json(
            "result.json",
            {
                "ready": True,
                "count": 3,
                "extra": "legacy subset compatibility",
            },
        )

        self.write(
            "items.csv",
            "id,status,evidence\n"
            "A,PASS,a-proof.txt\n"
            "B,PASS,b-proof.txt\n",
        )

        self.write("a-proof.txt", "A PASS\n")

        self.write_json(
            "b-proof.txt",
            {
                "id": "B",
                "status": "PASS",
            },
        )

        self.contract(
            [
                {
                    "id": "text",
                    "file": "report.txt",
                    "contains": ["ready", "accepted"],
                },
                {
                    "id": "json",
                    "file": "result.json",
                    "equals": {
                        "ready": True,
                        "count": 3,
                    },
                },
                {
                    "id": "csv",
                    "file": "items.csv",
                    "ids": ["A", "B"],
                },
            ],
            human=["是否批准本次交付？"],
        )

        self.init()

        result = self.expect(
            "verify",
            "HUMAN_REQUIRED",
            3,
        )

        self.assertEqual(
            result["passed"],
            ["text", "json", "csv"],
        )

        self.assertEqual(
            result["human_pending"][0]["id"],
            "human_1",
        )

        self.assertEqual(
            result["human_pending"][0]["scope"],
            "contract",
        )

        self.expect(
            "approve",
            "CHECKS_PASS",
            0,
            approval_id="human_1",
            approver="alice",
            scope="contract",
            ttl_hours=1,
        )

    def test_gate_check_compatibility_task_name_path(self):
        self.write("report.txt", "accepted")

        self.write_json(
            "contract.json",
            {
                "task": "旧版 gate_check 合同",
                "checks": [
                    {
                        "name": "检查交付报告",
                        "type": "file_exists",
                        "path": "report.txt",
                    },
                    {
                        "name": "content",
                        "type": "file_contains",
                        "path": "report.txt",
                        "text": "accepted",
                    },
                ],
            },
        )

        self.init()

        result = self.expect(
            "verify",
            "CHECKS_PASS",
            0,
        )

        self.assertEqual(
            result["passed"],
            ["check_1", "content"],
        )

    def test_empty_checks_invalid(self):
        self.contract([])

        result = self.expect("init", "INVALID", 2)

        self.assertEqual(result["reason"], "empty_checks")

        self.assertFalse(
            (self.root / "freeze.json").exists()
        )

    def test_missing_checks_invalid(self):
        self.write_json(
            "contract.json",
            {
                "goal": "missing checks",
                "human": [],
            },
        )

        result = self.expect("init", "INVALID", 2)

        self.assertEqual(result["reason"], "empty_checks")

    def test_duplicate_ids_invalid(self):
        self.contract(
            [
                {
                    "id": "same",
                    "file": "a.txt",
                    "contains": ["x"],
                },
                {
                    "id": "same",
                    "file": "b.txt",
                    "contains": ["y"],
                },
            ]
        )

        result = self.expect("init", "INVALID", 2)
        self.assertEqual(result["reason"], "duplicate_check_id")

    def test_duplicate_json_keys_invalid(self):
        self.write(
            "contract.json",
            '{"goal":"one","goal":"two",'
            '"checks":[{"id":"x","file":"a.txt",'
            '"contains":["ready"]}],"human":[]}',
        )

        result = self.expect("init", "INVALID", 2)

        self.assertEqual(
            result["reason"],
            "duplicate_json_key",
        )

    def test_invalid_criterion_parameters(self):
        cases = [
            {
                "id": "a",
                "type": "file_fresh",
                "path": "a.txt",
                "hours": 0,
            },
            {
                "id": "a",
                "type": "cmd_exit0",
                "cmd": [],
            },
            {
                "id": "a",
                "type": "http_status",
                "url": "file:///tmp/example",
            },
            {
                "id": "a",
                "type": "file_contains",
                "path": "../outside.txt",
                "text": "ready",
            },
            {
                "id": "a",
                "type": "file_contains",
                "path": "checkpoint.json",
                "text": "ready",
            },
            {
                "id": "a",
                "type": "file_contains",
                "path": "a.txt",
                "text": "",
            },
            {
                "id": "a",
                "type": "unknown",
            },
        ]

        for rule in cases:
            with self.subTest(rule=rule):
                self.contract([rule])

                self.expect(
                    "init",
                    "INVALID",
                    2,
                )

    def test_initial_status_needs_verify(self):
        self.make_basic_contract()

        result = self.init()

        self.assertEqual(result["versions"], 0)
        self.assertFalse(result["fresh"])

        result = self.expect(
            "status",
            "NEEDS_VERIFY",
            1,
        )

        self.assertEqual(result["checks"], [])
        self.assertFalse(result["checks_executed"])

    def test_file_contains_old_criteria_all_required(self):
        self.write("a.txt", "first")

        self.contract(
            [
                {
                    "id": "a",
                    "file": "a.txt",
                    "contains": ["first", "second"],
                }
            ]
        )

        self.init()

        result = self.expect("verify", "REPAIR", 1)

        self.assertEqual(
            result["failures"]["a"],
            "missing_text_2",
        )

        self.write("a.txt", "first second")

        self.expect("verify", "CHECKS_PASS", 0)

    def test_typed_file_equals_json_exact(self):
        self.write_json(
            "data.json",
            {
                "a": 1,
                "extra": 2,
            },
        )

        self.contract(
            [
                {
                    "id": "data",
                    "type": "file_equals_json",
                    "path": "data.json",
                    "equals": {"a": 1},
                }
            ]
        )

        self.init()

        result = self.expect("verify", "REPAIR", 1)

        self.assertEqual(
            result["failures"]["data"],
            "json_not_equal",
        )

        self.write_json("data.json", {"a": 1})

        self.expect("verify", "CHECKS_PASS", 0)

    def test_typed_file_equals_json_subset(self):
        self.write_json(
            "data.json",
            {
                "a": 1,
                "extra": 2,
            },
        )

        self.contract(
            [
                {
                    "id": "data",
                    "type": "file_equals_json",
                    "path": "data.json",
                    "equals": {"a": 1},
                    "subset": True,
                }
            ]
        )

        self.init()
        self.expect("verify", "CHECKS_PASS", 0)

    def test_json_path_equals_nested_and_array(self):
        self.write_json(
            "data.json",
            {
                "result": {
                    "items": [
                        {"status": "PASS"},
                        {"status": "FAIL"},
                    ]
                }
            },
        )

        self.contract(
            [
                {
                    "id": "nested",
                    "type": "json_path_equals",
                    "path": "data.json",
                    "key": "result.items.0.status",
                    "value": "PASS",
                }
            ]
        )

        self.init()

        result = self.expect(
            "verify",
            "CHECKS_PASS",
            0,
        )

        observed = result["checks"][0]["evidence"]["observed"]

        self.assertTrue(observed["equal"])
        self.assertEqual(
            observed["key"],
            "result.items.0.status",
        )

    def test_json_boolean_is_not_number(self):
        self.write_json("data.json", {"ready": 1})

        self.contract(
            [
                {
                    "id": "typed",
                    "type": "json_path_equals",
                    "path": "data.json",
                    "key": "ready",
                    "value": True,
                }
            ]
        )

        self.init()

        result = self.expect("verify", "REPAIR", 1)

        self.assertEqual(
            result["failures"]["typed"],
            "json_path_value_mismatch",
        )

    def test_json_missing_path(self):
        self.write_json("data.json", {"result": {}})

        self.contract(
            [
                {
                    "id": "missing",
                    "type": "json_path_equals",
                    "path": "data.json",
                    "key": "result.status",
                    "value": "PASS",
                }
            ]
        )

        self.init()

        result = self.expect("verify", "REPAIR", 1)

        self.assertEqual(
            result["failures"]["missing"],
            "json_path_missing",
        )

    def test_cmd_exit0_success_and_failure(self):
        self.contract(
            [
                self.python_check(
                    "good",
                    "print('success')",
                ),
                self.python_check(
                    "bad",
                    "import sys; print('failure'); sys.exit(7)",
                ),
            ]
        )

        self.init()

        result = self.expect("verify", "REPAIR", 1)

        good = self.check_by_id(result, "good")
        bad = self.check_by_id(result, "bad")

        self.assertEqual(good["result"], "PASS")
        self.assertEqual(bad["result"], "FAIL")

        self.assertEqual(
            good["evidence"]["observed"]["exit_code"],
            0,
        )

        self.assertEqual(
            bad["evidence"]["observed"]["exit_code"],
            7,
        )

        self.assertEqual(
            bad["reason"],
            "command_nonzero_exit",
        )

        self.assertEqual(
            len(bad["evidence"]["sha256"]),
            64,
        )

    def test_cmd_contains_must_also_exit_zero(self):
        self.contract(
            [
                self.python_check(
                    "bad",
                    "import sys; print('PASS'); sys.exit(9)",
                    kind="cmd_contains",
                    text="PASS",
                )
            ]
        )

        self.init()

        result = self.expect("verify", "REPAIR", 1)

        item = result["checks"][0]
        observed = item["evidence"]["observed"]

        self.assertTrue(observed["contains"])
        self.assertEqual(observed["exit_code"], 9)

        self.assertEqual(
            item["reason"],
            "command_nonzero_exit",
        )

    def test_cmd_contains_missing_text(self):
        self.contract(
            [
                self.python_check(
                    "cmd",
                    "print('other output')",
                    kind="cmd_contains",
                    text="PASS",
                )
            ]
        )

        self.init()

        result = self.expect("verify", "REPAIR", 1)

        observed = result["checks"][0]["evidence"]["observed"]

        self.assertEqual(observed["exit_code"], 0)
        self.assertFalse(observed["contains"])

        self.assertEqual(
            result["failures"]["cmd"],
            "command_text_missing",
        )

    def test_cmd_contains_stderr(self):
        self.contract(
            [
                self.python_check(
                    "cmd",
                    "import sys; print('PASS', file=sys.stderr)",
                    kind="cmd_contains",
                    text="PASS",
                )
            ]
        )

        self.init()

        result = self.expect(
            "verify",
            "CHECKS_PASS",
            0,
        )

        observed = result["checks"][0]["evidence"]["observed"]

        self.assertTrue(observed["contains"])
        self.assertGreater(observed["stderr_bytes"], 0)

    def test_cmd_timeout(self):
        self.contract(
            [
                self.python_check(
                    "slow",
                    "import time; time.sleep(5)",
                    timeout=0.1,
                )
            ]
        )

        self.init()

        result = self.expect("verify", "REPAIR", 1)

        self.assertEqual(
            result["failures"]["slow"],
            "command_timeout",
        )

        observed = result["checks"][0]["evidence"]["observed"]

        self.assertTrue(observed["timed_out"])
        self.assertIsNone(observed["exit_code"])

    def test_cmd_output_is_hashed_not_copied(self):
        marker = "OUTPUT_BODY_SHOULD_NOT_BE_ARCHIVED_123456"

        self.contract(
            [
                self.python_check(
                    "cmd",
                    "print({!r})".format(marker),
                )
            ]
        )

        self.init()

        result = self.expect(
            "verify",
            "CHECKS_PASS",
            0,
        )

        self.assertNotIn(
            marker,
            json.dumps(result),
        )

        self.assertNotIn(
            marker,
            (self.root / "checkpoint.json").read_text(
                encoding="utf-8"
            ),
        )

        observed = result["checks"][0]["evidence"]["observed"]

        self.assertEqual(len(observed["stdout_sha256"]), 64)
        self.assertEqual(len(observed["stderr_sha256"]), 64)

    def test_http_status_contains_and_expected_404(self):
        with local_http_server() as (server, base):
            self.contract(
                [
                    {
                        "id": "health",
                        "type": "http_status",
                        "url": base + "/health",
                        "status": 200,
                    },
                    {
                        "id": "body",
                        "type": "http_contains",
                        "url": base + "/health",
                        "text": "healthy",
                    },
                    {
                        "id": "missing",
                        "type": "http_status",
                        "url": base + "/missing",
                        "status": 404,
                    },
                ]
            )

            self.init()

            result = self.expect(
                "verify",
                "CHECKS_PASS",
                0,
            )

            self.assertEqual(server.request_count, 3)

            body = self.check_by_id(result, "body")
            observed = body["evidence"]["observed"]

            self.assertEqual(observed["status"], 200)
            self.assertTrue(observed["contains"])
            self.assertEqual(len(observed["body_sha256"]), 64)

            self.assertEqual(
                body["evidence"]["sha256"],
                hashlib.sha256(
                    b'{"status":"healthy","ready":true}'
                ).hexdigest(),
            )

            self.expect("status", "CHECKS_PASS", 0)

            # status must not issue more HTTP requests.
            self.assertEqual(server.request_count, 3)

    def test_http_contains_must_match_status(self):
        with local_http_server() as (server, base):
            self.contract(
                [
                    {
                        "id": "service",
                        "type": "http_contains",
                        "url": base + "/error",
                        "text": "healthy",
                        "status": 200,
                    }
                ]
            )

            self.init()

            result = self.expect("verify", "REPAIR", 1)

            item = result["checks"][0]

            self.assertEqual(
                item["reason"],
                "http_status_mismatch",
            )

            self.assertEqual(
                item["evidence"]["observed"]["status"],
                503,
            )

            self.assertTrue(
                item["evidence"]["observed"]["contains"]
            )

            self.assertEqual(server.request_count, 1)

    def test_http_contains_missing_text(self):
        with local_http_server() as (server, base):
            self.contract(
                [
                    {
                        "id": "service",
                        "type": "http_contains",
                        "url": base + "/health",
                        "text": "not-present",
                    }
                ]
            )

            self.init()

            result = self.expect("verify", "REPAIR", 1)

            self.assertEqual(
                result["failures"]["service"],
                "http_text_missing",
            )

            self.assertEqual(server.request_count, 1)

    def test_http_does_not_follow_redirect(self):
        with local_http_server() as (server, base):
            self.contract(
                [
                    {
                        "id": "redirect",
                        "type": "http_status",
                        "url": base + "/redirect",
                        "status": 302,
                    }
                ]
            )

            self.init()

            self.expect("verify", "CHECKS_PASS", 0)
            self.assertEqual(server.request_count, 1)

    def test_same_failure_ids_block_even_when_bytes_change(self):
        self.write("report.txt", "first failed version")

        self.contract(
            [
                {
                    "id": "report",
                    "type": "file_contains",
                    "path": "report.txt",
                    "text": "ready",
                }
            ]
        )

        self.init()

        first = self.expect("verify", "REPAIR", 1)

        self.assertEqual(first["failure_streak"], 1)

        first_hash = first["checks"][0]["evidence"]["sha256"]

        self.write(
            "report.txt",
            "completely different failed version",
        )

        second = self.expect("verify", "BLOCKED", 2)

        second_hash = second["checks"][0]["evidence"]["sha256"]

        self.assertNotEqual(first_hash, second_hash)

        self.assertEqual(
            second["block_reason"],
            "same_failure_ids_twice",
        )

        self.assertEqual(second["failure_streak"], 2)
        self.assertEqual(second["versions"], 2)

    def test_same_failure_ids_block_even_when_reason_changes(self):
        self.contract(
            [
                {
                    "id": "report",
                    "type": "file_contains",
                    "path": "report.txt",
                    "text": "ready",
                }
            ]
        )

        self.init()

        first = self.expect("verify", "REPAIR", 1)

        self.assertEqual(
            first["failures"]["report"],
            "file_missing",
        )

        self.write("report.txt", "wrong content")

        second = self.expect("verify", "BLOCKED", 2)

        self.assertEqual(
            second["failures"]["report"],
            "missing_text_1",
        )

        self.assertEqual(
            second["block_reason"],
            "same_failure_ids_twice",
        )

    def test_identical_bytes_still_count_as_repeat_attempt(self):
        self.write("report.txt", "incorrect")

        self.contract(
            [
                {
                    "id": "report",
                    "file": "report.txt",
                    "contains": ["accepted"],
                }
            ]
        )

        self.init()

        self.expect("verify", "REPAIR", 1)
        self.expect("verify", "BLOCKED", 2)

        checkpoint = self.read_json("checkpoint.json")

        self.assertEqual(
            len(checkpoint["history"]),
            2,
        )

        self.assertEqual(
            checkpoint["history"][0]["failed_ids"],
            ["report"],
        )

        self.assertEqual(
            checkpoint["history"][1]["failed_ids"],
            ["report"],
        )

    def test_three_distinct_consecutive_failures_block(self):
        self.write("a.txt", "bad")
        self.write("b.txt", "ok")
        self.write("c.txt", "ok")

        self.contract(
            [
                {
                    "id": "a",
                    "file": "a.txt",
                    "contains": ["ok"],
                },
                {
                    "id": "b",
                    "file": "b.txt",
                    "contains": ["ok"],
                },
                {
                    "id": "c",
                    "file": "c.txt",
                    "contains": ["ok"],
                },
            ]
        )

        self.init()

        first = self.expect("verify", "REPAIR", 1)

        self.assertEqual(
            set(first["failures"]),
            {"a"},
        )

        self.write("a.txt", "ok")
        self.write("b.txt", "bad")

        second = self.expect("verify", "REPAIR", 1)

        self.assertEqual(
            set(second["failures"]),
            {"b"},
        )

        self.write("b.txt", "ok")
        self.write("c.txt", "bad")

        third = self.expect("verify", "BLOCKED", 2)

        self.assertEqual(
            set(third["failures"]),
            {"c"},
        )

        self.assertEqual(third["failure_streak"], 3)

        self.assertEqual(
            third["block_reason"],
            "three_consecutive_failures",
        )

    def test_success_resets_failure_streak(self):
        self.write("a.txt", "bad")

        self.contract(
            [
                {
                    "id": "a",
                    "file": "a.txt",
                    "contains": ["ok"],
                }
            ]
        )

        self.init()

        self.expect("verify", "REPAIR", 1)

        self.write("a.txt", "ok")

        passed = self.expect(
            "verify",
            "CHECKS_PASS",
            0,
        )

        self.assertEqual(passed["failure_streak"], 0)

        self.write("a.txt", "bad again")

        repaired = self.expect("verify", "REPAIR", 1)

        self.assertEqual(repaired["failure_streak"], 1)
        self.assertEqual(repaired["versions"], 3)

    def test_blocked_prevents_command_side_effects(self):
        source = (
            "from pathlib import Path\n"
            "import sys\n"
            "p = Path('counter.txt')\n"
            "n = int(p.read_text()) if p.exists() else 0\n"
            "p.write_text(str(n + 1))\n"
            "sys.exit(1)\n"
        )

        self.contract(
            [
                self.python_check(
                    "sideeffect",
                    source,
                )
            ]
        )

        self.init()

        self.expect("verify", "REPAIR", 1)

        self.assertEqual(
            (self.root / "counter.txt").read_text(),
            "1",
        )

        self.expect("verify", "BLOCKED", 2)

        self.assertEqual(
            (self.root / "counter.txt").read_text(),
            "2",
        )

        for _ in range(3):
            result = self.expect(
                "verify",
                "BLOCKED",
                2,
            )

            self.assertFalse(result["checks_executed"])
            self.assertEqual(result["versions"], 2)

        self.expect("status", "BLOCKED", 2)

        self.assertEqual(
            (self.root / "counter.txt").read_text(),
            "2",
        )

        checkpoint = self.read_json("checkpoint.json")

        self.assertTrue(checkpoint["blocked"])

        self.assertEqual(
            len(checkpoint["history"]),
            2,
        )

    def test_blocked_prevents_http_side_effects(self):
        with local_http_server() as (server, base):
            self.contract(
                [
                    {
                        "id": "request",
                        "type": "http_status",
                        "url": base + "/health",
                        "status": 503,
                    }
                ]
            )

            self.init()

            self.expect("verify", "REPAIR", 1)
            self.expect("verify", "BLOCKED", 2)

            self.assertEqual(server.request_count, 2)

            self.expect("verify", "BLOCKED", 2)
            self.expect("status", "BLOCKED", 2)

            self.assertEqual(server.request_count, 2)

    def test_blocked_short_circuits_before_any_scan(self):
        self.contract(
            [
                {
                    "id": "missing",
                    "file": "missing.txt",
                    "contains": ["ok"],
                }
            ]
        )

        self.init()

        self.expect("verify", "REPAIR", 1)
        self.expect("verify", "BLOCKED", 2)

        with mock.patch.object(
            gate2,
            "scan",
            side_effect=AssertionError(
                "BLOCKED must not call scan"
            ),
        ):
            self.expect("verify", "BLOCKED", 2)
            self.expect("status", "BLOCKED", 2)

    def test_unblock_requires_reason_and_keeps_audit(self):
        self.write("report.txt", "bad")

        self.contract(
            [
                {
                    "id": "report",
                    "file": "report.txt",
                    "contains": ["ready"],
                }
            ]
        )

        self.init()

        self.expect("verify", "REPAIR", 1)
        self.expect("verify", "BLOCKED", 2)

        # Repairing the output alone must not automatically unblock.
        self.write("report.txt", "ready")

        self.expect("verify", "BLOCKED", 2)

        invalid = self.expect(
            "unblock",
            "INVALID",
            2,
            reason="   ",
        )

        self.assertEqual(
            invalid["reason"],
            "unblock_reason_required",
        )

        self.expect("status", "BLOCKED", 2)

        result = self.expect(
            "unblock",
            "NEEDS_VERIFY",
            1,
            reason="fixed report generation",
            actor="maintainer",
        )

        self.assertFalse(result["blocked"])
        self.assertEqual(result["failure_streak"], 0)
        self.assertEqual(result["versions"], 2)
        self.assertEqual(result["unblock_count"], 1)

        checkpoint = self.read_json("checkpoint.json")

        self.assertEqual(
            checkpoint["unblocks"][0]["reason"],
            "fixed report generation",
        )

        self.assertEqual(
            checkpoint["unblocks"][0]["by"],
            "maintainer",
        )

        self.assertEqual(
            checkpoint["unblocks"][0]["previous_failure_streak"],
            2,
        )

        self.expect("status", "NEEDS_VERIFY", 1)

        verified = self.expect(
            "verify",
            "CHECKS_PASS",
            0,
        )

        self.assertEqual(verified["versions"], 3)

    def test_unblock_resets_repair_epoch(self):
        self.contract(
            [
                {
                    "id": "a",
                    "file": "a.txt",
                    "contains": ["ok"],
                }
            ]
        )

        self.init()

        self.expect("verify", "REPAIR", 1)
        self.expect("verify", "BLOCKED", 2)

        self.expect(
            "unblock",
            "NEEDS_VERIFY",
            1,
            reason="new repair attempt",
        )

        result = self.expect("verify", "REPAIR", 1)

        self.assertEqual(result["failure_streak"], 1)
        self.assertEqual(result["versions"], 3)

        self.expect("verify", "BLOCKED", 2)

    def test_unblock_when_not_blocked_is_invalid(self):
        self.make_basic_contract()
        self.init()

        result = self.expect(
            "unblock",
            "INVALID",
            2,
            reason="not applicable",
        )

        self.assertEqual(
            result["reason"],
            "task_is_not_blocked",
        )

    def human_contract(self, two=False):
        self.write("report.txt", "ready")

        human = [
            {
                "id": "review",
                "question": "是否批准发布？",
                "scope": "release:v1",
            }
        ]

        if two:
            human.append(
                {
                    "id": "legal",
                    "question": "是否完成合规批准？",
                    "scope": "legal:v1",
                }
            )

        return self.contract(
            [
                {
                    "id": "report",
                    "file": "report.txt",
                    "contains": ["ready"],
                }
            ],
            human=human,
        )

    def test_approve_scope_and_persistence(self):
        self.human_contract()
        self.init()

        self.expect(
            "verify",
            "HUMAN_REQUIRED",
            3,
        )

        wrong = self.expect(
            "approve",
            "INVALID",
            2,
            approval_id="review",
            approver="alice",
            scope="release:v2",
            ttl_hours=24,
        )

        self.assertEqual(
            wrong["reason"],
            "approval_scope_mismatch",
        )

        self.assertEqual(
            self.read_json("approvals.json")["approvals"],
            [],
        )

        self.expect(
            "status",
            "HUMAN_REQUIRED",
            3,
        )

        result = self.expect(
            "approve",
            "CHECKS_PASS",
            0,
            approval_id="review",
            approver="alice",
            scope="release:v1",
            ttl_hours=24,
        )

        self.assertEqual(
            result["human_approved"][0]["by"],
            "alice",
        )

        data = self.read_json("approvals.json")
        record = data["approvals"][0]

        self.assertEqual(record["id"], "review")
        self.assertEqual(record["by"], "alice")
        self.assertEqual(record["scope"], "release:v1")
        self.assertEqual(record["contract"], result["contract"])

        self.assertGreater(
            gate2.parse_time(record["expires_at"]),
            gate2.parse_time(record["at"]),
        )

        self.expect("status", "CHECKS_PASS", 0)

    def test_stored_mismatched_scope_is_not_authorization(self):
        self.human_contract()
        self.init()

        self.expect(
            "verify",
            "HUMAN_REQUIRED",
            3,
        )

        self.expect(
            "approve",
            "CHECKS_PASS",
            0,
            approval_id="review",
            approver="alice",
            scope="release:v1",
            ttl_hours=24,
        )

        approvals = self.read_json("approvals.json")
        approvals["approvals"][0]["scope"] = "wrong-scope"

        self.write_json("approvals.json", approvals)

        result = self.expect(
            "status",
            "HUMAN_REQUIRED",
            3,
        )

        self.assertEqual(result["human_approved"], [])
        self.assertEqual(
            result["human_pending"][0]["id"],
            "review",
        )

        self.expect(
            "verify",
            "HUMAN_REQUIRED",
            3,
        )

    def test_stored_approval_wrong_contract_is_ignored(self):
        self.human_contract()
        self.init()

        self.expect(
            "verify",
            "HUMAN_REQUIRED",
            3,
        )

        self.expect(
            "approve",
            "CHECKS_PASS",
            0,
            approval_id="review",
            approver="alice",
            scope="release:v1",
            ttl_hours=1,
        )

        approvals = self.read_json("approvals.json")
        approvals["approvals"][0]["contract"] = "0" * 64

        self.write_json("approvals.json", approvals)

        self.expect(
            "status",
            "HUMAN_REQUIRED",
            3,
        )

    def test_approval_expiration_without_sleep(self):
        self.human_contract()
        self.init()

        base = datetime(
            2030,
            1,
            1,
            12,
            0,
            0,
            tzinfo=timezone.utc,
        )

        with mock.patch.object(
            gate2,
            "utcnow",
            return_value=base,
        ):
            self.expect(
                "verify",
                "HUMAN_REQUIRED",
                3,
            )

            self.expect(
                "approve",
                "CHECKS_PASS",
                0,
                approval_id="review",
                approver="alice",
                scope="release:v1",
                ttl_hours=1,
            )

        with mock.patch.object(
            gate2,
            "utcnow",
            return_value=base + timedelta(minutes=59),
        ):
            self.expect("status", "CHECKS_PASS", 0)

        # expires_at is an exclusive upper boundary.
        with mock.patch.object(
            gate2,
            "utcnow",
            return_value=base + timedelta(hours=1),
        ):
            result = self.expect(
                "status",
                "HUMAN_REQUIRED",
                3,
            )

            self.assertEqual(
                len(result["human_pending"]),
                1,
            )

            self.expect(
                "verify",
                "HUMAN_REQUIRED",
                3,
            )

        with mock.patch.object(
            gate2,
            "utcnow",
            return_value=base + timedelta(hours=2),
        ):
            self.expect(
                "approve",
                "CHECKS_PASS",
                0,
                approval_id="review",
                approver="bob",
                scope="release:v1",
                ttl_hours=2,
            )

        data = self.read_json("approvals.json")

        self.assertEqual(len(data["approvals"]), 2)

        self.assertEqual(
            data["approvals"][1]["by"],
            "bob",
        )

    def test_expired_approval_input_rejected(self):
        self.human_contract()
        self.init()

        expired = self.expect(
            "approve",
            "INVALID",
            2,
            approval_id="review",
            approver="alice",
            scope="release:v1",
            expires_at="2000-01-01T00:00:00Z",
        )

        self.assertEqual(
            expired["reason"],
            "approval_already_expired",
        )

        invalid_ttl = self.expect(
            "approve",
            "INVALID",
            2,
            approval_id="review",
            approver="alice",
            scope="release:v1",
            ttl_hours=0,
        )

        self.assertEqual(
            invalid_ttl["reason"],
            "invalid_approval_ttl",
        )

        no_timezone = self.expect(
            "approve",
            "INVALID",
            2,
            approval_id="review",
            approver="alice",
            scope="release:v1",
            expires_at="2099-01-01T00:00:00",
        )

        self.assertEqual(
            no_timezone["reason"],
            "timezone_required",
        )

        self.assertEqual(
            self.read_json("approvals.json")["approvals"],
            [],
        )

    def test_approve_with_absolute_expiry(self):
        self.human_contract()
        self.init()

        self.expect(
            "verify",
            "HUMAN_REQUIRED",
            3,
        )

        expiry = datetime.now(timezone.utc) + timedelta(days=2)

        self.expect(
            "approve",
            "CHECKS_PASS",
            0,
            approval_id="review",
            approver="alice",
            scope="release:v1",
            expires_at=expiry.isoformat(),
        )

        approvals = self.read_json("approvals.json")

        self.assertEqual(
            gate2.parse_time(
                approvals["approvals"][0]["expires_at"]
            ),
            expiry,
        )

    def test_all_human_items_must_be_approved(self):
        self.human_contract(two=True)
        self.init()

        result = self.expect(
            "verify",
            "HUMAN_REQUIRED",
            3,
        )

        self.assertEqual(len(result["human_pending"]), 2)

        partial = self.expect(
            "approve",
            "HUMAN_REQUIRED",
            3,
            approval_id="review",
            approver="alice",
            scope="release:v1",
            ttl_hours=4,
        )

        self.assertEqual(
            [item["id"] for item in partial["human_pending"]],
            ["legal"],
        )

        final = self.expect(
            "approve",
            "CHECKS_PASS",
            0,
            approval_id="legal",
            approver="bob",
            scope="legal:v1",
            ttl_hours=4,
        )

        self.assertEqual(len(final["human_approved"]), 2)
        self.assertEqual(final["human_pending"], [])

    def test_approval_before_verify_does_not_pass(self):
        self.human_contract()
        self.init()

        result = self.expect(
            "approve",
            "NEEDS_VERIFY",
            1,
            approval_id="review",
            approver="alice",
            scope="release:v1",
            ttl_hours=2,
        )

        self.assertEqual(result["versions"], 0)
        self.assertEqual(len(result["human_approved"]), 1)

        self.expect("verify", "CHECKS_PASS", 0)

    def test_approval_does_not_override_failed_checks(self):
        self.human_contract()
        self.init()

        self.write("report.txt", "bad")

        self.expect("verify", "REPAIR", 1)

        result = self.expect(
            "approve",
            "REPAIR",
            1,
            approval_id="review",
            approver="alice",
            scope="release:v1",
            ttl_hours=2,
        )

        self.assertEqual(len(result["human_approved"]), 1)

        self.write("report.txt", "ready")

        self.expect("status", "NEEDS_VERIFY", 1)
        self.expect("verify", "CHECKS_PASS", 0)

    def test_approval_does_not_clear_blocked(self):
        self.human_contract()
        self.init()

        self.write("report.txt", "bad")

        self.expect("verify", "REPAIR", 1)
        self.expect("verify", "BLOCKED", 2)

        result = self.expect(
            "approve",
            "BLOCKED",
            2,
            approval_id="review",
            approver="alice",
            scope="release:v1",
            ttl_hours=1,
        )

        self.assertTrue(result["blocked"])
        self.assertEqual(len(result["human_approved"]), 1)

        self.write("report.txt", "ready")

        self.expect("verify", "BLOCKED", 2)

    def csv_contract(self, ids=None):
        if ids is None:
            ids = ["A"]

        self.contract(
            [
                {
                    "id": "items",
                    "type": "ids_csv",
                    "path": "items.csv",
                    "ids": ids,
                }
            ]
        )

    def write_single_csv(self):
        self.write(
            "items.csv",
            "id,status,evidence\n"
            "A,PASS,proof.txt\n",
        )

    def test_csv_nonempty_proof_is_not_enough(self):
        self.write_single_csv()
        self.write("proof.txt", "some arbitrary nonempty content")

        self.csv_contract()
        self.init()

        result = self.expect("verify", "REPAIR", 1)

        self.assertEqual(
            result["failures"]["items"],
            "evidence_id_or_pass_missing",
        )

        proof = (
            result["checks"][0]["evidence"]
            ["observed"]["proofs"][0]
        )

        self.assertFalse(proof["matched"])
        self.assertEqual(proof["id"], "A")
        self.assertEqual(len(proof["sha256"]), 64)

        self.write("proof.txt", "A PASS")

        self.expect("verify", "CHECKS_PASS", 0)

    def test_csv_wrong_id_fails(self):
        self.write_single_csv()
        self.write("proof.txt", "B PASS")

        self.csv_contract()
        self.init()

        result = self.expect("verify", "REPAIR", 1)

        self.assertEqual(
            result["failures"]["items"],
            "evidence_id_or_pass_missing",
        )

        self.write("proof.txt", "id=A status=PASS")

        self.expect("verify", "CHECKS_PASS", 0)

    def test_csv_id_without_pass_fails(self):
        self.write_single_csv()
        self.write("proof.txt", "A FAIL")

        self.csv_contract()
        self.init()

        self.expect("verify", "REPAIR", 1)

        self.write("proof.txt", "A PASS")

        self.expect("verify", "CHECKS_PASS", 0)

    def test_proof_matching_boundaries(self):
        valid = [
            "A PASS",
            "A,PASS",
            "A: PASS",
            "id=A status=PASS",
            "id: A, status: PASS",
            '{"id":"A","status":"PASS"}',
            '[{"id":"B","status":"FAIL"},'
            '{"id":"A","status":"PASS"}]',
        ]

        invalid = [
            "AA PASS",
            "A1 PASS",
            "B PASS",
            "A FAILED",
            "A NOT PASS",
            "A PASSED",
            "A FAIL\nB PASS",
            "A\nPASS",
            "not empty",
            '{"id":"B","status":"PASS"}',
            '{"id":"A","status":"FAIL"}',
            '{"id":"A","status":"PASSED"}',
        ]

        for text in valid:
            with self.subTest(valid=text):
                self.assertTrue(
                    gate2.proof_matches(text, "A")
                )

        for text in invalid:
            with self.subTest(invalid=text):
                self.assertFalse(
                    gate2.proof_matches(text, "A")
                )

    def test_csv_matching_structured_proofs(self):
        self.write(
            "items.csv",
            "id,status,evidence\n"
            "A,PASS,proof-a.json\n"
            "B,PASS,proof-b.txt\n",
        )

        self.write_json(
            "proof-a.json",
            {
                "id": "A",
                "status": "PASS",
                "details": "done",
            },
        )

        self.write(
            "proof-b.txt",
            "id=B status=PASS\n",
        )

        self.csv_contract(["A", "B"])
        self.init()

        result = self.expect(
            "verify",
            "CHECKS_PASS",
            0,
        )

        observed = result["checks"][0]["evidence"]["observed"]

        self.assertEqual(observed["ids"], ["A", "B"])
        self.assertEqual(len(observed["proofs"]), 2)

        self.assertTrue(
            all(
                proof["matched"]
                for proof in observed["proofs"]
            )
        )

        self.assertEqual(
            len(observed["proofs_sha256"]),
            64,
        )

    def test_csv_duplicate_rows_and_missing_ids(self):
        self.write(
            "items.csv",
            "id,status,evidence\n"
            "A,PASS,a-proof.txt\n"
            "A,PASS,a-proof.txt\n",
        )

        self.write("a-proof.txt", "A PASS")

        self.csv_contract(["A", "B"])
        self.init()

        result = self.expect("verify", "REPAIR", 1)

        self.assertEqual(
            result["failures"]["items"],
            "duplicate_or_malformed_row",
        )

        self.write(
            "items.csv",
            "id,status,evidence\n"
            "A,PASS,a-proof.txt\n",
        )

        result = self.expect("verify", "BLOCKED", 2)

        self.assertEqual(
            result["failures"]["items"],
            "missing_or_extra_ids",
        )

    def test_csv_cannot_reference_itself_as_proof(self):
        self.write(
            "items.csv",
            "id,status,evidence\n"
            "A,PASS,items.csv\n",
        )

        self.csv_contract()
        self.init()

        result = self.expect("verify", "REPAIR", 1)

        self.assertEqual(
            result["failures"]["items"],
            "evidence_must_be_separate",
        )

    def test_csv_proof_change_marks_status_stale(self):
        self.write_single_csv()
        self.write("proof.txt", "A PASS")

        self.csv_contract()
        self.init()

        self.expect("verify", "CHECKS_PASS", 0)
        self.expect("status", "CHECKS_PASS", 0)

        self.write("proof.txt", "A FAIL")

        stale = self.expect(
            "status",
            "NEEDS_VERIFY",
            1,
        )

        self.assertFalse(stale["fresh"])
        self.assertEqual(stale["versions"], 1)

        self.expect("verify", "REPAIR", 1)

    def test_file_fresh_recent_and_expired(self):
        path = self.write("recent.txt", "accepted")

        now = time.time()

        os.utime(
            path,
            (now - 60, now - 60),
        )

        self.contract(
            [
                {
                    "id": "fresh",
                    "type": "file_fresh",
                    "path": "recent.txt",
                    "hours": 1,
                }
            ]
        )

        self.init()

        passed = self.expect(
            "verify",
            "CHECKS_PASS",
            0,
        )

        observed = passed["checks"][0]["evidence"]["observed"]

        self.assertTrue(observed["within_window"])
        self.assertLess(observed["age_hours"], 1)

        # The changing wall clock alone must not invalidate a fresh file.
        self.expect("status", "CHECKS_PASS", 0)

        old = now - 7200

        os.utime(
            path,
            (old, old),
        )

        self.expect("status", "NEEDS_VERIFY", 1)

        failed = self.expect("verify", "REPAIR", 1)

        self.assertEqual(
            failed["failures"]["fresh"],
            "file_too_old",
        )

    def test_file_fresh_expires_without_content_change(self):
        path = self.write("recent.txt", "same bytes")

        base = datetime(
            2030,
            1,
            1,
            12,
            0,
            0,
            tzinfo=timezone.utc,
        )

        mtime = base.timestamp()

        os.utime(path, (mtime, mtime))

        self.contract(
            [
                {
                    "id": "fresh",
                    "type": "file_fresh",
                    "path": "recent.txt",
                    "hours": 1,
                }
            ]
        )

        self.init()

        with mock.patch.object(
            gate2,
            "utcnow",
            return_value=base + timedelta(minutes=10),
        ):
            first = self.expect(
                "verify",
                "CHECKS_PASS",
                0,
            )

        with mock.patch.object(
            gate2,
            "utcnow",
            return_value=base + timedelta(minutes=40),
        ):
            self.expect("status", "CHECKS_PASS", 0)

        with mock.patch.object(
            gate2,
            "utcnow",
            return_value=base + timedelta(hours=2),
        ):
            self.expect("status", "NEEDS_VERIFY", 1)

            second = self.expect("verify", "REPAIR", 1)

        self.assertEqual(
            first["checks"][0]["evidence"]["sha256"],
            second["checks"][0]["evidence"]["sha256"],
        )

        self.assertEqual(
            second["failures"]["fresh"],
            "file_too_old",
        )

    def test_file_fresh_future_time_rejected(self):
        path = self.write("future.txt", "future")

        future = time.time() + 7200

        os.utime(path, (future, future))

        self.contract(
            [
                {
                    "id": "fresh",
                    "type": "file_fresh",
                    "path": "future.txt",
                    "hours": 24,
                }
            ]
        )

        self.init()

        result = self.expect("verify", "REPAIR", 1)

        self.assertEqual(
            result["failures"]["fresh"],
            "file_mtime_in_future",
        )

    def test_contract_tampering_invalid(self):
        self.make_basic_contract()
        self.init()

        self.expect("verify", "CHECKS_PASS", 0)

        contract = self.read_json("contract.json")
        contract["goal"] = "changed after freeze"

        self.write_json("contract.json", contract)

        for mode in ("verify", "status"):
            with self.subTest(mode=mode):
                result = self.expect(
                    mode,
                    "INVALID",
                    2,
                )

                self.assertEqual(
                    result["reason"],
                    "contract_changed_start_new_revision",
                )

    def test_whitespace_only_contract_change_invalid(self):
        self.make_basic_contract()
        self.init()

        path = self.root / "contract.json"

        original = path.read_bytes()
        path.write_bytes(original + b"\n")

        result = self.expect("verify", "INVALID", 2)

        self.assertEqual(
            result["reason"],
            "contract_changed_start_new_revision",
        )

    def test_contract_tamper_prevents_command_execution(self):
        self.contract(
            [
                self.python_check(
                    "sideeffect",
                    "from pathlib import Path; "
                    "Path('executed.txt').write_text('yes')",
                )
            ]
        )

        self.init()

        path = self.root / "contract.json"

        path.write_bytes(path.read_bytes() + b"\n")

        self.expect("verify", "INVALID", 2)

        self.assertFalse(
            (self.root / "executed.txt").exists()
        )

    def test_cannot_reinitialize_existing_task(self):
        self.make_basic_contract()
        self.init()

        result = self.expect("init", "INVALID", 2)

        self.assertEqual(
            result["reason"],
            "use_new_task_directory",
        )

    def test_status_detects_output_change_without_running_command(self):
        source = (
            "from pathlib import Path\n"
            "p = Path('counter.txt')\n"
            "n = int(p.read_text()) if p.exists() else 0\n"
            "p.write_text(str(n + 1))\n"
        )

        self.write("report.txt", "ready")

        self.contract(
            [
                {
                    "id": "report",
                    "file": "report.txt",
                    "contains": ["ready"],
                },
                self.python_check(
                    "sideeffect",
                    source,
                ),
            ]
        )

        self.init()

        self.expect("verify", "CHECKS_PASS", 0)

        self.assertEqual(
            (self.root / "counter.txt").read_text(),
            "1",
        )

        self.expect("status", "CHECKS_PASS", 0)
        self.expect("status", "CHECKS_PASS", 0)

        self.write("report.txt", "changed ready version")

        status = self.expect(
            "status",
            "NEEDS_VERIFY",
            1,
        )

        self.assertEqual(status["versions"], 1)

        self.assertEqual(
            (self.root / "counter.txt").read_text(),
            "1",
        )

        self.expect("verify", "CHECKS_PASS", 0)

        self.assertEqual(
            (self.root / "counter.txt").read_text(),
            "2",
        )

    def test_command_can_generate_an_output_without_double_execution(self):
        source = (
            "from pathlib import Path\n"
            "p = Path('counter.txt')\n"
            "n = int(p.read_text()) if p.exists() else 0\n"
            "p.write_text(str(n + 1))\n"
            "Path('generated.txt').write_text('ready')\n"
        )

        self.contract(
            [
                {
                    "id": "generated",
                    "file": "generated.txt",
                    "contains": ["ready"],
                },
                self.python_check(
                    "generate",
                    source,
                ),
            ]
        )

        self.init()

        result = self.expect(
            "verify",
            "CHECKS_PASS",
            0,
        )

        self.assertEqual(
            result["passed"],
            ["generated", "generate"],
        )

        self.assertEqual(
            (self.root / "counter.txt").read_text(),
            "1",
        )

    def test_secret_scan_retained(self):
        self.write(
            "report.txt",
            "ready\napi_key=exampletestvalue123456\n",
        )

        self.contract(
            [
                {
                    "id": "report",
                    "file": "report.txt",
                    "contains": ["ready"],
                }
            ]
        )

        self.init()

        result = self.expect("verify", "REPAIR", 1)

        self.assertEqual(
            result["failures"]["report"],
            "redact_possible_secret",
        )

        self.assertNotIn(
            "exampletestvalue123456",
            json.dumps(result),
        )

    def test_todo_scan_retained(self):
        self.write(
            "report.txt",
            "ready\nTODO: finish this section\n",
        )

        self.contract(
            [
                {
                    "id": "report",
                    "file": "report.txt",
                    "contains": ["ready"],
                }
            ]
        )

        self.init()

        result = self.expect("verify", "REPAIR", 1)

        self.assertEqual(
            result["failures"]["report"],
            "unfinished_placeholder",
        )

        self.write(
            "report.txt",
            "ready\ncompleted\n",
        )

        self.expect("verify", "CHECKS_PASS", 0)

    def test_csv_evidence_also_scans_placeholder(self):
        self.write_single_csv()

        self.write(
            "proof.txt",
            "A PASS\nTODO: add real proof\n",
        )

        self.csv_contract()
        self.init()

        result = self.expect("verify", "REPAIR", 1)

        self.assertEqual(
            result["failures"]["items"],
            "unfinished_placeholder",
        )

    def test_every_result_has_evidence_fields(self):
        self.write("ready.txt", "ready")

        self.contract(
            [
                {
                    "id": "good",
                    "file": "ready.txt",
                    "contains": ["ready"],
                },
                {
                    "id": "missing",
                    "file": "missing.txt",
                    "contains": ["anything"],
                },
                self.python_check(
                    "cmd",
                    "print('ok')",
                ),
            ]
        )

        self.init()

        result = self.expect("verify", "REPAIR", 1)

        self.assertEqual(len(result["checks"]), 3)

        for item in result["checks"]:
            with self.subTest(check=item["id"]):
                evidence = item["evidence"]

                for key in (
                    "kind",
                    "observed",
                    "expected",
                    "sha256",
                    "at",
                ):
                    self.assertIn(key, evidence)

                self.assertIsInstance(
                    evidence["observed"],
                    dict,
                )

                self.assertIsInstance(
                    evidence["expected"],
                    dict,
                )

                self.assertRegex(
                    evidence["sha256"],
                    r"^[0-9a-f]{64}$",
                )

                # Validate timezone-aware timestamp.
                parsed = gate2.parse_time(evidence["at"])

                self.assertIsNotNone(parsed.tzinfo)

        checkpoint = self.read_json("checkpoint.json")
        summary = self.read_json("summary.json")

        self.assertEqual(
            checkpoint["latest"]["checks"],
            result["checks"],
        )

        self.assertEqual(
            checkpoint["history"][0]["checks"],
            result["checks"],
        )

        self.assertEqual(
            summary["checks"],
            result["checks"],
        )

    def test_checkpoint_contract_mismatch_invalid(self):
        self.make_basic_contract()
        self.init()

        state = self.read_json("checkpoint.json")
        state["contract"] = "0" * 64

        self.write_json("checkpoint.json", state)

        result = self.expect("verify", "INVALID", 2)

        self.assertEqual(
            result["reason"],
            "checkpoint_mismatch",
        )

    def test_corrupt_approvals_invalid(self):
        self.make_basic_contract()
        self.init()

        self.write("approvals.json", "{invalid json")

        self.expect("verify", "INVALID", 2)

    def test_symlink_refused_when_supported(self):
        target = self.write("real.txt", "ready")
        link = self.root / "link.txt"

        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest(
                "This environment does not permit symbolic links"
            )

        self.contract(
            [
                {
                    "id": "linked",
                    "file": "link.txt",
                    "contains": ["ready"],
                }
            ]
        )

        result = self.expect("init", "INVALID", 2)

        self.assertEqual(
            result["reason"],
            "linked_path_refused",
        )

    def test_cli_subprocess_exit_codes(self):
        self.human_contract()

        script = Path(gate2.__file__).resolve()

        def cli(*arguments):
            completed = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    *arguments,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
                check=False,
            )

            self.assertTrue(
                completed.stdout.strip(),
                msg=completed.stderr,
            )

            result = json.loads(completed.stdout)

            return completed.returncode, result

        code, result = cli("init", str(self.root))

        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "FROZEN")

        code, result = cli("status", str(self.root))

        self.assertEqual(code, 1)
        self.assertEqual(
            result["status"],
            "NEEDS_VERIFY",
        )

        code, result = cli("verify", str(self.root))

        self.assertEqual(code, 3)
        self.assertEqual(
            result["status"],
            "HUMAN_REQUIRED",
        )

        code, result = cli(
            "approve",
            str(self.root),
            "--id",
            "review",
            "--by",
            "alice",
            "--scope",
            "release:v1",
            "--ttl-hours",
            "2",
        )

        self.assertEqual(code, 0)
        self.assertEqual(
            result["status"],
            "CHECKS_PASS",
        )

        self.write("report.txt", "bad")

        code, result = cli("verify", str(self.root))

        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "REPAIR")

        code, result = cli("verify", str(self.root))

        self.assertEqual(code, 2)
        self.assertEqual(result["status"], "BLOCKED")

        code, result = cli(
            "unblock",
            str(self.root),
            "--reason",
            "repair completed",
            "--by",
            "maintainer",
        )

        self.assertEqual(code, 1)
        self.assertEqual(
            result["status"],
            "NEEDS_VERIFY",
        )

        self.write("report.txt", "ready")

        code, result = cli("verify", str(self.root))

        self.assertEqual(code, 0)
        self.assertEqual(
            result["status"],
            "CHECKS_PASS",
        )

    def test_cli_main_json_output(self):
        self.make_basic_contract()

        output = io.StringIO()

        with contextlib.redirect_stdout(output):
            code = gate2.main(
                ["init", str(self.root)]
            )

        result = json.loads(output.getvalue())

        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "FROZEN")

    def test_process_lock_prevents_concurrent_verify(self):
        self.make_basic_contract()
        self.init()

        script = Path(gate2.__file__).resolve()

        with gate2.task_lock(self.root.resolve()):
            completed = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "verify",
                    str(self.root),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
                check=False,
            )

        self.assertEqual(
            completed.returncode,
            2,
            msg=completed.stderr,
        )

        result = json.loads(completed.stdout)

        self.assertEqual(result["status"], "INVALID")
        self.assertEqual(result["reason"], "task_busy")

        # Lock must be released after leaving the context.
        self.expect("verify", "CHECKS_PASS", 0)


class TaskTypeTemplateAndVerdictTests(unittest.TestCase):
    """Roundtable actions 2 (min criteria) and 7 (verdict consumption)."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def write(self, name, text):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return path

    def write_json(self, name, obj):
        return self.write(name, json.dumps(obj, ensure_ascii=False, indent=2))

    def read_json(self, name):
        return json.loads((self.root / name).read_text(encoding="utf-8"))

    def contract(self, checks, human=None, goal="test delivery"):
        obj = {"goal": goal, "checks": checks,
               "human": [] if human is None else human}
        self.write_json("contract.json", obj)
        return obj

    def invoke(self, mode, **kwargs):
        return gate2.run(self.root, mode, **kwargs)

    def expect(self, mode, status, code, **kwargs):
        result, actual = self.invoke(mode, **kwargs)
        self.assertEqual(actual, code, msg=json.dumps(result, ensure_ascii=False))
        self.assertEqual(result.get("status"), status,
                         msg=json.dumps(result, ensure_ascii=False))
        return result

    def typed_contract(self, task_type, checks, **extra):
        obj = {"goal": "typed", "task_type": task_type,
               "checks": checks, "human": []}
        obj.update(extra)
        self.write_json("contract.json", obj)
        return obj

    FILE_CONTENT = {"id": "doc", "type": "file_contains",
                    "path": "report.txt", "text": "ready"}
    FILE_EXISTS = {"id": "exists", "type": "file_exists",
                   "path": "report.txt"}
    CMD = {"id": "entry", "type": "cmd_exit0",
           "cmd": [sys.executable, "-c", "pass"], "timeout": 10}
    HTTP = {"id": "svc", "type": "http_status",
            "url": "http://127.0.0.1:9/health", "status": 200}
    FRESH = {"id": "marker", "type": "file_fresh",
             "path": "report.txt", "hours": 24}
    SOURCE = {"id": "sources", "type": "file_contains",
              "path": "report.txt", "text": "https://example.com"}

    def test_file_type_floor(self):
        self.write("report.txt", "ready")
        self.typed_contract("file", [self.FILE_EXISTS])
        self.expect("init", "INVALID", 2)  # too few + no content check
        self.typed_contract("文件", [self.FILE_EXISTS, self.FILE_EXISTS | {"id": "e2"}])
        self.expect("init", "INVALID", 2)  # no content-bearing check
        self.typed_contract("file", [self.FILE_EXISTS, self.FILE_CONTENT])
        self.expect("init", "FROZEN", 0)

    def test_service_and_account_need_real_entry(self):
        self.write("report.txt", "ready")
        for task_type in ("service_deploy", "account_claim", "服务部署", "账号领取"):
            self.typed_contract(task_type, [self.FILE_EXISTS, self.FILE_CONTENT])
            result = self.expect("init", "INVALID", 2)
            self.assertIn("task_type_min_criteria", result["reason"])
        self.typed_contract("service_deploy", [self.FILE_CONTENT, self.HTTP])
        self.expect("init", "FROZEN", 0)

    def test_account_claim_cmd_evidence_ok(self):
        self.write("report.txt", "ready")
        self.typed_contract("account_claim", [self.FILE_CONTENT, self.CMD])
        self.expect("init", "FROZEN", 0)
        self.expect("verify", "CHECKS_PASS", 0)

    def test_scheduled_task_needs_marker(self):
        self.write("report.txt", "ready")
        self.typed_contract("定时任务", [self.FILE_EXISTS, self.FILE_CONTENT])
        self.expect("init", "INVALID", 2)
        self.typed_contract("scheduled_task", [self.FILE_CONTENT, self.FRESH])
        self.expect("init", "FROZEN", 0)

    def test_research_needs_source_criterion(self):
        self.write("report.txt", "ready https://example.com")
        self.typed_contract("research", [self.FILE_EXISTS, self.FILE_CONTENT])
        self.expect("init", "INVALID", 2)
        self.typed_contract("研究", [self.FILE_CONTENT, self.SOURCE])
        self.expect("init", "FROZEN", 0)

    def test_unknown_task_type_invalid_and_legacy_ok(self):
        self.write("report.txt", "ready")
        self.typed_contract("whatever", [self.FILE_CONTENT, self.CMD])
        self.expect("init", "INVALID", 2)
        self.contract([self.FILE_CONTENT])  # no task_type: legacy floor
        self.expect("init", "FROZEN", 0)

    def test_verdict_written_and_fresh_check(self):
        self.write("report.txt", "ready")
        self.typed_contract("file", [self.FILE_EXISTS, self.FILE_CONTENT],
                            task_id="demo-task", period_hours=24)
        self.expect("init", "FROZEN", 0)
        # no verdict yet
        result, code = self.invoke("verdict-check")
        self.assertEqual((result["status"], code), ("VERDICT_MISSING", 1))
        self.expect("verify", "CHECKS_PASS", 0)
        verdict = self.read_json("verdict.json")
        self.assertEqual(verdict["task_id"], "demo-task")
        self.assertEqual(verdict["result"], "PASS")
        self.assertTrue(verdict["contract_hash"])
        self.assertTrue(verdict["verified_at"])
        result, code = self.invoke("verdict-check")
        self.assertEqual((result["status"], code), ("VERDICT_PASS", 0))

    def test_verdict_stale_and_hash_mismatch(self):
        self.write("report.txt", "ready")
        self.typed_contract("file", [self.FILE_EXISTS, self.FILE_CONTENT],
                            period_hours=1)
        self.expect("init", "FROZEN", 0)
        self.expect("verify", "CHECKS_PASS", 0)
        verdict = self.read_json("verdict.json")
        verdict["verified_at"] = (
            datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        self.write_json("verdict.json", verdict)
        result, code = self.invoke("verdict-check")
        self.assertEqual(code, 1)
        self.assertFalse(result["fresh"])
        # explicit wider window passes again
        result, code = self.invoke("verdict-check", max_age_hours=3)
        self.assertEqual((result["status"], code), ("VERDICT_PASS", 0))
        verdict["contract_hash"] = "0" * 64
        verdict["verified_at"] = datetime.now(timezone.utc).isoformat()
        self.write_json("verdict.json", verdict)
        result, code = self.invoke("verdict-check")
        self.assertEqual((result["status"], code),
                         ("VERDICT_HASH_MISMATCH", 2))

    def test_failed_verify_overwrites_pass_verdict(self):
        self.write("report.txt", "ready")
        self.typed_contract("file", [self.FILE_EXISTS, self.FILE_CONTENT])
        self.expect("init", "FROZEN", 0)
        self.expect("verify", "CHECKS_PASS", 0)
        self.assertEqual(self.read_json("verdict.json")["result"], "PASS")
        self.write("report.txt", "changed")
        self.expect("verify", "REPAIR", 1)
        self.assertEqual(self.read_json("verdict.json")["result"], "FAIL")
        result, code = self.invoke("verdict-check")
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
