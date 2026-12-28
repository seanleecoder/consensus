"""Private archive display using synthetic runs only."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools import dashboard
from consensus_core import readiness, replay

PRIVATE = 'private-sentinel'


class Dashboard(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.root = self.home / 'agent-config' / 'consensus'

    def fixture(self, n=1, **changes):
        path = self.root / f'20261228-{n:04}-{PRIVATE}-{n:08}'
        path.mkdir(parents=True)
        state = dict(mode='review', status='open', title=PRIVATE, driver='claude', rounds=1,
                     max_rounds=6, chain_depth=1, discovery_runs=1, **{'with': 'codex'})
        state.update(changes)
        state.setdefault('format', readiness.expected_format(state))
        (path / 'state.json').write_text(json.dumps(state))
        return path

    def snapshot(self):
        return {p: os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None
                for p in self.root.rglob('*')}

    def show(self, *args, code=0):
        before = self.snapshot()
        result = subprocess.run([sys.executable, '-I', '-B', dashboard.__file__, *args],
                                env={**os.environ, 'XDG_STATE_HOME': str(self.home)},
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertNotIn(PRIVATE, result.stdout + result.stderr)
        self.assertNotIn(str(self.home), result.stdout + result.stderr)
        if code != 2:
            self.assertEqual(result.stderr, '')
            self.assertLessEqual(max(map(len, result.stdout.splitlines())), 48)
        return result.stdout

    def test_missing_empty_populated_and_limits(self):
        self.assertIn('missing', self.show(code=1))
        self.assertFalse(self.root.exists())
        self.root.mkdir(parents=True)
        self.assertIn('Empty', self.show())
        for n in range(11):
            self.fixture(n)
        self.assertIn('10 of 11', self.show())
        self.assertIn('11 of 11', self.show('--limit', '50'))
        for value in ('0', '51', PRIVATE):
            self.show('--limit', value, code=2)

    def test_other_entries_are_counted_but_do_not_fail_a_complete_window(self):
        self.fixture()
        (self.root / PRIVATE).write_text(PRIVATE)
        (self.root / 'misc').mkdir()
        text = self.show()
        self.assertIn('Other entries skipped: 2', text)
        self.assertIn('1 of 1', text)

    def test_driver_switch_and_no_free_text(self):
        parent = self.fixture(status='stalled')
        child = self.fixture(2, mode='respond', previous=str(parent), chain_depth=2,
                             status='in-progress', driver='codex', **{'with': 'claude'})
        (child / 'failures.jsonl').write_text(json.dumps({'message': PRIVATE}))
        self.assertIn(PRIVATE, (parent / 'state.json').read_text())
        text = self.show()
        for label in ('* review  stalled', '* respond  in-progress', 'codex -> claude',
                      'claude -> codex', 'Chain depth 2  discoveries 1', 'Provider time: unknown'):
            self.assertIn(label, text)
        self.assertLess(text.index('00000002'), text.index('00000001'))
        self.assertFalse((parent / 'lock').exists())

    def test_collision_outside_window(self):
        old = self.fixture()
        old.rename(self.root / f'20261227-0001-{PRIVATE}-00000002')
        self.fixture(2)
        text = self.show('--limit', '1', code=1)
        self.assertIn('ambiguous ID', text)
        self.assertNotIn('00000002', text)

    def test_bad_states_do_not_hide_good_runs(self):
        self.fixture(format=0)
        (self.fixture(2) / 'state.json').write_text('{')
        self.fixture(3, status=PRIVATE, driver=[PRIVATE])
        with (self.fixture(4) / 'state.json').open('wb') as stream:
            stream.truncate(replay.LIMIT + 1)
        self.fixture(5, mode='investigate', rounds=999999, max_rounds=999999, status='no-consensus')
        text = self.show(code=1)
        self.assertIn('Unsupported format', text)
        self.assertIn('Incomplete entries: 4', text)
        self.assertIn('investigate  no-consensus', text)

    def test_symlinks(self):
        good = self.fixture()
        (good / 'metrics.jsonl').write_text(json.dumps(dict(event='provider-call', elapsed_seconds=25)))
        self.assertIn('25.0s', self.show())
        (self.root / '20261228-0002-test-00000002').symlink_to(good)
        link = self.fixture(3) / 'state.json'
        link.rename(self.home / 'original')
        link.symlink_to(good / 'state.json')
        (self.fixture(4) / 'metrics.jsonl').symlink_to(good / 'metrics.jsonl')
        text = self.show(code=1)
        self.assertEqual(text.count('Unreadable state'), 2)
        self.assertEqual(text.count('25.0s'), 1)
        self.assertIn('unknown', text)

    def test_telemetry(self):
        metrics = self.fixture() / 'metrics.jsonl'
        end = dict(event='provider-call', invocation_id='a', elapsed_seconds=4.5)
        metrics.write_text(json.dumps(end))
        self.assertIn('4.5s\n', self.show())
        for other in ['{', json.dumps(dict(event='provider-call-start', invocation_id='b')),
                      json.dumps(dict(end, invocation_id='b', elapsed_seconds=-1))]:
            metrics.write_text(json.dumps(end) + '\n' + other)
            self.assertIn('4.5s partial', self.show())
        metrics.write_text(json.dumps(end) + '\n' + json.dumps(dict(end, elapsed_seconds=6)))
        self.assertIn('unknown', self.show())

    def test_state_disappears_during_scan(self):
        state = self.fixture() / 'state.json'
        original = replay.read

        def moved(path):
            self.assertEqual(path, state)
            state.rename(self.home / 'moved')
            return original(path)

        with patch.object(replay, 'read', moved), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(dashboard.snapshot(self.root, 10), 1)
        self.assertIn('Unreadable state', output.getvalue())
