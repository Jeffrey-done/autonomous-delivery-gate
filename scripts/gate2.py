#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Unified acceptance gate v2.

Python 3.9+, standard library only.

CLI:
    python gate2.py init TASK
    python gate2.py verify TASK
    python gate2.py status TASK

    python gate2.py approve TASK \
        --id review1 \
        --by alice \
        --scope release-v1 \
        --ttl-hours 24

    python gate2.py approve TASK \
        --id review1 \
        --by alice \
        --scope release-v1 \
        --expires-at 2099-01-01T00:00:00Z

    python gate2.py unblock TASK \
        --reason "The underlying issue has been repaired"

Exit codes:
    0: FROZEN, CHECKS_PASS
    1: NEEDS_VERIFY, REPAIR
    2: BLOCKED, INVALID
    3: HUMAN_REQUIRED

Example contract.json:
{
  "goal": "Validate delivery",
  "checks": [
    {
      "id": "document",
      "type": "file_contains",
      "path": "report.txt",
      "text": "Accepted"
    },
    {
      "id": "metadata",
      "type": "file_equals_json",
      "path": "metadata.json",
      "equals": {"ready": true}
    },
    {
      "id": "items",
      "type": "ids_csv",
      "path": "items.csv",
      "ids": ["A", "B"]
    },
    {
      "id": "command",
      "type": "cmd_exit0",
      "cmd": ["python", "check.py"],
      "timeout": 30
    },
    {
      "id": "command_text",
      "type": "cmd_contains",
      "cmd": ["python", "check.py"],
      "text": "PASS",
      "timeout": 30
    },
    {
      "id": "service",
      "type": "http_status",
      "url": "http://127.0.0.1:8000/health",
      "status": 200
    },
    {
      "id": "service_text",
      "type": "http_contains",
      "url": "http://127.0.0.1:8000/health",
      "status": 200,
      "text": "healthy"
    },
    {
      "id": "nested",
      "type": "json_path_equals",
      "path": "metadata.json",
      "key": "result.items.0.status",
      "value": "PASS"
    },
    {
      "id": "recent",
      "type": "file_fresh",
      "path": "report.txt",
      "hours": 24
    }
  ],
  "human": [
    {
      "id": "review1",
      "question": "Approve this release?",
      "scope": "release-v1"
    }
  ]
}

Legacy checks:
    {"id":"a","file":"a.txt","contains":["ready"]}
    {"id":"b","file":"b.json","equals":{"ready":true}}
    {"id":"c","file":"c.csv","ids":["A","B"]}

CSV format:
    id,status,evidence
    A,PASS,a-proof.txt
    B,PASS,b-proof.txt

Accepted evidence examples:
    A PASS
    id=A status=PASS
    {"id":"A","status":"PASS"}
"""

import argparse
import contextlib
import copy
import csv
import hashlib
import http.client
import io
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, urlunsplit


VERSION = 2

MAX_FILE_BYTES = 8_000_000
MAX_HTTP_BYTES = 8_000_000
MAX_STATE_BYTES = 32_000_000

DEFAULT_CMD_TIMEOUT = 120
DEFAULT_HTTP_TIMEOUT = 30
MAX_TIMEOUT = 3600

EXIT_CODES = {
    "FROZEN": 0,
    "CHECKS_PASS": 0,
    "NEEDS_VERIFY": 1,
    "REPAIR": 1,
    "BLOCKED": 2,
    "INVALID": 2,
    "HUMAN_REQUIRED": 3,
}

FILE_TYPES = {
    "file_exists",
    "file_contains",
    "file_equals_json",
    "ids_csv",
    "json_path_equals",
    "file_fresh",
}

CMD_TYPES = {
    "cmd_exit0",
    "cmd_contains",
}

HTTP_TYPES = {
    "http_status",
    "http_contains",
}

ALL_TYPES = FILE_TYPES | CMD_TYPES | HTTP_TYPES

# Minimum-criteria templates per task type (roundtable action 2).
# A contract that declares task_type must meet the floor for that type;
# below the floor the contract is INVALID. Contracts without task_type
# keep legacy behaviour for backward compatibility.
CONTENT_FILE_TYPES = {
    "file_contains",
    "file_equals_json",
    "ids_csv",
    "json_path_equals",
}
TASK_TYPE_ALIASES = {
    "file": "file", "文件": "file",
    "service_deploy": "service_deploy", "服务部署": "service_deploy",
    "部署": "service_deploy",
    "account_claim": "account_claim", "账号领取": "account_claim",
    "注册": "account_claim",
    "scheduled_task": "scheduled_task", "定时任务": "scheduled_task",
    "research": "research", "研究": "research",
}
TASK_TYPE_TEMPLATES = {
    # type: (min_checks, description of the type-specific floor)
    "file": (2, ">=1 file check and >=1 content-bearing file check "
                "(file_contains/file_equals_json/ids_csv/json_path_equals)"),
    "service_deploy": (2, ">=1 http_* or cmd_* real-entry check"),
    "account_claim": (2, ">=1 http_* or cmd_* evidence check"),
    "scheduled_task": (2, ">=1 file_fresh success-marker check or "
                          "http_*/cmd_* entry check"),
    "research": (2, ">=1 content-bearing file check and >=1 source "
                    "criterion (check id containing 'source', or a "
                    "file_contains criterion citing http/来源)"),
}


def enforce_task_type_template(task_type, checks):
    """Raise Invalid if checks fall below the task-type floor."""
    kinds = [rule["type"] for rule in checks]
    min_checks, floor = TASK_TYPE_TEMPLATES[task_type]
    require(
        len(checks) >= min_checks,
        "task_type_min_criteria:%s needs >=%d checks (%s)"
        % (task_type, min_checks, floor),
    )
    if task_type == "file":
        ok = (any(k in FILE_TYPES for k in kinds)
              and any(k in CONTENT_FILE_TYPES for k in kinds))
    elif task_type in ("service_deploy", "account_claim"):
        ok = any(k in CMD_TYPES | HTTP_TYPES for k in kinds)
    elif task_type == "scheduled_task":
        ok = any(k == "file_fresh" or k in CMD_TYPES | HTTP_TYPES
                 for k in kinds)
    elif task_type == "research":
        def is_source(rule):
            if "source" in rule["id"].lower():
                return True
            if rule["type"] == "file_contains":
                return any("http" in text or "来源" in text
                           for text in rule.get("contains", []))
            return False
        ok = (any(k in CONTENT_FILE_TYPES for k in kinds)
              and any(is_source(rule) for rule in checks))
    else:  # pragma: no cover - aliases gate the values
        ok = False
    require(
        ok,
        "task_type_min_criteria:%s below floor (%s)" % (task_type, floor),
    )

RESERVED = {
    "contract.json",
    "freeze.json",
    "checkpoint.json",
    "summary.json",
    "approvals.json",
    "verdict.json",
    "gate2.lock",
}

ID_RE = re.compile(r"[A-Za-z0-9_-]{1,48}")

SECRET_RE = re.compile(
    r"-----BEGIN (?:[A-Z ]*?)PRIVATE KEY-----"
    r"|\bBearer\s+[\w.-]{12,}"
    r"|(?:password|api[_-]?key|access[_-]?token|密码)"
    r"""[\s"']*[:=][\s"']*[^\s"',}]{6,}""",
    re.IGNORECASE,
)

PLACEHOLDER_RE = re.compile(
    r'(?im)(?:^|[:：=])\s*"?(?:TODO|TBD|待补充|待填写)'
    r'(?:\s|$|["：:])'
)

BAD_PROOF_NAMES = {
    "",
    "-",
    "none",
    "n/a",
    "todo",
    "tbd",
    "unknown",
    "待补充",
    "待填写",
}


class Invalid(ValueError):
    """Invalid contract, state, input, or failed acceptance criterion."""


def require(ok, reason):
    if not ok:
        raise Invalid(reason)


def utcnow():
    return datetime.now(timezone.utc)


def stamp(value=None):
    if value is None:
        value = utcnow()
    return value.astimezone(timezone.utc).isoformat()


def parse_time(value):
    require(isinstance(value, str) and value.strip(), "invalid_datetime")

    value = value.strip()

    if value.endswith("Z"):
        value = value[:-1] + "+00:00"

    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        raise Invalid("invalid_datetime") from None

    require(
        result.tzinfo is not None and result.utcoffset() is not None,
        "timezone_required",
    )

    return result.astimezone(timezone.utc)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def object_digest(value):
    return digest(canonical(value).encode("utf-8"))


def same_json(left, right):
    # Avoid Python's True == 1 and False == 0 behavior.
    return canonical(left) == canonical(right)


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate_json_key")
    return result


def reject_number(_value):
    raise Invalid("invalid_number")


def decode(raw):
    result = json.loads(
        raw.decode("utf-8-sig"),
        object_pairs_hook=unique,
        parse_constant=reject_number,
    )

    # Also reject floating point overflow such as 1e999.
    try:
        canonical(result)
    except ValueError:
        raise Invalid("invalid_number") from None

    return result


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def valid_number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def clean_list(items):
    return (
        isinstance(items, list)
        and bool(items)
        and all(nonempty(item) for item in items)
        and len(set(items)) == len(items)
    )


def valid_id(value):
    return isinstance(value, str) and ID_RE.fullmatch(value) is not None


def check_filename(name):
    require(
        isinstance(name, str)
        and re.fullmatch(r"[\w-][\w.-]{0,95}", name)
        and not name.endswith(".")
        and not Path(name).is_reserved(),
        "use_simple_local_filename",
    )


def safe(root, name):
    check_filename(name)

    path = root / name

    is_junction = getattr(path, "is_junction", None)

    require(
        not path.is_symlink()
        and not (is_junction and is_junction())
        and path.resolve().parent == root,
        "linked_path_refused",
    )

    if path.exists():
        stat = path.stat()
        require(
            path.is_file() and stat.st_nlink == 1,
            "regular_file_required",
        )

    return path


def read(path, limit=MAX_FILE_BYTES):
    require(path.stat().st_size <= limit, "file_too_large")

    with path.open("rb") as stream:
        raw = stream.read(limit + 1)

    require(len(raw) <= limit, "file_too_large")
    return raw


def load_json(root, name, limit=MAX_STATE_BYTES):
    return decode(read(safe(root, name), limit))


def save(path, obj):
    raw = (
        json.dumps(
            obj,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")

    require(len(raw) <= MAX_STATE_BYTES, "archive_task_history")

    temp_path = None

    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent,
            prefix=".gate2-",
            suffix=".tmp",
            mode="wb",
            delete=False,
        ) as stream:
            temp_path = Path(stream.name)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())

        os.replace(temp_path, path)

        # Best-effort directory fsync on POSIX.
        if os.name == "posix":
            try:
                directory_fd = os.open(str(path.parent), os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                pass

    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass


def save_json(root, name, obj):
    path = safe(root, name)
    save(path, obj)

    require(
        same_json(load_json(root, name), obj),
        name + "_readback_failed",
    )


@contextlib.contextmanager
def task_lock(root):
    """
    Advisory process lock.

    The lock file remains on disk. The operating system releases the actual
    lock when the owning process exits, including abnormal process exits.
    """
    path = safe(root, "gate2.lock")

    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            stream.seek(0, os.SEEK_END)

            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()

            stream.seek(0)

            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise Invalid("task_busy") from None

            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)

        else:
            import fcntl

            try:
                fcntl.flock(
                    stream.fileno(),
                    fcntl.LOCK_EX | fcntl.LOCK_NB,
                )
            except OSError:
                raise Invalid("task_busy") from None

            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def normalize_timeout(value):
    require(
        valid_number(value) and 0 < value <= MAX_TIMEOUT,
        "invalid_timeout",
    )
    return value


def normalize_cmd(value):
    if isinstance(value, str):
        require(nonempty(value), "empty_command")

        try:
            value = shlex.split(value)
        except ValueError:
            raise Invalid("invalid_command_string") from None

    require(
        isinstance(value, list)
        and bool(value)
        and all(isinstance(arg, str) and "\x00" not in arg for arg in value)
        and nonempty(value[0]),
        "expected_command_argv",
    )

    return list(value)


def normalize_text_criteria(value):
    if isinstance(value, str):
        value = [value]

    require(clean_list(value), "empty_text_criteria")
    return value


def normalize_url(value):
    require(nonempty(value), "missing_url")

    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise Invalid("invalid_http_url") from None

    require(
        parts.scheme in {"http", "https"}
        and bool(parts.hostname)
        and parts.username is None
        and parts.password is None
        and not parts.fragment
        and not any(ch.isspace() for ch in value)
        and (port is None or 1 <= port <= 65535),
        "invalid_http_url",
    )

    return value


def normalize_rule(raw, index):
    require(isinstance(raw, dict), "invalid_check")

    rule = dict(raw)

    # gate_check.py compatibility: "name" may be human-readable.
    if "id" not in rule and "name" in rule:
        name = rule["name"]
        require(nonempty(name), "invalid_check_name")

        if valid_id(name):
            rule["id"] = name
        else:
            rule["id"] = "check_" + str(index + 1)

    rule.pop("name", None)

    key = rule.get("id")
    require(valid_id(key), "invalid_check_id")

    # Legacy gate.py contract.
    if "type" not in rule:
        fields = set(rule) - {"id", "file"}

        if fields == {"contains"}:
            rule["type"] = "file_contains"
        elif fields == {"equals"}:
            rule["type"] = "file_equals_json"
            rule["_legacy_subset"] = True
        elif fields == {"ids"}:
            rule["type"] = "ids_csv"
        else:
            raise Invalid("unsupported_legacy_check")

    kind = rule.get("type")

    require(
        isinstance(kind, str) and kind in ALL_TYPES,
        "unsupported_check_type",
    )

    normalized = {
        "id": key,
        "type": kind,
    }

    common = {"id", "type"}

    if kind in FILE_TYPES:
        require(
            ("file" in rule) != ("path" in rule),
            "expected_one_file_or_path",
        )

        name = rule.get("file", rule.get("path"))
        check_filename(name)

        require(
            name.casefold() not in RESERVED,
            "reserved_output_name",
        )

        normalized["file"] = name
        common |= {"file", "path"}

    if kind == "file_exists":
        allowed = common

    elif kind == "file_contains":
        require(
            ("contains" in rule) != ("text" in rule),
            "expected_contains_or_text",
        )

        value = rule.get("contains", rule.get("text"))
        normalized["contains"] = normalize_text_criteria(value)
        allowed = common | {"contains", "text"}

    elif kind == "file_equals_json":
        require("equals" in rule, "missing_json_expectation")

        expected = rule["equals"]

        if rule.get("_legacy_subset"):
            require(
                isinstance(expected, dict) and bool(expected),
                "empty_json_criteria",
            )

        normalized["equals"] = expected

        # Preserve old gate.py's top-level field comparison.
        # Typed file_equals_json defaults to exact JSON equality.
        if "_legacy_subset" in rule:
            require(
                "type" not in raw,
                "reserved_internal_field",
            )
            normalized["subset"] = True
        else:
            subset = rule.get("subset", False)
            require(
                isinstance(subset, bool),
                "invalid_subset_option",
            )

            if subset:
                require(
                    isinstance(expected, dict) and bool(expected),
                    "subset_requires_object",
                )

            normalized["subset"] = subset

        allowed = common | {"equals", "subset", "_legacy_subset"}

    elif kind == "ids_csv":
        require(clean_list(rule.get("ids")), "invalid_expected_ids")

        for identifier in rule["ids"]:
            require(
                identifier == identifier.strip()
                and len(identifier) <= 256
                and "\n" not in identifier
                and "\r" not in identifier,
                "invalid_csv_id",
            )

        normalized["ids"] = list(rule["ids"])
        allowed = common | {"ids"}

    elif kind == "json_path_equals":
        path = rule.get("key")

        require(
            nonempty(path)
            and all(part != "" for part in path.split(".")),
            "invalid_json_path",
        )
        require("value" in rule, "missing_expected_value")

        normalized["key"] = path
        normalized["value"] = rule["value"]
        allowed = common | {"key", "value"}

    elif kind == "file_fresh":
        hours = rule.get("hours")

        require(
            valid_number(hours) and hours > 0,
            "invalid_fresh_hours",
        )

        normalized["hours"] = hours
        allowed = common | {"hours"}

    elif kind in CMD_TYPES:
        normalized["cmd"] = normalize_cmd(rule.get("cmd"))
        normalized["timeout"] = normalize_timeout(
            rule.get("timeout", DEFAULT_CMD_TIMEOUT)
        )

        allowed = common | {"cmd", "timeout"}

        if kind == "cmd_contains":
            require(nonempty(rule.get("text")), "missing_command_text")
            normalized["text"] = rule["text"]
            allowed.add("text")

    elif kind in HTTP_TYPES:
        normalized["url"] = normalize_url(rule.get("url"))
        normalized["timeout"] = normalize_timeout(
            rule.get("timeout", DEFAULT_HTTP_TIMEOUT)
        )

        status = rule.get("status", 200)

        require(
            isinstance(status, int)
            and not isinstance(status, bool)
            and 100 <= status <= 599,
            "invalid_http_status",
        )

        normalized["status"] = status
        allowed = common | {"url", "timeout", "status"}

        if kind == "http_contains":
            require(nonempty(rule.get("text")), "missing_http_text")
            normalized["text"] = rule["text"]
            allowed.add("text")

    else:
        raise Invalid("unsupported_check_type")

    require(
        not (set(rule) - allowed),
        "unexpected_check_fields",
    )

    return normalized


def normalize_contract(obj):
    require(isinstance(obj, dict), "contract_must_be_object")

    require(
        set(obj) <= {"goal", "task", "checks", "human",
                     "task_type", "task_id", "period_hours"},
        "unexpected_contract_fields",
    )

    require(
        not ("goal" in obj and "task" in obj),
        "expected_goal_or_task",
    )

    goal = obj.get("goal", obj.get("task"))
    require(nonempty(goal), "missing_goal")

    raw_checks = obj.get("checks")

    require(
        isinstance(raw_checks, list) and raw_checks,
        "empty_checks",
    )

    checks = []
    check_ids = set()

    for index, raw_rule in enumerate(raw_checks):
        rule = normalize_rule(raw_rule, index)

        require(
            rule["id"] not in check_ids,
            "duplicate_check_id",
        )

        check_ids.add(rule["id"])
        checks.append(rule)

    raw_human = obj.get("human", [])
    require(isinstance(raw_human, list), "invalid_human_items")

    human = []
    human_ids = set()
    old_questions = set()

    for index, item in enumerate(raw_human):
        if isinstance(item, str):
            # Legacy string decisions receive deterministic IDs/scopes.
            require(nonempty(item), "empty_human_question")
            require(
                item not in old_questions,
                "duplicate_human_question",
            )
            old_questions.add(item)

            item = {
                "id": "human_" + str(index + 1),
                "question": item,
                "scope": "contract",
            }

        require(
            isinstance(item, dict)
            and set(item) == {"id", "question", "scope"},
            "expected_human_id_question_scope",
        )

        require(
            valid_id(item["id"])
            and item["id"] not in human_ids,
            "invalid_or_duplicate_human_id",
        )

        require(nonempty(item["question"]), "empty_human_question")
        require(nonempty(item["scope"]), "empty_human_scope")

        human_ids.add(item["id"])
        human.append(dict(item))

    contract = {
        "goal": goal,
        "checks": checks,
        "human": human,
    }

    if "task_type" in obj:
        raw_type = obj["task_type"]
        require(
            isinstance(raw_type, str) and raw_type in TASK_TYPE_ALIASES,
            "unknown_task_type",
        )
        contract["task_type"] = TASK_TYPE_ALIASES[raw_type]
        enforce_task_type_template(contract["task_type"], checks)

    if "task_id" in obj:
        require(valid_id(obj["task_id"]), "invalid_task_id")
        contract["task_id"] = obj["task_id"]

    if "period_hours" in obj:
        require(
            valid_number(obj["period_hours"]) and obj["period_hours"] > 0,
            "invalid_period_hours",
        )
        contract["period_hours"] = obj["period_hours"]

    return contract


def load_contract(root):
    raw = read(safe(root, "contract.json"))
    fingerprint = digest(raw)
    contract = normalize_contract(decode(raw))
    return contract, fingerprint


def assert_frozen(root, fingerprint):
    freeze = load_json(root, "freeze.json")

    # Also accepts old freeze.json files with the same shape.
    require(
        freeze == {"contract": fingerprint},
        "contract_changed_start_new_revision",
    )


def assert_contract_unchanged(root, fingerprint):
    raw = read(safe(root, "contract.json"))

    require(
        digest(raw) == fingerprint,
        "contract_changed_during_operation",
    )

    assert_frozen(root, fingerprint)


def scan_text(text, require_content=True):
    if require_content:
        require(text.strip(), "empty_or_binary")

    require("\x00" not in text, "empty_or_binary")
    require(not SECRET_RE.search(text), "redact_possible_secret")
    require(not PLACEHOLDER_RE.search(text), "unfinished_placeholder")


def read_text(raw):
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise Invalid("invalid_utf8") from None

    scan_text(text)
    return text


def expected_for(rule):
    kind = rule["type"]

    if kind == "file_exists":
        return {
            "exists": True,
            "regular_file": True,
        }

    if kind == "file_contains":
        return {
            "contains": rule["contains"],
        }

    if kind == "file_equals_json":
        return {
            "equals": rule["equals"],
            "subset": rule["subset"],
        }

    if kind == "ids_csv":
        return {
            "ids": rule["ids"],
            "status": "PASS",
            "evidence_requires_matching_id": True,
        }

    if kind == "json_path_equals":
        return {
            "key": rule["key"],
            "value": rule["value"],
        }

    if kind == "file_fresh":
        return {
            "max_age_hours": rule["hours"],
            "future_mtime_allowed": False,
        }

    if kind in CMD_TYPES:
        expected = {"exit_code": 0}

        if kind == "cmd_contains":
            expected["contains"] = rule["text"]

        return expected

    if kind in HTTP_TYPES:
        expected = {"status": rule["status"]}

        if kind == "http_contains":
            expected["contains"] = rule["text"]

        return expected

    raise Invalid("unsupported_check_type")


def new_evidence(rule):
    return {
        "kind": rule["type"],
        "observed": {},
        "expected": expected_for(rule),
        "sha256": None,
        "at": stamp(),
    }


def proof_matches(text, identifier):
    """
    Accept:
        {"id":"A","status":"PASS"}
        [{"id":"A","status":"PASS"}]
        A PASS
        A,PASS
        id=A status=PASS
        id: A, status: PASS

    The textual form requires ID and PASS on the same line, with
    explicit field/token boundaries. An arbitrary nonempty file does
    not count as proof.
    """
    stripped = text.strip()

    if stripped.startswith("{") or stripped.startswith("["):
        try:
            parsed = decode(stripped.encode("utf-8"))
        except (ValueError, UnicodeError):
            return False

        entries = parsed if isinstance(parsed, list) else [parsed]

        return any(
            isinstance(entry, dict)
            and entry.get("id") == identifier
            and entry.get("status") == "PASS"
            for entry in entries
        )

    escaped = re.escape(identifier)

    # Simple result line, optionally followed by a free-form note.
    simple = re.compile(
        r"^\s*"
        + escaped
        + r"(?:\s+|\s*[,;|:]\s*)"
        + r"PASS(?=$|[\s,;|:])"
    )

    # Explicit ID and status fields.
    structured = re.compile(
        r"""^\s*["']?id["']?\s*[:=]\s*["']?"""
        + escaped
        + r"""["']?(?:\s+|\s*[,;|]\s*)"""
        + r"""["']?status["']?\s*[:=]\s*["']?PASS["']?"""
        + r"(?=$|[\s,;|])"
    )

    for line in text.splitlines():
        if simple.search(line) or structured.search(line):
            return True

    return False


def check_csv(root, rule, text, evidence, reserved):
    observed = evidence["observed"]

    rows = csv.reader(
        io.StringIO(text, newline=""),
        strict=True,
    )

    header = next(rows, [])

    observed["header"] = header

    require(
        header == ["id", "status", "evidence"],
        "expected_id_status_evidence",
    )

    seen = set()
    proofs = []

    observed["ids"] = []
    observed["proofs"] = proofs

    for row in rows:
        require(len(row) == 3, "malformed_csv_row")

        identifier, status, filename = row

        require(
            nonempty(identifier)
            and identifier not in seen,
            "duplicate_or_malformed_row",
        )

        seen.add(identifier)
        observed["ids"].append(identifier)

        require(status == "PASS", "unverified_row_status")

        require(
            filename.strip().casefold() not in BAD_PROOF_NAMES,
            "unverified_row_evidence",
        )

        require(
            filename.casefold() not in reserved,
            "evidence_must_be_separate",
        )

        record = {
            "id": identifier,
            "file": filename,
            "sha256": None,
            "matched": False,
        }
        proofs.append(record)

        proof_path = safe(root, filename)
        proof_raw = read(proof_path)

        record["sha256"] = digest(proof_raw)

        proof_text = read_text(proof_raw)
        matched = proof_matches(proof_text, identifier)

        record["matched"] = matched

        require(matched, "evidence_id_or_pass_missing")

    require(
        seen == set(rule["ids"]),
        "missing_or_extra_ids",
    )

    observed["proofs_sha256"] = object_digest(proofs)


def json_path_lookup(data, key):
    current = data

    for part in key.split("."):
        if isinstance(current, dict):
            require(part in current, "json_path_missing")
            current = current[part]

        elif isinstance(current, list):
            require(part.isdigit(), "invalid_json_array_index")

            index = int(part)

            require(index < len(current), "json_array_index_out_of_range")
            current = current[index]

        else:
            raise Invalid("json_path_not_traversable")

    return current


def check_file(root, rule, evidence, reserved):
    kind = rule["type"]
    name = rule["file"]
    observed = evidence["observed"]

    observed["file"] = name

    path = safe(root, name)

    observed["exists"] = path.exists()
    require(observed["exists"], "file_missing")

    before = path.stat()
    raw = read(path)
    after = path.stat()

    require(
        before.st_size == after.st_size
        and before.st_mtime_ns == after.st_mtime_ns,
        "file_changed_while_reading",
    )

    evidence["sha256"] = digest(raw)

    observed["bytes"] = len(raw)

    # Binary files can be checked for existence and freshness.
    # For text files, retain secret and TODO scanning.
    if kind in {"file_exists", "file_fresh"}:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = None

        if text is not None and "\x00" not in text:
            scan_text(text, require_content=False)

        if kind == "file_exists":
            observed["regular_file"] = True
            return

        now = utcnow().timestamp()
        age_seconds = now - after.st_mtime

        observed["mtime_ns"] = after.st_mtime_ns
        observed["mtime"] = stamp(
            datetime.fromtimestamp(
                after.st_mtime,
                tz=timezone.utc,
            )
        )

        # age_hours is deliberately excluded from freshness identity:
        # wall clock moves even when the file does not change.
        observed["age_hours"] = round(age_seconds / 3600.0, 8)
        observed["within_window"] = (
            0 <= age_seconds <= rule["hours"] * 3600.0
        )

        require(age_seconds >= 0, "file_mtime_in_future")
        require(observed["within_window"], "file_too_old")
        return

    text = read_text(raw)

    if kind == "file_contains":
        found = [part in text for part in rule["contains"]]

        observed["matches"] = found
        observed["matched_count"] = sum(found)

        for index, matched in enumerate(found, 1):
            require(matched, "missing_text_" + str(index))

    elif kind == "file_equals_json":
        data = decode(raw)
        expected = rule["equals"]

        observed["json_sha256"] = object_digest(data)
        observed["json_type"] = type(data).__name__

        if rule["subset"]:
            require(
                isinstance(data, dict),
                "expected_json_object",
            )

            observed["fields_match"] = {}

            for index, (key, value) in enumerate(expected.items(), 1):
                matched = key in data and same_json(data[key], value)

                observed["fields_match"][key] = matched

                require(
                    matched,
                    "wrong_json_field_" + str(index),
                )

        else:
            matched = same_json(data, expected)
            observed["equal"] = matched

            require(matched, "json_not_equal")

    elif kind == "ids_csv":
        check_csv(root, rule, text, evidence, reserved)

    elif kind == "json_path_equals":
        data = decode(raw)
        current = json_path_lookup(data, rule["key"])

        observed["key"] = rule["key"]
        observed["value_sha256"] = object_digest(current)
        observed["value_type"] = type(current).__name__
        observed["equal"] = same_json(current, rule["value"])

        require(
            observed["equal"],
            "json_path_value_mismatch",
        )

    else:
        raise Invalid("unsupported_file_check")


def output_hash(stdout, stderr):
    """
    Length-prefix both streams so the stream boundary is unambiguous.
    """
    sha = hashlib.sha256()

    for block in (stdout, stderr):
        sha.update(len(block).to_bytes(8, "big"))
        sha.update(block)

    return sha.hexdigest()


def command_output_evidence(evidence, stdout, stderr, exit_code):
    stdout = stdout or b""
    stderr = stderr or b""

    observed = evidence["observed"]

    observed["exit_code"] = exit_code
    observed["stdout_bytes"] = len(stdout)
    observed["stderr_bytes"] = len(stderr)
    observed["stdout_sha256"] = digest(stdout)
    observed["stderr_sha256"] = digest(stderr)

    evidence["sha256"] = output_hash(stdout, stderr)

    return stdout, stderr


def check_command(root, rule, evidence):
    observed = evidence["observed"]

    observed["exit_code"] = None
    observed["command_sha256"] = object_digest(rule["cmd"])

    try:
        result = subprocess.run(
            rule["cmd"],
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            timeout=rule["timeout"],
            check=False,
        )

    except subprocess.TimeoutExpired as exc:
        command_output_evidence(
            evidence,
            exc.stdout,
            exc.stderr,
            None,
        )

        observed["timed_out"] = True
        raise Invalid("command_timeout") from None

    stdout, stderr = command_output_evidence(
        evidence,
        result.stdout,
        result.stderr,
        result.returncode,
    )

    if rule["type"] == "cmd_contains":
        needle = rule["text"].encode("utf-8")

        # Do not accidentally match a substring crossing stdout/stderr.
        observed["contains"] = (
            needle in stdout or needle in stderr
        )

    # Exit code is mandatory for both cmd_exit0 and cmd_contains.
    require(result.returncode == 0, "command_nonzero_exit")

    if rule["type"] == "cmd_contains":
        require(
            observed["contains"],
            "command_text_missing",
        )


def check_http(rule, evidence):
    parts = urlsplit(rule["url"])
    observed = evidence["observed"]

    observed["status"] = None
    observed["url_sha256"] = digest(
        rule["url"].encode("utf-8")
    )

    connection_type = (
        http.client.HTTPSConnection
        if parts.scheme == "https"
        else http.client.HTTPConnection
    )

    connection = connection_type(
        parts.hostname,
        port=parts.port,
        timeout=rule["timeout"],
    )

    target = urlunsplit(
        (
            "",
            "",
            parts.path or "/",
            parts.query,
            "",
        )
    )

    try:
        connection.request(
            "GET",
            target,
            headers={
                "User-Agent": "gate2/2",
                "Accept": "*/*",
                "Connection": "close",
            },
        )

        response = connection.getresponse()

        observed["status"] = response.status

        # No implicit redirect following: evidence corresponds to this URL.
        body = response.read(MAX_HTTP_BYTES + 1)

        observed["body_bytes"] = len(body)
        observed["body_sha256"] = digest(body)
        observed["truncated"] = len(body) > MAX_HTTP_BYTES

        evidence["sha256"] = digest(body)

        require(
            not observed["truncated"],
            "http_response_too_large",
        )

        if rule["type"] == "http_contains":
            observed["contains"] = (
                rule["text"].encode("utf-8") in body
            )

        require(
            response.status == rule["status"],
            "http_status_mismatch",
        )

        if rule["type"] == "http_contains":
            require(
                observed["contains"],
                "http_text_missing",
            )

    finally:
        connection.close()


def exception_reason(exc):
    if isinstance(exc, Invalid):
        return str(exc)

    if isinstance(exc, FileNotFoundError):
        return "file_or_executable_missing"

    if isinstance(exc, PermissionError):
        return "permission_denied"

    if isinstance(exc, UnicodeDecodeError):
        return "invalid_utf8"

    if isinstance(exc, json.JSONDecodeError):
        return "invalid_json"

    if isinstance(exc, csv.Error):
        return "invalid_csv"

    if isinstance(exc, TimeoutError):
        return "operation_timeout"

    return type(exc).__name__


CHECK_EXCEPTIONS = (
    Invalid,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    OverflowError,
    RecursionError,
    csv.Error,
    subprocess.SubprocessError,
    http.client.HTTPException,
)


def execute_check(root, rule, reserved):
    evidence = new_evidence(rule)

    item = {
        "id": rule["id"],
        "result": "PASS",
        "evidence": evidence,
    }

    try:
        kind = rule["type"]

        if kind in FILE_TYPES:
            check_file(root, rule, evidence, reserved)

        elif kind in CMD_TYPES:
            check_command(root, rule, evidence)

        elif kind in HTTP_TYPES:
            check_http(rule, evidence)

        else:
            raise Invalid("unsupported_check_type")

    except CHECK_EXCEPTIONS as exc:
        reason = exception_reason(exc)

        item["result"] = "FAIL"
        item["reason"] = reason
        evidence["observed"]["error"] = reason

    # A failed read may have no content hash. Record an explicit
    # observation digest instead of leaving the evidence unverifiable.
    if evidence["sha256"] is None:
        evidence["sha256"] = object_digest(evidence["observed"])
        evidence["hash_kind"] = "observation"

    else:
        evidence["hash_kind"] = "content_or_output"

    evidence["at"] = stamp()

    return item


def reserved_names(contract):
    return RESERVED | {
        rule["file"].casefold()
        for rule in contract["checks"]
        if rule["type"] in FILE_TYPES
    }


def scan(root, contract, files_only=False):
    reserved = reserved_names(contract)
    results = []

    for rule in contract["checks"]:
        if files_only and rule["type"] not in FILE_TYPES:
            continue

        results.append(execute_check(root, rule, reserved))

    return results


def result_identity(result):
    """
    Ignore observation timestamps and continuously changing age values.

    Preserve result code, file hashes, proof hashes, matching outcomes,
    mtime, and freshness-window membership.
    """
    identity = copy.deepcopy(result)

    evidence = identity.get("evidence", {})
    evidence.pop("at", None)

    observed = evidence.get("observed", {})
    observed.pop("age_hours", None)

    return identity


def local_outputs_unchanged(root, contract, previous_checks):
    previous = {
        result["id"]: result
        for result in previous_checks
    }

    current = scan(root, contract, files_only=True)

    for result in current:
        old = previous.get(result["id"])

        if old is None:
            return False

        if not same_json(
            result_identity(result),
            result_identity(old),
        ):
            return False

    return True


def failures_for(checks):
    return {
        item["id"]: item.get("reason", "failed")
        for item in checks
        if item["result"] != "PASS"
    }


def initial_state(fingerprint):
    return {
        "version": VERSION,
        "contract": fingerprint,
        "blocked": False,
        "block_reason": None,
        "failure_streak": 0,
        "last_failure_ids": [],
        "needs_verify": True,
        "history": [],
        "unblocks": [],
        "latest": None,
    }


def initial_approvals(fingerprint):
    return {
        "version": VERSION,
        "contract": fingerprint,
        "approvals": [],
    }


def validate_state(state, fingerprint, contract):
    require(isinstance(state, dict), "invalid_checkpoint")

    require(
        state.get("version") == VERSION
        and state.get("contract") == fingerprint,
        "checkpoint_mismatch",
    )

    require(
        isinstance(state.get("blocked"), bool)
        and isinstance(state.get("needs_verify"), bool),
        "invalid_checkpoint_flags",
    )

    require(
        isinstance(state.get("failure_streak"), int)
        and not isinstance(state["failure_streak"], bool)
        and state["failure_streak"] >= 0,
        "invalid_failure_streak",
    )

    require(
        isinstance(state.get("last_failure_ids"), list)
        and all(valid_id(x) for x in state["last_failure_ids"]),
        "invalid_failure_ids",
    )

    require(
        isinstance(state.get("history"), list)
        and isinstance(state.get("unblocks"), list),
        "invalid_checkpoint_history",
    )

    known = {rule["id"] for rule in contract["checks"]}

    require(
        set(state["last_failure_ids"]) <= known,
        "checkpoint_unknown_check",
    )

    latest = state.get("latest")

    if latest is not None:
        require(
            isinstance(latest, dict)
            and isinstance(latest.get("checks"), list)
            and isinstance(latest.get("failures"), dict),
            "invalid_latest_verification",
        )

        items = latest["checks"]

        require(
            len(items) == len(known)
            and all(isinstance(item, dict) for item in items)
            and {item.get("id") for item in items} == known,
            "invalid_latest_checks",
        )

        for item in items:
            require(
                item.get("result") in {"PASS", "FAIL"}
                and isinstance(item.get("evidence"), dict),
                "invalid_check_result",
            )

        require(
            latest["failures"] == failures_for(items),
            "checkpoint_failures_mismatch",
        )

    else:
        require(
            not state["history"] and state["needs_verify"],
            "missing_latest_verification",
        )

    if state["blocked"]:
        require(
            latest is not None
            and bool(latest["failures"])
            and state["failure_streak"] >= 2,
            "invalid_blocked_state",
        )


def load_state(root, fingerprint, contract):
    state = load_json(root, "checkpoint.json")
    validate_state(state, fingerprint, contract)
    return state


def load_approvals(root, fingerprint):
    data = load_json(root, "approvals.json")

    require(
        isinstance(data, dict)
        and data.get("version") == VERSION
        and data.get("contract") == fingerprint
        and isinstance(data.get("approvals"), list),
        "approvals_mismatch",
    )

    for record in data["approvals"]:
        require(
            isinstance(record, dict)
            and valid_id(record.get("id"))
            and nonempty(record.get("by"))
            and nonempty(record.get("scope"))
            and nonempty(record.get("contract")),
            "invalid_approval_record",
        )

        approved_at = parse_time(record.get("at"))
        expires_at = parse_time(record.get("expires_at"))

        require(
            expires_at > approved_at,
            "invalid_approval_expiry",
        )

    return data


def human_status(contract, approvals, fingerprint, now=None):
    if now is None:
        now = utcnow()

    approved = []
    pending = []

    for item in contract["human"]:
        valid = []

        for record in approvals["approvals"]:
            if record["id"] != item["id"]:
                continue

            if record["contract"] != fingerprint:
                continue

            if record["scope"] != item["scope"]:
                continue

            issued_at = parse_time(record["at"])
            expires_at = parse_time(record["expires_at"])

            if issued_at <= now < expires_at:
                valid.append(record)

        if valid:
            latest = max(
                valid,
                key=lambda record: parse_time(record["at"]),
            )

            approved.append(
                {
                    "id": item["id"],
                    "scope": item["scope"],
                    "by": latest["by"],
                    "at": latest["at"],
                    "expires_at": latest["expires_at"],
                }
            )

        else:
            pending.append(dict(item))

    return approved, pending


def append_approval(
    root,
    contract,
    fingerprint,
    approvals,
    approval_id,
    approver,
    scope,
    ttl_hours=None,
    expires_at=None,
):
    require(valid_id(approval_id), "invalid_approval_id")
    require(nonempty(approver), "approver_required")
    require(nonempty(scope), "approval_scope_required")

    item = next(
        (
            entry
            for entry in contract["human"]
            if entry["id"] == approval_id
        ),
        None,
    )

    require(item is not None, "unknown_human_id")

    require(
        scope == item["scope"],
        "approval_scope_mismatch",
    )

    require(
        (ttl_hours is None) != (expires_at is None),
        "expected_ttl_or_expiry",
    )

    now = utcnow()

    if ttl_hours is not None:
        require(
            valid_number(ttl_hours) and ttl_hours > 0,
            "invalid_approval_ttl",
        )

        try:
            expiry = now + timedelta(hours=ttl_hours)
        except OverflowError:
            raise Invalid("approval_expiry_out_of_range") from None

    else:
        expiry = parse_time(expires_at)

    require(expiry > now, "approval_already_expired")

    record = {
        "id": approval_id,
        "by": approver.strip(),
        "scope": scope,
        "contract": fingerprint,
        "at": stamp(now),
        "expires_at": stamp(expiry),
    }

    approvals["approvals"].append(record)

    assert_contract_unchanged(root, fingerprint)
    save_json(root, "approvals.json", approvals)

    return record


def record_verification(state, checks):
    failures = failures_for(checks)
    failed_ids = sorted(failures)

    previous_ids = state["last_failure_ids"]

    same_failure_set = (
        bool(failed_ids)
        and bool(previous_ids)
        and failed_ids == previous_ids
    )

    if failed_ids:
        streak = state["failure_streak"] + 1
    else:
        streak = 0

    blocked = (
        bool(failed_ids)
        and (
            same_failure_set
            or streak >= 3
        )
    )

    if blocked and same_failure_set:
        block_reason = "same_failure_ids_twice"
    elif blocked:
        block_reason = "three_consecutive_failures"
    else:
        block_reason = None

    number = len(state["history"]) + 1
    at = stamp()

    latest = {
        "number": number,
        "at": at,
        "checks": checks,
        "failures": failures,
    }

    history_entry = {
        "number": number,
        "at": at,
        "checks": checks,
        "failures": failures,
        "failed_ids": failed_ids,
        "failure_streak": streak,
        "blocked": blocked,
        "block_reason": block_reason,
    }

    # Every actual verify is an attempt, including identical bytes/results.
    state["history"].append(history_entry)

    state["latest"] = latest
    state["last_failure_ids"] = failed_ids
    state["failure_streak"] = streak
    state["blocked"] = blocked
    state["block_reason"] = block_reason
    state["needs_verify"] = False


def unblock_state(state, reason, actor=None):
    require(state["blocked"], "task_is_not_blocked")
    require(nonempty(reason), "unblock_reason_required")

    if actor is not None:
        require(nonempty(actor), "invalid_unblock_actor")

    record = {
        "at": stamp(),
        "reason": reason.strip(),
        "by": actor.strip() if actor else None,
        "after_verification": len(state["history"]),
        "previous_failure_ids": list(state["last_failure_ids"]),
        "previous_failure_streak": state["failure_streak"],
        "previous_block_reason": state["block_reason"],
    }

    state["unblocks"].append(record)

    # Retain history, but start a new repair epoch.
    state["blocked"] = False
    state["block_reason"] = None
    state["failure_streak"] = 0
    state["last_failure_ids"] = []
    state["needs_verify"] = True

    return record


def write_verdict(root, contract, fingerprint, result):
    """Persist the machine verdict of a verify run (roundtable action 7).

    Written on every verify, PASS or FAIL, so a stale PASS can never
    survive a later failing verification.
    """
    verdict = {
        "task_id": contract.get("task_id") or root.name,
        "contract_hash": fingerprint,
        "verified_at": stamp(),
        "result": "PASS" if result["status"] == "CHECKS_PASS" else "FAIL",
        "status": result["status"],
        "task_type": contract.get("task_type"),
        "period_hours": contract.get("period_hours"),
    }
    save_json(root, "verdict.json", verdict)
    return verdict


def verdict_check(root, max_age_hours=None):
    """Check a fresh PASS verdict exists for the current contract.

    Returns (report, exit_code): 0 fresh PASS, 1 missing/stale/not PASS,
    2 malformed or contract-hash mismatch.
    """
    contract, fingerprint = load_contract(root)
    if max_age_hours is None:
        max_age_hours = contract.get("period_hours") or 24
    require(
        valid_number(max_age_hours) and max_age_hours > 0,
        "invalid_max_age_hours",
    )
    path = safe(root, "verdict.json")
    if not path.exists():
        return {"status": "VERDICT_MISSING", "task_id":
                contract.get("task_id") or root.name}, 1
    verdict = load_json(root, "verdict.json")
    require(isinstance(verdict, dict), "invalid_verdict")
    if verdict.get("contract_hash") != fingerprint:
        return {"status": "VERDICT_HASH_MISMATCH",
                "verdict": verdict}, 2
    verified_at = parse_time(verdict.get("verified_at"))
    require(verified_at is not None, "invalid_verdict_time")
    age_hours = (utcnow() - verified_at).total_seconds() / 3600
    fresh = 0 <= age_hours < max_age_hours
    report = {
        "status": "VERDICT_PASS" if (fresh and verdict.get("result") == "PASS")
                  else "VERDICT_STALE_OR_FAIL",
        "task_id": verdict.get("task_id"),
        "result": verdict.get("result"),
        "verified_at": verdict.get("verified_at"),
        "age_hours": round(age_hours, 4),
        "max_age_hours": max_age_hours,
        "fresh": fresh,
    }
    return report, 0 if report["status"] == "VERDICT_PASS" else 1


def build_result(
    contract,
    fingerprint,
    state,
    approvals,
    fresh,
    frozen=False,
):
    latest = state["latest"]

    checks = latest["checks"] if latest else []
    failures = latest["failures"] if latest else {}

    approved, pending = human_status(
        contract,
        approvals,
        fingerprint,
    )

    if state["blocked"]:
        status = "BLOCKED"
        fresh = False

    elif frozen:
        status = "FROZEN"
        fresh = False

    elif state["needs_verify"] or latest is None or not fresh:
        status = "NEEDS_VERIFY"
        fresh = False

    elif failures:
        status = "REPAIR"

    elif pending:
        status = "HUMAN_REQUIRED"

    else:
        status = "CHECKS_PASS"

    result = {
        "status": status,
        "contract": fingerprint,
        "goal": contract["goal"],
        "passed": [
            item["id"]
            for item in checks
            if item["result"] == "PASS"
        ],
        "total": len(contract["checks"]),
        "failures": failures,
        "versions": len(state["history"]),
        "failed_versions": state["failure_streak"],
        "failure_streak": state["failure_streak"],
        "blocked": state["blocked"],
        "block_reason": state["block_reason"],
        "unblock_count": len(state["unblocks"]),
        "human_count": len(contract["human"]),
        "human_approved": approved,
        "human_pending": pending,
        "fresh": fresh,
        "last_verified_at": latest["at"] if latest else None,
        "checks": checks,
    }

    return result, EXIT_CODES[status]


def initialize(root, contract, fingerprint):
    for filename in (
        "freeze.json",
        "checkpoint.json",
        "summary.json",
        "approvals.json",
    ):
        path = safe(root, filename)
        require(not path.exists(), "use_new_task_directory")

    # Validate existing output paths at initialization without requiring
    # outputs to exist already.
    for rule in contract["checks"]:
        if rule["type"] in FILE_TYPES:
            safe(root, rule["file"])

    state = initial_state(fingerprint)
    approvals = initial_approvals(fingerprint)

    require(
        digest(read(safe(root, "contract.json"))) == fingerprint,
        "contract_changed_during_init",
    )

    save_json(root, "freeze.json", {"contract": fingerprint})
    save_json(root, "checkpoint.json", state)
    save_json(root, "approvals.json", approvals)

    result, code = build_result(
        contract,
        fingerprint,
        state,
        approvals,
        fresh=False,
        frozen=True,
    )

    result["operation"] = "init"

    save_json(root, "summary.json", result)

    return result, code


def run_locked(
    root,
    mode,
    *,
    approval_id=None,
    approver=None,
    scope=None,
    ttl_hours=None,
    expires_at=None,
    reason=None,
    actor=None,
    max_age_hours=None,
):
    require(
        mode in {"init", "verify", "status", "approve", "unblock",
                 "verdict-check"},
        "unsupported_operation",
    )

    contract, fingerprint = load_contract(root)

    if mode == "verdict-check":
        return verdict_check(root, max_age_hours=max_age_hours)

    if mode == "init":
        return initialize(root, contract, fingerprint)

    assert_frozen(root, fingerprint)

    state = load_state(root, fingerprint, contract)
    approvals = load_approvals(root, fingerprint)

    # Critical invariant:
    # blocked verify/status must return before any file/cmd/http scan.
    if state["blocked"] and mode in {"verify", "status"}:
        result, code = build_result(
            contract,
            fingerprint,
            state,
            approvals,
            fresh=False,
        )

        result["operation"] = mode
        result["checks_executed"] = False
        if mode == "verify":
            # A blocked verify must overwrite any stale PASS verdict.
            result["verdict"] = write_verdict(
                root, contract, fingerprint, result)

        return result, code

    extra = {}

    if mode == "verify":
        checks = scan(root, contract)

        assert_contract_unchanged(root, fingerprint)

        # Recheck only local outputs. Never execute commands or HTTP
        # requests twice during one verification.
        stable = local_outputs_unchanged(
            root,
            contract,
            checks,
        )

        if not stable:
            # A command or another process may have modified a file
            # after its original check. Refresh local observations once
            # while retaining the one and only external observations.
            refreshed = {
                item["id"]: item
                for item in scan(root, contract, files_only=True)
            }

            checks = [
                refreshed.get(item["id"], item)
                for item in checks
            ]

            stable = local_outputs_unchanged(
                root,
                contract,
                checks,
            )

        record_verification(state, checks)

        if not stable:
            state["needs_verify"] = True
            extra["warning"] = "outputs_changed_during_validation"

        assert_contract_unchanged(root, fingerprint)

        # Persist BLOCKED and the failure history before returning.
        save_json(root, "checkpoint.json", state)

        fresh = stable
        extra["checks_executed"] = True

    elif mode == "unblock":
        record = unblock_state(state, reason, actor)

        assert_contract_unchanged(root, fingerprint)
        save_json(root, "checkpoint.json", state)

        fresh = False
        extra["unblock"] = record
        extra["checks_executed"] = False

    elif mode == "approve":
        approval = append_approval(
            root,
            contract,
            fingerprint,
            approvals,
            approval_id,
            approver,
            scope,
            ttl_hours=ttl_hours,
            expires_at=expires_at,
        )

        extra["approval"] = approval
        extra["checks_executed"] = False

        # Approval neither clears BLOCKED nor executes external checks.
        if (
            state["blocked"]
            or state["needs_verify"]
            or state["latest"] is None
        ):
            fresh = False

        else:
            fresh = local_outputs_unchanged(
                root,
                contract,
                state["latest"]["checks"],
            )

    else:
        # status: side-effect-free with respect to cmd/http.
        extra["checks_executed"] = False

        if state["needs_verify"] or state["latest"] is None:
            fresh = False
        else:
            fresh = local_outputs_unchanged(
                root,
                contract,
                state["latest"]["checks"],
            )

    assert_contract_unchanged(root, fingerprint)

    result, code = build_result(
        contract,
        fingerprint,
        state,
        approvals,
        fresh=fresh,
    )

    result["operation"] = mode
    result.update(extra)

    if mode in {"verify", "approve", "unblock"}:
        save_json(root, "summary.json", result)

    if mode == "verify":
        result["verdict"] = write_verdict(
            root, contract, fingerprint, result)

    return result, code


def run(task, mode, **kwargs):
    """
    Programmatic entry point.

    Returns:
        (result_dict, exit_code)

    Expected user/input/state errors are returned as INVALID.
    """
    try:
        root = Path(task).resolve(strict=True)

        require(root.is_dir(), "task_directory_required")

        with task_lock(root):
            return run_locked(root, mode, **kwargs)

    except (
        Invalid,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        OverflowError,
        RecursionError,
        RuntimeError,
        csv.Error,
    ) as exc:
        reason = (
            str(exc)
            if isinstance(exc, Invalid)
            else type(exc).__name__
        )

        return {
            "status": "INVALID",
            "reason": reason,
            "operation": mode,
        }, EXIT_CODES["INVALID"]


def build_parser():
    parser = argparse.ArgumentParser(
        prog="gate2.py",
        description="Unified frozen-contract acceptance gate v2",
    )

    subparsers = parser.add_subparsers(
        dest="mode",
        required=True,
    )

    for action in ("init", "verify", "status"):
        command = subparsers.add_parser(action)
        command.add_argument("task", type=Path)

    approve = subparsers.add_parser(
        "approve",
        help="Record a scoped, expiring human approval",
    )

    approve.add_argument("task", type=Path)
    approve.add_argument("--id", dest="approval_id", required=True)
    approve.add_argument(
        "--by",
        "--approver",
        dest="approver",
        required=True,
    )
    approve.add_argument("--scope", required=True)

    expiry = approve.add_mutually_exclusive_group(required=True)

    expiry.add_argument(
        "--ttl-hours",
        type=float,
        help="Approval lifetime in hours",
    )

    expiry.add_argument(
        "--expires-at",
        help="ISO-8601 expiry including timezone, or UTC Z suffix",
    )

    verdict = subparsers.add_parser(
        "verdict-check",
        help="Require a fresh PASS verdict.json for this contract",
    )
    verdict.add_argument("task", type=Path)
    verdict.add_argument("--max-age-hours", type=float, default=None)

    unblock = subparsers.add_parser(
        "unblock",
        help="Explicitly unblock a task and reset its failure streak",
    )

    unblock.add_argument("task", type=Path)
    unblock.add_argument("--reason", required=True)
    unblock.add_argument("--by", dest="actor")

    return parser


def main(argv=None):
    parser = build_parser()
    args = vars(parser.parse_args(argv))

    mode = args.pop("mode")
    task = args.pop("task")

    result, code = run(task, mode, **args)

    print(
        json.dumps(
            result,
            ensure_ascii=True,
            allow_nan=False,
        )
    )

    return code


if __name__ == "__main__":
    sys.exit(main())
