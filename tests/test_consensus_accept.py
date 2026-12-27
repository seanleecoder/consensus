"""`accept`: a run ends on the counterpart's own text, without another provider call."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from tests import test_consensus as fixtures
from tests import test_consensus_followup as followup_fixtures
from tests import test_consensus_respond as respond_fixtures

consult = fixtures.consult
RESULTS = ('state.json', 'proposal.json', 'plan.md', 'transcript.md', 'rounds', 'outcome.md', 'threads.md')
HINT = 'Only wording is open.'


def results(run):
    """What a refusal must leave alone: every result, whatever the diagnostics record."""
    return {name: data for name, data in fixtures.tree(run).items()
            if name.split('/')[0] in RESULTS or name.startswith(('proposal.r', 'plan.r'))}


class Accept(fixtures.ConsultFixture, unittest.TestCase):
    check_parallel_split = True  # Every test has its own repository and home.
    collect, review_run, queue = fixtures.Consult.collect, fixtures.Consult.review_run, fixtures.Consult.queue
    propose, registry = fixtures.Consult.propose, fixtures.Consult.registry

    def round(self, run, decisions, suggestions, *flags, expected=3, **fields):
        """One review call in which the counterpart objects to the wording of each suggested ID."""
        self.queue(self.counterpart, fixtures.answer(decisions, dict.fromkeys(suggestions, 'object'),
                                                     suggestions=suggestions, **fields))
        code, out, err = self.consult('review', str(run), *flags)
        self.assertEqual(code, expected, err)
        return out

    def objected(self, suggestions=None, decisions=None, tags=None, **fields):
        decisions = decisions or {'1': 'retain'}
        run = self.collect(self.counterpart, theirs=[f'bug {id_}' for id_ in decisions])
        self.propose(run, decisions, tags=tags)
        self.round(run, decisions, suggestions or {'1': 'Better text.'}, **fields)
        return run

    def accept(self, run, expected=0, env=None):
        calls = len(self.calls(self.counterpart))
        code, out, err = self.consult('accept', str(run), env=env)
        self.assertEqual(code, expected, out + err)
        self.assertEqual(len(self.calls(self.counterpart)), calls)  # Never a provider call.
        return out if expected == 0 else err

    def refuse(self, run, message, status='open', env=None):
        before = results(run)
        self.assertIn(message, self.accept(run, expected=1, env=env))
        after = results(run)
        if status == 'aborted':
            before.pop('state.json'), after.pop('state.json')
        self.assertEqual(after, before)
        self.assertEqual(self.state(run)['status'], status)

    def test_accepted_text_is_the_counterparts_byte_for_byte(self):
        body = 'First line.\n\n    indented `code`\n\nLast *line*, ünïcode.'
        decisions = {'1': 'retain', '2': 'withdraw', '3': 'retain'}
        run = self.objected({'1': fixtures.suggestion(body, tag='discuss', path=str(self.repo / 'tracked.txt'), line='',
                                                      title='New title')}, decisions)
        first = (run / 'rounds/001.json').read_bytes()
        out = self.accept(run)
        self.assertIn('CONSENSUS: agreed (revision 2, round 2/', out)
        self.assertIn('FIX BLOCKERS (2)', out)
        state = self.state(run)
        self.assertEqual((state['status'], state['rounds'], state['accepted']), ('agreed', 2, {'round': 1, 'ids': ['1']}))
        self.assertEqual((run / 'rounds/001.json').read_bytes(), first)
        final = json.loads((run / 'rounds/002.json').read_text())
        self.assertEqual((final['accepted'], final['items'], final['answer']['revision']),
                         (state['accepted'], state['last']['items'], 1))
        self.assertEqual({i: row['changed'] for i, row in final['items'].items()}, {'1': 2, '2': 1, '3': 1})
        proposal = json.loads((run / 'proposal.json').read_text())
        self.assertEqual(proposal, json.loads((run / 'proposal.r2.json').read_text()))
        # The absolute path a model may give is stored as proposal.json needs it.
        self.assertEqual(proposal['items'][0]['thread'],
                         {'tag': 'discuss', 'path': 'tracked.txt', 'line': '', 'title': 'New title', 'body': body})
        self.assertEqual(proposal['items'][2]['thread']['body'], 'Body 3')
        threads = (run / 'threads.md').read_text()
        self.assertIn(f'## 1. `tracked.txt` [discuss]\n\n**New title**\n\n{body}\n', threads)
        note = "Wording of ID 1 accepted from the counterpart's round 1 suggestions; no further provider call."
        for text in (threads, (run / 'outcome.md').read_text(), self.consult('status', str(run))[1]):
            self.assertIn(note, text)
        self.assertIn('driver accepts the wording of ID 1', (run / 'transcript.md').read_text())

    def test_several_items_and_unchanged_text(self):
        run = self.objected({'1': 'One.', '2': 'Two.'}, {'1': 'retain', '2': 'retain'})
        self.accept(run)
        self.assertEqual([i['thread']['body'] for i in json.loads((run / 'proposal.json').read_text())['items']],
                         ['One.', 'Two.'])
        run = self.objected({'1': 'Body 1'})  # The driver's own text again.
        self.accept(run)
        state = self.state(run)
        self.assertEqual((state['status'], state['revision'], state['rounds']), ('agreed', 1, 2))
        self.assertEqual(self.consult('roots', str(run))[0], 0)

    def test_every_reader_of_a_completed_run_reads_an_accepted_one(self):
        run = self.objected()
        self.accept(run)
        for args in (('roots',), ('status',), ('status', '--details'), ('status', '--chain'), ('status', '--timing')):
            with self.subTest(args=args):
                code, _, err = self.consult(args[0], str(run), *args[1:])
                self.assertEqual(code, 0, err)
        self.assertEqual(self.replay(run).returncode, 0)

    def test_anything_beyond_wording_refuses(self):
        both = {'1': 'retain', '2': 'retain'}
        with self.subTest('dispute'):
            run = self.collect(theirs=['a', 'b'])
            self.propose(run, both)
            out = self.round(run, {'1': 'retain', '2': 'withdraw'}, {'1': 'Better text.'})
            self.assertNotIn('accept', out)
            self.refuse(run, 'ID 2 is disputed')
        with self.subTest('blank evidence'):
            run = self.collect(theirs=['a', 'b'])
            self.propose(run, both)
            self.round(run, both, {'1': 'Better text.'}, blank=('2',))
            self.refuse(run, 'ID 2 is incomplete')
        with self.subTest('addition'):
            run = self.objected(additions=[{'claim': 'new', 'path': 'tracked.txt', 'line': '1', 'reason': 'r',
                                            'evidence': 'e'}])
            self.refuse(run, 'candidates were added')
        with self.subTest('no objection'):
            run = self.collect(theirs=['a'])
            self.propose(run, {'1': 'withdraw'})
            self.round(run, {'1': 'retain'}, {})
            self.refuse(run, 'objects to no wording')
        with self.subTest('no round'):
            run = self.collect(theirs=['a'])
            self.propose(run, {'1': 'retain'})
            self.refuse(run, 'no review round yet')
        with self.subTest('plan run'):
            self.refuse(self.new(), 'only to review and respond')
        with self.subTest('finished run'):
            run = self.objected()
            self.accept(run)
            self.refuse(run, 'agreed', status='agreed')

    def test_only_the_reviewed_proposal_candidates_and_code_can_be_accepted(self):
        with self.subTest('edited proposal'):
            run = self.objected()
            self.propose(run, {'1': 'retain'}, **{'1': {'reason': 'another reason'}})
            self.refuse(run, 'proposal.json changed after round 1')
            self.propose(run, {'1': 'retain'})  # Restored, it is the reviewed one again.
            self.accept(run)
        with self.subTest('registered candidate'):
            run = self.objected()
            added = [{'claim': 'late', 'path': 'tracked.txt', 'line': '1', 'reason': 'r'}]
            self.assertEqual(self.consult('register', str(run), stdin=json.dumps(added))[0], 0)
            self.refuse(run, 'candidates were added')
        with self.subTest('round file'):
            run = self.objected()
            path = run / 'rounds/001.json'
            saved = json.loads(path.read_text())
            path.write_text(json.dumps({**saved, 'revision': 7}))
            self.refuse(run, 'round 1 and the run state disagree')
        with self.subTest('missing base'):
            run = self.objected()
            state = self.state(run)
            state.update(base='gone', base_sha='1' * 40)
            (run / 'state.json').write_text(json.dumps(state))
            self.refuse(run, 'is no longer in')
        with self.subTest('changed code'):
            run = self.objected()
            (self.repo / 'tracked.txt').write_text('changed')
            self.refuse(run, 'reviewed code changed', status='aborted')
            (self.repo / 'tracked.txt').write_text('x\n')

    def test_the_saved_answer_must_still_give_the_recorded_decisions(self):
        run = self.collect(theirs=['a', 'b'])
        self.propose(run, {'1': 'retain', '2': 'retain'})
        self.round(run, {'1': 'retain', '2': 'withdraw'}, {'1': 'Better text.'})
        self.refuse(run, 'ID 2 is disputed')
        path = run / 'rounds/001.json'
        saved = json.loads(path.read_text())
        item = next(item for item in saved['answer']['items'] if item['id'] == '2')
        self.assertEqual((item['disposition'], item['closure']), ('withdraw', 'refuted'))
        item.update(disposition='retain', closure='')
        path.write_text(json.dumps(saved))
        self.refuse(run, 'the answer saved in round 1 does not give its recorded decisions')

    def test_unusable_suggestions_are_valid_answers_that_cannot_be_accepted(self):
        for case, thread, message in (
                ('blank body', fixtures.suggestion(' \n', title='Kept'), 'the suggested body is blank'),
                ('blank', fixtures.suggestion(), 'the suggested body is blank'),
                ('blank title', fixtures.suggestion('Text.', title=' '), 'blank thread title'),
                ('blank tag', fixtures.suggestion('Text.', tag=''), 'thread tag must be'),
                ('outside', fixtures.suggestion('Text.', path='../x'), 'is outside the repository'),
                ('line', fixtures.suggestion('Text.', line='L4'), 'is not N or N-M'),
                ('line alone', fixtures.suggestion('Text.', path=''), 'a thread line needs a path'),
                ('uncited risk', fixtures.suggestion('Text.', tag="won't fix"), 'requires risk_acceptance')):
            with self.subTest(case):
                run = self.collect(theirs=['a'])
                self.propose(run, {'1': 'retain'})
                out = self.round(run, {'1': 'retain'}, {'1': thread})  # A valid round all the same.
                self.assertIn('`accept` cannot end this run: ID 1', out)
                self.assertIn(message, out)
                self.refuse(run, message)
                self.queue('codex', fixtures.answer({'1': 'retain'}))
                self.assertEqual(self.consult('review', str(run))[0], 0)  # review still works.

    def test_a_round_from_before_the_change_needs_another_review(self):
        run = self.objected()
        state, path = self.state(run), run / 'rounds/001.json'
        saved = json.loads(path.read_text())
        for items in (state['last']['items'], saved['items']):
            items['1']['suggestion'] = 'Keep the title. Body: better.'
        saved['answer']['items'][0]['suggestion'] = 'Keep the title. Body: better.'
        (run / 'state.json').write_text(json.dumps(state))
        path.write_text(json.dumps(saved))
        self.assertIn('suggested text:\n    Keep the title. Body: better.', self.consult('status', str(run))[1])
        self.refuse(run, 'before suggestions were complete threads')
        self.round(run, {'1': 'retain'}, {'1': 'Better text.'})
        self.accept(run)

    def test_the_hint_appears_only_while_accept_would_work(self):
        for flags in ((), ('--compact',)):
            with self.subTest(flags=flags):
                run = self.collect(theirs=['a'])
                self.propose(run, {'1': 'retain'})
                self.assertIn(HINT, self.round(run, {'1': 'retain'}, {'1': 'Better text.'}, *flags))
        run = self.collect(theirs=['a'], rounds=1)
        self.propose(run, {'1': 'retain'})
        out = self.round(run, {'1': 'retain'}, {'1': 'Better text.'}, expected=4)
        self.assertNotIn('accept', out.split('CONSENSUS:')[0])
        self.refuse(run, 'no-consensus', status='no-consensus')

    def test_a_counterpart_cannot_accept(self):
        run = self.objected()
        self.refuse(run, 'a counterpart cannot start or change consensus runs',
                    env={**self.env, 'CONSENSUS_COUNTERPART': str(run.parent.resolve())})

    def test_an_interrupted_accept_never_looks_open_or_agreed(self):
        for name in ('revise', 'atomic', 'log', 'review_outcome', 'threads'):
            with self.subTest(name), contextlib.redirect_stdout(io.StringIO()):
                run = self.objected()
                with mock.patch.object(consult, name, side_effect=KeyboardInterrupt), \
                        self.assertRaises(KeyboardInterrupt):
                    consult.cmd_accept(SimpleNamespace(run=str(run)))
                self.assertEqual(self.state(run)['status'], 'in-progress')
                for verb in ('accept', 'review', 'roots'):
                    self.assertEqual(self.consult(verb, str(run))[0], 1)


class AcceptRespond(fixtures.ConsultFixture, unittest.TestCase):
    """Verified rounds, blocked checks, accepted risk and follow-ups."""
    queue, registry = respond_fixtures.Respond.queue, respond_fixtures.Respond.registry
    envelope, create, propose, assess, review, ready = (
        respond_fixtures.Respond.envelope, respond_fixtures.Respond.create, respond_fixtures.Respond.propose,
        respond_fixtures.Respond.assess, respond_fixtures.Respond.review, respond_fixtures.Respond.ready)
    child, agree, response_bundle = (followup_fixtures.FollowUp.child, followup_fixtures.FollowUp.agree,
                                     followup_fixtures.FollowUp.response_bundle)
    accept, refuse = Accept.accept, Accept.refuse

    def one(self, tag='fix'):
        run = self.create(data=self.envelope(claims=('boundary bug',)))
        self.propose(run, {'1': 'retain'}, tags={'1': tag})
        self.assertEqual(self.assess(run)[0], 0)
        return run

    def test_a_blocked_check_is_accepted_only_as_a_discuss(self):
        for tag, code in (('discuss', 0), ('fix', 1)):
            with self.subTest(tag):
                run = self.one('discuss')
                limited = fixtures.suggestion('Not checked: the compiler is missing.', tag=tag)
                result = self.review(run, checks={'1': 'blocked'}, wording={'1': 'object'}, suggestions={'1': limited})
                self.assertEqual(result[0], 3, result)
                self.assertEqual(self.state(run)['last']['items']['1']['status'], 'incomplete')
                if code:
                    self.refuse(run, 'ID 1 is incomplete')
                    self.assertIn('`accept` cannot end this run', result[1])
                else:
                    self.assertIn(HINT, result[1])
                    self.accept(run)
                    self.assertIn('Not checked: the compiler is missing.', (run / 'plan.md').read_text())

    def test_an_executed_check_keeps_its_captured_evidence(self):
        run = self.one()
        self.queue(self.counterpart, {'text': 'checked', 'events': fixtures.execution_events(self.counterpart)})
        self.assertEqual(self.consult('ask', str(run), stdin='check')[0], 0)
        result = self.review(run, checks={'1': 'executed'}, wording={'1': 'object'}, suggestions={'1': 'Better text.'})
        self.assertEqual(result[0], 3, result)
        self.accept(run)
        self.assertEqual(self.state(run)['last']['items']['1']['check'], 'executed')
        self.assertEqual(self.replay(run).returncode, 0)

    def test_a_command_after_the_round_earns_it_no_execution_credit(self):
        choices = {'1': 'retain', '2': 'withdraw'}
        events = fixtures.execution_events(self.counterpart)
        for later in ('ask', 'invalid review'):
            with self.subTest(later):
                run = self.create()
                self.propose(run, choices)
                self.assertEqual(self.assess(run, choices)[0], 0)
                result = self.review(run, choices, checks={'2': 'executed'}, wording={'1': 'object'},
                                     suggestions={'1': 'Better text.'})
                self.assertEqual(result[0], 3, result)
                self.refuse(run, 'ID 2 is incomplete')
                if later == 'ask':
                    self.queue(self.counterpart, {'text': 'checked', 'events': events})
                    self.assertEqual(self.consult('ask', str(run), stdin='check')[0], 0)
                else:
                    self.queue(self.counterpart, {'text': 'not an answer', 'events': events})
                    self.assertEqual(self.consult('review', str(run))[0], 1)
                state = self.state(run)
                self.assertTrue(consult.has_execution(consult.execution_history(run, state)))
                self.assertEqual((state['rounds'], state['revision']), (1, 1))
                self.refuse(run, 'ID 2 is incomplete')

    def test_a_follow_up_continues_from_accepted_text(self):
        parent = self.one()
        self.review(parent, wording={'1': 'object'}, suggestions={'1': 'Better text.'})
        self.accept(parent)
        before = fixtures.tree(parent)
        child = self.child(parent)
        self.assertEqual([c['origin'] for c in self.registry(child)], ['inherited'])
        self.assertEqual(self.consult('status', str(parent), '--chain')[0], 0)
        self.assertEqual(fixtures.tree(parent), before)
        # The archive check covers an accepted round like any other.
        for name, edit in (('proposal.r2.json', lambda d: d['items'][0]['thread'].update(body='Edited.')),
                           ('rounds/002.json', lambda d: d['items']['1'].update(reason='edited'))):
            with self.subTest(name):
                path = parent / name
                saved = path.read_text()
                data = json.loads(saved)
                edit(data)
                path.write_text(json.dumps(data))
                self.assertEqual(self.consult('roots', str(parent))[0], 1)
                path.write_text(saved)

    def test_accepted_risk_needs_its_citation_and_then_closes_the_finding(self):
        citation = {'risk_acceptance': {'source_id': 'terminal', 'ref': 'reply1'}}
        parent = self.one()
        self.assertEqual(self.review(parent)[0], 0)
        reply = self.response_bundle(self.registry(parent)[0]['root_id'], raw='I accept this risk.', role='active-user')

        def reviewed(suggested):
            run = self.child(parent, data=reply)
            self.propose(run, {'1': 'retain'}, tags={'1': "won't fix"}, **{'1': citation})
            self.assertEqual(self.assess(run)[0], 0)
            result = self.review(run, wording={'1': 'object'}, suggestions={'1': suggested})
            self.assertEqual(result[0], 3, result)
            return run

        kept = reviewed(fixtures.suggestion('The user accepted this.', tag="won't fix"))
        self.accept(kept)
        self.assertNotIn('FIX BLOCKERS', (kept / 'outcome.md').read_text())
        self.assertEqual(self.registry(self.child(kept)), [])  # Closed: not renegotiated.
        # The counterpart says that the reply accepts nothing: its tag wins and the citation goes.
        changed = reviewed(fixtures.suggestion('Still broken.', tag='fix'))
        self.accept(changed)
        item = json.loads((changed / 'proposal.json').read_text())['items'][0]
        self.assertEqual((item['thread']['tag'], 'risk_acceptance' in item), ('fix', False))
        self.assertIn('FIX BLOCKERS (1)', (changed / 'outcome.md').read_text())


@fixtures.full_suite
class AcceptMutationGates(unittest.TestCase):
    def test_weakened_checks_fail_their_controls(self):
        source = fixtures.read_consult_sources()
        cases = [
            ("if plan_digest(proposal, state['registry_sha'], pins, state['scope']) != state['plan_sha']:", 'if False:',
             'test_only_the_reviewed_proposal_candidates_and_code_can_be_accepted'),
            ("if last['additions'] or last['registry_sha'] != state['registry_sha']:", 'if False:',
             'test_only_the_reviewed_proposal_candidates_and_code_can_be_accepted'),
            ('    if still_open:', '    if False:', 'test_anything_beyond_wording_refuses'),
            ("if not thread['body'].strip():", 'if False:',
             'test_unusable_suggestions_are_valid_answers_that_cannot_be_accepted'),
            ("        with local_scope(run, state):  # Only the check", '        with nullcontext():  # Only the check',
             'test_only_the_reviewed_proposal_candidates_and_code_can_be_accepted'),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            control = fixtures.copy_consult(Path(tmp) / 'control', source)
            for test in {test for _, _, test in cases}:
                with self.subTest(control=test), mock.patch.object(Accept, 'entry', control):
                    result = unittest.TestResult()
                    Accept(test).run(result)
                    self.assertTrue(result.wasSuccessful(), (result.failures, result.errors))
            for anchor, replacement, test in cases:
                with self.subTest(gate=anchor):
                    self.assertEqual(fixtures.source_count(source, anchor), 1)
                    mutant = fixtures.copy_consult(Path(tmp) / 'mutant', fixtures.mutate_source(source, anchor, replacement))
                    with mock.patch.object(Accept, 'entry', mutant):
                        result = unittest.TestResult()
                        Accept(test).run(result)
                    self.assertTrue(result.failures, (anchor, result.errors))


if __name__ == '__main__':
    unittest.main()
