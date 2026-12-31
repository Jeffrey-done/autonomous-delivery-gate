#!/usr/bin/env python3
import argparse
import fcntl
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, build_opener


TIMEOUT = 10

# Pending five-class taxonomy (stage-1 trusted observability).
# NOT_DUE: first run window not reached. NO_SIGNAL: no success signal
# was ever designed. NOT_EXERCISED: criterion exists, never run.
# EXTERNAL_BLOCKED: dependency/device unavailable. OBSERVATION_GAP:
# it ran / state exists, but the observation was not collected locally.
# Pending is classified, never renamed away or forced to zero.
PENDING_CLASSES = (
    "NOT_DUE", "NO_SIGNAL", "NOT_EXERCISED",
    "EXTERNAL_BLOCKED", "OBSERVATION_GAP",
)
# OBSERVATION_GAP subtypes: execution unknown is not "it ran".
PENDING_SUBTYPES = (
    "EXECUTION_UNKNOWN", "RESULT_MISSING", "RESULT_EXPIRED",
    "RESULT_NOT_COLLECTED", "RESULT_NOT_CORRELATED",
)

# Dead-man switch: every completed run stamps this file; healthcheck
# calls --check-heartbeat so a silently dead watchdog is itself caught.
DEFAULT_HEARTBEAT = Path.home() / ".cache" / "watchdog-heartbeat.json"
DEFAULT_HEARTBEAT_MAX_AGE_HOURS = 26


def write_heartbeat(path, report):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, {
        "checked_at": report["checked_at"],
        "summary": report["summary"],
        "tasks": len(report["tasks"]),
    })


def check_heartbeat(path, max_age_hours=DEFAULT_HEARTBEAT_MAX_AGE_HOURS):
    """Return (report, exit_code): 0 fresh, 1 missing/stale/malformed."""
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        checked = datetime.fromisoformat(data["checked_at"])
        if checked.tzinfo is None:
            checked = checked.replace(tzinfo=timezone.utc)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"status": "FAIL", "detail": f"heartbeat unreadable: {exc}",
                "path": str(path)}, 1
    age = (datetime.now(timezone.utc) - checked).total_seconds() / 3600
    fresh = 0 <= age <= max_age_hours
    return {
        "status": "OK" if fresh else "FAIL",
        "detail": f"heartbeat age {age:.3f}h; limit {max_age_hours}h",
        "path": str(path),
        "checked_at": data["checked_at"],
        "age_hours": round(age, 4),
        "max_age_hours": max_age_hours,
    }, 0 if fresh else 1


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


HTTP = build_opener(NoRedirect())


def atomic_json(path, value):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(value, out, ensure_ascii=False, indent=2)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def argv_valid(argv):
    return (
        isinstance(argv, list)
        and bool(argv)
        and all(isinstance(arg, str) and "\0" not in arg for arg in argv)
        and bool(argv[0])
    )


def hours_valid(value, minimum):
    return (
        type(value) in (int, float)
        and math.isfinite(value)
        and minimum(value)
    )


def validate_registry(registry):
    if not isinstance(registry, dict) or not isinstance(registry.get("tasks"), list):
        raise ValueError("registry must contain a tasks array")
    seen = set()
    for task in registry["tasks"]:
        if not isinstance(task, dict):
            raise ValueError("each task must be an object")
        ident = task.get("id")
        if not isinstance(ident, str) or not ident or ident in seen:
            raise ValueError(f"invalid or duplicate task id: {ident!r}")
        seen.add(ident)

        def require(condition, message):
            if not condition:
                raise ValueError(f"{ident}: {message}")

        require(isinstance(task.get("title"), str), "title must be a string")
        require(hours_valid(task.get("period_hours"), lambda n: n > 0),
                "period_hours must be positive")
        limit = task.get("escalate_after")
        require(type(limit) is int and limit >= 1,
                "escalate_after must be a positive integer")
        require(task.get("marker_status") in ("measured", "pending"),
                "invalid marker_status")
        heal = task.get("self_heal", "none")
        require(
            heal in ("none", "retry_hint") or
            (isinstance(heal, dict) and heal.get("type") == "cmd"
             and argv_valid(heal.get("argv"))),
            "invalid self_heal",
        )
        if task["marker_status"] == "pending":
            require(task.get("pending_class") in PENDING_CLASSES,
                    "pending task must carry a valid pending_class "
                    "(one of %s)" % "/".join(PENDING_CLASSES))
            require(isinstance(task.get("pending_reason"), str)
                    and bool(task["pending_reason"].strip()),
                    "pending task must carry a pending_reason")
            require(task.get("pending_subtype") in (None,)
                    + PENDING_SUBTYPES,
                    "invalid pending_subtype")
            continue
        marker = task.get("marker")
        require(isinstance(marker, dict), "marker must be an object")
        kind = marker.get("type")
        require(kind in ("file_fresh", "cmd_exit0", "http_status", "file_contains"),
                "unknown marker type")
        if kind in ("file_fresh", "file_contains"):
            path = marker.get("path")
            require(isinstance(path, str) and bool(path) and "\0" not in path,
                    "invalid marker path")
        if kind == "file_fresh":
            require(hours_valid(marker.get("max_age_hours"), lambda n: n >= 0),
                    "max_age_hours must be nonnegative")
        elif kind == "file_contains":
            require(isinstance(marker.get("text"), str), "text must be a string")
        elif kind == "cmd_exit0":
            require(argv_valid(marker.get("argv")), "invalid marker argv")
        elif kind == "http_status":
            url = marker.get("url")
            expected = marker.get("expected_status")
            require(isinstance(url, str) and url.startswith(("http://", "https://")),
                    "url must be HTTP or HTTPS")
            require(type(expected) is int and 100 <= expected <= 599,
                    "invalid expected_status")
    return registry["tasks"]


def run_command(argv, base):
    try:
        result = subprocess.run(
            argv, cwd=base, shell=False, timeout=TIMEOUT,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return result.returncode == 0, f"exit code {result.returncode}"
    except subprocess.TimeoutExpired:
        return False, f"timed out after {TIMEOUT}s"
    except (OSError, ValueError) as exc:
        return False, str(exc)


def check_marker(marker, base):
    kind = marker["type"]
    try:
        if kind == "file_fresh":
            path = base / marker["path"]
            age = max(0.0, (time.time() - path.stat().st_mtime) / 3600)
            limit = marker["max_age_hours"]
            return ("OK" if age <= limit else "STALE",
                    f"mtime age {age:.3f}h; limit {limit}h")
        if kind == "file_contains":
            content = (base / marker["path"]).read_text(encoding="utf-8")
            if marker["text"] in content:
                return "OK", "text found"
            return "FAIL", "text not found"
        if kind == "cmd_exit0":
            ok, detail = run_command(marker["argv"], base)
            return ("OK" if ok else "FAIL"), detail
        if kind == "http_status":
            try:
                with HTTP.open(marker["url"], timeout=TIMEOUT) as response:
                    actual = response.status
            except HTTPError as exc:
                actual = exc.code
                exc.close()
            expected = marker["expected_status"]
            return ("OK" if actual == expected else "FAIL",
                    f"HTTP {actual}; expected {expected}")
    except (OSError, ValueError, URLError) as exc:
        return "FAIL", str(exc)
    raise ValueError(f"unknown marker type: {kind!r}")


def load_state(path, pending_counts=None):
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if pending_counts is not None:
            pending_counts.clear()
        return {}

    counts = raw.get("consecutive_failures") if isinstance(raw, dict) else None
    if not isinstance(counts, dict) or any(
        type(count) is not int or count < 0 for count in counts.values()
    ):
        raise ValueError("invalid state: expected nonnegative consecutive_failures")

    # Old state files do not contain pending_count.
    pending = raw.get("pending_count", {})
    if not isinstance(pending, dict) or any(
        type(count) is not int or count < 0 for count in pending.values()
    ):
        raise ValueError("invalid state: expected nonnegative pending_count")

    if pending_counts is not None:
        pending_counts.clear()
        pending_counts.update(pending)

    return counts


def run_watchdog(tasks, base, counts, pending_counts=None):
    checked_at = datetime.now(timezone.utc).isoformat()
    summary = dict(ok=0, stale=0, fail=0, pending=0, escalate=0)
    pending_by_class = {name: 0 for name in PENDING_CLASSES}
    results = []
    next_counts = {}
    next_pending_counts = {}

    if pending_counts is None:
        pending_counts = {}

    for task in tasks:
        ident = task["id"]
        count = counts.get(ident, 0)
        pending_count = 0
        attempted = False
        heal_result = None

        if task["marker_status"] == "pending":
            status = "PENDING"
            detail = "pending_class=%s; %s" % (
                task["pending_class"], task["pending_reason"])
            pending_by_class[task["pending_class"]] += 1
            pending_count = pending_counts.get(ident, 0) + 1
        else:
            # A marker, heal command, or recheck exception must not abort
            # the remaining tasks in this watchdog run.
            try:
                status, detail = check_marker(task["marker"], base)
                heal = task.get("self_heal", "none")
                if status != "OK" and isinstance(heal, dict):
                    attempted = True
                    before = {"status": status, "detail": detail}
                    command_ok, command_detail = run_command(heal["argv"], base)
                    status, detail = check_marker(task["marker"], base)
                    heal_result = {
                        "before": before,
                        "command_ok": command_ok,
                        "command_detail": command_detail,
                        "recheck_status": status,
                    }
                elif status != "OK" and heal == "retry_hint":
                    detail += "; retry the task manually and rerun the watchdog"
            except Exception as exc:
                status = "FAIL"
                detail = f"{type(exc).__name__}: {exc}"

            count = 0 if status == "OK" else count + 1

        if status == "PENDING":
            escalate = pending_count >= task["escalate_after"]
        else:
            escalate = (
                status in ("FAIL", "STALE")
                and count >= task["escalate_after"]
            )

        next_counts[ident] = count
        next_pending_counts[ident] = pending_count
        summary[status.lower()] += 1
        summary["escalate"] += int(escalate)
        results.append({
            "id": ident, "status": status, "detail": detail,
            "pending_class": task.get("pending_class")
            if status == "PENDING" else None,
            "consecutive_failures": count, "escalate": escalate,
            "heal_attempted": attempted, "heal_result": heal_result,
        })

    # Preserve the original three-value return contract.
    pending_counts.clear()
    pending_counts.update(next_pending_counts)

    # Dual denominators: never report only the flattering one.
    # due_executable excludes NOT_DUE; due_unobserved counts tasks that
    # are due (or overdue) yet have no valid observation this run.
    total = len(tasks)
    not_due = pending_by_class["NOT_DUE"]
    due_total = total - not_due
    due_unobserved = (summary["pending"] - not_due
                      + summary["stale"] + summary["fail"])
    summary["pending_by_class"] = pending_by_class
    summary["unclassified_pending"] = 0  # validation rejects unclassified
    summary["coverage"] = {
        "verified": summary["ok"],
        "total": total,
        "verified_over_total": [summary["ok"], total],
        "due_executable_total": due_total,
        "verified_over_due": [summary["ok"], due_total],
        # due_unobserved kept for compatibility; precisely it is
        # due-not-verified. Split: pending due (no observation),
        # stale (no current valid observation), fail (observed fail).
        "due_unobserved": due_unobserved,
        "due_not_verified": due_unobserved,
        "due_pending_no_observation": summary["pending"] - not_due,
        "due_stale": summary["stale"],
        "due_observed_fail": summary["fail"],
    }
    report = {"checked_at": checked_at, "tasks": results, "summary": summary}
    code = 2 if summary["escalate"] else int(bool(summary["fail"] or summary["stale"]))
    return report, next_counts, code


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check scheduled task markers.")
    parser.add_argument("registry", type=Path, nargs="?")
    parser.add_argument("--state", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--heartbeat", type=Path, default=DEFAULT_HEARTBEAT,
                        help="heartbeat file written after each run "
                             "(default ~/.cache/watchdog-heartbeat.json)")
    parser.add_argument("--no-heartbeat", action="store_true",
                        help="do not write the heartbeat file")
    parser.add_argument("--check-heartbeat", action="store_true",
                        help="only check heartbeat freshness; exit 1 if "
                             "missing or older than --max-age-hours")
    parser.add_argument("--max-age-hours", type=float,
                        default=DEFAULT_HEARTBEAT_MAX_AGE_HOURS)
    args = parser.parse_args(argv)

    if args.check_heartbeat:
        report, code = check_heartbeat(args.heartbeat, args.max_age_hours)
        print(json.dumps(report, ensure_ascii=False))
        return code
    if args.registry is None:
        parser.error("registry is required unless --check-heartbeat")

    try:
        registry = args.registry.resolve()
        state = args.state if args.state is not None else registry.with_name("state.json")
        paths = [registry, state.resolve()]
        if args.report is not None:
            paths.append(args.report.resolve())
        if len(set(paths)) != len(paths):
            raise ValueError("registry, state, and report must use distinct paths")

        # A separate, stable inode is required because atomic_json replaces
        # the state file. Do not unlink the lock file after releasing it.
        resolved_state = state.resolve()
        lock_path = resolved_state.with_name(resolved_state.name + ".lock")
        if lock_path.resolve() in paths:
            raise ValueError("lock path must differ from registry, state, and report")

        with lock_path.open("a+b") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("locked", file=sys.stderr)
                return 2

            tasks = validate_registry(json.loads(registry.read_text(encoding="utf-8")))
            pending_counts = {}
            counts = load_state(state, pending_counts)
            report, counts, code = run_watchdog(
                tasks, registry.parent, counts, pending_counts
            )

            atomic_json(state, {
                "consecutive_failures": counts,
                "pending_count": pending_counts,
            })
            if args.report is not None:
                atomic_json(args.report, report)
            if not args.no_heartbeat:
                write_heartbeat(args.heartbeat, report)
            print(json.dumps(report, ensure_ascii=False))
            return code
    except (OSError, ValueError, OverflowError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
