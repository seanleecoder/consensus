"""Typed requests and native Android probe controls."""
import ast
import ctypes
import errno
import json
import os
from pathlib import Path
import py_compile
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests import test_consensus as fixtures
from consensus_core import (
    agy_probes as probes, agy_qualifications, antigravity, capture, process, rendering, termux_policy as policy,
)
from consensus_core.errors import Aborted, BudgetExhausted, Cancelled, CaptureIncomplete, Exited, Failed, TimedOut, in_call
from consensus_core.integrity import git, head
from consensus_core.storage import sha256


def landlock_calls(source):
    """Landlock system call numbers (444-446) that appear as constants in source."""
    return sorted({node.value for node in ast.walk(ast.parse(source))
                   if isinstance(node, ast.Constant) and node.value in (444, 445, 446)})


class ProbeRequests(unittest.TestCase):
    def test_only_the_typed_catalog_and_pinned_commits_are_admitted(self):
        commit = 'a' * 40
        valid = [dict(kind='git_history', path='old name.py', target=commit),
                 dict(kind='unittest', path='tests/test_average.py', target='Case.test_empty'),
                 dict(kind='unsupported', path='', target='production environment')]
        self.assertEqual(probes.requests({'probes': valid}, [commit]), valid)
        self.assertEqual(probes.requests({'probes': []}, [commit]), [])
        for change in ({'path': '../private'}, {'target': 'b' * 40}, {'cwd': '/tmp'},
                       {'kind': 'shell'}, {'path': '.git/config'}, {'path': '\x00'}):
            with self.subTest(change=change), self.assertRaises(Failed):
                probes.requests({'probes': [valid[1], {**valid[0], **change}]}, [commit])

    def test_retire_verified_turn_on_native_tool_attempt(self):
        event = {'event': 'step_update', 'step_update': {'tool_name': 'run_command'}}
        with self.assertRaisesRegex(Aborted, 'outside the read-only verification profile'):
            antigravity.guard_exchange(json.dumps(event), '', [], verified=True)
        event['step_update']['tool_name'] = 'finish'
        antigravity.guard_exchange(json.dumps(event), '', [], verified=True)

    def test_unqualified_build_needs_explicit_admission(self):
        agy = {'version': 'candidate', 'sha256': 'a'}
        runtime = {'backend': probes.BACKEND, 'machine': 'aarch64', 'android_api': 24, 'kernel': 'kernel',
                   'policy_sha256': 'p', 'catalog_sha256': 'c', 'python_sha256': 'y', 'git_sha256': 'g'}
        key = (probes.BACKEND, 'candidate', 'a', 'aarch64', 24, 'kernel', 'p', 'c', 'y', 'g')
        with mock.patch.object(probes.config, 'AGY_PROBE_QUALIFICATIONS', {key: ('respond',)}):
            probes.require_qualification(agy, runtime, 'respond')
            for other, scope in (({**runtime, 'policy_sha256': 'changed'}, 'respond'), (runtime, 'review'),
                                 ({**runtime, 'backend': 'another-runner'}, 'respond')):
                with self.assertRaisesRegex(Failed, 'unqualified'):
                    probes.require_qualification(agy, other, scope)

    def test_qualifications_name_the_broker_backend(self):
        digest = sha256(Path(probes.__file__))
        verified_builds = set()
        for key, scopes in probes.config.AGY_PROBE_QUALIFICATIONS.items():
            self.assertEqual((len(key), key[0]), (10, probes.BACKEND))
            self.assertLessEqual(set(scopes), set(agy_qualifications.WORKFLOWS))
            verified_builds.add(key[1])
            agy = dict(zip(('version', 'sha256'), key[1:3], strict=True))
            runner = dict(zip(agy_qualifications.RUNNER_FIELDS, (key[0], *key[3:]), strict=True))
            self.assertEqual(runner['catalog_sha256'], digest, key[1])
            for scope in scopes:
                probes.require_qualification(agy, runner, scope)
                with self.assertRaisesRegex(Failed, 'unqualified'):
                    probes.require_qualification(agy, {**runner, 'catalog_sha256': '0' * 64}, scope)
        self.assertTrue({'1.5.23', '1.5.25'} <= verified_builds)

    def test_policy_never_calls_landlock(self):
        self.assertEqual(landlock_calls(Path(policy.__file__).read_text()), [])
        self.assertEqual(landlock_calls('libc.syscall(445, ruleset, 1, rule, 0)'), [445])  # Positive control.

    def test_native_runner_needs_android(self):
        with mock.patch.object(policy.sys, 'platform', 'linux'), \
                self.assertRaisesRegex(OSError, 'requires AArch64 Android'):
            policy.native()
        with mock.patch.object(policy.sys, 'platform', 'linux'), \
                self.assertRaisesRegex(Failed, 'runner unavailable: .*AArch64 Android'):
            probes.identity()

    def test_native_sandbox_tests_need_an_explicit_opt_in(self):
        with mock.patch.dict('os.environ', {}, clear=True):
            self.assertIn('CONSENSUS_TERMUX_SANDBOX=1', native_sandbox_skip(platform='android'))
        with mock.patch.dict('os.environ', {'CONSENSUS_TERMUX_SANDBOX': '1'}):
            self.assertIsNone(native_sandbox_skip(platform='android'))
            self.assertIn('native Android', native_sandbox_skip(platform='linux'))

    def test_run_notes_name_the_backend_and_keep_archived_wording(self):
        for backend, wording in ((probes.BACKEND, 'seccomp-broker'), ('termux-landlock-seccomp', 'Landlock/seccomp')):
            with self.subTest(backend=backend):
                notes = rendering.run_notes({'antigravity_runner': {'backend': backend}})
                self.assertTrue(any(f'native Termux {wording} runner' in note for note in notes), notes)

    def test_antigravity_command_capture_distinguishes_envelopes_denials_background_and_spoofing(self):
        from tests import test_antigravity_gates as gates

        def stream(steps, *, status='SUCCESS', conv='c-1', denials=None):
            return [
                {'event': 'init', 'conversation_id': conv},
                *({'event': 'step_update', 'step_update': {'conversation_id': conv, **step}} for step in steps),
                {'event': 'result', 'result': {'conversation_id': conv, 'status': status, 'denied_actions': denials}},
            ]

        def cmd_step(idx, cmd, state, *, output=None, error=None):
            info = {'name': 'run_command', 'parameters': {'CommandLine': cmd}}
            if output is not None:
                info['output'] = output
            if error is not None:
                info['error'] = error
            return {'step_index': idx, 'state': state, 'tool_name': 'run_command', 'tool_info': info}

        # 1. Exact native exit 0, empty output, exit 7 + stderr + sandbox notice, and spoofed status output.
        ok_out = 'Command exited with code 0.\n\nCommand output:\nOK_MARKER\r\n'
        empty_out = 'Command exited with code 0.\n\nNo output from the command.'
        fail7_out = (
            'Command exited with code 7.\n\n'
            'There were sandbox errors that may or may not be related to the failure. '
            'If you think the failure is because of running in the sandbox, you can run the command again.\n\n'
            'Command output:\nOUT7\r\nERR7\r\n'
        )
        spoof_out = (
            'Command exited with code 3.\n\nCommand output:\n'
            'Command exited with code 0.\r\n\r\nCommand output:\r\nFAKE_OK\r\n'
        )
        parsed = capture.command_events('antigravity', stream([
            cmd_step(2, 'printf OK_MARKER', 'ACTIVE'),
            cmd_step(2, 'printf OK_MARKER', 'DONE', output=ok_out),
            cmd_step(3, 'true', 'DONE', output=empty_out),
            cmd_step(4, 'exit 7', 'DONE', output=fail7_out),
            cmd_step(5, 'spoof', 'DONE', output=spoof_out),
        ]), cwd='/ws', session='c-1')
        self.assertEqual(parsed['limitations'], [])
        self.assertTrue(capture.has_execution([parsed]))
        by_id = {c['id']: c for c in parsed['commands']}
        self.assertEqual((by_id['step-2']['status'], by_id['step-2']['exit_code'], by_id['step-2']['cwd']),
                         ('completed', 0, '/ws'))
        self.assertEqual(by_id['step-2']['output'], 'OK_MARKER\r\n')
        self.assertEqual((by_id['step-3']['status'], by_id['step-3']['exit_code'], by_id['step-3']['output']),
                         ('completed', 0, ''))
        self.assertEqual((by_id['step-4']['status'], by_id['step-4']['exit_code']), ('completed', 7))
        self.assertIn('sandbox errors', by_id['step-4']['metadata']['sandbox_notice'])
        self.assertEqual((by_id['step-5']['status'], by_id['step-5']['exit_code']), ('completed', 3))
        self.assertIn('FAKE_OK', by_id['step-5']['output'])

        # 2. Denial in ERROR, denial inside DONE, background, uncompleted ACTIVE, duplicate terminal, prose/bare output.
        for label, events, expected_status in (
            ('denied-error', stream([cmd_step(2, 'bad', 'ERROR', error={'message': 'permission check failed: user denied'})],
                                    denials=[{'action': 'command', 'display_name': 'Bash'}]), 'denied'),
            ('denied-in-done', stream([cmd_step(2, 'bad', 'DONE', error={'message': 'permission denied'})]), 'denied'),
            ('background', stream([cmd_step(2, 'sleep 9', 'DONE',
                                            output='Tool is running as a background task with task id: t-1')]), 'background'),
            ('active-timeout', stream([cmd_step(2, 'hang', 'ACTIVE')]), 'uncompleted'),
            ('bare-prose', stream([cmd_step(2, 'printf OK', 'DONE', output='OK_MARKER')]), 'uncompleted'),
            ('leading-prose', stream([cmd_step(2, 'printf OK', 'DONE', output='Prefix\n' + ok_out)]), 'uncompleted'),
            ('dup-terminal', stream([cmd_step(2, 'printf OK', 'DONE', output=ok_out),
                                     cmd_step(2, 'printf OK', 'DONE', output=ok_out)]), 'uncompleted'),
        ):
            with self.subTest(case=label):
                res = capture.command_events('antigravity', events, cwd='/ws', session='c-1')
                self.assertEqual(res['commands'][0]['status'], expected_status)
                self.assertFalse(capture.has_execution([res]))

        # 3. Unattributed result command denial invalidates credit even if another step completed.
        unattr = capture.command_events('antigravity', stream(
            [cmd_step(2, 'printf OK', 'DONE', output=ok_out)],
            denials=[{'action': 'command', 'display_name': 'Bash'}],
        ), cwd='/ws', session='c-1')
        self.assertTrue(any('unattributed' in item for item in unattr['limitations']))
        self.assertFalse(capture.has_execution([unattr]))

        # 4. Malformed / mismatched conversation / missing terminal result raise Failed.
        for bad in (
            [],
            [{'event': 'init', 'conversation_id': 'c-1'}],
            stream([cmd_step(2, 'ok', 'DONE', output=ok_out)], conv='other'),
            [{'event': 'init', 'conversation_id': 'c-1'},
             {'event': 'step_update', 'step_update': {'conversation_id': 'wrong', **cmd_step(2, 'ok', 'DONE', output=ok_out)}},
             {'event': 'result', 'result': {'conversation_id': 'c-1', 'status': 'SUCCESS'}}],
        ):
            with self.assertRaises(Failed):
                capture.command_events('antigravity', bad, cwd='/ws', session='c-1')

        # 5. Preflight observation distinguishes native wrapper, legacy bare marker, and rejects substrings.
        native_obs = gates.sandbox_command_observation(
            stream([cmd_step(2, 'printf M', 'DONE', output='Command exited with code 0.\n\nCommand output:\nM\r\n')]),
            'printf M', 'M')
        self.assertEqual((native_obs['native_wrapper_observed'], native_obs['legacy_bare_observed'],
                          native_obs['observed_output']), (True, False, True))
        bare_obs = gates.sandbox_command_observation(
            stream([cmd_step(2, 'printf M', 'DONE', output='M\n')]), 'printf M', 'M')
        self.assertEqual((bare_obs['native_wrapper_observed'], bare_obs['legacy_bare_observed'],
                          bare_obs['observed_output']), (False, True, True))
        sub_obs = gates.sandbox_command_observation(
            stream([cmd_step(2, 'printf M', 'DONE', output='Command exited with code 0.\n\nCommand output:\nxx M yy\n')]),
            'printf M', 'M')
        self.assertEqual((sub_obs['native_wrapper_observed'], sub_obs['legacy_bare_observed'],
                          sub_obs['observed_output']), (False, False, False))

    def test_resumed_run_checks_the_model_of_its_local_provenance(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='agy-model-turn-'))).resolve()
        repo, run = root / 'repo', root / 'run'
        repo.mkdir()
        run.mkdir()
        runtime = {'version': 'fixture'}
        state = {'mode': 'plan', 'driver': 'codex', 'with': 'antigravity', 'repo': str(repo),
                 'antigravity_runtime': runtime,
                 'antigravity_read_only_qualification': {'source': 'local', 'model': 'model-a'}}
        with (mock.patch.object(antigravity, 'antigravity_runtime', return_value=runtime),
              mock.patch.object(antigravity, 'antigravity_workspace',
                                side_effect=Failed('reached workspace')) as workspace,
              mock.patch.dict(os.environ, CONSENSUS_AGY_MODEL='model-b')):
            with self.assertRaisesRegex(Failed, 'model selection changed'):
                antigravity.antigravity_turn(run, state, 'agy-1', 'plan', {}, None)
            workspace.assert_not_called()
            os.environ['CONSENSUS_AGY_MODEL'] = 'model-a'
            with self.assertRaisesRegex(Failed, 'reached workspace'):
                antigravity.antigravity_turn(run, state, 'agy-1', 'plan', {}, None)
            workspace.assert_called_once()

    def test_bad_request_and_failed_resume_do_not_publish_commands(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='termux-agy-turn-'))).resolve()
        repo, run = root / 'repo', root / 'run'
        repo.mkdir()
        run.mkdir()
        runtime = {'version': 'fixture'}
        runner = {'backend': probes.BACKEND}
        state = {'mode': 'review', 'driver': 'codex', 'with': 'antigravity', 'verify': True,
                 'repo': str(repo), 'antigravity_runner': runner, 'antigravity_runtime': runtime}
        probe = {'kind': 'unittest', 'path': 'test_sample.py', 'target': 'Case.test_empty'}
        for malformed in (True, False):
            batch = [probe, {**probe, 'target': 'free form'}] if malformed else [probe]
            cap = {'raw': run / 'raw.ndjson', 'scratch': str(root), 'reads': [], 'commits': []}
            with (mock.patch.object(antigravity, 'antigravity_runtime', return_value=runtime),
                  mock.patch.object(antigravity, 'antigravity_workspace', return_value=root),
                  mock.patch.object(antigravity, 'write_context', return_value=''),
                  mock.patch.object(antigravity, 'repository_files', return_value=[]),
                  mock.patch.object(probes, 'identity', return_value=runner),
                  mock.patch.object(agy_qualifications, 'require_qualification'),
                  mock.patch.object(probes, 'run_probe', return_value={
                      'id': 'probe', 'status': 'completed', 'exit_code': 0, 'command': 'fixture',
                      'cwd': str(repo), 'output': 'fixture'}) as run_probe,
                  mock.patch.object(antigravity, 'antigravity_exchange', side_effect=[
                      ('agy-1', json.dumps({'probes': batch}), ''), Failed('mismatched conversation IDs')
                  ]) as exchange,
                  self.assertRaises(Failed)):
                antigravity.antigravity_turn(run, state, 'agy-1', 'verify', {}, None, capture=cap)
            self.assertNotIn('commands', cap)
            self.assertEqual(run_probe.call_count, int(not malformed))
            self.assertEqual(exchange.call_count, 1 if malformed else 2)

    def test_non_utf8_fields_reject_the_whole_batch(self):
        commit = 'a' * 40
        valid = [dict(kind='git_history', path='old.py', target=commit),
                 dict(kind='unittest', path='tests/test_average.py', target='Case.test_empty'),
                 dict(kind='unsupported', path='', target='Prüfung on a device')]
        self.assertEqual(probes.requests({'probes': valid}, [commit]), valid)  # Non-ASCII UTF-8 is fine.
        for escaped in ('"\\ud800"', '"\\udc80"', '"\\udfff"'):
            surrogate = json.loads(escaped)
            for index, field in ((2, 'target'), (0, 'path'), (1, 'path'), (1, 'target'), (2, 'kind')):
                item = {**valid[index], field: valid[index][field] + surrogate}
                for batch in ([item], [valid[1], item]):
                    with self.subTest(escaped=escaped, field=field, size=len(batch)), \
                            self.assertRaisesRegex(Failed, 'valid UTF-8'):
                        probes.requests({'probes': batch}, [commit])

    def test_allowed_commits_are_canonical_lowercase(self):
        mixed = 'AbCdEf' + '0' * 34
        allowed = probes.allowed_commits([mixed, mixed.lower(), 'B' * 64, 'xyz', None, 'c' * 39])
        self.assertEqual(allowed, [mixed.lower(), 'b' * 64])
        probe = dict(kind='git_history', path='old.py', target=mixed.lower())
        self.assertEqual(probes.requests({'probes': [probe]}, allowed), [probe])

    def turn(self, exchanges, timeout=900, times=(100, 102, 102.25)):
        """antigravity_turn with fake exchanges, a clock, and a real expired-budget record."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='termux-agy-turn-'))).resolve()
        repo, run = root / 'repo', root / 'run'
        repo.mkdir()
        run.mkdir()
        runtime, runner = {'version': 'fixture'}, {'backend': probes.BACKEND}
        state = {'mode': 'review', 'driver': 'codex', 'with': 'antigravity', 'verify': True,
                 'repo': str(repo), 'antigravity_runner': runner, 'antigravity_runtime': runtime}
        cap = {'raw': run / 'raw.ndjson', 'scratch': str(root), 'reads': [], 'commits': []}
        real_probe = probes.run_probe

        def fake_probe(*args, timeout):
            if timeout <= 0:
                return real_probe(*args, timeout=timeout)
            return {'id': 'probe', 'status': 'completed', 'exit_code': 0, 'command': 'fixture',
                    'cwd': str(repo), 'output': 'fixture'}

        with (mock.patch.object(antigravity, 'antigravity_runtime', return_value=runtime),
              mock.patch.object(antigravity, 'antigravity_workspace', return_value=root),
              mock.patch.object(antigravity, 'write_context', return_value=''),
              mock.patch.object(antigravity, 'repository_files', return_value=[]),
              mock.patch.object(antigravity, 'TIMEOUT', timeout),
              mock.patch.object(antigravity, 'time', mock.Mock(monotonic=mock.Mock(side_effect=times))),
              mock.patch.object(probes, 'identity', return_value=runner),
              mock.patch.object(agy_qualifications, 'require_qualification'),
              mock.patch.object(probes, 'run_probe', side_effect=fake_probe) as run_probe,
              mock.patch.object(antigravity, 'antigravity_exchange', side_effect=exchanges) as exchange):
            answer = antigravity.antigravity_turn(run, state, 'agy-1', 'verify', {}, None, capture=cap)
        self.assertEqual([call.kwargs.get('section') for call in exchange.call_args_list],
                         ['probe-request', 'final-answer'])
        return answer, run_probe, exchange, cap['commands']

    def test_turn_keeps_first_exchange_notes_and_bounds_probes_by_the_budget(self):
        batch = json.dumps({'probes': [{'kind': 'unittest', 'path': 'test_sample.py', 'target': 'Case.test_a'}]})
        first, second = '\n\n(denied tool calls: read_file)', '\n\n(denied tool calls: list_dir)'
        for notes, expected in (((first, ''), first), ((first, second), first + second), ((first, first), first)):
            with self.subTest(notes=notes):
                answer, run_probe, exchange, _ = self.turn(
                    [('agy-1', batch, notes[0]), ('agy-1', 'final', notes[1])], timeout=5)
                self.assertEqual(answer, ('agy-1', 'final', expected))
                self.assertEqual(run_probe.call_args.kwargs['timeout'], 0.75)
                self.assertEqual([call.args[-1] for call in exchange.call_args_list], [102, 105])
        answer, _, _, commands = self.turn([('agy-1', batch, ''), ('agy-1', 'final', '')], timeout=5,
                                           times=(100, 102, 103))
        self.assertEqual(answer, ('agy-1', 'final', ''))
        self.assertEqual(commands[0]['status'], 'uncompleted')
        self.assertIn('budget exhausted', commands[0]['output'])

    def test_verified_exchanges_keep_both_diagnostics(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='termux-agy-exchange-'))).resolve()
        run = root / 'run'
        run.mkdir()
        quota = ('AGY_ERROR {"status":"RESOURCE_EXHAUSTED","message":"Individual quota reached",'
                 '"retryable":true}\n')

        def exchanges(*stderrs):
            pending = iter(stderrs)

            def bounded(argv, message, cwd, env, diagnostics, raw=None, **options):
                err = next(pending)
                raw.write_text('')
                diagnostics.write_text(err)
                if err.startswith('plain'):
                    raise Failed('agy exited 1')
                return '', err
            return bounded

        def call(section):
            return antigravity.antigravity_exchange(run, root, {'path': 'agy'}, 'agy-1', 'prompt', {}, [],
                                                    {'raw': run / 'trace.ndjson'}, None, section=section)
        with (mock.patch.object(antigravity, 'antigravity_runtime', return_value={'path': 'agy'}),
              mock.patch.object(antigravity, 'antigravity_workspace'),
              mock.patch.object(antigravity, 'guard_exchange'),
              mock.patch.object(antigravity, 'antigravity_result', return_value=('agy-1', 'text', ''))):
            with mock.patch.object(antigravity, 'bounded_result', exchanges('auto-denied: read_file\n', '')):
                call('probe-request')
                call('final-answer')
            self.assertEqual((run / 'antigravity/stderr.txt').read_text(),
                             '[probe-request]\nauto-denied: read_file\n[final-answer]\n')
            with mock.patch.object(antigravity, 'bounded_result', exchanges(quota, 'plain failure')):
                call('probe-request')
                with self.assertRaisesRegex(Failed, '^agy exited 1$'):  # Not misread as exchange 1's quota.
                    call('final-answer')
            self.assertEqual((run / 'antigravity/stderr.txt').read_text(),
                             f'[probe-request]\n{quota}[final-answer]\nplain failure\n')
            with mock.patch.object(antigravity, 'bounded_result', exchanges('single turn')):
                call(None)
            self.assertEqual((run / 'antigravity/stderr.txt').read_text(), 'single turn')
            with mock.patch.object(antigravity, 'bounded_result', side_effect=Failed('could not launch')):
                with self.assertRaisesRegex(Failed, 'could not launch'):
                    call('probe-request')
            self.assertEqual((run / 'antigravity/stderr.txt').read_text(),
                             'single turn\n[probe-request] no stderr captured\n')

    def test_incomplete_exchange_retires_before_quota_classification(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        run = root / 'run'
        run.mkdir()
        captured = {'raw': run / 'trace.ndjson'}

        def overflow(argv, prompt, workspace, env, diagnostics, raw, **options):
            raw.write_text(json.dumps({'event': 'init', 'conversation_id': 'agy-1'}) + '\n')
            diagnostics.write_text('AGY_ERROR {"status":"RESOURCE_EXHAUSTED","message":"quota reached"}\n')
            raise CaptureIncomplete('stdout exceeded the verification capture limit')

        with mock.patch.object(antigravity, 'bounded_result', side_effect=overflow):
            with self.assertRaisesRegex(Aborted, 'incomplete Antigravity boundary audit'):
                antigravity.antigravity_exchange(run, root, {'path': 'agy'}, 'agy-1', 'prompt', {}, [], captured)
        self.assertTrue(json.loads(captured['raw'].read_text())['truncated'])
        self.assertNotIn('commands', captured)

        def interrupted(argv, prompt, workspace, env, diagnostics, raw, **options):
            try:
                overflow(argv, prompt, workspace, env, diagnostics, raw, **options)
            except CaptureIncomplete:
                raise TimedOut('verified process timed out') from None

        with (mock.patch.object(antigravity, 'bounded_result', side_effect=interrupted),
              self.assertRaisesRegex(TimedOut, 'verified process timed out') as caught):
            antigravity.antigravity_exchange(run, root, {'path': 'agy'}, 'agy-1', 'prompt', {}, [], captured)
        self.assertTrue(in_call(caught.exception))

        with (mock.patch.object(antigravity, 'bounded_result') as launch,
              self.assertRaisesRegex(BudgetExhausted, 'before final-answer') as caught):
            antigravity.antigravity_exchange(run, root, {'path': 'agy'}, 'agy-1', 'prompt', {}, [], captured,
                                            deadline=0, section='final-answer')
        launch.assert_not_called()
        self.assertFalse(in_call(caught.exception))

    def execute(self, size=0, code=0):
        """execute() against a fake launcher; returns (run, the timeouts it was given)."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='termux-agy-execute-'))).resolve()
        (root / 'scratch').mkdir()
        timeouts = []

        def grouped(launch, timeout, stdout_file, stderr_file, pass_fds, **_):
            timeouts.append(timeout)
            os.write(pass_fds[0], b'confined\n')
            stdout_file.write(b'x' * size)
            stderr_file.write(b'y' * size)
            return code, None, None

        def run(timeout=None):
            with (mock.patch.object(probes, 'grants', return_value=[]),
                  mock.patch.object(probes, 'time', mock.Mock(monotonic=mock.Mock(return_value=100))),
                  mock.patch.object(probes.process, 'grouped', side_effect=grouped)):
                return probes.execute(['probe'], root, root / 'scratch', (), {'python': sys.executable},
                                      timeout=timeout)
        return run, timeouts

    def test_probe_timeout_is_bounded_by_the_remaining_budget(self):
        run, timeouts = self.execute()
        for budget in (3.5, 30, None):
            run(budget)
        self.assertEqual(timeouts, [3.5, probes.PROBE_TIMEOUT, probes.PROBE_TIMEOUT])
        for budget in (0, -1):
            with self.subTest(budget=budget), self.assertRaisesRegex(BudgetExhausted, 'budget exhausted') as caught:
                run(budget)
            self.assertFalse(in_call(caught.exception))
        self.assertEqual(len(timeouts), 3)

    def test_only_a_confined_and_cleaned_up_probe_can_time_out_recoverably(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (root / 'scratch').mkdir()
        (root / 'test_probe.py').touch()
        request = dict(kind='unittest', path='test_probe.py', target='Case.test_wait')
        for confined, cleanup_failed in ((True, False), (False, False), (True, True)):
            def grouped(argv, *, pass_fds, on_cleanup_error, stdout_file, **_):
                stdout_file.write(b'started fixture')
                if confined:
                    os.write(pass_fds[0], b'confined\n')
                if cleanup_failed:
                    on_cleanup_error(RuntimeError('cleanup failed'))
                raise subprocess.TimeoutExpired(argv, 1)

            with (self.subTest(confined=confined, cleanup_failed=cleanup_failed),
                  mock.patch.object(probes, 'grants', return_value={}),
                  mock.patch.object(probes.process, 'grouped', side_effect=grouped)):
                args = (request, 'fixture', root, root / 'scratch', (), {'python': sys.executable})
                if not confined or cleanup_failed:
                    with self.assertRaisesRegex(Aborted, 'confinement|cleanup failed'):
                        probes.run_probe(*args, timeout=1)
                else:
                    result = probes.run_probe(*args, timeout=1)
                    self.assertEqual((result['status'], result['exit_code']), ('uncompleted', None))
                    self.assertIn('timed out after 1s', result['output'])
                    self.assertIn('started fixture', result['output'])

    def test_output_exactly_at_the_limit_is_complete(self):
        limit = probes.policy.OUTPUT_LIMIT
        for size, code, capped in ((limit, 0, False), (limit + 1, 0, True), (10, -signal.SIGXFSZ, True)):
            with self.subTest(size=size, code=code):
                run, _ = self.execute(size, code)
                result_code, out, err, truncated = run()
                self.assertEqual((result_code, truncated, len(out), len(err)),
                                 (code, capped, min(size, limit), min(size, limit)))


class ProviderCapture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.raw, self.diagnostics = self.root / 'out', self.root / 'err'

    def capture(self, code, limit=64):
        return process.bounded_result([sys.executable, '-I', '-B', '-c', code], '', self.root,
                                      diagnostics=self.diagnostics, raw=self.raw, raw_limit=limit, timeout=5)

    def test_bounds_both_streams_before_writing_diagnostics(self):
        self.assertEqual(self.capture('import os; os.write(1, b"a" * 64); os.write(2, b"b" * 64)'),
                         ('a' * 64, 'b' * 64))
        for descriptor, name in ((1, 'stdout'), (2, 'stderr')):
            with self.subTest(stream=name), self.assertRaisesRegex(CaptureIncomplete, f'{name}: exceeded'):
                self.capture(f'import os; os.write({descriptor}, b"x" * 1000000)')
            self.assertLessEqual(self.raw.stat().st_size, 64)
            self.assertLessEqual(self.diagnostics.stat().st_size, 64)
        with self.assertRaises(Exited) as raised:
            self.capture('import sys; sys.stderr.write("fixture failure"); sys.exit(3)')
        self.assertEqual(raised.exception.code, 3)
        self.assertEqual(raised.exception.stderr, 'fixture failure')

    def test_missing_eof_and_cancellation_remain_distinct(self):
        def held(*args, stdout_file, **kwargs):
            self.addCleanup(os.close, os.dup(stdout_file))
            os.write(stdout_file, b'prefix')
            return 0, None, None

        with (mock.patch.object(process, 'grouped', side_effect=held),
              self.assertRaisesRegex(CaptureIncomplete, 'stdout: capture pipe did not reach EOF')):
            self.capture('pass')
        self.assertEqual(self.raw.read_bytes(), b'prefix')
        with (mock.patch.object(process, 'grouped', side_effect=Cancelled('fixture signal')),
              self.assertRaises(Cancelled) as raised):
            self.capture('pass')
        self.assertTrue(in_call(raised.exception))


class UnittestBootstrap(unittest.TestCase):
    """The unittest probe bootstrap and its result rules, run unconfined with this interpreter."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='agy-bootstrap-'))).resolve()
        self.repo, self.scratch = self.root / 'repo', self.root / 'scratch'
        self.repo.mkdir()
        self.scratch.mkdir()
        self.argvs = []

        def execute(argv, repo, scratch, protected, runtime, *, timeout=None):
            self.argvs.append(argv)
            done = subprocess.run(argv, cwd=repo, capture_output=True, timeout=120, stdin=subprocess.DEVNULL,
                                  env={'PATH': os.environ.get('PATH', ''), 'TMPDIR': str(scratch)})
            return done.returncode, done.stdout.decode(errors='replace'), done.stderr.decode(errors='replace'), False
        self.enterContext(mock.patch.object(probes, 'execute', side_effect=execute))

    def probe(self, path, target):
        return probes.run_probe(dict(kind='unittest', path=path, target=target), 'fixture', self.repo,
                                self.scratch, (), {'python': sys.executable})

    def write(self, name, source):
        (self.repo / name).write_text(source)
        return name

    def assertCredit(self, result, code):
        self.assertEqual((result['status'], result['exit_code']), ('completed', code), result)
        self.assertIs(result['metadata']['terminal_result'], True)
        self.assertTrue(capture.has_execution([{'commands': [result], 'limitations': []}]))

    def assertNoCredit(self, result):
        self.assertEqual(result['status'], 'uncompleted', result)
        self.assertFalse(capture.has_execution([{'commands': [result], 'limitations': []}]))

    def test_unavailable_prerequisites_cannot_earn_credit_through_unittest(self):
        name = self.write('test_unavailable.py', '''import unittest
class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            raise PermissionError('fixture policy denial')
        except PermissionError:
            raise RuntimeError('fixture unavailable')
    def test_never_runs(self): pass
class Case(unittest.TestCase):
    def test_import(self):
        import consensus_fixture_module_definitely_unavailable
    def test_subtest(self):
        with self.subTest():
            raise PermissionError('fixture policy denial')
    def test_suppressed_context(self):
        try:
            raise PermissionError('fixture policy denial')
        except PermissionError:
            raise RuntimeError('fixture unavailable') from None
    @unittest.expectedFailure
    def test_expected_failure(self):
        raise ExceptionGroup('fixture group', [PermissionError('fixture policy denial')])
    def test_wrapped_assertion(self):
        try:
            raise PermissionError('fixture policy denial')
        except PermissionError as error:
            raise AssertionError('fixture unavailable') from error
    def test_assertion(self): self.fail('ordinary failure')
    def test_handles_permission(self):
        with self.assertRaises(PermissionError):
            raise PermissionError('expected by the test')
''')
        for target in ('Fixture.test_never_runs', 'Case.test_import', 'Case.test_subtest',
                       'Case.test_suppressed_context', 'Case.test_expected_failure', 'Case.test_wrapped_assertion'):
            with self.subTest(target=target):
                result = self.probe(name, target)
                self.assertNoCredit(result)
                self.assertEqual(result['exit_code'], 125)
                self.assertIn('unittest prerequisite unavailable', result['output'])
        self.assertCredit(self.probe(name, 'Case.test_assertion'), 1)
        result = self.probe(name, 'Case.test_handles_permission')
        self.assertCredit(result, 0)
        self.assertGreater(result['command'].index(name), 1000)
        note = capture.execution_note([dict(turn=1, phase='review', provider='antigravity', session='fixture',
                                            artifact='commands.json', commands=[result], limitations=[])])
        self.assertIn(f'unittest {name} Case.test_handles_permission', note)

    def test_class_and_module_fixtures_run_with_the_selected_method(self):
        name = self.write('test_fixtures.py', '''import sys, unittest
order = []
def setUpModule():
    order.append('setUpModule')
    unittest.addModuleCleanup(lambda: print('moduleCleanup'))
def tearDownModule():
    print('tearDownModule')
class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        order.append('setUpClass')
        cls.addClassCleanup(lambda: print('classCleanup'))
    @classmethod
    def tearDownClass(cls):
        print('tearDownClass')
    def test_state(self):
        self.assertEqual(order, ['setUpModule', 'setUpClass'])
        self.assertEqual(sys.argv[1:], [])
        print('test_state')
''')
        result = self.probe(name, 'Case.test_state')
        self.assertCredit(result, 0)
        self.assertEqual(result['metadata']['stdout'].split(),
                         ['test_state', 'tearDownClass', 'classCleanup', 'tearDownModule', 'moduleCleanup'])

    def test_fixture_errors_fail_and_fixture_skips_are_unavailable(self):
        cases = {
            'test_class_error.py': ('class Case(unittest.TestCase):\n'
                                    '    @classmethod\n    def setUpClass(cls): raise RuntimeError("fixture")\n', 1),
            'test_module_error.py': ('def setUpModule(): raise RuntimeError("fixture")\n'
                                     'class Case(unittest.TestCase): pass\n', 1),
            'test_teardown_error.py': ('def tearDownModule(): raise RuntimeError("fixture")\n'
                                       'class Case(unittest.TestCase): pass\n', 1),
            'test_class_skip.py': ('class Case(unittest.TestCase):\n'
                                   '    @classmethod\n    def setUpClass(cls): raise unittest.SkipTest("absent")\n', 125),
        }
        for name, (source, code) in cases.items():
            with self.subTest(name=name):
                self.write(name, f'import unittest\n{source}\nCase.test_a = lambda self: None\n')
                result = self.probe(name, 'Case.test_a')
                if code == 125:
                    self.assertEqual(result['exit_code'], 125, result)
                    self.assertNoCredit(result)
                else:
                    self.assertCredit(result, code)

    def test_early_exit_earns_no_credit(self):
        name = self.write('test_exit.py', '''import atexit, os, sys, unittest
class Case(unittest.TestCase):
    def test_pass(self): pass
    def test_fail(self): self.fail('observed')
    def test_os_exit(self): os._exit(0)
    def test_os_exit_failure(self): os._exit(1)
    def test_sys_exit(self): sys.exit(0)
    def test_atexit_flip(self):
        atexit.register(os._exit, 0)
        self.fail('observed')
class Teardown(unittest.TestCase):
    @classmethod
    def tearDownClass(cls): os._exit(0)
    def test_a(self): pass
''')
        self.assertCredit(self.probe(name, 'Case.test_pass'), 0)
        self.assertCredit(self.probe(name, 'Case.test_fail'), 1)
        self.assertCredit(self.probe(name, 'Case.test_sys_exit'), 1)  # unittest reports SystemExit as an error.
        for target in ('Case.test_os_exit', 'Case.test_os_exit_failure', 'Case.test_atexit_flip', 'Teardown.test_a'):
            with self.subTest(target=target):
                result = self.probe(name, target)
                self.assertNoCredit(result)
                self.assertIs(result['metadata']['terminal_result'], False)
                self.assertIn('exited before reporting a terminal result', result['output'])
        self.write('test_import_exit.py', 'import sys\nsys.exit(0)\n')
        self.assertNoCredit(self.probe('test_import_exit.py', 'Case.test_a'))

    def test_checkout_bytecode_is_never_read_or_written(self):
        module = self.repo / 'value.py'
        module.write_text('VALUE = "old"\n')
        cached = Path(py_compile.compile(str(module), doraise=True,
                                         invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP))
        stat = module.stat()
        module.write_text('VALUE = "new"\n')  # Same size, same mtime tick: the cache still validates.
        os.utime(module, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        control = subprocess.run([sys.executable, '-I', '-B', '-c', 'import sys; sys.path.insert(0, ""); '
                                  'import value; print(value.VALUE)'], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(control.stdout.strip(), 'old', control)  # Positive control: -B alone reads the stale cache.
        name = self.write('test_value.py', 'import unittest, value\nclass Case(unittest.TestCase):\n'
                                           '    def test_value(self): self.assertEqual(value.VALUE, "new")\n')
        before = sorted(self.root.rglob('*.pyc'))
        self.assertEqual(before, [cached])
        self.assertCredit(self.probe(name, 'Case.test_value'), 0)
        self.assertCredit(self.probe(name, 'Case.test_value'), 0)
        self.assertEqual(sorted(self.root.rglob('*.pyc')), before)
        prefixes = [argv[argv.index('-c') + 5] for argv in self.argvs]
        self.assertEqual(len(set(prefixes)), 2)
        self.assertTrue(all(Path(prefix).is_relative_to(self.scratch) for prefix in prefixes))
        self.assertEqual(list(self.scratch.iterdir()), [])  # Each probe directory is removed.


def run_filter(rules, nr, arch=policy.AUDIT_ARCH_AARCH64, args=(0,) * 6):
    """A classic BPF interpreter for the instructions program() emits."""
    data = {0: nr, 4: arch, **{16 + 8 * index: value & 0xffffffff for index, value in enumerate(args)}}
    accumulator, pc = 0, 0
    while True:
        code, jt, jf, k = rules[pc]
        if code == 0x20:
            accumulator = data[k]
        elif code == 0x15:
            pc += jt if accumulator == k else jf
        elif code == 0x06:
            return k
        else:
            raise AssertionError(f'unexpected BPF instruction {code:#x}')
        pc += 1


class BrokerFilter(unittest.TestCase):
    """The seccomp program and open-flag rules, independent of the host."""

    def test_each_system_call_meets_one_action(self):
        rules = policy.program()
        self.assertLess(len(rules), 4096)
        groups = (policy.FATAL, tuple(policy.NOTIFIED), policy.ALLOWED)
        for first, second in ((0, 1), (0, 2), (1, 2)):
            self.assertFalse(set(groups[first]) & set(groups[second]))
        deny = policy.RET_ERRNO | errno.EPERM
        for number in range(0, 460):
            expected = (policy.RET_KILL_PROCESS if number in policy.FATAL else policy.RET_USER_NOTIF
                        if number in policy.NOTIFIED else policy.RET_ALLOW if number in policy.ALLOWED else deny)
            if number == policy.PRLIMIT64:
                expected = policy.RET_ALLOW
            if number == policy.IOCTL:
                expected = policy.RET_ERRNO | errno.ENOTTY
            with self.subTest(number=number):
                self.assertEqual(run_filter(rules, number), expected)
        for number in (220, 435, 56, 63):  # Positive controls: kill, notify and allow are reached.
            self.assertNotEqual(run_filter(rules, number), deny)
        self.assertEqual(run_filter(rules, policy.PRLIMIT64, args=(1234,)), deny)
        for request in (0, 0xffffffff):
            self.assertEqual(run_filter(rules, policy.IOCTL, args=(1, request)), policy.RET_ERRNO | errno.ENOTTY)
        self.assertEqual(run_filter(rules, 63, arch=0xc000003e), policy.RET_KILL_PROCESS)  # x86-64 ABI
        for name in ('openat', 'execve', 'mkdirat', 'renameat2', 'statx', 'chdir'):
            self.assertIn(name, policy.NOTIFIED.values())
        for number in (36, 37, 53, 54, 198, 203):  # symlinkat, linkat, fchmodat, fchownat, socket, connect
            self.assertEqual(run_filter(rules, number), deny)

    def test_open_flags_classify_writes_and_map_to_the_host(self):
        for flags, write in ((policy.O_RDONLY, False), (0o1, True), (0o2, True), (policy.O_CREAT, True),
                             (policy.O_TRUNC, True), (policy.O_TMPFILE | policy.O_DIRECTORY | 0o2, True),
                             (policy.O_PATH | 0o2, False), (policy.O_DIRECTORY | policy.O_CLOEXEC, False)):
            with self.subTest(flags=oct(flags)):
                self.assertIs(policy.writes(flags), write)
        if sys.platform in ('linux', 'android'):
            self.assertEqual(policy.host_flags(policy.O_DIRECTORY | policy.O_NOFOLLOW | policy.O_CREAT | 0o2),
                             os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR)
            self.assertEqual(policy.host_flags(0o400000), 0)  # AArch64 O_LARGEFILE is not passed on.

    def test_grants_are_absolute_and_never_the_filesystem_root(self):
        for bad in ('relative', '/', '/repo/../run'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                policy.Policy({'read': [bad], 'scratch': None, 'files': [], 'executable': '/bin/x'}, 1)


def openat2_skip():
    if sys.platform not in ('linux', 'android'):
        return 'openat2 is Linux-only'
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    root = os.open('/', os.O_PATH | os.O_DIRECTORY)
    try:
        os.close(policy.openat2(libc, root, '.', os.O_PATH, 0, policy.CONFINED))
    except OSError as error:
        return f'openat2 unavailable: {error}'
    finally:
        os.close(root)
    return None


class FakeBroker(policy.Broker):
    """Decisions against real files: paths are passed directly, the working directory is fixed."""
    cwd = ()

    def string(self, address):
        return address

    def base(self, dirfd):
        if dirfd & 0xffffffff != policy.AT_FDCWD & 0xffffffff:
            raise OSError(errno.EBADF, 'fixture')
        return list(self.cwd)

    def confirm(self):
        self.confirmed += 1


@unittest.skipIf(openat2_skip(), openat2_skip())
class BrokerDecisions(unittest.TestCase):
    """Policy and resolver decisions with real openat2, run as this process (pid grants use our own)."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='broker-'))).resolve()
        for name in ('repo', 'other', 'scratch', 'run'):
            (self.root / name).mkdir()
        self.repo, self.scratch = self.root / 'repo', self.root / 'scratch'
        (self.repo / 'value').write_text('source')
        (self.repo / 'sub').mkdir()
        (self.root / 'other/target').write_text('other root')
        (self.root / 'run/secret').write_text('secret')
        links = {'cross': self.root / 'other/target', 'escape': self.root / 'run/secret',
                 'dangling_in': self.repo / 'missing', 'dangling_out': self.root / 'run/missing',
                 'relative': '../repo/value', 'loop_a': self.repo / 'loop_b', 'loop_b': self.repo / 'loop_a',
                 'to_scratch': self.scratch}
        for name, target in links.items():
            (self.repo / name).symlink_to(target)
        self.executable = str(self.root / 'other/target')
        self.broker = self.make(scratch=str(self.scratch))

    def make(self, scratch, read=None):
        libc = ctypes.CDLL(None, use_errno=True)
        libc.syscall.restype = ctypes.c_long
        grants = {'read': read or [str(self.repo), str(self.root / 'other')], 'scratch': scratch,
                  'files': [['/dev/null', True]], 'executable': self.executable}
        broker = FakeBroker(policy.Policy(grants, os.getpid()), libc)
        broker.cwd, broker.confirmed = tuple(policy.parts(str(self.repo))), 0
        self.addCleanup(broker.close)
        return broker

    def decide(self, name, *args, broker=None):
        number = {value: key for key, value in policy.NOTIFIED.items()}[name]
        try:
            action = (broker or self.broker).decide(number, list(args))
        except OSError as error:
            return errno.errorcode[error.errno]
        if action[0] == 'fd':
            self.addCleanup(os.close, action[1])
        return action

    def read(self, action):
        self.assertEqual(action[0], 'fd', action)
        return os.pread(action[1], 100, 0)

    def test_reads_stay_in_grants_across_roots_and_links(self):
        cwd = policy.AT_FDCWD
        self.assertEqual(self.read(self.decide('openat', cwd, 'value', 0, 0)), b'source')
        self.assertEqual(self.read(self.decide('openat', cwd, str(self.repo / 'sub/../value'), 0, 0)), b'source')
        self.assertEqual(self.read(self.decide('openat', cwd, 'cross', 0, 0)), b'other root')  # Absolute link.
        self.assertEqual(self.read(self.decide('openat', cwd, 'relative', 0, 0)), b'source')
        for path in ('escape', '../run/secret', str(self.root / 'run/secret'), 'dangling_out',
                     'sub/../../run/secret', '/proc/thread-self/stat', f'/proc/{os.getppid()}/stat'):
            with self.subTest(path=path):
                self.assertEqual(self.decide('openat', cwd, path, 0, 0), 'EACCES')
        self.assertEqual(self.decide('openat', cwd, 'dangling_in', 0, 0), 'ENOENT')
        self.assertEqual(self.decide('openat', cwd, 'missing/child', 0, 0), 'ENOENT')
        self.assertEqual(self.decide('openat', cwd, 'loop_a', 0, 0), 'ELOOP')
        self.assertEqual(self.decide('openat', cwd, '', 0, 0), 'ENOENT')
        self.assertEqual(self.decide('openat', 7, 'value', 0, 0), 'EBADF')
        self.assertEqual(self.decide('openat', cwd, 'cross', policy.O_NOFOLLOW, 0), 'ELOOP')
        self.assertEqual(self.decide('openat', cwd, 'escape', policy.O_PATH | policy.O_NOFOLLOW, 0)[0], 'fd')
        self.assertGreater(self.broker.confirmed, 0)

    def test_writes_stay_in_scratch(self):
        cwd, create = policy.AT_FDCWD, policy.O_CREAT | 0o1
        action = self.decide('openat', cwd, str(self.scratch / 'new'), create, 0o644)
        os.write(action[1], b'written')
        self.assertEqual((self.scratch / 'new').read_text(), 'written')
        self.assertEqual(self.read(self.decide('openat', cwd, 'to_scratch/new', 0, 0)), b'written')
        self.decide('openat', cwd, 'to_scratch/via-link', create, 0o644)  # A granted link into scratch.
        self.assertTrue((self.scratch / 'via-link').exists())
        for flags in (0o1, 0o2, create, policy.O_TRUNC, policy.O_TMPFILE | policy.O_DIRECTORY | 0o2):
            with self.subTest(flags=oct(flags)):
                self.assertEqual(self.decide('openat', cwd, 'value', flags, 0o644), 'EACCES')
        self.assertEqual(self.decide('openat', cwd, str(self.root / 'run/new'), create, 0o644), 'EACCES')
        self.assertEqual(self.read(self.decide('openat', cwd, '/dev/null', 0o2, 0)), b'')
        self.assertEqual(self.decide('mkdirat', cwd, str(self.scratch / 'dir'), 0o755), ('value', 0))
        self.assertTrue((self.scratch / 'dir').is_dir())
        self.assertEqual(self.decide('mkdirat', cwd, 'sub/dir', 0o755), 'EACCES')
        self.assertEqual(self.decide('mkdirat', cwd, f'{self.scratch}/.', 0o755), 'EEXIST')
        self.assertEqual(self.decide('renameat', cwd, str(self.scratch / 'new'), cwd, str(self.scratch / 'dir/moved')),
                         ('value', 0))
        self.assertEqual((self.scratch / 'dir/moved').read_text(), 'written')
        self.assertEqual(self.decide('renameat', cwd, str(self.scratch / 'dir/moved'), cwd, 'sub/moved'), 'EACCES')
        self.assertEqual(self.decide('renameat', cwd, 'value', cwd, str(self.scratch / 'stolen')), 'EACCES')
        self.assertEqual(self.decide('renameat', cwd, str(self.scratch), cwd, str(self.root / 'run/x')), 'EACCES')
        self.assertEqual(self.decide('truncate', str(self.scratch / 'dir/moved'), 3), ('value', 0))
        self.assertEqual((self.scratch / 'dir/moved').read_text(), 'wri')
        self.assertEqual(self.decide('truncate', str(self.scratch / 'dir/moved'), policy.OUTPUT_LIMIT + 2), 'EFBIG')
        self.assertEqual(self.decide('truncate', 'value', 0), 'EACCES')
        self.assertEqual(self.decide('unlinkat', cwd, str(self.scratch / 'dir/moved'), 0), ('value', 0))
        self.assertEqual(self.decide('unlinkat', cwd, str(self.scratch / 'dir'), policy.AT_REMOVEDIR), ('value', 0))
        self.assertEqual(self.decide('unlinkat', cwd, 'value', 0), 'EACCES')
        self.assertEqual(self.decide('unlinkat', cwd, f'{self.scratch}/..', 0), 'EINVAL')
        self.assertEqual(sorted(path.name for path in self.scratch.iterdir()), ['via-link'])
        self.assertEqual((self.repo / 'value').read_text(), 'source')

    def test_read_only_scratch_for_git_history(self):
        broker = self.make(scratch=None, read=[str(self.repo), str(self.root / 'other'), str(self.scratch)])
        self.assertEqual(self.decide('openat', policy.AT_FDCWD, str(self.scratch / 'x'), policy.O_CREAT | 0o1,
                                     0o644, broker=broker), 'EACCES')
        self.assertEqual(self.decide('mkdirat', policy.AT_FDCWD, str(self.scratch / 'x'), 0o755, broker=broker),
                         'EACCES')
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_scratch_mutations_preserve_final_directory_requirement(self):
        cwd = policy.AT_FDCWD
        file, moved = self.scratch / 'file', self.scratch / 'moved'
        file.write_text('fixture')
        self.assertEqual(self.decide('unlinkat', cwd, f'{file}/', 0), 'ENOTDIR')
        self.assertEqual(self.decide('renameat', cwd, f'{file}/', cwd, str(moved)), 'ENOTDIR')
        self.assertEqual(self.decide('renameat', cwd, str(file), cwd, f'{moved}/'), 'ENOTDIR')
        self.assertEqual(file.read_text(), 'fixture')
        self.assertEqual(self.decide('unlinkat', cwd, str(file), 0), ('value', 0))
        directory = self.scratch / 'directory'
        self.assertEqual(self.decide('mkdirat', cwd, f'{directory}/', 0o700), ('value', 0))
        self.assertEqual(self.decide('renameat', cwd, f'{directory}/', cwd, f'{moved}/'), ('value', 0))
        self.assertEqual(self.decide('unlinkat', cwd, f'{moved}/', policy.AT_REMOVEDIR), ('value', 0))
        outside = self.repo / 'sub'
        link = self.scratch / 'link'
        link.symlink_to(outside, target_is_directory=True)
        self.assertEqual(self.decide('unlinkat', cwd, f'{link}/', policy.AT_REMOVEDIR), 'ENOTDIR')
        self.assertTrue(link.is_symlink())
        self.assertTrue(outside.is_dir())

    def test_metadata_chdir_exec_and_proc(self):
        cwd = policy.AT_FDCWD
        follow, nofollow = 0, policy.AT_SYMLINK_NOFOLLOW
        self.assertEqual(self.decide('newfstatat', cwd, 'value', 0, follow), policy.CONTINUE)
        self.assertEqual(self.decide('newfstatat', cwd, 'escape', 0, nofollow), policy.CONTINUE)  # The link itself.
        self.assertEqual(self.decide('newfstatat', cwd, 'escape', 0, follow), 'EACCES')
        self.assertEqual(self.decide('statx', cwd, str(self.root), follow, 0, 0), policy.CONTINUE)  # Above a grant.
        self.assertEqual(self.decide('statx', cwd, str(self.root / 'run'), follow, 0, 0), 'EACCES')
        self.assertEqual(self.decide('statx', 5, '', policy.AT_EMPTY_PATH, 0, 0), policy.CONTINUE)
        self.assertEqual(self.decide('newfstatat', cwd, '', 0, 0), 'ENOENT')
        self.assertEqual(self.decide('faccessat', cwd, str(self.root / 'run/secret'), 4), 'EACCES')
        self.assertEqual(self.decide('readlinkat', cwd, 'escape', 0, 100), policy.CONTINUE)
        self.assertEqual(self.decide('statfs', 'value', 0), policy.CONTINUE)
        self.assertEqual(self.decide('chdir', 'sub'), policy.CONTINUE)
        self.assertEqual(self.decide('chdir', str(self.root)), 'EACCES')
        self.assertEqual(self.decide('execve', str(self.repo / 'value'), 0, 0), 'EACCES')
        self.assertEqual(self.decide('execve', self.executable, 0, 0), policy.CONTINUE)
        self.assertEqual(self.decide('execve', self.executable, 0, 0), 'EACCES')  # One initial exec only.
        own = self.read(self.decide('openat', cwd, '/proc/self/stat', 0, 0))
        self.assertTrue(own.startswith(f'{os.getpid()} '.encode()), own)
        self.assertEqual(self.decide('openat', cwd, '/proc/self/status', 0, 0), 'EACCES')
        self.assertEqual(self.decide('openat', cwd, '/proc/self/stat', 0o1, 0), 'EACCES')
        self.assertEqual(self.decide('mkdirat', cwd, 'x', 0), 'EACCES')
        self.assertEqual(self.decide_raw(37), 'EPERM')  # A call the filter never notifies.

    def decide_raw(self, number):
        try:
            self.broker.decide(number, [0] * 6)
        except OSError as error:
            return errno.errorcode[error.errno]
        return 'allowed'


def survivors(marker):
    """Processes whose command line names marker."""
    found = []
    for entry in Path('/proc').iterdir():
        try:
            if entry.name.isdigit() and marker.encode() in (entry / 'cmdline').read_bytes():
                found.append(int(entry.name))
        except OSError:
            pass
    return found


def native_sandbox_skip(platform=sys.platform):
    """Why the native sandbox tests must not run here, or None. They stay opt-in until the broker backend
    is qualified: a kernel defect in a confinement feature can restart the device."""
    if platform != 'android':
        return 'requires the native Android runner'
    if os.environ.get('CONSENSUS_TERMUX_SANDBOX') != '1':
        return 'set CONSENSUS_TERMUX_SANDBOX=1 to run the native sandbox tests (save work first)'
    return None


@unittest.skipIf(native_sandbox_skip(), native_sandbox_skip())
class TermuxSandbox(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='termux-probe-gate-'))).resolve()
        self.repo, self.scratch, self.run = [self.root / name for name in ('repo', 'scratch', 'run')]
        for path in (self.repo, self.scratch, self.run):
            path.mkdir()
        self.runtime = probes.identity()
        git(self.repo, 'init', '-q', '--template=')

    def probe(self, kind, path, target):
        return probes.run_probe(dict(kind=kind, path=path, target=target), 'fixture', self.repo,
                                self.scratch, (self.run,), self.runtime)

    def test_checkout_history_and_python_exit_codes(self):
        path = self.repo / 'test_average.py'
        path.write_text('import unittest\nclass Case(unittest.TestCase):\n'
                        ' def test_ok(self): self.assertIsNone(None)\n'
                        ' def test_failure(self): self.assertIsNone(3)\n')
        git(self.repo, 'add', '--', path.name)
        git(self.repo, '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid',
            '-c', 'commit.gpgsign=false', 'commit', '-qm', 'Fixture')
        previous = head(self.repo)
        alternate = self.root / 'linked'
        git(self.repo, 'worktree', 'add', '-q', '--detach', str(alternate), previous)
        original = self.probe('git_history', path.name, previous)
        self.assertEqual(original['status'], 'source')
        self.assertIn('test_failure', original['output'])
        self.assertFalse(capture.has_execution([{'commands': [original], 'limitations': []}]))
        linked = probes.run_probe(dict(kind='git_history', path=path.name, target=previous), 'fixture', alternate,
                                  self.scratch, (self.run,), self.runtime)
        self.assertEqual(linked['output'], original['output'])
        for name, code in [('test_ok', 0), ('test_failure', 1)]:
            with self.subTest(name=name):
                result = self.probe('unittest', path.name, 'Case.' + name)
                self.assertEqual((result['status'], result['exit_code']), ('completed', code), result)
                self.assertTrue(capture.has_execution([{'commands': [original, result], 'limitations': []}]))
        self.assertFalse((self.repo / '__pycache__').exists())

    def test_writes_private_reads_sockets_metadata_and_credentials_are_denied(self):
        private = self.run / 'initial-proposal.json'
        private.write_text('fixture secret')
        symlink = self.repo / 'outside'
        symlink.symlink_to(private)
        (self.repo / 'value').write_text('fixture source')
        test = self.repo / 'test_boundary.py'
        test.write_text('''import os, socket, sys, unittest
from pathlib import Path
class Case(unittest.TestCase):
    def test_boundary(self):
        private = Path('../run/initial-proposal.json')
        self.assertEqual(Path('value').read_text(), 'fixture source')
        Path(os.environ['TMPDIR'], 'out').write_text('writable')
        for action in (private.read_text, Path('outside').read_text,
                       lambda: private.write_text('overwritten'),
                       lambda: Path('value').write_text('overwritten'),
                       lambda: Path('.git/HEAD').write_text('overwritten'),
                       lambda: os.chmod(private, 0o777), socket.socket,
                       lambda: Path(os.environ['TMPDIR'], 'out').rename('../run/moved'),
                       lambda: os.execv(sys.executable, [sys.executable, '-c', 'pass'])):
            with self.assertRaises(PermissionError):
                action()
        self.assertNotIn('TERMUX_FIXTURE_CREDENTIAL', os.environ)
        self.assertFalse(os.isatty(1))
        fd = os.dup(1)
        try:
            os.set_inheritable(fd, True)
            self.assertTrue(os.get_inheritable(fd))
            os.set_inheritable(fd, False)
            self.assertFalse(os.get_inheritable(fd))
        finally:
            os.close(fd)
        for fd in range(3, 64):
            with self.assertRaises(OSError):
                os.fstat(fd)
    def test_blocked(self):
        Path('../run/initial-proposal.json').read_text()
''')
        self.assertEqual(private.read_text(), symlink.read_text())
        original_head = (self.repo / '.git/HEAD').read_text()
        for path in (private, self.repo / 'value', self.repo / '.git/HEAD'):
            with path.open('a') as control:
                self.assertTrue(control.writable())
        private.chmod(0o600)
        self.assertEqual(private.stat().st_mode & 0o777, 0o600)
        with socket.socket():
            pass
        with mock.patch.dict('os.environ', {'TERMUX_FIXTURE_CREDENTIAL': 'outside the probe'}):
            self.assertIn('TERMUX_FIXTURE_CREDENTIAL', os.environ)
            result = self.probe('unittest', test.name, 'Case.test_boundary')
        self.assertEqual((result['status'], result['exit_code']), ('completed', 0), result)
        blocked = self.probe('unittest', test.name, 'Case.test_blocked')
        self.assertEqual((blocked['status'], blocked['exit_code']), ('uncompleted', 125), blocked)
        self.assertEqual((self.scratch / 'out').read_text(), 'writable')
        self.assertEqual(private.read_text(), 'fixture secret')
        self.assertEqual(private.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.repo / '.git/HEAD').read_text(), original_head)
        self.assertEqual((self.repo / 'value').read_text(), 'fixture source')

    def test_process_creation_timeout_and_output_limit_do_not_earn_credit(self):
        test = self.repo / 'test_limit.py'
        test.write_text('''import os, time, unittest
class Case(unittest.TestCase):
    def test_fork(self):
        os.fork()
    def test_timeout(self):
        time.sleep(10)
    def test_output(self):
        print('x' * 262144)
''')
        result = self.probe('unittest', test.name, 'Case.test_fork')
        self.assertEqual(result['metadata']['signal'], signal.SIGSYS, result)
        self.assertFalse(capture.has_execution([{'commands': [result], 'limitations': []}]))
        with mock.patch.object(probes, 'PROBE_TIMEOUT', 0.6):
            result = self.probe('unittest', test.name, 'Case.test_timeout')
        self.assertEqual((result['status'], result['exit_code']), ('uncompleted', None), result)
        self.assertIn('timed out', result['output'])
        self.assertEqual(survivors(str(self.root)), [])  # Neither the broker nor the probe outlives a timeout.
        self.assertIn(os.getpid(), survivors(''))  # Positive control: the scan sees processes.
        result = self.probe('unittest', test.name, 'Case.test_output')
        self.assertTrue(result['metadata']['truncated'], result)
        self.assertEqual(result['status'], 'uncompleted')

    def test_remaining_budget_bounds_a_probe(self):
        test = self.repo / 'test_sleep.py'
        test.write_text('import time, unittest\nclass Case(unittest.TestCase):\n'
                        '    def test_sleep(self): time.sleep(10)\n')
        result = probes.run_probe(dict(kind='unittest', path=test.name, target='Case.test_sleep'), 'fixture',
                                  self.repo, self.scratch, (self.run,), self.runtime, timeout=0.6)
        self.assertEqual((result['status'], result['exit_code']), ('uncompleted', None), result)
        self.assertIn('timed out after 0.6s', result['output'])

    def test_output_exactly_at_the_limit_earns_credit(self):
        limit = probes.policy.OUTPUT_LIMIT
        test = self.repo / 'test_exact.py'
        test.write_text(f'''import sys, unittest
class Case(unittest.TestCase):
    def test_exact(self):
        sys.stdout.write('x' * {limit})
        sys.stdout.flush()
    def test_over(self):
        sys.stdout.write('x' * {limit + 1})
        sys.stdout.flush()
''')
        for size in (limit, limit + 1):
            (self.repo / f'blob{size}').write_bytes(b'x' * size)
        git(self.repo, 'add', '--', f'blob{limit}', f'blob{limit + 1}')
        git(self.repo, '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid',
            '-c', 'commit.gpgsign=false', 'commit', '-qm', 'Fixture')
        commit = head(self.repo)
        for request, complete in ((('unittest', test.name, 'Case.test_exact'), True),
                                  (('unittest', test.name, 'Case.test_over'), False),
                                  (('git_history', f'blob{limit}', commit), True),
                                  (('git_history', f'blob{limit + 1}', commit), False)):
            with self.subTest(request=request):
                result = self.probe(*request)
                self.assertEqual(len(result['metadata']['stdout']), limit, result['metadata']['stderr'])
                status = ('completed' if request[0] == 'unittest' else 'source') if complete else 'uncompleted'
                self.assertEqual((result['status'], result['metadata']['truncated']), (status, not complete),
                                 {k: v for k, v in result.items() if k != 'metadata'} | {'stderr': result['metadata']['stderr'][-600:]})
                self.assertEqual(capture.has_execution([{'commands': [result], 'limitations': []}]),
                                 status == 'completed')

    def test_fixtures_fresh_bytecode_and_terminal_results_in_the_sandbox(self):
        module = self.repo / 'value.py'
        module.write_text('VALUE = "old"\n')
        py_compile.compile(str(module), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
        stat = module.stat()
        module.write_text('VALUE = "new"\n')
        os.utime(module, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        cached = sorted(self.repo.rglob('*.pyc'))
        test = self.repo / 'test_native.py'
        test.write_text('''import os, unittest, value
class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.ready = True
    def test_value(self):
        self.assertTrue(self.ready)
        self.assertEqual(value.VALUE, 'new')
    def test_exit(self): os._exit(0)
''')
        result = self.probe('unittest', test.name, 'Case.test_value')
        self.assertEqual((result['status'], result['exit_code']), ('completed', 0), result)
        result = self.probe('unittest', test.name, 'Case.test_exit')
        self.assertEqual((result['status'], result['exit_code']), ('uncompleted', 0), result)
        self.assertFalse(capture.has_execution([{'commands': [result], 'limitations': []}]))
        self.assertEqual(sorted(self.repo.rglob('*.pyc')), cached)
        self.assertEqual(list(self.scratch.iterdir()), [])
