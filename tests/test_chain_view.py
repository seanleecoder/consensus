"""Chain status with frozen archive fixtures and real local checkouts."""
import json
import shutil
import subprocess
import sys
import unittest
import unittest.mock

from tests.test_consensus import ConsultFixture, run_git, tree

from consensus_core import chain_view, discovery, integrity
from consensus_core.config import PINNED, RESPOND_FORMAT, REVIEW_FORMAT
from consensus_core.errors import Failed
from consensus_core.registry import archive_snapshot, in_scope, load_parent, source_pins
from consensus_core.storage import dumps, locked, sha256_text


class ChainView(ConsultFixture, unittest.TestCase):
    def archived(self, name, blockers=(), *, parent=None, disputed=False, based=True,
                 override=False, discovery=None, mode=None, base_ref='HEAD', inherited=False,
                 versioned=False, prompted=False):
        run = self.home / name
        run.mkdir()
        (run / 'lock').touch()
        (run / 'rounds').mkdir()
        mode = mode or ('respond' if parent else 'review')
        repo = str(self.repo)
        head = integrity.head(repo)
        state = {'mode': mode, 'format': RESPOND_FORMAT if mode == 'respond' else REVIEW_FORMAT,
                 'repo': repo, 'base': base_ref if based else None,
                 'base_sha': integrity.head(repo, base_ref) if based else None,
                 'head': head, 'branch': integrity.current_branch(repo), 'dirty': integrity.dirty(repo),
                 'status': 'no-consensus' if disputed else 'agreed', 'driver': 'claude', 'with': 'codex',
                 'verify': False, 'rounds': 1, 'revision': 1, 'allow_extra_followup': override,
                 'over_budget': ['run exceeds chain depth'] if override else [],
                 'sides': {side: {'source_sha': None, 'phase': 'inventory-complete'}
                           for side in ('driver', 'counterpart')}}
        if prompted:
            state['sides']['counterpart'].update(review_kind='prompted', coverage_limits=[])
        if versioned == 2:
            state['scope_version'] = 2
            state['scope'] = integrity.scope_digest(state)
        elif versioned:
            if not parent:
                state['chain_depth'] = 1
            state['scope'] = None
            with unittest.mock.patch('consensus_core.discovery.require_changes'):  # Archives can have an empty range.
                in_scope(state)
        else:
            state['scope'] = integrity.scope_digest(state)

        def artifact(key, path, text):
            target = run / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text)
            state['artifacts'][key] = sha256_text(text.decode())

        if mode == 'respond':
            state.update(previous=str(parent) if parent else None, discover=bool(discovery), artifacts={},
                         supplied=None, assessment=None, initial=None, branch_discovery=inherited)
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
            artifact('history', PINNED['history'], dumps({'items': []}).encode())
            if discovery:
                state['discovery_scope'] = 'auto' if discovery == 'delta' else 'full'
                base = state['base_sha']
                start = head if discovery == 'delta' else base
                target = f'{start}...{head}'
                merge_base = integrity.git(repo, 'merge-base', base, head).decode().strip()
                manifest = {'policy': 1, 'requested': state['discovery_scope'], 'effective': discovery,
                            'start': start, 'end': head, 'base': state['base'], 'base_sha': base,
                            'merge_base': merge_base, 'parent_snapshot': '', 'parent_run': str(parent or ''),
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
        before = {path: tree(path) for path in (run, self.repo)}
        result = subprocess.run([sys.executable, '-I', '-B', str(self.entry), 'status', str(run), '--chain'],
                                cwd=cwd or self.repo, env=self.env, text=True, capture_output=True, timeout=30)
        self.assertEqual(before, {path: tree(path) for path in before})
        self.assertEqual(self.calls('codex'), [])
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result.stdout if status == 0 else result.stderr

    def test_selected_fork_and_blocker_delta_are_pinned_even_without_parent_archive(self):
        root = self.archived('original', [('root-a', 'fix'), ('root-b', 'discuss')], versioned=True)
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

    def test_inherited_discovery_base_must_still_match(self):
        older_base = integrity.head(self.repo)
        run_git(self.repo, 'commit', '--allow-empty', '-qm', 'Discovery base')
        run_git(self.repo, 'branch', 'review-base')
        run_git(self.repo, 'commit', '--allow-empty', '-qm', 'Reviewed change')
        root = self.archived('discovery', [('root-a', 'fix')], base_ref='review-base', versioned=True)
        run_git(self.repo, 'commit', '--allow-empty', '-qm', 'Follow-up change')
        parent = load_parent(root, self.repo)
        self.assertTrue(discovery.inherited_branch_discovery(
            self.repo, parent['discovery_anchor'], integrity.head(self.repo), None, parent['discovery_pins']))
        child = self.archived('child', parent=root, based=False, inherited=True)
        self.assertIn('Owner decision: Merge.', self.chain(child))

        run_git(self.repo, 'branch', '-f', 'review-base', older_base)
        out = self.chain(child)
        self.assertIn('Snapshot: historical (inherited discovery base ref moved)', out)
        self.assertIn('Inherited discovery base: review-base', out)
        self.assertIn('Archived verdict: READY TO MERGE', out)
        self.assertNotIn('Owner decision: Merge.', out)
        run_git(self.repo, 'branch', '-D', 'review-base')
        out = self.chain(child)
        self.assertIn('Snapshot: unknown (inherited discovery base ref unavailable)', out)
        self.assertIn('Archived verdict: READY TO MERGE', out)
        self.assertNotIn('Owner decision: Merge.', out)

        scoped = self.archived('scoped', parent=root, based=False)
        self.assertIn('Snapshot: current', self.chain(scoped))
        self.assertNotIn('Owner decision: Merge.', self.chain(scoped))
        explicit = self.archived('explicit', parent=root, inherited=True, base_ref=parent['discovery_anchor']['base_sha'])
        self.assertIn('Owner decision: Merge.', self.chain(explicit))
        working = self.archived('working-tree-only', based=False)
        unanchored = self.archived('unanchored', parent=working, based=False, inherited=True)
        self.assertIn('Snapshot: unknown (inherited discovery base ref unavailable)', self.chain(unanchored))

    def test_inherited_base_relative_to_the_reviewed_checkout(self):
        run_git(self.repo, 'checkout', '-qb', 'topic')
        run_git(self.repo, 'commit', '--allow-empty', '-qm', 'Reviewed change')
        run_git(self.repo, 'branch', 'HEAD-base')
        run_git(self.repo, 'branch', '--set-upstream-to=HEAD-base')
        refs = ('HEAD', '@', 'HEAD~1', '@^', 'topic~1', 'refs/heads/topic', 'HEAD@{0}', 'HEAD-base', '@{u}')
        roots = {ref: self.archived(f'root-{i}', base_ref=ref, versioned=True) for i, ref in enumerate(refs)}
        run_git(self.repo, 'commit', '--allow-empty', '-qm', 'Follow-up')
        for i, (ref, root) in enumerate(roots.items()):
            with self.subTest(ref=ref):
                parent = load_parent(root, self.repo)
                self.assertTrue(discovery.inherited_branch_discovery(
                    self.repo, parent['discovery_anchor'], integrity.head(self.repo), None, parent['discovery_pins']))
                child = self.archived(f'child-{i}', parent=root, based=False, inherited=True)
                out = self.chain(child)
                self.assertIn(f'Inherited discovery base: {ref} ({parent["discovery_anchor"]["base_sha"]})', out)
                self.assertIn('Snapshot: current', out)
                self.assertIn('Owner decision: Merge.', out)
                if ref == '@{u}':
                    run_git(self.repo, 'branch', '-f', 'HEAD-base', 'HEAD~2')
                    self.assertIn('Snapshot: historical (inherited discovery base ref moved)', self.chain(child))

        run_git(self.repo, 'tag', 'topic', 'HEAD~1')
        ambiguous = self.archived('ambiguous', parent=roots['topic~1'], based=False, inherited=True)
        self.assertIn('Snapshot: unknown (inherited discovery base ref unavailable)', self.chain(ambiguous))
        run_git(self.repo, 'tag', '-d', 'topic')

        # Neither a lookalike nor the old branch after switching advances with this checkout.
        run_git(self.repo, 'checkout', '-qb', 'other')
        for name, ref in [('HEAD-base', 'HEAD-base'), ('topic', 'refs/heads/topic')]:
            with self.subTest(independent=name):
                run_git(self.repo, 'branch', '-f', name, 'HEAD~1')
                child = self.archived(f'other-{name}', parent=roots[ref], based=False, inherited=True)
                self.assertIn('Owner decision: Merge.', self.chain(child))
                run_git(self.repo, 'branch', '-f', name, 'HEAD~2')
                out = self.chain(child)
                self.assertIn('Snapshot: historical (inherited discovery base ref moved)', out)
                self.assertIn('Owner decision: The selected verdict is not current', out)

    def test_discovery_tracking_refs_after_branch_switch(self):
        def git(*args):
            run_git(self.repo, *args)

        git('remote', 'add', 'tracking', '.')
        git('config', 'push.default', 'current')
        git('commit', '--allow-empty', '-qm', 'base')
        base = integrity.head(self.repo)

        def checkout(name):
            git('checkout', '-qb', name)
            git('update-ref', 'refs/remotes/tracking/' + name, base)
            git('branch', '--set-upstream-to=tracking/' + name)
            git('commit', '--allow-empty', '-qm', name)

        checkout('topic')
        refs = ('@{u}', 'HEAD@{upstream}', '@{push}', '@{u}~1', '@@{u}')
        roots = [self.archived(f'root-{i}', base_ref=ref, versioned=True) for i, ref in enumerate(refs)]
        same = self.archived('same', parent=roots[0], based=False, inherited=True)
        self.assertIn('Owner decision: Merge.', self.chain(same))
        checkout('other')
        for i, root in enumerate(roots):
            with self.subTest(ref=refs[i]):
                parent = load_parent(root, self.repo)
                self.assertTrue(discovery.inherited_branch_discovery(
                    self.repo, parent['discovery_anchor'], integrity.head(self.repo), None, parent['discovery_pins']))
                child = self.archived(f'child-{i}', parent=root, based=False, inherited=True)
                self.assertIn('Owner decision: Merge.', self.chain(child))
                git('update-ref', 'refs/remotes/tracking/topic', 'HEAD')
                self.assertIn('Snapshot: historical (inherited discovery base ref moved)', self.chain(child))
                git('update-ref', 'refs/remotes/tracking/topic', base)
                git('update-ref', 'refs/remotes/tracking/other', 'HEAD')
                self.assertIn('Owner decision: Merge.', self.chain(child))
                git('update-ref', 'refs/remotes/tracking/other', base)
        git('branch', '-D', 'topic')
        self.assertIn('Snapshot: unknown (inherited discovery base ref unavailable)', self.chain(child))

    def test_replacement_refs_with_git_tracing(self):
        base = integrity.head(self.repo)
        run_git(self.repo, 'commit', '--allow-empty', '-qm', 'tip')
        run_git(self.repo, 'replace', 'HEAD', base)
        self.assertEqual(integrity.git(self.repo, 'config', '--get', 'core.useReplaceRefs', quiet=True), b'')
        clean = self.state(self.archived('clean', versioned=True))
        self.assertNotEqual(clean['replacement_digest'], integrity.NO_REPLACEMENTS)
        trace = {'GIT_TRACE': '1', 'GIT_TRACE2': '1'}
        with unittest.mock.patch.dict('os.environ', trace), unittest.mock.patch.dict(self.env, trace):
            run = self.archived('traced', versioned=True)
            traced = self.state(run)
            for key in ('scope', 'replacement_digest'):
                self.assertEqual(traced[key], clean[key])
            out = self.chain(run)
            self.assertIn('Snapshot: current', out)
            self.assertIn('Owner decision: Merge.', out)

            broken = self.repo / '.git/refs/replace' / ('1' * len(base))
            self.assertFalse(broken.exists())
            broken.write_text('broken\n')
            probe = subprocess.run(['git', 'for-each-ref', 'refs/replace/'], cwd=self.repo,
                                   capture_output=True, check=True)
            self.assertIn(b'ignoring broken ref', probe.stderr)
            with self.assertRaisesRegex(Failed, 'ignoring broken ref'):
                integrity.replacement_refs(self.repo)

    def test_replacement_pins(self):
        def git(*args):
            run_git(self.repo, *args)

        def diff():
            return integrity.git(self.repo, 'diff', '--name-only', 'base...HEAD')

        base = integrity.head(self.repo)
        git('branch', 'base')
        (self.repo / 'new.txt').write_text('change')
        git('add', 'new.txt')
        git('commit', '-qm', 'add file')
        tip = integrity.head(self.repo)
        alt = subprocess.check_output(['git', '-C', str(self.repo), '-c', 'user.name=t', '-c', 'user.email=t@t',
                                       'commit-tree', 'HEAD^{tree}', '-m', 'alternate']).decode().strip()
        clean = self.archived('clean', base_ref='base', versioned=True)
        older = [self.archived(f'old-{v}', base_ref='base', versioned=v) for v in (False, 2)]
        git('replace', base, alt)
        self.assertEqual(diff(), b'')
        root = self.archived('root', base_ref='base', versioned=True)
        child = self.archived('child', parent=root, based=False, inherited=True, versioned=True)
        parent = load_parent(root, self.repo)
        state = json.loads((clean / 'state.json').read_text())
        state.update(discovery_scope='auto', mode='respond', discover=True)
        self.assertIn('replacement refs changed', discovery.ineligible(state, parent))
        with self.assertRaisesRegex(Failed, 'reviewed code changed'):
            in_scope(state)
        git('pack-refs', '--all')
        self.assertIn('Owner decision: Merge.', self.chain(child))
        git('replace', '-d', base)
        self.assertEqual(diff(), b'new.txt\n')
        self.assertEqual(integrity.head(self.repo), tip)
        self.assertEqual(integrity.head(self.repo, 'base'), base)
        self.assertEqual(discovery.merge_bases(self.repo, base, tip), [base])
        out = self.chain(child)
        self.assertEqual(out.count('Snapshot: historical'), 2)
        self.assertNotIn('Owner decision: Merge.', out)
        self.assertFalse(discovery.inherited_branch_discovery(
            self.repo, parent['discovery_anchor'], tip, None, parent['discovery_pins']))
        for based in (True, False):
            later = self.archived(f'later-{based}', parent=root, based=based, base_ref='base',
                                  inherited=True, versioned=True)
            self.assertNotIn('Owner decision: Merge.', self.chain(later))
        for run in older:
            self.assertIn('Owner decision: Merge.', self.chain(run))
        git('replace', base, alt)
        self.assertIn('Snapshot: historical', self.chain(clean))
        for run in older:
            self.assertIn('Snapshot: unknown', self.chain(run))
        git('config', 'core.useReplaceRefs', 'false')
        self.assertIn('Snapshot: historical', self.chain(root))
        git('config', '--unset', 'core.useReplaceRefs')
        other = subprocess.check_output(['git', '-C', str(self.repo), '-c', 'user.name=t', '-c', 'user.email=t@t',
                                         'commit-tree', 'HEAD^{tree}', '-m', 'retarget']).decode().strip()
        git('replace', '-f', base, other)
        self.assertIn('Snapshot: historical', self.chain(root))
        for key in ('GIT_NO_REPLACE_OBJECTS', 'GIT_REPLACE_REF_BASE'):
            with unittest.mock.patch.dict(self.env, {key: '1'}):
                self.assertIn('Snapshot: unknown', self.chain(root))

    def test_deepening_history_changes_the_reviewed_merge_base(self):
        root = integrity.head(self.repo)
        run_git(self.repo, 'checkout', '-qb', 'review-base')
        (self.repo / 'guard').write_text('guard')
        run_git(self.repo, 'add', 'guard')
        run_git(self.repo, 'commit', '-qm', 'X')
        fork = integrity.head(self.repo)
        run_git(self.repo, 'commit', '--allow-empty', '-qm', 'C')
        base = integrity.head(self.repo)
        run_git(self.repo, 'checkout', '-qb', 'side', root)
        run_git(self.repo, 'commit', '--allow-empty', '-qm', 'S')
        run_git(self.repo, 'checkout', '-qb', 'topic', fork)
        run_git(self.repo, 'rm', '-q', 'guard')
        run_git(self.repo, 'commit', '-qm', 'F0')
        boundary = integrity.head(self.repo)
        run_git(self.repo, 'commit', '--allow-empty', '-qm', 'F1')
        run_git(self.repo, 'merge', '-qm', 'H', 'side')
        tip = integrity.head(self.repo)
        shallow = self.repo / '.git/shallow'
        self.assertFalse(shallow.exists())
        shallow.write_text(boundary + '\n')
        self.assertEqual(discovery.merge_bases(self.repo, base, tip), [root])

        direct = self.archived('direct', mode='respond', discovery='full', base_ref='review-base')
        child = self.archived('child', parent=direct, based=False, inherited=True)
        explicit = self.archived('explicit', parent=direct, base_ref='review-base', inherited=True)
        review = self.archived('review', base_ref='review-base', versioned=True)
        prompted = self.archived('prompted', mode='respond', discovery='full', base_ref='review-base',
                                 prompted=True)
        self.assertEqual(json.loads((review / 'state.json').read_text())['root_merge_base'], root)
        self.assertFalse(discovery.native_discovery(json.loads((prompted / 'state.json').read_text())))
        runs = (direct, child, explicit, review, prompted)
        for run in runs:
            out = self.chain(run)
            self.assertIn('Snapshot: current', out)
            self.assertIn('Owner decision: Merge.', out)

        shallow.unlink()
        self.assertEqual(integrity.head(self.repo), tip)
        self.assertEqual(integrity.head(self.repo, 'review-base'), base)
        self.assertEqual(discovery.merge_bases(self.repo, base, tip), [fork])
        for run in runs:
            with self.subTest(run=run.name):
                state = json.loads((run / 'state.json').read_text())
                self.assertEqual(integrity.scope_digest(state), state['scope'])
                out = self.chain(run)
                self.assertEqual(out.count('Snapshot: historical (reviewed range merge base changed)'),
                                 2 if run in (child, explicit) else 1)
                self.assertIn('Owner decision: The selected verdict is not current', out)

        run_git(self.repo, 'commit', '--allow-empty', '-qm', 'linear fix')
        parent = load_parent(review, self.repo)
        followup = dict(parent['saved']['state'], mode='respond', discover=True,
                        head=integrity.head(self.repo), discovery_scope='auto')
        reason = "the earlier discovery's recorded merge base is unavailable or changed"
        self.assertEqual(discovery.ineligible(followup, parent), reason)

        delta = self.archived('delta', parent=review, discovery='delta', base_ref='review-base')
        inherited = self.archived('inherited', parent=delta, based=False, inherited=True)
        for run in (delta, inherited):
            out = self.chain(run)
            self.assertIn('Snapshot: historical (inherited discovery merge base changed)', out)
            self.assertNotIn('Snapshot: current', out)
            self.assertNotIn('Owner decision: Merge.', out)
            loaded = load_parent(run, self.repo)
            self.assertEqual(loaded['discovery_pins'], [root, fork])
        self.assertEqual(discovery.ineligible(followup, load_parent(delta, self.repo)), reason)
        fresh = self.archived('fresh', parent=delta, discovery='full', base_ref='review-base')
        self.assertEqual(load_parent(fresh, self.repo)['discovery_pins'], [fork])
        self.assertIn('Snapshot: current', self.chain(fresh))

    def test_archive_readers_share_the_lock_but_exclude_writers(self):
        run = self.archived('shared')
        before = tree(run)
        with archive_snapshot(run):
            self.assertIn('Snapshot: current', self.chain(run))
            with self.assertRaisesRegex(Failed, 'another consult.py is running'):
                with locked(run, create=False):
                    self.fail('writer acquired a shared archive')
        with locked(run):
            self.assertIn('chain unknown: another consult.py is running', self.chain(run, status=1))
        self.assertEqual(before, tree(run))

    def test_range_must_still_have_a_local_merge_base(self):
        fork = integrity.head(self.repo)
        run_git(self.repo, 'checkout', '-qb', 'review-base')
        run_git(self.repo, 'commit', '--allow-empty', '-qm', 'Upstream')
        base = integrity.head(self.repo)
        run_git(self.repo, 'checkout', '-qb', 'topic', fork)
        run_git(self.repo, 'commit', '--allow-empty', '-qm', 'Reviewed change')
        root = self.archived('root', base_ref='review-base', versioned=True)
        run_git(self.repo, 'commit', '--allow-empty', '-qm', 'Follow-up')
        tip = integrity.head(self.repo)
        parent = load_parent(root, self.repo)
        self.assertTrue(discovery.inherited_branch_discovery(
            self.repo, parent['discovery_anchor'], tip, None, parent['discovery_pins']))
        child = self.archived('child', parent=root, based=False, inherited=True)
        direct = self.archived('direct', base_ref='review-base')
        shallow = self.repo / '.git/shallow'
        self.assertFalse(shallow.exists())
        for boundary, expected in [(fork, [fork]), (tip, [])]:
            shallow.write_text(boundary + '\n')
            self.assertEqual(integrity.head(self.repo), tip)
            self.assertEqual(integrity.head(self.repo, 'review-base'), base)
            self.assertEqual(discovery.merge_bases(self.repo, base, tip), expected)
            for run in (direct, child):
                with self.subTest(run=run.name, boundary=boundary):
                    state = json.loads((run / 'state.json').read_text())
                    self.assertEqual(integrity.scope_digest(state), state['scope'])
                    out = self.chain(run).split(json.dumps(str(run), ensure_ascii=False))[1]
                    self.assertIn('Archived verdict: READY TO MERGE', out)
                    if expected:
                        self.assertIn('Snapshot: current', out)
                        self.assertIn('Owner decision: Merge.', out)
                    else:
                        self.assertIn('Snapshot: unknown (reviewed range merge base unavailable)', out)
                        self.assertIn('Owner decision: The selected verdict is not current', out)

    def test_unborn_snapshot_requires_an_absent_ref_and_explicit_null_head(self):
        self.repo = self.home / 'unborn'
        self.repo.mkdir()
        run_git(self.repo, 'init', '-q', '-b', 'topic')
        path = self.repo / 'first.txt'
        path.write_text('reviewed\n')
        run_git(self.repo, 'add', 'first.txt')
        run = self.archived('before-first-commit', based=False, versioned=True)
        out = self.chain(run)
        self.assertIn('Snapshot: current', out)
        self.assertIn('HEAD: unborn', out)
        self.assertIn('Archived verdict: CHECKED SCOPE CLEAR', out)
        self.assertIn('Owner decision: The checked scope has no open blockers', out)

        for key in ('head', 'branch', 'base_sha'):
            with self.subTest(missing=key):
                state = json.loads((run / 'state.json').read_text())
                del state[key]
                self.assertEqual(chain_view.checkout_match(state)[0], 'unknown')
        path.write_text('edited\n')
        self.assertIn('Snapshot: historical (index or working-tree snapshot changed)', self.chain(run))
        path.write_text('reviewed\n')
        run_git(self.repo, 'symbolic-ref', 'HEAD', 'refs/heads/other')
        self.assertIn('Snapshot: historical (branch changed)', self.chain(run))
        run_git(self.repo, 'symbolic-ref', 'HEAD', 'refs/heads/topic')
        self.assertIn('Snapshot: current', self.chain(run))

        # A ref naming an unavailable object also fails HEAD^{commit}.
        ref = self.repo / '.git/refs/heads/topic'
        missing = '1' * len(integrity.git(self.repo, 'hash-object', 'first.txt').strip())
        with ref.open('x') as stream:
            stream.write(missing + '\n')
        self.assertIsNone(integrity.head(self.repo))
        self.assertIn('Snapshot: unknown', self.chain(run))
        self.assertEqual(ref.read_text(), missing + '\n')
        ref.unlink()
        run_git(self.repo, 'commit', '-qm', 'First commit')
        out = self.chain(run)
        self.assertIn('Snapshot: historical (HEAD changed)', out)
        self.assertIn('Owner decision: The selected verdict is not current', out)

    def test_intent_to_add_invalidates_versioned_scopes_and_makes_legacy_ambiguous(self):
        path = 'empty\tfile.txt'
        (self.repo / path).touch()
        run_git(self.repo, 'add', '--', path)
        staged = integrity.git(self.repo, 'ls-files', '-z', '--stage')
        full = self.archived('full-add', versioned=True)
        legacy_full = self.archived('legacy-full-add')
        self.assertIn('Owner decision: Commit and push', self.chain(full))
        legacy_unknown = 'Snapshot: unknown (legacy index pin cannot verify intent-to-add)'
        for committed in (False, True):
            with self.subTest(committed=committed):
                if committed:
                    run_git(self.repo, 'add', '--', path)
                    run_git(self.repo, 'commit', '-qm', 'Commit the empty file')
                    full = self.archived('clean', versioned=True)
                    legacy_full = self.archived('legacy-clean')
                    self.assertIn('Owner decision: Merge.', self.chain(full))
                run_git(self.repo, 'rm', '--cached', '--', path)
                run_git(self.repo, 'add', '-N', '--', path)
                self.assertEqual(staged, integrity.git(self.repo, 'ls-files', '-z', '--stage'))
                out = self.chain(full)
                self.assertIn('Snapshot: historical (index or working-tree snapshot changed)', out)
                self.assertIn('Owner decision: The selected verdict is not current', out)
                self.assertIn(legacy_unknown, self.chain(legacy_full))
                state = json.loads((full / 'state.json').read_text())
                with self.assertRaisesRegex(Failed, 'the reviewed code changed'):
                    in_scope(state)

                ita = self.archived(f'ita-{committed}', mode='respond', versioned=True)
                legacy_ita = self.archived(f'legacy-ita-{committed}')
                self.assertIn('Snapshot: current', self.chain(ita))
                run_git(self.repo, 'add', '--', path)
                self.assertIn('Snapshot: historical', self.chain(ita))
                self.assertIn(legacy_unknown, self.chain(legacy_ita))
                self.assertIn('Snapshot: current', self.chain(full))
                in_scope(state)  # The exact staged state was restored.

    def test_renamed_checkout_keeps_pinned_history_after_alias_is_removed(self):
        root = self.archived('original', [('root-a', 'fix')])
        old = self.repo
        self.repo = old.rename(self.home / 'renamed')
        old.symlink_to(self.repo)
        self.assertEqual(load_parent(root, self.repo)['saved']['state']['repo'], str(old))
        child = self.archived('child', parent=root)
        for exists in (True, False):
            with self.subTest(alias=exists):
                if not exists:
                    old.unlink()
                out = self.chain(child)
                self.assertIn(f'Checkout: "{old}"', out)
                self.assertIn(f'Checkout: "{self.repo}"', out)
                self.assertIn('no longer blocking: ID 1 (root-a, fix)', out)
                self.assertIn('Snapshot: current', out)
        with self.assertRaisesRegex(Failed, 'different repository/checkout'):
            load_parent(root, self.repo)
        (child / 'sources/parent-snapshot.json').unlink()
        self.assertIn('chain unknown:', self.chain(child, status=1))

    def test_unavailable_checkout_old_formats_and_damaged_pins_are_not_current(self):
        clean = self.archived('clean-ready')
        self.assertIn('Owner decision: Merge.', self.chain(clean))
        old = self.archived('old-format')
        self.assertIn('Owner decision: Merge.', self.chain(old))
        state = json.loads((old / 'state.json').read_text())
        for format_ in (5, 7, 9):
            (old / 'state.json').write_text(json.dumps({**state, 'format': format_}))
            before = tree(old)
            self.assertIn('must be a supported completed review/respond', self.chain(old, status=1))
            self.assertEqual(before, tree(old))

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
