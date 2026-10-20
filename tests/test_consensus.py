"""consensus/consult.py against fake codex and claude executables, plus real git.

Agreement must be unreachable from every failure: each case that ends anywhere but
"agreed" uses a verdict that would agree if the guard under test were removed.
Every snapshot escape below was first reproduced by a Codex counterpart reviewing
this skill; each subtest edits the repository one way the snapshot once missed.
"""
import http.server
import importlib.util
import json
import os
from pathlib import Path
import fcntl
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
CONSULT = REPO / 'toolkit/skills/consensus/consult.py'
spec = importlib.util.spec_from_file_location('consult', CONSULT)
consult = importlib.util.module_from_spec(spec)
spec.loader.exec_module(consult)
QUIET = {**os.environ, **consult.QUIET_GIT}  # What consult.py gives every git it starts.

# Plays back $HOME/fake/<name>.json, one response per call, and logs each call.
# Written behind an absolute shebang: Termux resolves /usr/bin/env only with termux-exec preloaded.
FAKE = r'''import json, os, sys, time
from pathlib import Path
name = Path(sys.argv[0]).name
fake = Path(os.environ['HOME']) / 'fake'
queue = json.loads((fake / f'{name}.json').read_text())
spec = queue.pop(0)
(fake / f'{name}.json').write_text(json.dumps(queue))
argv = sys.argv[1:]
with open(fake / f'{name}.log', 'a') as log:
    log.write(json.dumps({'argv': argv, 'stdin': sys.stdin.read(), 'env': dict(os.environ)}) + '\n')
if spec.get('write'):
    Path(spec['write']).write_text('changed')
if spec.get('ready'):  # Handshake for kill tests: write first if asked, then report the pid and wait.
    if spec.get('ready_write'):
        Path(spec['ready_write']).write_text('changed')
    (fake / 'ready').write_text(str(os.getpid()))
    time.sleep(60)
if spec.get('chmod'):
    os.chmod(spec['chmod'], 0)
if spec.get('corrupt_index'):
    (Path(spec['corrupt_index']) / '.git/index').write_bytes(b'not an index')
if spec.get('background'):  # A child left running in the counterpart's process group.
    import subprocess
    bg = spec['background']
    marker, started = fake / 'bg-wrote', fake / 'bg-started'
    code = (f"import time; open({str(started)!r}, 'w').close(); time.sleep({bg['delay']}); "
            f"open({bg['target']!r}, 'w').write('late'); open({str(marker)!r}, 'w').close(); time.sleep(60)")
    subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)
    while bg.get('wait') and not marker.exists():
        time.sleep(0.05)
time.sleep(spec.get('sleep', 0))
text = spec['text'] if isinstance(spec['text'], str) else json.dumps(spec['text'])
if name == 'codex':
    thread = spec.get('thread') or (argv[argv.index('resume') + 1] if 'resume' in argv else 'codex-1')
    print(json.dumps({'type': 'thread.started', 'thread_id': thread}))
    print('not json')
    if spec.get('complete', True):
        print(json.dumps({'type': 'turn.completed'}))
    Path(argv[argv.index('-o') + 1]).write_text(text)
else:
    thread = spec.get('thread') or (argv[argv.index('--resume') + 1] if '--resume' in argv else 'claude-1')
    event = {'type': 'result', 'subtype': 'success', 'is_error': False, 'session_id': thread, 'result': text,
             'permission_denials': [{'tool_name': 'Read', 'tool_input': {'command': c}} for c in spec.get('denied', [])]}
    if '--json-schema' in argv:
        event['structured_output'] = json.loads(text)
    print(json.dumps(event))
sys.exit(spec.get('exit', 0))
'''


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def verdict(revision=1, overall='agree', positions=('agree', 'agree'), adds=0):
    items = [{'id': str(n), 'position': p, 'evidence': f'e{n}', 'comment': f'c{n}'}
             for n, p in enumerate(positions, 1)]
    items += [{'id': f'add-{n}', 'position': 'add', 'evidence': 'e', 'comment': 'missing'} for n in range(adds)]
    return {'revision': revision, 'verdict': overall, 'items': items}


def run_git(repo, *args):
    subprocess.run(['git', '-C', str(repo), '-c', 'user.email=t@t', '-c', 'user.name=t',
                    '-c', 'protocol.file.allow=always', *args], check=True, capture_output=True)


def make_repo(path, files=None):
    path.mkdir(parents=True)
    for name, text in (files or {'tracked.txt': 'x\n'}).items():
        (path / name).write_text(text)
    run_git(path, 'init', '-q')
    run_git(path, 'add', '.')
    run_git(path, 'commit', '-q', '-m', 'init')
    return path


class Consult(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.repo = make_repo(self.home / 'repo')
        bin_ = self.home / 'bin'
        bin_.mkdir()
        (self.home / 'fake').mkdir()
        for name in ('codex', 'claude'):
            (bin_ / name).write_text(f'#!{sys.executable}\n' + FAKE)
            (bin_ / name).chmod(0o755)
        self.env = {**os.environ, 'HOME': str(self.home), 'XDG_STATE_HOME': str(self.home / 'state'),
                    'PATH': f'{bin_}:{os.environ["PATH"]}', 'BUN_OPTIONS': '--preload ../x.js',
                    'CONSENSUS_TIMEOUT': '30'}
        for marker in ('CLAUDECODE', 'CODEX_THREAD_ID'):  # This suite runs inside either harness.
            self.env.pop(marker, None)

    def script(self, name, *responses):
        (self.home / 'fake' / f'{name}.json').write_text(json.dumps(list(responses)))

    def calls(self, name):
        log = self.home / 'fake' / f'{name}.log'
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def consult(self, *args, stdin='', env=None):
        result = subprocess.run([sys.executable, '-I', str(CONSULT), *args], input=stdin, capture_output=True,
                                text=True, cwd=self.repo, env=env or self.env)
        return result.returncode, result.stdout, result.stderr

    def new(self, counterpart='codex', rounds=3, plan='1. do a\n2. do b\n', mode='plan', extra=()):
        code, out, err = self.consult('new', '--with', counterpart, '--mode', mode, '--title', 'T',
                                      '--rounds', str(rounds), *extra)
        self.assertEqual(code, 0, err)
        run = Path(out.strip())
        (run / 'plan.md').write_text(plan)
        return run

    def state(self, run):
        return json.loads((run / 'state.json').read_text())

    # ---- agreement ------------------------------------------------------------

    def test_agreement_on_current_revision(self):
        run = self.new()
        self.script('codex', {'text': verdict()})
        code, out, err = self.consult('review', str(run))
        self.assertEqual(code, 0, err)
        self.assertIn('CONSENSUS: agreed', out)
        self.assertIn('# Agreed: revision 1', (run / 'outcome.md').read_text())
        self.assertEqual(self.state(run)['status'], 'agreed')

    def test_not_agreement(self):
        cases = {'summary agrees, an item objects': verdict(positions=('agree', 'object')),
                 'everything agrees but an item is added': verdict(adds=1),
                 'summary objects': verdict(overall='object')}
        for label, answer in cases.items():
            with self.subTest(label):
                run = self.new()
                self.script('codex', {'text': answer})
                code, out, _ = self.consult('review', str(run))
                self.assertEqual(code, 3)
                self.assertIn('CONSENSUS: objections', out)
                self.assertFalse((run / 'outcome.md').exists())

    def test_verdict_must_cover_every_plan_item_once(self):
        def items(*ids):
            return {'revision': 1, 'verdict': 'agree',
                    'items': [{'id': i, 'position': 'agree', 'evidence': '', 'comment': ''} for i in ids]}
        cases = {'item 2 unanswered': (items('1'), "missing ['2']"),
                 'no items': (items(), "missing ['1', '2']"),
                 'item 1 twice': (items('1', '1', '2'), "repeated ['1']"),
                 'unknown id': (items('1', '2', '3'), "repeated ['3']"),
                 'id not the number alone': (items('1.', '2'), "missing ['1']")}
        for label, (answer, message) in cases.items():
            with self.subTest(label), self.assertRaises(consult.Failed) as raised:
                consult.validate(answer, 1, ['1', '2'], 'codex')
            self.assertIn(message, str(raised.exception))
        consult.validate(items('2', '1'), 1, ['1', '2'], 'codex')  # Order does not matter.

    def test_verdict_schema_is_enforced_locally(self):
        good = verdict()
        cases = {'revision is a bool': {**good, 'revision': True},
                 'revision is a string': {**good, 'revision': '1'},
                 'unknown verdict': {**good, 'verdict': 'mostly'},
                 'extra top-level key': {**good, 'note': 'x'},
                 'missing top-level key': {k: v for k, v in good.items() if k != 'verdict'},
                 'items not a list': {**good, 'items': {'1': 'agree'}},
                 'item missing evidence': {**good, 'items': [{k: v for k, v in i.items() if k != 'evidence'}
                                                             for i in good['items']]},
                 'item extra key': {**good, 'items': [{**i, 'severity': 'high'} for i in good['items']]},
                 'item position unknown': {**good, 'items': [{**i, 'position': 'fine'} for i in good['items']]},
                 'item comment not a string': {**good, 'items': [{**i, 'comment': None} for i in good['items']]}}
        for label, answer in cases.items():
            with self.subTest(label), self.assertRaises(consult.Failed):
                consult.validate(answer, 1, ['1', '2'], 'codex')
        consult.validate(good, 1, ['1', '2'], 'codex')
        # End to end once: an invalid verdict exits 1 and the run is not agreed.
        run = self.new()
        self.script('codex', {'text': cases['revision is a bool']})
        self.assertEqual(self.consult('review', str(run))[0], 1)
        self.assertEqual(self.state(run)['status'], 'open')

    def test_verdict_for_another_revision_fails(self):
        run = self.new()
        self.script('codex', {'text': verdict(revision=2)})
        code, _, err = self.consult('review', str(run))
        self.assertEqual(code, 1)
        self.assertIn('answered revision 2, not 1', err)

    def test_changed_plan_is_a_new_revision(self):
        run = self.new()
        self.script('codex', {'text': verdict(positions=('object', 'agree'))}, {'text': verdict(revision=1)},
                    {'text': verdict(revision=2)})
        self.assertEqual(self.consult('review', str(run))[0], 3)
        (run / 'plan.md').write_text('1. do a better\n2. do b\n')
        # An agreement with the superseded revision must not count.
        self.assertEqual(self.consult('review', str(run))[0], 1)
        self.assertEqual(self.consult('review', str(run))[0], 0)
        self.assertEqual(self.state(run)['revision'], 2)
        self.assertEqual((run / 'plan.r1.md').read_text(), '1. do a\n2. do b\n')

    def test_unchanged_plan_keeps_its_revision(self):
        run = self.new()
        self.script('codex', {'text': verdict(positions=('object', 'agree'))}, {'text': verdict(revision=1)})
        self.assertEqual(self.consult('review', str(run))[0], 3)
        self.assertEqual(self.consult('review', str(run), stdin='Item 1 stands: see a.py:3')[0], 0)
        self.assertIn('Item 1 stands: see a.py:3', self.calls('codex')[1]['stdin'])

    def test_round_limit(self):
        run = self.new(rounds=2)
        self.script('codex', *[{'text': verdict(positions=('object', 'agree'))}] * 2)
        self.assertEqual(self.consult('review', str(run))[0], 3)
        code, out, _ = self.consult('review', str(run))
        self.assertEqual(code, 4)
        outcome = (run / 'outcome.md').read_text()
        self.assertIn('No consensus after 2 rounds', outcome)
        self.assertIn('**1** (object): c1', outcome)
        self.assertNotIn('**2**', outcome)
        # A closed run takes no further turns.
        self.assertEqual(self.consult('review', str(run))[0], 1)

    def test_plans_without_usable_item_numbers_are_refused_before_any_turn(self):
        for plan, message in (('  \n', 'is empty'), ('- a\n- b\n', 'no numbered items'),
                              ('1. a\n1. b\n', "numbers an item twice: ['1']")):
            with self.subTest(plan):
                run = self.new(plan=plan)
                code, _, err = self.consult('review', str(run))
                self.assertEqual(code, 1)
                self.assertIn(message, err)
        self.assertEqual(self.calls('codex'), [])

    # ---- failures never become agreement -------------------------------------

    def test_counterpart_failure_modes(self):
        cases = {'nonzero exit': {'text': verdict(), 'exit': 1},
                 'turn not completed': {'text': verdict(), 'complete': False},
                 'not json': {'text': 'I agree with everything'},
                 'empty answer': {'text': ''},
                 'thread switched': {'text': verdict(), 'thread': 'other'}}
        for label, spec in cases.items():
            with self.subTest(label):
                run = self.new()
                first = [{'text': 'my view'}] if label == 'thread switched' else []
                self.script('codex', *first, spec)
                if first:
                    self.assertEqual(self.consult('ask', str(run), stdin='q')[0], 0)
                self.assertEqual(self.consult('review', str(run))[0], 1)
                self.assertFalse((run / 'outcome.md').exists())
                self.assertEqual(self.state(run)['status'], 'open')  # Verified unchanged: usable again.

    def test_empty_free_text_answer_fails(self):
        # review's JSON parse would catch an empty verdict anyway; ask has only this check.
        run = self.new()
        self.script('codex', {'text': '  \n'})
        code, out, err = self.consult('ask', str(run), stdin='q')
        self.assertEqual((code, out), (1, ''))
        self.assertIn('empty answer', err)

    def test_counterpart_that_edits_the_repo_aborts_the_run(self):
        # The failing variants are the reproduced bypass: a turn that wrote and then
        # failed left the run open, and a retry could agree.
        cases = {'tracked edit': ('tracked.txt', {}), 'new untracked file': ('new.txt', {}),
                 'edit then nonzero exit': ('tracked.txt', {'exit': 1}),
                 'edit then timeout': ('tracked.txt', {'sleep': 20})}
        for label, (target, extra) in cases.items():
            with self.subTest(label):
                run_git(self.repo, 'checkout', '-q', '--', '.')
                run_git(self.repo, 'clean', '-fdq')
                self.env['CONSENSUS_TIMEOUT'] = '1' if 'sleep' in extra else '30'
                run = self.new()
                self.script('codex', {'text': verdict(), 'write': str(self.repo / target), **extra},
                            {'text': verdict()})
                code, _, err = self.consult('review', str(run))
                self.assertEqual(code, 1)
                self.assertIn('changed the repository', err)
                self.assertIn(target, err)  # The manifest names what changed.
                self.assertEqual(self.state(run)['status'], 'aborted')
                self.assertEqual(self.consult('review', str(run))[0], 1)  # Aborted for good.

    def test_timeout_kills_the_turn(self):
        run = self.new()
        self.script('codex', {'text': verdict(), 'sleep': 20})
        self.env['CONSENSUS_TIMEOUT'] = '1'
        code, _, err = self.consult('review', str(run))
        self.assertEqual(code, 1)
        self.assertIn('timed out', err)

    def test_background_child_is_killed_before_it_can_write(self):
        run = self.new()
        target = self.repo / 'tracked.txt'
        self.script('codex', {'text': verdict(), 'background': {'delay': 1, 'target': str(target)}})
        code, _, err = self.consult('review', str(run))
        self.assertEqual(code, 0, err)  # Nothing changed, so the verdict stands.
        time.sleep(1.5)  # Past the child's 1 s delay: had it survived, it would have written.
        self.assertEqual(target.read_text(), 'x\n')

    def test_background_write_that_landed_aborts_the_run(self):
        run = self.new()
        self.script('codex', {'text': verdict(), 'background': {'delay': 0, 'target': str(self.repo / 'tracked.txt'),
                                                                'wait': True}})
        code, _, err = self.consult('review', str(run))
        self.assertEqual(code, 1)
        self.assertIn('changed the repository', err)
        self.assertEqual(self.state(run)['status'], 'aborted')

    def test_cancelled_consult_stops_the_counterpart(self):
        run = self.new()
        target = self.repo / 'tracked.txt'
        self.script('codex', {'text': verdict(), 'sleep': 20,
                              'background': {'delay': 1, 'target': str(target)}})
        proc = subprocess.Popen([sys.executable, '-I', str(CONSULT), 'review', str(run)], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=self.repo, env=self.env)
        started, deadline = self.home / 'fake/bg-started', time.time() + 10
        while not started.exists() and time.time() < deadline:  # The child exists to be killed.
            time.sleep(0.05)
        self.assertTrue(started.exists(), 'background child never started')
        proc.send_signal(signal.SIGTERM)
        _, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 1)
        self.assertIn('cancelled (SIGTERM)', err)
        time.sleep(1.5)
        self.assertEqual(target.read_text(), 'x\n')

    def clean_filter(self, command):
        """Every file through `command` as git's clean filter, and tracked.txt modified, so
        that `git status` reads it through the filter (same size: content decides)."""
        (self.repo / '.gitattributes').write_text('* filter=w\n')
        run_git(self.repo, 'add', '.')
        run_git(self.repo, 'commit', '-qm', 'filter')
        run_git(self.repo, 'config', 'filter.w.clean', command)
        (self.repo / 'tracked.txt').write_text('y\n')

    def test_a_writing_clean_filter_during_the_dirty_check_aborts_the_run(self):
        # `git status` runs clean filters on modified files; one that writes must trip the
        # check, not become the snapshot's baseline.
        self.clean_filter('sh -c "touch side-effect; cat"')
        run = self.new()
        self.script('codex', {'text': 'view'})
        code, _, err = self.consult('ask', str(run), stdin='q')
        self.assertTrue((self.repo / 'side-effect').exists())  # Control: the filter did run.
        self.assertEqual(code, 1)
        self.assertIn('side-effect', err)
        self.assertEqual(self.state(run)['status'], 'aborted')

    def test_a_writer_left_behind_by_a_clean_filter_is_killed(self):
        # consult's own `git status` runs the filter; a writer it forks into the background
        # must die with git, not write after the final snapshot of an agreed run.
        (self.repo / 'other.txt').write_text('before\n')
        ran, go, other = self.home / 'filter-ran', self.home / 'go', self.repo / 'other.txt'
        # The writer waits for `go`, created once consult has returned: after the final snapshot.
        self.clean_filter(f'touch {ran}; (until [ -e {go} ]; do sleep 0.05; done; echo late > {other}) '
                          f'</dev/null >/dev/null 2>&1 & cat')
        run = self.new(plan='1. do a\n')
        self.script('codex', {'text': verdict(positions=('agree',))})
        code, _, err = self.consult('review', str(run))
        self.assertTrue(ran.exists())  # Control: the filter did run.
        self.assertEqual(code, 0, err)
        go.touch()
        time.sleep(0.5)  # Ten polls: a surviving writer would have written by now.
        self.assertEqual(other.read_text(), 'before\n')

    def test_unreadable_file_aborts_the_run(self):
        run = self.new()
        target = self.repo / 'tracked.txt'
        self.addCleanup(os.chmod, target, 0o644)
        self.script('codex', {'text': verdict(), 'chmod': str(target)})
        code, _, err = self.consult('review', str(run))
        self.assertEqual(code, 1)
        self.assertIn('could not verify the repository', err)
        self.assertRegex(err, r'cannot read \S*/tracked\.txt')  # The path, not a traceback.
        self.assertNotIn('Traceback', err)
        self.assertEqual(self.state(run)['status'], 'aborted')

    def test_interrupted_verification_aborts_the_run(self):
        # A second SIGTERM during the post-turn snapshot: in-process, so the interruption
        # lands exactly there.
        run = self.new()
        state = self.state(run)
        with mock.patch.object(consult, 'snapshot', side_effect=[{}, consult.Cancelled('SIGTERM')]), \
                mock.patch.dict(consult.TURN, {'codex': lambda *args: ('t-1', 'answer', [])}), \
                self.assertRaises(consult.Cancelled):
            consult.turn(str(run), state, 'prompt', None)
        self.assertEqual(self.state(run)['status'], 'in-progress')  # Unverified, on disk.
        code, _, err = self.consult('review', str(run))
        self.assertEqual(code, 1)
        self.assertIn('unverified', err)

    def test_sigkilled_consult_leaves_the_run_unusable(self):
        for label, write in (('no write', False), ('wrote first', True)):
            with self.subTest(label):
                run_git(self.repo, 'checkout', '-q', '--', '.')
                (self.home / 'fake/ready').unlink(missing_ok=True)
                (self.home / 'fake/codex.log').unlink(missing_ok=True)
                run = self.new()
                spec = {'text': verdict(), 'ready': True}
                if write:
                    spec['ready_write'] = str(self.repo / 'tracked.txt')
                self.script('codex', spec)
                proc = subprocess.Popen([sys.executable, '-I', str(CONSULT), 'review', str(run)],
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, cwd=self.repo, env=self.env)
                ready, deadline = self.home / 'fake/ready', time.time() + 15
                while not ready.exists() and time.time() < deadline:
                    time.sleep(0.05)
                self.assertTrue(ready.exists(), 'counterpart never started')
                fake_pid = int(ready.read_text())
                self.addCleanup(lambda pid=fake_pid: os.killpg(pid, signal.SIGKILL) if pid_alive(pid) else None)
                proc.send_signal(signal.SIGKILL)  # No handler can run: the uncatchable case.
                proc.wait(timeout=10)
                self.assertEqual(self.state(run)['status'], 'in-progress')
                for verb in ('ask', 'review'):
                    code, _, err = self.consult(verb, str(run), stdin='q')
                    self.assertEqual(code, 1)
                    self.assertIn('unverified', err)
                self.assertEqual(len(self.calls('codex')), 1)  # Refused before any counterpart launch.

    def test_a_held_lock_refuses_a_second_invocation(self):
        run = self.new()
        with open(run / 'lock', 'a') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, _, err = self.consult('review', str(run))
        self.assertEqual(code, 1)
        self.assertIn('another consult.py is running', err)
        self.assertEqual(self.calls('codex'), [])

    def test_runs_from_an_older_consult_are_refused(self):
        for label, legacy in (('no format', {'format': None}), ('base without a pinned commit',
                                                                {'format': None, 'base': 'HEAD', 'base_sha': None})):
            with self.subTest(label):
                run = self.new()
                state = {k: v for k, v in {**self.state(run), **legacy}.items() if v is not None or k == 'thread'}
                (run / 'state.json').write_text(json.dumps(state))
                code, _, err = self.consult('review', str(run))
                self.assertEqual(code, 1)
                self.assertIn('older consult.py', err)
        self.assertEqual(self.calls('codex'), [])

    def test_unverifiable_repository_aborts_the_run(self):
        run = self.new()
        self.script('codex', {'text': verdict(), 'corrupt_index': str(self.repo)})
        code, _, err = self.consult('review', str(run))
        self.assertEqual(code, 1)
        self.assertIn('could not verify the repository', err)
        self.assertEqual(self.state(run)['status'], 'aborted')

    # ---- threads and invocation -----------------------------------------------

    def test_codex_thread_is_resumed_without_connectors(self):
        run = self.new()
        self.script('codex', {'text': 'my independent view', 'thread': 'th-9'}, {'text': verdict()})
        code, out, _ = self.consult('ask', str(run), stdin='What would you do?')
        self.assertEqual((code, out.strip()), (0, 'my independent view'))
        self.assertEqual(self.consult('review', str(run))[0], 0)
        first, second = self.calls('codex')
        self.assertNotIn('resume', first['argv'])
        self.assertIn('You are the counterpart', first['stdin'])
        self.assertEqual(second['argv'][:3], ['exec', 'resume', 'th-9'])
        self.assertNotIn('You are the counterpart', second['stdin'])
        for call in (first, second):
            argv = call['argv']
            self.assertIn('sandbox_mode="read-only"', argv)
            self.assertLessEqual(consult.QUIET_GIT.items(), call['env'].items())
            for flag in ('--ignore-user-config', '--ignore-rules'):
                self.assertIn(flag, argv)
            disabled = {argv[i + 1] for i, a in enumerate(argv) if a == '--disable'}
            self.assertLessEqual({'apps', 'plugins', 'remote_plugin', 'hooks', 'multi_agent'}, disabled)
        self.assertIn('--output-schema', second['argv'])

    def test_claude_has_no_shell_no_mcp_and_gets_git_context(self):
        (self.repo / 'tracked.txt').write_text('uncommitted edit\n')
        run = self.new(counterpart='claude')
        self.script('claude', {'text': 'view', 'thread': 's-1', 'denied': ['x']}, {'text': verdict()})
        code, out, _ = self.consult('ask', str(run), stdin='q')
        self.assertEqual(code, 0)
        self.assertIn('denied tool calls: x', out)
        self.assertEqual(self.consult('review', str(run))[0], 0)
        first, second = self.calls('claude')
        for call in (first, second):
            argv = call['argv']
            self.assertNotIn('Bash', ' '.join(argv))
            self.assertEqual(argv[argv.index('--tools') + 1], 'Read,Grep,Glob')
            self.assertEqual(argv[argv.index('--permission-mode') + 1], 'dontAsk')
            self.assertEqual(argv[argv.index('--disallowedTools') + 1], 'mcp__*')
            self.assertEqual(json.loads(argv[argv.index('--mcp-config') + 1]), {'mcpServers': {}})
            self.assertIn('--strict-mcp-config', argv)
            self.assertEqual(call['env'].get('ENABLE_CLAUDEAI_MCP_SERVERS'), 'false')
            self.assertLessEqual(consult.QUIET_GIT.items(), call['env'].items())
            self.assertNotIn('BUN_OPTIONS', call['env'])
            self.assertEqual(argv[argv.index('--add-dir') + 1], str(run / 'context'))
            self.assertIn(str(run / 'context'), call['stdin'])
        self.assertIn('uncommitted edit', (run / 'context/diff.txt').read_text())
        self.assertFalse((run / 'context/base.diff').exists())  # Only with --base.
        self.assertNotIn('base.diff', first['stdin'])
        self.assertIn('init', (run / 'context/log.txt').read_text())
        self.assertEqual(second['argv'][second['argv'].index('--resume') + 1], 's-1')
        self.assertIn('--json-schema', second['argv'])

    def test_claude_gets_the_committed_branch_diff_with_base(self):
        run_git(self.repo, 'switch', '-qc', 'feature')
        (self.repo / 'feature.txt').write_text('committed change\n')
        run_git(self.repo, 'add', 'feature.txt')
        run_git(self.repo, 'commit', '-qm', 'feature')
        run = self.new('claude', mode='review', extra=('--base', 'HEAD~1'))
        self.script('claude', {'text': 'view'})
        self.assertEqual(self.consult('ask', str(run), stdin='q')[0], 0)
        self.assertIn('+committed change', (run / 'context/base.diff').read_text())
        self.assertNotIn('committed change', (run / 'context/diff.txt').read_text())  # The gap it fills.
        self.assertIn('base.diff', self.calls('claude')[0]['stdin'])

    def test_base_is_pinned_and_stated_to_both_counterparts(self):
        default = subprocess.run(['git', '-C', str(self.repo), 'rev-parse', '--abbrev-ref', 'HEAD'],
                                 capture_output=True, text=True, check=True).stdout.strip()
        run_git(self.repo, 'switch', '-qc', 'feature')
        (self.repo / 'feature.txt').write_text('feature change\n')
        run_git(self.repo, 'add', 'feature.txt')
        run_git(self.repo, 'commit', '-qm', 'feature')
        run_git(self.repo, 'switch', '-q', default)  # Divergence: the base gains a commit feature lacks,
        (self.repo / 'base-only.txt').write_text('base only\n')  # so a two-dot diff would show its removal.
        run_git(self.repo, 'add', 'base-only.txt')
        run_git(self.repo, 'commit', '-qm', 'base only')
        run_git(self.repo, 'switch', '-q', 'feature')
        pinned = subprocess.run(['git', '-C', str(self.repo), 'rev-parse', default], capture_output=True,
                                text=True, check=True).stdout.strip()
        head = subprocess.run(['git', '-C', str(self.repo), 'rev-parse', 'HEAD'], capture_output=True,
                              text=True, check=True).stdout.strip()
        for counterpart in ('codex', 'claude'):
            with self.subTest(counterpart):
                run_git(self.repo, 'branch', '-f', default, pinned)
                (self.home / 'fake' / f'{counterpart}.log').unlink(missing_ok=True)
                run = self.new(counterpart, mode='review', extra=('--base', default))
                self.assertEqual(self.state(run)['base_sha'], pinned)
                self.script(counterpart, {'text': 'one'}, {'text': 'two'}, {'text': 'three'})
                self.assertEqual(self.consult('ask', str(run), stdin='q')[0], 0)
                run_git(self.repo, 'branch', '-f', default, 'feature')  # The named ref moves...
                self.assertEqual(self.consult('ask', str(run), stdin='q')[0], 0)
                run_git(self.repo, 'branch', '-D', default)  # ...and is deleted.
                self.assertEqual(self.consult('ask', str(run), stdin='q')[0], 0)
                run_git(self.repo, 'branch', default, pinned)
                for call in self.calls(counterpart):
                    self.assertIn(f'`git diff {pinned}...{head}`', call['stdin'])
                if counterpart == 'claude':
                    diff = (run / 'context/base.diff').read_text()
                    self.assertIn('feature change', diff)
                    self.assertNotIn('base only', diff)  # Three-dot, not two-dot.

    def test_missing_pinned_base_is_refused_before_the_turn(self):
        run = self.new(extra=('--base', 'HEAD'))
        state = self.state(run)
        (run / 'state.json').write_text(json.dumps({**state, 'base_sha': '0' * 40}))
        code, _, err = self.consult('ask', str(run), stdin='q')
        self.assertEqual(code, 1)
        self.assertIn('is no longer in', err)
        self.assertEqual(self.calls('codex'), [])

    def test_claude_context_in_a_repository_without_commits(self):
        shutil.rmtree(self.repo)
        self.repo.mkdir()
        run_git(self.repo, 'init', '-q')
        (self.repo / 'staged.txt').write_text('first\n')
        run_git(self.repo, 'add', 'staged.txt')
        run = self.new(counterpart='claude')
        self.script('claude', {'text': 'view'})
        self.assertEqual(self.consult('ask', str(run), stdin='q')[0], 0)
        self.assertEqual((run / 'context/log.txt').read_text(), 'no commits yet\n')
        self.assertIn('first', (run / 'context/diff.txt').read_text())

    def test_usage_errors(self):
        self.assertEqual(self.consult('new', '--with', 'agy', '--mode', 'plan', '--title', 'T')[0], 2)
        self.assertEqual(self.consult('new', '--with', 'codex', '--mode', 'plan', '--title', 'T',
                                      '--rounds', '0')[0], 2)
        self.assertEqual(self.consult('review', str(self.home / 'nope'))[0], 1)
        code, _, err = self.consult('new', '--with', 'claude', '--mode', 'review', '--title', 'T',
                                    '--base', 'no-such-ref')
        self.assertEqual(code, 1)
        self.assertIn('--base no-such-ref is not a commit', err)

    # ---- findings: the counterpart's own /review ------------------------------

    FINDINGS_PLAN = "1. [fix] `tracked.txt:1` a\n   why\n2. [won't fix] b\n"

    def branch(self):
        run_git(self.repo, 'switch', '-qc', 'feature')
        (self.repo / 'feature.txt').write_text('feature\n')
        run_git(self.repo, 'add', 'feature.txt')
        run_git(self.repo, 'commit', '-qm', 'feature')
        return consult.head(self.repo, 'HEAD~1'), consult.head(self.repo)

    def test_findings_runs_codex_review_then_briefs_the_same_thread(self):
        base, head = self.branch()
        run = self.new(mode='review', plan=self.FINDINGS_PLAN, extra=('--base', 'HEAD~1'))
        self.script('codex', {'text': '[P1] tracked.txt:1 bug', 'thread': 'rv-1'}, {'text': verdict()})
        code, out, err = self.consult('findings', str(run), stdin='ignored')
        self.assertEqual((code, out.strip()), (0, '[P1] tracked.txt:1 bug'), err)
        self.assertEqual(self.consult('review', str(run))[0], 0)
        first, second = self.calls('codex')
        self.assertEqual(first['argv'][:4], ['exec', 'review', '--base', base])
        self.assertEqual(first['stdin'], '')  # --base takes no instructions.
        self.assertNotIn('-', first['argv'])
        self.assertIn('sandbox_mode="read-only"', first['argv'])
        self.assertIn('--ignore-user-config', first['argv'])
        self.assertLessEqual({'apps', 'plugins', 'hooks'},
                             {first['argv'][i + 1] for i, a in enumerate(first['argv']) if a == '--disable'})
        self.assertEqual(second['argv'][:3], ['exec', 'resume', 'rv-1'])
        self.assertIn('You are the counterpart', second['stdin'])  # The brief waited for the first message.
        self.assertIn('Earlier in this thread you reviewed', second['stdin'])
        self.assertIn(f'`git diff {base}...{head}`', second['stdin'])
        self.assertIn('runs its own /review', (run / 'transcript.md').read_text())
        self.assertIn(f'HEAD {head[:12]}', (run / 'outcome.md').read_text())

    def test_findings_without_base_review_the_working_tree(self):
        for counterpart, sent in (('codex', lambda call: call['argv'][:3] == ['exec', 'review', '--uncommitted']),
                                  ('claude', lambda call: call['stdin'] == '/code-review')):
            with self.subTest(counterpart):
                run = self.new(counterpart, mode='review')
                self.script(counterpart, {'text': 'nothing'})
                self.assertEqual(self.consult('findings', str(run))[0], 0)
                self.assertTrue(sent(self.calls(counterpart)[0]), self.calls(counterpart)[0])

    def test_findings_runs_claude_code_review_with_read_only_git(self):
        base, head = self.branch()
        run = self.new('claude', mode='review', plan=self.FINDINGS_PLAN, extra=('--base', 'HEAD~1'))
        self.script('claude', {'text': '[{"file": "a"}]', 'thread': 's-1', 'denied': ['ls ~']}, {'text': verdict()})
        code, out, _ = self.consult('findings', str(run))
        self.assertEqual(code, 0)
        self.assertIn('denied tool calls: ls ~', out)
        self.assertEqual(self.consult('review', str(run))[0], 0)
        first, second = self.calls('claude')
        argv = first['argv']
        self.assertEqual(first['stdin'], f'/code-review {base}...{head}')  # A slash command must lead.
        self.assertEqual(argv[argv.index('--tools') + 1], 'Read,Grep,Glob,Agent,Bash')
        allowed = argv[argv.index('--allowedTools') + 1].split(',')
        self.assertNotIn('Bash', allowed)  # Only prefix rules: no unrestricted shell.
        self.assertTrue(all(a.startswith(('Bash(git ', 'Bash(ls ')) for a in allowed if a.startswith('Bash')))
        self.assertIn('Bash(git diff *)', allowed)
        self.assertEqual(argv[argv.index('--disallowedTools') + 1], 'mcp__*')
        self.assertNotIn('--add-dir', argv)
        self.assertNotIn('BUN_OPTIONS', first['env'])
        # Every later turn is shell-less again, and briefed once.
        self.assertEqual(second['argv'][second['argv'].index('--tools') + 1], 'Read,Grep,Glob')
        self.assertEqual(second['argv'][second['argv'].index('--resume') + 1], 's-1')
        self.assertIn('You are the counterpart', second['stdin'])
        self.assertIn('Earlier in this thread you reviewed', second['stdin'])

    def test_findings_is_only_the_first_turn_of_a_review(self):
        plan_run = self.new()
        code, _, err = self.consult('findings', str(plan_run))
        self.assertEqual(code, 1)
        self.assertIn('use ask', err)
        run = self.new(mode='review')
        self.script('codex', {'text': 'view'})
        self.assertEqual(self.consult('ask', str(run), stdin='q')[0], 0)
        code, _, err = self.consult('findings', str(run))
        self.assertEqual(code, 1)
        self.assertIn('must be the first turn', err)
        self.assertEqual(len(self.calls('codex')), 1)

    def test_findings_turn_that_edits_the_repo_aborts_the_run(self):
        run = self.new(mode='review')
        self.script('codex', {'text': 'found', 'write': str(self.repo / 'tracked.txt')})
        code, _, err = self.consult('findings', str(run))
        self.assertEqual(code, 1)
        self.assertIn('changed the repository', err)
        self.assertEqual(self.state(run)['status'], 'aborted')

    def test_review_items_need_a_tag_before_any_turn(self):
        cases = {'no tag': ('1. [fix] a\n2. b\n', "['2']"),
                 'unknown tag': ('1. [nit] a\n', "['1']"),
                 'tag not first': ('1. a [fix]\n', "['1']")}
        for label, (plan, missing) in cases.items():
            with self.subTest(label):
                run = self.new(mode='review', plan=plan)
                code, _, err = self.consult('review', str(run))
                self.assertEqual(code, 1)
                self.assertIn(f"[won't fix]; these do not: {missing}", err)
        self.assertEqual(self.calls('codex'), [])

    def test_items_run_to_the_next_item_or_heading(self):
        plan = "Intro\n\n1. [fix] `a.py:3-5` one\n   more\n2. [discuss] two\n\n## Notes\nnot an item\n"
        self.assertEqual(consult.items(plan), {'1': "[fix] `a.py:3-5` one\n   more", '2': '[discuss] two'})
        self.assertEqual(consult.FINDING.match(consult.items(plan)['1']).groups()[:3], ('fix', 'a.py', '3-5'))

    # ---- threads.md: an agreed review, ready to paste ----------------------------

    THREADS_PLAN = ("Agreed findings.\n\n"
                    "1. [fix] `calc.py:3-4` Include the first element\n"
                    "   `average([2, 4])` returns 2.0, not 3.0.\n\n"
                    "   Restore `sum(xs)`.\n"
                    "2. [won't fix] `calc.py:9` Rename `total`\n"
                    "   Style only.\n"
                    "3. [discuss] Should this accept generators?\n"
                    "\n## Notes for us\nnot a thread\n")

    def agree(self, plan, **new):
        run = self.new(plan=plan, **new)
        self.script('codex', {'text': verdict(positions=('agree',) * len(consult.plan_ids(plan)))})
        code, out, err = self.consult('review', str(run))
        self.assertEqual(code, 0, err)
        return run, out

    def test_an_agreed_review_is_written_out_as_threads_to_paste(self):
        base, head = self.branch()
        run, out = self.agree(self.THREADS_PLAN, mode='review', extra=('--base', 'HEAD~1'))
        self.assertIn(f'threads: {run / "threads.md"}', out)
        text = (run / 'threads.md').read_text()
        self.assertIn('## 1. `calc.py:3-4` [fix]\n\n**Include the first element**\n\n'
                      '`average([2, 4])` returns 2.0, not 3.0.\n\nRestore `sum(xs)`.\n', text)  # Verbatim, dedented.
        self.assertIn('## 3. general comment [discuss]\n\n**Should this accept generators?**\n', text)
        self.assertIn("## Not to post: [won't fix]\n\n- **2** `calc.py:9`: Rename `total`", text)
        self.assertNotIn('## 2.', text)
        self.assertNotIn('not a thread', text)  # An item ends at a heading.
        self.assertIn(f'HEAD~1 ({base[:12]})...{head[:12]}', text)
        self.assertIn(f'Line numbers refer to {head[:12]}', text)
        self.assertNotIn('uncommitted', text)
        self.assertFalse(self.state(run)['dirty'])

    def test_threads_from_a_dirty_tree_do_not_vouch_for_head(self):
        # Every review reads the working tree, so a location may exist only there.
        self.branch()
        for label, edit in (('tracked edit', lambda: (self.repo / 'feature.txt').write_text('feature\nmore\n')),
                            ('untracked file', lambda: (self.repo / 'scratch.py').write_text('x = 1\n'))):
            with self.subTest(label):
                run_git(self.repo, 'checkout', '-q', '--', '.')
                run_git(self.repo, 'clean', '-fdq')
                edit()
                run, _ = self.agree(self.THREADS_PLAN, mode='review', extra=('--base', 'HEAD~1'))
                text = (run / 'threads.md').read_text()
                self.assertTrue(self.state(run)['dirty'])
                self.assertIn('with uncommitted or untracked changes, which the review read too', text)
                self.assertNotIn('Line numbers refer to', text)
                self.assertNotIn('check that the merge request is at that commit', text)

    def test_threads_from_a_run_that_never_recorded_dirtiness(self):
        run = self.new(plan=self.THREADS_PLAN, mode='review', extra=('--base', 'HEAD'))
        self.assertIsNone(self.state(run)['dirty'])  # As `new` writes it, before any turn has looked.
        consult.threads(run, {**self.state(run), 'revision': 1, 'rounds': 1}, self.THREADS_PLAN)
        self.assertIn('uncommitted or untracked changes', (run / 'threads.md').read_text())

    def test_threads_without_a_base_warn_that_lines_may_not_match(self):
        run, _ = self.agree(self.THREADS_PLAN, mode='review')
        self.assertIn('without --base: its line numbers may not match', (run / 'threads.md').read_text())

    def test_threads_only_for_an_agreed_review(self):
        plan_run, out = self.agree('1. do a\n', mode='plan')
        self.assertFalse((plan_run / 'threads.md').exists())
        self.assertNotIn('threads:', out)
        for rounds, code in ((3, 3), (1, 4)):  # Objections, then the round limit without consensus.
            with self.subTest(code=code):
                run = self.new(mode='review', plan=self.FINDINGS_PLAN, rounds=rounds)
                self.script('codex', {'text': verdict(positions=('agree', 'object'))})
                self.assertEqual(self.consult('review', str(run))[0], code)
                self.assertFalse((run / 'threads.md').exists())

    def test_counterpart_defaults_to_the_other_harness(self):
        for markers, counterpart in (({'CLAUDECODE': '1'}, 'codex'), ({'CODEX_THREAD_ID': 't'}, 'claude')):
            with self.subTest(counterpart):
                code, out, err = self.consult('new', '--mode', 'plan', '--title', 'T', env={**self.env, **markers})
                self.assertEqual(code, 0, err)
                self.assertEqual(self.state(Path(out.strip()))['with'], counterpart)
                self.assertIn(f'counterpart: {counterpart}', err)
        # Neither, or both: a harness started from the other inherits its marker.
        for markers in ({}, {'CLAUDECODE': '1', 'CODEX_THREAD_ID': 't'}):
            with self.subTest(markers):
                code, _, err = self.consult('new', '--mode', 'plan', '--title', 'T', env={**self.env, **markers})
                self.assertEqual(code, 2)
                self.assertIn('pass --with', err)


class Snapshot(unittest.TestCase):
    """snapshot() must change for every edit a counterpart can make, and only then."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def repo(self, name='repo'):
        repo = make_repo(self.root / name, {'tracked.txt': 'before\n', 'run.sh': 'echo\n'})
        (repo / 'u1').write_text('a')
        (repo / 'u2').write_text('bc')
        os.symlink('before', repo / 'link')
        return repo

    def assert_changes(self, label, prepare, mutate):
        with self.subTest(label):
            repo = self.repo(label.replace(' ', '-'))
            prepare(repo)
            before = consult.snapshot(str(repo))
            self.assertEqual(consult.snapshot(str(repo)), before, 'snapshot is not stable')
            mutate(repo)
            self.assertNotEqual(consult.snapshot(str(repo)), before)

    def test_every_edit_changes_the_snapshot(self):
        def nothing(repo):
            pass

        def write(name, text):
            return lambda repo: (repo / name).write_text(text)

        def gitlink(initialized):
            def prepare(repo):
                nested = repo / 'nested'
                if initialized:
                    make_repo(nested, {'source.txt': 'before\n'})
                    run_git(repo, 'add', 'nested')
                else:  # A gitlink whose directory holds files but no repository.
                    sha = subprocess.run(['git', '-C', str(repo), 'rev-parse', 'HEAD'], capture_output=True,
                                         text=True, check=True).stdout.strip()
                    run_git(repo, 'update-index', '--add', '--cacheinfo', f'160000,{sha},nested')
                    nested.mkdir()
                    (nested / 'source.txt').write_text('before\n')
                run_git(repo, 'commit', '-q', '-m', 'nested')
            return prepare

        def conflict(repo):
            run_git(repo, 'switch', '-qc', 'side')
            write('tracked.txt', 'side\n')(repo)
            run_git(repo, 'commit', '-qam', 'side')
            run_git(repo, 'switch', '-q', '-')
            write('tracked.txt', 'main\n')(repo)
            run_git(repo, 'commit', '-qam', 'main')
            subprocess.run(['git', '-C', str(repo), 'merge', 'side'], capture_output=True)  # Conflicts.

        def rewrite_stage(repo):  # git diff --cached shows only "Unmerged path" here.
            blob = subprocess.run(['git', '-C', str(repo), 'hash-object', '-w', '--stdin'], input='other\n',
                                  capture_output=True, text=True, check=True).stdout.strip()
            subprocess.run(['git', '-C', str(repo), 'update-index', '--index-info'],
                           input=f'100644 {blob} 3\ttracked.txt\n', text=True, check=True)

        def stash_twice(repo):
            for text in ('one\n', 'two\n'):
                write('tracked.txt', text)(repo)
                run_git(repo, 'stash', '-q')

        def loose_object(repo):
            sha = subprocess.run(['git', '-C', str(repo), 'hash-object', '-w', '--stdin'], input='loose\n',
                                 capture_output=True, text=True, check=True).stdout.strip()
            (repo / 'loose-sha').write_text(sha)

        def overwrite_loose_object(repo):
            sha = (repo / 'loose-sha').read_text()
            path = repo / '.git/objects' / sha[:2] / sha[2:]
            os.chmod(path, 0o644)
            path.write_bytes(b'corrupt')

        cases = [
            ('tracked edit', nothing, write('tracked.txt', 'after\n')),
            ('assume-unchanged edit', lambda r: run_git(r, 'update-index', '--assume-unchanged', 'tracked.txt'),
             write('tracked.txt', 'after\n')),
            ('skip-worktree edit', lambda r: run_git(r, 'update-index', '--skip-worktree', 'tracked.txt'),
             write('tracked.txt', 'after\n')),
            ('autocrlf line endings', lambda r: run_git(r, 'config', 'core.autocrlf', 'true'),
             write('tracked.txt', 'before\r\n')),
            ('external diff hides edit', lambda r: run_git(r, 'config', 'diff.external', 'true'),
             write('tracked.txt', 'after\n')),
            ('untracked contents move between files', nothing,
             lambda r: (write('u1', 'ab')(r), write('u2', 'c')(r))),
            ('symlink retarget', nothing, lambda r: (os.unlink(r / 'link'), os.symlink('after', r / 'link'))),
            ('chmod +x untracked', nothing, lambda r: os.chmod(r / 'u1', 0o755)),
            ('chmod +x tracked', nothing, lambda r: os.chmod(r / 'run.sh', 0o755)),
            ('tracked file deleted', nothing, lambda r: os.unlink(r / 'tracked.txt')),
            ('staged change', nothing, lambda r: run_git(r, 'add', 'u1')),
            ('new branch', nothing, lambda r: run_git(r, 'branch', 'side')),
            ('commit', nothing, lambda r: run_git(r, 'commit', '-q', '--allow-empty', '-m', 'x')),
            ('branch switch at the same commit', lambda r: run_git(r, 'branch', 'other'),
             lambda r: run_git(r, 'switch', '-q', 'other')),
            ('skip-worktree flag set', nothing, lambda r: run_git(r, 'update-index', '--skip-worktree', 'tracked.txt')),
            ('assume-unchanged flag set', nothing,
             lambda r: run_git(r, 'update-index', '--assume-unchanged', 'tracked.txt')),
            ('nested untracked repository edit', lambda r: make_repo(r / 'inner', {'b': 'y\n'}),
             write('inner/b', 'changed\n')),
            ('conflict stage rewritten in the index', conflict, rewrite_stage),
            ('middle stash entry dropped', stash_twice, lambda r: run_git(r, 'stash', 'drop', '-q', 'stash@{1}')),
            ('config changed', nothing, lambda r: run_git(r, 'config', 'probe.key', 'value')),
            ('hook added', nothing, write('.git/hooks/pre-commit', '#!/bin/sh\n')),
            ('loose object overwritten', loose_object, overwrite_loose_object),
            ('linked worktree HEAD changed', lambda r: run_git(r, 'worktree', 'add', '-q', '-b', 'wt',
                                                                str(r.parent / f'{r.name}-wt')),
             lambda r: run_git(r.parent / f'{r.name}-wt', 'switch', '-qc', 'wt2')),
            ('intent-to-add becomes a full add', lambda r: (write('empty', '')(r), run_git(r, 'add', '-N', 'empty')),
             lambda r: run_git(r, 'add', 'empty')),
            ('symbolic ref retargeted', lambda r: (run_git(r, 'branch', 'b1'), run_git(r, 'branch', 'b2'),
                                                   run_git(r, 'symbolic-ref', 'refs/heads/alias', 'refs/heads/b1')),
             lambda r: run_git(r, 'symbolic-ref', 'refs/heads/alias', 'refs/heads/b2')),
            ('initialized submodule edit', gitlink(True), write('nested/source.txt', 'change\n')),
            ('uninitialized submodule edit', gitlink(False), write('nested/source.txt', 'change\n')),
        ]
        for label, prepare, mutate in cases:
            self.assert_changes(label, prepare, mutate)

    def test_reading_does_not_change_the_snapshot(self):
        repo = self.repo()
        (repo / '.gitignore').write_text('build/\n')
        before = consult.snapshot(str(repo))
        (repo / 'tracked.txt').read_text()
        for args in (['status'], ['diff'], ['log'], ['update-index', '--refresh']):
            subprocess.run(['git', '-C', str(repo), *args], capture_output=True)
        (repo / 'build').mkdir()
        (repo / 'build/out.o').write_text('ignored output')
        self.assertEqual(consult.snapshot(str(repo)), before)

    def test_fields_are_delimited(self):
        # Paths and symlink targets are variable-length: 'ab'+'c' must not hash as 'a'+'bc'.
        def digest(*fields):
            d = consult.hashlib.sha256()
            consult.record(d, *fields)
            return d.hexdigest()
        self.assertNotEqual(digest('ab', 'c'), digest('a', 'bc'))
        self.assertNotEqual(digest(b'x', 'symlink'), digest(b'xsym', 'link'))

    # Each read with the exit code it must give; `check-ignore` reports "not ignored" as 1.
    READS = {'status': 0, 'status --porcelain': 0, 'diff': 0, 'diff HEAD': 0, 'diff --cached': 0,
             'log -5 --stat': 0, 'show HEAD': 0, 'blame tracked.txt': 0, 'grep -n before': 0, 'branch -a': 0,
             'for-each-ref': 0, 'ls-files -s': 0, 'rev-parse HEAD': 0, 'log --all --oneline -3': 0,
             'shortlog -s -1 HEAD': 0, 'describe --always': 0, 'stash list': 0, 'worktree list': 0,
             'reflog -3': 0, 'check-ignore -v x': 1, 'cat-file -p HEAD': 0}

    def stale(self, path, step=[0]):
        step[0] += 10  # A later mtime each time, set explicitly: a rewrite within one tick keeps the old one.
        later = time.time() + step[0]
        os.utime(path, (later, later))

    def read(self, repo, command, env=QUIET):
        return subprocess.run(['git', '-C', str(repo), *command.split()], capture_output=True,
                              stdin=subprocess.DEVNULL, env=env, timeout=30).returncode

    def test_each_read_under_the_counterpart_environment_changes_nothing(self):
        repo = self.repo()
        (repo / '.gitignore').write_text('build/\n')
        for command, expected in self.READS.items():
            with self.subTest(command):
                self.stale(repo / 'tracked.txt')  # Its own stale index.
                before = consult.snapshot(str(repo))
                self.assertEqual(self.read(repo, command), expected)
                self.assertEqual(consult.changes(before, consult.snapshot(str(repo))), [])

    def test_controls_for_the_read_environment(self):
        index = f'. {self.root}/{{}}/.git/index'
        without_new = {k: v for k, v in QUIET.items() if not k.endswith('_1')} | {'GIT_CONFIG_COUNT': '1'}
        cases = {'diff without diff.autoRefreshIndex=false': lambda r: self.read(r, 'diff', without_new),
                 'plain status': lambda r: self.read(r, 'status', dict(os.environ)),
                 'explicit staging': lambda r: ((r / 'tracked.txt').write_text('staged\n'), self.read(r, 'add tracked.txt')),
                 'skip-worktree set': lambda r: self.read(r, 'update-index --skip-worktree tracked.txt')}
        for label, act in cases.items():
            with self.subTest(label):
                repo = self.repo(label.replace(' ', '-').replace('.', '').replace('=', ''))
                self.stale(repo / 'tracked.txt')
                before = consult.snapshot(str(repo))
                act(repo)
                self.assertIn(index.format(repo.name), consult.changes(before, consult.snapshot(str(repo))))

    def test_git_diff_in_a_nested_repository_and_a_linked_worktree(self):
        repo = self.repo()
        inner = make_repo(repo / 'inner', {'b': 'y\n'})
        wt = self.root / 'repo-wt'
        run_git(repo, 'worktree', 'add', '-q', '-b', 'wt', str(wt))
        for where, path, top in (('nested', inner / 'b', repo), ('linked worktree', wt / 'tracked.txt', wt)):
            with self.subTest(where):
                self.stale(path)
                before = consult.snapshot(str(top))
                self.assertEqual(self.read(path.parent, 'diff'), 0)
                self.assertEqual(consult.changes(before, consult.snapshot(str(top))), [])
                self.assertEqual(self.read(path.parent, 'status', dict(os.environ)), 0)  # Control.
                self.assertNotEqual(consult.changes(before, consult.snapshot(str(top))), [])

    def test_worktree_pointer_rewrite_is_caught(self):
        repo = self.repo()
        wt = self.root / 'repo-wt'
        run_git(repo, 'worktree', 'add', '-q', '-b', 'wt', str(wt))
        pointer = (wt / '.git').read_text()
        gitdir = pointer.split(': ', 1)[1].strip()
        same = gitdir.replace('/worktrees/', '/worktrees/../worktrees/')  # Equivalent spelling, same target.
        def resolved():
            return subprocess.run(['git', '-C', str(wt), 'rev-parse', '--path-format=absolute', '--git-dir'],
                                  capture_output=True, text=True, check=True).stdout.strip()
        target = resolved()
        before = consult.snapshot(str(wt))
        (wt / '.git').write_text(f'gitdir: {same}\n')
        self.assertEqual(resolved(), target)  # Same directory: only the pointer's spelling changed.
        self.assertEqual(consult.changes(before, consult.snapshot(str(wt))), ['. .git'])

    def test_unreadable_metadata_is_a_failure(self):
        # A file fails on open; a directory fails only because the walk is told to raise:
        # by default os.walk skips what it cannot list, and its contents would go unhashed.
        for label, relative, mode in (('file', '.git/description', 0o644), ('directory', '.git/hooks', 0o755)):
            with self.subTest(label):
                repo = self.repo(f'unreadable-{label}')
                path = repo / relative
                os.chmod(path, 0)
                self.addCleanup(os.chmod, path, mode)
                with self.assertRaisesRegex(consult.Failed, rf'cannot read \S*{Path(relative).name}'):
                    consult.snapshot(str(repo))

    def test_quiet_excuses_only_a_silent_exit_1(self):
        repo = self.repo()
        run_git(repo, 'checkout', '-q', '--detach')
        self.assertEqual(consult.git(str(repo), 'symbolic-ref', '-q', 'HEAD', quiet=True), b'')  # Detached.
        with self.assertRaises(consult.Failed):  # Exit 128: not a repository.
            consult.git(str(self.root), 'rev-parse', '-q', '--verify', 'HEAD', quiet=True)
        with self.assertRaises(consult.Failed):  # Exit 1 with stderr: a real error.
            consult.git(str(repo), 'symbolic-ref', 'HEAD', quiet=True)

    def test_git_that_cannot_start_is_a_failure(self):
        repo = self.repo()
        gone = FileNotFoundError(2, 'No such file or directory', 'git')
        with mock.patch.object(consult.subprocess, 'Popen', side_effect=gone), \
                self.assertRaisesRegex(consult.Failed, 'cannot read git: No such file'):
            consult.snapshot(str(repo))

    def test_git_failure_is_not_an_empty_snapshot(self):
        with self.assertRaises(consult.Failed):
            consult.snapshot(str(self.root))  # Not a repository.


@unittest.skipUnless(os.environ.get('CONSENSUS_CAPTURE') == '1' and shutil.which('codex'),
                     'live: runs the installed codex with your config; set CONSENSUS_CAPTURE=1')
class CodexCapture(unittest.TestCase):
    """The tools Codex offers the model, read from its outgoing request on loopback.

    Opt-in, because it is not offline in the README's sense: the control run loads
    the user's Codex config and login.

    Output events cannot show this: they omit code-mode calls. The control run, with
    the user's config and no flags, must show what the flags remove, or the capture
    proves nothing. App connectors never load against a loopback provider, so this
    cannot show their removal; that rests on `--disable apps`. Re-run after a Codex
    update: feature and tool names move.
    """
    MARKERS = ('request_plugin_install', '<recommended_plugins>')

    def capture(self, argv):
        bodies = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                bodies.append(self.rfile.read(int(self.headers.get('Content-Length', 0))).decode())
                self.send_response(500)
                self.end_headers()

            def do_GET(self):
                self.send_response(404)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        provider = (f'model_providers.capture={{name="capture",base_url="http://127.0.0.1:{server.server_port}/v1",'
                    'wire_api="responses",request_max_retries=0,stream_max_retries=0}')
        with tempfile.TemporaryDirectory() as tmp:
            make_repo(Path(tmp) / 'r')
            subprocess.run([*argv[:-1], '-c', 'model_provider="capture"', '-c', provider, '-'], input='hi',
                           capture_output=True, text=True, cwd=Path(tmp) / 'r', timeout=180)
        self.assertTrue(bodies, 'codex sent no request to the capture server')
        return bodies[0]

    def test_flags_remove_plugin_tools(self):
        control = self.capture(['codex', 'exec', '-c', 'sandbox_mode="read-only"', '--json', '-o', os.devnull, '-'])
        for marker in self.MARKERS:
            self.assertIn(marker, control, 'positive control lost its marker: re-derive MARKERS')
        flagged = self.capture(consult.codex_argv(None, os.devnull, None))
        for marker in self.MARKERS:
            self.assertNotIn(marker, flagged)


if __name__ == '__main__':
    unittest.main()
