"""Fresh finding locations: a model- or driver-written path must name an entry the review could
have seen. Real Git and fake harnesses; no provider network."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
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
    args = type('Args', (), {'run': str(run), 'compact': True})
    with patch, mock.patch.dict(os.environ, test.env, clear=True), mock.patch('sys.stdin', io.StringIO('')), \
            contextlib.redirect_stderr(io.StringIO()) as err, test.assertRaises(consult.Failed) as failure:
        command(args)
    return failure.exception, err.getvalue()


def commit_all(repo, message='c'):
    run_git(repo, 'add', '-A')
    run_git(repo, 'commit', '-qm', message)
    return consult.head(repo)


def add_submodule(repo, source):
    name = 'modules/lib[1]'
    run_git(repo, 'submodule', 'add', '-q', str(source), name)
    return name, repo / name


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

    def test_initialized_gitlink_checks_index_and_available_local_commits(self):
        source = fixtures.make_repo(self.home / 'source', {'keep.py': 'content\n'})
        name, child = add_submodule(self.repo, source)
        base = commit_all(self.repo, 'submodule')
        staged = f'{name}/index.py'
        (child / 'index.py').write_text('index\n')
        run_git(child, 'add', 'index.py')
        (child / 'index.py').unlink()
        self.assertTrue(self.present(staged, [base]))
        self.assertFalse(self.present(f'{name}/absent.py', [base]))

        # A local worktree's staged gitlink need not be fetched in the child.
        missing = 'f' * len(base)
        run_git(self.repo, 'update-index', '--cacheinfo', f'160000,{missing},{name}')
        self.assertIsNone(consult.head(child, missing))
        self.assertTrue(self.present(staged, [base]))
        self.assertFalse(self.present(f'{name}/absent.py', [base]))

        # Even a tracked gitlink cannot send lookup through a symlinked parent.
        shadow = self.home / 'shadow'
        (self.repo / 'modules').rename(shadow)
        (self.repo / 'modules').symlink_to(shadow, target_is_directory=True)
        self.assertFalse(self.present(staged, [base]))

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

    def test_worktree_names_require_exact_case_and_unicode_and_located_handles_aliases(self):
        import unicodedata
        (self.repo / 'README.md').write_text('readme\n')
        commit_all(self.repo, 'readme')
        self.assertTrue(sources.in_worktree(str(self.repo), 'README.md'))
        self.assertFalse(sources.in_worktree(str(self.repo), 'readme.md'))
        self.assertFalse(self.present('readme.md', [consult.head(self.repo)]))
        nfc = 'caf\u00e9.py'
        nfd = unicodedata.normalize('NFD', nfc)
        (self.repo / nfc).write_text('u = 1\n')
        actual = next(name for name in os.listdir(self.repo) if name in (nfc, nfd))
        other = nfd if actual == nfc else nfc
        self.assertTrue(sources.in_worktree(str(self.repo), actual))
        self.assertFalse(sources.in_worktree(str(self.repo), other))
        # Symlinked repo alias (models /tmp vs /private/tmp): located() normalizes exact tail.
        alias = self.home / 'repo-alias'
        alias.symlink_to(self.repo)
        self.assertEqual(sources.located(str(self.repo.resolve()), str(alias / 'README.md'), '1', 'c'), 'README.md')
        self.assertEqual(sources.located(str(alias), str(self.repo.resolve() / 'README.md'), '1', 'c'), 'README.md')
        # A symlink inside the repo pointing back to the repo must not strip its own prefix.
        (self.repo / 'selflink').symlink_to(self.repo)
        self.assertEqual(sources.located(str(alias), str(self.repo.resolve() / 'selflink/README.md'), '1', 'c'),
                         'selflink/README.md')

    def test_search_only_directory_recovers_tracked_anchors_and_preserves_lookup_failure_for_untracked(self):
        lim = self.repo / 'lim'
        lim.mkdir()
        (lim / 'Tracked.txt').write_text('tracked\n')
        commit_all(self.repo, 'tracked in lim')
        (lim / 'untracked.txt').write_text('untracked\n')

        # Readable control: both tracked and untracked present, wrong-case absent.
        self.assertTrue(self.present('lim/Tracked.txt'))
        self.assertTrue(self.present('lim/untracked.txt'))
        self.assertFalse(self.present('lim/tracked.txt'))

        def assert_search_only_behavior():
            # Tracked file recovers via exact literal Git index match.
            self.assertTrue(self.present('lim/Tracked.txt'))
            # Untracked file preserves lookup failure rather than asserting absence.
            with self.assertRaises(sources.LookupFailed):
                sources.fresh_location(str(self.repo), 'lim/untracked.txt', [], 'candidate')
            # Wrong-case name is never silently accepted.
            try:
                found = self.present('lim/tracked.txt')
            except consult.Failed:
                found = False
            self.assertFalse(found)

        # Mocked enumeration denial works even when running as root.
        real_exact = sources.platform_policy.exact_directory_entry

        def deny_lim(parent_dir, name):
            if Path(parent_dir).name == 'lim':
                raise PermissionError(13, 'Permission denied', str(parent_dir))
            return real_exact(parent_dir, name)

        with mock.patch.object(sources.platform_policy, 'exact_directory_entry', side_effect=deny_lim):
            assert_search_only_behavior()

        # Real 0o100 search-only directory + 0o000 inaccessible parent control.
        if not (hasattr(os, 'geteuid') and os.geteuid() == 0):
            lim.chmod(0o100)
            try:
                assert_search_only_behavior()
                lim.chmod(0o000)
                with self.assertRaises(sources.LookupFailed):
                    sources.fresh_location(str(self.repo), 'lim/Tracked.txt', [], 'candidate')
            finally:
                lim.chmod(0o700)

        # Initialized submodule containing a search-only directory: tracked recovers, untracked fails lookup.
        sub_src = fixtures.make_repo(self.home / 'sub-search-only', {'keep.py': 'k\n'})
        sub_name, sub_dir = add_submodule(self.repo, sub_src)
        sub_lim = sub_dir / 'sublim'
        sub_lim.mkdir()
        (sub_lim / 'SubTracked.txt').write_text('st\n')
        commit_all(sub_dir, 'sub tracked')
        sub_base = commit_all(self.repo, 'add sub')
        (sub_lim / 'subuntracked.txt').write_text('su\n')
        sub_tracked = f'{sub_name}/sublim/SubTracked.txt'
        sub_untracked = f'{sub_name}/sublim/subuntracked.txt'
        sub_wrong_case = f'{sub_name}/sublim/subtracked.txt'

        # Readable control inside submodule.
        self.assertTrue(self.present(sub_tracked, [sub_base]))
        self.assertTrue(self.present(sub_untracked, [sub_base]))
        self.assertFalse(self.present(sub_wrong_case, [sub_base]))

        def assert_submodule_search_only():
            self.assertTrue(self.present(sub_tracked, [sub_base]))
            with self.assertRaises(sources.LookupFailed):
                sources.fresh_location(str(self.repo), sub_untracked, [sub_base], 'candidate')
            try:
                found = self.present(sub_wrong_case, [sub_base])
            except consult.Failed:
                found = False
            self.assertFalse(found)

        def deny_sublim(parent_dir, name):
            if Path(parent_dir).name == 'sublim':
                raise PermissionError(13, 'Permission denied', str(parent_dir))
            return real_exact(parent_dir, name)

        with mock.patch.object(sources.platform_policy, 'exact_directory_entry', side_effect=deny_sublim):
            assert_submodule_search_only()
        if not (hasattr(os, 'geteuid') and os.geteuid() == 0):
            sub_lim.chmod(0o100)
            try:
                assert_submodule_search_only()
            finally:
                sub_lim.chmod(0o700)


class InventoryLocations(fixtures.ConsultFixture, unittest.TestCase):
    """The saved live failure: a listing naming bot/labels.py, which does not exist."""
    queue, registry, review_run, collect, propose, review = (
        fixtures.Consult.queue, fixtures.Consult.registry, fixtures.Consult.review_run,
        fixtures.Consult.collect, fixtures.Consult.propose, fixtures.Consult.review)
    rejected = fixtures.REJECTED

    def candidate(self, claim, path):
        return {'claim': claim, 'path': path, 'line': '3', 'excerpt': claim}

    def test_context_replaces_fifo_and_refreshes_status(self):
        context = self.home / 'context'
        context.mkdir()
        status = context / 'status.txt'
        os.mkfifo(status)
        # A regression would wait forever for a reader. Bound the writer in a separate process.
        script = ('import sys\nfrom pathlib import Path\nfrom consensus_core.integrity import write_context\n'
                  'write_context(sys.argv[1], Path(sys.argv[2]))')
        subprocess.run([sys.executable, '-B', '-c', script, self.repo, context],
                       cwd=fixtures.REPO, timeout=10, check=True)
        self.assertTrue(status.is_file())
        self.assertEqual(status.read_bytes(), consult.integrity.git(self.repo, 'status', '--untracked-files=all'))
        (self.repo / 'new.txt').write_text('new\n')
        consult.integrity.write_context(self.repo, context)
        self.assertIn(b'new.txt', status.read_bytes())

    def test_old_submodule_anchor_and_other_finding_register_together(self):
        sub = fixtures.make_repo(self.home / 'source', {'gone.py': 'api\n', 'keep.py': 'keep\n'})
        name, child = add_submodule(self.repo, sub)
        base = commit_all(self.repo, 'initialize library')
        run_git(child, 'rm', 'gone.py')
        run_git(child, 'commit', '-qm', 'delete an API')
        new = commit_all(self.repo, 'update library pointer')
        run_git(self.repo, 'config', 'diff.submodule', 'diff')
        context = self.home / 'context'
        consult.integrity.write_context(self.repo, context, f'{base}...{new}')
        diff = (context / 'base.diff').read_text()
        anchor = f'{name}/gone.py'
        # Context diffs never run Git's inline submodule diff: a short gitlink, yet the anchor registers.
        self.assertIn(f'diff --git a/{name} b/{name}', diff)
        self.assertIn('Subproject commit ', diff)
        self.assertNotIn(f'diff --git a/{anchor} b/{anchor}', diff)

        run = self.review_run(base=base)
        entries = [self.candidate('unrelated', 'tracked.txt'), self.candidate('deleted API', anchor)]
        self.queue('codex', {'text': 'raw review'}, {'text': fixtures.listing(entries)})
        code, _, err = self.consult('findings', str(run))
        self.assertEqual(code, 0, err)
        self.assertEqual([entry['path'] for entry in self.registry(run)], ['tracked.txt', anchor])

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

    def test_a_missing_file_claim_survives_with_an_empty_or_referencing_anchor(self):
        config = consult.config
        for prompt in (config.STRUCTURE, config.CANDIDATES, config.ASSESS, config.RETRY_HINTS['finding-location']):
            self.assertIn(config.MISSING_FILE_GUIDANCE, prompt)

        run = self.review_run()
        missing = self.candidate('tests/test_parser.py is missing', 'tests/test_parser.py')
        unlocated = {**missing, 'path': '', 'line': ''}
        referencing = {**missing, 'path': 'tracked.txt'}
        self.queue('codex', {'text': 'raw review', 'thread': 'c-1'},
                   *({'text': fixtures.listing(items)} for items in ([missing], [unlocated, referencing])))
        code, _, err = self.consult('findings', str(run))
        self.assertEqual(code, 1, err)
        self.assertIn('names no entry', err)
        code, _, err = self.consult('findings', str(run))
        self.assertEqual(code, 0, err)
        self.assertIn(config.MISSING_FILE_GUIDANCE, self.calls('codex')[1]['stdin'])
        self.assertEqual([(c['claim'], c['path'], c['line']) for c in self.registry(run)],
                         [(missing['claim'], '', ''), (missing['claim'], 'tracked.txt', '3')])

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
        # A generic rejection keeps its protocol-owned hint, bound to the next listing.
        self.assertEqual(self.state(run)['sides']['counterpart']['retry_hint']['codes'], ['fields'])
        self.assertEqual(self.consult('findings', str(run))[0], 1)
        self.assertEqual(self.state(run)['sides']['counterpart']['inventory_invalid'], 1)
        code, _, err = self.consult('findings', str(run))
        self.assertIn('outside the repository', err)
        self.assertIn('findings may be retried', err)
        state = self.state(run)
        self.assertEqual(state['sides']['counterpart']['retry_hint']['codes'], ['fields'])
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
        checked = fixtures.listing([wrong])
        unchecked = [json.dumps(fixtures.listing([{**wrong, 'claim': f'lookup attempt {n}'}]))
                     for n in (1, 2)]
        control = fixtures.listing([{**wrong, 'path': 'tracked.txt'}])
        self.queue('codex', {'text': 'raw review', 'thread': 'c-1'}, {'text': checked},
                   *({'text': reply} for reply in unchecked), {'text': control})
        self.assertEqual(self.consult('findings', str(run))[0], 1)
        hint = self.state(run)['sides']['counterpart']['retry_hint']
        args = type('Args', (), {'run': str(run), 'side': 'counterpart', 'compact': True})
        for n in (1, 2):
            with mock.patch.object(sources, 'present', side_effect=consult.Failed('git ls-files failed')), \
                    mock.patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stderr(io.StringIO()) as err, \
                    contextlib.redirect_stdout(io.StringIO()) as out, \
                    self.assertRaisesRegex(sources.LookupFailed, 'cannot check path'):
                consult.cmd_findings(args)
            self.assertIn(str(run / 'sources/counterpart-review.md'), out.getvalue())
            self.assertNotIn('Registered counterpart IDs', out.getvalue())
            saved = list((run / 'sources').glob('counterpart-inventory-002-*.unchecked.json'))
            self.assertEqual(len(saved), n)
            self.assertEqual({p.read_text() for p in saved}, set(unchecked[:n]))
            current = next(p for p in saved if p.read_text() == unchecked[n - 1])
            self.assertIn(str(current), err.getvalue())
            self.assertIn(str(current), (run / 'transcript.md').read_text())
            state = self.state(run)['sides']['counterpart']
            self.assertEqual((state['inventory_invalid'], state['inventory_attempts']), (1, 1))
            self.assertEqual(state['retry_hint'], hint)
        self.assertEqual(len(list((run / 'sources').glob('*.invalid.json'))), 1)
        code, _, err = self.consult('findings', str(run))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.registry(run)[0]['path'], 'tracked.txt')

    def test_a_lookup_failure_after_an_answer_uses_no_invalid_attempt(self):
        run = self.collect(theirs=['a'])
        self.propose(run, {'1': 'retain'})
        for _ in range(2):
            self.assertEqual(self.review(run, {})[0], 1)  # Two genuinely invalid answers (coverage).
        self.assertEqual(self.state(run)['invalid'], 2)
        for label, patch in lookup_failures():
            with self.subTest(label):
                self.queue('codex', fixtures.answer({'1': 'retain'}, additions=[BUILD]))
                error, diagnostic = in_process(self, consult.cmd_review, run, patch)
                state = self.state(run)
                self.assertEqual((state['status'], state['invalid'], state['rounds']), ('open', 2, 0))
                self.assertEqual(len(list((run / 'rounds').glob('*.invalid.json'))), 2)
                saved, = (run / 'rounds').glob(f'attempt-{state["attempts"]:03}-*.unchecked.json')
                self.assertEqual(json.loads(saved.read_text())['additions'], [BUILD])
                self.assertIn(str(saved), diagnostic)
                self.assertIn('failed' if label == 'reviewed commits' else 'Permission denied', str(error))
        self.assertEqual(len(list((run / 'rounds').glob('*.unchecked.json'))), 2)
        self.assertEqual(self.review(run, {'1': 'retain'})[0], 0)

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
        long_name = 'x' * (os.pathconf(self.repo, 'PC_NAME_MAX') + 1)
        too_long = {**wrong, 'path': long_name}
        code, _, err = self.review(run, {'1': 'retain'}, additions=[too_long])
        self.assertEqual(code, 1, err)
        self.assertIn('names no entry', err)
        self.assertEqual(self.state(run)['retry_hint']['codes'], ['finding-location'])
        self.assertEqual(self.state(run)['invalid'], 1)
        saved, = (run / 'rounds').glob('*.invalid.json')
        self.assertEqual(json.loads(saved.read_text())['additions'], [too_long])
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

        control = self.collect(theirs=['seed'])
        self.propose(control, {'1': 'retain'})
        missing = {**wrong, 'claim': 'tests/test_parser.py needs to be added'}
        referring = {**missing, 'path': 'tracked.txt'}
        unlocated = {**missing, 'path': '', 'line': ''}
        registration = {key: value for key, value in unlocated.items() if key != 'evidence'}
        code, _, err = self.consult('register', str(control), stdin=json.dumps([registration]))
        self.assertEqual(code, 0, err)
        self.propose(control, {'1': 'retain', '2': 'retain'})
        code, _, err = self.review(control, {'1': 'retain', '2': 'retain'}, additions=[referring])
        self.assertEqual(code, 3, err)
        self.assertEqual([(c['claim'], c['path']) for c in self.registry(control)[1:]],
                         [(missing['claim'], ''), (missing['claim'], 'tracked.txt')])

    def test_only_unchanged_review_items_keep_generic_hints_after_verified_addition(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                run = self.collect(theirs=['seed'])
                self.propose(run, {'1': 'retain'})
                added = {'claim': 'valid', 'path': 'tracked.txt', 'line': '1', 'reason': 'r', 'evidence': 'e'}
                malformed = {**added, 'line': 'wrong'}
                code, _, err = self.review(run, {}, additions=[added, malformed])
                self.assertEqual(code, 1, err)
                self.assertEqual(self.state(run)['retry_hint']['codes'], ['coverage', 'additions'])
                self.assertEqual([c['id'] for c in self.registry(run)], ['1', '2'])
                overrides = {'1': {'reason': 'new evidence'}} if changed else {}
                self.propose(run, {'2': 'retain', '1': 'retain'}, **overrides)
                code, _, err = self.review(run, {'1': 'retain', '2': 'retain'})
                self.assertEqual(code, 0, err)
                self.assertEqual(self.state(run)['revision'], 2)
                prompt = self.calls('codex')[-1]['stdin']
                self.assertEqual(consult.config.RETRY_HINTS['additions'] in prompt, not changed)
                self.assertNotIn(consult.config.RETRY_HINTS['coverage'], prompt)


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

        control = self.create()
        self.propose(control, {'1': 'retain', '2': 'retain'})
        claim = 'tests/test_parser.py is missing'
        anchors = [{**new, 'claim': claim, 'path': '', 'line': ''}, {**new, 'claim': claim, 'path': 'tracked.txt'}]
        code, _, err = self.assess(control, additions=anchors)
        self.assertEqual(code, 0, err)
        self.assertEqual([(c['claim'], c['path']) for c in self.registry(control)[-2:]],
                         [(claim, ''), (claim, 'tracked.txt')])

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
                _, diagnostic = in_process(self, consult.cmd_assess, run, patch)
                state = self.state(run)
                self.assertEqual((state['status'], state['assess_invalid']), ('open', 2))
                self.assertFalse(state['assessment'])
                self.assertEqual(len(list((run / 'sources').glob('assessment-*.invalid.json'))), 2)
                saved, = (run / 'sources').glob(f'assessment-{state["assess_attempts"]:03}-*.unchecked.json')
                self.assertEqual(json.loads(saved.read_text())['additions'], [new])
                self.assertIn(str(saved), diagnostic)
        self.assertEqual(len(list((run / 'sources').glob('assessment-*.unchecked.json'))), 2)
        self.assertEqual(self.assess(run)[0], 0)


if __name__ == '__main__':
    unittest.main()
