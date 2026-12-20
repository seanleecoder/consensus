"""Offline tests for Stage 5 Mac workflow helpers: disposable copies and idle-sleep guard."""
import errno
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from consensus_core import disposable, integrity, platform_policy, registry, sleep_guard
from consensus_core.errors import Failed
from tests import procfs


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ['git', *args], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, 'init', '-q')
    _git(path, 'config', 'user.email', 'test@example.com')
    _git(path, 'config', 'user.name', 'Test')
    (path / '.gitignore').write_text('ignored.log\n.venv/\n')
    (path / 'app.py').write_text('VALUE = 1\n')
    _git(path, 'add', '.')
    _git(path, 'commit', '-qm', 'init')
    return path


class DisposableCopyTests(unittest.TestCase):
    def test_binds_dirty_staged_snapshot_excludes_ignored_and_isolates_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = _make_repo(root / 'live-repo')
            # Staged edit, unstaged dirty edit, untracked file, relative internal symlink, and ignored data.
            (repo / 'staged.txt').write_text('staged-v1\n')
            _git(repo, 'add', 'staged.txt')
            (repo / 'app.py').write_text('VALUE = 2\n')
            (repo / 'untracked.txt').write_text('untracked-v1\n')
            (repo / 'internal-link').symlink_to('app.py')
            (repo / 'ignored.log').write_text('SECRET_IGNORED\n')
            (repo / '.venv').mkdir()
            (repo / '.venv/token.txt').write_text('VENV_SECRET\n')

            live_before = integrity.snapshot(repo)
            expected_scope = integrity.scope_digest({'repo': str(repo), 'base_sha': None})

            with disposable.create_disposable_copy(repo, expected_scope=expected_scope) as copy:
                report = copy.report()
                self.assertEqual(report['scope_digest'], expected_scope)
                self.assertEqual(report['cwd'], str(copy.path))
                if platform_policy.is_darwin():
                    self.assertIn(report['copy_mode'], ('apfs-clonefile', 'bounded-copy', 'mixed'))
                else:
                    self.assertEqual(report['copy_mode'], 'bounded-copy')
                # Ignored/unrelated data excluded.
                self.assertFalse((copy.path / 'ignored.log').exists())
                self.assertFalse((copy.path / '.venv').exists())
                # Frozen dirty/staged state preserved.
                self.assertEqual((copy.path / 'app.py').read_text(), 'VALUE = 2\n')
                self.assertEqual((copy.path / 'staged.txt').read_text(), 'staged-v1\n')
                self.assertEqual((copy.path / 'untracked.txt').read_text(), 'untracked-v1\n')
                self.assertTrue((copy.path / 'internal-link').is_symlink())
                self.assertEqual(os.readlink(copy.path / 'internal-link'), 'app.py')
                # Self-contained .git directory with no live pointers.
                self.assertTrue((copy.path / '.git').is_dir())
                self.assertFalse((copy.path / '.git').is_symlink())
                self.assertFalse((copy.path / '.git/commondir').exists())
                # Mutating the disposable copy never mutates the live repo.
                (copy.path / 'app.py').write_text('VALUE = 999\n')
                _git(copy.path, 'add', 'app.py')
                _git(copy.path, '-c', 'user.email=test@example.com', '-c', 'user.name=Test',
                     'commit', '-qm', 'disposable write')
                copy_dir = copy.path
            self.assertFalse(copy_dir.exists(), 'disposable copy must be removed on exit')
            self.assertEqual(integrity.changes(live_before, integrity.snapshot(repo)), [])

    def test_linked_worktree_materializes_self_contained_git_without_live_pointers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            main_repo = _make_repo(root / 'main-repo')
            worktree = root / 'wt-repo'
            _git(main_repo, 'worktree', 'add', '-q', '-b', 'wt-branch', str(worktree))
            (worktree / 'app.py').write_text('VALUE = 7\n')

            with disposable.create_disposable_copy(worktree) as copy:
                self.assertTrue((copy.path / '.git').is_dir())
                self.assertFalse((copy.path / '.git/commondir').exists())
                self.assertFalse((copy.path / '.git/gitdir').exists())
                self.assertEqual(_git(copy.path, 'rev-parse', 'HEAD'), _git(worktree, 'rev-parse', 'HEAD'))
                self.assertEqual((copy.path / 'app.py').read_text(), 'VALUE = 7\n')

    def test_bounded_copy_fallback_and_size_or_file_limits_block_and_clean_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = _make_repo(root / 'repo')
            (repo / 'data.bin').write_bytes(b'x' * 2048)

            # Simulated EXDEV fallback records limitation and switches to bounded-copy.
            with mock.patch.object(disposable, '_darwin_clonefile', return_value=False):
                with disposable.create_disposable_copy(repo, allow_clone=True) as copy:
                    report = copy.report()
                    self.assertEqual(report['copy_mode'], 'bounded-copy')
                    self.assertGreater(report['copied_bytes'], 0)
                    if platform_policy.is_darwin():
                        self.assertTrue(any('APFS copy-on-write' in lim for lim in report['limitations']))

            # Exceeding max_bytes or max_files blocks and leaves no leftover destination.
            dest_bytes = root / 'dest-bytes'
            with self.assertRaises(Failed):
                disposable.create_disposable_copy(repo, destination=dest_bytes, allow_clone=False, max_bytes=100)
            self.assertFalse(dest_bytes.exists())

            dest_files = root / 'dest-files'
            with self.assertRaises(Failed):
                disposable.create_disposable_copy(repo, destination=dest_files, allow_clone=False, max_files=1)
            self.assertFalse(dest_files.exists())

    def test_blocks_on_escaping_symlinks_alternates_scope_mismatch_and_overlap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = _make_repo(root / 'repo')
            outside = root / 'outside.txt'
            outside.write_text('HOST_SECRET\n')

            # Expected scope mismatch blocks immediately.
            with self.assertRaises(Failed):
                disposable.create_disposable_copy(repo, expected_scope='0' * 64)

            # Overlapping destination blocks immediately.
            with self.assertRaises(Failed):
                disposable.create_disposable_copy(repo, destination=repo / 'nested')

            # Escaping relative symlink blocks and cleans up destination.
            (repo / 'escape-link').symlink_to('../outside.txt')
            dest = root / 'dest-escape'
            with self.assertRaises(Failed):
                disposable.create_disposable_copy(repo, destination=dest)
            self.assertFalse(dest.exists())
            (repo / 'escape-link').unlink()

            # Absolute symlink back into live repo blocks and cleans up destination.
            (repo / 'abs-link').symlink_to(repo / 'app.py')
            dest2 = root / 'dest-abs'
            with self.assertRaises(Failed):
                disposable.create_disposable_copy(repo, destination=dest2)
            self.assertFalse(dest2.exists())
            (repo / 'abs-link').unlink()

            # Git objects/info/alternates blocks and cleans up destination.
            alt = repo / '.git/objects/info/alternates'
            alt.parent.mkdir(parents=True, exist_ok=True)
            alt.write_text('/tmp/other-objects\n')
            dest3 = root / 'dest-alt'
            with self.assertRaises(Failed):
                disposable.create_disposable_copy(repo, destination=dest3)
            self.assertFalse(dest3.exists())

    def test_disposable_copy_cli_helper_runs_write_command_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = _make_repo(root / 'repo')
            before = integrity.snapshot(repo)
            tool = Path(__file__).resolve().parents[1] / 'tools/disposable_copy.py'
            res = subprocess.run(
                [sys.executable, '-B', str(tool), '--repo', str(repo), '--',
                 sys.executable, '-B', '-c',
                 'from pathlib import Path; Path("mutated.txt").write_text("ok"); print(Path.cwd())'],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            report = json.loads(res.stderr.strip().splitlines()[-1])
            self.assertEqual(report['cwd'], res.stdout.strip())
            self.assertFalse(Path(report['cwd']).exists(), 'CLI helper must clean up copy on exit')
            self.assertEqual(integrity.changes(before, integrity.snapshot(repo)), [])

    # Regressions for the 1cbd4f4 review findings (consensus plan, revision 2).

    def test_inherited_git_routing_env_neither_selects_snapshot_nor_redirects_writes(self):
        # Finding 7: an absolute inherited GIT_INDEX_FILE (as git exports to commit -a hooks).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = _make_repo(root / 'repo')
            alt = root / 'alt.index'
            (repo / 'extra.txt').write_text('extra\n')
            _git(repo, 'read-tree', f'--index-output={alt}', 'HEAD')
            subprocess.run(['git', 'update-index', '--add', 'extra.txt'], cwd=repo, check=True,
                           env={**os.environ, 'GIT_INDEX_FILE': str(alt)})
            live_index, alt_index = (repo / '.git/index').read_bytes(), alt.read_bytes()
            expected = integrity.scope_digest({'repo': str(repo), 'base_sha': None},
                                              base_env=disposable.git_env())
            tool = Path(__file__).resolve().parents[1] / 'tools/disposable_copy.py'
            res = subprocess.run(
                [sys.executable, '-B', str(tool), '--repo', str(repo), '--',
                 'sh', '-c', 'echo x > new && git add new'],
                capture_output=True, text=True, timeout=60,
                env={**os.environ, 'GIT_INDEX_FILE': str(alt)},
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            report = json.loads(res.stderr.strip().splitlines()[0])
            self.assertEqual(report['scope_digest'], expected)
            self.assertEqual((repo / '.git/index').read_bytes(), live_index)
            self.assertEqual(alt.read_bytes(), alt_index)

    def test_explicit_destination_race_never_deletes_competing_directory(self):
        # Finding 8: another caller creates the destination just before the exclusive mkdir.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = _make_repo(root / 'repo')
            dest = root / 'dest'
            real_mkdir = Path.mkdir

            def racing_mkdir(self, *args, **kwargs):
                if self == dest and not self.exists():
                    real_mkdir(self)
                    (self / 'sentinel.txt').write_text('competing caller\n')
                return real_mkdir(self, *args, **kwargs)

            with mock.patch.object(Path, 'mkdir', autospec=True, side_effect=racing_mkdir):
                with self.assertRaises(Failed):
                    disposable.create_disposable_copy(repo, destination=dest)
            self.assertEqual((dest / 'sentinel.txt').read_text(), 'competing caller\n')

    def test_explicit_destination_is_created_private_under_umask_022(self):
        # Finding 10.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = _make_repo(root / 'repo')
            old = os.umask(0o022)
            try:
                with disposable.create_disposable_copy(repo, destination=root / 'dest') as copy:
                    self.assertEqual(stat.S_IMODE(copy.path.stat().st_mode), 0o700)
            finally:
                os.umask(old)

    def test_unstaged_deletion_is_copied_as_a_deletion(self):
        # Findings 1/9.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = _make_repo(root / 'repo')
            (repo / 'b.txt').write_text('b\n')
            _git(repo, 'add', 'b.txt')
            _git(repo, 'commit', '-qm', 'b')
            (repo / 'b.txt').unlink()
            expected = integrity.scope_digest({'repo': str(repo), 'base_sha': None})
            with disposable.create_disposable_copy(repo) as copy:
                self.assertEqual(copy.scope_digest, expected)
                self.assertFalse(os.path.lexists(copy.path / 'b.txt'))
                self.assertIn('b.txt', _git(copy.path, 'ls-files').splitlines())
                status = lambda path: subprocess.run(  # noqa: E731 - unstripped porcelain
                    ['git', 'status', '--porcelain'], cwd=path, check=True, capture_output=True, text=True).stdout
                self.assertEqual(status(copy.path), status(repo))
                self.assertEqual(status(repo), ' D b.txt\n')

    def test_symlinks_that_leave_the_copy_or_are_traversed_are_refused(self):
        # Findings 6/2: lexical escapes, a physical escape, a cycle and a symlinked parent.
        def excess(repo, root):  # Lexically clamps at / back into the live checkout.
            (repo / 'esc').symlink_to('../' * 40 + str(repo / 'app.py').lstrip('/'))

        def sibling(repo, root):
            (repo / 'sib').symlink_to('../repo/app.py')

        def physical(repo, root):
            (repo / 'dirlink').symlink_to('.')
            (repo / 'x').symlink_to('dirlink/../outside.txt')

        def cycle(repo, root):
            (repo / 'a').symlink_to('b')
            (repo / 'b').symlink_to('a')

        def symlinked_parent(repo, root):  # Cached d/f, but the working tree's d is now a link.
            (repo / 'd').mkdir()
            (repo / 'd/f').write_text('tracked\n')
            _git(repo, 'add', 'd/f')
            _git(repo, 'commit', '-qm', 'd')
            (repo / 'd/f').unlink()
            (repo / 'd').rmdir()
            (repo / 'sub').mkdir()
            (repo / 'sub/f').write_text('inside\n')
            (repo / 'd').symlink_to('sub')

        cases = ((excess, 'escapes the repository root'), (sibling, 'escapes the repository root'),
                 (physical, 'resolves outside the copy'), (cycle, 'cycle'),
                 (symlinked_parent, 'lies under symlink'))
        for setup, message in cases:
            with self.subTest(setup.__name__), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                repo = _make_repo(root / 'repo')
                (root / 'outside.txt').write_text('OUTSIDE\n')
                setup(repo, root)
                dest = root / 'copy'
                with self.assertRaisesRegex(Failed, message):
                    disposable.create_disposable_copy(repo, destination=dest)
                self.assertFalse(dest.exists())
                self.assertEqual((root / 'outside.txt').read_text(), 'OUTSIDE\n')

    def test_file_budget_counts_symlinks(self):
        # Finding 11: the working tree holds only links, so a link crosses the limit.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / 'repo'
            repo.mkdir()
            _git(repo, 'init', '-q')
            (repo / 'l1').symlink_to('l2')
            (repo / 'l2').symlink_to('nowhere')
            _git(repo, 'add', '.')
            _git(repo, '-c', 'user.email=t@example.com', '-c', 'user.name=T', 'commit', '-qm', 'links')
            with disposable.create_disposable_copy(repo, allow_clone=False) as copy:
                total = copy.total_files
            dest = root / 'dest'
            with self.assertRaisesRegex(Failed, 'file count limit'):
                disposable.create_disposable_copy(repo, destination=dest, allow_clone=False,
                                                  max_files=total - 1)
            self.assertFalse(dest.exists())

    def test_shallow_clone_and_worktree_private_refs_are_copied(self):
        # Finding 3.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src = _make_repo(root / 'src')
            (src / 'app.py').write_text('VALUE = 2\n')
            _git(src, 'commit', '-qam', 'second')
            main = root / 'shallow'
            _git(root, 'clone', '-q', '--depth', '1', f'file://{src}', str(main))
            _git(main, 'config', 'user.email', 'test@example.com')
            _git(main, 'config', 'user.name', 'Test')
            _git(main, 'update-ref', 'refs/bisect/bad', 'HEAD')
            _git(main, 'branch', 'topic/bisect')
            worktree = root / 'wt'
            _git(main, 'worktree', 'add', '-q', '-b', 'wt-branch', str(worktree))
            (worktree / 'app.py').write_text('VALUE = 3\n')
            _git(worktree, 'commit', '-qam', 'worktree')
            _git(worktree, 'update-ref', 'refs/bisect/bad', 'HEAD')
            worktree_bad = _git(worktree, 'rev-parse', 'refs/bisect/bad')
            self.assertNotEqual(worktree_bad, _git(main, 'rev-parse', 'refs/bisect/bad'))
            with disposable.create_disposable_copy(worktree) as copy:
                self.assertEqual(_git(copy.path, 'rev-parse', '--is-shallow-repository'), 'true')
                self.assertEqual(len(_git(copy.path, 'log', '--oneline').splitlines()), 2)
                self.assertEqual(_git(copy.path, 'rev-parse', 'refs/bisect/bad'), worktree_bad)
                _git(copy.path, 'rev-parse', '--verify', 'refs/heads/topic/bisect')

    def test_repository_format_filemode_and_split_index(self):
        # Finding 4: filemode is preserved; extensions and a split index are refused.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            with self.subTest('filemode false'):
                repo = _make_repo(root / 'filemode')
                _git(repo, 'config', 'core.filemode', 'false')
                os.chmod(repo / 'app.py', 0o755)
                status = lambda path: subprocess.run(  # noqa: E731 - unstripped porcelain
                    ['git', 'status', '--porcelain'], cwd=path, check=True, capture_output=True, text=True).stdout
                with disposable.create_disposable_copy(repo) as copy:
                    self.assertEqual(status(copy.path), status(repo))
            with self.subTest('sha256'):
                repo = root / 'sha256'
                repo.mkdir()
                _git(repo, 'init', '-q', '--object-format=sha256')
                with self.assertRaisesRegex(Failed, 'extensions.objectformat'):
                    disposable.create_disposable_copy(repo, destination=root / 'dest-sha256')
                self.assertFalse((root / 'dest-sha256').exists())
            with self.subTest('split index'):
                repo = _make_repo(root / 'split')
                _git(repo, 'update-index', '--split-index')
                with self.assertRaisesRegex(Failed, r'core\.splitIndex'):
                    disposable.create_disposable_copy(repo, destination=root / 'dest-split')
                self.assertFalse((root / 'dest-split').exists())

    def test_operational_errors_are_failed_without_traceback(self):
        # Finding 5: a copy-time OSError and a command that does not exist.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = _make_repo(root / 'repo')
            dest = root / 'dest'
            denied = OSError(errno.EACCES, os.strerror(errno.EACCES), str(repo / 'app.py'))
            with mock.patch.object(disposable, '_copy_regular_bounded', side_effect=denied):
                with self.assertRaisesRegex(Failed, 'app.py.*' + os.strerror(errno.EACCES)):
                    disposable.create_disposable_copy(repo, destination=dest, allow_clone=False)
            self.assertFalse(dest.exists())

            tool = Path(__file__).resolve().parents[1] / 'tools/disposable_copy.py'
            res = subprocess.run(
                [sys.executable, '-B', str(tool), '--repo', str(repo), '--', 'no-such-command-xyz'],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(res.returncode, 127, res.stderr)
            self.assertIn('disposable_copy: cannot run no-such-command-xyz', res.stderr)
            self.assertNotIn('Traceback', res.stderr)
            report = json.loads(res.stderr.strip().splitlines()[0])
            self.assertFalse(Path(report['cwd']).exists())


class CopyWorkflowRegressions(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = _make_repo(self.root / 'source')
        self.dest = self.root / 'dest'

    def cli(self, *command, cwd=None, **env):
        tool = Path(__file__).resolve().parents[1] / 'tools/disposable_copy.py'
        return subprocess.run(
            [sys.executable, '-B', str(tool), '--', *command], cwd=cwd or self.repo,
            env={**os.environ, 'TMPDIR': str(self.root), **env},
            capture_output=True, text=True, timeout=60,
        )

    def test_copy_preserves_disabled_replacement_refs(self):
        base = _git(self.repo, 'rev-parse', 'HEAD')
        _git(self.repo, 'commit', '--allow-empty', '-qm', 'tip')
        tip = _git(self.repo, 'rev-parse', 'HEAD')
        _git(self.repo, 'replace', tip, base)
        log = ('log', '--format=%s')
        self.assertEqual(_git(self.repo, *log), 'init')
        _git(self.repo, 'config', '--local', 'core.useReplaceRefs', 'false')
        history = _git(self.repo, *log)
        self.assertEqual(history, 'tip\ninit')
        state = {'repo': str(self.repo), 'head': tip, 'base_sha': base, 'scope': None}
        registry.in_scope(state)
        self.assertEqual(state['scope_version'], 3)
        with disposable.create_disposable_copy(self.repo, base_sha=base, expected_scope=state['scope']) as copy:
            self.assertEqual(copy.scope_digest, state['scope'])
            self.assertEqual(_git(copy.path, 'rev-parse', f'refs/replace/{tip}'), base)
            self.assertEqual(_git(copy.path, *log), history)

    def test_expected_scope_accepts_frozen_versions_and_detects_intent_to_add(self):
        base = _git(self.repo, 'rev-parse', 'HEAD')
        snapshot = {'repo': str(self.repo), 'head': base, 'base_sha': base}
        tool = Path(__file__).resolve().parents[1] / 'tools/disposable_copy.py'

        def freeze():
            state = dict(snapshot, scope=None)
            registry.in_scope(state)
            self.assertEqual(state['scope_version'], integrity.SCOPE_VERSION)
            return state['scope']

        def copy_with(scope):
            return subprocess.run(
                [sys.executable, '-B', str(tool), '--repo', str(self.repo),
                 '--base-sha', base, '--expected-scope', scope],
                capture_output=True, text=True, timeout=60,
            )

        (self.repo / 'empty').touch()
        _git(self.repo, 'add', 'empty')
        staged = _git(self.repo, 'ls-files', '--stage')
        legacy = integrity.scope_digest(snapshot)
        frozen = freeze()
        with disposable.create_disposable_copy(self.repo, base_sha=base, expected_scope=legacy) as copy:
            self.assertEqual(copy.scope_digest, legacy)
        v2 = integrity.scope_digest(dict(snapshot, scope_version=2))
        self.assertNotEqual(v2, frozen)
        result = copy_with(v2)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['scope_digest'], v2)
        result = copy_with(frozen)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['scope_digest'], frozen)

        _git(self.repo, 'rm', '--cached', 'empty')
        _git(self.repo, 'add', '-N', 'empty')
        self.assertEqual(_git(self.repo, 'ls-files', '--stage'), staged)
        self.assertEqual(integrity.scope_digest(snapshot), legacy)
        intent = freeze()
        self.assertNotEqual(intent, frozen)
        result = copy_with(frozen)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('does not match expected frozen scope', result.stderr)
        result = copy_with(intent)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['scope_digest'], intent)

        alt = _git(self.repo, 'commit-tree', 'HEAD^{tree}', '-m', 'alternate')
        _git(self.repo, 'replace', base, alt)
        replaced = freeze()
        self.assertNotEqual(replaced, intent)
        self.assertIn('does not match expected frozen scope', copy_with(intent).stderr)
        _git(self.repo, 'replace', '-d', base)
        self.assertIn('does not match expected frozen scope', copy_with(replaced).stderr)

    def test_rejects_destinations_inside_live_git_directories(self):
        linked = self.root / 'linked'
        _git(self.repo, 'worktree', 'add', '--detach', str(linked))
        separate = self.root / 'separate'
        metadata = self.root / 'metadata'
        _git(self.root, 'init', '--separate-git-dir', str(metadata), str(separate))
        private = Path(_git(linked, 'rev-parse', '--absolute-git-dir'))
        for repo, live in ((linked, private), (linked, self.repo / '.git'), (separate, metadata)):
            with self.subTest(live=live):
                parent = live / 'new-parent'
                with self.assertRaisesRegex(Failed, 'overlap'):
                    with disposable.create_disposable_copy(repo, destination=parent / 'copy'):
                        pass
                self.assertFalse(parent.exists())
        scratch = tempfile.TemporaryDirectory(dir=metadata)
        with mock.patch.object(disposable.check_env, 'scratch', return_value=scratch):
            with self.assertRaisesRegex(Failed, 'overlap'):
                disposable.create_disposable_copy(separate)
        self.assertFalse(Path(scratch.name).exists())
        with disposable.create_disposable_copy(linked, destination=self.dest) as copy:
            self.assertEqual(copy.path, self.dest)

    def test_optional_metadata_validation_and_replacement(self):
        git = self.repo / '.git'
        info = git / 'info'
        info.mkdir(exist_ok=True)
        (info / 'exclude').write_text('local-output\n')
        (info / 'attributes').write_text('# local rules\n')
        with disposable.create_disposable_copy(self.repo, destination=self.dest) as copy:
            self.assertEqual(_git(copy.path, 'check-ignore', 'local-output'), 'local-output')

        for path in (info, git / 'index', info / 'exclude', info / 'attributes'):
            with self.subTest(link=path):
                external = self.root / path.name
                path.rename(external)
                path.symlink_to(external)
                try:
                    with self.assertRaisesRegex(Failed, 'symlink'):
                        with disposable.create_disposable_copy(self.repo, destination=self.dest):
                            pass
                    self.assertFalse(self.dest.exists())
                finally:
                    path.unlink()
                    external.rename(path)

        original = disposable._copy_file_cow_or_bounded
        replaced = []

        def replace_after_copy(src, *args, **kwargs):
            original(src, *args, **kwargs)
            if src == target:
                before = src.stat()
                tmp = self.root / 'replacement'
                tmp.write_bytes(src.read_bytes())
                os.utime(tmp, ns=(before.st_atime_ns, before.st_mtime_ns))
                tmp.replace(src)
                replaced.append(src)

        for target in (git / 'index', info / 'exclude', info / 'attributes'):
            with self.subTest(replacement=target):
                replaced.clear()
                with mock.patch.object(disposable, '_copy_file_cow_or_bounded', side_effect=replace_after_copy):
                    with self.assertRaisesRegex(Failed, 'retry'):
                        with disposable.create_disposable_copy(self.repo, destination=self.dest):
                            pass
                self.assertEqual(replaced, [target])
                self.assertFalse(self.dest.exists())

        empty = self.root / 'empty'
        _git(self.root, 'init', str(empty))
        if (empty / '.git/info').exists():
            (empty / '.git/info').rename(self.root / 'unused-info')
        with disposable.create_disposable_copy(empty, destination=self.dest) as copy:
            self.assertEqual(_git(copy.path, 'ls-files'), '')

    def test_local_attributes_preserve_clean_crlf_checkout(self):
        _git(self.repo, 'config', 'core.autocrlf', 'false')
        info = self.repo / '.git/info'
        info.mkdir(exist_ok=True)
        (info / 'attributes').write_text('win text eol=crlf\n')
        (self.repo / 'win').write_bytes(b'hello\r\n')
        _git(self.repo, 'add', 'win')
        _git(self.repo, 'commit', '-qm', 'windows')
        with disposable.create_disposable_copy(self.repo, destination=self.dest) as copy:
            for repo in (self.repo, copy.path):
                self.assertEqual(_git(repo, 'check-attr', 'eol', 'win'), 'win: eol: crlf')
                self.assertEqual(_git(repo, 'status', '--porcelain'), '')

    def test_child_pwd_points_into_copy(self):
        before = integrity.snapshot(self.repo)
        result = self.cli(sys.executable, '-B', '-c',
                          "import os, pathlib; p = pathlib.Path(os.environ['PWD']) / 'marker'; "
                          "p.write_text('ok'); print(p.parent, p.read_text())", PWD=str(self.repo))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), json.loads(result.stderr)['cwd'] + ' ok')
        self.assertEqual(integrity.changes(before, integrity.snapshot(self.repo)), [])

    def test_subdirectory_preserves_start_and_whole_tree(self):
        sub = self.repo / 'sub'
        sub.mkdir()
        (sub / 'tracked').touch()
        _git(self.repo, 'add', 'sub')
        scope = integrity.scope_digest({'repo': str(self.repo), 'base_sha': None})
        result = self.cli(sys.executable, '-B', '-c',
                          "import os; print(os.getcwd()); print(open('../app.py').read().strip())", cwd=sub)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stderr)
        self.assertEqual(report['scope_digest'], scope)
        self.assertEqual(report['source_repo'], str(self.repo))
        self.assertEqual(Path(report['cwd']).name, 'sub')
        self.assertEqual(result.stdout.splitlines(), [report['cwd'], 'VALUE = 1'])
        ignored = self.repo / '.venv'
        ignored.mkdir()
        result = self.cli('git', 'status', cwd=ignored)
        self.assertEqual(result.returncode, 1)
        self.assertIn('starting directory', result.stderr)

    def test_git_environment_preserves_copy_history(self):
        _git(self.repo, 'commit', '--allow-empty', '-qm', 'second')
        shallow = self.root / 'shallow'
        shallow.write_text(_git(self.repo, 'rev-parse', 'HEAD') + '\n')
        overrides = dict(GIT_SHALLOW_FILE=str(shallow), GIT_REPLACE_REF_BASE='refs/other/',
                         GIT_NO_REPLACE_OBJECTS='1', GIT_QUARANTINE_PATH=str(self.root),
                         GIT_CONFIG=str(self.repo / '.git/config'))
        args = ('git', 'rev-list', '--count', 'HEAD')
        self.assertEqual(subprocess.check_output(args, cwd=self.repo, text=True,
                                                env={**os.environ, 'GIT_SHALLOW_FILE': str(shallow)}).strip(), '1')
        result = self.cli(*args, **overrides)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), '2')
        self.assertEqual(disposable.git_env({**overrides, 'KEEP': 'yes'}), {'KEEP': 'yes'})

    def test_crlf_checkout_stays_clean(self):
        _git(self.repo, 'config', 'core.autocrlf', 'true')
        _git(self.repo, 'config', 'core.safecrlf', 'warn')
        (self.repo / 'win').write_bytes(b'hello\r\n')
        _git(self.repo, 'add', 'win')
        _git(self.repo, 'commit', '-qm', 'windows')
        with disposable.create_disposable_copy(self.repo) as copy:
            self.assertEqual(_git(copy.path, 'status', '--porcelain'), '')
            self.assertEqual(_git(copy.path, 'config', 'core.safecrlf'), 'warn')
            (copy.path / 'win').write_bytes(b'changed\r\n')
            self.assertIn('M win', _git(copy.path, 'status', '--porcelain'))
            self.assertEqual(_git(self.repo, 'status', '--porcelain'), '')

    def test_local_boolean_overrides_shadowed_global_keyword(self):
        home = self.root / 'home'
        home.mkdir()
        (home / '.gitconfig').write_text('[core]\n\tautocrlf = input\n\tsafecrlf = warn\n')
        env = {'HOME': str(home), 'GIT_CONFIG_GLOBAL': str(home / '.gitconfig'), 'GIT_CONFIG_NOSYSTEM': '1'}
        local = self.repo / '.git/config'
        with mock.patch.dict(os.environ, env):
            _git(self.repo, 'config', 'core.autocrlf', 'true')
            _git(self.repo, 'config', 'core.safecrlf', 'false')
            (self.repo / 'win').write_bytes(b'hello\r\n')
            _git(self.repo, 'add', 'win')
            _git(self.repo, 'commit', '-qm', 'windows')
            base = local.read_text()
            for line, autocrlf, safecrlf in (('', 'true', 'false'),
                                             ('\tautocrlf\n', 'true', 'false'),
                                             ('\tautocrlf =\n', 'false', 'false')):
                with self.subTest(line=line):
                    local.write_text(base + ('[core]\n' + line if line else ''))
                    with disposable.create_disposable_copy(self.repo) as copy:
                        copied = str(copy.path / '.git/config')
                        self.assertEqual(_git(copy.path, 'config', '--file', copied, 'core.autocrlf'), autocrlf)
                        self.assertEqual(_git(copy.path, 'config', '--file', copied, 'core.safecrlf'), safecrlf)
                        if autocrlf == 'true':
                            self.assertEqual(_git(copy.path, 'status', '--porcelain'), '')

    def test_symlinked_tag_directory_refused(self):
        tags = self.repo / '.git/refs/tags'
        tags.rename(self.repo / '.git/mytags')
        tags.symlink_to('../mytags')
        _git(self.repo, 'tag', 'v1')
        self.assertEqual(_git(self.repo, 'tag', '-l'), 'v1')
        with self.assertRaisesRegex(Failed, 'symlink'):
            disposable.create_disposable_copy(self.repo, destination=self.dest)
        self.assertFalse(self.dest.exists())

    def test_pending_merge_refused_until_aborted(self):
        branch = _git(self.repo, 'branch', '--show-current')
        _git(self.repo, 'switch', '-qc', 'topic-copy')
        _git(self.repo, 'commit', '--allow-empty', '-qm', 'topic')
        _git(self.repo, 'switch', '-q', branch)
        _git(self.repo, 'merge', '--no-ff', '--no-commit', 'topic-copy')
        self.assertTrue((self.repo / '.git/MERGE_HEAD').exists())
        with self.assertRaisesRegex(Failed, 'MERGE_HEAD'):
            disposable.create_disposable_copy(self.repo, destination=self.dest)
        self.assertFalse(self.dest.exists())
        _git(self.repo, 'merge', '--abort')
        with disposable.create_disposable_copy(self.repo, destination=self.dest) as copy:
            self.assertEqual(_git(copy.path, 'rev-parse', 'HEAD'), _git(self.repo, 'rev-parse', 'HEAD'))

    def test_metadata_locks_and_concurrent_changes(self):
        ref = Path('.git') / _git(self.repo, 'symbolic-ref', 'HEAD')
        lock = Path(str(ref) + '.lock')
        (self.repo / lock).touch()
        (self.repo / 'important.lock').touch()
        with disposable.create_disposable_copy(self.repo, destination=self.dest) as copy:
            self.assertTrue((copy.path / ref).is_file())
            self.assertTrue((copy.path / 'important.lock').is_file())
            self.assertFalse((copy.path / lock).exists())
        original = disposable._copy_file_cow_or_bounded

        def add_object(src, *args, **kwargs):
            if src == self.repo / 'app.py':
                _git(self.repo, 'hash-object', '-w', 'app.py')
            return original(src, *args, **kwargs)

        (self.repo / 'app.py').write_text('new object\n')
        with mock.patch.object(disposable, '_copy_file_cow_or_bounded', side_effect=add_object):
            with self.assertRaisesRegex(Failed, 'retry'):
                disposable.create_disposable_copy(self.repo, destination=self.dest)
        self.assertFalse(self.dest.exists())

    def test_cleanup_read_only_tree_and_retry(self):
        sentinel = self.root / 'outside'
        sentinel.mkdir(mode=0o755)
        (sentinel / 'keep').write_text('safe')
        sentinel.chmod(0o555)
        self.addCleanup(sentinel.chmod, 0o755)
        mode = sentinel.stat().st_mode
        result = self.cli(sys.executable, '-B', '-c',
                          "from pathlib import Path; import sys; p = Path('ro/a'); "
                          "p.mkdir(parents=True); (p/'file').touch(); (p/'link').symlink_to(sys.argv[1]); "
                          "p.chmod(0o555); p.parent.chmod(0); sys.exit(3)", str(sentinel))
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn('cwd', json.loads(result.stderr))
        self.assertFalse(Path(json.loads(result.stderr)['cwd']).parent.exists())
        self.assertEqual(sentinel.stat().st_mode, mode)
        self.assertEqual((sentinel / 'keep').read_text(), 'safe')
        copy = disposable.create_disposable_copy(self.repo, destination=self.dest)
        with mock.patch.object(disposable.shutil, 'rmtree', side_effect=PermissionError('denied')):
            with self.assertRaisesRegex(Failed, 'cleanup failed'):
                copy.cleanup()
        self.assertTrue(copy.path.exists())
        copy.cleanup()
        self.assertFalse(copy.path.exists())

    def test_report_only_confirms_removal(self):
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report['source_repo'], str(self.repo))
        self.assertTrue(report['cwd_removed'])
        self.assertFalse(Path(report['cwd']).exists())


class IdleSleepGuardTests(unittest.TestCase):
    def test_repeated_start_and_start_after_close(self):
        with mock.patch.object(subprocess, 'Popen') as launch:
            child = launch.return_value
            child.poll.return_value = None
            guard = sleep_guard.prevent_idle_sleep(enabled=True, platform_name='darwin', caffeinate_bin='fake')
            started = guard.start()
            self.assertTrue(started['active'])
            self.assertEqual(guard.start(), started)
            with guard:
                launch.assert_called_once()
            guard.close()
            child.terminate.assert_called_once()
            child.wait.assert_called_once()
            closed = guard.start()
            launch.assert_called_once()
            self.assertFalse(closed['active'])
            self.assertIsNone(closed['pid'])
            self.assertEqual(closed['reason'], 'closed')

        with mock.patch.object(subprocess, 'Popen') as launch:
            launch.return_value.poll.return_value = 0
            with sleep_guard.prevent_idle_sleep(enabled=True, platform_name='darwin', caffeinate_bin='fake') as guard:
                self.assertFalse(guard.start()['active'])
                self.assertIsNone(guard.start()['pid'])
            launch.assert_called_once()
            launch.return_value.terminate.assert_not_called()

    def test_disabled_by_default_and_non_darwin_noop(self):
        self.assertFalse(sleep_guard.idle_sleep_requested({}))
        self.assertFalse(sleep_guard.idle_sleep_requested({sleep_guard.IDLE_SLEEP_ENV: '0'}))
        self.assertTrue(sleep_guard.idle_sleep_requested({sleep_guard.IDLE_SLEEP_ENV: '1'}))

        with mock.patch.object(subprocess, 'Popen') as popen:
            with sleep_guard.prevent_idle_sleep(enabled=False, platform_name='darwin') as guard:
                self.assertFalse(guard.status['active'])
                self.assertEqual(guard.status['reason'], 'disabled')
            for plat in ('linux', 'android'):
                with sleep_guard.prevent_idle_sleep(enabled=True, platform_name=plat) as guard:
                    self.assertFalse(guard.status['active'])
                    self.assertIn('Darwin-only', guard.status['reason'])
            popen.assert_not_called()

    def test_missing_or_failing_caffeinate_degrades_cleanly(self):
        with sleep_guard.prevent_idle_sleep(enabled=True, platform_name='darwin', caffeinate_bin='') as guard:
            self.assertFalse(guard.status['active'])
            self.assertIn('unavailable', guard.status['reason'])
        with mock.patch.object(subprocess, 'Popen', side_effect=OSError(errno.ENOENT, 'no such file')):
            with sleep_guard.prevent_idle_sleep(enabled=True, platform_name='darwin', caffeinate_bin='/missing') as guard:
                self.assertFalse(guard.status['active'])
                self.assertIn('launch failed', guard.status['reason'])

    @unittest.skipUnless(platform_policy.is_darwin() and os.access('/usr/bin/caffeinate', os.X_OK),
                         'Darwin caffeinate process-lifetime check')
    def test_darwin_caffeinate_starts_and_cleans_up_on_exit(self):
        with sleep_guard.prevent_idle_sleep(enabled=True) as guard:
            self.assertTrue(guard.status['active'])
            self.assertEqual(guard.status['mechanism'], 'darwin-caffeinate')
            child_pid = guard.status['pid']
            self.assertIsInstance(child_pid, int)
            info = procfs.process_info(child_pid)
            self.assertIsNotNone(info)
            self.assertNotEqual(info['state'], 'Z')
        self.assertFalse(guard.status['active'])
        after = procfs.process_info(child_pid)
        self.assertTrue(after is None or after['state'] == 'Z', f'caffeinate child leaked: {after}')


if __name__ == '__main__':
    unittest.main()
