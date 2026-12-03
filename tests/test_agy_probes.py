"""Typed requests and native Android probe controls."""
import json
import os
from pathlib import Path
import signal
import socket
import sys
import tempfile
import unittest
from unittest import mock

from tests import test_consensus as fixtures
from consensus_core import agy_probes as probes, antigravity, capture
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
        runtime = {'machine': 'aarch64', 'android_api': 24, 'kernel': 'kernel',
                   'policy_sha256': 'p', 'catalog_sha256': 'c', 'python_sha256': 'y', 'git_sha256': 'g'}
        key = ('candidate', 'a', 'aarch64', 24, 'kernel', 'p', 'c', 'y', 'g')
        with mock.patch.object(probes.config, 'AGY_PROBE_QUALIFICATIONS', {key: ('respond',)}):
            probes.require_qualification(agy, runtime, 'respond')
            for other, scope in (({**runtime, 'policy_sha256': 'changed'}, 'respond'), (runtime, 'review')):
                with self.assertRaisesRegex(Failed, 'unqualified'):
                    probes.require_qualification(agy, other, scope)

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


@unittest.skipUnless(sys.platform == 'android', 'requires the native Android runner')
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
