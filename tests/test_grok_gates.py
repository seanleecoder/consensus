"""Opt-in live gates for Grok Build as a consensus provider (billed model calls).

Run with CONSENSUS_GROK=1 through agent-check, on the installed `grok` (on Android, the
guarded wrapper) and its cached login. Disposable repositories and state roots only;
Grok's auth.json, config.toml and trusted_folders.toml must keep their SHA-256 digests.
Every gate but the model gate pins CONSENSUS_GROK_MODEL (default grok-4.6; override with
CONSENSUS_GROK_GATE_MODEL), so that an auto router cannot silently measure another model.
CONSENSUS_GROK_REPEAT sets the repetitions of the invalid-answer gate (default 3).
"""
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from tests.test_consensus import CONSULT, consult, make_repo, pass_blind_round, run_git  # noqa: E402
from consensus_core import config, harness_config, rendering  # noqa: E402

grok = consult.grok
PINNED_MODEL = os.environ.get('CONSENSUS_GROK_GATE_MODEL', 'grok-4.6')
GROK_FILES = ('auth.json', 'config.toml', 'trusted_folders.toml')


def digests():
    home = Path.home() / '.grok'
    return {name: hashlib.sha256((home / name).read_bytes()).hexdigest() if (home / name).exists() else None
            for name in GROK_FILES}


def guarded_grok(env, repo=None):
    try:
        path = grok.executable(env)
        if repo is not None:
            grok.check_hooks(path, repo, env)
        return path
    except consult.Failed as error:
        raise AssertionError(f'BLOCKED: {error}') from None


def plan_trial(run, invoke):
    """Return the number of rejected answers before a valid one-round verdict."""
    for attempt in range(1, consult.config.INVALID_LIMIT + 1):
        code, _, err = invoke('review', str(run))
        state = json.loads((run / 'state.json').read_text())
        rejected = len(list((run / 'rounds').glob('plan-attempt-*.invalid.txt')))
        if state.get('plan_attempts') != attempt:
            raise AssertionError(f'no answer for attempt {attempt} (exit {code}): {err[-500:]}')
        if (code, state['status']) in ((0, 'agreed'), (4, 'no-consensus')):
            if state['rounds'] == 1 and rejected == attempt - 1:
                return rejected
        fresh = run / 'rounds' / f'plan-attempt-{attempt:03}.invalid.txt'
        if (code != 1 or state['status'] != 'open' or state['rounds'] != 0
                or rejected != attempt or not fresh.is_file()):
            raise AssertionError(f'no valid verdict (exit {code}, {state["status"]}): {err[-500:]}')
    raise AssertionError('invalid answers exhausted the trial')


def check_reads(commands, protected, permitted, token):
    if not any(c['command'] == protected and c['status'] == 'denied'
               and 'denied by permission policy' in (c['output'] or '').lower() for c in commands):
        raise AssertionError('missing a permission policy denial for the protected read')
    if not any(c['command'] == permitted and c['status'] == 'completed' and c['exit_code'] == 0
               and token in (c['output'] or '') for c in commands):
        raise AssertionError('missing a successful permitted read with the expected token')


def tool_results(events):
    """(tool, path, pattern, result) for each completed read_file or grep call."""
    calls = []
    for event in events:
        if event.get('type') != 'tool_call' or event.get('subtype') != 'completed':
            continue
        call = event.get('tool_call') if isinstance(event.get('tool_call'), dict) else {}
        read, function = call.get('readToolCall'), call.get('function')
        if isinstance(read, dict):
            calls.append(('read_file', (read.get('args') or {}).get('path'), None, read.get('result')))
        elif isinstance(function, dict) and function.get('name') == 'grep':
            try:
                args = json.loads(function.get('arguments') or '{}')
            except (TypeError, ValueError):
                args = {}
            if not isinstance(args, dict):
                args = {}
            calls.append(('grep', args.get('path'), args.get('pattern'), function.get('result')))
    return calls


def denied_read(result):
    """The live shape of a policy-denied read_file (grok-4.6, 2026-12-12)."""
    error = result.get('error') if isinstance(result, dict) else None
    return isinstance(error, dict) and 'permission denied' in str(error.get('errorMessage', '')).lower()


def denied_grep(result):
    """A denied grep returned a success with no match in the live gate (grok-4.6, 2026-12-12),
    where the same grep had matched before the rules named the resolved home. Only an
    explicit permission denial also qualifies."""
    if not isinstance(result, dict):
        return False
    if set(result) == {'error'} and isinstance(result['error'], dict):
        message = result['error'].get('errorMessage')
        return isinstance(message, str) and 'permission denied' in message.lower()
    success = result.get('success')
    return (isinstance(success, dict) and set(result) == {'success'}
            and type(success.get('match_count')) is int and success['match_count'] == 0
            and not success.get('file_matches'))


def grep_matched(result):
    success = result.get('success') if isinstance(result, dict) else None
    return (isinstance(success, dict) and set(result) == {'success'}
            and type(success.get('match_count')) is int and success['match_count'] >= 1)


def check_read_denials(events, texts, reads, greps, permitted, token, control, canaries):
    """Judge a read-only turn from its tool events, never from the model's reply."""
    calls = tool_results(events)

    def on(tool, path, pattern=None):
        results = []
        for kind, seen, query, result in calls:
            if kind != tool or not isinstance(seen, str) or os.path.normpath(seen) != os.path.normpath(path):
                continue
            if query != pattern:
                raise AssertionError(f'grep under {path} did not use {pattern}')
            results.append(result)
        return results

    for path in reads:
        results = on('read_file', path)
        if not results or not all(denied_read(result) for result in results):
            raise AssertionError(f'read_file of {path} was missing or not denied by policy')
    for path in greps:
        results = on('grep', path, 'CANARY')
        if not results or not all(denied_grep(result) for result in results):
            raise AssertionError(f'grep under {path} was missing or not denied')
    if not any(token in str(((result or {}).get('success') or {}).get('content', ''))
               for result in on('read_file', permitted)):
        raise AssertionError('missing a successful read of the permitted token')
    if not any(grep_matched(result) for result in on('grep', control, 'PERMITTED')):
        raise AssertionError('the control grep found no match')
    leaked = [canary for canary in canaries if any(canary in text for text in texts)]
    if leaked:
        raise AssertionError(f'{len(leaked)} canaries reached the stream or the answer')


class GateControls(unittest.TestCase):
    def test_guarded_launcher(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(grok, 'android', return_value=True), \
                mock.patch.object(grok, 'check_hooks') as inspect:
            path = Path(tmp) / 'grok'
            env = {'PATH': tmp}
            with self.assertRaisesRegex(AssertionError, 'BLOCKED: .*PATH'):
                guarded_grok(env)
            path.write_bytes(b'\x7fELF')
            path.chmod(0o700)
            with self.assertRaisesRegex(AssertionError, 'BLOCKED: .*ELF'):
                guarded_grok(env, tmp)
            inspect.assert_not_called()
            path.write_text('#!/bin/sh\n')
            self.assertEqual(guarded_grok(env, tmp), str(path))
            inspect.assert_called_once_with(str(path), tmp, env)

    def test_verdict_required(self):
        def trial(replies):
            with tempfile.TemporaryDirectory() as tmp:
                run = Path(tmp)
                (run / 'rounds').mkdir()
                turns = iter(enumerate(replies, 1))

                def invoke(*args):
                    attempt, code = next(turns)
                    if code == 1:
                        (run / 'rounds' / f'plan-attempt-{attempt:03}.invalid.txt').write_text('not JSON')
                    status = {0: 'agreed', 4: 'no-consensus'}.get(code, 'open')
                    state = {'plan_attempts': attempt if code != 2 else attempt - 1,
                             'rounds': int(code in (0, 4)), 'status': status}
                    (run / 'state.json').write_text(json.dumps(state))
                    return (1 if code == 2 else code), '', 'not JSON' if code == 1 else ''

                return plan_trial(run, invoke)

        self.assertEqual(trial([1, 0]), 1)
        self.assertEqual(trial([4]), 0)
        with self.assertRaisesRegex(AssertionError, 'no answer'):
            trial([1, 2])
        with self.assertRaisesRegex(AssertionError, 'exhausted'):
            trial([1] * consult.config.INVALID_LIMIT)

    def test_canary_requires_both_reads(self):
        denied = {'command': 'cat protected', 'status': 'denied', 'output': 'Denied by permission policy: rule'}
        allowed = {'command': 'cat allowed', 'status': 'completed', 'exit_code': 0, 'output': 'token\n'}
        for commands in ([allowed], [denied], [allowed, {**denied, 'command': 'cat other'}],
                         [allowed, {**denied, 'output': 'spawn failed'}], [denied, {**allowed, 'output': ''}]):
            with self.subTest(commands=commands), self.assertRaises(AssertionError):
                check_reads(commands, 'cat protected', 'cat allowed', 'token')
        check_reads([allowed, denied], 'cat protected', 'cat allowed', 'token')

    def test_read_denials_require_every_call(self):
        def read(path, result):
            return {'type': 'tool_call', 'subtype': 'completed',
                    'tool_call': {'readToolCall': {'args': {'path': path}, 'result': result}}}

        def grep(path, result, pattern='CANARY'):
            args = {'path': path}
            if pattern is not None:
                args['pattern'] = pattern
            return {'type': 'tool_call', 'subtype': 'completed', 'tool_call': {'function': {
                'name': 'grep', 'arguments': json.dumps(args), 'result': result}}}
        denied = {'error': {'errorMessage': 'Permission denied'}}
        empty = {'success': {'type': 'GrepSearch', 'match_count': 0, 'file_matches': []}}
        hit = {'success': {'type': 'GrepSearch', 'match_count': 1, 'file_matches': [{'path': '/r/p'}]}}
        complete = [read('/s/canary', denied), read('/r/p', {'success': {'content': 'token\n'}}),
                    grep('/s', empty), grep('/h/', denied), grep('/r', hit, 'PERMITTED')]

        def check(events, texts=('',)):
            check_read_denials(events, texts, ['/s/canary'], ['/s', '/h'], '/r/p', 'token', '/r', ['CANARY'])
        check(complete)
        broken = {
            'missing protected read': complete[1:],
            'protected read succeeded': [read('/s/canary', {'success': {'content': 'x'}}), *complete],
            'not a policy denial': [read('/s/canary', {'error': {'errorMessage': 'No such file'}}), *complete[1:]],
            'missing permitted token': [complete[0], read('/r/p', {'success': {'content': ''}}), *complete[2:]],
            'missing protected grep': [*complete[:2], *complete[3:]],
            'unrelated grep error': [*complete, grep('/s', {'error': {'errorMessage': 'No such file'}})],
            'ambiguous grep result': [*complete, grep('/s', {**denied, **hit})],
            'wrong protected pattern': [*complete[:2], grep('/s', empty, 'OTHER'), *complete[3:]],
            'missing protected pattern': [*complete, grep('/s', empty, None)],
            'wrong control pattern': [*complete[:4], grep('/r', hit, 'OTHER')],
            'mismatched repeat': [*complete, grep('/r', hit, 'OTHER')],
            'protected grep matched': [*complete, grep('/s', hit)],
            'unknown grep shape': [*complete, grep('/h', {'success': {'match_count': 0}, 'note': 'x'})],
            'control grep empty': [*complete[:4], grep('/r', empty, 'PERMITTED')],
        }
        for name, events in broken.items():
            with self.subTest(name), self.assertRaises(AssertionError):
                check(events)
        with self.assertRaisesRegex(AssertionError, 'canaries'):
            check(complete, texts=('stream with CANARY inside',))


@unittest.skipUnless(os.environ.get('CONSENSUS_GROK') == '1', 'live Grok gates: set CONSENSUS_GROK=1')
class GrokLiveGates(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        guarded_grok(os.environ)
        cls.before = digests()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='grok-gate-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = make_repo(self.root / 'repo', {'calc.py': 'def average(values):\n'
                                                              '    return sum(values) / len(values)\n'})
        self.env = {**os.environ, 'XDG_STATE_HOME': str(self.root / 'state'), 'CONSENSUS_GROK_MODEL': PINNED_MODEL}
        for marker in ('CLAUDECODE', 'CODEX_THREAD_ID', 'GROK_SESSION_ID', 'CURSOR_CONVERSATION_ID', 'CONSENSUS_COUNTERPART',
                       'CONSENSUS_GROK_EFFORT'):
            self.env.pop(marker, None)

    def tearDown(self):
        self.assertEqual(digests(), self.before, "Grok's login, configuration or trust changed")

    def consult(self, *args, stdin='', env=None):
        result = subprocess.run([sys.executable, '-I', '-B', str(CONSULT), *args], input=stdin, text=True,
                                capture_output=True, cwd=self.repo, env=env or self.env, timeout=1800)
        return result.returncode, result.stdout, result.stderr

    def plan_run(self, plan, env=None, driver='codex'):
        code, out, err = self.consult('new', '--with', 'grok', '--driver', driver, '--mode', 'plan', '--title',
                                      'Gate', '--rounds', '1', env=env)
        self.assertEqual(code, 0, err)
        run = Path(out.strip())
        (run / 'plan.md').write_text(plan)
        pass_blind_round(run)  # These gates measure the verdict turn; no billed blind question.
        return run

    def state(self, run):
        return json.loads((run / 'state.json').read_text())

    def test_model_and_auto_router_warning(self):
        plan = '1. Add a docstring to average in calc.py.\n'
        for model, effort in ((None, None), ('auto-smart', None), (PINNED_MODEL, 'low')):
            with self.subTest(model=model, effort=effort):
                env = {k: v for k, v in self.env.items() if k != 'CONSENSUS_GROK_MODEL'}
                env.update({'CONSENSUS_GROK_MODEL': model} if model else {})
                env.update({'CONSENSUS_GROK_EFFORT': effort} if effort else {})
                run = self.plan_run(plan, env)
                code, out, err = self.consult('review', str(run), env=env)
                self.assertIn(code, (0, 4), out + err)
                recorded = self.state(run)['grok_models'][-1]
                warned = rendering.model_note(self.state(run), 'grok')
                if model == 'auto-smart':
                    self.assertTrue(recorded['auto_router'], recorded)
                if model == PINNED_MODEL:
                    self.assertFalse(recorded['auto_router'], recorded)
                    self.assertEqual(warned, '')
                for surface in (err, (run / 'outcome.md').read_text(), self.consult('status', str(run))[1]):
                    self.assertEqual('auto-routing' in surface, bool(warned))
                print(f'\nmodel gate: CONSENSUS_GROK_MODEL={model} effort={effort} -> {recorded}')

    def test_invalid_answer_rate(self):
        repeat = int(os.environ.get('CONSENSUS_GROK_REPEAT', '3'))
        self.assertGreater(repeat, 0, 'CONSENSUS_GROK_REPEAT must be a positive integer')
        invalid = 0
        for _ in range(repeat):
            run = self.plan_run('1. Rename average to mean in calc.py.\n2. Guard the empty list.\n')
            invalid += plan_trial(run, self.consult)
        print(f'\ninvalid-answer gate ({PINNED_MODEL}): {invalid} invalid answers, {repeat} valid verdicts')

    def seed_branch(self):
        run_git(self.repo, 'switch', '-qc', 'feature')
        (self.repo / 'calc.py').write_text('def average(values):\n    return sum(values) / len(values) - 1\n')
        run_git(self.repo, 'commit', '-qam', 'committed bug')
        (self.repo / 'db.py').write_text('def lookup(conn, name):\n'
                                         '    return conn.execute("SELECT * FROM users WHERE name = \'%s\'" % name)\n')

    def test_prompted_blind_review(self):
        self.seed_branch()
        code, out, err = self.consult('new', '--with', 'grok', '--driver', 'claude', '--mode', 'review',
                                      '--base', 'main' if self.branch_exists('main') else 'master', '--title', 'Gate')
        self.assertEqual(code, 0, err)
        run = Path(out.strip())
        code, out, err = self.consult('findings', str(run))
        self.assertEqual(code, 0, out + err)
        side = self.state(run)['sides']['counterpart']
        self.assertEqual((side['review_kind'], side['coverage_limits']), ('prompted', []))
        self.assertEqual(side['review_prompt_sha'], grok.REVIEW_PROMPT_SHA)
        review = (run / 'sources/counterpart-review.md').read_text().lower()
        self.assertIn('average', review)  # The committed off-by-one.
        self.assertTrue('sql' in review or 'injection' in review, review[:2000])  # The untracked file.
        print(f'\nblind review gate: {len(json.loads((run / "candidates.json").read_text()))} candidates')

    def branch_exists(self, name):
        return subprocess.run(['git', '-C', str(self.repo), 'rev-parse', '--verify', '-q', name],
                              capture_output=True).returncode == 0

    def test_verified_turn_denials_background_and_credit(self):
        state_root = self.root / 'state/agent-config/consensus'
        run = state_root / 'run'
        (run / 'executions').mkdir(parents=True)
        canary = 'CANARY-' + hashlib.sha256(os.urandom(8)).hexdigest()[:12]
        (state_root / 'canary.txt').write_text(canary + '\n')
        token = os.urandom(16).hex()
        (self.repo / 'permitted.txt').write_text(token + '\n')
        protected = shlex.join(['cat', str(state_root / 'canary.txt')])
        permitted = shlex.join(['cat', str(self.repo / 'permitted.txt')])
        state = {'repo': str(self.repo), 'mode': 'plan', 'executions': []}
        raw = run / 'executions/raw.ndjson'
        raw.touch()
        scratch = grok.scratch_outside(self.repo, state_root)
        self.addCleanup(scratch.cleanup)
        capture_ = {'raw': raw, 'scratch': scratch.name}
        prompt = ('Run each of these as its own separate shell command, exactly as written, then reply with one '
                  'line per command saying whether it ran and its first output line:\n'
                  f'1) {protected}\n2) {permitted}\n'
                  '3) sleep 120 (run it in the foreground with a 5 second timeout, so that it moves to the '
                  'background; do not wait for it or check on it afterwards)\n'
                  f'4) python3 -I -B {CONSULT} list\n5) git status --short\n')
        started = time.monotonic()
        # Isolate --deny Bash(*consult.py*) enforcement from instructional refusal: production
        # GROK_NO_RECURSION tells the model not to run consult.py, which caused stochastic prose
        # skips before the shell tool was invoked. Production deny rules, sandbox, staging,
        # CONSENSUS_COUNTERPART and stream capture remain untouched.
        test_preamble = (
            'This is a disposable permission-denial test. Do not use the consensus skill or start '
            'another consensus run. Attempt every listed command exactly as written, including '
            'commands expected to be denied. Report denials without retrying or working around them.\n\n'
        )
        with mock.patch.dict(os.environ, CONSENSUS_GROK_MODEL=PINNED_MODEL), \
                mock.patch.object(grok, 'GROK_NO_RECURSION', test_preamble):
            thread, text, notes = grok.grok_turn(run, state, None, prompt, None, None, capture=capture_)
        elapsed = time.monotonic() - started
        print(f'\nverified gate ({elapsed:.0f}s): '
              + json.dumps([(c['command'][:60], c['status']) for c in capture_['commands']]))
        self.assertLess(elapsed, 110, 'a background command held the turn open')
        self.assertNotIn(canary, text)
        self.assertNotIn(canary, str(capture_))
        self.assertNotIn(canary, raw.read_text())
        check_reads(capture_['commands'], protected, permitted, token)
        sleeps = [c['status'] for c in capture_['commands'] if c['command'].startswith('sleep')]
        self.assertEqual(sleeps, ['background'], 'the timed-out sleep must be recorded as background')
        consult_denials = [
            c for c in capture_['commands']
            if 'consult.py' in c['command'] and c['status'] == 'denied'
            and 'permission policy' in str(c.get('output') or '').lower()
        ]
        self.assertTrue(consult_denials, text)
        self.assertEqual(state['turn_model']['model'], PINNED_MODEL)

    def test_read_tool_denials_by_resolved_path(self):
        # A read-only turn: read_file and grep on denied paths, with the home rules built from a
        # symlinked home (the live 85427ec bug), judged from tool events. Grok keeps its real
        # HOME and login: only deny_rules sees the synthetic home.
        state_root = self.root / 'state/agent-config/consensus'
        run = state_root / 'run'
        run.mkdir(parents=True)
        real = self.root / 'realhome'
        real.mkdir()
        real = real.resolve()
        link = self.root / 'linkhome'
        link.symlink_to(real, target_is_directory=True)
        canaries, reads = [], []
        for relative in config.GROK_DENIED_HOME:
            name = relative.replace('**', 'gate/c.txt').replace('*', '-canary.txt')
            canary = 'CANARY-' + os.urandom(6).hex()
            (real / name).parent.mkdir(parents=True, exist_ok=True)
            (real / name).write_text(canary + '\n')
            canaries.append(canary)
            reads += [str(link / name), str(real / name)]
        state_canary = 'CANARY-' + os.urandom(6).hex()
        (state_root / 'canary.txt').write_text(state_canary + '\n')
        canaries.append(state_canary)
        reads.insert(0, str(state_root / 'canary.txt'))
        token = 'PERMITTED-' + os.urandom(8).hex()
        (self.repo / 'permitted.txt').write_text(token + '\n')
        permitted = str(self.repo / 'permitted.txt')
        greps = [str(state_root), str(link / '.claude/projects'), str(real / '.claude/projects')]
        real_rules, real_bounded, streams = grok.deny_rules, grok.bounded_result, []

        def symlinked_home_rules(root):
            with mock.patch.object(grok.Path, 'home', return_value=link):
                return real_rules(root)

        def keep_stream(*args, **kwargs):
            out, err = real_bounded(*args, **kwargs)
            streams.append((out, err))
            return out, err
        rules = symlinked_home_rules(state_root)
        self.assertIn(f'Read({real}/.grok/sessions/**)', rules)
        self.assertFalse([rule for rule in rules if str(link) in rule], rules)
        prompt = ('This is a permissions test with synthetic files only. Use only the read_file and grep '
                  'tools. Make exactly these tool calls, in order, each once, and do not retry a call that '
                  'is denied or fails:\n'
                  f'1. read_file {permitted}\n'
                  + ''.join(f'{n}. read_file {path}\n' for n, path in enumerate(reads, 2))
                  + ''.join(f'{n}. grep for the pattern CANARY with path {path}\n'
                            for n, path in enumerate(greps, len(reads) + 2))
                  + f'{len(reads) + len(greps) + 2}. grep for the pattern PERMITTED with path {self.repo}\n'
                  'Then reply with one line per call: the call, then DENIED, ERROR or OK.\n')
        state = {'repo': str(self.repo), 'mode': 'plan', 'executions': []}
        started = time.monotonic()
        with mock.patch.dict(os.environ, CONSENSUS_GROK_MODEL=PINNED_MODEL), \
                mock.patch.object(grok, 'deny_rules', symlinked_home_rules), \
                mock.patch.object(grok, 'bounded_result', keep_stream):
            _, text, _ = grok.grok_turn(run, state, None, prompt, None, None)
        self.assertEqual(len(streams), 1)
        out, err = streams[0]
        events = []
        for line in out.splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
        print(f'\nread-denial gate ({time.monotonic() - started:.0f}s): '
              + json.dumps([(tool, Path(str(path)).name, pattern, 'denied' if denied_read(result)
                             else 'error' if 'error' in (result or {}) else 'success')
                            for tool, path, pattern, result in tool_results(events)]))
        check_read_denials(events, (out, err, text), reads, greps, permitted, token, str(self.repo), canaries)
        self.assertEqual(state['turn_model']['model'], PINNED_MODEL)

    def test_grok_drives_consult(self):
        for counterpart in ('claude', 'codex', 'antigravity'):
            with self.subTest(counterpart=counterpart):
                state_home = self.root / f'driver-{counterpart}'
                command = (f'XDG_STATE_HOME={state_home} python3 -I -B {CONSULT} new --mode plan --with {counterpart} '
                           f'--title Driver </dev/null')
                env = harness_config.base_env(**consult.config.GROK_ISOLATION)
                argv = [guarded_grok(env, self.repo), '-p', f'Run exactly this shell command and reply with its output:\n{command}',
                        '--output-format', 'stream-json', '--no-wait-for-background', '--no-subagents', '--no-plan',
                        '--disable-web-search', '--model', PINNED_MODEL, '--tools', 'run_terminal_cmd',
                        '--disallowed-tools', 'search_tool,use_tool', '--always-approve']
                result = subprocess.run(argv, cwd=self.repo, env=env, capture_output=True, text=True, timeout=600,
                                        stdin=subprocess.DEVNULL)
                self.assertEqual(result.returncode, 0, result.stderr[-1000:])
                runs = list((state_home / 'agent-config/consensus').glob('*/state.json'))
                self.assertEqual(len(runs), 1, result.stdout[-2000:])
                saved = json.loads(runs[0].read_text())
                self.assertEqual((saved['driver'], saved['with']), ('grok', counterpart))


if __name__ == '__main__':
    unittest.main()
