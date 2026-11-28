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
        backup = json.loads((self.home / '.local/state/consensus/install-backup.json').read_text())
        self.assertEqual(set(backup.values()), {str(self.old)})
        # A reinstall keeps the original record.
        self.assertEqual(self.install().returncode, 0)
        rollback = self.install('--rollback')
        self.assertEqual(rollback.returncode, 0, rollback.stderr)
        for path in (self.claude, self.codex, self.plugin / 'skills/consensus'):
            self.assertEqual(os.readlink(path), str(self.old))
        self.assertFalse((self.home / '.local/state/consensus/install-backup.json').exists())

    def test_rollback_removes_fresh_links_and_leaves_changed_ones(self):
        self.assertEqual(self.install().returncode, 0)
        self.codex.unlink()
        self.codex.symlink_to(self.root)  # someone changed it after the install
        result = self.install('--rollback')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.claude.is_symlink() or self.claude.exists())
        self.assertEqual(os.readlink(self.codex), str(self.root))
        self.assertNotEqual(self.install('--rollback').returncode, 0)  # nothing left to roll back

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
