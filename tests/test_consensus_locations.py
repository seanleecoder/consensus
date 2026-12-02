"""Fresh finding locations: a model- or driver-written path must name an entry the review could
have seen. Real Git and fake harnesses; no provider network."""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests import test_consensus as fixtures
from tests import test_consensus_respond as respond_tests

consult = fixtures.consult
sources = consult.sources
registry_module = consult.registry
run_git = fixtures.run_git

# The agreed trigger for a lookup failure after an answer: an ignored build/ recreated without
# search permission makes the worktree check of a deleted build/config.mk fail with EACCES.
DENIED = "cannot check 'build/config.mk' in the repository: Permission denied"
BUILD = {'claim': 'missed', 'path': 'build/config.mk', 'line': '3', 'reason': 'r', 'evidence': 'e'}


def lookup_failures():
    """Each way a fresh-path lookup can fail after the provider answered."""
    return (('worktree EACCES', mock.patch.object(sources, 'in_worktree', side_effect=consult.Failed(DENIED))),
            ('reviewed commits', mock.patch.object(registry_module, 'reviewed_commits',
                                                   side_effect=consult.Failed('git merge-base failed'))))


def in_process(test, command, run, patch):
    """One consult command in this process, so that a lookup can be made to fail."""
    args = type('Args', (), {'run': str(run)})
    with patch, mock.patch.dict(os.environ, test.env, clear=True), mock.patch('sys.stdin', io.StringIO('')), \
            test.assertRaises(consult.Failed):
        command(args)


def commit_all(repo, message='c'):
    run_git(repo, 'add', '-A')
    run_git(repo, 'commit', '-qm', message)
    return consult.head(repo)


class Presence(unittest.TestCase):
    """sources.present and registry.reviewed_commits on real repositories."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.repo = fixtures.make_repo(self.home / 'repo', {'tracked.txt': 'x\n', 'gone.py': 'g\n',
                                                            'c:d': 'colon\n', 'f1.txt': 'one\n'})
        (self.repo / 'pkg').mkdir()
        (self.repo / 'pkg/mod.py').write_text('m\n')
        self.base = commit_all(self.repo, 'package')

    def present(self, path, commits=()):
        return sources.present(str(self.repo), path, list(commits))

    def test_worktree_index_and_commit_entries(self):
        (self.repo / 'untracked.txt').write_text('u\n')
        self.assertTrue(self.present('untracked.txt'))  # Worktree only.
        self.assertTrue(self.present('pkg'))  # A directory entry.
        self.assertTrue(self.present(''))  # An unlocated finding.
        (self.repo / 'staged.txt').write_text('s\n')
        run_git(self.repo, 'add', 'staged.txt')
        (self.repo / 'staged.txt').unlink()
        self.assertTrue(self.present('staged.txt'))  # Index only.
        run_git(self.repo, 'rm', '-q', 'gone.py')  # HEAD only: gone from index and worktree.
        self.assertFalse(self.present('gone.py'))
        self.assertTrue(self.present('gone.py', [self.base]))
        self.assertFalse(self.present('bot/labels.py', [self.base]))
        self.assertFalse(self.present('pkg/nope.py', [self.base]))
        self.assertFalse(self.present('tracked.txt/x', [self.base]))  # Below a file.

    def test_literal_names_and_index_directories(self):
        run_git(self.repo, 'rm', '-q', 'c:d', 'f1.txt')
        self.assertTrue(self.present('c:d', [self.base]))
        # Pathspecs are literal: f[1].txt would glob-match f1.txt.
        run_git(self.repo, 'reset', '-q', 'HEAD', '--', 'f1.txt')
        self.assertTrue(sources.in_index(str(self.repo), 'f1.txt'))
        self.assertFalse(sources.in_index(str(self.repo), 'f[1].txt'))
        self.assertFalse(sources.in_index(str(self.repo), 'f*'))
        self.assertFalse(self.present('f[1].txt', [self.base]))
        # Pathspec magic is literal too: ':(top)odd.txt' would otherwise name odd.txt instead.
        (self.repo / ':(top)odd.txt').write_text('o\n')
        run_git(self.repo, 'add', '--', ':(literal):(top)odd.txt')
        (self.repo / ':(top)odd.txt').unlink()
        self.assertTrue(sources.in_index(str(self.repo), ':(top)odd.txt'))
        # An indexed directory has descendants, never a prefix of a longer name.
        self.assertTrue(sources.in_index(str(self.repo), 'pkg'))
        self.assertFalse(sources.in_index(str(self.repo), 'pk'))

    def test_inherited_literal_pathspecs_do_not_hide_index_entries(self):
        (self.repo / 'g[1].txt').write_text('s\n')
        run_git(self.repo, 'add', '--', ':(literal)g[1].txt')
        (self.repo / 'g[1].txt').unlink()  # Index only.
        with mock.patch.dict(os.environ, {'GIT_LITERAL_PATHSPECS': '1'}):
            self.assertTrue(sources.in_index(str(self.repo), 'g[1].txt'))
            self.assertFalse(sources.in_index(str(self.repo), 'g[2].txt'))

    def test_symlinks_are_entries_never_traversed(self):
        outside = self.home / 'outside'
        outside.mkdir()
        (outside / 'x.py').write_text('x\n')
        os.symlink(outside, self.repo / 'link')
        os.symlink(outside / 'x.py', self.repo / 'filelink')
        self.assertTrue(self.present('link'))  # The symlink entry itself.
        self.assertTrue(self.present('filelink'))
        self.assertFalse(self.present('link/x.py', [self.base]))  # Never through a symlinked parent.
        self.assertFalse(sources.in_worktree(str(self.repo), 'link/x.py'))
        self.assertTrue(os.path.lexists(self.repo / 'link/x.py'))  # What lexists alone would accept.

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root ignores directory permissions')
    def test_filesystem_and_git_failures_are_not_absence(self):
        locked = self.repo / 'locked'
        locked.mkdir()
        (locked / 'inner.py').write_text('i\n')
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o755)
        with self.assertRaises(consult.Failed):
            sources.in_worktree(str(self.repo), 'locked/inner.py')
        with self.assertRaises(sources.LookupFailed):
            sources.fresh_location(str(self.repo), 'locked/inner.py', [], 'candidate 1')
        missing = 'f' * 40
        with self.assertRaisesRegex(consult.Failed, 'no longer in'):
            sources.in_commit(str(self.repo), missing, 'tracked.txt')
        with self.assertRaises(sources.LookupFailed):
            sources.fresh_location(str(self.repo), 'nowhere.py', [missing], 'candidate 1')
        with self.assertRaises(sources.FindingLocation):
            sources.fresh_location(str(self.repo), 'nowhere.py', [self.base], 'candidate 1')

    def test_reviewed_commits_cover_the_old_side(self):
        run_git(self.repo, 'switch', '-qc', 'feature')
        (self.repo / 'gone.py').unlink()
        (self.repo / 'pkg/mod.py').rename(self.repo / 'pkg/renamed.py')
        tip = commit_all(self.repo, 'delete and rename')
        run_git(self.repo, 'switch', '-q', 'master' if 'master' in self.branches() else 'main')
        (self.repo / 'tracked.txt').unlink()  # The base tip advances and loses a file the branch kept.
        advanced = commit_all(self.repo, 'advance base')
        run_git(self.repo, 'switch', '-q', 'feature')
        state = {'repo': str(self.repo), 'head': tip, 'base_sha': advanced}
        commits = registry_module.reviewed_commits(None, state)
        self.assertEqual(commits[:2], [tip, advanced])
        self.assertIn(self.base, commits)  # The merge base: the three-dot old side.
        for path in ('gone.py', 'pkg/mod.py', 'pkg/renamed.py', 'tracked.txt'):
            self.assertTrue(self.present(path, commits), path)
        self.assertFalse(self.present('gone.py', [tip]))
        self.assertEqual(registry_module.reviewed_commits(None, {'repo': str(self.repo), 'head': tip,
                                                                 'base_sha': None}), [tip])
        self.assertEqual(registry_module.reviewed_commits(None, {'repo': str(self.repo), 'head': None,
                                                                 'base_sha': None}), [])  # Unborn HEAD.
        with mock.patch.object(registry_module.discovery, 'manifest', return_value={'start': self.base}):
            self.assertIn(self.base, registry_module.reviewed_commits(
                'run', {'repo': str(self.repo), 'head': tip, 'base_sha': None}))

    def branches(self):
        return consult.git(str(self.repo), 'branch', '--format=%(refname:short)').decode().split()

    def test_unborn_repository_checks_worktree_and_index(self):
        repo = self.home / 'unborn'
        repo.mkdir()
        run_git(repo, 'init', '-q')
        (repo / 'new.py').write_text('n\n')
        self.assertTrue(sources.present(str(repo), 'new.py', []))
        self.assertFalse(sources.present(str(repo), 'old.py', []))


class InventoryLocations(fixtures.ConsultFixture, unittest.TestCase):
    """The saved live failure: a listing naming bot/labels.py, which does not exist."""
    queue, registry, review_run, collect, propose, review = (
        fixtures.Consult.queue, fixtures.Consult.registry, fixtures.Consult.review_run,
        fixtures.Consult.collect, fixtures.Consult.propose, fixtures.Consult.review)
    rejected = fixtures.REJECTED

    def candidate(self, claim, path):
        return {'claim': claim, 'path': path, 'line': '3', 'excerpt': claim}

    def test_a_missing_path_rejects_the_whole_listing_and_a_same_session_repair_registers_it(self):
        run = self.review_run()
        good, wrong = self.candidate('zero accepted', 'tracked.txt'), self.candidate('order lost', 'bot/labels.py')
        self.queue('codex', {'text': 'raw review', 'thread': 'c-1'}, {'text': fixtures.listing([good, wrong])})
        code, _, err = self.consult('findings', str(run))
        self.assertEqual(code, 1)
        self.assertIn("path 'bot/labels.py' names no entry", err)
        state = self.state(run)
        side = state['sides']['counterpart']
        self.assertEqual(side['phase'], 'raw-complete')
        self.assertEqual((side['inventory_attempts'], side['inventory_invalid']), (1, 1))
        self.assertEqual(self.registry(run), [])  # Neither candidate: no IDs used.
        saved = run / 'sources/counterpart-inventory-001.invalid.json'
        self.assertEqual(json.loads(saved.read_text())['candidates'][1]['path'], 'bot/labels.py')
        hint = side['retry_hint']  # Kept with its side, never the shared slot.
        self.assertNotIn('retry_hint', state)
        self.assertEqual((hint['phase'], hint['side'], hint['codes'], hint['session'], hint['attempt']),
                         ('inventory', 'counterpart', ['finding-location'], 'c-1', 1))
        source_sha = side['source_sha']
        self.queue('codex', {'text': fixtures.listing([good, {**wrong, 'path': 'tracked.txt'}])})
        code, _, err = self.consult('findings', str(run))
        self.assertEqual(code, 0, err)
        calls = self.calls('codex')
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[2]['argv'][:3], ['exec', 'resume', 'c-1'])
        self.assertNotIn(self.rejected, calls[1]['stdin'])
        self.assertIn(self.rejected + consult.config.RETRY_HINTS['finding-location'], calls[2]['stdin'])
        self.assertNotIn('bot/labels.py', calls[2]['stdin'])  # The rejected path is never sent back.
        self.assertIn('must name an existing file', calls[1]['stdin'])
        state = self.state(run)
        self.assertEqual(state['sides']['counterpart']['source_sha'], source_sha)
        self.assertEqual((run / 'sources/counterpart-review.md').read_text(), 'raw review')
        self.assertEqual([(c['id'], c['claim']) for c in self.registry(run)],
                         [('1', 'zero accepted'), ('2', 'order lost')])
        self.assertNotIn('retry_hint', state['sides']['counterpart'])
        self.assertEqual(state['sides']['counterpart']['inventory_invalid'], 0)

    def test_a_finding_about_a_missing_file_keeps_its_claim_without_a_path(self):
        run = self.review_run()
        missing = {'claim': 'tests/test_parser.py is missing; add parser coverage', 'path': '', 'line': '',
                   'excerpt': 'no parser tests'}
        self.queue('codex', {'text': 'raw review', 'thread': 'c-1'}, {'text': fixtures.listing([missing])})
        code, _, err = self.consult('findings', str(run))
        self.assertEqual(code, 0, err)
        self.assertIn('does not exist yet', self.calls('codex')[1]['stdin'])  # The listing prompt says how.
        self.assertEqual([(c['claim'], c['path'], c['line']) for c in self.registry(run)],
                         [(missing['claim'], '', '')])

    def test_each_side_keeps_its_own_listing_hint(self):
        # Both sides are rejected before either retries; the registry stays unchanged until both
        # retried prompts are seen (the driver's retry is rejected again, generically).
        run = self.review_run()
        wrong, good = self.candidate('order lost', 'bot/labels.py'), self.candidate('zero', 'tracked.txt')
        driver = consult.DEFAULT_WITH['codex']
        self.queue(driver, {'text': 'driver raw review', 'thread': 'd-1'}, {'text': fixtures.listing([wrong])},
                   {'text': fixtures.listing([{**good, 'line': 'three'}])})
        self.queue('codex', {'text': 'raw review', 'thread': 'c-1'}, {'text': fixtures.listing([wrong])},
                   {'text': fixtures.listing([good])})
        self.assertEqual(self.consult('findings', str(run), '--side', 'driver')[0], 1)
        self.assertEqual(self.consult('findings', str(run))[0], 1)
        sides = self.state(run)['sides']
        self.assertEqual((sides['driver']['retry_hint']['side'], sides['counterpart']['retry_hint']['side']),
                         ('driver', 'counterpart'))
        hinted = self.rejected + consult.config.RETRY_HINTS['finding-location']
        self.assertEqual(self.consult('findings', str(run), '--side', 'driver')[0], 1)
        self.assertIn(hinted, self.calls(driver)[-1]['stdin'])
        self.assertEqual(self.consult('findings', str(run))[0], 0)
        self.assertIn(hinted, self.calls('codex')[-1]['stdin'])

    def test_other_listing_rejections_are_generic_and_three_in_a_row_fail_the_run(self):
        run = self.review_run()
        wrong = self.candidate('order lost', 'bot/labels.py')
        malformed = {'claim': 'x', 'path': 'tracked.txt', 'line': 'three', 'excerpt': ''}
        outside = self.candidate('elsewhere', '/etc/passwd')
        self.queue('codex', {'text': 'raw review', 'thread': 'c-1'},
                   {'text': fixtures.listing([wrong, malformed])},  # Missing path before a malformed one.
                   {'text': 'x', 'exit': 1},  # A provider failure: not counted.
                   {'text': fixtures.listing([outside])},
                   {'text': fixtures.listing([wrong])})
        code, _, err = self.consult('findings', str(run))
        self.assertEqual(code, 1)
        self.assertIn("line 'three'", err)
        self.assertNotIn('retry_hint', self.state(run)['sides']['counterpart'])  # Not location-only.
        self.assertEqual(self.consult('findings', str(run))[0], 1)
        self.assertEqual(self.state(run)['sides']['counterpart']['inventory_invalid'], 1)
        code, _, err = self.consult('findings', str(run))
        self.assertIn('outside the repository', err)
        self.assertIn('findings may be retried', err)
        state = self.state(run)
        self.assertNotIn('retry_hint', state['sides']['counterpart'])
        self.assertEqual((state['status'], state['sides']['counterpart']['inventory_invalid']), ('open', 2))
        code, _, err = self.consult('findings', str(run))
        self.assertIn('That is 3 invalid listings in a row', err)
        state = self.state(run)
        self.assertEqual((state['status'], state['sides']['counterpart']['inventory_invalid']), ('failed', 3))
        # Attempts number returned listings only: the provider failure saved nothing.
        self.assertEqual(sorted(p.name for p in (run / 'sources').glob('*.invalid.json')),
                         [f'counterpart-inventory-00{n}.invalid.json' for n in (1, 2, 3)])

    def test_a_nul_in_a_path_is_a_malformed_listing(self):
        run = self.review_run()
        self.queue('codex', {'text': 'raw review', 'thread': 'c-1'},
                   {'text': fixtures.listing([self.candidate('nul', 'tracked\u0000.txt')])})
        code, _, err = self.consult('findings', str(run))
        self.assertEqual(code, 1)
        self.assertIn('NUL byte', err)
        self.assertNotIn('Traceback', err)
        self.assertEqual(self.state(run)['sides']['counterpart']['inventory_invalid'], 1)
        self.assertTrue((run / 'sources/counterpart-inventory-001.invalid.json').exists())
        self.assertEqual(self.registry(run), [])

    def test_a_lookup_failure_is_not_a_rejected_listing(self):
        run = self.review_run()
        wrong = self.candidate('order lost', 'bot/labels.py')
        self.queue('codex', {'text': 'raw review', 'thread': 'c-1'}, {'text': fixtures.listing([wrong])},
                   {'text': fixtures.listing([wrong])})
        self.assertEqual(self.consult('findings', str(run))[0], 1)  # One location-only rejection.
        hint = self.state(run)['sides']['counterpart']['retry_hint']
        args = type('Args', (), {'run': str(run), 'side': 'counterpart'})
        broken = mock.patch.object(sources, 'present', side_effect=consult.Failed('git ls-files failed'))
        with broken, mock.patch.dict(os.environ, self.env, clear=True), \
                self.assertRaisesRegex(sources.LookupFailed, 'cannot check path'):
            consult.cmd_findings(args)
        state = self.state(run)
        self.assertEqual(state['sides']['counterpart']['inventory_invalid'], 1)  # Not counted.
        self.assertEqual(state['sides']['counterpart']['retry_hint'], hint)  # Left as it was.
        self.assertFalse((run / 'sources/counterpart-inventory-002.invalid.json').exists())

    def test_a_lookup_failure_after_an_answer_uses_no_invalid_attempt(self):
        run = self.collect(theirs=['a'])
        self.propose(run, {'1': 'retain'})
        for _ in range(2):
            self.assertEqual(self.review(run, {})[0], 1)  # Two genuinely invalid answers (coverage).
        self.assertEqual(self.state(run)['invalid'], 2)
        for label, patch in lookup_failures():
            with self.subTest(label):
                self.queue('codex', fixtures.answer({'1': 'retain'}, additions=[BUILD]))
                in_process(self, consult.cmd_review, run, patch)
                state = self.state(run)
                self.assertEqual((state['status'], state['invalid'], state['rounds']), ('open', 2, 0))
                self.assertEqual(len(list((run / 'rounds').glob('*.invalid.json'))), 2)

    def test_the_hint_is_sent_only_on_its_bound_inputs(self):
        progress = {'source_sha': 's', 'inventory_attempts': 2}
        state = {'sides': {'counterpart': progress}, 'scope': 'scope',
                 'registry_sha': 'r', 'with': 'codex', 'thread': 'c-1'}
        hint = {'phase': 'inventory', 'side': 'counterpart', 'source_sha': 's', 'scope': 'scope',
                'registry_sha': 'r', 'session': 'c-1', 'attempt': 2, 'codes': ['finding-location']}

        def with_hint(value):
            return {**state, 'sides': {'counterpart': {**progress, 'retry_hint': value}}}
        note = consult.inventory_note
        self.assertIn(consult.config.RETRY_HINTS['finding-location'], note(with_hint(hint), 'counterpart'))
        for key, value in (('side', 'driver'), ('source_sha', 'other'), ('scope', 'other'), ('registry_sha', 'other'),
                           ('session', 'c-2'), ('attempt', 1), ('phase', 'review')):
            with self.subTest(key=key):
                self.assertEqual(note(with_hint({**hint, key: value}), 'counterpart'), '')
        self.assertEqual(note(state, 'counterpart'), '')
        self.assertEqual(note({**state, 'retry_hint': hint}, 'counterpart'), '')  # The shared slot is never read.

    def test_review_additions_and_registrations_need_an_existing_path(self):
        run = self.collect(theirs=['a'])
        self.propose(run, {'1': 'retain'})
        wrong = {'claim': 'missed', 'path': 'bot/labels.py', 'line': '3', 'reason': 'r', 'evidence': 'e'}
        code, _, err = self.review(run, {'1': 'retain'}, additions=[wrong])
        self.assertEqual(code, 1)
        self.assertIn('names no entry', err)
        self.assertEqual(self.state(run)['retry_hint']['codes'], ['finding-location'])
        self.assertEqual(len(self.registry(run)), 1)
        # Mixed with an item problem, in either validator order: generic, item codes then additions.
        code, _, err = self.review(run, {}, additions=[wrong])
        self.assertEqual(code, 1)
        self.assertEqual(self.state(run)['retry_hint']['codes'], ['coverage', 'additions'])
        registered = {'claim': 'r', 'path': 'nowhere.py', 'line': '', 'reason': 'r'}
        code, _, err = self.consult('register', str(run), stdin=json.dumps([registered]))
        self.assertEqual(code, 1)
        self.assertIn('names no entry', err)
        self.assertEqual(len(self.registry(run)), 1)
        malformed = {**wrong, 'path': []}
        self.review(run, {'1': 'retain'}, additions=[wrong, malformed])
        self.assertNotIn('finding-location', self.state(run)['retry_hint']['codes'])


class RespondLocations(fixtures.ConsultFixture, unittest.TestCase):
    """Respond: a new finding is checked; supplied and source-bound findings keep their anchors."""
    queue, registry = fixtures.Consult.queue, fixtures.Consult.registry
    create, envelope, assess, propose = (respond_tests.Respond.create, respond_tests.Respond.envelope,
                                         respond_tests.Respond.assess, respond_tests.Respond.propose)

    def test_new_findings_are_checked_source_bound_ones_are_not(self):
        data = self.envelope()
        data['items'][1]['path'] = 'since/removed.py'  # A supplied anchor that no longer exists.
        run = self.create(data=data)
        self.assertEqual(self.registry(run)[1]['path'], 'since/removed.py')
        self.propose(run, {'1': 'retain', '2': 'retain'})
        new = {'claim': 'new bug', 'path': 'bot/labels.py', 'line': '3', 'reason': 'r', 'evidence': 'e',
               'source_id': '', 'ref': '', 'excerpt': '', 'root_id': '', 'closure': '', 'duplicate_of': '',
               'recurrence_of': ''}
        code, _, err = self.assess(run, additions=[new])
        self.assertEqual(code, 1, err)
        self.assertIn('names no entry', err)
        self.assertEqual(self.state(run)['retry_hint']['codes'], ['finding-location'])
        omitted = {**new, 'claim': 'omitted', 'path': 'since/removed.py', 'source_id': 's1', 'ref': 'p3',
                   'excerpt': 'omitted source claim'}
        code, _, err = self.assess(run, additions=[omitted])
        self.assertEqual(code, 0, err)  # Registered; the driver decides it before review.
        self.assertEqual((self.registry(run)[-1]['claim'], self.registry(run)[-1]['path']),
                         ('omitted', 'since/removed.py'))

    def test_a_lookup_failure_after_an_assessment_uses_no_invalid_attempt(self):
        run = self.create()
        self.propose(run, {'1': 'retain', '2': 'retain'})
        for _ in range(2):
            self.assertEqual(self.assess(run, {'9': 'retain'})[0], 1)  # Two genuinely invalid answers.
        self.assertEqual(self.state(run)['assess_invalid'], 2)
        new = {**BUILD, 'source_id': '', 'ref': '', 'excerpt': '', 'root_id': '', 'closure': '',
               'duplicate_of': '', 'recurrence_of': ''}
        for label, patch in lookup_failures():
            with self.subTest(label):
                with mock.patch.object(self, 'consult', return_value=(None, '', '')):
                    self.assess(run, additions=[new])  # Queues the answer only.
                in_process(self, consult.cmd_assess, run, patch)
                state = self.state(run)
                self.assertEqual((state['status'], state['assess_invalid']), ('open', 2))
                self.assertFalse(state['assessment'])
                self.assertEqual(len(list((run / 'sources').glob('assessment-*.invalid.json'))), 2)


if __name__ == '__main__':
    unittest.main()
