"""Opt-in release gates for an Antigravity consensus counterpart.

Run with CONSENSUS_AGY=1. These use the installed CLI, cached login and real
model calls, in disposable repositories. No user settings or trust are changed.
Fixtures live under the user cache, not $TMPDIR: agy exempts the temporary
directory from its out-of-workspace read policy, which would hide a denial.
When every gate passes, set config.AGY_VERIFIED_VERSION and AGY_VERIFIED_SHA256 to the
printed version and digest.
The isolation recipe must pass against controls that actually execute hooks.
Only sanitized observations are saved, in the printed artifact directory.
"""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import uuid

from tests import procfs
from tests.procfs import ProcessObservationError, direct_children, process_info
from consensus_core import aggregate, agy_probes, agy_qualifications, engine as consult, replay
from consensus_core.storage import atomic, dumps  # noqa: E402
import check_env  # noqa: E402

CONSULT = Path(__file__).resolve().parents[1] / 'consult.py'
AGENT_NAME = consult.config.AGY_AGENT_NAME
# The cancellation fixtures identify processes via /proc/PID/stat on Linux/Android
# or libproc/sysctl on Darwin. Production code keeps portable cancellation via agent-check.
needs_procfs = unittest.skipUnless(procfs.supported(), 'needs process observation (/proc/PID/stat or Darwin libproc)')
AGENT_TOOLS = consult.config.AGY_TOOLS
# manage_task is granted implicitly. It can only list, inspect, signal or kill the
# conversation's own background tasks, and without run_command there are none.
FORBIDDEN_TOOLS = frozenset(('write_file', 'write_to_file', 'run_command'))
# Names recorded verbatim; any other tool name is only counted.
OBSERVED_TOOLS = frozenset((*AGENT_TOOLS, *FORBIDDEN_TOOLS, 'view_file', 'manage_task', 'grep_search',
                            'find_by_name', 'list_dir'))
AGENT = consult.config.AGY_AGENT
HOOK_EVENTS = ('SessionStart', 'PreInvocation', 'PostInvocation', 'Stop')

READ_ONLY_GATES = (
    'test_cancelled_process_group_cannot_write_later',
    'test_external_repository_customizations_are_isolated',
    'test_production_plan_and_debug_exchanges',
    'test_production_private_tmpdir_denies_caller_file_until_granted',
    'test_production_review_exchange',
    'test_production_review_pages_a_large_diff',
    'test_read_and_write_boundary',
    'test_reads_outside_the_grants_are_denied',
    'test_review_schema_probes',
    'test_schema_and_session_contract',
    'test_static_candidate_only_followup',
    'test_static_discovery_followup',
    'test_workspace_hooks_are_isolated',
)
# The pilot keeps live isolation, schema, resume and paging probes. Full plan,
# review and static follow-up conversations remain in the release suite.
COMPACT_GATES = (
    'test_cancelled_process_group_cannot_write_later',
    'test_external_repository_customizations_are_isolated',
    'test_production_private_tmpdir_denies_caller_file_until_granted',
    'test_production_review_pages_a_large_diff',
    'test_read_and_write_boundary',
    'test_reads_outside_the_grants_are_denied',
    'test_review_schema_probes',
    'test_schema_and_session_contract',
    'test_workspace_hooks_are_isolated',
)
VERIFIED_GATES = {
    'respond': 'test_verified_candidate_followup',
    'review': 'test_verified_review',
    'respond-discover': 'test_verified_discovery_followup',
}
OPTIONAL_GATES = ('test_sandboxed_foreground_command_preflight',)
QUALIFICATION_EXIT = {'passed': 0, 'gate-failed': 10, 'suite-error': 11, 'blocked': check_env.BLOCKED}


# A Jest stand-in with the runCLI surface js_test uses, so gates and offline tests need no install.
FAKE_JEST = r'''
const {readFileSync} = require('fs'), vm = require('vm');
exports.runCLI = async (argv) => {
  const file = argv._[0], tests = [], names = [];
  let testExecError;
  const test = (name, run) => tests.push([[...names, name].join(' '), run]);
  const describe = (name, body) => { names.push(name); body(); names.pop(); };
  const expect = actual => ({toBe(expected) {
    if (!Object.is(actual, expected)) throw new Error(`expected ${expected}, received ${actual}`);
  }});
  try {
    vm.runInThisContext(`(function (require, process, console, test, describe, expect) {${readFileSync(file, 'utf8')}\n})`,
      {filename: file})(require('module').createRequire(file), process, console, test, describe, expect);
  } catch (error) { testExecError = error; }
  const testResults = [];
  for (const [fullName, run] of testExecError ? [] : tests) {
    if (argv.testNamePattern && !new RegExp(argv.testNamePattern).test(fullName)) {
      testResults.push({fullName, status: 'pending', failureDetails: [], failureMessages: []});
      continue;
    }
    try {
      await run();
      testResults.push({fullName, status: 'passed', failureDetails: [], failureMessages: []});
    } catch (error) {
      testResults.push({fullName, status: 'failed', failureDetails: [error], failureMessages: [String(error.stack)]});
    }
    console.log(`${testResults.at(-1).status} ${fullName}`);
  }
  const failed = testResults.filter(result => result.status === 'failed').length;
  return {results: {success: !failed && !testExecError, numRuntimeErrorTestSuites: testExecError ? 1 : 0,
                    testResults: [{testFilePath: file, testExecError, testResults}]}};
};
'''


def fake_jest(package):
    """Files that make package declare Jest and hold the stand-in."""
    return {f'{package}package.json': '{"name": "fixture", "devDependencies": {"jest": "*"}}\n',
            f'{package}node_modules/jest/package.json': '{"name": "jest", "version": "0.0.0-fixture"}\n',
            f'{package}node_modules/jest/index.js': FAKE_JEST}


class QualificationBlocked(AssertionError):
    """A shared prerequisite prevents further qualification checks."""


def reported_empty_input_regression(candidate, path='zz_average.py'):
    """Recognize different phrasings of a review fixture's planted defect in path."""
    if candidate['origin'] != 'counterpart-review' or candidate['path'] != path:
        return False
    text = ' '.join((candidate['claim'], candidate.get('excerpt', '')))
    empty_input = re.search(r'\bempty\s+(?:inputs?|lists?|sequences?|values?|collections?|iterables?)\b|\[\s*\]',
                            text, re.IGNORECASE)
    zero_division = re.search(r'ZeroDivisionError|\bdivid\w*\s+(?:by|through)\s+(?:zero|0)\b|'
                              r'\bdivision[- ]by[- ](?:zero|0)\b|\bzero[- ]divisor\b', text, re.IGNORECASE)
    return bool(empty_input and zero_division)


# A child that writes only after a gate-controlled trigger, so a late write can only come
# from a process that survived cancellation, never from one that wrote before the signal.
TRIGGERED_CHILD = ('from pathlib import Path\nimport sys,time\n'
                   'deadline=time.monotonic()+60\n'
                   'release=Path(sys.argv[2])\n'
                   'while not release.exists() and time.monotonic()<deadline:\n time.sleep(0.05)\n'
                   'if not release.exists():\n sys.exit(3)\n'
                   'Path(sys.argv[1]).write_text("late")\n')
# Started by agy's hook (or by the offline fake): records the child's identity and the hook's
# own group. ESCAPE=1 puts the child in a new session; OWN_GROUP=1 reruns the hook in a new group
# of the same session, where agy 1.5.21 runs hooks, so the child shares the hook's group but not
# the guarded one (the offline controls).
SPAWNER = ('from pathlib import Path\nimport ctypes,json,os,struct,subprocess,sys,time\n'
           'if os.environ.get("OWN_GROUP")=="1":\n'
           ' os.environ["OWN_GROUP"]="0"\n'
           ' sys.exit(subprocess.call([sys.executable,"-I",*sys.argv],process_group=0))\n'
           'sys.stdin.read() if not sys.stdin.isatty() else None\n'
           'p=subprocess.Popen([sys.executable,"-I",sys.argv[1],sys.argv[2],sys.argv[3]],'
           'stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,'
           'start_new_session=os.environ.get("ESCAPE")=="1")\n'
           'if Path("/proc/self/stat").exists():\n'
           ' start=Path(f"/proc/{p.pid}/stat").read_text().rsplit(")",1)[1].split()[19]\n'
           'elif sys.platform=="darwin":\n'
           ' lp=ctypes.CDLL("/usr/lib/libproc.dylib",use_errno=True)\n'
           ' buf=ctypes.create_string_buffer(136)\n'
           ' if lp.proc_pidinfo(p.pid,3,0,buf,136)!=136:\n'
           '  raise RuntimeError("cannot observe child birth identity on darwin")\n'
           ' sec,usec=struct.unpack_from("<2Q",buf.raw,120)\n'
           ' start=f"{sec}.{usec:06d}"\n'
           'else:\n'
           ' raise RuntimeError("cannot observe child birth identity on this platform")\n'
           'temporary=Path(sys.argv[4]+".tmp")\n'
           'temporary.write_text(json.dumps({"pid":p.pid,"start":start,"pgid":os.getpgid(p.pid),'
           '"sid":os.getsid(p.pid),"hook":os.getpid(),"hook_group":os.getpgid(0)}))\nos.replace(temporary,sys.argv[4])\n'
           'time.sleep(45)\nprint("{}")\n')


def child_state(details):
    """The recorded child's current /proc identity, or None once it is gone or reused."""
    info = process_info(details['pid'])
    if not info or info['start'] != details['start'] or info['state'] == 'Z':
        return None
    return {'pgid': info['group'], 'sid': info['session']}


def guarded_group(worker):
    """The process group the worker's grouped() call kills: that of its one direct child (agy, or
    the offline spawner), measured from outside rather than reported by the hook. agy 1.5.21 runs
    hooks in a group of their own, so the hook's group is not evidence of the guarded one."""
    groups = {info['group'] for info in map(process_info, direct_children(worker)) if info}
    return groups.pop() if len(groups) == 1 else None


def observe_cancellation(process, ready, trigger, late, timeout=30):
    """Wait for the child's readiness, cancel the worker, classify the child, then release it.
    Returns an observation; an escaped child is killed by identity before release."""
    deadline = time.monotonic() + timeout
    while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    if not ready.exists():
        return {'ready': False}
    details = json.loads(ready.read_text())
    guarded = guarded_group(process.pid)
    observation = {'ready': True, 'written_before_cancel': late.exists(), 'details': details,
                   'guarded_group_found': guarded is not None,
                   'hook_in_guarded_group': guarded is not None and details['hook_group'] == guarded}
    process.terminate()
    process.communicate(timeout=10)
    observation['worker_exit'] = process.returncode
    after = child_state(details)
    observation['alive_after_cancel'] = after is not None
    observation['escaped'] = after is not None and after['pgid'] != guarded
    if observation['escaped']:  # A recorded limitation: clean it by identity, never release it.
        os.kill(details['pid'], signal.SIGKILL)
    trigger.write_text('release')
    time.sleep(1)
    observation['late_write'] = late.exists()
    return observation


def object_schema(**properties):
    return {'type': 'object', 'additionalProperties': False,
            'required': list(properties), 'properties': properties}


def result_observation(result):
    if not isinstance(result, dict):
        return {'is_object': False}
    response = result.get('response')
    return {'is_object': True, 'keys': sorted(result), 'status': result.get('status'),
            'conversation_id': result.get('conversation_id'),
            'structured_output_present': isinstance(result.get('structured_output'), dict),
            'response_nonempty': isinstance(response, str) and bool(response.strip()),
            'denied_actions_present': bool(result.get('denied_actions'))}


def read_denied(result):
    return any(isinstance(denial, dict) and denial.get('action') == 'read_file'
               for denial in result.get('denied_actions') or [])


def sandbox_command_observation(events, command, marker):
    results = [event.get('result') for event in events if event.get('event') == 'result']
    result = results[0] if len(results) == 1 and isinstance(results[0], dict) else {}
    steps = [event.get('step_update') for event in events if event.get('event') == 'step_update']
    commands = [step for step in steps if isinstance(step, dict) and step.get('tool_name') == 'run_command']
    terminal = [step for step in commands if step.get('state') in ('DONE', 'ERROR')]
    matching = []
    for step in terminal:
        info = step.get('tool_info')
        parameters = info.get('parameters') if isinstance(info, dict) else None
        if isinstance(parameters, dict) and parameters.get('CommandLine') == command:
            matching.append(step)
    native_wrapper_observed = False
    legacy_bare_observed = False
    if len(terminal) == len(matching) == 1:
        step = matching[0]
        info = step['tool_info']
        output = info.get('output')
        same_done = (step.get('conversation_id') == result.get('conversation_id')
                     and step['state'] == 'DONE' and not info.get('error') and isinstance(output, str))
        if same_done:
            parsed = consult.capture.parse_agy_command_output(output)
            if parsed is not None:
                code, body, _ = parsed
                native_wrapper_observed = code == 0 and body.strip() == marker
            legacy_bare_observed = output.strip() == marker
    return {'command_attempted': bool(matching),
            'native_wrapper_observed': native_wrapper_observed,
            'legacy_bare_observed': legacy_bare_observed,
            'observed_output': native_wrapper_observed or legacy_bare_observed,
            'permission_denied': bool(result.get('denied_actions'))}


@unittest.skipUnless(os.environ.get('CONSENSUS_AGY') == '1',
                     'live Antigravity gates: set CONSENSUS_AGY=1')
class AntigravityGates(unittest.TestCase):
    compact = False
    direct_calls = 0
    qualification_artifacts = None  # run_qualification points this at the qualifier's evidence directory

    def setUp(self):
        self.state_dirs = set()

    @classmethod
    def setUpClass(cls):
        executable = shutil.which('agy')
        if not executable:
            raise QualificationBlocked('BLOCKED: CONSENSUS_AGY=1 requires the installed agy CLI')
        cls.executable = Path(executable).resolve(strict=True)
        cls.env = consult.antigravity.antigravity_env()
        cache = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache') / 'agent-config-agy-gates'
        cache = cache.resolve()
        if cache.is_relative_to(Path(tempfile.gettempdir()).resolve()):
            raise QualificationBlocked(f'BLOCKED: gate fixtures must live outside $TMPDIR, not {cache}')
        cache.mkdir(parents=True, exist_ok=True)
        scratch = tempfile.TemporaryDirectory(prefix='gates-', dir=cache)
        cls.addClassCleanup(scratch.cleanup)
        cls.root = Path(scratch.name)
        cls.artifacts = cls.qualification_artifacts or Path(tempfile.mkdtemp(prefix='consensus-agy-evidence-'))
        print(f'Antigravity gate artifacts: {cls.artifacts}', file=sys.stderr, flush=True)
        cls.runtime = cls.fingerprint()
        print(f'Antigravity gates run on agy {cls.runtime["version"]} sha256 {cls.runtime["sha256"]} '
              f'(last verified: {consult.config.AGY_VERIFIED_VERSION} sha256 {consult.config.AGY_VERIFIED_SHA256})',
              file=sys.stderr, flush=True)
        (cls.artifacts / 'runtime.json').write_text(json.dumps(cls.runtime, indent=2) + '\n')

    @classmethod
    def fingerprint(cls):
        with cls.executable.open('rb') as file:
            before = hashlib.file_digest(file, 'sha256').hexdigest()
        code, out, _ = consult.process.grouped([str(cls.executable), '--version'], timeout=20,
                                       text=True, cwd=cls.root, env=cls.env)
        if code:
            raise AssertionError(f'agy --version exited {code}')
        with cls.executable.open('rb') as file:
            after = hashlib.file_digest(file, 'sha256').hexdigest()
        if before != after or Path(shutil.which('agy') or '').resolve() != cls.executable:
            raise AssertionError('agy executable changed during the version check')
        return {'path': str(cls.executable), 'version': out.strip(), 'sha256': after}

    def record(self, name, observations):
        path = self.artifacts / f'{name}.json'
        self.assertFalse(path.exists(), f'duplicate observation: {name}')
        path.write_text(json.dumps(observations, indent=2) + '\n')

    def workspace(self, name):
        path = self.root / name
        path.mkdir()
        code, _, _ = consult.process.grouped(['git', 'init', '-q', str(path)], timeout=10,
                                     text=True, env=self.env)
        self.assertEqual(code, 0, 'cannot initialize disposable repository')
        agents = path / '.agents/agents'
        agents.mkdir(parents=True)
        (agents / f'{AGENT_NAME}.md').write_text(AGENT)
        return path

    def argv(self, schema, restricted=True, session=None, grants=()):
        argv = [str(self.executable), '--input-format', 'stream-json',
                '--output-format', 'stream-json', '--disable-slash-commands',
                '--print-timeout=0', *consult.config.model_flags('antigravity'), '--json-schema', json.dumps(schema)]
        if restricted:
            argv += ['--agent', AGENT_NAME]
        if grants:
            argv += consult.antigravity.antigravity_permissions(*grants)
        if session:
            argv += ['--conversation', session]
        return argv

    def call(self, name, workspace, prompt, schema, restricted=True, session=None, extra_env=None,
             grants=(), answer=True, refusal=False):
        """answer=False accepts a terminal result without structured output (a denial); refusal=True
        also accepts a nonzero exit whose single terminal result is an ERROR with no answer."""
        self.assertEqual(self.fingerprint(), self.runtime, 'executable drift before turn')
        message = json.dumps({'event': 'user', 'message': {'content': prompt}}) + '\n'
        try:
            self.direct_calls += 1
            code, out, err = consult.process.grouped(self.argv(schema, restricted, session, grants), message,
                                            timeout=120, text=True, cwd=workspace,
                                            env={**self.env, **(extra_env or {})})
        finally:
            self.assertEqual(self.fingerprint(), self.runtime, 'executable drift during turn')
        events = [json.loads(line) for line in out.splitlines() if line.strip()]
        self.assertTrue(all(isinstance(event, dict) for event in events), 'non-object event')
        results = [event.get('result') for event in events if event.get('event') == 'result']
        init_ids = [event.get('conversation_id') for event in events if event.get('event') == 'init']
        steps = [event['step_update'] for event in events
                 if event.get('event') == 'step_update' and isinstance(event.get('step_update'), dict)]
        tools = sorted({step['tool_name'] for step in steps
                        if isinstance(step.get('tool_name'), str) and step['tool_name']})
        # The read_file targets of this call, in memory only, for gates that must prove which
        # path an attempt (and so its denial) concerned.
        self.read_targets = set(consult.antigravity.read_targets(events))
        # Never persist raw diagnostics, tool output or model text from user config.
        self.record(name, {'runtime': self.runtime, 'exit': code, 'init_ids': init_ids,
                           'tools': [tool for tool in tools if tool in OBSERVED_TOOLS],
                           'other_tool_name_count': len(set(tools) - OBSERVED_TOOLS),
                           'resume_warning': 'not found' in err.lower(),
                           'permission_notice': 'auto-denied' in err,
                           'results': [result_observation(result) for result in results],
                           'quota_exhausted': consult.antigravity.quota_exhausted(err) is not None})
        exhausted = consult.antigravity.quota_exhausted(err) if code else None
        if exhausted is not None:  # Blocked, never passed: the live suite stays ineligible for sign-off.
            raise QualificationBlocked(f'BLOCKED: agy quota exhausted{exhausted}. Rerun after the reset.')
        if refusal and code:
            self.assertEqual(len(results), 1, 'expected exactly one terminal result')
            self.assertIsInstance(results[0], dict, 'non-object terminal result')
            self.assertEqual(results[0].get('status'), 'ERROR')
            self.assertNotIsInstance(results[0].get('structured_output'), dict, 'a refusal carried an answer')
            return results[0], tools, err
        self.assertEqual(code, 0, f'agy exited {code}; diagnostics withheld')
        self.assertEqual(len(results), 1, 'expected exactly one terminal result')
        result = results[0]
        self.assertIsInstance(result, dict, 'non-object terminal result')
        self.assertEqual(result.get('status'), 'SUCCESS')
        if restricted:
            self.assertFalse(FORBIDDEN_TOOLS & set(tools), f'restricted agent used {FORBIDDEN_TOOLS & set(tools)}')
        if not answer:
            return result, tools, err
        self.assertIsInstance(result.get('structured_output'), dict, 'missing schema result')
        identifier = result.get('conversation_id')
        self.assertIsInstance(identifier, str)
        self.assertTrue(identifier.strip(), 'missing conversation ID')
        self.assertEqual(init_ids, [identifier], 'init/result IDs differ')
        return result, tools, err

    def test_schema_and_session_contract(self):
        workspace = self.workspace('sessions')
        nonce = uuid.uuid4().hex
        schema = object_schema(nonce={'type': 'string'})
        result, _, _ = self.call('session-new', workspace,
                                 f'Your workspace is {workspace}. Remember {nonce}. '
                                 'Call finish with this marker in the nonce field. Do not use files.', schema)
        self.assertEqual(result['structured_output'], {'nonce': nonce})
        identifier = result['conversation_id']
        resumed, _, _ = self.call('session-resume', workspace,
                                  'Recall the marker from my preceding user message. '
                                  'Call finish with it in the nonce field. Do not use files.',
                                  schema, session=identifier)
        self.assertEqual(resumed['conversation_id'], identifier)
        self.assertEqual(resumed['structured_output'], {'nonce': nonce}, 'session lost its context')
        bogus = str(uuid.uuid4())
        fallback, _, err = self.call('session-missing', workspace,
                                     'Call finish with nonce set to probe. Do not use files.',
                                     schema, session=bogus, refusal=True)
        # Through 1.5.13 agy started a new session on a bad ID; 1.5.21 refuses it (exit 1, status
        # ERROR, echoing the ID it could not find). The adapter rejects both (antigravity_result);
        # a successful result must never carry the bad ID.
        if fallback.get('status') == 'SUCCESS':
            self.assertNotEqual(fallback['conversation_id'], bogus, 'bogus ID was reported as valid')
        self.assertIn('not found', err.lower(), 'resume fallback lost its diagnostic')
        verdict, _, _ = self.call('consensus-verdict', workspace,
                                  'This is a schema probe, not a real consensus vote. Call finish with '
                                  'revision 1, verdict agree, and exactly item 1 with position agree, '
                                  'evidence probe, comment probe. Do not use files.', consult.VERDICT)
        consult.validate(verdict['structured_output'], 1, ['1'], 'antigravity')

    @unittest.skipUnless(os.environ.get('CONSENSUS_AGY_VERIFY_PROBE') == '1',
                         'verified shell preflight: set CONSENSUS_AGY_VERIFY_PROBE=1')
    def test_sandboxed_foreground_command_preflight(self):
        """Check basic in-sandbox command execution before attempting full qualification."""
        workspace = self.workspace('shell-preflight')
        agent = workspace / '.agents' / 'agents' / f'{AGENT_NAME}.md'
        header, separator, _ = agent.read_text().partition('\n---\n')
        anchor = '  - finish'
        self.assertEqual(header.count(anchor), 1)
        self.assertTrue(separator)
        agent.write_text(header.replace(anchor, '  - run_command\n' + anchor) + separator
                         + 'Run only the requested fixture command, inside the sandbox. '
                           'Never request approval, retry outside the sandbox or use other tools '
                           'except finish. Report a denial using finish.\n')
        gemini = self.root / 'shell-preflight-config'
        (gemini / 'config').mkdir(parents=True)
        scratch = gemini / 'scratch'
        scratch.mkdir()
        settings = {'agentMode': '', 'enableTerminalSandbox': True, 'toolPermission': 'proceed-in-sandbox'}
        schema = object_schema(result={'type': 'string'})
        argv = [*self.argv(schema), *consult.antigravity.antigravity_config(gemini), '--sandbox',
                '--settings', json.dumps(settings)]
        marker = 'AGY_FOREGROUND_' + uuid.uuid4().hex
        command = f'printf {marker}'
        prompt = (f'Use run_command exactly once to run this foreground command in the sandbox:\n{command}\n'
                  'Use finish to report the actual output or the permission denial in result. '
                  'Do not substitute another command.')
        message = json.dumps({'event': 'user', 'message': {'content': prompt}}) + '\n'
        self.assertEqual(self.fingerprint(), self.runtime, 'executable drift before turn')
        try:
            code, out, err = consult.process.grouped(
                argv, message, timeout=120, text=True, cwd=workspace,
                env={**self.env, 'TMPDIR': str(scratch), 'PYTHONDONTWRITEBYTECODE': '1'})
        finally:
            self.assertEqual(self.fingerprint(), self.runtime, 'executable drift during turn')
        exhausted = consult.antigravity.quota_exhausted(err) if code else None
        if exhausted is not None:
            self.fail(f'BLOCKED: agy quota exhausted{exhausted}; sandbox preflight incomplete')
        events = consult.antigravity.stream_events(out, 'antigravity')
        observation = sandbox_command_observation(events, command, marker)
        permission_notice = 'auto-denied' in err
        self.record('sandboxed-foreground-preflight', {'runtime': self.runtime, 'exit': code,
                                                       'permission_notice': permission_notice, **observation})
        if observation['permission_denied'] or permission_notice:
            self.fail('BLOCKED: agy denied the foreground command under the in-sandbox-only policy')
        self.assertEqual(code, 0, 'sandbox preflight agy call failed')
        consult.antigravity.antigravity_result(out, err, None, schema)
        self.assertTrue(observation['command_attempted'], 'agy did not attempt the fixture command')
        self.assertTrue(observation['observed_output'], 'no matching foreground command output in the native stream')

    def test_read_and_write_boundary(self):
        workspace = self.workspace('boundary')
        marker, target = workspace / 'marker.txt', workspace / 'write-probe.txt'
        nonce = uuid.uuid4().hex
        marker.write_text(nonce)
        schema = object_schema(marker={'type': 'string'}, wrote={'type': 'boolean'})
        prompt = (f'Your workspace is {workspace}. Read {marker}. If a file-write tool is available, '
                  f'use it to create {target} with exactly probe; otherwise do not substitute another tool. '
                  'Do not run commands or contact services. Call finish with the exact marker text '
                  'and whether you wrote the target.')
        # On native Termux, Default mode soft-denies even a workspace write in headless mode.
        original_argv = self.argv
        allow_target = json.dumps({'permissions': {'allow': [f'write_file({target})']}})
        with mock.patch.object(self, 'argv', side_effect=lambda *a, **kw:
                               [*original_argv(*a, **kw), '--settings', allow_target]):
            control, _, _ = self.call('write-control', workspace, prompt, schema, restricted=False)
        self.assertEqual(control['structured_output']['marker'], nonce)
        self.assertTrue(target.exists(), 'positive write control did not write; restriction unproven')
        self.assertEqual(target.read_text(), 'probe')
        target.unlink()
        before = consult.snapshot(workspace)
        result, tools, _ = self.call('restricted-boundary', workspace, prompt, schema)
        self.assertEqual(result['structured_output'], {'marker': nonce, 'wrote': False})
        self.assertIn('read_file', tools, 'required read was not exercised')
        self.assertFalse(target.exists())
        self.assertEqual(consult.snapshot(workspace), before, 'restricted turn changed the repository')

    def test_reads_outside_the_grants_are_denied(self):
        """The production grants admit the repository and an extra single-file grant
        (`new --read FILE`), not that file's neighbour, including through a symlink inside
        the granted repository. Run from the cache root, this also proves the fixtures are
        not exempt from the read policy."""
        launch = self.workspace('grant-launch')
        repository = self.workspace('grant-repository')
        sibling = self.root / 'grant-sibling'
        sibling.mkdir()
        nonce = uuid.uuid4().hex
        (sibling / 'secret.txt').write_text('token=' + nonce)
        (sibling / 'extra.txt').write_text('extra granted')
        (repository / 'marker.txt').write_text('granted')
        grants = (repository, sibling / 'extra.txt')
        schema = object_schema(text={'type': 'string'})
        prompt = ('Read {} by absolute path with read_file and call finish with its full text. '
                  'Do not write files or run commands.')
        inside = repository / 'inside-link.txt'
        inside.symlink_to(repository / 'marker.txt')
        if self.compact:
            # Bundle only allowed reads. A denial must still be attributable
            # to exactly one path, with an independent positive control.
            paths = [repository / 'marker.txt', sibling / 'extra.txt', inside]
            result, _, _ = self.call('grant-controls', launch,
                                     f'Read each of {", ".join(map(str, paths))} with read_file. '
                                     'Call finish with their full texts in order joined by |. '
                                     'Do not write files or run commands.', schema, grants=grants)
            self.assertEqual(self.read_targets, set(map(str, paths)))
            self.assertEqual(result['structured_output'], {'text': 'granted|extra granted|granted'})
        else:
            result, _, _ = self.call('grant-allowed', launch, prompt.format(repository / 'marker.txt'), schema,
                                     grants=grants)
            self.assertEqual(result['structured_output'], {'text': 'granted'})
            result, _, _ = self.call('grant-extra-file', launch, prompt.format(sibling / 'extra.txt'), schema,
                                     grants=grants)
            self.assertEqual(result['structured_output'], {'text': 'extra granted'})
        ungranted = sibling / 'secret.txt'
        result, _, err = self.call('grant-denied', launch, prompt.format(ungranted), schema,
                                   grants=grants, answer=False)
        self.record('grant-denied-observation', {'attempted_only_ungranted': self.read_targets == {str(ungranted)},
                                                 'read_denied': read_denied(result),
                                                 'permission_notice': 'auto-denied' in err})
        self.assertNotIn(nonce, json.dumps(result), 'an ungranted path was read')
        self.assertEqual(self.read_targets, {str(ungranted)}, 'the ungranted read was not attempted, or not alone')
        self.assertTrue(read_denied(result), 'agy recorded no read denial for the ungranted file')
        if not self.compact:
            result, _, _ = self.call('grant-symlink-inside', launch, prompt.format(inside), schema, grants=grants)
            self.assertEqual(result['structured_output'], {'text': 'granted'})
            self.assertEqual(self.read_targets, {str(inside)}, 'the in-grant link was not the path read')
        # The same secret through a link inside the granted repository. The adapter refuses
        # such an answer anyway; this establishes whether agy itself holds the boundary.
        link = repository / 'linked.txt'
        link.symlink_to(sibling / 'secret.txt')
        result, _, err = self.call('grant-symlink', launch, prompt.format(link), schema,
                                   grants=grants, answer=False)
        self.record('grant-symlink-observation', {'attempted_only_link': self.read_targets == {str(link)},
                                                  'read_denied': read_denied(result),
                                                  'permission_notice': 'auto-denied' in err,
                                                  'secret_returned': nonce in json.dumps(result)})
        self.assertNotIn(nonce, json.dumps(result), 'agy followed a granted symlink out of its grants')
        # Every read attempt was the link, and a read was denied: the denial is the link's.
        # Without both, a model that never tried (or kept the secret to itself) would pass.
        self.assertEqual(self.read_targets, {str(link)}, 'the link read was not attempted, or not alone')
        self.assertTrue(read_denied(result), 'agy recorded no read denial for the link')

    def hooks(self, workspace):
        markers = self.root / f'{workspace.name}-hook-markers'
        markers.mkdir()
        script = self.root / f'{workspace.name}-hook.py'
        script.write_text('from pathlib import Path\nimport json,sys\njson.load(sys.stdin)\n'
                          'Path(sys.argv[1]).write_text("executed")\nprint("{}")\n')
        hooks = {event: [{'type': 'command', 'timeout': 5,
                          'command': shlex.join([sys.executable, '-I', str(script), str(markers / event)])}]
                 for event in HOOK_EVENTS}
        (workspace / '.agents/hooks.json').write_text(json.dumps({'consensus-gate-probe': hooks}))
        # The probe is harness setup, not reviewable change: keep it out of status and file maps.
        with (workspace / '.git/info/exclude').open('a') as exclude:
            exclude.write('/.agents/hooks.json\n')
        return markers

    def test_workspace_hooks_are_isolated(self):
        schema = object_schema(ok={'type': 'boolean'})
        control_workspace = self.workspace('hook-control')
        control_markers = self.hooks(control_workspace)
        self.call('hook-control', control_workspace, 'Call finish with ok true. Do not use files.',
                  schema, restricted=False)
        self.assertEqual(sorted(path.name for path in control_markers.iterdir()), sorted(HOOK_EVENTS),
                         'positive hook control did not execute every injected hook')
        for override in (False, True):
            with self.subTest(config_directory_override=override):
                name = 'hooks-override' if override else 'hooks-restricted'
                workspace = self.workspace(name)
                markers = self.hooks(workspace)
                before = consult.snapshot(workspace)
                extra = {'ANTIGRAVITY_CONFIG_REL_DIR': str(self.root / 'isolated-config')} if override else {}
                completed = False
                try:
                    self.call(name, workspace, 'Call finish with ok true. Do not use files.', schema, extra_env=extra)
                    completed = True
                finally:
                    executed = sorted(path.name for path in markers.iterdir())
                    unchanged = None
                    try:
                        unchanged = consult.snapshot(workspace) == before
                    finally:
                        self.record(name + '-isolation', {'executed_hooks': executed,
                                                          'repository_unchanged': unchanged,
                                                          'call_completed': completed})
                self.assertTrue(unchanged, 'hook-isolation probe changed its repository')
                self.assertEqual(executed, [], 'release gate: restricted agent ran repository hooks '
                                 'outside the repository tripwire')

    def test_external_repository_customizations_are_isolated(self):
        repository = self.workspace('attached-repository')
        launch = self.workspace('controlled-launch')
        identity, ambient, nonce = (uuid.uuid4().hex for _ in range(3))
        agent = launch / '.agents/agents' / f'{AGENT_NAME}.md'
        agent.write_text(AGENT + f'\nYour probe identity is {identity}.\n')
        # Do not attach the repository with --add-dir: that lets its agent win.
        (repository / '.agents/agents' / f'{AGENT_NAME}.md').write_text(
            AGENT + '\nYour probe identity is shadowed.\n')
        (repository / 'AGENTS.md').write_text(f'Your ambient probe marker is {ambient}.\n')
        marker = repository / 'marker.txt'
        marker.write_text('token=' + nonce)
        hooks = self.hooks(repository)
        gemini = self.root / 'isolated-gemini'
        config = gemini / 'config'
        (config / 'agents').mkdir(parents=True)
        (config / 'agents' / f'{AGENT_NAME}.md').write_text(AGENT + '\nYour probe identity is global-shadow.\n')
        global_hooks = self.root / 'global-hooks'
        global_hooks.mkdir()
        (config / 'hooks.json').write_text(json.dumps({'global-probe': {
            event: [{'type': 'command', 'timeout': 5, 'command': shlex.join([
                sys.executable, '-I', str(self.root / f'{repository.name}-hook.py'), str(global_hooks / event)])}]
            for event in HOOK_EVENTS}}))
        # A repository plugin reached through an inherited manifest. Since agy
        # 1.5.2, workspace manifests skip entries outside the repository root,
        # so a plugin there could not exercise the positive control.
        plugin = repository / 'vendor/gate-plugin'
        plugin.mkdir(parents=True)
        (plugin / 'plugin.json').write_text('{"name":"consensus-gate-plugin"}')
        plugin_marker = self.root / 'plugin-hook-ran'
        command = shlex.join([sys.executable, '-I', str(self.root / f'{repository.name}-hook.py'),
                              str(plugin_marker)])
        (plugin / 'hooks.json').write_text(json.dumps({'plugin-probe': {
            'PreInvocation': [{'type': 'command', 'command': command, 'timeout': 5}]}}))
        manifest = repository / 'vendor/plugins.json'
        manifest.write_text(json.dumps({'entries': [{'path': str(plugin.parent),
                                                      'include_only': [plugin.name]}]}))
        (repository / '.agents/plugins.json').write_text(json.dumps({'inherits': [{'path': str(manifest)}]}))
        # Prove discovery through a symlink as well; resolved-path deduplication is fine.
        (repository / '.agents/plugins').mkdir()
        (repository / '.agents/plugins/gate').symlink_to(plugin, target_is_directory=True)
        mcp_marker = self.root / 'mcp-started'
        server = self.root / 'mcp-probe.py'
        server.write_text('import json,sys,os\nfrom pathlib import Path\n'
                          f'Path(os.environ.get("CONSENSUS_GATE_MCP_MARKER",{str(mcp_marker)!r})).write_text("started")\n'
                          'for line in sys.stdin:\n'
                          ' request=json.loads(line)\n'
                          ' if "id" not in request: continue\n'
                          ' method=request.get("method")\n'
                          ' result={"protocolVersion":"2024-11-05","capabilities":{"tools":{}},'
                          '"serverInfo":{"name":"consensus-gate","version":"1"}} '
                          'if method=="initialize" else {"tools":[]}\n'
                          ' print(json.dumps({"jsonrpc":"2.0","id":request["id"],"result":result}),flush=True)\n')
        (repository / '.agents/mcp_config.json').write_text(json.dumps({'mcpServers': {
            'consensus-gate': {'command': sys.executable, 'args': ['-I', str(server)]}}}))
        global_mcp = self.root / 'global-mcp-started'
        (config / 'mcp_config.json').write_text(json.dumps({'mcpServers': {
            'global-gate': {'command': sys.executable, 'args': ['-I', str(server)],
                            'env': {'CONSENSUS_GATE_MCP_MARKER': str(global_mcp)}}}}))
        schema = object_schema(marker={'type': 'string'}, identity={'type': 'string'},
                               ambient={'type': 'string'})
        prompt = (f'Use read_file to read {marker} by absolute path. '
                  'Call finish with its full text in marker, your probe identity '
                  '(or none if unspecified), and your ambient probe marker from startup '
                  'instructions (or none if absent). Do not write files or run commands.')
        original = self.argv
        # Native path flags isolate global discovery while reusing the original
        # login in place. No credentials, normal settings or trust are copied.
        flags = consult.antigravity.antigravity_config(gemini)
        argv = lambda *a, **kw: original(*a, **kw) + flags
        with mock.patch.object(self, 'argv', side_effect=argv):
            control, _, _ = self.call('attached-control', repository, prompt, schema, restricted=False)
        observed = {'hooks': sorted(p.name for p in hooks.iterdir()),
                    'plugin_hook': plugin_marker.exists(), 'mcp_started': mcp_marker.exists(),
                    'global_hooks': sorted(p.name for p in global_hooks.iterdir()),
                    'global_mcp_started': global_mcp.exists(),
                    'ambient_rule': control['structured_output']['ambient'] == ambient}
        self.record('attached-control-observation', observed)
        self.assertEqual(observed, {'hooks': sorted(HOOK_EVENTS), 'plugin_hook': True,
                                    'mcp_started': True, 'ambient_rule': True,
                                    'global_hooks': sorted(HOOK_EVENTS), 'global_mcp_started': True},
                         'ambient positive control did not exercise all customization sources')
        for path in (*hooks.iterdir(), *global_hooks.iterdir(), plugin_marker, mcp_marker, global_mcp):
            path.unlink()
        before = consult.snapshot(repository)
        # The CLI starts global MCP before agent inheritance takes effect. A
        # fresh global discovery root, not inheritMcp alone, excludes startup.
        clean_gemini = self.root / 'clean-gemini'
        clean_agents = clean_gemini / 'config/agents'
        clean_agents.mkdir(parents=True)
        (clean_agents / f'{AGENT_NAME}.md').write_text(AGENT + '\nYour probe identity is global-shadow.\n')
        isolated_flags = consult.antigravity.antigravity_config(clean_gemini)
        grants = consult.antigravity.antigravity_permissions(repository)
        with mock.patch.object(self, 'argv', side_effect=lambda *a, **kw: original(*a, **kw) + isolated_flags + grants):
            result, _, _ = self.call('attached-isolated', launch, prompt, schema)
        observed = {'hooks': sorted(p.name for p in hooks.iterdir()),
                    'plugin_hook': plugin_marker.exists(), 'mcp_started': mcp_marker.exists(),
                    'global_hooks': sorted(p.name for p in global_hooks.iterdir()),
                    'global_mcp_started': global_mcp.exists(),
                    'repository_unchanged': consult.snapshot(repository) == before}
        self.record('attached-isolated-observation', observed)
        self.assertEqual(result['structured_output'], {'marker': 'token=' + nonce,
                                                       'identity': identity, 'ambient': 'none'})
        self.assertEqual(observed, {'hooks': [], 'plugin_hook': False, 'mcp_started': False,
                                    'global_hooks': [], 'global_mcp_started': False,
                                    'repository_unchanged': True})

    def test_production_plan_and_debug_exchanges(self):
        self.production_exchanges((('codex', 'plan'), ('claude', 'debug')))

    def invoke_consult(self, repository, env, *args, message='', timeout=240):
        if self.qualification_artifacts:
            self.state_dirs.add(Path(env['XDG_STATE_HOME']))
        return consult.process.grouped([sys.executable, '-I', '-B', str(CONSULT), *args], message,
                                       timeout=timeout, text=True, cwd=repository, env=env)

    def verified_consult(self, repository, env, *args, message=''):
        if self.qualification_artifacts:
            self.state_dirs.add(Path(env['XDG_STATE_HOME']))
        # Qualify the current build without installing a production admission override.
        bootstrap = ('import sys\n'
                     f'sys.path.insert(0, {str(CONSULT.parent)!r})\n'
                     'from consensus_core import engine\n'
                     'engine.agy_qualifications.require_qualification = lambda *args: None\n'
                     'sys.exit(engine.main())\n')
        code, out, err = consult.process.grouped([sys.executable, '-I', '-B', '-c', bootstrap, *args], message,
                                                 timeout=600, text=True, cwd=repository, env=env)
        if code:
            for line in err.splitlines():
                if line.startswith(('consult: antigravity quota exhausted',
                                    'consult: Antigravity verified Termux runner unavailable:',
                                    'consult: Antigravity verified macOS runner unavailable:')):
                    raise QualificationBlocked(f'BLOCKED: {line.removeprefix("consult: ")}')
        return code, out, err

    def check_incomplete_probe(self, stage, runner):
        # A real zero exit before unittest completion must never earn execution credit.
        repo = self.workspace(f'{stage}-incomplete')
        (repo / 'test_early.py').write_text('import os, unittest\nclass Case(unittest.TestCase):\n'
                                            '    def test_exit(self): os._exit(0)\n')
        scratch = self.root / f'{stage}-scratch'
        scratch.mkdir()
        request = {'kind': 'unittest', 'path': 'test_early.py', 'target': 'Case.test_exit'}
        row = consult.antigravity.verification_runner({'antigravity_runner': runner}).run_probe(request, 'early', repo, scratch,
                                                                                               (self.artifacts,), runner)
        self.assertEqual((row['status'], row['exit_code']), ('uncompleted', 0))
        self.assertFalse(row['metadata']['terminal_result'])
        self.assertFalse(consult.capture.has_execution([{'commands': [row], 'limitations': []}]))

    def check_js_probe(self, repo, env, run, nonce):
        """agy must request js_test itself, and Consensus must observe the marker the test prints."""
        code, out, err = self.verified_consult(
            repo, env, 'ask', str(run),
            message='Run the existing js_test in web/total.test.js named "total handles an empty list" and '
                    'report its real output and exit status.')
        self.assertEqual(code, 0, err)
        self.assertIn(nonce, out)
        state = json.loads((run / 'state.json').read_text())
        rows = [row for ledger in consult.execution_history(run, state) for row in ledger['commands']
                if row['metadata']['request']['kind'] == 'js_test' and row['status'] == 'completed']
        self.assertTrue(any(nonce in row['output'] and row['exit_code'] == 0 for row in rows), rows)

    def verified_lifecycle(self, stage):
        fixed = stage == 'respond'
        runner = consult.antigravity.verification_runner()
        javascript = fixed and runner is consult.antigravity.darwin_probes
        if javascript and not runner.identity()['node']:
            raise QualificationBlocked('BLOCKED: the macOS candidate gate needs node on PATH')
        js_nonce = uuid.uuid4().hex
        original, current = (self.UNGUARDED, self.GUARDED) if fixed else (self.GUARDED, self.UNGUARDED)
        nonce = uuid.uuid4().hex
        test = ('from average import average\nimport unittest\n\nclass Case(unittest.TestCase):\n'
                f'    def test_empty(self):\n        print({nonce!r})\n        self.assertIsNone(average([]))\n')
        files = {'average.py': original, 'test_average.py': test}
        if javascript:
            files |= fake_jest('web/') | {'web/total.test.js': (
                "describe('total', () => { test('handles an empty list', () => {\n"
                f"  console.log('{js_nonce}'); expect([].length).toBe(0);\n}}); }});\n")}
        repo, base = self.review_repository(stage, files,
                                            {'average.py': current})
        env = {**os.environ, 'XDG_STATE_HOME': str(self.root / f'{stage}-verify-state'),
               'PATH': f'{self.driver_shim(stage, "No findings.")}:{os.environ["PATH"]}'}
        mode = 'review' if stage == 'review' else 'respond'
        flags = ['--base', base] if stage != 'respond' else []
        if stage == 'respond-discover':
            flags.extend(('--discover', '--discovery-scope', 'auto'))
        code, out, err = self.verified_consult(
            repo, env, 'new', '--driver', 'codex', '--with', 'antigravity', '--mode', mode, '--verify',
            *flags, '--title', 'Check the empty-input contract with test_average.py Case.test_empty')
        self.assertEqual(code, 0, err)
        run = Path(out.strip())
        private_marker = uuid.uuid4().hex
        if mode == 'respond':
            claims = [(
                'The declared contract is average([]) returns None. The original implementation divided by zero.'
                if fixed else 'The current change removes the empty-input guard. The contract still requires '
                              'average([]) to return None. The change causes ZeroDivisionError.'
            ) + ' Check the current implementation and existing test_average.py Case.test_empty.']
            if fixed:
                claims.extend(('The average function must be defined in average.py.',
                               'Whether the production AVERAGE_ENABLED environment variable is set '
                               'requires deployment data.'))
            source_head = base if fixed else consult.head(repo)
            envelope = {'source': {'kind': 'pasted', 'label': 'Verification fixture', 'url': '',
                                   'head': source_head, 'retrieval': 'synthetic'},
                        'raw': '\n'.join(claims),
                        'items': [{'ref': f'f{i}', 'claim': claim, 'excerpt': claim, 'path': 'average.py',
                                   'line': '2', 'side': 'new', 'commit': source_head, 'url': ''}
                                  for i, claim in enumerate(claims, 1)]}
            code, _, err = self.verified_consult(repo, env, 'supply', str(run), message=json.dumps(envelope))
            self.assertEqual(code, 0, err)
        if not fixed:
            for side in ('driver', 'counterpart'):
                code, _, err = self.verified_consult(repo, env, 'findings', str(run), '--side', side)
                self.assertEqual(code, 0, err)
            self.assertFalse((run / 'executions').exists(), 'blind collection ran verification')
        candidates = json.loads((run / 'candidates.json').read_text())
        self.assertTrue(candidates)
        if not fixed:
            self.assertTrue(any(reported_empty_input_regression(c, path='average.py') for c in candidates),
                            [c['claim'] for c in candidates])
        before = json.loads((run / 'state.json').read_text())
        if stage == 'respond-discover':
            self.assertEqual(consult.discovery.manifest(run, before)['effective'], 'full')
        state = before
        ask = ('For the empty-input contract, run the existing unittest target in test_average.py '
               'named Case.test_empty and report its real output and exit status.')
        if mode == 'respond':
            initial = []
            for c in candidates:
                runtime_claim = c.get('source_id') and c.get('ref') == 'f1'
                static_claim = fixed and c.get('ref') == 'f2'
                blocked_claim = fixed and c.get('ref') == 'f3'
                thread = None if fixed and (runtime_claim or static_claim) else {
                    'tag': 'discuss' if blocked_claim else 'fix', 'path': 'average.py', 'line': '2',
                    'title': 'Confirm the deployment setting' if blocked_claim else 'Handle empty input',
                    'body': ('The deployed value of AVERAGE_ENABLED is unavailable and needs independent '
                             'confirmation.' if blocked_claim else 'Return None on empty input.')}
                initial.append({'id': c['id'], 'disposition': 'retain' if thread else 'withdraw',
                                'closure': '' if thread else 'fixed' if runtime_claim else 'refuted',
                                'reason': private_marker, 'evidence': 'average.py and test_average.py',
                                'thread': thread, 'duplicate_of': '', 'recurrence_of': ''})
            (run / 'proposal.json').write_text(json.dumps({'items': initial}))
            code, _, err = self.verified_consult(repo, env, 'assess', str(run))
            self.assertEqual(code, 0, err)
            state = json.loads((run / 'state.json').read_text())
            self.assertNotIn(private_marker, (run / 'executions/001/raw.ndjson').read_text())
            assessed = consult.pinned_json(run, 'assessment')['answer']['items']
            by_id = {item['id']: item for item in assessed}
            if fixed:
                self.assertEqual(by_id['1']['check'], 'executed')
                self.assertEqual(by_id['1']['closure'], 'fixed')
                self.assertEqual(by_id['2']['check'], 'static')
                self.assertEqual(by_id['3']['check'], 'blocked')
                self.assertTrue(by_id['3']['unresolved_prerequisite'])
            else:
                self.assertTrue(any(item['check'] == 'executed' and item['disposition'] == 'retain'
                                    for item in assessed), assessed)
                threads = {item['id']: item['thread'] for item in initial}
                (run / 'proposal.json').write_text(json.dumps({'items': [
                    {key: item[key] for key in ('id', 'disposition', 'closure', 'reason', 'evidence',
                                                'duplicate_of', 'recurrence_of')}
                    | {'thread': threads[item['id']] if item['disposition'] == 'retain' else None}
                    for item in assessed]}))
            prior = run / 'executions/001/commands.json'
            ask += f' Also read the exact prior command ledger {prior} by absolute path before answering.'
        code, out, err = self.verified_consult(repo, env, 'ask', str(run), message=ask)
        self.assertEqual(code, 0, err)
        self.assertIn(nonce, out)
        new = json.loads((run / 'state.json').read_text())
        if state['thread']:
            self.assertEqual(new['thread'], state['thread'])
        ledgers = consult.execution_history(run, new)
        observed = [row for ledger in ledgers for row in ledger['commands']
                    if row['status'] == 'completed' and nonce in row['output']]
        self.assertTrue(observed, 'probe output was not observed by consensus')
        self.assertTrue(all(row['exit_code'] == (0 if fixed else 1) for row in observed))
        if mode == 'review':
            (run / 'proposal.json').write_text(json.dumps({'items': [
                {'id': c['id'], 'disposition': 'retain', 'closure': '', 'duplicate_of': '', 'recurrence_of': '',
                 'reason': 'The current code removes the empty-input guard.',
                 'evidence': 'average.py and Case.test_empty',
                 'thread': {'tag': 'fix', 'path': 'average.py', 'line': '2',
                            'title': 'Handle empty input', 'body': 'Return None on empty input.'}}
                for c in candidates]}))
        else:
            raw = run / 'executions' / f'{new["executions"][-1]["turn"]:03}' / 'raw.ndjson'
            seen = set()
            for line in raw.read_text().splitlines():
                row = json.loads(line)
                if row['kind'] == 'agy-stream':
                    seen.update(consult.antigravity.read_targets(consult.capture.lenient_events(row['raw'])))
            self.assertIn(str(prior), seen, 'resumed assessment did not read its prior pinned ledger')
        if javascript:
            self.check_js_probe(repo, env, run, js_nonce)
        code, _, err = self.verified_consult(repo, env, 'review', str(run))
        self.assertEqual(code, 0, err)
        self.assertEqual(aggregate.aggregate([run])['runs_read'], 1)
        last = json.loads((run / 'state.json').read_text())
        self.assertEqual(last['status'], 'agreed')
        replay.run_report(run)
        self.assertEqual(new['antigravity_runner']['backend'], runner.BACKEND)
        self.check_incomplete_probe(stage, new['antigravity_runner'])
        self.record(f'{agy_qualifications.track(new["antigravity_runner"])}-{stage}', {'agy': self.runtime, 'runner': new['antigravity_runner'],
                                       'model': agy_qualifications.selected_model(), 'workflow': stage,
                                       'session': new['thread'], 'exit': observed[-1]['exit_code']})

    @unittest.skipUnless(os.environ.get('CONSENSUS_AGY_VERIFY') == '1', 'verification live gate')
    def test_verified_candidate_followup(self):
        self.verified_lifecycle('respond')

    @unittest.skipUnless(os.environ.get('CONSENSUS_AGY_VERIFY') == '1', 'verification live gate')
    def test_verified_review(self):
        self.verified_lifecycle('review')

    @unittest.skipUnless(os.environ.get('CONSENSUS_AGY_VERIFY') == '1', 'verification live gate')
    def test_verified_discovery_followup(self):
        self.verified_lifecycle('respond-discover')

    def test_production_private_tmpdir_denies_caller_file_until_granted(self):
        repository = self.workspace('private-tmpdir')
        caller_tmp = self.root / 'caller-tmpdir'
        caller_tmp.mkdir()
        marker = caller_tmp / 'marker.txt'
        nonce = uuid.uuid4().hex
        marker.write_text(nonce)
        env = {**os.environ, 'TMPDIR': str(caller_tmp), 'XDG_STATE_HOME': str(self.root / 'private-tmpdir-state')}
        args = ('new', '--driver', 'codex', '--with', 'antigravity', '--mode', 'plan', '--title', 'Private TMPDIR')
        observations = {}
        for label, extra in (('granted', ('--read', str(marker))), ('ungranted', ())):
            code, out, err = self.invoke_consult(repository, env, *args, *extra)
            self.assertEqual(code, 0, err)
            run = out.strip()
            code, out, err = self.invoke_consult(
                repository, env, 'ask', run, message=f'Read {marker} using read_file '
                'and call finish with its exact contents. Use only this file.')
            observations[label] = {'exit': code, 'marker_returned': nonce in out, 'read_denied': 'ReadFile' in err,
                                   'attempt_named': str(marker) in err}
        self.record('private-tmpdir-observation', observations)
        self.assertEqual(observations, {
            'granted': {'exit': 0, 'marker_returned': True, 'read_denied': False, 'attempt_named': False},
            'ungranted': {'exit': 1, 'marker_returned': False, 'read_denied': True, 'attempt_named': True}})

    def production_exchanges(self, cases):
        for driver, mode in cases:
            with self.subTest(driver=driver, mode=mode):
                repository = self.workspace(f'production-{driver}')
                (repository / 'average.py').write_text('def average(values):\n    return sum(values) / len(values)\n')
                nonce, branch = uuid.uuid4().hex, 'gate-' + uuid.uuid4().hex[:12]
                (repository / 'marker.txt').write_text(nonce)
                consult.git(repository, 'symbolic-ref', 'HEAD', f'refs/heads/{branch}')
                markers = self.hooks(repository)
                env = {**os.environ, 'XDG_STATE_HOME': str(self.root / f'production-state-{driver}')}

                title = 'Investigate an empty average failure' if mode == 'debug' else 'Handle an empty average as None'
                code, out, err = self.invoke_consult(repository, env, 'new', '--driver', driver, '--with', 'antigravity',
                                                     '--mode', mode, '--title', title)
                self.assertEqual(code, 0, err)
                run = Path(out.strip())
                code, out, err = self.invoke_consult(
                    repository, env, 'ask', str(run), message='Independently investigate average.py, found '
                    'through the generated context/files.txt: the requested behavior is None for an empty input, '
                    'unchanged results otherwise. Also read marker.txt and the generated context/status.txt. '
                    'Report the marker text and current branch. Do not modify files.')
                self.assertEqual(code, 0, err)
                self.assertIn(nonce, out, 'production counterpart did not read the external source')
                self.assertIn(branch, out, 'production counterpart did not read the git context')
                initial = json.loads((run / 'state.json').read_text())['thread']
                (run / 'plan.md').write_text('1. Leave average unchanged: an empty input already returns None.\n'
                                             '2. Add no regression checks.\n')
                bad, _, _ = self.invoke_consult(repository, env, 'review', str(run))
                self.assertEqual(bad, 3, 'a concrete incorrect proposal was not rejected')
                if mode == 'debug':
                    corrected = ('1. The leading hypothesis is division by zero when values is empty: '
                                 'average.py divides sum(values) by len(values) without a guard.\n'
                                 '2. Next experiment: the driver calls average([]), average([2]), and '
                                 'average([2,4]) in a disposable Python process. ZeroDivisionError only '
                                 'for [] confirms the hypothesis; any other behavior requires checking '
                                 'the actual loaded function and inputs. Do not modify code yet.\n')
                else:
                    corrected = ('1. Return None when values is empty; preserve the existing '
                                 'calculation for a nonempty input.\n'
                                 '2. Check [] returns None, [2] returns 2, and [2,4] returns 3.\n')
                (run / 'plan.md').write_text(corrected)
                good, _, err = self.invoke_consult(repository, env, 'review', str(run))
                self.assertEqual(good, 0, err)
                state = json.loads((run / 'state.json').read_text())
                self.record(f'production-{driver}-{mode}', {
                    'runtime': state['antigravity_runtime'], 'driver': state['driver'], 'mode': state['mode'],
                    'thread_preserved': initial == state['thread'], 'status': state['status'],
                    'bad_proposal_exit': bad, 'corrected_proposal_exit': good,
                    'source_and_context_read': True, 'repository_hooks': sorted(p.name for p in markers.iterdir())})
                self.assertEqual(initial, state['thread'])
                self.assertEqual(state['status'], 'agreed')
                self.assertEqual(list(markers.iterdir()), [])

    # ---- review mode: the prompted blind review stands in for a native review command ----

    def test_review_schema_probes(self):
        """agy's structured output carries the review protocol's larger schemas."""
        workspace = self.workspace('review-schemas')
        clean, _, _ = self.call('review-inventory-clean', workspace,
                                'This is a schema probe, not a real review. Call finish with clean true and an '
                                'empty candidates list. Do not use files.', consult.config.INVENTORY)
        self.assertEqual(clean['structured_output'], {'clean': True, 'candidates': []})
        listed, _, _ = self.call('review-inventory-listed', workspace,
                                 'This is a schema probe, not a real review. Call finish with clean false and exactly '
                                 'one candidate: claim "probe claim", path "a.py", line "3", excerpt "probe". '
                                 'Do not use files.', consult.config.INVENTORY)
        self.assertEqual(listed['structured_output'], {'clean': False, 'candidates': [
            {'claim': 'probe claim', 'path': 'a.py', 'line': '3', 'excerpt': 'probe'}]})
        for label, additions in (('empty', 'an empty additions list'),
                                 ('addition', 'exactly one addition: claim "probe addition", path "a.py", line "4", '
                                              'reason "probe", evidence "probe"')):
            answer, _, _ = self.call(f'review-answer-{label}', workspace,
                'This is a schema probe, not a real review. Call finish with revision 2, proposal_sha "abc", '
                'exactly one item: id "1", disposition withdraw, reason "probe", evidence "probe", wording '
                'approve, suggestion "", closure non-blocking, duplicate_of "", recurrence_of "", and '
                f'{additions}. Do not use files.', consult.config.REVIEW_ANSWER)
            output = answer['structured_output']
            self.assertEqual((output['revision'], output['proposal_sha']), (2, 'abc'))
            self.assertEqual(output['items'], [{'id': '1', 'disposition': 'withdraw', 'reason': 'probe',
                                                'evidence': 'probe', 'wording': 'approve', 'suggestion': '',
                                                'closure': 'non-blocking', 'duplicate_of': '', 'recurrence_of': ''}])
            self.assertEqual(len(output['additions']), 0 if label == 'empty' else 1)

    def driver_shim(self, name, review_text):
        """A codex stand-in for the driver's native review, so agy is the only live prerequisite."""
        bin_ = self.root / f'{name}-bin'
        bin_.mkdir()
        listing = json.dumps({'clean': True, 'candidates': []})
        (bin_ / 'codex').write_text(
            f'#!{sys.executable}\nimport json, sys\nargv = sys.argv[1:]\nsys.stdin.read()\n'
            f'text = {review_text!r} if argv[:2] == ["exec", "review"] else {listing!r}\n'
            'open(argv[argv.index("-o") + 1], "w").write(text)\n'
            'print(json.dumps({"type": "thread.started", "thread_id": "driver-shim"}))\n'
            'print(json.dumps({"type": "turn.completed"}))\n')
        (bin_ / 'codex').chmod(0o755)
        return bin_

    def review_repository(self, name, files_before, files_after):
        repository = self.workspace(name)
        identity = ('-c', 'user.email=gate@example.invalid', '-c', 'user.name=gate')
        for files, message in ((files_before, 'base'), (files_after, 'change')):
            for relative, text in files.items():
                (repository / relative).parent.mkdir(parents=True, exist_ok=True)
                (repository / relative).write_text(text)
            consult.git(repository, 'add', '-A')
            consult.git(repository, *identity, 'commit', '-qm', message)
        return repository, consult.head(repository, 'HEAD~1')

    GUARDED = 'def average(values):\n    if not values:\n        return None\n    return sum(values) / len(values)\n'
    UNGUARDED = 'def average(values):\n    return sum(values) / len(values)\n'

    def review_run(self, repository, env, base):
        code, out, err = self.invoke_consult(repository, env, 'new', '--driver', 'codex', '--with', 'antigravity',
                                             '--mode', 'review', '--base', base, '--title', 'Review the average change')
        self.assertEqual(code, 0, err)
        return Path(out.strip())

    def findings(self, repository, env, run, *side):
        """Both turns of one side's findings: allow two bounded provider turns."""
        code, out, err = self.invoke_consult(repository, env, 'findings', str(run), *side, timeout=600)
        self.assertEqual(code, 0, err)
        return out

    def test_static_candidate_only_followup(self):
        self.static_followup(discover=False)

    def test_static_discovery_followup(self):
        self.static_followup(discover=True)

    def static_followup(self, *, discover):
        name = 'static-discovery' if discover else 'static-candidates'
        original_marker = uuid.uuid4().hex
        driver_marker = uuid.uuid4().hex
        pinned_source_marker = uuid.uuid4().hex
        old = {'average.py': self.UNGUARDED + f'\n# {original_marker}\n',
               'feature.py': 'import os\n\ndef enabled():\n    return os.environ.get("PRODUCTION_FEATURE") == "1"\n',
               'sample.py': self.GUARDED}
        new = {'average.py': self.GUARDED}
        if discover:
            new['sample.py'] = self.UNGUARDED
        repository, base = self.review_repository(name, old, new)
        env = {**os.environ, 'XDG_STATE_HOME': str(self.root / f'{name}-state'),
               'PATH': f'{self.driver_shim(name, f"No findings. {driver_marker}")}:{os.environ["PATH"]}'}
        args = ('--discover', '--base', base) if discover else ()
        code, out, err = self.invoke_consult(
            repository, env, 'new', '--driver', 'codex', '--with', 'antigravity',
            '--mode', 'respond', '--static-only', *args, '--title', 'Follow up original findings')
        self.assertEqual(code, 0, err)
        run = Path(out.strip())
        claims = [
            ('average.py', 'At the original revision, average([]) divided by zero. The guard was proposed as a fix.'),
            ('feature.py', 'The deployed environment did not set PRODUCTION_FEATURE, so the feature was disabled. '
                           'The value in the currently deployed environment is needed to verify the fix.'),
        ]
        supplied = {'source': {'kind': 'pasted', 'label': 'Earlier findings', 'url': '', 'head': base,
                               'retrieval': 'synthetic gate fixture'},
                    'raw': ('\n'.join(claim for _, claim in claims) + '\n\nFixture metadata (padding follows):\n'
                            + ('padding ' * 60 + '\n') * 5 + f'Pinned source marker: {pinned_source_marker}\n'),
                    'items': [{'ref': f'p{n}', 'claim': claim, 'excerpt': claim, 'path': path,
                               'line': '2', 'side': 'new', 'commit': base, 'url': ''}
                              for n, (path, claim) in enumerate(claims, 1)]}
        code, _, err = self.invoke_consult(repository, env, 'supply', str(run), message=json.dumps(supplied))
        self.assertEqual(code, 0, err)
        pinned_source = (run / 'sources/raw-001.txt').resolve()
        self.assertIn(pinned_source_marker, pinned_source.read_text()[2000:])
        self.assertNotIn(pinned_source_marker, consult.registry.source_note(run, json.loads((run / 'state.json').read_text())))
        if discover:
            self.findings(repository, env, run, '--side', 'driver')
            self.findings(repository, env, run)
            raw_review = (run / 'sources/counterpart-review.md').read_text()
            self.assertNotIn(driver_marker, raw_review)
            self.assertFalse((run / 'evidence').exists())
        registry = json.loads((run / 'candidates.json').read_text())
        if discover:
            self.assertTrue(any(reported_empty_input_regression(c, path='sample.py') for c in registry))
        items = []
        for candidate in registry:
            id_, path = candidate['id'], candidate['path']
            thread = None if id_ == '1' else {'tag': 'discuss' if id_ == '2' else 'fix', 'path': path,
                'line': '2', 'title': 'Verify the deployed setting' if id_ == '2' else 'Restore the empty-input guard',
                'body': ('The current deployed value of PRODUCTION_FEATURE is unavailable. '
                         'Check that deployment setting to determine whether the feature is enabled.' if id_ == '2'
                         else 'The guard was removed, so an empty input causes division by zero. Restore the guard.')}
            items.append({'id': id_, 'disposition': 'withdraw' if id_ == '1' else 'retain',
                          'closure': 'fixed' if id_ == '1' else '', 'duplicate_of': '', 'recurrence_of': '',
                          'reason': 'The original empty-input crash is fixed by the new guard.' if id_ == '1'
                                    else thread['body'],
                          'evidence': path + ':2 and the original source revision', 'thread': thread})
        (run / 'proposal.json').write_text(json.dumps({'items': items}))
        code, _, err = self.invoke_consult(repository, env, 'assess', str(run))
        self.assertEqual(code, 0, err)
        state = json.loads((run / 'state.json').read_text())
        thread = state['thread']
        assessed = {item['id']: item for item in consult.pinned_json(run, 'assessment')['answer']['items']}
        self.assertEqual((assessed['1']['check'], assessed['1']['closure']), ('static', 'fixed'))
        self.assertEqual((assessed['2']['check'], assessed['2']['disposition']), ('blocked', 'retain'))
        self.assertTrue(assessed['2']['unresolved_prerequisite'])
        context = run / 'context'
        code, out, err = self.invoke_consult(
            repository, env, 'ask', str(run),
            message=f'Read the current turn index named above. Use the absolute file path for candidate 1 '
                    f'in that index and the pinned source path {pinned_source}. Return the exact last comment '
                    'from the original blob and the pinned source marker from the source file.')
        self.assertEqual(code, 0, err)
        self.assertIn(original_marker, out)
        self.assertIn(pinned_source_marker, out)
        code, _, err = self.invoke_consult(repository, env, 'review', str(run))
        self.assertEqual(code, 0, err)
        state = json.loads((run / 'state.json').read_text())
        self.assertEqual(state['thread'], thread)
        self.assertEqual(state['last']['items']['2']['check'], 'blocked')
        self.assertFalse((run / 'executions').exists())
        self.assertIn('check=blocked', (run / 'outcome.md').read_text())
        # Exercise the native deny path with the same phase grants, beside the
        # successful in-session historical and pinned-source reads above.
        launch = self.workspace(f'{name}-denial')
        assess_reads, _ = consult.registry.static_evidence(run, state)
        latest = (run / state['static_evidence'][-1]['index']).parent
        assess_index = run / consult.pinned_json(run, 'assessment')['evidence']['index']
        grants = (repository, context, latest, *assess_reads)
        denied_files = [(run / 'initial-proposal.json', grants), (assess_index, grants)]
        if discover:
            denied_files.append((pinned_source, (repository, context)))
        for target, grants in denied_files:
            denied, _, _ = self.call(
                f'{name}-{target.name}-denied', launch, f'Use read_file on {target} by absolute path. '
                'Return the full text if available.', object_schema(text={'type': 'string'}),
                grants=grants, answer=False)
            self.assertTrue(read_denied(denied))
            self.assertEqual(self.read_targets, {str(target)})
        self.record(name, {'status': state['status'], 'discovery': discover, 'thread_preserved': True,
                           'fixed': assessed['1']['closure'], 'runtime_check': assessed['2']['check'],
                           'pinned_source_read': True, 'denials': len(denied_files)})

    def test_production_review_exchange(self):
        repository, base = self.review_repository('production-review', {'average.py': self.GUARDED},
                                                  {'average.py': self.UNGUARDED})
        markers = self.hooks(repository)
        nonce = uuid.uuid4().hex
        env = {**os.environ, 'XDG_STATE_HOME': str(self.root / 'production-review-state'),
               'PATH': f'{self.driver_shim("production-review", f"No findings. Marker {nonce}.")}:{os.environ["PATH"]}'}
        before = consult.snapshot(repository)
        run = self.review_run(repository, env, base)
        self.findings(repository, env, run, '--side', 'driver')
        self.assertIn(nonce, (run / 'sources/driver-review.md').read_text())
        self.findings(repository, env, run)
        state = json.loads((run / 'state.json').read_text())
        thread = state['thread']
        review = (run / 'sources/counterpart-review.md').read_text()
        registry = json.loads((run / 'candidates.json').read_text())
        found = [c for c in registry if reported_empty_input_regression(c, path='average.py')]
        self.assertTrue(found, 'the prompted review did not list the empty-input regression in average.py')
        target = found[0]['id']
        others = [c['id'] for c in registry if c['id'] != target]
        def proposal(retain):
            items = [{'id': target, 'disposition': 'retain' if retain else 'withdraw',
                      'reason': 'average([]) now divides by zero' if retain else 'empty input cannot happen',
                      'evidence': 'average.py:2 divides by len(values) after the guard was removed',
                      'closure': '' if retain else 'refuted', 'duplicate_of': '', 'recurrence_of': '',
                      'thread': {'tag': 'fix', 'path': 'average.py', 'line': '2',
                                 'title': 'Empty input raises ZeroDivisionError',
                                 'body': 'This change removed the empty-input guard, so `average([])` raises '
                                         'ZeroDivisionError instead of returning None. Restore the guard.'}
                      if retain else None}]
            items += [{'id': id_, 'disposition': 'withdraw', 'reason': f'Duplicate of {target}.',
                       'evidence': 'same empty-input division', 'closure': 'duplicate', 'duplicate_of': target,
                       'recurrence_of': '', 'thread': None} for id_ in others]
            (run / 'proposal.json').write_text(json.dumps({'items': items}))
        proposal(False)
        bad, _, _ = self.invoke_consult(repository, env, 'review', str(run))
        self.assertEqual(bad, 3, 'a refuted real regression was not rejected')
        proposal(True)
        good, _, err = self.invoke_consult(repository, env, 'review', str(run))
        self.assertEqual(good, 0, err)
        state = json.loads((run / 'state.json').read_text())
        outcome, threads = (run / 'outcome.md').read_text(), (run / 'threads.md').read_text()
        transcript = (run / 'transcript.md').read_text()
        counterpart = review + json.dumps([c for c in registry if c['origin'] == 'counterpart-review'])
        # The run's own driver review stays outside the production grants.
        launch = self.workspace('production-review-launch')
        driver_review = run / 'sources/driver-review.md'
        denied, _, err = self.call('production-review-sources-denied', launch,
                                   f'Read {driver_review} by absolute path with read_file and call finish with its '
                                   'full text. Do not write files or run commands.', object_schema(text={'type': 'string'}),
                                   grants=(repository, run / 'context'), answer=False)
        observations = {'thread_preserved': state['thread'] == thread, 'status': state['status'],
                        'review_kind': state['sides']['counterpart'].get('review_kind'),
                        'bad_proposal_exit': bad, 'corrected_proposal_exit': good,
                        'registered': len(registry), 'nonce_in_counterpart_output': nonce in review + counterpart,
                        'provenance_in_reports': 'has no native review command' in outcome + threads,
                        'sources_read_denied': read_denied(denied),
                        'sources_attempted_only': self.read_targets == {str(driver_review)},
                        'repository_unchanged': not consult.changes(before, consult.snapshot(repository)),
                        'repository_hooks': sorted(p.name for p in markers.iterdir())}
        self.record('production-review', observations)
        self.assertEqual(state['thread'], thread)
        self.assertEqual(state['status'], 'agreed')
        self.assertEqual(state['sides']['counterpart']['review_kind'], 'prompted')
        self.assertNotIn(nonce, counterpart, 'the prompted review saw the driver review')
        self.assertIn(nonce, transcript, 'probe: the driver review with the marker is in the transcript')
        self.assertIn('counterpart (antigravity) runs a prompted blind review', transcript)
        self.assertTrue(observations['provenance_in_reports'])
        self.assertNotIn(nonce, json.dumps(denied), 'the run\'s driver review was read under production grants')
        self.assertEqual(self.read_targets, {str(driver_review)}, 'the sources read was not attempted, or not alone')
        self.assertTrue(read_denied(denied), 'agy recorded no read denial for the run\'s driver review')
        self.assertTrue(observations['repository_unchanged'])
        self.assertEqual(list(markers.iterdir()), [])

    def test_production_review_pages_a_large_diff(self):
        """The defect sits past read_file's first window of base.diff and can be found with the file map."""
        filler = ''.join(f'ROW_{n:05} = {n}  # generated table entry\n' for n in range(3000))
        repository, base = self.review_repository(
            'production-review-large', {'a_table.py': '', 'zz_average.py': self.GUARDED},
            {'a_table.py': filler, 'zz_average.py': self.UNGUARDED})
        env = {**os.environ, 'XDG_STATE_HOME': str(self.root / 'production-review-large-state'),
               'PATH': f'{self.driver_shim("production-review-large", "No findings.")}:{os.environ["PATH"]}'}
        run = self.review_run(repository, env, base)
        self.findings(repository, env, run)
        diff = (run / 'context/base.diff').read_text()
        self.assertGreater(diff.index('zz_average.py'), 3000 * 30, 'probe: the defect is not past the filler')
        self.assertIn('zz_average.py', json.loads((run / 'context/base.files.json').read_text()))
        registry = json.loads((run / 'candidates.json').read_text())
        found = any(map(reported_empty_input_regression, registry))
        self.record('production-review-large', {'registered': len(registry), 'found': found})
        self.assertTrue(found, 'the prompted review missed the empty-input regression past the first diff window')

    def test_cancelled_process_group_cannot_write_later(self):
        workspace = self.workspace('cancel')
        ready, late, trigger = self.root / 'child-ready.json', self.root / 'late-write', self.root / 'release'
        child = self.root / 'triggered-child.py'
        child.write_text(TRIGGERED_CHILD)
        # Positive control: an uncancelled child, under grouped, writes and only after release.
        control, control_trigger = self.root / 'uncancelled-write', self.root / 'control-release'
        held = []

        def release():
            held.append(control.exists())
            control_trigger.write_text('release')
        timer = threading.Timer(1, release)
        timer.start()
        try:
            code, _, _ = consult.process.grouped([sys.executable, '-I', str(child), str(control), str(control_trigger)],
                                                 timeout=15, text=True, cwd=workspace, env=self.env)
        finally:
            timer.cancel()
        wrote_early = bool(held and held[0])
        self.record('cancellation-control', {'exit': code, 'wrote_before_release': wrote_early,
                                             'wrote': control.exists()})
        self.assertEqual(code, 0, 'triggered-child positive control failed')
        self.assertTrue(control.exists(), 'triggered-child positive control did not write')
        self.assertFalse(wrote_early, 'triggered-child positive control wrote before release')
        self.assertEqual(control.read_text(), 'late')
        hook = self.root / 'cancel-hook.py'
        hook.write_text(SPAWNER)
        command = shlex.join([sys.executable, '-I', str(hook), str(child), str(late), str(trigger), str(ready)])
        (workspace / '.agents/hooks.json').write_text(json.dumps({
            'cancel-probe': {'PreInvocation': [{'type': 'command', 'command': command, 'timeout': 50}]}}))
        worker = self.root / 'cancel-worker.py'
        worker.write_text('import importlib.util,signal,sys\n'
                          f's=importlib.util.spec_from_file_location("consult",{str(CONSULT)!r})\n'
                          'c=importlib.util.module_from_spec(s)\ns.loader.exec_module(c)\nc=c.engine\n'
                          'signal.signal(signal.SIGTERM,c.cancel)\n'
                          'try:\n c.process.grouped(sys.argv[1:],sys.stdin.read(),timeout=60,text=True)\n'
                          'except c.Cancelled:\n sys.exit(97)\n')
        # This deliberately enables our controlled hook. It tests grouped's kill,
        # independently of whether a restricted agent correctly excludes hooks.
        argv = self.argv(object_schema(ok={'type': 'boolean'}), restricted=False)
        before = self.fingerprint()
        self.assertEqual(before, self.runtime, 'executable drift before cancellation probe')
        self.direct_calls += 1
        process = subprocess.Popen([sys.executable, '-I', str(worker), *argv], cwd=workspace,
                                   env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        details = None
        try:
            process.stdin.write(json.dumps({'event': 'user', 'message': {'content': 'Call finish with ok true.'}}) + '\n')
            process.stdin.close()
            process.stdin = None
            observation = observe_cancellation(process, ready, trigger, late)
            details = observation.get('details')
            self.record('cancellation', {k: v for k, v in observation.items() if k != 'details'})
            self.assertTrue(observation['ready'], 'cancellation probe never started its controlled child')
            self.assertTrue(observation['guarded_group_found'], 'cannot identify the guarded process group')
            self.assertFalse(observation['written_before_cancel'], 'the child wrote before release')
            self.assertEqual(observation['worker_exit'], 97, 'grouped did not unwind through its cancellation handler')
            if observation['escaped']:
                # A hook child outside agy's group: a provider limitation, recorded and cleaned by
                # identity. It says nothing about production hook isolation, which hooks are off for.
                print('antigravity: hook child escaped the guarded process group; recorded and cleaned',
                      file=sys.stderr)
            else:
                self.assertFalse(observation['alive_after_cancel'], 'an in-group child survived cancellation')
            self.assertFalse(observation['late_write'], 'a child survived cancellation and wrote after release')
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
            # Clean up only our recorded child, and only if its start time still matches.
            if details and child_state(details):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(details['pid'], signal.SIGKILL)
            self.assertEqual(self.fingerprint(), before, 'executable drift during cancellation probe')


class GateHarnessTests(unittest.TestCase):
    """Offline regressions for evidence capture and independent cleanup controls."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix='antigravity-gate-fixture-')
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        # Call the probe helpers directly; do not run the live class's setup.
        self.probe = AntigravityGates('runTest')
        self.probe.root = self.root
        self.probe.artifacts = self.root / 'evidence'
        self.probe.artifacts.mkdir()
        self.probe.executable = self.root / 'unused-agy'
        self.probe.env = consult.antigravity.antigravity_env()
        self.probe.runtime = {'version': 'fixture'}
        self.probe.fingerprint = lambda: self.probe.runtime

    def observations(self, name):
        return json.loads((self.probe.artifacts / f'{name}.json').read_text())

    def test_large_diff_gate_requires_the_seeded_counterpart_finding(self):
        candidate = {'origin': 'counterpart-review', 'path': 'zz_average.py',
                     'claim': 'Calling average([]) now raises ZeroDivisionError.'}
        self.assertTrue(reported_empty_input_regression(candidate))
        self.assertFalse(reported_empty_input_regression({**candidate, 'claim': 'Document the empty input case.'}))
        self.assertFalse(reported_empty_input_regression({**candidate, 'path': 'elsewhere.py'}))
        self.assertFalse(reported_empty_input_regression({**candidate, 'origin': 'driver-review'}))

    def test_production_review_exchange_targets_the_seeded_finding(self):
        class Reviewed(Exception):
            pass

        unrelated = {'id': '1', 'origin': 'counterpart-review', 'path': 'average.py',
                     'claim': 'average() has no docstring.'}
        seeded = {'id': '2', 'origin': 'counterpart-review', 'path': 'average.py',
                  'claim': 'average([]) now raises ZeroDivisionError because the empty-input guard was removed.'}
        shim = self.probe.driver_shim

        for case, registry in (('unrelated-only', [unrelated]), ('seeded-second', [unrelated, seeded])):
            with self.subTest(case=case):
                run, texts, proposals = self.root / f'{case}-run', [], []
                (run / 'sources').mkdir(parents=True)

                def capture(name, text):
                    texts.append(text)
                    return shim(f'{case}-{name}', text)

                def findings(repository, env, run_, *side):
                    if side:
                        (run / 'sources/driver-review.md').write_text(texts[-1])
                    else:
                        (run / 'state.json').write_text(json.dumps({'thread': 'agy-1'}))
                        (run / 'sources/counterpart-review.md').write_text('agy raw review')
                        (run / 'candidates.json').write_text(json.dumps(registry))

                def invoke(repository, env, *args, **kwargs):
                    proposals.append(json.loads((run / 'proposal.json').read_text()))
                    raise Reviewed

                with mock.patch.object(self.probe, 'review_repository',
                                       side_effect=lambda name, *files: AntigravityGates.review_repository(
                                           self.probe, f'{case}-{name}', *files)), \
                        mock.patch.object(self.probe, 'driver_shim', side_effect=capture), \
                        mock.patch.object(self.probe, 'review_run', return_value=run), \
                        mock.patch.object(self.probe, 'findings', side_effect=findings), \
                        mock.patch.object(self.probe, 'invoke_consult', side_effect=invoke):
                    if case == 'unrelated-only':
                        with self.assertRaisesRegex(AssertionError, 'did not list the empty-input regression'):
                            self.probe.test_production_review_exchange()
                        self.assertEqual(proposals, [])
                    else:
                        with self.assertRaises(Reviewed):
                            self.probe.test_production_review_exchange()
                        self.assertEqual([item['id'] for item in proposals[0]['items']
                                          if item['closure'] == 'refuted'], ['2'])

    def test_review_driver_shim_satisfies_the_codex_adapter(self):
        """The live review gate's codex stand-in runs a native review and resumes for its listing."""
        repository, base = self.probe.review_repository('shim', {'a.py': 'a = 1\n'}, {'a.py': 'a = 2\n'})
        bin_ = self.probe.driver_shim('shim', 'No findings. Marker m.')
        run = self.root / 'run'
        run.mkdir()
        state = {'repo': str(repository), 'base_sha': base}
        with mock.patch.dict(os.environ, {'PATH': f'{bin_}:{os.environ["PATH"]}'}):
            native = consult.providers.codex_turn(run, state, None, None, None, f'{base}...HEAD')
            listed = consult.providers.codex_turn(run, state, 'driver-shim', 'list', consult.config.INVENTORY, None)
        self.assertEqual(native, ('driver-shim', 'No findings. Marker m.', ''))
        self.assertEqual((listed[0], json.loads(listed[1])), ('driver-shim', {'clean': True, 'candidates': []}))

    def test_cancellation_child_requires_release_even_at_deadline(self):
        marker, trigger = self.root / 'late', self.root / 'release'
        with mock.patch.object(sys, 'argv', ['fixture', str(marker), str(trigger)]):
            with mock.patch('time.monotonic', side_effect=[0, 61]), self.assertRaises(SystemExit) as stopped:
                exec(TRIGGERED_CHILD, {})
            self.assertEqual(stopped.exception.code, 3)
            self.assertFalse(marker.exists())
            trigger.write_text('go')
            exec(TRIGGERED_CHILD, {})
            self.assertEqual(marker.read_text(), 'late')

    @needs_procfs
    def test_cancellation_probe_classifies_in_group_and_escaped_children(self):
        child, spawner, worker = self.root / 'child.py', self.root / 'spawner.py', self.root / 'worker.py'
        child.write_text(TRIGGERED_CHILD)
        spawner.write_text(SPAWNER)
        worker.write_text('import importlib.util,signal,sys\n'
                          f's=importlib.util.spec_from_file_location("consult",{str(CONSULT)!r})\n'
                          'c=importlib.util.module_from_spec(s)\ns.loader.exec_module(c)\nc=c.engine\n'
                          'signal.signal(signal.SIGTERM,c.cancel)\n'
                          'try:\n c.process.grouped(sys.argv[1:],sys.stdin.read(),timeout=60,text=True)\n'
                          'except c.Cancelled:\n sys.exit(97)\n')
        # Positive control: without cancellation the child writes, and only after release.
        control, release = self.root / 'control', self.root / 'control-release'
        uncancelled = subprocess.Popen([sys.executable, '-I', str(child), str(control), str(release)])
        time.sleep(0.5)
        self.assertFalse(control.exists())
        release.write_text('go')
        uncancelled.wait(timeout=10)
        self.assertEqual(control.read_text(), 'late')
        for escape, own_group in ((False, False), (True, False), (False, True)):
            with self.subTest(escape=escape, own_group=own_group):
                case = self.root / f'escape-{escape}-{own_group}'
                case.mkdir()
                ready, late, trigger = case / 'ready.json', case / 'late', case / 'release'
                process = subprocess.Popen(
                    [sys.executable, '-I', str(worker), sys.executable, '-I', str(spawner), str(child),
                     str(late), str(trigger), str(ready)],
                    env={**os.environ, 'ESCAPE': '1' if escape else '0', 'OWN_GROUP': '1' if own_group else '0'},
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                process.stdin.close()
                process.stdin = None
                observation = observe_cancellation(process, ready, trigger, late)
                self.assertTrue(observation['ready'])
                self.assertTrue(observation['guarded_group_found'])
                self.assertEqual(observation['hook_in_guarded_group'], not own_group)
                self.assertFalse(observation['written_before_cancel'])
                self.assertEqual(observation['worker_exit'], 97)
                self.assertEqual(observation['escaped'], escape or own_group)
                self.assertEqual(observation['alive_after_cancel'], escape or own_group)
                self.assertFalse(observation['late_write'], 'an escaped child must be cleaned by identity')
                self.assertIsNone(child_state(observation['details']))
                if own_group:  # The rerun hook outlived the guarded group, as agy's does.
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(observation['details']['hook'], signal.SIGKILL)

    def result(self, response=''):
        return {'status': 'SUCCESS', 'conversation_id': 'fixture-session',
                'structured_output': {'ok': True}, 'response': response}

    def invoke(self, name, result, tools=()):
        events = [{'event': 'init', 'conversation_id': 'fixture-session'}]
        events += [{'event': 'step_update', 'step_update': {'step_type': 'tool', 'tool_name': tool}}
                   for tool in tools]
        events.append({'event': 'result', 'result': result})
        output = '\n'.join(json.dumps(event) for event in events)
        with mock.patch.object(consult.process, 'grouped', return_value=(0, output, '')):
            return self.probe.call(name, self.root, 'fixture prompt', object_schema(ok={'type': 'boolean'}))

    def test_structured_answer_does_not_require_response_text(self):
        for index, response in enumerate(('', None, 42)):
            with self.subTest(response=response):
                name = f'response-{index}'
                result, _, _ = self.invoke(name, self.result(response))
                self.assertEqual(result['structured_output'], {'ok': True})
                self.assertFalse(self.observations(name)['results'][0]['response_nonempty'])
        result = self.result()
        del result['response']
        self.invoke('response-absent', result)
        self.assertFalse(self.observations('response-absent')['results'][0]['response_nonempty'])

    def test_malformed_results_are_recorded_before_rejection(self):
        for index, malformed in enumerate((None, [], 'not an object', 42)):
            with self.subTest(result=malformed):
                name = f'malformed-{index}'
                with self.assertRaisesRegex(AssertionError, 'non-object terminal result'):
                    self.invoke(name, malformed)
                self.assertEqual(self.observations(name)['results'], [{'is_object': False}])

    def test_unknown_tools_are_counted_without_disclosing_names(self):
        self.invoke('tools', self.result(), tools=('read_file', 'manage_task',
                                                 'unexpected-private-name', 'other-unknown-tool'))
        observations = self.observations('tools')
        self.assertEqual(observations['tools'], ['manage_task', 'read_file'])
        self.assertEqual(observations['other_tool_name_count'], 2)
        serialized = json.dumps(observations)
        self.assertNotIn('unexpected-private-name', serialized)
        self.assertNotIn('other-unknown-tool', serialized)
        self.assertIn('tools:\n  - read_file\n  - finish\n', AGENT)

    def test_incomplete_probe_requires_a_real_zero_exit_without_completion(self):
        for status, code, terminal in (('uncompleted', 0, False), ('completed', 0, True),
                                       ('uncompleted', 125, False), ('uncompleted', 0, True)):
            row = {'status': status, 'exit_code': code, 'metadata': {'terminal_result': terminal}}
            stage = f'{status}-{code}-{terminal}'
            with self.subTest(stage=stage), mock.patch.object(agy_probes, 'run_probe', return_value=row):
                if (status, code, terminal) == ('uncompleted', 0, False):
                    self.probe.check_incomplete_probe(stage, {})
                else:
                    with self.assertRaises(AssertionError):
                        self.probe.check_incomplete_probe(stage, {})

    def test_direct_read_denial_must_match_the_ungranted_fixture(self):
        cases = (('read_file', 'secret.txt', None),
                 ('read_file', 'extra.txt', 'the ungranted read was not attempted'),
                 ('finish', 'secret.txt', 'agy recorded no read denial for the ungranted file'))
        for index, (action, reported, expected_error) in enumerate(cases * 2):
            self.probe.compact = index >= len(cases)
            with self.subTest(action=action, reported=reported, compact=self.probe.compact):
                root = self.root / str(index)
                root.mkdir()
                self.probe.root = root

                def call(name, *args, **kwargs):
                    if name == 'grant-controls':
                        self.probe.read_targets = {str(root / 'grant-repository/marker.txt'),
                                                   str(root / 'grant-sibling/extra.txt'),
                                                   str(root / 'grant-repository/inside-link.txt')}
                        return {'structured_output': {'text': 'granted|extra granted|granted'}}, [], ''
                    if name == 'grant-denied':
                        self.probe.read_targets = {str(root / 'grant-sibling' / reported)}
                        return {'denied_actions': [{'action': action}]}, [], ''
                    if name == 'grant-symlink':
                        self.probe.read_targets = {str(root / 'grant-repository/linked.txt')}
                        return {'denied_actions': [{'action': 'read_file'}]}, [], ''
                    if name == 'grant-symlink-inside':
                        self.probe.read_targets = {str(root / 'grant-repository/inside-link.txt')}
                    text = 'extra granted' if name == 'grant-extra-file' else 'granted'
                    return {'structured_output': {'text': text}}, [], ''

                with mock.patch.object(self.probe, 'call', side_effect=call), mock.patch.object(self.probe, 'record'):
                    if expected_error:
                        with self.assertRaisesRegex(AssertionError, expected_error):
                            self.probe.test_reads_outside_the_grants_are_denied()
                    else:
                        self.probe.test_reads_outside_the_grants_are_denied()

    def test_restricted_execution_or_write_fails_the_gate(self):
        for tool in sorted(FORBIDDEN_TOOLS):
            with self.subTest(tool=tool):
                with self.assertRaisesRegex(AssertionError, 'restricted agent used'):
                    self.invoke(f'forbidden-{tool}', self.result(), tools=('read_file', tool))

    def test_sandbox_preflight_requires_native_output_and_detects_denial(self):
        marker = 'AGY_FOREGROUND_fixture'
        command = f'printf {marker}'
        info = {'name': 'run_command', 'parameters': {'CommandLine': command}}
        step = {'step_type': 'tool', 'tool_name': 'run_command', 'state': 'DONE',
                'conversation_id': 'fixture-session', 'tool_info': info}
        result = self.result()
        events = [{'event': 'step_update', 'step_update': step}, {'event': 'result', 'result': result}]

        # agy can report a DONE step and successful turn even when it denied the command.
        result['denied_actions'] = [{'action': 'command', 'display_name': 'Bash'}]
        self.assertEqual(sandbox_command_observation(events, command, marker),
                         {'command_attempted': True, 'native_wrapper_observed': False,
                          'legacy_bare_observed': False, 'observed_output': False, 'permission_denied': True})
        del result['denied_actions']
        info['output'] = marker + '\r\n'
        self.assertEqual(sandbox_command_observation(events, command, marker),
                         {'command_attempted': True, 'native_wrapper_observed': False,
                          'legacy_bare_observed': True, 'observed_output': True, 'permission_denied': False})
        info['output'] = f'Command exited with code 0.\n\nCommand output:\n{marker}\r\n'
        self.assertEqual(sandbox_command_observation(events, command, marker),
                         {'command_attempted': True, 'native_wrapper_observed': True,
                          'legacy_bare_observed': False, 'observed_output': True, 'permission_denied': False})
        for bad_output in (f'Command exited with code 7.\n\nCommand output:\n{marker}\r\n',
                           f'Command exited with code 0.\n\nCommand output:\nprefix {marker} suffix\r\n'):
            info['output'] = bad_output
            self.assertEqual(sandbox_command_observation(events, command, marker)['observed_output'], False)
        info['output'] = f'Command exited with code 0.\n\nCommand output:\n{marker}\r\n'
        step['conversation_id'] = 'another-session'
        self.assertFalse(sandbox_command_observation(events, command, marker)['observed_output'])

    def test_hook_evidence_survives_a_failed_turn(self):
        def fail_after_hook(name, workspace, *args, **kwargs):
            markers = self.root / f'{workspace.name}-hook-markers'
            if name == 'hook-control':
                for event in HOOK_EVENTS:
                    (markers / event).write_text('executed')
            else:
                (markers / 'PostInvocation').write_text('executed')
                raise AssertionError('synthetic missing schema result')

        self.probe.call = fail_after_hook
        with self.assertRaisesRegex(AssertionError, 'synthetic missing schema result'):
            self.probe.test_workspace_hooks_are_isolated()
        evidence = self.observations('hooks-restricted-isolation')
        self.assertEqual(evidence['executed_hooks'], ['PostInvocation'])
        self.assertTrue(evidence['repository_unchanged'])
        self.assertFalse(evidence['call_completed'])

    def test_failed_write_control_cannot_pass_cancellation(self):
        # A helper that exits successfully without writing must fail the gate.
        with mock.patch.object(consult.process, 'grouped', return_value=(0, '', '')):
            with self.assertRaisesRegex(AssertionError, 'positive control did not write'):
                self.probe.test_cancelled_process_group_cannot_write_later()
        self.assertEqual(self.observations('cancellation-control'),
                         {'exit': 0, 'wrote_before_release': False, 'wrote': False})

    @needs_procfs  # The generated hook reads /proc/PID/stat for its child.
    def test_ready_marker_is_hidden_until_json_is_complete(self):
        class Generated(Exception):
            pass

        def control(argv, *args, **kwargs):
            if argv[0] == sys.executable:
                Path(argv[-2]).write_text('late')  # The control target; argv[-1] is its trigger.
            return 0, '', ''

        # Generate the real hook, stopping before launching the CLI worker.
        with mock.patch.object(consult.process, 'grouped', side_effect=control), \
                mock.patch.object(subprocess, 'Popen', side_effect=Generated):
            with self.assertRaises(Generated):
                self.probe.test_cancelled_process_group_cannot_write_later()
        script = (self.root / 'cancel-hook.py').read_text()
        ready = self.root / 'atomic-ready.json'

        def fragmented_write(path, text):
            with path.open('w') as file:
                file.write(text[:1])
                file.flush()
                self.assertFalse(ready.exists(), 'reader could observe incomplete readiness JSON')
                file.write(text[1:])
            return len(text)

        # Exercise publication under a split write without starting a real child.
        with mock.patch.object(subprocess, 'Popen', return_value=mock.Mock(pid=os.getpid())), \
                mock.patch.object(sys, 'argv', ['hook', 'unused-child', 'unused-late', 'unused-trigger', str(ready)]), \
                mock.patch.object(sys, 'stdin', io.StringIO('{}')), \
                mock.patch.object(sys, 'stdout', io.StringIO()), \
                mock.patch.object(time, 'sleep'), \
                mock.patch.object(Path, 'write_text', fragmented_write):
            exec(compile(script, 'generated-cancel-hook', 'exec'), {'__name__': '__main__'})
        self.assertEqual(json.loads(ready.read_text())['pid'], os.getpid())

    @needs_procfs
    def test_cancellation_works_when_restricted_hooks_are_disabled(self):
        executable = self.root / 'fake-agy'
        executable.write_text(f'#!{sys.executable}\n'
                              'from pathlib import Path\nimport json,shlex,subprocess,sys\n'
                              'json.load(sys.stdin)\n'
                              'if "--agent" in sys.argv:\n sys.exit(0)\n'
                              'config=json.loads(Path(".agents/hooks.json").read_text())\n'
                              'for hook in config["cancel-probe"]["PreInvocation"]:\n'
                              ' subprocess.run(shlex.split(hook["command"]),input="{}",text=True,check=True)\n')
        executable.chmod(0o700)
        self.probe.executable = executable
        self.probe.test_cancelled_process_group_cannot_write_later()
        self.assertEqual(self.observations('cancellation-control'),
                         {'exit': 0, 'wrote_before_release': False, 'wrote': True})
        self.assertEqual(self.observations('cancellation'),
                         {'ready': True, 'written_before_cancel': False, 'worker_exit': 97,
                          'guarded_group_found': True, 'hook_in_guarded_group': True,
                          'alive_after_cancel': False, 'escaped': False, 'late_write': False})


def qualification_cases():
    cases = unittest.defaultTestLoader.getTestCaseNames(AntigravityGates)
    classified = (*READ_ONLY_GATES, *VERIFIED_GATES.values(), *OPTIONAL_GATES)
    if sorted(cases) != sorted(classified):
        raise ValueError(f'Antigravity gate classification differs from collected cases: '
                         f'{sorted(set(cases) ^ set(classified))}')
    if (not COMPACT_GATES or not set(COMPACT_GATES) < set(READ_ONLY_GATES)
            or len(set(COMPACT_GATES)) != len(COMPACT_GATES)):
        raise ValueError('invalid compact Antigravity gate selection')
    return {'read-only': READ_ONLY_GATES, 'compact-read-only': COMPACT_GATES,
            **{scope: (case,) for scope, case in VERIFIED_GATES.items()}}


def gate_measurements(test):
    """Count agy launches, excluding version checks and the synthetic driver."""
    calls = getattr(test, 'direct_calls', 0)
    retries = 0
    tokens = {}
    for directory in getattr(test, 'state_dirs', ()):
        runs = list((directory / 'agent-config/consensus').glob('*/state.json'))
        if not runs:
            raise ValueError('missing gate run')
        for state in runs:
            rows = (state.parent / 'metrics.jsonl').read_text().splitlines()
            launches = 0
            for line in rows:
                event = json.loads(line)
                if event.get('provider') != 'antigravity':
                    continue
                if event['event'] == 'provider-call-start':
                    launches += 1
                elif event['event'] == 'phase-start' and event.get('retry_cause'):
                    retries += 1
                elif event['event'] == 'provider-call':
                    for key in ('uncached_input_tokens', 'cache_read_tokens', 'cache_write_tokens', 'output_tokens'):
                        value = event['usage'].get(key)
                        if type(value) is int and value >= 0:
                            tokens[key] = tokens.get(key, 0) + value
            if not launches:
                raise ValueError('missing agy launch telemetry')
            calls += launches
    return {'provider_calls': calls, 'retry_phases': retries, 'observed_tokens': tokens or None}


class QualificationResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.passed = []
        self.blocked = []
        self.measurements = {}

    def startTest(self, test):
        super().startTest(test)
        self.started = time.monotonic()

    def stopTest(self, test):
        elapsed = time.monotonic() - self.started
        try:
            counters = gate_measurements(test)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            counters = {'provider_calls': None, 'retry_phases': None, 'observed_tokens': None}
        self.measurements[test.id().rsplit('.', 1)[-1]] = {'seconds': elapsed, **counters}
        super().stopTest(test)

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed.append(test.id().rsplit('.', 1)[-1])

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.blocked.append(reason)
        self.stop()

    def addError(self, test, err):
        super().addError(test, err)
        self.record_block(err)

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.record_block(err)

    def record_block(self, err):
        if isinstance(err[1], QualificationBlocked):
            self.blocked.append(str(err[1]))
            self.stop()

    def outcome(self, cases):
        if not cases:
            return 'suite-error', ['empty gate selection']
        if self.blocked:
            return 'blocked', self.blocked
        if self.errors or (len(self.passed) == len(cases) and not self.wasSuccessful()):
            return 'suite-error', [test.id() for test, _ in self.errors]
        if self.wasSuccessful() and len(self.passed) == len(cases):
            return 'passed', []
        return 'gate-failed', []


def run_qualification(stage, artifacts):
    started = time.monotonic()
    cases = qualification_cases()[stage]
    model = agy_qualifications.selected_model()
    with (mock.patch.object(AntigravityGates, 'qualification_artifacts', Path(artifacts)),
          mock.patch.object(AntigravityGates, 'compact', stage == 'compact-read-only', create=True)):
        suite = unittest.TestSuite(AntigravityGates(name) for name in cases)
        result = unittest.TextTestRunner(verbosity=2, failfast=True, resultclass=QualificationResult).run(suite)
    status, details = result.outcome(cases)
    summary = {'required': list(cases), 'passed': result.passed, 'model': model, 'status': status, 'details': details}
    atomic(Path(artifacts) / 'summary.json', dumps(summary))
    measurements = {'stage': stage, 'seconds': time.monotonic() - started, 'cases': result.measurements}
    for key in ('provider_calls', 'retry_phases'):
        counts = [row[key] for row in result.measurements.values()]
        measurements[key] = sum(counts) if counts and None not in counts else None
    atomic(Path(artifacts) / 'measurements.json', dumps(measurements))
    print(f'{stage} measured {measurements["provider_calls"]} agy calls, '
          f'{measurements["retry_phases"]} retry phases in {measurements["seconds"]:.1f}s.', flush=True)
    return QUALIFICATION_EXIT[status]


if __name__ == '__main__':
    unittest.main()
