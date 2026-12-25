"""The Cursor CLI (cursor-agent) driving a consensus run."""
import os
from pathlib import Path
import unittest
from unittest import mock

from tests import test_consensus as fixtures

consult = fixtures.consult
from consensus_core import reports  # noqa: E402 (loaded by the fixture's consult.py)


class CursorDriver(fixtures.ConsultFixture, unittest.TestCase):
    def test_marker_and_explicit_counterpart(self):
        with mock.patch.dict(os.environ, {**self.env, 'CURSOR_CONVERSATION_ID': 'c'}, clear=True):
            self.assertEqual(consult.driver(), 'cursor')
        with mock.patch.dict(os.environ, {**self.env, 'CURSOR_CONVERSATION_ID': 'c', 'CLAUDECODE': '1'}, clear=True):
            self.assertIsNone(consult.driver())
        env = {**self.env, 'CURSOR_CONVERSATION_ID': 'c'}
        code, _, err = self.consult('new', '--mode', 'plan', '--title', 'T', env=env)
        self.assertEqual(code, 2)
        self.assertIn('a cursor driver needs an explicit --with', err)
        for mode in ('plan', 'investigate', 'respond'):
            with self.subTest(mode=mode):
                code, out, err = self.consult('new', '--with', 'claude', '--mode', mode, '--title', 'T', env=env)
                self.assertEqual(code, 0, err)
                self.assertEqual(self.state(Path(out.strip()))['driver'], 'cursor')

    def test_modes_that_need_its_own_review_are_refused(self):
        for args in (('--mode', 'review'), ('--mode', 'respond', '--discover', '--base', 'HEAD')):
            with self.subTest(args=args):
                code, _, err = self.consult('new', '--driver', 'cursor', '--with', 'claude', *args, '--title', 'T')
                self.assertEqual(code, 2)
                self.assertIn('cannot run its own code review', err)

    def test_plan_run_reaches_agreement(self):
        code, out, err = self.consult('new', '--driver', 'cursor', '--with', 'claude', '--mode', 'plan', '--title', 'T')
        self.assertEqual(code, 0, err)
        run = Path(out.strip())
        (run / 'plan.md').write_text('1. do a\n2. do b\n')
        self.script('claude', {'text': fixtures.verdict()})
        code, out, err = self.consult('review', str(run))
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.state(run)['status'], 'agreed')

    def test_next_step_never_names_cursor_as_counterpart(self):
        action = reports.next_action({'driver': 'cursor', 'with': 'codex', 'discovery_runs': 0}, 'FIX')
        self.assertIn('preferably from the other harness', action)
        self.assertNotIn('cursor', action)

    def test_grok_is_denied_cursor_login_and_records(self):
        rules = consult.grok.deny_rules(Path('/state'))
        home = str(Path.home().resolve())
        for relative in ('.config/cursor/auth*', '.cursor/chats/**', '.cursor/projects/**'):
            self.assertIn(f'Read({home}/{relative})', rules)


if __name__ == '__main__':
    unittest.main()
