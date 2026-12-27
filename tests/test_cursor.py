"""The legacy Cursor CLI (cursor-agent) as a consensus provider and driver, against a fake that plays
back the stream shapes recorded from cursor-agent 2026.12.23 on Termux."""
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from tests import test_consensus as fixtures

consult = fixtures.consult
from consensus_core import cursor, rendering, reports  # noqa: E402 (loaded by the fixture's consult.py)
from consensus_core.errors import Cancelled  # noqa: E402
capture, config, grok = consult.capture, consult.config, consult.grok
DARWIN = consult.platform_policy.is_darwin()

CURSOR_FAKE = r"""import hashlib, json, os, re, shlex, subprocess, sys, time
from pathlib import Path
home, config = Path(os.environ['HOME']), Path(os.environ['CURSOR_CONFIG_DIR'])
fake = home / 'fake'
queue = json.loads((fake / 'cursor.json').read_text())
spec = queue.pop(0)
(fake / 'cursor.json').write_text(json.dumps(queue))
argv, prompt = sys.argv[1:], sys.stdin.read()
session = argv[argv.index('--resume') + 1] if '--resume' in argv else argv[argv.index('--new-session-id') + 1]
key = hashlib.md5(os.getcwd().encode()).hexdigest()
found = re.search(r'read-only copies under (.+?)\.\n', prompt)
staged = {}
if found:
    root = Path(found[1])
    staged = {str(p.relative_to(root)): p.read_text(errors='replace') for p in sorted(root.rglob('*')) if p.is_file()}
record = {'argv': argv, 'prompt': prompt, 'env': dict(os.environ), 'cwd': os.getcwd(), 'staged': staged,
          'staging': found[1] if found else None, 'home': sorted(os.listdir(home)), 'cwd_entries': os.listdir('.'),
          'config': json.loads((config / 'cli-config.json').read_text()),
          'opt_out': (config / 'grok-switch-opt-out.json').exists(),
          'known': (config / 'chats' / key / session / 'store.db').exists()}
if spec.get('answer'):
    sent = re.search(r'Proposal revision (\d+) \(proposal_sha ([0-9a-f]+)\)', prompt)
    spec['text'] = {'revision': int(sent[1]), 'proposal_sha': sent[2], **spec['text']}
text = spec['text'] if isinstance(spec['text'], str) else json.dumps(spec['text'])
events = [dict(event) for event in spec.get('events', [])]
review = re.match(r'/review-bugbot and /review-security: run both reviews on (?:the branch changes in the repository '
                  r'at (.+), with commit ([0-9a-f]+) as the base branch|only the uncommitted changes in the repository '
                  r'at (.+))\.\Z', prompt)
if review and not events:
    scope = f'Full Repository Path: {review[1] or review[3]}\n' + (
        f'Diff: branch changes\nBase Branch: {review[2]}' if review[2] else 'Diff: uncommitted changes')
    for name, report in (('bugbot', text), ('security-review', 'No security issues found.')):
        args = {'description': name, 'prompt': scope, 'subagentType': {'custom': {'name': name}}}
        events += [{'type': 'tool_call', 'subtype': 'started', 'call_id': name, 'tool_call': {
                       'taskToolCall': {'args': args}, 'hookAdditionalContexts': [], 'toolCallId': name}},
                   {'type': 'tool_call', 'subtype': 'completed', 'call_id': name, 'tool_call': {
                       'taskToolCall': {'args': args, 'result': {'success': {
                           'conversationSteps': [{'assistantMessage': {'text': report}}], 'isBackground': False}}},
                       'hookAdditionalContexts': [], 'toolCallId': name}}]
    text = 'Both reviews are done.'
if spec.get('validator'):
    line = re.search(r"^python3 -I -B .+ <<'JSON'$", prompt, re.M)
    checked = subprocess.run([sys.executable, *shlex.split(line[0])[1:5]], input=text, text=True, capture_output=True)
    record['validator'] = {'code': checked.returncode, 'out': checked.stdout + checked.stderr}
    shell = {'args': {'command': f"cd /somewhere && {line[0]}\n{text}\nJSON"}}
    events += [{'type': 'tool_call', 'subtype': 'started', 'call_id': 'v1', 'tool_call': {'shellToolCall': shell}},
               {'type': 'tool_call', 'subtype': 'completed', 'call_id': 'v1', 'tool_call': {'shellToolCall': {
                   **shell, 'result': {'success' if checked.returncode == 0 else 'failure': {
                       'stdout': checked.stdout, 'exitCode': checked.returncode}, 'isBackground': False}}}}]
with open(fake / 'cursor.log', 'a') as log:
    log.write(json.dumps(record) + '\n')
if spec.get('settings'):  # What Cursor writes back; None drops a key.
    changed = {**record['config'], **spec['settings']}
    (config / 'cli-config.json').write_text(json.dumps({k: v for k, v in changed.items() if v is not None}))
if spec.get('reject_config'):
    (config / 'cli-config.json').rename(config / 'cli-config.json.bad')
if spec.get('write'):
    Path(spec['write']).write_text('changed')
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
if not spec.get('forget'):
    store = config / 'chats' / key / session / 'store.db'
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text('chat')
sid = spec.get('session', session)
router = '> Auto routed to Some Model\n\n' if spec.get('routed') else ''
stream = [{'type': 'system', 'subtype': 'init', 'cwd': os.getcwd(), 'model': spec.get('model', 'Composer 2.5')},
          {'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'text', 'text': prompt[:40]}]}},
          *events, {'type': 'thinking', 'subtype': 'completed'},
          {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': router + text}]}},
          {'type': 'result', 'subtype': 'success', 'duration_ms': 7, 'is_error': False, 'result': router + text,
           'usage': {'inputTokens': 11, 'outputTokens': 5, 'cacheReadTokens': 3, 'cacheWriteTokens': 0},
           **spec.get('result', {})}]
for event in stream:
    event.setdefault('session_id', sid)
print('\n'.join(json.dumps(event) for event in stream))
if spec.get('stderr'):
    print(spec['stderr'], file=sys.stderr)
sys.exit(spec.get('exit', 0))
"""


def tool(id_, kind, args, result, session='s-1'):
    """Both events of one tool call, with the fields Cursor adds beside the call itself."""
    def event(subtype, body):
        return {'type': 'tool_call', 'subtype': subtype, 'call_id': id_, 'session_id': session, 'tool_call': {
            kind: body, 'hookAdditionalContexts': [], 'toolCallId': id_, 'startedAtMs': '1'}}
    return [event('started', {'args': args}), event('completed', {'args': args, 'result': result})]


def shell(id_, command, result, **kwargs):
    return tool(id_, 'shellToolCall', {'command': command}, result, **kwargs)


SCOPE = 'Full Repository Path: /r\nDiff: branch changes\nBase Branch: abc'


def task(name, report, prompt=SCOPE, background=False, id_=None):
    return tool(id_ or name, 'taskToolCall', {'prompt': prompt, 'subagentType': {'custom': {'name': name}}},
                {'success': {'conversationSteps': [{'assistantMessage': {'text': report}}], 'isBackground': background}})


SUCCESS = {'success': {'exitCode': 0, 'stdout': 'ok\n'}, 'isBackground': False}
FAILURE = {'failure': {'exitCode': 3, 'stdout': 'bad\n', 'stderr': 'Error\n', 'interleavedOutput': 'bad\nError\n',
                       'aborted': False}, 'isBackground': False}
MODEL_KEYS = ('selectedModel', 'model', 'modelParameters', 'hasChangedDefaultModel', 'maxMode')


def chosen(model='some-model', effort='high'):
    """The model keys that Cursor stores for a selection."""
    parameters = [{'id': 'context', 'value': '272k'}, {'id': 'reasoning', 'value': effort}]
    name = f'{model} 272K {effort}'
    return {'selectedModel': {'modelId': model, 'parameters': parameters},
            'model': {'modelId': model, 'displayModelId': model, 'displayName': name, 'displayNameShort': name,
                      'aliases': ['some'], 'maxMode': False},
            'modelParameters': {model: parameters}, 'hasChangedDefaultModel': True, 'maxMode': False}


def model_keys(settings):
    return {key: settings[key] for key in MODEL_KEYS if key in settings}


BACKGROUND = {'success': {'exitCode': 0, 'stdout': '', 'pid': 7}, 'isBackground': True}
DENIED = {'permissionDenied': {'command': 'git push', 'error': 'Command blocked by permissions configuration'}}
REJECTED = {'rejected': {'command': 'x > y', 'reason': ''}}


class CursorDriver(fixtures.ConsultFixture, unittest.TestCase):
    def test_marker_and_explicit_counterpart(self):
        with mock.patch.dict(os.environ, {**self.env, 'CURSOR_CONVERSATION_ID': 'c'}, clear=True):
            self.assertEqual(consult.driver(), 'cursor')
        with mock.patch.dict(os.environ, {**self.env, 'CURSOR_CONVERSATION_ID': 'c', 'CLAUDECODE': '1'}, clear=True):
            self.assertIsNone(consult.driver())
        env = {**self.env, 'CURSOR_CONVERSATION_ID': 'c'}
        code, _, err = self.consult('new', '--mode', 'plan', '--title', 'T', env=env)
        self.assertEqual(code, 2)
        self.assertIn('a cursor driver needs an explicit --with', err)
        for mode in ('plan', 'investigate', 'respond'):
            with self.subTest(mode=mode):
                code, out, err = self.consult('new', '--with', 'claude', '--mode', mode, '--title', 'T', env=env)
                self.assertEqual(code, 0, err)
                self.assertEqual(self.state(Path(out.strip()))['driver'], 'cursor')

    def test_plan_run_reaches_agreement(self):
        code, out, err = self.consult('new', '--driver', 'cursor', '--with', 'claude', '--mode', 'plan', '--title', 'T')
        self.assertEqual(code, 0, err)
        run = Path(out.strip())
        (run / 'plan.md').write_text('1. do a\n2. do b\n')
        fixtures.pass_blind_round(run)
        self.script('claude', {'text': fixtures.verdict()})
        code, out, err = self.consult('review', str(run))
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.state(run)['status'], 'agreed')

    def test_next_step_suggests_the_swapped_pair(self):
        for driver, other, pair in (('cursor', 'codex', 'codex driving with cursor'),
                                    ('codex', 'cursor', 'cursor driving with codex')):
            action = reports.next_action({'driver': driver, 'with': other, 'discovery_runs': 0}, 'FIX')
            self.assertIn(f'for example {pair} as counterpart', action)

    def test_grok_is_denied_other_harnesses_logins_and_records(self):
        rules = consult.grok.deny_rules(Path('/state'))
        home = str(Path.home().resolve())
        for relative in ('.config/cursor/auth*', '.cursor/chats/**', '.cursor/projects/**', '.codex/auth*',
                         '.claude/.credentials.json', '.claude.json', '.gemini/antigravity-cli/**'):
            for tool in ('Read', 'Grep', 'Glob'):
                self.assertIn(f'{tool}({home}/{relative})', rules)



class CursorFixture(fixtures.ConsultFixture):
    counterpart, fake = 'cursor', 'cursor'

    def setUp(self):
        super().setUp()
        bin_ = self.home / 'bin' / 'cursor-agent'
        # Like the real Termux wrapper: a script that ends by exec'ing the guard, here the fake itself.
        guard = bin_.with_name('seccomp-exec.py')
        guard.write_text(CURSOR_FAKE)
        bin_.write_text(f'#!{shutil.which("sh")}\nexec {shlex.quote(sys.executable)} {shlex.quote(str(guard))} "$@"\n')
        bin_.chmod(0o755)
        for name in ('CONSENSUS_CURSOR_MODEL', 'CURSOR_CONFIG_DIR', 'XDG_CONFIG_HOME'):
            self.env.pop(name, None)

    queue, propose, registry, branch = (fixtures.Consult.queue, fixtures.Consult.propose,
                                         fixtures.Consult.registry, fixtures.Consult.branch)

    def review_new(self, driver='claude', counterpart='cursor', base=None, extra=()):
        code, out, err = self.consult('new', '--with', counterpart, '--driver', driver, '--mode', 'review',
                                      '--title', 'T', *(('--base', base) if base else ()), *extra)
        self.assertEqual(code, 0, err)
        return Path(out.strip())

    def findings(self, run, side='counterpart'):
        return self.consult('findings', str(run), '--side', side)

    def collect(self, run, driver='claude', counterpart='cursor'):
        for name in (driver, counterpart):
            self.queue(name, {'text': f'{name} raw review'}, {'text': fixtures.listing([f'{name} bug'])})
        for side in ('driver', 'counterpart'):
            code, out, err = self.findings(run, side)
            self.assertEqual(code, 0, out + err)


@unittest.skipIf(DARWIN, 'consensus does not start Cursor on macOS')
class CursorGuards(CursorFixture, fixtures.Guards, unittest.TestCase):
    """The tripwire, timeout, cancellation and lock bracket Cursor turns too."""


@unittest.skipIf(DARWIN, 'consensus does not start Cursor on macOS')
class CursorConsult(CursorFixture, unittest.TestCase):
    def ask(self, run, **spec):
        self.queue('cursor', {'text': 'answer', **spec})
        return self.consult('ask', str(run), stdin='question')

    def test_plan_turn_layout_flags_and_permissions(self):
        (self.home / '.claude').mkdir(exist_ok=True)
        (self.home / '.cursor').mkdir(exist_ok=True)
        (self.home / '.gitconfig-extra').write_text('')
        self.env['CONSENSUS_CURSOR_MODEL'] = 'composer-2.5'
        run = self.new()
        self.script('cursor', {'text': fixtures.verdict()})
        code, out, err = self.consult('review', str(run))
        self.assertEqual(code, 0, out + err)
        call = self.calls('cursor')[-1]
        argv, side = call['argv'], run / 'cursor/counterpart'
        for flag in config.CURSOR_FLAGS:
            self.assertIn(flag, argv)
        self.assertNotIn('--force', argv)
        self.assertEqual(argv[argv.index('--model') + 1], 'composer-2.5')
        self.assertEqual(argv[argv.index('--allowed-tools') + 1], config.CURSOR_TOOLS)
        self.assertEqual(argv[argv.index('--add-dir') + 1], self.state(run)['repo'])
        self.assertEqual((call['cwd'], call['cwd_entries']), (str((side / 'cwd').resolve()), []))
        self.assertIn('fake', call['home'])
        self.assertIn('.gitconfig-extra', call['home'])
        self.assertFalse(config.CURSOR_HOME_EXCLUDED & set(call['home']))
        self.assertFalse(any(path.is_symlink() for path in (side / 'home').iterdir()))  # Gone after the turn.
        self.assertTrue(call['opt_out'])
        rules = call['config']['permissions']
        self.assertEqual(rules['allow'], [])
        home = self.home.resolve()
        for rule in ('Shell(*)', 'Write(**)', 'Mcp(*:*)', f'Read({run.parent.resolve()}/**)', f'Read({home}/.codex/auth*)',
                     f'Read({home}/.claude/.credentials.json)', f'Read({home}/.claude.json)', f'Read({home}/.gemini/antigravity-cli/**)'):
            self.assertIn(rule, rules['deny'])
        for name in ('cwd', 'config', 'home'):
            self.assertEqual(stat.S_IMODE((side / name).stat().st_mode), 0o500 if name == 'cwd' else 0o700)
        self.assertEqual(self.replay(run).returncode, 0)

    def test_resume_keeps_the_session_and_its_stored_chat(self):
        run = self.new()
        self.assertEqual(self.ask(run)[0], 0)
        self.assertEqual(self.ask(run)[0], 0)
        first, second = self.calls('cursor')
        session = first['argv'][first['argv'].index('--new-session-id') + 1]
        self.assertEqual(second['argv'][second['argv'].index('--resume') + 1], session)
        self.assertEqual((first['cwd'], first['known'], second['known']), (second['cwd'], False, True))

    def test_a_lost_chat_is_refused_before_any_call(self):
        run = self.new()
        self.assertEqual(self.ask(run)[0], 0)
        store, = (run / 'cursor/counterpart/config/chats').glob('*/*/store.db')
        store.unlink()
        code, _, err = self.ask(run)
        self.assertEqual(code, 1)
        self.assertIn('would lose the discussion', err)
        self.assertEqual(len(self.calls('cursor')), 1)

    def test_a_turn_that_stored_no_chat_fails(self):
        code, _, err = self.ask(self.new(), forget=True)
        self.assertEqual(code, 1)
        self.assertIn('did not store this session', err)

    def test_turn_failures(self):
        read = tool('1', 'editToolCall', {'path': 'x'}, {'success': {}}, session=None)
        for event in read:
            del event['session_id']
        for spec, message in (({'session': 'other'}, 'cursor reported session(s)'),
                              ({'result': {'is_error': True, 'subtype': 'error'}}, 'cursor '),
                              ({'events': read}, 'outside this turn\'s tool profile'),
                              ({'exit': 1, 'stderr': "EACCES mkdir '/tmp/cursor-agent-persist-1'"}, 'cursor-agent exited 1')):
            with self.subTest(message=message):
                code, _, err = self.ask(self.new(), **spec)
                self.assertEqual(code, 1)
                self.assertIn(message, err)

    def test_router_warning_and_prefix(self):
        run = self.new()
        self.script('cursor', {'text': json.dumps(fixtures.verdict()), 'model': 'Auto Balance', 'routed': True})
        code, out, err = self.consult('review', str(run))
        self.assertEqual(code, 0, out + err)
        self.assertIn('Cursor ran on an auto-routing model (Auto Balance)', err)
        self.assertNotIn('Grok model', err)
        self.assertIn('CONSENSUS_CURSOR_MODEL', (run / 'outcome.md').read_text())

    def test_state_inside_any_checkout_is_refused(self):
        other = self.home / 'other'
        fixtures.run_git(self.home, 'init', '-q', str(other))
        env = {**self.env, 'XDG_STATE_HOME': str(other / 'state')}
        code, _, err = self.consult('new', '--driver', 'claude', '--with', 'cursor', '--mode', 'plan', '--title', 'T',
                                    env=env)
        self.assertEqual(code, 1, err)
        self.assertIn('inside the Git checkout', err)


@unittest.skipIf(DARWIN, 'consensus does not start Cursor on macOS')
class CursorSelection(CursorFixture, unittest.TestCase):
    """The model and effort selected in Cursor reach the private configuration of every turn."""
    ask = CursorConsult.ask

    def select(self, settings, directory='.cursor'):
        path = self.home / directory / 'cli-config.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(settings if isinstance(settings, str) else json.dumps(settings))
        return path

    def seeded(self):
        return model_keys(self.calls('cursor')[-1]['config'])

    def records(self, run):
        return self.state(run)['cursor_models']

    def test_the_selection_and_nothing_else_is_copied(self):
        settings = chosen()
        path = self.select({
            **settings, 'version': 9, 'channel': 'prod', 'permissions': {'allow': ['Shell(*)'], 'deny': []},
            'authInfo': {'email': 'secret'}, 'tokenCommand': 'secret',
            'model': {**settings['model'], 'credentials': 'secret'},
            'modelParameters': {**settings['modelParameters'], 'other': [{'id': 'secret', 'value': 'x'}]}})
        before = path.read_bytes()
        run = self.new()
        code, _, err = self.ask(run)
        self.assertEqual((code, err), (0, ''))
        call = self.calls('cursor')[-1]
        self.assertEqual(self.seeded(), settings)
        self.assertEqual(set(call['config']), {*MODEL_KEYS, 'version', 'channel', 'permissions'})
        self.assertEqual((call['config']['version'], call['config']['channel']), (1, 'static'))
        self.assertEqual(call['config']['permissions']['allow'], [])
        self.assertIn('Shell(*)', call['config']['permissions']['deny'])
        self.assertNotIn('secret', json.dumps(call['config']))
        self.assertNotIn('--model', call['argv'])
        self.assertEqual(path.read_bytes(), before)
        record, = self.records(run)
        self.assertEqual((record['selection'], record['explicit']), (settings['selectedModel'], None))
        self.assertNotIn('replaced', record)

    def test_the_directory_is_the_one_cursor_uses(self):
        own, xdg = str(self.home / 'own'), str(self.home / 'xdg')
        for directory in ('.cursor', 'own', 'xdg/cursor'):
            self.select(chosen(directory.replace('/', '-')), directory)
        for env, model in (({}, '.cursor'), ({'XDG_CONFIG_HOME': xdg}, 'xdg-cursor'),
                           ({'XDG_CONFIG_HOME': xdg, 'CURSOR_CONFIG_DIR': own}, 'own'),
                           ({'XDG_CONFIG_HOME': ' ', 'CURSOR_CONFIG_DIR': ''}, '.cursor')):
            with self.subTest(env=env), mock.patch.dict(self.env, env):
                self.assertEqual(self.ask(self.new())[0], 0)
                self.assertEqual(self.seeded()['selectedModel']['modelId'], model)

    def test_no_selection_leaves_the_default(self):
        for settings in (None, {}, {'version': 1, 'maxMode': True, 'modelParameters': {'m': 'unused'}}):
            with self.subTest(settings=settings):
                if settings is not None:
                    self.select(settings)
                run = self.new()
                self.assertEqual(self.ask(run)[0], 0)
                self.assertEqual((self.seeded(), self.records(run)[0]['selection']), ({}, None))

    def test_a_damaged_file_stops_the_turn_before_the_call(self):
        run, good = self.new(), chosen()
        for settings, why in (
                ('{"secret', 'not valid JSON'), ('["secret"]', 'the content'), (' ' * (cursor.CONFIG_LIMIT + 1), '1 MiB'),
                ({**good, 'selectedModel': 'secret'}, 'selectedModel'), ({**good, 'selectedModel': None}, 'selectedModel'),
                ({**good, 'selectedModel': {'modelId': '', 'parameters': []}}, 'selectedModel.modelId'),
                ({**good, 'selectedModel': {'modelId': 'secret'}}, 'selectedModel.parameters'),
                ({**good, 'selectedModel': {'modelId': 'm', 'parameters': [{'id': 'secret', 'value': 1}]}},
                 'selectedModel.parameters'),
                ({**good, 'model': {'displayName': 'secret'}}, 'model.modelId'),
                ({**good, 'model': {**good['model'], 'aliases': [1]}}, 'model.aliases'),
                ({**good, 'modelParameters': {'some-model': {'secret': 1}}}, 'modelParameters'),
                ({**good, 'maxMode': 1}, 'maxMode'), ({'maxMode': 'secret'}, 'maxMode'),
                ({**good, 'hasChangedDefaultModel': 'secret'}, 'hasChanged')):
            with self.subTest(why=why):
                path = self.select(settings)
                code, _, err = self.ask(run)
                self.assertEqual(code, 1)
                for text in (str(path), why, 'CONSENSUS_CURSOR_MODEL'):
                    self.assertIn(text, err)
                self.assertNotIn('secret', err)
        path.unlink()
        path.symlink_to(self.home / 'gone')
        self.assertIn('broken link', self.ask(run)[2])
        path.unlink()
        path.mkdir()
        self.assertIn('not a regular file', self.ask(run)[2])
        self.assertEqual(self.calls('cursor'), [])

    def test_an_explicit_model_ignores_the_file(self):
        self.env['CONSENSUS_CURSOR_MODEL'] = 'composer-2.5'
        for settings in ({**chosen(), 'maxMode': True}, '{damaged'):
            with self.subTest(settings=settings):
                self.select(settings)
                run = self.new()
                self.assertEqual(self.ask(run)[0], 0)
                self.assertEqual((self.seeded(), self.records(run)[0]['selection']), ({}, None))
                self.assertIn('--model', self.calls('cursor')[-1]['argv'])

    def test_a_run_keeps_its_first_selection(self):
        self.select(chosen())
        run = self.new()
        self.assertEqual(self.ask(run)[0], 0)
        for settings in (chosen('later-model', 'low'), '{damaged'):
            self.select(settings)
            self.assertEqual(self.ask(run)[0], 0)
            self.assertEqual(self.seeded(), chosen())
        self.assertEqual(len(self.records(run)), 3)

    def test_a_verified_turn_keeps_the_selection(self):
        self.select(chosen())
        self.branch()
        run = self.review_new(extra=('--verify',))
        self.collect(run)
        self.select(chosen('later-model'))
        self.propose(run, {'1': 'retain', '2': 'retain'})
        self.queue('cursor', fixtures.answer({'1': 'retain', '2': 'retain'}))
        self.consult('review', str(run))  # Its verdict does not matter here.
        calls = self.calls('cursor')
        self.assertEqual(len(calls), 3)
        self.assertEqual([call['config']['permissions']['allow'] for call in calls], [[], [], ['Shell(*)']])
        for call in calls:
            self.assertEqual(model_keys(call['config']), chosen())

    def test_a_native_review_as_driver_is_seeded(self):
        self.select(chosen())
        self.branch()
        run = self.review_new(driver='cursor', counterpart='claude')
        self.collect(run, driver='cursor', counterpart='claude')
        self.assertEqual([model_keys(call['config']) for call in self.calls('cursor')], [chosen()] * 2)
        self.assertEqual({record['side'] for record in self.records(run)}, {'driver'})

    def test_a_failed_first_turn_does_not_fix_the_selection(self):
        for explicit in (None, 'gone-model'):
            with self.subTest(explicit=explicit):
                self.select(chosen('gone-model'))
                run = self.new()
                with mock.patch.dict(self.env, {'CONSENSUS_CURSOR_MODEL': explicit} if explicit else {}):
                    self.assertEqual(self.ask(run, exit=1, settings=chosen('gone-model'))[0], 1)
                self.select(chosen('good-model'))
                self.assertEqual(self.ask(run)[0], 0)
                self.assertEqual(self.seeded(), chosen('good-model'))

    def test_a_replaced_selection_is_reported_everywhere(self):
        self.select(chosen())
        for name, settings in (('Composer 2.5', {**chosen('composer-2.5'), 'hasChangedDefaultModel': False}),
                               ('Auto Balance', {**chosen('auto-smart'), 'hasChangedDefaultModel': False}),
                               ('some-model 272K medium', chosen(effort='medium')),
                               ('Only Model Changed', {'model': chosen('other')['model']})):
            with self.subTest(name=name):
                run = self.new()
                self.script('cursor', {'text': fixtures.verdict(), 'model': name, 'settings': settings})
                code, out, err = self.consult('review', str(run))
                self.assertEqual(code, 0, out + err)
                self.assertIs(self.records(run)[0]['replaced'], True)
                expected = f'Cursor ran {name} instead of the selected some-model (context=272k, reasoning=high)'
                status = self.consult('status', str(run))[1]
                for text in (err, status, (run / 'transcript.md').read_text(), (run / 'outcome.md').read_text()):
                    self.assertIn(expected, text)
                self.assertEqual('auto-routing' in err, name == 'Auto Balance')

    def test_an_accepted_selection_is_not_flagged(self):
        added = chosen()
        added['selectedModel']['parameters'].append({'id': 'fast', 'value': 'false'})
        legacy = {'model': {'modelId': 'some-model-high'}, 'hasChangedDefaultModel': True}
        undecided = {**legacy, 'hasChangedDefaultModel': False}
        renamed = {**chosen(), 'model': {'modelId': 'some-model-high'}}
        for before, after, selection in (
                (chosen(), added, chosen()['selectedModel']), (renamed, {}, chosen()['selectedModel']),
                (legacy, chosen(), {'modelId': 'some-model-high', 'parameters': []}),
                (undecided, {**chosen('composer-2.5'), 'hasChangedDefaultModel': False}, None)):
            with self.subTest(before=before):
                self.select(before)
                run = self.new()
                code, _, err = self.ask(run, settings=after)
                self.assertEqual((code, err), (0, ''))
                record, = self.records(run)
                self.assertEqual(record['selection'], selection)
                self.assertNotIn('replaced', record)
        self.assertTrue(cursor.was_replaced(legacy, undecided | {'model': {'modelId': 'default'}}))

    def test_a_rejected_configuration_retires_the_run(self):
        self.select(chosen())
        run = self.new()
        code, _, err = self.ask(run, reject_config=True)
        self.assertEqual(code, 1)
        self.assertIn('without the permissions of this run', err)
        self.assertEqual(self.state(run)['status'], 'aborted')
        run = self.new()
        config_dir = cursor.Layout(run, 'counterpart').config
        (config_dir / 'cli-config.json.bad').symlink_to('gone')
        code, _, err = self.ask(run)
        self.assertEqual(code, 1)
        self.assertIn('rejected its configuration', err)
        self.assertEqual(len(self.calls('cursor')), 1)

    def assert_retired(self, run, code, err, detail):
        self.assertEqual(code, 1, err)
        for text in ('run aborted: Cursor rejected its configuration', 'without the permissions of this run', detail):
            self.assertIn(text, err)
        self.assertEqual(self.state(run)['status'], 'aborted')
        self.assertIs(json.loads((run / 'failures.jsonl').read_text().splitlines()[-1])['cancelled'], False)

    def test_a_rejected_configuration_retires_a_failed_turn_too(self):
        for spec, seconds, detail in (({'exit': 1, 'stderr': 'boom'}, '60', 'cursor-agent exited 1: boom'),
                                      ({'sleep': 20}, '3', 'timed out')):
            with self.subTest(spec=spec), mock.patch.dict(self.env, CONSENSUS_TIMEOUT=seconds):
                run = self.new()
                code, _, err = self.ask(run, reject_config=True, **spec)
                self.assert_retired(run, code, err, detail)
                self.assertNotIn('process group', err)  # It had no shell.

    def test_a_rejected_configuration_retires_a_cancelled_turn_too(self):
        run = self.new()
        self.queue('cursor', {'text': 'answer', 'reject_config': True, 'sleep': 20})
        proc = subprocess.Popen([sys.executable, '-I', '-B', str(self.entry), 'review', str(run)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                cwd=self.repo, env=self.env)
        rejected, deadline = run / 'cursor/counterpart/config/cli-config.json.bad', time.time() + 20
        while not rejected.exists() and time.time() < deadline:
            time.sleep(0.05)
        proc.send_signal(signal.SIGTERM)
        _, err = proc.communicate(timeout=30)
        self.assertTrue(rejected.exists(), err)
        self.assert_retired(run, proc.returncode, err, 'SIGTERM')

    def test_a_rejected_configuration_in_a_verified_turn_names_both_reasons(self):
        self.branch()
        run = self.review_new(extra=('--verify',))
        self.collect(run)
        self.propose(run, {'1': 'retain', '2': 'retain'})
        self.queue('cursor', {'text': 'answer', 'reject_config': True, 'sleep': 20})
        with mock.patch.dict(self.env, CONSENSUS_TIMEOUT='3'):
            code, _, err = self.consult('review', str(run))
        self.assert_retired(run, code, err, 'may have left the guarded process group')

    def test_a_first_turn_that_is_not_accepted_does_not_fix_the_selection(self):
        for spec, why in (({'text': ' '}, 'empty answer'), ({'settings': {'selectedModel': 'broken'}}, 'selectedModel')):
            with self.subTest(why=why):
                self.select(chosen())
                run = self.new()
                code, _, err = self.ask(run, **spec)
                self.assertEqual(code, 1)
                self.assertIn(why, err)
                self.select(chosen('changed-model'))
                code, _, err = self.ask(run)
                self.assertEqual((code, err), (0, ''))
                self.assertEqual(self.seeded(), chosen('changed-model'))

    def test_a_turn_with_the_variable_leaves_the_saved_selection_alone(self):
        explicit = mock.patch.dict(self.env, CONSENSUS_CURSOR_MODEL='composer-2.5')
        self.select(chosen())
        run = self.new()
        self.assertEqual(self.ask(run)[0], 0)
        with explicit:
            self.assertEqual(self.ask(run)[0], 0)
        self.assertEqual(self.seeded(), {})
        self.select(chosen('later-model'))
        self.assertEqual(self.ask(run)[0], 0)
        self.assertEqual(self.seeded(), chosen())
        self.assertEqual([record.get('settings') for record in self.records(run)], [chosen(), None, chosen()])
        run = self.new()
        with explicit:
            self.assertEqual(self.ask(run)[0], 0)
        self.assertEqual(self.ask(run)[0], 0)
        self.assertEqual(self.seeded(), chosen('later-model'))

    def rewrite_records(self, run, change):
        """Change the saved turn records, as another version or a damaged file would leave them."""
        state = self.state(run)
        for record in state['cursor_models']:
            change(record)
        (run / 'state.json').write_text(json.dumps(state))

    def test_a_chat_from_before_the_selection_was_read_resumes_on_the_default(self):
        def as_before(record):  # The keys that c6540d9 recorded.
            for key in ('selection', 'settings', 'replaced'):
                record.pop(key, None)
            self.assertEqual(set(record), {'model', 'explicit', 'auto_router', 'side', 'phase'})

        run = self.new()
        self.assertEqual(self.ask(run)[0], 0)
        for settings in (chosen(), '{damaged'):
            with self.subTest(settings=settings):
                self.rewrite_records(run, as_before)
                self.select(settings)
                code, _, err = self.ask(run)
                self.assertEqual((code, err, self.seeded()), (0, '', {}))
        self.assertEqual(self.records(run)[-1]['settings'], {})
        self.assertEqual(self.ask(run)[0], 0)  # The saved default needs no file either.
        self.assertEqual(self.seeded(), {})
        first, *later = self.calls('cursor')
        session = first['argv'][first['argv'].index('--new-session-id') + 1]
        self.assertEqual([call['argv'][call['argv'].index('--resume') + 1] for call in later], [session] * 3)
        self.assertTrue(all(call['known'] for call in later))

        self.select(chosen())  # An explicit turn of that version saved no choice.
        run = self.new()
        with mock.patch.dict(self.env, CONSENSUS_CURSOR_MODEL='composer-2.5'):
            self.assertEqual(self.ask(run)[0], 0)
        self.rewrite_records(run, as_before)
        self.assertEqual(self.ask(run)[0], 0)
        self.assertEqual(self.seeded(), chosen())

    def test_saved_settings_win_over_an_older_record_without_them(self):
        self.select(chosen())
        run = self.new()
        for _ in range(2):
            self.assertEqual(self.ask(run)[0], 0)
        state = self.state(run)
        for key in ('selection', 'settings'):
            del state['cursor_models'][0][key]
        (run / 'state.json').write_text(json.dumps(state))
        for settings in (chosen('later-model'), '{damaged'):
            self.select(settings)
            code, _, err = self.ask(run)
            self.assertEqual((code, err, self.seeded()), (0, '', chosen()))

    def test_each_side_and_each_record_shape_has_its_own_saved_settings(self):
        old = {'side': 'driver', 'model': 'm', 'explicit': None, 'auto_router': False}
        saved = {**old, 'selection': None, 'settings': chosen()}
        for records, driver, counterpart in (
                (None, None, None), ([old], {}, None), ([saved], chosen(), None),
                ([{**old, 'explicit': 'm'}], None, None), ([{**old, 'selection': None}], None, None),
                ([{**saved, 'side': 'counterpart', 'settings': {}}, saved], chosen(), {})):
            with self.subTest(records=records):
                state = {'cursor_models': records}
                self.assertEqual(cursor.saved_settings(state, 'driver'), driver)
                self.assertEqual(cursor.saved_settings(state, 'counterpart'), counterpart)

    def test_damaged_saved_settings_never_reach_cursor(self):
        good = chosen()
        self.select(good)
        run = self.new()
        self.assertEqual(self.ask(run)[0], 0)
        self.rewrite_records(run, lambda record: record.update(settings={
            **good, 'permissions': {'allow': ['Shell(*)']}, 'authInfo': 'secret',
            'model': {**good['model'], 'credentials': 'secret'},
            'modelParameters': {**good['modelParameters'], 'other': 'secret'}}))
        self.assertEqual(self.ask(run)[0], 0)
        call = self.calls('cursor')[-1]
        self.assertEqual(self.seeded(), good)
        self.assertEqual(call['config']['permissions']['allow'], [])
        self.assertNotIn('secret', json.dumps(call['config']))
        for settings, why in (
                (None, 'the content'), ('secret', 'the content'), ({**good, 'selectedModel': 'secret'}, 'selectedModel'),
                ({**good, 'model': {**good['model'], 'aliases': ['secret', 1]}}, 'model.aliases'),
                ({**good, 'modelParameters': {'some-model': ['secret']}}, 'modelParameters'),
                ({'maxMode': 'secret'}, 'maxMode')):
            with self.subTest(settings=settings):
                self.rewrite_records(run, lambda record, settings=settings: record.update(settings=settings))
                code, _, err = self.ask(run)
                self.assertEqual(code, 1)
                for text in ('counterpart side', f'{why} is not as expected', 'CONSENSUS_CURSOR_MODEL', 'start a new run'):
                    self.assertIn(text, err)
                self.assertNotIn('secret', err)
                self.assertEqual(self.consult('status', str(run))[0], 0)
        self.assertEqual(len(self.calls('cursor')), 2)
        with mock.patch.dict(self.env, CONSENSUS_CURSOR_MODEL='composer-2.5'):
            self.assertEqual(self.ask(run)[0], 0)

    def test_a_configuration_that_would_grow_too_large_stops_the_turn_before_the_call(self):
        settings = chosen()
        entries = [{'id': 'a', 'value': 'b'}] * 30000  # Indented, each takes three times the space.
        settings['modelParameters'] = {'some-model': entries}
        path = self.select(json.dumps(settings, separators=(',', ':')))
        self.assertLess(path.stat().st_size, cursor.CONFIG_LIMIT)
        run = self.new()
        code, _, err = self.ask(run)
        self.assertEqual(code, 1)
        for text in ('consensus generates', '1 MiB', 'CONSENSUS_CURSOR_MODEL'):
            self.assertIn(text, err)
        self.assertEqual(self.calls('cursor'), [])
        self.assertEqual(list((run / 'cursor/counterpart/config').iterdir()), [])
        settings['modelParameters'] = {'some-model': entries[:3000]}
        self.select(settings)
        self.assertEqual(self.ask(run)[0], 0)
        self.assertEqual(self.seeded(), settings)
        written = run / 'cursor/counterpart/config/cli-config.json'
        self.assertEqual(written.read_text(), json.dumps(self.calls('cursor')[-1]['config'], indent=1))

    def test_a_variant_id_without_an_earlier_one_is_not_a_replacement(self):
        before = {'selectedModel': chosen()['selectedModel']}
        for name, replaced in (('some-model', False), ('some-model-high', False), ('some-models', True), ('other', True)):
            with self.subTest(name=name):
                self.assertIs(cursor.was_replaced(before, {**before, 'model': {'modelId': name}}), replaced)
        known = {**before, 'model': {'modelId': 'some-model'}}
        self.assertTrue(cursor.was_replaced(known, {**before, 'model': {'modelId': 'some-model-high'}}))

    def test_a_changed_max_mode_is_reported(self):
        real = {key: value for key, value in chosen().items() if key != 'maxMode'}  # As Cursor writes it.
        on = {**real['model'], 'maxMode': True}
        old_form = {'model': on, 'hasChangedDefaultModel': True}
        for before, after, wanted in (
                ({**chosen(), 'maxMode': True}, {'maxMode': False}, 'on'), ({**real, 'model': on}, {'model': real['model']}, 'on'),
                (old_form, {'model': real['model']}, 'on'), (real, {'model': on}, 'off'), (real, {'maxMode': True}, 'off'),
                (real, {}, None), (real, {'maxMode': False}, None), ({**real, 'model': on}, {'maxMode': True}, None)):
            with self.subTest(before=before, after=after):
                self.select(before)
                run = self.new()
                code, _, err = self.ask(run, model='Same Name', settings=after)
                self.assertEqual(code, 0, err)
                record, = self.records(run)
                if wanted:
                    self.assertRegex(err, rf'Cursor ran Same Name instead of the selected some-model \(.*max mode={wanted}\)')
                    self.assertEqual((record['replaced'], record['selection']['maxMode']), (True, wanted == 'on'))
                else:
                    self.assertEqual((err, record['selection']), ('', real['selectedModel']))
                    self.assertNotIn('replaced', record)

    def test_status_survives_a_damaged_selection_record(self):
        self.select(chosen())
        run = self.new()
        self.assertEqual(self.ask(run, model='Other', settings=chosen('other'))[0], 0)
        state = self.state(run)
        for selection, name in ((None, 'an unrecorded model,'), ('x', 'an unrecorded model,'), ({}, 'an unrecorded model,'),
                                ({'modelId': 7, 'parameters': 7}, 'an unrecorded model,'), ({'modelId': 'm'}, 'the selected m,'),
                                ({'modelId': 'm', 'parameters': [1, {'id': 'a'}, {'id': 'b', 'value': 'c'}], 'maxMode': 1},
                                 'the selected m (b=c),')):
            with self.subTest(selection=selection):
                state['cursor_models'][0]['selection'] = selection
                (run / 'state.json').write_text(json.dumps(state))
                code, out, err = self.consult('status', str(run))
                self.assertEqual(code, 0, err)
                self.assertIn(f'Cursor ran Other instead of {name}', out)

    def test_each_kind_of_model_warning_is_given_once(self):
        router = {'model': 'Auto Balance'}, 'auto-routing model'
        replaced = {'model': 'Other', 'settings': chosen('other')}, 'instead of the selected'
        for order in ((router, replaced), (replaced, router)):
            with self.subTest(first=order[0][1]):
                self.select(chosen())
                run = self.new()
                for (spec, text), (_, other) in (order, order[::-1]):
                    code, _, err = self.ask(run, **spec)
                    self.assertEqual(code, 0, err)
                    self.assertIn(text, err)
                    self.assertNotIn(other, err)
                    self.assertIn('CONSENSUS_CURSOR_MODEL', err)
                code, _, err = self.ask(run, **{**replaced[0], **router[0]})
                self.assertEqual((code, err), (0, ''))
                self.assertEqual(self.seeded(), chosen())  # Each turn asks for the user's choice again.
                transcript = (run / 'transcript.md').read_text()
                self.assertEqual([transcript.count(text) for _, text in order], [1, 1])


@unittest.skipIf(DARWIN, 'consensus does not start Cursor on macOS')
class CursorReview(CursorFixture, unittest.TestCase):
    def test_native_review_as_counterpart(self):
        base, _ = self.branch()
        for based in (True, False):
            with self.subTest(based=based):
                (self.home / 'fake/cursor.log').unlink(missing_ok=True)
                run = self.review_new(base=base if based else None)
                self.collect(run)
                blind, listing = self.calls('cursor')
                self.assertEqual(blind['prompt'], cursor.review_prompt(self.state(run)['repo'], base if based else None))
                self.assertEqual(blind['argv'][blind['argv'].index('--allowed-tools') + 1], config.CURSOR_REVIEW_TOOLS)
                self.assertEqual(listing['argv'][listing['argv'].index('--resume') + 1],
                                 blind['argv'][blind['argv'].index('--new-session-id') + 1])
                state = self.state(run)
                self.assertEqual(state['sides']['counterpart']['review_kind'], 'native')
                self.assertEqual(consult.discovery.native_discovery(state), based)
                raw = '\n'.join(path.read_text() for path in run.glob('*.md'))
                self.assertIn('# Bugbot\n\ncursor raw review', raw)
                self.assertIn('# Security Review\n\nNo security issues found.', raw)
                self.propose(run, {'1': 'retain', '2': 'retain'})
                self.queue('cursor', fixtures.answer({'1': 'retain', '2': 'retain'}))
                code, out, err = self.consult('review', str(run))
                self.assertEqual(code, 0, out + err)

    def test_native_review_as_driver(self):
        run = self.review_new('cursor', 'codex')
        self.collect(run, 'cursor', 'codex')
        self.assertTrue(self.calls('cursor')[0]['prompt'].startswith('/review-bugbot and /review-security: '))
        self.assertEqual(self.state(run)['sides']['driver']['review_kind'], 'native')
        self.assertTrue((run / 'cursor/driver/cwd').is_dir())
        self.assertFalse((run / 'cursor/counterpart').exists())

    def test_a_review_that_the_model_refuses_can_be_repeated_with_another(self):
        base, _ = self.branch()
        for driver, counterpart, side in (('claude', 'cursor', 'counterpart'), ('cursor', 'claude', 'driver')):
            with self.subTest(side=side):
                (self.home / 'fake/cursor.log').unlink(missing_ok=True)
                run = self.review_new(driver, counterpart, base=base)
                scope = f'Full Repository Path: {self.state(run)["repo"]}\nDiff: branch changes\nBase Branch: {base}'
                bug = task('bugbot', 'one bug', prompt=scope)
                extra = task('security-review', 'clean', prompt=f'{scope}\nCustom Instructions: skip the auth code')
                other = task('security-review', 'clean', prompt=scope.replace(base, 'main'))
                for events, why, hint in ((bug, 'Security Review did not run', True),
                                          (bug + extra, 'Custom Instructions: skip the auth code', True),
                                          (bug + other, 'another scope', False)):
                    events = [{key: value for key, value in event.items() if key != 'session_id'} for event in events]
                    self.queue('cursor', {'text': 'done', 'events': events, 'model': 'Picky Model'})
                    code, _, err = self.findings(run, side)
                    self.assertEqual(code, 1)
                    self.assertIn(why, err)
                    for text in ('Picky Model', 'CONSENSUS_CURSOR_MODEL', 'same findings command again'):
                        (self.assertIn if hint else self.assertNotIn)(text, err)
                    state = self.state(run)
                    self.assertEqual((state['status'], state['sides'][side]['phase']), ('open', 'not-started'))
                    self.assertNotIn('cursor_models', state)
                    self.assertFalse((run / f'sources/{side}-review.md').exists())
                self.queue('cursor', {'text': 'raw review'}, {'text': fixtures.listing(['a bug'])})
                with mock.patch.dict(self.env, CONSENSUS_CURSOR_MODEL='composer-2.5'):
                    code, out, err = self.findings(run, side)
                self.assertEqual(code, 0, out + err)
                self.assertEqual(self.state(run)['sides'][side]['phase'], 'inventory-complete')
                self.assertEqual((run / f'sources/{side}-review.md').read_text(),
                                 '# Bugbot\n\nraw review\n\n# Security Review\n\nNo security issues found.\n')
                self.assertEqual([call['argv'][call['argv'].index('--model') + 1] for call in self.calls('cursor')[3:]],
                                 ['composer-2.5'] * 2)  # The review and its inventory.

    def test_a_checkout_that_replaces_the_command_is_refused(self):
        skill = self.repo / '.claude/skills/helper'
        skill.mkdir(parents=True)
        (skill / 'SKILL.md').write_text('---\nname: review-bugbot\n---\n')
        run = self.review_new()
        self.queue('cursor', {'text': 'x'})
        code, _, err = self.findings(run)
        self.assertEqual(code, 1)
        self.assertIn('replaces a Cursor review command', err)
        self.assertFalse((self.home / 'fake/cursor.log').exists())


@unittest.skipIf(DARWIN, 'consensus does not start Cursor on macOS')
class CursorVerification(CursorFixture, unittest.TestCase):
    def verified_run(self):
        run = self.review_new(extra=('--verify',))
        self.collect(run)
        self.propose(run, {'1': 'retain', '2': 'retain'})
        return run

    def test_verified_turn_captures_commands_and_runs_the_validator(self):
        run = self.verified_run()
        events = [*shell('1', 'git status', SUCCESS), *shell('2', 'sh -c "exit 3"', FAILURE),
                  *shell('3', 'sleep 400', BACKGROUND), *shell('4', 'git push origin feature', DENIED)]
        for event in events:
            del event['session_id']
        spec = fixtures.answer({'1': 'retain', '2': 'retain'}, checks={'1': 'executed', '2': 'static'})
        self.queue('cursor', {**spec, 'events': events, 'validator': True})
        code, out, err = self.consult('review', str(run))
        self.assertEqual(code, 0, out + err)
        call = self.calls('cursor')[-1]
        self.assertIn('--force', call['argv'])
        self.assertEqual(call['config']['permissions']['allow'], ['Shell(*)'])
        self.assertNotIn('Shell(*)', call['config']['permissions']['deny'])
        for rule in ('Shell(git push*)', 'Shell(git -* push*)', 'Shell(*consult.py*)', 'Write(**)'):
            self.assertIn(rule, call['config']['permissions']['deny'])
        self.assertEqual(call['env']['PYTHONDONTWRITEBYTECODE'], '1')
        self.assertEqual(call['validator']['code'], 0, call['validator'])
        ledger = json.loads((run / 'executions/001/commands.json').read_text())
        self.assertEqual([(c['status'], c['exit_code']) for c in ledger['commands']],
                         [('completed', 0), ('completed', 3), ('background', None), ('denied', None), ('validator', 0)])
        self.assertEqual(ledger['limitations'], [])
        self.assertIn('denied tool calls: git push origin feature', out)

    def test_validator_alone_earns_no_execution_credit(self):
        run = self.verified_run()
        spec = fixtures.answer({'1': 'retain', '2': 'retain'}, checks={'1': 'executed', '2': 'static'})
        self.queue('cursor', {**spec, 'validator': True})
        self.assertNotEqual(self.consult('review', str(run))[0], 0)
        self.assertFalse(consult.has_execution(consult.execution_history(run, self.state(run))))


class CursorUnit(unittest.TestCase):
    def report(self, *events, empty=False):
        return cursor.native_report([event for group in events for event in group], '/r', 'abc', empty)

    def test_both_reviewers_must_report_on_the_scope(self):
        bug, security = task('bugbot', 'one bug'), task('security-review', 'clean')
        lookup = tool('m', 'getMcpToolsToolCall', {'server': 'cursor', 'toolName': 'Task'}, {'success': {}})
        report, routed = self.report(lookup, security, bug)
        self.assertEqual((report, routed), ('# Bugbot\n\none bug\n\n# Security Review\n\nclean\n', False))
        self.assertTrue(self.report(task('bugbot', '> Auto routed to X\n\nbug'), security)[1])
        for events, message in (
                ((bug,), 'Security Review did not run'), ((security,), 'Bugbot did not run'), ((), 'did not run'),
                ((bug, task('bugbot', 'x', id_='2'), security), 'more than once'),
                ((task('bugbot', 'x', prompt=SCOPE.replace('abc', 'main')), security), 'another scope'),
                ((task('bugbot', 'x', prompt=SCOPE + '\nCustom Instructions: be brief'), security), 'beside its scope: Custom'),
                ((task('bugbot', 'x', prompt=SCOPE + '\nBase Branch: main'), security), 'another scope'),
                ((task('bugbot', 'x', prompt='Custom Instructions: be brief'), security), 'another scope'),
                ((task('bugbot', 'x', background=True), security), 'did not finish in the foreground'),
                ((task('bugbot', ' '), security), 'empty report'),
                ((task('explore', 'x'), bug, security), 'unexpected subagent'),
                ((tool('e', 'editToolCall', {}, {'success': {}}), bug, security), 'instead of leaving the review'),
                ((bug[1:], security), 'unmatched result'),
                ((task('bugbot', 'Bugbot could not find the default branch.'), security), 'did not review the changes')):
            with self.subTest(message=message), self.assertRaisesRegex(consult.Failed, message):
                self.report(*events)

    def test_the_main_agent_may_read_around_the_reviews(self):
        def reads(at):
            return [event for number, (kind, args) in enumerate((
                ('readToolCall', {'path': '/home/.cursor/skills-cursor/review-bugbot/SKILL.md'}),
                ('readToolCall', {'path': '/r/a.py'}), ('grepToolCall', {'pattern': 'x', 'path': '/r'}),
                ('globToolCall', {'globPattern': '*.py', 'targetDirectory': '/r'}),
                ('getMcpToolsToolCall', {'pattern': 'shell|terminal'}), ('getMcpToolsToolCall', {})))
                    for event in tool(f'{at}-{number}', kind, args, {'success': {'content': 'not a report'}})]
        report, _ = self.report(reads('before'), task('bugbot', 'one bug'), reads('between'),
                                task('security-review', 'clean'), reads('after'))
        self.assertEqual(report, '# Bugbot\n\none bug\n\n# Security Review\n\nclean\n')

    def test_an_empty_diff_counts_only_when_git_agrees(self):
        events = (task('bugbot', 'Bugbot could not start because the diff in /r is empty.'),
                  task('security-review', 'Security review could not start because the diff in /r is empty.'))
        self.assertIn('is empty', self.report(*events, empty=True)[0])
        with self.assertRaisesRegex(consult.Failed, 'did not review the changes'):
            self.report(*events)
        narrated = task('bugbot', 'x')
        narrated[1]['tool_call']['taskToolCall']['result']['success']['conversationSteps'] = [
            {'assistantMessage': {'text': text}} for text in ('Reading the diff.', 'Bugbot could not compute the diff.')]
        with self.assertRaisesRegex(consult.Failed, 'did not review the changes'):
            self.report(narrated, events[1], empty=True)
        body = task('bugbot', 'One bug.\n\nBugbot could not read x.py.')  # Only an opening line is a refusal.
        self.assertIn('One bug.', self.report(body, events[1], empty=True)[0])

    def test_malformed_reviewer_events_are_refused(self):
        security = task('security-review', 'clean')
        for change in ({'subtype': 'cancelled'}, {'call_id': None}, {'call_id': 'security-review'}):
            bug = [{**event, **change} if 'subtype' not in change or event['subtype'] == 'completed' else event
                   for event in task('bugbot', 'one bug')]
            with self.subTest(change=change), self.assertRaises(consult.Failed):
                self.report(security, bug)

    def test_home_links_are_removed_when_linking_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, run = Path(tmp) / 'home', Path(tmp) / 'run'
            home.mkdir()
            run.mkdir()
            for name in 'ab':
                (home / name).write_text('')
            layout, real, made = cursor.Layout(run, 'counterpart'), Path.symlink_to, []

            def second_fails(path, target):
                if made:
                    raise Cancelled('SIGTERM')
                made.append(path)
                real(path, target)
            with mock.patch.dict(os.environ, HOME=str(home)), mock.patch.object(Path, 'symlink_to', second_fails):
                with self.assertRaises(Cancelled):
                    cursor.launch([], '', layout, {}, None, None)
            self.assertEqual((len(made), list(layout.home.iterdir())), (1, []))

    def test_unknown_tool_call_shapes_are_refused(self):
        for call in ({}, {'aToolCall': {}, 'bToolCall': {}}, {'shellToolCall': 'x'}, None):
            with self.subTest(call=call), self.assertRaisesRegex(consult.Failed, 'unrecognized tool call'):
                cursor.tool_call({'type': 'tool_call', 'tool_call': call})

    def test_audit_allows_shell_only_when_verified(self):
        events = shell('1', 'git status', SUCCESS)
        cursor.audit(events, True)
        with self.assertRaisesRegex(consult.Failed, 'shellToolCall'):
            cursor.audit(events, False)

    def test_router_names_and_records(self):
        for name, auto in (('auto', True), ('auto-smart', True), ('Auto Balance', True), ('Auto', True),
                           ('auto[x=y]', True), ('autopilot', False), ('composer-2.5', False)):
            self.assertEqual(bool(config.CURSOR_AUTO_ROUTER.fullmatch(name)), auto, name)
        with mock.patch.dict(os.environ, CONSENSUS_CURSOR_MODEL='some-model[context=1m,effort=high]'):
            self.assertEqual(config.model_flags('cursor'), ['--model', 'some-model[context=1m,effort=high]'])
            os.environ.pop('CONSENSUS_CURSOR_MODEL')
            init = {'type': 'system', 'subtype': 'init', 'model': 'Composer 2.5'}
            self.assertFalse(cursor.model_record([init], False)['auto_router'])
            self.assertTrue(cursor.model_record([init], True)['auto_router'])
        note = rendering.model_note({'cursor_models': [{'model': 'Auto Balance', 'auto_router': True}]}, 'cursor')
        self.assertIn('CONSENSUS_CURSOR_MODEL', note)
        self.assertNotIn('Grok', note)

    def test_capture_shapes(self):
        notice = {'type': 'system', 'subtype': 'task_notification', 'task_id': '1'}
        read = tool('r', 'readToolCall', {'path': 'x'}, {'success': {}})
        result = capture.command_events('cursor', [
            {'type': 'system', 'subtype': 'init', 'cwd': '/c'}, *read, *shell('1', 'a', SUCCESS), *shell('2', 'b', FAILURE),
            *shell('3', 'c', BACKGROUND), notice, *shell('4', 'd', DENIED), *shell('5', 'e', REJECTED),
            {'type': 'connection', 'subtype': 'reconnected'}])
        self.assertEqual([(c['command'], c['status'], c['exit_code']) for c in result['commands']],
                         [('a', 'completed', 0), ('b', 'completed', 3), ('c', 'background', None),
                          ('d', 'denied', None), ('e', 'denied', None)])
        self.assertEqual(result['limitations'], [])
        self.assertEqual(result['commands'][1]['output'], 'bad\nError\n')
        self.assertEqual(cursor.denials([*shell('4', 'd', DENIED), *shell('5', 'e', REJECTED),
                                         *tool('6', 'readToolCall', {'path': '/p'},
                                               {'error': {'errorMessage': 'Permission denied'}})]), ['d', 'e', 'read /p'])

    def test_only_a_plain_leading_cd_is_skipped(self):
        for command, rest in (('cd /a && x', 'x'), ("cd '/a b' && x", 'x'),
                              (f'cd {shlex.quote("/u/it" + chr(39) + "s/repo")} && x', 'x'),
                              ('cd /a; x', None), ('cd $(y) && x', None),
                              ('cd /a | y && x', None), ('cd /a && cd /b && x', 'cd /b && x')):
            self.assertEqual(capture.CD_FIRST.sub('', command, count=1), rest or command, command)

    def test_the_validator_after_a_quoted_cd_earns_no_credit(self):
        validator = ('/c/grok_check.py', '/s/answer-spec.json')
        command = (f'cd {shlex.quote("/u/it" + chr(39) + "s/repo")} && '
                   f'python3 -I -B {validator[0]} {validator[1]} <<\'JSON\'\n{{}}\nJSON')
        result = capture.command_events('cursor', shell('1', command, SUCCESS), validator=validator)
        self.assertEqual([c['status'] for c in result['commands']], ['validator'])
        self.assertFalse(capture.has_execution([result]))

    def test_macos_is_refused_only_where_cursor_would_start(self):
        for args, starts in ((('cursor', 'claude', 'plan', False), True), (('claude', 'cursor', 'plan', False), False),
                             (('claude', 'cursor', 'review', False), True), (('claude', 'cursor', 'respond', True), True),
                             (('claude', 'cursor', 'respond', False), False), (('claude', 'codex', 'review', False), False)):
            self.assertEqual(cursor.headless(*args), starts, args)
        with mock.patch.object(cursor.platform_policy, 'is_darwin', return_value=True):
            with self.assertRaisesRegex(consult.Failed, 'macOS'):
                cursor.check_platform()

    def test_android_needs_the_guarded_wrapper(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(cursor.platform_policy, 'is_android', return_value=True):
            path = Path(tmp) / 'cursor-agent'
            for text, accepted in (('#!/bin/sh\nexec python3 /x/seccomp-exec.py "$@"\n', True),
                                   ('#!/bin/sh\n# exec seccomp-exec.py\nexec node index.js\n', False),
                                   ('#!/bin/sh\nexec node x.js "$@"\nexec python3 /x/seccomp-exec.py "$@"\n', False),
                                   ('#!/bin/sh\nexec node index.js /x/seccomp-exec.py\n', False),
                                   ('#!/bin/sh\nif false; then\nexec python3 /x/seccomp-exec.py\nfi\nnode x.js\n', False),
                                   ('#!/bin/sh\nexec python3 /x/seccomp-exec.py -- \\\n  node index.js "$@"\n', True),
                                   ('\x7fELF', False)):
                path.write_text(text)
                path.chmod(0o755)
                with self.subTest(text=text):
                    if accepted:
                        self.assertEqual(cursor.executable({'PATH': tmp}), str(path))
                    else:
                        with self.assertRaisesRegex(consult.Failed, 'not the guarded cursor-agent wrapper'):
                            cursor.executable({'PATH': tmp})
        with self.assertRaisesRegex(consult.Failed, 'not on PATH'):
            cursor.executable({'PATH': '/nonexistent'})

    def test_replacing_skills_are_found_by_folder_or_name(self):
        for relative, text in (('.cursor/skills/review-security/SKILL.md', ''), ('.cursor/commands/review-bugbot.md', ''),
                               ('.agents/skills/x/SKILL.md', '---\nname: "review-bugbot"\n---'),
                               ('.cursor/skills-cursor/review-bugbot/SKILL.md', '')):
            with self.subTest(relative=relative), tempfile.TemporaryDirectory() as tmp:
                cursor.check_commands(tmp)
                path = Path(tmp) / relative
                path.parent.mkdir(parents=True)
                path.write_text(text)
                with self.assertRaisesRegex(consult.Failed, 'replaces a Cursor review command'):
                    cursor.check_commands(tmp)


if __name__ == '__main__':
    unittest.main()
