#!/usr/bin/env python3
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path


EVENT_TYPES = ("progress", "verify", "blocked", "human", "done", "note",
               "intent", "result", "reconcile")
ALL_TYPES = {"init", "metrics", *EVENT_TYPES}
# Push-rate caliber v1 (~/memory/project-goals.md, frozen 2026-12-31):
# numerator = pure-push messages, denominator = total user messages.
PUSH_REASONS = {
    "M1": "忘事实", "M2": "召回错", "E1": "中断无人续", "E2": "有条件未推进",
    "V1": "未验收", "V2": "误报完成", "N1": "未报异常", "D1": "依赖未说明",
    "H1": "需人输入", "U1": "未归因",
}
CALIBER = "v1"
CONTRACT = "CONTRACT.md"
LEDGER = "LEDGER.jsonl"


def reject_constant(value):
    raise ValueError(f"invalid JSON constant: {value}")


def decode_json(raw):
    return json.loads(raw, parse_constant=reject_constant)


def make_event(event_type, msg, data=None):
    return {
        "at": datetime.now(timezone.utc).isoformat(),
        "type": event_type,
        "msg": msg,
        "data": data,
    }


def encode_event(event):
    return (json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


@contextmanager
def locked_ledger(directory, exclusive=False, create=False):
    flags = os.O_RDWR if exclusive else os.O_RDONLY
    if create:
        flags |= os.O_CREAT
    fd = os.open(directory / LEDGER, flags, 0o644)
    with os.fdopen(fd, "r+b" if exclusive else "rb", buffering=0) as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield stream
        # Closing the descriptor releases the lock, including on exceptions.


def read_committed(stream):
    stream.seek(0)
    events = []
    end = 0
    for line_no, line in enumerate(stream, 1):
        if not line.endswith(b"\n"):
            break
        try:
            event = decode_json(line.decode("utf-8"))
        except (ValueError, UnicodeError) as exc:
            raise ValueError(f"{LEDGER}:{line_no}: invalid committed JSON") from exc
        if (
            not isinstance(event, dict)
            or not {"at", "type", "msg", "data"} <= event.keys()
            or not isinstance(event["at"], str)
            or not isinstance(event["msg"], str)
            or not isinstance(event["type"], str)
            or event["type"] not in ALL_TYPES
        ):
            raise ValueError(f"{LEDGER}:{line_no}: invalid event")
        if (line_no == 1) != (event["type"] == "init"):
            raise ValueError(f"{LEDGER}:{line_no}: init must occur exactly once, first")
        events.append(event)
        end += len(line)
    return events, end


def require_initialized(directory, events):
    if not events or not (directory / CONTRACT).is_file():
        raise ValueError(f"{directory}: not an initialized ledger")
    data = events[0]["data"]
    if not isinstance(data, dict) or not isinstance(data.get("goal"), str):
        raise ValueError("init event is missing its goal")


def write_at_commit_boundary(stream, end, event):
    payload = memoryview(encode_event(event))
    stream.seek(end)
    stream.truncate(end)
    while payload:
        written = stream.write(payload)
        if not written:
            raise OSError("could not write event")
        payload = payload[written:]
    os.fsync(stream.fileno())


def parse_iso(text):
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        raise ValueError(f"invalid ISO timestamp: {text!r}") from None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def init(directory, goal, due_at=None):
    if not goal.strip():
        raise ValueError("goal must not be empty")
    due_iso = parse_iso(due_at).isoformat() if due_at else None
    directory.mkdir(parents=True, exist_ok=True)
    contract = (
        "# 任务契约\n\n"
        f"## 目标\n\n{goal}\n\n"
        "## 验收判据\n\n- [ ] 待填写可验证的验收判据。\n\n"
        "## 关口\n\n"
        "1. 确认目标和验收判据。\n"
        "2. 重跑验证闸门，将结果记录为 verify 事件。\n"
        "3. 所有判据通过后，记录 done 事件。\n"
    )
    init_data = {"goal": goal}
    if due_iso:
        init_data["due_at"] = due_iso
    event = make_event("init", "初始化任务台账", init_data)
    contract_path = directory / CONTRACT
    with locked_ledger(directory, exclusive=True, create=True) as stream:
        events, _ = read_committed(stream)
        if events or contract_path.exists():
            raise FileExistsError(f"{directory}: ledger or contract already exists")
        with contract_path.open("x", encoding="utf-8", newline="\n") as out:
            out.write(contract)
            out.flush()
            os.fsync(out.fileno())
        write_at_commit_boundary(stream, 0, event)
    return {"goal": goal, "events": 1, "last_type": "init",
            "state": "in_progress", "due_at": due_iso}


def append_event(directory, event):
    with locked_ledger(directory, exclusive=True) as stream:
        events, end = read_committed(stream)
        require_initialized(directory, events)
        write_at_commit_boundary(stream, end, event)
        events.append(event)
        return events


def snapshot(directory):
    with locked_ledger(directory) as stream:
        events, _ = read_committed(stream)
        require_initialized(directory, events)
    return events


def derive_state(events):
    state = "in_progress"
    effective = events[0]

    for event in events:
        kind = event["type"]

        # Notes and telemetry are recorded but never change task state.
        if kind in ("note", "metrics"):
            continue

        data = event.get("data")
        failed_verify = (
            kind == "verify"
            and isinstance(data, dict)
            and data.get("result") == "FAIL"
        )

        # Preserve completion unless a later verification explicitly fails.
        if state == "done" and not failed_verify:
            continue

        effective = event
        state = {
            "human": "waiting_human",
            "blocked": "blocked",
            "done": "done",
        }.get(kind, "in_progress")

    return state, effective


def status(events):
    state, _ = derive_state(events)
    return {
        "goal": events[0]["data"]["goal"],
        "events": len(events),
        "last_type": events[-1]["type"],
        "state": state,
    }


def unmatched_intents(events):
    """Intents with no result and no reconcile verdict yet.

    An unmatched intent means a side effect may or may not have
    happened (crash between acting and recording). It must be
    reconciled against the external end state before any rerun;
    blindly redoing it can double-apply the effect.
    """
    open_intents = {}
    for event in events:
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        action_id = data.get("action_id")
        if not isinstance(action_id, str) or not action_id:
            continue
        if event["type"] == "intent":
            open_intents[action_id] = event
        elif event["type"] == "reconcile":
            open_intents.pop(action_id, None)
        elif event["type"] == "result" and data.get("outcome") in (
                "ok", "failed"):
            # outcome=unknown is not a determination: the intent stays
            # open until reconciled against the external end state.
            open_intents.pop(action_id, None)
    return list(open_intents.values())


def resume_check(events):
    current = status(events)
    uncertain = unmatched_intents(events)
    if uncertain and current["state"] not in ("blocked", "waiting_human"):
        return {
            **current,
            "decision": "UNCERTAIN_SIDE_EFFECT",
            "uncertain_actions": [
                {
                    "action_id": e["data"].get("action_id"),
                    "at": e["at"],
                    "msg": e["msg"],
                    "idempotency_key": e["data"].get("idempotency_key"),
                    "target": e["data"].get("target"),
                }
                for e in uncertain
            ],
            "next_steps": [
                "先核对外部终态（目标系统回读），判定副作用是否已发生；"
                "禁止在核对前重跑该动作。",
                "核对结论用 executor.py reconcile 记录 "
                "(happened/not_happened) 后再 resume-check。",
            ],
        }
    if current["state"] == "done":
        return {**current, "decision": "COMPLETE"}
    if current["state"] in ("waiting_human", "blocked"):
        _, effective = derive_state(events)
        decision = (
            "WAITING_HUMAN"
            if current["state"] == "waiting_human"
            else "BLOCKED"
        )
        return {**current, "decision": decision, "reason": effective["msg"]}
    progress = next(
        (event for event in reversed(events) if event["type"] == "progress"),
        None,
    )
    return {
        **current,
        "decision": "RESUME",
        "last_progress": (
            {key: progress[key] for key in ("at", "msg", "data")}
            if progress is not None else None
        ),
        "next_steps": [
            "阅读 CONTRACT.md，确认验收判据和关口。",
            "按当前工作区状态重跑验证闸门，并将结果记为 verify 事件。",
        ],
    }


def _nonneg_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def metrics_totals(events):
    """Sum incremental metrics events. Legacy events without reasons count as
    legacy_unclassified_push, never silently relabelled U1."""
    totals = {"push": 0, "tokens": 0, "metrics_events": 0, "mixed_review": 0,
              "legacy_unclassified_push": 0,
              "push_by_reason": {code: 0 for code in PUSH_REASONS}}
    for event in events:
        if event["type"] != "metrics":
            continue
        data = event["data"]
        if (not isinstance(data, dict) or not _nonneg_int(data.get("push"))
                or not _nonneg_int(data.get("tokens"))
                or not _nonneg_int(data.get("mixed", 0))):
            raise ValueError("invalid metrics event data")
        reasons = data.get("reasons", {})
        if not isinstance(reasons, dict) or any(
                code not in PUSH_REASONS or not _nonneg_int(count) or count == 0
                for code, count in reasons.items()):
            raise ValueError("invalid metrics reasons")
        classified = sum(reasons.values())
        if classified > data["push"]:
            raise ValueError("metrics reasons exceed push count")
        totals["push"] += data["push"]
        totals["tokens"] += data["tokens"]
        totals["mixed_review"] += data.get("mixed", 0)
        totals["legacy_unclassified_push"] += data["push"] - classified
        totals["metrics_events"] += 1
        for code, count in reasons.items():
            totals["push_by_reason"][code] += count
    classified = sum(totals["push_by_reason"].values())
    totals["classification_coverage"] = (
        classified / totals["push"] if totals["push"] else None)
    return totals


def parse_reasons(specs, push):
    reasons = {}
    for spec in specs or []:
        code, sep, count = spec.partition(":")
        if code not in PUSH_REASONS:
            raise ValueError(
                f"invalid push reason {code!r}; expected one of "
                + ",".join(PUSH_REASONS))
        if code in reasons:
            raise ValueError(f"duplicate push reason {code}")
        try:
            n = int(count) if sep else push
        except ValueError:
            raise ValueError(f"invalid reason count in {spec!r}") from None
        if n <= 0:
            raise ValueError(f"reason count must be positive in {spec!r}")
        reasons[code] = n
    if push == 0 and reasons:
        raise ValueError("--reason requires --push > 0")
    if push > 0 and sum(reasons.values()) != push:
        raise ValueError(
            "push>0 requires --reason CODE[:COUNT] entries summing to --push "
            f"({sum(reasons.values())} != {push})")
    return reasons


def report(task_events, user_messages, as_of=None):
    """Push-rate v1 report over task ledgers.

    user_messages is the caliber-v1 denominator (total user messages in the
    window), supplied by the caller: summing per-task messages would miss
    non-task messages and double-count shared ones. Events after as_of are
    excluded (state replayed as of the cutoff). A due task counts as truly
    completed only when state is done AND the latest verify result is PASS;
    done without PASS is reported separately, not as completion.
    """
    cutoff = parse_iso(as_of) if as_of else datetime.now(timezone.utc)
    tasks = []
    for events in task_events:
        kept = [e for e in events if parse_iso(e["at"]) <= cutoff]
        if kept:
            tasks.append(kept)
    per_task = [metrics_totals(events) for events in tasks]
    push = sum(t["push"] for t in per_task)
    if user_messages < push:
        raise ValueError(
            f"user_messages ({user_messages}) < push_total ({push}): "
            "denominator/window mismatch")
    by_reason = {code: sum(t["push_by_reason"][code] for t in per_task)
                 for code in PUSH_REASONS}
    classified = sum(by_reason.values())
    due = due_done = due_on_time = due_unverified = due_unknown = 0
    for events in tasks:
        due_at = events[0]["data"].get("due_at")
        if not due_at:
            due_unknown += 1
            continue
        if parse_iso(due_at) > cutoff:
            continue
        due += 1
        state, effective = derive_state(events)
        verifies = [e for e in events if e["type"] == "verify"
                    and isinstance(e.get("data"), dict)
                    and e["data"].get("result") in ("PASS", "FAIL")]
        verified = bool(verifies) and verifies[-1]["data"]["result"] == "PASS"
        if state == "done" and verified:
            due_done += 1
            if parse_iso(effective["at"]) <= parse_iso(due_at):
                due_on_time += 1
        elif state == "done":
            due_unverified += 1
    n = len(tasks)
    pushed = sum(1 for t in per_task if t["push"] > 0)
    return {
        "caliber": CALIBER,
        "as_of": cutoff.isoformat(),
        "tasks": n,
        "user_messages": user_messages,
        "push_total": push,
        "push_rate": push / user_messages if user_messages else None,
        "one_per_user_messages": user_messages / push if push else None,
        "push_by_reason": by_reason,
        "reason_labels": PUSH_REASONS,
        "reason_share_of_classified": {
            code: (count / classified if classified else None)
            for code, count in by_reason.items()},
        "classification_coverage": classified / push if push else None,
        "unknown_share_of_classified": (
            by_reason["U1"] / classified if classified else None),
        "legacy_unclassified_push": sum(
            t["legacy_unclassified_push"] for t in per_task),
        "mixed_review": sum(t["mixed_review"] for t in per_task),
        # mixed must not become a hiding place for pure pushes: report its
        # share alongside the numerator (independent review, 2026-12-31).
        "mixed_share_of_push_plus_mixed": (
            sum(t["mixed_review"] for t in per_task)
            / (push + sum(t["mixed_review"] for t in per_task))
            if push + sum(t["mixed_review"] for t in per_task) else None),
        "tasks_without_metrics": sum(
            1 for t in per_task if t["metrics_events"] == 0),
        "tokens": sum(t["tokens"] for t in per_task),
        "metrics_events": sum(t["metrics_events"] for t in per_task),
        "anti_gaming": {
            "pushes_per_100_tasks": push / n * 100 if n else None,
            "pushed_tasks": pushed,
            "pushed_task_share": pushed / n if n else None,
            "due_tasks": due,
            "due_completed_verified": due_done,
            "due_completion_rate": due_done / due if due else None,
            "due_completed_on_time": due_on_time,
            "due_done_unverified": due_unverified,
            "due_unknown_tasks": due_unknown,
            "due_coverage": (n - due_unknown) / n if n else None,
        },
    }


def nonnegative_int(text):
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a nonnegative integer") from None
    if value < 0:
        raise argparse.ArgumentTypeError("expected a nonnegative integer")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description="Append and recover task ledger events.")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name):
        sub = commands.add_parser(name)
        sub.add_argument("directory", type=Path)
        return sub

    init_cmd = command("init")
    init_cmd.add_argument("--goal", required=True)
    init_cmd.add_argument("--due-at", help="ISO timestamp; enables due-completion metric")
    app = command("append")
    app.add_argument("--type", choices=EVENT_TYPES, required=True)
    app.add_argument("--msg", required=True)
    app.add_argument("--data", default="null")
    command("status")
    command("resume-check")
    metrics = command("metrics")
    metrics.add_argument("--push", type=nonnegative_int, required=True,
                         help="incremental pure-push count (caliber v1)")
    metrics.add_argument("--tokens", type=nonnegative_int, required=True)
    metrics.add_argument("--reason", action="append", default=[],
                         metavar="CODE[:COUNT]",
                         help="required when push>0; counts must sum to push; "
                              "codes: " + ",".join(PUSH_REASONS))
    metrics.add_argument("--mixed", type=nonnegative_int, default=0,
                         help="mixed messages pending review (not in numerator)")
    rep = commands.add_parser("report")
    rep.add_argument("directories", type=Path, nargs="+")
    rep.add_argument("--user-messages", type=nonnegative_int, required=True,
                     help="caliber-v1 denominator: total user messages in window")
    rep.add_argument("--as-of", help="ISO cutoff; later events excluded")
    args = parser.parse_args(argv)
    directory = getattr(args, "directory", None)

    try:
        if args.command == "init":
            result = init(directory, args.goal, args.due_at)
        elif args.command == "append":
            event = make_event(args.type, args.msg, decode_json(args.data))
            append_event(directory, event)
            result = event
        elif args.command == "status":
            result = status(snapshot(directory))
        elif args.command == "resume-check":
            result = resume_check(snapshot(directory))
        elif args.command == "report":
            resolved = [d.resolve() for d in args.directories]
            if len(set(resolved)) != len(resolved):
                raise ValueError("duplicate task directory in report")
            result = report([snapshot(d) for d in args.directories],
                            args.user_messages, args.as_of)
        else:
            reasons = parse_reasons(args.reason, args.push)
            event = make_event("metrics", "记录人工推动与 token 消耗（增量，口径v1）",
                               {"push": args.push, "tokens": args.tokens,
                                "reasons": reasons, "mixed": args.mixed,
                                "caliber": CALIBER, "incremental": True})
            result = metrics_totals(append_event(directory, event))
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 0
    except (OSError, ValueError, OverflowError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
