"""Chain status with frozen archive fixtures and real local checkouts."""
import json
import shutil
import subprocess
import sys
import unittest

from tests.test_consensus import ConsultFixture, run_git, tree

from consensus_core import integrity
from consensus_core.config import PINNED, RESPOND_FORMAT, REVIEW_FORMAT
from consensus_core.registry import archive_snapshot, source_pins
from consensus_core.storage import dumps, sha256_text


class ChainView(ConsultFixture, unittest.TestCase):
    def archived(self, name, blockers=(), *, parent=None, disputed=False, based=True, legacy=False,
                 override=False, discovery=None, mode=None, base_ref='HEAD'):
        run = self.home / name
        run.mkdir()
        (run / 'lock').touch()
        (run / 'rounds').mkdir()
        mode = mode or ('respond' if parent else 'review')
        repo = str(self.repo)
        head = integrity.head(repo)
        state = {'mode': mode, 'format': 5 if legacy else RESPOND_FORMAT if mode == 'respond' else REVIEW_FORMAT,
                 'repo': repo, 'base': base_ref if based else None,
                 'base_sha': integrity.head(repo, base_ref) if based else None,
                 'head': head, 'branch': integrity.current_branch(repo), 'dirty': integrity.dirty(repo),
                 'status': 'no-consensus' if disputed else 'agreed', 'driver': 'claude', 'with': 'codex',
                 'verify': False, 'rounds': 1, 'revision': 1, 'allow_extra_followup': override,
                 'over_budget': ['run exceeds chain depth'] if override else [],
                 'sides': {side: {'source_sha': None, 'phase': 'inventory-complete'}
                           for side in ('driver', 'counterpart')}}
        state['scope'] = integrity.scope_digest(state)
        if legacy:
            del state['branch']

        def artifact(key, path, text):
            target = run / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text)
            state['artifacts'][key] = sha256_text(text.decode())

        if mode == 'respond':
            state.update(previous=str(parent) if parent else None, discover=bool(discovery), artifacts={},
                         supplied=None, assessment=None, initial=None)
            bundle = {'sources': [], 'responses': []}
            if parent:
                with archive_snapshot(parent) as (saved, files):
                    digest = integrity.entry(json.dumps(saved, sort_keys=True))
                    snapshot_path = 'sources/parent-snapshot.json'
                    artifact(snapshot_path, snapshot_path, dumps(saved).encode())
                    bundle['sources'].append({'id': 'parent', 'path': snapshot_path})
                    bundle['parent'] = {'path': str(parent), 'digest': digest}
                    for path, digest in saved['files'].items():
                        dest = f'sources/parent-files/{digest}.txt'
                        artifact(dest, dest, files[path])
            artifact('bundle', PINNED['bundle'], dumps(bundle).encode())
            if discovery:
                state['discovery_scope'] = 'auto' if discovery == 'delta' else 'full'
                target = f'{head}...{head}'
                manifest = {'policy': 1, 'requested': state['discovery_scope'], 'effective': discovery,
                            'start': head, 'end': head, 'base': state['base'], 'base_sha': head,
                            'merge_base': head, 'parent_snapshot': '', 'parent_run': str(parent or ''),
                            'parent_head': head, 'reason': 'fixture', 'delta_stat': '', 'full_stat': '',
                            'chain': [{'run': str(parent or run), 'range': target, 'scope': 'full'}]}
                if discovery == 'delta':
                    manifest['chain'].append({'run': str(run), 'range': target, 'scope': 'delta'})
                artifact('discovery', PINNED['discovery'], dumps(manifest).encode())

        roster, items, decisions = [], [], {}
        for n, (root, tag) in enumerate(blockers, 1):
            key = str(n)
            roster.append({'id': key, 'root_id': root, 'claim': f'claim {n}', 'path': 'tracked.txt', 'line': '1'})
            items.append({'id': key, 'disposition': 'retain', 'thread': {'tag': tag}})
            decisions[key] = {'status': 'disputed' if disputed else 'agreed', 'driver': 'retain',
                              'counterpart': 'withdraw' if disputed else 'retain'}
        registry = dumps(roster)
        (run / 'candidates.json').write_text(registry)
        state['registry_sha'] = sha256_text(registry)
        state['last'] = {'items': decisions}
        proposal = {'items': items}
        pins = source_pins(state)
        state['plan_sha'] = integrity.plan_digest(proposal, state['registry_sha'], pins, state['scope'])
        (run / 'proposal.r1.json').write_text(dumps(proposal))
        (run / 'rounds/001.json').write_text(dumps({
            'proposal': proposal, 'revision': 1, 'items': decisions, 'additions': [], 'sources': pins,
            'scope': state['scope'], 'registry_sha': state['registry_sha'], 'proposal_sha': state['plan_sha']}))
        (run / 'state.json').write_text(dumps(state))
        return run

    def chain(self, run, *, cwd=None, status=0):
        result = subprocess.run([sys.executable, '-I', '-B', str(self.entry), 'status', str(run), '--chain'],
                                cwd=cwd or self.repo, env=self.env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result.stdout if status == 0 else result.stderr

    def test_selected_fork_and_blocker_delta_are_pinned_even_without_parent_archive(self):
        root = self.archived('original', [('root-a', 'fix'), ('root-b', 'discuss')])
        child = self.archived('child', [('root-c', 'fix'), ('root-a', 'discuss')], parent=root, discovery='delta')
        sibling = self.archived('other-fork', [('root-sibling', 'fix')], parent=root)
        (root / 'metrics.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in [
            {'event': 'provider-call-start', 'phase': 'review', 'invocation_id': 'a', 'prompt_bytes': 3},
            {'event': 'provider-call', 'phase': 'review', 'invocation_id': 'a', 'prompt_bytes': 3,
             'output_bytes': 1, 'elapsed_seconds': 2.5},
            {'event': 'runtime-check', 'phase': 'review', 'elapsed_seconds': 99},
        ]))
        before = {path: tree(path) for path in (root, child, sibling, self.repo)}
        out = self.chain(child)
        self.assertIn('Provider calls: 1 observed; summed call time: 2.5s', out)
        self.assertIn('scope: delta', out)
        self.assertIn('Chain: run 2/3, discovery 2/2', out)
        self.assertIn('ID 1 (root-a, fix) -> ID 2 (root-a, discuss)', out)
        self.assertIn('no longer blocking: ID 2 (root-b, discuss)', out)
        self.assertIn('added ID 1 (root-c, fix)', out)
        self.assertIn('candidate-only follow-up', out)
        self.assertNotIn(str(sibling), out)
        self.assertIn('root-sibling', self.chain(sibling))
        self.assertEqual(before, {path: tree(path) for path in before})
        self.assertEqual(self.calls('codex'), [])

        moved = root.rename(self.home / 'moved-original')
        out = self.chain(child)
        self.assertIn('ID 1 (root-a, fix) -> ID 2 (root-a, discuss)', out)
        self.assertNotIn('2.5s', out)
        self.assertEqual(before[root], tree(moved))
        self.assertFalse(root.exists())
        (child / 'sources/parent-snapshot.json').unlink()
        self.assertIn('chain unknown:', self.chain(child, status=1))
        self.assertFalse((child / 'sources/parent-snapshot.json').exists())

    def test_dirty_and_staged_changes_at_same_head_do_not_transfer_verdict(self):
        tracked = self.repo / 'tracked.txt'
        tracked.write_text('reviewed dirty change\n')
        ready = self.archived('dirty-ready')
        out = self.chain(ready)
        self.assertIn('Snapshot: current', out)
        self.assertIn('READY TO MERGE — COMMIT AND PUSH REVIEWED CHANGES', out)
        self.assertIn('Owner decision: Commit and push', out)

        tracked.write_text('different change, same HEAD\n')
        other = self.archived('second-dirty')
        self.assertIn('Snapshot: historical (index or working-tree snapshot changed)', self.chain(ready))
        self.assertIn('Snapshot: current', self.chain(other))
        tracked.write_text('reviewed dirty change\n')
        run_git(self.repo, 'add', 'tracked.txt')
        staged = self.chain(ready)
        self.assertIn('Snapshot: historical (index or working-tree snapshot changed)', staged)
        self.assertIn('Owner decision: The selected verdict is not current', staged)
        run_git(self.repo, 'commit', '-qm', 'Commit the exact reviewed content')
        committed = self.chain(ready)
        self.assertIn('Snapshot: historical (HEAD changed)', committed)
        self.assertNotIn('Owner decision: Commit and push', committed)

    def test_base_ref_and_branch_identity_must_both_match(self):
        run_git(self.repo, 'branch', 'review-base')
        (self.repo / 'tracked.txt').write_text('branch change\n')
        run_git(self.repo, 'add', 'tracked.txt')
        run_git(self.repo, 'commit', '-qm', 'Branch change')
        report = self.archived('pinned-base', base_ref='review-base')
        self.assertIn('Snapshot: current', self.chain(report, cwd=self.home))
        run_git(self.repo, 'branch', '-f', 'review-base', 'HEAD')
        self.assertIn('Snapshot: historical (base ref moved)', self.chain(report))
        run_git(self.repo, 'branch', '-D', 'review-base')
        self.assertIn('Snapshot: unknown (snapshot pins or refs unavailable)', self.chain(report))
        run_git(self.repo, 'checkout', '-b', 'different-branch')
        self.assertIn('Snapshot: historical (branch changed)', self.chain(report))

    def test_unavailable_checkout_legacy_and_damaged_pins_are_not_current(self):
        clean = self.archived('clean-ready')
        self.assertIn('Owner decision: Merge.', self.chain(clean))
        old = self.archived('legacy', [('old-root', 'fix')], legacy=True)
        self.assertIn('Snapshot: unknown (snapshot pins or refs unavailable)', self.chain(old))
        self.assertIn('UNKNOWN — LEGACY MERGE POLICY', self.chain(old))
        self.assertNotIn('Owner decision: Merge.', self.chain(old))

        shutil.rmtree(self.repo)
        self.repo.mkdir()
        out = self.chain(clean)
        self.assertIn('Snapshot: unknown (recorded checkout or snapshot unreadable)', out)
        self.assertIn('Archived verdict: READY TO MERGE', out)
        self.assertIn('The selected verdict is not current', out)
        (clean / 'proposal.r1.json').write_text('{"items":[{"id":"99"}]}')
        before = tree(clean)
        self.assertIn('chain unknown:', self.chain(clean, status=1))
        self.assertEqual(before, tree(clean))
        (clean / 'lock').unlink()
        self.assertIn('requires an existing lock', self.chain(clean, status=1))
        self.assertFalse((clean / 'lock').exists())

    def test_scoped_unresolved_and_chain_limit_leave_different_owner_decisions(self):
        root = self.archived('root', [('root-a', 'fix')])
        scoped = self.archived('scoped', parent=root)
        self.assertIn('Archived verdict: CHECKED SCOPE CLEAR', self.chain(scoped))
        self.assertNotIn('Owner decision: Merge.', self.chain(scoped))
        pending = self.archived('unresolved', [('root-a', 'fix')], parent=root, disputed=True)
        out = self.chain(pending)
        self.assertIn('UNRESOLVED — USER DECIDES', out)
        self.assertIn('Unresolved: ID 1 (root-a)', out)
        self.assertIn('Blocker changes: unknown', out)
        second = self.archived('second', [('root-a', 'fix')], parent=root)
        limit = self.archived('at-limit', [('root-a', 'fix')], parent=second)
        self.assertIn('CHAIN LIMIT — USER DECIDES', self.chain(limit))
        extra = self.archived('explicit-extra', [('root-a', 'fix')], parent=limit, override=True)
        out = self.chain(extra)
        self.assertIn('Chain: run 4/3, discovery 1/2', out)
        self.assertIn('Override authorization: recorded', out)
        self.assertIn('needs the user\'s --allow-extra-followup', out)
