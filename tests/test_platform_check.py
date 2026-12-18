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

    def test_explicit_platform_overrides_ignore_host_android_marker(self):
        # Simulate an Android Python interpreter exposing sys.getandroidapilevel.
        with mock.patch.object(sys, 'getandroidapilevel', lambda: 34, create=True):
            with mock.patch.object(sys, 'platform', 'linux'):
                self.assertEqual(platform_policy.platform_kind(), 'android')
                self.assertTrue(platform_policy.is_android())
                self.assertEqual(platform_policy.platform_kind('darwin'), 'darwin')
                self.assertFalse(platform_policy.is_android('darwin'))
                self.assertEqual(platform_policy.platform_kind('linux'), 'linux')
                self.assertFalse(platform_policy.is_android('linux'))
                self.assertEqual(platform_policy.platform_kind('linux', has_android_api=True), 'android')
                p = platform_policy.provider_policy('antigravity', 'review', platform_name='darwin', verify=True)
                self.assertFalse(p['supported'])
                self.assertEqual(p['platform'], 'darwin')

    def test_single_source_agy_driver_modes(self):
        self.assertIs(platform_policy.AGY_DRIVER_MODES, config.AGY_DRIVER_MODES)
        self.assertEqual(platform_policy.agy_driver_phases(), ('plan', 'debug', 'respond-candidate-only'))

    def test_darwin_f_getpath_buffer_fallback_special_files_and_hard_links(self):
        self.assertEqual(platform_policy._DARWIN_F_GETPATH_SIZE, 1024)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            d1, d2 = root / 'DirOne', root / 'DirTwo'
            d1.mkdir()
            d2.mkdir()
            regular = d1 / 'Single.txt'
            regular.write_text('solo\n')
            # Real Darwin canonical_path call succeeds without ValueError on Python 3.11-3.15.
            canon = platform_policy.canonical_path(regular)
            self.assertEqual(canon.name, 'Single.txt')
            # Fallback on ValueError and OSError preserves resolved path + missing suffix and closes fd.
            if sys.platform == 'darwin':
                missing = d1 / 'missing/leaf.txt'
                for exc in (ValueError('fcntl string arg too long'), OSError('EIO')):
                    opened, closed = [], []
                    real_open, real_close = os.open, os.close

                    def spy_open(p, *a, **kw):
                        fd = real_open(p, *a, **kw)
                        opened.append((Path(p), fd))
                        return fd

                    def spy_close(fd):
                        closed.append(fd)
                        return real_close(fd)

                    with (self.subTest(exc=type(exc).__name__),
                          mock.patch('fcntl.fcntl', side_effect=exc),
                          mock.patch('os.open', side_effect=spy_open),
                          mock.patch('os.close', side_effect=spy_close)):
                        result = platform_policy.canonical_path(missing)
                        self.assertEqual(result, missing.resolve())
                        self.assertTrue(opened)
                        self.assertEqual([fd for _, fd in opened], closed)

                # FIFO must never be opened by canonical_path; positive control opens regular file.
                fifo = d1 / 'pipe.fifo'
                os.mkfifo(fifo)
                opened_paths = []
                real_open = os.open

                def track_open(p, *a, **kw):
                    opened_paths.append(Path(p))
                    return real_open(p, *a, **kw)

                with mock.patch('os.open', side_effect=track_open):
                    self.assertEqual(platform_policy.canonical_path(regular).name, 'Single.txt')
                    self.assertTrue(any(p.name == 'Single.txt' for p in opened_paths),
                                    'positive control: single-link regular file uses F_GETPATH')
                    opened_paths.clear()
                    fifo_canon = platform_policy.canonical_path(fifo)
                    self.assertEqual(fifo_canon.name, 'pipe.fifo')
                    self.assertFalse(any(p.name == 'pipe.fifo' for p in opened_paths),
                                     'FIFO leaf must never be opened during path canonicalization')

            # Multiply-linked files in same and different parents keep their own selected names.
            link_a = d1 / 'Alpha.txt'
            link_b = d1 / 'Beta.txt'
            link_c = d2 / 'Gamma.txt'
            link_a.write_text('shared\n')
            os.link(link_a, link_b)
            os.link(link_a, link_c)
            self.assertEqual(platform_policy.canonical_path(link_a).name, 'Alpha.txt')
            self.assertEqual(platform_policy.canonical_path(link_b).name, 'Beta.txt')
            self.assertEqual(platform_policy.canonical_path(link_c).name, 'Gamma.txt')
            self.assertEqual(platform_policy.canonical_path(link_c).parent.name, 'DirTwo')
            if platform_policy.volume_case_insensitive(d1) is True:
                self.assertEqual(platform_policy.canonical_path(d1 / 'alpha.txt').name, 'Alpha.txt')
                self.assertEqual(platform_policy.canonical_path(d1 / 'beta.txt').name, 'Beta.txt')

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
                self.assertEqual(str(qual_dir).count('agy-qualification'), 1)
                variant = Path(str(qual_dir).replace('agy-qualification', 'AGY-QUALIFICATION'))
                self.assertNotEqual(variant, qual_dir)
                with mock.patch.object(platform_policy, 'volume_case_insensitive', return_value=True):
                    with self.assertRaisesRegex(Failed, 'overlaps the local qualification'):
                        agy_qualifications.check_grants((variant,))
                with mock.patch.object(platform_policy, 'volume_case_insensitive', return_value=False):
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

    def test_android_grok_probes_skip_elf_and_unreadable_but_probe_text_wrapper(self):
        # Direct ELF: default probe_cli=True must never spawn --version or --help.
        elf = self.bin / 'grok'
        elf.write_bytes(b'\x7fELF\x02\x01\x01\x00' + b'\x00' * 16)
        elf.chmod(0o700)
        env = {'HOME': str(self.home), 'PATH': str(self.bin), 'XDG_STATE_HOME': str(self.root / 'state')}
        with mock.patch.object(platform_check, '_run_readonly', return_value=(0, '2.0.21', '')) as run_spy:
            report = platform_check.collect_report(env=env, home=self.home, repo=self.repo, plat='android', probe_cli=True)
            self.assertEqual(run_spy.call_args_list, [])
        self.assertTrue(report['clis']['grok']['elf_binary'])
        self.assertIn('guarded wrapper', report['clis']['grok']['launcher_blocked_reason'])
        self.assertEqual(report['workflows']['driver']['grok']['plan']['status'], 'blocked')
        self.assertEqual(report['workflows']['counterpart']['grok']['plan']['status'], 'blocked')
        self.assertTrue(report['host']['android_guidance_applicable'])

        # Unreadable launcher: also blocked with zero subprocesses.
        with (mock.patch.object(platform_check, '_is_elf', return_value=None),
              mock.patch.object(platform_check, '_run_readonly', return_value=(0, '2.0.21', '')) as run_spy):
            report = platform_check.collect_report(env=env, home=self.home, repo=self.repo, plat='android', probe_cli=True)
            self.assertEqual(run_spy.call_args_list, [])
        self.assertEqual(report['workflows']['driver']['grok']['plan']['status'], 'blocked')
        self.assertEqual(report['workflows']['counterpart']['grok']['plan']['status'], 'blocked')

        # Positive control: readable fake text wrapper runs both --version and --help.
        elf.write_text('#!/bin/sh\necho wrapper\n')
        elf.chmod(0o700)
        with mock.patch.object(platform_check, '_run_readonly', return_value=(0, '2.0.21 --tools', '')) as run_spy:
            report = platform_check.collect_report(env=env, home=self.home, repo=self.repo, plat='android', probe_cli=True)
            flags = [call.args[0][1] for call in run_spy.call_args_list]
        self.assertEqual(flags, ['--version', '--help'])
        self.assertFalse(report['clis']['grok']['elf_binary'])
        self.assertEqual(report['workflows']['driver']['grok']['plan']['status'], 'observed')
        self.assertEqual(report['workflows']['counterpart']['grok']['plan']['status'], 'observed')

    def test_verified_respond_workflows_report_shell_access_for_claude_and_grok(self):
        env = {'HOME': str(self.home), 'PATH': str(self.bin), 'XDG_STATE_HOME': str(self.root / 'state')}
        report = platform_check.collect_report(env=env, home=self.home, repo=self.repo, plat='darwin', probe_cli=False)
        cp = report['workflows']['counterpart']
        expected = {
            'claude': ('claude-dontAsk-bash-allowlisted-env', 'claude-dontAsk-read-only-tools-allowlisted-env'),
            'grok': ('grok-shell-always-approve-deny-rules-staging', 'grok-read-only-no-shell-deny-rules-staging'),
        }
        for provider, (shell_mech, ro_mech) in expected.items():
            for wf in ('review-verify', 'respond', 'respond-discover'):
                policy = cp[provider][wf]['policy']
                self.assertEqual(policy['isolation_mechanism'], shell_mech, (provider, wf))
                self.assertEqual(policy['isolation_enforcement'], 'detection-tripwire-only', (provider, wf))
                if wf in ('respond', 'respond-discover'):
                    self.assertEqual(policy.get('policy_scope'), 'most-permissive-phase')
            # Read-only control stays read-only.
            plan_policy = cp[provider]['plan']['policy']
            self.assertEqual(plan_policy['isolation_mechanism'], ro_mech)
            self.assertEqual(plan_policy['isolation_enforcement'], 'read-only-tools-only')
        # Codex and Antigravity routing remain unchanged.
        self.assertEqual(cp['codex']['respond']['policy']['isolation_mechanism'], 'codex-read-only-never-approve')
        self.assertEqual(cp['antigravity']['respond']['status'], 'blocked')

    def test_scratch_diagnostics_guard_denied_paths_and_missing_tmpdir(self):
        # Missing default temporary directory when TMPDIR is unset: clean partial report, exit 0.
        env = {'HOME': str(self.home), 'PATH': str(self.bin), 'XDG_STATE_HOME': str(self.root / 'state')}
        with mock.patch.object(tempfile, 'gettempdir', side_effect=FileNotFoundError('No usable temporary directory')):
            report = platform_check.collect_report(env=env, home=self.home, repo=self.repo, plat='darwin', probe_cli=False)
            self.assertFalse(report['scratch']['tmpdir']['available'])
            self.assertIn('No usable temporary directory', report['scratch']['tmpdir']['error'])
            self.assertTrue(report['scratch']['state_root']['available'])
            summary = platform_check.format_summary(report)
            self.assertIn('tmpdir:', summary)
        # Healthy control with TMPDIR set.
        healthy = platform_check.collect_report(
            env={**env, 'TMPDIR': str(self.root)}, home=self.home, repo=self.repo, plat='darwin', probe_cli=False)
        self.assertTrue(healthy['scratch']['tmpdir']['available'])

        # Unusable TMPDIR values: missing path, dangling symlink and regular file are unavailable without creating files.
        missing_tmp = self.root / 'does-not-exist-tmp'
        dangling_tmp = self.root / 'dangling-tmp'
        dangling_tmp.symlink_to(self.root / 'no-such-target')
        file_tmp = self.root / 'regular-file-tmp'
        file_tmp.write_text('not a dir\n')
        for label, bad_tmp in (('missing', missing_tmp), ('dangling', dangling_tmp), ('file', file_tmp)):
            with self.subTest(tmpdir=label):
                report = platform_check.collect_report(
                    env={**env, 'TMPDIR': str(bad_tmp)}, home=self.home, repo=self.repo, plat='darwin', probe_cli=False)
                self.assertFalse(report['scratch']['tmpdir']['available'])
                self.assertTrue(report['scratch']['tmpdir']['error'])
        self.assertFalse(missing_tmp.exists())

        # Denied state parent: state_root unavailable and checkout overlap must be None (never False).
        if not (hasattr(os, 'geteuid') and os.geteuid() == 0):
            locked = self.root / 'locked-state'
            locked.mkdir()
            locked.chmod(0)
            try:
                bad_env = {'HOME': str(self.home), 'PATH': str(self.bin),
                           'XDG_STATE_HOME': str(locked / 'sub'), 'TMPDIR': str(self.root)}
                report = platform_check.collect_report(env=bad_env, home=self.home, repo=self.repo,
                                                       plat='darwin', probe_cli=False)
                self.assertFalse(report['scratch']['state_root']['available'])
                self.assertIsNone(report['scratch']['checkout']['state_overlaps_checkout'])
                self.assertTrue(report['scratch']['checkout']['overlap_error'])
                self.assertTrue(report['scratch']['tmpdir']['available'])
                self.assertIn('Scratch diagnostics:', platform_check.format_summary(report))
            finally:
                locked.chmod(0o700)

    def test_missing_agent_check_link_emits_parseable_report_and_nonzero_exit(self):
        copy = self.root / 'copied-checkout'
        shutil.copytree(platform_check.REPO, copy, symlinks=True,
                        ignore=shutil.ignore_patterns('.git', '__pycache__', 'agent-check', 'tests'))
        script = copy / 'tools/platform_check.py'
        state_home = self.root / 'never-created'
        env = {'HOME': str(self.home), 'PATH': str(self.bin), 'XDG_STATE_HOME': str(state_home),
               'TMPDIR': str(self.root)}
        for mode_label, link_setup in (('absent', lambda: None),
                                       ('dangling', lambda: (copy / 'agent-check').symlink_to(self.root / 'missing-ac'))):
            with self.subTest(mode=mode_label):
                if os.path.lexists(copy / 'agent-check'):
                    (copy / 'agent-check').unlink()
                link_setup()
                res = subprocess.run([sys.executable, '-I', '-B', str(script), '--json', '--no-cli-probe'],
                                     env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(res.returncode, 1, res.stderr)
                self.assertEqual(res.stderr, '')
                data = json.loads(res.stdout)
                self.assertFalse(data['host']['agent_check']['available'])
                self.assertEqual(data['model_calls'], 0)
                self.assertIn('tools/install.py', data['install_guidance'])
                text_res = subprocess.run([sys.executable, '-I', '-B', str(script), '--no-cli-probe'],
                                          env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(text_res.returncode, 1)
                self.assertIn('tools/install.py', text_res.stdout)
                self.assertFalse(state_home.exists())
        # Healthy control: link restored -> exit 0 and agent_check.available=True.
        if os.path.lexists(copy / 'agent-check'):
            (copy / 'agent-check').unlink()
        (copy / 'agent-check').symlink_to((platform_check.REPO / 'agent-check').resolve())
        ok = subprocess.run([sys.executable, '-I', '-B', str(script), '--json', '--no-cli-probe',
                             '--repo', str(self.repo)],
                            env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertTrue(json.loads(ok.stdout)['host']['agent_check']['available'])

    def test_unreadable_paths_keep_readiness_report_alive_and_fall_back_summary(self):
        # Healthy control link.
        (self.home / '.claude/skills').mkdir(parents=True)
        (self.home / '.claude/skills/consensus').symlink_to(platform_check.REPO)
        ok_skills = platform_check.inspect_skills(self.home, checkout=platform_check.REPO)
        self.assertEqual(ok_skills['claude']['status'], 'linked-to-checkout')
        self.assertTrue(ok_skills['claude']['resolves_to_checkout'])

        # Real unreadable target directory for a skill link: 3.13 raises ('error'), 3.15 sees 'dangling'.
        if not (hasattr(os, 'geteuid') and os.geteuid() == 0):
            denied = self.root / 'no-search'
            denied.mkdir()
            (denied / 'target').mkdir()
            (self.home / '.agents/skills').mkdir(parents=True)
            (self.home / '.agents/skills/consensus').symlink_to(denied / 'target')
            denied.chmod(0)
            try:
                skills = platform_check.inspect_skills(self.home, checkout=platform_check.REPO)
                self.assertIn(skills['codex']['status'], ('error', 'dangling'))
                self.assertFalse(skills['codex']['resolves_to_checkout'])
                self.assertEqual(skills['claude']['status'], 'linked-to-checkout')
            finally:
                denied.chmod(0o700)

        # Mocked path errors in inspect_host, inspect_skills and _classify_skill_link never crash report or summary.
        real_canon = platform_policy.canonical_path

        def fail_canon(path, *a, **kw):
            if str(path) in (sys.executable, str(platform_check.REPO)):
                raise PermissionError(13, 'denied', str(path))
            return real_canon(path, *a, **kw)

        env = {'HOME': str(self.home), 'PATH': str(self.bin), 'XDG_STATE_HOME': str(self.root / 'state'),
               'TMPDIR': str(self.root)}
        with mock.patch.object(platform_policy, 'canonical_path', side_effect=fail_canon):
            report = platform_check.collect_report(env=env, home=self.home, repo=self.repo,
                                                   plat='darwin', probe_cli=False)
        self.assertIsNone(report['host']['python']['resolved'])
        self.assertTrue(report['host']['python']['error'])
        self.assertEqual(report['skill_discovery']['claude']['status'], 'error')
        self.assertFalse(report['skill_discovery']['claude']['resolves_to_checkout'])
        summary = platform_check.format_summary(report)
        self.assertIn(sys.executable, summary)

    def test_multiline_agy_version_blocks_counterpart_but_leaves_driver_unchanged(self):
        env = {'HOME': str(self.home), 'PATH': str(self.bin), 'XDG_STATE_HOME': str(self.root / 'state'),
               'TMPDIR': str(self.root)}
        # Two-line output whose first line matches AGY_VERIFIED_VERSION must be rejected.
        self.make_cli('agy', f'{config.AGY_VERIFIED_VERSION}\nextra banner', '--sandbox --agent')
        bad = platform_check.collect_report(env=env, home=self.home, repo=self.repo, plat='darwin', probe_cli=True)
        self.assertIsNone(bad['clis']['antigravity']['version'])
        self.assertIn('cannot read the agy version', bad['clis']['antigravity']['probe_error'])
        for wf in ('plan', 'debug', 'review', 'respond-static'):
            entry = bad['workflows']['counterpart']['antigravity'][wf]
            self.assertEqual(entry['status'], 'blocked', wf)
            self.assertIn(bad['clis']['antigravity']['probe_error'], entry['blocked_reasons'])
        for wf in ('plan', 'debug', 'respond-candidate-only'):
            self.assertNotEqual(bad['workflows']['driver']['antigravity'][wf]['status'], 'blocked', wf)

        # Positive control: clean one-line version succeeds and leaves read-only counterpart workflows unblocked.
        self.make_cli('agy', '1.5.32', '--sandbox --agent')
        good = platform_check.collect_report(env=env, home=self.home, repo=self.repo, plat='darwin', probe_cli=True)
        self.assertEqual(good['clis']['antigravity']['version'], '1.5.32')
        self.assertIsNone(good['clis']['antigravity']['probe_error'])
        self.assertEqual(good['workflows']['counterpart']['antigravity']['plan']['status'], 'observed')

    def test_cli_entrypoint_json_output(self):
        buf = io.StringIO()
        with mock.patch('sys.stdout', buf):
            code = platform_check.main(['--json', '--no-cli-probe', '--repo', str(self.repo)])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data['format'], 1)
        self.assertEqual(data['model_calls'], 0)

    def test_plain_claude_counterpart_review_reports_native_review_policy(self):
        env = {'HOME': str(self.home), 'PATH': str(self.bin), 'XDG_STATE_HOME': str(self.root / 'state'),
               'TMPDIR': str(self.root)}
        for plat in ('darwin', 'linux', 'android'):
            with self.subTest(plat=plat):
                report = platform_check.collect_report(
                    env=env, home=self.home, repo=self.repo, plat=plat, probe_cli=False)
                cp = report['workflows']['counterpart']
                policy = cp['claude']['review']['policy']
                self.assertEqual(policy['phase'], 'native-review')
                self.assertEqual(policy['isolation_mechanism'], 'claude-code-review-git-read-allowlist')
                self.assertEqual(policy['isolation_enforcement'], 'unverified-cli-sandbox')
                self.assertEqual(policy.get('policy_scope'), 'most-permissive-phase')
                notes = ' '.join(policy['notes'])
                self.assertIn('Agent', notes)
                self.assertIn('Bash', notes)
                # respond-discover scope notes distinguish Claude native-review from Grok read-only discovery.
                claude_disc_notes = ' '.join(cp['claude']['respond-discover']['policy']['notes'])
                self.assertIn('Agent', claude_disc_notes)
                self.assertIn('Bash', claude_disc_notes)
                self.assertNotIn('discovery turns remain read-only', claude_disc_notes)
                grok_disc_notes = ' '.join(cp['grok']['respond-discover']['policy']['notes'])
                self.assertIn('discovery turns remain read-only', grok_disc_notes)
                # Controls remain unchanged.
                for wf in ('plan', 'debug'):
                    self.assertEqual(cp['claude'][wf]['policy']['isolation_enforcement'], 'read-only-tools-only', wf)
                self.assertEqual(cp['claude']['review-verify']['policy']['isolation_enforcement'],
                                 'detection-tripwire-only')
                self.assertEqual(cp['grok']['review']['policy']['isolation_enforcement'], 'read-only-tools-only')

    def test_scratch_rejects_regular_file_state_home_and_unwritable_tmpdir(self):
        base_env = {'HOME': str(self.home), 'PATH': str(self.bin)}

        # Regular file as XDG_STATE_HOME: state_root unavailable, overlap None with error, tmpdir healthy.
        state_file = self.root / 'state-is-file'
        state_file.write_text('not a directory\n')
        report = platform_check.collect_report(
            env={**base_env, 'XDG_STATE_HOME': str(state_file), 'TMPDIR': str(self.root)},
            home=self.home, repo=self.repo, plat='darwin', probe_cli=False)
        self.assertFalse(report['scratch']['state_root']['available'])
        self.assertTrue(report['scratch']['state_root']['error'])
        self.assertIsNone(report['scratch']['checkout']['state_overlaps_checkout'])
        self.assertTrue(report['scratch']['checkout']['overlap_error'])
        self.assertTrue(report['scratch']['tmpdir']['available'])

        # Unwritable TMPDIR (0o500): tmpdir unavailable with error, state_root available, nothing created.
        if not (hasattr(os, 'geteuid') and os.geteuid() == 0):
            ro_tmp = self.root / 'ro-tmpdir'
            ro_tmp.mkdir()
            ro_tmp.chmod(0o500)
            try:
                ro_report = platform_check.collect_report(
                    env={**base_env, 'XDG_STATE_HOME': str(self.root / 'state'), 'TMPDIR': str(ro_tmp)},
                    home=self.home, repo=self.repo, plat='darwin', probe_cli=False)
                self.assertFalse(ro_report['scratch']['tmpdir']['available'])
                self.assertTrue(ro_report['scratch']['tmpdir']['error'])
                self.assertTrue(ro_report['scratch']['state_root']['available'])
                self.assertEqual(list(ro_tmp.iterdir()), [])
            finally:
                ro_tmp.chmod(0o700)

        # Healthy control: missing XDG_STATE_HOME under writable parent and writable TMPDIR, nothing created.
        missing_state = self.root / 'healthy-missing-state'
        ok = platform_check.collect_report(
            env={**base_env, 'XDG_STATE_HOME': str(missing_state), 'TMPDIR': str(self.root)},
            home=self.home, repo=self.repo, plat='darwin', probe_cli=False)
        self.assertTrue(ok['scratch']['state_root']['available'])
        self.assertTrue(ok['scratch']['tmpdir']['available'])
        self.assertFalse(missing_state.exists())

    def test_cli_probes_survive_utf8_and_invalid_bytes_under_ascii_locale(self):
        def make_raw_cli(name, version_bytes, help_bytes):
            path = self.bin / name
            path.write_text(
                f'#!{sys.executable}\n'
                'import sys\n'
                'if "--version" in sys.argv:\n'
                f'    sys.stdout.buffer.write({version_bytes!r})\n'
                'elif "--help" in sys.argv:\n'
                f'    sys.stdout.buffer.write({help_bytes!r})\n'
                'else:\n'
                '    raise SystemExit(99)\n'
            )
            path.chmod(0o700)

        make_raw_cli('claude', b'2.1.352 (Claude Code)\n',
                     b'--permission-mode \xe2\x80\x94 --settings --tools --json-schema\n')
        make_raw_cli('grok', b'grok 2.0.21 \xff\n', b'--sandbox --tools --deny \xff\n')

        script = platform_check.REPO / 'tools/platform_check.py'
        env = {
            'HOME': str(self.home),
            'PATH': str(self.bin),
            'XDG_STATE_HOME': str(self.root / 'state'),
            'TMPDIR': str(self.root),
            'LC_ALL': 'C',
            'LANG': 'C',
            'PYTHONCOERCECLOCALE': '0',
        }
        cmd = [sys.executable, '-B', '-X', 'utf8=0', str(script), '--repo', str(self.repo)]
        json_res = subprocess.run([*cmd, '--json'], env=env, capture_output=True, text=True,
                                  encoding='utf-8', errors='replace', timeout=30)
        self.assertEqual(json_res.returncode, 0, json_res.stderr)
        self.assertEqual(json_res.stderr, '')
        data = json.loads(json_res.stdout)
        self.assertFalse(data['host']['locale']['utf8_ready'])
        self.assertEqual(data['clis']['claude']['advertised_flags'],
                         ['--permission-mode', '--settings', '--tools', '--json-schema'])
        self.assertIn('grok 2.0.21', data['clis']['grok']['version'] or '')

        summary_res = subprocess.run(cmd, env=env, capture_output=True, text=True,
                                     encoding='utf-8', errors='replace', timeout=30)
        self.assertEqual(summary_res.returncode, 0, summary_res.stderr)
        self.assertEqual(summary_res.stderr, '')
        self.assertIn('UTF-8 locale ready: False', summary_res.stdout)
        self.assertIn('grok 2.0.21', summary_res.stdout)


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
