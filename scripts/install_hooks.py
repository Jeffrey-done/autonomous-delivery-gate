#!/usr/bin/env python3
"""Install the pre-push authorization guard into a repo's .git/hooks
and record its configuration in git config (authz.*).

Usage:
    python3 scripts/install_hooks.py --repo . \
        --target owner/name \
        --approvals <approvals.json> \
        --ledger <authz-ledger.jsonl>

Copies hooks/pre-push and scripts/authz_guard.py into .git/hooks
(installed copies, not symlinks: editing the working tree does not
change the guard that actually runs; reinstalling is deliberate).
"""
import argparse
import shutil
import stat
import subprocess
import sys
from pathlib import Path


def main(argv=None):
    p = argparse.ArgumentParser(description="install pre-push authz guard")
    p.add_argument("--repo", default=".")
    p.add_argument("--target", required=True, help="canonical repo id, e.g. owner/name")
    p.add_argument("--environment", default="local-machine")
    p.add_argument("--approvals", required=True)
    p.add_argument("--ledger", required=True)
    args = p.parse_args(argv)

    repo = Path(args.repo).resolve()
    git_dir = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--git-dir"],
        capture_output=True, text=True)
    if git_dir.returncode != 0:
        print("not a git repo:", repo, file=sys.stderr)
        return 2
    hooks_dir = (repo / git_dir.stdout.strip() / "hooks")
    hooks_dir.mkdir(parents=True, exist_ok=True)

    root = Path(__file__).resolve().parent.parent  # repo root (scripts/..)
    for src, name in [(root / "hooks" / "pre-push", "pre-push"),
                      (root / "scripts" / "authz_guard.py", "authz_guard.py")]:
        dst = hooks_dir / name
        shutil.copyfile(src, dst)
        dst.chmod(dst.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        print("installed", dst)

    for key, value in [("authz.target", args.target),
                       ("authz.environment", args.environment),
                       ("authz.approvals", str(Path(args.approvals).expanduser())),
                       ("authz.ledger", str(Path(args.ledger).expanduser()))]:
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
        print("config", key, "=", value)
    return 0


if __name__ == "__main__":
    sys.exit(main())
