"""Typed requests and native Android probe controls."""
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
from consensus_core import agy_probes as probes, antigravity, capture, termux_policy as policy
from consensus_core.errors import Aborted, Failed, TimedOut
from consensus_core.integrity import git, head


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

    def test_no_runtime_is_qualified(self):
        self.assertEqual(probes.config.AGY_PROBE_QUALIFICATIONS, {})

    def test_unsafe_kernel_is_refused_before_any_landlock_call(self):
        unsafe = next(iter(policy.LANDLOCK_UNSAFE_KERNELS))
        uname = os.uname_result(('Linux', 'localhost', unsafe, '#1', 'aarch64'))
        safe = os.uname_result(('Linux', 'localhost', '6.12.0-other', '#1', 'aarch64'))
        with (mock.patch.object(policy.sys, 'platform', 'android'),
              mock.patch.object(policy.os, 'uname', return_value=uname),
              mock.patch.object(policy.ctypes, 'CDLL') as cdll):
            with self.assertRaisesRegex(OSError, 'Landlock is unsafe on kernel'):
                policy.native()
            with self.assertRaisesRegex(OSError, 'Landlock is unsafe on kernel'):
                policy.confine([])
            with self.assertRaisesRegex(Failed, 'runner unavailable: .*Landlock is unsafe'):
                probes.identity()
        cdll.assert_not_called()
        with (mock.patch.object(policy.sys, 'platform', 'android'),  # Positive control: other kernels proceed.
              mock.patch.object(policy.os, 'uname', return_value=safe),
              mock.patch.object(policy.ctypes, 'CDLL', side_effect=OSError('stub libc')) as cdll):
            with self.assertRaisesRegex(OSError, 'stub libc'):
                policy.native()
        cdll.assert_called_once()

    def test_native_sandbox_tests_need_an_explicit_opt_in(self):
        with mock.patch.dict('os.environ', {}, clear=True):
            self.assertIn('CONSENSUS_TERMUX_SANDBOX=1', native_sandbox_skip(platform='android', release='6.12.0-other'))
        with mock.patch.dict('os.environ', {'CONSENSUS_TERMUX_SANDBOX': '1'}):
            self.assertIsNone(native_sandbox_skip(platform='android', release='6.12.0-other'))
            self.assertIn('unsafe', native_sandbox_skip(platform='android',
                                                        release=next(iter(policy.LANDLOCK_UNSAFE_KERNELS))))
            self.assertIn('native Android', native_sandbox_skip(platform='linux', release='6.12.0-other'))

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
                  mock.patch.object(probes, 'require_qualification'),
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

    def turn(self, exchanges, timeout=900):
        """antigravity_turn with fake exchanges; returns (answer, run_probe mock)."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='termux-agy-turn-'))).resolve()
        repo, run = root / 'repo', root / 'run'
        repo.mkdir()
        run.mkdir()
        runtime, runner = {'version': 'fixture'}, {'backend': probes.BACKEND}
        state = {'mode': 'review', 'driver': 'codex', 'with': 'antigravity', 'verify': True,
                 'repo': str(repo), 'antigravity_runner': runner, 'antigravity_runtime': runtime}
        cap = {'raw': run / 'raw.ndjson', 'scratch': str(root), 'reads': [], 'commits': []}
        with (mock.patch.object(antigravity, 'antigravity_runtime', return_value=runtime),
              mock.patch.object(antigravity, 'antigravity_workspace', return_value=root),
              mock.patch.object(antigravity, 'write_context', return_value=''),
              mock.patch.object(antigravity, 'repository_files', return_value=[]),
              mock.patch.object(antigravity, 'TIMEOUT', timeout),
              mock.patch.object(probes, 'identity', return_value=runner),
              mock.patch.object(probes, 'require_qualification'),
              mock.patch.object(probes, 'run_probe', return_value={
                  'id': 'probe', 'status': 'completed', 'exit_code': 0, 'command': 'fixture',
                  'cwd': str(repo), 'output': 'fixture'}) as run_probe,
              mock.patch.object(antigravity, 'antigravity_exchange', side_effect=exchanges) as exchange):
            answer = antigravity.antigravity_turn(run, state, 'agy-1', 'verify', {}, None, capture=cap)
        self.assertEqual([call.kwargs.get('section') for call in exchange.call_args_list],
                         ['probe-request', 'final-answer'])
        return answer, run_probe

    def test_turn_keeps_first_exchange_notes_and_bounds_probes_by_the_budget(self):
        batch = json.dumps({'probes': [{'kind': 'unittest', 'path': 'test_sample.py', 'target': 'Case.test_a'}]})
        first, second = '\n\n(denied tool calls: read_file)', '\n\n(denied tool calls: list_dir)'
        for notes, expected in (((first, ''), first), ((first, second), first + second), ((first, first), first)):
            with self.subTest(notes=notes):
                answer, run_probe = self.turn([('agy-1', batch, notes[0]), ('agy-1', 'final', notes[1])], timeout=5)
                self.assertEqual(answer, ('agy-1', 'final', expected))
                remaining = run_probe.call_args.kwargs['timeout']
                self.assertTrue(0 < remaining <= 5, remaining)
        with self.assertRaisesRegex(TimedOut, 'budget exhausted before a probe'):
            self.turn([('agy-1', batch, '')], timeout=0)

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
            with self.subTest(budget=budget), self.assertRaisesRegex(TimedOut, 'budget exhausted'):
                run(budget)
        self.assertEqual(len(timeouts), 3)

    def test_output_exactly_at_the_limit_is_complete(self):
        limit = probes.policy.OUTPUT_LIMIT
        for size, code, capped in ((limit, 0, False), (limit + 1, 0, True), (10, -signal.SIGXFSZ, True)):
            with self.subTest(size=size, code=code):
                run, _ = self.execute(size, code)
                result_code, out, err, truncated = run()
                self.assertEqual((result_code, truncated, len(out), len(err)),
                                 (code, capped, min(size, limit), min(size, limit)))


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


def native_sandbox_skip(platform=sys.platform, release=os.uname().release):
    """Why the native sandbox tests must not run here, or None. They are opt-in: a vendor kernel defect
    in Landlock can panic the device, and a defect is not known before it happens."""
    if platform != 'android':
        return 'requires the native Android runner'
    if release in policy.LANDLOCK_UNSAFE_KERNELS:
        return f'Landlock is unsafe on kernel {release}'
    if os.environ.get('CONSENSUS_TERMUX_SANDBOX') != '1':
        return 'set CONSENSUS_TERMUX_SANDBOX=1 to run the native sandbox tests (can panic a defective kernel)'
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
        self.assertEqual(original['status'], 'completed')
        self.assertIn('test_failure', original['output'])
        linked = probes.run_probe(dict(kind='git_history', path=path.name, target=previous), 'fixture', alternate,
                                  self.scratch, (self.run,), self.runtime)
        self.assertEqual(linked['output'], original['output'])
        for name, code in [('test_ok', 0), ('test_failure', 1)]:
            with self.subTest(name=name):
                result = self.probe('unittest', path.name, 'Case.' + name)
                self.assertEqual((result['status'], result['exit_code']), ('completed', code), result)
        self.assertFalse((self.repo / '__pycache__').exists())

    def test_writes_private_reads_sockets_metadata_and_credentials_are_denied(self):
        private = self.run / 'initial-proposal.json'
        private.write_text('fixture secret')
        symlink = self.repo / 'outside'
        symlink.symlink_to(private)
        (self.repo / 'value').write_text('fixture source')
        test = self.repo / 'test_boundary.py'
        test.write_text('''import os, socket, unittest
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
                       lambda: os.chmod(private, 0o777), socket.socket):
            with self.assertRaises(PermissionError):
                action()
        self.assertNotIn('TERMUX_FIXTURE_CREDENTIAL', os.environ)
        for fd in range(3, 64):
            with self.assertRaises(OSError):
                os.fstat(fd)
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
        with mock.patch.object(probes, 'PROBE_TIMEOUT', 0.3), self.assertRaises(TimedOut):
            self.probe('unittest', test.name, 'Case.test_timeout')
        result = self.probe('unittest', test.name, 'Case.test_output')
        self.assertTrue(result['metadata']['truncated'], result)
        self.assertEqual(result['status'], 'uncompleted')

    def test_remaining_budget_bounds_a_probe(self):
        test = self.repo / 'test_sleep.py'
        test.write_text('import time, unittest\nclass Case(unittest.TestCase):\n'
                        '    def test_sleep(self): time.sleep(10)\n')
        with self.assertRaises(TimedOut):  # PROBE_TIMEOUT stays 18 s: only the budget can stop it this early.
            probes.run_probe(dict(kind='unittest', path=test.name, target='Case.test_sleep'), 'fixture',
                             self.repo, self.scratch, (self.run,), self.runtime, timeout=0.3)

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
                self.assertEqual((result['status'], result['metadata']['truncated']),
                                 ('completed' if complete else 'uncompleted', not complete),
                                 {k: v for k, v in result.items() if k != 'metadata'} | {'stderr': result['metadata']['stderr'][-600:]})
                self.assertEqual(capture.has_execution([{'commands': [result], 'limitations': []}]), complete)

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
