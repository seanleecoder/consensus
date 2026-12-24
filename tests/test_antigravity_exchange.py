"""Antigravity's typed check requests, its two exchanges and the unittest bootstrap, without a sandbox."""
import json
import os
from pathlib import Path
import py_compile
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests import test_consensus as fixtures
from consensus_core import antigravity, capture, darwin_probes as probes, platform_policy, process, rendering, replay
from consensus_core.errors import Aborted, BudgetExhausted, Cancelled, CaptureIncomplete, Exited, Failed, TimedOut, in_call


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

    def test_run_notes_name_the_backend_and_keep_archived_wording(self):
        for backend, wording in (('termux-seccomp-notif', 'seccomp-broker'), ('termux-landlock-seccomp', 'Landlock/seccomp')):
            with self.subTest(backend=backend):
                notes = rendering.run_notes({'antigravity_runner': {'backend': backend}})
                self.assertTrue(any(f'native Termux {wording} runner' in note for note in notes), notes)

    def test_bad_request_and_failed_resume_do_not_publish_commands(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='agy-turn-'))).resolve()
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
                  mock.patch.object(platform_policy, 'platform_kind', return_value='darwin'),
                  mock.patch.object(probes, 'identity', return_value=runner),
                  mock.patch.object(probes, 'check_setup'),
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
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='agy-turn-'))).resolve()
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
              mock.patch.object(platform_policy, 'platform_kind', return_value='darwin'),
              mock.patch.object(probes, 'identity', return_value=runner),
              mock.patch.object(probes, 'check_setup'),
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
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='agy-exchange-'))).resolve()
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

    def execute(self, size=0):
        """execute() against a fake launcher; returns (run, the timeouts it was given)."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='agy-execute-'))).resolve()
        (root / 'scratch').mkdir()
        timeouts = []

        def grouped(argv, stdin, *, timeout, stdout_file, stderr_file, pass_fds, **_):
            timeouts.append(timeout)
            os.write(pass_fds[0], probes.policy.RECEIPT)
            for descriptor, byte in ((stdout_file, b'x'), (stderr_file, b'y')):
                left = size
                while left:
                    left -= os.write(descriptor, byte * left)
            return 0, None, None

        def run(kind='unittest', timeout=None):
            with (mock.patch.object(probes, 'grants', return_value=([], [], ())),
                  mock.patch.object(probes, 'time', mock.Mock(monotonic=mock.Mock(return_value=100))),
                  mock.patch.object(probes.process, 'grouped', side_effect=grouped)):
                return probes.execute(kind, [sys.executable], root, root, root / 'scratch', (),
                                      {'python': sys.executable}, timeout=timeout)
        return run, timeouts

    def test_probe_timeout_is_bounded_by_the_remaining_budget(self):
        run, timeouts = self.execute()
        for kind, budget in (('unittest', 3.5), ('unittest', 30), ('unittest', None), ('js_test', 30), ('js_test', None)):
            run(kind, budget)
        self.assertEqual(timeouts, [3.5, probes.SHORT_TIMEOUT, probes.SHORT_TIMEOUT, 30, probes.PROBE_TIMEOUT])
        for budget in (0, -1):
            with self.subTest(budget=budget), self.assertRaisesRegex(BudgetExhausted, 'budget exhausted') as caught:
                run(timeout=budget)
            self.assertFalse(in_call(caught.exception))
        self.assertEqual(len(timeouts), 5)

    def test_output_exactly_at_the_limit_is_complete(self):
        limit = probes.policy.OUTPUT_LIMIT
        for size, capped in ((limit, False), (limit + 1, True)):
            with self.subTest(size=size):
                run, _ = self.execute(size)
                code, out, err, truncated = run()
                self.assertEqual((code, truncated, len(out), len(err)), (0, capped, limit, limit))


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

        def execute(kind, argv, cwd, repo, scratch, protected, runtime, *, timeout=None, stdin=None):
            self.argvs.append(argv)
            done = subprocess.run(argv, cwd=cwd, capture_output=True, timeout=120, input=stdin,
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


# consult.py with the macOS sandbox replaced: this runner reports one completed unittest for every request.
FAKE_MAC = """import sys
from consensus_core import darwin_probes, engine, platform_policy
from unittest import mock
def probe(request, id_, repo, scratch, protected, runtime, *, timeout=None):
    return {'id': id_, 'cwd': str(repo), 'exit_code': 0, 'status': 'completed', 'command': 'fixture unittest',
            'output': 'observed-marker', 'metadata': {'request': request}}
with (mock.patch.object(platform_policy, 'platform_kind', return_value='darwin'),
      mock.patch.object(darwin_probes, 'identity', return_value={'backend': darwin_probes.BACKEND}),
      mock.patch.object(darwin_probes, 'check_setup'), mock.patch.object(darwin_probes, 'run_probe', side_effect=probe)):
    sys.exit(engine.main())
"""


class VerifiedRespond(fixtures.ConsultFixture, unittest.TestCase):
    PROBE = {'kind': 'unittest', 'path': 'test_a.py', 'target': 'Case.test_a'}

    def mac(self, *args, stdin=''):
        code = f'import sys; sys.path.insert(0, {str(self.entry.parent)!r})\nimport consult\n{FAKE_MAC}'
        done = subprocess.run([sys.executable, '-I', '-B', '-c', code, *args], input=stdin, capture_output=True,
                              text=True, cwd=self.repo, env=self.env)
        return done.returncode, done.stdout, done.stderr

    def state(self, run):
        return json.loads((run / 'state.json').read_text())

    def test_respond_runs_checks_on_macos_and_is_refused_elsewhere(self):
        new = ('new', '--driver', 'codex', '--with', 'antigravity', '--mode', 'respond', '--title', 'T')
        with self.subTest('elsewhere'):
            if sys.platform != 'darwin':
                for extra in ((), ('--verify',)):
                    code, out, err = self.consult(*new, *extra)
                    self.assertEqual((code, out), (1, ''), err)
                    self.assertIn('Antigravity verification needs macOS on arm64', err)
                    self.assertIn('use claude, codex or grok', err)
                self.assertFalse((self.home / 'state').exists())
        code, out, err = self.mac(*new)
        self.assertEqual(code, 0, err)
        run = Path(out.strip())
        self.assertEqual((self.state(run)['format'], self.state(run)['verify']), (12, True))
        claim = 'average([]) divides by zero'
        code, _, err = self.mac('supply', str(run), stdin=json.dumps({
            'source': {'kind': 'pasted', 'label': 'Review', 'url': '', 'head': '', 'retrieval': 'pasted'}, 'raw': claim,
            'items': [{'ref': 'f1', 'claim': claim, 'excerpt': claim, 'path': 'tracked.txt', 'line': '', 'side': '',
                       'commit': '', 'url': ''}]}))
        self.assertEqual(code, 0, err)
        item = {'id': '1', 'disposition': 'withdraw', 'closure': 'refuted', 'reason': 'driver-only-reason',
                'evidence': 'test_a.py', 'thread': None, 'duplicate_of': '', 'recurrence_of': ''}
        (run / 'proposal.json').write_text(json.dumps({'items': [item]}))
        judged = {'id': '1', 'disposition': 'withdraw', 'reason': 'the test passes', 'evidence': 'observed-marker',
                  'check': 'executed', 'unresolved_prerequisite': '', 'closure': 'refuted', 'duplicate_of': '',
                  'recurrence_of': ''}
        self.script('agy', {'text': {'probes': [self.PROBE]}}, {'text': {'items': [judged], 'additions': []}})
        code, _, err = self.mac('assess', str(run))
        self.assertEqual(code, 0, err)
        request, final = [call['stdin'] for call in self.calls('agy') if call['stdin']][-2:]
        self.assertIn('raw-001.txt', request)
        self.assertNotIn('driver-only-reason', request + final)
        self.assertIn('observed-marker', final)
        state = self.state(run)
        digest = fixtures.consult.plan_digest(json.loads((run / 'proposal.json').read_text()), state['registry_sha'],
                                              fixtures.consult.source_pins(state), state['scope'])
        self.script('agy', {'text': {'probes': []}}, {'text': {
            'revision': 1, 'proposal_sha': digest, 'additions': [],
            'items': [{**judged, 'wording': 'approve', 'suggestion': ''}]}})
        code, out, err = self.mac('review', str(run))
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.state(run)['status'], 'agreed')
        self.assertIn('native macOS darwin-seatbelt-v1 runner', (run / 'outcome.md').read_text())
        self.assertEqual(replay.run_report(run)['status'], 'agreed')


if __name__ == '__main__':
    unittest.main()
