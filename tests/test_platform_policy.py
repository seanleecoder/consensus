"""Offline tests for platform_policy and process observation."""
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import tomllib
import unicodedata
import unittest
from unittest import mock

from consensus_core import agy_qualifications, antigravity, grok, platform_policy, providers
from consensus_core.errors import Failed
from tests import procfs
from tests.hostfs import link_or_skip


class PlatformPolicyTests(unittest.TestCase):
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
