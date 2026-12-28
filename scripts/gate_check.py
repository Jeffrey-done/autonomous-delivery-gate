#!/usr/bin/env python3
"""交付闸门检查器：按契约 JSON 逐条验证，任一 FAIL 退出码 1。
契约格式: {"task": "...", "checks": [
  {"name": "...", "type": "file_exists", "path": "..."},
  {"name": "...", "type": "file_contains", "path": "...", "text": "..."},
  {"name": "...", "type": "cmd_exit0", "cmd": "..."},
  {"name": "...", "type": "cmd_contains", "cmd": "...", "text": "..."},
  {"name": "...", "type": "http_status", "url": "...", "status": 200},
  {"name": "...", "type": "json_path_equals", "path": "...", "key": "a.b", "value": ...}
]}"""
import json, pathlib, subprocess, sys, urllib.request

def run_check(c):
    t = c["type"]
    try:
        if t == "file_exists":
            return pathlib.Path(c["path"]).expanduser().exists(), c["path"]
        if t == "file_contains":
            txt = pathlib.Path(c["path"]).expanduser().read_text(errors="replace")
            return c["text"] in txt, f"{c['path']} contains {c['text']!r}"
        if t == "cmd_exit0":
            r = subprocess.run(c["cmd"], shell=True, capture_output=True, text=True, timeout=c.get("timeout", 120))
            return r.returncode == 0, f"exit={r.returncode} {r.stdout.strip()[:200]} {r.stderr.strip()[:200]}"
        if t == "cmd_contains":
            r = subprocess.run(c["cmd"], shell=True, capture_output=True, text=True, timeout=c.get("timeout", 120))
            return r.returncode == 0 and c["text"] in (r.stdout + r.stderr), f"exit={r.returncode} out={r.stdout.strip()[:200]}"
        if t == "http_status":
            req = urllib.request.Request(c["url"], headers={"User-Agent": "gate-check"})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    code = r.status
            except urllib.error.HTTPError as e:
                code = e.code
            return code == c.get("status", 200), f"http {code}"
        if t == "json_path_equals":
            data = json.loads(pathlib.Path(c["path"]).expanduser().read_text())
            cur = data
            for k in c["key"].split("."):
                cur = cur[k]
            return cur == c["value"], f"{c['key']}={cur!r}"
        return False, f"unknown type {t}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"

def main():
    contract = json.loads(pathlib.Path(sys.argv[1]).read_text())
    if not contract.get("checks"):
        print("FAIL  契约检查清单为空，不得报完成"); sys.exit(1)
    print(f"任务: {contract.get('task','(未命名)')}")
    fails = 0
    for c in contract["checks"]:
        ok, detail = run_check(c)
        print(f"{'PASS' if ok else 'FAIL'}  {c['name']}  [{detail}]")
        fails += 0 if ok else 1
    print(f"结果: {len(contract['checks'])-fails}/{len(contract['checks'])} 过闸" + ("" if fails == 0 else f"，{fails} 项未过，不得报完成"))
    sys.exit(1 if fails else 0)

if __name__ == "__main__":
    main()
