"""Subprocess consensus lifecycle, closure, capture and mutation contracts."""
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests import test_consensus as fixtures
from tests import test_consensus_pure as pure_fixtures

# Import after the supported entry point establishes isolated package paths.
from consensus_core import projections, timing


class Lifecycle(fixtures.ConsultFixture,unittest.TestCase):
    def test_lock_state_inspection_error_is_a_normal_failure(self):
        # Older Python versions can raise here instead of returning False.
        with mock.patch.object(Path, 'is_file', side_effect=PermissionError('unreadable state')):
            with self.assertRaisesRegex(fixtures.consult.Failed, 'cannot inspect consensus run'):
                with fixtures.consult.locked(self.home / 'inaccessible', create=False):
                    self.fail('an inaccessible run must never be locked')

    def test_runtime_fingerprint_covers_shared_helpers_and_guidance(self):
        implementation = self.home / 'implementation'
        self.entry = fixtures.copy_consult(implementation, fixtures.read_consult_sources())

        def runtime():
            return json.loads((self.new(plan=None) / 'runtime.json').read_text())

        first = runtime()
        original = first['source_sha256']
        self.assertEqual(first['version'], fixtures.consult.config.VERSION)
        self.assertEqual(first['agent_check_version'], fixtures.consult.check_env.VERSION)
        for relative in ('lib/check_env.py', 'lib/procgroup.py', 'check-guidance.md.in'):
            with self.subTest(source=relative):
                path = implementation / 'agent-check' / relative
                before = path.read_bytes()
                try:
                    path.write_bytes(before + b'\n# fingerprint probe\n')
                    changed = runtime()
                    self.assertNotEqual(changed['source_sha256'], original)
                    self.assertEqual(changed['shared_sources_sha256'][relative],
                                     fixtures.consult.sha256(path))
                finally:
                    path.write_bytes(before)
        self.assertEqual(runtime()['source_sha256'], original)
        # Only helpers consensus loads count: an agent-check lib/ that still ships harness_config.py
        # does not add it once consensus uses its own. The copy gets one if the linked checkout has none.
        legacy = implementation / 'agent-check/lib/harness_config.py'
        created = not legacy.exists()
        if created:
            legacy.write_bytes((implementation / 'consensus_core/harness_config.py').read_bytes())
        try:
            with_legacy = runtime()
            self.assertEqual(sorted(with_legacy['shared_sources_sha256']),
                             ['check-guidance.md.in', 'lib/check_env.py', 'lib/procgroup.py'])
            self.assertEqual(with_legacy['source_sha256'], original)
        finally:
            if created:
                legacy.unlink()

        # Package modules (harness_config moved here from agent-check), and the loader that chose
        # the agent-check lib/ above.
        for relative in ('consensus_core/antigravity.py', 'consensus_core/harness_config.py',
                         'consensus_core/agent_check.py'):
            with self.subTest(source=relative):
                module = implementation / relative
                before = module.read_bytes()
                try:
                    module.write_bytes(before + b'\n# fingerprint probe\n')
                    self.assertNotEqual(runtime()['source_sha256'], original)
                finally:
                    module.write_bytes(before)
        self.assertEqual(runtime()['source_sha256'], original)

        # Only consult.py and consensus_core/ are the runtime: for a clean checkout the inputs
        # equal the previous enumeration (every *.py outside tests/, tools/ and agent-check), so
        # its digest is unchanged, while unrelated Python files beside them never count.
        from consensus_core import metrics
        previous = sorted(path for path in implementation.rglob('*.py')
                          if path.relative_to(implementation).parts[0] not in ('tests', 'tools', 'agent-check'))
        self.assertEqual(metrics.runtime_sources(implementation), previous)
        for stray in (implementation / 'scratch.py', implementation / '.venv/lib/site.py'):
            stray.parent.mkdir(parents=True, exist_ok=True)
            stray.write_text('local_only = True\n')
        self.assertEqual(runtime()['source_sha256'], original)
        entry = implementation / 'consult.py'
        before = entry.read_bytes()
        try:
            entry.write_bytes(before + b'\n# fingerprint probe\n')
            self.assertNotEqual(runtime()['source_sha256'], original)
        finally:
            entry.write_bytes(before)

        # A different installation path alone must not change the fingerprint.
        self.entry = fixtures.copy_consult(self.home / 'relocated', fixtures.read_consult_sources())
        self.assertEqual(runtime()['source_sha256'], original)

    def test_run_artifacts_inside_the_checkout_are_refused_in_every_mode(self):
        inside = self.repo / 'state'
        code, _, err = self.consult('new', '--mode', 'plan', '--driver', 'codex', '--title', 't',
                                    env={**self.env, 'XDG_STATE_HOME': str(inside)})
        self.assertEqual(code, 1, err)
        self.assertIn('run artifacts must live outside the repository', err)
        self.assertFalse(inside.exists())
        # A run already inside the checkout (older consult.py, or moved there) is refused for
        # mutation before any provider call, while read-only status still works.
        run = self.new()  # an external state path succeeds
        moved = self.repo / 'moved-run'
        shutil.move(str(run), str(moved))
        (moved / 'lock').unlink()
        code, _, err = self.consult('ask', str(moved), stdin='q')
        self.assertEqual(code, 1, err)
        self.assertIn('run artifacts must live outside the repository', err)
        self.assertFalse((moved / 'lock').exists())
        self.assertEqual(self.calls(self.counterpart), [])
        code, out, err = self.consult('status', str(moved))
        self.assertEqual(code, 0, err)
        self.assertIn('plan: open', out)

    def test_only_safe_ignored_state_directories_can_be_used_inside_the_checkout(self):
        ignore = self.repo / '.gitignore'
        ignore.write_text('/ignored/\n/rules/*\n!/rules/open/\n/leaf/agent-config/consensus/probe\n'
                          '/nested/state/\n')
        fixtures.make_repo(self.repo / 'nested')
        tracked = self.repo / 'ignored/tracked/agent-config/consensus/keep'
        tracked.parent.mkdir(parents=True)
        tracked.write_text('tracked\n')
        fixtures.run_git(self.repo, 'add', '.gitignore')
        fixtures.run_git(self.repo, 'add', '-f', str(tracked))
        fixtures.run_git(self.repo, 'commit', '-qm', 'state directory fixtures')

        def new(where, mode='plan', counterpart='codex', *extra):
            return self.consult('new', '--mode', mode, '--driver', 'claude', '--with', counterpart,
                                '--title', 'state location', *extra,
                                env={**self.env, 'XDG_STATE_HOME': str(where)})

        safe = self.repo / 'ignored/state'
        code, out, err = new(safe)
        self.assertEqual(code, 0, err)
        run = Path(out.strip())
        (run / 'lock').unlink()
        self.script(self.counterpart, {'text': 'inside the ignored directory'})
        code, out, err = self.consult('ask', str(run), stdin='q')
        self.assertEqual(code, 0, err)
        self.assertIn('inside the ignored directory', out)
        self.assertTrue((run / 'lock').is_file())
        for where, mode, provider, options in (
                (self.repo / 'ignored/tracked', 'plan', 'codex', ()),
                (self.repo / 'rules/open', 'plan', 'codex', ()),
                (self.repo / 'leaf', 'plan', 'codex', ()),
                (self.repo / 'nested/state', 'plan', 'codex', ()),
                (safe, 'review', 'codex', ('--verify',)),
                (safe, 'respond', 'codex', ()),
                (safe, 'plan', 'antigravity', ()),
        ):
            with self.subTest(where=where, mode=mode, provider=provider):
                code, _, err = new(where, mode, provider, *options)
                self.assertEqual(code, 1, err)
                self.assertIn('run artifacts must live outside the repository', err)
        ignore.write_text('# state is no longer ignored\n')
        code, _, err = self.consult('ask', str(run), stdin='q')
        self.assertEqual(code, 1, err)
        self.assertIn('run artifacts must live outside the repository', err)
        self.assertEqual(len(self.calls(self.counterpart)), 1)

        # A linked worktree's common Git directory sits outside its checkout.
        linked = self.home / 'linked'
        code_path = self.repo / '.git/private-state'
        fixtures.run_git(self.repo, 'worktree', 'add', '-qb', 'linked', str(linked))
        self.repo = linked
        code, _, err = new(code_path)
        self.assertEqual(code, 1, err)
        self.assertIn('run artifacts must live outside the repository', err)
        self.assertFalse(code_path.exists())

    def test_missing_executables_are_named_without_a_traceback(self):
        empty, git_only = self.home / 'no-tools', self.home / 'git-only'
        empty.mkdir()
        git_only.mkdir()
        (git_only / 'git').symlink_to(shutil.which('git'))
        with self.subTest('git'):
            code, _, err = self.consult('new', '--mode', 'plan', '--driver', 'codex', '--title', 't',
                                        env={**self.env, 'PATH': str(empty)})
            self.assertEqual(code, 1, err)
            self.assertIn('consult: cannot read git: ', err)
            self.assertNotIn('Traceback', err)
        with self.subTest('provider'):
            run = self.new()
            code, _, err = self.consult('ask', str(run), stdin='q', env={**self.env, 'PATH': str(git_only)})
            self.assertEqual(code, 1, err)
            self.assertIn('consult: cannot run codex: ', err)
            self.assertNotIn('Traceback', err)
            records = [json.loads(line) for line in (run / 'metrics.jsonl').read_text().splitlines()]
            started = [r['invocation_id'] for r in records if r.get('event') == 'provider-call-start']
            ended = [(r['invocation_id'], r['error']) for r in records if r.get('event') == 'provider-call']
            self.assertEqual(len(started), 1)
            self.assertEqual(ended, [(started[0], 'process error')])
            self.assertEqual(self.state(run)['status'], 'open')

    def test_replay_names_missing_lock_without_creating_it(self):
        run = self.new(plan=None)
        (run / 'lock').unlink()
        result = self.replay_refused(run, 'missing consensus lock')
        self.assertNotIn('no consensus run', result.stderr)
        self.assertFalse((run / 'lock').exists())
        # Only the disposable control is repaired; replay itself must never do it.
        (run / 'lock').touch()
        before = fixtures.tree(run)
        result = self.replay(run)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)[0]['mode'], 'plan')
        self.assertEqual(before, fixtures.tree(run))

    def test_replay_rejects_non_object_state_without_a_traceback_or_writes(self):
        run = self.new(plan=None)
        state = run / 'state.json'
        for value in ([], 'state', 0, True, None):
            with self.subTest(value=value):
                state.write_text(json.dumps(value))
                self.replay_refused(run, 'run state is not an object')

    def test_corrupt_state_reports_a_diagnostic_without_modifying_the_run(self):
        run = self.new()
        code, out, err = self.consult('status', str(run))
        self.assertEqual(code, 0, err)
        self.assertIn('plan: open', out)
        for contents in (b'{"status":', b'null', b'\xff'):
            (run / 'state.json').write_bytes(contents)
            before = fixtures.tree(run)
            for verb in ('status', 'roots', 'ask'):
                with self.subTest(contents=contents, verb=verb):
                    code, _, err = self.consult(verb, str(run), stdin='check')
                    self.assertEqual(code, 1, err)
                    self.assertIn(str(run / 'state.json'), err)
                    self.assertIn('consult:', err)
                    self.assertNotIn('Traceback', err)
                    self.assertEqual(fixtures.tree(run), before)

    def test_timing_pairs_discovery_attempts_without_messages_or_writes(self):
        run = self.new(mode='review', plan=None)
        metrics = fixtures.consult.metrics
        private = 'private-canary'
        for duration, error, event in (
                (900, 'timeout', {'type': 'tool_call', 'subtype': 'completed'}),
                (810, None, {'type': 'result', 'is_error': False}),
                (2, 'exit 1', {'type': 'error'}),
                (3, None, {'type': 'result', 'is_error': True})):
            with metrics.phase(run, phase='native-review', provider='grok', side='driver'):
                key = metrics.start(0, private)
                stream = json.dumps({**event, 'message': private}) + '\n{partial'
                with mock.patch.object(metrics.time, 'monotonic', return_value=duration):
                    metrics.call(0, private, stream, private, error=error, invocation_id=key)
                if duration == 810:
                    metrics.answer(private)
        with metrics.phase(run, phase='inventory', provider='grok', side='driver'):
            metrics.start(0, private)
            metrics.call(0, private, private, private, model=False)
        metrics.append(run, 'failures.jsonl', {'event': 'phase-failure', 'message': private})
        self.assertIn(private, self.consult('status', str(run))[1])
        self.assertNotIn(private, (run / 'metrics.jsonl').read_text())
        before = fixtures.tree(run)
        code, out, err = self.consult('status', run.name[-8:], '--timing')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(fixtures.tree(run), before)
        self.assertNotIn(private, out)
        for expected in ('native-review (prompted) / driver / grok: 4 attempt(s)',
                         '1. timeout, 900.0s, last event=tool_call.completed',
                         '2. answer returned, 810.0s', '3. provider error', '4. provider error',
                         'Observed timeout time: 900.0s', 'Slowest recorded answer: 810.0s',
                         'inventory / driver / grok: 1 attempt(s)', 'unfinished, unknown'):
            self.assertIn(expected, out)
        self.assertNotIn('quota', out)

    def test_timing_handles_missing_legacy_and_hostile_telemetry(self):
        run = self.new()

        def report():
            code, out, err = self.consult('status', str(run), '--timing')
            self.assertEqual((code, err), (0, ''))
            return out
        self.assertIn('unavailable', report())
        path = run / 'metrics.jsonl'
        path.write_bytes(b'\xff\n{}\n')
        self.assertIn('Attempts and durations unknown', report())
        unsafe = 'private-canary'
        row = dict(event='provider-call', phase=unsafe, side=[], provider=unsafe, last_event=unsafe,
                   error=unsafe, elapsed_seconds=False)
        with path.open('a') as log:
            for record in (row, dict(row, error='timeout', elapsed_seconds=4),
                           dict(row, error='timeout'), dict(row, error=None, invocation_id='a'),
                           dict(row, error=None, invocation_id='a')):
                print(json.dumps(record), file=log)
        result = report()
        self.assertIn('Partial telemetry', result)
        self.assertIn('unknown / unknown / unknown: 4 attempt(s)', result)
        self.assertIn('Observed timeout time: 4.0s (partial)', result)
        self.assertIn('exit 0, answer unknown', result)
        self.assertNotIn(unsafe, result)
        with path.open('a') as log:
            print(json.dumps(dict(row, invocation_id='a', error='timeout', elapsed_seconds=800)), file=log)
        result = report()
        self.assertIn('Observed timeout time: 4.0s', result)
        self.assertNotIn('800.0s', result)
        self.assertNotIn('exit 0', result)
        path.rename(self.home / 'outside')
        path.symlink_to(self.home / 'outside')
        self.assertIn('unavailable', report())

    def test_timeout_observation_requires_positive_evidence(self):
        for error, expected in (
                ('timeout', 1), ('/my tools/grok timed out after 1.5e+02s (CONSENSUS_TIMEOUT)', 1),
                ('grok timed out after 2s (CONSENSUS_TIMEOUT)', 1), (None, 0), ('exit -9', 0),
                ('grok: stdout: exceeded the verification capture limit', None),
                ('cannot capture grok timed out after 2s (CONSENSUS_TIMEOUT)', None),
                ('grok timed out after 1e999s (CONSENSUS_TIMEOUT)', None), (17, None)):
            with self.subTest(error=error):
                self.assertEqual(timing.timeout_observation({'event': 'provider-call', 'error': error}), expected)
        self.assertIsNone(timing.timeout_observation({'event': 'provider-call'}))
        self.assertIsNone(timing.timeout_observation({'event': 'provider-call-start', 'error': None}))

    def test_timing_refuses_an_oversized_log(self):
        path = self.home / 'metrics.jsonl'
        path.write_text('{}\n')
        for limit, expected in ((3, 'Partial telemetry'), (2, 'unavailable')):
            with self.subTest(limit=limit), mock.patch.object(timing, 'LIMIT', limit):
                self.assertIn(expected, timing.timing_report(self.home))

    def test_timing_recognizes_antigravity_stream_events_and_error_status(self):
        run = self.new()
        metrics = fixtures.consult.metrics
        private = 'private-canary'
        cases = (
            (10, 'exit 1', {'event': 'init', 'conversation_id': private}, 'init'),
            (20, 'timeout', {'event': 'step_update', 'step_update': {'tool_name': private}}, 'step_update'),
            (30, None, {'event': 'result', 'result': {'status': 'SUCCESS', 'message': private}}, 'result'),
            (40, None, {'event': 'result', 'result': {'status': 'FAILED', 'message': private}}, 'result.error'),
            (50, None, {'event': 'result', 'result': private}, 'result.error'),
            (60, None, {'event': private, 'message': private}, None),
        )
        for elapsed, error, event, _ in cases:
            with metrics.phase(run, phase='review', provider='antigravity', side='counterpart'):
                key = metrics.start(0, private)
                with mock.patch.object(metrics.time, 'monotonic', return_value=elapsed):
                    metrics.call(0, private, json.dumps(event) + '\n', private, error=error, invocation_id=key)
                if elapsed == 30:
                    metrics.answer(private)
        rows = [json.loads(line) for line in (run / 'metrics.jsonl').read_text().splitlines()]
        recorded = [row['last_event'] for row in rows if row.get('event') == 'provider-call']
        self.assertEqual(recorded, [expected for _, _, _, expected in cases])
        self.assertNotIn(private, (run / 'metrics.jsonl').read_text())
        code, out, err = self.consult('status', str(run), '--timing')
        self.assertEqual((code, err), (0, ''))
        self.assertNotIn(private, out)
        for expected in ('review / counterpart / antigravity: 6 attempt(s)',
                         '1. nonzero exit, 10.0s, last event=init',
                         '2. timeout, 20.0s, last event=step_update',
                         '3. answer returned, 30.0s, last event=result',
                         '4. provider error, 40.0s, last event=result.error',
                         '5. provider error, 50.0s, last event=result.error',
                         '6. exit 0, answer unknown, 60.0s, last event=unknown'):
            self.assertIn(expected, out)

    def test_timing_preserves_antigravity_quota_on_timeout(self):
        run = self.new()
        metrics = fixtures.consult.metrics
        with metrics.phase(run, phase='review', provider='antigravity', side='counterpart'):
            key = metrics.start(0, 'p')
            with mock.patch.object(metrics.time, 'monotonic', return_value=120):
                metrics.call(0, 'p', '', '', error='timeout', invocation_id=key)
            metrics.account_exhausted()
        with metrics.phase(run, phase='review', provider='antigravity', side='counterpart'):
            key = metrics.start(0, 'p')
            with mock.patch.object(metrics.time, 'monotonic', return_value=30):
                metrics.call(0, 'p', '', '', error='timeout', invocation_id=key)
        code, out, err = self.consult('status', str(run), '--timing')
        self.assertEqual((code, err), (0, ''))
        for expected in ('review / counterpart / antigravity: 2 attempt(s)',
                         '1. account quota exhausted (timeout), 120.0s, last event=unknown',
                         '2. timeout, 30.0s, last event=unknown',
                         'Observed timeout time: 150.0s. Slowest recorded answer: unknown.'):
            self.assertIn(expected, out)

    def test_timing_labels_prompted_providers_in_native_review(self):
        run = self.new(mode='review', plan=None)
        metrics = fixtures.consult.metrics
        for phase, provider in (('native-review', 'antigravity'), ('native-review', 'grok'),
                                ('native-review', 'codex'), ('inventory', 'antigravity')):
            with metrics.phase(run, phase=phase, provider=provider, side='counterpart'):
                key = metrics.start(0, 'p')
                with mock.patch.object(metrics.time, 'monotonic', return_value=5):
                    metrics.call(0, 'p', '', '', error=None, invocation_id=key)
        code, out, err = self.consult('status', str(run), '--timing')
        self.assertEqual((code, err), (0, ''))
        for expected in ('native-review (prompted) / counterpart / antigravity: 1 attempt(s)',
                         'native-review (prompted) / counterpart / grok: 1 attempt(s)',
                         'native-review / counterpart / codex: 1 attempt(s)',
                         'inventory / counterpart / antigravity: 1 attempt(s)'):
            self.assertIn(expected, out)

    def test_raw_output_open_failure_records_no_provider_attempt(self):
        run = self.new()
        raw = self.home / 'missing' / 'raw.ndjson'
        argv = [sys.executable, '-B', '-c', 'print("captured control")']
        with fixtures.consult.metrics.phase(run, phase='review', side='counterpart', provider='codex'):
            with mock.patch.object(fixtures.consult.process, 'grouped') as grouped:
                with self.assertRaisesRegex(fixtures.consult.Failed, 'cannot write capture.*raw.ndjson'):
                    fixtures.consult.process.bounded_result(argv, '', self.repo, raw=raw)
                grouped.assert_not_called()
        rows = (run / 'metrics.jsonl').read_text().splitlines()
        self.assertEqual([json.loads(line)['event'] for line in rows],
                         ['phase-start', 'phase-end'])
        raw.parent.mkdir()
        with fixtures.consult.metrics.phase(run, phase='review', side='counterpart', provider='codex'):
            output, _ = fixtures.consult.process.bounded_result(argv, '', self.repo, raw=raw)
        self.assertEqual(output, 'captured control\n')
        records = [json.loads(line) for line in (run / 'metrics.jsonl').read_text().splitlines()]
        started = [r['invocation_id'] for r in records if r['event'] == 'provider-call-start']
        ended = [r['invocation_id'] for r in records if r['event'] == 'provider-call']
        self.assertEqual(len(started), 1)
        self.assertEqual(ended, started)

    def test_replay_keeps_json_and_failure_diagnostics_on_separate_streams(self):
        # Success keeping stderr empty is covered for every mode by the replay-before-any-command test.
        self.replay_refused(self.home / 'missing-run', 'no consensus run')

    def test_new_run_can_be_replayed_before_any_other_command(self):
        for mode in ('plan', 'investigate', 'review', 'respond'):
            with self.subTest(mode=mode):
                run = self.new(mode=mode, plan=None)
                self.assertTrue((run / 'lock').is_file())
                before = fixtures.tree(run)

                def replay_is_read_only():
                    result = self.replay(run)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(result.stderr, '')
                    self.assertEqual(json.loads(result.stdout)[0]['status'], 'open')
                    self.assertEqual(before, fixtures.tree(run))
                replay_is_read_only()
                self.assertEqual(self.consult('status', str(run))[0], 0)
                replay_is_read_only()

    def test_relocated_run_resumes_without_rewriting_pinned_ledgers(self):
        for provider in ('codex', 'claude'):
            with self.subTest(provider=provider):
                self.script('codex')
                self.script('claude')
                run = fixtures.Consult.collect(self, provider, theirs=['zero'])
                self.queue(provider, {'text': 'first', 'events': fixtures.execution_events(provider)})
                self.assertEqual(self.consult('ask', str(run), stdin='probe')[0], 0)
                ledger = Path('executions/001/commands.json')
                before = (run / ledger).read_bytes()
                pin = self.state(run)['executions'][0]
                self.assertEqual(Path(json.loads(before)['artifact']), run / ledger)
                restored = self.home / 'restored' / run.name
                restored.parent.mkdir(exist_ok=True)
                run.rename(restored)
                self.queue(provider, {'text': 'second', 'events': fixtures.execution_events(provider)})
                result = self.consult('ask', str(restored), stdin='probe')
                self.assertEqual(result[0], 0, result)
                self.assertEqual((restored / ledger).read_bytes(), before)
                self.assertEqual(self.state(restored)['executions'][0], pin)
                self.assertEqual(len(self.state(restored)['executions']), 2)

    def test_legacy_relative_ledger_survives_upgrade_without_rewriting(self):
        run = fixtures.Consult.collect(self, theirs=['zero'])
        self.queue(self.fake, {'text': 'first', 'events': fixtures.execution_events(self.fake)})
        self.assertEqual(self.consult('ask', str(run), stdin='probe')[0], 0)
        ledger = run / 'executions/001/commands.json'
        # Encode this disposable fixture as the previous binary did. Real pinned
        # archives must never be rewritten to accommodate the new reader.
        data = json.loads(ledger.read_text())
        self.assertTrue(Path(data['artifact']).is_absolute())
        data['artifact'] = os.path.relpath(ledger, self.repo)
        ledger.write_text(json.dumps(data))
        state = self.state(run)
        state['executions'][0]['sha'] = fixtures.consult.sha256(ledger)
        fixtures.consult.save(run, state)
        before = ledger.read_bytes()
        self.queue(self.fake, {'text': 'second', 'events': fixtures.execution_events(self.fake)})
        other = self.home / 'nested/other'
        other.mkdir(parents=True)
        result = subprocess.run([sys.executable, '-I', '-B', str(self.entry), 'ask', str(run)],
                                input='probe', cwd=other, env=self.env, text=True,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(ledger.read_bytes(), before)
        self.assertEqual(len(self.state(run)['executions']), 2)

    def test_replay_refuses_busy_registry_write_without_modifying_run(self):
        run = fixtures.Consult.collect(self, theirs=['zero'])
        replay = lambda: self.replay(run)
        self.assertEqual(replay().returncode, 0)
        with fixtures.consult.locked(run):
            state = self.state(run)
            state['status'] = 'in-progress'
            fixtures.consult.save(run, state)
            fixtures.consult.append(run, state, fixtures.Consult.registry(self, run),
                                    [{'claim': 'new', 'path': 'tracked.txt', 'line': '1'}])
            result = self.replay_refused(run, 'another consult.py is running')
            self.assertNotIn('registry was changed', result.stderr)
            state['status'] = 'open'
            fixtures.consult.save(run, state)
        self.assertEqual(replay().returncode, 0)
        (run / 'lock').unlink()
        self.assertEqual(replay().returncode, 1)
        self.assertFalse((run / 'lock').exists())

    def test_ask_does_not_inherit_review_retry_label(self):
        run = fixtures.Consult.collect(self, theirs=['zero'])
        fixtures.Consult.propose(self, run, {'1': 'retain'})
        for _ in range(2):
            self.queue(self.fake, {'text': 'invalid answer'})
            self.assertEqual(self.consult('review', str(run))[0], 1)
        self.assertEqual(self.state(run)['invalid'], 2)
        self.queue(self.fake, {'text': 'ordinary answer'})
        self.assertEqual(self.consult('ask', str(run), stdin='new question')[0], 0)
        records = [json.loads(line) for line in (run / 'metrics.jsonl').read_text().splitlines()]
        calls = [r for r in records if r['event'] == 'provider-call']
        reviews = [r for r in calls if r['phase'] == 'review']
        self.assertIsNone(reviews[0]['retry_cause'])
        self.assertEqual(reviews[1]['retry_cause'], 'invalid-answer')
        self.assertIsNone(calls[-1]['retry_cause'])

    def test_live_run_contention_precedes_interruption_diagnostics(self):
        run = self.new()
        with fixtures.consult.locked(run):
            for status in ('open', 'in-progress'):
                state = self.state(run)
                state['status'] = status
                fixtures.consult.save(run, state)
                before = {p.name: p.read_bytes() for p in run.iterdir() if p.is_file()}
                result = self.consult('ask', str(run), stdin='question')
                self.assertEqual(result[0], 1, result)
                self.assertIn('another consult.py is running', result[2])
                self.assertEqual(before, {p.name: p.read_bytes() for p in run.iterdir() if p.is_file()})
        # An abandoned in-progress run still needs the interruption warning.
        result = self.consult('ask', str(run), stdin='question')
        self.assertEqual(result[0], 1, result)
        self.assertIn('repository is unverified', result[2])
        self.assertEqual(self.calls(self.fake), [])

    def test_relative_run_capture_survives_a_different_cwd(self):
        run = fixtures.Consult.collect(self, theirs=['zero'])
        relative = os.path.relpath(run, self.repo)
        self.queue(self.fake, {'text': 'first', 'events': fixtures.execution_events(self.fake)})
        result = self.consult('ask', relative, stdin='probe')
        self.assertEqual(result[0], 0, result)
        first = run / 'executions/001/commands.json'
        before = first.read_bytes()
        self.queue(self.fake, {'text': 'second', 'events': fixtures.execution_events(self.fake)})
        other = self.home / 'nested/other'
        other.mkdir(parents=True)
        result = subprocess.run([sys.executable, '-I', '-B', str(self.entry), 'ask', str(run)],
                                input='probe', cwd=other, env=self.env, text=True,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(first.read_bytes(), before)
        self.assertEqual(len(self.state(run)['executions']), 2)

    def test_completed_status_is_read_only_and_old_formats_are_refused(self):
        run = fixtures.Consult.collect(self, theirs=['zero'])
        state = self.state(run)
        for status in ('agreed', 'no-consensus', 'stalled'):
            with self.subTest(status=status):
                fixtures.consult.save(run, {**state, 'status': status})
                before = fixtures.tree(run)
                for flags in ((), ('--details',)):
                    result = self.consult('status', str(run), *flags)
                    self.assertEqual(result[0], 0, result)
                    self.assertIn('Registered: 1', result[1])
                    self.assertIn(str(run / 'outcome.md'), result[1])
                    self.assertNotIn('start a new', result[1])
                self.assertEqual(before, fixtures.tree(run))
        for format_ in (5, 7, 9):
            for status in ('open', 'agreed'):
                with self.subTest(format=format_, status=status):
                    fixtures.consult.save(run, {**state, 'format': format_, 'status': status})
                    before = fixtures.tree(run)
                    result = self.consult('status', str(run))
                    self.assertEqual(result[0], 0, result)
                    self.assertIn(f'review: {status}', result[1])
                    self.assertIn('older consult.py', result[1])
                    self.assertNotIn('Registered', result[1])
                    self.assertEqual(before, fixtures.tree(run))

    def test_zero_exit_native_parse_failure_keeps_verbatim_output(self):
        run = self.new()
        marker = 'UNRECOGNIZED_NATIVE_FAILURE_CONTROL'
        self.script(self.fake, {'text': 'unusable answer', 'complete': False, 'raw': marker})
        result = self.consult('ask', str(run), stdin='question')
        self.assertEqual(result[0], 1, result)
        failures = [json.loads(line) for line in (run / 'failures.jsonl').read_text().splitlines()]
        self.assertTrue(any(marker in row.get('stdout', '') for row in failures))

    def test_missing_active_state_preserves_the_primary_failure_without_repair(self):
        run = self.new()
        original = fixtures.consult.Failed('original provider timeout')
        with self.assertRaises(fixtures.consult.Failed) as caught:
            with fixtures.consult.active_run(run):
                (run / 'state.json').unlink()
                raise original
        self.assertIs(caught.exception, original)
        self.assertFalse((run / 'state.json').exists())
        failure = json.loads((run / 'failures.jsonl').read_text().splitlines()[-1])
        self.assertEqual(failure['message'], 'original provider timeout')
        listed = self.consult('list')
        self.assertEqual(listed[0], 0, listed)
        self.assertIn('original provider timeout', listed[1])
        self.assertFalse((run / 'state.json').exists())

    def test_failures_are_retained_and_list_is_read_only(self):
        run=self.new()
        self.script(self.fake,{'text':'unused','exit':8,'stderr':'provider failure'})
        code,out,err=self.consult('ask',str(run),stdin='question')
        self.assertEqual(code,1)
        failures=[json.loads(line) for line in (run/'failures.jsonl').read_text().splitlines()]
        self.assertTrue(any(r['event']=='command-failure' for r in failures))
        self.assertIn('exited 8',failures[-1]['message'])
        before={str(p.relative_to(run)):p.read_bytes() for p in run.rglob('*') if p.is_file()}
        result=self.consult('list')
        self.assertEqual(result[0],0,result)
        self.assertIn('exited 8',result[1])
        after={str(p.relative_to(run)):p.read_bytes() for p in run.rglob('*') if p.is_file()}
        self.assertEqual(before,after)
        self.assertEqual(self.state(run)['status'],'open')

    def test_unvalidated_and_completed_runs_never_gain_diagnostics(self):
        run=self.new()
        original=self.state(run)
        for update in ({'status':'agreed'},{'status':'in-progress'},{'format':-1},
                       {'repo':None},{'max_rounds':True},{'execution_attempts':'0'},
                       {'with':'unknown'},{'driver':original['with']},{'repo':'.'}):
            state={**original,**update};fixtures.consult.save(run,state)
            before={p.name:p.read_bytes() for p in run.iterdir() if p.is_file()}
            self.assertEqual(self.consult('ask',str(run),stdin='question')[0],1)
            self.assertEqual(before,{p.name:p.read_bytes() for p in run.iterdir() if p.is_file()})
        self.assertEqual(self.calls(self.fake),[])

    def test_manifest_rejects_wrong_run_hash_and_source(self):
        run=fixtures.Consult.collect(self,theirs=['zero'])
        fixtures.Consult.propose(self,run,{'1':'retain'})
        self.queue(self.fake,{'text':'probe','events':fixtures.execution_events(self.fake)})
        self.assertEqual(self.consult('ask',str(run),stdin='probe')[0],0)
        state=self.state(run);history=fixtures.consult.execution_history(run,state)
        manifest=projections.execution_manifest(run,state,history)
        self.assertIn('tool_id',manifest)
        self.assertNotIn('"output":',manifest)
        for artifact in ('/wrong/run/commands.json',
                         '/wrong/another-run/executions/001/commands.json',
                         f'/wrong/{run.name}/executions/999/commands.json',
                         f'/wrong/{run.name}/executions/001/other.json'):
            changed=copy.deepcopy(history);changed[0]['artifact']=artifact
            with self.subTest(artifact=artifact),self.assertRaises(fixtures.consult.Failed):
                projections.execution_manifest(run,state,changed)
        # Hash, scope and session are checked once, by the history the manifest is built from.
        for key,value in (('sha','bad'),('raw_sha','bad')):
            changed=copy.deepcopy(state);changed['executions'][0][key]=value
            with self.subTest(key=key),self.assertRaises(fixtures.consult.Failed):
                fixtures.consult.execution_history(run,changed)
        for fault in ('none', 'raw-hash', 'missing-raw', 'wrong-turn'):
            clone = self.home / ('replay-' + fault)
            shutil.copytree(run, clone)
            raw = clone / 'executions/001/raw.ndjson'
            ledger = clone / 'executions/001/commands.json'
            if fault == 'raw-hash':
                self.assertTrue(raw.read_bytes())
                raw.write_bytes(raw.read_bytes() + b'changed')
            elif fault == 'missing-raw':
                raw.unlink()
            elif fault == 'wrong-turn':
                data = json.loads(ledger.read_text())
                self.assertEqual(data['turn'], 1)
                data['turn'] = 99
                ledger.write_text(json.dumps(data))
                copied_state = self.state(clone)
                copied_state['executions'][0]['sha'] = fixtures.consult.sha256(ledger)
                fixtures.consult.save(clone, copied_state)
            if fault != 'none':
                self.replay_refused(clone, 'execution ledger 1')
                continue
            before = fixtures.tree(clone)
            result = self.replay(clone)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(before, fixtures.tree(clone))

    queue=fixtures.Consult.queue
    review_run=fixtures.Verification.review_run


class OrdinaryClosures(fixtures.ConsultFixture, unittest.TestCase):
    queue, collect, review_run, propose, review, registry = (
        fixtures.Consult.queue, fixtures.Consult.collect, fixtures.Consult.review_run,
        fixtures.Consult.propose, fixtures.Consult.review, fixtures.Consult.registry)

    def test_closure_disagreement_requires_explicit_agreement_and_imports_closed_history(self):
        run = self.collect(theirs=['old zero defect', 'still open'])
        choices = {'1': 'withdraw', '2': 'retain'}
        self.propose(run, choices, **{'1': {'closure': 'fixed'}})
        self.assertEqual(self.review(run, choices)[0], 3)  # Counterpart says refuted.
        self.assertEqual(self.state(run)['last']['items']['1']['status'], 'disputed')
        self.assertEqual(self.review(run, choices, closures={'1': 'fixed'})[0], 0)
        self.assertEqual(self.state(run)['last']['items']['1']['changed'], 2)
        before = fixtures.tree(run)
        child = self.new(mode='respond', plan=None, extra=('--previous', str(run)))
        self.assertEqual(self.consult('supply', str(child))[0], 0)
        self.assertEqual([c['claim'] for c in self.registry(child)], ['still open'])
        history = fixtures.consult.history_items(child)
        self.assertTrue(next(h for h in history if h['candidate']['claim'] == 'old zero defect')['closed'])
        self.assertEqual(before, fixtures.tree(run))

    def test_duplicate_cycles_and_old_inflight_format_fail_before_provider_calls(self):
        run = self.collect(theirs=['a', 'b'])
        self.propose(run, {'1': 'withdraw', '2': 'withdraw'}, **{
            '1': {'closure': 'duplicate', 'duplicate_of': '2'},
            '2': {'closure': 'duplicate', 'duplicate_of': '1'}})
        count = len(self.calls(self.counterpart))
        result = self.consult('review', str(run))
        self.assertEqual(result[0], 1)
        self.assertIn('duplicate cycle', result[2])
        self.assertEqual(len(self.calls(self.counterpart)), count)
        state = self.state(run); state['format'] = 5; fixtures.consult.save(run, state)
        before = fixtures.tree(run)
        result = self.consult('review', str(run))
        self.assertEqual(result[0], 1)
        self.assertIn('older consult.py', result[2])
        self.assertEqual(before, fixtures.tree(run))
        self.assertEqual(len(self.calls(self.counterpart)), count)


class BaselineSnapshot(fixtures.ConsultFixture, unittest.TestCase):
    queue, collect, propose = fixtures.Consult.queue, fixtures.Consult.collect, fixtures.Consult.propose
    review_run = fixtures.Verification.review_run

    def test_a_failed_baseline_snapshot_runs_nothing_and_leaves_the_run_usable(self):
        consult = fixtures.consult
        run = self.collect('codex', mine=['x'])
        self.propose(run, {'1': 'retain'})

        def provider(*args, **kwargs):
            raise AssertionError('the provider ran after a failed baseline')

        # A provider turn: verified, so it has verification scratch to remove.
        made, scratch = [], consult.verification_scratch
        with mock.patch.object(consult, 'snapshot', side_effect=consult.Failed('cannot read probe: injected')), \
                mock.patch.object(consult, 'verification_scratch', side_effect=lambda repo: made.append(scratch(repo)) or made[-1]), \
                mock.patch.dict(consult.TURN, {'codex': provider}), \
                self.assertRaisesRegex(consult.Failed, 'injected'):
            consult.turn(str(run), self.state(run), 'prompt', None, phase='ask')
        self.assertEqual(len(made), 1)
        self.assertFalse(Path(made[0].name).exists())
        self.assertEqual(self.state(run)['status'], 'open')
        self.queue('codex', {'text': 'checked', 'events': fixtures.execution_events('codex')})
        self.assertEqual(self.consult('ask', str(run), stdin='check')[0], 0)  # the retry works

        # A local operation.
        state = self.state(run)
        with mock.patch.object(consult.registry, 'snapshot', side_effect=consult.Failed('cannot read probe: injected')), \
                self.assertRaisesRegex(consult.Failed, 'injected'):
            with consult.registry.local_scope(str(run), state):
                self.fail('the local body ran after a failed baseline')
        self.assertEqual(self.state(run)['status'], 'open')
        ran = []
        with consult.registry.local_scope(str(run), self.state(run)):
            ran.append(True)
        self.assertEqual((ran, self.state(run)['status']), ([True], 'open'))


class DiagnosticMutation(unittest.TestCase):
    def test_missing_failure_record_is_detected_with_a_passing_control(self):
        source = fixtures.read_consult_sources()
        anchor = "metrics.append(run, 'failures.jsonl', {"
        mutated = fixtures.mutate_source(source, anchor, "metrics.append(run, 'lost-failures.jsonl', {")
        with tempfile.TemporaryDirectory() as tmp:
            for label, code, passing in (('control', source, True), ('mutant', mutated, False)):
                entry = fixtures.copy_consult(Path(tmp) / label, code)
                result = unittest.TestResult()
                with mock.patch.object(Lifecycle, 'entry', entry):
                    Lifecycle('test_failures_are_retained_and_list_is_read_only').run(result)
                self.assertEqual(result.errors, [], result.errors)
                self.assertEqual(result.wasSuccessful(), passing, result.failures)


class NativeCorpus(fixtures.ConsultFixture, unittest.TestCase):
    queue, collect, review_run = fixtures.Consult.queue, fixtures.Consult.collect, fixtures.Verification.review_run

    def test_terminal_results_and_optional_usage_are_independent(self):
        cases = json.loads((pure_fixtures.Corpus.root / 'execution-streams.json').read_text())
        for case in cases:
            provider = case['provider']
            with self.subTest(case=case['name']):
                run = self.collect(provider, mine=['zero defect'])
                response = {'text': 'probe complete', 'events': case['events']}
                if not case['terminal']:
                    response.update({'complete': False} if provider == 'codex' else {'raw': ''})
                if case['malformed_usage']:
                    response.update({'usage': []} if provider == 'codex' else {'result': {'usage': []}})
                self.queue(provider, response)
                result = self.consult('ask', str(run), stdin='Run the bounded probe independently.')
                self.assertEqual(result[0], 0 if case['accepted'] else 1, result)
                state = self.state(run)
                if case['accepted']:
                    self.assertTrue(fixtures.consult.has_execution(fixtures.consult.execution_history(run, state)))
                    if case['malformed_usage']:
                        calls = [json.loads(line) for line in (run / 'metrics.jsonl').read_text().splitlines()]
                        actual = [row for row in calls if row['event'] == 'provider-call'][-1]
                        self.assertIsNone(actual['usage']['uncached_input_tokens'])
                        self.assertIn('telemetry warning', result[2])
                else:
                    self.assertEqual(state['executions'], [])
                    self.assertTrue((run / 'executions/001/raw.ndjson').is_file())
