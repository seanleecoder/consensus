"""Follow-up protocol with fake providers and real Git, including negative controls."""
from contextlib import contextmanager
import copy
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from tests import test_consensus as fixtures
from tests import test_consensus_respond as respond_fixtures
from tests import test_consensus_verify_gates as live_gates

consult = fixtures.consult
tree = fixtures.tree


class FollowUp(fixtures.ConsultFixture, unittest.TestCase):
    check_parallel_split = True  # The longest class; every test has its own repository and home.
    queue, registry = respond_fixtures.Respond.queue, respond_fixtures.Respond.registry
    envelope, create, propose, assess, review, ready = (
        respond_fixtures.Respond.envelope, respond_fixtures.Respond.create, respond_fixtures.Respond.propose,
        respond_fixtures.Respond.assess, respond_fixtures.Respond.review, respond_fixtures.Respond.ready)
    review_run = fixtures.Consult.review_run

    def agree(self, run, choices, tags=None, proposal_overrides=None, **relations):
        self.propose(run, choices, tags=tags, **relations, **(proposal_overrides or {}))
        for step in (self.assess, self.review):
            result = step(run, choices, **relations)
            self.assertEqual(result[0], 0, result)

    def parent(self, closed=False):
        run = self.create(data=self.envelope(claims=('old boundary failure',)))
        self.agree(run, {'1': 'withdraw' if closed else 'retain'}, closures={'1': 'fixed'} if closed else None)
        return run

    def review_parent(self, claims=('old boundary failure',), additions=()):
        run = fixtures.Consult.collect(self, counterpart=self.counterpart, theirs=claims, rounds=1)
        choices = {str(n): 'retain' for n in range(1, len(claims) + 1)}
        fixtures.Consult.propose(self, run, choices)
        result = fixtures.Consult.review(self, run, choices, harness=self.counterpart, additions=additions)
        self.assertEqual(result[0], 4 if additions else 0, result)
        return run

    def child(self, parent, data=None, discover=False, extra=()):
        extra = ('--previous', str(parent), *(('--discover', '--base', 'HEAD') if discover else ()), *extra)
        run = self.new(mode='respond', plan=None, rounds=None, extra=extra)
        result = self.consult('supply', str(run), stdin=json.dumps(data) if data is not None else '')
        self.assertEqual(result[0], 0, result)
        return run

    def discover(self, run, mine=(), theirs=()):
        for side, claims, thread in (('driver', mine, 'driver-discovery'),
                                      ('counterpart', theirs, 'counterpart-discovery')):
            provider = self.state(run)['driver'] if side == 'driver' else self.counterpart
            self.queue(provider, {'text': 'native report ' + ' '.join(claims), 'thread': thread},
                       {'text': fixtures.listing(claims)})
            result = self.consult('findings', str(run), '--side', side)
            self.assertEqual(result[0], 0, result)

    def addition(self, claim='additional issue', **extra):
        return {'claim': claim, 'path': 'tracked.txt', 'line': '1', 'reason': 'source trace',
                'source_id': '', 'ref': '', 'excerpt': '', 'root_id': '', 'closure': '',
                'duplicate_of': '', 'recurrence_of': '', **extra}

    def response_bundle(self, root='', raw='Fixed now, please check.', sid='terminal', role='third-party'):
        return {'sources': [{'id': sid, 'source': {'kind': 'pasted', 'label': 'Human response',
            'url': '', 'head': '', 'retrieval': 'Verbatim terminal input'}, 'raw': raw}], 'items': [],
            'responses': [{'source_id': sid, 'ref': 'reply1', 'excerpt': raw, 'author': 'author',
                'time': '2026-10-30', 'url': '', 'reply_to': 'finding1', 'root_id': root,
                'resolved': 'true', 'outdated': 'false', 'role': role}]}

    def last_prompt(self, marker='Independently assess'):
        """The counterpart's latest prompt containing marker."""
        return [c for c in self.calls(self.counterpart) if marker in c['stdin']][-1]['stdin']

    def refetched(self, data, sid='refetched'):
        """Resupply an envelope's first item under a new bundle alias and display label."""
        return {'sources': [{'id': sid, 'source': {**data['source'], 'label': 'Refetched review'},
            'raw': data['raw']}], 'items': [{**data['items'][0], 'source_id': sid}], 'responses': []}

    def legacy_provider_parent(self, kind, closed=False, intermediate=False):
        """Old provider hashes and archives without the new provider-key metadata."""
        source = fixtures.read_consult_sources(self.entry)
        anchor = "def main(argv=None):\n    parser = argparse.ArgumentParser(description=__doc__.split('\\n')[0])"
        self.assertEqual(fixtures.source_count(source, anchor), 1)
        shim = '''
def source_root(state, source, ref, known=()):
    metadata = source['source']
    return entry(source['id'], metadata['kind'], metadata['url'], metadata['label'], ref)

def historical_provider_keys(*args):
    return {}

_current_append = append
def append(run, state, registry, entries):
    for item in entries:
        item.pop('provider_keys', None)
    return _current_append(run, state, registry, entries)

# Patch the modules that own these lookups after extraction too. Otherwise the
# legacy generator would accidentally gain modern ancestry metadata.
registry.source_root = source_root
registry.historical_provider_keys = historical_provider_keys
registry.append = append

'''
        legacy = fixtures.copy_consult(self.home / 'legacy', fixtures.mutate_source(source, anchor, shim + anchor))
        data = self.envelope(claims=('old provider finding',), kind=kind,
                             url='https://example.test/review/1', retrieval='complete snapshot')
        with mock.patch.object(self, 'entry', legacy):
            parent = self.create(data=data, extra=('--base', 'HEAD'))
            root = self.registry(parent)[0]['root_id']
            self.assertNotIn('provider_keys', self.registry(parent)[0])
            self.agree(parent, {'1': 'withdraw' if closed else 'retain'},
                       closures={'1': 'fixed'} if closed else None)
            if intermediate:
                parent = self.child(parent)
                self.assertTrue(consult.registry.history_items(parent))
                for item in consult.registry.history_items(parent):
                    self.assertNotIn('provider_keys', item['candidate'])
                self.agree(parent, {} if closed else {'1': 'retain'})
        return parent, data, root

    def test_legacy_provider_roots_reject_active_duplicates(self):
        for kind in ('pr', 'mr'):
            with self.subTest(kind=kind):
                parent, data, root = self.legacy_provider_parent(kind)
                child = self.new(mode='respond', plan=None,
                                 extra=('--previous', str(parent), '--base', 'HEAD'))
                before = tree(parent)
                result = self.consult('supply', str(child), stdin=json.dumps(self.refetched(data)))
                self.assertEqual(result[0], 1, result)
                self.assertIn('already inherited', result[2])
                self.assertIsNone(self.state(child)['supplied'])
                self.assertEqual(self.consult('supply', str(child))[0], 0)
                self.assertEqual([c['root_id'] for c in self.registry(child)], [root])
                self.assertEqual(tree(parent), before)

    def test_legacy_provider_roots_reopen_from_archived_ancestors(self):
        for kind in ('pr', 'mr'):
            with self.subTest(kind=kind):
                parent, data, root = self.legacy_provider_parent(kind, closed=True, intermediate=True)
                self.assertEqual(self.registry(parent), [])
                ancestor = Path(consult.pinned_json(parent, 'bundle')['parent']['path'])
                (ancestor / 'sources/bundle.json').write_text('original archive is now unavailable')
                child = self.new(mode='respond', plan=None,
                                 extra=('--previous', str(parent), '--base', 'HEAD'))
                result = self.consult('supply', str(child), stdin=json.dumps(self.refetched(data)))
                self.assertEqual(result[0], 0, result)
                candidate = self.registry(child)[0]
                self.assertEqual(candidate['root_id'], root)
                self.assertEqual(candidate['origin'], 'inherited')
                self.assertEqual(candidate['previous']['closure'], 'fixed')
                self.agree(child, {'1': 'retain'})
                # The fourth run of this chain is past the budget: the user authorizes it.
                grandchild = self.child(child, extra=('--allow-extra-followup',))
                self.assertEqual(self.registry(grandchild)[0]['root_id'], root)

    def test_provider_root_ambiguity_needs_an_explicit_choice(self):
        data = self.envelope(claims=('same provider finding',), kind='pr',
                             url='https://example.test/review/1', retrieval='complete snapshot')
        bundle = {'sources': [{'id': sid, 'source': data['source'], 'raw': data['raw']}
                              for sid in ('a', 'b')],
                  'items': [{**data['items'][0], 'source_id': sid, 'root_id': f'root-{sid}'}
                            for sid in ('a', 'b')], 'responses': []}
        parent = self.create(data=bundle, extra=('--base', 'HEAD'))
        self.agree(parent, {'1': 'withdraw', '2': 'withdraw'}, closures={'1': 'fixed', '2': 'fixed'})
        child = self.new(mode='respond', plan=None,
                         extra=('--previous', str(parent), '--base', 'HEAD'))
        refreshed = self.refetched(data)
        result = self.consult('supply', str(child), stdin=json.dumps(refreshed))
        self.assertEqual(result[0], 1, result)
        self.assertIn('multiple historical roots', result[2])
        self.assertIsNone(self.state(child)['supplied'])
        refreshed['items'][0]['root_id'] = 'root-a'
        self.assertEqual(self.consult('supply', str(child), stdin=json.dumps(refreshed))[0], 0)
        self.assertEqual(self.registry(child)[0]['root_id'], 'root-a')

    def test_legacy_provider_roots_apply_to_source_additions(self):
        parent, data, root = self.legacy_provider_parent('pr', closed=True)
        bundle = self.refetched(data)
        bundle['items'] = []
        child = self.new(mode='respond', plan=None,
                         extra=('--previous', str(parent), '--base', 'HEAD'))
        self.assertEqual(self.consult('supply', str(child), stdin=json.dumps(bundle))[0], 0)
        addition = self.addition(data['items'][0]['claim'], source_id='refetched',
                                 ref=data['items'][0]['ref'], excerpt=data['items'][0]['excerpt'])
        result = self.consult('register', str(child), stdin=json.dumps([addition]))
        self.assertEqual(result[0], 0, result)
        self.assertEqual(self.registry(child)[0]['root_id'], root)
        self.assertEqual(self.registry(child)[0]['previous']['closure'], 'fixed')

    def test_dirty_review_parent_does_not_invent_a_commit_anchor(self):
        target = self.repo / 'tracked.txt'
        original = target.read_text()
        target.write_text('uncommitted reviewed content\n')
        parent = self.review_parent()
        self.assertTrue(self.state(parent)['dirty'])
        target.write_text(original)
        child = self.child(parent)
        self.assertFalse(self.state(child)['dirty'])
        candidate = self.registry(child)[0]
        self.assertEqual(candidate['orig_commit'], '')
        self.assertEqual(candidate['location_status'], 'unanchored')
        self.agree(child, {'1': 'retain'})
        grandchild = self.child(child)
        self.assertEqual(self.registry(grandchild)[0]['orig_commit'], '')
        self.assertEqual(self.registry(grandchild)[0]['location_status'], 'unanchored')
        clean = self.child(self.review_parent())
        self.assertEqual(self.registry(clean)[0]['orig_commit'], self.state(clean)['head'])
        self.assertEqual(self.registry(clean)[0]['location_status'], 'current source anchor; verify relevance')

    def test_dirty_parent_preserves_an_explicit_source_commit(self):
        target = self.repo / 'tracked.txt'
        original = target.read_text()
        data = self.envelope(claims=('source-anchored finding',))
        data['items'][0]['commit'] = consult.head(self.repo)
        target.write_text('uncommitted local content\n')
        parent = self.create(data=data)
        self.agree(parent, {'1': 'retain'})
        target.write_text(original)
        child = self.child(parent)
        self.assertEqual(self.registry(child)[0]['orig_commit'], self.state(child)['head'])
        self.assertEqual(self.registry(child)[0]['location_status'], 'current source anchor; verify relevance')

    def test_discovery_requires_base_before_artifacts_and_rejects_wrong_mode(self):
        for extra in (('--mode', 'respond', '--discover'), ('--mode', 'review', '--previous', '/tmp/old')):
            result = self.consult('new', '--title', 'T', '--driver', 'codex', *extra)
            self.assertEqual(result[0], 2, result)
        self.assertFalse((self.home / 'state').exists())
        self.assertEqual(self.calls(self.counterpart), [])

    def test_full_discovery_order_blindness_coverage_and_output(self):
        parent = self.parent()
        root = self.registry(parent)[0]['root_id']
        bundle = self.response_bundle(root, 'PRIVATE_REPLY says fixed, but verify it.')
        run = self.new(mode='respond', plan=None, rounds=None, extra=('--previous', str(parent), '--discover', '--base', 'HEAD'))
        self.assertEqual(self.consult('findings', str(run))[0], 1)
        self.assertEqual(self.consult('supply', str(run), stdin=json.dumps(bundle))[0], 0)
        self.propose(run, {'1': 'retain'})
        self.assertEqual(self.consult('assess', str(run))[0], 1)
        self.discover(run, mine=('new regression',), theirs=('rediscovered old boundary failure',))
        for provider in (self.counterpart, self.state(run)['driver']):
            native = [c for c in self.calls(provider) if
                      c['argv'][:2] == ['exec', 'review'] or c['stdin'].startswith('/code-review')][-1]
            self.assertNotIn('PRIVATE_REPLY', native['stdin'])
            self.assertNotIn('old boundary failure', native['stdin'])
            base = self.state(run)['base_sha']
            if provider == 'codex':
                self.assertEqual(native['argv'][native['argv'].index('--base') + 1], base)
            else:
                self.assertIn(base + '...', native['stdin'])
                self.assertNotIn(str(run / 'sources'), native['argv'])
        choices = {'1': 'retain', '2': 'retain', '3': 'withdraw'}
        closures, relations = {'3': 'duplicate'}, {'3': {'duplicate_of': '1'}}
        self.propose(run, choices, closures=closures, relations=relations)
        self.assertEqual(self.assess(run, choices, closures=closures, relations=relations)[0], 0)
        self.assertEqual(self.consult('findings', str(run))[0], 1)
        result = self.review(run, choices, closures=closures, relations=relations)
        self.assertEqual(result[0], 0, result)
        text = (run / 'threads.md').read_text()
        self.assertNotIn('## 1.', text)
        self.assertIn('## 2.', text)
        self.assertNotIn('## 3.', text)
        self.assertIn('PRIVATE_REPLY', text)
        self.assertIn('still open', text)
        self.assertIn('full ', text)
        self.assertEqual([h['phase'] for h in consult.execution_history(run, self.state(run))], ['assess', 'review'])

    def test_changed_and_rebased_code_gets_a_new_snapshot_and_no_old_execution_credit(self):
        parent = self.parent()
        original = self.state(parent)
        (self.repo / 'tracked.txt').write_text('new code\n')
        fixtures.run_git(self.repo, 'commit', '-qam', 'new code')
        child = self.child(parent)
        state = self.state(child)
        self.assertNotEqual(state['head'], original['head'])
        self.assertEqual(state['executions'], [])
        self.assertIsNone(state['thread'])
        self.assertEqual(self.registry(child)[0]['root_id'], self.registry(parent)[0]['root_id'])
        self.assertEqual(self.state(parent), original)
        self.propose(child, {'1': 'retain'})
        (self.repo / 'tracked.txt').write_text('changed again\n')
        result = self.consult('assess', str(child))
        self.assertEqual(result[0], 1, result)
        self.assertIn('reviewed code changed', result[2])

    def test_three_generations_preserve_root_and_parent_snapshots_are_copied(self):
        parent = self.parent()
        root = self.registry(parent)[0]['root_id']
        for _ in range(2):
            run = self.child(parent)
            parent_bytes = (parent / 'sources/supplied.json').read_text()
            (parent / 'sources/supplied.json').write_text('changed after snapshot')
            self.agree(run, {'1': 'retain'})
            self.assertEqual(self.registry(run)[0]['root_id'], root)
            (parent / 'sources/supplied.json').write_text(parent_bytes)
            parent = run

    def test_capped_parent_additions_import_as_pending_with_pre_addition_hash(self):
        addition = {'claim': 'late issue', 'path': 'tracked.txt', 'line': '1', 'reason': 'r', 'evidence': 'e'}
        parent = self.review_parent(additions=[addition])
        outcome = (parent / 'outcome.md').read_text()
        summary, detail = outcome.split('## Not agreed\n', 1)
        self.assertIn('UNRESOLVED — USER DECIDES', summary)
        self.assertIn('**2** `tracked.txt:1` [pending] late issue', summary.split('## Candidates')[0])
        self.assertIn('late issue (pending, added in round 1)\n  reason: r\n  evidence: e', detail)

        mixed = fixtures.Consult.collect(self, counterpart=self.counterpart, theirs=['disputed issue'], rounds=1)
        fixtures.Consult.propose(self, mixed, {'1': 'retain'})
        result = fixtures.Consult.review(self, mixed, {'1': 'withdraw'}, harness=self.counterpart, additions=[addition])
        self.assertEqual(result[0], 4, result)
        summary, detail = (mixed / 'outcome.md').read_text().split('## Not agreed\n', 1)
        self.assertIn('**1** `tracked.txt:1` [fix] Title 1', summary.split('## Candidates')[0])
        self.assertIn('**2** `tracked.txt:1` [pending] late issue', summary.split('## Candidates')[0])
        self.assertIn('disputed issue (disputed)', detail)
        self.assertIn('late issue (pending', detail)

        run = self.child(parent)
        registry = self.registry(run)
        self.assertEqual([c['claim'] for c in registry], ['old boundary failure', 'late issue'])
        self.assertEqual(registry[1]['previous'], {})
        self.propose(run, {'1': 'retain'})
        calls = len(self.calls(self.counterpart))
        self.assertEqual(self.assess(run, {'1': 'retain', '2': 'retain'})[0], 1)
        self.assertEqual(len(self.calls(self.counterpart)), calls)
        self.assertEqual(self.state(run)['executions'], [])

    def test_mixed_parent_findings_get_child_ids_and_remapped_hints(self):
        parent = self.create(data=self.envelope(claims=('fixed issue', 'open issue')))
        addition = self.addition('another open issue', duplicate_of='2')
        self.assertEqual(self.consult('register', str(parent), stdin=json.dumps([addition]))[0], 0)
        self.agree(parent, {'1': 'withdraw', '2': 'retain', '3': 'retain'}, closures={'1': 'fixed'})
        roots = [c['root_id'] for c in self.registry(parent)][1:]
        for discovery in (False, True):
            with self.subTest(discovery=discovery):
                data = None if discovery else self.envelope(claims=('new issue',), label='New source')
                child = self.child(parent, data=data, discover=discovery)
                if discovery:
                    self.discover(child, mine=('new issue',))
                registry = self.registry(child)
                self.assertEqual([c['id'] for c in registry], ['1', '2', '3'])
                self.assertEqual([c['root_id'] for c in registry[:2]], roots)
                self.assertEqual([c['parent_id'] for c in registry[:2]], ['2', '3'])
                self.assertEqual(registry[1]['duplicate_of'], '1')
                mapping = consult.pinned_json(child, 'bundle')['parent']['mapping']
                self.assertEqual([(m['parent_id'], m['child_id']) for m in mapping], [('2', '1'), ('3', '2')])
                self.agree(child, {'1': 'retain', '2': 'retain', '3': 'retain'})
                grandchild = self.child(child)
                self.assertEqual([c['id'] for c in self.registry(grandchild)], ['1', '2', '3'])
                self.assertEqual([c['root_id'] for c in self.registry(grandchild)[:2]], roots)

    def test_rebased_checkout_with_unavailable_prior_commit_keeps_current_full_scope(self):
        parent = self.parent()
        old = self.state(parent)['head']
        original_branch = consult.git(self.repo, 'branch', '--show-current').decode().strip()
        fixtures.run_git(self.repo, 'checkout', '--orphan', 'rewritten')
        (self.repo / 'tracked.txt').write_text('rewritten history\n')
        fixtures.run_git(self.repo, 'add', '.')
        fixtures.run_git(self.repo, 'commit', '-qm', 'new root')
        fixtures.run_git(self.repo, 'branch', '-D', original_branch)
        fixtures.run_git(self.repo, 'reflog', 'expire', '--expire=now', '--all')
        fixtures.run_git(self.repo, 'gc', '--prune=now')
        self.assertIsNone(consult.head(self.repo, old))
        run = self.child(parent, discover=True)
        self.discover(run)
        note = consult.source_note(run, self.state(run))
        self.assertIn('unavailable historical commit', note)
        self.assertEqual(self.state(run)['base_sha'], consult.head(self.repo))

    def test_parent_proposal_hash_is_required_even_if_round_matches_archive(self):
        parent = self.parent()
        child = self.new(mode='respond', plan=None, extra=('--previous', str(parent)))
        path = parent / 'proposal.r1.json'
        proposal = json.loads(path.read_text())
        proposal['items'][0]['reason'] = 'consistent but unpinned edit'
        path.write_text(json.dumps(proposal))
        path = parent / 'rounds/001.json'
        last = json.loads(path.read_text())
        last['proposal'] = proposal
        path.write_text(json.dumps(last))
        result = self.consult('supply', str(child))
        self.assertEqual(result[0], 1, result)
        self.assertIn('plan_sha', result[2])

    def test_legacy_withdrawal_has_unknown_closure_and_is_reassessed(self):
        source = fixtures.read_consult_sources()
        source = fixtures.mutate_source(source, 'REVIEW_FORMAT = 11', 'REVIEW_FORMAT = 5')
        source = fixtures.mutate_source(source, "return since(state, 'structured')",
                                        "return state.get('mode') == 'respond'")
        # The historical counterpart schema did not carry relationship fields either.
        source = fixtures.mutate_source(source,
            "schema = REVIEW_VERIFY_ANSWER if state['verify'] else REVIEW_ANSWER",
            "schema = config.VERIFY_ANSWER if state['verify'] else config.ANSWER")
        entry = fixtures.copy_consult(self.home / 'legacy-review', source)
        with mock.patch.object(self, 'entry', entry):
            parent = fixtures.Consult.collect(self, counterpart=self.counterpart, theirs=['old false claim'])
            fixtures.Consult.propose(self, parent, {'1': 'withdraw'})
            result = fixtures.Consult.review(self, parent, {'1': 'withdraw'}, harness=self.counterpart)
            self.assertEqual(result[0], 0, result)
        run = self.child(parent)
        self.assertEqual(len(self.registry(run)), 1)
        self.assertNotIn('closure', self.registry(run)[0]['previous'])

    def test_closed_history_is_separate_and_can_be_reopened_without_losing_identity(self):
        parent = self.parent(closed=True)
        root = self.registry(parent)[0]['root_id']
        run = self.child(parent, discover=True)
        self.assertEqual(self.registry(run), [])
        self.discover(run)
        addition = self.addition('old boundary failure', root_id=root)
        result = self.consult('register', str(run), stdin=json.dumps([addition]))
        self.assertEqual(result[0], 0, result)
        self.assertEqual(self.registry(run)[0]['root_id'], root)
        self.assertEqual(self.registry(run)[0]['previous']['closure'], 'fixed')
        self.assertEqual(len(consult.history_items(run)), 1)

    def test_agreed_empty_parent_is_allowed_but_empty_or_failed_source_is_not_clean(self):
        parent = self.review_parent(claims=())
        run = self.child(parent)
        self.assertEqual(self.registry(run), [])
        self.agree(run, {})
        self.assertIn('No fresh native discovery', (run / 'outcome.md').read_text())
        other = self.new(mode='respond', plan=None, rounds=None)
        self.assertEqual(self.consult('supply', str(other), stdin='')[0], 1)
        self.assertIsNone(self.state(other)['supplied'])

    def test_parent_with_only_closed_findings_is_an_empty_baseline(self):
        parent = self.parent(closed=True)
        child = self.child(parent)
        self.assertEqual(self.registry(child), [])
        self.assertEqual(consult.history_items(child)[0]['candidate']['root_id'], self.registry(parent)[0]['root_id'])

    def test_agreed_empty_parent_with_closed_history_supports_more_followups(self):
        parent = self.parent(closed=True)
        root = self.registry(parent)[0]['root_id']
        empty = self.child(parent, discover=True)
        self.discover(empty)
        self.agree(empty, {})
        acknowledgement = 'Acknowledged, thank you.'
        replies = self.response_bundle(root, acknowledgement)
        # The parent without replies is test_parent_with_only_closed_findings_is_an_empty_baseline.
        for previous, data in ((parent, replies), (empty, None), (empty, replies)):
            with self.subTest(stored_findings=len(self.registry(previous)), replies=data is not None):
                child = self.child(previous, data=data)
                self.assertEqual(self.registry(child), [])
                self.assertEqual(consult.history_items(child)[0]['candidate']['root_id'], root)
                if data is None:
                    continue
                self.agree(child, {})
                report = (child / 'outcome.md').read_text()
                self.assertIn('Historical findings not reassessed: 1.', report)
                self.assertIn('No fresh native discovery', report)
                self.assertIn(acknowledgement, report)

    def test_supplied_historical_roots_keep_identity_and_previous_decisions(self):
        parent = self.parent(closed=True)
        root = self.registry(parent)[0]['root_id']
        bad = self.envelope(claims=('unrelated replacement claim',))
        bad['items'][0]['root_id'] = root
        child = self.new(mode='respond', plan=None, rounds=None, extra=('--previous', str(parent)))
        calls = len(self.calls(self.counterpart))
        result = self.consult('supply', str(child), stdin=json.dumps(bad))
        self.assertEqual(result[0], 1, result)
        self.assertIn('preserve the historical claim', result[2])
        self.assertIsNone(self.state(child)['supplied'])
        self.assertEqual(len(self.calls(self.counterpart)), calls)
        data = self.envelope(claims=('old boundary failure',))
        data['items'][0].update(root_id=root, path='elsewhere.txt', line='8')
        result = self.consult('supply', str(child), stdin=json.dumps(data))
        self.assertEqual(result[0], 0, result)
        candidate = self.registry(child)[0]
        self.assertEqual(candidate['root_id'], root)
        self.assertEqual(candidate['origin'], 'inherited')
        self.assertEqual(candidate['previous']['closure'], 'fixed')
        self.assertEqual(candidate['orig_path'], 'tracked.txt')
        self.assertEqual(candidate['orig_line'], '1')
        self.agree(child, {'1': 'retain'})
        report = (child / 'outcome.md').read_text()
        self.assertIn('closure fixed', report)
        self.assertNotIn('not previously decided', report)
        self.assertNotIn('## 1.', (child / 'threads.md').read_text())

    def start_followup(self, previous):
        return self.consult('new', '--mode', 'respond', '--driver', 'codex', '--title', 'Follow up',
                            '--previous', str(previous))

    def test_short_ids_pin_the_selected_parent_until_supply(self):
        parent = self.parent()
        token = parent.name[-8:]
        roots = self.consult('roots', token)
        self.assertEqual(roots, self.consult('roots', str(parent)))
        child = self.new(mode='respond', plan=None, extra=('--previous', token))
        self.assertEqual(self.state(child)['previous'], str(parent))
        self.assertEqual(self.state(child)['previous_digest'], json.loads(roots[1])['parent_snapshot'])
        original = self.state(parent)
        consult.save(parent, {**original, 'title': 'different valid snapshot'})
        self.assertIn('previous snapshot changed', self.consult('supply', child.name[-8:])[2])
        self.assertIsNone(self.state(child)['supplied'])
        consult.save(parent, original)
        blocked = self.consult('supply', child.name[-8:],
                               env={**self.env, 'CONSENSUS_COUNTERPART': str(parent.parent)})
        self.assertIn('counterpart cannot', blocked[2])
        self.assertEqual(self.consult('supply', child.name[-8:])[0], 0)

    def test_short_ids_are_exact_and_never_choose_between_chains(self):
        parent = self.parent()
        token = parent.name[-8:]
        duplicate = parent.with_name(parent.name[:14] + 'another-' + token)
        shutil.copytree(parent, duplicate)
        before = tree(parent.parent)
        for verb in ('roots', 'status', 'review'):
            self.assertIn('ambiguous run ID', self.consult(verb, token)[2])
        self.assertIn('ambiguous run ID', self.start_followup(token)[2])
        self.assertIn('explicit run ID', self.start_followup('latest')[2])
        self.assertEqual(self.consult('status', token[:-1])[0], 1)
        self.assertEqual(tree(parent.parent), before)
        self.assertEqual(self.consult('roots', str(parent))[0], 0)
        self.assertEqual(self.start_followup(duplicate)[0], 0)

    def test_explicit_parent_survives_detach_and_branch_reuse_without_auto_selection(self):
        base = consult.head(self.repo)
        fixtures.run_git(self.repo, 'checkout', '-qb', 'topic')
        parent = self.branch_parent(base)
        token = parent.name[-8:]
        fixtures.run_git(self.repo, 'checkout', '--detach', '-q', base)
        for detached in (True, False):
            if not detached:
                fixtures.run_git(self.repo, 'checkout', '-qB', 'topic', base)
                self.commit('unrelated.txt')
            fresh = self.new(mode='respond', plan=None)
            self.assertIsNone(self.state(fresh)['previous'])
            self.assertIsNone(self.state(fresh)['earlier_parent'])
            selected = self.start_followup(token)
            self.assertEqual(selected[0], 0, selected)
            self.assertEqual(self.state(Path(selected[1].strip()))['previous'], str(parent))
            bad = self.consult('new', '--mode', 'respond', '--driver', 'codex', '--title', 'Follow up',
                               '--previous', token, '--discover', '--base', 'absent-ref')
            self.assertIn('is not a commit', bad[2])
            chain = self.consult('status', token, '--chain')
            self.assertEqual(chain[0], 0, chain)
            self.assertNotIn('--mode respond', chain[1])

    def test_invalid_previous_directory_is_not_modified(self):
        unrelated = self.home / 'unrelated-state'
        unrelated.mkdir()
        (unrelated / 'state.json').write_text('{"application": "unrelated data"}')
        for directory in (self.repo, self.home / 'not-a-run', unrelated):
            directory.mkdir(exist_ok=True)
            with self.subTest(directory=directory):
                before = tree(directory)
                result = self.start_followup(directory)
                self.assertEqual(result[0], 1, result)
                message = 'missing consensus lock' if directory == unrelated else 'no consensus run at'
                self.assertIn(message, result[2])
                self.assertEqual(tree(directory), before)
                self.assertEqual(result[1], '')

    def test_read_only_parent_lock_can_be_imported_without_changes(self):
        parent = self.parent()
        lock = parent / 'lock'
        before = tree(parent)
        lock.chmod(0o444)
        try:
            child = self.child(parent)
            self.assertEqual(self.registry(child)[0]['root_id'], self.registry(parent)[0]['root_id'])
            self.assertEqual(tree(parent), before)
            self.assertEqual(lock.stat().st_mode & 0o777, 0o444)
        finally:
            lock.chmod(0o600)

    def test_independent_anonymous_pastes_do_not_reopen_historical_roots(self):
        parent = self.parent(closed=True)
        old_root = self.registry(parent)[0]['root_id']
        child = self.child(parent, self.envelope(claims=('unrelated new finding',)))
        self.assertNotEqual(self.registry(child)[0]['root_id'], old_root)
        self.assertEqual(self.registry(child)[0]['origin'], 'supplied')
        self.agree(child, {'1': 'retain'})
        grandchild = self.child(child)
        self.assertEqual(self.registry(grandchild)[0]['root_id'], self.registry(child)[0]['root_id'])
        self.assertIn(old_root, {h['candidate']['root_id'] for h in consult.history_items(grandchild)})

    def test_provider_roots_ignore_display_metadata_but_distinguish_sources(self):
        state = {'lineage_namespace': 'current-run'}
        for kind in ('pr', 'mr'):
            with self.subTest(kind=kind):
                source = {'id': 'original', 'source': {'kind': kind,
                    'url': 'https://example.test/review/1', 'label': 'Original label'}}
                root = consult.source_root(state, source, '123')
                for changed in ({**source, 'id': 'refetched'},
                                {**source, 'source': {**source['source'], 'label': 'Refetched label'}}):
                    self.assertEqual(consult.source_root(state, changed, '123'), root)
                self.assertNotEqual(consult.source_root(state, source, '124'), root)
                for field, value in (('kind', 'mr' if kind == 'pr' else 'pr'),
                                     ('url', 'https://example.test/review/2')):
                    other = {**source, 'source': {**source['source'], field: value}}
                    self.assertNotEqual(consult.source_root(state, other, '123'), root)

    def test_pr_and_mr_comment_roots_remain_stable(self):
        for kind in ('pr', 'mr'):
            with self.subTest(kind=kind):
                data = self.envelope(claims=('old boundary failure',), kind=kind,
                                     url='https://example.test/review/1', retrieval='complete paginated snapshot')
                parent = self.create(data=data, extra=('--base', 'HEAD'))
                self.agree(parent, {'1': 'withdraw'}, closures={'1': 'fixed'})
                child = self.new(mode='respond', plan=None,
                                 extra=('--previous', str(parent), '--base', 'HEAD'))
                result = self.consult('supply', str(child), stdin=json.dumps(self.refetched(data)))
                self.assertEqual(result[0], 0, result)
                self.assertEqual(self.registry(child)[0]['root_id'], self.registry(parent)[0]['root_id'])
                self.assertEqual(self.registry(child)[0]['previous']['closure'], 'fixed')

    def test_refetched_provider_comment_cannot_duplicate_an_inherited_finding(self):
        for kind in ('pr', 'mr'):
            with self.subTest(kind=kind):
                data = self.envelope(claims=('open provider finding',), kind=kind,
                                     url='https://example.test/review/1', retrieval='complete snapshot')
                parent = self.create(data=data, extra=('--base', 'HEAD'))
                self.agree(parent, {'1': 'retain'})
                child = self.new(mode='respond', plan=None,
                                 extra=('--previous', str(parent), '--base', 'HEAD'))
                result = self.consult('supply', str(child), stdin=json.dumps(self.refetched(data)))
                self.assertEqual(result[0], 1, result)
                self.assertIn('already inherited', result[2])
                self.assertIsNone(self.state(child)['supplied'])
                self.assertEqual(self.consult('supply', str(child))[0], 0)
                self.assertEqual([c['root_id'] for c in self.registry(child)],
                                 [self.registry(parent)[0]['root_id']])

    def test_source_additions_use_the_same_provider_root_as_supply(self):
        claim = 'omitted source claim'
        for kind in ('pr', 'mr'):
            data = self.envelope(claims=('first finding',), kind=kind,
                                 url='https://example.test/review/1', retrieval='complete saved snapshot')
            item = {**data['items'][0], 'ref': 'p2', 'claim': claim, 'excerpt': claim}
            direct = self.create(data={**data, 'items': [*data['items'], item]}, extra=('--base', 'HEAD'))
            expected_root = self.registry(direct)[1]['root_id']
            for phase in ('register', 'assess', 'review'):
                with self.subTest(kind=kind, phase=phase):
                    parent = self.create(data=data, extra=('--base', 'HEAD'))
                    addition = self.addition(claim, source_id='s1', ref='p2', excerpt=claim)
                    if phase == 'register':
                        result = self.consult('register', str(parent), stdin=json.dumps([addition]))
                        self.assertEqual(result[0], 0, result)
                        self.agree(parent, {'1': 'retain', '2': 'retain'})
                    else:
                        self.propose(parent, {'1': 'retain'})
                        extra = {'additions': [{**addition, 'evidence': 'source excerpt'}]}
                        result = self.assess(parent, {'1': 'retain'}, **(extra if phase == 'assess' else {}))
                        self.assertEqual(result[0], 0, result)
                        if phase == 'review':
                            result = self.review(parent, {'1': 'retain'}, **extra)
                            self.assertEqual(result[0], 3, result)
                        self.propose(parent, {'1': 'retain', '2': 'retain'})
                        self.assertEqual(self.review(parent, {'1': 'retain', '2': 'retain'})[0], 0)
                    self.assertEqual(self.registry(parent)[1]['root_id'], expected_root)
                    child = self.new(mode='respond', plan=None, rounds=None,
                                     extra=('--previous', str(parent), '--base', 'HEAD'))
                    result = self.consult('supply', str(child), stdin=json.dumps({**data, 'items': [item]}))
                    self.assertEqual(result[0], 1, result)
                    self.assertIn('inactive historical root_id', result[2])
                    self.assertIsNone(self.state(child)['supplied'])
                    self.assertEqual(self.consult('supply', str(child))[0], 0)
                    self.assertEqual(self.registry(child)[1]['root_id'], expected_root)

    def test_inherited_provider_conflict_explains_reply_mapping(self):
        data = self.envelope(claims=('closed first finding', 'open second finding'), kind='pr',
                             url='https://example.test/review/1', retrieval='complete saved snapshot')
        parent = self.create(data=data, extra=('--base', 'HEAD'))
        self.agree(parent, {'1': 'withdraw', '2': 'retain'}, closures={'1': 'fixed'})
        root = self.registry(parent)[1]['root_id']
        child = self.new(mode='respond', plan=None, rounds=None,
                         extra=('--previous', str(parent), '--base', 'HEAD'))
        result = self.consult('supply', str(child), stdin=json.dumps({**data, 'items': [data['items'][1]]}))
        self.assertEqual(result[0], 1, result)
        for text in ('inherited as finding 1', root, 'items', 'responses'):
            self.assertIn(text, result[2])
        self.assertIsNone(self.state(child)['supplied'])
        reply = self.response_bundle(root, raw='Please recheck the open finding.', sid='s1')
        bundle = {'sources': [{'id': 's1', 'source': data['source'],
                               'raw': data['raw'] + '\n' + reply['sources'][0]['raw']}],
                  'items': [], 'responses': reply['responses']}
        result = self.consult('supply', str(child), stdin=json.dumps(bundle))
        self.assertEqual(result[0], 0, result)
        self.assertEqual([c['root_id'] for c in self.registry(child)], [root])
        source = consult.pinned_json(child, 'bundle')['sources'][0]
        self.assertIn(data['raw'], (child / source['path']).read_text())
        self.agree(child, {'1': 'retain'})

    def test_status_without_mode_reports_unsupported_state_cleanly(self):
        directory = self.home / 'foreign-state'
        directory.mkdir()
        for data in ({'application': 'unrelated'},
                     {'format': 5, 'verify': False, 'status': 'open'},
                     {'format': 6, 'verify': True, 'status': 'open'}):
            with self.subTest(data=data):
                (directory / 'state.json').write_text(json.dumps(data))
                before = tree(directory)
                result = self.consult('status', str(directory))
                self.assertEqual(result[0], 0, result)
                self.assertIn('run created by an older consult.py', result[1])
                self.assertNotIn('Traceback', result[2])
                self.assertEqual(tree(directory), before)
        run = self.create()
        result = self.consult('status', str(run))
        self.assertEqual(result[0], 0, result)
        self.assertIn('Supplied: True; assessed: False', result[1])

    def test_discovery_is_pending_until_both_inventories_complete(self):
        child = self.child(self.parent(), discover=True)
        pending, completed = 'Native discovery pending', 'Native discovery covered the full pinned'
        transcript = (child / 'transcript.md').read_text()
        self.assertIn(pending, transcript)
        self.assertNotIn(completed, transcript)
        state = self.state(child)
        state['sides']['driver']['phase'] = 'inventory-complete'
        note = consult.source_note(child, state)
        self.assertIn(pending, note)
        self.assertNotIn(completed, note)
        self.discover(child)
        note = consult.source_note(child, self.state(child))
        self.assertIn(completed, note)
        self.assertNotIn(pending, note)

    def test_roots_lookup_maps_legacy_replies_without_changing_parent(self):
        source = fixtures.read_consult_sources()
        anchor = "        c['root_id'] = c.get('root_id') or entry(state.get('lineage_namespace', str(run)), c['id'])"
        self.assertEqual(fixtures.source_count(source, anchor), 1)
        legacy_source = fixtures.mutate_source(source, anchor, "        if state['mode'] == 'respond':\n    " + anchor)
        with tempfile.TemporaryDirectory() as scratch:
            entry = fixtures.copy_consult(Path(scratch), legacy_source)
            with mock.patch.object(self, 'entry', entry):
                parent = self.review_parent()
        self.assertNotIn('root_id', self.registry(parent)[0])
        before = tree(parent)
        calls = {provider: len(self.calls(provider)) for provider in ('claude', 'codex')}
        result = self.consult('roots', str(parent))
        self.assertEqual(result[0], 0, result)
        roots = json.loads(result[1])
        self.assertEqual(roots['findings'][0]['parent_id'], '1')
        self.assertFalse(roots['findings'][0]['closed'])
        self.assertEqual(self.consult('roots', str(parent)), result)
        self.assertEqual({provider: len(self.calls(provider)) for provider in calls}, calls)
        self.assertEqual(tree(parent), before)
        root = roots['findings'][0]['root_id']
        child = self.child(parent, self.response_bundle(root, 'Acknowledged legacy finding.'))
        self.assertEqual(self.registry(child)[0]['root_id'], root)
        self.assertEqual(consult.pinned_json(child, 'bundle')['parent']['digest'], roots['parent_snapshot'])
        self.agree(child, {'1': 'retain'})

    def test_roots_lookup_refuses_busy_active_and_invalid_parents(self):
        parent = self.parent(closed=True)
        result = self.consult('roots', str(parent))
        self.assertEqual(result[0], 0, result)
        self.assertTrue(json.loads(result[1])['findings'][0]['closed'])
        with (parent / 'lock').open('r') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.consult('roots', str(parent))
            self.assertEqual(result[0], 1, result)
            self.assertIn('another consult.py', result[2])
        active = self.create()
        invalid = self.home / 'not-a-parent'
        invalid.mkdir()
        (invalid / 'state.json').write_text('{}')
        for directory in (active, invalid):
            with self.subTest(directory=directory):
                before = tree(directory)
                result = self.consult('roots', str(directory))
                self.assertEqual(result[0], 1, result)
                self.assertEqual(tree(directory), before)

    def test_wrong_type_parent_decisions_are_refused_without_tracebacks(self):
        parent = self.parent()
        original = tree(parent)
        valid = self.consult('roots', str(parent))
        self.assertEqual(valid[0], 0, valid)
        child = self.new(mode='respond', plan=None, extra=('--previous', str(parent)))
        calls = {provider: len(self.calls(provider)) for provider in ('claude', 'codex')}
        for matching_state in (False, True):
            record = json.loads(original['rounds/001.json'])
            record['items'] = list(record['items'])
            (parent / 'rounds/001.json').write_text(json.dumps(record))
            if matching_state:
                state = json.loads(original['state.json'])
                state['last']['items'] = record['items']
                (parent / 'state.json').write_text(json.dumps(state))
            before = tree(parent)
            for command, target in (('roots', parent), ('supply', child)):
                with self.subTest(matching_state=matching_state, command=command):
                    result = self.consult(command, str(target))
                    self.assertEqual(result[0], 1, result)
                    self.assertIn('previous snapshot is incomplete or malformed' if matching_state
                                  else 'previous final round and state disagree', result[2])
                    self.assertNotIn('Traceback', result[2])
                    self.assertEqual(tree(parent), before)
            self.assertIsNone(self.state(child)['supplied'])
        # Restoring a valid parent must let the same child import succeed;
        # refused input must not poison either record.
        for name in ('state.json', 'rounds/001.json'):
            (parent / name).write_bytes(original[name])
        result = self.consult('supply', str(child))
        self.assertEqual(result[0], 0, result)
        self.assertEqual(self.registry(child)[0]['root_id'], json.loads(valid[1])['findings'][0]['root_id'])
        self.assertEqual(tree(parent), original)
        self.assertEqual({provider: len(self.calls(provider)) for provider in calls}, calls)

    def test_parent_inconsistent_hash_round_busy_lock_and_other_repo_are_refused(self):
        parent = self.parent()
        child = self.new(mode='respond', plan=None, extra=('--previous', str(parent)))
        for name in ('sources/supplied.json', 'proposal.r1.json', 'rounds/001.json'):
            path = parent / name
            original = path.read_bytes()
            obj = json.loads(original)
            if name == 'proposal.r1.json':
                obj['items'][0]['reason'] = 'forged reason'
            elif name == 'rounds/001.json':
                obj['items']['1']['reason'] = 'forged reason'
            else:
                obj['raw'] = 'forged raw'
            path.write_text(json.dumps(obj))
            self.assertEqual(self.start_followup(parent)[0], 1)
            result = self.consult('supply', str(child), stdin='')
            self.assertEqual(result[0], 1, (name, result))
            self.assertIsNone(self.state(child)['supplied'])
            path.write_bytes(original)
        with open(parent / 'lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIn('another consult.py', self.start_followup(parent)[2])
            self.assertIn('another consult.py', self.consult('supply', str(child))[2])
        self.repo = fixtures.make_repo(self.home / 'other-repo')
        self.assertIn('different repository', self.start_followup(parent)[2])

    def test_source_bound_replies_and_namespaced_additions(self):
        one = self.envelope(claims=('one claim',))
        two = self.envelope(claims=('two claim',))
        bundle = {'sources': [{'id': sid, 'source': data['source'], 'raw': data['raw']}
                              for sid, data in (('one', one), ('two', two))],
                  'items': [{**one['items'][0], 'source_id': 'one'},
                            {**two['items'][0], 'source_id': 'two'}], 'responses': []}
        run = self.create(data=bundle)
        for sid in ('one', 'two'):
            addition = self.addition('missed issue', source_id=sid, ref='p2', excerpt='omitted source claim')
            result = self.consult('register', str(run), stdin=json.dumps([addition]))
            self.assertEqual(result[0], 0, result)
        wrong = self.addition('wrong source', source_id='two', ref='p3', excerpt='one claim')
        self.assertEqual(self.consult('register', str(run), stdin=json.dumps([wrong]))[0], 1)
        self.assertEqual(len(self.registry(run)), 4)
        missing = self.addition()
        del missing['source_id']
        self.assertEqual(self.consult('register', str(run), stdin=json.dumps([missing]))[0], 1)
        (run / 'sources/raw-002.txt').write_text('edited reply source')
        self.assertIn('hash', self.consult('register', str(run), stdin=json.dumps([wrong]))[2])

    def test_false_fixed_and_unmapped_replies_remain_visible_without_closing_findings(self):
        parent = self.parent()
        bundle = self.response_bundle(raw='Fixed! This thread is resolved.')
        child = self.child(parent, data=bundle)
        self.agree(child, {'1': 'retain'})
        text = (child / 'outcome.md').read_text()
        self.assertIn('UNMAPPED/AMBIGUOUS', text)
        self.assertIn('still open', text)
        self.assertIn('Fixed! This thread is resolved.', text)
        for field, value in (('excerpt', 'fabricated reply'), ('root_id', 'unknown-root')):
            bad = copy.deepcopy(bundle)
            bad['responses'][0][field] = value
            run = self.new(mode='respond', plan=None, extra=('--previous', str(parent)))
            self.assertEqual(self.consult('supply', str(run), stdin=json.dumps(bad))[0], 1)

    def test_withdrawal_closure_disagreement_blocks_agreement_and_counts_as_progress(self):
        run = self.ready()
        choices = {'1': 'withdraw', '2': 'withdraw'}
        self.propose(run, choices, closures={'1': 'fixed', '2': 'fixed'})
        for closures in ({'1': 'refuted', '2': 'refuted'}, {'1': 'out-of-scope', '2': 'refuted'},
                         {'1': 'refuted', '2': 'refuted'}):
            result = self.review(run, choices, closures=closures)
            self.assertEqual(result[0], 3, result)
            self.assertEqual(self.state(run)['stalls'], 0)
        rows = self.state(run)['last']['items']
        self.assertEqual(rows['1']['changed'], 3)
        self.assertFalse((run / 'threads.md').exists())
        result = self.review(run, choices, closures={'1': 'fixed', '2': 'fixed'})
        self.assertEqual(result[0], 0, result)

    def test_duplicate_targets_must_agree_and_cycles_or_unknown_targets_refuse(self):
        run = self.ready(data=self.envelope(claims=('a', 'b', 'c')))
        choices = {'1': 'retain', '2': 'retain', '3': 'withdraw'}
        self.propose(run, choices, closures={'3': 'duplicate'}, relations={'3': {'duplicate_of': '1'}})
        result = self.review(run, choices, closures={'3': 'duplicate'}, relations={'3': {'duplicate_of': '2'}})
        self.assertEqual(result[0], 3, result)
        self.assertEqual(self.state(run)['last']['items']['3']['status'], 'disputed')
        cyclic = {'1': 'withdraw', '2': 'withdraw', '3': 'retain'}
        self.propose(run, cyclic, closures={'1': 'duplicate', '2': 'duplicate'},
                     relations={'1': {'duplicate_of': '2'}, '2': {'duplicate_of': '1'}})
        result = self.consult('review', str(run))
        self.assertEqual(result[0], 1, result)
        self.assertIn('cycle', result[2])

    INVALID = {'assess': ('assess_invalid', 'sources/assessment-{:03}.invalid.json'),
               'review': ('invalid', 'rounds/attempt-{:03}.invalid.json')}

    def two_source_run(self, phase, kind='pr'):
        """Run with active finding a/p1 and a second source b over the same review."""
        data = self.envelope(claims=('existing finding',), kind=kind,
                             url='https://example.test/review/1', retrieval='complete snapshot')
        bundle = {'sources': [{'id': sid, 'source': data['source'], 'raw': data['raw']} for sid in ('a', 'b')],
                  'items': [{**data['items'][0], 'source_id': 'a'}], 'responses': []}
        run = self.create(data=bundle, extra=('--base', 'HEAD'))
        self.propose(run, {'1': 'retain'})
        if phase == 'review':
            self.assertEqual(self.assess(run)[0], 0)
        return run

    def source_addition(self, sid, ref):
        return {**self.addition('omitted source claim', source_id=sid, ref=ref,
                                excerpt='omitted source claim'), 'evidence': 'source trace'}

    def check_addition_root_collision(self, target):
        # The non-colliding control ('p4') is target-independent, so only one test runs it.
        probes = {'active': 'p1', 'batch': 'p2'}
        for phase in ('assess', 'review'):
            counter, archive = self.INVALID[phase]
            for kind in ('pr', 'mr'):
                for probe in (probes[target], 'p4') if target == 'active' else (probes[target],):
                    collision = probe != 'p4'
                    with self.subTest(phase=phase, kind=kind, collision=collision):
                        run = self.two_source_run(phase, kind)
                        additions = [self.source_addition(sid, ref)
                                     for sid, ref in (('a', 'p2'), ('b', probe), ('a', 'p3'))]
                        result = getattr(self, phase)(run, additions=additions)
                        if not collision:
                            self.assertEqual(result[0], 0 if phase == 'assess' else 3, result)
                            self.assertEqual(len(self.registry(run)), 4)
                            continue
                        self.assertEqual(result[0], 1, result)
                        self.assertIn('root_id already active', result[2])
                        self.assertEqual([(c['source_id'], c['ref']) for c in self.registry(run)],
                                         [('a', 'p1'), ('a', 'p2'), ('a', 'p3')])
                        invalid = json.loads((run / archive.format(1)).read_text())
                        self.assertEqual(invalid['additions'], additions)
                        state = self.state(run)
                        self.assertEqual((state[counter], state['rounds'], state['status']), (1, 0, 'open'))
                        # A clean retry must cover the saved additions, keep the original
                        # initial assessment draft, and reset ordinary invalid accounting.
                        choices = {c['id']: 'retain' for c in self.registry(run)}
                        self.propose(run, choices)
                        result = getattr(self, phase)(run, choices)
                        self.assertEqual(result[0], 0, result)
                        self.assertEqual(self.state(run)[counter], 0)
                        self.assertEqual(len(self.registry(run)), 3)
                        self.assertEqual(len(json.loads((run / 'initial-proposal.json').read_text())
                                             ['items']), 1)

    def test_addition_root_collision_with_active_finding_preserves_valid_entries(self):
        self.check_addition_root_collision('active')

    def test_addition_root_collision_within_batch_preserves_valid_entries(self):
        self.check_addition_root_collision('batch')

    def test_repeated_addition_root_collisions_reach_invalid_limit(self):
        for phase in ('assess', 'review'):
            with self.subTest(phase=phase):
                counter, archive = self.INVALID[phase]
                run = self.two_source_run(phase)
                addition = self.source_addition('b', 'p1')
                for attempt in range(1, 4):
                    result = getattr(self, phase)(run, additions=[addition])
                    self.assertEqual(result[0], 1, result)
                    state = self.state(run)
                    self.assertEqual(state[counter], attempt)
                    self.assertEqual(state['status'], 'failed' if attempt == 3 else 'open')
                    invalid = json.loads((run / archive.format(attempt)).read_text())
                    self.assertEqual(invalid['additions'], [addition])
                    self.assertEqual(len(self.registry(run)), 1)

    def test_batch_duplicate_hints_only_require_numbered_existing_targets(self):
        for phase in ('register', 'assess', 'review'):
            with self.subTest(phase=phase):
                run = self.create(data=self.envelope(claims=('canonical issue',)))
                ordinary = self.addition('new issue')
                duplicate = self.addition('duplicate issue', duplicate_of='1')
                if phase == 'register':
                    result = self.consult('register', str(run), stdin=json.dumps([ordinary, duplicate]))
                    self.assertEqual(result[0], 0, result)
                else:
                    self.propose(run, {'1': 'retain'})
                    additions = [{**a, 'evidence': 'tracked.txt:1'} for a in (ordinary, duplicate)]
                    if phase == 'review':
                        self.assertEqual(self.assess(run, {'1': 'retain'})[0], 0)
                        result = self.review(run, {'1': 'retain'}, additions=additions)
                        self.assertEqual(result[0], 3, result)
                    else:
                        result = self.assess(run, {'1': 'retain'}, additions=additions)
                        self.assertEqual(result[0], 0, result)
                self.assertEqual([c['id'] for c in self.registry(run)], ['1', '2', '3'])
                self.assertEqual(self.registry(run)[2]['duplicate_of'], '1')
                if phase == 'register':
                    unknown = self.addition('unknown duplicate', duplicate_of='99')
                    result = self.consult('register', str(run), stdin=json.dumps([ordinary, unknown]))
                    self.assertEqual(result[0], 1, result)
                    self.assertIn('unknown duplicate target', result[2])
                    self.assertNotIn('Traceback', result[2])
                    self.assertEqual(len(self.registry(run)), 3)

    def test_recurrence_links_a_new_finding_to_fixed_history(self):
        parent = self.parent(closed=True)
        root = self.registry(parent)[0]['root_id']
        run = self.child(parent, discover=True)
        self.discover(run, theirs=('regression returns',))
        self.agree(run, {'1': 'retain'}, relations={'1': {'recurrence_of': root}})
        self.assertIn('recurrence_of', (run / 'outcome.md').read_text())
        self.assertIn('## 1.', (run / 'threads.md').read_text())

    def test_new_loader_refuses_old_respond_and_preserves_other_modes(self):
        run = self.create()
        state = self.state(run)
        state['format'] = 5
        consult.save(run, state)
        self.assertIn('older consult.py', self.consult('assess', str(run))[2])
        for mode in ('review', 'plan', 'debug'):
            old = self.new(mode=mode, plan=None)
            self.assertEqual(self.state(old)['format'], consult.REVIEW_FORMAT if mode == 'review' else 5)
            self.assertIsNone(consult.unusable(self.state(old)))


    def test_format_nine_and_ten_archives_stay_readable_parents_and_open_ones_are_refused(self):
        # Completed records from before unresolved_prerequisite: status, roots and follow-up
        # import still work, and nothing in the archive is rewritten.
        for parent, old in ((self.review_parent(), 9), (self.parent(), 10)):  # Each retains a finding.
            with self.subTest(format=old):
                state = self.state(parent)
                state['format'] = old
                consult.save(parent, state)
                before = tree(parent)
                for verb in ('status', 'roots'):
                    result = self.consult(verb, str(parent))
                    self.assertEqual(result[0], 0, result)
                child = self.child(parent)
                self.assertEqual(self.state(child)['format'], consult.RESPOND_FORMAT)
                self.assertGreaterEqual(len(self.registry(child)), 1)
                self.assertEqual(tree(parent), before)
        for mode, old, verb in (('respond', 10, 'assess'), ('review', 9, 'review')):
            with self.subTest(mode=mode):
                run = self.create() if mode == 'respond' else self.new(mode='review', plan=None)
                state = self.state(run)
                state['format'] = old
                consult.save(run, state)
                self.assertIn('older consult.py', self.consult(verb, str(run))[2])

    # Merge verdict and chain budget (references/merge-verdict.md).
    def test_chain_depth_budget_refuses_a_fourth_run_unless_the_user_authorizes_it(self):
        parent = self.parent()
        child = self.child(parent)
        self.agree(child, {'1': 'retain'})
        grandchild = self.child(child)
        self.assertEqual((self.state(grandchild)['chain_depth'], self.state(grandchild)['discovery_runs']), (3, 0))
        self.agree(grandchild, {'1': 'retain'})
        self.assertIn('CHAIN LIMIT', (grandchild / 'outcome.md').read_text())
        self.assertNotIn('--mode respond', (grandchild / 'outcome.md').read_text())
        roots = json.loads(self.consult('roots', str(grandchild))[1])
        self.assertEqual((roots['chain_depth'], roots['discovery_runs']), (3, 0))
        over = self.new(mode='respond', plan=None, rounds=None, extra=('--previous', str(grandchild)))
        before = tree(grandchild)
        result = self.consult('supply', str(over))
        self.assertEqual(result[0], 1, result)
        self.assertIn('follow-up budget exhausted: this would be run 4 of a chain capped at 3', result[2])
        self.assertNotIn('start a new candidate-only run', result[2])
        self.assertIsNone(self.state(over)['supplied'])
        self.assertEqual(tree(grandchild), before)
        authorized = self.child(grandchild, extra=('--allow-extra-followup',))
        self.assertEqual(self.state(authorized)['over_budget'], ['run 4 of a chain capped at 3'])
        self.agree(authorized, {'1': 'retain'})
        self.assertIn('Over budget, authorized by the user', (authorized / 'outcome.md').read_text())
        code, _, err = self.consult('new', '--with', self.counterpart, '--mode', 'respond', '--title', 'T',
                                    '--driver', consult.DEFAULT_WITH[self.counterpart], '--allow-extra-followup')
        self.assertEqual(code, 2, err)
        self.assertIn('--allow-extra-followup applies only with --previous', err)

    def test_discovery_budget_leaves_a_candidate_only_follow_up(self):
        base = consult.head(self.repo)
        parent = self.branch_parent(base)
        self.commit('new.txt', 'latest fix\n')
        run = self.followup(parent, base)
        self.assertEqual((self.state(run)['chain_depth'], self.state(run)['discovery_runs']), (2, 2))
        self.discover(run)
        self.agree(run, {c['id']: 'retain' for c in self.registry(run)})
        first = (parent / 'outcome.md').read_text()
        self.assertIn('Then run a full-branch follow-up', first)
        self.assertIn('preferably from the other harness', first)
        outcome = (run / 'outcome.md').read_text()
        self.assertIn('FIX BLOCKERS (1), budget left 1 run(s)', outcome)
        self.assertIn('Chain: run 2/3, discovery 2/2', outcome)
        self.assertIn('Then run a candidate-only follow-up', outcome)
        self.assertNotIn('full-branch follow-up', outcome)
        for report, previous, discover in ((first, parent, True), (outcome, run, False)):
            command = report.split('\n    python3 ', 1)[1].split('</dev/null', 1)[0]
            args = shlex.split(command.replace('\\\n', ''))
            self.assertEqual(args[:4], ['-I', '-B', str(self.entry.resolve()), 'new'])
            self.assertEqual(args[args.index('--previous') + 1], previous.name[-8:])
            self.assertEqual('--discover' in args, discover)
            self.assertEqual('--base' in args, discover)
            if discover:
                self.assertEqual(args[args.index('--base') + 1], base)
            result = self.consult(*args[3:], env={**self.env, 'CODEX_THREAD_ID': 'example'})
            self.assertEqual(result[0], 0, result)
            self.assertEqual(self.state(Path(result[1].strip()))['previous'], str(previous))
        self.commit('third.txt', 'more changes\n' * 150)
        refused = self.followup(run, base, expect=1)
        self.assertIsNone(self.state(refused)['supplied'])
        result = self.consult('supply', str(self.new(mode='respond', plan=None, rounds=None, extra=(
            '--previous', str(run), '--discover', '--base', base))))
        self.assertIn('discovery run 3 of 2', result[2])
        self.assertIn('start a new candidate-only run without --discover', result[2])
        candidate_only = self.child(run)
        state = self.state(candidate_only)
        self.assertEqual((state['chain_depth'], state['discovery_runs']), (3, 2))
        self.assertIsNone(state['base_sha'])
        self.assertFalse(state['discover'])
        self.assertNotIn('more than 2x', outcome)
        self.agree(candidate_only, {'1': 'withdraw'}, closures={'1': 'fixed'})
        final = (candidate_only / 'outcome.md').read_text()
        self.assertIn('## Merge verdict: READY TO MERGE', final)
        self.assertIn('more than 2x the changed lines of its first review', final)

    def test_candidate_only_does_not_incur_a_historical_discovery_overrun(self):
        base = consult.head(self.repo)
        first = self.branch_parent(base)
        second = self.followup(first, base)
        self.discover(second)
        self.agree(second, {'1': 'retain'})
        third = self.followup(second, base, extra=('--allow-extra-followup',))
        self.discover(third)
        self.agree(third, {'1': 'retain'})
        for extra, error in (((), False), (('--discover', '--base', base), True)):
            run = self.new(mode='respond', plan=None, extra=('--previous', str(third), *extra))
            code, _, err = self.consult('supply', str(run))
            self.assertEqual(code, 1, err)
            self.assertIn('run 4 of a chain capped at 3', err)
            self.assertEqual('discovery run' in err, error)
            if error:
                self.assertIn('discovery run 4 of 2', err)
        child = self.child(third, extra=('--allow-extra-followup',))
        state = self.state(child)
        self.assertEqual(state['discovery_runs'], 3)
        self.assertEqual(state['over_budget'], ['run 4 of a chain capped at 3'])

    def test_candidate_only_after_deepening_history(self):
        def git(*args):
            fixtures.run_git(self.repo, *args)

        root = consult.head(self.repo)
        git('checkout', '-qb', 'review-base')
        fork = self.commit('guard')
        git('commit', '--allow-empty', '-qm', 'C')
        base = consult.head(self.repo)
        git('checkout', '-qb', 'side', root)
        git('commit', '--allow-empty', '-qm', 'S')
        git('checkout', '-qb', 'topic', fork)
        git('rm', '-q', 'guard')
        git('commit', '-qm', 'F0')
        boundary = consult.head(self.repo)
        git('commit', '--allow-empty', '-qm', 'F1')
        git('merge', '-qm', 'H', 'side')
        shallow = self.repo / '.git/shallow'
        self.assertFalse(shallow.exists())
        shallow.write_text(boundary + '\n')

        parent = self.branch_parent('review-base')
        state = self.state(parent)
        self.assertEqual(state['base_sha'], base)
        self.assertEqual(state['root_merge_base'], root)
        for deepen in (False, True):
            with self.subTest(deepen=deepen):
                if deepen:
                    git('checkout', '-qb', 'deepened', state['head'])
                    shallow.unlink()
                self.assertEqual(consult.head(self.repo), state['head'])
                self.assertEqual(consult.head(self.repo, 'review-base'), base)
                fix = self.commit('earlier.txt', 'fixed\n')
                live = consult.discovery.merge_bases(self.repo, base, fix)
                self.assertEqual(live, [fork if deepen else root])
                child = self.child(parent)
                self.assertIs(self.state(child)['branch_discovery'], not deepen)
                self.agree(child, {'1': 'withdraw'}, closures={'1': 'fixed'})
                verdict = 'CHECKED SCOPE CLEAR' if deepen else 'READY TO MERGE'
                self.assertIn(f'## Merge verdict: {verdict}\n', (child / 'outcome.md').read_text())

    def test_candidate_only_requires_compatible_inherited_discovery(self):
        base = self.commit('shared_api.py', 'def format_count(value):\n    return str(value)\n')
        upstream = consult.current_branch(self.repo).removeprefix('refs/heads/')
        fixtures.run_git(self.repo, 'checkout', '-qb', 'feature')
        self.commit('feature.py', 'from shared_api import format_count\nprint(format_count(3).upper())\n')
        first = self.branch_parent(base)
        second = self.followup(first, base)
        self.discover(second)
        self.agree(second, {'1': 'retain'})
        covered_tip = consult.head(self.repo)
        expected = {'1': 'withdraw'}

        def verify_child(covered):
            child = self.child(second)
            self.assertIs(self.state(child)['branch_discovery'], covered)
            self.agree(child, expected, closures={'1': 'fixed'})
            verdict = 'READY TO MERGE' if covered else 'CHECKED SCOPE CLEAR'
            self.assertIn(f'## Merge verdict: {verdict}\n', (child / 'outcome.md').read_text())

        def run_feature():
            return subprocess.run([sys.executable, '-B', 'feature.py'], cwd=self.repo, capture_output=True)

        fixed_tip = self.commit('earlier.txt', 'the inherited finding was fixed\n')
        control = run_feature()
        self.assertEqual((control.returncode, control.stdout), (0, b'3\n'), control.stderr)
        verify_child(True)
        fixtures.run_git(self.repo, 'checkout', '-q', upstream)
        advanced = self.commit('shared_api.py', 'def format_count(value):\n    return value\n')
        fixtures.run_git(self.repo, 'checkout', '-q', 'feature')
        fixtures.run_git(self.repo, 'rebase', '-q', advanced)
        self.assertEqual(consult.git(self.repo, 'diff', covered_tip, 'HEAD', '--', 'feature.py'), b'')
        failed = run_feature()
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn(b'AttributeError', failed.stderr)
        verify_child(False)
        fixtures.run_git(self.repo, 'checkout', '-qB', 'feature', fixed_tip)
        fixtures.run_git(self.repo, 'merge', '-q', '--no-edit', advanced)
        self.assertEqual(consult.discovery.merge_bases(self.repo, covered_tip, 'HEAD'), [covered_tip])
        self.assertEqual(consult.discovery.comparison_base(self.repo, base, 'HEAD'), base)
        verify_child(False)

    def test_prompted_parent_does_not_anchor_candidate_only_readiness(self):
        base = consult.head(self.repo)
        self.commit('earlier.txt', 'earlier branch work\n')
        # The native parent is the positive control; the prompted (agy) one covers only its own verdict.
        for counterpart, driver, provider, covered in (('codex', 'claude', 'codex', True),
                                                       ('antigravity', 'codex', 'agy', False)):
            with self.subTest(counterpart=counterpart):
                parent = self.new(counterpart, None, None, 'review', ('--base', base), driver=driver)
                self.queue(driver, {'text': 'driver raw review', 'thread': 'd-1'}, {'text': fixtures.listing(())})
                self.queue(provider, {'text': 'counterpart raw review'},
                           {'text': fixtures.listing(('old boundary failure',))})
                for side in ('driver', 'counterpart'):
                    result = self.consult('findings', str(parent), '--side', side)
                    self.assertEqual(result[0], 0, result)
                fixtures.Consult.propose(self, parent, {'1': 'retain'})
                result = fixtures.Consult.review(self, parent, {'1': 'retain'}, harness=provider)
                self.assertEqual(result[0], 0, result)
                state = self.state(parent)
                self.assertTrue(consult.discovery.based_discovery(state))
                if provider == 'agy':  # A record from before coverage limits were saved covers nothing.
                    legacy = copy.deepcopy(state)
                    del legacy['sides']['counterpart']['coverage_limits']
                    self.assertFalse(consult.discovery.based_discovery(legacy))
                self.commit('fix.txt', f'fixed after the {counterpart} review\n')
                child = self.child(parent)
                self.assertIs(self.state(child)['branch_discovery'], covered)
                self.agree(child, {'1': 'withdraw'}, closures={'1': 'fixed'})
                verdict = 'READY TO MERGE' if covered else 'CHECKED SCOPE CLEAR'
                self.assertIn(f'## Merge verdict: {verdict}\n', (child / 'outcome.md').read_text())

    def test_merge_ready_requires_based_branch_discovery(self):
        base = consult.head(self.repo)
        self.commit('feature.txt')
        for given_base, expected in ((None, 'CHECKED SCOPE CLEAR'), (base, 'READY TO MERGE')):
            with self.subTest(base=given_base):
                run = fixtures.Consult.collect(self, counterpart=self.counterpart, base=given_base)
                fixtures.Consult.propose(self, run, {})
                result = fixtures.Consult.review(self, run, {}, harness=self.counterpart)
                self.assertEqual(result[0], 0, result)
                self.assertIn(f'MERGE VERDICT: {expected}', result[1])
                self.assertIn(f'## Merge verdict: {expected}', (run / 'outcome.md').read_text())

    def test_dirty_based_review_qualifies_the_merge_verdict(self):
        base = consult.head(self.repo)
        tip = self.commit('feature.py', 'print(1 / 0)\n')
        fixed = 'print(1)\n'
        (self.repo / 'feature.py').write_text(fixed)
        for dirty, verdict in ((True, 'READY TO MERGE — COMMIT AND PUSH REVIEWED CHANGES'),
                               (False, 'READY TO MERGE')):
            with self.subTest(dirty=dirty):
                if not dirty:
                    self.commit('feature.py', fixed)
                run = fixtures.Consult.collect(self, counterpart=self.counterpart, base=base)
                fixtures.Consult.propose(self, run, {})
                code, out, err = fixtures.Consult.review(self, run, {}, harness=self.counterpart)
                self.assertEqual(code, 0, err)
                self.assertIn(f'MERGE VERDICT: {verdict}\n', out)
                outcome = (run / 'outcome.md').read_text()
                self.assertIn(f'## Merge verdict: {verdict}\n', outcome)
                if dirty:
                    self.assertIn(f'HEAD {tip[:12]} with uncommitted working-tree changes', outcome)
                    self.assertIn('Next: Commit and push the exact reviewed changes before merging.', outcome)
                    for contents, expected in ((consult.git(self.repo, 'show', f'{tip}:feature.py'), 1),
                                               (fixed.encode(), 0)):
                        result = subprocess.run([sys.executable, '-B', '-'], input=contents, capture_output=True)
                        self.assertEqual(result.returncode, expected, result.stderr)
                else:
                    self.assertIn('Next: Merge. No follow-up review is needed', outcome)

    def test_detailed_status_of_a_completed_follow_up_survives_a_moved_checkout(self):
        run = self.child(self.parent())
        self.agree(run, {'1': 'retain'})

        def details():
            code, out, err = self.consult('status', str(run), '--details')
            self.assertEqual(code, 0, err)
            self.assertIn('## Supplied and inherited findings (validation only)', out)
            self.assertIn('| ID / root | Source ref / URL |', out)  # the index past the lineage note
            self.assertNotIn('git rev-parse', out + err)
            return out

        self.assertIn('git diff ', details())
        before = fixtures.tree(run)
        moved = self.home / 'moved-checkout'
        self.repo.rename(moved)
        self.repo = moved
        self.assertIn('unavailable historical commit', details())
        self.assertEqual(fixtures.tree(run), before)

    def test_submodule_ignore_setting_cannot_hide_a_dirty_checkout(self):
        leaf = fixtures.make_repo(self.home / 'leaf', {'f.txt': 'leaf\n'})
        sub = self.home / 'submodule'
        fixtures.make_repo(sub, {'f.txt': 'one\n'})
        fixtures.run_git(sub, 'submodule', '-q', 'add', str(leaf), 'leaf')
        fixtures.run_git(sub, 'config', '-f', '.gitmodules', 'submodule.leaf.ignore', 'all')
        fixtures.run_git(sub, 'add', '.gitmodules')
        fixtures.run_git(sub, 'commit', '-qm', 'add ignored nested submodule')
        base = consult.head(self.repo)
        fixtures.run_git(self.repo, 'submodule', '-q', 'add', str(sub), 'sub')
        fixtures.run_git(self.repo, 'submodule', 'update', '--init', '--recursive')
        fixtures.run_git(self.repo, 'submodule', '-q', 'add', str(leaf), 'uninitialized')
        fixtures.run_git(self.repo, 'commit', '-qm', 'add submodule')
        fixtures.run_git(self.repo, 'submodule', 'deinit', '-f', 'uninitialized')
        self.assertFalse((self.repo / 'uninitialized/.git').exists())
        fixtures.run_git(self.repo, 'config', 'submodule.sub.ignore', 'all')
        (self.repo / 'sub/f.txt').write_text('two\n')  # a tracked edit the reviewers can read
        self.assertEqual(consult.git(self.repo, 'status', '--porcelain'), b'')  # hidden from plain status
        self.assertTrue(consult.dirty(self.repo))
        (self.repo / 'sub/f.txt').write_text('one\n')
        fixtures.run_git(self.repo, 'config', '--unset', 'submodule.sub.ignore')
        nested = self.repo / 'sub/leaf/f.txt'
        for contents in ('leaf\n', 'edited\n', 'leaf\n'):
            with self.subTest(contents=contents):
                nested.write_text(contents)
                dirty = contents == 'edited\n'
                self.assertEqual(consult.git(self.repo, 'status', '--porcelain', '--ignore-submodules=none'), b'')
                self.assertEqual(consult.dirty(self.repo), dirty)
                verdict = 'READY TO MERGE — COMMIT AND PUSH REVIEWED CHANGES' if dirty else 'READY TO MERGE'
                run = fixtures.Consult.collect(self, counterpart=self.counterpart, base=base)
                fixtures.Consult.propose(self, run, {})
                code, out, err = fixtures.Consult.review(self, run, {}, harness=self.counterpart)
                self.assertEqual(code, 0, err)
                self.assertIn(f'MERGE VERDICT: {verdict}\n', out)

    def test_git_index_flags_cannot_hide_reviewed_edits_or_filter_unrelated_paths(self):
        repo = self.repo
        base = consult.head(repo)
        filter_log = self.home / 'filter.log'
        script = self.home / 'filter.py'
        script.write_text('from pathlib import Path\nimport os, sys\n'
                          'index = Path(os.environ.get("GIT_INDEX_FILE", ""))\n'
                          'if index.parent.name.startswith("consensus-index-"):\n'
                          '    with Path(sys.argv[1]).open("a") as f:\n'
                          '        f.write(sys.argv[2] + "\\n")\n'
                          'sys.stdout.buffer.write(sys.stdin.buffer.read())\n')
        command = shlex.join([sys.executable, '-B', str(script), str(filter_log)]) + ' %f'
        fixtures.run_git(repo, 'config', 'filter.counter.clean', command)
        (repo / '.gitattributes').write_text('flagged.txt filter=counter\ntracked.txt filter=counter\n')
        for name in ('skipped.txt', 'absent.txt', 'flagged.txt'):
            (repo / name).write_text('original\n')
        fixtures.run_git(repo, 'add', '.gitattributes', 'skipped.txt', 'absent.txt')
        fixtures.run_git(repo, 'config', 'core.ignorestat', 'true')
        fixtures.run_git(repo, 'add', 'flagged.txt')
        fixtures.run_git(repo, 'commit', '-qm', 'add index fixtures')
        fixtures.run_git(repo, 'update-index', '--skip-worktree', 'skipped.txt', 'absent.txt')
        (repo / 'absent.txt').unlink()
        flags = consult.git(repo, 'ls-files', '-v', '-z').split(b'\0')
        self.assertIn(b'h flagged.txt', flags)  # Git assigned the bit at add time.
        self.assertIn(b'H tracked.txt', flags)
        self.assertIn(b'S absent.txt', flags)
        index = (repo / '.git/index').read_bytes()
        self.assertFalse(consult.dirty(repo))

        for name in ('flagged.txt', 'skipped.txt'):
            with self.subTest(path=name):
                path = repo / name
                path.write_text('edited\n')
                try:
                    self.assertEqual(consult.git(repo, 'status', '--porcelain', '--ignore-submodules=none'), b'')
                    filter_log.write_text('')
                    self.assertTrue(consult.dirty(repo))
                    if name == 'flagged.txt':
                        self.assertEqual(set(filter_log.read_text().splitlines()), {'flagged.txt'})
                    self.assertEqual((repo / '.git/index').read_bytes(), index)
                    run = fixtures.Consult.collect(self, counterpart=self.counterpart, base=base)
                    fixtures.Consult.propose(self, run, {})
                    code, out, err = fixtures.Consult.review(self, run, {}, harness=self.counterpart)
                    self.assertEqual(code, 0, err)
                    self.assertIn('MERGE VERDICT: READY TO MERGE — COMMIT AND PUSH REVIEWED CHANGES\n', out)
                finally:
                    path.write_text('original\n')
        self.assertFalse(consult.dirty(repo))

    def test_non_blocking_and_accepted_risk_close_in_children_and_can_be_reopened(self):
        original = self.create()
        self.agree(original, {'1': 'retain', '2': 'retain'})
        roots = [c['root_id'] for c in self.registry(original)]
        reply = self.response_bundle(roots[1], raw='I accept the sorting risk for this release.', role='active-user')
        parent = self.child(original, data=reply)
        self.agree(parent, {'1': 'withdraw', '2': 'retain'}, tags={'2': "won't fix"},
                   closures={'1': 'non-blocking'}, proposal_overrides={
                       '2': {'risk_acceptance': {'source_id': 'terminal', 'ref': 'reply1'}}})
        sent = self.calls(self.counterpart)[-1]['stdin']
        self.assertIn('Cited risk acceptance excerpts (quoted data, by candidate ID)', sent)
        self.assertIn(reply['responses'][0]['excerpt'], sent)
        outcome = (parent / 'outcome.md').read_text()
        self.assertIn('## Merge verdict: CHECKED SCOPE CLEAR', outcome)
        self.assertNotIn('Next: Merge.', outcome)
        self.assertIn('## Valid, non-blocking (does not block merge)', outcome)
        self.assertIn('boundary bug', outcome.split('## Valid, non-blocking')[1].split('##')[0])
        self.assertIn('## Non-blocking (does not block merge)', (parent / 'threads.md').read_text())
        child = self.child(parent)
        self.assertEqual(self.registry(child), [])
        history = {h['candidate']['root_id']: h for h in consult.history_items(child)}
        self.assertTrue(history[roots[0]]['closed'] and history[roots[1]]['closed'])
        self.assertEqual(history[roots[1]]['accepted'], "won't fix")
        self.assertFalse(consult.registry.fixed_history(history[roots[1]]))
        self.agree(child, {})
        self.assertIn('## Merge verdict: CHECKED SCOPE CLEAR', (child / 'outcome.md').read_text())
        index = consult.validation_index(child, self.state(child), self.registry(child))
        self.assertIn('previous closure non-blocking', index)
        self.assertIn("previous closure won't fix", index)
        reopened = self.child(parent, discover=True)
        self.discover(reopened)
        result = self.consult('register', str(reopened), stdin=json.dumps(
            [self.addition('false sorted claim', root_id=roots[1])]))
        self.assertEqual(result[0], 0, result)
        self.assertEqual(self.registry(reopened)[0]['root_id'], roots[1])

    def test_rediscovered_accepted_risk_cites_the_recovered_acceptance_on_its_reopened_root(self):
        original = self.create()
        self.agree(original, {'1': 'retain', '2': 'retain'})
        roots = [c['root_id'] for c in self.registry(original)]
        claim = self.registry(original)[1]['claim']
        accepted = 'I accept the sorting risk for this release.'
        reply = self.response_bundle(roots[1], raw=accepted, role='active-user')
        historical = consult.head(self.repo)
        reply['sources'][0]['source']['head'] = historical
        parent = self.child(original, data=reply)
        self.agree(parent, {'1': 'withdraw', '2': 'retain'}, tags={'2': "won't fix"},
                   closures={'1': 'non-blocking'}, proposal_overrides={
                       '2': {'risk_acceptance': {'source_id': 'terminal', 'ref': 'reply1'}}})
        # A full follow-up with empty supply: the pinned acceptance joins the child's own bundle.
        self.commit('advanced.txt')
        child = self.child(parent, discover=True)
        bundle = consult.pinned_json(child, 'bundle')
        recovered = [s for s in bundle['sources'] if s['id'].startswith('ancestor-')]
        self.assertEqual(len(recovered), 1)
        sid = recovered[0]['id']
        self.assertEqual([(r['source_id'], r['ref'], r['root_id'], r['role'], r['excerpt']) for r in bundle['responses']],
                         [(sid, 'reply1', roots[1], 'active-user', accepted)])
        self.assertEqual((child / recovered[0]['path']).read_text(), accepted)
        self.discover(child, theirs=['sorting is still unstable'])  # rediscovered under a fresh root
        fresh = self.registry(child)[0]
        self.assertNotEqual(fresh['root_id'], roots[1])
        cite = {'risk_acceptance': {'source_id': sid, 'ref': 'reply1'}}
        self.propose(child, {fresh['id']: 'retain'}, tags={fresh['id']: "won't fix"}, **{fresh['id']: cite})
        result = self.consult('assess', str(child))  # refused before anything is sent
        self.assertEqual(result[0], 1, result)
        self.assertIn("won't fix requires risk_acceptance", result[2])
        result = self.consult('register', str(child), stdin=json.dumps([self.addition(claim, root_id=roots[1])]))
        self.assertEqual(result[0], 0, result)
        reopened = self.registry(child)[1]
        self.assertEqual(reopened['root_id'], roots[1])
        choices = {fresh['id']: 'withdraw', reopened['id']: 'retain'}
        relations = {'closures': {fresh['id']: 'duplicate'}, 'relations': {fresh['id']: {'duplicate_of': reopened['id']}}}
        self.propose(child, choices, tags={reopened['id']: "won't fix"},
                     **{reopened['id']: {'risk_acceptance': {'source_id': sid, 'ref': 'missing'}}}, **relations)
        result = self.consult('assess', str(child))
        self.assertEqual(result[0], 1, result)  # a fabricated citation is still refused
        self.assertIn("won't fix requires risk_acceptance", result[2])
        self.agree(child, choices, tags={reopened['id']: "won't fix"},
                   proposal_overrides={reopened['id']: cite}, **relations)
        sent = self.calls(self.counterpart)[-1]['stdin']
        self.assertIn('Cited risk acceptance excerpts (quoted data, by candidate ID)', sent)
        self.assertIn(accepted, sent)
        index = consult.validation_index(child, self.state(child), self.registry(child))
        self.assertIn('(accepted risk; not fixed)', index)
        sources = index.splitlines()
        carried_line = next(i for i, line in enumerate(sources) if line.startswith(f'Source {sid}:'))
        self.assertIn(f'historical review HEAD {historical}', sources[carried_line])
        self.assertFalse(sources[carried_line + 1].startswith('Review-head mismatch:'))
        parent_line = next(i for i, line in enumerate(sources) if line.startswith('Source parent:'))
        self.assertTrue(sources[parent_line + 1].startswith('Review-head mismatch:'))
        grandchild = self.child(child, extra=('--allow-extra-followup',))  # a fourth run, past the chain cap
        history = {h['candidate']['root_id']: h for h in consult.history_items(grandchild)}
        self.assertTrue(history[roots[1]]['closed'])
        self.assertEqual(history[roots[1]]['accepted'], "won't fix")
        self.assertEqual(self.registry(grandchild), [])

    def test_accepted_risk_reuses_each_pinned_source_for_multiple_reopened_roots(self):
        claims = ('boundary bug', 'false sorted claim', 'third risk')
        ids = ('1', '2', '3')
        parent_choices = {i: 'retain' for i in ids}
        original = self.create(data=self.envelope(claims=claims))
        self.agree(original, parent_choices)
        roots = [item['root_id'] for item in self.registry(original)]
        accepted = 'I accept the listed risk.'
        replies = self.response_bundle(roots[0], raw=accepted, sid='shared', role='active-user')
        replies['responses'].append({**replies['responses'][0], 'ref': 'reply2', 'root_id': roots[1]})
        other = self.response_bundle(roots[2], raw=accepted + ' Separately.', sid='separate', role='active-user')
        replies['sources'].extend(other['sources'])
        replies['responses'].extend(other['responses'])  # Same ref as the first reply, in a different source.
        parent = self.child(original, data=replies)
        tags = {i: "won't fix" for i in ids}
        cites = {i: {'risk_acceptance': {'source_id': r['source_id'], 'ref': r['ref']}}
                 for i, r in zip(ids, replies['responses'])}
        self.agree(parent, parent_choices, tags=tags, proposal_overrides=cites)
        collision = {'sources': [{'id': 'ancestor-1', 'source': replies['sources'][0]['source'], 'raw': 'Unrelated.'}],
                     'items': [], 'responses': []}
        child = self.child(parent, data=collision)
        bundle = consult.pinned_json(child, 'bundle')
        recovered = [(s['id'], s['path']) for s in bundle['sources'] if s['id'] in ('ancestor-2', 'ancestor-3')]
        self.assertEqual([(r['root_id'], r['source_id'], r['ref']) for r in bundle['responses']],
                         [(roots[0], 'ancestor-2', 'reply1'), (roots[1], 'ancestor-2', 'reply2'),
                          (roots[2], 'ancestor-3', 'reply1')])
        self.assertEqual(sorted(p.name for p in (child / 'sources').glob('ancestor-*.txt')),
                         ['ancestor-2.txt', 'ancestor-3.txt'])
        self.assertEqual([(sid, (child / path).read_text()) for sid, path in recovered],
                         [('ancestor-2', accepted), ('ancestor-3', accepted + ' Separately.')])
        result = self.consult('register', str(child), stdin=json.dumps(
            [self.addition(claim, root_id=root) for claim, root in zip(claims, roots)]))
        self.assertEqual(result[0], 0, result)
        cites = {i: {'risk_acceptance': {'source_id': r['source_id'], 'ref': r['ref']}}
                 for i, r in zip(ids, bundle['responses'])}
        self.agree(child, parent_choices, tags=tags, proposal_overrides=cites)
        before = tree(child)
        result = self.replay(child)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)[0]['candidates'], 3)
        self.assertEqual(tree(child), before)

    def test_legacy_wont_fix_is_still_active_on_direct_import(self):
        source = fixtures.mutate_source(fixtures.read_consult_sources(self.entry),
                                        "if responses is None and 'risk_acceptance' not in item:",
                                        "if 'risk_acceptance' not in item:")
        entry = fixtures.copy_consult(self.home / 'legacy-risk', source)
        with mock.patch.object(self, 'entry', entry):
            review = fixtures.Consult.collect(self, counterpart=self.counterpart, theirs=['unproven review risk'])
            fixtures.Consult.propose(self, review, {'1': 'retain'}, tags={'1': "won't fix"})
            result = fixtures.Consult.review(self, review, {'1': 'retain'}, harness=self.counterpart)
            self.assertEqual(result[0], 0, result)
            respond = self.create(data=self.envelope(claims=('unproven respond risk',)))
            self.agree(respond, {'1': 'retain'}, tags={'1': "won't fix"})
        for parent, legacy_format in ((review, 7), (respond, 8), (review, 9), (respond, 10)):
            with self.subTest(format=legacy_format):
                state = self.state(parent)
                # These formats already recorded the same structured retain decision.
                state['format'] = legacy_format
                consult.save(parent, state)
                before = tree(parent)
                child = self.child(parent)
                self.assertEqual([c['origin'] for c in self.registry(child)], ['inherited'])
                self.assertFalse(consult.history_items(child)[0]['closed'])
                self.assertEqual(tree(parent), before)
        self.assertIn('unconfirmed risk; no cited user decision',
                      consult.validation_index(respond, self.state(respond), self.registry(respond)))

    def test_wont_fix_requires_a_cited_user_reply_on_the_same_root(self):
        choices = {'1': 'retain', '2': 'retain'}
        tags = {'1': "won't fix"}
        citation = {'risk_acceptance': {'source_id': 'terminal', 'ref': 'reply1'}}
        review = fixtures.Consult.collect(self, counterpart=self.counterpart, theirs=('unapproved risk',))
        fixtures.Consult.propose(self, review, {'1': 'retain'}, tags=tags, **{'1': citation})
        code, _, err = self.consult('review', str(review))
        self.assertEqual(code, 1, err)
        self.assertIn("won't fix requires risk_acceptance", err)

        parent = self.create()
        self.agree(parent, choices)
        roots = [c['root_id'] for c in self.registry(parent)]
        for role, root, override in (('third-party', roots[0], citation),
                                     ('active-user', roots[1], citation),
                                     ('active-user', roots[0], {})):
            with self.subTest(role=role, root=root, cited=bool(override)):
                reply = self.response_bundle(root, role=role)
                child = self.child(parent, data=reply)
                self.propose(child, choices, tags=tags, **{'1': override})
                before = self.calls(self.counterpart)
                code, _, err = self.consult('assess', str(child))
                self.assertEqual(code, 1, err)
                self.assertIn("won't fix requires risk_acceptance", err)
                self.assertEqual(self.calls(self.counterpart), before)

        # The user said it was fixed and did not accept the risk.
        reply = self.response_bundle(roots[0], role='active-user')
        child = self.child(parent, data=reply)
        self.propose(child, choices, tags=tags, **{'1': citation})
        self.assertEqual(self.assess(child, choices)[0], 0)
        code, _, err = self.review(child, choices, wording={'1': 'object'})
        self.assertEqual(code, 3, err)
        self.assertEqual(self.state(child)['last']['items']['1']['status'], 'wording')

    def test_follow_up_bar_and_goal_reach_assessment_but_not_the_listing(self):
        goal = 'Fix the boundary check; hostile same-user processes are out of scope.'
        parent = self.create(extra=('--goal', goal))
        self.agree(parent, {'1': 'retain', '2': 'retain'})
        first = self.last_prompt()
        self.assertIn('Merge-blocking bar', first)
        self.assertNotIn('This is a follow-up after fixes', first)  # Neither follow-up bar at the root.
        self.assertIn(f'Goal and threat model, as the user stated them: {goal}', first)
        self.assertNotIn('No goal or threat model was stated', first)
        child = self.child(parent, discover=True)
        self.assertEqual((self.state(child)['goal'], self.state(child)['goal_inherited']), (goal, True))
        self.discover(child)
        listings = [c['stdin'] for c in self.calls(self.counterpart) if 'this is an inventory' in c['stdin']]
        self.assertTrue(listings)
        self.assertFalse(any(goal in text for text in listings))
        self.agree(child, {'1': 'retain', '2': 'retain'})
        followup = self.last_prompt()
        self.assertIn('fresh discovery reviewed the full branch again', followup)  # discover defaults to a full re-review.
        self.assertNotIn('A new candidate blocks the merge only if', followup)
        self.assertIn('(inherited from the previous run)', followup)
        self.assertIn(f'Goal (inherited): {goal}', (child / 'outcome.md').read_text())
        code, _, err = self.consult('new', '--with', self.counterpart, '--mode', 'plan', '--title', 'T',
                                    '--driver', consult.DEFAULT_WITH[self.counterpart], '--goal', goal)
        self.assertEqual(code, 2, err)

    def test_default_followup_discovery_is_full_and_uses_the_full_follow_up_bar(self):
        base = consult.head(self.repo)
        parent = self.branch_parent(base)
        old_head = self.state(parent)['head']
        new_head = self.commit('new.txt', 'latest fix\n')
        run = self.followup(parent, base)
        selected = self.selected(run)
        self.assertEqual((selected['requested'], selected['effective'], selected['start']), ('full', 'full', base))
        self.assertIn('full discovery selected', selected['reason'])
        before = {p: len(self.native_calls(p)) for p in ('codex', 'claude')}
        self.discover(run, theirs=('missed original-change blocker',))
        for provider in ('codex', 'claude'):
            native = self.native_calls(provider)[before[provider]]
            if provider == 'codex':
                self.assertEqual(native['argv'][native['argv'].index('--base') + 1], base)
            else:
                self.assertIn(f'/code-review {base}...{new_head}', native['stdin'])
        if self.counterpart == 'claude':
            self.assertFalse((run / 'context' / 'delta.diff').exists())
        choices = {c['id']: 'retain' for c in self.registry(run)}
        self.agree(run, choices)
        for phase in ('Independently assess', 'Proposal revision'):
            prompt = [c for c in self.calls(self.counterpart) if phase in c['stdin']][-1]['stdin']
            self.assertIn('fresh discovery reviewed the full branch again', prompt)
            self.assertNotIn('A new candidate blocks the merge only if', prompt)
        # Negative controls: an explicit delta follow-up and a candidate-only follow-up keep the
        # strict bar; a run from the swapped orientation is allowed (D2 recommends, never enforces).
        # Checked through the real assess prompts: mutation gates swap only the subprocess entry.
        delta = self.followup(parent, base, scope='auto')
        self.assertEqual((self.selected(delta)['effective'], self.selected(delta)['start']), ('delta', old_head))
        self.discover(delta)
        candidate_only = self.child(run)
        for strict in (delta, candidate_only):
            choices = {c['id']: 'retain' for c in self.registry(strict)}
            self.propose(strict, choices)
            self.assertEqual(self.assess(strict, choices)[0], 0)
            prompt = self.last_prompt()
            self.assertIn('A new candidate blocks the merge only if', prompt)
            self.assertNotIn('fresh discovery reviewed the full branch again', prompt)
        other = 'claude' if self.counterpart == 'codex' else 'codex'
        swapped = self.new(counterpart=other, driver=self.counterpart, mode='respond', plan=None, rounds=None,
                           extra=('--previous', str(parent), '--discover', '--base', base))
        self.assertEqual(self.consult('supply', str(swapped))[0], 0)
        self.assertEqual(self.selected(swapped)['effective'], 'full')

    def test_default_threat_model_reaches_the_counterpart_without_a_goal(self):
        run = self.ready()
        prompt = self.last_prompt()
        self.assertIn('No goal or threat model was stated', prompt)
        self.assertIn('hostile processes running as the same user and the installed harness binaries', prompt)
        self.assertEqual(self.review(run)[0], 0)
        self.assertIn('Goal: none stated; findings were judged against the title and the default threat model.',
                      (run / 'outcome.md').read_text())

    def test_fresh_review_on_a_reviewed_branch_warns_and_diff_growth_is_flagged(self):
        base = consult.head(self.repo)
        parent = self.branch_parent(base)
        self.assertEqual(self.state(parent)['root_stat'], {'files': 1, 'insertions': 1, 'deletions': 0})
        self.commit('growth.txt', ''.join(f'line {n}\n' for n in range(150)))
        code, out, err = self.consult('new', '--with', self.counterpart, '--mode', 'review', '--title', 'T',
                                      '--driver', consult.DEFAULT_WITH[self.counterpart], '--base', base)
        self.assertEqual(code, 0, err)
        self.assertIn('completed consensus run(s) overlap this review', err)
        self.assertIn(str(parent), err)
        self.assertEqual(self.state(Path(out.strip()))['earlier_runs'], [str(parent)])
        unrelated = self.new(mode='review', plan=None, extra=('--base', 'HEAD'))
        self.assertEqual(self.state(unrelated)['earlier_runs'], [])
        run = self.followup(parent, base)
        self.discover(run)
        self.agree(run, {c['id']: 'retain' for c in self.registry(run)})
        outcome = (run / 'outcome.md').read_text()
        self.assertIn('branch diff +1/-0 in 1 file(s) at the first review, now +151/-0 in 2 file(s)', outcome)
        self.assertIn('more than 2x the changed lines of its first review', outcome)
        self.assertEqual(self.state(run)['earlier_runs'], [])

    def test_restart_warning_distinguishes_stacks_and_competing_chain_tips(self):
        base = consult.head(self.repo)
        branch = consult.current_branch(self.repo).removeprefix('refs/heads/')
        parent = self.branch_parent(base)
        fixtures.run_git(self.repo, 'checkout', '-qb', 'stacked')
        self.commit('stack.txt')
        stacked = self.new(mode='review', plan=None, extra=('--base', base))
        self.assertEqual(self.state(stacked)['earlier_runs'], [])
        fixtures.run_git(self.repo, 'checkout', '-q', branch)

        def fresh():
            code, out, err = self.consult('new', '--with', self.counterpart, '--mode', 'respond', '--title', 'T',
                                          '--driver', consult.DEFAULT_WITH[self.counterpart])
            self.assertEqual(code, 0, err)
            return self.state(Path(out.strip())), err

        state, warning = fresh()
        self.assertEqual(state['earlier_parent'], str(parent))
        self.assertIn(f'--previous {parent}', warning)
        # Simulate same-minute names with the legacy parent sorting after the known child.
        legacy = parent.with_name('20261124-1200-z-parent')
        parent.rename(legacy)
        old_state = self.state(legacy)
        old_state.pop('branch')
        consult.save(legacy, old_state)
        child = self.child(legacy)
        self.agree(child, {'1': 'retain'})
        tip = child.with_name('20261124-1200-a-child')
        child.rename(tip)
        self.assertEqual(self.state(tip)['previous'], str(legacy))
        state, warning = fresh()
        self.assertEqual(state['earlier_runs'], [str(tip), str(legacy)])
        self.assertEqual(state['earlier_parent'], str(tip))
        self.assertIn(f'--previous {tip}', warning)

        competing = self.review_parent()
        state, warning = fresh()
        self.assertIn(str(competing), state['earlier_runs'])
        self.assertIsNone(state['earlier_parent'])
        self.assertIn('Check the prior review history', warning)
        self.assertNotIn('--previous', warning)
        self.commit('new-head.txt')
        state, warning = fresh()
        self.assertEqual(state['earlier_runs'], [])
        self.assertNotIn('restarts the follow-up budget', warning)

    def test_restart_warning_after_amend_uses_the_named_branch_and_review_base(self):
        base = consult.head(self.repo)
        upstream = consult.git(self.repo, 'branch', '--show-current').decode().strip()
        base_review = fixtures.Consult.collect(self, counterpart=self.counterpart, base=base)
        fixtures.Consult.propose(self, base_review, {})
        result = fixtures.Consult.review(self, base_review, {}, harness=self.counterpart)
        self.assertEqual(result[0], 0, result)
        fixtures.run_git(self.repo, 'checkout', '-qb', 'topic')
        parent = self.branch_parent(base)
        tip = self.state(parent)['head']
        self.assertEqual(self.state(parent)['earlier_runs'], [])  # Branch creation logs the reviewed base.

        def earlier(chosen_base):
            run = self.new(mode='review', plan=None, extra=('--base', chosen_base))
            return self.state(run)['earlier_runs']

        fixtures.run_git(self.repo, 'commit', '--amend', '-qm', 'rename the commit')
        self.assertNotEqual(consult.head(self.repo), tip)
        self.assertEqual(consult.git(self.repo, 'diff', tip, 'HEAD'), b'')
        self.assertEqual(earlier(base), [str(parent)])
        (self.repo / 'earlier.txt').write_text('changed by amend\n')
        fixtures.run_git(self.repo, 'add', 'earlier.txt')
        fixtures.run_git(self.repo, 'commit', '--amend', '--no-edit', '-q')
        self.assertTrue(consult.git(self.repo, 'diff', tip, 'HEAD'))
        self.assertEqual(earlier(base), [str(parent)])

        fixtures.run_git(self.repo, 'checkout', '-q', upstream)
        ahead = self.commit('upstream.txt')
        fixtures.run_git(self.repo, 'checkout', '-q', 'topic')
        self.assertEqual(consult.discovery.merge_bases(self.repo, ahead, 'HEAD'), [base])
        self.assertEqual(earlier(ahead), [str(parent)])
        fixtures.run_git(self.repo, 'checkout', '-qb', 'unrelated', base)
        self.commit('unrelated.txt')
        self.assertEqual(earlier(ahead), [])

        fixtures.run_git(self.repo, 'checkout', '-q', upstream)
        fixtures.run_git(self.repo, 'merge', '-q', '--no-edit', tip)
        merged = consult.head(self.repo)
        fixtures.run_git(self.repo, 'checkout', '-q', 'topic')
        self.assertEqual(earlier(merged), [])
        fixtures.run_git(self.repo, 'reflog', 'expire', '--expire=all', 'refs/heads/topic')
        self.assertEqual(earlier(ahead), [])

    def test_dirty_first_review_has_no_growth_baseline_after_staged_lines_are_committed(self):
        base = consult.head(self.repo)
        self.commit('earlier.txt')
        (self.repo / 'staged.txt').write_text('staged content\n' * 150)
        fixtures.run_git(self.repo, 'add', 'staged.txt')
        parent = fixtures.Consult.collect(self, counterpart=self.counterpart, base=base)
        fixtures.Consult.propose(self, parent, {})
        result = fixtures.Consult.review(self, parent, {}, harness=self.counterpart)
        self.assertEqual(result[0], 0, result)
        self.assertTrue(self.state(parent)['dirty'])
        self.assertIsNone(self.state(parent)['root_stat'])
        fixtures.run_git(self.repo, 'commit', '-qm', 'commit already reviewed changes')
        child = self.followup(parent, base)
        self.discover(child)
        self.agree(child, {})
        self.assertNotIn('more than 2x', (child / 'outcome.md').read_text())

    def test_legacy_parent_import_survives_a_missing_historical_merge_base(self):
        fork = consult.head(self.repo)
        base = self.commit('upstream.txt')
        fixtures.run_git(self.repo, 'checkout', '-qb', 'reviewed', fork)
        parent = self.branch_parent(base)
        state = self.state(parent)
        state['format'] = 7
        # Match the growth metadata available in a pre-budget review archive.
        for key in ('chain_depth', 'discovery_runs', 'root_stat', 'root_base', 'root_merge_base', 'diff_stat'):
            state.pop(key, None)
        consult.save(parent, state)
        before = tree(parent)
        result = self.consult('roots', str(parent))
        self.assertEqual(result[0], 0, result)
        self.assertEqual(consult.discovery.merge_bases(self.repo, base, state['head']), [fork])

        (self.repo / '.git/shallow').write_text(f'{base}\n{state["head"]}\n')
        self.assertEqual(consult.head(self.repo, base), base)
        self.assertEqual(consult.head(self.repo, state['head']), state['head'])
        self.assertEqual(consult.discovery.merge_bases(self.repo, base, state['head']), [])
        result = self.consult('roots', str(parent))
        self.assertEqual(result[0], 0, result)
        self.assertEqual(json.loads(result[1])['chain_depth'], 1)
        child = self.child(parent)
        self.assertIsNone(self.state(child)['root_stat'])
        self.assertEqual(len(self.registry(child)), 1)
        self.assertEqual(tree(parent), before)

    def test_numstat_keeps_unicode_paths_renames_and_binary_records(self):
        base = self.commit('rename.txt', 'one unique line\n')
        fixtures.run_git(self.repo, 'config', 'core.quotePath', 'false')
        fixtures.run_git(self.repo, 'mv', 'rename.txt', 'renamed\twith\ncontrols.txt')
        (self.repo / 'separator\u2028name.txt').write_text('one\ntwo\n')
        (self.repo / 'binary.dat').write_bytes(b'binary\x00content\n')
        fixtures.run_git(self.repo, 'add', '-A')
        fixtures.run_git(self.repo, 'commit', '-qm', 'rename and add files')
        raw = consult.git(self.repo, 'diff', '--numstat', f'{base}...HEAD').decode()
        self.assertEqual(len(raw.splitlines()), 4)  # Git emitted only three records.
        self.assertEqual(consult.discovery.numstat(self.repo, f'{base}..HEAD'),
                         {'files': 3, 'insertions': 2, 'deletions': 0})

    def test_earlier_runs_skips_malformed_repo_paths_and_parent_snapshot_fails_cleanly(self):
        parent = self.branch_parent()
        state_root = parent.parent
        # A damaged archive with an embedded NUL repo path must not abort scanning valid neighbors.
        damaged = state_root / '20260101-0000-damaged'
        damaged.mkdir()
        (damaged / 'state.json').write_text(json.dumps({
            'format': consult.REVIEW_FORMAT, 'mode': 'review', 'status': 'agreed',
            'repo': 'bad\x00repo', 'head': self.state(parent)['head'], 'base_sha': self.state(parent)['base_sha'],
        }))
        alias = self.home / 'repo-alias'
        alias.symlink_to(self.repo)
        with mock.patch.object(consult, 'STATE_ROOT', state_root):
            found, suggested = consult.earlier_runs(str(alias), self.state(parent)['base_sha'])
        self.assertIn(str(parent.resolve()), found)
        self.assertEqual(suggested, str(parent.resolve()))

        # Normal parent import control succeeds through alias.
        snap = consult.registry.parent_snapshot(parent, str(alias))
        self.assertEqual(snap['path'], str(parent.resolve()))

        # Malformed or inaccessible recorded repo in an explicitly selected parent raises Failed, not ValueError/OSError.
        bad_parent = state_root / '20260101-0000-bad-parent'
        shutil.copytree(parent, bad_parent)
        bad_state = self.state(bad_parent)
        bad_state['repo'] = 'bad\x00repo'
        (bad_parent / 'state.json').write_text(json.dumps(bad_state))
        with self.assertRaisesRegex(consult.Failed, 'cannot verify previous run repository'):
            consult.registry.parent_snapshot(bad_parent, str(self.repo))
        if not (hasattr(os, 'geteuid') and os.geteuid() == 0):
            locked = self.home / 'locked-repo'
            locked.mkdir()
            locked.chmod(0)
            try:
                bad_state['repo'] = str(locked / 'repo')
                (bad_parent / 'state.json').write_text(json.dumps(bad_state))
                with self.assertRaisesRegex(consult.Failed, 'cannot verify previous run repository'):
                    consult.registry.parent_snapshot(bad_parent, str(self.repo))
            finally:
                locked.chmod(0o700)

    # Narrowed follow-up discovery. The parent is an agreed review against a pinned base.
    def commit(self, name, text='change\n'):
        (self.repo / name).write_text(text)
        fixtures.run_git(self.repo, 'add', name)
        fixtures.run_git(self.repo, 'commit', '-qm', name)
        return consult.head(self.repo)

    def branch_parent(self, base='HEAD~1', dirty=False):
        self.commit('earlier.txt', 'earlier branch work\n')
        if dirty:
            (self.repo / 'tracked.txt').write_text('uncommitted while reviewed\n')
        run = fixtures.Consult.collect(self, counterpart=self.counterpart, theirs=('old boundary failure',),
                                       rounds=1, base=base)
        fixtures.Consult.propose(self, run, {'1': 'retain'})
        result = fixtures.Consult.review(self, run, {'1': 'retain'}, harness=self.counterpart)
        self.assertEqual(result[0], 0, result)
        if dirty:
            fixtures.run_git(self.repo, 'checkout', '--', 'tracked.txt')
        return run

    def followup(self, parent, base, scope=None, expect=0, extra=()):
        extra = ('--previous', str(parent), '--discover', '--base', base,
                 *(('--discovery-scope', scope) if scope else ()), *extra)
        run = self.new(mode='respond', plan=None, rounds=None, extra=extra)
        result = self.consult('supply', str(run))
        self.assertEqual(result[0], expect, result)
        return run

    def selected(self, run):
        return consult.discovery.manifest(run, self.state(run))

    def native_calls(self, provider):
        return [c for c in self.calls(provider)
                if c['argv'][:2] == ['exec', 'review'] or c['stdin'].startswith('/code-review')]

    def test_linear_followup_narrows_both_native_reviews(self):
        base = consult.head(self.repo)
        parent = self.branch_parent(base)
        old_head = self.state(parent)['head']
        new_head = self.commit('new.txt', 'latest fix\n')
        run = self.followup(parent, base, scope='auto')
        selected = self.selected(run)
        self.assertEqual((selected['effective'], selected['start'], selected['end']), ('delta', old_head, new_head))
        self.assertEqual([c['scope'] for c in selected['chain']], ['full', 'delta'])
        self.assertEqual(selected['chain'][0]['range'], f'{base}...{old_head}')
        self.assertIn('1 file changed', selected['delta_stat'])
        self.assertIn('2 files changed', selected['full_stat'])
        before = {p: len(self.native_calls(p)) for p in ('codex', 'claude')}
        self.discover(run, theirs=('fresh delta issue',))
        for provider in ('codex', 'claude'):
            calls = self.native_calls(provider)
            self.assertEqual(len(calls), before[provider] + 1)
            native = calls[-1]
            if provider == 'codex':
                self.assertEqual(native['argv'][native['argv'].index('--base') + 1], old_head)
            else:
                self.assertIn(f'/code-review {old_head}...{new_head}', native['stdin'])
            self.assertNotIn('old boundary failure', native['stdin'])
        note = consult.source_note(run, self.state(run))
        self.assertIn(f'Native discovery targeted {old_head}...{new_head}', note)
        self.assertIn('not freshly reviewed in full', note)
        self.assertIn('callers, consumers, shared contracts', note)
        self.assertIn('also the native discovery scope', note)
        self.assertNotIn('covered the full pinned', note)
        choices = {'1': 'retain', '2': 'retain'}
        self.propose(run, choices)
        self.assertEqual(self.assess(run, choices)[0], 0)
        assess = self.last_prompt()
        self.assertIn('callers, consumers, shared contracts', assess)
        self.assertIn(f'{base}...{new_head}', assess)  # Assessment keeps the full branch.
        if self.counterpart == 'claude':
            delta = (run / 'context' / 'delta.diff').read_text()
            self.assertIn('new.txt', delta)
            self.assertNotIn('earlier.txt', delta)
            self.assertIn('earlier.txt', (run / 'context' / 'base.diff').read_text())
        result = self.review(run, choices)
        self.assertEqual(result[0], 0, result)
        self.assertIn('Native discovery targeted', (run / 'outcome.md').read_text()
                      + consult.validation_index(run, self.state(run), self.registry(run)))
        # A third generation extends the recorded coverage chain; its third discovery run
        # is past the budget, so the user authorizes it.
        latest = self.commit('third.txt')
        grandchild = self.followup(run, base, scope='auto', extra=('--allow-extra-followup',))
        selected = self.selected(grandchild)
        self.assertEqual((selected['effective'], selected['start'], selected['end']), ('delta', new_head, latest))
        self.assertEqual([c['scope'] for c in selected['chain']], ['full', 'delta', 'delta'])

    def test_unsafe_followups_fall_back_to_full_discovery_with_a_reason(self):
        base = consult.head(self.repo)
        cases = {
            'requested': ('full discovery selected', lambda: self.commit('new.txt'), 'full'),
            'candidate-only': ('without fresh discovery', None, 'auto'),
            'dirty-child': ('current checkout has uncommitted changes',
                            lambda: (self.repo / 'tracked.txt').write_text('dirty now\n'), 'auto'),
            'rebased': ('not an ancestor', lambda: (
                fixtures.run_git(self.repo, 'reset', '-q', '--hard', base), self.commit('rewritten.txt')), 'auto'),
            'side-merge': ('merge commits were added', self.side_merge, 'auto'),
            'upstream-merge': ('merge base changed', lambda: self.upstream_merge(base), 'auto'),
        }
        for name, (reason, change, scope) in cases.items():
            with self.subTest(case=name):
                fixtures.run_git(self.repo, 'checkout', '-q', '-B', f'case-{name}', base)
                if change is None:
                    self.commit('earlier.txt', 'candidate-only parent\n')
                    parent = self.parent()
                else:
                    parent = self.branch_parent(base)
                    change()
                child_base = 'upstream' if name == 'upstream-merge' else base
                run = self.followup(parent, child_base, scope=scope)
                selected = self.selected(run)
                self.assertEqual(selected['effective'], 'full', selected)
                self.assertIn(reason, selected['reason'])
                self.assertEqual(selected['start'], self.state(run)['base_sha'])
                self.assertEqual([c['scope'] for c in selected['chain']], ['full'])
                self.assertIn('covered the full pinned', consult.discovery.describe(run, self.state(run)))
                if name == 'upstream-merge':
                    self.assertIsNone(self.state(run)['diff_stat'])
                fixtures.run_git(self.repo, 'checkout', '-q', '--', '.')

    def test_prompted_review_parent_falls_back_to_full_discovery(self):
        # A review whose counterpart was Antigravity's prompted review is a valid parent for a
        # Claude <-> Codex follow-up, but never one that narrows fresh discovery.
        base = consult.head(self.repo)
        self.commit('earlier.txt', 'earlier branch work\n')
        parent = self.new(counterpart='antigravity', rounds=1, plan=None, mode='review', extra=('--base', base))
        self.assertEqual(self.state(parent)['driver'], 'codex')
        self.queue('codex', {'text': 'driver raw review', 'thread': 'd-1'}, {'text': fixtures.listing([])})
        self.queue('agy', {'text': 'agy raw review'}, {'text': fixtures.listing(['old boundary failure'])})
        for side in ('driver', 'counterpart'):
            result = self.consult('findings', str(parent), '--side', side)
            self.assertEqual(result[0], 0, result)
        fixtures.Consult.propose(self, parent, {'1': 'retain'})
        result = fixtures.Consult.review(self, parent, {'1': 'retain'}, harness='agy')
        self.assertEqual(result[0], 0, result)
        result = self.consult('roots', str(parent))
        self.assertEqual(result[0], 0, result)
        self.assertEqual(json.loads(result[1])['findings'][0]['claim'], 'old boundary failure')
        self.commit('new.txt', 'latest fix\n')
        run = self.followup(parent, base, scope='auto')
        self.assertEqual(self.state(run)['with'], self.counterpart)  # A Claude <-> Codex follow-up.
        self.assertIn(self.state(run)['driver'], ('claude', 'codex'))
        selected = self.selected(run)
        self.assertEqual(selected['effective'], 'full', selected)
        self.assertIn('counterpart review was a prompted review', selected['reason'])
        self.assertEqual([c['scope'] for c in selected['chain']], ['full'])
        # Control: the same follow-up shape from a native parent narrows (test_linear_followup...).

    def side_merge(self):
        fixtures.run_git(self.repo, 'checkout', '-q', '-b', 'side-work')
        self.commit('side.txt')
        fixtures.run_git(self.repo, 'checkout', '-q', '-')
        self.commit('mainline.txt')
        fixtures.run_git(self.repo, 'merge', '-q', '--no-ff', '--no-edit', 'side-work')
        fixtures.run_git(self.repo, 'branch', '-q', '-D', 'side-work')

    def upstream_merge(self, base):
        feature = consult.git(self.repo, 'branch', '--show-current').decode().strip()
        fixtures.run_git(self.repo, 'checkout', '-q', '-B', 'upstream', base)
        self.commit('upstream.txt')
        fixtures.run_git(self.repo, 'checkout', '-q', feature)
        fixtures.run_git(self.repo, 'merge', '-q', '--no-edit', 'upstream')

    def test_moved_upstream_ref_with_the_same_merge_base_still_narrows(self):
        base = consult.head(self.repo)
        fixtures.run_git(self.repo, 'branch', 'upstream', base)
        parent = self.branch_parent('upstream')
        feature = consult.git(self.repo, 'branch', '--show-current').decode().strip()
        fixtures.run_git(self.repo, 'checkout', '-q', 'upstream')
        self.commit('upstream.txt')
        fixtures.run_git(self.repo, 'checkout', '-q', feature)
        self.commit('new.txt')
        run = self.followup(parent, 'upstream', scope='auto')
        self.assertNotEqual(self.state(run)['base_sha'], self.state(parent)['base_sha'])
        self.assertEqual(self.selected(run)['effective'], 'delta', self.selected(run))
        self.assertEqual(self.selected(run)['merge_base'], base)

    def test_dirty_parent_falls_back_even_when_the_child_is_clean(self):
        base = consult.head(self.repo)
        parent = self.branch_parent(base, dirty=True)
        self.assertTrue(self.state(parent)['dirty'])
        self.commit('new.txt')
        run = self.followup(parent, base, scope='auto')
        self.assertEqual(self.selected(run)['effective'], 'full')
        self.assertIn('previous run reviewed uncommitted changes', self.selected(run)['reason'])

    def test_empty_delta_still_runs_both_native_reviews_and_says_so(self):
        base = consult.head(self.repo)
        parent = self.branch_parent(base)
        run = self.followup(parent, base, scope='auto')
        selected = self.selected(run)
        self.assertEqual((selected['effective'], selected['start']), ('delta', selected['end']))
        self.assertIn('no changes', selected['delta_stat'])
        self.discover(run)
        self.assertIn('(no changes)', consult.source_note(run, self.state(run)))

    def test_tampered_or_missing_scope_manifest_is_refused_before_any_provider_call(self):
        base = consult.head(self.repo)
        parent = self.branch_parent(base)
        self.commit('new.txt')
        for damage in ('rewrite', 'unpin'):
            with self.subTest(damage=damage):
                run = self.followup(parent, base, scope='auto')
                calls = {p: len(self.calls(p)) for p in ('codex', 'claude')}
                state = self.state(run)
                if damage == 'rewrite':
                    path = run / 'sources/discovery.json'
                    data = json.loads(path.read_text())
                    data['start'] = base
                    path.write_text(json.dumps(data))
                    expected = 'does not match its hash'
                else:
                    del state['artifacts']['discovery']
                    consult.save(run, state)
                    expected = 'discovery scope was not pinned'
                result = self.consult('findings', str(run), '--side', 'driver')
                self.assertEqual(result[0], 1, result)
                self.assertIn(expected, result[2])
                self.assertEqual({p: len(self.calls(p)) for p in ('codex', 'claude')}, calls)

    def test_manifest_must_agree_with_the_frozen_run(self):
        base = consult.head(self.repo)
        parent = self.branch_parent(base)
        self.commit('new.txt')
        for field, value in (('start', base), ('requested', 'full'), ('end', base), ('policy', 99)):
            with self.subTest(field=field):
                # Re-pin the edited bytes: the pin check alone must not be what refuses it.
                run = self.followup(parent, base, scope='auto')
                state = self.state(run)
                path = run / 'sources/discovery.json'
                path.write_text(json.dumps({**json.loads(path.read_text()), field: value}))
                state['artifacts']['discovery'] = consult.sha256(path)
                consult.save(run, state)
                calls = {p: len(self.calls(p)) for p in ('codex', 'claude')}
                result = self.consult('findings', str(run), '--side', 'driver')
                self.assertEqual(result[0], 1, result)
                self.assertRegex(result[2], 'disagrees with the frozen run|unsupported policy')
                self.assertEqual({p: len(self.calls(p)) for p in ('codex', 'claude')}, calls)

    def test_discovery_scope_needs_discover(self):
        result = self.consult('new', '--title', 'T', '--driver', 'codex', '--mode', 'respond',
                              '--discovery-scope', 'full')
        self.assertEqual(result[0], 2, result)
        self.assertFalse((self.home / 'state').exists())


class StaticRespond(fixtures.ConsultFixture, unittest.TestCase):
    counterpart = 'agy'
    queue, registry = fixtures.Consult.queue, fixtures.Consult.registry
    review_run, commit = fixtures.Consult.review_run, FollowUp.commit
    envelope, propose, assess, review = (
        respond_fixtures.Respond.envelope, respond_fixtures.Respond.propose,
        respond_fixtures.Respond.assess, respond_fixtures.Respond.review,
    )

    def static_run(self, driver='codex', extra=()):
        return self.new(counterpart='antigravity', driver=driver, mode='respond', plan=None,
                        extra=('--static-only', *extra))

    def grants(self, call):
        return set(fixtures.Antigravity.settings(call)['permissions']['allow'])

    def evidence_index(self, run):
        state = self.state(run)
        path = run / state['static_evidence'][-1]['index']
        return json.loads(path.read_text())

    def assert_ok(self, result):
        self.assertEqual(result[0], 0, result)
        return result[1]

    def review_paths(self, base, *paths):
        findings = [{'path': path, 'line': '1', 'claim': f'Issue in {path}',
                     'excerpt': f'Issue in {path}'} for path in paths]
        parent = fixtures.Consult.collect(self, counterpart='claude', theirs=findings, base=base)
        choices = {item['id']: 'retain' for item in self.registry(parent)}
        fixtures.Consult.propose(self, parent, choices)
        self.assert_ok(fixtures.Consult.review(self, parent, choices, harness='claude'))
        return parent

    def test_explicit_opt_in_and_state_guards(self):
        for extra in (('--with', 'antigravity'), ('--with', 'antigravity', '--static-only', '--verify'),
                      ('--with', 'claude', '--static-only')):
            result = self.consult('new', '--mode', 'respond', '--title', 'T', '--driver', 'codex', *extra)
            self.assertEqual(result[0], 2, result)
            self.assertIn('--static-only', result[2])
        self.assertFalse((self.home / 'state').exists())
        run = self.static_run()
        state = self.state(run)
        self.assertEqual(state['format'], consult.config.STATIC_RESPOND_FORMAT)
        self.assertFalse(state['verify'])
        for change in ({'verify': True}, {'format': 12}, {'with': 'claude'}, {'execution_attempts': 1}):
            consult.save(run, {**state, **change})
            result = self.consult('supply', str(run), stdin=json.dumps(self.envelope()))
            self.assertEqual(result[0], 1, result)
            self.assertIn('invalid or missing verify state', result[2])
        consult.save(run, state)
        self.assert_ok(self.consult('supply', str(run), stdin=json.dumps(self.envelope())))

    def test_candidate_only_static_rules_and_scoped_verdict_after_native_parent(self):
        base = consult.head(self.repo)
        old = self.commit('tracked.txt', 'original failure marker\n')
        parent = fixtures.Consult.collect(self, counterpart='claude', theirs=['old issue'], base=base)
        fixtures.Consult.propose(self, parent, {'1': 'retain'})
        self.assert_ok(fixtures.Consult.review(self, parent, {'1': 'retain'}, harness='claude'))
        self.commit('tracked.txt', 'fixed in the committed tree\n')
        for driver, have_edits in (('codex', False), ('claude', True)):
            with self.subTest(driver=driver):
                if have_edits:
                    (self.repo / 'tracked.txt').write_text('fixed in an edited tree\n')
                run = self.static_run(driver, ('--previous', str(parent)))
                self.assert_ok(self.consult('supply', str(run)))
                self.assertTrue(self.state(run)['branch_discovery'])
                self.propose(run, {'1': 'withdraw'}, closures={'1': 'fixed'})
                rejected = self.assess(run, {'1': 'withdraw'}, checks={'1': 'executed'}, closures={'1': 'fixed'})
                self.assertEqual(rejected[0], 1, rejected)
                self.assertIn('static-only check must be static or blocked', rejected[2])
                self.assert_ok(self.assess(run, {'1': 'withdraw'}, closures={'1': 'fixed'}))
                assessment = self.calls('agy')[-1]
                grants = self.grants(assessment)
                self.assertIn(f'read_file({run / "sources/parent-snapshot.json"})', grants)
                for forbidden in ('sources', 'proposal.json', 'initial-proposal.json',
                                  'sources/counterpart-assessment.json'):
                    self.assertNotIn(f'read_file({run / forbidden})', grants)
                self.assertIn('check static/blocked', fixtures.Antigravity.prompt(assessment))
                index = self.evidence_index(run)
                patch = index['parent_patch']
                self.assertIn('original failure marker', Path(patch['file']).read_text())
                self.assertIn('commit-to-commit', patch['scope'])
                self.assertFalse(patch['prior_dirty'])
                self.assertEqual(patch['current_dirty'], have_edits)
                self.assertEqual('working_tree_limit' in patch, have_edits)
                original = index['candidates']['1']
                self.assertEqual(original['commit'], old)
                self.assertEqual(Path(original['file']).read_text(), 'original failure marker\n')
                blocked = self.review(run, {'1': 'withdraw'}, checks={'1': 'blocked'}, closures={'1': 'fixed'})
                self.assertEqual(blocked[0], 1, blocked)
                self.assertIn('a blocked check cannot support fixed or refuted', blocked[2])
                executed = self.review(run, {'1': 'withdraw'}, checks={'1': 'executed'}, closures={'1': 'fixed'})
                self.assertEqual(executed[0], 1, executed)
                self.assertIn('static-only check must be static or blocked', executed[2])
                out = self.assert_ok(self.review(run, {'1': 'withdraw'}, closures={'1': 'fixed'}))
                self.assertIn('MERGE VERDICT: CHECKED SCOPE CLEAR', out)
                outcome = (run / 'outcome.md').read_text()
                self.assertIn('Earlier native reviews cover the branch range.', outcome)
                self.assertEqual('includes uncommitted changes' in outcome, have_edits)
                self.assertFalse((run / 'executions').exists())
                before = tree(run)
                self.assert_ok(self.consult('roots', str(run)))
                report = self.replay(run)
                self.assertEqual(report.returncode, 0, report.stderr)
                self.assertEqual(json.loads(report.stdout)[0]['ledgers'], 0)
                aggregate = self.run_entry('aggregate.py', run)
                self.assertEqual(aggregate.returncode, 0, aggregate.stderr)
                self.assertEqual(tree(run), before)
                child = self.new(counterpart='claude', mode='respond', plan=None, extra=('--previous', str(run)))
                self.assert_ok(self.consult('supply', str(child)))
                self.assertFalse(self.state(child)['branch_discovery'])
                self.assertEqual(self.state(child)['chain_depth'], 3)
                self.assertEqual(self.state(child)['discovery_runs'], 1)
                self.assertEqual(self.registry(child), [])
                self.propose(child, {})
                with mock.patch.object(self, 'counterpart', 'claude'):
                    self.assert_ok(self.assess(child))
                    out = self.assert_ok(self.review(child))
                self.assertIn('MERGE VERDICT: CHECKED SCOPE CLEAR', out)
                if not have_edits:
                    native = self.new(counterpart='claude', mode='respond', plan=None,
                                      extra=('--previous', str(run), '--discover', '--base', base))
                    self.assert_ok(self.consult('supply', str(native)))
                    self.propose(native, {})
                    with mock.patch.object(self, 'counterpart', 'claude'):
                        FollowUp.discover(self, native)
                        self.assert_ok(self.assess(native))
                        out = self.assert_ok(self.review(native))
                    self.assertIn('MERGE VERDICT: READY TO MERGE', out)
                    anchor = consult.registry.load_parent(native, self.repo)['discovery_anchor']
                    self.assertEqual(anchor['head'], consult.head(self.repo))
                self.assertEqual(tree(run), before)

    def test_limited_static_discovery_does_not_inherit_older_native_coverage(self):
        base = consult.head(self.repo)
        self.commit('tracked.txt', 'original change\n')
        parent = fixtures.Consult.collect(self, counterpart='claude', theirs=['old issue'], base=base)
        fixtures.Consult.propose(self, parent, {'1': 'retain'})
        self.assert_ok(fixtures.Consult.review(self, parent, {'1': 'retain'}, harness='claude'))
        submodule = fixtures.make_repo(self.home / 'submodule')
        fixtures.run_git(self.repo, 'submodule', 'add', str(submodule), 'nested')
        fixtures.run_git(self.repo, 'commit', '-qm', 'add submodule')
        run = self.static_run(extra=('--previous', str(parent), '--discover', '--base', base))
        self.assert_ok(self.consult('supply', str(run)))
        FollowUp.discover(self, run)
        self.assertEqual(self.state(run)['sides']['counterpart']['coverage_limits'],
                         ['"nested" (committed range): submodule was added, removed or replaced'])
        self.propose(run, {'1': 'retain'})
        self.assert_ok(self.assess(run))
        self.assert_ok(self.review(run))
        before = tree(run)

        for counterpart in ('claude', 'agy'):
            with self.subTest(counterpart=counterpart), mock.patch.object(self, 'counterpart', counterpart):
                extra = ('--previous', str(run))
                if counterpart == 'agy':
                    child = self.static_run(extra=extra)
                else:
                    child = self.new(mode='respond', plan=None, extra=extra)
                self.assert_ok(self.consult('supply', str(child)))
                state = self.state(child)
                self.assertFalse(state['branch_discovery'])
                self.assertEqual((state['chain_depth'], state['discovery_runs']), (3, 2))
                self.propose(child, {'1': 'withdraw'}, closures={'1': 'fixed'})
                self.assert_ok(self.assess(child, {'1': 'withdraw'}, closures={'1': 'fixed'}))
                out = self.assert_ok(self.review(child, {'1': 'withdraw'}, closures={'1': 'fixed'}))
                self.assertIn('MERGE VERDICT: CHECKED SCOPE CLEAR', out)
                outcome = (child / 'outcome.md').read_text()
                self.assertIn('CHECKED SCOPE CLEAR', outcome)
                self.assertNotIn('Earlier native reviews cover the branch range.', outcome)
        self.assertEqual(tree(run), before)

    def test_historical_read_failures_leave_other_evidence_available(self):
        old = self.commit('tracked.txt', 'original marker\n')
        parent = fixtures.Consult.collect(self, counterpart='claude', theirs=['old issue'])
        fixtures.Consult.propose(self, parent, {'1': 'retain'})
        self.assert_ok(fixtures.Consult.review(self, parent, {'1': 'retain'}, harness='claude'))
        sibling = self.commit('tracked.txt', 'sibling marker\n')
        current = self.commit('tracked.txt', 'current marker\n')
        run = self.static_run(extra=('--previous', str(parent)))
        bundle = self.envelope(claims=('independent historical claim',))
        bundle['items'][0]['commit'] = sibling
        self.assert_ok(self.consult('supply', str(run), stdin=json.dumps(bundle)))
        registry = self.registry(run)
        _, historical = consult.projections.historical_context(self.repo, current, False, old, registry)
        control = dict(historical)
        self.assertIn(b'original marker', control['parent.diff'])
        self.assertEqual(control['original-1.txt'], b'original marker\n')
        self.assertEqual(control['original-2.txt'], b'sibling marker\n')

        # Fail only the old revision's optional local reads, as a partial clone would.
        real_git = shutil.which('git')
        self.assertIsNotNone(real_git)
        git = self.home / 'bin/git'
        git.write_text(f'''#!{sys.executable}
import os
import sys

args = sys.argv[1:]
command = args[2:]  # git -C REPO COMMAND ...
if os.environ.get('GIT_NO_LAZY_FETCH') == '1' and command and {old!r} in command:
    if command[0] == 'ls-tree' or (command[0] == 'diff' and {current!r} in command):
        sys.exit('fixture: historical object unavailable locally')
os.execv({real_git!r}, [{real_git!r}, *args])
''')
        git.chmod(0o755)
        before = consult.snapshot(self.repo)
        choices = {'1': 'retain', '2': 'retain'}
        self.propose(run, choices, tags={'1': 'discuss'})
        self.assert_ok(self.assess(run, choices, checks={'1': 'blocked'}))
        self.assertEqual(len(self.calls('agy')), 1)
        context = run / 'context'
        index = self.evidence_index(run)
        self.assertEqual(index['parent_patch']['status'], 'parent patch could not be read from local objects')
        self.assertEqual(index['candidates']['1']['status'], 'original tree could not be read from local objects')
        self.assertNotIn('file', index['parent_patch'])
        self.assertNotIn('file', index['candidates']['1'])
        self.assertFalse((context / 'parent.diff').exists())
        self.assertFalse((context / 'original-1.txt').exists())
        self.assertEqual(Path(index['candidates']['2']['file']).read_bytes(), b'sibling marker\n')
        self.assertEqual(consult.snapshot(self.repo), before)

    def test_sparse_checkout_exports_omitted_head_anchor(self):
        (self.repo / 'optional').mkdir()
        current = self.commit('optional/anchor.txt', 'sparse original\n')
        fixtures.run_git(self.repo, 'sparse-checkout', 'set', 'included')
        self.assertFalse(consult.dirty(self.repo))
        self.assertFalse((self.repo / 'optional/anchor.txt').exists())
        self.assertTrue((self.repo / 'tracked.txt').is_file())
        registry = [{'id': '1', 'orig_commit': current, 'orig_path': 'optional/anchor.txt'},
                    {'id': '2', 'orig_commit': current, 'orig_path': 'tracked.txt'}]
        index, historical = consult.projections.historical_context(self.repo, current, False, None, registry)
        context, originals = dict(historical), index['candidates']
        self.assertEqual(context[originals['1']['file']], b'sparse original\n')
        self.assertEqual(context[originals['2']['file']], b'x\n')

    def test_old_side_and_converted_checkout_use_committed_evidence(self):
        (self.repo / '.gitattributes').write_text('encoded.txt text working-tree-encoding=UTF-16LE\n')
        (self.repo / 'encoded.txt').write_bytes('committed text\n'.encode('utf-16le'))
        fixtures.run_git(self.repo, 'add', '.gitattributes', 'encoded.txt')
        fixtures.run_git(self.repo, 'commit', '-qm', 'add encoded file')
        base = consult.head(self.repo)
        anchor = self.commit('tracked.txt', 'new-side text\n')
        self.assertFalse(consult.dirty(self.repo))
        self.assertEqual(consult.integrity.git(self.repo, 'show', f'{base}:tracked.txt'), b'x\n')
        candidates = [
            {'id': '1', 'orig_commit': anchor, 'orig_path': 'tracked.txt', 'orig_side': 'old'},
            {'id': '2', 'orig_commit': anchor, 'orig_path': 'tracked.txt', 'orig_side': 'new'},
            {'id': '3', 'orig_commit': anchor, 'orig_path': 'encoded.txt', 'orig_side': 'new'},
        ]
        committed = consult.integrity.git(self.repo, 'show', f'{anchor}:encoded.txt')
        self.assertEqual(committed, b'committed text\n')
        self.assertNotEqual(committed, (self.repo / 'encoded.txt').read_bytes())
        for reverse in (False, True):
            with self.subTest(anchor_is_head=not reverse):
                current = consult.head(self.repo)
                index, historical = consult.projections.historical_context(
                    self.repo, current, False, None, candidates[::-1] if reverse else candidates)
                records, files = index['candidates'], dict(historical)
                self.assertIn('exact original base revision', records['1']['status'])
                self.assertEqual(records['1']['side'], 'old')
                self.assertNotIn('file', records['1'])
                self.assertEqual(files[records['2']['file']], b'new-side text\n')
                self.assertEqual(files[records['3']['file']], committed)
            if not reverse:
                fixtures.run_git(self.repo, 'commit', '--allow-empty', '-qm', 'same tree')

    def test_parent_patch_records_dirty_and_unknown_endpoints(self):
        current = consult.head(self.repo)
        for prior_dirty, current_dirty in ((False, False), (True, False), (False, True), (None, None)):
            with self.subTest(prior=prior_dirty, current=current_dirty):
                index, files = consult.projections.historical_context(
                    self.repo, current, current_dirty, current, [], parent_dirty=prior_dirty)
                patch = index['parent_patch']
                self.assertEqual(patch['status'], 'no distinct parent revision')
                self.assertEqual((patch['prior_dirty'], patch['current_dirty']), (prior_dirty, current_dirty))
                self.assertEqual('working_tree_limit' in patch, (prior_dirty, current_dirty) != (False, False))
                self.assertEqual(files, [])

    def test_static_evidence_attempts_keep_old_bytes_outside_later_grants(self):
        current = consult.head(self.repo)
        old = consult.integrity.git(
            self.repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.test', 'commit-tree',
            f'{current}^{{tree}}', '-m', 'unreferenced historical evidence').decode().strip()
        run = self.static_run()
        bundle = self.envelope(claims=('historical claim',))
        bundle['items'][0]['commit'] = old
        self.assert_ok(self.consult('supply', str(run), stdin=json.dumps(bundle)))
        summary = self.assert_ok(self.consult('status', str(run), '--details'))
        self.assertIn('No historical evidence index has been recorded.', summary)
        self.assertNotIn('original-revisions.json', summary + (run / 'transcript.md').read_text())

        # Model a legacy in-flight archive with generated views in shared context.
        context = run / 'context'
        context.mkdir(exist_ok=True)
        legacy = context / 'original-3.txt'
        legacy.write_text('legacy historical bytes')
        self.propose(run, {'1': 'retain'})
        failed = self.assess(run, exit=3)
        self.assertEqual(failed[0], 1, failed)
        self.assertIn('exited 3', failed[2])
        first = self.state(run)['static_evidence'][0]
        first_index = run / first['index']
        original = Path(self.evidence_index(run)['candidates']['1']['file'])
        self.assertEqual(original.parent, first_index.parent)
        self.assertEqual(original.read_bytes(), b'x\n')
        self.assertFalse(legacy.exists())
        self.assertEqual((run / 'evidence/legacy-context' / legacy.name).read_text(), 'legacy historical bytes')
        first_bytes = first_index.read_bytes()

        second_blob = run / 'evidence/002/original-1.txt'
        absolute_read = fixtures.Antigravity.read_step(second_blob)
        self.assert_ok(self.assess(run, early_events=[absolute_read]))
        second = consult.pinned_json(run, 'assessment')['evidence']
        self.assertEqual(second['index'], 'evidence/002/original-revisions.json')
        self.assertEqual(consult.sha256(run / second['index']), second['sha256'])
        self.assertEqual(second_blob.read_bytes(), original.read_bytes())

        before = self.state(run)
        self.assertEqual(consult.integrity.scope_digest(before), before['scope'])
        fixtures.run_git(self.repo, 'prune', '--expire=now')
        self.assertIsNone(consult.projections.historical_head(self.repo, old))
        self.assertEqual(consult.integrity.scope_digest(before), before['scope'])
        self.assert_ok(self.review(run))
        third = json.loads((run / 'rounds/001.json').read_text())['evidence']
        self.assertEqual(third['index'], 'evidence/003/original-revisions.json')
        self.assertEqual(consult.sha256(run / third['index']), third['sha256'])
        self.assertEqual(self.evidence_index(run)['candidates']['1']['status'], 'original commit unavailable locally')
        self.assertEqual(first_index.read_bytes(), first_bytes)
        self.assertEqual(original.read_bytes(), b'x\n')
        self.assertEqual(consult.sha256(first_index), first['sha256'])
        grants = [Path(rule.removeprefix('read_file(').removesuffix(')'))
                  for rule in self.grants(self.calls('agy')[-1])]
        for target in (str(first_index), str(original), str(second_blob), second_blob.name):
            self.assertFalse(consult.antigravity.granted_read_target(target, grants), target)
        self.assertTrue(consult.antigravity.granted_read_target(str(run / third['index']), grants))
        self.assertIn(str(run / third['index']), (run / 'outcome.md').read_text())

    def test_replay_keeps_budget_for_core_records_after_static_evidence_growth(self):
        run = self.static_run()
        self.assert_ok(self.consult('supply', str(run), stdin=json.dumps(self.envelope())))
        for attempt in range(4, 21):
            archive = run / 'evidence' / f'{attempt:03}'
            archive.mkdir(parents=True)
            for number in range(1, 9):
                with (archive / f'original-{number}.txt').open('wb') as blob:
                    blob.truncate(1024 * 1024)
        replay = self.replay(run)
        self.assertEqual(replay.returncode, 0, replay.stderr)
        oversized = run / 'oversized-core-record.json'
        with oversized.open('wb') as payload:
            payload.truncate(17 * 1024 * 1024)
        rejected = self.replay(run)
        self.assertEqual(rejected.returncode, 1, rejected.stderr)
        self.assertIn('replay run exceeds per-file or total byte budget', rejected.stderr)
        oversized.unlink()
        self.propose(run, {'1': 'retain', '2': 'retain'})
        self.assert_ok(self.assess(run))
        self.assert_ok(self.review(run))
        aggregate = self.run_entry('aggregate.py', run)
        self.assertEqual(aggregate.returncode, 0, aggregate.stdout + aggregate.stderr)

    def test_ignored_rebuild_is_not_original_checkout_evidence(self):
        generated = 'generated.txt'
        self.commit(generated, 'committed generated source\n')
        upstream = fixtures.make_repo(self.home / 'submodule',
                                      {'tracked.txt': 'tracked child\n', generated: 'committed child source\n'})
        fixtures.run_git(self.repo, 'submodule', 'add', str(upstream), 'sub')
        fixtures.run_git(self.repo, 'commit', '-qm', 'track submodule')
        base = consult.head(self.repo)
        child = self.repo / 'sub'
        for repo in (self.repo, child):
            fixtures.run_git(repo, 'rm', generated)
            (repo / '.gitignore').write_text(f'/{generated}\n')
            fixtures.run_git(repo, 'add', '.gitignore')
            fixtures.run_git(repo, 'commit', '-qm', 'stop tracking generated output')
        fixtures.run_git(self.repo, 'commit', '-qam', 'advance submodule')
        current = consult.head(self.repo)
        paths = (generated, 'tracked.txt', f'sub/{generated}', 'sub/tracked.txt')
        parent = self.review_paths(base, *paths)

        for repo in (self.repo, child):
            (repo / generated).write_text('rebuilt ignored output\n')
            self.assertEqual(consult.integrity.git(repo, 'check-ignore', '--', generated).strip(),
                             generated.encode())
        self.assertFalse(consult.dirty(self.repo))
        run = self.static_run(extra=('--previous', str(parent)))
        self.assert_ok(self.consult('supply', str(run)))
        registry = self.registry(run)
        self.assertEqual([(item['orig_commit'], item['orig_path']) for item in registry],
                         [(current, path) for path in paths])
        self.propose(run, {item['id']: 'retain' for item in registry})
        self.assert_ok(self.assess(run))
        index = self.evidence_index(run)['candidates']
        for id_, path in zip(('1', '2', '3', '4'), paths):
            with self.subTest(path=path):
                record = index[id_]
                self.assertEqual((record['commit'], record['path']), (current, path))
                if path.endswith(generated):
                    self.assertEqual(record['status'], 'path absent from original commit')
                    self.assertNotIn('file', record)
                else:
                    self.assertEqual(record['status'], 'original blob available')
                    self.assertEqual(Path(record['file']).read_bytes(), (self.repo / path).read_bytes())

    def test_historical_anchor_reads_pinned_submodule_blobs(self):
        base = consult.head(self.repo)
        outer_source = fixtures.make_repo(self.home / 'outer')
        inner_source = fixtures.make_repo(self.home / 'inner', {'tracked.txt': 'old nested source\n'})
        fixtures.run_git(outer_source, 'submodule', 'add', str(inner_source), 'inner')
        fixtures.run_git(outer_source, 'commit', '-qm', 'track nested submodule')
        outer_path = 'modules/lib[1]'
        fixtures.run_git(self.repo, 'submodule', 'add', str(outer_source), outer_path)
        fixtures.run_git(self.repo, 'submodule', 'update', '--init', '--recursive')
        fixtures.run_git(self.repo, 'commit', '-qm', 'track outer submodule')
        outer = self.repo / outer_path
        inner = outer / 'inner'
        old_inner = consult.head(inner)
        path = f'{outer_path}/inner/tracked.txt'
        parent = self.review_paths(base, path, f'{outer_path}/tracked.txt', 'tracked.txt')
        old = consult.head(self.repo)
        (inner / 'tracked.txt').write_text('new nested source\n')
        fixtures.run_git(inner, 'commit', '-qam', 'edit nested source')
        (outer / 'tracked.txt').write_text('new outer source\n')
        fixtures.run_git(outer, 'commit', '-qam', 'advance nested gitlink and edit outer source')
        (self.repo / 'tracked.txt').write_text('new root source\n')
        fixtures.run_git(self.repo, 'commit', '-qam', 'advance outer gitlink and edit root source')
        current = consult.head(self.repo)
        run = self.static_run(extra=('--previous', str(parent)))
        self.assert_ok(self.consult('supply', str(run)))
        registry = self.registry(run)
        self.propose(run, {item['id']: 'retain' for item in registry})
        self.assert_ok(self.assess(run))
        parsed = self.evidence_index(run)
        self.assertEqual(parsed['parent_patch']['status'], 'available; submodule changes shown as gitlinks')
        self.assertIn(b'Subproject commit', Path(parsed['parent_patch']['file']).read_bytes())
        for id_, original in (('1', b'old nested source\n'), ('2', b'x\n'), ('3', b'x\n')):
            record = parsed['candidates'][id_]
            self.assertEqual(record['commit'], old)
            self.assertEqual(record['status'], 'original blob available')
            self.assertEqual(Path(record['file']).read_bytes(), original)

        original_head = consult.projections.historical_head

        def partial_head(repo, revision):
            if Path(repo) == inner and revision == old_inner:
                return None
            return original_head(repo, revision)

        with mock.patch.object(consult.projections, 'historical_head', side_effect=partial_head):
            index, historical = consult.projections.historical_context(self.repo, current, False, old, registry)
        partial, records = dict(historical), index['candidates']
        self.assertEqual(records['1']['status'], 'original submodule commit unavailable locally')
        self.assertNotIn('file', records['1'])
        self.assertEqual(partial[records['2']['file']], b'x\n')

        modules = self.repo / 'modules'
        moved = modules.rename(self.repo / 'moved-modules')
        modules.symlink_to(moved, target_is_directory=True)
        self.assertTrue((modules / 'lib[1]/inner/tracked.txt').is_file())
        index, historical = consult.projections.historical_context(self.repo, current, True, old, registry)
        symlinked, records = dict(historical), index['candidates']
        self.assertEqual(records['1']['status'], 'original submodule checkout unavailable locally')
        self.assertNotIn('file', records['1'])
        self.assertEqual(symlinked[records['3']['file']], b'x\n')

    def test_historical_patch_caps_git_output_while_writing(self):
        projections = consult.projections
        base = consult.head(self.repo)
        old = self.commit('tracked.txt', 'original source\n')
        parent = self.review_paths(base, 'tracked.txt')
        small = self.commit('tracked.txt', 'small change\n')
        status, patch = projections.historical_patch(self.repo, old, small)
        self.assertEqual(status, 'available; submodule changes shown as gitlinks')
        self.assertIn(b'+small change', patch)
        oversized = ('parent patch exceeds the historical context byte budget', None)
        with mock.patch.object(projections, 'HISTORICAL_FILE_LIMIT', len(patch)):
            self.assertEqual(projections.historical_patch(self.repo, old, small), (status, patch))
        with mock.patch.object(projections, 'HISTORICAL_FILE_LIMIT', len(patch) - 1):
            self.assertEqual(projections.historical_patch(self.repo, old, small), oversized)
        self.assertEqual(projections.historical_patch(self.repo, old, 'bad-revision'),
                         ('parent patch could not be read from local objects', None))

        large = self.commit('tracked.txt', 'changed line with a fixed-width constraint\n' * 100000)
        spooled = []
        temporary_file = tempfile.TemporaryFile

        @contextmanager
        def record_spool():
            with temporary_file() as output:
                yield output
                spooled.append(os.fstat(output.fileno()).st_size)

        with mock.patch.object(projections.tempfile, 'TemporaryFile', side_effect=record_spool):
            self.assertEqual(projections.historical_patch(self.repo, old, large), oversized)
        self.assertEqual(spooled, [projections.HISTORICAL_FILE_LIMIT + 1])

        run = self.static_run(extra=('--previous', str(parent)))
        self.assert_ok(self.consult('supply', str(run)))
        self.propose(run, {'1': 'retain'})
        self.assert_ok(self.assess(run))
        context = run / 'context'
        index = self.evidence_index(run)
        self.assertEqual(index['parent_patch']['status'], oversized[0])
        self.assertNotIn('file', index['parent_patch'])
        self.assertFalse((context / 'parent.diff').exists())
        self.assertEqual(Path(index['candidates']['1']['file']).read_text(), 'original source\n')

    def test_relative_run_and_symlink_paths_match_static_grants(self):
        base = consult.head(self.repo)
        self.commit('tracked.txt', 'original change\n')
        parent = fixtures.Consult.collect(self, counterpart='claude', theirs=['old issue'], base=base)
        fixtures.Consult.propose(self, parent, {'1': 'retain'})
        self.assert_ok(fixtures.Consult.review(self, parent, {'1': 'retain'}, harness='claude'))
        run = self.static_run(extra=('--previous', str(parent), '--discover', '--base', base))
        bundle = self.envelope(claims=('supplied claim',))
        self.assert_ok(self.consult('supply', str(run), stdin=json.dumps(bundle)))
        FollowUp.discover(self, run)
        choices = {'1': 'retain', '2': 'retain'}
        self.propose(run, choices)
        sources = [run.resolve() / 'sources' / name for name in (
            'raw-001.txt', 'parent-snapshot.json', 'history.json', 'driver-review.md', 'counterpart-review.md')]
        context = run.resolve() / 'context'
        indexes = [run.resolve() / 'evidence' / attempt / 'original-revisions.json' for attempt in ('001', '002')]
        reads = [fixtures.Antigravity.read_step(path) for path in sources]
        relative = os.path.relpath(run, self.repo)
        self.assert_ok(self.assess(relative, choices, early_events=reads + [fixtures.Antigravity.read_step(indexes[0])]))
        alias = self.home / 'alias'
        alias.symlink_to(run, target_is_directory=True)
        spec = fixtures.answer(choices, checks={id_: 'static' for id_ in choices}, structured=True)
        self.queue('agy', {**spec, 'early_events': reads + [fixtures.Antigravity.read_step(indexes[1])]})
        self.assert_ok(self.consult('review', str(alias)))
        for call, index in zip(self.calls('agy')[-2:], indexes, strict=True):
            prompt = fixtures.Antigravity.prompt(call)
            grants = self.grants(call)
            for path in sources:
                self.assertIn(f'read_file({path})', grants)
                # The path appears in the source listing as well as in the grant preamble.
                self.assertGreaterEqual(prompt.count(str(path)), 2, path)
            self.assertIn(f'Read {index}', prompt)
            self.assertIn(f'read_file({index.parent})', grants)
            self.assertIn(f'read_file({context})', grants)
            self.assertNotIn(f'{relative}/sources/', prompt)
            self.assertNotIn(f'{alias}/sources/', prompt)

    def test_case_variant_run_path_uses_one_evidence_spelling_and_refuses_source_symlinks(self):
        from consensus_core import platform_policy
        bundle = self.envelope(claims=('supplied claim',))
        run = self.static_run()
        self.assert_ok(self.consult('supply', str(run), stdin=json.dumps(bundle)))
        choices = {'1': 'retain'}
        self.propose(run, choices)
        canonical_run = platform_policy.canonical_path(run)
        # Positive control: exact canonical spelling succeeds.
        self.assert_ok(self.assess(str(canonical_run), choices))
        # On case-insensitive volumes, reviewing/assessing via a differently cased run path uses one canonical spelling.
        if platform_policy.volume_case_insensitive(canonical_run) is True:
            run2 = self.static_run()
            self.assert_ok(self.consult('supply', str(run2), stdin=json.dumps(bundle)))
            self.propose(run2, choices)
            canon2 = platform_policy.canonical_path(run2)
            variant = canon2.with_name(canon2.name.swapcase())
            self.assertNotEqual(str(variant), str(canon2))
            self.assertTrue(os.path.samefile(variant, canon2))
            self.assert_ok(self.assess(str(variant), choices))
            call = self.calls('agy')[-1]
            prompt = fixtures.Antigravity.prompt(call)
            grants = self.grants(call)
            expected_source = str(canon2 / 'sources/raw-001.txt')
            self.assertIn(f'read_file({expected_source})', grants)
            self.assertIn(expected_source, prompt)
            self.assertNotIn(str(variant / 'sources/'), prompt)
            self.assertNotIn(f'read_file({variant / "sources/raw-001.txt"})', grants)
        # Control: a symlinked source file inside sources/ is still refused by exact_evidence.
        run3 = self.static_run()
        self.assert_ok(self.consult('supply', str(run3), stdin=json.dumps(bundle)))
        self.propose(run3, choices)
        raw_source = run3 / 'sources/raw-001.txt'
        outside = self.home / 'copied-raw.txt'
        outside.write_bytes(raw_source.read_bytes())
        raw_source.unlink()
        raw_source.symlink_to(outside)
        code, _, err = self.assess(str(run3), choices)
        self.assertEqual(code, 1)
        self.assertIn('not an exact regular file', err)

    def test_discovery_blindness_full_fallback_and_blocked_report(self):
        base = consult.head(self.repo)
        submodule = fixtures.make_repo(self.home / 'submodule')
        fixtures.run_git(self.repo, 'submodule', 'add', str(submodule), 'nested')
        old = self.commit('tracked.txt', 'clean original file\n')
        (self.repo / 'tracked.txt').write_text('edited file\n')
        for driver, sides in (('claude', ('driver', 'counterpart')), ('codex', ('counterpart', 'driver'))):
            with self.subTest(driver=driver):
                run = self.static_run(driver, ('--discover', '--base', base, '--discovery-scope', 'auto'))
                data = self.envelope(claims=('RUNTIME_MARKER requires a deployed dependency',))
                data['items'][0]['commit'] = old
                self.assert_ok(self.consult('supply', str(run), stdin=json.dumps(data)))
                self.queue(driver, {'text': 'DRIVER_MARKER'}, {'text': fixtures.listing(())})
                self.queue('agy', {'text': 'No findings.'}, {'text': fixtures.listing(())})
                start = len(self.calls('agy'))
                for side in sides:
                    self.assert_ok(self.consult('findings', str(run), '--side', side))
                manifest = json.loads((run / 'sources/discovery.json').read_text())
                self.assertEqual(manifest['effective'], 'full')
                self.assertIn('static-only', manifest['reason'])
                self.assertEqual(self.state(run)['sides']['counterpart']['review_kind'], 'prompted')
                limits = self.state(run)['sides']['counterpart']['coverage_limits']
                self.assertEqual(limits, ['"nested" (committed range): submodule was added, removed or replaced'])
                for call in self.calls('agy')[start:]:
                    self.assertEqual(self.grants(call), {f'read_file({self.repo})', f'read_file({run / "context"})'})
                    prompt = fixtures.Antigravity.prompt(call)
                    self.assertNotIn('DRIVER_MARKER', prompt)
                    self.assertNotIn('RUNTIME_MARKER', prompt)
                self.assertIn(limits[0], fixtures.Antigravity.prompt(self.calls('agy')[start]))
                self.assertFalse((run / 'evidence').exists())
                self.propose(run, {'1': 'retain'}, tags={'1': 'discuss'},
                             **{'1': {'reason': 'Cannot establish the deployed dependency behavior'}})
                self.assert_ok(self.assess(run, checks={'1': 'blocked'}))
                assessment = self.calls('agy')[-1]
                self.assertIn('RUNTIME_MARKER', fixtures.Antigravity.prompt(assessment))
                self.assertIn('consensus review prompt', fixtures.Antigravity.prompt(assessment))
                grants = self.grants(assessment)
                self.assertIn(f'read_file({run / "sources/driver-review.md"})', grants)
                self.assertIn(f'read_file({run / "sources/raw-001.txt"})', grants)
                self.assertNotIn(f'read_file({run / "initial-proposal.json"})', grants)
                original = self.evidence_index(run)['candidates']['1']
                self.assertEqual(Path(original['file']).read_text(), 'clean original file\n')
                self.propose(run, {'1': 'retain'})
                wrong = self.review(run, checks={'1': 'blocked'})
                self.assertEqual(wrong[0], 3, wrong)
                self.assertIn('requires both retain, a discuss thread', wrong[1])
                self.propose(run, {'1': 'retain'}, tags={'1': 'discuss'})
                self.assert_ok(self.review(run, checks={'1': 'blocked'}))
                for output in ((run / 'outcome.md').read_text(),
                               self.assert_ok(self.consult('status', str(run), '--details'))):
                    self.assertIn('check=blocked', output)
                    self.assertIn('Unresolved prerequisite', output)
                    self.assertIn(limits[0], output)
                    self.assertNotIn('Observed counterpart commands', output)
                    self.assertNotIn('Fresh native discovery', output)
                sessions = [call['argv'][call['argv'].index('--conversation') + 1]
                            for call in self.calls('agy')[start + 1:]]
                self.assertEqual(set(sessions), {'agy-1'})


@fixtures.full_suite
class ClaudeFollowUp(FollowUp):
    counterpart = fake = 'claude'


class FollowUpGateNegotiation(fixtures.ConsultFixture, unittest.TestCase):
    """The live gate's negotiation uses fake harnesses here, including terminal failures."""
    queue, registry = FollowUp.queue, FollowUp.registry
    envelope, create, propose, assess = FollowUp.envelope, FollowUp.create, FollowUp.propose, FollowUp.assess
    child = FollowUp.child
    agree_followup = live_gates.VerificationGates.agree_followup

    def cli(self, repo, *args, stdin='', expected=(0,)):
        self.assertEqual(repo, self.repo)
        code, out, err = self.consult(*args, stdin=stdin)
        self.assertIn(code, expected, out + err)
        return SimpleNamespace(returncode=code, stdout=out, stderr=err)

    def prepare(self, run):
        self.propose(run, {'1': 'retain'})
        self.assertEqual(self.assess(run, {'1': 'retain'})[0], 0)
        return run

    def ready(self, extra=()):
        return self.prepare(self.create(data=self.envelope(claims=('fixture finding',)), extra=extra))

    def vote(self, wording):
        spec = fixtures.answer({'1': 'retain'}, wording={'1': wording}, checks={'1': 'static'},
                               suggestions={'1': 'Keep the thread; clarify the evidence.'} if wording == 'object' else {})
        spec['text']['items'][0].update(closure='', duplicate_of='', recurrence_of='')
        self.queue(self.counterpart, spec)

    def test_parent_and_child_reconcile_wording_without_forcing_approval(self):
        parent = self.ready()
        for make, explanation in ((lambda: parent, 'PARENT_CONTEXT'),
                                  (lambda: self.prepare(self.child(parent)), 'CHILD_CONTEXT')):
            run = make()
            original = (run / 'proposal.json').read_bytes()
            self.vote('object')
            self.vote('approve')
            state = self.agree_followup(self.repo, run, explanation)
            self.assertEqual((state['status'], state['rounds']), ('agreed', 2))
            self.assertEqual((run / 'proposal.json').read_bytes(), original)
            self.assertEqual([h['phase'] for h in consult.execution_history(run, state)],
                             ['assess', 'review', 'review'])
            calls = [c for c in self.calls(self.counterpart) if 'Proposal revision ' in c['stdin']]
            self.assertNotIn(explanation, calls[-2]['stdin'])
            self.assertIn(explanation, calls[-1]['stdin'])

    def test_round_cap_cannot_count_as_agreement(self):
        run = self.ready(extra=('--rounds', '1'))
        self.vote('object')
        with self.assertRaises(AssertionError):
            self.agree_followup(self.repo, run, 'fixture clarification')
        state = self.state(run)
        self.assertEqual((state['status'], state['rounds']), ('no-consensus', 1))

    def test_failed_review_is_not_retried(self):
        run = self.ready()
        before = len(self.calls(self.counterpart))
        self.queue(self.counterpart, {'exit': 1, 'text': 'provider failed'})
        with self.assertRaises(AssertionError):
            self.agree_followup(self.repo, run, 'fixture clarification')
        self.assertEqual(len(self.calls(self.counterpart)), before + 1)
        self.assertNotEqual(self.state(run)['status'], 'agreed')


class ClaudeGateNegotiation(FollowUpGateNegotiation):
    counterpart = fake = 'claude'


# Each guard's mutation must make its named behavior test fail (assertion, not a fixture error).
FOLLOWUP_MUTATIONS = [
        ("if over and not state['allow_extra_followup']:", 'if False:',
         'test_chain_depth_budget_refuses_a_fourth_run_unless_the_user_authorizes_it'),
        ("discoveries = (parent['discovery_runs'] if parent else 0) + int(bool(state['discover']))",
         "discoveries = int(bool(state['discover']))",
         'test_discovery_budget_leaves_a_candidate_only_follow_up'),
        ("closed = known_closed or accepted", "closed = known_closed",
         'test_non_blocking_and_accepted_risk_close_in_children_and_can_be_reopened'),
        ("if not state.get('previous'):\n        return MERGE_BAR", "if False:\n        return MERGE_BAR",
         'test_follow_up_bar_and_goal_reach_assessment_but_not_the_listing'),
        ("if selected and selected['effective'] == 'full':", 'if False:',
         'test_default_followup_discovery_is_full_and_uses_the_full_follow_up_bar'),
        ("if selected and selected['effective'] == 'full':", 'if True:',
         'test_default_followup_discovery_is_full_and_uses_the_full_follow_up_bar'),
        ("discovery_scope=(args.discovery_scope or 'full')", "discovery_scope=(args.discovery_scope or 'auto')",
         'test_default_followup_discovery_is_full_and_uses_the_full_follow_up_bar'),
        ("if kind == 'FIX' and (state.get('discovery_runs') or 0) < MAX_DISCOVERY_RUNS:", 'if False:',
         'test_discovery_budget_leaves_a_candidate_only_follow_up'),
        ("hostile processes running as the same user and the installed harness binaries are outside the",
         "hostile processes running as the same user are outside the",
         'test_default_threat_model_reaches_the_counterpart_without_a_goal'),
        ("if parent and not state['goal'] and parent['goal']:", 'if False:',
         'test_follow_up_bar_and_goal_reach_assessment_but_not_the_listing'),
        ("if tip in commits or (tip in reflog and earlier_branch_tip(repo, state, base_sha, current_base)):",
         'if False:',
         'test_fresh_review_on_a_reviewed_branch_warns_and_diff_growth_is_flagged'),
        ("if grown > GROWTH_FACTOR * first and grown - first >= GROWTH_FLOOR:", 'if False:',
         'test_fresh_review_on_a_reviewed_branch_warns_and_diff_growth_is_flagged'),
        ('except (AttributeError, KeyError, TypeError, ValueError, OSError) as error:',
         'except (KeyError, TypeError, ValueError, OSError) as error:',
         'test_wrong_type_parent_decisions_are_refused_without_tracebacks'),
        ("if root and any(c.get('root_id') == root for c in registry):", 'if False:',
         'test_addition_root_collision_within_batch_preserves_valid_entries'),
        ('provider_keys = historical_provider_keys(saved, files)', 'provider_keys = {}',
         'test_legacy_provider_roots_reject_active_duplicates'),
        ("source_root(state, sources[sid], ref, known)", "source_root(state, sources[sid], ref)",
         'test_legacy_provider_roots_apply_to_source_additions'),
        ("state['head'] if not state['dirty'] else ''", "state['head']",
         'test_dirty_review_parent_does_not_invent_a_commit_anchor'),
        ("return entry(metadata['kind'], metadata['url'], ref)",
         "return entry(source['id'], metadata['kind'], metadata['url'], metadata['label'], ref)",
         'test_refetched_provider_comment_cannot_duplicate_an_inherited_finding'),
        ("root = explicit or (source_root(state, sources[sid], ref, known) if ref else '')", "root = explicit",
         'test_source_additions_use_the_same_provider_root_as_supply'),
        ("if candidate_mode(state) and readiness.readable(state) and",
         "if readiness.readable(state) and candidate_mode(state) and",
         'test_status_without_mode_reports_unsupported_state_cleanly'),
        ("with locked(parent, create=False, shared=True):", "with locked(parent, shared=True):",
         'test_read_only_parent_lock_can_be_imported_without_changes'),
        ("identity = (state['lineage_namespace'], *identity)", "identity = identity",
         'test_independent_anonymous_pastes_do_not_reopen_historical_roots'),
        ("if all(state['sides'][side]['phase'] == 'inventory-complete' for side in SIDES):", 'if True:',
         'test_discovery_is_pending_until_both_inventories_complete'),
        ("'empty': state['status'] == 'agreed' and not active,",
         "'empty': state['status'] == 'agreed' and not registry,",
         'test_parent_with_only_closed_findings_is_an_empty_baseline'),
        ("if expected != state['plan_sha']:", 'if False:',
         'test_parent_proposal_hash_is_required_even_if_round_matches_archive'),
        ("if missing:\n        problems.append(f'no decision", "if False:\n        problems.append(f'no decision",
         'test_capped_parent_additions_import_as_pending_with_pre_addition_hash'),
        ('plan_digest(proposal, before_sha, pins,', "plan_digest(proposal, state['registry_sha'], pins,",
         'test_capped_parent_additions_import_as_pending_with_pre_addition_hash'),
        ("if args.discover and not args.base:", 'if False:',
         'test_discovery_requires_base_before_artifacts_and_rejects_wrong_mode'),
        ("any(mine[k] != other[k] for k in RELATION_KEYS)", 'False',
         'test_withdrawal_closure_disagreement_blocks_agreement_and_counts_as_progress'),
        ("('counterpart', 'wording', *RELATION_KEYS)", "('counterpart', 'wording')",
         'test_withdrawal_closure_disagreement_blocks_agreement_and_counts_as_progress'),
        ("sources[sid]['raw'], raw['excerpt']", "next(iter(sources.values()))['raw'], raw['excerpt']",
         'test_source_bound_replies_and_namespaced_additions'),
        ("if not state.get('discover'):\n            return", 'if True:\n            return',
         'test_full_discovery_order_blindness_coverage_and_output'),
        # Narrowed discovery: each eligibility guard and both native routes.
        ("if merge_bases(repo, old_head, current) != [old_head]:", 'if False:',
         'test_unsafe_followups_fall_back_to_full_discovery_with_a_reason'),
        ("if before != now:", 'if False:', 'test_unsafe_followups_fall_back_to_full_discovery_with_a_reason'),
        ("if git(repo, 'rev-list', '--merges', f'{old_head}..{current}').strip():", 'if False:',
         'test_unsafe_followups_fall_back_to_full_discovery_with_a_reason'),
        ("if state['dirty']:\n        return", "if False:\n        return",
         'test_unsafe_followups_fall_back_to_full_discovery_with_a_reason'),
        ("if previous['mode'] == 'respond' and not previous.get('discover'):", 'if False:',
         'test_unsafe_followups_fall_back_to_full_discovery_with_a_reason'),
        ("if previous.get('dirty') is not False:", 'if False:',
         'test_dirty_parent_falls_back_even_when_the_child_is_clean'),
        ("if len(before) != 1 or len(now) != 1:\n        return 'the branch merge base is ambiguous'\n    if before != now:",
         "if len(before) != 1 or len(now) != 1:\n        return 'the branch merge base is ambiguous'\n    if old_base != base:",
         'test_moved_upstream_ref_with_the_same_merge_base_still_narrows'),
        ("scope = discovery.native_scope(run, state)", 'pass',
         'test_linear_followup_narrows_both_native_reviews'),
        ("codex_review_argv(scope.split('...')[0] if scope else state['base_sha'], last)",
         "codex_review_argv(state['base_sha'], last)", 'test_linear_followup_narrows_both_native_reviews'),
        ("            raise Failed('discovery scope was not pinned at supply;", "            return None\n            raise Failed('",
         'test_tampered_or_missing_scope_manifest_is_refused_before_any_provider_call'),
        ("if (data['requested'] != state.get('discovery_scope') or data['end'] != state['head']",
         "if (data['end'] != state['head']", 'test_manifest_must_agree_with_the_frozen_run'),
        ("if git(repo, 'rev-list', '--merges', f'{old_head}..{current}').strip():", 'if False:',
         'test_candidate_only_requires_compatible_inherited_discovery'),
        ("if state.get('dirty') is not False:\n                return 'READY_DIRTY'",
         "if False:\n                return 'READY_DIRTY'", 'test_dirty_based_review_qualifies_the_merge_verdict'),
        ("if branch and state.get('branch') and state['branch'] != branch:", 'if False:',
         'test_restart_warning_distinguishes_stacks_and_competing_chain_tips'),
        ("if state['discover'] and discoveries > MAX_DISCOVERY_RUNS else [])",
         'if discoveries > MAX_DISCOVERY_RUNS else [])',
         'test_candidate_only_does_not_incur_a_historical_discovery_overrun'),
        ('and risk_response(item, c, responses) is not None)', ')',
         'test_legacy_wont_fix_is_still_active_on_direct_import'),
        ("parent['digest'] != state.get('previous_digest') or ", '',
         'test_short_ids_pin_the_selected_parent_until_supply'),
        ('if len(matches) > 1:', 'if False:',
         'test_short_ids_are_exact_and_never_choose_between_chains'),
]


@fixtures.full_suite
class FollowUpMutationGates(unittest.TestCase):
    def test_every_case_names_an_existing_follow_up_test(self):
        for _, _, name in FOLLOWUP_MUTATIONS:
            self.assertTrue(callable(getattr(FollowUp, name, None)), name)


fixtures.mutation_gates(FollowUpMutationGates, FollowUp, FOLLOWUP_MUTATIONS)
