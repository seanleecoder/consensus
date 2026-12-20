"""Grok Build as a consensus provider, against a fake grok that plays back probe-shaped
stream-json, plus unit checks of the adapter, capture and validator.

The stream shapes come from Grok 2.0.13 probes on the daemon route (Cursor login): init,
user, thinking, complete assistant messages, tool_call started/completed with call_id, and
one terminal result whose result field concatenates every assistant message. retry/starting
lines (a model call Grok resent itself) follow the grok 2.0.13 headless docs: no probe has
caught one yet.
"""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests import test_consensus as fixtures
from tests import test_consensus_respond as respond_fixtures

consult = fixtures.consult
from consensus_core import rendering  # noqa: E402 (loaded by the fixture's consult.py)
grok = consult.grok
config = consult.config
capture = consult.capture
CHECKER = Path(grok.__file__).resolve().parent / 'grok_check.py'

GROK_FAKE = r'''import json, os, re, shlex, subprocess, sys, time
from pathlib import Path
fake = Path(os.environ['HOME']) / 'fake'
if sys.argv[1:] == ['inspect', '--json']:
    inventory = fake / 'inspect.json'
    print(inventory.read_text() if inventory.exists() else '{"hooks":[]}')
    print('private diagnostics', file=sys.stderr)
    sys.exit(1 if (fake / 'inspect-fails').exists() else 0)
queue = json.loads((fake / 'grok.json').read_text())
spec = queue.pop(0)
(fake / 'grok.json').write_text(json.dumps(queue))
argv = sys.argv[1:]
prompt = Path(argv[argv.index('--prompt-file') + 1]).read_text()
found = re.search(r'read-only copies under (.+?)\.\n', prompt)
staged, writable = {}, []
if found:
    root = Path(found[1])
    for path in sorted(root.rglob('*')):
        if path.is_file():
            staged[str(path.relative_to(root))] = path.read_text(errors='replace')
            if os.access(path, os.W_OK):
                writable.append(str(path))
session = argv[argv.index('-r') + 1] if '-r' in argv else argv[argv.index('-s') + 1]
record = {'argv': argv, 'prompt': prompt, 'env': dict(os.environ), 'cwd': os.getcwd(), 'staged': staged,
          'staging': found[1] if found else None, 'writable': writable, 'stdin': sys.stdin.read()}
if spec.get('answer'):
    sent = re.search(r'Proposal revision (\d+) \(proposal_sha ([0-9a-f]+)\)', prompt)
    spec['text'] = {'revision': int(sent[1]), 'proposal_sha': sent[2], **spec['text']}
text = spec['text'] if isinstance(spec['text'], str) else json.dumps(spec['text'])
if spec.get('fence'):
    text = '```json\n' + text + '\n```'
events = [dict(event) for event in spec.get('events', [])]
if spec.get('validator') and found:
    line = re.search(r"^python3 -I -B .+ <<'JSON'$", prompt, re.M)
    command = line[0] + '\n' + text + '\nJSON'
    checked = subprocess.run([sys.executable, *shlex.split(line[0])[1:5]], input=text, text=True,
                             capture_output=True)
    record['validator'] = {'code': checked.returncode, 'out': checked.stdout + checked.stderr}
    if spec.get('validator') == 'chained':
        command = 'git status && ' + command
    shell = {'args': {'command': command, 'description': 'check'}}
    events += [{'type': 'tool_call', 'subtype': 'started', 'call_id': 'v1', 'tool_call': {'shellToolCall': shell}},
               {'type': 'tool_call', 'subtype': 'completed', 'call_id': 'v1', 'tool_call': {'shellToolCall': {
                   **shell, 'result': {'success' if checked.returncode == 0 else 'failure': {
                       'command': command, 'stdout': checked.stdout, 'exitCode': checked.returncode,
                       'outputTruncated': False}, 'isBackground': False}}}}]
with open(fake / 'grok.log', 'a') as log:
    log.write(json.dumps(record) + '\n')
if spec.get('write'):
    Path(spec['write']).write_text('changed')
if spec.get('tamper') and found:
    target = Path(found[1]) / spec['tamper']
    os.chmod(target, 0o644)
    target.write_text('tampered')
if spec.get('background'):
    bg = spec['background']
    marker, started = fake / 'bg-wrote', fake / 'bg-started'
    code = (f"import time; open({str(started)!r}, 'w').close(); time.sleep({bg['delay']}); "
            f"open({bg['target']!r}, 'w').write('late'); open({str(marker)!r}, 'w').close(); time.sleep(60)")
    subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)
    while bg.get('wait') and not marker.exists():
        time.sleep(0.05)
time.sleep(spec.get('sleep', 0))
sid = spec.get('session', session)
stream = [{'type': 'system', 'subtype': 'init', 'apiKeySource': 'login', 'cwd': os.getcwd(), 'session_id': sid,
           'model': spec.get('model', 'grok-4.6'), 'permissionMode': 'default'},
          {'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'text', 'text': prompt[:40]}]}},
          {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'Reading.'}]},
           'session_id': sid},
          *events,
          {'type': 'thinking', 'subtype': 'completed', 'session_id': sid},
          {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': text}]},
           'session_id': sid}]
for event in stream:
    if event.get('type') not in ('user',):
        event.setdefault('session_id', sid)
result = {'type': 'result', 'subtype': 'success', 'duration_ms': 7, 'duration_api_ms': 7, 'is_error': False,
          'result': 'Reading.' + text, 'session_id': sid, 'request_id': 'r',
          'usage': {'inputTokens': 11, 'outputTokens': 5, 'cacheReadTokens': 3, 'cacheWriteTokens': 0,
                    'reasoningTokens': 2}}
result.update(spec.get('result', {}))
if not spec.get('no_result'):
    stream.append(result)
print(spec['raw'].replace('{session}', sid) if 'raw' in spec else '\n'.join(json.dumps(event) for event in stream))
if spec.get('stderr'):
    print(spec['stderr'], file=sys.stderr)
sys.exit(spec.get('exit', 0))
'''


def shell_call(id_, command, result):
    shell = {'args': {'command': command, 'description': 'd'}}
    return [{'type': 'tool_call', 'subtype': 'started', 'call_id': id_, 'tool_call': {'shellToolCall': shell}},
            {'type': 'tool_call', 'subtype': 'completed', 'call_id': id_,
             'tool_call': {'shellToolCall': {**shell, 'result': result}}}]


def function_call(id_, name):
    function = {'name': name, 'arguments': '{}'}
    return [{'type': 'tool_call', 'subtype': 'started', 'call_id': id_, 'tool_call': {'function': function}},
            {'type': 'tool_call', 'subtype': 'completed', 'call_id': id_,
             'tool_call': {'function': {**function, 'result': {'success': {}}}}}]


def read_call(id_, path):
    return [{'type': 'tool_call', 'subtype': 'completed', 'call_id': id_,
             'tool_call': {'readToolCall': {'args': {'path': path},
                                            'result': {'success': {'content': '', 'totalLines': 0, 'path': path}}}}}]


def retry(session='s-1', attempt=1):
    """A resent model call, as the grok 2.0.13 headless docs describe it. session None leaves
    the session to the fake grok."""
    event = {'type': 'retry', 'subtype': 'starting', 'attempt': attempt, 'is_resume': False,
             'timestamp_ms': 1700000000000}
    return {**event, 'session_id': session} if session else event


def assistant(text, session='s-1'):
    event = {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': text}]}}
    return {**event, 'session_id': session} if session else event


# Shapes cut from probe-B2.out, probe-R3.out and probe-R4a.out.
SUCCESS = {'success': {'command': 'git status', 'stdout': 'ok\n', 'outputTruncated': False, 'outputTotalBytes': '3'},
           'isBackground': False}
FAILURE = {'failure': {'command': 'false', 'exitCode': 1, 'outputTruncated': False, 'outputTotalBytes': '0'},
           'isBackground': False}
BACKGROUND = {'success': {'command': 'sleep 400', 'pid': 2402}, 'isBackground': True}
DENIED = {'spawnError': {'command': 'git push origin feature',
                         'error': 'Denied by permission policy: deny rule on bash matching "git push*"'}}
TRUNCATED = {'success': {'command': 'seq 1 300000', 'stdout': '[...]\n', 'outputTruncated': True,
                         'outputTotalBytes': '1988895'}, 'isBackground': False}


class GrokFixture(fixtures.ConsultFixture):
    counterpart, fake = 'grok', 'grok'

    def setUp(self):
        super().setUp()
        bin_ = self.home / 'bin' / 'grok'
        bin_.write_text(f'#!{sys.executable}\n' + GROK_FAKE)
        bin_.chmod(0o755)
        for name in ('CONSENSUS_GROK_MODEL', 'CONSENSUS_GROK_EFFORT'):
            self.env.pop(name, None)

    queue, propose, registry, branch = (fixtures.Consult.queue, fixtures.Consult.propose,
                                         fixtures.Consult.registry, fixtures.Consult.branch)

    def review_new(self, driver='codex', counterpart='grok', base=None, extra=()):
        code, out, err = self.consult('new', '--with', counterpart, '--driver', driver, '--mode', 'review',
                                      '--title', 'T', *(('--base', base) if base else ()), *extra)
        self.assertEqual(code, 0, err)
        return Path(out.strip())

    def findings(self, run, side='counterpart'):
        return self.consult('findings', str(run), '--side', side)


class GrokGuards(GrokFixture, fixtures.Guards, unittest.TestCase):
    """The tripwire, timeout, cancellation and lock bracket Grok turns too."""


class GrokUnit(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ('CONSENSUS_GROK_MODEL', 'CONSENSUS_GROK_EFFORT'):
            os.environ.pop(name, None)

    def test_model_and_effort_work_like_the_other_providers(self):
        self.assertEqual(config.model_flags('grok'), [])
        os.environ['CONSENSUS_GROK_MODEL'] = 'auto-smart[optimize_for=intelligence]'
        os.environ['CONSENSUS_GROK_EFFORT'] = 'low'
        self.assertEqual(config.model_flags('grok'),
                         ['--model', 'auto-smart[optimize_for=intelligence]', '--effort', 'low'])
        os.environ['CONSENSUS_GROK_MODEL'] = 'grok 4'
        with self.assertRaisesRegex(consult.Failed, 'CONSENSUS_GROK_MODEL must be'):
            config.model_flags('grok')

    def test_auto_router_names(self):
        for name, auto in (('auto', True), ('auto-smart', True), ('AUTO-smart[x=y]', True), ('auto:fast', True),
                           ('autopilot', False), ('grok-4.6', False), ('claude-sonnet-5-5', False)):
            self.assertEqual(bool(config.GROK_AUTO_ROUTER.fullmatch(name)), auto, name)

    def test_env_is_isolated(self):
        os.environ.update(BUN_OPTIONS='--preload x', CLAUDECODE='1', ANTHROPIC_API_KEY='k', XAI_API_KEY='k')
        expected_sandbox = 'read-only' if consult.platform_policy.is_darwin() else 'off'
        env = grok.grok_env(Path('/s/root'))
        for key, value in config.GROK_ISOLATION.items():
            self.assertEqual(env[key], expected_sandbox if key == 'GROK_SANDBOX' else value)
        self.assertEqual(len([k for k in env if k.startswith(('GROK_CLAUDE_', 'GROK_CURSOR_'))]), 10)
        self.assertEqual(env['CONSENSUS_COUNTERPART'], '/s/root')
        self.assertEqual(env['GROK_SANDBOX'], expected_sandbox)
        for key in ('BUN_OPTIONS', 'CLAUDECODE', 'ANTHROPIC_API_KEY', 'XAI_API_KEY', 'PYTHONDONTWRITEBYTECODE'):
            self.assertNotIn(key, env)
        self.assertEqual(grok.grok_env(Path('/s'), verified=True)['PYTHONDONTWRITEBYTECODE'], '1')
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(consult.platform_policy, 'platform_kind', return_value='darwin'):
                d_env = grok.grok_env(Path('/s'), verified=True, scratch=tmp)
                self.assertEqual(d_env['GROK_SANDBOX'], 'read-only')
                self.assertEqual(d_env['TMPDIR'], str(consult.platform_policy.canonical_path(tmp)))
            for plat in ('linux', 'android'):
                with mock.patch.object(consult.platform_policy, 'platform_kind', return_value=plat):
                    other_env = grok.grok_env(Path('/s'), verified=True, scratch=tmp)
                    self.assertEqual(other_env['GROK_SANDBOX'], 'off')

    def test_argv_profiles_and_denies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'state'
            for plat, expect_sb in (('darwin', ['--sandbox', 'read-only']), ('linux', None), ('android', None)):
                with mock.patch.object(consult.platform_policy, 'platform_kind', return_value=plat):
                    for verified in (False, True):
                        argv = grok.grok_argv('/bin/grok', Path('/p'), None, 'u-1', verified, root)
                        joined = ' '.join(argv)
                        if expect_sb:
                            idx = argv.index('--sandbox')
                            self.assertEqual(argv[idx:idx + 2], expect_sb)
                        else:
                            self.assertNotIn('--sandbox', joined)
                        for forbidden in ('--trust', '--json-schema', '--system-prompt', '--add-dir', '--allow ',
                                          '--permission-mode', 'spawn_subagent', 'list_dir'):
                            self.assertNotIn(forbidden, joined)
                        for flag in ('--no-wait-for-background', '--no-subagents', '--no-plan', '--disable-web-search'):
                            self.assertIn(flag, argv)
                        self.assertEqual(argv[argv.index('--tools') + 1],
                                         'read_file,grep,glob' + (',run_terminal_cmd' if verified else ''))
                        self.assertEqual(argv[argv.index('--disallowed-tools') + 1], 'search_tool,use_tool')
                        self.assertEqual('--always-approve' in argv, verified)
                        denies = [argv[i + 1] for i, arg in enumerate(argv) if arg == '--deny']
                        for tool in ('Read', 'Grep', 'Glob'):  # Every turn, verified ones too (R4a).
                            self.assertIn(f'{tool}({root}/**)', denies)
                            self.assertIn(f'{tool}({Path.home().resolve()}/.grok/agent-host/**)', denies)
                            self.assertIn(f'{tool}({Path.home().resolve()}/.grok/sessions/**)', denies)
                        for rule in ('Bash(git push*)', 'Bash(*consult.py*)', 'MCPTool(*)'):
                            self.assertIn(rule, denies)
                        self.assertFalse(any('skills' in rule for rule in denies))
                        self.assertEqual(argv[-2:], ['-s', 'u-1'])
                    self.assertEqual(grok.grok_argv('/bin/grok', Path('/p'), 'u-2', None, False, root)[-2:], ['-r', 'u-2'])
            for bad in ('st*ate', 'st[a]te', 'st(a)te', 'a,b', 'a\\b', 'wh?'):
                with self.assertRaisesRegex(consult.Failed, 'permission-rule syntax'):
                    grok.deny_rules(Path(tmp) / bad)

    def test_texts_do_not_offer_glob(self):
        # grok-4.6 is not offered glob; asked to glob it invented results. The allowlist keeps it.
        for text in (config.GROK_REVIEW, config.GROK_REVIEW_GUIDANCE):
            self.assertNotIn('glob', text.lower())
        self.assertIn('glob', config.GROK_TOOLS.split(','))
        self.assertIn('Glob', config.GROK_READ_TOOLS)

    def test_home_denials_name_the_resolved_home(self):
        # Grok does not resolve symlinks in rule text: in live grok-4.6 turns a rule spelled
        # through a symlinked HOME never denied reads through the resolved path.
        with tempfile.TemporaryDirectory() as tmp:
            real, link = Path(tmp) / 'real', Path(tmp) / 'link'
            real.mkdir()
            link.symlink_to(real, target_is_directory=True)
            with mock.patch.object(grok.Path, 'home', return_value=link):
                rules = grok.deny_rules(Path(tmp) / 'state')
            denies = [rules[i + 1] for i, arg in enumerate(rules) if arg == '--deny']
            for relative in config.GROK_DENIED_HOME:
                for tool in config.GROK_READ_TOOLS:
                    self.assertIn(f'{tool}({real.resolve()}/{relative})', denies)
            self.assertFalse([rule for rule in denies if str(link) in rule], denies)

    def test_private_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.umask(0)
            try:
                stage = grok.Staging(Path(tmp) / 'repo', Path(tmp) / 'state')
                try:
                    self.assertEqual(stage.root.stat().st_mode & 0o777, 0o700)
                    copy = stage.write('context/diff', b'private')
                    stage.seal()
                    for directory in (stage.root, copy.parent):
                        self.assertEqual(directory.stat().st_mode & 0o777, 0o500)
                    self.assertEqual(copy.stat().st_mode & 0o777, 0o400)
                    # Watch the inode across unlink even on Android, where hard links may be unavailable.
                    witness = self.enterContext(copy.open('rb'))
                    self.assertEqual(witness.read(), b'private')
                    stage.check()
                finally:
                    stage.cleanup()
            finally:
                os.umask(old)
            self.assertFalse(stage.root.exists())
            self.assertEqual(os.fstat(witness.fileno()).st_mode & 0o777, 0o400)

    def test_staging_rejects_non_regular_files_before_reading(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / 'outside'
            outside.write_bytes(b'original')
            outside.chmod(0o644)
            for kind in ('fifo', 'symlink', 'root-link'):
                with self.subTest(kind=kind):
                    stage = grok.Staging(base / 'repo', base / 'state')
                    try:
                        target = stage.write('prompt.md', b'original')
                        stage.seal()
                        stage.check()
                        stage.root.chmod(0o700)
                        target.unlink()
                        if kind == 'fifo':
                            os.mkfifo(target)
                        elif kind == 'symlink':
                            target.symlink_to(outside)
                        else:
                            stage.root.rmdir()
                            stage.root.symlink_to(base)
                        # A regression must fail immediately rather than wait for a FIFO writer.
                        with mock.patch.object(Path, 'read_bytes', side_effect=AssertionError('unsafe read')):
                            with self.assertRaisesRegex(consult.Failed, 'changed its staged run files'):
                                stage.check()
                    finally:
                        stage.cleanup()
                    self.assertFalse(stage.root.exists())
                    self.assertEqual(outside.stat().st_mode & 0o777, 0o644)

    def test_staging_avoids_state_even_via_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo, state, link = base / 'repo', base / 'state', base / 'link'
            nested = state / 'tmp'
            nested.mkdir(parents=True)
            link.symlink_to(nested)
            (base / 'tmp').mkdir()
            for path in (nested, link):
                with self.subTest(path=path), mock.patch.dict(os.environ, TMPDIR=str(path), PREFIX=str(base)):
                    stage = grok.Staging(repo, state)
                    try:
                        self.assertEqual(stage.root.parent, base / 'tmp')
                    finally:
                        stage.cleanup()
                    self.assertEqual(os.environ['TMPDIR'], str(path))
                    self.assertEqual(list(nested.iterdir()), [])

            # Keep the linked helper's search order, substituting a disposable final /tmp.
            last = base / 'last'
            last.mkdir()
            with mock.patch.dict(os.environ, TMPDIR=str(link), PREFIX=str(state)), \
                    mock.patch.object(tempfile, 'gettempdir', return_value=str(nested)), \
                    mock.patch.object(grok.check_env, 'Path', side_effect=lambda p: last if p == '/tmp' else Path(p)):
                stage = grok.Staging(repo, state)
                try:
                    self.assertEqual(stage.root.parent, last)
                finally:
                    stage.cleanup()
                self.assertEqual(os.environ['TMPDIR'], str(link))
                self.assertEqual(list(nested.iterdir()), [])
            repo.mkdir()
            for denied in (nested, repo):
                with self.subTest(denied=denied), mock.patch.object(
                        grok.check_env, 'scratch', side_effect=lambda **kw: tempfile.TemporaryDirectory(dir=denied)):
                    with self.assertRaisesRegex(consult.Failed, 'TMPDIR'):
                        grok.Staging(repo, state)
                    self.assertEqual(list(denied.iterdir()), [])

    def test_elf_grok_is_refused_on_android(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'grok'
            for content, refused in ((b'\x7fELF\x02\x01', True), (b'#!/bin/sh\nexec agent-host "$@"\n', False)):
                path.write_bytes(content)
                path.chmod(0o755)
                with mock.patch.object(grok, 'android', return_value=True):
                    if refused:
                        with self.assertRaisesRegex(consult.Failed, 'ELF binary'):
                            grok.executable({'PATH': tmp})
                    else:
                        self.assertEqual(grok.executable({'PATH': tmp}), str(path))
                with mock.patch.object(grok, 'android', return_value=False):
                    self.assertEqual(grok.executable({'PATH': tmp}), str(path))

            repo = Path(tmp) / 'repo'
            wrapper, other = Path(tmp) / 'bin/grok', repo / 'bin/grok'
            for launcher, data in ((wrapper, b'#!/bin/sh\n'), (other, b'\x7fELF')):
                launcher.parent.mkdir(parents=True)
                launcher.write_bytes(data)
                launcher.chmod(0o755)
            previous = Path.cwd()
            try:
                with mock.patch.object(grok, 'android', return_value=True):
                    os.chdir(tmp)
                    selected = Path(grok.executable({'PATH': 'bin'}))
                    os.chdir(repo)
                    self.assertTrue(selected.is_absolute())
                    self.assertTrue(selected.samefile(wrapper))
                    with self.assertRaisesRegex(consult.Failed, 'ELF binary'):
                        grok.executable({'PATH': 'bin'})
            finally:
                os.chdir(previous)

    def stream(self, *middle, session='s-1', result=True, model='grok-4.6', text='answer'):
        events = [{'type': 'system', 'subtype': 'init', 'session_id': session, 'model': model, 'cwd': '/r'},
                  *middle,
                  {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': text}]}, 'session_id': session}]
        if result:
            events.append({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'x' + text,
                           'session_id': session})
        return '\n'.join(json.dumps(e) for e in events) + '\n'

    def test_stream_acceptance(self):
        self.assertEqual(len(grok.accepted(self.stream(), '', 's-1')), 3)
        for err in ('warning: --tools entry "list_dir" names no tool', 'warning: AwaitShell, X name no tool'):
            with self.assertRaisesRegex(consult.Failed, 'ignored a tool restriction'):
                grok.accepted(self.stream(), err, 's-1')
        cases = [(self.stream(result=False), 'exactly one terminal result'),
                 (self.stream(), 'expected s-2'),
                 (self.stream({'type': 'error', 'message': 'quota'}), 'reported an error: quota'),
                 (self.stream({'type': 'compact', 'session_id': 's-1'}), 'unsupported event types'),
                 ('not json\n', 'malformed or truncated NDJSON')]
        for out, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(consult.Failed, message):
                grok.accepted(out, '', 's-2' if message == 'expected s-2' else 's-1')
        failed = self.stream().replace('"is_error": false', '"is_error": true')
        with self.assertRaisesRegex(consult.Failed, 'turn failed'):
            grok.accepted(failed, '', 's-1')

    def test_resent_model_calls_are_accepted(self):
        """Grok's own retry lines pass; every other acceptance check still applies to them."""
        self.assertEqual(len(grok.accepted(self.stream(assistant('part'), retry()), '', 's-1')), 5)
        self.assertEqual(len(grok.accepted(self.stream(retry(), retry(attempt=2), retry(attempt=3)), '', 's-1')), 6)
        cases = [(self.stream({'type': 'compact', 'session_id': 's-1'}), 'unsupported event types'),
                 (self.stream(retry(), {'type': 'compact', 'session_id': 's-1'}), r"unsupported event types \['compact'\]"),
                 (self.stream(retry(), result=False), 'exactly one terminal result'),
                 (self.stream(retry()).replace('"is_error": false', '"is_error": true'), 'turn failed'),
                 (self.stream(retry('s-9')), 'expected s-1'),
                 (self.stream(retry(), {'type': 'error', 'message': 'quota', 'session_id': 's-1'}),
                  'reported an error: quota')]
        for out, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(consult.Failed, message):
                grok.accepted(out, '', 's-1')

    def test_answer_is_the_final_assistant_message(self):
        events = grok.accepted(self.stream(*read_call('r', '/x'), text='{"a": 1}'), '', 's-1')
        self.assertEqual(grok.final_message(events), '{"a": 1}')

    def test_text_before_a_resend_is_never_the_answer(self):
        """The held text Grok flushes before a retry line belongs to a failed or discarded call."""
        events = grok.accepted(self.stream(assistant('{"a": 0}'), retry(), *read_call('r', '/x'),
                                           text='{"a": 1}'), '', 's-1')
        self.assertEqual(grok.final_message(events), '{"a": 1}')
        events = [{'type': 'system', 'subtype': 'init', 'session_id': 's-1'}, assistant('{"a": 0}'), retry(),
                  assistant('{"a": 1}'), retry(attempt=2), {'type': 'result', 'subtype': 'success'}]
        self.assertEqual(grok.final_message(events), '')
        self.assertEqual(grok.final_message(events[:4]), '{"a": 1}')
        with self.assertRaisesRegex(consult.Failed, 'malformed assistant message'):
            grok.final_message([retry(), {'type': 'assistant', 'message': {'content': 'x'}}])

    def test_tool_profile_audit(self):
        read_only = [*read_call('r', '/x'), *function_call('g', 'grep'), *function_call('l', 'glob')]
        grok.audit(read_only, verified=False)
        grok.audit([*read_only, *shell_call('s', 'ls', SUCCESS), *function_call('o', 'get_command_or_subagent_output')],
                   verified=True)
        listing = function_call('l', 'list_dir')
        for verified in (False, True):
            for events in (listing, function_call('a', 'spawn_subagent'), function_call('b', 'search_tool'),
                           function_call('c', 'use_tool'), function_call('d', 'edit_file'),
                           [{'type': 'tool_call', 'call_id': 'e', 'tool_call': {'editToolCall': {}}}]):
                with self.subTest(verified=verified, events=events[-1]), \
                        self.assertRaisesRegex(consult.Failed, 'outside this turn'):
                    grok.audit(events, verified)
        self.assertIn('unsupported Grok tool: list_dir', capture.command_events('grok', listing)['limitations'])
        with self.assertRaisesRegex(consult.Failed, 'outside this turn'):
            grok.audit(shell_call('s', 'ls', SUCCESS), verified=False)
        with self.assertRaisesRegex(consult.Failed, 'outside this turn'):
            grok.audit(function_call('o', 'get_command_or_subagent_output'), verified=False)

    def test_json_extraction(self):
        whole = '{"revision": 1, "items": []}'
        cases = [(whole, whole), ('  ' + whole + '\n', whole), (f'```json\n{whole}\n```', whole),
                 (f'```\n{whole}\n```', whole), (f'Here it is:\n{whole}', None), (f'{whole}\n{whole}', None),
                 (f'```json\n{whole}\n```\n```json\n{whole}\n```', None), (f'{whole} trailing', None),
                 ('[1, 2]', None)]
        inner = json.dumps({'body': 'Use:\n```suggestion\nx\n```'})
        cases.append((f'```json\n{inner}\n```', inner))  # A fence inside a JSON string stays inside.
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(grok.answer_json(text), expected or text)

    def test_model_record(self):
        def record(model, explicit=None):
            with mock.patch.dict(os.environ, {'CONSENSUS_GROK_MODEL': explicit} if explicit else {}):
                return grok.model_record([{'type': 'system', 'subtype': 'init', **({'model': model} if model else {})}])
        self.assertEqual(record('auto-smart'), {'model': 'auto-smart', 'explicit': None, 'auto_router': True})
        self.assertEqual(record('grok-4.6', 'grok-4.6'), {'model': 'grok-4.6', 'explicit': 'grok-4.6',
                                                         'auto_router': False})
        self.assertTrue(record('auto-smart', 'auto-smart')['auto_router'])
        self.assertEqual(record(None)['model'], 'unknown')
        self.assertEqual(record(7)['model'], 'unknown')

    def test_model_note(self):
        note = rendering.grok_model_note
        self.assertEqual(note({}), '')
        self.assertIn('auto-routing', note({'grok_models': [{'model': 'auto-smart', 'auto_router': True}]}))
        self.assertEqual(note({'grok_models': [{'model': 'grok-4.6', 'explicit': None, 'auto_router': False}]}), '')
        self.assertIn('auto-routing', note({'grok_models': [{'model': 'unknown', 'explicit': None,
                                                             'auto_router': False}]}))
        self.assertEqual(note({'grok_models': [{'model': 'unknown', 'explicit': 'grok-4.6',
                                                'auto_router': False}]}), '')

    def test_capture_shapes(self):
        events = [{'type': 'system', 'subtype': 'init', 'cwd': '/repo'},
                  *shell_call('1', 'git status', SUCCESS), *shell_call('2', 'false', FAILURE),
                  *shell_call('3', 'sleep 400', BACKGROUND), *shell_call('4', 'git push origin feature', DENIED),
                  *shell_call('5', 'seq 1 300000', TRUNCATED), *read_call('6', '/x'),
                  *function_call('7', 'get_command_or_subagent_output')]
        found = capture.command_events('grok', events)
        status = {c['id']: (c['status'], c['exit_code']) for c in found['commands']}
        self.assertEqual(status, {'1': ('completed', 0), '2': ('completed', 1), '3': ('background', None),
                                  '4': ('denied', None), '5': ('completed', 0)})
        self.assertEqual(found['limitations'], [])
        self.assertTrue(next(c for c in found['commands'] if c['id'] == '5')['metadata']['outputTruncated'])
        self.assertEqual({c['cwd'] for c in found['commands']}, {'/repo'})
        self.assertNotIn('aborted', found['commands'][1]['metadata'])
        for reason in ('timeout', 'user'):
            with self.subTest(reason=reason):
                failure = {'exitCode': -1, 'aborted': True, 'abortReason': reason}
                result = {'failure': failure, 'isBackground': False}
                aborted = capture.command_events('grok', shell_call('a', 'test', result))
                record, = aborted['commands']
                self.assertEqual((record['status'], record['exit_code']), ('uncompleted', None))
                self.assertTrue(record['metadata']['aborted'])
                self.assertEqual(record['metadata']['abortReason'], reason)
                self.assertTrue(aborted['limitations'])
                self.assertFalse(capture.has_execution([aborted]))
                self.assertTrue(capture.has_execution([aborted, found]))
        incomplete = [{'success': {'command': 'x'}}, {'failure': {'command': 'x'}, 'isBackground': False},
                      {'success': {'command': 'x'}, 'isBackground': None}, {'aborted': {}}, None]
        for result in incomplete:
            with self.subTest(result=result):
                found = capture.command_events('grok', shell_call('9', 'x', result))
                self.assertEqual(found['commands'][0]['status'], 'uncompleted')
                self.assertTrue(found['limitations'])
                self.assertFalse(capture.has_execution([{'limitations': found['limitations'], **found}]))
        started_only = capture.command_events('grok', shell_call('9', 'x', SUCCESS)[:1])
        self.assertEqual(started_only['commands'][0]['status'], 'uncompleted')
        unknown = capture.command_events('grok', function_call('8', 'search_tool'))
        self.assertIn('unsupported Grok tool: search_tool', unknown['limitations'])
        with self.assertRaisesRegex(consult.Failed, 'no execution capture for agy'):
            capture.command_events('agy', [])

    def test_capture_ignores_resends_and_still_flags_unknown_events(self):
        resent = capture.command_events('grok', [retry(), *shell_call('1', 'git status', SUCCESS), retry(attempt=2)])
        self.assertEqual(resent['limitations'], [])
        self.assertEqual([c['status'] for c in resent['commands']], ['completed'])
        self.assertTrue(capture.has_execution([resent]))
        for event, kind in (({'type': 'compact'}, 'compact'), ({'type': 'system', 'subtype': 'status'}, 'system')):
            with self.subTest(kind=kind):
                found = capture.command_events('grok', [event, *shell_call('1', 'git status', SUCCESS)])
                self.assertEqual(found['limitations'], [f'unsupported Grok event: {kind}'])
                self.assertFalse(capture.has_execution([found]))
        self.assertEqual(config.GROK_PLAIN_EVENTS, config.GROK_EVENTS - {'system', 'tool_call'})
        self.assertIs(grok.EVENTS, config.GROK_EVENTS)

    def test_validator_calls_earn_no_credit(self):
        validator = ('/c/grok_check.py', '/s/answer-spec.json')

        def checker(flags, paths=validator, redirect="<<'JSON'\n{}\nJSON"):
            return shlex.join(['python3', *flags.split(), *paths]) + ' ' + redirect

        exact = checker('-I -B')
        eof = checker('-I -B', redirect='<<EOF\n{}\nEOF')
        other = ['git status && ' + exact, exact + '\ngit status', exact + '\nJSON\nrm -rf x\nJSON',
                 checker('-IB', ('/c/grok_check.py', '/t/answer-spec.json')), checker('-IB -O'),
                 checker('-B'), eof + '\ngit status\nEOF', eof + '\nWRONG']
        quoted = ("/c's folder/grok_check.py", "/s's folder/answer-spec.json")
        for flags in ('-I -B', '-B -I', '-IB', '-BI'):
            for paths, redirect in ((validator, "<<'JSON'\n{}\nJSON"), (validator, '<<EOF\n{}\nEOF'),
                                    (quoted, "<<'JSON'\n{}\nJSON\n"), (quoted, "<<'EOF'\n{}\nEOF\n"),
                                    (quoted, '<<"END_DRAFT"\nJSON\nEND_DRAFT'),
                                    (quoted, "< '/s/draft answer.json'")):
                command = checker(flags, paths, redirect)
                with self.subTest(command=command):
                    found = capture.command_events('grok', shell_call('v', command, SUCCESS), validator=paths)
                    self.assertEqual(found['commands'][0]['status'], 'validator')
                    self.assertFalse(capture.has_execution([found]))
        for command in other:
            with self.subTest(command=command):
                found = capture.command_events('grok', shell_call('v', command, SUCCESS), validator=validator)
                self.assertEqual(found['commands'][0]['status'], 'completed')
                self.assertTrue(capture.has_execution([{**found}]))

    def test_usage(self):
        out = json.dumps({'type': 'result', 'duration_ms': 9, 'usage': {
            'inputTokens': 11, 'outputTokens': 5, 'cacheReadTokens': 3, 'cacheWriteTokens': 1, 'reasoningTokens': 2}})
        self.assertEqual(consult.metrics.usage('grok', out), {
            'uncached_input_tokens': 11, 'cache_write_tokens': 1, 'cache_read_tokens': 3, 'output_tokens': 5,
            'session_cumulative_cost_usd': None, 'native_duration_ms': 9})

    def test_antigravity_review_prompt_is_unchanged(self):
        self.assertEqual(consult.antigravity.REVIEW_PROMPT_SHA,
                         'bd4a94597d8ea6917bd70995f6aec3d13bbce5cda99babf523db2490af3ac967')
        self.assertNotEqual(grok.REVIEW_PROMPT_SHA, consult.antigravity.REVIEW_PROMPT_SHA)
        self.assertNotIn('answer field', config.GROK_REVIEW)
        self.assertNotIn('You cannot search', config.GROK_REVIEW)

    def test_runtime_sources_cover_the_grok_modules(self):
        names = {path.name for path in consult.metrics.runtime_sources(Path(consult.__file__).resolve().parents[1])}
        self.assertTrue({'grok.py', 'grok_check.py', 'consult.py'} <= names, names)


class GrokCheck(unittest.TestCase):
    """The in-turn validator: the engine's checks, no run state, no lock."""

    def spec(self, tmp, schema, kind, ids=('1',), **state):
        spec = {'version': 1, 'schema': schema, 'kind': kind, 'counterpart': 'grok', 'ids': list(ids), 'history': [],
                'state': {'mode': 'review', 'format': config.REVIEW_FORMAT, 'verify': True, 'revision': 2,
                          'plan_sha': 'abc', **state}}
        path = Path(tmp) / 'answer-spec.json'
        path.write_text(json.dumps(spec))
        return path

    def run_check(self, spec, draft):
        return subprocess.run([sys.executable, '-I', '-B', str(CHECKER), str(spec)], input=draft, text=True,
                              capture_output=True, cwd=tempfile.gettempdir())

    def test_review_answers(self):
        good = fixtures.answer({'1': 'retain'}, checks={'1': 'static'})['text']
        with tempfile.TemporaryDirectory() as tmp:
            spec = self.spec(tmp, config.REVIEW_VERIFY_ANSWER, 'review')
            ok = self.run_check(spec, json.dumps({'revision': 2, 'proposal_sha': 'abc', **good}))
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            for draft, message in ((json.dumps({'revision': 1, 'proposal_sha': 'abc', **good}), 'revision 1'),
                                   (json.dumps({'revision': 2, 'proposal_sha': 'abc', 'items': [], 'additions': []}),
                                    "missing ['1']"),
                                   ('prose {', 'not a single JSON object'),
                                   (json.dumps({'revision': 2}), 'missing')):
                with self.subTest(message=message):
                    bad = self.run_check(spec, draft)
                    self.assertEqual(bad.returncode, 1)
                    self.assertIn(message, bad.stdout)

    def test_fenced_draft_passes_like_the_engine(self):
        good = fixtures.answer({'1': 'retain'}, checks={'1': 'static'})['text']
        with tempfile.TemporaryDirectory() as tmp:
            spec = self.spec(tmp, config.REVIEW_VERIFY_ANSWER, 'review')
            draft = json.dumps({'revision': 2, 'proposal_sha': 'abc', **good})
            ok = self.run_check(spec, f'```json\n{draft}\n```')
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)

    def test_assessments_and_plain_schemas(self):
        item = {'id': '1', 'disposition': 'withdraw', 'reason': 'r', 'evidence': 'e', 'check': 'static',
                'closure': '', 'duplicate_of': '', 'recurrence_of': '', 'unresolved_prerequisite': ''}
        with tempfile.TemporaryDirectory() as tmp:
            spec = self.spec(tmp, config.ASSESSMENT, 'assessment', mode='respond', format=config.RESPOND_FORMAT)
            bad = self.run_check(spec, json.dumps({'items': [item], 'additions': []}))
            self.assertEqual(bad.returncode, 1)
            self.assertIn('withdraw needs a closure', bad.stdout)
            ok = self.run_check(spec, json.dumps({'items': [{**item, 'closure': 'refuted'}], 'additions': []}))
            self.assertEqual(ok.returncode, 0, ok.stdout)
            spec = self.spec(tmp, config.INVENTORY, 'schema')
            self.assertEqual(self.run_check(spec, json.dumps({'clean': True, 'candidates': []})).returncode, 0)
            self.assertEqual(self.run_check(spec, json.dumps({'clean': 'yes', 'candidates': []})).returncode, 1)

    def test_it_opens_no_run_state(self):
        good = fixtures.answer({'1': 'retain'}, checks={'1': 'static'})['text']
        with tempfile.TemporaryDirectory() as tmp:
            spec = self.spec(tmp, config.REVIEW_VERIFY_ANSWER, 'review')
            for name in ('lock', 'proposal.json', 'initial-proposal.json', 'state.json'):
                (Path(tmp) / name).write_text('{}')
            opened = []
            code = ("import sys, runpy\n"
                    "sys.addaudithook(lambda e, a: e == 'open' and print('OPEN', a[0], file=sys.stderr))\n"
                    f"sys.argv = [{str(CHECKER)!r}, {str(spec)!r}]\n"
                    f"runpy.run_path({str(CHECKER)!r}, run_name='__main__')\n")
            result = subprocess.run([sys.executable, '-I', '-B', '-c', code], text=True, capture_output=True,
                                    input=json.dumps({'revision': 2, 'proposal_sha': 'abc', **good}))
            self.assertEqual(result.returncode, 0, result.stderr)
            opened = [line.split(' ', 1)[1] for line in result.stderr.splitlines() if line.startswith('OPEN ')]
            self.assertIn(str(spec), opened)
            self.assertFalse([path for path in opened if path.startswith(tmp) and path != str(spec)], opened)


class GrokConsult(GrokFixture, unittest.TestCase):
    def plan_run(self, extra=()):
        code, out, err = self.consult('new', '--with', 'grok', '--driver', 'claude', '--mode', 'plan',
                                      '--title', 'T', *extra)
        self.assertEqual(code, 0, err)
        run = Path(out.strip())
        (run / 'plan.md').write_text('1. do a\n2. do b\n')
        return run

    def test_plan_turn_flags_env_prompt_and_staging(self):
        run = self.plan_run()
        self.script('grok', {'text': fixtures.verdict(), 'fence': True})
        code, out, err = self.consult('review', str(run))
        self.assertEqual(code, 0, out + err)
        call, = self.calls('grok')
        argv, prompt = call['argv'], call['prompt']
        self.assertIn('-s', argv)
        self.assertNotIn('--always-approve', argv)
        self.assertEqual(argv[argv.index('--tools') + 1], 'read_file,grep,glob')
        self.assertEqual(call['stdin'], '')
        self.assertEqual(call['env']['CONSENSUS_COUNTERPART'], str(run.parent.resolve()))
        self.assertNotIn('BUN_OPTIONS', call['env'])
        self.assertIn('Do not use the consensus skill', prompt)
        self.assertIn('consensus answer instructions v1', prompt)
        self.assertIn(json.dumps(config.VERDICT), prompt)
        self.assertNotIn('grok_check.py', prompt)  # Read-only turns have no shell to run it.
        # Run files are read from the staged copies, never from the denied state root.
        self.assertNotIn(str(run.resolve()), prompt)
        self.assertIn(call['staging'] + '/context', prompt)
        self.assertEqual(set(call['staged']), {'prompt.md', 'context/status.txt', 'context/diff.txt', 'context/log.txt'})
        self.assertEqual(call['writable'], [])
        self.assertFalse(Path(call['staging']).exists())
        state = self.state(run)
        self.assertEqual(state['thread'], argv[argv.index('-s') + 1])
        self.assertEqual(state['grok_models'], [{'model': 'grok-4.6', 'explicit': None, 'auto_router': False,
                                                 'side': 'counterpart', 'phase': 'review'}])
        self.assertNotIn('auto-routing', err)

    def test_metrics_measure_the_prompt_file(self):
        run = self.plan_run()
        self.script('grok', {'text': fixtures.verdict()})
        code, out, err = self.consult('review', str(run))
        self.assertEqual(code, 0, out + err)
        call, = self.calls('grok')
        self.assertEqual(call['stdin'], '')
        records = [json.loads(line) for line in (run / 'metrics.jsonl').read_text().splitlines()]
        calls = [r for r in records if r.get('event') in ('provider-call-start', 'provider-call')]
        self.assertEqual(len(calls), 2, records)
        for record in calls:
            self.assertEqual(record['prompt_bytes'], len(call['prompt'].encode()))
            self.assertGreater(record['prompt_bytes'], 0)

    def test_hook_inspection_precedes_model_calls(self):
        fake = self.home / 'fake'
        row = {'event': 'session_start', 'hookType': 'command', 'target': 'private command',
               'source': {'type': 'user'}, 'waitsForFolderTrust': True}
        disabled = {**row, 'disabled': True, 'vendor': 'claude', 'compatibilityStatus': 'disabled'}
        self.script('grok', {'text': fixtures.verdict()})
        bad = [{'hooks': [{**row, 'source': {'type': source}}]} for source in ('user', 'project', 'policy')]
        bad += [{}, {'hooks': None}, {'hooks': [{'disabled': True}]}, {'hooks': [{**row, 'disabled': 1}]},
                {'hooks': [], 'loadErrors': ['private error']}, 'private malformed', None]
        for data in bad:
            with self.subTest(data=data):
                if data is None:
                    (fake / 'inspect-fails').touch()
                    data = {'hooks': []}
                (fake / 'inspect.json').write_text(data if isinstance(data, str) else json.dumps(data))
                code, out, err = self.consult('review', str(self.plan_run()))
                self.assertEqual(code, 1, out + err)
                self.assertIn('Grok hooks', err)
                self.assertNotIn('private', out + err)
                self.assertEqual(self.calls('grok'), [])
        (fake / 'inspect-fails').unlink()
        (fake / 'inspect.json').write_text(json.dumps({'hooks': [disabled]}))
        code, out, err = self.consult('review', str(self.plan_run()))
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(self.calls('grok')), 1)

    def test_resume_uses_the_session(self):
        run = self.plan_run()
        self.script('grok', {'text': fixtures.verdict(overall='object', positions=('agree', 'object'))},
                    {'text': fixtures.verdict(revision=2)})
        self.assertEqual(self.consult('review', str(run))[0], 3)
        (run / 'plan.md').write_text('1. do a\n2. do b better\n')
        code, out, err = self.consult('review', str(run))
        self.assertEqual(code, 0, out + err)
        first, second = self.calls('grok')
        self.assertEqual(second['argv'][second['argv'].index('-r') + 1], first['argv'][first['argv'].index('-s') + 1])
        self.assertNotIn('-s', second['argv'])

    def test_auto_router_warning_reaches_every_surface(self):
        for explicit, model, warned in ((None, 'auto-smart', True), ('auto-smart', 'auto-smart', True),
                                        ('grok-4.6', 'grok-4.6', False), (None, None, True)):
            with self.subTest(explicit=explicit, model=model):
                if explicit:
                    self.env['CONSENSUS_GROK_MODEL'] = explicit
                else:
                    self.env.pop('CONSENSUS_GROK_MODEL', None)
                run = self.plan_run()
                self.script('grok', {'text': fixtures.verdict(), **({'model': model} if model else {'model': ''})})
                code, out, err = self.consult('review', str(run))
                self.assertEqual(code, 0, out + err)
                surfaces = {'stderr': err, 'transcript': (run / 'transcript.md').read_text(),
                            'outcome': (run / 'outcome.md').read_text(), 'status': self.consult('status', str(run))[1]}
                for name, text in surfaces.items():
                    self.assertEqual('auto-routing' in text, warned, name)
                self.assertNotIn('auto-routing', out)
                self.assertEqual(err.count('auto-routing'), 1 if warned else 0)

    def test_invalid_answers_use_the_ordinary_retry(self):
        run = self.plan_run()
        self.script('grok', {'text': 'Here is my verdict: ' + json.dumps(fixtures.verdict())})
        code, _, err = self.consult('review', str(run))
        self.assertEqual(code, 1)
        self.assertIn('invalid', err)
        self.assertEqual(self.state(run)['grok_models'][0]['model'], 'grok-4.6')

    def test_a_resent_model_call_still_answers(self):
        """A turn in which Grok resent a model call is an ordinary answer, never the text it discarded."""
        run = self.plan_run()
        discarded = json.dumps(fixtures.verdict(overall='object', positions=('agree', 'object')))
        self.script('grok', {'text': fixtures.verdict(), 'events': [assistant(discarded, None), retry(None)]})
        code, out, err = self.consult('review', str(run))
        self.assertEqual(code, 0, out + err)
        state = self.state(run)
        self.assertEqual(state.get('plan_invalid', 0), 0)
        self.assertEqual([m['model'] for m in state['grok_models']], ['grok-4.6'])
        self.assertIsNotNone(state['thread'])

    def test_a_resend_with_no_answer_after_it_fails(self):
        run = self.plan_run()
        lines = [{'type': 'system', 'subtype': 'init', 'session_id': '{session}', 'model': 'grok-4.6', 'cwd': '/r'},
                 assistant(json.dumps(fixtures.verdict()), '{session}'), retry('{session}'),
                 {'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'x', 'session_id': '{session}'}]
        self.script('grok', {'text': '', 'raw': '\n'.join(json.dumps(line) for line in lines)},
                    {'text': fixtures.verdict()})
        code, _, err = self.consult('review', str(run))
        self.assertEqual(code, 1, err)
        self.assertIn('returned an empty answer', err)
        state = self.state(run)
        self.assertIsNone(state['thread'])
        self.assertEqual(state['status'], 'open')
        self.assertNotIn('grok_models', state)
        code, out, err = self.consult('review', str(run))  # The run stays usable.
        self.assertEqual(code, 0, out + err)

    def test_turn_failures(self):
        cases = [({'stderr': 'warning: --tools entry "x" names no tool'}, 'ignored a tool restriction'),
                 ({'events': function_call('a', 'spawn_subagent')}, "'spawn_subagent', outside"),
                 ({'events': shell_call('s', 'touch /tmp/x', SUCCESS)}, 'shellToolCall, outside'),
                 ({'no_result': True}, 'exactly one terminal result'),
                 ({'raw': json.dumps({'type': 'error', 'message': 'session not found'}), 'exit': 1},
                  'grok exited 1: session not found'),
                 ({'session': 'other'}, 'expected'),
                 ({'tamper': 'context/status.txt'}, 'changed its staged run files')]
        for spec, message in cases:
            with self.subTest(message=message):
                run = self.plan_run()
                self.script('grok', {'text': fixtures.verdict(), **spec})
                code, _, err = self.consult('review', str(run))
                self.assertEqual(code, 1, err)
                self.assertIn(message, err)
                state = self.state(run)
                self.assertIsNone(state['thread'])
                self.assertEqual(state['status'], 'open')
                self.assertNotIn('grok_models', state)
                self.assertNotIn('grok_turn_model', state)

    def test_driver_marker_and_explicit_counterpart(self):
        env = {k: v for k, v in self.env.items() if k not in ('CLAUDECODE', 'CODEX_THREAD_ID')}
        with mock.patch.dict(os.environ, {**env, 'GROK_SESSION_ID': 'g'}, clear=True):
            self.assertEqual(consult.driver(), 'grok')
        with mock.patch.dict(os.environ, {**env, 'GROK_SESSION_ID': 'g', 'CLAUDECODE': '1'}, clear=True):
            self.assertIsNone(consult.driver())
        code, _, err = self.consult('new', '--driver', 'grok', '--mode', 'plan', '--title', 'T')
        self.assertEqual(code, 2)
        self.assertIn('needs an explicit --with', err)
        code, _, err = self.consult('new', '--mode', 'plan', '--title', 'T',
                                    env={**self.env, 'GROK_SESSION_ID': 'g'})
        self.assertEqual(code, 2)
        self.assertIn('needs an explicit --with', err)
        for counterpart in ('claude', 'codex'):
            code, out, err = self.consult('new', '--driver', 'grok', '--with', counterpart, '--mode', 'plan',
                                          '--title', 'T')
            self.assertEqual(code, 0, err)
            self.assertEqual(self.state(Path(out.strip()))['driver'], 'grok')
        self.assertEqual(self.consult('new', '--driver', 'grok', '--with', 'grok', '--mode', 'plan',
                                      '--title', 'T')[0], 2)

    def test_recursion_guard_refuses_mutating_verbs_on_the_same_root(self):
        run = self.plan_run()
        root = str(run.parent)
        inside = {**self.env, 'CONSENSUS_COUNTERPART': root}
        for args in (('new', '--with', 'codex', '--driver', 'claude', '--mode', 'plan', '--title', 'T'),
                     ('review', str(run)), ('ask', str(run))):
            code, _, err = self.consult(*args, env=inside)
            self.assertEqual(code, 1, args)
            self.assertIn('inside a consensus turn on the same state root', err)
        for args in (('status', str(run)), ('list',)):
            self.assertEqual(self.consult(*args, env=inside)[0], 0, args)
        isolated = {**inside, 'XDG_STATE_HOME': str(self.home / 'other-state')}
        alias = self.home / 'alias'
        alias.symlink_to(run)
        for target in (run, alias):
            code, _, err = self.consult('review', str(target), env=isolated)
            self.assertEqual(code, 1)
            self.assertIn('inside a consensus turn on the same state root', err)
            self.assertIn(root, err)
        outside = {**self.env, 'XDG_STATE_HOME': isolated['XDG_STATE_HOME']}
        for args in (('status', str(run)), ('list',), ('roots', str(run))):
            self.assertEqual(self.consult(*args, env=isolated), self.consult(*args, env=outside))
        code, _, err = self.consult('new', '--with', 'codex', '--driver', 'claude', '--mode', 'plan', '--title', 'T',
                                    env=isolated)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.calls('grok'), [])

    def test_state_inside_the_checkout_is_refused(self):
        fixtures.run_git(self.repo, 'config', 'core.excludesFile', '/dev/null')
        (self.repo / '.gitignore').write_text('state/\n')
        fixtures.run_git(self.repo, 'add', '.gitignore')
        fixtures.run_git(self.repo, 'commit', '-qm', 'ignore')
        env = {**self.env, 'XDG_STATE_HOME': str(self.repo / 'state')}
        for args in (('--with', 'grok', '--driver', 'codex'), ('--with', 'codex', '--driver', 'grok')):
            code, _, err = self.consult('new', *args, '--mode', 'plan', '--title', 'T', env=env)
            self.assertEqual(code, 1, args)
            self.assertIn('outside the repository', err)
        code, _, err = self.consult('new', '--with', 'claude', '--driver', 'codex', '--mode', 'plan', '--title', 'T',
                                    env=env)
        self.assertEqual(code, 0, err)

        # Reverse overlap through a symlink, including an existing run opened with a
        # different default root. Read-only status must still work without creating a lock.
        state = self.home / 'denied'
        self.repo = fixtures.make_repo(state / 'checkout')
        alias = self.home / 'nested/agent-config/consensus'
        alias.parent.mkdir(parents=True)
        alias.symlink_to(state)
        env = {**self.env, 'XDG_STATE_HOME': str(self.home / 'nested')}
        for driver, counterpart in (('codex', 'grok'), ('grok', 'codex')):
            code, _, err = self.consult('new', '--driver', driver, '--with', counterpart, '--mode', 'plan',
                                        '--title', 'T', env=env)
            self.assertEqual(code, 1, err)
            self.assertIn('Grok read denials cover the checkout', err)
            self.assertEqual(list(state.iterdir()), [self.repo])
        code, _, err = self.consult('new', '--driver', 'codex', '--with', 'claude', '--mode', 'plan',
                                    '--title', 'T', env=env)
        self.assertEqual(code, 0, err)
        run = self.plan_run().rename(state / 'moved')
        (run / 'lock').unlink()
        code, _, err = self.consult('ask', str(alias / 'moved'), stdin='q')
        self.assertEqual(code, 1, err)
        self.assertIn('Grok read denials cover the checkout', err)
        self.assertFalse((run / 'lock').exists())
        self.assertEqual(self.consult('status', str(run))[0], 0)
        self.assertEqual(self.calls('grok'), [])
        with mock.patch.object(grok, 'check_hooks') as inspect:
            with self.assertRaisesRegex(consult.Failed, 'Grok read denials cover the checkout'):
                grok.grok_turn(run, {'repo': str(self.repo)}, None, 'q', None, None)
            inspect.assert_not_called()


class GrokReview(GrokFixture, unittest.TestCase):
    """Grok's blind review is always the consensus-owned prompted review, on either side."""

    def collect(self, run, driver, counterpart, mine=('driver bug',), theirs=('grok bug',), order=None):
        for name, found in ((driver, mine), (counterpart, theirs)):
            fake = 'agy' if name == 'antigravity' else name
            self.queue(fake, {'text': f'{name} raw review'}, {'text': fixtures.listing(found)})
        for side in order or ('driver', 'counterpart'):
            code, out, err = self.findings(run, side)
            self.assertEqual(code, 0, out + err)

    def test_prompted_blind_review_as_counterpart(self):
        base, head = self.branch()
        for based in (True, False):
            with self.subTest(based=based):
                (self.home / 'fake' / 'grok.log').unlink(missing_ok=True)
                run = self.review_new('codex', base=base if based else None)
                self.collect(run, 'codex', 'grok', order=('counterpart', 'driver'))
                blind, listing_call = self.calls('grok')
                prompt = blind['prompt']
                self.assertIn('Run a code review of the changes in scope', prompt)
                self.assertIn('Use grep to find callers', prompt)
                self.assertIn('You have no shell: read with read_file and grep.', prompt)
                self.assertNotIn('glob', prompt.lower())  # grok-4.6 is not offered glob.
                self.assertNotIn('codex raw review', prompt)
                self.assertNotIn('consensus answer instructions', prompt)  # Prose, not JSON.
                self.assertEqual(blind['argv'][blind['argv'].index('--tools') + 1], 'read_file,grep,glob')
                self.assertNotIn('--always-approve', blind['argv'])
                self.assertFalse(any(k.startswith('sources/') for k in blind['staged']))
                if based:
                    self.assertIn(config.GROK_REVIEW_SCOPES['base'], prompt)
                    self.assertIn('feature.txt', blind['staged']['context/base.files.json'])
                    self.assertIn('feature.txt', blind['staged']['context/base.diff'])
                else:
                    self.assertIn(config.GROK_REVIEW_SCOPES['worktree'], prompt)
                    self.assertNotIn('context/base.files.json', blind['staged'])
                session = blind['argv'][blind['argv'].index('-s') + 1]
                self.assertEqual(listing_call['argv'][listing_call['argv'].index('-r') + 1], session)
                self.assertIn(json.dumps(config.INVENTORY), listing_call['prompt'])
                side = self.state(run)['sides']['counterpart']
                self.assertEqual((side['review_kind'], side['review_prompt_sha'], side['coverage_limits']),
                                 ('prompted', grok.REVIEW_PROMPT_SHA, []))
                self.assertEqual(self.state(run)['thread'], session)
                status = self.consult('status', str(run))[1]
                self.assertIn('The counterpart (grok) has no native review command', status)
                self.assertIn('with read_file and grep, without a shell', status)
                self.assertNotIn('glob', status.lower())
                self.propose(run, {'1': 'withdraw', '2': 'withdraw'})
                self.queue('grok', fixtures.answer({'1': 'withdraw', '2': 'withdraw'}))
                code, out, err = self.consult('review', str(run))
                self.assertEqual(code, 0, out + err)
                self.assertIn('MERGE VERDICT: READY TO MERGE' if based else 'MERGE VERDICT: ', out)
                review_prompt = self.calls('grok')[-1]['prompt']
                self.assertIn('you ran an independent review of the same changes from the consensus review prompt, '
                              'with read_file and grep', review_prompt)
                self.assertIn('the driver ran its own built-in review', review_prompt)

    def test_grok_driver_runs_a_prompted_driver_review(self):
        for counterpart in ('claude', 'codex'):
            with self.subTest(counterpart=counterpart):
                for name in ('grok', 'claude', 'codex'):
                    (self.home / 'fake' / f'{name}.log').unlink(missing_ok=True)
                run = self.review_new('grok', counterpart)
                self.collect(run, 'grok', counterpart, mine=('grok bug',), theirs=('native bug',))
                blind = self.calls('grok')[0]
                self.assertIn('Run a code review of the changes in scope', blind['prompt'])
                sides = self.state(run)['sides']
                self.assertEqual(sides['driver']['review_kind'], 'prompted')
                self.assertEqual(sides['driver']['coverage_limits'], [])
                self.assertEqual(sides['driver']['review_prompt_sha'], grok.REVIEW_PROMPT_SHA)
                self.assertEqual(sides['counterpart']['review_kind'], 'native')
                self.assertNotIn('coverage_limits', sides['counterpart'])
                self.assertEqual(self.state(run)['grok_models'][0]['side'], 'driver')
                self.propose(run, {'1': 'retain', '2': 'retain'})
                self.queue(counterpart, fixtures.answer({'1': 'retain', '2': 'retain'}))
                code, out, err = self.consult('review', str(run))
                self.assertEqual(code, 0, out + err)
                sent = self.calls(counterpart)[-1]['stdin']
                self.assertIn('the driver has no native review command', sent)
                self.assertIn("The driver's review from the consensus review prompt", sent)
                self.assertNotIn('Both of you have run your own built-in code review', sent)

    def test_both_sides_prompted_with_antigravity(self):
        run = self.review_new('grok', 'antigravity')
        self.collect(run, 'grok', 'antigravity', mine=('grok bug',), theirs=('agy bug',))
        sides = self.state(run)['sides']
        self.assertEqual({s['review_kind'] for s in sides.values()}, {'prompted'})
        self.assertEqual(sides['counterpart']['review_prompt_sha'], consult.antigravity.REVIEW_PROMPT_SHA)
        state = self.state(run)
        self.assertFalse(consult.discovery.native_discovery(state))
        self.assertIn('prompted Antigravity and Grok discovery uses the full branch',
                      consult.discovery.ineligible({**state, 'mode': 'respond', 'discover': True,
                                                    'discovery_scope': 'auto'}, None))
        notes = ' '.join(rendering.run_notes(state))
        self.assertIn('The driver (grok) has no native review command', notes)
        self.assertIn('The counterpart (antigravity) has no native review command', notes)
        self.assertEqual(consult.review_guidance(state), config.BOTH_PROMPTED_GUIDANCE)
        self.assertEqual(consult.reviewed_note(state), config.PROMPTED_DRIVER_REVIEWED)

    def test_respond_brief_names_branch_discovery_when_a_side_is_prompted(self):
        base = {'mode': 'respond', 'format': config.RESPOND_FORMAT, 'discover': True}
        for driver, counterpart in (('claude', 'grok'), ('grok', 'codex')):
            with self.subTest(driver=driver, counterpart=counterpart):
                guidance = consult.respond_guidance({**base, 'driver': driver, 'with': counterpart})
                self.assertIn('Branch discovery', guidance)
                self.assertNotIn('Native discovery', guidance)
        for state in ({**base, 'driver': 'claude', 'with': 'grok', 'discover': False},
                      {**base, 'driver': 'claude', 'with': 'codex'}):
            self.assertEqual(consult.respond_guidance(state), config.GUIDANCE['respond'])

    def test_listing_rejections_keep_their_retry_hint(self):
        run = self.review_new('codex')
        self.queue('grok', {'text': 'grok raw review'}, {'text': 'not json'}, {'text': fixtures.listing(['x'])})
        code, _, err = self.findings(run)
        self.assertEqual(code, 1)
        self.assertEqual(self.state(run)['sides']['counterpart']['retry_hint']['codes'], ['not-json'])
        code, _, err = self.findings(run)
        self.assertEqual(code, 0, err)
        self.assertIn(config.RETRY_HINTS['not-json'], self.calls('grok')[-1]['prompt'])
        self.assertNotIn('retry_hint', self.state(run)['sides']['counterpart'])


class GrokVerification(GrokFixture, unittest.TestCase):
    def verified_run(self):
        run = self.review_new('codex', extra=('--verify',))
        for name, found in (('codex', ['driver bug']), ('grok', ['grok bug'])):
            self.queue(name, {'text': f'{name} raw review'}, {'text': fixtures.listing(found)})
        for side in ('driver', 'counterpart'):
            code, out, err = self.findings(run, side)
            self.assertEqual(code, 0, out + err)
        self.propose(run, {'1': 'retain', '2': 'retain'})
        return run

    def test_verification_scratch_avoids_symlink_to_state(self):
        run = self.verified_run()
        nested = run.parent / 'tmp'
        nested.mkdir()
        link = self.home / 'tmp-link'
        link.symlink_to(nested)
        self.queue('grok', fixtures.answer({'1': 'retain', '2': 'retain'}, checks={'1': 'static', '2': 'static'}))
        code, out, err = self.consult('review', str(run), env={**self.env, 'TMPDIR': str(link)})
        self.assertEqual(code, 0, out + err)
        call = self.calls('grok')[-1]
        match = re.search(r'Use scratch (.+?) for fixtures and output', call['prompt'])
        self.assertIsNotNone(match)
        scratch = Path(match[1]).resolve()
        self.assertNotEqual(scratch, Path(call['staging']).resolve())
        self.assertFalse(scratch.is_relative_to(run.parent.resolve()))
        self.assertFalse(scratch.is_relative_to(self.repo.resolve()))
        self.assertFalse(scratch.exists())
        self.assertEqual(list(nested.iterdir()), [])

    def test_verified_turn_captures_commands_and_runs_the_validator(self):
        run = self.verified_run()
        events = [*shell_call('1', 'git status', SUCCESS), *shell_call('2', 'false', FAILURE),
                  *shell_call('3', 'sleep 400', BACKGROUND), *shell_call('4', 'git push origin feature', DENIED)]
        spec = fixtures.answer({'1': 'retain', '2': 'retain'}, checks={'1': 'executed', '2': 'static'})
        self.queue('grok', {**spec, 'events': events, 'validator': True})
        code, out, err = self.consult('review', str(run))
        self.assertEqual(code, 0, out + err)
        call = self.calls('grok')[-1]
        argv, prompt = call['argv'], call['prompt']
        self.assertIn('--always-approve', argv)
        self.assertEqual(argv[argv.index('--tools') + 1], 'read_file,grep,glob,run_terminal_cmd')
        self.assertIn('Read(' + str(run.parent) + '/**)', argv)
        self.assertEqual(call['env']['PYTHONDONTWRITEBYTECODE'], '1')
        self.assertIn('Begin a new verification phase', prompt)
        self.assertIn('Claude and Grok receive only HARNESS_ENV', prompt)
        self.assertEqual(call['validator']['code'], 0, call['validator'])
        self.assertIn('answer-spec.json', call['staged'])
        spec_ = json.loads(call['staged']['answer-spec.json'])
        self.assertEqual((spec_['kind'], spec_['ids']), ('review', ['1', '2']))
        self.assertNotIn('proposal', json.dumps(spec_['state']))
        ledger = json.loads((run / 'executions/001/commands.json').read_text())
        statuses = {c['command'].split('\n')[0]: c['status'] for c in ledger['commands']}
        self.assertEqual(statuses['git status'], 'completed')
        self.assertEqual(statuses['false'], 'completed')
        self.assertEqual(statuses['sleep 400'], 'background')
        self.assertEqual(statuses['git push origin feature'], 'denied')
        self.assertIn('validator', statuses.values())
        self.assertEqual(ledger['limitations'], [])
        self.assertIn('denied tool calls: git push origin feature', out)
        self.assertEqual(self.state(run)['grok_answer_sha']['counterpart'], grok.ANSWER_SHA)

    def test_validator_alone_earns_no_execution_credit(self):
        run = self.verified_run()
        spec = fixtures.answer({'1': 'retain', '2': 'retain'}, checks={'1': 'executed', '2': 'static'})
        self.queue('grok', {**spec, 'validator': True})
        code, out, err = self.consult('review', str(run))
        self.assertNotEqual(code, 0, out + err)
        history = consult.execution_history(run, self.state(run))
        self.assertEqual([c['status'] for c in history[-1]['commands']], ['validator'])
        self.assertFalse(consult.has_execution(history))

    def test_later_turns_read_staged_ledgers(self):
        run = self.verified_run()
        spec = fixtures.answer({'1': 'retain', '2': 'withdraw'}, checks={'1': 'static', '2': 'static'})
        self.queue('grok', {**spec, 'events': shell_call('1', 'git status', SUCCESS)})
        self.assertEqual(self.consult('review', str(run))[0], 3)
        self.propose(run, {'1': 'retain', '2': 'withdraw'})
        self.queue('grok', fixtures.answer({'1': 'retain', '2': 'withdraw'}, checks={'1': 'static', '2': 'static'}))
        code, out, err = self.consult('review', str(run))
        self.assertEqual(code, 0, out + err)
        call = self.calls('grok')[-1]
        self.assertIn('executions/001/commands.json', call['staged'])
        ledger = (run / 'executions/001/commands.json').read_bytes()
        self.assertEqual(call['staged']['executions/001/commands.json'].encode(), ledger)
        self.assertNotIn(str(run.resolve() / 'executions'), call['prompt'])
        self.assertIn(call['staging'] + '/executions/001/commands.json', call['prompt'])



class GrokRespond(GrokFixture, unittest.TestCase):
    """Respond with Grok: the pinned sources the phase names are staged, never read in the run."""
    R = respond_fixtures.Respond
    propose, envelope, create, assess, review = R.propose, R.envelope, R.create, R.assess, R.review

    def test_assess_and_review_read_staged_sources_and_check_drafts(self):
        run = self.create()
        self.propose(run, {'1': 'retain', '2': 'retain'})
        code, out, err = self.assess(run, validator=True)
        self.assertEqual(code, 0, out + err)
        call = self.calls('grok')[-1]
        self.assertEqual(call['validator']['code'], 0, call['validator'])
        spec = json.loads(call['staged']['answer-spec.json'])
        self.assertEqual((spec['kind'], spec['ids']), ('assessment', ['1', '2']))
        sources = {name for name in call['staged'] if name.startswith('sources/')}
        self.assertIn('sources/history.json', sources)
        self.assertNotIn('sources/counterpart-assessment.json', sources)
        self.assertFalse(any('proposal' in name for name in call['staged']))
        self.assertNotIn(str(run.resolve() / 'sources'), call['prompt'])
        self.assertIn(call['staging'] + '/sources/history.json', call['prompt'])
        for name in sources:
            self.assertEqual(call['staged'][name], (run / name).read_text())
        code, out, err = self.review(run)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.state(run)['status'], 'agreed')

    def test_case_variant_run_path_stages_sources_and_rewrites_prompts(self):
        run = self.create()
        if grok.platform_policy.volume_case_insensitive(run) is not True:
            self.skipTest('requires a case-insensitive volume')
        self.propose(run, {'1': 'retain', '2': 'retain'})
        swapped = run.parent / run.name.swapcase()
        self.assertNotEqual(str(swapped), str(run))
        self.assertTrue(os.path.samefile(swapped, run))
        canonical_run = grok.platform_policy.canonical_path(run)
        caller_run = swapped.resolve()
        self.assertNotEqual(str(caller_run), str(canonical_run))

        code, out, err = self.assess(swapped, events=shell_call('1', 'git status', SUCCESS))
        self.assertEqual(code, 0, out + err)
        assess_call = self.calls('grok')[-1]
        self.assertIn('sources/history.json', assess_call['staged'])
        self.assertIn(assess_call['staging'] + '/sources/history.json', assess_call['prompt'])
        for root in (canonical_run, caller_run):
            self.assertNotIn(str(root / 'sources'), assess_call['prompt'])
            self.assertNotIn(str(root / 'executions'), assess_call['prompt'])

        code, out, err = self.review(swapped)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.state(run)['status'], 'agreed')
        review_call = self.calls('grok')[-1]
        self.assertIn('executions/001/commands.json', review_call['staged'])
        self.assertIn(review_call['staging'] + '/executions/001/commands.json', review_call['prompt'])
        for root in (canonical_run, caller_run):
            self.assertNotIn(str(root / 'sources'), review_call['prompt'])
            self.assertNotIn(str(root / 'executions'), review_call['prompt'])

    def test_antigravity_driver_with_grok_works_without_agy_on_path(self):
        import shutil
        no_agy = self.home / 'bin-no-agy'
        no_agy.mkdir(exist_ok=True)
        (no_agy / 'grok').symlink_to(self.home / 'bin/grok')
        env = {**self.env, 'PATH': f'{no_agy}:/usr/bin:/bin'}
        self.assertIsNone(shutil.which('agy', path=env['PATH']))
        code, out, err = self.consult('new', '--driver', 'antigravity', '--with', 'grok',
                                      '--mode', 'plan', '--title', 'AGY Grok Plan', env=env)
        self.assertEqual(code, 0, err)
        run = Path(out.strip())
        self.assertEqual((self.state(run)['driver'], self.state(run)['with']), ('antigravity', 'grok'))
        self.assertNotIn('antigravity_runtime', self.state(run))
        (run / 'plan.md').write_text('1. Step one\n2. Step two\n')
        self.queue('grok', {'text': fixtures.verdict()})
        code, out, err = self.consult('review', str(run), env=env)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.state(run)['status'], 'agreed')

    def test_grok_and_antigravity_both_prompted_pairings_cover_discovery_isolation_retry_and_verdicts(self):
        from consensus_core import discovery
        (self.repo / 'mod.py').write_text('x = 1\n')
        fixtures.run_git(self.repo, 'add', 'mod.py')
        fixtures.run_git(self.repo, 'commit', '-qm', 'add mod')

        # 1. Antigravity driving Grok in verified review: both prompted, distinct prompt hashes,
        # blind draft isolation, driver listing retry on same session, Grok verified discussion.
        code, out, err = self.consult(
            'new', '--driver', 'antigravity', '--with', 'grok',
            '--mode', 'review', '--verify', '--base', 'HEAD~1', '--title', 'AGY Grok Review')
        self.assertEqual(code, 0, err)
        run = Path(out.strip())
        self.assertNotIn('antigravity_runner', self.state(run))

        self.script('agy',
                    {'text': 'agy-driver-blind-secret'},
                    {'text': 'bad json'},
                    {'text': fixtures.listing(['bug in mod.py'])})
        self.assertEqual(self.consult('findings', str(run), '--side', 'driver')[0], 1)
        driver_sid = self.state(run)['sides']['driver']['session']
        code, _, err = self.consult('findings', str(run), '--side', 'driver')
        self.assertEqual(code, 0, err)
        self.assertEqual(self.state(run)['sides']['driver']['session'], driver_sid)
        self.assertEqual(self.state(run)['sides']['driver']['review_kind'], 'prompted')
        self.assertEqual(self.state(run)['sides']['driver']['review_prompt_sha'],
                         consult.antigravity.REVIEW_PROMPT_SHA)
        self.assertEqual(self.state(run)['sides']['driver']['coverage_limits'], [])

        self.queue('grok', {'text': 'grok-counterpart-blind-secret'}, {'text': fixtures.listing([])})
        code, _, err = self.consult('findings', str(run), '--side', 'counterpart')
        self.assertEqual(code, 0, err)
        self.assertEqual(self.state(run)['sides']['counterpart']['review_kind'], 'prompted')
        self.assertEqual(self.state(run)['sides']['counterpart']['review_prompt_sha'], grok.REVIEW_PROMPT_SHA)
        self.assertEqual(self.state(run)['sides']['counterpart']['coverage_limits'], [])
        # Blind draft isolation: Grok blind review and listing never saw Antigravity's raw review.
        for call in self.calls('grok')[-2:]:
            self.assertNotIn('agy-driver-blind-secret', call['prompt'])
            self.assertFalse(any(name.startswith('sources/') for name in call['staged']))

        fixtures.Consult.propose(self, run, {'1': 'withdraw'},
                                 **{'1': {'closure': 'refuted', 'duplicate_of': '', 'recurrence_of': ''}})
        ans = fixtures.answer({'1': 'withdraw'}, checks={'1': 'static'})
        ans['text']['items'][0].update(closure='refuted', duplicate_of='', recurrence_of='')
        self.queue('grok', {**ans, 'events': shell_call('1', 'git status', SUCCESS)})
        code, out, err = self.consult('review', str(run))
        self.assertEqual(code, 0, out + err)
        self.assertIn('MERGE VERDICT: READY TO MERGE', out)
        self.assertTrue(discovery.based_discovery(self.state(run)))
        self.assertFalse(discovery.native_discovery(self.state(run)))
        self.assertIn(config.BOTH_PROMPTED_GUIDANCE, self.calls('grok')[-1]['prompt'])
        self.assertIn(config.PROMPTED_DRIVER_REVIEWED, self.calls('grok')[-1]['prompt'])
        self.assertEqual(len(self.state(run)['executions']), 1)

        # 2. Antigravity driving Grok in respond --discover --discovery-scope auto: full branch selected.
        code, out, err = self.consult(
            'new', '--driver', 'antigravity', '--with', 'grok', '--mode', 'respond',
            '--discover', '--discovery-scope', 'auto', '--base', 'HEAD~1', '--title', 'AGY Grok Discover')
        self.assertEqual(code, 0, err)
        drun = Path(out.strip())
        code, _, err = self.consult('supply', str(drun), stdin=json.dumps(self.envelope(claims=('c1',))))
        self.assertEqual(code, 0, err)
        manifest = json.loads((drun / 'sources/discovery.json').read_text())
        self.assertEqual(manifest['effective'], 'full')
        self.assertEqual(manifest['reason'], 'prompted Antigravity and Grok discovery uses the full branch')

        # 3. Grok driving Antigravity in static-only respond --discover: both prompted, clean stays scoped.
        code, out, err = self.consult(
            'new', '--driver', 'grok', '--with', 'antigravity', '--mode', 'respond',
            '--static-only', '--discover', '--base', 'HEAD~1', '--title', 'Grok AGY Static Discover')
        self.assertEqual(code, 0, err)
        srun = Path(out.strip())
        code, _, err = self.consult('supply', str(srun), stdin=json.dumps(self.envelope(claims=('c1',))))
        self.assertEqual(code, 0, err)
        self.queue('grok', {'text': 'grok-driver-blind-secret'}, {'text': fixtures.listing([])})
        self.assertEqual(self.consult('findings', str(srun), '--side', 'driver')[0], 0)
        self.script('agy', {'text': 'agy-counterpart-blind-secret'}, {'text': fixtures.listing([])})
        self.assertEqual(self.consult('findings', str(srun), '--side', 'counterpart')[0], 0)
        for call in self.calls('agy')[-2:]:
            self.assertNotIn('grok-driver-blind-secret', call['stdin'])
        self.propose(srun, {'1': 'withdraw'})
        self.script('agy', {'text': {
            'items': [{
                'id': '1', 'disposition': 'withdraw', 'reason': 'refuted', 'evidence': 'tracked.txt:1',
                'check': 'static', 'unresolved_prerequisite': '', 'closure': 'refuted',
                'duplicate_of': '', 'recurrence_of': '',
            }], 'additions': [],
        }})
        code, _, err = self.consult('assess', str(srun))
        self.assertEqual(code, 0, err)
        sstate = self.state(srun)
        sprop = json.loads((srun / 'proposal.json').read_text())
        self.script('agy', {'text': {
            'revision': 1,
            'proposal_sha': consult.plan_digest(
                sprop, sstate['registry_sha'], consult.source_pins(sstate), sstate['scope']),
            'items': [{
                'id': '1', 'disposition': 'withdraw', 'reason': 'agreed', 'evidence': 'tracked.txt:1',
                'wording': 'approve', 'suggestion': '', 'check': 'static', 'unresolved_prerequisite': '',
                'closure': 'refuted', 'duplicate_of': '', 'recurrence_of': '',
            }], 'additions': [],
        }})
        code, out, err = self.consult('review', str(srun))
        self.assertEqual(code, 0, out + err)
        self.assertIn('MERGE VERDICT: CHECKED SCOPE CLEAR', out)
        self.assertIn('Full-branch prompted discovery completed.', (srun / 'outcome.md').read_text())
        self.assertFalse(discovery.native_discovery(self.state(srun)))


if __name__ == '__main__':
    unittest.main()
