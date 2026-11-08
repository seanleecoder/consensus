"""Shared defaults plus the intentional consensus/notifier policy boundaries."""
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TOOLKIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLKIT / 'lib'))
import harness_config as config  # noqa: E402
import procgroup  # noqa: E402


def codex_bundle(root):
    """The installed Termux Codex package shape that check_env recognizes; returns its bin."""
    private = root / 'lib/node_modules/@mmmbuto/codex-cli-termux/bin'
    private.mkdir(parents=True)
    (private.parent / 'package.json').write_text(json.dumps(
        {'name': '@mmmbuto/codex-cli-termux', 'bin': {'codex': 'bin/codex.js'}}))
    for name in ('codex.js', 'codex.bin', 'libc++_shared.so'):
        (private / name).touch()
    return private


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


from toolkit.tests.test_consensus import consult  # noqa: E402
notify = load('configuration_notify', TOOLKIT / 'notify/agent-notify.py')


class Defaults(unittest.TestCase):
    def test_environment_has_only_platform_keys_and_explicit_extras(self):
        inherited = {key: key for key in config.ENV_ALLOWLIST}
        inherited.update(BUN_OPTIONS='--preload secret', ANTHROPIC_API_KEY='secret',
                         SLACK_TOKEN='secret', ENABLE_CLAUDEAI_MCP_SERVERS='true')
        with mock.patch.dict(os.environ, inherited, clear=True):
            self.assertEqual(config.base_env(), {key: key for key in config.ENV_ALLOWLIST})
            self.assertEqual(config.base_env('SLACK_TOKEN', 'UNSET'),
                             {**{key: key for key in config.ENV_ALLOWLIST}, 'SLACK_TOKEN': 'secret'})
            env = config.claude_env(cwd=os.getcwd(), ENABLE_CLAUDEAI_MCP_SERVERS='false')
        self.assertEqual(set(env), {*config.ENV_ALLOWLIST, 'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC',
                                    'ENABLE_CLAUDEAI_MCP_SERVERS'})
        self.assertEqual(env['CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC'], '1')
        self.assertEqual(env['ENABLE_CLAUDEAI_MCP_SERVERS'], 'false')
        self.assertNotIn('CLAUDE_CODE_SKIP_PROMPT_HISTORY', env)

    def test_claude_env_drops_codex_bundles_relative_to_the_child_cwd(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            private = codex_bundle(root)
            child, parent = root / 'child', root / 'parent/deeper'  # Different depths.
            child.mkdir()
            parent.mkdir(parents=True)
            relative = os.path.relpath(private, child)  # Names the bundle only from the child's cwd.
            cases = {
                'absolute bundle and others': (f'/other:{private}:/more', '/other:/more'),
                'relative to child': (f'{relative}:/other', '/other'),
                'only the bundle': (str(private), None),
                'unrelated only': ('/other', '/other'),
                'unset': (None, None),
            }
            for label, (inherited, expected) in cases.items():
                with self.subTest(label):
                    env = {key: value for key, value in os.environ.items() if key != 'LD_LIBRARY_PATH'}
                    if inherited is not None:
                        env['LD_LIBRARY_PATH'] = inherited
                    with mock.patch.dict(os.environ, env, clear=True):
                        # Control: the unfiltered allowlist really carries the bundle.
                        self.assertEqual(config.base_env().get('LD_LIBRARY_PATH'), inherited)
                        with contextlib.chdir(parent):
                            self.assertEqual(config.claude_env(cwd=child).get('LD_LIBRARY_PATH'), expected)
                            if label == 'relative to child':  # Resolved against the parent, it is unrelated.
                                self.assertEqual(config.claude_env(cwd=parent)['LD_LIBRARY_PATH'], inherited)

    def test_settings_are_fresh_and_preserve_explicit_permissions(self):
        settings = config.claude_settings(permissions={'deny': ['write']})
        self.assertEqual(settings, {'disableAllHooks': True, 'autoMemoryEnabled': False,
                                    'permissions': {'deny': ['write']}})
        settings['disableAllHooks'] = False
        self.assertTrue(config.claude_settings()['disableAllHooks'])

    def test_writer_guidance_exclusion_preserves_existing_rules_and_permissions(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, HOME=directory):
            rule = Path(directory) / '.claude/rules/agent-checks.md'
            rule.parent.mkdir(parents=True)
            target = Path(directory) / 'canonical-guidance.md'
            target.touch()
            rule.symlink_to(target)
            settings = config.claude_settings(exclude_check_guidance=True,
                claudeMdExcludes=['existing'], permissions={'deny': ['write']})
            self.assertEqual(settings['claudeMdExcludes'], ['existing', str(rule), str(target)])
            self.assertEqual(settings['permissions'], {'deny': ['write']})
            self.assertNotIn('claudeMdExcludes', config.claude_settings())

    def test_consensus_keeps_project_settings_and_persistent_native_review(self):
        result = json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False,
                             'session_id': 'existing', 'result': 'answer'})
        with tempfile.TemporaryDirectory() as directory:
            for prompt in (None, 'discussion'):
                with self.subTest(prompt=prompt), \
                        mock.patch.object(consult.providers, 'write_context', return_value='context\n'), \
                        mock.patch.object(consult.providers, 'bounded_result', return_value=(result, '')) as call:
                    consult.providers.claude_turn(directory, {'repo': directory}, 'existing', prompt, None, None)
                    argv, sent, cwd, env = call.call_args.args[:4]
                    self.assertIn('--no-chrome', argv)
                    self.assertEqual(argv[argv.index('--permission-mode') + 1], 'dontAsk')
                    self.assertEqual(argv[argv.index('--resume') + 1], 'existing')
                    for forbidden in ('--setting-sources', '--no-session-persistence', '--disable-slash-commands'):
                        self.assertNotIn(forbidden, argv)
                    self.assertEqual(env['CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC'], '1')
                    self.assertEqual(env['ENABLE_CLAUDEAI_MCP_SERVERS'], 'false')
                    self.assertNotIn('CLAUDE_CODE_SKIP_PROMPT_HISTORY', env)
                    self.assertEqual(sent.startswith('/code-review'), prompt is None)
                    self.assertEqual(cwd, directory)

    def test_antigravity_keeps_the_neutral_environment(self):
        env = consult.providers.antigravity_env()
        self.assertNotIn('CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC', env)
        self.assertEqual(env['AGY_CLI_DISABLE_AUTO_UPDATE'], 'true')
        self.assertEqual(env['AGENT_NOTIFY'], '0')
        for key, value in consult.config.QUIET_GIT.items():
            self.assertEqual(env[key], value)

    def test_cleanup_error_mapping_and_repository_check(self):
        with mock.patch.object(procgroup, 'run', side_effect=procgroup.CleanupError()), \
                self.assertRaisesRegex(consult.Failed, '^process cleanup failed$'):
            consult.process.grouped(['unused'])
        with mock.patch.object(procgroup, 'run', side_effect=procgroup.CleanupError()):
            self.assertFalse(notify.bounded(['unused']))

        # A runner failure must not skip the turn's final snapshot.
        from toolkit.tests.test_consensus import make_repo
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = make_repo(root / 'repo')
            run = root / 'run'
            run.mkdir()
            state = {'repo': str(repo), 'with': 'claude', 'thread': None, 'briefed': False,
                     'verify': False, 'mode': 'plan', 'base_sha': None, 'title': 'test', 'driver': 'codex'}
            original = consult.snapshot
            with mock.patch.object(consult, 'snapshot', wraps=original) as snapshots, \
                    mock.patch.dict(consult.TURN, {'claude': mock.Mock(side_effect=consult.Failed('process cleanup failed'))}), \
                    self.assertRaisesRegex(consult.Failed, '^process cleanup failed$'):
                consult.turn(str(run), state, 'test', None)
            self.assertEqual(snapshots.call_count, 2)
            self.assertEqual(state['status'], 'open')

    def test_isolated_startup_from_symlink_and_another_cwd(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for target, check in (('skills/consensus/consult.py', ''),
                                  ('notify/agent-notify.py', '; assert m["bounded"]([sys.executable, "-c", "pass"])')):
                with self.subTest(target=target):
                    entry = root / Path(target).name
                    entry.symlink_to(TOOLKIT / target)
                    code = 'import runpy, sys; m = runpy.run_path(sys.argv[1], run_name="import_probe")' + check
                    result = subprocess.run([sys.executable, '-B', '-I', '-c', code, str(entry)],
                                            cwd=root, capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_library_names_do_not_shadow_stdlib(self):
        for name in ('harness_config', 'procgroup'):
            self.assertNotIn(name, sys.stdlib_module_names)


class PolicyMutation(unittest.TestCase):
    def test_resume_check_rejects_an_answer_without_remembered_context(self):
        real_run = subprocess.run
        for remembers in (True, False):
            with self.subTest(remembers=remembers):
                token = None

                def fake_run(command, *args, **kwargs):
                    nonlocal token
                    if len(command) < 5 or command[3] != str(TOOLKIT / 'skills/consensus/consult.py'):
                        return real_run(command, *args, **kwargs)
                    verb = command[4]
                    run = Path(kwargs['env']['XDG_STATE_HOME']) / 'fake-run'
                    run.mkdir(parents=True, exist_ok=True)
                    state = {'thread': 'same-session', 'status': 'agreed' if verb == 'review' else 'open'}
                    (run / 'state.json').write_text(json.dumps(state))
                    if verb == 'ask':
                        token = kwargs['input'].split(': ', 1)[1].split('.', 1)[0]
                    evidence = token if remembers else 'No remembered context.'
                    (run / 'outcome.md').write_text('## Last verdict\n\nverdict: agree (revision 1)\n'
                                                  f'- [agree] 1: fine\n    evidence: {evidence}\n')
                    output = str(run) if verb == 'new' else f'outcome: {run / "outcome.md"}'
                    return subprocess.CompletedProcess(command, 0, output + '\n', '')

                result = unittest.TestResult()
                with mock.patch.object(ClaudePlanLive, '__unittest_skip__', False), \
                        mock.patch.object(subprocess, 'run', fake_run):
                    ClaudePlanLive('test_plan_resumes_the_blind_session_with_shared_defaults').run(result)
                self.assertEqual(result.errors, [], 'acceptance check failed for an unrelated reason')
                if remembers:
                    self.assertTrue(result.wasSuccessful(), result.failures)
                else:
                    self.assertTrue(result.failures, 'acceptance check passed without remembered context')

    def test_project_settings_guard_rejects_a_user_only_consensus(self):
        from toolkit.tests.test_consensus import read_consult_sources, source_count, mutate_source
        source = read_consult_sources()
        anchor = "*harness_config.CLAUDE_FLAGS,\n            '--tools', tools"
        self.assertEqual(source_count(source, anchor), 1)
        from toolkit.tests.test_consensus import copy_consult
        with tempfile.TemporaryDirectory() as directory:
            path = copy_consult(Path(directory), mutate_source(source,
                anchor, "*harness_config.CLAUDE_FLAGS, '--setting-sources', 'user',\n            '--tools', tools"))
            from toolkit.tests.test_consensus import load_consult
            mutated = load_consult(path)
            with mock.patch.dict(globals(), consult=mutated):
                result = unittest.TestResult()
                Defaults('test_consensus_keeps_project_settings_and_persistent_native_review').run(result)
            self.assertTrue(result.failures)
            self.assertEqual(result.errors, [], 'mutation failed for an unrelated reason')


@unittest.skipUnless(os.environ.get('CONSENSUS_CLAUDE_SMOKE') == '1',
                     'live Claude plan/resume: set CONSENSUS_CLAUDE_SMOKE=1')
class ClaudePlanLive(unittest.TestCase):
    def test_plan_resumes_the_blind_session_with_shared_defaults(self):
        from toolkit.tests.test_consensus import make_repo
        with tempfile.TemporaryDirectory(prefix='claude-plan-smoke-') as directory:
            root = Path(directory)
            repo = make_repo(root / 'repo')
            env = {**consult.providers.codex_env(repo), 'XDG_STATE_HOME': str(root / 'state'),
                   'CONSENSUS_TIMEOUT': '180'}

            def cli(*args, message=''):
                result = subprocess.run([sys.executable, '-B', '-I', str(TOOLKIT / 'skills/consensus/consult.py'),
                                         *args], cwd=repo, env=env, input=message,
                                        capture_output=True, text=True, timeout=240)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return result.stdout

            run = Path(cli('new', '--mode', 'plan', '--driver', 'codex', '--with', 'claude',
                           '--title', 'Disposable Claude plan resume acceptance').strip())
            token = secrets.token_hex(16)
            cli('ask', str(run), message=f'Remember this exact context token: {token}. '
                'Only acknowledge it; no investigation or file changes are needed.')
            thread = consult.load(run)['thread']
            self.assertTrue(thread)
            (run / 'plan.md').write_text('1. Preserve the repository unchanged; this is a context-resume acceptance check.\n')
            cli('review', str(run), message='In your evidence repeat the context token from the blind turn '
                'exactly, to demonstrate session memory. Do not infer it from paths or reread artifacts.')
            verdict = (run / 'outcome.md').read_text().split('## Last verdict\n\n', 1)[1]
            evidence = '\n'.join(line.removeprefix('    evidence: ') for line in verdict.splitlines()
                                 if line.startswith('    evidence: '))
            self.assertIn(token, evidence)
            state = consult.load(run)
            self.assertEqual(state['thread'], thread)
            self.assertEqual(state['status'], 'agreed')


if __name__ == '__main__':
    unittest.main()
