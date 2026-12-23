"""Offline tests for tools/platform_check.py, platform_policy and Darwin process observation."""
import errno
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import unicodedata
import unittest
from unittest import mock

from consensus_core import agy_qualifications, antigravity, config, grok, platform_policy, providers
from consensus_core.errors import Failed
from tests import procfs
from tests.hostfs import link_or_skip
from tools import platform_check


class PlatformPolicyTests(unittest.TestCase):
    def test_policies_never_equate_darwin_or_flags_with_effective_isolation(self):
        for provider in config.PROVIDERS:
            with self.subTest(provider=provider):
                p = platform_policy.provider_policy(provider, 'ask', role='counterpart', platform_name='darwin')
                self.assertIn(p['workflow_status'], platform_policy.WORKFLOW_STATES)
                self.assertNotEqual(p['isolation_enforcement'], 'enforced-by-qualified-broker')
        # Antigravity verified workflows have a runner on Android and Darwin arm64 only.
        for plat, machine in (('darwin', 'x86_64'), ('linux', 'arm64')):
            p = platform_policy.provider_policy('antigravity', 'review', role='counterpart',
                                                platform_name=plat, machine=machine, verify=True)
            self.assertFalse(p['supported'])
            self.assertEqual(p['workflow_status'], 'blocked')
            self.assertIn('no qualified backend', p['blocked_reason'])
        darwin_v = platform_policy.provider_policy('antigravity', 'review', role='counterpart',
                                                   platform_name='darwin', machine='arm64', verify=True)
        self.assertTrue(darwin_v['supported'])
        self.assertEqual(darwin_v['isolation_enforcement'], 'enforced-by-runner')
        self.assertEqual(darwin_v['workflow_status'], 'advertised')  # Runs without receipts, with a warning.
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
                self.assertTrue(p['supported'], (plat, phase))
                self.assertEqual(p['isolation_mechanism'], 'agy-read-only-agent-explicit-read-grants-backstop')
                self.assertEqual(p['isolation_enforcement'], 'unverified-cli-sandbox')
            bad = platform_policy.provider_policy('antigravity', 'unknown-phase', role='driver', platform_name=plat)
            self.assertFalse(bad['supported'], plat)
            self.assertEqual(bad['workflow_status'], 'blocked')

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
                p = platform_policy.provider_policy('antigravity', 'review', platform_name='darwin', machine='x86_64', verify=True)
                self.assertFalse(p['supported'])
                self.assertEqual(p['platform'], 'darwin')

    def test_single_source_agy_driver_modes(self):
        self.assertIs(platform_policy.AGY_DRIVER_MODES, config.AGY_DRIVER_MODES)
        self.assertEqual(platform_policy.agy_driver_phases(),
                         ('plan', 'debug', 'review', 'respond-candidate-only', 'respond-discover'))

    def test_codex_darwin_verify_profile_uses_inline_table_and_preserves_other_platforms(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            dot_home = root / '.home'
            repo = root / '.cache/repo'
            scratch = root / '.cache/scratch'
            state_root = root / '.local/state/consensus'
            executions = state_root / 'run-1/executions'
            sources = state_root / 'run-1/sources'
            brew_bin = root / 'opt/homebrew/bin'
            cask_bin = root / 'opt/homebrew/Caskroom/codex/0.179.0/bin'
            for d in (dot_home, repo, scratch, executions, sources, brew_bin, cask_bin):
                d.mkdir(parents=True)
            real_codex = cask_bin / 'codex'
            real_codex.write_text('#!/bin/sh\n')
            link_codex = brew_bin / 'codex'
            link_codex.symlink_to(real_codex)
            fake_py = root / 'opt/homebrew/bin/python3'
            fake_py.write_text('#!/bin/sh\n')

            # Non-Darwin, native-review and missing scratch stay strictly read-only.
            expected_ro = ['-c', 'sandbox_mode="read-only"', '-c', 'approval_policy="never"']
            for kwargs in (
                {'platform_name': 'linux', 'repo': repo, 'scratch': scratch},
                {'platform_name': 'android', 'repo': repo, 'scratch': scratch},
                {'platform_name': 'darwin', 'repo': repo, 'scratch': None},
                {'platform_name': 'darwin', 'repo': repo, 'scratch': repo / 'nested'},  # overlap guard!
            ):
                self.assertEqual(platform_policy.codex_sandbox_args('verify', **kwargs), expected_ro, kwargs)
            self.assertEqual(
                platform_policy.codex_sandbox_args('native-review', platform_name='darwin', repo=repo, scratch=scratch),
                expected_ro,
            )

            # Darwin verified turn emits inline TOML table with no legacy sandbox_mode.
            args = platform_policy.codex_sandbox_args(
                'verify', platform_name='darwin', repo=repo, scratch=scratch,
                readable_dirs=(executions, sources), state_root=state_root,
                codex_bin=str(link_codex), python_exe=str(fake_py),
                base_prefix=str(root / 'opt/homebrew'), home=dot_home,
                standard_prefixes=(root / 'opt/homebrew',), tool_paths=(),
            )
            self.assertFalse(any('sandbox_mode' in a for a in args), args)
            self.assertIn('approval_policy="never"', args)
            self.assertIn('default_permissions="consensus_verify"', args)
            self.assertIn('permissions.consensus_verify.network.enabled=false', args)
            fs_arg = next(a for a in args if a.startswith('permissions.consensus_verify.filesystem='))
            table_text = fs_arg.split('=', 1)[1]
            self.assertTrue(table_text.startswith('{') and table_text.endswith('}'))
            # Every dotted path is quoted inside the inline table, never split as TOML dotted keys.
            repo_c = str(platform_policy.canonical_path(repo))
            scratch_c = str(platform_policy.canonical_path(scratch))
            exec_c = str(platform_policy.canonical_path(executions))
            src_c = str(platform_policy.canonical_path(sources))
            brew_c = str(platform_policy.canonical_path(root / 'opt/homebrew'))
            state_c = str(platform_policy.canonical_path(state_root))
            home_c = str(platform_policy.canonical_path(dot_home))
            self.assertIn('":minimal"="read"', table_text)
            self.assertIn(f'{json.dumps(brew_c)}="read"', table_text)
            self.assertIn(f'{json.dumps(repo_c)}="read"', table_text)
            self.assertIn(f'{json.dumps(scratch_c)}="write"', table_text)
            self.assertIn(f'{json.dumps(exec_c)}="read"', table_text)
            self.assertIn(f'{json.dumps(src_c)}="read"', table_text)
            self.assertNotIn(json.dumps(state_c), table_text)
            self.assertNotIn(json.dumps(home_c), table_text)

    def test_codex_darwin_standard_prefixes_and_independent_tool_discovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            dot_home = root / 'home'
            repo = root / 'repo'
            scratch = root / 'scratch'
            state_root = dot_home / '.local/state/consensus'
            fake_brew = root / 'opt/homebrew'
            fake_usr_local = root / 'usr/local'
            home_local = dot_home / 'local'
            home_brew = dot_home / 'dev/homebrew'
            custom_tool = root / 'custom-node'
            for d in (
                dot_home, repo, scratch, state_root,
                fake_brew / 'bin', fake_usr_local / 'bin', fake_usr_local / 'Cellar/node/22/bin',
                home_local / 'bin', home_brew / 'bin', custom_tool / 'bin', custom_tool / 'lib',
            ):
                d.mkdir(parents=True)
            codex_in_home_local = home_local / 'bin/codex'
            codex_in_home_local.write_text('#!/bin/sh\n')
            git_in_brew = fake_brew / 'bin/git'
            git_in_brew.write_text('#!/bin/sh\n')
            real_node = fake_usr_local / 'Cellar/node/22/bin/node'
            real_node.write_text('#!/bin/sh\n')
            link_node = fake_usr_local / 'bin/node'
            link_node.symlink_to(real_node)
            custom_py = custom_tool / 'bin/python3'
            custom_py.write_text('#!/bin/sh\n')
            node_in_home_brew = home_brew / 'bin/node'
            node_in_home_brew.write_text('#!/bin/sh\n')

            # Mixed prefixes + symlink + custom tool with sibling lib + missing tool (None):
            # codex in ~/local/bin must NOT promote ~/local, while git in fake_brew and node in
            # fake_usr_local ARE promoted to their exact canonical standard prefixes.
            fake_which = {
                'codex': str(codex_in_home_local),
                'git': str(git_in_brew),
                'python3': str(custom_py),
                'node': str(link_node),
            }
            with mock.patch.object(platform_policy, 'CODEX_STANDARD_PREFIXES', (fake_brew, fake_usr_local)), \
                    mock.patch.object(platform_policy.shutil, 'which', side_effect=fake_which.get):
                args = platform_policy.codex_sandbox_args(
                    'verify', platform_name='darwin', repo=repo, scratch=scratch, state_root=state_root,
                    python_exe='', base_prefix='', prefix='', toolkit='', home=dot_home,
                )
            fs = tomllib.loads('fs = ' + next(
                a.split('=', 1)[1] for a in args if a.startswith('permissions.consensus_verify.filesystem=')
            ))['fs']
            self.assertEqual(fs.get(str(platform_policy.canonical_path(fake_brew))), 'read')
            self.assertEqual(fs.get(str(platform_policy.canonical_path(fake_usr_local))), 'read')
            self.assertEqual(fs.get(str(platform_policy.canonical_path(custom_tool / 'bin'))), 'read')
            self.assertEqual(fs.get(str(platform_policy.canonical_path(custom_tool / 'lib'))), 'read')
            # Narrow bin grant for ~/local/bin/codex, NEVER promoting ~/local or ~/dev/homebrew!
            self.assertEqual(fs.get(str(platform_policy.canonical_path(home_local / 'bin'))), 'read')
            self.assertNotIn(str(platform_policy.canonical_path(home_local)), fs)
            self.assertNotIn(str(platform_policy.canonical_path(dot_home)), fs)

            # Negative control: ~/dev/homebrew/bin/node and missing git/python3 must NOT promote ~/dev/homebrew.
            neg_which = {'codex': None, 'git': None, 'python3': None, 'node': str(node_in_home_brew)}
            with mock.patch.object(platform_policy, 'CODEX_STANDARD_PREFIXES', (fake_brew, fake_usr_local)), \
                    mock.patch.object(platform_policy.shutil, 'which', side_effect=neg_which.get):
                args2 = platform_policy.codex_sandbox_args(
                    'verify', platform_name='darwin', repo=repo, scratch=scratch, state_root=state_root,
                    python_exe='', base_prefix='', prefix='', toolkit='', home=dot_home,
                )
            fs2 = tomllib.loads('fs = ' + next(
                a.split('=', 1)[1] for a in args2 if a.startswith('permissions.consensus_verify.filesystem=')
            ))['fs']
            self.assertEqual(fs2.get(str(platform_policy.canonical_path(home_brew / 'bin'))), 'read')
            self.assertNotIn(str(platform_policy.canonical_path(home_brew)), fs2)
            self.assertNotIn(str(platform_policy.canonical_path(fake_brew)), fs2)
            self.assertNotIn(str(platform_policy.canonical_path(fake_usr_local)), fs2)

    def test_claude_darwin_sandbox_settings_cover_blind_review_verified_and_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / 'repo'
            state_root = root / 'state'
            run = state_root / 'run-1'
            context = run / 'context'
            executions = run / 'executions'
            sources = run / 'sources'
            scratch = root / 'scratch'
            for d in (repo, context, executions, sources, scratch):
                d.mkdir(parents=True)

            # Linux and Android return empty overlay (preserve existing behavior).
            for plat in ('linux', 'android'):
                self.assertEqual(
                    platform_policy.claude_sandbox_settings(
                        platform_name=plat, repo=repo, run=run, state_root=state_root,
                        scratch=scratch, readable_dirs=(context, executions),
                    ),
                    {},
                )

            # Darwin /code-review: no sandbox key (held back due to upstream .git startup mkdir),
            # retains Read/Grep/Glob deny on state_root/**.
            rev = platform_policy.claude_sandbox_settings(
                platform_name='darwin', repo=repo, run=run, state_root=state_root, blind_review=True,
            )
            self.assertNotIn('sandbox', rev)
            state_posix = platform_policy.canonical_path(state_root).as_posix().lstrip('/')
            self.assertEqual(rev['permissions']['deny'], [
                f'Read(//{state_posix}/**)', f'Grep(//{state_posix}/**)', f'Glob(//{state_posix}/**)',
            ])

            # Darwin verified Bash: no sandbox key, retains targeted current-run AND sibling-run denies
            # (including plan.r*.md) while keeping context/executions/sources readable.
            ver = platform_policy.claude_sandbox_settings(
                platform_name='darwin', repo=repo, run=run, state_root=state_root,
                scratch=scratch, readable_dirs=(context, executions, sources),
            )
            self.assertNotIn('sandbox', ver)
            run_posix = platform_policy.canonical_path(run).as_posix().lstrip('/')
            for tool in ('Read', 'Grep', 'Glob'):
                self.assertIn(f'{tool}(//{run_posix}/proposal.json)', ver['permissions']['deny'])
                self.assertIn(f'{tool}(//{run_posix}/plan.r*.md)', ver['permissions']['deny'])
                self.assertIn(f'{tool}(//{state_posix}/*/proposal.json)', ver['permissions']['deny'])
                self.assertIn(f'{tool}(//{state_posix}/*/plan.r*.md)', ver['permissions']['deny'])
                self.assertIn(f'{tool}(//{state_posix}/*/state.json)', ver['permissions']['deny'])
            self.assertFalse(any(f'//{state_posix}/**' in r for r in ver['permissions']['deny']))

            # Ordinary non-verified Darwin turn: no sandbox/Bash block, covers current and sibling runs.
            ro = platform_policy.claude_sandbox_settings(
                platform_name='darwin', repo=repo, run=run, state_root=state_root, readable_dirs=(context,),
            )
            self.assertNotIn('sandbox', ro)
            self.assertIn(f'Read(//{run_posix}/plan.r*.md)', ro['permissions']['deny'])
            self.assertIn(f'Read(//{state_posix}/*/plan.r*.md)', ro['permissions']['deny'])
            self.assertNotIn('Bash', json.dumps(ro))

            # Guard: if state_root is an ancestor of repo or scratch, fall back to denying current run only.
            nested_repo = state_root / 'nested-repo'
            nested_repo.mkdir()
            guarded_blind = platform_policy.claude_sandbox_settings(
                platform_name='darwin', repo=nested_repo, run=run, state_root=state_root, blind_review=True,
            )
            self.assertNotIn('sandbox', guarded_blind)
            self.assertEqual(guarded_blind['permissions']['deny'], [
                f'Read(//{run_posix}/**)', f'Grep(//{run_posix}/**)', f'Glob(//{run_posix}/**)',
            ])
            guarded_nonblind = platform_policy.claude_sandbox_settings(
                platform_name='darwin', repo=nested_repo, run=run, state_root=state_root,
            )
            self.assertIn(f'Read(//{run_posix}/proposal.json)', guarded_nonblind['permissions']['deny'])
            self.assertFalse(any(f'//{state_posix}/*/' in r for r in guarded_nonblind['permissions']['deny']))

            # Escaping: literal glob metacharacters (*, [, ], {, }) in base paths are escaped while
            # trusted suffixes (/**, /plan.r*.md, /*/plan.r*.md) stay intact; unrepresentable chars fail.
            tricky_state = root / 'state [1] {a,b} *star'
            tricky_run = tricky_state / 'run-1'
            tricky_run.mkdir(parents=True)
            tricky = platform_policy.claude_sandbox_settings(
                platform_name='darwin', repo=repo, run=tricky_run, state_root=tricky_state,
            )
            esc_state = (platform_policy.canonical_path(tricky_state).as_posix().lstrip('/')
                         .replace('*', '\\*').replace('[', '\\[').replace(']', '\\]')
                         .replace('{', '\\{').replace('}', '\\}'))
            self.assertIn(f'Read(//{esc_state}/*/plan.r*.md)', tricky['permissions']['deny'])
            self.assertIn(f'Grep(//{esc_state}/run-1/proposal.r*.json)', tricky['permissions']['deny'])
            for bad_name in ('state?q', 'state(p)', 'state\\bs'):
                bad_state = root / bad_name
                with self.subTest(bad_name=bad_name), self.assertRaises(Failed):
                    platform_policy.claude_sandbox_settings(
                        platform_name='darwin', repo=repo, run=bad_state / 'run-1', state_root=bad_state,
                    )

            # Matching provider_policy metadata for Darwin Claude (held back due to .git mutation).
            for phase, verify, expected_mech, expected_enf in (
                ('ask', True, 'claude-dontAsk-bash-allowlisted-env', 'detection-tripwire-only'),
                ('native-review', False, 'claude-code-review-git-read-allowlist', 'unverified-cli-sandbox'),
            ):
                pol = platform_policy.provider_policy('claude', phase, platform_name='darwin', verify=verify)
                self.assertEqual(pol['isolation_mechanism'], expected_mech)
                self.assertEqual(pol['isolation_enforcement'], expected_enf)
                self.assertTrue(any('.git' in note for note in pol['notes']), pol)

    def test_codex_darwin_worktree_git_dirs_and_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            main_repo = root / 'main-repo'
            worktree = root / 'linked-wt'
            state_root = root / 'state'
            run = state_root / 'run-1'
            (run / 'executions').mkdir(parents=True)
            scratch = root / 'scratch'
            scratch.mkdir()
            main_repo.mkdir()
            for args in (
                ['init', '-q'],
                ['config', 'user.email', 't@example.com'],
                ['config', 'user.name', 'T'],
            ):
                subprocess.run(['git', *args], cwd=main_repo, check=True)
            (main_repo / 'a.txt').write_text('hi\n')
            subprocess.run(['git', 'add', '.'], cwd=main_repo, check=True)
            subprocess.run(['git', 'commit', '-qm', 'init'], cwd=main_repo, check=True)
            subprocess.run(['git', 'worktree', 'add', '-q', '-b', 'wt-branch', str(worktree)],
                           cwd=main_repo, check=True)

            # Ordinary checkout adds no extra external git dir entry.
            plain_args = platform_policy.codex_sandbox_args(
                'verify', platform_name='darwin', repo=main_repo, scratch=scratch, state_root=state_root,
            )
            plain_fs = tomllib.loads('fs = ' + next(
                a.split('=', 1)[1] for a in plain_args if a.startswith('permissions.consensus_verify.filesystem=')
            ))['fs']
            main_git_c = str(platform_policy.canonical_path(main_repo / '.git'))
            self.assertNotIn(main_git_c, plain_fs)

            # Linked worktree outside main repo grants both git_dir and git_common_dir as read.
            wt_args = platform_policy.codex_sandbox_args(
                'verify', platform_name='darwin', repo=worktree, scratch=scratch, state_root=state_root,
            )
            wt_fs = tomllib.loads('fs = ' + next(
                a.split('=', 1)[1] for a in wt_args if a.startswith('permissions.consensus_verify.filesystem=')
            ))['fs']
            self.assertEqual(wt_fs.get(main_git_c), 'read')
            wt_git_dir = str(platform_policy.canonical_path(main_repo / '.git/worktrees/linked-wt'))
            self.assertEqual(wt_fs.get(wt_git_dir), 'read')

            # Verified Darwin codex_turn sets GIT_CONFIG_GLOBAL=/dev/null, GIT_CONFIG_NOSYSTEM=1, and TMPDIR.
            seen_envs = []

            def fake_codex(argv, prompt, cwd, env, raw=None):
                seen_envs.append(dict(env))
                Path(argv[argv.index('-o') + 1]).write_text('ok')
                return '{"type":"thread.started","thread_id":"th-1"}\n{"type":"turn.completed"}\n', ''

            sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=worktree, text=True).strip()
            state = {'repo': str(worktree), 'base_sha': sha, 'mode': 'review', 'previous': None}
            with mock.patch.object(providers, 'bounded_result', side_effect=fake_codex), \
                    mock.patch.object(platform_policy, 'platform_kind', return_value='darwin'):
                providers.codex_turn(run, state, None, 'check', None, None,
                                     capture={'raw': run / 'executions/raw.ndjson', 'scratch': str(scratch)})
            self.assertEqual(seen_envs[0].get('GIT_CONFIG_GLOBAL'), '/dev/null')
            self.assertEqual(seen_envs[0].get('GIT_CONFIG_NOSYSTEM'), '1')
            self.assertEqual(seen_envs[0].get('TMPDIR'), str(platform_policy.canonical_path(scratch)))

    def test_codex_darwin_grants_agent_check_and_external_venv_and_sets_tmpdir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            dot_home = root / 'home'
            repo = root / 'repo'
            scratch = root / 'scratch'
            state_root = dot_home / '.local/state/consensus'
            toolkit = dot_home / 'repos/agent-check'
            venv = root / 'ext-venv'
            venv_bin = venv / 'bin'
            base_py_dir = root / 'base-python/bin'
            for d in (dot_home, repo, scratch, state_root, toolkit, venv_bin, base_py_dir):
                d.mkdir(parents=True)
            base_py = base_py_dir / 'python3'
            base_py.write_text('#!/bin/sh\n')
            venv_py = venv_bin / 'python3'
            venv_py.symlink_to(base_py)
            (venv / 'pyvenv.cfg').write_text('home = ' + str(base_py_dir) + '\n')

            args = platform_policy.codex_sandbox_args(
                'verify', platform_name='darwin', repo=repo, scratch=scratch, state_root=state_root,
                codex_bin='', python_exe=str(venv_py), base_prefix=str(root / 'base-python'),
                prefix=str(venv), toolkit=str(toolkit), home=dot_home,
            )
            fs = tomllib.loads('fs = ' + next(
                a.split('=', 1)[1] for a in args if a.startswith('permissions.consensus_verify.filesystem=')
            ))['fs']
            self.assertEqual(fs.get(str(platform_policy.canonical_path(toolkit))), 'read')
            self.assertEqual(fs.get(str(platform_policy.canonical_path(venv))), 'read')
            # <venv>/bin is collapsed into <venv>; $HOME and state_root are not granted.
            self.assertNotIn(str(platform_policy.canonical_path(venv_bin)), fs)
            self.assertNotIn(str(platform_policy.canonical_path(dot_home)), fs)
            self.assertNotIn(str(platform_policy.canonical_path(state_root)), fs)

    def test_codex_darwin_toml_serialization_handles_emoji_quotes_backslashes_and_surrogates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / '.cache' / 'repo-\U0001f9ea-"q"\\bs'
            scratch = root / '.scratch-\U0001f9ea'
            repo.mkdir(parents=True)
            scratch.mkdir(parents=True)
            args = platform_policy.codex_sandbox_args(
                'verify', platform_name='darwin', repo=repo, scratch=scratch,
                codex_bin='', python_exe='', base_prefix='', prefix='', toolkit='',
            )
            fs_arg = next(a for a in args if a.startswith('permissions.consensus_verify.filesystem='))
            table_text = fs_arg.split('=', 1)[1]
            self.assertNotIn('\\ud8', table_text.lower())
            self.assertNotIn('\\udc', table_text.lower())
            parsed = tomllib.loads('fs = ' + table_text)['fs']
            self.assertEqual(parsed[str(platform_policy.canonical_path(repo))], 'read')
            self.assertEqual(parsed[str(platform_policy.canonical_path(scratch))], 'write')
            # Lone surrogate falls back cleanly to strict read-only args.
            with self.assertRaises(ValueError):
                platform_policy._toml_basic_string('bad\ud800path')
            with mock.patch.object(platform_policy, '_toml_basic_string', side_effect=ValueError('surrogate')):
                fallback = platform_policy.codex_sandbox_args(
                    'verify', platform_name='darwin', repo=repo, scratch=scratch,
                )
            self.assertEqual(fallback, ['-c', 'sandbox_mode="read-only"', '-c', 'approval_policy="never"'])

    def test_providers_wire_darwin_sandboxes_without_breaking_non_darwin(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / 'repo'
            state_root = root / 'state'
            run = state_root / 'run-1'
            (run / 'executions').mkdir(parents=True)
            (run / 'sources').mkdir(parents=True)
            scratch = root / 'scratch'
            scratch.mkdir()
            repo.mkdir()
            subprocess.run(['git', 'init', '-q'], cwd=repo, check=True)
            subprocess.run(['git', 'config', 'user.email', 't@example.com'], cwd=repo, check=True)
            subprocess.run(['git', 'config', 'user.name', 'T'], cwd=repo, check=True)
            (repo / 'a.txt').write_text('hi\n')
            subprocess.run(['git', 'add', '.'], cwd=repo, check=True)
            subprocess.run(['git', 'commit', '-qm', 'init'], cwd=repo, check=True)
            sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
            state = {'repo': str(repo), 'base_sha': sha, 'mode': 'respond', 'previous': None}

            # Codex verified turn on Darwin uses consensus_verify inline profile; on Linux uses read-only.
            seen_codex = []

            def fake_codex(argv, prompt, cwd, env, raw=None):
                seen_codex.append(argv)
                out_idx = argv.index('-o') + 1
                Path(argv[out_idx]).write_text('ok')
                return (
                    '{"type":"thread.started","thread_id":"th-1"}\n'
                    '{"type":"turn.completed"}\n'
                ), ''

            with mock.patch.object(providers, 'bounded_result', side_effect=fake_codex):
                with mock.patch.object(platform_policy, 'platform_kind', return_value='darwin'):
                    cap = {'raw': run / 'executions/raw.ndjson', 'scratch': str(scratch)}
                    providers.codex_turn(run, state, None, 'check', None, None, capture=cap)
                with mock.patch.object(platform_policy, 'platform_kind', return_value='linux'):
                    cap = {'raw': run / 'executions/raw.ndjson', 'scratch': str(scratch)}
                    providers.codex_turn(run, state, None, 'check', None, None, capture=cap)
            self.assertIn('default_permissions="consensus_verify"', seen_codex[0])
            self.assertFalse(any('sandbox_mode' in a for a in seen_codex[0]))
            self.assertIn('sandbox_mode="read-only"', seen_codex[1])

            # Claude verified turn on Darwin omits sandbox (held back) and keeps permissions.deny;
            # on Linux stays minimal.
            seen_claude = []

            def fake_claude(argv, prompt, cwd, env, raw=None):
                seen_claude.append(argv)
                return '{"type":"result","subtype":"success","is_error":false,"session_id":"s-1","result":"ok"}\n', ''

            with mock.patch.object(providers, 'bounded_result', side_effect=fake_claude):
                with mock.patch.object(platform_policy, 'platform_kind', return_value='darwin'):
                    cap = {'raw': run / 'executions/raw.ndjson', 'scratch': str(scratch)}
                    providers.claude_turn(run, state, None, 'check', None, None, capture=cap)
                with mock.patch.object(platform_policy, 'platform_kind', return_value='linux'):
                    cap = {'raw': run / 'executions/raw.ndjson', 'scratch': str(scratch)}
                    providers.claude_turn(run, state, None, 'check', None, None, capture=cap)
            darwin_settings = json.loads(seen_claude[0][seen_claude[0].index('--settings') + 1])
            linux_settings = json.loads(seen_claude[1][seen_claude[1].index('--settings') + 1])
            self.assertNotIn('sandbox', darwin_settings)
            self.assertTrue(darwin_settings['permissions']['deny'])
            self.assertTrue(darwin_settings['disableAllHooks'])
            self.assertEqual(linux_settings, {'disableAllHooks': True, 'autoMemoryEnabled': False})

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
            with self.subTest('hard links'):
                link_or_skip(self, (link_a, link_b), (link_a, link_c))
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

        def collect(identity):
            runner = mock.Mock(identity=mock.Mock(**identity))
            with (mock.patch.object(antigravity, 'verification_runner', return_value=runner),
                  mock.patch.object(platform_policy.platform, 'machine', return_value='arm64'),
                  mock.patch.object(agy_qualifications, 'directory', return_value=state_home)):
                return platform_check.collect_report(
                    env=env, home=self.home, repo=self.repo, plat='darwin', probe_cli=True)

        darwin_runner = {field: 'x' for field in agy_qualifications.DARWIN_RUNNER_FIELDS} | {'platform': 'darwin'}
        report = collect({'return_value': darwin_runner})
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
        self.assertEqual(agy_driver['review']['status'], 'observed')
        self.assertIn('read-only-isolation-unverified', agy_driver['review']['observed'])
        self.assertEqual(agy_driver['respond-discover']['status'], 'observed')
        self.assertIn('read-only-isolation-unverified', agy_driver['respond-discover']['observed'])

        agy_cp = report['workflows']['counterpart']['antigravity']
        self.assertEqual(agy_cp['plan']['status'], 'observed')
        self.assertIn('read-only-isolation-unverified', agy_cp['plan']['observed'])
        self.assertFalse(agy_cp['plan']['qualified'])
        # Without receipts macOS verification runs with a warning; without a usable runner it stays blocked.
        blocked = collect({'side_effect': RuntimeError('no sandbox-exec')})
        for name in ('review-verify', 'respond', 'respond-discover'):
            self.assertEqual(agy_cp[name]['status'], 'observed', name)
            self.assertIn('verified-workflow-unqualified', agy_cp[name]['observed'], name)
            self.assertFalse(agy_cp[name]['qualified'], name)
            entry = blocked['workflows']['counterpart']['antigravity'][name]
            self.assertEqual((entry['status'], entry['blocked_reasons']), ('blocked', ['no sandbox-exec']), name)

        # Human-readable summary renders cleanly.
        summary = platform_check.format_summary(blocked)
        self.assertIn('antigravity', summary)
        self.assertIn('blocked', summary)

    def test_missing_agy_keeps_antigravity_outer_driver_unblocked_and_counterpart_blocked(self):
        self.make_cli('claude', '2.1.348', '--tools')
        env = {'HOME': str(self.home), 'PATH': str(self.bin), 'XDG_STATE_HOME': str(self.root / 'state')}
        report = platform_check.collect_report(env=env, home=self.home, repo=self.repo, plat='linux', probe_cli=True)
        self.assertFalse(report['clis']['antigravity']['found'])
        for wf in ('plan', 'debug', 'respond-candidate-only'):
            self.assertEqual(report['workflows']['driver']['antigravity'][wf]['status'], 'advertised', wf)
        for wf in ('review', 'respond-discover'):
            self.assertEqual(report['workflows']['driver']['antigravity'][wf]['status'], 'blocked', wf)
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
        expected_darwin = {
            'claude': ('claude-dontAsk-bash-allowlisted-env', 'detection-tripwire-only',
                       'claude-dontAsk-read-only-tools-allowlisted-env'),
            'grok': ('grok-darwin-seatbelt-read-only-deny-rules-staging', 'unverified-cli-sandbox',
                     'grok-read-only-no-shell-deny-rules-staging'),
        }
        for provider, (shell_mech, shell_enf, ro_mech) in expected_darwin.items():
            for wf in ('review-verify', 'respond', 'respond-discover'):
                policy = cp[provider][wf]['policy']
                self.assertEqual(policy['isolation_mechanism'], shell_mech, (provider, wf))
                self.assertEqual(policy['isolation_enforcement'], shell_enf, (provider, wf))
                if wf in ('respond', 'respond-discover'):
                    self.assertEqual(policy.get('policy_scope'), 'most-permissive-phase')
            # Read-only control stays read-only.
            plan_policy = cp[provider]['plan']['policy']
            self.assertEqual(plan_policy['isolation_mechanism'], ro_mech)
            self.assertEqual(plan_policy['isolation_enforcement'], 'read-only-tools-only')
        # Codex Darwin verified workflows advertise the inline Seatbelt profile while plain review stays read-only.
        self.assertEqual(cp['codex']['respond']['policy']['isolation_mechanism'],
                         'codex-darwin-seatbelt-consensus-verify')
        self.assertEqual(cp['codex']['review']['policy']['isolation_mechanism'], 'codex-read-only-never-approve')
        self.assertEqual(cp['antigravity']['respond']['status'], 'blocked')

        # Linux retains the pre-Darwin detection-tripwire-only Claude verified policy and Codex read-only.
        linux_report = platform_check.collect_report(
            env=env, home=self.home, repo=self.repo, plat='linux', probe_cli=False)
        lcp = linux_report['workflows']['counterpart']
        self.assertEqual(lcp['claude']['review-verify']['policy']['isolation_mechanism'],
                         'claude-dontAsk-bash-allowlisted-env')
        self.assertEqual(lcp['claude']['review-verify']['policy']['isolation_enforcement'], 'detection-tripwire-only')
        self.assertEqual(lcp['codex']['respond']['policy']['isolation_mechanism'], 'codex-read-only-never-approve')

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
        # Android's C locale is UTF-8 even with UTF-8 mode off, so ASCII cannot be forced there.
        ready = platform_policy.is_android()
        self.assertIs(data['host']['locale']['utf8_ready'], ready)
        self.assertEqual(data['clis']['claude']['advertised_flags'],
                         ['--permission-mode', '--settings', '--tools', '--json-schema'])
        self.assertIn('grok 2.0.21', data['clis']['grok']['version'] or '')

        summary_res = subprocess.run(cmd, env=env, capture_output=True, text=True,
                                     encoding='utf-8', errors='replace', timeout=30)
        self.assertEqual(summary_res.returncode, 0, summary_res.stderr)
        self.assertEqual(summary_res.stderr, '')
        self.assertIn(f'UTF-8 locale ready: {ready}', summary_res.stdout)
        self.assertIn('grok 2.0.21', summary_res.stdout)

    def test_utf8_readiness_needs_both_encodings(self):
        env = {'PATH': str(self.bin)}
        for fs, preferred, ready in (('utf-8', 'UTF-8', True), ('ascii', 'utf-8', False),
                                     ('utf-8', 'ANSI_X3.4-1968', False)):
            with (self.subTest(fs=fs, preferred=preferred),
                  mock.patch.object(platform_check.sys, 'getfilesystemencoding', return_value=fs),
                  mock.patch.object(platform_check.locale, 'getpreferredencoding', return_value=preferred)):
                self.assertIs(platform_check.inspect_host(env)['locale']['utf8_ready'], ready)

    def test_special_provider_launchers_are_rejected_without_blocking(self):
        if not hasattr(os, 'mkfifo'):
            self.skipTest('FIFO creation requires POSIX mkfifo')
        fifo_bin = self.root / 'fifo-bin'
        fifo_bin.mkdir()
        for name in ('claude', 'grok', 'agy'):
            fifo = fifo_bin / name
            os.mkfifo(fifo, 0o700)
            self.assertIsNone(platform_check._is_elf(fifo))
            self.assertIsNone(platform_check._file_sha256(fifo))

        env = {'HOME': str(self.home), 'PATH': str(fifo_bin),
               'XDG_STATE_HOME': str(self.root / 'state'), 'TMPDIR': str(self.root)}
        real_which = shutil.which

        def which(name, *args, **kwargs):
            # Android denies execute access on a FIFO, so which() cannot select one there.
            found = real_which(name, *args, **kwargs)
            fifo = fifo_bin / name
            if found is None and platform_policy.is_android() and fifo.exists():
                return str(fifo)
            return found

        for plat, probe_cli in (('darwin', True), ('darwin', False), ('android', True), ('android', False)):
            with self.subTest(plat=plat, probe_cli=probe_cli):
                with (mock.patch.object(platform_check.shutil, 'which', side_effect=which),
                      mock.patch.object(platform_check, '_is_elf', wraps=platform_check._is_elf) as elf_spy,
                      mock.patch.object(platform_check, '_file_sha256', wraps=platform_check._file_sha256) as sha_spy,
                      mock.patch.object(platform_check, '_run_readonly',
                                        side_effect=AssertionError('FIFO launcher must never spawn')) as run_spy):
                    report = platform_check.collect_report(
                        env=env, home=self.home, repo=self.repo, plat=plat, probe_cli=probe_cli)
                self.assertEqual(elf_spy.call_args_list, [])
                self.assertEqual(sha_spy.call_args_list, [])
                self.assertEqual(run_spy.call_args_list, [])
                for provider in ('claude', 'grok', 'antigravity'):
                    cli = report['clis'][provider]
                    self.assertTrue(cli['found'], provider)
                    self.assertIn('not a regular file', cli['probe_error'] or '', provider)
                    self.assertIn('not a regular file', cli.get('launcher_blocked_reason') or '', provider)
                    cp_plan = report['workflows']['counterpart'][provider]['plan']
                    self.assertEqual(cp_plan['status'], 'blocked', (plat, provider))
                    self.assertEqual(len(cp_plan['blocked_reasons']), len(set(cp_plan['blocked_reasons'])))
                # CLI-dependent drivers are blocked, while Antigravity outer-driver modes stay unblocked.
                self.assertEqual(report['workflows']['driver']['claude']['plan']['status'], 'blocked')
                self.assertEqual(report['workflows']['driver']['grok']['plan']['status'], 'blocked')
                self.assertNotEqual(report['workflows']['driver']['antigravity']['plan']['status'], 'blocked')
                summary = platform_check.format_summary(report)
                self.assertIn('not a regular file', summary)

        # Positive control: regular launchers run header/hash/probe checks cleanly.
        self.make_cli('claude', '2.1.352', '--tools --json-schema')
        self.make_cli('grok', '2.0.21', '--sandbox --tools')
        ctrl_env = {'HOME': str(self.home), 'PATH': str(self.bin),
                    'XDG_STATE_HOME': str(self.root / 'state'), 'TMPDIR': str(self.root)}
        with (mock.patch.object(platform_check, '_is_elf', wraps=platform_check._is_elf) as elf_spy,
              mock.patch.object(platform_check, '_file_sha256', wraps=platform_check._file_sha256) as sha_spy,
              mock.patch.object(platform_check, '_run_readonly',
                                wraps=platform_check._run_readonly) as run_spy):
            ctrl = platform_check.collect_report(
                env=ctrl_env, home=self.home, repo=self.repo, plat='android', probe_cli=True)
        self.assertGreaterEqual(len(elf_spy.call_args_list), 1)
        self.assertGreaterEqual(len(sha_spy.call_args_list), 2)
        self.assertGreaterEqual(len(run_spy.call_args_list), 4)
        self.assertEqual(ctrl['workflows']['counterpart']['claude']['plan']['status'], 'observed')
        self.assertEqual(ctrl['workflows']['counterpart']['grok']['plan']['status'], 'observed')

    def test_cli_probes_suppress_background_updates_only_for_agy_and_grok(self):
        self.make_cli('agy', '1.5.32', '--sandbox --agent')
        self.make_cli('grok', '2.0.21', '--sandbox --tools')
        self.make_cli('claude', '2.1.352', '--tools --json-schema')
        os_before = dict(os.environ)

        for label, extra in (('unset', {}),
                             ('conflicting', {'AGY_CLI_DISABLE_AUTO_UPDATE': 'false', 'GROK_DISABLE_AUTOUPDATER': '0'})):
            with self.subTest(inputs=label):
                caller_env = {
                    'HOME': str(self.home),
                    'PATH': str(self.bin),
                    'LANG': 'en_US.UTF-8',
                    **extra,
                }
                snapshot = dict(caller_env)
                for provider in ('antigravity', 'grok', 'claude'):
                    seen_envs = []

                    def fake_run(argv, *, timeout=10, env=None):
                        seen_envs.append((argv[1], dict(env)))
                        if argv[1] == '--version':
                            return 0, '1.5.32\n', ''
                        return 0, '--sandbox --tools\n', ''

                    with mock.patch.object(platform_check, '_run_readonly', side_effect=fake_run):
                        platform_check.inspect_cli(provider, env=caller_env, plat='darwin', probe_cli=True)
                    self.assertEqual([flag for flag, _ in seen_envs], ['--version', '--help'])
                    for flag, passed in seen_envs:
                        self.assertEqual(passed['HOME'], str(self.home))
                        self.assertEqual(passed['PATH'], str(self.bin))
                        self.assertEqual(passed['LANG'], 'en_US.UTF-8')
                        self.assertNotIn('GROK_SANDBOX', passed)
                        if provider == 'antigravity':
                            self.assertEqual(passed.get('AGY_CLI_DISABLE_AUTO_UPDATE'), 'true', flag)
                            self.assertEqual(passed.get('GROK_DISABLE_AUTOUPDATER'), extra.get('GROK_DISABLE_AUTOUPDATER'))
                        elif provider == 'grok':
                            self.assertEqual(passed.get('GROK_DISABLE_AUTOUPDATER'), '1', flag)
                            self.assertEqual(passed.get('AGY_CLI_DISABLE_AUTO_UPDATE'),
                                             extra.get('AGY_CLI_DISABLE_AUTO_UPDATE'))
                        else:
                            self.assertEqual(passed.get('AGY_CLI_DISABLE_AUTO_UPDATE'),
                                             extra.get('AGY_CLI_DISABLE_AUTO_UPDATE'))
                            self.assertEqual(passed.get('GROK_DISABLE_AUTOUPDATER'), extra.get('GROK_DISABLE_AUTOUPDATER'))
                self.assertEqual(caller_env, snapshot)
        self.assertEqual(dict(os.environ), os_before)

    def test_probed_agy_identity_mismatch_invalidates_report_and_skips_qualification(self):
        agy_path = self.make_cli('agy', '1.5.32', '--sandbox --agent')
        env = {'HOME': str(self.home), 'PATH': str(self.bin),
               'XDG_STATE_HOME': str(self.root / 'state'), 'TMPDIR': str(self.root)}
        fake_ro = {'source': 'local', 'model': 'default', 'version': '1.5.32'}
        fake_verified = {'source': 'local', 'workflow': 'review', 'version': '1.5.32'}

        # Stable qualified control.
        with (mock.patch.object(agy_qualifications, 'read_only_provenance', return_value=fake_ro) as ro_spy,
              mock.patch.object(antigravity, 'verification_runner', return_value=mock.Mock()),
              mock.patch.object(agy_qualifications, 'admit', return_value=fake_verified)):
            ok = platform_check.collect_report(env=env, home=self.home, repo=self.repo, plat='darwin', probe_cli=True)
        self.assertEqual(ro_spy.call_count, 1)
        self.assertIsNone(ok['clis']['antigravity']['probe_error'])
        self.assertEqual(ok['clis']['antigravity']['version'], '1.5.32')
        self.assertTrue(ok['clis']['antigravity']['sha256'])
        self.assertEqual(ok['workflows']['counterpart']['antigravity']['plan']['status'], 'qualified')

        # Unreadable initial digest fails closed before any probe or qualification lookup.
        with (mock.patch.object(platform_check, '_file_sha256', return_value=None),
              mock.patch.object(platform_check, '_run_readonly',
                                side_effect=AssertionError('must not probe without initial digest')),
              mock.patch.object(agy_qualifications, 'read_only_provenance', return_value=fake_ro) as ro_spy):
            unreadable = platform_check.collect_report(
                env=env, home=self.home, repo=self.repo, plat='darwin', probe_cli=True)
        self.assertEqual(ro_spy.call_count, 0)
        self.assertIn('cannot read agy executable digest', unreadable['clis']['antigravity']['probe_error'])
        self.assertIsNone(unreadable['clis']['antigravity']['version'])
        self.assertEqual(unreadable['workflows']['counterpart']['antigravity']['plan']['status'], 'blocked')
        self.assertNotEqual(unreadable['workflows']['driver']['antigravity']['plan']['status'], 'blocked')

        # Same-version byte change during --version skips --help; byte change during --help invalidates too.
        for mutate_on in ('--version', '--help'):
            with self.subTest(mutate_on=mutate_on):
                self.make_cli('agy', '1.5.32', '--sandbox --agent')
                seen_flags = []

                def mutating_run(argv, *, timeout=10, env=None):
                    seen_flags.append(argv[1])
                    if argv[1] == mutate_on:
                        with agy_path.open('a') as handle:
                            handle.write('# mutated bytes during probe\n')
                    return (0, '1.5.32\n', '') if argv[1] == '--version' else (0, '--sandbox --agent\n', '')

                with (mock.patch.object(platform_check, '_run_readonly', side_effect=mutating_run),
                      mock.patch.object(agy_qualifications, 'read_only_provenance', return_value=fake_ro) as ro_spy,
                      mock.patch.object(agy_qualifications, 'admit', return_value=fake_verified) as ver_spy):
                    bad = platform_check.collect_report(
                        env=env, home=self.home, repo=self.repo, plat='android', probe_cli=True)
                self.assertEqual(seen_flags, ['--version'] if mutate_on == '--version' else ['--version', '--help'])
                self.assertEqual(ro_spy.call_count, 0)
                self.assertEqual(ver_spy.call_count, 0)
                cli = bad['clis']['antigravity']
                self.assertIn('digest changed', cli['probe_error'])
                self.assertIsNone(cli['version'])
                self.assertIsNone(cli['sha256'])
                self.assertIsNone(cli['resolved'])
                self.assertEqual(cli['advertised_flags'], [])
                self.assertIsNone(bad['agy_qualification']['read_only'])
                self.assertEqual(bad['agy_qualification']['verified'], {})
                self.assertEqual(bad['workflows']['counterpart']['antigravity']['plan']['status'], 'blocked')
                self.assertFalse(bad['workflows']['counterpart']['antigravity']['plan']['qualified'])
                self.assertNotEqual(bad['workflows']['driver']['antigravity']['plan']['status'], 'blocked')

        # Switched PATH selection during --version invalidates identity and skips --help.
        alt_bin = self.root / 'alt-bin'
        alt_bin.mkdir()
        self.make_cli('agy', '1.5.32', '--sandbox --agent')
        switched_env = {**env, 'PATH': f'{alt_bin}:{self.bin}'}
        seen_flags = []

        def switching_run(argv, *, timeout=10, env=None):
            seen_flags.append(argv[1])
            alt_agy = alt_bin / 'agy'
            alt_agy.write_text(agy_path.read_text())
            alt_agy.chmod(0o700)
            return 0, '1.5.32\n', ''

        with (mock.patch.object(platform_check, '_run_readonly', side_effect=switching_run),
              mock.patch.object(agy_qualifications, 'read_only_provenance', return_value=fake_ro) as ro_spy):
            switched = platform_check.collect_report(
                env=switched_env, home=self.home, repo=self.repo, plat='darwin', probe_cli=True)
        self.assertEqual(seen_flags, ['--version'])
        self.assertEqual(ro_spy.call_count, 0)
        self.assertIn('PATH selection changed', switched['clis']['antigravity']['probe_error'])
        self.assertIsNone(switched['clis']['antigravity']['version'])
        self.assertEqual(switched['workflows']['counterpart']['antigravity']['plan']['status'], 'blocked')

    def test_scratch_checkout_requires_existing_directory_and_creates_nothing(self):
        env = {'HOME': str(self.home), 'PATH': str(self.bin),
               'XDG_STATE_HOME': str(self.root / 'state'), 'TMPDIR': str(self.root)}
        missing_repo = self.root / 'missing-checkout'
        dangling_repo = self.root / 'dangling-checkout'
        dangling_repo.symlink_to(self.root / 'no-such-checkout')
        file_repo = self.root / 'file-checkout'
        file_repo.write_text('not a directory\n')
        invalid_cases = [('missing', missing_repo), ('dangling', dangling_repo), ('file', file_repo)]
        denied_parent = None
        if not (hasattr(os, 'geteuid') and os.geteuid() == 0):
            denied_parent = self.root / 'denied-checkout-parent'
            denied_parent.mkdir()
            (denied_parent / 'inner').mkdir()
            denied_parent.chmod(0)
            invalid_cases.append(('permission', denied_parent / 'inner'))
        try:
            for label, bad_repo in invalid_cases:
                with self.subTest(checkout=label):
                    report = platform_check.collect_report(
                        env=env, home=self.home, repo=bad_repo, plat='darwin', probe_cli=False)
                    info = report['scratch']['checkout']
                    self.assertFalse(info['available'])
                    self.assertIsNone(info['canonical'])
                    self.assertIsNone(info['case_insensitive'])
                    self.assertIsNone(info['state_overlaps_checkout'])
                    self.assertTrue(info['error'])
                    self.assertTrue(info['overlap_error'])
                    summary = platform_check.format_summary(report)
                    self.assertIn('Scratch diagnostics:', summary)
                    self.assertIn('checkout:', summary)
            # CLI exits 0 for partial reports (both JSON and text) and never creates the missing path.
            for extra in (['--json'], []):
                buf = io.StringIO()
                with (mock.patch.dict(os.environ, env, clear=False),
                      mock.patch('sys.stdout', buf)):
                    code = platform_check.main([*extra, '--no-cli-probe', '--repo', str(missing_repo)])
                self.assertEqual(code, 0)
            self.assertFalse(missing_repo.exists())
        finally:
            if denied_parent is not None:
                denied_parent.chmod(0o700)

        # Positive controls: existing plain directory (no .git required) and symlink to existing directory.
        plain_dir = self.root / 'plain-dir'
        plain_dir.mkdir()
        dir_link = self.root / 'dir-link'
        dir_link.symlink_to(plain_dir, target_is_directory=True)
        for label, good_repo in (('directory', plain_dir), ('symlink', dir_link)):
            with self.subTest(checkout=label):
                ok = platform_check.collect_report(
                    env=env, home=self.home, repo=good_repo, plat='darwin', probe_cli=False)
                info = ok['scratch']['checkout']
                self.assertTrue(info['available'])
                self.assertEqual(info['canonical'], str(platform_policy.canonical_path(plain_dir)))
                self.assertFalse(info['state_overlaps_checkout'])
                self.assertIsNone(info['error'])


class ProcessObservationTests(unittest.TestCase):
    def test_procfs_only_treats_disappearance_as_absence(self):
        stat = mock.Mock()
        paths = {'/proc/self/stat': mock.Mock(), '/proc/101/stat': stat}
        paths['/proc/self/stat'].exists.return_value = True
        with mock.patch.object(procfs, 'Path', side_effect=paths.__getitem__):
            for error in (FileNotFoundError(), ProcessLookupError(errno.ESRCH, 'No such process')):
                with self.subTest(error=error):
                    stat.read_text.side_effect = error
                    self.assertIsNone(procfs.process_info(101))
            for error in (PermissionError(), OSError(errno.EIO, 'I/O error')):
                with self.subTest(error=error), self.assertRaises(type(error)):
                    stat.read_text.side_effect = error
                    procfs.process_info(101)

    def test_procfs_scan_continues_past_vanished_and_denied_processes(self):
        paths = {name: mock.Mock() for name in (
            '/proc/self/stat', '/proc', '/proc/101/stat', '/proc/102/stat', '/proc/103/stat')}
        paths['/proc/self/stat'].exists.return_value = True
        paths['/proc'].iterdir.return_value = [Path('/proc') / str(pid) for pid in (101, 102, 103)]
        paths['/proc/101/stat'].read_text.side_effect = ProcessLookupError(errno.ESRCH, 'No such process')
        paths['/proc/102/stat'].read_text.side_effect = PermissionError()
        # Fields 7–21 are unused between the session ID and start time.
        paths['/proc/103/stat'].read_text.return_value = '103 (child) S 42 42 42 ' + '0 ' * 15 + '123'
        with mock.patch.object(procfs, 'Path', side_effect=paths.__getitem__):
            self.assertEqual(procfs.direct_children(42), [103])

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
