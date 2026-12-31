#!/usr/bin/env python3
"""Thin executor, minimal version (stage-1 trusted observability).

Problem: an external side effect may have happened while the ledger
never recorded it (crash between acting and writing). Blindly rerunning
can double-apply the effect. Protocol, on top of ledger.py events:

  begin      record intent BEFORE acting (action_id + idempotency key
             + target + summary). Duplicate open action_id is refused.
  finish     record result AFTER acting (ok/failed/unknown).
  reconcile  after an interruption, record the externally-checked
             verdict (happened/not_happened) for an unmatched intent.
  check      resume-check: unmatched intent -> UNCERTAIN_SIDE_EFFECT,
             rerun forbidden until reconciled.

Known limits (honest boundary): a crash before the intent is fsynced
leaves no trace (window is small but real); a crash after acting but
before finish is exactly the uncertain case this catches. The
idempotency key only helps if the target system honours it or the
reconcile step can look the effect up by it. This is discipline on the
managed path, not a security boundary (same machine, same privileges).
"""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ledger  # noqa: E402


def _open_intent(events, action_id):
    for event in ledger.unmatched_intents(events):
        if event["data"].get("action_id") == action_id:
            return event
    return None


def begin(directory, action_id, summary, idempotency_key=None, target=None):
    events = ledger.snapshot(directory)
    if _open_intent(events, action_id) is not None:
        raise ValueError(
            f"action_id {action_id!r} already has an open intent; "
            "finish or reconcile it before reusing the id")
    event = ledger.make_event("intent", summary, {
        "action_id": action_id,
        "idempotency_key": idempotency_key or action_id,
        "target": target,
    })
    ledger.append_event(directory, event)
    return {"recorded": "intent", "action_id": action_id,
            "idempotency_key": event["data"]["idempotency_key"]}


def finish(directory, action_id, outcome, detail=""):
    events = ledger.snapshot(directory)
    if _open_intent(events, action_id) is None:
        raise ValueError(
            f"no open intent for action_id {action_id!r}; "
            "refusing to record a result without a prior intent")
    event = ledger.make_event(
        "result", detail or f"action {action_id} finished: {outcome}",
        {"action_id": action_id, "outcome": outcome})
    ledger.append_event(directory, event)
    return {"recorded": "result", "action_id": action_id,
            "outcome": outcome}


def reconcile(directory, action_id, verdict, evidence):
    events = ledger.snapshot(directory)
    if _open_intent(events, action_id) is None:
        raise ValueError(
            f"no open intent for action_id {action_id!r}; "
            "nothing to reconcile")
    if not evidence.strip():
        raise ValueError("reconcile requires evidence of the external "
                         "end-state check")
    event = ledger.make_event(
        "reconcile",
        f"action {action_id} reconciled: side effect {verdict}",
        {"action_id": action_id, "verdict": verdict,
         "evidence": evidence})
    ledger.append_event(directory, event)
    return {"recorded": "reconcile", "action_id": action_id,
            "verdict": verdict}


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Thin executor: intent/result/reconcile on ledger.")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name):
        sub = commands.add_parser(name)
        sub.add_argument("directory", type=Path)
        return sub

    begin_cmd = command("begin")
    begin_cmd.add_argument("--action-id", required=True)
    begin_cmd.add_argument("--summary", required=True)
    begin_cmd.add_argument("--idempotency-key")
    begin_cmd.add_argument("--target")

    finish_cmd = command("finish")
    finish_cmd.add_argument("--action-id", required=True)
    finish_cmd.add_argument("--outcome", required=True,
                            choices=("ok", "failed", "unknown"))
    finish_cmd.add_argument("--detail", default="")

    reconcile_cmd = command("reconcile")
    reconcile_cmd.add_argument("--action-id", required=True)
    reconcile_cmd.add_argument("--verdict", required=True,
                               choices=("happened", "not_happened"))
    reconcile_cmd.add_argument("--evidence", required=True)

    command("check")
    args = parser.parse_args(argv)
    try:
        if args.command == "begin":
            result = begin(args.directory, args.action_id, args.summary,
                           args.idempotency_key, args.target)
        elif args.command == "finish":
            result = finish(args.directory, args.action_id,
                            args.outcome, args.detail)
        elif args.command == "reconcile":
            result = reconcile(args.directory, args.action_id,
                               args.verdict, args.evidence)
        else:
            result = ledger.resume_check(ledger.snapshot(args.directory))
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 3 if result.get("decision") == "UNCERTAIN_SIDE_EFFECT" else 0
    except (OSError, ValueError, OverflowError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
