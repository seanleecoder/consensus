"""Offline tests for tools/platform_check.py, platform_policy and Darwin process observation."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from unittest import mock

from consensus_core import agy_qualifications, antigravity, config, grok, platform_policy
from consensus_core.errors import Failed
from tests import procfs
from tools import platform_check


class PlatformPolicyTests(unittest.TestCase):
    def test_policies_never_equate_darwin_or_flags_with_effective_isolation(self):
        for provider in config.PROVIDERS:
            with self.subTest(provider=provider):
                p = platform_policy.provider_policy(provider, 'ask', role='counterpart', platform_name='darwin')
                self.assertIn(p['workflow_status'], platform_policy.WORKFLOW_STATES)
                self.assertNotEqual(p['isolation_enforcement'], 'enforced-by-qualified-broker')
        # Antigravity verified workflows stay blocked on Darwin and Linux; only Android has a broker path.
        for plat in ('darwin', 'linux'):
            p = platform_policy.provider_policy('antigravity', 'review', role='counterpart',
                                                platform_name=plat, verify=True)
            self.assertFalse(p['supported'])
            self.assertEqual(p['workflow_status'], 'blocked')
            self.assertIn('no qualified backend', p['blocked_reason'])
        android_v = platform_policy.provider_policy('antigravity', 'review', role='counterpart',
                                                    platform_name='android', verify=True)
        self.assertTrue(android_v['supported'])
        self.assertEqual(android_v['isolation_enforcement'], 'enforced-by-qualified-broker')
        self.assertEqual(android_v['workflow_status'], 'blocked')  # Blocked until receipt matches.

    def test_antigravity_driver_policy_distinguishes_supported_and_blocked_phases(self):
        for plat in ('darwin', 'linux', 'android'):
            for phase in ('plan', 'debug', 'respond-candidate-only'):
                p = platform_policy.provider_policy('antigravity', phase, role='driver', platform_name=plat)
                self.assertTrue(p['supported'], (plat, phase))
                self.assertEqual(p['isolation_mechanism'], 'outer-driver-no-headless-agy')
            for phase in ('review', 'respond-discover'):
                p = platform_policy.provider_policy('antigravity', phase, role='driver', platform_name=plat)
                self.assertFalse(p['supported'], (plat, phase))
                self.assertEqual(p['workflow_status'], 'blocked')

    def test_android_guidance_is_conditional(self):
        self.assertTrue(platform_policy.android_guidance_applicable('android'))
        self.assertFalse(platform_policy.android_guidance_applicable('darwin', has_android_api=False))
        self.assertFalse(platform_policy.android_guidance_applicable('linux', has_android_api=False))
        codex_android = platform_policy.provider_policy('codex', 'ask', platform_name='android')
        codex_darwin = platform_policy.provider_policy('codex', 'ask', platform_name='darwin')
        self.assertEqual(codex_android['isolation_enforcement'], 'not-enforced-on-platform')
        self.assertEqual(codex_darwin['isolation_enforcement'], 'unverified-cli-sandbox')
        self.assertFalse(any('Termux' in note for note in codex_darwin['notes']))

    def test_path_identity_handles_symlinks_private_aliases_and_missing_descendants(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / 'RealDir'
            real.mkdir()
            alias = root / 'alias-dir'
            alias.symlink_to(real)
            missing_a = alias / 'future/sub/run'
            missing_b = real / 'future/sub'
            self.assertTrue(platform_policy.path_within(missing_a, real))
            self.assertTrue(platform_policy.path_within(missing_a, missing_b))
            self.assertTrue(platform_policy.paths_overlap(missing_a, missing_b))
            self.assertEqual(platform_policy.relative_within(missing_a, real), Path('future/sub/run'))
            self.assertTrue(platform_policy.same_location(alias / 'future', real / 'future'))
            sibling = root / 'OtherDir'
            sibling.mkdir()
            self.assertFalse(platform_policy.paths_overlap(missing_a, sibling))

    def test_missing_descendant_case_folding_respects_volume_case_sensitivity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = root / 'FutureDir/child'
            b = root / 'futuredir'
            with mock.patch.object(platform_policy, 'volume_case_insensitive', return_value=False):
                self.assertFalse(platform_policy.path_within(a, b))
                self.assertFalse(platform_policy.paths_overlap(a, b))
            with mock.patch.object(platform_policy, 'volume_case_insensitive', return_value=True):
                self.assertTrue(platform_policy.path_within(a, b))
                self.assertTrue(platform_policy.paths_overlap(a, b))
                self.assertEqual(platform_policy.relative_within(a, b), Path('child'))
            # Unknown sensitivity: conservative overlap check refuses, non-conservative allowance does not widen.
            with mock.patch.object(platform_policy, 'volume_case_insensitive', return_value=None):
                self.assertFalse(platform_policy.path_within(a, b, conservative=False))
                self.assertTrue(platform_policy.paths_overlap(a, b))

    def test_case_insensitive_volume_identity_and_exact_directory_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            readme = root / 'README.md'
            readme.write_text('hello\n')
            lower = root / 'readme.md'
            self.assertTrue(platform_policy.exact_directory_entry(root, 'README.md'))
            self.assertFalse(platform_policy.exact_directory_entry(root, 'readme.md'))
            if platform_policy.volume_case_insensitive(root) is True:
                self.assertTrue(os.path.samefile(readme, lower))
                self.assertTrue(platform_policy.same_location(readme, lower))
                self.assertEqual(platform_policy.canonical_path(lower).name, 'README.md')
                # Nested missing path under a case-variant existing parent matches via samestat.
                sub = root / 'CaseDir'
                sub.mkdir()
                self.assertTrue(platform_policy.path_within(root / 'casedir/missing/file', sub))
                self.assertEqual(platform_policy.relative_within(root / 'casedir/missing/file', sub),
                                 Path('missing/file'))

    def test_unicode_exact_directory_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nfc = 'caf\u00e9.py'
            nfd = unicodedata.normalize('NFD', nfc)
            self.assertNotEqual(nfc, nfd)
            (root / nfc).write_text('x = 1\n')
            actual = next(iter(os.listdir(root)))
            other = nfd if actual == nfc else nfc
            self.assertTrue(platform_policy.exact_directory_entry(root, actual))
            self.assertFalse(platform_policy.exact_directory_entry(root, other))

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root ignores directory permissions')
    def test_ambiguous_unreadable_ancestor_is_not_silently_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            locked = root / 'locked'
            locked.mkdir()
            inner = locked / 'inner'
            inner.mkdir()
            locked.chmod(0)
            try:
                with self.assertRaises(OSError):
                    platform_policy.path_within(inner / 'child', root / 'other')
            finally:
                locked.chmod(0o700)

    def test_antigravity_config_canonicalizes_symlinked_home_and_tmpdir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            real_home = root / 'real-home'
            (real_home / '.gemini/antigravity-cli').mkdir(parents=True)
            link_home = root / 'link-home'
            link_home.symlink_to(real_home)
            real_tmp = root / 'deep/nested/real-tmp'
            real_tmp.mkdir(parents=True)
            link_tmp = root / 'link-tmp'
            link_tmp.symlink_to(real_tmp)
            with mock.patch.dict(os.environ, {'HOME': str(link_home)}):
                flags = antigravity.antigravity_config(link_tmp)
            base = Path(flags[1])
            rel = flags[3]
            self.assertEqual(base, platform_policy.canonical_path(real_tmp))
            self.assertEqual((base / rel).resolve(), platform_policy.canonical_path(real_home / '.gemini/antigravity-cli'))

    def test_grok_and_qualification_overlap_checks_catch_case_and_symlink_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / 'MyRepo'
            repo.mkdir()
            state_alias = root / 'repo-link'
            state_alias.symlink_to(repo)
            with self.assertRaisesRegex(Failed, 'outside the repository'):
                grok.check_checkout(repo, state_alias / 'state')
            with self.assertRaisesRegex(Failed, 'cover the checkout'):
                grok.check_checkout(state_alias / 'sub', repo)
            with mock.patch.dict(os.environ, {'XDG_STATE_HOME': str(root / 'state')}):
                qual_dir = agy_qualifications.directory()
                with mock.patch.object(platform_policy, 'volume_case_insensitive', return_value=True):
                    variant = Path(str(qual_dir).replace('agy-qualification', 'AGY-QUALIFICATION'))
                    with self.assertRaisesRegex(Failed, 'overlaps the local qualification'):
                        agy_qualifications.check_grants((variant,))


class PlatformCheckToolTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='pcheck-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.repo = self.root / 'repo'
        self.repo.mkdir()

    def make_cli(self, name, version, help_text):
        path = self.bin / name
        path.write_text(
            f'#!{sys.executable}\n'
            'import sys\n'
            'if "--version" in sys.argv:\n'
            f'    print({version!r})\n'
            'elif "--help" in sys.argv:\n'
            f'    print({help_text!r})\n'
            'else:\n'
            '    raise SystemExit(99)\n'
        )
        path.chmod(0o700)
        return path

    def test_report_is_model_free_creates_no_state_and_separates_statuses(self):
        self.make_cli('claude', '2.1.348 (Claude Code)', '--permission-mode --settings --tools --json-schema')
        self.make_cli('codex', 'codex-cli 0.178.0', 'exec review sandbox --output-schema')
        self.make_cli('agy', '1.5.32', '--sandbox --agent --conversation --settings --json-schema')
        self.make_cli('grok', '2.0.21', '--sandbox --tools --deny inspect')

        # Link claude & antigravity plugin to checkout, leave codex absent and grok dangling.
        (self.home / '.claude/skills').mkdir(parents=True)
        (self.home / '.claude/skills/consensus').symlink_to(platform_check.REPO)
        plugin = self.home / '.gemini/config/plugins/agent-config'
        (plugin / 'skills').mkdir(parents=True)
        (plugin / 'plugin.json').write_text('{"name": "agent-config"}\n')
        (plugin / 'skills/consensus').symlink_to(platform_check.REPO)
        (self.home / '.grok/skills').mkdir(parents=True)
        (self.home / '.grok/skills/consensus').symlink_to(self.root / 'nowhere')
        (self.home / '.gemini/antigravity-cli').mkdir(parents=True)

        state_home = self.root / 'never-created-state'
        env = {
            'HOME': str(self.home),
            'PATH': f'{self.bin}:{os.environ.get("PATH", "")}',
            'XDG_STATE_HOME': str(state_home),
            'TMPDIR': str(self.root),
            'LANG': 'en_US.UTF-8',
            'CLAUDECODE': '1',
        }
        report = platform_check.collect_report(env=env, home=self.home, repo=self.repo, plat='darwin', probe_cli=True)
        self.assertEqual(report['model_calls'], 0)
        self.assertFalse(report['settings_modified'])
        self.assertFalse(state_home.exists(), 'platform_check must not create state directories')

        # Host & provenance.
        self.assertEqual(report['host']['platform'], 'darwin')
        self.assertFalse(report['host']['android_guidance_applicable'])
        self.assertTrue(report['host']['agent_check']['available'])
        self.assertIn('lib/check_env.py', report['host']['agent_check']['lib_helpers'])
        self.assertEqual(report['host']['agent_check']['guidance_template'], 'check-guidance.md.in')

        # CLIs report advertised flags without claiming qualification.
        self.assertIn('--sandbox', report['clis']['antigravity']['advertised_flags'])
        self.assertEqual(report['clis']['antigravity']['version'], '1.5.32')
        self.assertEqual(report['clis']['codex']['version'], 'codex-cli 0.178.0')

        # Skill discovery.
        self.assertEqual(report['skill_discovery']['claude']['status'], 'linked-to-checkout')
        self.assertEqual(report['skill_discovery']['codex']['status'], 'absent')
        self.assertEqual(report['skill_discovery']['grok']['status'], 'dangling')
        self.assertTrue(report['skill_discovery']['antigravity_plugin']['plugin_json_present'])
        self.assertEqual(report['skill_discovery']['antigravity_plugin']['status'], 'linked-to-checkout')

        # Launch context records presence without secrets.
        self.assertEqual(report['launch_context']['detected_driver'], 'claude')
        self.assertFalse(report['launch_context']['driver_inference_ambiguous'])
        self.assertTrue(report['launch_context']['login_directories_present']['antigravity'])
        self.assertFalse(report['launch_context']['login_directories_present']['codex'])

        # Workflows separate advertised/observed/qualified/blocked.
        agy_driver = report['workflows']['driver']['antigravity']
        self.assertEqual(agy_driver['plan']['status'], 'observed')
        self.assertEqual(agy_driver['debug']['status'], 'observed')
        self.assertEqual(agy_driver['respond-candidate-only']['status'], 'observed')
        self.assertEqual(agy_driver['review']['status'], 'blocked')
        self.assertEqual(agy_driver['respond-discover']['status'], 'blocked')

        agy_cp = report['workflows']['counterpart']['antigravity']
        self.assertEqual(agy_cp['plan']['status'], 'observed')
        self.assertIn('read-only-isolation-unverified', agy_cp['plan']['observed'])
        self.assertFalse(agy_cp['plan']['qualified'])
        self.assertEqual(agy_cp['review-verify']['status'], 'blocked')
        self.assertEqual(agy_cp['respond']['status'], 'blocked')
        self.assertEqual(agy_cp['respond-discover']['status'], 'blocked')

        # Human-readable summary renders cleanly.
        summary = platform_check.format_summary(report)
        self.assertIn('antigravity', summary)
        self.assertIn('blocked', summary)

    def test_missing_agy_keeps_antigravity_outer_driver_unblocked_and_counterpart_blocked(self):
        self.make_cli('claude', '2.1.348', '--tools')
        env = {'HOME': str(self.home), 'PATH': str(self.bin), 'XDG_STATE_HOME': str(self.root / 'state')}
        report = platform_check.collect_report(env=env, home=self.home, repo=self.repo, plat='linux', probe_cli=True)
        self.assertFalse(report['clis']['antigravity']['found'])
        self.assertEqual(report['workflows']['driver']['antigravity']['plan']['status'], 'advertised')
        self.assertEqual(report['workflows']['counterpart']['antigravity']['plan']['status'], 'blocked')

    def test_android_elf_grok_is_reported_blocked(self):
        elf = self.bin / 'grok'
        elf.write_bytes(b'\x7fELF\x02\x01\x01\x00' + b'\x00' * 16)
        elf.chmod(0o700)
        env = {'HOME': str(self.home), 'PATH': str(self.bin), 'XDG_STATE_HOME': str(self.root / 'state')}
        report = platform_check.collect_report(env=env, home=self.home, repo=self.repo, plat='android', probe_cli=False)
        self.assertTrue(report['clis']['grok']['elf_binary'])
        self.assertEqual(report['workflows']['driver']['grok']['plan']['status'], 'blocked')
        self.assertEqual(report['workflows']['counterpart']['grok']['plan']['status'], 'blocked')
        self.assertTrue(report['host']['android_guidance_applicable'])

    def test_cli_entrypoint_json_output(self):
        buf = io.StringIO()
        with mock.patch('sys.stdout', buf):
            code = platform_check.main(['--json', '--no-cli-probe', '--repo', str(self.repo)])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data['format'], 1)
        self.assertEqual(data['model_calls'], 0)


class ProcessObservationTests(unittest.TestCase):
    @unittest.skipUnless(procfs.supported(), 'needs process observation')
    def test_live_group_session_children_zombie_and_exit_controls(self):
        me = procfs.process_info(os.getpid())
        self.assertIsNotNone(me)
        self.assertEqual(me['pid'], os.getpid())
        self.assertEqual(me['parent'], os.getppid())
        self.assertEqual(me['group'], os.getpgid(0))
        self.assertEqual(me['session'], os.getsid(0))
        self.assertTrue(me['start'])
        self.assertNotEqual(me['state'], 'Z')

        # Live child in its own process group vs escaped session.
        for label, kwargs in (('own-group', {'process_group': 0}), ('escaped-session', {'start_new_session': True})):
            with self.subTest(label=label):
                child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(30)'])
                other = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(30)'], **kwargs)
                try:
                    children = procfs.direct_children(os.getpid())
                    self.assertIn(child.pid, children)
                    self.assertIn(other.pid, children)
                    c_info = procfs.process_info(child.pid)
                    o_info = procfs.process_info(other.pid)
                    self.assertIsNotNone(c_info)
                    self.assertIsNotNone(o_info)
                    self.assertEqual(o_info['group'], other.pid)
                    if label == 'escaped-session':
                        self.assertEqual(o_info['session'], other.pid)
                        self.assertNotEqual(o_info['session'], me['session'])
                    else:
                        self.assertEqual(o_info['session'], me['session'])
                    # Consistent birth identity across repeated queries.
                    self.assertEqual(procfs.process_info(other.pid)['start'], o_info['start'])
                finally:
                    for p in (child, other):
                        p.terminate()
                        p.wait(timeout=10)
                # After wait(), reaped child is absent (None).
                self.assertIsNone(procfs.process_info(other.pid))

        # Zombie control: exited but unwaited child must be classified 'Z' with birth identity.
        zombie = subprocess.Popen([sys.executable, '-I', '-c', 'pass'])
        try:
            deadline = time.monotonic() + 5
            z_info = None
            while time.monotonic() < deadline:
                z_info = procfs.process_info(zombie.pid)
                if z_info and z_info['state'] == 'Z':
                    break
                time.sleep(0.05)
            self.assertIsNotNone(z_info)
            self.assertEqual(z_info['state'], 'Z')
            self.assertTrue(z_info['start'])
        finally:
            zombie.wait(timeout=10)
        self.assertIsNone(procfs.process_info(zombie.pid))

    def test_ambiguous_darwin_observation_raises_error_never_returns_none(self):
        if sys.platform != 'darwin':
            self.skipTest('Darwin-only ambiguity control')
        fake_kinfo = {'pid': os.getpid(), 'stat': 2, 'parent': os.getppid(),
                      'group': os.getpgid(0), 'start': '1.000000'}
        with (mock.patch.object(procfs, '_darwin_bsdinfo', return_value=(None, 0)),
              mock.patch.object(procfs, '_darwin_kinfo_proc', return_value=fake_kinfo)):
            with self.assertRaises(procfs.ProcessObservationError):
                procfs.process_info(os.getpid())


if __name__ == '__main__':
    unittest.main()
