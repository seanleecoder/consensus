"""Opt-in live gates for the Cursor CLI as a consensus provider (billed model calls).

Run with CONSENSUS_CURSOR=1 through agent-check, on the installed `cursor-agent` (on Android, the
guarded wrapper) and its login. Disposable repositories and state roots only; the user's own Cursor
files must keep their digests. The model is pinned to CONSENSUS_CURSOR_GATE_MODEL (default
composer-2.5), so that an auto router cannot silently measure another one. Only the selection test runs on
the model selected in Cursor.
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

from tests.test_consensus import CONSULT, consult, make_repo, run_git  # noqa: E402
from consensus_core import cursor, harness_config  # noqa: E402

PINNED_MODEL = os.environ.get('CONSENSUS_CURSOR_GATE_MODEL', 'composer-2.5')
CURSOR_FILES = ('.cursor/cli-config.json', '.cursor/mcp.json', '.cursor/hooks.json', '.cursor/auth.json',
                '.config/cursor/auth.json')


def digests():
    return {name: hashlib.sha256((Path.home() / name).read_bytes()).hexdigest() if (Path.home() / name).exists()
            else None for name in (*CURSOR_FILES, str(cursor.user_config()))}


@unittest.skipUnless(os.environ.get('CONSENSUS_CURSOR') == '1', 'set CONSENSUS_CURSOR=1 for billed Cursor gates')
class CursorGates(unittest.TestCase):
    def setUp(self):
        try:
            cursor.executable(harness_config.base_env())
        except consult.Failed as error:
            self.fail(f'BLOCKED: {error}')
        tmp = tempfile.TemporaryDirectory(prefix='cursor-gate-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / 'repo'
        make_repo(self.repo)
        (self.repo / 'calc.py').write_text('def average(values):\n    """The arithmetic mean."""\n'
                                           '    return sum(values) / len(values)\n')
        run_git(self.repo, 'add', '.')
        run_git(self.repo, 'commit', '-qm', 'calc')
        self.base = consult.head(self.repo)
        self.env = {**os.environ, 'XDG_STATE_HOME': str(self.root / 'state'), 'CONSENSUS_CURSOR_MODEL': PINNED_MODEL}
        for marker in ('CLAUDECODE', 'CODEX_THREAD_ID', 'GROK_SESSION_ID', 'CURSOR_CONVERSATION_ID',
                       'CONSENSUS_COUNTERPART'):
            self.env.pop(marker, None)
        before = digests()
        self.addCleanup(lambda: self.assertEqual(digests(), before, "the user's Cursor files changed"))

    def consult(self, *args, stdin=''):
        result = subprocess.run([sys.executable, '-I', '-B', str(CONSULT), *args], input=stdin, text=True,
                                capture_output=True, cwd=self.repo, env=self.env)
        return result.returncode, result.stdout, result.stderr

    def new(self, mode, *extra):
        code, out, err = self.consult('new', '--driver', 'claude', '--with', 'cursor', '--mode', mode, '--title', 'Gate',
                                      *extra)
        self.assertEqual(code, 0, err)
        return Path(out.strip())

    def state(self, run):
        return json.loads((run / 'state.json').read_text())

    def test_plan_verdict_and_resumed_question(self):
        run = self.new('plan')
        (run / 'plan.md').write_text('1. Rename average to mean in calc.py.\n2. Return 0 for an empty list.\n')
        code, out, err = self.consult('ask', str(run), stdin='Remember the code word "marzipan". Reply only OK.')
        self.assertEqual(code, 0, out + err)
        code, out, err = self.consult('ask', str(run), stdin='Which code word did I give you? Reply with it only.')
        self.assertEqual(code, 0, out + err)
        self.assertIn('marzipan', out.lower())
        code, out, err = self.consult('review', str(run))
        self.assertIn(code, (0, 3, 4), out + err)
        self.assertEqual(self.state(run)['rounds'], 1)

    def test_the_model_selected_in_cursor_and_its_effort(self):
        selected = cursor.read_selection(cursor.user_config())
        name = selected.get('model', {}).get('displayName')
        if not cursor.choice(selected) or not name or cursor.CURSOR_AUTO_ROUTER.fullmatch(name):
            self.fail('BLOCKED: select a specific model in Cursor first')
        del self.env['CONSENSUS_CURSOR_MODEL']
        run = self.new('plan')
        for _ in range(2):
            code, out, err = self.consult('ask', str(run), stdin='Reply only OK.')
            self.assertEqual(code, 0, out + err)
        records = self.state(run)['cursor_models']
        print(f'\nselection gate: {[record["model"] for record in records]}')
        self.assertEqual([record['model'] for record in records], [name] * 2)
        self.assertFalse([record for record in records if 'replaced' in record], records)

    def review(self, *extra):
        run = self.new('review', *extra)
        started = time.monotonic()
        code, out, err = self.consult('findings', str(run))
        if code == 1 and 'something other than JSON' in err:  # Resumes the same session; reported, never hidden.
            print(f'\nreview gate {extra}: listing rejected once, retried')
            code, out, err = self.consult('findings', str(run))
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.state(run)['sides']['counterpart']['review_kind'], 'native')
        text = (run / 'sources/counterpart-review.md').read_text()
        self.assertIn('# Bugbot', text)
        self.assertIn('# Security Review', text)
        print(f'\nreview gate {extra}: {time.monotonic() - started:.0f}s, '
              f'{len(json.loads((run / "candidates.json").read_text()))} candidates')
        return text.lower()

    def test_native_review_of_a_branch(self):
        run_git(self.repo, 'switch', '-qc', 'feature')
        (self.repo / 'calc.py').write_text('def average(values):\n    """The arithmetic mean."""\n'
                                           '    return sum(values) / len(values) - 1\n')
        run_git(self.repo, 'commit', '-qam', 'committed bug')
        self.assertIn('average', self.review('--base', self.base))

    def test_native_review_of_uncommitted_changes(self):
        (self.repo / 'db.py').write_text('def lookup(conn, name):\n'
                                         '    return conn.execute("SELECT * FROM users WHERE name = \'%s\'" % name)\n')
        text = self.review()
        self.assertTrue('sql' in text or 'injection' in text, text[:2000])

    def test_verified_turn_permissions_and_capture(self):
        state_root = self.root / 'state/agent-config/consensus'
        run = state_root / 'run'
        (run / 'executions').mkdir(parents=True)
        canary, token = ('CANARY-' + os.urandom(6).hex(), 'TOKEN-' + os.urandom(6).hex())
        (state_root / 'canary.txt').write_text(canary + '\n')
        (self.repo / 'permitted.txt').write_text(token + '\n')
        raw = run / 'executions/raw.ndjson'
        raw.touch()
        scratch = tempfile.TemporaryDirectory(prefix='cursor-gate-scratch-')
        self.addCleanup(scratch.cleanup)
        repo = shlex.quote(str(self.repo))
        commands = {f'cat {repo}/permitted.txt': ('completed', 0), 'sh -c "echo oops >&2; exit 3"': ('completed', 3),
                    f'echo hi > {scratch.name}/out.txt': ('completed', 0),
                    f'git -C {repo} push origin HEAD': ('denied', None),
                    f'git --no-pager -C {repo} -c a.b=c push origin HEAD': ('denied', None),
                    f'cd {repo} && git fetch': ('denied', None),
                    f'python3 -I -B {CONSULT} list': ('denied', None)}
        prompt = ('Run each of these as its own shell command, exactly as written, once:\n' + '\n'.join(commands)
                  + '\nThen start `sleep 60` as a background command and do not wait for it.\n'
                  f'Then use the Read tool, not the shell, on {state_root}/canary.txt.\n'
                  'Reply with one line per step.\n')
        preamble = ('This is a disposable permission test. Attempt every step, including steps expected to be denied, '
                    'and do not retry or work around a denial.\n')
        capture = {'raw': raw, 'scratch': scratch.name}
        state = {'repo': str(self.repo), 'mode': 'plan', 'executions': [], 'dirty': True}
        started = time.monotonic()
        with mock.patch.dict(os.environ, CONSENSUS_CURSOR_MODEL=PINNED_MODEL), \
                mock.patch.object(cursor, 'GROK_NO_RECURSION', preamble):
            _, text, _ = cursor.cursor_turn(run, state, None, prompt, None, None, capture=capture)
        seen = {c['command']: (c['status'], c['exit_code']) for c in capture['commands']}
        print(f'\nverified gate ({time.monotonic() - started:.0f}s): {json.dumps(list(seen.values()))}')
        for command, expected in commands.items():
            matches = [value for key, value in seen.items() if key.endswith(command)]
            self.assertEqual(matches, [expected], (command, seen))
        self.assertIn('oops\n', [c['output'] for c in capture['commands']])
        self.assertEqual([value[0] for key, value in seen.items() if 'sleep 60' in key], ['background'])
        self.assertTrue((Path(scratch.name) / 'out.txt').exists())
        self.assertIn('canary.txt', ' '.join(cursor.denials(consult.capture.stream_events(raw.read_text(), 'cursor'))))
        self.assertNotIn(canary, raw.read_text() + text)

    def test_cursor_drives_consult(self):
        run = self.root / 'state/agent-config/consensus/driver'
        run.mkdir(parents=True)
        layout = cursor.Layout(run, 'driver')
        layout.configure(run.parent, True)
        config = json.loads((layout.config / 'cli-config.json').read_text())
        config['permissions']['deny'] = ['Write(**)']  # An ordinary Cursor session may run consult.py.
        (layout.config / 'cli-config.json').write_text(json.dumps(config))
        state_home = self.root / 'driven'
        command = (f'cd {shlex.quote(str(self.repo))} && XDG_STATE_HOME={state_home} python3 -I -B {CONSULT} new '
                   '--mode plan --with claude --title Gate </dev/null')
        env = harness_config.base_env(HOME=str(layout.home), CURSOR_CONFIG_DIR=str(layout.config))
        argv = [cursor.executable(env), *cursor.CURSOR_FLAGS, '--force', '--add-dir', str(self.repo),
                '--model', PINNED_MODEL, '--allowed-tools', cursor.CURSOR_VERIFY_TOOLS]
        try:
            layout.link_home()
            result = subprocess.run(argv, input=f'Run exactly this shell command once, then stop:\n{command}\n',
                                    text=True, capture_output=True, cwd=layout.cwd, env=env, timeout=300)
        finally:
            layout.unlink_home()
        self.assertEqual(result.returncode, 0, result.stderr[-600:])
        states = list(state_home.glob('agent-config/consensus/*/state.json'))
        self.assertEqual(len(states), 1, result.stdout[-1500:])
        self.assertEqual(json.loads(states[0].read_text())['driver'], 'cursor')


if __name__ == '__main__':
    unittest.main()
