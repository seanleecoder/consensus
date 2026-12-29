"""tools/install.py against a copied checkout and a disposable HOME.

Every case runs the real installer as a subprocess, never against the actual
home or this checkout's own agent-check link.
"""
import os
from pathlib import Path
import re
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
        rolled = self.install('--uninstall')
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

    def test_a_registered_antigravity_plugin_is_linked_and_uninstalled(self):
        (self.plugin / 'skills').mkdir(parents=True)
        (self.plugin / 'plugin.json').write_text('{"name": "agent-config"}\n')
        self.assertEqual(self.install().returncode, 0)
        self.assertLinked(self.plugin / 'skills/consensus')
        self.assertEqual(self.install('--uninstall').returncode, 0)
        for path in (self.claude, self.codex, self.plugin / 'skills/consensus'):
            self.assertFalse(os.path.lexists(path), path)
        self.assertTrue((self.plugin / 'plugin.json').is_file())
        self.assertEqual(self.install('--uninstall').returncode, 0)  # Safe to repeat.

    def test_uninstall_leaves_entries_that_are_not_this_checkout(self):
        def as_file(path):
            path.write_text('mine\n')

        def as_directory(path):
            path.mkdir()
            (path / 'SKILL.md').write_text('mine\n')

        def as_link(path):
            path.symlink_to(self.root)

        def as_dangling(path):
            path.symlink_to(self.root / 'gone/consensus')

        for change in (as_file, as_directory, as_link, as_dangling):
            with self.subTest(change=change.__name__):
                self.assertEqual(self.install().returncode, 0)
                self.claude.unlink()
                change(self.claude)
                before = self.claude.lstat()
                result = self.install('--uninstall')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('left alone', result.stdout)
                self.assertEqual(self.claude.lstat().st_ino, before.st_ino)
                self.assertFalse(os.path.lexists(self.codex))  # Continued past the skip.
                if change is as_directory:
                    shutil.rmtree(self.claude)
                else:
                    self.claude.unlink()

    def test_uninstall_from_another_checkout_keeps_the_links(self):
        self.assertEqual(self.install().returncode, 0)
        owner = self.checkout
        self.checkout = owner.with_name('other-consensus')
        shutil.copytree(owner, self.checkout, symlinks=True)
        self.assertEqual(self.install('--uninstall').returncode, 0)
        for path in (self.claude, self.codex):
            self.assertEqual(path.resolve(), owner.resolve())

    def test_foreign_entries_are_refused_before_any_change(self):
        for label, make in (('directory', lambda path: path.mkdir(parents=True)),
                            ('foreign link', lambda path: (path.parent.mkdir(parents=True, exist_ok=True),
                                                           path.symlink_to(self.root))),
                            ('dangling link', lambda path: path.symlink_to(self.root / 'gone/consensus'))):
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
        self.assertEqual(result.returncode, 1)
        self.assertIn('consult: agent-check is missing', result.stderr)
        self.assertIn('tools/install.py', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def consult(self, *args):
        return subprocess.run([sys.executable, '-I', '-B', str(self.checkout / 'consult.py'), *args],
                              input='', capture_output=True, text=True, timeout=30,
                              env={**os.environ, 'XDG_STATE_HOME': str(self.root / 'state')})

    def test_version_and_an_agent_check_that_is_too_old(self):
        self.assertEqual(self.install().returncode, 0)
        result = self.consult('--version')
        version = re.search(r"^VERSION = '(.+)'$", (self.checkout / 'consensus_core/config.py').read_text(), re.M)[1]
        self.assertEqual((result.returncode, result.stdout), (0, f'consensus {version}\n'), result.stderr)
        helper = self.root / 'src dir/agent-check/lib/check_env.py'
        source = helper.read_text()
        line = next(row for row in source.splitlines() if row.startswith('VERSION = '))
        for replacement, accepted in (("VERSION = '0.1.0'", False), ('', False), ("VERSION = '0.2.0'", True),
                                      ("VERSION = '0.10.0'", True)):
            with self.subTest(version=replacement):
                helper.write_text(source.replace(line, replacement, 1))
                result = self.consult('list')
                self.assertEqual(result.returncode, 0 if accepted else 1, result.stderr)
                self.assertNotIn('Traceback', result.stderr)
                if not accepted:
                    self.assertIn('consensus needs 0.2.0 or newer', result.stderr)

    def test_another_import_error_keeps_its_traceback(self):
        self.assertEqual(self.install().returncode, 0)
        (self.checkout / 'consensus_core/timing.py').write_text('import no_such_module\n')
        with (self.checkout / 'consensus_core/errors.py').open('a') as out:
            out.write('from . import timing\n')
        result = self.consult('list')
        self.assertIn('Traceback', result.stderr)
        self.assertIn('no_such_module', result.stderr)

    def test_an_old_python_is_refused_before_anything_else(self):
        for script in ('consult.py', 'tools/install.py'):
            with self.subTest(script=script):
                code = ('import runpy, sys; sys.version_info = (3, 10, 9, "final", 0); '
                        'sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name="__main__")')
                result = subprocess.run([sys.executable, '-I', '-B', '-c', code, str(self.checkout / script)],
                                        input='', capture_output=True, text=True, timeout=30,
                                        env={**os.environ, 'HOME': str(self.home)})
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('needs Python 3.11 or newer', result.stderr)
                self.assertNotIn('Traceback', result.stderr)
                self.assertFalse(self.claude.is_symlink())


if __name__ == '__main__':
    unittest.main()
