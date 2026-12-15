import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from consensus_core import baseline
from consensus_core.config import FORMAT, RESPOND_FORMAT, REVIEW_FORMAT
from consensus_core.integrity import plan_digest
from consensus_core.registry import source_pins
from consensus_core.storage import dumps, sha256_text
from tools import prompt_counts

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = 'synthetic-private-canary'


class ArchiveBaseline(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def run_archive(self, name, mode, *, registry=None, tags=(), events=None, **extra):
        run = self.root / name
        run.mkdir()
        (run / 'lock').touch()
        state = {'mode': mode, 'format': {'plan': FORMAT, 'review': REVIEW_FORMAT,
                                          'respond': RESPOND_FORMAT}[mode],
                 'repo': '/' + PRIVATE, 'status': 'agreed', 'driver': 'grok', 'with': 'codex',
                 'title': PRIVATE, **extra}
        if registry is not None:
            registry = [{'id': str(n), 'claim': PRIVATE, 'path': PRIVATE, **c}
                        for n, c in enumerate(registry, 1)]
            raw = dumps(registry)
            (run / 'candidates.json').write_text(raw)
            state['registry_sha'] = sha256_text(raw)
            rows = {c['id']: {'status': 'agreed', 'driver': 'retain', 'counterpart': 'retain'}
                    for c in registry}
            state.update(last={'items': rows}, rounds=1, revision=1, scope=PRIVATE)
            proposal = {'items': [{'id': c['id'], 'disposition': 'retain', 'thread': {'tag': tag, 'body': PRIVATE}}
                                  for c, tag in zip(registry, tags)]}
            state.update(plan_sha=plan_digest(proposal, state['registry_sha'], source_pins(state), state['scope']))
            (run / 'rounds').mkdir()
            (run / 'rounds/001.json').write_text(dumps({
                'proposal': proposal, 'revision': 1, 'proposal_sha': state['plan_sha'], 'items': rows,
                'registry_sha': state['registry_sha'], 'additions': []}))
        if events is not None:
            (run / 'metrics.jsonl').write_text(''.join(
                (r if isinstance(r, str) else json.dumps(r)) + '\n' for r in events))
        (run / 'state.json').write_text(dumps(state))
        return run

    def test_selected_archive_totals_lineage_scope_and_no_disclosure_or_writes(self):
        review = self.run_archive(
            PRIVATE, 'review', registry=[
                {'root_id': 'opaque-1', 'origin': 'driver-review'},
                {'root_id': 'opaque-2', 'origin': 'counterpart-review'}],
            tags=['fix', 'discuss'], base_sha='private-base', allow_extra_followup=False, over_budget=[],
            sides={s: {'source_sha': None} for s in ('driver', 'counterpart')}, events=[
                {'event': 'provider-call-start', 'invocation_id': 'a', 'phase': 'native-review'},
                {'event': 'runtime-check', 'elapsed_seconds': 100, 'phase': 'native-review'},
                {'event': 'provider-call', 'invocation_id': 'a', 'phase': 'native-review',
                 'elapsed_seconds': 4, 'error': 'grok timed out after 4s (CONSENSUS_TIMEOUT)'},
                {'event': 'provider-call', 'phase': 'review', 'elapsed_seconds': 3, 'error': None}])
        respond = self.run_archive(
            'follow-up', 'respond', registry=[
                {'root_id': 'opaque-1', 'origin': 'inherited', 'source_id': 'parent', 'parent_id': '1'},
                {'root_id': 'opaque-2', 'origin': 'inherited', 'previous': {}},
                {'origin': 'supplied'}],
            tags=['discuss', 'fix', 'fix'], previous=str(review), discover=False,
            supplied=None, initial=None, assessment=None, allow_extra_followup=True,
            over_budget=[PRIVATE], events=[
                {'event': 'provider-call-start', 'invocation_id': 'b', 'phase': 'review'},
                '{' + PRIVATE,
                {'event': 'provider-call', 'invocation_id': 'c', 'phase': 'assess',
                 'elapsed_seconds': 2, 'error': PRIVATE}])
        plan = self.run_archive('plan', 'plan', status='open')
        missing = self.root / 'missing'
        inputs = [review, review / '.', respond, plan, missing]

        def contents():
            return {p.relative_to(self.root): (p.read_bytes(), p.stat().st_mtime_ns)
                    for p in self.root.rglob('*') if p.is_file()}

        before = contents()
        result = subprocess.run(
            [sys.executable, '-I', '-B', str(ROOT / 'tools/aggregate.py'), '--baseline',
             *(arg for run in inputs for arg in ('--run', str(run)))], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(PRIVATE, result.stdout + result.stderr)
        self.assertNotIn(str(self.root), result.stdout + result.stderr)
        self.assertNotIn('opaque-', result.stdout)
        self.assertEqual(before, contents())
        report = json.loads(result.stdout)
        self.assertEqual(report['coverage'], {'inputs': 5, 'duplicate_inputs': 1,
                                              'unreadable_inputs': 1, 'readable_runs': 3})
        cohort = report['cohort']
        self.assertEqual(cohort['modes'], {'review': 1, 'respond': 1, 'plan': 1})
        self.assertEqual(cohort['attempts'], {'sum_observed': 4, 'known': 2, 'unknown': 1})
        self.assertEqual(cohort['summed_call_seconds'], {'sum_observed': 9, 'known': 2, 'unknown': 1})
        self.assertEqual(cohort['timeouts'], {'sum_observed': 1, 'known': 2, 'unknown': 1})
        self.assertEqual(cohort['telemetry'], {'observed': 1, 'partial': 1, 'unavailable': 1})
        self.assertEqual(cohort['over_budget_runs'], {'sum_observed': 1, 'known': 2, 'unknown': 0})
        chain, = report['chains']
        self.assertEqual(chain['lineage'], 'rooted')
        self.assertEqual(chain['scopes'], {'full': 1, 'candidates': 1})
        self.assertEqual([r['lineage'] for r in chain['roots']], [
            {'new': 1, 'inherited': 1}, {'new': 1, 'reopened': 1}])
        self.assertEqual(chain['roots'][0]['outcomes'], {'fix': 1, 'discuss': 1})
        self.assertEqual(chain['unknown_root']['outcomes'], {'fix': 1})

    def test_legacy_and_missing_ancestors_are_not_guessed(self):
        run = self.run_archive('old', 'respond', format=5, registry=[{}], tags=['fix'],
                               previous=str(self.root / 'missing-parent'),
                               supplied=None, initial=None, assessment=None)
        self.assertTrue((run / 'rounds/001.json').is_file())
        # A present but changed round must not certify a disposition.
        (run / 'rounds/001.json').write_text('{}')
        chain, = baseline.archive_baseline([run])['chains']
        self.assertEqual(chain['lineage'], 'fragment')
        self.assertEqual(chain['scopes'], {'unknown': 1})
        self.assertEqual(chain['unknown_root']['outcomes'], {'unknown': 1})
        self.assertEqual(chain['unknown_root']['lineage'], {'unknown': 1})
        self.assertEqual(chain['override_authorizations'], {'sum_observed': None, 'known': 0, 'unknown': 1})

    def test_registry_damage_is_unknown_and_does_not_drop_call_data(self):
        run = self.run_archive('damaged', 'review', registry=[], tags=[],
                               sides={s: {'source_sha': None} for s in ('driver', 'counterpart')},
                               events=[{'event': 'provider-call', 'phase': 'review',
                                        'elapsed_seconds': 0, 'error': 'timeout'}])
        self.assertEqual(baseline.archive_baseline([run])['cohort']['finding_occurrences']['sum_observed'], 0)
        (run / 'candidates.json').write_text('[]')
        results = baseline.archive_baseline([run])['cohort']
        self.assertEqual(results['finding_occurrences'], {'sum_observed': None, 'known': 0, 'unknown': 1})
        self.assertEqual(results['timeouts']['sum_observed'], 1)


class HistoryCounts(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def history(self, name, raw):
        path = self.root / name / 'prompt_history.jsonl'
        path.parent.mkdir(parents=True)
        path.write_text(raw)
        return path

    def test_history_is_opt_in_counts_only_and_never_infers_human(self):
        stamp = '2026-12-15T08:00:00Z'
        rows = [{'text': '!echo ' + PRIVATE, 'timestamp': stamp},
                {'prompt': prompt_counts.CONSENSUS_MARKER + '\n' + PRIVATE, 'timestamp': stamp},
                {'content': PRIVATE, 'mode': 'headless', 'timestamp': stamp},
                {'text': 'A planning step with non-blockers ' + PRIVATE, 'timestamp': stamp},
                {'text': PRIVATE, 'timestamp': '2026-12-15T09:00:00Z'},
                {'text': PRIVATE, 'prompt': 'ambiguous schema', 'timestamp': stamp},
                'legacy ' + PRIVATE]
        raw = '\n'.join(map(json.dumps, rows)) + '\n{truncated'
        history = self.history(PRIVATE, raw)
        other = self.history('copy', raw)
        result = subprocess.run(
            [sys.executable, '-I', '-B', str(ROOT / 'tools/prompt_counts.py'), '--history', str(history),
             '--history', str(other), '--since', stamp, '--until', '2026-12-15T09:00:00Z'],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(PRIVATE, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report['coverage'], {
            'inputs': 2, 'readable_sources': 1, 'duplicate_inputs': 1, 'counted_rows': 4,
            'outside_window_rows': 1, 'unknown_rows': 2, 'unknown_timestamp_rows': 1})
        self.assertEqual(report['counts'], {'shell': 1, 'non_shell': 3, 'consensus_marker': 1,
                                            'explicit_headless': 1, 'ambiguous_non_shell': 1,
                                            'ambiguous_plan_and_nonblocker': 1})
        self.assertEqual(prompt_counts.count_histories([history])['coverage']['counted_rows'], 6)
        self.assertEqual(history.read_text(), raw)

    def test_agent_host_is_never_opened_even_via_alias(self):
        allowed = self.history('sessions', json.dumps({'text': 'positive control'}))
        prohibited = self.history('agent-host/sessions', json.dumps({'text': PRIVATE}))
        alias = self.root / 'alias'
        alias.symlink_to(prohibited.parent, target_is_directory=True)
        with patch.object(Path, 'open', autospec=True) as opened:
            blocked = prompt_counts.count_histories([prohibited, alias / prohibited.name])
            opened.assert_not_called()
        self.assertEqual(blocked['coverage']['unreadable_inputs'], 2)
        self.assertEqual(prompt_counts.count_histories([allowed])['counts']['ambiguous_non_shell'], 1)
