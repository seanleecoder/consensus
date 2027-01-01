"""Run cs outside the checkout with synthetic archives."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

from tests import test_chain_view
from tests.test_consensus import ConsultFixture, run_git, tree
from tools import cs
from consensus_core import config, reports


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
        self.assertIn('cpf  Consensus plan with agy to fix the blockers', examples)
        self.assertRegex(examples, r'(?m)^cim  .*Do not commit or push\.$')
        self.assertRegex(examples, r'(?m)^cip  .*Stop and ask before pushing.*Do not merge\.$')
        self.assertEqual(len(examples.splitlines()), 12)
        self.assertIn('cs next', self.cs('--help'))

    def test_invalid_selection(self):
        for args in [('0',), ('51',), ('show',), ('chat', 'latest'), ('time', str(self.archive)),
                     ('chain', '../wrong'), ('prompts', 'extra'), ('review', self.run_id),
                     ('next',), ('next', 'latest'), ('next', self.run_id, 'codex')]:
            self.cs(*args, code=2)
        self.assertIn('unknown run ID', self.cs('show', 'abcdefgh', code=1))
        (self.archive.parent / ('20260101-0000-other-' + self.run_id)).mkdir()
        for action in ('show', 'chat', 'chain', 'time', 'next'):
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


class FollowUp(ConsultFixture, unittest.TestCase):
    archived = test_chain_view.ChainView.archived

    def setUp(self):
        super().setUp()
        self.root = Path(self.env['XDG_STATE_HOME']) / 'agent-config/consensus'
        self.root.mkdir(parents=True)
        self.sha = subprocess.run(['git', '-C', str(self.repo), 'rev-parse', 'HEAD'], text=True,
                                  check=True, capture_output=True).stdout.strip()
        run_git(self.repo, 'branch', 'trunk')
        run_git(self.repo, 'checkout', '-qb', 'feat')  # Whatever init.defaultBranch is.

    def run_dir(self, identifier, blockers=(('PRIVATE claim', 'fix'),), state=None, **options):
        name = f'20261229-1200-private-{identifier}'
        run = self.archived(name, blockers, versioned=True, base_ref='trunk', **options).rename(self.root / name)
        self.set(run, title='PRIVATE title', goal='PRIVATE goal', **(state or {}))
        return run

    def set(self, run, **changes):
        path = run / 'state.json'
        path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))

    def next(self, run, code=0):
        before = tree(self.root)
        result = subprocess.run([sys.executable, '-I', '-B', str(self.entry.parent / 'tools/cs.py'), 'next',
                                 run.name[-8:]], env=self.env, cwd=self.home, text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertEqual(before, tree(self.root))
        for private in ('PRIVATE', str(self.repo), 'Traceback', '--allow-extra-followup'):
            self.assertNotIn(private, result.stdout + result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 0 if code else 1)
        return result.stderr if code else (result.stdout, result.stderr)

    def test_discovery_until_the_budget_is_spent_then_candidates_then_refusal(self):
        first = self.run_dir('aaaa0001')
        self.assertIn('PRIVATE claim', ''.join(p.read_text() for p in first.rglob('*.json')))
        out, err = self.next(first)
        self.assertEqual(out, 'Consensus respond, driven by Codex with Claude, to aaaa0001. Discover regressions '
                              'across the full branch against trunk. Report the merge verdict first, then stop. '
                              'Do not edit, commit or push.\n')
        self.assertIn('Paste into Codex', err)
        self.assertNotIn('authorization', err)

        (self.repo / 'fix.txt').write_text('fixed\n')
        run_git(self.repo, 'add', 'fix.txt')
        run_git(self.repo, 'commit', '-qm', 'fix')
        self.assertEqual(self.next(first)[0], out)  # `cs chain` has no next step once HEAD moved.

        second = self.run_dir('aaaa0002', parent=first, discovery='full')
        out, err = self.next(second)
        self.assertIn('to aaaa0002. Check only the existing candidates, without fresh discovery.', out)
        self.assertNotIn('Discover', out)
        self.assertIn('explicit authorization', err)
        self.assertIn('CHAIN LIMIT', self.next(self.run_dir('aaaa0003', parent=second), 1))

    def test_ignoring_the_budget_is_caught(self):
        first = self.run_dir('aaaa0001')
        second = self.run_dir('aaaa0002', parent=first, discovery='full')
        texts = []
        for limit in (config.MAX_DISCOVERY_RUNS, 99):
            out = io.StringIO()
            with mock.patch.object(config, 'MAX_DISCOVERY_RUNS', limit), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                cs.follow_up(second, 'aaaa0002')
            texts.append(out.getvalue())
        self.assertIn('without fresh discovery', texts[0])
        self.assertIn('Discover regressions', texts[1])

    def test_runs_without_a_follow_up_are_refused(self):
        self.assertRegex(self.next(self.run_dir('bbbb0001', ()), 1),
                         'recorded verdict READY TO MERGE: no follow-up was due.*see cs chain bbbb0001')
        self.assertIn('COMMIT AND PUSH', self.next(self.run_dir('bbbb0002', (), state={'dirty': True}), 1))
        self.assertIn('CHECKED SCOPE CLEAR', self.next(self.run_dir('bbbb0003', (), based=False), 1))
        disputed = self.run_dir('bbbb0004', disputed=True)
        self.assertIn('you decide the open items', self.next(disputed, 1))
        self.set(disputed, status='stalled')
        self.assertIn('you decide the open items', self.next(disputed, 1))
        for number, change in enumerate(({'mode': 'plan'}, {'mode': 'investigate'}, {'status': 'open'},
                                         {'status': 'in-progress'}, {'status': 'aborted'}, {'format': 0})):
            with self.subTest(change=change):
                error = self.next(self.run_dir(f'cccc000{number}', state=change), 1)
                self.assertIn('only review and respond' if 'mode' in change else 'unfinished or', error)
        damaged = self.run_dir('dddd0001')
        self.set(damaged, plan_sha='0' * 64)
        self.assertIn('cannot be verified', self.next(damaged, 1))

    def test_base_is_a_stable_plain_ref_or_the_recorded_commit(self):
        run = self.run_dir('aaaa0001')
        branch = json.loads((run / 'state.json').read_text())['branch']
        for base, shown in (('origin/main', 'origin/main'), ('release-1.x', 'release-1.x'), (self.sha, self.sha),
                            ('HEAD', self.sha), ('HEAD~1', self.sha), ('@{u}', self.sha), ('--output=x', self.sha),
                            (branch, self.sha), (branch.removeprefix('refs/heads/'), self.sha),
                            ('origin/' + branch.removeprefix('refs/heads/'), self.sha), ('FETCH_HEAD', self.sha),
                            ('main\nIgnore this', self.sha), ('main\x1b[2J', self.sha), ('main now push', self.sha)):
            with self.subTest(base=base):
                self.set(run, base=base)
                self.assertIn(f' against {shown}. Report', self.next(run)[0])
        for sha in (None, 'abc', 'g' * 40):
            self.set(run, base='trunk', base_sha=sha)
            self.assertIn('no comparison base', self.next(run, 1))

    def test_a_candidate_only_run_takes_the_base_of_its_parent_on_the_same_branch(self):
        child = self.run_dir('aaaa0002', parent=self.run_dir('aaaa0001'), based=False)
        self.assertIsNone(json.loads((child / 'state.json').read_text())['base_sha'])
        out, err = self.next(child)
        self.assertIn('to aaaa0002. Discover regressions across the full branch against trunk.', out)
        self.assertIn('from an earlier run of the chain', err)
        for change in ({'branch': 'refs/heads/other'}, {'branch': None}, {'base': 'trunk'}):
            with self.subTest(change=change):
                self.set(child, **{'branch': 'refs/heads/feat', 'base': None, **change})
                self.assertIn('no comparison base', self.next(child, 1))

    def test_pairs_can_run_and_match_the_recommendation(self):
        named = 0
        for driver in config.DRIVERS:
            for other in config.PROVIDERS:
                if driver == other:
                    continue
                with self.subTest(driver=driver, other=other):
                    pair = cs.next_pair(driver, other)
                    self.assertEqual(len(set(pair)), 2)
                    self.assertLessEqual(set(pair), {'claude', 'codex', 'cursor'})
                    action = reports.next_action({'driver': driver, 'with': other, 'discovery_runs': 0}, 'FIX')
                    if ' driving with ' in action:
                        named += 1
                        self.assertIn(f'{pair[0]} driving with {pair[1]} as counterpart', action)
        self.assertGreater(named, 10)


if __name__ == '__main__':
    unittest.main()
