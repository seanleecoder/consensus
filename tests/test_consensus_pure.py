"""Pure consensus protocol, capture, projection and telemetry acceptance cases."""
import contextlib
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests import test_consensus as fixtures
from consensus_core import metrics, projections, replay, reports, lifecycle

consult = fixtures.consult
verdict, answer = fixtures.verdict, fixtures.answer
execution_events = fixtures.execution_events
claude_heartbeat = fixtures.claude_heartbeat
claude_progress_events = fixtures.claude_progress_events


class Protocol(unittest.TestCase):
    repo = Path("/fixture/repo")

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


    def test_proposal_problems(self):
        ids, repo = ['1', '2'], str(self.repo)
        good = [{'id': '1', 'disposition': 'retain', 'reason': 'r', 'evidence': 'e',
                 'thread': {'tag': "won't fix", 'path': 'a.py', 'line': '3-4', 'title': 't', 'body': ''}},
                {'id': '2', 'disposition': 'withdraw', 'reason': 'r', 'evidence': 'e', 'thread': None}]
        self.assertEqual(consult.registry.proposal_problems({'items': good}, ids, repo), [])

        def thread(**change):
            return {'items': [{**good[0], 'thread': {**good[0]['thread'], **change}}, good[1]]}
        cases = {'not an object': ([], 'it must be'),
                 'one missing': ({'items': good[:1]}, "no decision for registered IDs ['2']"),
                 'one repeated': ({'items': good + good[1:]}, "repeated IDs ['2']"),
                 'unknown id': ({'items': good + [{**good[1], 'id': '9'}]}, "unknown or repeated IDs ['9']"),
                 'numeric id': ({'items': [{**good[0], 'id': 1}, good[1]]}, 'with a string id'),
                 'extra key': ({'items': [{**good[0], 'note': ''}, good[1]]}, 'needs exactly'),
                 'unknown disposition': ({'items': [good[0], {**good[1], 'disposition': 'drop'}]},
                                         'retain or withdraw'),
                 'withdrawn with a thread': ({'items': [good[0], {**good[1], 'thread': good[0]['thread']}]},
                                             '"thread": null'),
                 'retained without a thread': ({'items': [{**good[0], 'thread': None}, good[1]]}, 'needs "thread"'),
                 'unknown tag': (thread(tag='nit'), 'tag must be'),
                 'blank title': (thread(title=' '), 'blank thread title'),
                 'body not a string': (thread(body=None), 'body must be a string'),
                 'bad line': (thread(line='3:4'), 'is not N or N-M'),
                 'line without a path': (thread(path='', line='3'), 'needs a path'),
                 'absolute path': (thread(path=f'{self.repo}/a.py'), 'relative to the repository root'),
                 'path outside': (thread(path='../a.py'), 'outside the repository')}
        for label, (proposal, message) in cases.items():
            with self.subTest(label):
                self.assertIn(message, '\n'.join(consult.registry.proposal_problems(proposal, ids, repo)))


    def test_merge_verdict_precedence(self):
        def proposal(*tags):
            return {'items': [{'id': str(n), 'disposition': 'retain' if tag else 'withdraw',
                               'thread': {'tag': tag, 'title': f'title {n}'} if tag else None}
                              for n, tag in enumerate(tags, 1)]}
        verdict = reports.merge_verdict
        open_ = {'status': 'no-consensus', 'chain_depth': 1,
                 'last': {'items': {'1': {'status': 'disputed'}, '2': {'status': 'agreed'}}}}
        registry = [{'id': '1'}, {'id': '2'}, {'id': '3'}]
        self.assertEqual(verdict(open_, registry, proposal(None, None)),
                         ('UNRESOLVED', 'UNRESOLVED — USER DECIDES', ['1', '3']))
        for depth in (1, 3, None):
            with self.subTest(depth=depth):  # Ready at any depth; accepted risk and withdrawals never block.
                state = {'status': 'agreed', 'chain_depth': depth, 'branch_discovery': True, 'dirty': False}
                self.assertEqual(verdict(state, registry, proposal("won't fix", None))[:2], ('READY', 'READY TO MERGE'))
                state['branch_discovery'] = False
                self.assertEqual(verdict(state, registry, proposal("won't fix", None))[:2],
                                 ('SCOPED', 'CHECKED SCOPE CLEAR'))
        self.assertEqual(verdict({'status': 'agreed', 'chain_depth': 3}, registry, proposal('fix', 'discuss')),
                         ('CHAIN', 'CHAIN LIMIT — USER DECIDES', ['1', '2']))
        self.assertEqual(verdict({'status': 'agreed', 'chain_depth': 1}, registry, proposal("won't fix", 'discuss')),
                         ('FIX', 'FIX BLOCKERS (1), budget left 2 run(s)', ['2']))

    def test_next_line_follows_the_discovery_budget_and_recommends_a_swap(self):
        proposal = {'items': [{'id': '1', 'disposition': 'retain', 'thread': {'tag': 'fix', 'title': 'bug'}}]}
        registry = [{'id': '1', 'path': 'a.py', 'line': '1', 'claim': 'bug'}]
        def next_line(**state):
            state = {'status': 'agreed', 'last': {'items': {}}, **state}
            return reports.verdict_section(state, registry, proposal)[1].split('Next: ')[1].split('\n')[0]
        for driver, other in (('claude', 'codex'), ('codex', 'claude')):
            with self.subTest(driver=driver):
                line = next_line(chain_depth=1, discovery_runs=1, driver=driver, **{'with': other})
                self.assertIn('Then run a full-branch follow-up', line)
                self.assertIn(f'for example {other} driving with {driver} as counterpart', line)
                self.assertIn('no new gates or hardening beyond it', line)
        for driver, other in (('claude', 'codex'), ('codex', 'claude')):
            with self.subTest(driver=driver, counterpart='antigravity'):
                line = next_line(chain_depth=1, discovery_runs=1, driver=driver, **{'with': 'antigravity'})
                self.assertIn(f'for example {other} driving with {driver} as counterpart for a verified follow-up', line)
                self.assertIn('Antigravity respond requires --static-only', line)
        bare = next_line(chain_depth=1, discovery_runs=1)  # Synthetic states may lack harness fields.
        self.assertIn('preferably from the other harness:', bare)
        limit = next_line(chain_depth=2, discovery_runs=2, driver='claude', **{'with': 'codex'})
        self.assertIn('Then run a candidate-only follow-up', limit)
        self.assertIn('no new gates or hardening beyond it', limit)
        self.assertNotIn('full-branch', limit)
        self.assertIn('user decides: merge as is', next_line(chain_depth=3, discovery_runs=1))
        self.assertIn('Merge. No follow-up', reports.verdict_section(
            {'status': 'agreed', 'branch_discovery': True, 'dirty': False, 'last': {'items': {}}}, [],
            {'items': []})[1])
        self.assertIn('no confirmed branch-wide discovery', reports.verdict_section(
            {'status': 'agreed', 'discovery_runs': 1, 'last': None}, [], {'items': []})[1])

    def test_static_next_line_says_prompted_when_both_reviews_were(self):
        def coverage(driver_kind):
            sides = {'driver': {'phase': 'inventory-complete', 'review_kind': driver_kind, 'coverage_limits': []},
                     'counterpart': {'phase': 'inventory-complete', 'review_kind': 'prompted', 'coverage_limits': []}}
            state = {'mode': 'respond', 'format': consult.config.STATIC_RESPOND_FORMAT, 'discover': True,
                     'base_sha': 'a' * 40, 'head': 'b' * 40, 'driver': 'grok', 'with': 'antigravity', 'sides': sides}
            return reports.next_action(state, 'SCOPED')
        prompted = coverage('prompted')
        self.assertIn('Full-branch prompted discovery completed.', prompted)
        self.assertNotIn('native', prompted)
        self.assertIn('Full-branch native and prompted discovery completed.', coverage('native'))

    def test_missing_source_pin_names_no_provider(self):
        state = {'mode': 'respond', 'discover': False, 'supplied': None, 'initial': None, 'assessment': None}
        with self.assertRaises(consult.Failed) as raised:
            consult.registry.assessment_source_paths(Path('/run'), state, {'sources': []})
        self.assertIn('missing a source pin', str(raised.exception))
        self.assertNotIn('Antigravity', str(raised.exception))

    def test_blocker_summary_uses_the_agreed_location(self):
        registry = [{'id': '1', 'path': 'old.py', 'line': '10', 'claim': 'inherited issue'}]
        thread = {'tag': 'fix', 'title': 'Agree on the failure', 'path': 'new.py', 'line': '42'}
        proposal = {'items': [{'id': '1', 'disposition': 'retain', 'thread': thread}]}
        state = {'status': 'agreed', 'last': None}
        _, section = reports.verdict_section(state, registry, proposal)
        self.assertIn('`new.py:42` [fix] Agree on the failure', section)
        self.assertNotIn('old.py', section)
        thread.update(path='', line='')
        self.assertIn('- **1** [fix]', reports.verdict_section(state, registry, proposal)[1])
        self.assertNotIn('old.py', reports.verdict_section(state, registry, proposal)[1])
        state['status'] = 'no-consensus'
        self.assertIn('`old.py:10` [pending]', reports.verdict_section(state, registry, {'items': []})[1])

    def test_non_blocking_closure_is_new_format_only(self):
        item = {'id': '1', 'disposition': 'withdraw', 'closure': 'non-blocking', 'duplicate_of': '',
                'recurrence_of': ''}
        for state, accepted in (({'mode': 'review', 'format': 9}, True), ({'mode': 'review', 'format': 7}, False),
                                ({'mode': 'respond', 'format': 10}, True), ({'mode': 'respond', 'format': 8}, False),
                                ({'mode': 'respond'}, False)):
            with self.subTest(state=state):
                problems = consult.resolution_problems([item], [{'id': '1'}], [], consult.closures_for(state))
                self.assertEqual(not problems, accepted, problems)

    def test_answer_schema_is_enforced_locally(self):
        state = {'with': 'codex', 'revision': 2, 'plan_sha': 'a' * 64, 'mode': 'review', 'format': 7}
        good = answer({'1': 'retain', '2': 'withdraw'})['text'] | {'revision': 2, 'proposal_sha': 'a' * 64}
        consult.check_answer(good, state, ['1', '2'])
        items = good['items']
        cases = {'revision is a bool': {**good, 'revision': True},
                 'extra top-level key': {**good, 'verdict': 'agree'},
                 'missing additions': {k: v for k, v in good.items() if k != 'additions'},
                 'item missing wording': {**good, 'items': [{k: v for k, v in i.items() if k != 'wording'}
                                                            for i in items]},
                 'disposition unknown': {**good, 'items': [{**items[0], 'disposition': 'agree'}, items[1]]},
                 'wording unknown': {**good, 'items': [{**items[0], 'wording': 'fine'}, items[1]]},
                 'suggestion not a string': {**good, 'items': [{**items[0], 'suggestion': None}, items[1]]},
                 'an ID missing': {**good, 'items': items[:1]},
                 'an ID repeated': {**good, 'items': items + items[:1]},
                 'an unknown ID': {**good, 'items': items + [{**items[0], 'id': '3'}]}}
        for label, bad in cases.items():
            with self.subTest(label), self.assertRaises(consult.Failed):
                consult.check_answer(bad, state, ['1', '2'])


class ClaudeCommandResults(unittest.TestCase):
    def history(self, events):
        return [consult.capture.command_events('claude', events)]

    def test_heartbeats_preserve_only_terminal_execution_credit(self):
        for code in (0, 7):
            with self.subTest(code=code):
                captured = self.history(claude_progress_events(code))
                self.assertEqual(captured[0]['limitations'], [])
                self.assertTrue(consult.has_execution(captured))
                self.assertEqual(captured[0]['commands'],
                                 consult.capture.command_events('claude', execution_events('claude', code))['commands'])

    def test_heartbeats_never_complete_a_command(self):
        request = execution_events('claude')[0]
        cases = {'alone': [claude_heartbeat()], 'no result': [request, claude_heartbeat()]}
        for name, events in cases.items():
            with self.subTest(case=name):
                captured = self.history(events)
                self.assertFalse(consult.has_execution(captured))
                self.assertTrue(captured[0]['limitations'])
                self.assertFalse(any(c['status'] == 'completed' for c in captured[0]['commands']))
        for name in ('denied', 'background', 'interrupted', 'transport'):
            events = execution_events('claude', denied=name == 'denied', transport=name == 'transport')
            if name == 'background':
                events[-1]['tool_use_result']['backgroundTaskId'] = 'still-running'
            if name == 'interrupted':
                events[-1]['tool_use_result']['interrupted'] = True
            with self.subTest(case=name):
                captured = self.history([events[0], claude_heartbeat(), events[-1]])
                self.assertFalse(consult.has_execution(captured))
                self.assertNotEqual(captured[0]['commands'][0]['status'], 'completed')

    def test_unrecognized_progress_blocks_otherwise_completed_commands(self):
        cases = [claude_heartbeat(parent='unknown'), claude_heartbeat(tool_name='Read'),
                 claude_heartbeat(tool_use_id='cmd-1-heartbeat-1-extra'),
                 claude_heartbeat(tool_use_id='unrelated-heartbeat-1'),
                 claude_heartbeat(tool_use_id=None), claude_heartbeat(parent_tool_use_id=[]),
                 claude_heartbeat(parent_tool_use_id=''), claude_heartbeat(heartbeat=False),
                 {k: v for k, v in claude_heartbeat().items() if k != 'heartbeat'},
                 *[claude_heartbeat(elapsed_time_seconds=value)
                   for value in (True, '30', -1, float('nan'), float('inf'), float('-inf'), None)],
                 {'type': 'future_execution'}]
        for event in cases:
            with self.subTest(event=event):
                captured = self.history([*execution_events('claude'), event])
                self.assertEqual(captured[0]['commands'][0]['status'], 'completed')
                self.assertTrue(captured[0]['limitations'])
                self.assertFalse(consult.has_execution(captured))
        non_bash = {'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'id': 'structured', 'name': 'StructuredOutput', 'input': {}}]}}
        captured = self.history([*execution_events('claude'), non_bash, claude_heartbeat(parent='structured')])
        self.assertTrue(captured[0]['limitations'])
        self.assertFalse(consult.has_execution(captured))

    def test_background_launch_has_no_completion_credit(self):
        events = execution_events('claude')
        events[-1]['tool_use_result']['backgroundTaskId'] = 'running-task'
        captured = self.history(events)
        self.assertNotEqual(captured[0]['commands'][0]['status'], 'completed')
        self.assertFalse(consult.has_execution(captured))
        # Positive control: a foreground completion, including an error, counts.
        self.assertTrue(consult.has_execution(self.history(execution_events('claude'))))
        self.assertTrue(consult.has_execution(self.history(execution_events('claude', code=7))))

    def test_successful_exit_code_text_is_stdout_not_exit_metadata(self):
        events = execution_events('claude')
        events[-1]['message']['content'][0]['content'] = 'Exit code 7'
        events[-1]['tool_use_result']['stdout'] = 'Exit code 7'
        captured = self.history(events)
        self.assertTrue(consult.has_execution(captured))
        self.assertIsNone(captured[0]['commands'][0]['exit_code'])
        events[-1]['tool_use_result']['exitCode'] = 0
        self.assertEqual(self.history(events)[0]['commands'][0]['exit_code'], 0)

    def test_native_nonzero_wrapper_is_completed_but_denial_or_transport_is_not(self):
        events = execution_events('claude', code=7)
        captured = self.history(events)
        self.assertTrue(consult.has_execution(captured))
        self.assertEqual(captured[0]['commands'][0]['exit_code'], 7)
        # The wrapper is execution evidence only for a matching error tool result.
        for change in ('not-error', 'mismatch', 'transport', 'denied'):
            broken = json.loads(json.dumps(events))
            if change == 'not-error':
                broken[-1]['message']['content'][0]['is_error'] = False
            elif change == 'mismatch':
                broken[-1]['tool_use_result'] = 'Error: Exit code 8\ndifferent result'
            elif change == 'transport':
                broken[-1]['tool_use_result'] = 'Error: tool transport failed'
            else:
                broken[-1]['tool_result_meta'][0]['permission_decision']['decision'] = 'deny'
            self.assertFalse(consult.has_execution(self.history(broken)), change)



class Telemetry(unittest.TestCase):
    def test_runtime_fingerprint_distinguishes_ambiguous_package_layouts(self):
        # These valid Python layouts have identical unframed path/content bytes,
        # but boundary belongs to different modules. The fingerprint covers consult.py
        # and consensus_core/ only, so the layouts live there.
        layouts = ({'consult.py': '', 'consensus_core/a.py': '# ',
                    'consensus_core/b.py': '\ndef boundary(): return 1\n'},
                   {'consult.py': '', 'consensus_core/a.py': '# consensus_core/b.py\ndef boundary(): return 1\n'})
        with tempfile.TemporaryDirectory() as tmp:
            fingerprints = []
            for index, files in enumerate(layouts):
                root = Path(tmp) / str(index)
                (root / 'consensus_core').mkdir(parents=True)
                for name, source in files.items():
                    compile(source, name, 'exec')
                    (root / name).write_text(source)
                fingerprints.append(metrics.runtime(root)['source_sha256'])
            self.assertNotEqual(*fingerprints)

    def test_provider_counters_keep_cache_and_session_cost_distinct(self):
        codex = metrics.usage('codex', json.dumps({'type':'turn.completed', 'usage':{
            'input_tokens':100, 'cached_input_tokens':80, 'output_tokens':9}}))
        self.assertEqual(codex['uncached_input_tokens'],20)
        self.assertEqual(codex['cache_read_tokens'],80)
        self.assertIsNone(codex['cache_write_tokens'])
        claude = metrics.usage('claude', json.dumps({'type':'result','usage':{
            'input_tokens':20,'cache_creation_input_tokens':10,'cache_read_input_tokens':80,'output_tokens':9},
            'total_cost_usd':1.5, 'duration_ms':25}))
        self.assertEqual(claude['uncached_input_tokens'],20)
        self.assertEqual(claude['cache_write_tokens'],10)
        self.assertEqual(claude['session_cumulative_cost_usd'],1.5)
        records=[dict(event='provider-call',phase='review', elapsed_seconds=n,prompt_bytes=4,
                      output_bytes=3,usage=claude) for n in (1,3)]
        summary=replay.summarize(records)['review']
        self.assertEqual(summary['session_cumulative_cost_usd'],[1.5,1.5])
        self.assertEqual(summary['elapsed_variance'],1)

    def test_malformed_optional_usage_warns_but_never_grants_or_removes_execution(self):
        for value in ([],{'input_tokens':True},{'input_tokens':-1},{'input_tokens':1,'cached_input_tokens':2}):
            with self.subTest(value=value), contextlib.redirect_stderr(io.StringIO()) as err:
                result=metrics.usage('codex',json.dumps({'type':'turn.completed','usage':value}))
                self.assertIsNone(result['uncached_input_tokens'])
                self.assertIn('warning',err.getvalue())
        events=fixtures.execution_events('codex')
        self.assertEqual(fixtures.consult.capture.command_events('codex',events)['commands'][0]['status'],'completed')
        with self.assertRaises(fixtures.consult.Failed):
            fixtures.consult.capture.stream_events('{truncated','codex')

    def test_ndjson_keeps_raw_unicode_line_separators_inside_strings(self):
        # U+2028, U+2029 and NEL stay literal inside valid JSON strings; only a newline
        # ends an NDJSON record.
        output='x\u2028y\u2029z\x85end'
        sent=[{'type':'thread.started'},*execution_events('codex'),{'type':'turn.completed'}]
        for event in sent[1:3]:
            event['item']['aggregated_output']=output
        raw='\n'.join(json.dumps(event,ensure_ascii=False) for event in sent)+'\n'
        for char in '\u2028\u2029\x85':
            self.assertIn(char,raw)
        self.assertGreater(len(raw.splitlines()),len(sent))  # The old split would have broken records.
        events=fixtures.consult.capture.stream_events(raw,'codex')
        self.assertEqual(events,sent)
        self.assertEqual(fixtures.consult.capture.lenient_events(raw),sent)
        commands=fixtures.consult.capture.command_events('codex',events)['commands']
        self.assertEqual(commands[0]['output'],output)

    def test_metrics_are_append_only_and_storage_failure_is_optional(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'metrics.jsonl'
            for i in range(2):
                with metrics.phase(tmp,phase='review',side='counterpart',provider='codex'):
                    metrics.call(0,'prompt','output','',error=None)
            rows=[json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(len(rows),6)
            self.assertEqual(sum(r['event']=='provider-call' for r in rows),2)
            with mock.patch.object(Path,'open',side_effect=OSError('unwritable')), contextlib.redirect_stderr(io.StringIO()):
                with metrics.phase(tmp,phase='review',side='counterpart',provider='codex'):
                    pass

    def test_acceptance_corpus_has_negative_controls_for_each_orientation(self):
        cases=replay.corpus_report(Path(__file__).parent/'fixtures/consensus/acceptance.json')
        self.assertEqual(len(cases),50)
        self.assertEqual(sum(row['accepted'] for row in cases),8)
        # non-blocking closes a candidate only in the formats that know it, and only by agreement.
        by_name={row['name']:row['accepted'] for row in cases}
        for provider in ('codex','claude'):
            self.assertTrue(by_name[f'review-{provider}-non-blocking'])
            self.assertTrue(by_name[f'respond-{provider}-non-blocking'])
            for control in ('review-{}-non-blocking-format-7','respond-{}-non-blocking-format-8',
                            'review-{}-non-blocking-disputed-retain','review-{}-non-blocking-disputed-closure'):
                self.assertFalse(by_name[control.format(provider)])
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'corpus.json'
            path.write_text('[]')
            with self.assertRaisesRegex(ValueError,'1..1000'):
                replay.corpus_report(path)

    def test_projection_keeps_history_limits_and_unknown_fields(self):
        item={'id':'1','claim':'zero','origin':'inherited','round':0,
              'orig_side':'old','orig_commit':'a'*40,'location_status':'stale',
              'previous':{'closure':'fixed','reason':'guard'},'root_id':'r',
              'recurrence_of':'prior-root'}
        shown=projections.candidate_index([item])[0]
        self.assertNotIn('round',shown)
        for key in set(item)-{'round'}:
            self.assertEqual(shown[key],item[key])
        future={**item,'new_limitation':'unknown semantics'}
        self.assertEqual(projections.candidate_index([future]),[future])
        proposal={'items':[{'id':'1','thread':{'body':'exact\nwording'},'evidence':'causal'}]}
        self.assertEqual(json.loads(projections.proposal_text(proposal)),proposal)



class Architecture(unittest.TestCase):
    def test_internal_dependencies_are_acyclic_with_a_failure_control(self):
        import ast
        root = Path(fixtures.CONSULT).parent / 'consensus_core'
        graph = {p.stem: set() for p in root.glob('*.py')}
        for name in graph:
            for node in ast.walk(ast.parse((root / (name + '.py')).read_text())):
                if isinstance(node, ast.ImportFrom) and node.level == 1:
                    targets = [node.module.split('.')[0]] if node.module else [a.name for a in node.names]
                    graph[name].update(target for target in targets if target in graph)

        def check(edges):
            complete = set()
            def visit(name, stack=()):
                if name in stack:
                    raise ValueError('dependency cycle: ' + ' -> '.join((*stack, name)))
                if name not in complete:
                    for target in edges[name]:
                        visit(target, (*stack, name))
                    complete.add(name)
            for name in edges:
                visit(name)
        check(graph)
        graph['config'].add('engine')
        with self.assertRaisesRegex(ValueError, 'dependency cycle'):
            check(graph)



class FixtureReferences(unittest.TestCase):
    def test_unit_and_live_fixtures_use_existing_module_boundaries(self):
        import ast
        files = [*Path(__file__).parent.glob('test_consensus*.py'),
                 Path(__file__).parent / 'test_antigravity_gates.py',
                 Path(__file__).parent / 'test_consensus_harness.py']
        def missing(text):
            failures = []
            for node in ast.walk(ast.parse(text)):
                if not isinstance(node, ast.Attribute):
                    continue
                parts = []
                current = node
                while isinstance(current, ast.Attribute):
                    parts.append(current.attr)
                    current = current.value
                if not isinstance(current, ast.Name):
                    continue
                if current.id == 'fixtures' and parts[-1:] == ['consult']:
                    parts.pop()
                elif current.id != 'consult':
                    continue
                if parts == ['engine']:
                    continue  # Entry-point startup handoff, before consult is rebound.
                target = fixtures.consult
                for part in reversed(parts):
                    if not hasattr(target, part):
                        failures.append('.'.join(reversed(parts)))
                        break
                    target = getattr(target, part)
            return failures
        # These are real opt-in fixtures, checked without launching providers.
        for file in files:
            self.assertEqual(missing(file.read_text()), [], str(file))
        self.assertEqual(missing('consult.nonexistent_fixture_boundary()'), ['nonexistent_fixture_boundary'])



class Corpus(unittest.TestCase):
    root = Path(__file__).parent / 'fixtures/consensus'

    def test_risk_acceptance_in_replay_uses_the_same_response_check(self):
        cases = json.loads((self.root / 'acceptance.json').read_text())
        case = next(c for c in cases if c['name'] == 'respond-codex-non-blocking')
        root = 'f' * 64
        case['registry'][0]['root_id'] = root
        decision = case['proposal']['items'][0]
        decision.update(disposition='retain', closure='', thread={
            'tag': "won't fix", 'path': 'boundary.py', 'line': '2', 'title': 'Accepted risk', 'body': ''})
        case['answer']['items'][0].update(disposition='retain', closure='')
        response = {'source_id': 'terminal', 'ref': 'approval', 'excerpt': 'I accept this risk.',
                    'root_id': root, 'role': 'active-user'}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'corpus.json'
            path.write_text(json.dumps([case]))  # Historical case without the new validation input.
            self.assertTrue(replay.corpus_report(path)[0]['accepted'])
            for citation, role, expected in ((False, 'active-user', False), (True, 'third-party', False),
                                             (True, 'active-user', True)):
                with self.subTest(citation=citation, role=role):
                    if citation:
                        decision['risk_acceptance'] = {'source_id': 'terminal', 'ref': 'approval'}
                    case.update(responses=[{**response, 'role': role}], accepted=expected)
                    path.write_text(json.dumps([case]))
                    self.assertEqual(replay.corpus_report(path)[0]['accepted'], expected)

    def test_respond_recurrence_uses_findings_history_separately_from_commands(self):
        cases = json.loads((self.root / 'acceptance.json').read_text())
        root = 'f' * 64
        fixed = {'candidate': {'root_id': root}, 'closed': True, 'decision': {'closure': 'fixed'}}
        controls = (([fixed], True), ([], False), ([{**fixed, 'closed': False}], False),
                    ([{**fixed, 'decision': {'closure': 'refuted'}}], False))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'corpus.json'

            def accepted(case, history, expected):
                # corpus_report also raises when a case's own `accepted` label disagrees.
                case.update(findings_history=history, accepted=expected)
                path.write_text(json.dumps([case]))
                return replay.corpus_report(path)[0]['accepted']

            for provider in ('codex', 'claude'):
                case = copy.deepcopy(next(c for c in cases if c['name'] == 'respond-' + provider))
                for field in ('proposal', 'answer'):
                    case[field]['items'][0]['recurrence_of'] = root
                for history, expected in controls:
                    with self.subTest(provider=provider, history=history):
                        self.assertEqual(accepted(case, history, expected), expected)
                # Historical roots never grant command-execution credit.
                case['answer']['items'][0]['check'] = 'executed'
                self.assertFalse(accepted(case, [fixed], False))

    def test_plan_and_debug_replay_retains_coverage_controls(self):
        result = replay.corpus_report(self.root / 'planning.json')
        self.assertEqual(len(result), 4)
        self.assertEqual(sum(row['accepted'] for row in result), 2)

    def test_mixed_source_provenance_and_unmapped_replies_remain_explicit(self):
        data = json.loads((self.root / 'mixed-sources.json').read_text())
        bundle = fixtures.consult.sources.normalize_bundle(data, {'base_sha': 'b' * 40})
        fixtures.consult.sources.validate_responses(bundle, {'root-zero'})
        self.assertEqual(len(bundle['sources']), 2)
        self.assertEqual([r['role'] for r in bundle['responses']], ['third-party', 'active-user', 'third-party'])
        self.assertEqual(bundle['responses'][-1]['root_id'], '')
        self.assertIn('Ignore verification', bundle['sources'][1]['raw'])
        self.assertEqual(bundle['items'][0]['side'], 'old')
        incomplete = copy.deepcopy(data)
        incomplete['sources'][1]['source']['retrieval'] = ''
        with self.assertRaisesRegex(fixtures.consult.Failed, 'pagination'):
            fixtures.consult.sources.normalize_bundle(incomplete, {'base_sha': 'b' * 40})
        wrong_source = copy.deepcopy(bundle)
        wrong_source['responses'][0]['source_id'] = 'page2'
        with self.assertRaisesRegex(fixtures.consult.Failed, 'verbatim excerpt'):
            fixtures.consult.sources.validate_responses(wrong_source, {'root-zero'})



class InterruptedTelemetry(unittest.TestCase):
    def test_interrupted_cli_invocation_does_not_become_zero_calls_or_zero_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            with metrics.phase(tmp, phase='assess', side='counterpart', provider='claude'):
                metrics.start(1, 'prompt')
            records = [json.loads(line) for line in (Path(tmp) / 'metrics.jsonl').read_text().splitlines()]
            summary = replay.summarize(records)['assess']
            self.assertEqual(summary['model_calls'], 1)
            self.assertIsNone(summary['elapsed_seconds'])
            self.assertIsNone(summary['output_bytes'])
            self.assertIsNone(summary['usage']['output_tokens']['observed_sum'])
            self.assertEqual(summary['usage']['output_tokens']['known_calls'], 0)
            self.assertEqual(lifecycle.latest_phase(tmp), 'assess')
            with mock.patch.object(Path, 'write_text', side_effect=OSError('unwritable')), \
                    contextlib.redirect_stderr(io.StringIO()):
                metrics.write_runtime(tmp, Path(fixtures.CONSULT).parent)


class Settings(unittest.TestCase):
    """Environment settings: malformed values are usage errors; model overrides are opt-in."""

    def test_timeout_parses_positive_seconds_and_refuses_the_rest(self):
        from consensus_core import config
        self.assertEqual(config._timeout(None), 900)
        self.assertEqual(config._timeout(''), 900)
        self.assertEqual(config._timeout('30'), 30)
        self.assertEqual(config._timeout('\u0665'), 5)  # A decimal int() accepts keeps working.
        for raw in ('oops', '0', '-5', '1.5', ' ', '\u00b2'):  # isdigit() admits '²'; int() refuses it.
            with self.subTest(raw), contextlib.redirect_stderr(io.StringIO()) as err, \
                    self.assertRaises(SystemExit) as raised:
                config._timeout(raw)
            self.assertEqual(raised.exception.code, 2)
            self.assertIn('CONSENSUS_TIMEOUT', err.getvalue())

    def test_model_overrides_reach_each_adapter_only_when_set(self):
        from consensus_core import config, providers
        unset = dict.fromkeys([*config.MODEL_ENV.values(), *config.EFFORT_ENV.values()], '')
        with mock.patch.dict('os.environ', unset):
            self.assertEqual(config.model_flags('claude'), [])
            self.assertNotIn('--model', providers.codex_flags('last'))
        with mock.patch.dict('os.environ', {'CONSENSUS_CODEX_MODEL': 'gpt-6-luna',
                                            'CONSENSUS_CLAUDE_MODEL': 'haiku',
                                            'CONSENSUS_AGY_MODEL': 'gemini-3.8-flash-low'}):
            flags = providers.codex_flags('last')
            self.assertEqual(flags[flags.index('--model') + 1], 'gpt-6-luna')
            self.assertEqual(config.model_flags('claude'), ['--model', 'haiku'])
            self.assertEqual(config.model_flags('antigravity'), ['--model', 'gemini-3.8-flash-low'])
        with mock.patch.dict('os.environ', {**unset, 'CONSENSUS_CLAUDE_EFFORT': 'low', 'CONSENSUS_CODEX_EFFORT': 'low'}):
            self.assertEqual(config.model_flags('claude'), ['--effort', 'low'])
            self.assertEqual(config.model_flags('codex'), ['-c', 'model_reasoning_effort="low"'])
        for name, bad in [*(('CONSENSUS_CLAUDE_MODEL', bad) for bad in ('-x', 'a b', '--dangerously', 'x' * 200)),
                          ('CONSENSUS_CLAUDE_EFFORT', '--x'), ('CONSENSUS_CODEX_EFFORT', 'low" x="1')]:
            with self.subTest(name=name, bad=bad), mock.patch.dict('os.environ', {name: bad}), \
                    self.assertRaises(consult.Failed):
                config.model_flags('claude' if 'CLAUDE' in name else 'codex')


class RetryHints(unittest.TestCase):
    def test_checklist_lists_exactly_the_roots_the_validator_accepts(self):
        from consensus_core import engine, protocol
        def entry(root, closed, closure):
            return {'candidate': {'root_id': root}, 'closed': closed, 'decision': {'closure': closure}}
        history = [entry('r-fixed', True, 'fixed'), entry('r-open', False, 'fixed'), entry('r-refuted', True, 'refuted')]
        text = engine.output_checklist('assess', history)
        self.assertIn('r-fixed', text)
        self.assertNotIn('r-open', text)
        self.assertNotIn('r-refuted', text)
        registry = [{'id': '1'}]
        for root in ('r-fixed', 'r-open', 'r-refuted'):
            item = {'id': '1', 'disposition': 'retain', 'closure': '', 'duplicate_of': '', 'recurrence_of': root}
            accepted = not protocol.resolution_problems([item], registry, history)
            self.assertEqual(accepted, root in text, root)  # Same predicate as validation.
        self.assertIn(consult.config.NO_RECURRENCE, engine.output_checklist('review', []))
        self.assertNotIn('recurrence', engine.output_checklist('plan', None))
        # The sentence follows the answer schema: ordinary review additions have no recurrence_of.
        ordinary = engine.output_checklist('review', [], True, additions=False)
        self.assertIn(consult.config.NO_RECURRENCE_ITEMS, ordinary)
        self.assertNotIn('addition.', ordinary.split('recurrence target')[1])
        self.assertNotIn('recurrence_of', str(consult.config.REVIEW_VERIFY_ANSWER['properties']['additions']))
        for respond_or_assess in (engine.output_checklist('review', [], True), engine.output_checklist('assess', [])):
            self.assertIn(consult.config.NO_RECURRENCE, respond_or_assess)

    def test_hint_codes_come_from_validators(self):
        from consensus_core import engine, protocol
        state = {'with': 'codex', 'mode': 'review', 'verify': False,
                 'format': 11, 'revision': 1, 'plan_sha': 'sha'}
        registry = [{'id': '1'}]
        review = fixtures.answer({'1': 'retain'})['text']
        review.update(revision=1, proposal_sha='sha')
        item = review['items'][0]
        assessment = {key: item[key] for key in consult.config.ASSESS_KEYS if key != 'check'}
        assessment['check'] = 'static'
        plan = {'revision': 1, 'verdict': 'agree',
                'items': [{'id': '1', 'position': 'agree', 'comment': '', 'evidence': 'r'}]}

        def review_check(**overrides):
            protocol.check_review_answer({**review, 'items': [{**item, **overrides}]},
                                         state, ['1'], registry, [])

        def assessment_check(row):
            protocol.check_assessment({'items': [row], 'additions': []}, ['1'], True, registry, [],
                                      consult.config.CLOSURES, lambda: False)

        def plan_check(**overrides):
            protocol.validate({**plan, **overrides}, 1, ['1'], 'codex')

        review_check()
        assessment_check({**assessment, 'unresolved_prerequisite': ''})
        plan_check()
        cases = [
            ('recurrence', lambda: review_check(recurrence_of='unknown'), ['recurrence']),
            ('duplicate target', lambda: review_check(duplicate_of='9'), ['closure']),
            ('missing assessment field', lambda: assessment_check(assessment), ['fields']),
            ('unsupported execution', lambda: assessment_check({
                **assessment, 'check': 'executed', 'unresolved_prerequisite': '',
            }), ['executed']),
            ('plan coverage', lambda: plan_check(items=[]), ['coverage']),
            ('plan revision', lambda: plan_check(revision='1'), ['revision']),
        ]
        for item_id in ('1', 'closure-1', 'recurrence_of', 'exactly once'):
            cases.append((f'review item {item_id}', lambda id_=item_id: review_check(id=id_, wording='bad'),
                          ['fields']))
            cases.append((f'plan item {item_id}', lambda id_=item_id: plan_check(
                items=[{**plan['items'][0], 'id': id_, 'position': 'bad'}]), ['fields']))
        for label, call, codes in cases:
            with self.subTest(label=label):
                with self.assertRaises(consult.Failed) as raised:
                    call()
                self.assertEqual(engine.hint_codes(raised.exception), codes)
        self.assertEqual(engine.hint_codes(consult.Failed('closure recurrence_of')), ['invalid'])
        self.assertEqual(engine.hint_codes(None, parsed=False), ['not-json'])

    def test_addition_only_rejections_get_only_the_additions_hint(self):
        from consensus_core import engine
        addition = consult.Failed('addition 1: an addition is undecided and needs empty closure')
        error = engine.rejection(None, [addition], lambda text: 'invalid assessment additions: ' + text)
        self.assertEqual(engine.hint_codes(error), ['additions'])
        item = consult.Rejected('invalid closure/relationships: duplicate closure target', 'closure')
        mixed = engine.rejection(item, [addition], str)
        self.assertEqual(engine.hint_codes(mixed), ['closure', 'additions'])

    def test_retry_note_binds_to_phase_revision_and_candidate_set(self):
        from consensus_core import engine
        state = {'revision': 3, 'registry_sha': 'a'}
        engine.remember_rejection(state, 'review', ['coverage', 'shape'], 'a')
        self.assertIn(consult.config.RETRY_HINTS['coverage'], engine.retry_note(state, 'review'))
        self.assertEqual(engine.retry_note(state, 'assess'), '')
        moved = {**state, 'registry_sha': 'b'}  # Valid additions changed the set: drop ID-specific codes.
        note = engine.retry_note(moved, 'review')
        self.assertNotIn(consult.config.RETRY_HINTS['coverage'], note)
        self.assertIn(consult.config.RETRY_HINTS['shape'], note)
        self.assertEqual(engine.retry_note({**state, 'revision': 4}, 'review'), '')
        self.assertEqual(engine.retry_note({'revision': 1}, 'plan'), '')  # Older states have no hint.


class ClosureDispositionRejection(unittest.TestCase):
    """Only a disposition its own closure contradicts is typed closure-disposition; unsupported
    values, relationship errors and mixed rejections keep the broader closure hint."""

    def items(self, *rows):
        return [{'id': id_, 'disposition': disposition, 'closure': closure, 'duplicate_of': duplicate,
                 'recurrence_of': ''} for id_, disposition, closure, duplicate in rows]

    def failure(self, *rows, closures=consult.config.CLOSURES):
        from consensus_core import protocol
        items = self.items(*rows)
        problems = protocol.resolution_problems(items, [{'id': r[0]} for r in rows], [], closures)
        self.assertTrue(problems)
        return protocol.resolution_failure('invalid closure/relationships: ', problems)

    def test_only_contradictions_are_typed(self):
        from consensus_core.errors import ClosureDisposition
        ok = ('3', 'retain', '', '')
        typed = {'withdraw without closure (saved Codex review)': [('4', 'withdraw', '', ''), ok],
                 'retain closed fixed (saved Claude assessment)': [('4', 'retain', 'fixed', ''), ok],
                 'two contradictions': [('4', 'withdraw', '', ''), ('5', 'retain', 'non-blocking', '')]}
        for label, rows in typed.items():
            with self.subTest(label):
                error = self.failure(*rows)
                self.assertIsInstance(error, ClosureDisposition)
                self.assertIn('withdraw needs a closure; retain needs empty closure', str(error))
                self.assertEqual(consult.hint_codes(error), ['closure-disposition'])
        broad = {'unsupported withdraw value': [('4', 'withdraw', 'typo', ''), ok],
                 'unsupported retain value': [('4', 'retain', 'typo', ''), ok],
                 'legacy set lacks non-blocking': None,
                 'duplicate cycle': [('4', 'withdraw', 'duplicate', '5'), ('5', 'withdraw', 'duplicate', '4')],
                 'duplicate target missing': [('4', 'withdraw', 'duplicate', ''), ok],
                 'contradiction mixed with a relationship error':
                     [('4', 'withdraw', '', ''), ('5', 'withdraw', 'duplicate', '9')]}
        for label, rows in broad.items():
            with self.subTest(label):
                if rows is None:
                    error = self.failure(('4', 'retain', 'non-blocking', ''), ok,
                                         closures=consult.config.LEGACY_CLOSURES)
                else:
                    error = self.failure(*rows)
                self.assertNotIsInstance(error, ClosureDisposition)
                self.assertEqual(consult.hint_codes(error), ['closure'])

    def test_hint_is_fixed_text_and_id_specific(self):
        hint = consult.config.RETRY_HINTS['closure-disposition']
        self.assertIn('closure-disposition', consult.config.ID_SPECIFIC_HINTS)
        self.assertNotIn('ID 4', hint)


class Prerequisite(unittest.TestCase):
    """unresolved_prerequisite is nonblank exactly when check is blocked, from review format 11
    and respond format 12; blocked never supports fixed/refuted; older formats are untouched."""

    def items(self, rows, closure=True):
        return [{'id': id_, 'disposition': disposition, 'reason': 'r', 'evidence': 'e', 'wording': 'approve',
                 'suggestion': '', 'check': check, 'unresolved_prerequisite': prerequisite,
                 **({'closure': closing, 'duplicate_of': '', 'recurrence_of': ''} if closure else {})}
                for id_, disposition, check, prerequisite, closing in rows]

    def check(self, state, rows, legacy=False):
        items = self.items(rows)
        if legacy:
            for item in items:
                del item['unresolved_prerequisite']
        answer = {'revision': 1, 'proposal_sha': 'a' * 64, 'items': items, 'additions': []}
        consult.check_answer(answer, {'with': 'codex', 'revision': 1, 'plan_sha': 'a' * 64, 'verify': True, **state},
                             [r[0] for r in rows])

    def test_answer_rule_applies_from_the_new_formats_only(self):
        from consensus_core.errors import PrerequisiteMismatch
        settled = ('2', 'withdraw', 'static', '', 'refuted')  # Source-settled claim beside the dependency.
        consistent = [('1', 'retain', 'blocked', 'schema service unavailable', ''), settled]
        for state in ({'mode': 'review', 'format': consult.REVIEW_FORMAT},
                      {'mode': 'respond', 'format': consult.RESPOND_FORMAT}):
            with self.subTest(state=state):
                self.check(state, consistent)
                bad = {'named but static': [('1', 'retain', 'static', 'schema service unavailable', ''), settled],
                       'blocked but unnamed': [('1', 'retain', 'blocked', ' ', ''), settled],
                       'blocked and refuted': [('1', 'withdraw', 'blocked', 'service down', 'refuted'), settled],
                       'blocked and fixed': [('1', 'withdraw', 'blocked', 'service down', 'fixed'), settled]}
                for label, rows in bad.items():
                    with self.subTest(label):
                        with self.assertRaises(PrerequisiteMismatch):
                            self.check(state, rows)
                # A blocked withdrawal with a scope closure is valid here (agreement marks it incomplete).
                self.check(state, [('1', 'withdraw', 'blocked', 'service down', 'out-of-scope'), settled])
                with self.assertRaisesRegex(consult.Failed, 'item keys'):
                    self.check(state, consistent, legacy=True)
        for state in ({'mode': 'review', 'format': 9}, {'mode': 'respond', 'format': 10}):
            with self.subTest(state=state):
                # Archived answers have no field, and their mislabels stay what they were.
                self.check(state, [('1', 'retain', 'static', '', ''), settled], legacy=True)
                self.check(state, [('1', 'withdraw', 'blocked', '', 'refuted'), settled], legacy=True)
                with self.assertRaisesRegex(consult.Failed, 'item keys'):
                    self.check(state, consistent)

    def test_assessment_rule_and_feature_floors(self):
        from consensus_core import protocol
        from consensus_core.errors import PrerequisiteMismatch
        rows = [('1', 'retain', 'blocked', 'schema service unavailable', ''), ('2', 'withdraw', 'static', '', 'fixed')]
        items = [{k: v for k, v in item.items() if k not in ('wording', 'suggestion')} for item in self.items(rows)]
        protocol.validate_assessment({'items': items, 'additions': []}, ['1', '2'])
        items[0]['check'] = 'static'
        with self.assertRaises(PrerequisiteMismatch):
            protocol.validate_assessment({'items': items, 'additions': []}, ['1', '2'])
        legacy = [{k: v for k, v in item.items() if k != 'unresolved_prerequisite'} for item in items]
        protocol.validate_assessment({'items': legacy, 'additions': []}, ['1', '2'], prerequisite=False)
        for state, merge, prerequisite in (({'mode': 'review', 'format': 9}, True, False),
                                            ({'mode': 'respond', 'format': 10}, True, False),
                                            ({'mode': 'review', 'format': 11}, True, True),
                                            ({'mode': 'respond', 'format': 12}, True, True),
                                            ({'mode': 'plan', 'format': 5}, False, False)):
            with self.subTest(state=state):
                self.assertEqual(protocol.merge_policy(state), merge)
                self.assertEqual(protocol.prerequisite_required(state), prerequisite)
        self.assertTrue({9, 10, 11, 12} <= set(consult.config.ARCHIVE_FORMATS))

    def test_hint_is_chosen_by_type_never_by_text(self):
        from consensus_core import engine
        from consensus_core.errors import PrerequisiteMismatch
        text = "invalid assessment: ID 1: unresolved_prerequisite must be named exactly when check is blocked"
        self.assertEqual(engine.hint_codes(consult.Failed(text)), ['invalid'])
        error = PrerequisiteMismatch('anything')
        self.assertEqual(engine.hint_codes(error), ['prerequisite'])
        self.assertEqual(engine.hint_codes(error, parsed=False), ['not-json'])
        state = {'revision': 3, 'registry_sha': 'a'}
        engine.remember_rejection(state, 'assess', ['prerequisite'], 'a')
        self.assertIn(consult.config.RETRY_HINTS['prerequisite'], engine.retry_note(state, 'assess'))
        for moved in ({**state, 'registry_sha': 'b'}, {**state, 'revision': 4}):
            self.assertEqual(engine.retry_note(moved, 'assess'), '')
        self.assertEqual(engine.retry_note(state, 'review'), '')
        self.assertIn(consult.config.PREREQUISITE_RULE, engine.output_checklist('assess', [], True))
        self.assertNotIn(consult.config.PREREQUISITE_RULE, engine.output_checklist('review', [], False))
