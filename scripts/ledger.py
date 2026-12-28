#!/usr/bin/env python3
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path


EVENT_TYPES = ("progress", "verify", "blocked", "human", "done", "note")
ALL_TYPES = {"init", "metrics", *EVENT_TYPES}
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


def init(directory, goal):
    if not goal.strip():
        raise ValueError("goal must not be empty")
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
    event = make_event("init", "初始化任务台账", {"goal": goal})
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
    return {"goal": goal, "events": 1, "last_type": "init", "state": "in_progress"}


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


def resume_check(events):
    current = status(events)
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


def metrics_totals(events):
    totals = {"push": 0, "tokens": 0, "metrics_events": 0}
    for event in events:
        if event["type"] == "metrics":
            totals["push"] += event["data"]["push"]
            totals["tokens"] += event["data"]["tokens"]
            totals["metrics_events"] += 1
    return totals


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

    command("init").add_argument("--goal", required=True)
    app = command("append")
    app.add_argument("--type", choices=EVENT_TYPES, required=True)
    app.add_argument("--msg", required=True)
    app.add_argument("--data", default="null")
    command("status")
    command("resume-check")
    metrics = command("metrics")
    metrics.add_argument("--push", type=nonnegative_int, required=True)
    metrics.add_argument("--tokens", type=nonnegative_int, required=True)
    args = parser.parse_args(argv)
    directory = args.directory

    try:
        if args.command == "init":
            result = init(directory, args.goal)
        elif args.command == "append":
            event = make_event(args.type, args.msg, decode_json(args.data))
            append_event(directory, event)
            result = event
        elif args.command == "status":
            result = status(snapshot(directory))
        elif args.command == "resume-check":
            result = resume_check(snapshot(directory))
        else:
            event = make_event("metrics", "记录人工推动与 token 消耗",
                               {"push": args.push, "tokens": args.tokens})
            result = metrics_totals(append_event(directory, event))
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 0
    except (OSError, ValueError, OverflowError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
