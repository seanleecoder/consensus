"""Consensus policy boundaries on top of agent-check's shared harness defaults."""
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]

from tests.test_consensus import consult  # noqa: E402  (puts agent-check's lib/ on sys.path)
import procgroup  # noqa: E402


class Defaults(unittest.TestCase):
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
        env = consult.antigravity.antigravity_env()
        self.assertNotIn('CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC', env)
        self.assertEqual(env['AGY_CLI_DISABLE_AUTO_UPDATE'], 'true')
        self.assertEqual(env['AGENT_NOTIFY'], '0')
        for key, value in consult.config.QUIET_GIT.items():
            self.assertEqual(env[key], value)

    def test_cleanup_error_mapping_and_repository_check(self):
        with mock.patch.object(procgroup, 'run', side_effect=procgroup.CleanupError()), \
                self.assertRaisesRegex(consult.Failed, '^process cleanup failed$'):
            consult.process.grouped(['unused'])

        # A runner failure must not skip the turn's final snapshot.
        from tests.test_consensus import make_repo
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
            entry = root / 'consult.py'
            entry.symlink_to(REPO / 'consult.py')
            code = 'import runpy, sys; m = runpy.run_path(sys.argv[1], run_name="import_probe")'
            result = subprocess.run([sys.executable, '-B', '-I', '-c', code, str(entry)],
                                    cwd=root, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)


class PolicyMutation(unittest.TestCase):
    def test_resume_check_rejects_an_answer_without_remembered_context(self):
        real_run = subprocess.run
        for remembers in (True, False):
            with self.subTest(remembers=remembers):
                token = None

                def fake_run(command, *args, **kwargs):
                    nonlocal token
                    if len(command) < 5 or command[3] != str(REPO / 'consult.py'):
                        return real_run(command, *args, **kwargs)
                    verb = command[4]
                    run = Path(kwargs['env']['XDG_STATE_HOME']) / 'fake-run'
                    run.mkdir(parents=True, exist_ok=True)
                    state = {'thread': 'same-session', 'status': 'agreed' if verb == 'review' else 'open',
                             'rounds': 1 if verb == 'review' else 0}
                    (run / 'state.json').write_text(json.dumps(state))
                    output = str(run) if verb == 'new' else 'acknowledged'
                    if verb == 'ask' and token is None:
                        token = kwargs['input'].split(': ', 1)[1].split('.', 1)[0]
                    elif verb == 'ask':
                        self.assertNotIn(token, kwargs['input'], 'the recall prompt must not contain the nonce')
                        output = token if remembers else 'No remembered context.'
                    return subprocess.CompletedProcess(command, 0, output + '\n', '')

                result = unittest.TestResult()
                with mock.patch.object(ClaudePlanLive, '__unittest_skip__', False, create=True), \
                        mock.patch.object(subprocess, 'run', fake_run):
                    ClaudePlanLive('test_plan_resumes_the_blind_session_with_shared_defaults').run(result)
                self.assertEqual(result.errors, [], 'acceptance check failed for an unrelated reason')
                if remembers:
                    self.assertTrue(result.wasSuccessful(), result.failures)
                else:
                    self.assertTrue(result.failures, 'acceptance check passed without remembered context')

    def test_project_settings_guard_rejects_a_user_only_consensus(self):
        from tests.test_consensus import read_consult_sources, source_count, mutate_source
        source = read_consult_sources()
        anchor = "*harness_config.CLAUDE_FLAGS, *model_flags('claude'),\n            '--tools', tools"
        self.assertEqual(source_count(source, anchor), 1)
        from tests.test_consensus import copy_consult
        with tempfile.TemporaryDirectory() as directory:
            path = copy_consult(Path(directory), mutate_source(source,
                anchor, "*harness_config.CLAUDE_FLAGS, *model_flags('claude'), '--setting-sources', 'user',\n            '--tools', tools"))
            from tests.test_consensus import load_consult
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
        from tests.test_consensus import make_repo
        with tempfile.TemporaryDirectory(prefix='claude-plan-smoke-') as directory:
            root = Path(directory)
            repo = make_repo(root / 'repo')
            env = {**consult.providers.codex_env(), 'XDG_STATE_HOME': str(root / 'state'),
                   'CONSENSUS_TIMEOUT': '180'}

            def cli(*args, message='', expected=(0,)):
                result = subprocess.run([sys.executable, '-B', '-I', str(REPO / 'consult.py'),
                                         *args], cwd=repo, env=env, input=message,
                                        capture_output=True, text=True, timeout=240)
                self.assertIn(result.returncode, expected, result.stdout + result.stderr)
                return result.stdout

            run = Path(cli('new', '--mode', 'plan', '--driver', 'codex', '--with', 'claude',
                           '--title', 'Disposable Claude plan resume acceptance').strip())
            token = secrets.token_hex(16)
            cli('ask', str(run), message=f'Remember this exact context token: {token}. '
                'Only acknowledge it; no investigation or file changes are needed.')
            thread = consult.load(run)['thread']
            self.assertTrue(thread)
            # Session memory, proven without the nonce in the prompt: the resumed turn must recall it.
            recalled = cli('ask', str(run), message='Repeat, exactly, the context token from your first turn in '
                           'this session. Do not read files or infer it; answer with the token alone.')
            self.assertIn(token, recalled)
            self.assertEqual(consult.load(run)['thread'], thread)
            # A structured review on the same session with the shared defaults. Whether a model
            # agrees in round 1 is its judgement, not this gate's subject: exit 0 or 3, never 1.
            (run / 'plan.md').write_text('1. Preserve the repository unchanged; this is a context-resume acceptance check.\n')
            cli('review', str(run), message='Judge the plan.', expected=(0, 3))
            state = consult.load(run)
            self.assertEqual(state['thread'], thread)
            self.assertEqual(state['rounds'], 1)
            self.assertIn(state['status'], ('agreed', 'open'))


if __name__ == '__main__':
    unittest.main()
