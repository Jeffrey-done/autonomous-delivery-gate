#!/usr/bin/env python3
"""Pre-authorization guard for high-risk writes (SKILL §17.1 / §20.2).

Fail-closed check used by the single-writer entry points
(scripts/guarded_push.py and hooks/pre-push): the write proceeds only
when a standing approval record binds action / target / environment /
scope, names an approver, and is inside its validity window.
Missing, malformed, expired, not-yet-effective, wildcard ("*"),
revoked, or mismatched approvals are all denied. This guard never
reads or trusts any gate2 verdict: quality verdicts do not grant
authorization.

Every decision appends one desensitized JSON line to the ledger
(approver / time / action summary / decision; never secrets or raw
commands), rotated at 8MB x 4 generations. If the ledger cannot be
written, an ALLOW is downgraded to DENY (no audit, no pass).

Approval record JSON: {"approvals": [{action, target, environment,
scope, approved_by, approved_at, expires_at, revoked?}, ...]},
timestamps ISO-8601 with timezone. Revoke by setting "revoked": true
or deleting the approval file.
Exit codes: 0 = allow; 3 = deny; 2 = malformed input or audit
write failure (also deny).

Boundary, stated plainly: when the agent and the guard run as the
same OS user, this is default-deny discipline plus a local audit
trail (stops mistakes, makes tampering visible), NOT access control
against that same identity. approved_by is an identity claim, not
authentication, and the ledger is not tamper-proof evidence. Real
isolation needs the guard/approvals outside agent-writable paths, a
separate OS user, and/or server-side branch protection with a
separate write identity (SKILL §20.2).
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

BOUND_FIELDS = ("action", "target", "environment", "scope")
LEDGER_MAX_BYTES = 8_000_000  # 8MB x 4 代 ≈ 30+ 天判定历史（timer 每分钟一条）


def parse_time(value):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None  # 无时区时间视为畸形，fail-closed
    return dt.astimezone(timezone.utc)


def evaluate(request, approvals, now):
    """返回 (allowed: bool, reasons: list[str], matched_record|None)。"""
    if not approvals:
        return False, ["no_approval"], None
    reasons = []
    for rec in approvals:
        if not isinstance(rec, dict):
            reasons.append("malformed_record")
            continue
        rec_reasons = []
        if "revoked" in rec and rec.get("revoked") is not False:
            # 严格类型：只有布尔 false 表示未撤销，其余值（true/"true"/1/null）一律拒绝
            rec_reasons.append("approval_revoked")
        for field in BOUND_FIELDS:
            value = rec.get(field)
            if not isinstance(value, str) or not value.strip():
                rec_reasons.append(f"missing_{field}")
            elif value.strip() == "*":
                rec_reasons.append(f"wildcard_{field}_rejected")
            elif value != request[field]:
                rec_reasons.append(f"{field}_mismatch")
        approver = rec.get("approved_by")
        if not isinstance(approver, str) or not approver.strip():
            rec_reasons.append("missing_approved_by")
        approved_at = parse_time(rec.get("approved_at"))
        expires_at = parse_time(rec.get("expires_at"))
        if approved_at is None:
            rec_reasons.append("malformed_approved_at")
        elif approved_at > now:
            rec_reasons.append("approval_not_yet_effective")
        if expires_at is None:
            rec_reasons.append("malformed_expires_at")
        elif expires_at <= now:
            rec_reasons.append("approval_expired")
        if approved_at is not None and expires_at is not None and approved_at >= expires_at:
            rec_reasons.append("malformed_validity_window")
        if not rec_reasons:
            return True, ["bound_approval_valid"], rec
        reasons.extend(rec_reasons)
    seen = []
    for r in reasons:
        if r not in seen:
            seen.append(r)
    return False, seen, None


def append_ledger(path, result):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists() and p.stat().st_size > LEDGER_MAX_BYTES:
        for gen in (2, 1):
            src = Path(f"{p}.{gen}")
            if src.exists():
                os.replace(src, f"{p}.{gen + 1}")
        os.replace(p, str(p) + ".1")
    with open(p, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(result, ensure_ascii=False) + "\n")


def main(argv=None):
    p = argparse.ArgumentParser(description="§17.1 pre-authorization guard")
    for field in BOUND_FIELDS:
        p.add_argument(f"--{field}", required=True)
    p.add_argument("--approvals", required=True, help="批准记录 JSON 路径")
    p.add_argument("--ledger", help="脱敏判定台账 JSONL（追加）")
    p.add_argument("--now", help="判定时刻 ISO-8601（默认真实当前时间，测试可注入）")
    args = p.parse_args(argv)

    now = parse_time(args.now) if args.now else datetime.now(timezone.utc)
    if now is None:
        print(json.dumps({"decision": "DENY", "reasons": ["malformed_now"]}))
        return 2
    request = {f: getattr(args, f) for f in BOUND_FIELDS}

    approvals = []
    load_error = None
    try:
        raw = json.loads(Path(args.approvals).read_text(encoding="utf-8"))
        approvals = raw.get("approvals") if isinstance(raw, dict) else raw
        if not isinstance(approvals, list):
            load_error = "approvals_not_a_list"
            approvals = []
    except FileNotFoundError:
        load_error = "approval_file_missing"
    except (OSError, json.JSONDecodeError):
        load_error = "approval_file_unreadable"

    if load_error:
        allowed, reasons, matched = False, [load_error], None
    else:
        allowed, reasons, matched = evaluate(request, approvals, now)

    result = {
        "decision": "ALLOW" if allowed else "DENY",
        "reasons": reasons,
        "gate2_verdict_consulted": False,
        **request,
        "approved_by": matched["approved_by"] if matched else None,
        "checked_at": now.isoformat(),
    }
    if args.ledger:
        try:
            append_ledger(args.ledger, result)
        except OSError:
            if allowed:
                # 无审计不放行
                result["decision"] = "DENY"
                result["reasons"] = reasons + ["ledger_write_failed"]
                print(json.dumps(result, ensure_ascii=False))
                return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0 if allowed else 3


if __name__ == "__main__":
    sys.exit(main())
