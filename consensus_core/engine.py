"""One exchange with a counterpart agent harness, for the consensus skill (SKILL.md)."""
from contextlib import contextmanager
from contextlib import nullcontext
from pathlib import Path
import argparse
import datetime as dt
import json
import os
import re
import signal
import sys
import tempfile

import check_env

# capture, config, integrity, process, providers, registry and sources are also reached
# through this module by tests and fixtures.
from . import (
    capture, config, discovery, integrity, metrics, process, projections, providers, readiness, registry, sources,
)
from .capture import execution_history, execution_note, has_execution, verification_scratch
from .config import (
    AGREED, ASSESS, ASSESSMENT, CANDIDATES, CANDIDATE_MODES, CANDIDATE_TEXT, DEFAULT_WITH,
    DRIVER_REVIEW, FAILED, FIXED, FORMAT, GUIDANCE, HARNESS_ENV, INVALID_LIMIT, INVENTORY,
    NO_CONSENSUS, OBJECTIONS, OK, PINNED, PROGRESS_KEYS, REGISTER_KEYS, RELATION_KEYS, RESOLUTION_GUIDANCE,
    RESPOND_ANSWER, RESPOND_FORMAT, RESPOND_REGISTER_KEYS, REVIEW, REVIEWED, REVIEW_ANSWER,
    REVIEW_FORMAT, REVIEW_VERIFY_ANSWER, ROLE, ROUNDS, SCOPE, SIDES, STATE_ROOT, STRUCTURE, USAGE,
    VERDICT, VERIFY,
)
from .errors import Cancelled, Failed, cancel
from .lifecycle import latest_failure, summaries
from .integrity import changes, dirty, entry, git, head, plan_digest, snapshot
from .protocol import (
    agreed, by_root, candidate_mode, check_answer, check_review_answer, judge, last_items, plan_ids, resolution_problems,
    structured_decisions, validate, validate_assessment,
)
from .providers import TURN, antigravity_runtime, side_of
from .readiness import expected_format, open_or_fail, unusable
from .registry import (
    added_candidate, addition_source, additions, append, bind_provider_key, candidates, collected,
    history_items, in_scope, inventory, load_parent, local_scope, location_status, next_ids,
    pin_artifact, pinned_json, read_proposal, source_candidate, source_note, source_pins,
)
from .rendering import (
    denied_note, driver_note, listed, outcome, render, render_proposal, round_table, suggested,
    where, wording_objected,
)
from .reports import review_outcome, threads, validation_index
from .sources import normalize_bundle, reopening, source_map, source_root, validate_responses
from .storage import atomic, dumps, load, locked, log, read_message, save, sha256, sha256_text


def retry_cause(invalid):
    """Callers count an attempt before its call, so a second invalid answer in a row is a retry."""
    return 'invalid-answer' if invalid > 1 else None


def turn(run, state, prompt, schema, side='counterpart', brief=True, phase=None, retry=None):
    phase = phase or ('native-review' if prompt is None else 'inventory' if schema == INVENTORY else 'ask')
    with metrics.phase(run, phase=phase, side=side, provider=side_of(state, side)[0], retry_cause=retry):
        result = _turn(run, state, prompt, schema, side, brief, phase)
        metrics.answer(result[0])
        return result


def _turn(run, state, prompt, schema, side='counterpart', brief=True, phase=None):
    """One turn of side's harness (the counterpart's, or in review mode the driver's own
    review), bracketed by the repository check, resuming that side's session. A prompt of
    None runs the side's own /review on the run's scope instead of sending it a message;
    the counterpart's role brief then waits for the first message sent with brief.

    The run is `in-progress` on disk from before the first snapshot until the second
    one passes. A consult.py killed in between (SIGKILL, OOM, Android's phantom-process
    killer, a second signal mid-check) leaves it so, and unusable() refuses it: the
    next turn's snapshot would otherwise absorb whatever the counterpart wrote.
    """
    repo = state['repo']
    harness, holder, key = side_of(state, side)
    session = holder[key]
    capture, scratch = None, None
    if (state['verify'] and candidate_mode(state) and side == 'counterpart'
            and phase in ('assess', 'ask', 'review')):
        collected(state, assessing=phase == 'assess')
        history = execution_history(run, state)
        state['execution_attempts'] += 1
        # Reserve the number durably before mkdir, scratch setup or a signal can
        # leave an orphan directory that the next ask would otherwise allocate again.
        save(run, state)
        root = (Path(run) / 'executions' / f'{state["execution_attempts"]:03}').resolve()
        root.mkdir(parents=True)
        (root / 'raw.ndjson').touch()
        scratch = verification_scratch(repo)
        capture = {'raw': root / 'raw.ndjson', 'scratch': scratch.name}
        ledger_note = projections.execution_manifest(run, state, history)
        prompt += VERIFY[state['mode']].format(environment=', '.join(HARNESS_ENV), scratch=scratch.name,
                                      ledger=ledger_note, check_guidance=check_env.guidance().strip())
    frozen = candidate_mode(state) and state['scope'] is not None
    if not frozen:  # The commit this turn saw; outcome.md and threads.md name the agreeing turn's.
        state['head'] = head(repo)
    scope = None
    if state['base_sha']:
        if not head(repo, state['base_sha']):
            raise Failed(f'the pinned base {state["base_sha"]} ({state["base"]}) is no longer in {repo}')
        scope = f'{state["base_sha"]}...{state["head"]}'
        if prompt is None and state['mode'] == 'respond':  # Follow-up discovery may be narrowed.
            scope = discovery.native_scope(run, state)
        if prompt is not None:
            prompt = SCOPE.format(base=state['base'], base_sha=state['base_sha'], head_sha=state['head'],
                                  fixed=FIXED[state['mode']]) + prompt
    briefing = prompt is not None and brief and side == 'counterpart'
    if briefing and not holder['briefed']:
        prompt = ROLE.format(mode=state['mode'], guidance=GUIDANCE[state['mode']], title=state['title']) \
            + (REVIEWED if session and (state['mode'] == 'review' or state.get('discover')) else '') + '\n' + prompt
    state['status'] = 'in-progress'
    save(run, state)
    before = snapshot(repo)
    answered = None
    try:
        if candidate_mode(state):
            in_scope(state)
        # Whether the turn sees uncommitted changes: every review reads the working tree, so
        # threads.md must not tie its locations to HEAD. Inside the bracket: `git status`
        # runs clean filters, which can write.
        state['dirty'] = dirty(repo)
        thread, text, denied = TURN[harness](run, state, session, prompt, schema, scope, capture=capture)
        if not thread or (session and thread != session):
            raise Failed(f'{harness} reported thread {thread!r}, expected {session or "a new one"}')
        if not text.strip():
            raise Failed(f'{harness} returned an empty answer')
        answered = thread
    finally:  # A turn that failed, timed out or was cancelled may still have written.
        cleanup_warning = None
        if scratch:
            try:
                scratch.cleanup()
            except OSError as error:
                cleanup_warning = f'scratch cleanup failed ({scratch.name}): {error}'
        try:
            try:
                changed = changes(before, snapshot(repo))
                why = changed and (f'{harness} changed the repository during its turn; run aborted. '
                                   f'Inspect before continuing: {", ".join(changed)}')
            except Failed as error:  # A repository that cannot be read is not a verified one.
                why = f'could not verify the repository after the turn; run aborted: {error}'
            if not why and candidate_mode(state):
                try:
                    candidates(run, state)  # External artifacts are outside the repository snapshot.
                except (Failed, OSError, ValueError) as error:
                    why = f'could not verify review artifacts after the turn; run aborted: {error}'
            if why:
                state['status'] = 'aborted'
                save(run, state)
                raise Failed(why) from None
            # Verified: only now is the run usable again, and only a validated thread is kept.
            state['status'] = 'open'
            if answered:
                holder[key] = answered
                holder['briefed'] = holder['briefed'] or briefing
                if capture is not None:
                    ledger = {'turn': state['execution_attempts'], 'phase': phase, 'provider': harness,
                              'session': answered, 'scope': state['scope'],
                              'artifact': str(root / 'commands.json'), 'commands': capture['commands'],
                              'limitations': capture['limitations'], 'cwd': repo,
                              'observed_at': dt.datetime.now(dt.timezone.utc).isoformat()}
                    if state['mode'] == 'respond':
                        ledger.update(source_sha=state['supplied']['sha'], initial_sha=state['initial']['sha'])
                    atomic(root / 'commands.json', dumps(ledger))
                    state['executions'].append({'turn': ledger['turn'], 'sha': sha256(root / 'commands.json'),
                                                'raw_sha': sha256(root / 'raw.ndjson')})
            save(run, state)
        finally:
            if cleanup_warning:
                print(f'consult: {cleanup_warning}', file=sys.stderr)
    return text, denied


def driver():
    """The harness running this consult.py, from the marker each sets in its shell; None
    when neither is set or both are (a harness started from the other inherits its marker)."""
    found = [name for name, marker in (('claude', 'CLAUDECODE'), ('codex', 'CODEX_THREAD_ID')) if os.environ.get(marker)]
    return found[0] if len(found) == 1 else None


def cmd_new(args):
    repo = git(Path.cwd(), 'rev-parse', '--show-toplevel').decode().strip()
    if args.verify and STATE_ROOT.resolve().is_relative_to(Path(repo).resolve()):
        raise Failed('verification artifacts must live outside the repository; set XDG_STATE_HOME accordingly')
    base_sha = args.base and head(repo, args.base)  # Pinned: a fetch mid-run must not move the scope.
    if args.base and not base_sha:  # Now, not on the first turn: a typo must not cost a run.
        raise Failed(f'--base {args.base} is not a commit in {repo}')
    runtime = antigravity_runtime() if args.counterpart == 'antigravity' else None
    slug = re.sub(r'[^a-z0-9]+', '-', args.title.lower()).strip('-')[:40] or 'run'
    STATE_ROOT.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix=f'{dt.datetime.now():%Y%m%d-%H%M}-{slug}-', dir=STATE_ROOT))
    (run / 'lock').touch(exist_ok=False)
    state = {'format': expected_format({'mode': args.mode}),
             'with': args.counterpart, 'driver': args.driver, 'mode': args.mode,
             'verify': args.verify, 'executions': [], 'execution_attempts': 0,
             'title': args.title, 'repo': repo, 'base': args.base, 'base_sha': base_sha, 'head': None,
             'dirty': None, 'thread': None, 'briefed': False, 'revision': 0, 'plan_sha': None, 'rounds': 0,
             'max_rounds': args.rounds or ROUNDS[args.mode], 'status': 'open'}
    if runtime:
        state['antigravity_runtime'] = runtime
    if candidate_mode(state):
        (run / 'candidates.json').write_text('[]\n')
        state.update(registry_sha=sha256(run / 'candidates.json'), scope=None, attempts=0, invalid=0, stalls=0,
                     last=None)
        if args.mode == 'respond':
            state.update(supplied=None, initial=None, assessment=None, assess_attempts=0, assess_invalid=0,
                         discover=args.discover, previous=str(Path(args.previous).resolve()) if args.previous else None,
                         discovery_scope=(args.discovery_scope or 'auto') if args.discover else None,
                         artifacts={}, lineage_namespace=entry(str(run)))
        if args.mode == 'review' or args.discover:
            state['sides'] = {'driver': {'phase': 'not-started', 'session': None, 'briefed': False,
                                         'source_sha': None},
                              'counterpart': {'phase': 'not-started', 'source_sha': None}}
    else:
        (run / 'plan.md').write_text('')
    save(run, state)
    metrics.write_runtime(run, Path(__file__).parent.parent)
    (run / 'transcript.md').write_text(f'# {args.title}\n\n{args.mode}, counterpart {args.counterpart}, '
                                       f'repo {repo}\n')
    print(run)
    print(f'counterpart: {args.counterpart}', file=sys.stderr)
    return OK


def cmd_roots(args):
    snapshot = load_parent(args.run, git(Path.cwd(), 'rev-parse', '--show-toplevel').decode().strip())
    print(json.dumps({'parent_snapshot': snapshot['digest'], 'findings': [
        {'parent_id': h['parent_id'], 'root_id': h['candidate']['root_id'],
         'claim': h['candidate']['claim'], 'closed': h['closed']} for h in snapshot['history']]}, indent=2))
    return OK


def require_usable(state):
    open_or_fail(state)
    if not readiness.diagnostic_state(state):
        raise Failed('run state is malformed; inspect it, then start a new run with `new`')


@contextmanager
def active_run(run):
    """Yield the run's (state, registry), verified under its lock; registry is None outside candidate modes."""
    create_lock = not (Path(run) / 'lock').exists()
    if create_lock:
        # Invalid records must not gain files. Existing locks can be acquired
        # read-only first, so a live turn is not diagnosed as an interruption.
        require_usable(load(run))
    with locked(run, create=create_lock):
        state = load(run)
        require_usable(state)
        registry = candidates(run, state) if candidate_mode(state) else None
        try:
            yield state, registry
        except BaseException as error:
            # Diagnostics cannot replace the primary error, even if state itself
            # became unreadable during the failing command.
            try:
                status = load(run).get('status')
            except (Failed, OSError, ValueError, AttributeError):
                status = 'unknown; state unreadable'
            metrics.append(run, 'failures.jsonl', {
                'event': 'command-failure', 'exception': type(error).__name__, 'message': str(error),
                'cancelled': isinstance(error, (Cancelled, KeyboardInterrupt)),
                'status': status, 'observed_at': dt.datetime.now(dt.timezone.utc).isoformat()})
            raise


def cmd_findings(args):
    with active_run(args.run) as (state, registry):
        return findings(args, state, registry)


def findings(args, state, registry):
    """One side's own /review, stored verbatim, then listed by the same session as candidates.
    A failed listing leaves the stored review: a retry resumes that session and lists again."""
    run, side = Path(args.run), args.side
    if state['mode'] != 'review' and not (state['mode'] == 'respond' and state['discover']):
        next_step = 'supply and assess' if state['mode'] == 'respond' else 'ask'
        raise Failed(f'findings runs a code review; this is a {state["mode"]} run: use {next_step}')
    if state['mode'] == 'respond':
        if not state['supplied']:
            raise Failed('respond discovery needs supply first')
        if state['initial'] or state['assessment']:
            raise Failed('discovery must finish before assess begins')
    progress = state['sides'][side]
    harness = side_of(state, side)[0]
    if progress['phase'] == 'inventory-complete':
        raise Failed(f'the {side} side\'s findings are already registered; add a missed candidate with register')
    source = run / 'sources' / f'{side}-review.md'
    if progress['phase'] == 'not-started':
        if side == 'counterpart' and state['thread']:
            raise Failed('findings is the blind round: it must be the first turn of the counterpart\'s thread')
        text, denied = turn(run, state, None, None, side)
        source.parent.mkdir(exist_ok=True)
        atomic(source, text)
        progress.update(phase='raw-complete', source_sha=sha256(source))
        save(run, state)
        log(run, f'{side} ({harness}) runs its own /review', text + denied_note(denied))
        print(text + denied_note(denied))
    text, _ = turn(run, state, STRUCTURE.format(review=source.read_text().strip()), INVENTORY, side, brief=False)
    added = append(run, state, registry, inventory(text, state, side))
    progress['phase'] = 'inventory-complete'
    save(run, state)
    found = listed(added) or 'none: the review is clean'
    log(run, f'{side} ({harness}) lists its findings', found)
    print(f'\nregistered from the {side} review:\n{found}')
    return OK


def cmd_supply(args):
    with active_run(args.run) as (state, registry):
        run = Path(args.run)
        if state['mode'] != 'respond':
            raise Failed('supply is only for respond mode')
        if state['supplied']:
            raise Failed('findings already supplied; start a new run for another source snapshot')
        text = read_message()
        try:
            data = json.loads(text) if text.strip() else {'sources': [], 'items': [], 'responses': []}
        except ValueError:
            raise Failed('supply needs JSON {source, raw, items} or {sources, items, responses}') from None
        bundle = normalize_bundle(data, state)
        parent = None
        if state['previous']:
            parent = load_parent(state['previous'], state['repo'])
        history = parent['history'] if parent else []
        if not bundle['items'] and not state['discover'] and not (parent and (parent['active'] or parent['empty'])):
            raise Failed('no active findings: empty input requires discovery or an agreed-empty parent')
        encoded = dumps(data)
        digest = sha256_text(encoded)
        entries = []
        if parent:
            raw = json.dumps(parent['saved'], indent=1)
            bundle['sources'].append({'id': 'parent', 'source': {
                'kind': 'pasted', 'label': 'Previous run recorded history', 'url': '',
                'head': parent['head'] or '', 'retrieval': parent['limitation']},
                'raw': raw, 'path': 'sources/parent-snapshot.json'})
            # Inherited findings come first, so append() gives them these child IDs.
            child_ids = dict(zip((h['parent_id'] for h in parent['active']),
                                 next_ids(registry, len(parent['active']))))
            for h in parent['active']:
                c = h['candidate']
                inherited = {**c, 'origin': 'inherited', 'source_id': 'parent', 'ref': h['parent_id'],
                             'excerpt': c['claim'],
                             'previous': h['decision'], 'parent_id': h['parent_id']}
                if 'duplicate_of' in c:
                    inherited['duplicate_of'] = child_ids.get(c['duplicate_of'], '')
                entries.append(inherited)
            bundle['parent'] = {k: parent[k] for k in ('digest', 'path', 'head', 'scope', 'limitation')}
            bundle['parent']['files'] = {name: f'sources/parent-files/{sha}.txt'
                                         for name, sha in parent['saved']['files'].items()}
            bundle['parent']['mapping'] = [{'parent_id': c['parent_id'], 'root_id': c['root_id'],
                                           'child_id': child_ids[c['parent_id']]} for c in entries]
        sources = source_map(bundle)
        historical = by_root(history)
        past = [h['candidate'] for h in history]
        for n, item in enumerate(bundle['items'], 1):
            if not isinstance(item, dict) or not isinstance(item.get('source_id'), str) \
                    or item['source_id'] not in sources:
                raise Failed('supplied item needs a known source_id')
            source = sources[item['source_id']]
            known = past + entries
            root = item.get('root_id') or source_root(state, source, item.get('ref', ''), known)
            supplied = source_candidate(state['repo'], {**item, 'root_id': root}, source['raw'], f'item {n}', digest)
            if root in historical:
                supplied.update(reopening(root, supplied['claim'], historical, entries, f'item {n}',
                                          '; omit it from items and map replies in responses to this root_id'))
            bind_provider_key(supplied, source)
            entries.append(supplied)
        refs = [(c['source_id'], c['ref']) for c in entries]
        roots = [c['root_id'] for c in entries]
        if len(refs) != len(set(refs)) or len(roots) != len(set(roots)):
            raise Failed('supplied refs/roots must be unique per source; attach replies to inherited roots')
        validate_responses(bundle, set(roots) | historical.keys())
        with local_scope(run, state, starting=True):
            root = run / 'sources'
            root.mkdir(exist_ok=True)
            atomic(root / 'supplied.raw', data.get('raw', json.dumps(data)))
            atomic(root / 'supplied.json', encoded)
            for source in bundle['sources']:
                pin_artifact(run, state, source['path'], source['raw'])
            if parent:
                for name, raw in parent['files'].items():
                    pin_artifact(run, state, bundle['parent']['files'][name], raw)
            bundle['sources'] = [{k: v for k, v in source.items() if k != 'raw'} for source in bundle['sources']]
            pin_artifact(run, state, 'history', dumps({'items': history}))
            if state['discover']:
                selected = discovery.select(run, state, parent)
                pin_artifact(run, state, 'discovery', dumps(selected))
                metrics.append(run, 'metrics.jsonl', {
                    'event': 'discovery-scope', 'effective': selected['effective'], 'reason': selected['reason'],
                    'delta_stat': selected['delta_stat'], 'full_stat': selected['full_stat'],
                    'observed_at': dt.datetime.now(dt.timezone.utc).isoformat()})
            pin_artifact(run, state, 'bundle', dumps(bundle))
            for item in entries:
                item['location_status'] = location_status(state, item)
            state['supplied'] = {'sha': digest, 'raw_sha': sha256(root / 'supplied.raw')}
            added = append(run, state, registry, entries)
        log(run, 'driver supplies findings', source_note(run, state) + '\n' + listed(added))
        next_step = 'Collect both findings inventories, then investigate and assess.' if state['discover'] else \
                    'Investigate every ID, write proposal.json, then assess RUN </dev/null.'
        selected = discovery.manifest(run, state)
        scope_line = (f'Fresh discovery: {selected["effective"]} {discovery.target(selected)} '
                      f'({selected["reason"]}).\n' if selected else '')
        print(f'Supplied {len(added)} finding(s); local HEAD {state["head"]}.\n{scope_line}{next_step}')
        return OK


def cmd_assess(args):
    with active_run(args.run) as (state, registry):
        run = Path(args.run)
        if state['mode'] != 'respond':
            raise Failed('assess is only for respond mode')
        collected(state, assessing=True)
        if state['assessment']:
            raise Failed('independent assessment already complete; use review')
        proposal = read_proposal(run, state, registry)
        with local_scope(run, state):
            if not state['initial']:
                path = run / PINNED['initial']
                atomic(path, dumps(proposal))
                state['initial'] = {'sha': sha256(path)}
            state['assess_attempts'] += 1
            state['assess_invalid'] += 1
        ids = [c['id'] for c in registry]
        prompt = ASSESS.format(source=source_note(run, state), candidates=json.dumps(projections.candidate_index(registry), indent=1),
                               ids=', '.join(ids)) + RESOLUTION_GUIDANCE
        try:
            text, denied = turn(run, state, prompt, ASSESSMENT, phase='assess',
                                 retry=retry_cause(state['assess_invalid']))
        except BaseException:
            state['assess_invalid'] -= 1
            save(run, state)
            raise
        try:
            answer = json.loads(text)
        except ValueError:
            answer = None
        kept, malformed = additions(answer, state, 0, run, registry)
        added = append(run, state, registry, kept)  # turn() has just checked scope and repository.
        save(run, state)
        try:
            validate_assessment(answer, ids)
            resolution_errors = resolution_problems(answer['items'], registry, history_items(run))
            if resolution_errors:
                raise Failed('invalid assessment: ' + '; '.join(resolution_errors))
            if malformed:
                raise Failed('invalid assessment additions: ' + '; '.join(malformed))
            if any(i['check'] == 'executed' for i in answer['items']) \
                    and not has_execution(execution_history(run, state)):
                raise Failed('invalid assessment: executed claimed without recognized completed command')
        except Failed as error:
            path = run / 'sources' / f'assessment-{state["assess_attempts"]:03}.invalid.json'
            atomic(path, text)
            if state['assess_invalid'] >= INVALID_LIMIT:
                state['status'] = 'failed'
            save(run, state)
            log(run, 'invalid assessment', f'{error}; raw answer: {path}; additions: {listed(added)}')
            raise Failed(f'{error}; raw answer: {path}; '
                         + ('three invalid assessments: run failed' if state['status'] == 'failed'
                            else 'no round used; decide any additions and retry assess (initial draft stays pinned)'))
        path = run / PINNED['assessment']
        atomic(path, dumps({'answer': answer, 'scope': state['scope'],
                            'sources': source_pins(state), 'ids': ids}))
        state['assessment'] = {'sha': sha256(path)}
        state['assess_invalid'] = 0
        save(run, state)
        log(run, 'independent counterpart assessment', text + denied_note(denied)
            + execution_note(execution_history(run, state)))
        print(text + denied_note(denied))
        print('Assessment complete; no agreement or round used. Decide additions, then review RUN </dev/null.')
        return OK


def cmd_register(args):
    with active_run(args.run) as (state, registry):
        return register(args, state, registry)


def register(args, state, registry):
    """Candidates the driver adds: what a structuring turn dropped, or found later."""
    run = Path(args.run)
    if not candidate_mode(state):
        raise Failed(f'register adds review candidates; this is a {state["mode"]} run')
    collected(state, assessing=state['mode'] == 'respond')
    keys = RESPOND_REGISTER_KEYS if state['mode'] == 'respond' else REGISTER_KEYS
    usage = f'register needs a non-empty JSON list with string fields {sorted(keys)} on stdin'
    try:
        given = json.loads(read_message())
    except ValueError:
        raise Failed(usage) from None
    if not isinstance(given, list) or not given:
        raise Failed(usage)
    entries = []
    source = addition_source(run) if state['mode'] == 'respond' else None
    for n, c in enumerate(given, 1):
        entries.append(added_candidate(state, source, c, keys, f'candidate {n}', [*registry, *entries],
                                       origin='driver-added', round=state['rounds'], source_sha=None))
    with local_scope(run, state) if state['mode'] == 'respond' else nullcontext():
        added = append(run, state, registry, entries)
        save(run, state)
    log(run, 'driver registers', listed(added))
    print(f'registered:\n{listed(added)}\nDecide them in proposal.json before the next review.')
    return OK


def cmd_ask(args):
    with active_run(args.run) as (state, _):
        return ask(args, state)


def ask(args, state):
    if candidate_mode(state):  # Free text only, never a round or a vote.
        collected(state)
    message = read_message()
    if not message.strip():
        raise Failed('ask needs a message on stdin')
    text, denied = turn(args.run, state, message, None, phase='ask')
    answer = text + denied_note(denied)
    if state['verify']:
        answer += execution_note(execution_history(args.run, state)[-1:])
    log(args.run, 'driver asks', message)
    log(args.run, f'{state["with"]} answers', answer)
    print(answer)
    return OK


def cmd_review(args):
    with active_run(args.run) as (state, registry):
        return review(args, state, registry)


def review(args, state, registry):
    run = Path(args.run)
    if candidate_mode(state):
        return review_candidates(run, state, registry)
    plan = (run / 'plan.md').read_text()
    if not plan.strip():
        raise Failed(f'{run / "plan.md"} is empty: write the plan before asking for a review')
    ids = plan_ids(plan)
    sha = sha256_text(plan)
    revise(run, state, sha, {'plan.r{}.md': plan})
    note = read_message().strip()
    prompt = REVIEW.format(revision=state['revision'], plan=plan.strip(), ids=', '.join(ids),
                           note=driver_note(note))
    text, denied = turn(run, state, prompt, VERDICT, phase='review')
    state['rounds'] += 1
    try:
        verdict = json.loads(text)
    except ValueError:
        raise Failed(f'{state["with"]} returned a verdict that is not JSON: {text[:300]}') from None
    validate(verdict, state['revision'], ids, state['with'])
    answer = render(verdict) + denied_note(denied)
    log(run, f'round {state["rounds"]}: driver sends revision {state["revision"]}', note or '(plan only)')
    log(run, f'round {state["rounds"]}: {state["with"]} verdict', answer)
    print(answer)
    if agreed(verdict):
        state['status'], code = 'agreed', AGREED
        outcome(run, state, plan, verdict, f'Agreed: revision {state["revision"]}')
    elif state['rounds'] >= state['max_rounds']:
        state['status'], code = 'no-consensus', NO_CONSENSUS
        outcome(run, state, plan, verdict, f'No consensus after {state["rounds"]} rounds')
    else:
        code = OBJECTIONS
    return conclude(run, state, code)


def revise(run, state, sha, archive):
    """A new revision when what is sent changed, archived under each name template."""
    if sha != state['plan_sha']:
        state['revision'] += 1
        state['plan_sha'] = sha
        for name, text in archive.items():
            (run / name.format(state['revision'])).write_text(text)


def conclude(run, state, code, threads_md=None):
    """Saves the round and prints the line the driver acts on."""
    save(run, state)
    print(f'\nCONSENSUS: {"objections" if code == OBJECTIONS else state["status"]} '
          f'(revision {state["revision"]}, round {state["rounds"]}/{state["max_rounds"]})')
    if code != OBJECTIONS:
        print(f'outcome: {run / "outcome.md"}')
    if threads_md:
        print(f'threads: {threads_md}')
    return code


def review_candidates(run, state, registry):
    """A review run's round: proposal.json must decide every registered candidate before
    anything is sent, and the answer must decide every one again. Agreement is computed
    here, from both sides' dispositions and the counterpart's approval of each thread
    both retain; then the round cap, then the stall rule."""
    collected(state)
    proposal = read_proposal(run, state, registry)
    ids = [c['id'] for c in registry]
    pins = source_pins(state)
    sha = plan_digest(proposal, state['registry_sha'], pins, state['scope'])
    plan = render_proposal(proposal, registry)
    (run / 'plan.md').write_text(plan)
    revise(run, state, sha, {'proposal.r{}.json': dumps(proposal), 'plan.r{}.md': plan})
    note = read_message().strip()
    driver_review = ''
    responding = state['mode'] == 'respond'
    if not state['rounds']:  # Round 1: audit for candidates the driver may have omitted.
        driver_review = (source_note(run, state) if responding else
                         DRIVER_REVIEW.format(review=(run / 'sources/driver-review.md').read_text().strip()))
    shown = projections.candidate_index(registry)
    prompt = CANDIDATES.format(revision=state['revision'], sha=state['plan_sha'], proposal=projections.proposal_text(proposal),
                               candidates=json.dumps(shown, indent=1), driver_review=driver_review,
                               ids=', '.join(ids) or 'none: the registry is empty, so "items" is []',
                               note=driver_note(note), **CANDIDATE_TEXT[state['mode']])
    if structured_decisions(state):
        prompt += RESOLUTION_GUIDANCE
    # Counted before the call, so that no restart resets it; a call that brought no answer is not one.
    state['attempts'] += 1
    state['invalid'] += 1
    try:
        schema = RESPOND_ANSWER if responding else REVIEW_VERIFY_ANSWER if state['verify'] else REVIEW_ANSWER
        text, denied = turn(run, state, prompt, schema, phase='review', retry=retry_cause(state['invalid']))
    except BaseException:
        state['invalid'] -= 1
        save(run, state)
        raise
    round_ = state['rounds'] + 1
    history = execution_history(run, state) if state['verify'] else []
    execution = execution_note(history[-1:]) if state['verify'] else ''
    try:
        answer = json.loads(text)
    except ValueError:
        answer = None
    kept, malformed = additions(answer, state, round_, run, registry)
    added = append(run, state, registry, kept)  # Even from an otherwise invalid answer.
    rounds_dir = run / 'rounds'
    rounds_dir.mkdir(exist_ok=True)
    try:
        check_review_answer(answer, state, ids, registry, history_items(run) if responding else [])
        if malformed:
            raise Failed(f'{state["with"]} returned an invalid answer ({"; ".join(malformed)})')
    except Failed as error:
        saved = rounds_dir / f'attempt-{state["attempts"]:03}.invalid.json'
        saved.write_text(text)
        ended = state['invalid'] >= INVALID_LIMIT
        if ended:
            state['status'] = 'failed'
        save(run, state)
        log(run, f'attempt {state["attempts"]}: invalid answer to revision {state["revision"]}',
            f'{error}\n\nSaved to {saved}.' + (f' Registered additions: {", ".join(c["id"] for c in added)}.'
                                              if added else '') + execution)
        if execution:
            print(execution)
        raise Failed(f'{error}. No round was used; the raw answer is in {saved}'
                     + (f'. Its valid additions were registered as {", ".join(c["id"] for c in added)}'
                        if added else '')
                     + (f'. That is {INVALID_LIMIT} invalid answers in a row: the run has failed' if ended
                        else '; review may be retried')) from None
    state['invalid'] = 0
    state['rounds'] = round_
    rows = judge(proposal, answer, state['verify'], has_execution(history))
    previous, earlier = state['last'], last_items(state)
    for id_, row in rows.items():
        before = earlier.get(id_)
        same = before and all(before.get(k) == row.get(k) for k in (
            'driver', 'counterpart', 'wording', 'status', *RELATION_KEYS,
            *('driver_' + k for k in RELATION_KEYS)))
        row['changed'] = before['changed'] if same else round_
    unresolved = [i for i, row in rows.items() if row['status'] != 'agreed']
    # Progress: the counterpart moved, the open set changed, or the registry grew. The first
    # valid round is the baseline; two rounds in a row without progress end the run.
    progress = previous is None or len(registry) > previous['registry'] \
        or set(unresolved) != {i for i, row in earlier.items() if row['status'] != 'agreed'} \
        or any(tuple(rows[i].get(k) for k in PROGRESS_KEYS) != tuple(p.get(k) for k in PROGRESS_KEYS)
               for i, p in earlier.items() if i in rows)
    state['stalls'] = 0 if progress else state['stalls'] + 1
    state['last'] = {'items': rows, 'registry': len(registry)}
    atomic(rounds_dir / f'{round_:03}.json', json.dumps({
        'round': round_, 'revision': state['revision'], 'proposal_sha': state['plan_sha'], 'proposal': proposal,
        'registry_sha': state['registry_sha'], 'sources': pins, 'scope': state['scope'],
        'answer': answer, 'items': rows, 'additions': [c['id'] for c in added], 'progress': progress,
        **({'execution': history[-1]} if history else {})}, indent=1) + '\n')
    log(run, f'round {round_}: driver sends revision {state["revision"]}', note or '(proposal only)')
    table = round_table(rows, added) + denied_note(denied) + execution
    log(run, f'round {round_}: {state["with"]} answers', table)
    print(table)
    threads_md = None
    if not unresolved and not added:
        state['status'], code = 'agreed', AGREED
        review_outcome(run, state, registry, plan, f'Agreed: revision {state["revision"]}')
        threads_md = threads(run, state, proposal, registry)
    elif round_ >= state['max_rounds']:
        state['status'], code = 'no-consensus', NO_CONSENSUS
        review_outcome(run, state, registry, plan, f'No consensus after {round_} rounds')
    elif state['stalls'] >= 2:
        state['status'], code = 'stalled', NO_CONSENSUS
        review_outcome(run, state, registry, plan, f'Stalled after {round_} rounds: two rounds in a row changed '
                                                   f'nothing')
    else:
        code = OBJECTIONS
    return conclude(run, state, code, threads_md)


def cmd_list(args):
    if args.limit < 1:
        raise Failed('list --limit must be positive')
    for row in summaries(STATE_ROOT, args.limit):
        print(json.dumps(row, ensure_ascii=False))
    return OK


def cmd_status(args):
    state = load(args.run)
    if args.details:
        print(json.dumps(state, indent=1))
    else:
        print(f'{state.get("mode", "unknown")}: {state.get("status", "unknown")}; '
              f'revision {state.get("revision", "?")}, rounds {state.get("rounds", "?")}')
    failure = latest_failure(args.run)
    if failure:
        print('Last recorded failure: ' + failure)
    archive = readiness.completed_archive(state)
    problem = None if archive else unusable(state)
    if archive:
        print(f'Completed archive; outcome: {Path(args.run) / "outcome.md"}; '
              f'transcript: {Path(args.run) / "transcript.md"}')
    if candidate_mode(state) and readiness.readable(state) and type(state.get('verify')) is bool:
        try:
            registry = candidates(args.run, state)
            print('\n' + pending(state, registry, limit=None if args.details else 10))
            if state['mode'] == 'respond' and state['supplied']:
                if args.details:
                    print(validation_index(args.run, state, registry))
                else:
                    source = PINNED['supplied' if readiness.pre_bundle_archive(state) else 'bundle']
                    print(f'Source, anchor, reply and unchecked-history limits: {Path(args.run) / source}; '
                          'use --details for the validation index.')
                if state['assessment']:
                    print('Independent assessment (not an agreement)'
                          + ('; initial assessment; awaiting agreement round' if not state['rounds'] else ''))
                    if args.details:
                        print(json.dumps(pinned_json(args.run, 'assessment')['answer'], indent=1))
            if state['verify']:
                history = execution_history(args.run, state)
                if args.details:
                    print(round_table(last_items(state), []))
                    print(execution_note(history))
                else:
                    for id_, row in last_items(state).items():
                        if row.get('check') == 'blocked':
                            print(f'ID {id_}: check=blocked; {row["reason"][:250]}')
                    print(f'Command evidence: {len(history)} pinned turn(s); '
                          f'{sum(bool(t["limitations"]) for t in history)} with capture limitations. '
                          'Use --details for commands and full limitations.')
                print(f'Capture attempts: {state["execution_attempts"]}; reusable turns: {len(state["executions"])}. '
                      f'Raw attempts (including failed turns): {Path(args.run) / "executions"}')
        except Failed as error:
            problem = problem or str(error)
    if problem:
        print(f'\n{problem}')
    return OK


def pending(state, registry, limit=None):
    """What a driver resuming from disk needs: each side's collection, and every candidate
    not yet agreed with both sides' last decisions."""
    collection = (f'Supplied: {bool(state["supplied"])}; assessed: {bool(state["assessment"])}'
                  if state['mode'] == 'respond' else
                  'Findings: ' + ', '.join(f'{side} {state["sides"][side]["phase"]}' for side in SIDES))
    if state.get('discover'):
        collection += '; discovery: ' + ', '.join(f'{s} {state["sides"][s]["phase"]}' for s in SIDES)
    lines = [collection,
             f'Registered: {len(registry)}; rounds {state["rounds"]}/{state["max_rounds"]}']
    last = last_items(state)
    open_ = [c for c in registry if last.get(c['id'], {}).get('status') != 'agreed']
    lines.append('Unresolved:' if open_ else 'Unresolved: none')
    for c in open_[:limit]:
        row = last.get(c['id'])
        decided = (f'driver {row["driver"]}, counterpart {row["counterpart"]} ({row["status"]})' if row
                   else 'not answered yet')
        lines.append(f'- {c["id"]} [{c["origin"]}] {where(c)}{c["claim"]}: {decided}')
        if row and wording_objected(row):
            lines.append(f'  suggested text:\n{suggested(row)}')
    if limit is not None and len(open_) > limit:
        lines.append(f'{len(open_) - limit} further unresolved IDs; use status RUN --details for all decisions.')
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='verb', required=True)
    new = sub.add_parser('new')
    new.add_argument('--with', dest='counterpart', choices=sorted(TURN),
                     help='default: the harness that is not running this')
    new.add_argument('--driver', choices=sorted(DEFAULT_WITH), help='override the uniquely detected driving harness')
    new.add_argument('--mode', required=True, choices=sorted(GUIDANCE))
    new.add_argument('--title', required=True)
    new.add_argument('--rounds', type=int, help='default: 6 in review/respond, 3 otherwise')
    new.add_argument('--base', help='for a branch review: the ref it is compared against')
    new.add_argument('--verify', action='store_true', help='review: capture verification; respond always verifies')
    new.add_argument('--previous', metavar='RUN', help='respond: import a completed review/respond parent at supply')
    new.add_argument('--discover', action='store_true', help='respond: both native reviews before assessment; requires --base')
    new.add_argument('--discovery-scope', choices=discovery.REQUESTED,
                     help='with --discover: auto (default) narrows native discovery to the commits since a '
                          'completed linear previous review when safe; full always reviews base...HEAD')
    for verb in ('findings', 'supply', 'assess', 'register', 'ask', 'review', 'status', 'roots'):
        sub.add_parser(verb).add_argument('run')
    sub.choices['status'].add_argument('--details', action='store_true')
    listing = sub.add_parser('list', help='read-only lifecycle summary')
    listing.add_argument('--limit', type=int, default=20)
    sub.choices['findings'].add_argument('--side', choices=SIDES, default='counterpart',
                                         help="whose own /review: the driver harness's, or the counterpart's")
    try:
        args = parser.parse_args(argv)
        if args.verb == 'new' and args.rounds is not None and args.rounds < 1:
            parser.error('--rounds must be at least 1')
        if args.verb == 'new':
            if (args.previous or args.discover) and args.mode != 'respond':
                parser.error('--previous and --discover are supported only in respond mode')
            if args.discover and not args.base:
                parser.error('--discover requires --base to include committed changes')
            if args.discovery_scope and not args.discover:
                parser.error('--discovery-scope applies only with --discover')
            if args.verify and args.mode not in CANDIDATE_MODES:
                parser.error('--verify is supported only in review or respond mode')
            if args.mode == 'respond':
                args.verify = True
            args.driver = args.driver or driver()
            if not args.driver:
                parser.error('pass --driver claude|codex: cannot identify a unique driving harness')
            args.counterpart = args.counterpart or DEFAULT_WITH[args.driver]
            if args.counterpart == args.driver:
                parser.error('driver and counterpart must be different harnesses')
            if args.counterpart == 'antigravity' and args.mode in CANDIDATE_MODES:
                parser.error('antigravity review is unsupported: its native review workflow is unverified; use plan or debug')
    except SystemExit as exit_:
        return USAGE if exit_.code else OK
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, cancel)
    try:
        return {'new': cmd_new, 'findings': cmd_findings, 'supply': cmd_supply, 'assess': cmd_assess,
                'register': cmd_register, 'ask': cmd_ask,
                'review': cmd_review, 'status': cmd_status, 'roots': cmd_roots, 'list': cmd_list}[args.verb](args)
    except Failed as error:
        print(f'consult: {error}', file=sys.stderr)
        return FAILED
    except (Cancelled, KeyboardInterrupt) as error:
        print(f'consult: cancelled ({error or "SIGINT"}); the counterpart was stopped', file=sys.stderr)
        return FAILED

