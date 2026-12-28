import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class GateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.c = {'goal': '本地周报', 'human': [], 'checks': [
            {'id': 'report', 'file': '报告.md', 'contains': ['结论', '依据']},
            {'id': 'count', 'file': 'stats.json', 'equals': {'total': 2}},
            {'id': 'list', 'file': 'rows.csv', 'ids': ['A', 'B']}]}
        self.write('报告.md', '结论\n依据')
        self.write('stats.json', '{"total":2}')
        self.write('row1', 'real observation A')
        self.write('row2', 'real observation B')
        self.write('item1', 'independent observation A')
        self.write('item2', 'independent observation B')
        self.write('rows.csv', 'id,status,evidence\nA,PASS,row1\nB,PASS,row2\n')

    def write(self, name, text):
        (self.root / name).write_text(text, encoding='utf8')

    def check(self, mode, expected, code):
        p = subprocess.run([sys.executable, '-I', str(Path(__file__).with_name('gate.py')), mode, str(self.root)],
                           capture_output=True, timeout=10)
        self.assertEqual(p.returncode, code, (p.stdout, p.stderr))
        data = json.loads(p.stdout)
        self.assertEqual(data['status'], expected, data)
        return data

    def init(self, invalid=False):
        self.write('contract.json', json.dumps(self.c))
        self.check('init', 'INVALID' if invalid else 'FROZEN', 2 if invalid else 0)

    def test_lifecycle(self):
        self.init()
        self.check('status', 'NEEDS_VERIFY', 1)
        self.write('rows.csv', 'id,status,evidence\nA,PASS,record\n')
        d = self.check('verify', 'REPAIR', 1)
        self.assertEqual(d['failures'], {'list': 'missing_or_extra_ids'})
        self.assertEqual(self.check('verify', 'REPAIR', 1)['versions'], 1)
        self.write('rows.csv', 'id,status,evidence\nB,PASS,item2\nA,PASS,item1\n')
        self.check('status', 'NEEDS_VERIFY', 1)
        self.assertEqual(self.check('verify', 'CHECKS_PASS', 0)['versions'], 2)
        self.check('status', 'CHECKS_PASS', 0)
        self.write('报告.md', '结论\n新依据')
        self.check('status', 'NEEDS_VERIFY', 1)

    def test_stop(self):
        self.init()
        self.write('报告.md', '结论1')
        self.check('verify', 'REPAIR', 1)
        self.write('报告.md', '结论2')
        self.check('verify', 'BLOCKED', 2)

    def test_budget(self):
        self.init()
        self.write('报告.md', '依据')
        self.check('verify', 'REPAIR', 1)
        self.write('报告.md', '结论')
        self.check('verify', 'REPAIR', 1)
        self.write('报告.md', '')
        self.check('verify', 'BLOCKED', 2)

    def test_human(self):
        self.c['human'] = ['决定是否对外发布']
        self.init()
        self.check('verify', 'HUMAN_REQUIRED', 3)
        self.check('status', 'HUMAN_REQUIRED', 3)

    def test_freeze(self):
        self.init()
        self.c['checks'].pop()
        self.write('contract.json', json.dumps(self.c))
        self.check('verify', 'INVALID', 2)
        self.check('init', 'INVALID', 2)

    def test_bad_input(self):
        for name in ['../escape', 'checkpoint.json', 'CONTRACT.json', 'stats.json']:
            self.c['checks'][0]['file'] = name
            self.init(True)
        self.c['checks'] = []
        self.init(True)

    def test_disallow_empty_rule(self):
        self.c['checks'][0]['contains'] = ['']
        self.init(True)

    def test_duplicate_key(self):
        self.init()
        self.write('stats.json', '{"total":1,"total":2}')
        self.assertEqual(self.check('verify', 'REPAIR', 1)['failures']['count'], 'duplicate_json_key')

    def test_no_fake_pass(self):
        self.init()
        self.write('报告.md', '结论 依据\nTODO: pending')
        self.write('stats.json', '{"total":true}')
        self.write('rows.csv', 'id,status,evidence\nA,PASS,ok\nB,SKIP,blocked\n')
        self.assertEqual(len(self.check('verify', 'REPAIR', 1)['failures']), 3)

    def test_no_echo(self):
        self.init()
        self.write('报告.md', '结论 依据\nBearer ' + 'Z'*24)
        d = self.check('verify', 'REPAIR', 1)
        self.assertEqual(d['failures']['report'], 'redact_possible_secret')
        for name in ('checkpoint.json', 'summary.json'):
            self.assertNotIn('Z'*24, (self.root / name).read_text('utf8'))

    def test_rebuild(self):
        self.init()
        self.check('verify', 'CHECKS_PASS', 0)
        self.write('summary.json', 'not json')
        self.check('status', 'REBUILD_SUMMARY', 1)
        self.assertEqual(self.check('verify', 'CHECKS_PASS', 0)['versions'], 1)
        self.check('status', 'CHECKS_PASS', 0)

    def test_missing(self):
        self.c['checks'][0]['file'] = 'absent.txt'
        self.init()
        self.assertEqual(self.check('verify', 'REPAIR', 1)['failures']['report'], 'FileNotFoundError')

    def test_duplicate_ids(self):
        self.init()
        self.write('rows.csv', 'id,status,evidence\nA,PASS,row1\nA,PASS,row2\n')
        self.assertEqual(self.check('verify', 'REPAIR', 1)['failures']['list'], 'duplicate_or_malformed_row')

    def test_inline_placeholder(self):
        self.init()
        self.write('报告.md', '结论 依据\nsummary: TODO')
        self.check('verify', 'REPAIR', 1)

    def test_evidence_missing(self):
        self.init()
        self.write('rows.csv', 'id,status,evidence\nA,PASS,no-such-file.png\nB,PASS,row2\n')
        self.check('verify', 'REPAIR', 1)

    def test_evidence_placeholder(self):
        self.init()
        self.write('rows.csv', 'id,status,evidence\nA,PASS,TBD\nB,PASS,row2\n')
        self.check('verify', 'REPAIR', 1)

    def test_evidence_change(self):
        self.init()
        self.check('verify', 'CHECKS_PASS', 0)
        self.write('row2', 'new version B')
        self.check('status', 'NEEDS_VERIFY', 1)

    def test_evidence_empty(self):
        self.init()
        self.write('row1', '')
        self.check('verify', 'REPAIR', 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
