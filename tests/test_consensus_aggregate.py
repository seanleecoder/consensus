"""consensus-aggregate.py over runs built by the fake-provider fixtures.

The golden file pins every outcome row and timing column; refused and excluded
runs are named in it, so a run skipped silently changes the output."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

from toolkit.tests import test_consensus as fixtures
from toolkit.tests import test_consensus_respond as respond_fixtures

GOLDEN = Path(__file__).resolve().parent / 'fixtures/consensus/aggregate.golden.json'


class Aggregate(fixtures.ConsultFixture, unittest.TestCase):
    review_run, collect, queue = fixtures.Consult.review_run, fixtures.Consult.collect, fixtures.Consult.queue
    propose, review = fixtures.Consult.propose, fixtures.Consult.review
    run_entry = fixtures.Consult.run_entry

    def aggregate(self, *runs, cwd=None):
        return self.run_entry('consensus-aggregate.py', *runs, cwd=cwd, timeout=60)

    def completed(self):
        run = self.collect(theirs=['probe'])
        self.propose(run, {'1': 'retain'})
        self.assertEqual(self.review(run, {'1': 'retain'})[0], 0)
        return run

    def test_respond_timing_tracks_discovery_applicability(self):
        case = respond_fixtures.Respond()
        case.entry = self.entry
        case.setUp()
        self.addCleanup(case.doCleanups)
        for discover in (False, True):
            with self.subTest(discover=discover):
                run = case.create(extra=('--discover', '--base', 'HEAD') if discover else ())
                if discover:
                    for side, harness in (('driver', 'claude'), ('counterpart', 'codex')):
                        case.queue(harness, {'text': 'clean review', 'thread': side + '-respond'},
                                   {'text': fixtures.listing([])})
                        result = case.consult('findings', str(run), '--side', side)
                        self.assertEqual(result[0], 0, result)
                choices = {c['id']: 'retain' for c in case.registry(run)}
                case.propose(run, choices)
                self.assertEqual(case.assess(run)[0], 0)
                self.assertEqual(case.review(run)[0], 0)
                original = (run / 'metrics.jsonl').read_text()
                before = fixtures.tree(run)
                result = self.aggregate(run)
                self.assertEqual(result.returncode, 0, result.stderr)
                row = json.loads(result.stdout)['timing'][0]
                self.assertEqual(row['telemetry'], 'complete')
                self.assertEqual(row['assess_calls'], 1)
                self.assertEqual(row['judging_calls'], 1)
                for phase in ('native_review', 'inventory'):
                    self.assertEqual(row[phase + '_calls'], 2 if discover else 0)
                    if discover:
                        self.assertGreater(row[phase + '_seconds'], 0)
                    else:
                        self.assertEqual(row[phase + '_seconds'], 0)
                self.assertEqual(before, fixtures.tree(run))

                # Losing an applicable phase is still partial; losing all is unknown.
                records = [json.loads(line) for line in original.splitlines()]
                (run / 'metrics.jsonl').write_text(''.join(json.dumps(record) + '\n' for record in records
                                                         if record.get('phase') != 'assess'))
                row = json.loads(self.aggregate(run).stdout)['timing'][0]
                self.assertIsNone(row['assess_seconds'])
                self.assertEqual(row['telemetry'], 'partial')
                (run / 'metrics.jsonl').write_text('')
                row = json.loads(self.aggregate(run).stdout)['timing'][0]
                self.assertEqual(row['telemetry'], 'unknown')
                (run / 'metrics.jsonl').write_text(original)

                if not discover:
                    # Missing legacy metadata does not establish that discovery was disabled.
                    state = case.state(run)
                    del state['discover']
                    (run / 'state.json').write_text(json.dumps(state))
                    row = json.loads(self.aggregate(run).stdout)['timing'][0]
                    self.assertIsNone(row['native_review_calls'])
                    self.assertIsNone(row['inventory_seconds'])
                    self.assertEqual(row['telemetry'], 'partial')

    def test_missing_timing_stays_unknown(self):
        run = self.completed()
        original = (run / 'metrics.jsonl').read_bytes()
        cases = ('', '{"event":"phase-start","phase":"review"}\n')
        for metrics in cases:
            with self.subTest(metrics=metrics):
                (run / 'metrics.jsonl').write_text(metrics)
                result = self.aggregate(run)
                self.assertEqual(result.returncode, 0, result.stderr)
                row = json.loads(result.stdout)['timing'][0]
                self.assertIsNone(row['judging_calls'])
                self.assertIsNone(row['judging_seconds'])
                self.assertEqual(row['telemetry'], 'unknown')
        (run / 'metrics.jsonl').write_bytes(original)
        row = json.loads(self.aggregate(run).stdout)['timing'][0]
        self.assertEqual(row['judging_calls'], 1)
        self.assertGreater(row['judging_seconds'], 0)
        self.assertEqual(row['assess_calls'], 0)
        self.assertEqual(row['assess_seconds'], 0)
        self.assertEqual(row['telemetry'], 'complete')

        # A missing applicable phase remains unknown even when other timings are usable.
        records = [json.loads(line) for line in original.decode().splitlines()]
        (run / 'metrics.jsonl').write_text(''.join(json.dumps(record) + '\n' for record in records
                                                 if record.get('phase') != 'inventory'))
        row = json.loads(self.aggregate(run).stdout)['timing'][0]
        self.assertIsNone(row['inventory_calls'])
        self.assertIsNone(row['inventory_seconds'])
        self.assertGreater(row['judging_seconds'], 0)
        self.assertEqual(row['telemetry'], 'partial')

    def test_malformed_outcomes_are_refused_without_losing_healthy_runs(self):
        healthy = self.completed()
        broken = self.completed()
        original = (broken / 'state.json').read_text()
        for last in ([], {}, {'items': []}, {'items': {'1': []}}, {'items': {'1': None}},
                     {'items': {'1': {}}}, {'items': {'1': {'status': 'agreed'}}}):
            with self.subTest(last=last):
                state = json.loads(original)
                state['last'] = last
                (broken / 'state.json').write_text(json.dumps(state))
                before = fixtures.tree(broken)
                result = self.aggregate(healthy, broken)
                self.assertEqual(result.returncode, 0, result.stderr)
                data = json.loads(result.stdout)
                self.assertEqual(data['runs_read'], 1)
                self.assertEqual([r['run'] for r in data['runs_refused']], [str(broken)])
                self.assertIn('outcome', data['runs_refused'][0]['reason'])
                self.assertEqual(before, fixtures.tree(broken))
        (broken / 'state.json').write_text(original)
        self.assertEqual(json.loads(self.aggregate(healthy, broken).stdout)['runs_read'], 2)

        # A missing round or an ID absent from the last round is legitimately unanswered.
        for last in (None, {'items': {}}):
            with self.subTest(unanswered=last):
                state = json.loads(original)
                state['last'] = last
                (broken / 'state.json').write_text(json.dumps(state))
                result = self.aggregate(healthy, broken)
                self.assertEqual(result.returncode, 0, result.stderr)
                data = json.loads(result.stdout)
                self.assertEqual(data['runs_read'], 2)
                self.assertEqual(data['runs_refused'], [])
                row = next(row for row in data['candidates'] if row['run'] == str(broken))
                self.assertEqual(row['status'], 'not answered')
                self.assertIsNone(row['driver'])

    def test_deleted_cwd_refuses_relative_input_without_losing_healthy_runs(self):
        run = self.completed()
        before = fixtures.tree(run)
        gone = self.home / 'gone'
        gone.mkdir()
        entry = self.entry.parents[2] / 'consensus-aggregate.py'
        script = ('import os, runpy, sys\n'
                  'gone, entry = sys.argv[1:3]\n'
                  'sys.argv = sys.argv[2:]\n'
                  'os.chdir(gone)\n'
                  'os.rmdir(gone)\n'
                  'runpy.run_path(entry, run_name="__main__")\n')
        result = subprocess.run([sys.executable, '-I', '-B', '-c', script, str(gone), str(entry),
                                 '--run', str(run), '--run', 'missing-relative'],
                                cwd=self.repo, env=self.env, text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data['runs_read'], 1)
        self.assertEqual(data['timing'][0]['run'], str(run))
        self.assertEqual([row['run'] for row in data['runs_refused']], ['missing-relative'])
        self.assertEqual(before, fixtures.tree(run))

    def test_run_paths_distinguish_equal_basenames_and_relative_dot(self):
        run = self.completed()
        copy = self.home / 'copy' / run.name
        shutil.copytree(run, copy)
        result = self.aggregate(run, copy)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual([r['run'] for r in data['timing']], [str(run), str(copy)])
        self.assertEqual([r['run'] for r in data['candidates']], [str(run), str(copy)])
        result = self.aggregate('.', cwd=run)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['timing'][0]['run'], str(run))

    def runs(self):
        agreed = self.collect(theirs=['real bug', 'false alarm'])
        decisions = {'1': 'retain', '2': 'withdraw'}
        self.propose(agreed, decisions)
        self.assertEqual(self.review(agreed, decisions)[0], 0)

        disputed = self.collect(theirs=['contested'], rounds=1)
        self.propose(disputed, {'1': 'withdraw'})
        self.assertEqual(self.review(disputed, {'1': 'retain'})[0], 4)  # Round limit: no consensus.
        self.assertEqual(self.state(disputed)['status'], 'no-consensus')

        plan = self.new(plan='1. do a\n')
        still_open = self.collect(theirs=['undecided'])
        unlocked = self.collect(theirs=['x'])
        (unlocked / 'lock').unlink()
        busy = self.collect(theirs=['y'])
        return {'agreed': agreed, 'disputed': disputed, 'plan': plan, 'open': still_open,
                'unlocked': unlocked, 'busy': busy}

    def normalized(self, stdout, runs):
        names = {str(path): label for label, path in runs.items()}
        result = json.loads(stdout)

        def scrub(value, key=None):
            if isinstance(value, dict):
                return {k: scrub(v, k) for k, v in value.items()}
            if isinstance(value, list):
                return [scrub(v) for v in value]
            if key == 'run':
                return names[value]
            if key == 'reason':
                for name, label in names.items():
                    value = value.replace(name, '<' + label + '>')
                return value
            if key and key.endswith('_seconds') and value is not None:
                return 'known'
            return value
        return scrub(result)

    def test_output_matches_golden_and_reads_nothing_it_writes(self):
        runs = self.runs()
        before = {label: fixtures.tree(path) for label, path in runs.items()}
        with open(runs['busy'] / 'lock') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = self.aggregate(*runs.values())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, 'aggregate: read 2, refused 3, excluded 1 run(s)\n')
        actual = self.normalized(result.stdout, runs)
        if os.environ.get('UPDATE_GOLDEN') == '1':
            GOLDEN.write_text(json.dumps(actual, indent=1) + '\n')
        self.assertEqual(actual, json.loads(GOLDEN.read_text()))
        self.assertEqual(before, {label: fixtures.tree(path) for label, path in runs.items()})
        self.assertFalse((runs['unlocked'] / 'lock').exists())

    def test_nothing_readable_is_a_failure_not_an_empty_success(self):
        run = self.collect(theirs=['undecided'])
        result = self.aggregate(run, self.home / 'missing')
        self.assertEqual(result.returncode, 1, result.stdout)
        refused = json.loads(result.stdout)['runs_refused']
        self.assertEqual([r['run'] for r in refused], [str(run), str(self.home / 'missing')])
        self.assertIn('no consensus run', refused[1]['reason'])
        # Positive control: the same run, once agreed, is read.
        self.propose(run, {'1': 'retain'})
        self.assertEqual(self.review(run, {'1': 'retain'})[0], 0)
        self.assertEqual(self.aggregate(run).returncode, 0)


if __name__ == '__main__':
    unittest.main()
