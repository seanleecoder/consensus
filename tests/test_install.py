"""tools/install.py against a copied checkout and a disposable HOME.

Every case runs the real installer as a subprocess, never against the actual
home or this checkout's own agent-check link.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
AGENT_CHECK = (REPO / 'agent-check').resolve()


class Install(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='ci-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / 'home'
        self.home.mkdir()
        # A copied checkout with a space in its path, beside a copied agent-check.
        self.checkout = self.root / 'src dir/consensus'
        shutil.copytree(REPO, self.checkout, symlinks=True,
                        ignore=shutil.ignore_patterns('.git', '__pycache__', 'agent-check', 'tests'))
        shutil.copytree(AGENT_CHECK, self.root / 'src dir/agent-check',
                        ignore=shutil.ignore_patterns('.git', '__pycache__', 'tests'))
        self.claude = self.home / '.claude/skills/consensus'
        self.codex = self.home / '.agents/skills/consensus'
        self.plugin = self.home / '.gemini/config/plugins/agent-config'
        self.backup = self.home / '.local/state/consensus/install-backup-v2.json'
        self.legacy_backup = self.backup.with_name('install-backup.json')
        # agent-config's old canonical copy, gone after the split: a dangling link.
        self.old = self.root / 'agent-config/toolkit/skills/consensus'

    def install(self, *args, **env):
        environment = {**os.environ, 'HOME': str(self.home)}
        environment.pop('AGENT_CHECK_ROOT', None)
        environment.update(env)
        return subprocess.run([sys.executable, '-B', '-I', str(self.checkout / 'tools/install.py'), *args],
                              env=environment, capture_output=True, text=True, timeout=30)

    def assertLinked(self, path):
        self.assertTrue(path.is_symlink(), path)
        self.assertEqual(path.resolve(), self.checkout.resolve())

    def test_fresh_install_links_agent_check_and_both_harnesses(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.checkout / 'agent-check').resolve(), (self.root / 'src dir/agent-check').resolve())
        self.assertLinked(self.claude)
        self.assertLinked(self.codex)
        self.assertFalse((self.plugin / 'skills/consensus').exists())  # no plugin registered: skipped
        again = self.install()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn('unchanged', again.stdout)

    def test_grok_skill_link_only_when_grok_is_installed(self):
        grok = self.home / '.grok/skills/consensus'
        self.assertEqual(self.install().returncode, 0)
        self.assertFalse((self.home / '.grok').exists())  # Never creates Grok's home.
        (self.home / '.grok').mkdir()
        (self.home / '.grok/config.toml').write_text('[ui]\n')
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLinked(grok)
        self.assertEqual(sorted(p.name for p in (self.home / '.grok').iterdir()), ['config.toml', 'skills'])
        rolled = self.install('--rollback')
        self.assertEqual(rolled.returncode, 0, rolled.stderr)
        self.assertFalse(os.path.lexists(grok))
        self.assertEqual((self.home / '.grok/config.toml').read_text(), '[ui]\n')

    def test_a_foreign_grok_skill_entry_is_refused_before_any_change(self):
        grok = self.home / '.grok/skills/consensus'
        grok.mkdir(parents=True)
        result = self.install()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('refusing to replace a non-link entry', result.stderr + result.stdout)
        self.assertFalse(os.path.lexists(self.claude))
        self.assertTrue(grok.is_dir() and not grok.is_symlink())

    def test_the_installed_skill_runs_from_another_repository(self):
        self.assertEqual(self.install().returncode, 0)
        other = self.root / 'other'
        subprocess.run(['git', 'init', '-q', str(other)], check=True)
        env = {**os.environ, 'HOME': str(self.home), 'XDG_STATE_HOME': str(self.root / 'state')}
        for args in (['list'], ['new', '--help']):
            with self.subTest(args=args):
                result = subprocess.run([sys.executable, '-I', '-B', str(self.claude / 'consult.py'), *args],
                                        cwd=other, env=env, input='', capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_upgrade_replaces_old_agent_config_links_and_rollback_restores_them(self):
        self.claude.parent.mkdir(parents=True)
        self.claude.symlink_to(self.old)  # dangling, as after the agent-config change
        self.codex.parent.mkdir(parents=True)
        self.codex.symlink_to(self.old)
        (self.plugin / 'skills').mkdir(parents=True)
        (self.plugin / 'plugin.json').write_text('{"name": "agent-config"}\n')
        (self.plugin / 'skills/consensus').symlink_to(self.old)
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in (self.claude, self.codex, self.plugin / 'skills/consensus'):
            self.assertLinked(path)
        backup = json.loads(self.backup.read_text())
        self.assertEqual((backup['format'], backup['checkout']), (2, str(self.checkout.resolve())))
        self.assertEqual(set(backup['links'].values()), {str(self.old)})
        # A reinstall keeps the original record.
        self.assertEqual(self.install().returncode, 0)
        rollback = self.install('--rollback')
        self.assertEqual(rollback.returncode, 0, rollback.stderr)
        for path in (self.claude, self.codex, self.plugin / 'skills/consensus'):
            self.assertEqual(os.readlink(path), str(self.old))
        self.assertFalse(self.backup.exists())

    def test_rollback_removes_fresh_links_and_leaves_changed_ones(self):
        self.assertEqual(self.install().returncode, 0)
        self.codex.unlink()
        self.codex.symlink_to(self.root)  # someone changed it after the install
        result = self.install('--rollback')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.claude.is_symlink() or self.claude.exists())
        self.assertEqual(os.readlink(self.codex), str(self.root))
        self.assertNotEqual(self.install('--rollback').returncode, 0)  # nothing left to roll back

    def test_rollback_keeps_entries_changed_after_install_and_continues(self):
        def as_file(path):
            path.unlink()
            path.write_text('mine\n')

        def as_directory(path):
            path.unlink()
            path.mkdir()
            (path / 'SKILL.md').write_text('mine\n')

        for label, change in (('regular file', as_file), ('directory', as_directory), ('absent', Path.unlink)):
            with self.subTest(label=label):
                for path in (self.claude, self.codex):
                    if path.is_symlink() or path.is_file():
                        path.unlink()
                    elif path.exists():
                        shutil.rmtree(path)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.symlink_to(self.old)
                result = self.install()
                self.assertEqual(result.returncode, 0, result.stderr)
                change(self.claude)
                before = (self.claude.read_text() if self.claude.is_file()
                          else sorted(os.listdir(self.claude)) if self.claude.is_dir() else None)
                rollback = self.install('--rollback')
                self.assertEqual(rollback.returncode, 0, rollback.stderr)
                self.assertIn('left alone', rollback.stdout)
                self.assertFalse(self.claude.is_symlink())  # nothing restored over or into it
                after = (self.claude.read_text() if self.claude.is_file()
                         else sorted(os.listdir(self.claude)) if self.claude.is_dir() else None)
                self.assertEqual(after, before)
                self.assertEqual(os.path.lexists(self.claude), label != 'absent')
                self.assertEqual(os.readlink(self.codex), str(self.old))  # rollback continued past the skip
                self.assertEqual([p.name for p in self.claude.parent.iterdir() if 'install-tmp' in p.name], [])
                self.assertFalse(self.backup.exists())

    def test_a_failed_record_write_keeps_the_previous_record(self):
        # The second record publication fails half-way through writing its content (as on
        # ENOSPC), after the first link has already been replaced.
        inject = (
            'import errno, io, runpy, sys\n'
            'real, opened = io.open, []\n'
            'class Partial:\n'
            '    def __init__(self, f): self.f = f\n'
            '    def write(self, data):\n'
            '        self.f.write(data[:len(data) // 2]); self.f.flush()\n'
            '        raise OSError(errno.ENOSPC, "injected: no space left on device")\n'
            '    def __enter__(self): return self\n'
            '    def __exit__(self, *exc): self.f.close()\n'
            '    def __getattr__(self, name): return getattr(self.f, name)\n'
            'def fake(file, mode="r", *args, **kwargs):\n'
            '    f = real(file, mode, *args, **kwargs)\n'
            '    if "w" in mode:\n'
            '        opened.append(file)\n'
            '        if len(opened) == 2:\n'
            '            return Partial(f)\n'
            '    return f\n'
            'io.open = fake\n'
            'sys.argv = sys.argv[1:]\n'
            'runpy.run_path(sys.argv[0], run_name="__main__")\n')
        for path in (self.claude, self.codex):
            path.parent.mkdir(parents=True)
            path.symlink_to(self.old)
        environment = {**os.environ, 'HOME': str(self.home)}
        environment.pop('AGENT_CHECK_ROOT', None)
        failed = subprocess.run([sys.executable, '-B', '-I', '-c', inject, str(self.checkout / 'tools/install.py')],
                                env=environment, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('injected', failed.stderr)
        record = self.backup
        self.assertEqual(json.loads(record.read_text())['links'], {str(self.claude): str(self.old)})
        self.assertLinked(self.claude)
        self.assertEqual(os.readlink(self.codex), str(self.old))  # the second link was never changed
        self.assertEqual({p.name for p in record.parent.iterdir()}, {record.name, 'install.lock'})
        rollback = self.install('--rollback')
        self.assertEqual(rollback.returncode, 0, rollback.stderr)
        self.assertEqual(os.readlink(self.claude), str(self.old))

    def test_rollback_preserves_another_checkouts_record_and_resolves_legacy_ownership(self):
        self.claude.parent.mkdir(parents=True)
        relative = os.path.relpath(self.old, self.claude.parent)
        self.claude.symlink_to(relative)
        owner = self.checkout
        other = owner.with_name('other-consensus')
        shutil.copytree(owner, other, symlinks=True)
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.checkout = other
        self.addCleanup(setattr, self, 'checkout', owner)
        result = self.install('--rollback')
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('owned by', result.stderr)
        self.assertIn(str(owner), result.stderr)
        before = self.backup.read_bytes()
        self.assertFalse(self.legacy_backup.exists())  # The older installer only opened this name.
        self.assertEqual(self.claude.resolve(), owner)
        self.assertNotEqual(self.install().returncode, 0)
        self.assertEqual(self.backup.read_bytes(), before)
        self.checkout = owner

        # Crash after upgrading a flat map and before removing its old filename.
        previous = json.loads(before)['links']
        conflicting = json.dumps({**previous, str(self.claude): 'different'})
        self.legacy_backup.write_text(conflicting)
        result = self.install('--rollback')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('conflicting rollback records', result.stderr)
        self.assertEqual(self.backup.read_bytes(), before)
        self.assertEqual(self.legacy_backup.read_text(), conflicting)
        self.legacy_backup.write_text(json.dumps(previous))
        self.assertEqual(self.install('--rollback').returncode, 0)
        self.assertEqual(self.claude.readlink(), Path(relative))
        self.assertFalse(self.backup.exists() or self.legacy_backup.exists())

        # An older journal is usable with a single identifiable owner.
        self.legacy_backup.write_text(json.dumps(previous))
        self.claude.unlink()
        self.claude.symlink_to(owner)
        self.codex.symlink_to(other)
        result = self.install('--rollback')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('unconfirmed checkout ownership', result.stderr)
        self.assertEqual(json.loads(self.legacy_backup.read_text()), previous)
        self.codex.unlink()
        result = self.install('--rollback')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.claude.readlink(), Path(relative))
        self.assertFalse(self.backup.exists() or self.legacy_backup.exists())

    def test_rollback_identifies_an_original_link_after_a_failed_replacement(self):
        self.claude.parent.mkdir(parents=True)
        self.claude.symlink_to(self.old)
        install = self.checkout / 'tools/install.py'
        inject = (
            'import pathlib, runpy, sys\n'
            'script = sys.argv[1]\n'
            'real = pathlib.Path.symlink_to\n'
            'def fail_replace(path, *args, **kwargs):\n'
            '    if path.parent.name == "skills":\n'
            '        raise PermissionError("injected replacement failure")\n'
            '    return real(path, *args, **kwargs)\n'
            'pathlib.Path.symlink_to = fail_replace\n'
            'sys.argv = [script]\n'
            'runpy.run_path(script, run_name="__main__")\n')
        result = subprocess.run([sys.executable, '-I', '-B', '-c', inject, str(install)],
                                env={**os.environ, 'HOME': str(self.home), 'AGENT_CHECK_ROOT': str(AGENT_CHECK)},
                                capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('injected replacement failure', result.stderr)
        rollback = self.install('--rollback')
        self.assertEqual(rollback.returncode, 0, rollback.stderr)
        self.assertIn('already original', rollback.stdout)
        self.assertEqual(self.claude.readlink(), self.old)
        self.assertFalse(self.backup.exists())

    def test_foreign_entries_are_refused_before_any_change(self):
        for label, make in (('directory', lambda path: path.mkdir(parents=True)),
                            ('foreign link', lambda path: (path.parent.mkdir(parents=True, exist_ok=True),
                                                           path.symlink_to(self.root)))):
            with self.subTest(label=label):
                if self.codex.is_symlink():
                    self.codex.unlink()
                elif self.codex.exists():
                    self.codex.rmdir()
                make(self.codex)
                result = self.install()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('refusing', result.stderr)
                self.assertFalse(self.claude.is_symlink())  # nothing was linked
                self.assertFalse((self.checkout / 'agent-check').is_symlink())

    def test_missing_agent_check_is_named(self):
        result = self.install(AGENT_CHECK_ROOT=str(self.root / 'nowhere'))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('agent-check is missing', result.stderr)
        self.assertFalse(self.claude.is_symlink())
        # Without the link, the skill names the fix instead of failing on an import.
        result = subprocess.run([sys.executable, '-I', '-B', str(self.checkout / 'consult.py'), 'list'],
                                input='', capture_output=True, text=True, timeout=30,
                                env={**os.environ, 'XDG_STATE_HOME': str(self.root / 'state')})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('agent-check is missing', result.stderr)
        self.assertIn('tools/install.py', result.stderr)


if __name__ == '__main__':
    unittest.main()
