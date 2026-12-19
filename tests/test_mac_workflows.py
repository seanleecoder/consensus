"""Offline tests for Stage 5 Mac workflow helpers: disposable copies and idle-sleep guard."""
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from consensus_core import disposable, integrity, platform_policy, sleep_guard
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
                _git(copy.path, 'commit', '-qm', 'disposable write')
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


class IdleSleepGuardTests(unittest.TestCase):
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
