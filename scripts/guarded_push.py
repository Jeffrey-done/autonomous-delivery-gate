#!/usr/bin/env python3
"""Single-writer integrator entry point for pushing to a protected repo
(SKILL §20.2).

Contributors and sub-agents produce patches, candidate branches, or
reports; only this entry point writes the mainline. Before pushing it
runs the pre-authorization guard (scripts/authz_guard.py) bound to:

    action      = "repo-push"
    target      = --target (canonical repo id, e.g. "owner/name")
    environment = --environment (default "local-machine")
    scope       = "commit:<HEAD sha>"   <-- content-bound: any change
                                           after approval invalidates it

DENY exits 3 with zero side effects (no push attempted). ALLOW pushes
and appends a result line to the same ledger, adjacent to the decision
line, so decision and outcome can be correlated. The pre-push hook
(hooks/pre-push) applies the same check to a plain `git push`, so the
guarded path is not the only guarded path -- but see the boundary note
in authz_guard.py: same-OS-user enforcement is discipline + audit
visibility, not permission isolation.
"""
import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import authz_guard  # noqa: E402


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True,
    )


def main(argv=None):
    p = argparse.ArgumentParser(description="guarded single-writer push")
    p.add_argument("--repo", default=".", help="local repo path")
    p.add_argument("--remote", default="origin")
    p.add_argument("--branch", default="HEAD",
                   help="refspec source to push (default HEAD)")
    p.add_argument("--target", required=True,
                   help="canonical repo id bound in the approval, e.g. owner/name")
    p.add_argument("--environment", default="local-machine")
    p.add_argument("--approvals", required=True, help="approval record JSON")
    p.add_argument("--ledger", required=True, help="decision ledger JSONL")
    p.add_argument("--dry-run", action="store_true",
                   help="check authorization only, do not push")
    args = p.parse_args(argv)

    head = git(args.repo, "rev-parse", "HEAD")
    if head.returncode != 0:
        print(json.dumps({"decision": "DENY", "reasons": ["no_head_commit"]}))
        return 3
    sha = head.stdout.strip()
    scope = f"commit:{sha}"

    # Reuse the guard CLI so decision + ledger semantics stay identical
    # to the hook path (one mechanism, two entry points).
    guard = Path(__file__).resolve().parent / "authz_guard.py"
    check = subprocess.run(
        [sys.executable, str(guard),
         "--action", "repo-push", "--target", args.target,
         "--environment", args.environment, "--scope", scope,
         "--approvals", args.approvals, "--ledger", args.ledger],
        capture_output=True, text=True,
    )
    print(check.stdout.strip())
    if check.returncode != 0:
        return 3  # DENY: zero side effects, push never attempted
    if args.dry_run:
        return 0

    push = git(args.repo, "push", args.remote, args.branch)
    result = {
        "event": "push_result",
        "target": args.target,
        "scope": scope,
        "exit_code": push.returncode,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        authz_guard.append_ledger(args.ledger, result)
    except OSError:
        pass  # push already happened; decision line is the audit anchor
    if push.returncode != 0:
        sys.stderr.write(push.stderr)
        return push.returncode
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
