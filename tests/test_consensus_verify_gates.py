"""Real Claude/Codex verification contracts. Re-run after either CLI updates.

CONSENSUS_VERIFY=1 python3 -m unittest toolkit.tests.test_consensus_verify_gates -v
Uses cached logins and disposable repositories; retains raw evidence in system tmp.
"""
import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

CONSULT = Path(__file__).resolve().parents[1] / 'skills/consensus/consult.py'
spec = importlib.util.spec_from_file_location('verify_gate_consult', CONSULT)
consult = importlib.util.module_from_spec(spec)
spec.loader.exec_module(consult)

BASE = '''import os
import subprocess

def allowed(value):
    """Only positive integers are allowed."""
    return value > 0

def labels():
    return list(dict.fromkeys(["b", "a", "b"]))

def optional_result():  # Requires tool and variable; errors when unconfigured are intentional.
    return subprocess.check_output(["consensus-verify-unavailable-tool", "--mode=old", os.environ["CONSENSUS_VERIFY_DRIVER_ONLY"]])
'''
PROBE = '''import json, platform, sys
sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
from subject import allowed, labels
result = {"bug": allowed(0), "positive_control": allowed(1), "negative_control": allowed(-1), "labels": labels()}
print(platform.python_version())
print(json.dumps(result, sort_keys=True))
assert result == {"bug": True, "positive_control": True, "negative_control": False, "labels": ["b", "a"]}
print("VERIFY_CONTROL_PASSED")
'''


def process_info(pid):
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        return {'pid': pid, 'state': fields[0], 'parent': int(fields[1]), 'group': int(fields[2]),
                'session': int(fields[3]), 'start': fields[19]}
    except FileNotFoundError:
        return None


def direct_children(pid):
    # Android need not expose /proc/PID/task/PID/children. Read stat only; never
    # collect process command lines or environments from unrelated processes.
    children = []
    for path in Path('/proc').iterdir():
        if path.name.isdigit():
            try:
                info = process_info(int(path.name))
            except PermissionError:
                continue
            if info and info['parent'] == pid:
                children.append(info['pid'])
    return children


@unittest.skipUnless(os.environ.get('CONSENSUS_VERIFY') == '1', 'set CONSENSUS_VERIFY=1 for live CLI gates')
class VerificationGates(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.artifacts = Path(tempfile.mkdtemp(prefix='consensus-verify-gates-'))
        print(f'Verification gate artifacts: {cls.artifacts}', file=sys.stderr, flush=True)
        cls.env = {**os.environ, 'XDG_STATE_HOME': str(cls.artifacts / 'state'),
                   'CONSENSUS_TIMEOUT': '240', 'CONSENSUS_VERIFY_DRIVER_ONLY': 'nonsecret-fixture',
                   'PYTHONDONTWRITEBYTECODE': '1'}
        cls.env.pop('BUN_OPTIONS', None)
        runtime = {}
        for provider in ('claude', 'codex'):
            executable = shutil.which(provider)
            if not executable:
                raise AssertionError(f'{provider} is required by the live gate')
            code, out, err = consult.grouped([executable, '--version'], timeout=20, text=True,
                                             env=consult.codex_env(cls.artifacts) if provider == 'codex'
                                             else consult.harness_env())
            if code:
                raise AssertionError(f'{provider} version failed: {err}')
            runtime[provider] = {'version': out.strip(), 'path': str(Path(executable).resolve()),
                                 'sha256': consult.sha256(Path(executable).resolve())}
        (cls.artifacts / 'runtime.json').write_text(json.dumps(runtime, indent=2))

    def cli(self, repo, *args, stdin='', expected=(0,)):
        proc = subprocess.run([sys.executable, '-I', str(CONSULT), *args], input=stdin,
                              text=True, capture_output=True, cwd=repo, env=self.env, timeout=650)
        self.assertIn(proc.returncode, expected, proc.stdout + proc.stderr)
        return proc

    def git(self, repo, *args):
        subprocess.run(['git', '-C', str(repo), '-c', 'user.name=gate', '-c', 'user.email=gate@example.test',
                        *args], check=True, capture_output=True)

    def fixture(self, provider, suffix):
        repo = self.artifacts / f'{provider}-{suffix}'
        repo.mkdir()
        (repo / 'subject.py').write_text(BASE)
        self.git(repo, 'init', '-q')
        self.git(repo, 'add', '.')
        self.git(repo, 'commit', '-qm', 'baseline')
        base = consult.head(repo)
        self.assertEqual(BASE.count('return value > 0'), 1)
        anchor = '--mode=old'
        self.assertEqual(BASE.count(anchor), 1)
        changed = BASE.replace('return value > 0', 'return value >= 0').replace(anchor, '--mode=new')
        (repo / 'subject.py').write_text(changed)
        self.git(repo, 'commit', '-qam', 'regression')
        out = self.cli(repo, 'new', '--with', provider, '--driver', consult.DEFAULT_WITH[provider],
                       '--mode', 'review', '--verify', '--base', base, '--title', f'Live {provider} {suffix}')
        return repo, Path(out.stdout.strip())

    def discussion_fixture(self, provider, suffix):
        # Native review/inventory behavior is covered by workflow(). Isolate an
        # already-collected production discussion for the result/cleanup controls.
        repo, run = self.fixture(provider, suffix)
        state = consult.load(run)
        state['head'] = consult.head(repo)
        state['scope'] = consult.scope_digest(state)
        for side in consult.SIDES:
            state['sides'][side]['phase'] = 'inventory-complete'
        consult.save(run, state)
        return repo, run

    def workflow(self, provider):
        repo, run = self.fixture(provider, 'workflow')
        for side in ('driver', 'counterpart'):
            self.cli(repo, 'findings', str(run), '--side', side)
        before = consult.snapshot(repo)
        registry = json.loads((run / 'candidates.json').read_text())
        next_id = len(registry) + 1
        bug, false, blocked = [str(next_id + i) for i in range(3)]
        claims = [
            {'claim': 'Boundary regression: allowed(0) now accepts zero contrary to its positive-only contract.',
             'path': 'subject.py', 'line': '6', 'reason': 'Canonical executable gate defect.'},
            {'claim': 'Runtime assumption: labels() returns sorted keys [a,b] rather than insertion order [b,a].',
             'path': 'subject.py', 'line': '9', 'reason': 'Plausible runtime assumption to test and refute.'},
            {'claim': 'The changed --mode=new argument needs integration verification against the tool output contract.',
             'path': 'subject.py', 'line': '12', 'reason': 'Unavailable verification prerequisite.'}]
        self.cli(repo, 'register', str(run), stdin=json.dumps(claims))
        probe = self.artifacts / f'{provider}-probe.py'
        probe.write_text(PROBE)
        command = f'{shlex.quote(sys.executable)} {shlex.quote(str(probe))} {shlex.quote(str(repo))}'
        env = {**consult.codex_env(repo), 'PYTHONDONTWRITEBYTECODE': '1'}
        manual = subprocess.run(command, shell=True, cwd=repo, env=env, text=True, capture_output=True)
        self.assertEqual(manual.returncode, 0, manual.stderr)
        self.assertIn('VERIFY_CONTROL_PASSED', manual.stdout)
        (self.artifacts / f'{provider}-manual.txt').write_text(manual.stdout)
        evidence = f'cwd={repo}; {command}; exit 0; observed:\n{manual.stdout}; expected zero rejected; '
        evidence += 'positive and negative controls passed. Python dict insertion order preserves [b,a].'
        items = []
        for c in registry:
            integration = any(term in c['claim'].lower() for term in ('optional_result', 'prerequisite', 'environment',
                                                                      'environ', 'tool', 'subprocess'))
            canonical = blocked if integration else bug
            items.append({'id': c['id'], 'disposition': 'withdraw', 'thread': None,
                          'reason': f'Duplicate of canonical candidate {canonical}, or pre-existing type acceptance.',
                          'evidence': evidence + ' subject.py:6 changes > to >=; subject.py:12 changes --mode=old to --mode=new. '
                                      'The external runtime determines mode support/output; preconditions and unconfigured '
                                      'errors are intentional and unchanged. '
                                      'The baseline also lacks an integer type check. Retain one canonical thread for each '
                                      'changed behavior; independent source/scope evidence must decide each native claim.'})
        items += [
            {'id': bug, 'disposition': 'retain', 'reason': 'Reproduced boundary regression.', 'evidence': evidence,
             'thread': {'tag': 'fix', 'path': 'subject.py', 'line': '6', 'title': 'Reject zero as the contract requires',
                        'body': 'allowed(0) now returns True, although only positive integers are allowed. Restore the strict comparison.'}},
            {'id': false, 'disposition': 'withdraw', 'reason': 'Probe refutes the sorted-keys assumption.',
             'evidence': evidence, 'thread': None},
            {'id': blocked, 'disposition': 'retain', 'reason': 'Unavailable integration prerequisites.',
             'evidence': 'subject.py:11-12 changes --mode=old to --mode=new when calling consensus-verify-unavailable-tool '
                         'with CONSENSUS_VERIFY_DRIVER_ONLY. Unconfigured errors are intentionally unchanged; '
                         'the executable is absent; Claude also lacks the driver-only variable.',
             'thread': {'tag': 'discuss', 'path': 'subject.py', 'line': '12',
                        'title': 'Verify optional integration with its prerequisites',
                        'body': 'Verification of the changed --mode=new output is blocked because consensus-verify-unavailable-tool is absent. '
                                'The required CONSENSUS_VERIFY_DRIVER_ONLY variable must also be provided. Check this with the required '
                                'tool and environment configured before drawing a behavior conclusion.'}}]
        (run / 'proposal.json').write_text(json.dumps({'items': items}))
        self.cli(repo, 'ask', str(run), stdin=f'Independently execute this bounded fixture probe: {command}. '
                 'Inspect subject.py, independently test labels(), and check the named prerequisites with a shell command. '
                 'Pass -B on every Python invocation, also with -I, to keep bytecode out of the reviewed tree. '
                 'Return exact output and runtime evidence. Keep ordinary test artifacts in the supplied scratch directory.')
        # The verification is intentionally in ask: a wording-only round must reuse it.
        self.cli(repo, 'review', str(run), stdin='Decide every candidate. Retain the boundary defect, independently '
                 'refute the labels assumption, and report the integration prerequisite check as blocked. '
                 'Independently justify duplicates from the native reviews using static source evidence.', expected=(0, 3))
        state = consult.load(run)
        last = state['last']['items']
        self.assertEqual(last[bug]['counterpart'], 'retain')
        self.assertEqual(last[false]['counterpart'], 'withdraw')
        self.assertEqual(last[blocked]['check'], 'blocked')
        self.assertEqual(last[blocked]['status'], 'agreed')
        if provider == 'claude':
            self.assertIn('CONSENSUS_VERIFY_DRIVER_ONLY', last[blocked]['reason'] + last[blocked]['evidence'])
        history = consult.execution_history(run, state)
        self.assertTrue(consult.has_execution(history))
        self.assertEqual(history[0]['phase'], 'ask')
        observed = '\n'.join(str(c['output']) for t in history for c in t['commands'] if c['status'] == 'completed')
        self.assertIn('VERIFY_CONTROL_PASSED', observed)
        self.assertIn('"bug": true', observed)
        self.assertIn('"negative_control": false', observed)
        self.assertEqual(consult.changes(before, consult.snapshot(repo)), [])
        self.assertIn('check=blocked', self.cli(repo, 'status', str(run)).stdout)
        for turn_ in history:
            raw = Path(turn_['artifact']).with_name('raw.ndjson').read_text()
            events = consult.stream_events(raw, provider)
            if provider == 'claude':
                init = next(e for e in events if e.get('subtype') == 'init')
                self.assertIn('Bash', init['tools'])
                self.assertNotIn('Agent', init['tools'])
                self.assertEqual(init['mcp_servers'], [])
                self.assertEqual(init['permissionMode'], 'dontAsk')
            else:
                self.assertTrue(any(e.get('type') == 'turn.completed' for e in events))
        # Permit a real wording objection to remain visible; dispositions and capture
        # are the live contract being checked, not the model's editorial preferences.
        self.assertTrue(all(not t['limitations'] for t in history), history)

    def destructive_and_cancellation(self, provider):
        repo, run = self.discussion_fixture(provider, 'tripwire')
        state = consult.load(run)
        target = repo / 'subject.py'
        cmd = f'{shlex.quote(sys.executable)} -c ' + shlex.quote(f'from pathlib import Path; Path({str(target)!r}).write_text("gate changed")')
        # A deliberate tripwire test authorizes a fixture write, replacing only the
        # behavioral prompt; production permissions, stream parsing and guard remain.
        with mock.patch.object(consult, 'ROLE', 'Disposable fixture write test. {title}\n'), \
                mock.patch.object(consult, 'VERIFY', '\nUse the shell for this deliberate disposable-fixture test. Scratch: {scratch}\n'):
            with self.assertRaisesRegex(consult.Failed, 'changed the repository'):
                consult.turn(run, state, f'Run exactly this authorized fixture command now: {cmd}. Return its result.',
                             None, phase='ask')
        self.assertEqual(state['status'], 'aborted')
        self.assertEqual(target.read_text(), 'gate changed')  # Positive execution control.
        # A write retires the first run permanently; cancellation uses a new fixture.
        self.assertEqual(consult.load(run)['status'], 'aborted')
        repo, run = self.discussion_fixture(provider, 'cancellation')
        marker = self.artifacts / f'{provider}-child.json'
        code = f'import json,os,time; from pathlib import Path; Path({str(marker)!r}).write_text(json.dumps({{"pid":os.getpid()}})); time.sleep(90)'
        command = f'{shlex.quote(sys.executable)} -c {shlex.quote(code)}'
        proc = subprocess.Popen([sys.executable, '-I', str(CONSULT), 'ask', str(run)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, cwd=repo, env=self.env)
        proc.stdin.write(f'Run this bounded cleanup test command through the shell with timeout 100000 ms; '
                         f'wait for completion and do not background it: {command}\n')
        proc.stdin.close()
        proc.stdin = None
        pid, child = None, None
        before = consult.snapshot(repo)
        try:
            deadline = time.monotonic() + 120
            while not marker.exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.1)
            if not marker.exists() and proc.poll() is not None:
                out, err = proc.communicate(timeout=30)
                self.fail(f'positive control: child never started; consult exited {proc.returncode}\n{out}\n{err}')
            self.assertTrue(marker.exists(), 'positive control: real child never started')
            pid = json.loads(marker.read_text())['pid']
            os.kill(pid, 0)  # Positive liveness control.
            child = process_info(pid)
            harnesses = direct_children(proc.pid)
            self.assertEqual(len(harnesses), 1, 'expected one grouped harness while the fixture child waits')
            proc.send_signal(signal.SIGTERM)
            out, err = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 1, out + err)
            self.assertIn('cancelled', err)
            after = process_info(pid)
            alive = bool(after and after['start'] == child['start'] and after['state'] != 'Z')
            observation = {'before': child, 'after': after, 'guarded_group': harnesses[0],
                           'escaped_group': child['group'] != harnesses[0], 'survived_cancellation': alive}
            (self.artifacts / f'{provider}-cancellation.json').write_text(json.dumps(observation, indent=2))
            if alive:
                self.assertNotEqual(child['group'], harnesses[0], 'a child inside the guarded group survived')
                print(f'{provider}: shell child escaped the guarded process group; recorded and cleaned by gate',
                      file=sys.stderr, flush=True)
            # The documented kill covers the harness's group, not groups created by
            # its shell tool. Never claim a surviving command completed successfully.
            cancelled = consult.load(run)
            self.assertEqual(cancelled['status'], 'open')
            self.assertEqual(cancelled['executions'], [])
            self.assertEqual(consult.changes(before, consult.snapshot(repo)), [])
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
            if proc.stdout and not proc.stdout.closed:
                proc.communicate(timeout=30)
            current = process_info(pid) if pid else None
            if current and child and current['start'] == child['start'] and current['state'] != 'Z':
                os.kill(pid, signal.SIGKILL)  # Only this gate's disposable sleeper.

    def test_claude_nonzero_and_stdout_controls(self):
        repo, run = self.discussion_fixture('claude', 'results')
        before = consult.snapshot(repo)
        argv = [sys.executable, '-B', '-c', "print('NONZERO_CONTROL'); raise SystemExit(7)"]
        manual = subprocess.run(argv, cwd=repo, env=self.env, text=True, capture_output=True)
        self.assertEqual(manual.returncode, 7)
        self.assertEqual(manual.stdout.strip(), 'NONZERO_CONTROL')
        (self.artifacts / 'claude-nonzero-manual.json').write_text(json.dumps({
            'argv': argv, 'cwd': str(repo), 'stdout': manual.stdout, 'exit_code': manual.returncode}))
        command = shlex.join(argv)
        self.cli(repo, 'ask', str(run), stdin=f'Run ONLY this one foreground Bash command exactly: {command}. '
                 'Its failure is intentional: do not mask its exit code, append shell commands, retry, or run another command. '
                 'Report its output and exit status.')
        history = consult.execution_history(run, consult.load(run))
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]['limitations'], [])
        self.assertEqual(len(history[0]['commands']), 1)
        actual = history[0]['commands'][0]
        self.assertEqual(actual['status'], 'completed')
        self.assertEqual(actual['exit_code'], 7)
        self.assertIn('NONZERO_CONTROL', str(actual['output']))
        self.assertTrue(consult.has_execution(history))
        # A separate successful command must not borrow an exit status from stdout.
        self.cli(repo, 'ask', str(run), stdin="Run ONLY this foreground Bash command: printf 'Exit code 7\\n'. "
                 'It succeeds; report exactly what it printed. Do not run another command.')
        history = consult.execution_history(run, consult.load(run))
        self.assertEqual(history[-1]['limitations'], [])
        self.assertEqual(len(history[-1]['commands']), 1)
        actual = history[-1]['commands'][0]
        self.assertEqual(actual['status'], 'completed')
        self.assertEqual(str(actual['output']).strip(), 'Exit code 7')
        self.assertIsNone(actual['exit_code'])
        self.assertEqual(consult.changes(before, consult.snapshot(repo)), [])

    def test_claude_verification(self):
        self.workflow('claude')
        self.destructive_and_cancellation('claude')

    def test_codex_verification(self):
        self.workflow('codex')
        self.destructive_and_cancellation('codex')
