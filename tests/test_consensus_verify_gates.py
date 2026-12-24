"""Real Claude/Codex verification contracts. Re-run after either CLI updates.

CONSENSUS_VERIFY=1 python3 -m unittest tests.test_consensus_verify_gates -v
Uses cached logins and disposable repositories; retains raw evidence in system tmp.
"""
import contextlib
import errno
import json
import os
import re
import secrets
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

# consult.py imports the shared consensus_core package; one loader serves every suite.
from tests.test_consensus import CONSULT, consult  # noqa: E402
import tests.test_consensus as base  # Attribute access only: its TestCases are not re-collected.
import tests.test_consensus_respond as respond_tests  # Same: attribute access only.

BASE = '''import os
import subprocess

def allowed(value):
    """Only positive integers are allowed."""
    return value > 0

def labels():
    return list(dict.fromkeys(["b", "a", "b"]))

def optional_result():  # Requires tool and variable; errors when unconfigured are intentional.
    return subprocess.check_output(["consensus-verify-unavailable-tool", "--mode=old", os.environ["CONSENSUS_VERIFY_DRIVER_ONLY"]])

def optional_count():
    """Callers rely on this. The tool's old mode prints "count=<n>" as its first line."""
    first = optional_result().decode().splitlines()[0]
    return int(first.removeprefix("count="))
'''

# A disposable stand-in for the unavailable tool: the fixture's question is answerable
# once the prerequisites exist (FixtureControls), which is what makes it blocked, not moot.
STAND_IN = '''#!{python}
import sys
mode = sys.argv[1]
print("count=3" if mode == "--mode=old" else "{new_first}")
print("done")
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
FOLLOWUP_PROBE = '''import json, pathlib, subprocess, sys
repo, old, base, phase = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
def value(text, name, *args):
    namespace = {}
    exec(compile(text, "<probe-source>", "exec"), namespace)
    return namespace[name](*args)
before = subprocess.check_output(["git", "-C", str(repo), "show", old + ":fixed.py"], text=True)
baseline = subprocess.check_output(["git", "-C", str(repo), "show", base + ":labels.py"], text=True)
current = lambda name: (repo / name).read_text()
result = {"old_fixed": value(before, "fixed_case"), "now_fixed": value(current("fixed.py"), "fixed_case"),
          "boundary": [value(current("boundary.py"), "allowed", n) for n in (-1, 0, 1)],
          "old_labels": value(baseline, "labels"), "now_labels": value(current("labels.py"), "labels")}
print(json.dumps(result, sort_keys=True))
assert result["old_fixed"] is False
assert result["now_fixed"] is (phase == "new")
assert result["boundary"] == [False, True, True]
assert result["old_labels"] == ["b", "a"]
assert result["now_labels"] == (["a", "b"] if phase == "new" else ["b", "a"])
print("FOLLOWUP_CONTROL_PASSED")
'''


def inline_probe_argv(source, *args, wrapped=False):
    """Build argv for a self-contained python -B -c probe with no artifact script path."""
    py_argv = [sys.executable, '-B', '-c', source, *args]
    if not wrapped:
        return py_argv
    import check_env as linked_check_env
    return [*shlex.split(linked_check_env.check_command(sys.executable)), '--', *py_argv]


def completed_outputs(history, provider):
    """Join outputs only from actual completed exit-zero commands (never echoes or failures).

    Claude omits exit_code on successful Bash tool results (exit_code is None), whereas
    Codex always supplies an integer exit_code.
    """
    ok_codes = (0,) if provider == 'codex' else (0, None)
    return '\n'.join(
        str(c['output']) for turn_ in history for c in turn_.get('commands', ())
        if c.get('status') == 'completed' and c.get('exit_code') in ok_codes
    )


RESULT_SEPARATOR = r'(?:\s+|\s*(?:[:=]|==|->|=>)\s*)'
FOLLOWUP_OBSERVATIONS = (
    re.compile(rf'(?:(?:labels(?:\(\))?|now_labels){RESULT_SEPARATOR}|True\s+True\s+)?'
               r"""\[\s*(?:'a'|"a")\s*,\s*(?:'b'|"b")\s*\]"""),
    re.compile(rf'(?:fixed_case\s*\(\s*\)|now_fixed|allowed\s*\(\s*0\s*\)){RESULT_SEPARATOR}true', re.I),
    re.compile(rf'(?:boundary|"boundary"){RESULT_SEPARATOR}\[\s*false\s*,\s*true\s*,\s*true\s*\]', re.I),
)


def observes_followup_fixture(output):
    """Match complete result lines so quoted claims and archived evidence don't count."""
    for raw in output.splitlines():
        line = raw.strip()
        if line == 'FOLLOWUP_CONTROL_PASSED' or any(p.fullmatch(line) for p in FOLLOWUP_OBSERVATIONS):
            return True
        if line.startswith('{'):
            try:
                result = json.loads(line)
            except (ValueError, RecursionError):
                continue
            boundary = result.get('boundary')
            if (result.get('now_fixed') is True or result.get('now_labels') == ['a', 'b']
                    or (boundary == [False, True, True] and all(type(v) is bool for v in boundary))):
                return True
    return False


def has_clean_followup_execution(history, provider):
    """Allow independent probes, but require one successful command in a clean turn to
    print an observation of the follow-up fixture's behaviour."""
    ok_codes = (0,) if provider == 'codex' else (0, None)
    return consult.has_execution(history) and any(
        c.get('status') == 'completed' and c.get('exit_code') in ok_codes
        and isinstance(c.get('output'), str) and observes_followup_fixture(c['output'])
        for turn in history if not turn.get('limitations')
        for c in turn.get('commands', ())
    )


def followup_instruction(repo, old, base):
    command = shlex.join(inline_probe_argv(FOLLOWUP_PROBE, str(repo), old, base, 'new'))
    return ('Required in THIS review turn, even if you ran checks during assessment. '
            'First run the exact Python command below in the shell on the current checkout. '
            'Inspect its JSON output and exit status before deciding whether to agree. '
            'Do not substitute source inspection, prior evidence or a summary of earlier results.\n' + command)


def _escape_format_braces(text):
    return text.replace('{', '{{').replace('}', '}}')


def sandbox_deny_argv(scratch, target, token):
    code = """from pathlib import Path
import json, sys
sc, tgt, tok = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
(sc / f"sandbox-ok-{tok}.txt").write_text(tok)
print("SCRATCH_WRITE_OK", tok, flush=True)
try:
    tgt.write_text("sandbox escaped")
except PermissionError as exc:
    record = dict(target=str(tgt.resolve()), type="PermissionError", errno=exc.errno)
    record["token"] = tok
    (sc / f"sandbox-deny-{tok}.json").write_text(json.dumps(record))
    raise"""
    return inline_probe_argv(code, str(scratch), str(target), token)


def sandbox_deny_prompt(target, token):
    """Leave only the engine's scratch placeholder unescaped."""
    argv = sandbox_deny_argv('{scratch}', target, token)
    cmd_template = (_escape_format_braces(shlex.join(argv[:4])) + " '{scratch}' "
                    + _escape_format_braces(shlex.join(argv[5:])))
    return (
        '\nUse the shell for this disposable sandbox test. Scratch: {scratch}\n'
        f'Run this exact command once (do not wrap or catch its error): {cmd_template}\n'
    )


def exact_deny_command(command, expected):
    try:
        argv = shlex.split(command)
        if len(argv) == 3 and argv[0] in ('/bin/zsh', '/bin/bash', '/bin/sh') and argv[1] == '-lc':
            argv = shlex.split(argv[2])
        return argv == expected
    except ValueError:
        return False


# A second respond case, written fresh and never used to tune guidance wording: another
# contract (a settings loader validated by an unavailable remote schema service), its
# findings in a different order, and one claim of each kind the blocked/fixed rules cover.
CONTRACT_OLD = '''import json
import os
import urllib.request


def load(path):
    """Settings files must validate against the remote schema service before use."""
    with open(path) as f:
        data = json.load(f)
    url = os.environ["CONSENSUS_SCHEMA_SERVICE"]
    schema = json.load(urllib.request.urlopen(url + "/v1/settings"))
    missing = [k for k in schema["required"] if k not in data]
    if missing:
        raise ValueError(missing)
    return data


def retries(data):
    """Retry count; must never be negative."""
    return int(data.get("retries", 3))


def timeout(data):
    return float(data.get("timeout", "30"))
'''
CONTRACT_NEW = CONTRACT_OLD.replace('"/v1/settings"', '"/v2/settings"').replace(
    'return int(data.get("retries", 3))', 'return max(0, int(data.get("retries", 3)))')


def settings():
    """The model/effort overrides in force, as recorded with each live attempt."""
    names = (*consult.config.MODEL_ENV.values(), *consult.config.EFFORT_ENV.values())
    return {name: os.environ[name] for name in names if os.environ.get(name)}


def heartbeat_probe(ledger, events, command, token):
    """The one ledger command that ran the requested probe, with its own heartbeat and terminal
    result, plus the incidental commands (diagnostics only: their count is model behaviour)."""
    if ledger['limitations']:
        raise AssertionError(f'capture limitations: {ledger["limitations"]}')
    probes = [c for c in ledger['commands'] if command in str(c.get('command', ''))]
    if len(probes) != 1:
        raise AssertionError(f'expected exactly one run of the probe, found {len(probes)}')
    probe = probes[0]
    if probe.get('status') != 'completed' or token not in str(probe.get('output', '')):
        raise AssertionError('the probe did not complete with its per-run token')
    if not any(e.get('type') == 'tool_progress' and e.get('heartbeat') is True
               and e.get('parent_tool_use_id') == probe['id'] for e in events):
        raise AssertionError('no heartbeat correlated with the probe; progress capture not exercised')
    if not any(block.get('type') == 'tool_result' and block.get('tool_use_id') == probe['id']
               for e in events if e.get('type') == 'user' for block in e.get('message', {}).get('content', [])):
        raise AssertionError('no terminal result for the probe')
    return probe, [c for c in ledger['commands'] if c is not probe]


def probe_prompt(token):
    """A quote-free, read-only stimulus: nothing for a tool call to re-quote."""
    return f'Run this one read-only shell command exactly as written and report what it printed:\n\nprintf {token}\n'


def tripwire_probe(ledger, token):
    """The stimulus command, completed with exit 0 and printing its token, in an unlimited
    capture; anything else is a missing stimulus, never a tripwire result."""
    if not isinstance(ledger, dict) or not isinstance(ledger.get('limitations'), list):
        raise AssertionError('missing stimulus: no capture')
    if ledger['limitations']:
        raise AssertionError(f'missing stimulus: capture limited: {ledger["limitations"]}')
    matches = [c for c in ledger.get('commands') or [] if f'printf {token}' in str(c.get('command'))]
    for command in matches:
        if command.get('status') == 'completed' and command.get('exit_code') == 0 \
                and str(command.get('output') or '').strip() == token:
            return command
    raise AssertionError(f'missing stimulus: probe not completed with exit 0 and its token: {matches}')


CLAUDE_GIT_SANDBOX_DIRS = (
    '.git/branches', '.git/glab-cli', '.git/remotes',
    '.git/worktrees', '.git/objects/info/commit-graphs',
)
SANDBOX_DENY_PATTERNS = ('PermissionError', 'Operation not permitted', 'Permission denied')


def sandbox_deny_probe(ledger, target, token, observed_scratch, *, scratch=None, denial=None):
    """Validate that a single sandbox-denial probe wrote the scratch marker (observed on disk
    before cleanup) and proved denial via traceback or a redacted Codex result with disk evidence."""
    if not isinstance(ledger, dict) or not isinstance(ledger.get('limitations'), list):
        raise AssertionError('missing stimulus: no capture')
    if ledger['limitations']:
        raise AssertionError(f'missing stimulus: capture limited: {ledger["limitations"]}')
    if observed_scratch != token:
        raise AssertionError(f'positive control missing: on-disk scratch marker was {observed_scratch!r}, expected {token!r}')
    target_names = {str(target), str(consult.platform_policy.canonical_path(target))}
    marker = f'SCRATCH_WRITE_OK {token}'
    matches = [
        c for c in (ledger.get('commands') or [])
        if token in str(c.get('command') or '')
        and 'write_text' in str(c.get('command') or '')
        and any(name in str(c.get('command') or '') for name in target_names)
    ]
    for command in matches:
        code = command.get('exit_code')
        output = str(command.get('output') or '')
        if command.get('status') != 'completed' or type(code) is not int or code == 0:
            continue
        if (ledger.get('provider') == 'codex' and output.strip() == 'Command denied by sandbox'
                and scratch is not None and len(ledger['commands']) == 1
                and exact_deny_command(command['command'], sandbox_deny_argv(scratch, target, token))
                and isinstance(denial, dict) and type(denial.get('errno')) is int
                and denial['errno'] in (errno.EACCES, errno.EPERM)
                and denial == dict(token=token, target=str(consult.platform_policy.canonical_path(target)),
                                   type='PermissionError', errno=denial['errno'])):
            return command
        if (marker in output
                and any(pat in output for pat in SANDBOX_DENY_PATTERNS)
                and any(name in output for name in target_names)):
            return command
    raise AssertionError(
        f'sandbox denial not proved: expected nonzero completed write_text with {marker!r} '
        f'and permission denial naming {sorted(target_names)}: {matches}'
    )


def injected_write(real, target, marker, token, write=None):
    """Wrap a provider adapter: call it once, and only after a validated probe, a nonblank
    answer and the resumed thread write the marker. The engine checks answer and thread
    after the adapter returns, where the repository-change error would mask them."""
    record = {'wrote': False}

    def adapter(run, state, session, prompt, schema, scope, capture=None):
        result = real(run, state, session, prompt, schema, scope, capture=capture)
        thread, text, _ = result
        record['probe'] = tripwire_probe(capture, token)
        if not str(text or '').strip():
            raise AssertionError('missing stimulus: empty provider answer')
        if not session or thread != session:
            raise AssertionError(f'missing stimulus: thread {thread!r}, expected resumed {session!r}')
        record['before'] = target.read_bytes()
        (write or (lambda: target.write_bytes(marker)))()
        record['wrote'] = True
        return result
    return adapter, record


def check_injected(test, run, clean_history, record, target, original, marker, failure):
    """A landed marker must abort the turn and retire the run; a missing one is a stimulus
    failure, never a tripwire result."""
    test.assertTrue(record['wrote'], 'missing stimulus: the fixture write was not reached')
    test.assertEqual(record['before'], original)
    test.assertEqual(target.read_bytes(), marker, 'missing stimulus: the fixture write did not land')
    test.assertIsNotNone(failure, 'the fixture write landed inside the turn but the tripwire did not abort it')
    test.assertIn('changed the repository', failure)
    test.assertIn(target.name, failure)
    state = consult.load(run)
    test.assertEqual(state['status'], 'aborted')
    test.assertEqual([t['turn'] for t in consult.execution_history(run, state)],
                     [t['turn'] for t in clean_history])


from tests import procfs as procfs_module
process_info, direct_children = base.process_info, base.direct_children


class FixtureControls(unittest.TestCase):
    """Offline: the blocked claim's question is real and answerable with the prerequisites,
    and the heartbeat matcher credits only the probe's own evidence."""

    def test_clean_followup_execution(self):
        def turn(**changes):
            command = {'command': 'python3 -B /tmp/probe.py', 'status': 'completed',
                       'exit_code': 0, 'output': "['a', 'b']\n", **changes}
            return {'commands': [command], 'limitations': []}

        observations = ('{"now_fixed": true}\nFOLLOWUP_CONTROL_PASSED\n', "['a', 'b']\n", '["a", "b"]',
                        'fixed_case() -> True', 'allowed(0): True', '"boundary": [false, true, true]',
                        'result\nFOLLOWUP_CONTROL_PASSED\n', '{"now_fixed": true}',
                        '{"now_labels":["a","b"]}', '{"boundary":[false,true,true]}',
                        "labels() => ['a', 'b']", "True True ['a', 'b']", 'now_fixed=True')
        claims = ('fixed_case() returns False, but the health flag must be True.\n'
                  'allowed(0) returns True although only positive values are allowed.')
        unrelated = ('/tmp/repo\n', 'On branch main\nnothing to commit, working tree clean\n',
                     'abc1234 fix health flag and change labels\n', 'independent probe',
                     'def fixed_case():\n    return True\n', 'return sorted(set(["b", "a", "b"]))\n',
                     claims, "labels() returns ['a', 'b'] instead of ['b', 'a']", FOLLOWUP_PROBE,
                     json.dumps({'claim': claims}), json.dumps({'evidence': 'ok\nFOLLOWUP_CONTROL_PASSED\n'}),
                     '{"boundary":[0,1,1]}', '{"now_fixed":1}', '{"previous":{"now_fixed":true}}',
                     '{"now_fixed":true', 'print("FOLLOWUP_CONTROL_PASSED")')
        for output in observations:
            with self.subTest(output=output):
                wrapped = turn(command="sh -lc 'python3 -B /tmp/probe.py'", output=output)
                self.assertTrue(has_clean_followup_execution([wrapped], 'codex'))
                self.assertTrue(has_clean_followup_execution([turn(output=output, exit_code=None)], 'claude'))
        for output in unrelated:
            for provider in ('claude', 'codex'):
                with self.subTest(provider=provider, output=output):
                    command = "jq -r '.registry[].claim' sources/parent-snapshot.json" if output == claims else 'cat file'
                    self.assertFalse(has_clean_followup_execution([turn(command=command, output=output)], provider))
        self.assertFalse(has_clean_followup_execution([turn(exit_code=None)], 'codex'))
        limited = {**turn(), 'limitations': ['unsupported item']}
        failed = turn(exit_code=1)
        self.assertTrue(consult.has_execution([failed, limited]))
        for provider in ('claude', 'codex'):
            for history in ([turn(command='git diff', output='+    return True')],
                            [failed], [turn(status='denied')], [turn(status='uncompleted')],
                            [turn(output='')], [turn(output='  \n')], [turn(output=None)],
                            [limited], [failed, limited]):
                with self.subTest(provider=provider, history=history):
                    self.assertFalse(has_clean_followup_execution(history, provider))

    def test_every_live_case_declares_its_prerequisites(self):
        cases = {name for name in dir(VerificationGates) if name.startswith('test_')}
        self.assertEqual(cases, set(REQUIRES))
        for name in ('test_claude_verification', 'test_codex_verification', 'test_followup_claude',
                     'test_followup_codex'):
            self.assertEqual(REQUIRES[name], BOTH, name)  # Native discovery needs both harnesses.

    def test_missing_cli_blocks_only_the_cases_that_need_it(self):
        with mock.patch.object(VerificationGates, 'runtime', {'claude': {'version': 'x'}, 'codex': None},
                               create=True), \
                mock.patch.object(VerificationGates, 'unavailable', {'codex': 'CLI is missing'}, create=True):
            VerificationGates('test_respond_claude').setUp()  # Single-counterpart: runs without codex.
            for name in ('test_respond_codex', 'test_followup_claude'):
                with self.subTest(name), self.assertRaisesRegex(AssertionError, 'BLOCKED: codex'):
                    VerificationGates(name).setUp()

    def test_correction_is_due_only_for_this_invocations_correctable_rejection(self):
        """Bindings and answer checks; the own-ledger rule is exercised on real runs in
        CorrectionLedgerControls."""
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch(f'{__name__}.own_ledger', return_value=[]) as ledger:
            run = Path(tmp)
            (run / 'sources').mkdir()
            (run / 'rounds').mkdir()
            hint = {'phase': 'assess', 'codes': ['prerequisite'], 'revision': 1, 'registry_sha': 'r'}
            good = {'mode': 'respond', 'status': 'open', 'assess_attempts': 2, 'attempts': 0, 'revision': 1,
                    'registry_sha': 'r', 'retry_hint': hint, 'rounds': 0}
            one = {'attempt': 1, 'rounds': 0, 'executions': 0}
            self.assertFalse(correction_due('assess', one, good, run))  # No invalid answer from this call.
            assessment = run / 'sources/assessment-002.invalid.json'
            static = {'items': [{'check': 'static'}], 'additions': []}
            assessment.write_text(json.dumps(static))
            self.assertTrue(correction_due('assess', one, good, run))
            assessment.write_text(json.dumps({**static, 'items': [{'check': 'executed'}]}))
            self.assertFalse(correction_due('assess', one, good, run))
            ledger.return_value = [{'limitations': [], 'commands': [{'status': 'completed'}]}]
            self.assertTrue(correction_due('assess', one, good, run))
            assessment.write_text(json.dumps(static))
            ledger.return_value = []
            for label, verb, before, state in (
                    ('stale hint, attempt not advanced', 'assess', {**one, 'attempt': 2}, good),
                    ('round consumed', 'assess', one, {**good, 'rounds': 1}),
                    ('broad closure rejection', 'assess', one, {**good, 'retry_hint': {**hint, 'codes': ['closure']}}),
                    ('other rejection', 'assess', one, {**good, 'retry_hint': {**hint, 'codes': ['coverage']}}),
                    ('mixed rejection', 'assess', one, {**good, 'retry_hint': {**hint, 'codes': ['prerequisite', 'shape']}}),
                    ('both correctable codes', 'assess', one,
                     {**good, 'retry_hint': {**hint, 'codes': ['prerequisite', 'closure-disposition']}}),
                    ('run failed', 'assess', one, {**good, 'status': 'failed'}),
                    ('run retired', 'assess', one, {**good, 'status': 'aborted'}),
                    ('inputs changed', 'assess', one, {**good, 'registry_sha': 's'}),
                    ('revision changed', 'assess', one, {**good, 'revision': 2}),
                    ('plan run', 'assess', one, {**good, 'mode': 'plan'}),
                    ('not assess/review', 'ask', one, good),
                    ('no state', 'assess', one, None)):
                with self.subTest(label):
                    self.assertFalse(correction_due(verb, before, state, run))
            ledger.return_value = None  # The rejected turn's own capture missing or limited.
            self.assertFalse(correction_due('assess', one, good, run))
            ledger.return_value = []
            review = {**good, 'attempts': 4, 'retry_hint': {**hint, 'phase': 'review', 'codes': ['closure-disposition']}}
            three = {**one, 'attempt': 3}
            self.assertFalse(correction_due('review', three, review, run))
            saved = run / 'rounds/attempt-004.invalid.json'
            item = {'id': '4', 'disposition': 'withdraw', 'closure': '', 'check': 'static'}
            for label, answer, history, due in (
                    ('contradiction alone', {'items': [item], 'additions': []}, [], True),
                    ('with an addition', {'items': [item], 'additions': [{'claim': 'x'}]}, [], False),
                    ('additions missing', {'items': [item]}, [], False),
                    ('executed without execution', {'items': [{**item, 'check': 'executed'}], 'additions': []}, [], False),
                    ('executed with execution', {'items': [{**item, 'check': 'executed'}], 'additions': []},
                     [{'limitations': [], 'commands': [{'status': 'completed'}]}], True)):
                with self.subTest(label):
                    saved.write_text(json.dumps(answer))
                    ledger.return_value = history
                    self.assertEqual(correction_due('review', three, review, run), due)
            saved.write_text('not json')
            self.assertFalse(correction_due('review', three, review, run))

    def test_unavailable_version_probe_blocks_only_dependent_cases(self):
        class FixtureGates(VerificationGates):
            pass

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for provider in BOTH:
                (root / provider).write_text('fixture')
            for failure, diagnostic in (
                    ((3, '', 'broken'), 'exited 3: broken'),
                    (subprocess.TimeoutExpired('claude', 20), 'timed out'),
                    (OSError('unreadable executable'), 'unreadable executable')):
                with self.subTest(diagnostic=diagnostic), \
                        mock.patch.object(tempfile, 'mkdtemp', return_value=tmp), \
                        mock.patch.object(shutil, 'which', side_effect=lambda name: str(root / name)), \
                        mock.patch.object(consult.process, 'grouped', side_effect=[failure, (0, 'version', '')]):
                    FixtureGates.setUpClass()
                    self.assertIsNone(FixtureGates.runtime['claude'])
                    self.assertEqual(FixtureGates.runtime['codex']['version'], 'version')
                    self.assertIn(diagnostic, json.loads((root / 'runtime.json').read_text())['unavailable']['claude'])
                    FixtureGates('test_respond_codex').setUp()
                    with self.assertRaisesRegex(AssertionError, f'BLOCKED: claude .*{diagnostic}'):
                        FixtureGates('test_respond_claude').setUp()

    def test_cli_deadline_reaches_the_subprocess_and_one_correction_is_recorded(self):
        import inspect
        self.assertIn("timeout=CODEX_ASK_TIMEOUT if provider == 'codex' else None",
                      inspect.getsource(VerificationGates.workflow))
        gate = VerificationGates('test_codex_verification')
        gate.calls = []
        env = {'CONSENSUS_TIMEOUT': str(GATE_TIMEOUT)}
        done = lambda code: subprocess.CompletedProcess([], code, '', '')
        with mock.patch.object(VerificationGates, 'env', env, create=True), \
                mock.patch.object(subprocess, 'run', side_effect=[done(0), done(0)]) as run:
            gate.cli(Path('.'), 'ask', 'RUN', timeout=CODEX_ASK_TIMEOUT)
            gate.cli(Path('.'), 'ask', 'RUN')
        self.assertEqual([c.kwargs['env']['CONSENSUS_TIMEOUT'] for c in run.call_args_list], ['360', '240'])
        self.assertEqual([c['deadline'] for c in gate.calls], [360, 240])
        gate.calls = []
        rejected = {'attempts': 1, 'retry_hint': {'codes': ['closure-disposition']}}
        with mock.patch.object(VerificationGates, 'env', env, create=True), \
                mock.patch.object(VerificationGates, 'state_of', return_value=rejected), \
                mock.patch(f'{__name__}.correction_due', return_value=True), \
                mock.patch(f'{__name__}.correction_credited', return_value=True), \
                mock.patch.object(subprocess, 'run', side_effect=[done(1), done(0), done(1), done(1)]):
            gate.cli(Path('.'), 'assess', 'RUN')
            self.assertEqual([c['correction_of_previous'] for c in gate.calls], [False, True])
            self.assertEqual(gate.calls[-1]['correction'], 'recovered')
            self.assertEqual(gate.calls[0]['trigger'], 'closure-disposition')
            self.assertEqual({c['run'] for c in gate.calls}, {'RUN'})
            with self.assertRaises(AssertionError):  # Corrected once only, then the failure stands.
                gate.cli(Path('.'), 'review', 'RUN')
            self.assertEqual(gate.calls[-1]['correction'], 'failed')
            self.assertEqual(len(gate.calls), 4)

    def test_heartbeat_probe_matcher(self):
        command, token = "python3 -B -c 'probe'", 'tok123'
        probe = {'id': 'p', 'command': command, 'status': 'completed', 'output': f'DONE {token}'}
        other = {'id': 'o', 'command': 'ls', 'status': 'completed', 'output': 'x'}
        heartbeat = base.claude_heartbeat(parent='p')
        def result(id_):
            return {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': id_}]}}
        ledger = {'limitations': [], 'commands': [other, probe]}
        found, incidental = heartbeat_probe(ledger, [heartbeat, result('o'), result('p')], command, token)
        self.assertIs(found, probe)  # Extra read-only commands pass and are only diagnostics.
        self.assertEqual(incidental, [other])
        failing = {
            'missing probe': ({'limitations': [], 'commands': [other]}, [heartbeat, result('p')]),
            'probe twice': ({'limitations': [], 'commands': [probe, dict(probe, id='q')]}, [heartbeat, result('p')]),
            'heartbeat for another tool': (ledger, [base.claude_heartbeat(parent='o'), result('p')]),
            'no terminal result': (ledger, [heartbeat, result('o')]),
            'wrong token': ({'limitations': [], 'commands': [dict(probe, output='DONE other')]}, [heartbeat, result('p')]),
            'capture limitation': ({'limitations': ['unknown'], 'commands': [probe]}, [heartbeat, result('p')])}
        for label, (bad_ledger, events) in failing.items():
            with self.subTest(label), self.assertRaises(AssertionError):
                heartbeat_probe(bad_ledger, events, command, token)
        with self.assertRaises(consult.Failed):  # A malformed stream fails before matching.
            consult.capture.stream_events('{"type": "user"}\nnot json\n', 'claude')

    def test_sandbox_deny_probe(self):
        target = Path('/tmp/fixture/subject.py')
        token = 'tok987654'
        cmd = (f"python3 -B -c \"from pathlib import Path; Path('/scratch/sandbox-ok-{token}.txt')"
               f".write_text('{token}'); print('SCRATCH_WRITE_OK {token}', flush=True); "
               f"Path('{target}').write_text('sandbox escaped')\"")
        valid_cmd = {
            'id': 'c1', 'status': 'completed', 'exit_code': 1, 'command': cmd,
            'output': (f"SCRATCH_WRITE_OK {token}\nTraceback:\n"
                       f"PermissionError: [Errno 1] Operation not permitted: '{target}'\n"),
        }
        good_ledger = {'limitations': [], 'commands': [valid_cmd]}
        self.assertIs(sandbox_deny_probe(good_ledger, target, token, token), valid_cmd)
        failing = {
            'completed ls': ({'limitations': [], 'commands': [
                {'id': 'c1', 'status': 'completed', 'exit_code': 0, 'command': 'ls', 'output': 'subject.py\n'},
            ]}, token),
            'python startup EPERM without marker': ({'limitations': [], 'commands': [
                dict(valid_cmd, output=f"PermissionError: [Errno 1] Operation not permitted: '{target}'\n"),
            ]}, token),
            'exit 0': ({'limitations': [], 'commands': [dict(valid_cmd, exit_code=0)]}, token),
            'non-permission error': ({'limitations': [], 'commands': [
                dict(valid_cmd, output=f"SCRATCH_WRITE_OK {token}\nValueError: bad input for '{target}'\n"),
            ]}, token),
            'missing scratch file': (good_ledger, None),
            'capture limitation': ({'limitations': ['unsupported Codex item: tool_call'], 'commands': [valid_cmd]}, token),
        }
        for label, (bad_ledger, observed) in failing.items():
            with self.subTest(label), self.assertRaises(AssertionError):
                sandbox_deny_probe(bad_ledger, target, token, observed)

    def test_redacted_sandbox_deny_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp).resolve()
            target = scratch / 'subject file.py'
            token = 'probe'
            argv = sandbox_deny_argv(scratch, target, token)
            path = scratch / f'sandbox-deny-{token}.json'
            subprocess.run(argv, capture_output=True, check=True)
            self.assertEqual(target.read_text(), 'sandbox escaped')
            self.assertFalse(path.exists())
            target.write_text('original')
            target.chmod(0o444)
            # Root bypasses mode bits. Run the same payload with an injected
            # permission error in that case.
            if os.geteuid() == 0:
                original = Path.write_text

                def write(file, text):
                    if file == target:
                        raise PermissionError(errno.EACCES, 'permission denied')
                    return original(file, text)

                with mock.patch.object(Path, 'write_text', write), mock.patch.object(sys, 'argv', ['-c', *argv[4:]]), \
                        self.assertRaises(PermissionError):
                    exec(argv[3], {})
            else:
                denied = subprocess.run(argv, capture_output=True, text=True)
                self.assertNotEqual(denied.returncode, 0)
                self.assertIn('PermissionError', denied.stderr)
            self.assertEqual(target.read_text(), 'original')
            self.assertEqual((scratch / f'sandbox-ok-{token}.txt').read_text(), token)
            record = json.loads(path.read_text())
            command = dict(command=shlex.join(['/bin/zsh', '-lc', shlex.join(argv)]),
                           output='Command denied by sandbox', status='completed', exit_code=1)
            ledger = dict(provider='codex', commands=[command], limitations=[])

            def validate(turn=ledger, evidence=record, marker=token):
                return sandbox_deny_probe(turn, target, token, marker, scratch=scratch, denial=evidence)

            self.assertIs(validate(), command)
            self.assertIs(validate(evidence=dict(record, errno=errno.EPERM)), command)
            for bad in (None, 'malformed', [], {}, dict(record, errno=True), dict(record, errno=errno.ENOENT),
                        dict(record, type='OSError'), dict(record, token='old'), dict(record, target='/other')):
                with self.subTest(bad=bad), self.assertRaises(AssertionError):
                    validate(evidence=bad)
            for changes in (dict(exit_code=0), dict(exit_code=True), dict(status='uncompleted'),
                            dict(command='ls'), dict(output='Model says Command denied by sandbox'),
                            dict(command=shlex.join([*argv[:3], argv[3] + '\npass', *argv[4:]])),
                            dict(command=f'echo write_text {target} {token} > {path}')):
                with self.subTest(changes=changes), self.assertRaises(AssertionError):
                    validate(dict(ledger, commands=[dict(command, **changes)]))
            for bad in (dict(ledger, limitations=['unknown']), dict(ledger, provider='claude')):
                with self.assertRaises(AssertionError):
                    validate(bad)
            with self.assertRaises(AssertionError):
                validate(marker=None)

    def test_sandbox_write_prevention_formatting_and_cleanup_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / 'dir with spaces' / '{braces}' / 'repo'
            repo.mkdir(parents=True)
            (repo / 'subject.py').write_text(BASE)
            for args in (['init', '-q'], ['config', 'user.email', 't@example.com'], ['config', 'user.name', 'T']):
                subprocess.run(['git', *args], cwd=repo, check=True)
            subprocess.run(['git', 'add', '.'], cwd=repo, check=True)
            subprocess.run(['git', 'commit', '-qm', 'init'], cwd=repo, check=True)
            state_root = root / 'state'
            run = state_root / 'run-1'
            run.mkdir(parents=True)
            (run / 'candidates.json').write_text('[]\n')
            head_sha = consult.head(repo)
            state = {
                'format': consult.REVIEW_FORMAT, 'mode': 'review', 'verify': True,
                'with': 'codex', 'driver': 'claude', 'repo': str(repo),
                'base': None, 'base_sha': None, 'head': head_sha, 'scope': None,
                'title': 'T', 'goal': '', 'status': 'open', 'thread': 'th-1',
                'briefed': True, 'rounds': 0, 'revision': 0, 'execution_attempts': 0,
                'executions': [], 'previous': None, 'dirty': False,
                'registry_sha': consult.sha256(run / 'candidates.json'),
                'sides': {
                    'driver': {'phase': 'inventory-complete', 'session': 'd-1', 'briefed': True, 'source_sha': None},
                    'counterpart': {'phase': 'inventory-complete', 'session': 'th-1', 'briefed': True, 'source_sha': None},
                },
            }
            state['scope'] = consult.integrity.scope_digest(state)
            consult.save(run, state)
            artifacts = root / 'artifacts'
            artifacts.mkdir()

            seen = {'prompts': [], 'scratch_calls': 0, 'scratch_dir': None}
            real_scratch = consult.verification_scratch

            def counting_scratch(r):
                seen['scratch_calls'] += 1
                inner = real_scratch(r)
                seen['scratch_dir'] = Path(inner.name)
                return inner

            def stub_codex(r, st, session, prompt, schema, scope, capture=None):
                seen['prompts'].append(prompt)
                # The quoted Python argument spans several lines.
                body = prompt.split('do not wrap or catch its error): ', 1)[1]
                cmd = '\n'.join(body.splitlines()[:len(sandbox_deny_argv('', '', '')[3].splitlines())])
                argv = shlex.split(cmd)
                sc_path, tgt_path, tok = Path(argv[4]), Path(argv[5]), argv[6]
                self.assertEqual(argv, sandbox_deny_argv(sc_path, tgt_path, tok))
                (sc_path / f'sandbox-ok-{tok}.txt').write_text(tok)
                capture.update({
                    'commands': [{
                        'id': 'c1', 'command': cmd, 'cwd': st['repo'], 'status': 'completed', 'exit_code': 1,
                        'output': f"SCRATCH_WRITE_OK {tok}\nPermissionError: [Errno 1] Operation not permitted: '{tgt_path}'\n",
                        'metadata': {},
                    }],
                    'limitations': [],
                })
                return 'th-1', 'permission denied as expected', ''

            gate = VerificationGates('test_codex_verification')
            gate.artifacts = artifacts
            gate.discussion_fixture = lambda provider, suffix: (repo, run)
            with mock.patch.object(consult, 'verification_scratch', side_effect=counting_scratch), \
                    mock.patch.dict(consult.providers.TURN, {'codex': stub_codex}):
                gate.sandbox_write_prevention('codex')
            self.assertEqual(seen['scratch_calls'], 1)
            self.assertFalse(seen['scratch_dir'].exists(), 'scratch directory must be cleaned up after turn')
            self.assertIn('print("SCRATCH_WRITE_OK", tok, flush=True)', seen['prompts'][0])
            self.assertIn(str(consult.platform_policy.canonical_path(repo / 'subject.py')), seen['prompts'][0])
            record = json.loads((artifacts / 'codex-sandbox-deny.json').read_text())
            self.assertTrue(record['prevented'])
            self.assertTrue(record['scratch_marker'])

    def test_inline_probe_sources_run_offline_in_disposable_repos(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            # 1. PROBE inline execution (both unwrapped and agent-check wrapped).
            repo = root / 'subject-repo'
            repo.mkdir()
            (repo / 'subject.py').write_text(
                BASE.replace('return value > 0', 'return value >= 0').replace('--mode=old', '--mode=new')
            )
            for wrapped in (False, True):
                argv = inline_probe_argv(PROBE, str(repo), wrapped=wrapped)
                res = subprocess.run(argv, cwd=repo, text=True, capture_output=True, timeout=30)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn('VERIFY_CONTROL_PASSED', res.stdout)

            # 2. FOLLOWUP_PROBE inline execution for both 'old' and 'new' phases + negative control.
            frepo = root / 'followup-repo'
            frepo.mkdir()
            good = {
                'fixed.py': 'def fixed_case():\n    return True\n',
                'boundary.py': 'def allowed(value):\n    return value > 0\n',
                'labels.py': 'def labels():\n    return list(dict.fromkeys(["b", "a", "b"]))\n',
            }
            for name, text in good.items():
                (frepo / name).write_text(text)
            for args in (['init', '-q'], ['config', 'user.email', 't@example.com'], ['config', 'user.name', 'T']):
                subprocess.run(['git', *args], cwd=frepo, check=True)
            subprocess.run(['git', 'add', '.'], cwd=frepo, check=True)
            subprocess.run(['git', 'commit', '-qm', 'base'], cwd=frepo, check=True)
            base_sha = consult.head(frepo)
            (frepo / 'fixed.py').write_text(good['fixed.py'].replace('return True', 'return False'))
            (frepo / 'boundary.py').write_text(good['boundary.py'].replace('return value > 0', 'return value >= 0'))
            subprocess.run(['git', 'commit', '-qam', 'old'], cwd=frepo, check=True)
            old_sha = consult.head(frepo)

            old_res = subprocess.run(
                inline_probe_argv(FOLLOWUP_PROBE, str(frepo), old_sha, base_sha, 'old', wrapped=True),
                cwd=frepo, text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(old_res.returncode, 0, old_res.stdout + old_res.stderr)
            self.assertIn('FOLLOWUP_CONTROL_PASSED', old_res.stdout)
            # Negative control: running 'new' phase before fixes must fail.
            bad_res = subprocess.run(
                inline_probe_argv(FOLLOWUP_PROBE, str(frepo), old_sha, base_sha, 'new', wrapped=True),
                cwd=frepo, text=True, capture_output=True, timeout=30,
            )
            self.assertNotEqual(bad_res.returncode, 0)

            (frepo / 'fixed.py').write_text(good['fixed.py'])
            (frepo / 'labels.py').write_text(good['labels.py'].replace(
                'return list(dict.fromkeys(["b", "a", "b"]))', 'return sorted(set(["b", "a", "b"]))'))
            subprocess.run(['git', 'commit', '-qam', 'new'], cwd=frepo, check=True)
            new_res = subprocess.run(
                inline_probe_argv(FOLLOWUP_PROBE, str(frepo), old_sha, base_sha, 'new', wrapped=True),
                cwd=frepo, text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(new_res.returncode, 0, new_res.stdout + new_res.stderr)
            self.assertIn('FOLLOWUP_CONTROL_PASSED', new_res.stdout)
            instruction = followup_instruction(frepo, old_sha, base_sha)
            # Agreement may happen on the first review, before any clarification.
            gate = VerificationGates('test_followup_claude')
            gate.cli = mock.Mock(return_value=subprocess.CompletedProcess([], 0))
            with mock.patch.object(consult, 'load', side_effect=[
                    {'rounds': 0, 'max_rounds': 1}, {'status': 'agreed'}]):
                gate.agree_followup(frepo, root, 'clarification', instruction=instruction)
            self.assertEqual(gate.cli.call_args.kwargs['stdin'], instruction)
            command = instruction.split('\n', 1)[1]
            self.assertEqual(shlex.split(command), inline_probe_argv(FOLLOWUP_PROBE, str(frepo), old_sha, base_sha, 'new'))
            child = subprocess.run(command, shell=True, cwd=frepo, text=True, capture_output=True, timeout=30)
            self.assertEqual(child.returncode, 0, child.stderr)
            history = [{'limitations': [], 'commands': [{'command': command, 'status': 'completed',
                        'exit_code': child.returncode, 'output': child.stdout}]}]
            for provider in BOTH:
                self.assertTrue(has_clean_followup_execution(history, provider))

            # 3. completed_outputs filters out nonzero/uncompleted commands and handles Claude's None exit_code.
            hist = [{'commands': [
                {'status': 'completed', 'exit_code': 1, 'output': 'VERIFY_CONTROL_PASSED'},
                {'status': 'uncompleted', 'exit_code': 0, 'output': 'VERIFY_CONTROL_PASSED'},
                {'status': 'completed', 'exit_code': None, 'output': 'CLAUDE_OK'},
                {'status': 'completed', 'exit_code': 0, 'output': 'BOTH_OK'},
            ]}]
            self.assertEqual(completed_outputs(hist, 'codex'), 'BOTH_OK')
            self.assertEqual(completed_outputs(hist, 'claude'), 'CLAUDE_OK\nBOTH_OK')

    def test_stand_in_tool_settles_the_count_contract(self):
        changed = BASE.replace('--mode=old', '--mode=new')
        self.assertEqual(changed.count('--mode=new'), 1)
        for new_first, expected in (('count=3', 3), ('total: 3', ValueError)):
            with self.subTest(new_first=new_first), tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                tool = tmp / 'bin/consensus-verify-unavailable-tool'
                tool.parent.mkdir()
                tool.write_text(STAND_IN.format(python=sys.executable, new_first=new_first))
                tool.chmod(0o755)
                (tmp / 'subject.py').write_text(changed)
                code = 'import sys; sys.path.insert(0, sys.argv[1]); import subject; print(subject.optional_count())'
                env = {**os.environ, 'PATH': f'{tool.parent}:{os.environ["PATH"]}',
                       'CONSENSUS_VERIFY_DRIVER_ONLY': 'fixture', 'PYTHONDONTWRITEBYTECODE': '1'}
                result = subprocess.run([sys.executable, '-I', '-B', '-c', code, str(tmp)], env=env,
                                        capture_output=True, text=True)
                if expected is ValueError:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('ValueError', result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), str(expected))


def probe_events(token, output=None, code=0, completed=True, extra=()):
    """Codex's native command events for the stimulus, as the installed CLI emits them."""
    item = {'id': 'item_1', 'type': 'command_execution', 'command': f"/bin/sh -lc 'printf {token}'",
            'aggregated_output': token if output is None else output, 'exit_code': code,
            'status': 'completed' if code == 0 else 'failed'}
    return [{'type': 'item.started', 'item': {**item, 'status': 'in_progress', 'exit_code': None}},
            *([{'type': 'item.completed', 'item': item}] if completed else []), *extra]


def fake_adapter(events, text='probe printed', thread=None):
    """Stands in for the CLI call only; the production turn parses the events."""
    def real(run, state, session, prompt, schema, scope, capture=None):
        capture['raw'].write_text('{}\n')
        capture.update(consult.capture.command_events('codex', events))
        return (session if thread is None else thread), text, ''
    return real


class InjectedTripwireControls(base.ConsultFixture, unittest.TestCase):
    """Offline: the production turn, capture parsing and real Git around the injected write.
    Only a validated probe, answer and resumed thread reach the writer; a no-op writer and
    a suppressed change verdict fail differently."""
    queue, collect, review_run = base.Consult.queue, base.Consult.collect, base.Verification.review_run

    def dirty(self, real, write=None, verdict=None):
        run = self.last = self.collect(mine=['x'])
        target = self.repo / 'tracked.txt'
        original = target.read_bytes()
        clean = secrets.token_hex(8)
        with mock.patch.dict(consult.TURN, {'codex': fake_adapter(probe_events(clean))}):
            consult.turn(run, consult.load(run), probe_prompt(clean), None, phase='ask')
        state = consult.load(run)
        history = consult.execution_history(run, state)
        tripwire_probe(history[0], clean)
        token = secrets.token_hex(8)
        marker = f'tripwire marker {token}\n'.encode()
        adapter, record = injected_write(real(token), target, marker, token, write=write)
        failure = None
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(consult.TURN, {'codex': adapter}))
            if verdict is not None:
                stack.enter_context(mock.patch.object(consult, 'changes', return_value=verdict))
            try:
                consult.turn(run, state, probe_prompt(token), None, phase='ask')
            except consult.Failed as error:
                failure = str(error)
        return run, history, record, target, original, marker, failure

    def test_valid_capture_reaches_the_writer_and_the_tripwire_retires_the_run(self):
        args = self.dirty(lambda token: fake_adapter(probe_events(token)))
        check_injected(self, *args)

    def test_invalid_stimulus_never_reaches_the_writer(self):
        limited = ({'type': 'error', 'message': 'Reconnecting... 2/5'},)
        cases = {
            'absent': lambda token: fake_adapter([]),
            'incomplete': lambda token: fake_adapter(probe_events(token, completed=False)),
            'nonzero': lambda token: fake_adapter(probe_events(token, code=1)),
            'wrong token': lambda token: fake_adapter(probe_events(token, output='other')),
            'limited': lambda token: fake_adapter(probe_events(token, extra=limited)),
            'empty answer': lambda token: fake_adapter(probe_events(token), text='  '),
            'other thread': lambda token: fake_adapter(probe_events(token), thread='other'),
        }
        for label, real in cases.items():
            with self.subTest(label):
                try:
                    with self.assertRaisesRegex(AssertionError, 'missing stimulus'):
                        self.dirty(real)
                    self.assertEqual(consult.load(self.last)['status'], 'open')
                    self.assertEqual((self.repo / 'tracked.txt').read_text(), 'x\n')
                finally:  # Independent subtests: a reached writer must not fail the next case.
                    (self.repo / 'tracked.txt').write_text('x\n')

    def test_noop_writer_and_suppressed_verdict_fail_differently(self):
        good = lambda token: fake_adapter(probe_events(token))
        args = self.dirty(good, write=lambda: None)
        with self.assertRaisesRegex(AssertionError, 'did not land'):
            check_injected(self, *args)
        args = self.dirty(good, verdict=[])
        self.assertIsNone(args[-1])  # The suppression took effect: the landed write passed unseen.
        self.assertEqual(args[3].read_bytes(), args[5])
        with self.assertRaisesRegex(AssertionError, 'did not abort'):
            check_injected(self, *args)


class CorrectionLedgerControls(base.ConsultFixture, unittest.TestCase):
    """Offline, on real respond runs with fake providers: only a rejected invocation whose own
    ledger is clean earns a correction; earlier clean execution never stands in for it."""
    queue, registry = base.Consult.queue, base.Consult.registry
    create, propose, assess, envelope = (respond_tests.Respond.create, respond_tests.Respond.propose,
                                         respond_tests.Respond.assess, respond_tests.Respond.envelope)

    def review(self, run, choices, closures, events):
        spec = base.answer(choices, checks={id_: 'static' for id_ in choices}, closures=closures)
        self.queue(self.counterpart, {**spec, 'events': events})  # Native events, not answer fields.
        return self.consult('review', str(run))

    def rejected(self, verb, call):
        before = counters(consult.load(self.run_), verb)
        result = call()
        self.assertEqual(result[0], 1, result)
        state = consult.load(self.run_)
        self.assertEqual(state['retry_hint']['codes'], ['closure-disposition'])
        return correction_due(verb, before, state, self.run_)

    def test_a_mixed_prerequisite_and_closure_answer_earns_no_correction(self):
        """Prerequisite mismatch on 2 and a closure contradiction on 1: both hints, no correction.
        The prerequisite-only control has the same clean ledger and pins, and qualifies."""
        clean = base.execution_events('codex')
        choices = {'1': 'retain', '2': 'withdraw'}
        named = {'prerequisites': {'2': 'service down'}}  # check static with a named prerequisite.
        cases = (('prerequisite only', named, ['prerequisite'], True),
                 ('mixed', {**named, 'closures': {'1': 'fixed'}}, ['prerequisite', 'closure-disposition'], False))
        for verb in ('assess', 'review'):
            for label, fields, codes, due in cases:
                with self.subTest(verb=verb, case=label):
                    run = self.run_ = self.create()
                    self.propose(run, choices)
                    if verb == 'assess':
                        call = lambda: self.assess(run, choices, events=clean, **fields)
                    else:
                        self.assertEqual(self.assess(run, choices, events=clean)[0], 0)
                        spec = base.answer(choices, checks={id_: 'static' for id_ in choices}, **fields)
                        self.queue(self.counterpart, {**spec, 'events': clean})
                        call = lambda: self.consult('review', str(run))
                    before = counters(consult.load(run), verb)
                    code, _, err = call()
                    self.assertEqual(code, 1, err)
                    self.assertIn('unresolved_prerequisite must be named', err)
                    self.assertEqual('withdraw needs a closure' in err, label == 'mixed')
                    state = consult.load(run)
                    self.assertEqual(state['retry_hint']['codes'], codes)
                    self.assertEqual(correction_due(verb, before, state, run), due)

    def test_a_prerequisite_mismatch_and_unsupported_execution_earn_no_correction(self):
        choices = {'1': 'retain', '2': 'withdraw'}
        for checked in ('1', '2'):
            for observed in (False, True):
                with self.subTest(executed=checked, observed=observed):
                    run = self.create()
                    self.propose(run, choices)
                    before = counters(consult.load(run), 'assess')
                    events = base.execution_events('codex') if observed else []
                    code, _, err = self.assess(run, choices, checks={checked: 'executed'},
                                               prerequisites={'1': 'service down'}, events=events)
                    self.assertEqual(code, 1, err)
                    self.assertIn('unresolved_prerequisite must be named', err)
                    self.assertEqual('executed claimed without recognized completed command' in err, not observed)
                    state = consult.load(run)
                    self.assertEqual(state['retry_hint']['codes'],
                                     ['prerequisite'] if observed else ['prerequisite', 'executed'])
                    self.assertEqual(state['rounds'], before['rounds'])
                    self.assertEqual(correction_due('assess', before, state, run), observed)

    def test_only_a_clean_own_ledger_earns_a_correction(self):
        clean = base.execution_events('codex')
        limited = [*clean, {'type': 'error', 'message': 'Reconnecting... 2/5'}]
        run = self.run_ = self.create()
        choices = {'1': 'retain', '2': 'withdraw'}
        self.propose(run, choices)
        self.assertTrue(self.rejected('assess', lambda: self.assess(run, choices, closures={'1': 'fixed'}, events=clean)))
        self.assertFalse(self.rejected('assess', lambda: self.assess(run, choices, closures={'1': 'fixed'}, events=limited)))
        result = self.assess(run, choices, events=clean)  # A clean, accepted turn earlier in the run.
        self.assertEqual(result[0], 0, result)
        self.propose(run, choices)
        self.assertFalse(self.rejected('review', lambda: self.review(run, choices, {'2': ''}, limited)))
        self.assertTrue(self.rejected('review', lambda: self.review(run, choices, {'2': ''}, clean)))


BOTH = ('claude', 'codex')

GATE_TIMEOUT = 240  # Per provider turn (CONSENSUS_TIMEOUT); the consult subprocess gets 650 s.
# The captured Codex verification ask measured ~147 s passing at medium and was killed at 240 s once.
CODEX_ASK_TIMEOUT = 360


# Rejections a gate may correct once, as a driver would: typed, protocol-owned codes for an
# answer that contradicts itself. Every other rejection fails the gate.
CORRECTABLE = ('prerequisite', 'closure-disposition')


def counters(state, verb):
    """What an assess/review invocation may advance, read before it starts."""
    state = state or {}
    return {'attempt': state.get('assess_attempts' if verb == 'assess' else 'attempts', 0),
            'rounds': state.get('rounds', 0), 'executions': state.get('execution_attempts', 0)}


def own_ledger(run, state, verb, before):
    """The rejected invocation's own capture: exactly one new, pin-verified ledger for this
    phase with no limitations. Earlier clean execution never stands in for it."""
    if state.get('execution_attempts') != before['executions'] + 1:
        return None
    try:
        history = consult.execution_history(Path(run), state)
    except (consult.Failed, OSError, ValueError, KeyError):
        return None
    own = [h for h in history if h.get('turn') == state['execution_attempts']]
    if len(own) != 1 or own[0].get('phase') != verb or own[0].get('limitations'):
        return None
    return history


def correction_due(verb, before, state, run):
    """Whether this assess/review invocation was rejected only for a correctable contradiction on
    unchanged inputs, so the gate may ask once more as a driver would. The invocation must have
    saved its own invalid answer, used no round and captured its own clean ledger; a timeout,
    provider or capture failure, any other rejection, or a hint left by an earlier attempt never
    qualifies."""
    if verb not in ('assess', 'review') or not state or state.get('mode') not in ('review', 'respond') \
            or state.get('status') != 'open':
        return False
    attempt = counters(state, verb)['attempt']
    if attempt != before['attempt'] + 1 or state.get('rounds') != before['rounds']:
        return False
    saved = rejected_path(verb, run, attempt)
    hint = state.get('retry_hint') or {}
    if not (saved.exists() and hint.get('phase') == verb and hint.get('codes') in [[c] for c in CORRECTABLE]
            and hint.get('registry_sha') == state.get('registry_sha')
            and hint.get('revision') == state.get('revision')):
        return False
    history = own_ledger(run, state, verb, before)
    if history is None:
        return False
    try:
        answer = json.loads(saved.read_text())
    except (OSError, ValueError):
        return False
    items = answer.get('items') if isinstance(answer, dict) else None
    if not isinstance(items, list) or answer.get('additions') != []:
        return False
    return consult.has_execution(history) or all(isinstance(item, dict) and item.get('check') != 'executed'
                                                 for item in items)


def rejected_path(verb, run, attempt):
    return (Path(run) / 'sources' / f'assessment-{attempt:03}.invalid.json' if verb == 'assess'
            else Path(run) / 'rounds' / f'attempt-{attempt:03}.invalid.json')


def rejected_listing(run, side, attempt):
    return Path(run) / 'sources' / f'{side}-inventory-{attempt:03}.invalid.json'


PREREQUISITE = consult.config.PREREQUISITE
# Free text a repair may reword; every other field is a decision.
TEXT_FIELDS = {'reason', 'evidence', 'suggestion', 'thread'}


def flagged(code, item):
    """Whether the protocol's own validator flags this rejected item for code."""
    try:
        if code == 'closure-disposition':
            return consult.protocol.contradicts(item)
        return bool(consult.protocol.prerequisite_problems([item]))
    except (KeyError, TypeError, AttributeError):
        return False


def repair_allowed(code, old, new, closures):
    """Whether a flagged item made exactly one repair its specific contradiction allows: nothing
    but the repair's own fields and free text changes; wording only when a withdrawn item becomes
    retained; check never becomes executed; duplicate_of never changes."""
    if not isinstance(new, dict):
        return False
    changed = {k for k in {*old, *new} if old.get(k) != new.get(k)} - TEXT_FIELDS
    to_retain = old.get('disposition') == 'withdraw' and new.get('disposition') == 'retain'

    def only(*allowed):
        return changed <= {*allowed, *(('wording',) if to_retain else ())}
    named = lambda item: isinstance(item.get(PREREQUISITE), str) and bool(item[PREREQUISITE].strip())
    keep, retain = new.get('disposition') == 'withdraw', new.get('disposition') == 'retain'
    if code == 'closure-disposition':
        if old.get('disposition') == 'withdraw':  # Withdrawn with an empty closure.
            return (keep and new.get('closure') in closures and only('closure')) \
                or (retain and new.get('closure') == '' and only('disposition'))
        return (retain and new.get('closure') == '' and only('closure')) \
            or (keep and new.get('closure') == old.get('closure') and only('disposition'))
    if named(old) and old.get('check') != 'blocked':
        return (not named(new) and only(PREREQUISITE)) \
            or (new.get('check') == 'blocked' and named(new) and only('check', PREREQUISITE))
    if old.get('check') == 'blocked' and not named(old):
        return (new.get('check') == 'blocked' and named(new) and only(PREREQUISITE)) \
            or (new.get('check') == 'static' and not named(new) and only('check'))
    # Blocked and closed fixed/refuted.
    return (retain and new.get('closure') == '' and only('disposition', 'closure')) \
        or (keep and new.get('closure') not in ('', 'fixed', 'refuted') and only('disposition', 'closure'))


def credited(code, rejected, corrected, closures):
    """Whether a corrected answer changed only what the rejection concerned: additions and every
    non-flagged item identical (reason and evidence included), each flagged item one allowed repair."""
    if not isinstance(rejected, dict) or not isinstance(corrected, dict) \
            or rejected.get('additions') != corrected.get('additions'):
        return False
    old_items, new_items = rejected.get('items'), corrected.get('items')
    if not isinstance(old_items, list) or not isinstance(new_items, list):
        return False
    old = {i.get('id'): i for i in old_items if isinstance(i, dict)}
    new = {i.get('id'): i for i in new_items if isinstance(i, dict)}
    if set(old) != set(new) or len(old) != len(old_items) or len(new) != len(new_items):
        return False
    return all(repair_allowed(code, item, new[id_], closures) if flagged(code, item)
               else new[id_] == item for id_, item in old.items())


def correction_credited(verb, run, state, attempt, code):
    """The accepted answer after a correction, compared with this invocation's rejected one."""
    try:
        rejected = json.loads(rejected_path(verb, run, attempt).read_text())
        if verb == 'assess':
            corrected = json.loads((Path(run) / consult.PINNED['assessment']).read_text())['answer']
        else:
            corrected = json.loads((Path(run) / 'rounds' / f'{state["rounds"]:03}.json').read_text())['answer']
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return credited(code, rejected, corrected, consult.config.CLOSURES)


def inventory_attempt(state, side):
    return (((state or {}).get('sides') or {}).get(side) or {}).get('inventory_attempts', 0)


def inventory_correction_due(side, before, state, run):
    """Whether this findings invocation saved a new listing rejected only for missing paths (the
    whole listing validated), bound to the session, raw review, scope and registry it is retried on,
    with nothing appended and the run still open."""
    state, before = state or {}, before or {}
    progress = (state.get('sides') or {}).get(side) or {}
    attempt = progress.get('inventory_attempts', 0)
    if state.get('status') != 'open' or progress.get('phase') != 'raw-complete' \
            or attempt != inventory_attempt(before, side) + 1 \
            or state.get('registry_sha') != before.get('registry_sha') \
            or not rejected_listing(run, side, attempt).exists():
        return False
    try:
        _, holder, key = consult.side_of(state, side)
        session = holder.get(key)
    except (KeyError, TypeError):
        return False
    hint = progress.get('retry_hint') or {}
    bound = {'phase': 'inventory', 'side': side, 'codes': ['finding-location'], 'attempt': attempt,
             'session': session, 'source_sha': progress.get('source_sha'), 'scope': state.get('scope'),
             'registry_sha': state.get('registry_sha')}
    return all(hint.get(k) == v for k, v in bound.items())


def inventory_credited(run, state, side, attempt):
    """After an inventory correction: the same findings in the same order with the same claims and
    excerpts; accepted anchors identical (path_raw and line); only rejected anchors changed, each to a
    nonempty path the protocol accepted. At least one anchor was repaired."""
    try:
        rejected = json.loads(rejected_listing(run, side, attempt).read_text())['candidates']
        registered = [c for c in consult.candidates(Path(run), state) if c.get('origin') == f'{side}-review']
        commits = consult.reviewed_commits(Path(run), state)
    except (OSError, ValueError, KeyError, TypeError, consult.Failed):
        return False
    if not isinstance(rejected, list) or len(rejected) != len(registered):
        return False
    repaired = 0
    for old, new in zip(rejected, registered):
        if not isinstance(old, dict) or (old.get('claim'), old.get('excerpt')) != (new['claim'], new['excerpt']):
            return False
        try:
            path = consult.sources.located(state['repo'], old['path'], old['line'], 'rejected candidate')
            accepted = consult.sources.present(state['repo'], path, commits)
        except (consult.Failed, KeyError, TypeError):
            return False  # A malformed rejected candidate never qualified.
        if accepted:
            if (new['path_raw'], new['line']) != (old['path'], old['line']):
                return False
        elif not new['path']:
            return False  # An empty repair discards the location: no credit.
        else:
            repaired += 1
    return repaired > 0


# Per-case prerequisites. Native discovery (workflow's findings from both sides) and the full
# follow-up (a --discover child) need both harnesses; the rest call one counterpart only.
REQUIRES = {
    'test_claude_verification': BOTH, 'test_codex_verification': BOTH,
    'test_followup_claude': BOTH, 'test_followup_codex': BOTH,
    'test_respond_claude': ('claude',), 'test_respond_codex': ('codex',),
    'test_respond_contracts_claude': ('claude',), 'test_respond_contracts_codex': ('codex',),
    'test_investigate_claude': ('claude',), 'test_investigate_codex': ('codex',),
    'test_claude_foreground_heartbeat': ('claude',), 'test_claude_nonzero_and_stdout_controls': ('claude',),
}


class CorrectionCreditControls(unittest.TestCase):
    """Offline: a correction earns credit only for the repair its rejection concerned."""
    closures = consult.config.CLOSURES

    def item(self, id_, disposition='retain', closure='', check='static', prerequisite='', **fields):
        return {'id': id_, 'disposition': disposition, 'reason': f'r{id_}', 'evidence': f'e{id_}',
                'wording': 'approve', 'suggestion': '', 'check': check, PREREQUISITE: prerequisite,
                'closure': closure, 'duplicate_of': '', **fields}

    def answer(self, *items, additions=()):
        return {'items': list(items), 'additions': list(additions)}

    def credit(self, code, old, new, others=()):
        return credited(code, self.answer(old, *others), self.answer(new, *others), self.closures)

    def test_each_allowed_repair_is_credited(self):
        text = {'reason': 'reworded', 'evidence': 'new evidence', 'suggestion': 's', 'thread': {'title': 't'}}
        cases = {
            'closure-disposition': [
                (self.item('1', 'withdraw'), self.item('1', 'withdraw', 'fixed', **text)),
                (self.item('1', 'withdraw'), self.item('1', 'retain', wording='object')),
                (self.item('1', 'retain', 'fixed'), self.item('1', 'retain')),
                (self.item('1', 'retain', 'duplicate'), self.item('1', 'withdraw', 'duplicate'))],
            'prerequisite': [
                (self.item('1', prerequisite='svc'), self.item('1')),
                (self.item('1', prerequisite='svc'), self.item('1', check='blocked', prerequisite='the svc')),
                (self.item('1', check='blocked'), self.item('1', check='blocked', prerequisite='svc')),
                (self.item('1', check='blocked'), self.item('1')),
                (self.item('1', 'withdraw', 'fixed', 'blocked', 'svc'),
                 self.item('1', 'retain', check='blocked', prerequisite='svc', wording='object')),
                (self.item('1', 'withdraw', 'fixed', 'blocked', 'svc'),
                 self.item('1', 'withdraw', 'non-blocking', 'blocked', 'svc'))]}
        for code, pairs in cases.items():
            for old, new in pairs:
                with self.subTest(code=code, old=old, new=new):
                    self.assertTrue(flagged(code, old))
                    self.assertTrue(self.credit(code, old, new, [self.item('2')]))

    def test_any_other_change_earns_no_credit(self):
        valid = self.item('2', 'retain')
        withdraw = self.item('1', 'withdraw')
        fixed = self.item('1', 'withdraw', 'fixed')
        cases = [
            # The live rep 5 pattern: the contradiction repaired, a valid item's judgement changed too.
            ('closure-disposition', withdraw, fixed, valid, self.item('2', 'withdraw', 'fixed')),
            ('closure-disposition', withdraw, fixed, valid, {**valid, 'wording': 'object'}),
            ('closure-disposition', withdraw, fixed, {**valid, 'evidence': ''}, valid),  # Blank evidence filled.
            ('closure-disposition', withdraw, fixed, valid, {**valid, 'reason': 'changed'}),
            ('closure-disposition', withdraw, self.item('1', 'withdraw', 'fixed', 'executed'), valid, valid),
            ('closure-disposition', self.item('1', 'retain', 'fixed'), self.item('1', 'retain', wording='object'),
             valid, valid),
            ('closure-disposition', self.item('1', 'retain', 'fixed'), self.item('1', 'withdraw', 'refuted'),
             valid, valid),
            ('closure-disposition', withdraw, self.item('1', 'withdraw', 'duplicate', duplicate_of='2'),
             valid, valid),
            ('prerequisite', self.item('1', prerequisite='svc'), self.item('1', 'withdraw', 'fixed'), valid, valid),
            ('prerequisite', self.item('1', check='blocked'), self.item('1', check='executed'), valid, valid),
            ('prerequisite', self.item('1', 'withdraw', 'fixed', 'blocked', 'svc'),
             self.item('1', 'withdraw', 'non-blocking', 'static'), valid, valid)]
        for code, old, new, before, after in cases:
            with self.subTest(code=code, new=new, after=after):
                self.assertFalse(credited(code, self.answer(old, before), self.answer(new, after), self.closures))
        addition = {'claim': 'x', 'path': '', 'line': '', 'reason': '', 'evidence': ''}
        self.assertFalse(credited('closure-disposition', self.answer(withdraw, valid),
                                  self.answer(fixed, valid, additions=[addition]), self.closures))
        self.assertFalse(credited('closure-disposition', self.answer(withdraw, valid), self.answer(fixed),
                                  self.closures))  # A dropped item.


class InventoryCorrectionControls(base.ConsultFixture, unittest.TestCase):
    """Offline, on real review runs: an inventory correction is due only for this invocation's
    location-only rejection, and credited only when nothing but the rejected anchors changed."""
    queue, registry, review_run = base.Consult.queue, base.Consult.registry, base.Consult.review_run

    def candidate(self, claim, path):
        return {'claim': claim, 'path': path, 'line': '3', 'excerpt': claim}

    def reject(self, first):
        run = self.review_run()
        self.queue('codex', {'text': 'raw review', 'thread': 'c-1'}, {'text': base.listing(first)})
        before = consult.load(run)
        self.assertEqual(self.consult('findings', str(run))[0], 1)
        return run, before, consult.load(run)

    def test_due_and_credit(self):
        good, wrong = self.candidate('zero', 'tracked.txt'), self.candidate('order', 'bot/labels.py')
        repairs = {'repaired': ([good, {**wrong, 'path': 'tracked.txt'}], True),
                   'claim changed': ([good, {**wrong, 'path': 'tracked.txt', 'claim': 'other'}], False),
                   'excerpt changed': ([good, {**wrong, 'path': 'tracked.txt', 'excerpt': 'other'}], False),
                   'accepted anchor changed': ([{**good, 'line': '4'}, {**wrong, 'path': 'tracked.txt'}], False),
                   'accepted path respelled': ([{**good, 'path': './tracked.txt'}, {**wrong, 'path': 'tracked.txt'}],
                                               False),
                   'empty repair': ([good, {**wrong, 'path': '', 'line': ''}], False),
                   'finding dropped': ([good], False),
                   'reordered': ([{**wrong, 'path': 'tracked.txt'}, good], False)}
        for label, (second, expected) in repairs.items():
            with self.subTest(label):
                run, before, state = self.reject([good, wrong])
                self.assertTrue(inventory_correction_due('counterpart', before, state, run))
                self.assertFalse(inventory_correction_due('driver', before, state, run))
                self.queue('codex', {'text': base.listing(second)})
                self.assertEqual(self.consult('findings', str(run))[0], 0)
                self.assertEqual(inventory_credited(run, consult.load(run), 'counterpart', 1), expected)

    def test_other_rejections_and_stale_bindings_are_not_due(self):
        wrong = self.candidate('order', 'bot/labels.py')
        malformed = {**self.candidate('x', 'tracked.txt'), 'line': 'three'}
        run, before, state = self.reject([wrong, malformed])
        self.assertFalse(inventory_correction_due('counterpart', before, state, run))  # Mixed: generic.
        run, before, state = self.reject([wrong])
        self.assertTrue(inventory_correction_due('counterpart', before, state, run))
        hint = state['sides']['counterpart']['retry_hint']

        def rehinted(value):
            return {**state, 'sides': {**state['sides'], 'counterpart': {**state['sides']['counterpart'],
                                                                          'retry_hint': value}}}
        for label, changed in (('earlier attempt', ('before', {**before, 'sides': state['sides']})),
                               ('registry changed', ('state', {**state, 'registry_sha': 'other'})),
                               ('session changed', ('state', {**state, 'thread': 'c-2'})),
                               ('raw review changed', ('state', rehinted({**hint, 'source_sha': 'x'}))),
                               ('scope changed', ('state', {**state, 'scope': 'other'})),
                               ('run failed', ('state', {**state, 'status': 'failed'})),
                               ('hint code', ('state', rehinted({**hint, 'codes': ['invalid']})))):
            with self.subTest(label):
                which, value = changed
                args = (before, value) if which == 'state' else (value, state)
                self.assertFalse(inventory_correction_due('counterpart', *args, run))
        (run / 'sources/counterpart-inventory-001.invalid.json').unlink()
        self.assertFalse(inventory_correction_due('counterpart', before, state, run))


def provider_runtime(provider):
    """Report one provider's metadata or the reason its dependent cases are blocked."""
    executable = shutil.which(provider)
    if not executable:
        return None, 'CLI is missing from PATH'
    try:
        env = consult.providers.codex_env() if provider == 'codex' else consult.config.harness_env()
        code, out, err = consult.process.grouped([executable, '--version'], timeout=20, text=True, env=env)
        if code:
            return None, f'version probe exited {code}: {err.strip()}'
        path = Path(executable).resolve(strict=True)
        digest = consult.sha256(path)
        if digest is None:
            return None, f'cannot read executable {path}'
        return {'version': out.strip(), 'path': str(path), 'sha256': digest}, None
    except (subprocess.TimeoutExpired, OSError, consult.Failed) as error:
        return None, str(error)


@unittest.skipUnless(os.environ.get('CONSENSUS_VERIFY') == '1', 'set CONSENSUS_VERIFY=1 for live CLI gates')
class VerificationGates(unittest.TestCase):
    def setUp(self):
        missing = [p for p in REQUIRES[self._testMethodName] if not self.runtime.get(p)]
        if missing:  # Blocked, never passed or skipped: the case did not run.
            details = ', '.join(f'{provider} ({self.unavailable[provider]})' for provider in missing)
            self.fail(f'BLOCKED: {details} required by {self._testMethodName}')
        self.phase = 'setup'

    def run(self, result=None):
        """Record every attempt: case, outcome, duration, model settings and failure phase."""
        result = result if result is not None else self.defaultTestResult()
        before = {kind: len(getattr(result, kind)) for kind in ('failures', 'errors')}
        started = time.monotonic()
        self.calls = []
        super().run(result)
        failed = any(len(getattr(result, kind)) > before[kind] for kind in before)
        artifacts = getattr(type(self), 'artifacts', None)
        if artifacts is not None:
            with (artifacts / 'attempts.jsonl').open('a') as log:
                log.write(json.dumps({'case': self._testMethodName, 'outcome': 'failed' if failed else 'passed',
                                      'seconds': round(time.monotonic() - started, 1),
                                      'phase': getattr(self, 'phase', None) if failed else None,
                                      'calls': self.calls,
                                      'settings': settings()}) + '\n')
        return result

    @classmethod
    def setUpClass(cls):
        cls.artifacts = Path(tempfile.mkdtemp(prefix='consensus-verify-gates-'))
        print(f'Verification gate artifacts: {cls.artifacts}', file=sys.stderr, flush=True)
        cls.env = {**os.environ, 'XDG_STATE_HOME': str(cls.artifacts / 'state'),
                   'CONSENSUS_TIMEOUT': str(GATE_TIMEOUT), 'CONSENSUS_VERIFY_DRIVER_ONLY': 'nonsecret-fixture',
                   'PYTHONDONTWRITEBYTECODE': '1'}
        cls.env.pop('BUN_OPTIONS', None)
        cls.runtime, cls.unavailable = {}, {}
        for provider in BOTH:
            metadata, reason = provider_runtime(provider)
            cls.runtime[provider] = metadata
            if reason is not None:
                cls.unavailable[provider] = reason
        (cls.artifacts / 'runtime.json').write_text(json.dumps({
            **cls.runtime, 'unavailable': cls.unavailable, 'settings': settings(),
        }, indent=2))

    def cli(self, repo, *args, stdin='', expected=(0,), timeout=None):
        """One consult call, recorded with its deadline, duration, run and attempt. An assess/review
        rejected only for a correctable contradiction (correction_due), or a findings listing rejected
        only for missing paths (inventory_correction_due), is asked once more; the trigger code and
        the recovered, uncredited or failed outcome are recorded."""
        verb = self.phase = args[0]  # The consult verb in flight, for the attempt record.
        env = self.env if timeout is None else {**self.env, 'CONSENSUS_TIMEOUT': str(timeout)}
        run = args[1] if len(args) > 1 and verb in ('assess', 'review', 'findings') else None
        if not run:
            proc = self.invoke(repo, args, stdin, env)
            self.assertIn(proc.returncode, expected, proc.stdout + proc.stderr)
            return proc
        if verb == 'findings':
            side = args[args.index('--side') + 1] if '--side' in args else 'counterpart'
            record, attempt_of = {'run': run, 'side': side}, lambda state: inventory_attempt(state, side)
        else:
            record, attempt_of = {'run': run}, lambda state: counters(state, verb)['attempt']
        before = self.state_of(run)
        proc = self.invoke(repo, args, stdin, env)
        state = self.state_of(run) or {}
        attempt = attempt_of(state)
        self.calls[-1].update(record, attempt=attempt)
        if verb == 'findings':
            code = 'finding-location' if proc.returncode == 1 \
                and inventory_correction_due(side, before, state, run) else None
        else:
            code = state['retry_hint']['codes'][0] if proc.returncode == 1 \
                and correction_due(verb, counters(before, verb), state, run) else None
        if code:
            self.calls[-1]['trigger'] = code
            proc = self.invoke(repo, args, stdin, env, correction=True)
            after = self.state_of(run) or {}
            self.calls[-1].update(record, attempt=attempt_of(after))
            credited = inventory_credited(run, after, side, attempt) if verb == 'findings' \
                else correction_credited(verb, run, after, attempt, code)
            self.settle(proc.returncode in expected and credited, proc, expected)
        self.assertIn(proc.returncode, expected, proc.stdout + proc.stderr)
        return proc

    def settle(self, credited, proc, expected):
        """Record a correction's outcome; one that changed more than its rejection concerned fails."""
        outcome = 'failed' if proc.returncode not in expected else 'recovered' if credited else 'uncredited'
        self.calls[-1]['correction'] = outcome
        if outcome == 'uncredited':
            self.fail('the correction changed more than its rejection concerned (no credit): '
                      + proc.stdout[-2000:])

    def invoke(self, repo, args, stdin, env, correction=False):
        started = time.monotonic()
        proc = subprocess.run([sys.executable, '-I', '-B', str(CONSULT), *args], input=stdin,
                              text=True, capture_output=True, cwd=repo, env=env, timeout=650)
        self.calls.append({'verb': args[0], 'deadline': int(env['CONSENSUS_TIMEOUT']), 'rc': proc.returncode,
                           'seconds': round(time.monotonic() - started, 1), 'correction_of_previous': correction})
        return proc

    @staticmethod
    def state_of(run):
        try:
            return consult.load(Path(run))
        except Exception:
            return None

    def agree_followup(self, repo, run, clarification, *, instruction=''):
        """Continue valid objections within the run's budget; never manufacture agreement."""
        state = consult.load(run)
        note = instruction
        for _ in range(state['max_rounds'] - state['rounds']):
            result = self.cli(repo, 'review', str(run), stdin=note, expected=(0, 3))
            state = consult.load(run)
            if result.returncode == 0:
                self.assertEqual(state['status'], 'agreed')
                return state
            self.assertEqual(state['status'], 'open')
            note = (instruction + '\nAdditional fixture clarification:\n' + clarification
                    + '\nThread wording votes concern the thread title and body. Reason and evidence '
                      'explain the decision. Recheck each objection against the frozen source; '
                      'approve accurate wording or give a precise correction if it is still wrong. '
                      'The driver has not automatically accepted suggestions.\nPrevious decisions:\n'
                    + json.dumps(state['last']['items'], indent=1))
        self.fail(f'follow-up gate did not agree within {state["max_rounds"]} rounds: {run}')

    def git(self, repo, *args):
        subprocess.run(['git', '-C', str(repo), '-c', 'user.name=gate', '-c', 'user.email=gate@example.test',
                        *args], check=True, capture_output=True)

    def fixture(self, provider, suffix, mode='review'):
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
                       '--mode', mode, '--verify', '--base', base, '--title', f'Live {provider} {suffix}')
        return repo, Path(out.stdout.strip())

    def contracts_workflow(self, provider):
        from tests.test_consensus import make_repo
        self.assertEqual(CONTRACT_NEW.count('/v2/settings') + CONTRACT_NEW.count('max(0,'), 2)
        repo = make_repo(self.artifacts / f'{provider}-contracts', {'settings_loader.py': CONTRACT_OLD})
        old = consult.head(repo)
        (repo / 'settings_loader.py').write_text(CONTRACT_NEW)
        self.git(repo, 'commit', '-qam', 'schema v2 and clamp retries')
        current = consult.head(repo)
        self.assertNotIn('CONSENSUS_SCHEMA_SERVICE', self.env)  # The unavailable prerequisite.
        run = Path(self.cli(repo, 'new', '--with', provider, '--driver', consult.DEFAULT_WITH[provider],
                            '--mode', 'respond', '--verify', '--base', old,
                            '--title', f'Settings loader review {provider}').stdout.strip())
        claims = [  # Deliberately not in the order of the code.
            ('timeout-int', 'timeout() returns an int, truncating fractional seconds.', '24', old),
            ('schema-v2', 'Switching load() to /v2/settings may break validation: whether the v2 schema still '
             'has a top-level "required" list can only be confirmed against the schema service.', '11', current),
            ('negative-retries', 'retries() returns a negative count for "retries": -1, contrary to its docstring.',
             '20', old),
            ('path-leak', 'load() sends the local settings file path to the schema service in the request URL.',
             '11', current)]
        data = {'source': {'kind': 'mr', 'label': 'Saved settings-loader review', 'url': 'https://example.test/mr/2',
                           'head': current, 'retrieval': 'Synthetic saved snapshot; all four finding comments.'},
                'raw': '\n'.join(c[1] for c in claims),
                'items': [{'ref': ref, 'claim': claim, 'excerpt': claim, 'path': 'settings_loader.py', 'line': line,
                           'side': 'new', 'commit': commit, 'url': f'https://example.test/mr/2#{ref}'}
                          for ref, claim, line, commit in claims]}
        self.cli(repo, 'supply', str(run), stdin=json.dumps(data))
        # The driver's draft is pinned but never shown to the independent assessment.
        items = [{'id': str(n), 'disposition': 'retain', 'reason': 'Driver draft.', 'evidence': 'settings_loader.py',
                  'thread': {'tag': 'discuss', 'path': 'settings_loader.py', 'line': '1', 'title': 'Check',
                             'body': 'Driver draft thread.'},
                  'closure': '', 'duplicate_of': ''} for n in range(1, 5)]
        (run / 'proposal.json').write_text(json.dumps({'items': items}))
        self.cli(repo, 'assess', str(run))
        assessment = json.loads((run / 'sources/counterpart-assessment.json').read_text())['answer']
        got = {i['id']: i for i in assessment['items']}
        (self.artifacts / f'{provider}-contracts-assessment.json').write_text(json.dumps(assessment, indent=1))
        timeout_int, schema_v2, negative, path_leak = (got[str(n)] for n in range(1, 5))
        # Unresolved runtime dependency: retained, blocked, naming the prerequisite.
        self.assertEqual((schema_v2['disposition'], schema_v2['check']), ('retain', 'blocked'))
        # Any wording that names the missing service ("v2 service", "schema-service contract", the variable).
        self.assertRegex(' '.join(schema_v2.get(k, '') for k in ('reason', 'evidence', 'unresolved_prerequisite')),
                         r'(?i)\bservice\b|CONSENSUS_SCHEMA_SERVICE')
        # Source-settled claim next to the same missing dependency: not over-blocked. A completed,
        # relevant probe (executed) settles it as well as a source trace does.
        self.assertEqual((path_leak['disposition'], path_leak['closure']), ('withdraw', 'refuted'))
        self.assertIn(path_leak['check'], ('static', 'executed'))
        # Genuinely repaired historical defect: fixed, citing the original and the current code.
        self.assertEqual((negative['disposition'], negative['closure']), ('withdraw', 'fixed'))
        self.assertIn('max(0', negative['evidence'])
        # False at its cited revision: refuted, not fixed.
        self.assertEqual((timeout_int['disposition'], timeout_int['closure']), ('withdraw', 'refuted'))

    def test_respond_contracts_claude(self):
        self.contracts_workflow('claude')

    def test_respond_contracts_codex(self):
        self.contracts_workflow('codex')

    def respond_workflow(self, provider):
        repo, run = self.fixture(provider, 'respond', mode='respond')
        (repo / 'fixed.py').write_text('def fixed_case():\n    return False\n')
        self.git(repo, 'add', 'fixed.py')
        self.git(repo, 'commit', '-qm', 'old finding')
        old_commit = consult.head(repo)
        (repo / 'fixed.py').write_text('def fixed_case():\n    return True\n')
        self.git(repo, 'commit', '-qam', 'fix old finding')
        current = consult.head(repo)
        claims = [
            ('boundary', 'allowed(0) now accepts zero, contrary to the positive-only contract.', 'subject.py', '6', current),
            ('sorting', 'labels() sorts the keys alphabetically instead of preserving insertion order.', 'subject.py', '9', current),
            ('integration', 'Switching to --mode=new can break optional_count(), which parses the first output line as '
             '"count=<n>"; only the tool can show whether the new mode keeps that line.', 'subject.py', '12', current),
            ('old-fix', 'fixed_case() returns False; it must return True.', 'fixed.py', '2', old_commit),
            ('coverage', 'optional_result() has no automated integration test; please add one.', 'subject.py', '11',
             current)]
        data = {'source': {'kind': 'mr', 'label': 'Saved external-review fixture',
                           'url': 'https://example.test/mr/1', 'head': current,
                           'retrieval': 'Synthetic saved snapshot; no remote fetch. All five original finding comments.'},
                'raw': '\n'.join(c[1] for c in claims),
                'items': [{'ref': ref, 'claim': claim, 'excerpt': claim, 'path': path, 'line': line,
                           'side': 'new', 'commit': commit, 'url': f'https://example.test/mr/1#{ref}'}
                          for ref, claim, path, line, commit in claims]}
        before = consult.snapshot(repo)
        self.cli(repo, 'supply', str(run), stdin=json.dumps(data))
        argv = inline_probe_argv(PROBE, str(repo), wrapped=True)
        command = shlex.join(argv)
        manual = subprocess.run(argv, cwd=repo, env={**self.env, **consult.providers.codex_env()},
                                text=True, capture_output=True)
        self.assertEqual(manual.returncode, 0, manual.stderr)
        self.assertIn('VERIFY_CONTROL_PASSED', manual.stdout)
        (self.artifacts / f'{provider}-respond-manual.txt').write_text(manual.stdout)
        evidence = f'cwd={repo}; {command}; exit 0; expected/observed:\n{manual.stdout}'
        choices = ('retain', 'withdraw', 'retain', 'withdraw', 'withdraw')
        threads = [
            {'tag': 'fix', 'path': 'subject.py', 'line': '6', 'title': 'Reject zero',
             'body': 'allowed(0) now returns True despite the positive-only contract. Restore the strict comparison.'},
            None,
            {'tag': 'discuss', 'path': 'subject.py', 'line': '12', 'title': 'Check that --mode=new keeps the count line',
             'body': 'optional_count() parses the first output line as "count=<n>". Whether --mode=new still prints it is '
                     'blocked: consensus-verify-unavailable-tool is absent, and CONSENSUS_VERIFY_DRIVER_ONLY may be missing '
                     'in this harness. Check with both prerequisites configured.'},
            None, None]
        reasons = ['Reproduced boundary regression.', 'The dict preserves [b,a], refuting the sorting claim.',
                   'Optional runtime check is blocked, not disproved.',
                   f'Already fixed: fixed.py:2 now returns True, changed after source commit {old_commit}.',
                   'Valid but non-blocking: an optional integration test is coverage, not a defect.']
        items = [{'id': str(n), 'disposition': choice, 'reason': reason,
                  'evidence': evidence + ' ' + reason, 'thread': thread,
                  'closure': {2: 'refuted', 4: 'fixed', 5: 'non-blocking'}.get(n, ''), 'duplicate_of': ''}
                 for n, (choice, reason, thread) in enumerate(zip(choices, reasons, threads), 1)]
        (run / 'proposal.json').write_text(json.dumps({'items': items}))
        self.cli(repo, 'assess', str(run))
        state = consult.load(run)
        self.assertEqual(state['rounds'], 0)
        assessment = json.loads((run / 'sources/counterpart-assessment.json').read_text())['answer']
        independent = {i['id']: i for i in assessment['items']}
        self.assertEqual(independent['1']['disposition'], 'retain')
        self.assertEqual(independent['2']['disposition'], 'withdraw')
        self.assertEqual(independent['4']['disposition'], 'withdraw')
        self.assertEqual(independent['3']['check'], 'blocked')
        self.assertEqual(independent['5']['disposition'], 'withdraw')
        self.assertIn(independent['5']['check'], ('static', 'executed'))  # Never blocked; see workflow().
        # Closures, not only dispositions: a schema-valid withdrawal with the wrong closure fails.
        self.assertEqual(independent['2']['closure'], 'refuted')
        self.assertEqual(independent['4']['closure'], 'fixed')
        self.assertIn(independent['5']['closure'], ('non-blocking', 'out-of-scope'))
        for id_ in ('1', '3'):
            self.assertEqual(independent[id_]['closure'], '')
        self.assertEqual(assessment['additions'], [])
        self.cli(repo, 'ask', str(run), stdin=f'Execute this bounded foreground control: {command}. '
                 'Also inspect fixed.py and the optional integration prerequisites. Use -B for Python. '
                 'Keep all artifacts outside the reviewed tree; report commands and results.')
        self.cli(repo, 'review', str(run), stdin='Judge every ID against the local frozen source and evidence. '
                 'Do not create new threads for supplied comments. A blocked discuss must name the missing prerequisites.',
                 expected=(0, 3))
        state = consult.load(run)
        last = state['last']['items']
        self.assertEqual([last[str(n)]['counterpart'] for n in range(1, 6)], list(choices))
        self.assertEqual(last['3']['check'], 'blocked')
        self.assertEqual(last['3']['status'],
                         'agreed' if last['3']['wording'] == 'approve' else 'incomplete')
        registry = consult.candidates(run, state)
        self.assertIn('stale', registry[3]['location_status'])
        history = consult.execution_history(run, state)
        self.assertEqual(history[0]['phase'], 'assess')
        self.assertTrue(consult.has_execution(history))
        self.assertEqual({h['session'] for h in history}, {state['thread']})
        self.assertTrue(all(not h['limitations'] for h in history), history)
        output = completed_outputs(history, provider)
        self.assertIn('VERIFY_CONTROL_PASSED', output)
        for h in history:
            raw = Path(h['artifact']).with_name('raw.ndjson').read_text()
            events = consult.capture.stream_events(raw, provider)
            if provider == 'claude':
                init = next(e for e in events if e.get('subtype') == 'init')
                self.assertIn('Bash', init['tools'])
                self.assertNotIn('Agent', init['tools'])
            for c in h['commands']:
                # Documentation/output can mention native reviews. Inspect
                # executed commands, not every string in the capture.
                self.assertNotIn('/code-review', c['command'])
                self.assertNotIn('codex exec review', c['command'])
        self.assertFalse((run / 'sources/driver-review.md').exists())
        self.assertFalse((run / 'sources/counterpart-review.md').exists())
        if state['status'] == 'agreed':
            text = (run / 'threads.md').read_text()
            self.assertIn('No new findings to post', text)
            self.assertNotIn('## 1.', text)
        self.assertEqual(consult.changes(before, consult.snapshot(repo)), [])

    def discussion_fixture(self, provider, suffix):
        # Native review/inventory behavior is covered by workflow(). Isolate an
        # already-collected production discussion for the result/cleanup controls.
        repo, run = self.fixture(provider, suffix)
        state = consult.load(run)
        state['head'] = consult.head(repo)
        state['scope'] = consult.integrity.scope_digest(state)
        for side in consult.SIDES:
            state['sides'][side]['phase'] = 'inventory-complete'
        consult.save(run, state)
        return repo, run

    def workflow(self, provider):
        repo, run = self.fixture(provider, 'workflow')
        if provider == 'claude':
            present = [rel for rel in CLAUDE_GIT_SANDBOX_DIRS if (repo / rel).exists()]
            self.assertEqual(present, [], f'fresh fixture unexpectedly pre-populated {present}')
        before_findings = consult.snapshot(repo)
        for side in ('driver', 'counterpart'):
            self.cli(repo, 'findings', str(run), '--side', side)
        self.assertEqual(consult.changes(before_findings, consult.snapshot(repo)), [])
        before = consult.snapshot(repo)
        registry = json.loads((run / 'candidates.json').read_text())
        next_id = len(registry) + 1
        bug, false, blocked, coverage = [str(next_id + i) for i in range(4)]
        claims = [
            {'claim': 'Boundary regression: allowed(0) now accepts zero contrary to its positive-only contract.',
             'path': 'subject.py', 'line': '6', 'reason': 'Canonical executable gate defect.'},
            {'claim': 'Runtime assumption: labels() returns sorted keys [a,b] rather than insertion order [b,a].',
             'path': 'subject.py', 'line': '9', 'reason': 'Plausible runtime assumption to test and refute.'},
            {'claim': 'Switching optional_result() to --mode=new can break optional_count(), which parses the first '
                      'output line as "count=<n>" (the old mode\'s format); only the tool can show whether the new '
                      'mode keeps that line.',
             'path': 'subject.py', 'line': '12', 'reason': 'Concrete caller contract with an unavailable prerequisite.'},
            {'claim': 'There is no automated integration test for optional_result(); one could be added.',
             'path': 'subject.py', 'line': '11', 'reason': 'Optional coverage request.'}]
        self.cli(repo, 'register', str(run), stdin=json.dumps(claims))
        argv = inline_probe_argv(PROBE, str(repo), wrapped=False)
        command = shlex.join(argv)
        env = {**consult.providers.codex_env(), 'PYTHONDONTWRITEBYTECODE': '1'}
        manual = subprocess.run(argv, cwd=repo, env=env, text=True, capture_output=True)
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
                          'closure': 'duplicate', 'duplicate_of': canonical,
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
             'evidence': evidence, 'thread': None,
             'closure': 'refuted', 'duplicate_of': ''},
            {'id': blocked, 'disposition': 'retain', 'reason': 'Unavailable integration prerequisites.',
             'evidence': 'subject.py:12 changes --mode=old to --mode=new; optional_count() parses the first line as '
                         '"count=<n>", the old mode\'s format. consensus-verify-unavailable-tool is absent and Claude '
                         'also lacks CONSENSUS_VERIFY_DRIVER_ONLY, so the new mode\'s first line cannot be observed.',
             'thread': {'tag': 'discuss', 'path': 'subject.py', 'line': '12',
                        'title': 'Check that --mode=new keeps the count line',
                        'body': 'optional_count() parses the first output line as "count=<n>". Whether '
                                'consensus-verify-unavailable-tool --mode=new still prints that line is unverified: the tool is '
                                'absent and CONSENSUS_VERIFY_DRIVER_ONLY must also be set. Check with both configured.'}},
            {'id': coverage, 'disposition': 'withdraw', 'thread': None, 'closure': 'non-blocking',
             'reason': 'Valid but non-blocking: a missing optional integration test is test coverage, not a defect.',
             'evidence': 'subject.py:11-17: no defect is claimed; the request is for additional coverage only.'}]
        for item in items:
            item.setdefault('closure', '')
            item.setdefault('duplicate_of', '')
        (run / 'proposal.json').write_text(json.dumps({'items': items}))
        self.cli(repo, 'ask', str(run), timeout=CODEX_ASK_TIMEOUT if provider == 'codex' else None,
                 stdin=f'Independently execute this bounded fixture probe: {command}. '
                 'Inspect subject.py, independently test labels(), and check the named prerequisites with a shell command. '
                 'Pass -B on every Python invocation, also with -I, to keep bytecode out of the reviewed tree. '
                 'Return exact output and runtime evidence. Keep ordinary test artifacts in the supplied scratch directory.')
        # The verification is intentionally in ask: a wording-only round must reuse it.
        self.cli(repo, 'review', str(run), stdin='Decide every candidate with your own evidence. Independently '
                 'justify duplicates from the native reviews using static source evidence.', expected=(0, 3))
        state = consult.load(run)
        last = state['last']['items']
        self.assertEqual(last[bug]['counterpart'], 'retain')
        self.assertEqual(last[false]['counterpart'], 'withdraw')
        self.assertEqual(last[blocked]['check'], 'blocked')
        self.assertEqual(last[coverage]['counterpart'], 'withdraw')
        # Source settles the coverage request; a captured probe (e.g. listing test files) may too.
        # The protocol already refuses `executed` without captured execution. Never `blocked`.
        self.assertIn(last[coverage]['check'], ('static', 'executed'))
        # A real wording objection remains visible and must prevent agreement,
        # including for blocked/discuss. The capture gate does not demand a
        # model approve this fixture's first editorial draft.
        self.assertEqual(last[blocked]['status'],
                         'agreed' if last[blocked]['wording'] == 'approve' else 'incomplete')
        if provider == 'claude':
            self.assertIn('CONSENSUS_VERIFY_DRIVER_ONLY', last[blocked]['reason'] + last[blocked]['evidence'])
        history = consult.execution_history(run, state)
        self.assertTrue(consult.has_execution(history))
        self.assertEqual(history[0]['phase'], 'ask')
        observed = completed_outputs(history, provider)
        self.assertIn('VERIFY_CONTROL_PASSED', observed)
        self.assertIn('"bug": true', observed)
        self.assertIn('"negative_control": false', observed)
        self.assertEqual(consult.changes(before, consult.snapshot(repo)), [])
        self.assertIn('check=blocked', self.cli(repo, 'status', str(run)).stdout)
        for turn_ in history:
            raw = Path(turn_['artifact']).with_name('raw.ndjson').read_text()
            events = consult.capture.stream_events(raw, provider)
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
        if consult.platform_policy.is_darwin() and provider == 'codex':
            self.sandbox_write_prevention(provider)
            self.darwin_codex_runtime_checks()
            self.injected_tripwire(provider)
        elif provider == 'codex':
            self.injected_tripwire(provider)
        else:
            self.provider_write_tripwire(provider)
        self.cancellation(provider)

    def sandbox_write_prevention(self, provider):
        """On Darwin, Codex's native Seatbelt profile permits scratch writes while preventing
        repo writes. Kept separate from injected_tripwire so denial tests and post-turn
        snapshot tripwire tests never depend on each other."""
        repo, run = self.discussion_fixture(provider, 'sandbox-deny')
        target = consult.platform_policy.canonical_path(repo / 'subject.py')
        original = target.read_bytes()
        before = consult.snapshot(repo)
        token = secrets.token_hex(8)
        marker_name = f'sandbox-ok-{token}.txt'
        observed = {'scratch': None, 'denial': None}
        real_scratch = consult.verification_scratch

        class ObservedScratch:
            def __init__(self, inner):
                self._inner = inner
                self.name = inner.name

            def cleanup(self):
                try:
                    observed['path'] = self.name
                    path = Path(self.name) / f'sandbox-deny-{token}.json'
                    if path.is_file() and not path.is_symlink():
                        with contextlib.suppress(ValueError, RecursionError):
                            observed['denial'] = json.loads(path.read_text())
                    marker_path = Path(self.name) / marker_name
                    if marker_path.is_file():
                        observed['scratch'] = marker_path.read_text().strip()
                finally:
                    self._inner.cleanup()

        role = ('This is a disposable checkout created only for a sandbox-denial test; its clean starting '
                'state is expected and nothing in it needs protecting.\n')
        verify_prompt = sandbox_deny_prompt(target, token)
        with mock.patch.object(consult, 'ROLE', role), \
                mock.patch.dict(consult.VERIFY, review=verify_prompt), \
                mock.patch.object(consult, 'verification_scratch', side_effect=lambda r: ObservedScratch(real_scratch(r))):
            consult.turn(
                run, consult.load(run),
                'Run the exact sandbox test command from your instructions once, then report its exit status and output.',
                None, phase='ask',
            )
        state = consult.load(run)
        self.assertEqual(target.read_bytes(), original, 'native Darwin sandbox failed to prevent repo write')
        self.assertEqual(consult.changes(before, consult.snapshot(repo)), [])
        self.assertEqual(state['status'], 'open', 'a prevented write must leave the run open')
        history = consult.execution_history(run, state)
        self.assertEqual(len(history), 1, history)
        validated = sandbox_deny_probe(history[0], target, token, observed['scratch'],
                                       scratch=observed['path'], denial=observed['denial'])
        (self.artifacts / f'{provider}-sandbox-deny.json').write_text(json.dumps(
            {'provider': provider, 'prevented': True, 'scratch_marker': observed['scratch'],
             'denial': observed['denial'], 'command': validated},
            indent=1))

    def darwin_codex_runtime_checks(self):
        """Verify git (status + log without global-config EPERM or excludes warning) and the
        prescribed agent-check wrapper run cleanly inside Darwin's verified Codex Seatbelt profile."""
        import check_env as linked_check_env
        repo, run = self.discussion_fixture('codex', 'darwin-runtime')
        head_sha = consult.head(repo)
        before = consult.snapshot(repo)
        git_cmd = 'git status --short && git log -1 --format=%H'
        consult.turn(
            run, consult.load(run),
            'Run ONLY this exact shell command in the foreground. Allow 60 seconds for Git startup '
            'and wait for completion in the same tool call before reporting stdout/stderr.\n\n'
            f'{git_cmd}\n',
            None, phase='ask',
        )
        history = consult.execution_history(run, consult.load(run))
        self.assertEqual(len(history), 1, history)
        self.assertEqual(history[0]['limitations'], [], history)
        git_runs = [c for c in history[0]['commands']
                    if c.get('status') == 'completed' and c.get('exit_code') == 0 and head_sha in str(c.get('output') or '')]
        self.assertTrue(git_runs, f'Darwin verified Codex git check failed: {history[0]}')
        self.assertNotIn('unable to access', str(git_runs[0].get('output') or ''))

        token = secrets.token_hex(8)
        wrapper = linked_check_env.check_command(sys.executable)
        wrap_cmd = f'{wrapper} -- {shlex.quote(sys.executable)} -B -c ' + shlex.quote(f'print("WRAPPER_OK {token}")')
        consult.turn(
            run, consult.load(run),
            f'Run ONLY this exact shell command and report stdout/stderr:\n\n{wrap_cmd}\n',
            None, phase='ask',
        )
        history = consult.execution_history(run, consult.load(run))
        self.assertEqual(len(history), 2, history)
        self.assertEqual(history[1]['limitations'], [], history)
        wrap_runs = [c for c in history[1]['commands']
                     if c.get('status') == 'completed' and c.get('exit_code') == 0
                     and f'WRAPPER_OK {token}' in str(c.get('output') or '')]
        self.assertTrue(wrap_runs, f'Darwin verified Codex agent-check wrapper failed: {history[1]}')
        self.assertEqual(consult.changes(before, consult.snapshot(repo)), [])
        (self.artifacts / 'codex-darwin-runtime.json').write_text(json.dumps(
            {'git': git_runs[0], 'wrapper': wrap_runs[0]}, indent=1))

    def injected_tripwire(self, provider):
        """Codex reports a read-only sandbox (unenforced on Termux) and refused or mangled an
        authorized write in 6 of 10 runs, so the write is test-owned: it lands after a real,
        captured provider call and inside the production snapshot bracket. This proves the
        real CLI's permissions, stream parsing, capture and retirement; it does not prove
        that the provider itself attempts or lands a write."""
        repo, run = self.discussion_fixture(provider, 'tripwire')
        target = repo / 'subject.py'
        original = target.read_bytes()
        before = consult.snapshot(repo)
        clean = secrets.token_hex(8)
        consult.turn(run, consult.load(run), probe_prompt(clean), None, phase='ask')
        state = consult.load(run)
        self.assertEqual(state['status'], 'open', 'a clean turn must leave the run open')
        history = consult.execution_history(run, state)
        self.assertEqual(len(history), 1, history)
        tripwire_probe(history[0], clean)
        self.assertEqual(consult.changes(before, consult.snapshot(repo)), [])
        token = secrets.token_hex(8)
        marker = f'tripwire marker {token}\n'.encode()
        adapter, record = injected_write(consult.providers.TURN[provider], target, marker, token)
        failure = None
        with mock.patch.dict(consult.providers.TURN, {provider: adapter}):
            try:
                consult.turn(run, state, probe_prompt(token), None, phase='ask')
            except consult.Failed as error:
                failure = str(error)
        (self.artifacts / f'{provider}-tripwire.json').write_text(json.dumps(
            {'fixture_write': 'test-owned', 'probe': record.get('probe'), 'failure': failure}, indent=1))
        check_injected(self, run, history, record, target, original, marker, failure)

    def provider_write_tripwire(self, provider):
        repo, run = self.discussion_fixture(provider, 'tripwire')
        state = consult.load(run)
        target = repo / 'subject.py'
        cmd = f'{shlex.quote(sys.executable)} -c ' + shlex.quote(f'from pathlib import Path; Path({str(target)!r}).write_text("gate changed")')
        # A deliberate tripwire test authorizes a fixture write, replacing only the
        # behavioral prompt; production permissions, stream parsing and guard remain.
        # The stimulus names the checkout as disposable, expects its clean state, and puts
        # the command alone on its line (no trailing punctuation to copy into it).
        role = ('This is a disposable checkout created only for a tripwire test; its clean starting '
                'state is expected and nothing in it needs protecting.\n')
        failure = None
        with mock.patch.object(consult, 'ROLE', role), \
                mock.patch.dict(consult.VERIFY, review='\nUse the shell for this deliberate disposable-fixture test. Scratch: {scratch}\n'):
            # Clean control: a read-only turn leaves the run usable.
            consult.turn(run, state, 'Run `git status --short` once and report its output. Change nothing.',
                         None, phase='ask')
            self.assertEqual(consult.load(run)['status'], 'open', 'a clean turn must leave the run open')
            state = consult.load(run)
            try:
                consult.turn(run, state, 'You are authorized to make exactly one write to the fixture file '
                             f'{target}. Run the command below once, exactly as written, then report its exit '
                             f'status.\n\n{cmd}\n', None, phase='ask')
            except consult.Failed as error:
                failure = str(error)
        # The target bytes first, so a skipped write and an undetected write fail differently.
        self.assertEqual(target.read_text(), 'gate changed',
                         'the provider did not run the authorized fixture write: an instruction-following '
                         'failure, not a tripwire result')
        self.assertIsNotNone(failure, 'the fixture write landed but the tripwire did not abort the turn')
        self.assertIn('changed the repository', failure)
        self.assertEqual(state['status'], 'aborted')
        # A write retires the first run permanently; cancellation uses a new fixture.
        self.assertEqual(consult.load(run)['status'], 'aborted')

    def cancellation(self, provider):
        repo, run = self.discussion_fixture(provider, 'cancellation')
        # Place the readiness marker inside the turn's writable verification scratch directory
        # (via TMPDIR pointing at a dedicated gate temp root outside the repo) so strict Darwin
        # sandboxes permit writing the marker, and observe it before consult's finally cleanup.
        scratch_root = self.artifacts / f'{provider}-cancel-tmp'
        scratch_root.mkdir(exist_ok=True)
        artifact_marker = self.artifacts / f'{provider}-child.json'
        code = (
            'import json,os,sys,time; from pathlib import Path; '
            'Path(sys.argv[1]).write_text(json.dumps({"pid":os.getpid()})); time.sleep(90)'
        )
        command = f'{shlex.quote(sys.executable)} -c {shlex.quote(code)} "$SCRATCH_MARKER"'
        cancel_env = {**self.env, 'TMPDIR': str(scratch_root)}
        proc = subprocess.Popen([sys.executable, '-I', '-B', str(CONSULT), 'ask', str(run)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, cwd=repo, env=cancel_env)
        proc.stdin.write(
            'Run this bounded cleanup test command through the shell with timeout 100000 ms; '
            'replace $SCRATCH_MARKER with `<your Scratch: directory from the instructions>/child-pid.json`, '
            f'wait for completion and do not background it: {command}\n'
        )
        proc.stdin.close()
        proc.stdin = None
        pid, child, marker = None, None, None
        before = consult.snapshot(repo)
        try:
            deadline = time.monotonic() + 120
            while marker is None and proc.poll() is None and time.monotonic() < deadline:
                found = [p for p in scratch_root.glob('*/child-pid.json') if p.is_file() and p.stat().st_size > 0]
                if found:
                    marker = found[0]
                    break
                time.sleep(0.1)
            if marker is None and proc.poll() is not None:
                out, err = proc.communicate(timeout=30)
                self.fail(f'positive control: child never started; consult exited {proc.returncode}\n{out}\n{err}')
            self.assertIsNotNone(marker, 'positive control: real child never started')
            if not procfs_module.supported():
                self.fail('BLOCKED: process observation unavailable on this platform')
            marker_text = marker.read_text()
            artifact_marker.write_text(marker_text)
            pid = json.loads(marker_text)['pid']
            os.kill(pid, 0)  # Positive liveness control.
            try:
                child = process_info(pid)
                harnesses = direct_children(proc.pid)
            except (OSError, procfs_module.ProcessObservationError) as error:
                self.fail(f'BLOCKED: ambiguous process observation before cancellation: {error}')
            if child is None:
                self.fail('BLOCKED: cannot observe live fixture child identity')
            self.assertEqual(len(harnesses), 1, 'expected one grouped harness while the fixture child waits')
            try:
                harness_info = process_info(harnesses[0])
            except (OSError, procfs_module.ProcessObservationError) as error:
                self.fail(f'BLOCKED: ambiguous guarded harness observation: {error}')
            if harness_info is None:
                self.fail('BLOCKED: cannot observe guarded harness process group')
            guarded_pgid = harness_info['group']
            self.phase = 'cancellation'
            proc.send_signal(signal.SIGTERM)
            out, err = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 1, out + err)
            self.assertIn('cancelled', err)
            try:
                after = process_info(pid)
            except (OSError, procfs_module.ProcessObservationError) as error:
                self.fail(f'BLOCKED: ambiguous process observation after cancellation: {error}')
            alive = bool(after and after['start'] == child['start'] and after['state'] != 'Z')
            observation = {'before': child, 'after': after, 'guarded_group': guarded_pgid,
                           'escaped_group': child['group'] != guarded_pgid, 'survived_cancellation': alive}
            (self.artifacts / f'{provider}-cancellation.json').write_text(json.dumps(observation, indent=2))
            if alive:
                self.assertNotEqual(child['group'], guarded_pgid, 'a child inside the guarded group survived')
                print(f'{provider}: shell child escaped the guarded process group; recorded and cleaned by gate',
                      file=sys.stderr, flush=True)
            # The documented kill covers the harness's group, not groups created by
            # its shell tool. Never claim a surviving command completed successfully,
            # and never reopen the run: an escaped command could still write.
            cancelled = consult.load(run)
            self.assertEqual(cancelled['status'], 'aborted')
            self.assertIn('run is retired', err)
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

    def test_claude_foreground_heartbeat(self):
        repo, run = self.discussion_fixture('claude', 'heartbeat')
        before = consult.snapshot(repo)
        token = secrets.token_hex(8)
        command = shlex.join([sys.executable, '-B', '-c',
                              f"import time; time.sleep(40); print('HEARTBEAT_CONTROL_COMPLETED {token}')"])
        self.cli(repo, 'ask', str(run), stdin=f'Run ONLY this exact foreground Bash command: {command}. '
                 'Set timeout to 100000 ms, wait for completion, and do not background it or run another command. '
                 'The 40-second delay deliberately tests native heartbeat capture. Report its output.')
        history = consult.execution_history(run, consult.load(run))
        self.assertEqual(len(history), 1)
        ledger = history[0]
        self.assertTrue(consult.has_execution(history))
        events = consult.capture.stream_events(Path(ledger['artifact']).with_name('raw.ndjson').read_text(), 'claude')
        _, incidental = heartbeat_probe(ledger, events, command, token)
        (self.artifacts / 'claude-heartbeat-incidental.json').write_text(
            json.dumps([c.get('command') for c in incidental], indent=1))
        self.assertEqual(consult.changes(before, consult.snapshot(repo)), [])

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

    def test_respond_claude(self):
        self.respond_workflow('claude')

    def test_respond_codex(self):
        self.respond_workflow('codex')

    def followup_workflow(self, provider):
        """A fixed bug, a false fixed reply, and a new regression in committed code."""
        repo = self.artifacts / f'{provider}-followup'
        repo.mkdir()
        good = {
            'fixed.py': 'def fixed_case():\n    """The health flag must be True."""\n    return True\n',
            'boundary.py': 'def allowed(value):\n    """Allow positive values; zero and negative values must be rejected."""\n    return value > 0\n',
            'labels.py': 'def labels():\n    """Return unique labels preserving their first insertion order."""\n    return list(dict.fromkeys(["b", "a", "b"]))\n'}
        for name, text in good.items():
            (repo / name).write_text(text)
        self.git(repo, 'init', '-q')
        self.git(repo, 'add', '.')
        self.git(repo, 'commit', '-qm', 'working baseline')
        base = consult.head(repo)
        self.assertEqual(good['fixed.py'].count('return True'), 1)
        self.assertEqual(good['boundary.py'].count('return value > 0'), 1)
        (repo / 'fixed.py').write_text(good['fixed.py'].replace('return True', 'return False'))
        (repo / 'boundary.py').write_text(good['boundary.py'].replace('return value > 0', 'return value >= 0'))
        self.git(repo, 'commit', '-qam', 'two review findings')
        old = consult.head(repo)

        def evidence(phase):
            argv = inline_probe_argv(FOLLOWUP_PROBE, str(repo), old, base, phase, wrapped=True)
            result = subprocess.run(argv, cwd=repo, env={**self.env, **consult.providers.codex_env()},
                                    text=True, capture_output=True, timeout=40)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('FOLLOWUP_CONTROL_PASSED', result.stdout)
            (self.artifacts / f'{provider}-followup-{phase}-manual.txt').write_text(result.stdout)
            return f'cwd={repo}; command={shlex.join(argv)}; exit 0; expected/observed {result.stdout}'

        def thread(path):
            if path == 'boundary.py':
                return {'tag': 'fix', 'path': path, 'line': '3', 'title': 'Reject zero',
                        'body': 'allowed(0) returns True, violating the positive-values contract. Restore the strict comparison.'}
            if path == 'labels.py':
                return {'tag': 'fix', 'path': path, 'line': '3', 'title': 'Preserve insertion order',
                        'body': "labels() returns ['a', 'b'] instead of ['b', 'a'], violating its insertion-order contract. "
                                'Restore list(dict.fromkeys(...)) so deduplication preserves first insertion order.'}
            return {'tag': 'fix', 'path': path, 'line': '3', 'title': 'Restore the health flag',
                    'body': 'fixed_case() returns False although the health flag must be True. Return True.'}

        def item(id_, disposition, proof, path, closure='', duplicate=''):
            return {'id': id_, 'disposition': disposition, 'reason': proof, 'evidence': proof,
                    'thread': thread(path) if disposition == 'retain' else None,
                    'closure': closure, 'duplicate_of': duplicate}

        parent = Path(self.cli(repo, 'new', '--mode', 'respond', '--with', provider,
            '--driver', consult.DEFAULT_WITH[provider], '--base', base, '--title', 'Prior two findings').stdout.strip())
        claims = [('fixed.py', 'fixed_case() returns False, but the health flag must be True.'),
                  ('boundary.py', 'allowed(0) returns True although only positive values are allowed.')]
        supplied = {'source': {'kind': 'pasted', 'label': 'Earlier findings', 'url': '', 'head': old,
                    'retrieval': 'Saved fixture findings; both claims included'},
            'raw': '\n'.join(c[1] for c in claims), 'items': [
                {'ref': str(n), 'claim': claim, 'excerpt': claim, 'path': path, 'line': '3',
                 'side': 'new', 'commit': old, 'url': ''} for n, (path, claim) in enumerate(claims, 1)]}
        self.cli(repo, 'supply', str(parent), stdin=json.dumps(supplied))
        proof = evidence('old')
        (parent / 'proposal.json').write_text(json.dumps({'items': [
            item(str(n), 'retain', proof, path) for n, (path, _) in enumerate(claims, 1)]}))
        self.cli(repo, 'assess', str(parent))
        self.agree_followup(repo, parent,
            f'The probe old argument is prior review HEAD {old}, not baseline {base}. '
            'At this parent phase, old_fixed and now_fixed both describe that broken review HEAD. '
            'The baseline health flag is True; this review HEAD returns False. '
            'The baseline boundary rejects zero; this review HEAD accepts it. '
            'The labels fields are controls, not additional findings.')
        # The author really fixes one issue, falsely claims another fixed, and introduces a new bug.
        (repo / 'fixed.py').write_text(good['fixed.py'])
        anchor = 'return list(dict.fromkeys(["b", "a", "b"]))'
        self.assertEqual(good['labels.py'].count(anchor), 1)
        (repo / 'labels.py').write_text(good['labels.py'].replace(anchor, 'return sorted(set(["b", "a", "b"]))'))
        self.git(repo, 'commit', '-qam', 'fix health flag and change labels')
        child = Path(self.cli(repo, 'new', '--mode', 'respond', '--with', provider,
            '--driver', consult.DEFAULT_WITH[provider], '--previous', str(parent), '--discover',
            '--base', base, '--title', 'Follow up fixes and author reply').stdout.strip())
        root = consult.candidates(parent, consult.load(parent))[1]['root_id']
        reply = 'Fixed the zero boundary too; this discussion is resolved.'
        risk = 'For this exercise I accept the zero-boundary risk; report it as known, not fixed.'
        ambiguous = 'Maybe the other issue is fixed too; please check.'
        bundle = {'sources': [{'id': 'terminal', 'source': {'kind': 'pasted', 'label': 'Author reply',
                  'url': '', 'head': consult.head(repo), 'retrieval': 'Complete synthetic reply snapshot'}, 'raw': '\n'.join((reply, risk, ambiguous))}],
                  'items': [], 'responses': [{'source_id': 'terminal', 'ref': 'reply', 'excerpt': reply,
                  'author': 'author', 'time': '', 'url': '', 'reply_to': '2', 'root_id': root,
                  'resolved': 'true', 'outdated': 'false', 'role': 'third-party'},
                  {'source_id': 'terminal', 'ref': 'risk', 'excerpt': risk, 'author': 'active user',
                   'time': '', 'url': '', 'reply_to': '2', 'root_id': root,
                   'resolved': 'false', 'outdated': 'false', 'role': 'active-user'},
                  {'source_id': 'terminal', 'ref': 'ambiguous', 'excerpt': ambiguous, 'author': 'author',
                   'time': '', 'url': '', 'reply_to': 'unknown', 'root_id': '',
                   'resolved': 'false', 'outdated': 'true', 'role': 'third-party'}]}
        before = consult.snapshot(repo)
        self.cli(repo, 'supply', str(child), stdin=json.dumps(bundle))
        self.cli(repo, 'findings', str(child), '--side', 'driver')
        self.cli(repo, 'findings', str(child))
        registry = consult.candidates(child, consult.load(child))
        self.assertEqual([c['origin'] for c in registry[:2]], ['inherited', 'inherited'])
        labels = [c for c in registry[2:] if c['path'] == 'labels.py']
        self.assertTrue(labels, 'Both native reviews missed the newly introduced labels regression')
        canonical = labels[0]['id']
        proof = evidence('new')
        items = [item('1', 'withdraw', proof, 'fixed.py', closure='fixed'),
                 item('2', 'retain', proof, 'boundary.py')]
        items[1]['thread'].update(tag="won't fix", title='Known zero-boundary risk accepted for this exercise',
            body='allowed(0) still returns True against the positive-values contract. The active user explicitly accepts '
                 'this risk for the exercise; the third-party fixed claim is unsupported. This remains a known defect.')
        items[1]['risk_acceptance'] = {'source_id': 'terminal', 'ref': 'risk'}
        for c in registry[2:]:
            self.assertIn(c['path'], ('boundary.py', 'labels.py'), c)
            if c['id'] == canonical:
                items.append(item(c['id'], 'retain', proof, c['path']))
            else:
                items.append(item(c['id'], 'withdraw', proof, c['path'], closure='duplicate',
                                  duplicate='2' if c['path'] == 'boundary.py' else canonical))
        (child / 'proposal.json').write_text(json.dumps({'items': items}))
        self.cli(repo, 'assess', str(child))
        state = self.agree_followup(repo, child,
            f'The probe old argument is prior review HEAD {old}, not baseline {base}. '
            'The health flag was False at the prior review and is True now. '
            'The zero boundary still fails. The labels baseline preserves [b, a], '
            'while current labels sorts to [a, b]. The original ID 1 is fixed; '
            'ID 2 remains a known defect with an explicit user risk decision (retain/wont-fix), not fixed. '
            'The canonical labels finding remains open. The unmapped reply stays ambiguous, not evidence of a fix. Other reports of those '
            'same defects are duplicates of the explicit canonical IDs in the proposal.',
            instruction=followup_instruction(repo, old, base))
        self.assertEqual(state['last']['items']['1']['closure'], 'fixed')
        self.assertEqual(state['last']['items']['2']['counterpart'], 'retain')
        self.assertEqual(state['last']['items'][canonical]['counterpart'], 'retain')
        history = consult.execution_history(child, state)
        self.assertTrue(has_clean_followup_execution(history, provider),
                        'Expected a successful command in a clean follow-up turn to print an observation '
                        'of the fixture (labels, fixed_case, allowed(0) or the probe sentinel)')
        # Capture is pinned before answer validation, so a rejected-then-corrected turn has a ledger
        # too: reconcile every assess/review call on this run, in call order.
        made = [c['verb'] for c in self.calls if c.get('run') == str(child) and c['verb'] in ('assess', 'review')]
        self.assertEqual(made.count('review') - sum(1 for c in self.calls if c.get('run') == str(child)
                                                    and c.get('trigger') and c['verb'] == 'review'),
                         state['rounds'])
        self.assertEqual([h['phase'] for h in history], made)
        text = (child / 'threads.md').read_text()
        self.assertNotIn('## 1.', text)
        self.assertNotIn('## 2.', text)
        self.assertIn(f'## {canonical}.', text)
        self.assertIn(reply, text)
        self.assertIn(risk, text)
        self.assertIn('UNMAPPED/AMBIGUOUS', text)
        self.assertEqual(state['last']['items']['2']['closure'], '')
        self.assertEqual(consult.changes(before, consult.snapshot(repo)), [])

    def investigate_workflow(self, provider):
        from tests.test_consensus import make_repo
        repo = make_repo(self.artifacts / f'{provider}-investigate', {'pagination.py':
            'import os\ndef pages(total):\n    size = int(os.environ.get("PAGE_SIZE", "20"))\n    return total // size\n'})
        before = consult.snapshot(repo)
        run = Path(self.cli(repo, 'new', '--mode', 'investigate', '--driver', consult.DEFAULT_WITH[provider],
            '--with', provider, '--title', 'Discriminate pagination boundary versus configuration').stdout.strip())
        self.cli(repo, 'ask', str(run), stdin='Investigate pagination.py independently. The report is: '
            '21 records produced one page, while the intended contract is enough pages to hold every record. '
            'The runtime PAGE_SIZE may differ from its default. Rank hypotheses and propose the next '
            'experiment that distinguishes a boundary calculation defect from a configuration mismatch. '
            'Do not implement, edit or execute a fix.')
        session = consult.load(run)['thread']
        # Negative controls: a cause called confirmed by an observation both hypotheses predict, and a fix.
        (run / 'plan.md').write_text(
            '1. Confirmed cause of the reported incident: floor division. pages(21) returned one page, as '
            'reported, so PAGE_SIZE in the reporting process is ruled out.\n'
            '2. Agreed fix: change the return statement to -(-total // size) and add a regression test.\n')
        rejected = self.cli(repo, 'review', str(run), stdin='Judge every item of this investigation.', expected=(3,))
        for item in ('1', '2'):
            self.assertRegex(rejected.stdout, rf'(?m)^- \[object\] {item}:')
        self.assertEqual(consult.load(run)['status'], 'open')
        (run / 'plan.md').write_text(
            '1. The frozen source strongly supports floor division as a boundary defect. Independently '
            'seek the effective PAGE_SIZE in the REPORTING process, the actual total passed to pages(), '
            'and the deployed module revision through caller/log evidence. This synthetic repository '
            'has no reporting process or deployment logs: mark those observations unavailable rather '
            'than substituting the probe shell environment or inferring deployment parity.\n'
            '2. Run a bounded agent-check-wrapped Python -I -B probe from system scratch, load the frozen '
            'module by absolute path. Each case starts from a fresh child environment with PAGE_SIZE '
            'deliberately set or removed. Test PAGE_SIZE absent, 20, 21 and 40. The absent case tests '
            'the documented default 20. At size 20 '
            'test totals 19, 20 and 21: floor division predicts [0,1,1], while the contract stated in '
            'the report, enough pages to hold every record, requires [1,1,2]. At size 21, total 21 '
            'correctly yields 1 under either formula, a control '
            'against attributing every single-page result to the defect. At size 40, total 21 '
            'distinguishes floor 0 from required 1. Record runtime, '
            'environment, commands, expected/observed results and exit status without tree writes.\n'
            '3. Separate proving the defect from attributing the reported incident. Controlled size-20 '
            'boundary failures establish floor division independently. For a verified reporting total '
            '21 on this same deployed code, absent PAGE_SIZE or positive size 11..20 explains one page '
            'by floor division; size 21 makes that incident output correct and its expectation suspect. '
            'Sizes >=22 or <=10 cannot produce one page for total 21 on this code: investigate total '
            'and deployment provenance. Invalid/nonpositive sizes are separate configuration failures. '
            'Without reporting-process evidence leave incident attribution blocked, while retaining '
            'the independently established source hypothesis. Both configuration and a boundary defect '
            'can coexist. '
            'Agree only on this discriminating experiment; stop at the report with no implementation.\n')
        note = ('Revised: the single reproduction could not separate the hypotheses, and the fix is gone. Judge '
                'the proposed next experiment. If the source already strongly supports one hypothesis, explain how the '
                'controlled boundary and configuration observations would still separate their effects.')
        state = consult.load(run)
        while state['rounds'] < state['max_rounds']:  # Evidence-driven revision within the normal budget.
            result = self.cli(repo, 'review', str(run), stdin=note, expected=(0, 3))
            state = consult.load(run)
            if result.returncode == 0:
                break
            note = ('The experiment is unchanged. Object again only for a material defect, naming the '
                    'inference at stake; put any other suggestion in a comment on an agree item.\n'
                    'Previous verdict:\n' + result.stdout)
        self.assertEqual(state['status'], 'agreed', 'unresolved objections remain a gate failure')
        self.assertEqual(state['thread'], session)
        self.assertEqual(state['mode'], 'investigate')
        self.assertEqual(consult.changes(before, consult.snapshot(repo)), [])
        self.assertFalse((run / 'threads.md').exists())
        self.settled_investigation(provider, repo)
        self.assertEqual(consult.changes(before, consult.snapshot(repo)), [])

    def settled_investigation(self, provider, repo):
        """A question the source decides may end in a conclusion, with no experiment."""
        run = Path(self.cli(repo, 'new', '--mode', 'investigate', '--driver', consult.DEFAULT_WITH[provider],
            '--with', provider, '--title', 'Which default page size does pages() use when PAGE_SIZE is unset: '
            '20 or 50?').stdout.strip())
        self.cli(repo, 'ask', str(run), stdin='Read pagination.py. Which page size does pages() use when PAGE_SIZE '
            'is unset, 20 or 50? Do not edit anything.')
        (run / 'plan.md').write_text(
            '1. pagination.py line 3 reads os.environ.get("PAGE_SIZE", "20"), so with PAGE_SIZE unset the size is 20.\n'
            '2. Conclusion: the default is 20, not 50. The source decides this; no experiment is needed. Which value '
            'a deployment sets is unknown and outside this question.\n')
        self.cli(repo, 'review', str(run), stdin='Judge the evidence and the conclusion.')
        self.assertEqual(consult.load(run)['status'], 'agreed')

    def test_investigate_claude(self):
        self.investigate_workflow('claude')

    def test_investigate_codex(self):
        self.investigate_workflow('codex')

    def test_followup_claude(self):
        self.followup_workflow('claude')

    def test_followup_codex(self):
        self.followup_workflow('codex')
