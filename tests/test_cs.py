"""Run cs outside the checkout with synthetic archives."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

from tests import test_chain_view
from tests.test_consensus import ConsultFixture, tree


class Shortcuts(ConsultFixture, unittest.TestCase):
    archived = test_chain_view.ChainView.archived

    def setUp(self):
        super().setUp()
        root = Path(self.env['XDG_STATE_HOME']) / 'agent-config/consensus'
        root.mkdir(parents=True)
        self.run_id = 'abcd1234'
        name = '20261228-1222-private-' + self.run_id
        self.archive = self.archived(name, versioned=True).rename(root / name)
        state = self.archive / 'state.json'
        state.write_text(json.dumps(dict(json.loads(state.read_text()), max_rounds=6, discovery_runs=1)))
        (self.archive / 'outcome.md').write_text('Saved outcome\n')
        (self.archive / 'transcript.md').write_text('Private discussion\x1b[2J\n')
        (self.archive / 'metrics.jsonl').write_text(json.dumps(
            dict(event='provider-call', elapsed_seconds=17, provider='codex', phase='review',
                 side='counterpart', error=None)))

    def cs(self, *args, code=0):
        before = tree(self.archive)
        result = subprocess.run([sys.executable, '-I', '-B', str(self.entry.parent / 'tools/cs.py'), *args],
                                env=self.env, cwd=self.home, text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertEqual(before, tree(self.archive))
        return result.stdout if not code else result.stderr

    def test_all_views(self):
        self.assertIn(self.run_id, self.cs())
        self.assertIn('Recent runs: 1 of 1', self.cs('5'))
        self.assertEqual(self.cs('show', self.run_id), 'Saved outcome\n')
        self.assertEqual(self.cs('chat', self.run_id), 'Private discussion\\x1b[2J\n')
        self.assertIn('17.0s', self.cs('time', self.run_id))
        self.assertIn('Review chain', self.cs('chain', self.run_id))
        self.assertIn('cs chain', self.cs('--help'))
        examples = self.cs('prompts')
        self.assertIn('cpa  Consensus plan with agy', examples)
        self.assertIn('ccf  Consensus respond with Codex', examples)
        self.assertEqual(len(examples.splitlines()), 9)

    def test_invalid_selection(self):
        for args in [('0',), ('51',), ('show',), ('chat', 'latest'), ('time', str(self.archive)),
                     ('chain', '../wrong'), ('prompts', 'extra'), ('review', self.run_id)]:
            self.cs(*args, code=2)
        self.assertIn('unknown run ID', self.cs('show', 'abcdefgh', code=1))
        (self.archive.parent / ('20260101-0000-other-' + self.run_id)).mkdir()
        for action in ('show', 'chat', 'chain', 'time'):
            self.assertIn('ambiguous', self.cs(action, self.run_id, code=1))

    def test_unavailable_and_legacy(self):
        outcome = self.archive / 'outcome.md'
        outcome.rename(self.home / 'elsewhere')
        self.assertIn('unavailable', self.cs('show', self.run_id, code=1))
        outcome.symlink_to(self.home / 'elsewhere')
        self.assertIn('unavailable', self.cs('show', self.run_id, code=1))
        state = self.archive / 'state.json'
        state.write_text(json.dumps(dict(mode='review', format=0)))
        self.assertIn('unsupported', self.cs('chat', self.run_id, code=1))
