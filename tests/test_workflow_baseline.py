import fcntl
from contextlib import nullcontext
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from consensus_core import aggregate, replay
from consensus_core.config import FORMAT, PINNED, RESPOND_FORMAT, REVIEW_FORMAT
from consensus_core.integrity import entry, plan_digest
from consensus_core.registry import pin_path, source_pins
from consensus_core.storage import dumps, sha256_text
from tools import baseline, prompt_counts

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = 'synthetic-private-canary'


class ArchiveBaseline(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def run_archive(self, name, mode, *, registry=None, tags=(), withdrawals=None,
                    events=None, **extra):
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
            for item in proposal['items']:
                identifier = item['id']
                if withdrawals is not None and identifier in withdrawals:
                    item.update(disposition='withdraw', thread=None)
                    row = rows[identifier]
                    row.update(driver='withdraw', counterpart='withdraw')
                    if (closure := withdrawals[identifier]) is not None:
                        item['closure'] = closure
                        row.update(driver_closure=closure, closure=closure)
            pins = source_pins(state)
            state.update(plan_sha=plan_digest(proposal, state['registry_sha'], pins, state['scope']))
            (run / 'proposal.r1.json').write_text(dumps(proposal))
            (run / 'rounds').mkdir()
            (run / 'rounds/001.json').write_text(dumps({
                'proposal': proposal, 'revision': 1, 'proposal_sha': state['plan_sha'], 'items': rows,
                'registry_sha': state['registry_sha'], 'additions': [], 'sources': pins, 'scope': state['scope']}))
        if events is not None:
            (run / 'metrics.jsonl').write_text(''.join(
                (r if isinstance(r, str) else json.dumps(r)) + '\n' for r in events))
        (run / 'state.json').write_text(dumps(state))
        return run

    def cli(self, *args):
        return subprocess.run([sys.executable, '-I', '-B', str(ROOT / 'tools/aggregate.py'),
                               *map(str, args)], capture_output=True, text=True)

    def test_counts_only_cli_usage_errors_do_not_echo_arguments(self):
        private_arg = str(self.root / PRIVATE)
        history_cli = [sys.executable, '-I', '-B', str(ROOT / 'tools/prompt_counts.py')]
        for args in (('--history', 'first', private_arg), ('--history', 'first', '--' + PRIVATE),
                     ('--history', 'first', '--since', private_arg), ('--history',)):
            with self.subTest(args=args):
                result = subprocess.run([*history_cli, *args], capture_output=True, text=True)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, '')
                self.assertIn('usage: prompt_counts.py', result.stderr)
                self.assertNotIn(PRIVATE, result.stderr)
        self.assertIn('repeat --history FILE', subprocess.run(
            [*history_cli, '--history', 'first', private_arg], capture_output=True, text=True).stderr)
        self.assertIn('--history', subprocess.run([*history_cli, '--help'],
                                                 capture_output=True, text=True, check=True).stdout)

        for args in (('--run', 'first', private_arg), ('--' + PRIVATE,), ('--root', private_arg)):
            with self.subTest(args=args):
                result = self.cli('--baseline', *args)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, '')
                self.assertIn('usage: aggregate.py', result.stderr)
                self.assertIn('repeat --run DIR', result.stderr)
                self.assertNotIn(PRIVATE, result.stderr)
        plan = self.run_archive('legacy-cli', 'plan', status='open')
        result = self.cli('--run', plan)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)['runs_excluded'], [{'run': str(plan), 'mode': 'plan'}])

    def test_selected_archive_totals_lineage_scope_and_no_disclosure_or_writes(self):
        review = self.run_archive(
            PRIVATE, 'review', registry=[
                {'root_id': 'opaque-1', 'origin': 'driver-review'},
                {'root_id': 'opaque-2', 'origin': 'counterpart-review'}],
            tags=['fix', 'discuss'], base_sha='private-base', allow_extra_followup=False, over_budget=[],
            chain_depth=1, discovery_runs=1,
            sides={s: {'source_sha': None} for s in ('driver', 'counterpart')}, events=[
                {'event': 'provider-call-start', 'invocation_id': 'a', 'phase': 'native-review'},
                {'event': 'runtime-check', 'elapsed_seconds': 100, 'phase': 'native-review'},
                {'event': 'provider-call', 'invocation_id': 'a', 'phase': 'native-review',
                 'elapsed_seconds': 4, 'error': '/opt/my tools/grok timed out after 4s (CONSENSUS_TIMEOUT)'},
                {'event': 'provider-call', 'phase': 'review', 'elapsed_seconds': 3, 'error': None}])
        alias = self.root / 'archive-link'
        alias.symlink_to(self.root.resolve(), target_is_directory=True)
        respond = self.run_archive(
            'follow-up', 'respond', registry=[
                {'root_id': 'opaque-1', 'origin': 'inherited', 'source_id': 'parent', 'parent_id': '1'},
                {'root_id': 'opaque-2', 'origin': 'inherited', 'source_id': 'parent', 'previous': {}},
                {'origin': 'supplied'}],
            tags=['discuss', 'fix', 'fix'], previous=str(alias / review.name), discover=False,
            supplied={'sha': 'synthetic'}, initial=None, assessment=None, allow_extra_followup=True,
            chain_depth=4, discovery_runs=1, over_budget=[PRIVATE], events=[
                {'event': 'provider-call-start', 'invocation_id': 'b', 'phase': 'review'},
                '{' + PRIVATE,
                {'event': 'provider-call', 'invocation_id': 'c', 'phase': 'assess',
                 'elapsed_seconds': 2, 'error': PRIVATE}])
        plan = self.run_archive('plan', 'plan', status='open')
        missing = self.root / 'missing'
        inputs = [review, alias / review.name, respond, plan, missing]

        def contents():
            return {p.relative_to(self.root): (p.read_bytes(), p.stat().st_mtime_ns)
                    for p in self.root.rglob('*') if p.is_file()}

        before = contents()
        result = self.cli('--baseline', *(arg for run in inputs for arg in ('--run', run)))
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
        self.assertEqual(cohort['attempts'], {'sum_observed': 4, 'known': 1, 'partial': 1, 'unknown': 1})
        self.assertEqual(cohort['summed_call_seconds'], {'sum_observed': 9, 'known': 1, 'partial': 1, 'unknown': 1,
                                                       'calls_known': 3, 'calls_unknown': 1})
        self.assertEqual(cohort['timeouts'], {'sum_observed': 1, 'known': 1, 'partial': 0, 'unknown': 2,
                                             'calls_known': 2, 'calls_unknown': 2})
        self.assertEqual(cohort['telemetry'], {'observed': 1, 'partial': 1, 'unavailable': 1})
        self.assertEqual(cohort['over_budget_runs'], {'sum_observed': 1, 'known': 2, 'unknown': 0})
        chain, = report['chains']
        self.assertEqual(chain['lineage'], 'rooted')
        self.assertEqual(chain['scopes'], {'full': 1, 'candidates': 1})
        self.assertEqual([r['lineage'] for r in chain['roots']], [
            {'new': 1, 'inherited': 1}, {'new': 1, 'reopened': 1}])
        self.assertEqual(chain['roots'][0]['outcomes'], {'fix': 1, 'discuss': 1})
        self.assertEqual(chain['unknown_root']['outcomes'], {'fix': 1})

    def test_baseline_cli_requires_explicit_readable_runs(self):
        self.assertIn('--baseline', self.cli('--help').stdout)
        self.assertEqual(self.cli('--baseline', '--root', self.root).returncode, 2)
        self.assertEqual(self.cli('--baseline', '--run', self.root).returncode, 1)
        many = ('--run', self.root) * (aggregate.MAX_RUNS + 1)
        self.assertEqual(self.cli('--baseline', *many).returncode, 2)
        plan = self.run_archive('plan', 'plan', status='open')
        self.assertEqual(self.cli('--baseline', '--run', plan).returncode, 0)

    def test_bad_parent_is_unknown_but_valid_alias_roots(self):
        review = self.run_archive('parent', 'review')
        alias = self.root / 'alias'
        alias.symlink_to(review, target_is_directory=True)
        loop = self.root / 'loop'
        loop.symlink_to(loop.name)
        for i, (parent, kind) in enumerate(((str(review.resolve()), 'rooted'), (str(loop), 'unknown'),
                                           ('relative-path', 'unknown'), ('/embedded\0nul', 'unknown'))):
            with self.subTest(parent=parent):
                child = self.run_archive(f'child-{i}', 'respond', previous=parent)
                report = baseline.archive_baseline([alias, child])
                self.assertEqual(report['coverage']['readable_runs'], 2)
                self.assertEqual(len(report['chains']), 1 if kind == 'rooted' else 2)
                self.assertIn(kind, {chain['lineage'] for chain in report['chains']})

    def test_relocated_chains_require_a_unique_verified_selected_parent(self):
        manifest = 'sources/driver-review.md'
        original_review = 'raw review ' + PRIVATE
        review = self.run_archive('review', 'review', registry=[
            {'root_id': 'opaque', 'origin': 'driver-review'}], tags=['fix'],
            sides={'driver': {'source_sha': sha256_text(original_review)}, 'counterpart': {'source_sha': None}})
        (review / 'sources').mkdir()
        (review / manifest).write_text(original_review)

        def linked(name, parent):
            state = json.loads((parent / 'state.json').read_text())
            snapshot = {'state': state, 'registry': json.loads((parent / 'candidates.json').read_text()),
                        'proposal': json.loads((parent / 'proposal.r1.json').read_text()),
                        'round': json.loads((parent / 'rounds/001.json').read_text()),
                        'files': {pin_path(k): v for k, v in source_pins(state).items() if v}}
            name_snapshot = 'sources/parent-snapshot.json'
            snapshot_raw = dumps(snapshot)
            bundle_raw = dumps({'parent': {'digest': entry(json.dumps(snapshot, sort_keys=True))}})
            child = self.run_archive(name, 'respond', registry=[
                {'root_id': 'opaque', 'origin': 'inherited', 'parent_id': '1'}],
                tags=['discuss'], previous=str(parent.resolve()), discover=False,
                supplied={}, initial=None, assessment=None,
                artifacts={name_snapshot: sha256_text(snapshot_raw), 'bundle': sha256_text(bundle_raw)})
            (child / 'sources').mkdir()
            (child / name_snapshot).write_text(snapshot_raw)
            (child / PINNED['bundle']).write_text(bundle_raw)
            return child

        child = linked('child', review)
        grandchild = linked('grandchild', child)
        before, = baseline.archive_baseline([review, child, grandchild])['chains']
        self.assertEqual(before['lineage'], 'rooted')
        self.assertEqual(before['roots'][0]['lineage'], {'new': 1, 'inherited': 2})
        moved = self.root / 'moved'
        moved.mkdir()
        old_review = review
        review, child, grandchild = (run.rename(moved / run.name) for run in (review, child, grandchild))

        def contents():
            return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in moved.rglob('*') if p.is_file()}

        on_disk = contents()
        result = self.cli('--baseline', '--run', review, '--run', child, '--run', grandchild)
        self.assertEqual(result.returncode, 0, result.stderr)
        after, = json.loads(result.stdout)['chains']
        self.assertEqual(after, before)
        self.assertNotIn(PRIVATE, result.stdout + result.stderr)
        self.assertEqual(on_disk, contents())

        def lineages(*runs):
            return sorted(c['lineage'] for c in baseline.archive_baseline(runs)['chains'])

        # A valid copy still at the original path is never used unless selected.
        shutil.copytree(review, old_review)
        self.assertEqual(lineages(child, grandchild), ['fragment'])
        self.assertEqual(lineages(old_review, review, child, grandchild), ['rooted', 'rooted'])
        duplicate = moved / 'copy'
        shutil.copytree(review, duplicate)
        self.assertEqual(lineages(review, duplicate, child, grandchild), ['fragment', 'rooted', 'rooted'])
        (review / manifest).write_text('tampered blob')
        self.assertEqual(lineages(review, child, grandchild), ['fragment', 'rooted'])
        (review / manifest).write_text(original_review)
        (child / 'sources/parent-snapshot.json').unlink()
        # The child cannot resolve its parent, and its own missing blob also
        # prevents the grandchild from verifying the child after the move.
        self.assertEqual(lineages(review, child, grandchild), ['fragment', 'fragment', 'rooted'])

    def test_baseline_links_repo_aliases_and_rejects_different_or_empty_repos(self):
        repo_a = self.root / 'repo-a'
        repo_b = self.root / 'repo-b'
        repo_c = self.root / 'repo-c'
        repo_a.mkdir()
        repo_b.mkdir()
        repo_c.mkdir()
        alias_a = self.root / 'repo-a-alias'
        alias_a.symlink_to(repo_a, target_is_directory=True)
        not_dir = self.root / 'not-a-dir'
        not_dir.write_text('x\n')
        loop = self.root / 'repo-loop'
        loop.symlink_to(loop.name)
        dangling = self.root / 'repo-dangling'
        dangling.symlink_to(self.root / 'never-existed')

        self.assertTrue(baseline.same_repo(str(repo_a), str(alias_a)))
        self.assertFalse(baseline.same_repo(str(repo_a), str(repo_b)))
        self.assertFalse(baseline.same_repo('', ''))
        self.assertFalse(baseline.same_repo('', str(repo_a)))
        self.assertFalse(baseline.same_repo('relative/a', 'relative/b'))
        self.assertFalse(baseline.same_repo('/bad\x00repo', str(repo_a)))
        self.assertFalse(baseline.same_repo(None, str(repo_a)))
        self.assertEqual(baseline.repo_relation(str(repo_a), str(alias_a)), 'same')
        self.assertEqual(baseline.repo_relation(str(repo_a), str(dangling)), 'unavailable')
        self.assertEqual(baseline.repo_relation(str(repo_a), str(repo_b)), 'incompatible')
        self.assertEqual(baseline.repo_relation(str(repo_a), str(not_dir)), 'incompatible')
        self.assertEqual(baseline.repo_relation(str(repo_a), str(loop)), 'incompatible')
        if not (hasattr(os, 'geteuid') and os.geteuid() == 0):
            locked_dir = self.root / 'locked-repo-parent'
            locked_dir.mkdir()
            locked_dir.chmod(0)
            try:
                self.assertEqual(baseline.repo_relation(str(repo_a), str(locked_dir / 'sub')), 'incompatible')
            finally:
                locked_dir.chmod(0o700)

        def linked_child(name, parent, repo_str, *, previous_path=None):
            state = json.loads((parent / 'state.json').read_text())
            snapshot = {'state': state, 'registry': json.loads((parent / 'candidates.json').read_text()),
                        'proposal': json.loads((parent / 'proposal.r1.json').read_text()),
                        'round': json.loads((parent / 'rounds/001.json').read_text()),
                        'files': {pin_path(k): v for k, v in source_pins(state).items() if v}}
            snap_name = 'sources/parent-snapshot.json'
            snap_raw = dumps(snapshot)
            bundle_raw = dumps({'parent': {'digest': entry(json.dumps(snapshot, sort_keys=True))}})
            child = self.run_archive(
                name, 'respond', repo=repo_str,
                registry=[{'root_id': 'r1', 'origin': 'inherited', 'parent_id': '1'}],
                tags=['discuss'], previous=str((previous_path or parent).resolve()), discover=False,
                supplied={}, initial=None, assessment=None,
                artifacts={snap_name: sha256_text(snap_raw), 'bundle': sha256_text(bundle_raw)})
            (child / 'sources').mkdir()
            (child / snap_name).write_text(snap_raw)
            (child / PINNED['bundle']).write_text(bundle_raw)
            return child

        manifest = 'sources/driver-review.md'
        original_review = 'raw review ' + PRIVATE
        parent = self.run_archive('alias-parent', 'review', repo=str(repo_a),
                                  registry=[{'root_id': 'r1', 'origin': 'driver-review'}], tags=['fix'],
                                  sides={'driver': {'source_sha': sha256_text(original_review)},
                                         'counterpart': {'source_sha': None}})
        (parent / 'sources').mkdir()
        (parent / manifest).write_text(original_review)
        direct_child = linked_child('alias-direct', parent, str(alias_a))

        # Live alias: direct pair links into one rooted chain.
        chains = baseline.archive_baseline([parent, direct_child])['chains']
        self.assertEqual(len(chains), 1)
        self.assertEqual((chains[0]['lineage'], chains[0]['runs']), ('rooted', 2))

        # Relocated pair prepared alongside direct pair.
        moved = self.root / 'moved-alias'
        moved.mkdir()
        moved_parent = shutil.copytree(parent, moved / parent.name)
        moved_child = shutil.copytree(direct_child, moved / direct_child.name)
        relocated_chains = baseline.archive_baseline([moved_parent, moved_child])['chains']
        self.assertEqual(len(relocated_chains), 1)
        self.assertEqual((relocated_chains[0]['lineage'], relocated_chains[0]['runs']), ('rooted', 2))

        # Siblings pointing to the same unselected parent (one via repo_a, one via alias_a),
        # plus a third sibling with a different parent digest at the same previous path.
        sibling_real = linked_child('sibling-real', parent, str(repo_a))
        sibling_alias = linked_child('sibling-alias', parent, str(alias_a))
        other_parent = self.run_archive('other-parent', 'review', repo=str(repo_a),
                                        registry=[{'root_id': 'r2', 'origin': 'driver-review'}], tags=['fix'],
                                        sides={s: {'source_sha': None} for s in ('driver', 'counterpart')})
        sibling_diff = linked_child('sibling-diff', other_parent, str(alias_a), previous_path=parent)

        # Distinct live checkouts and empty recorded repo must never link (direct or relocated).
        diff_child = linked_child('diff-repo-child', moved_parent, str(repo_b))
        empty_child = linked_child('empty-repo-child', moved_parent, '')
        distinct_parent = self.run_archive('distinct-parent', 'review', repo=str(repo_b),
                                           registry=[{'root_id': 'r1', 'origin': 'driver-review'}], tags=['fix'],
                                           sides={s: {'source_sha': None} for s in ('driver', 'counterpart')})
        distinct_live_child = linked_child('distinct-live-child', distinct_parent, str(repo_c))
        for bad_pair in ((moved_parent, diff_child), (moved_parent, empty_child),
                         (distinct_parent, distinct_live_child)):
            with self.subTest(bad=bad_pair[1].name):
                res = baseline.archive_baseline(bad_pair)['chains']
                self.assertEqual(len(res), 2)
                self.assertIn('unknown', {c['lineage'] for c in res})

        def snapshot_tree(*dirs):
            return {p: (p.read_bytes(), p.stat().st_mtime_ns)
                    for d in dirs for p in d.rglob('*') if p.is_file()}

        # Retire the alias first (missing), then retire the checkout too (both gone):
        # direct and moved valid pairs still recover into 1 rooted chain; archives stay untouched.
        for stage, retire in (('alias-retired', lambda: alias_a.unlink()),
                              ('checkout-retired', lambda: repo_a.rmdir())):
            retire()
            with self.subTest(stage=stage):
                watched = (parent, direct_child, moved_parent, moved_child, sibling_real, sibling_alias, sibling_diff)
                before_disk = snapshot_tree(*watched)
                for label, pair in (('direct', (parent, direct_child)), ('moved', (moved_parent, moved_child))):
                    report = baseline.archive_baseline(pair)
                    self.assertEqual(len(report['chains']), 1, label)
                    self.assertEqual((report['chains'][0]['lineage'], report['chains'][0]['runs']), ('rooted', 2))
                    serialized = json.dumps(report)
                    self.assertNotIn(PRIVATE, serialized)
                    self.assertNotIn(str(parent), serialized)

                # Retired-alias siblings group into one fragment (never promoted to rooted);
                # a sibling with a different parent digest stays a separate fragment.
                sib_chains = baseline.archive_baseline([sibling_real, sibling_alias])['chains']
                self.assertEqual([(c['lineage'], c['runs']) for c in sib_chains], [('fragment', 2)])
                diff_sib_chains = baseline.archive_baseline([sibling_real, sibling_alias, sibling_diff])['chains']
                self.assertEqual(sorted((c['lineage'], c['runs']) for c in diff_sib_chains),
                                 [('fragment', 1), ('fragment', 2)])

                # Duplicate moved parent leaves moved_child as a fragment.
                dup_parent = moved / f'dup-{stage}'
                shutil.copytree(moved_parent, dup_parent)
                try:
                    dup_chains = baseline.archive_baseline([moved_parent, dup_parent, moved_child])['chains']
                    self.assertEqual(sorted(c['lineage'] for c in dup_chains), ['fragment', 'rooted', 'rooted'])
                finally:
                    shutil.rmtree(dup_parent)

                # Archive bytes and mtimes are completely unchanged.
                self.assertEqual(before_disk, snapshot_tree(*watched))

        # Damaged parent blob breaks direct fallback recovery without rewriting or linking.
        (parent / manifest).write_text('tampered blob')
        damaged = baseline.archive_baseline([parent, direct_child])['chains']
        self.assertEqual(len(damaged), 2)
        self.assertEqual(sorted(c['lineage'] for c in damaged), ['rooted', 'unknown'])

    def test_missing_budget_evaluation_is_unknown(self):
        for i, (fields, expected) in enumerate((
                ({'over_budget': [], 'chain_depth': None, 'supplied': None}, None),
                ({'over_budget': [], 'chain_depth': 4, 'discovery_runs': 2, 'supplied': None}, None),
                ({'over_budget': [], 'chain_depth': 2, 'discovery_runs': 1, 'supplied': {}}, 0),
                ({'over_budget': ['authorized'], 'chain_depth': 4, 'discovery_runs': 2, 'supplied': {}}, 1),
                ({'over_budget': [False], 'chain_depth': 4, 'discovery_runs': 2, 'supplied': {}}, None))):
            with self.subTest(fields=fields):
                run = self.run_archive(str(i), 'respond', previous=None, allow_extra_followup=True, **fields)
                report = baseline.archive_baseline([run])
                row, = report['chains'][0]['run_observations']
                self.assertEqual(row['over_budget'], expected)
                self.assertEqual(row['override_authorized'], 1)

    def test_malformed_last_is_not_unanswered(self):
        run = self.run_archive('last', 'review', registry=[{}], tags=['fix'],
                               sides={s: {'source_sha': None} for s in ('driver', 'counterpart')})
        path = run / 'state.json'
        original = json.loads(path.read_text())
        valid = {'driver': 'retain', 'counterpart': 'retain', 'status': 'incomplete'}
        for last, expected in ((None, 'unsettled'), ({'items': {}}, 'unsettled'),
                               ({'items': {'1': valid}}, 'unsettled'),
                               ({'items': {'1': {**valid, 'status': 'bad'}}}, 'unknown'),
                               *((last, 'unknown') for last in ({}, [], '', False, 0, {'items': []},
                                                                 {'items': {'1': {}}}))):
            with self.subTest(last=last):
                path.write_text(dumps({**original, 'last': last}))
                chain, = baseline.archive_baseline([run])['chains']
                self.assertEqual(chain['unknown_root']['outcomes'], {expected: 1})

    def test_settled_withdrawals_require_a_matching_final_round(self):
        sides = {s: {'source_sha': None} for s in ('driver', 'counterpart')}
        run = self.run_archive('withdrawals', 'review', registry=[{}, {}, {}], tags=['fix'] * 3,
                               withdrawals={'2': 'fixed', '3': 'non-blocking'}, sides=sides)
        legacy = self.run_archive('legacy-withdrawal', 'review', format=5, registry=[{}], tags=['fix'],
                                  withdrawals={'1': None}, sides=sides)

        def outcomes(run):
            chain, = baseline.archive_baseline([run])['chains']
            return chain['unknown_root']['outcomes']

        self.assertEqual(outcomes(legacy), {'withdrawn': 1})
        self.assertEqual(outcomes(run), {'fix': 1, 'withdrawn': 1, 'non-blocking': 1})
        round_path = run / 'rounds/001.json'
        saved = json.loads(round_path.read_text())
        corrupted = {**saved, 'items': {**saved['items'], '2': saved['items']['1']}}
        for raw in (None, '{"proposal":', dumps(corrupted), dumps({**saved, 'additions': ['2']})):
            with self.subTest(raw=raw):
                if raw is None:
                    round_path.unlink()
                else:
                    round_path.write_text(raw)
                self.assertEqual(outcomes(run), {'unknown': 3})

        state_path = run / 'state.json'
        state = json.loads(state_path.read_text())
        del saved['proposal']['items'][1]['closure']
        state['plan_sha'] = saved['proposal_sha'] = plan_digest(
            saved['proposal'], state['registry_sha'], source_pins(state), state['scope'])
        state_path.write_text(dumps(state))
        round_path.write_text(dumps(saved))
        self.assertEqual(outcomes(run), {'unknown': 3})

    def test_pre_manifest_discovery_needs_a_completed_based_run(self):
        raw = dumps({'effective': 'delta'})
        pin = sha256_text(raw)
        for i, (fmt, fields, expected) in enumerate((
                (6, {}, 'full'),
                (6, {'status': 'failed'}, 'unknown'),
                (6, {'base_sha': None}, 'unknown'),
                (6, {'base_sha': 1}, 'unknown'),
                (6, {'discover': False}, 'candidates'),
                (6, {'artifacts': {'discovery': 'wrong-hash'}}, 'unknown'),
                (8, {}, 'unknown'),
                (RESPOND_FORMAT, {'artifacts': None}, 'unknown'),
                (RESPOND_FORMAT, {'artifacts': {'discovery': 'wrong-hash'}}, 'unknown'),
                (RESPOND_FORMAT, {'artifacts': {'discovery': pin}}, 'delta'))):
            with self.subTest(fmt=fmt, fields=fields):
                state = {'format': fmt, 'previous': None, 'discover': True, 'base_sha': 'base', **fields}
                run = self.run_archive(f'scope-{i}', 'respond', **state)
                (run / 'sources').mkdir()
                (run / PINNED['discovery']).write_text(raw)
                self.assertEqual(baseline.archive_baseline([run])['cohort']['scopes'], {expected: 1})

    def test_legacy_unfinished_runs_contribute_only_call_telemetry(self):
        old = self.run_archive('old-review', 'review', format=9, status='failed',
                               registry=[{}], tags=['fix'], base_sha='old-head',
                               sides={s: {'source_sha': None} for s in ('driver', 'counterpart')},
                               events=[{'event': 'provider-call', 'phase': 'review', 'elapsed_seconds': 2,
                                        'error': 'timeout'},
                                       {'event': 'provider-call-start', 'phase': 'review', 'invocation_id': 'a'}])
        unknown = self.run_archive('future', 'respond', format=99, status='failed')
        wrong_mode = self.run_archive('wrong', 'review', format=10, status='failed')
        missing_lock = self.run_archive('unlocked', 'review', format=7, status='open')
        (missing_lock / 'lock').unlink()
        held = self.run_archive('busy', 'respond', format=6, status='in-progress')
        with (held / 'lock').open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.cli('--baseline', '--run', old, '--run', unknown, '--run', wrong_mode,
                              '--run', missing_lock, '--run', held)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(PRIVATE, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report['coverage'], {'inputs': 5, 'duplicate_inputs': 0,
                                              'readable_runs': 1, 'unreadable_inputs': 4})
        self.assertEqual(report['chains'], [])
        row, = report['legacy_attempt_only_observations']
        self.assertEqual(row['status'], 'failed')
        self.assertEqual(row['scope'], 'unknown')
        self.assertIsNone(row['findings_observed'])
        self.assertEqual(report['cohort']['attempts']['sum_observed'], 2)
        self.assertEqual(report['cohort']['summed_call_seconds']['sum_observed'], 2)
        self.assertEqual(report['cohort']['timeouts']['sum_observed'], 1)
        self.assertEqual(report['cohort']['timeouts']['calls_unknown'], 1)
        self.assertEqual(self.cli('--run', old).returncode, 1)
        with self.assertRaisesRegex(ValueError, 'unsupported run format'):
            replay.inspect(old)

    def test_malformed_only_logs_are_not_clean_no_call_logs(self):
        damaged = self.run_archive('malformed', 'plan', events=['{truncated', '[]'])
        clean = self.run_archive('clean', 'plan', events=[{'event': 'phase-start'}])
        cohort = baseline.archive_baseline([damaged, clean])['cohort']
        self.assertEqual(cohort['telemetry'], {'malformed': 1, 'no-call-records': 1})
        self.assertEqual(cohort['attempts'], {'sum_observed': None, 'known': 0, 'partial': 0, 'unknown': 2})
        self.assertEqual(cohort['timeouts']['calls_unknown'], 0)

    def test_invalid_utf8_does_not_discard_neighboring_call_rows(self):
        run = self.run_archive('utf8', 'plan')
        path = run / 'metrics.jsonl'

        def event(**row):
            return (json.dumps(row) + '\n').encode()

        damaged = b'\xff\xfe\n'
        path.write_bytes(event(event='provider-call-start', phase='review', invocation_id='a') + damaged
                         + event(event='provider-call', phase='review', invocation_id='a',
                                 elapsed_seconds=4, error='timeout')
                         + event(event='provider-call', phase='ask', elapsed_seconds=2, error=None))
        cohort = baseline.archive_baseline([run])['cohort']
        self.assertEqual(cohort['telemetry'], {'partial': 1})
        self.assertEqual(cohort['attempts'], {'sum_observed': 2, 'known': 0, 'partial': 1, 'unknown': 0})
        self.assertEqual(cohort['attempts_observed_by_phase'], {'review': 1, 'ask': 1})
        self.assertEqual(cohort['summed_call_seconds']['sum_observed'], 6)
        self.assertEqual(cohort['timeouts']['sum_observed'], 1)
        self.assertEqual(baseline.calls(run)['malformed_lines'], 1)
        self.assertEqual(baseline.calls(run)['unfinished'], 0)
        with patch.object(baseline, 'LIMIT', path.stat().st_size - 1):
            self.assertEqual(baseline.calls(run), {'coverage': 'unavailable'})
        path.write_bytes(damaged)
        self.assertEqual(baseline.calls(run), {'coverage': 'malformed', 'malformed_lines': 1})

    def test_timeout_observation_requires_positive_evidence(self):
        for error, expected in (
                ('timeout', 1), ('/my tools/grok timed out after 1.5e+02s (CONSENSUS_TIMEOUT)', 1),
                ('grok timed out after 2s (CONSENSUS_TIMEOUT)', 1), (None, 0), ('exit -9', 0),
                ('grok: stdout: exceeded the verification capture limit', None),
                ('cannot capture grok timed out after 2s (CONSENSUS_TIMEOUT)', None),
                ('grok timed out after 1e999s (CONSENSUS_TIMEOUT)', None), (17, None)):
            with self.subTest(error=error):
                self.assertEqual(baseline.timeout_observation({'event': 'provider-call', 'error': error}), expected)
        self.assertIsNone(baseline.timeout_observation({'event': 'provider-call'}))
        self.assertIsNone(baseline.timeout_observation({'event': 'provider-call-start', 'error': None}))

    def test_partial_run_keeps_observed_timeout_without_counting_as_complete(self):
        run = self.run_archive('partial', 'review', events=[
            {'event': 'provider-call', 'phase': 'review', 'elapsed_seconds': 1, 'error': 'timeout'},
            {'event': 'provider-call-start', 'phase': 'review', 'invocation_id': 'a'},
        ])
        report = baseline.archive_baseline([run])
        for summary in (report['cohort'], report['chains'][0]):
            self.assertEqual(summary['attempts'], {'sum_observed': 2, 'known': 1, 'partial': 0, 'unknown': 0})
            self.assertEqual(summary['timeouts'], {'sum_observed': 1, 'known': 0, 'partial': 1, 'unknown': 0,
                                                   'calls_known': 1, 'calls_unknown': 1})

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
        for i, spelling in enumerate(('agent-host', 'Agent-Host', 'AGENT-HOST')):
            with self.subTest(spelling=spelling):
                prohibited = self.history(f'{spelling}/sessions-{i}', json.dumps({'text': PRIVATE}))
                alias = self.root / f'alias-{i}'
                alias.symlink_to(prohibited.parent, target_is_directory=True)
                with patch.object(Path, 'open', autospec=True) as opened, \
                        patch.object(Path, 'cwd', return_value=prohibited.parent):
                    blocked = prompt_counts.count_histories([prohibited, alias / prohibited.name, prohibited.name])
                    opened.assert_not_called()
                self.assertEqual(blocked['coverage']['unreadable_inputs'], 3)
        self.assertEqual(prompt_counts.count_histories([allowed])['counts']['ambiguous_non_shell'], 1)

    def test_live_append_to_repeated_paths_and_links_counts_first_snapshot(self):
        row = json.dumps({'text': PRIVATE}) + '\n'
        history = self.history('original', row)
        symlink = self.root / 'alias'
        symlink.symlink_to(history.parent, target_is_directory=True)
        hardlink = self.root / 'hardlink' / history.name
        hardlink.parent.mkdir()
        other = self.history('different', json.dumps({'text': 'distinct source'}) + '\n')
        read_history = prompt_counts.read_history
        real_fstat = os.fstat
        try:
            os.link(history, hardlink)
            identity_probe = nullcontext
        except (AttributeError, OSError):
            # Termux Python may not expose link(2). Give two actual opened file
            # descriptors the same identity; their contents differ.
            hardlink.write_text(json.dumps({'text': 'must not be counted'}) + '\n')
            identity = history.stat()
            alias_identity = hardlink.stat()

            def identify_alias(fd):
                actual = real_fstat(fd)
                return identity if os.path.samestat(actual, alias_identity) else actual

            def identity_probe():
                return patch.object(prompt_counts.os, 'fstat', side_effect=identify_alias)

        def append_after_snapshot(*args):
            raw = read_history(*args)
            if raw is not None:
                with history.open('a') as stream:
                    stream.write(row)
            return raw

        for alias in (history, symlink / history.name, hardlink):
            with self.subTest(alias=alias):
                history.write_text(row)
                with identity_probe(), patch.object(prompt_counts, 'read_history', side_effect=append_after_snapshot):
                    counts = prompt_counts.count_histories([history, alias, other])
                self.assertEqual(counts['coverage']['duplicate_inputs'], 1)
                self.assertEqual(counts['coverage']['readable_sources'], 2)
                self.assertEqual(counts['coverage']['counted_rows'], 2)
