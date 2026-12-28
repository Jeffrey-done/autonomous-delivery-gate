"""Local acceptance gate. Python 3.12+, stdlib only. No shell, networking or plugins."""
import argparse
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from datetime import datetime, timezone


class Invalid(ValueError):
    pass


def require(ok, why):
    if not ok:
        raise Invalid(why)


def unique(pairs):
    require(len(dict(pairs)) == len(pairs), 'duplicate_json_key')
    return dict(pairs)


def decode(raw):
    def bad(_):
        raise Invalid('invalid_number')
    return json.loads(raw.decode('utf-8-sig'), object_pairs_hook=unique, parse_constant=bad)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def safe(root, name):
    require(isinstance(name, str) and re.fullmatch(r'[\w-][\w.-]{0,95}', name)
            and not name.endswith('.') and not Path(name).is_reserved(), 'use_simple_local_filename')
    p = root / name
    require(not p.is_symlink() and not p.is_junction() and p.resolve().parent == root,
            'linked_path_refused')
    if p.exists():
        require(p.stat().st_nlink == 1 and p.is_file(), 'regular_file_required')
    return p


def read(p):
    require(p.stat().st_size <= 8_000_000, 'file_too_large')
    return p.read_bytes()


def save(p, obj):
    payload = (json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf8')
    require(len(payload) <= 8_000_000, 'archive_task_history')
    with tempfile.NamedTemporaryFile(dir=p.parent, delete=False, mode='wb') as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, p)


def clean_list(items):
    return (isinstance(items, list) and items and all(isinstance(x, str) and x.strip() for x in items)
            and len(set(items)) == len(items))


def validate(root, c):
    require(isinstance(c, dict) and set(c) == {'goal', 'checks', 'human'}, 'expected_goal_checks_human')
    require(isinstance(c['goal'], str) and c['goal'].strip(), 'missing_goal')
    require(c['human'] == [] or clean_list(c['human']), 'invalid_decisions')
    require(isinstance(c['checks'], list) and c['checks'], 'empty_checks')
    ids = set()
    names = set()
    for rule in c['checks']:
        require(isinstance(rule, dict), 'invalid_check')
        key = rule.get('id')
        require(isinstance(key, str) and re.fullmatch('[A-Za-z0-9_-]{1,48}', key) and key not in ids, 'invalid_or_duplicate_id')
        ids.add(key)
        name = rule.get('file')
        safe(root, name)
        require(name.casefold() not in {'contract.json', 'checkpoint.json', 'freeze.json', 'summary.json'} | names,
                'reserved_or_duplicate_output')
        names.add(name.casefold())
        fields = set(rule) - {'file', 'id'}
        if fields == {'contains'}:
            require(clean_list(rule['contains']), 'empty_text_criteria')
        elif fields == {'equals'}:
            require(isinstance(rule['equals'], dict) and rule['equals'], 'empty_json_criteria')
            json.dumps(rule['equals'], allow_nan=False)
        elif fields == {'ids'}:
            require(clean_list(rule['ids']), 'invalid_expected_ids')
        else:
            raise Invalid('unsupported_check')


def examine(rule, raw):
    text = raw.decode('utf-8-sig')
    require(text.strip() and '\x00' not in text, 'empty_or_binary')
    require(not re.search(r'-----BEGIN (?:[A-Z ]*?)PRIVATE KEY-----|\bBearer\s+[\w.-]{12,}|(?:password|api[_-]?key|access[_-]?token|密码)[\s"\x27]*[:=][\s"\x27]*[^\s"\x27,}]{6,}', text, re.I), 'redact_possible_secret')
    require(not re.search(r'(?im)(?:^|[:：=])\s*"?(?:TODO|TBD|待补充|待填写)(?:\s|$|["：:])', text), 'unfinished_placeholder')
    if 'contains' in rule:
        for i, s in enumerate(rule['contains']):
            require(s in text, f'missing_text_{i+1}')
    elif 'equals' in rule:
        obj = decode(raw)
        require(isinstance(obj, dict), 'expected_json_object')
        json.dumps(obj, allow_nan=False)
        for i, (key, value) in enumerate(rule['equals'].items()):
            require(key in obj and json.dumps(obj[key], sort_keys=True) == json.dumps(value, sort_keys=True), f'wrong_json_field_{i+1}')
    else:
        rows = csv.reader(io.StringIO(text, newline=''), strict=True)
        require(next(rows, []) == ['id', 'status', 'evidence'], 'expected_id_status_evidence')
        seen = set()
        proofs = []
        for row in rows:
            require(len(row) == 3 and row[0] not in seen, 'duplicate_or_malformed_row')
            require(row[1] == 'PASS' and row[2].strip().lower() not in {'', '-', 'none', 'n/a', 'todo', 'tbd', 'unknown', '待补充', '待填写'}, 'unverified_row')
            seen.add(row[0])
            proofs.append(row[2])
        require(seen == set(rule['ids']), 'missing_or_extra_ids')
        return proofs
    return []


def scan(root, c):
    results = []
    reserved = {'contract.json', 'summary.json', 'freeze.json', 'checkpoint.json'} | {r['file'].casefold() for r in c['checks']}
    cache = {}
    for rule in c['checks']:
        item = {'id': rule['id'], 'result': 'PASS'}
        try:
            raw = read(safe(root, rule['file']))
            item['sha256'] = digest(raw)
            proofs = examine(rule, raw)
            if proofs:
                fingerprints = []
                for name in proofs:
                    require(name.casefold() not in reserved, 'evidence_must_be_separate')
                    if name not in cache:
                        proof = read(safe(root, name))
                        require(proof.strip(), 'empty_evidence')
                        cache[name] = digest(proof)
                    fingerprints.append(cache[name])
                item['evidence_sha256'] = digest(''.join(fingerprints).encode('ascii'))
        except Invalid as exc:
            item['result'] = str(exc)
        except (OSError, ValueError, csv.Error, RecursionError) as exc:
            item['result'] = type(exc).__name__
        results.append(item)
    return results


def run(root, mode):
    root = Path(root).resolve(strict=True)
    raw = read(safe(root, 'contract.json'))
    c = decode(raw)
    validate(root, c)
    lock = safe(root, 'freeze.json')
    checkpoint = safe(root, 'checkpoint.json')
    summary = safe(root, 'summary.json')
    fp = digest(raw)
    if mode == 'init':
        require(not checkpoint.exists() and not summary.exists(), 'use_new_task_directory')
        with lock.open('x', encoding='utf8') as f:
            json.dump({'contract': fp}, f)
        return {'status': 'FROZEN', 'contract': fp}, 0
    require(decode(read(lock)) == {'contract': fp}, 'contract_changed_start_new_revision')
    old = decode(read(checkpoint)) if checkpoint.exists() else {'contract': fp, 'history': []}
    require(old['contract'] == fp and isinstance(old['history'], list), 'checkpoint_mismatch')
    checks = scan(root, c)
    passed = [i['id'] for i in checks if i['result'] == 'PASS']
    failures = {i['id']: i['result'] for i in checks if i['result'] != 'PASS'}
    history = old['history']
    if mode == 'verify':
        record = {'at': datetime.now(timezone.utc).isoformat(), 'checks': checks, 'failures': failures}
        if not history or history[-1]['checks'] != checks:
            history.append(record)
        state = {'contract': fp, 'history': history}
        save(checkpoint, state)
        require(decode(read(checkpoint)) == state, 'checkpoint_readback_failed')
    fresh = bool(history) and history[-1]['checks'] == checks
    streak = 0
    for previous in reversed(history):
        if not previous['failures']:
            break
        streak += 1
    if not fresh:
        status, code = 'NEEDS_VERIFY', 1
    elif failures:
        stuck = streak >= 3 or (streak >= 2 and history[-2]['failures'] == failures)
        status, code = ('BLOCKED', 2) if stuck else ('REPAIR', 1)
    elif c['human']:
        status, code = 'HUMAN_REQUIRED', 3
    else:
        status, code = 'CHECKS_PASS', 0
    result = {'status': status, 'contract': fp, 'passed': passed, 'total': len(checks),
              'failures': failures, 'versions': len(history), 'failed_versions': streak,
              'human_count': len(c['human']), 'fresh': fresh}
    snapshot = dict(result, checks=checks)
    if mode == 'verify':
        require(scan(root, c) == checks and digest(read(safe(root, 'contract.json'))) == fp,
                'outputs_changed_during_validation')
        save(summary, snapshot)
        require(decode(read(summary)) == snapshot, 'summary_readback_failed')
    elif fresh:
        try:
            summary_ok = decode(read(summary)) == snapshot
        except (ValueError, OSError, RecursionError):
            summary_ok = False
        if not summary_ok:
            result['status'] = 'REBUILD_SUMMARY'
            code = 1
    return result, code


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['init', 'verify', 'status'])
    parser.add_argument('task', type=Path)
    args = parser.parse_args()
    try:
        result, code = run(args.task, args.mode)
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        result, code = {'status': 'INVALID', 'reason': str(exc) if isinstance(exc, Invalid) else type(exc).__name__}, 2
    print(json.dumps(result, ensure_ascii=True))
    sys.exit(code)
