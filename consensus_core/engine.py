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

# Tests and copied-package fixtures also access the imported modules here.
from . import (
    antigravity, capture, config, cursor, darwin_probes, discovery, grok, integrity, metrics,
    platform_policy, process, projections, protocol, providers, readiness, registry, sources,
)
from .capture import execution_history, execution_note, has_execution, verification_scratch
from .config import (
    AGREED, AGY_DRIVER_MODES, ASSESS, ASSESSMENT, BLIND_SCOPE, BOTH_PROMPTED_GUIDANCE, BRANCH_RESPOND_GUIDANCE, CANDIDATES,
    CANDIDATE_MODES, CANDIDATE_TEXT, DEFAULT_WITH, DRIVERS, DRIVER_PROMPTED_GUIDANCE, GROK_REVIEWED,
    GROK_REVIEW_GUIDANCE, PROMPTED_DRIVER_REVIEW, PROMPTED_DRIVER_REVIEWED, PROMPTED_PROVIDERS, PROVIDERS,
    DRIVER_REVIEW, FAILED, FIXED, ID_SPECIFIC_HINTS, OUTPUT_SHAPE, PREREQUISITE_RULE, RETRY_HINTS,
    FOLLOW_UP_BAR, FOLLOW_UP_FULL_BAR, FORMAT, GOAL, GUIDANCE, HARNESS_ENV, INVALID_LIMIT, INVENTORY,
    MAX_CHAIN_DEPTH, MAX_DISCOVERY_RUNS, MERGE_BAR, NO_CONSENSUS, NO_GOAL,
    OBJECTIONS, OK, PINNED, PROGRESS_KEYS, REGISTER_KEYS, RELATION_KEYS, RESOLUTION_GUIDANCE,
    AGY_REVIEWED, AGY_REVIEW_GUIDANCE,
    RESPOND_ANSWER, RESPOND_FORMAT, RESPOND_REGISTER_KEYS, REVIEW, REVIEWED, REVIEW_ANSWER,
    REVIEW_FORMAT, REVIEW_VERIFY_ANSWER, ROLE, ROUNDS, SCOPE, SIDES, STATE_ROOT, STRUCTURE, USAGE,
    VERDICT, VERIFY,
)
from .errors import (
    Aborted, Cancelled, Exited, Failed, FindingLocation, InvalidListing, Rejected,
    cancel, in_call,
)
from .lifecycle import latest_failure, summaries
from .integrity import changes, current_branch, dirty, entry, git, head, plan_digest, snapshot
from .protocol import (
    agreed, by_root, candidate_mode, check_answer, check_assessment, check_review_answer, checks_required,
    judge, last_items, plan_ids, resolution_problems,
    validate,
)
from .providers import TURN, side_of
from .readiness import completed_archive, expected_format, open_or_fail, unusable
from .registry import (
    accepted_risk_sources, added_candidate, addition_source, additions, append, bind_provider_key, candidates, collected,
    growth_baseline, history_items, in_scope, inventory, load_parent, local_scope, location_status, next_ids,
    pin_artifact, pinned_json, proposal_check, read_proposal, reviewed_commits, source_candidate, source_note, source_pins,
)
from .rendering import (
    blind_note, compact_decisions, driver_note, earlier_note, join_model_parts, listed, model_parts, outcome, prompted_review, render,
    render_proposal, round_table, run_notes, suggested, where, wording_objected,
)
from .reports import review_outcome, threads, validation_index
from .sources import located, normalize_bundle, reopening, source_map, source_root, validate_responses
from .storage import atomic, dumps, load, locked, log, read_message, resolve_run, save, sha256, sha256_text


def output_checklist(phase, prerequisite=False):
    """The answer-format checklist, and the prerequisite rule for verified items."""
    lines = [f'\nOutput checklist: {OUTPUT_SHAPE[phase]}.']
    if prerequisite:
        lines.append(PREREQUISITE_RULE)
    return '\n'.join(lines) + '\n'


def hint_codes(error, parsed=True):
    """Retry codes are assigned by the validator and independent of diagnostic text."""
    if not parsed:
        return ['not-json']
    if getattr(error, 'parts', None):
        return list(dict.fromkeys(code for part in error.parts for code in hint_codes(part)))
    if getattr(error, 'codes', None):
        return list(error.codes)
    if getattr(error, 'hint', None):
        return [error.hint]
    return ['invalid']


def remember_rejection(state, phase, codes, registry_sha):
    """Bind protocol-owned hint codes to the inputs they describe: the revision, and the
    candidate set the rejected answer was checked against (before its additions)."""
    state['retry_hint'] = {'phase': phase, 'codes': list(codes), 'revision': state.get('revision'),
                           'registry_sha': registry_sha}


def remember_exit(state, phase, error, registry_sha):
    """Remember a recognized provider exit's hint (Exited.hint); whether there was one."""
    if isinstance(error, Exited) and error.hint:
        remember_rejection(state, phase, [error.hint], registry_sha)
        return True
    return False


def drop_inventory_hint(state, side):
    """A side's listing hint lives with that side's progress, so the other side's rejection never
    replaces it; assess, review and plan hints keep state['retry_hint']."""
    state['sides'][side].pop('retry_hint', None)


def rejection(error, malformed, wrap):
    """An answer's rejection from its complete result: the item validators' error (or None) and
    every addition problem. Additions rejected only for their location are typed (FindingLocation)
    when nothing else is wrong; any mix is generic, so neither validator order masks the other."""
    if not malformed:
        return error
    text = wrap('; '.join(map(str, malformed)))
    if error is None:
        if all(isinstance(m, FindingLocation) for m in malformed):
            return FindingLocation(text)
        return Rejected(text, 'additions')
    return Rejected(f'{error}; {text}', *dict.fromkeys([*hint_codes(error), 'additions']))


def hint_text(codes):
    return ('\nYour previous answer to this step was rejected: ' + '; '.join(RETRY_HINTS[c] for c in codes)
            + '. Answer again in full.\n')


def inventory_binding(state, side):
    """What a rejected listing's hint is bound to: the side, the raw review it lists, the frozen
    scope, the registry as the listing turn started, and (filled in after the turn) the session
    the next listing resumes and the rejected attempt."""
    progress = state['sides'][side]
    return {'phase': 'inventory', 'side': side, 'source_sha': progress['source_sha'], 'scope': state['scope'],
            'registry_sha': state.get('registry_sha')}


def inventory_note(state, side):
    """The fixed hint for a side's next listing, only on the inputs its rejection was bound to."""
    hint = state['sides'][side].get('retry_hint') or {}
    _, holder, key = side_of(state, side)
    current = {**inventory_binding(state, side), 'session': holder[key],
               'attempt': state['sides'][side].get('inventory_attempts', 0)}
    if any(hint.get(k) != v for k, v in current.items()) or not hint.get('codes'):
        return ''
    return hint_text([c for c in hint['codes'] if c in RETRY_HINTS])


def appended_review_retry(run, state, hint, proposal, pins):
    """Recognize the first revision whose only change was this rejection's valid additions."""
    binding = hint.get('append')
    if run is None or binding is None or state['revision'] != hint['revision'] + 1 \
            or binding['registry_sha'] != state['registry_sha']:
        return False
    try:
        archived = json.loads((run / f'proposal.r{hint["revision"]}.json').read_text())
    except (OSError, ValueError):
        return False
    if plan_digest(archived, hint['registry_sha'], pins, state['scope']) != binding['proposal_sha']:
        return False
    current = {item['id']: item for item in proposal['items']}
    return all(current.get(item['id']) == item for item in archived['items'])


def retry_note(state, phase, *, run=None, proposal=None, pins=None):
    """Keep general hints across the verified append and item hints on their original inputs."""
    hint = state.get('retry_hint')
    if not hint or hint.get('phase') != phase:
        return ''
    same_revision = hint.get('revision') == state.get('revision')
    if not same_revision and not (phase == 'review' and appended_review_retry(run, state, hint, proposal, pins)):
        return ''
    same_inputs = same_revision and hint.get('registry_sha') == state.get('registry_sha')
    codes = [code for code in hint['codes'] if code in RETRY_HINTS
             and (same_inputs or code not in ID_SPECIFIC_HINTS)]
    return hint_text(codes) if codes else ''


def retry_cause(invalid):
    """Callers count an attempt before its call, so a second invalid answer in a row is a retry."""
    return 'invalid-answer' if invalid > 1 else None


def goal_note(state):
    """The branch goal and threat model for the counterpart's role brief (candidate modes only)."""
    if not candidate_mode(state):
        return ''
    if not state.get('goal'):
        return NO_GOAL
    return GOAL.format(goal=state['goal'],
                       inherited=' (inherited from the previous run)' if state.get('goal_inherited') else '')


def merge_bar(run, state):
    """The merge-blocking rubric every candidate decision is judged by. A follow-up adds the bar for
    its frozen discovery scope: a full re-review may retain missed original-change blockers; a
    delta or candidate-only follow-up retains only broken fixes and blocking regressions."""
    if not state.get('previous'):
        return MERGE_BAR
    selected = discovery.manifest(run, state)
    if selected and selected['effective'] == 'full':
        return MERGE_BAR + FOLLOW_UP_FULL_BAR
    return MERGE_BAR + FOLLOW_UP_BAR


def earlier_runs(repo, base_sha):
    """Return overlapping runs and the parent to suggest if the branch has a unique chain tip."""
    if not STATE_ROOT.is_dir():
        return [], None
    commits = (set(git(repo, 'rev-list', f'{base_sha}..HEAD').decode().split()) if base_sha
               else {head(repo)} - {None})
    if not commits:
        return [], None
    branch = current_branch(repo)
    reflog = (set(git(repo, 'reflog', 'show', '--format=%H', branch).decode().split())
              if branch and base_sha else set())
    reflog.difference_update(commits, {base_sha})
    current_base = discovery.comparison_base(repo, base_sha, 'HEAD') if reflog else None
    found = {}
    for path in sorted(STATE_ROOT.iterdir()):
        try:
            state = json.loads((path / 'state.json').read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(state, dict) or not completed_archive(state):
            continue
        recorded_repo = state.get('repo')
        try:
            same_repo = (isinstance(recorded_repo, str) and bool(recorded_repo)
                         and platform_policy.same_location(recorded_repo, repo))
        except (OSError, RuntimeError, ValueError):
            same_repo = False
        if not same_repo:
            continue
        if branch and state.get('branch') and state['branch'] != branch:
            continue
        tip = state.get('head')
        if tip in commits or (tip in reflog and earlier_branch_tip(repo, state, base_sha, current_base)):
            found[str(path.resolve())] = state
    superseded = {str(Path(s['previous']).resolve()) for s in found.values()
                  if isinstance(s.get('previous'), str) and s['previous']}
    tips = found.keys() - superseded
    if len(tips) == 1:
        tip, = tips
        if branch and found[tip].get('branch') == branch:
            return list(found), tip
    return list(found), None


def earlier_branch_tip(repo, state, base_sha, current_base):
    """A reflog tip needs an unmerged range and a matching review base."""
    tip, old_base = state['head'], state.get('base_sha')
    upstream_base = discovery.comparison_base(repo, base_sha, tip)
    if not old_base or not upstream_base or upstream_base == tip:
        return False
    return old_base == base_sha or (current_base is not None
                                    and discovery.comparison_base(repo, old_base, tip) == current_base)


def turn(run, state, prompt, schema, side='counterpart', brief=True, phase=None, retry=None, tail='', blind=None,
         record_blind=False):
    phase = phase or ('native-review' if prompt is None else 'inventory' if schema == INVENTORY else 'ask')
    with metrics.phase(run, phase=phase, side=side, provider=side_of(state, side)[0], retry_cause=retry):
        result = _turn(run, state, prompt, schema, side, brief, phase, tail, blind, record_blind)
        metrics.answer(result[0])
        return result


def require_base(state):
    if state['base_sha'] and not head(state['repo'], state['base_sha']):
        raise Failed(f'the pinned base {state["base_sha"]} ({state["base"]}) is no longer in {state["repo"]}')


def _turn(run, state, prompt, schema, side='counterpart', brief=True, phase=None, tail='', blind=None,
          record_blind=False):
    """One turn of side's harness (the counterpart's, or in review mode the driver's own
    review), bracketed by the repository check, resuming that side's session. A prompt of
    None runs the side's own /review on the run's scope instead of sending it a message;
    the counterpart's role brief then waits for the first message sent with brief.

    The run is `in-progress` on disk from right after the first snapshot until the second
    one passes. A first snapshot that fails has run nothing, so the run stays usable for a
    retry (its verification scratch is removed). A consult.py killed in between (SIGKILL, OOM, Android's phantom-process
    killer, a second signal mid-check) leaves it so, and unusable() refuses it: the
    next turn's snapshot would otherwise absorb whatever the counterpart wrote.

    record_blind marks the blind question of a plan or investigate run: the content manifest it
    is asked on is saved with a verified answer, and only then. blind is that manifest in a later
    review, to compare with. Both read the files, and the HEAD that the prompt names, right after
    the first snapshot, so an edit that stays goes into the manifest or fails the second one.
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
        scratch = (grok.scratch_outside(repo, Path(run).resolve().parent, harness.capitalize())
                   if harness in ('grok', 'cursor') else verification_scratch(repo))
        capture = {'raw': root / 'raw.ndjson', 'scratch': scratch.name}
        ledger_note = projections.execution_manifest(run, state, history)
        if harness == 'antigravity':
            canonical_run = platform_policy.canonical_path(run)
            capture['reads'] = [canonical_run / 'executions' / f'{turn["turn"]:03}' / 'commands.json' for turn in history]
            prompt += darwin_probes.VERIFY_GUIDANCE + ledger_note
        else:
            prompt += VERIFY[state['mode']].format(environment=', '.join(HARNESS_ENV), scratch=scratch.name,
                                          ledger=ledger_note, check_guidance=check_env.guidance().strip())
    if prompt is not None and tail:  # Last, after any verification guidance.
        prompt += tail
    frozen = candidate_mode(state) and state['scope'] is not None
    require_base(state)
    briefing = prompt is not None and brief and side == 'counterpart'
    scope = manifest = None
    try:
        before = snapshot(repo)
        if record_blind:
            manifest = integrity.content_manifest(repo)
        if not frozen:  # The commit this turn saw; outcome.md and threads.md name the agreeing turn's.
            commit = manifest['heads'][''] if manifest else head(repo)
            state['head'] = None if commit == 'unborn' else commit
        if state['base_sha']:
            scope = f'{state["base_sha"]}...{state["head"]}'
            if prompt is None and state['mode'] == 'respond':  # Follow-up discovery may be narrowed.
                scope = discovery.native_scope(run, state)
            if prompt is not None:
                prompt = SCOPE.format(base=state['base'], base_sha=state['base_sha'], head_sha=state['head'],
                                      fixed=FIXED[state['mode']]) + prompt
        if briefing and not holder['briefed']:
            guidance = (review_guidance(state) if state['mode'] == 'review'
                        else respond_guidance(state) if state['mode'] == 'respond' else GUIDANCE[state['mode']])
            reviewed = reviewed_note(state)
            prompt = ROLE.format(mode=state['mode'], guidance=guidance, title=state['title'],
                                 goal=goal_note(state),
                                 result='an answer' if state['mode'] == 'investigate' else 'a plan of action') \
                + (reviewed if session and (state['mode'] == 'review' or state.get('discover')) else '') + '\n' + prompt
        if blind is not None:
            state['blind']['changed'] = integrity.content_changes(blind, integrity.content_manifest(repo))
            if state['blind']['changed']:
                print(f'consult: warning: {blind_note(state)}', file=sys.stderr)
    except BaseException:
        if scratch:
            try:
                scratch.cleanup()
            except OSError as error:
                print(f'consult: scratch cleanup failed ({scratch.name}): {error}', file=sys.stderr)
        raise
    state['status'] = 'in-progress'
    save(run, state)
    answered = boundary = interrupted = cancelled = None
    try:
        # Whether the turn sees uncommitted changes: every review reads the working tree, so
        # threads.md must not tie its locations to HEAD. Inside the bracket: `git status`
        # runs clean filters, which can write.
        state['dirty'] = dirty(repo)
        if candidate_mode(state):
            in_scope(state)
        options = {}
        if harness in ('grok', 'cursor'):
            options.update(side=side, **grok_inputs(run, state, prompt, schema, capture))
        elif harness == 'antigravity':
            options['side'] = side
        if capture is not None and harness == 'antigravity':
            commits = reviewed_commits(Path(run), state)
            if state['mode'] == 'respond':
                bundle = pinned_json(run, 'bundle')
                capture['reads'].extend(registry.assessment_source_paths(run, state, bundle))
                commits.extend(source['source'].get('head') for source in bundle['sources'])
                commits.extend(item.get('orig_commit') for item in candidates(run, state))
            else:
                capture['reads'].extend(platform_policy.canonical_path(run) / PINNED[side_] for side_ in SIDES)
            capture['commits'] = darwin_probes.allowed_commits(commits)
        thread, text, notes = TURN[harness](run, state, session, prompt, schema, scope, capture=capture, **options)
        if not thread or (session and thread != session):
            raise Failed(f'{harness} reported thread {thread!r}, expected {session or "a new one"}')
        if not text.strip():
            raise Failed(f'{harness} returned an empty answer')
        answered = thread
    except Aborted as error:  # The provider says this session must not be resumed.
        boundary = str(error)
        if capture is not None and in_call(error.__cause__):  # The next branch says why this matters.
            interrupted = interruption(error.__cause__)
        raise
    except BaseException as error:
        # A shell-capable verification turn interrupted inside the launch call may have
        # left commands outside the guarded process group (procgroup only reaches the
        # group): they can write after the snapshot below, so the run cannot be reopened.
        if capture is not None and in_call(error):
            interrupted = interruption(error)
            cancelled = not isinstance(error, Failed)
        raise
    finally:  # A turn that failed, timed out or was cancelled may still have written.
        observed_model = state.pop('turn_model', None)
        cleanup_warning = None
        if scratch:
            try:
                scratch.cleanup()
            except OSError as error:
                cleanup_warning = f'scratch cleanup failed ({scratch.name}): {error}'
        try:
            try:
                changed = changes(before, snapshot(repo))
                # The snapshots show what changed, not who changed it.
                why = changed and (f"something changed the repository during {harness}'s turn; run aborted. It was "
                                   f'{harness}, or you, an editor or another session: an edit here, or a git fetch '
                                   'or commit here or in a linked worktree. '
                                   f'Inspect before continuing: {", ".join(changed)}')
            except Failed as error:  # A repository that cannot be read is not a verified one.
                why = f'could not verify the repository after the turn; run aborted: {error}'
            if not why and candidate_mode(state):
                try:
                    candidates(run, state)  # External artifacts are outside the repository snapshot.
                except (Failed, OSError, ValueError) as error:
                    why = f'could not verify review artifacts after the turn; run aborted: {error}'
            if boundary:  # Both diagnostics when the turn also changed the repository.
                why = f'{why} Also: {boundary}' if why else f'run aborted: {boundary}'
            # A cancellation that alone retires the run stays a cancellation (main reports it
            # and failures.jsonl counts it); any other reason is the primary failure.
            still_cancelled = cancelled and not why
            if interrupted:  # A repository or boundary violation stays the primary failure.
                retired = (f'the {harness} verification turn {interrupted} while its process was running; '
                           'commands it started may have left the guarded process group and can still write, '
                           'so this run is retired. Start a new run.')
                why = f'{why} Also: {retired}' if why else f'run aborted: {retired}'
            if why:
                state['status'] = 'aborted'
                save(run, state)
                if not still_cancelled:
                    raise Failed(why) from None
                print(f'consult: {why}', file=sys.stderr)  # The cancellation propagates.
            else:
                # Verified: only now is the run usable again, and only a validated thread is kept.
                state['status'] = 'open'
                if answered:
                    holder[key] = answered
                    holder['briefed'] = holder['briefed'] or briefing
                    if observed_model is not None:
                        state.setdefault(f'{harness}_models', []).append({**observed_model, 'side': side, 'phase': phase})
                    if capture is not None:
                        ledger = {'turn': state['execution_attempts'], 'phase': phase, 'provider': harness,
                                  'session': answered, 'scope': state['scope'],
                                  'artifact': str(root / 'commands.json'), 'commands': capture['commands'],
                                  'limitations': capture['limitations'], 'cwd': repo,
                                  'observed_at': dt.datetime.now(dt.timezone.utc).isoformat()}
                        if state['mode'] == 'respond':
                            ledger.update(source_sha=state['supplied']['sha'], initial_sha=state['initial']['sha'])
                        if harness == 'antigravity':
                            ledger['runner'] = state['antigravity_runner']
                        atomic(root / 'commands.json', dumps(ledger))
                        state['executions'].append({'turn': ledger['turn'], 'sha': sha256(root / 'commands.json'),
                                                    'raw_sha': sha256(root / 'raw.ndjson')})
                    if record_blind:
                        atomic(Path(run) / BLIND_SCOPE, dumps(manifest))
                        state['blind'] = {'head': state['head'], 'changed': None}
                save(run, state)
                if observed_model is not None and answered:
                    warn_model(run, state, harness)
        finally:
            if cleanup_warning:
                print(f'consult: {cleanup_warning}', file=sys.stderr)
    return text, notes


def interruption(error):
    """How a timeout or cancellation ended a verification turn, for the note that retires its run."""
    return f'timed out ({error})' if isinstance(error, Failed) else f'was cancelled ({error or "SIGINT"})'


def grok_inputs(run, state, prompt, schema, capture):
    """What a Grok or Cursor turn may read and check, from the registry the engine holds: the pinned
    sources a respond phase names (staged as read-only copies), and on verified turns the
    facts its draft check needs."""
    sources, facts = [], None
    if (prompt is not None and schema != INVENTORY and state['mode'] == 'respond' and state.get('supplied')):
        sources = registry.assessment_source_paths(Path(run).resolve(), state, pinned_json(run, 'bundle'))
    if capture is not None and candidate_mode(state):
        facts = {'ids': [c['id'] for c in candidates(run, state)]}
    return {'sources': sources, 'facts': facts}


def warn_model(run, state, harness):
    """Each kind of model warning, once per run: on stderr, keeping stdout clean, and in the transcript."""
    flags = {'replaced': 'cursor_selection_warned', 'router': f'{harness}_model_warned'}
    new = {kind: text for kind, text in model_parts(state, harness).items() if not state.get(flags[kind])}
    if new:
        note = join_model_parts(new, harness)
        print(f'consult: warning: {note}', file=sys.stderr)
        log(run, f'warning: {harness.capitalize()} model', note)
        state.update({flags[kind]: True for kind in new})
        save(run, state)


def review_guidance(state):
    """The review mode's guidance, naming which side ran a native or a prompted review."""
    counterpart, driver_prompted = prompted_review(state), prompted_review(state, 'driver')
    if counterpart and driver_prompted:
        return BOTH_PROMPTED_GUIDANCE
    if counterpart:
        return GROK_REVIEW_GUIDANCE if state['with'] == 'grok' else AGY_REVIEW_GUIDANCE
    return DRIVER_PROMPTED_GUIDANCE if driver_prompted else GUIDANCE['review']


def respond_guidance(state):
    """Respond guidance: 'Native discovery' only when both discovery reviews can be native."""
    if state.get('discover') and (prompted_review(state) or prompted_review(state, 'driver')):
        return BRANCH_RESPOND_GUIDANCE
    return GUIDANCE['respond']


def reviewed_note(state):
    """What the counterpart is reminded about its own earlier blind review."""
    if not prompted_review(state):
        return REVIEWED
    if prompted_review(state, 'driver'):
        return PROMPTED_DRIVER_REVIEWED
    return GROK_REVIEWED if state['with'] == 'grok' else AGY_REVIEWED


def driver():
    """The harness running this consult.py, from the marker each sets in its shell; None
    when none is set or several are (a harness started from another inherits its marker)."""
    found = [name for name, marker in (('claude', 'CLAUDECODE'), ('codex', 'CODEX_THREAD_ID'),
                                       ('grok', 'GROK_SESSION_ID'),
                                       ('cursor', 'CURSOR_CONVERSATION_ID')) if os.environ.get(marker)]
    return found[0] if len(found) == 1 else None


def checkout_root():
    return git(Path.cwd(), 'rev-parse', '--show-toplevel').decode().removesuffix('\n')


def cmd_new(args):
    repo = checkout_root()
    base_sha = args.base and head(repo, args.base)  # Pinned: a fetch mid-run must not move the scope.
    if args.base and not base_sha:  # Now, not on the first turn: a typo must not cost a run.
        raise Failed(f'--base {args.base} is not a commit in {repo}')
    if base_sha and (args.mode == 'review' or args.discover):
        discovery.require_changes(args.mode, repo, args.base, base_sha, 'HEAD')
    agy_counterpart = args.counterpart == 'antigravity'
    agy_driver_discovery = args.driver == 'antigravity' and (args.mode == 'review' or args.discover)
    agy_headless = agy_counterpart or agy_driver_discovery
    counterpart_state = {}
    if agy_headless:
        repo, counterpart_state = antigravity.antigravity_new(repo, STATE_ROOT, args.read if agy_counterpart else ())
        if args.verify and agy_counterpart:
            antigravity.require_verification()
            counterpart_state['antigravity_runner'] = darwin_probes.identity()
    # After Antigravity's own, more specific repository refusals; before anything is created.
    check_run_location(STATE_ROOT, repo, args.verify, args.counterpart, args.driver,
                       new=True, mode=args.mode, discover=args.discover)
    if 'antigravity_runner' in counterpart_state:
        darwin_probes.check_setup(repo, counterpart_state['antigravity_runner'])
    parent = load_parent(args.previous, repo) if args.previous else None
    earlier, earlier_parent = (earlier_runs(repo, base_sha) if args.mode in CANDIDATE_MODES and not args.previous
                               else ([], None))
    slug = re.sub(r'[^a-z0-9]+', '-', args.title.lower()).strip('-')[:40] or 'run'
    previous_umask = os.umask(0o077)  # Directories this creates are private whatever the caller's umask.
    try:
        STATE_ROOT.mkdir(parents=True, exist_ok=True)
    finally:
        os.umask(previous_umask)
    run = Path(tempfile.mkdtemp(prefix=f'{dt.datetime.now():%Y%m%d-%H%M}-{slug}-', dir=STATE_ROOT))
    (run / 'lock').touch(exist_ok=False)
    state = {'format': expected_format({'mode': args.mode}),
             'with': args.counterpart, 'driver': args.driver, 'mode': args.mode,
             'verify': args.verify, 'executions': [], 'execution_attempts': 0,
             'title': args.title, 'repo': repo, 'base': args.base, 'base_sha': base_sha, 'head': None,
             'dirty': None, 'thread': None, 'briefed': False, 'revision': 0, 'plan_sha': None, 'rounds': 0,
             'max_rounds': args.rounds or ROUNDS[args.mode], 'status': 'open'}
    state.update(counterpart_state)
    if candidate_mode(state):
        (run / 'candidates.json').write_text('[]\n')
        state.update(registry_sha=sha256(run / 'candidates.json'), scope=None, attempts=0, invalid=0, stalls=0,
                     last=None, goal=args.goal or '', goal_inherited=False, earlier_runs=earlier,
                     earlier_parent=earlier_parent,
                     # A review is a chain's first run; a respond run learns its place at supply.
                     chain_depth=1 if args.mode == 'review' else None,
                     discovery_runs=1 if args.mode == 'review' else None,
                     root_stat=None, diff_stat=None, allow_extra_followup=args.allow_extra_followup,
                     over_budget=[])
        if args.mode == 'respond':
            state.update(supplied=None, initial=None, assessment=None, assess_attempts=0, assess_invalid=0,
                         discover=args.discover, previous=parent['path'] if parent else None,
                         previous_digest=parent['digest'] if parent else None,
                         discovery_scope=(args.discovery_scope or 'full') if args.discover else None,
                         artifacts={}, lineage_namespace=entry(str(run)))
        if args.mode == 'review' or args.discover:
            state['sides'] = {'driver': {'phase': 'not-started', 'session': None, 'briefed': False,
                                         'source_sha': None},
                              'counterpart': {'phase': 'not-started', 'source_sha': None}}
    else:
        state['blind'] = None  # Set by the first completed ask; review needs it.
    save(run, state)
    metrics.write_runtime(run, Path(__file__).parent.parent)
    warning = earlier_note(state)
    readable = ''.join(f'- {path}\n' for path in state.get('antigravity_reads', []))
    (run / 'transcript.md').write_text(f'# {args.title}\n\n{args.mode}, counterpart {args.counterpart}, '
                                       f'repo {repo}\n' + (f'\nAlso readable:\n{readable}' if readable else '')
                                       + (f'\n**Warning:** {warning}\n' if warning else ''))
    print(run)
    print(f'counterpart: {args.counterpart}', file=sys.stderr)
    if warning:
        print(f'consult: warning: {warning}', file=sys.stderr)
    return OK


def cmd_roots(args):
    snapshot = load_parent(args.run, checkout_root())
    print(json.dumps({'parent_snapshot': snapshot['digest'],
                      'chain_depth': snapshot['chain_depth'], 'discovery_runs': snapshot['discovery_runs'],
                      'budget': {'max_chain_depth': MAX_CHAIN_DEPTH, 'max_discovery_runs': MAX_DISCOVERY_RUNS},
                      'findings': [
        {'parent_id': h['parent_id'], 'root_id': h['candidate']['root_id'],
         'claim': h['candidate']['claim'], 'closed': h['closed']} for h in snapshot['history']]}, indent=2))
    return OK


def require_usable(state):
    open_or_fail(state)
    if not readiness.diagnostic_state(state):
        raise Failed('run state is malformed; inspect it, then start a new run with `new`')


INSIDE_REPO = 'run artifacts must live outside the repository; set XDG_STATE_HOME accordingly'


def check_run_location(run, repo, verify, counterpart, driver=None, *, new, mode=None, discover=False):
    """Never put run artifacts in paths traversed by the repository snapshots. Antigravity's
    grants and Grok's read denials of the state root must not overlap the checkout either."""
    try:
        path = platform_policy.canonical_path(run)
        repo_path = platform_policy.canonical_path(repo)
        in_checkout = platform_policy.path_within(path, repo_path, conservative=True)
        agy_driver_discovery = driver == 'antigravity' and (mode == 'review' or bool(discover))
        cursor_headless = cursor.headless(counterpart, driver, mode, discover)
        may_ignore = (not verify and counterpart not in PROMPTED_PROVIDERS and driver != 'grok'
                      and not agy_driver_discovery and not cursor_headless)
        allowed = (not in_checkout or may_ignore) and not any(
            platform_policy.path_within(path, directory, conservative=True)
            for directory in integrity.git_directories(repo_path))
        if allowed and in_checkout:
            allowed = integrity.ignored_directory(repo_path, platform_policy.relative_within(path, repo_path))
    except (OSError, RuntimeError, ValueError, Failed) as error:
        raise Failed(f'{INSIDE_REPO} ({error})') from None
    if not allowed:
        raise Failed(INSIDE_REPO)
    if 'grok' in (counterpart, driver):
        grok.check_checkout(repo_path, path if new else path.parent)
    if cursor_headless:
        cursor.check_location(repo_path, path if new else path.parent)


@contextmanager
def active_run(run):
    """Yield the run's (state, registry), verified under its lock; registry is None outside candidate modes."""
    create_lock = not (Path(run) / 'lock').exists()
    if create_lock:
        # Invalid records must not gain files. Existing locks can be acquired
        # read-only first, so a live turn is not diagnosed as an interruption.
        state = load(run)
        require_usable(state)
        check_run_location(run, state['repo'], state['verify'], state['with'], state['driver'],
                           new=False, mode=state['mode'], discover=state.get('discover', False))
    with locked(run, create=create_lock):
        state = load(run)
        require_usable(state)
        check_run_location(run, state['repo'], state['verify'], state['with'], state['driver'],
                           new=False, mode=state['mode'], discover=state.get('discover', False))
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


def archive_unchecked(run, directory, attempt, text, error):
    """Keep an unchecked reply separate from the counted invalid-answer artifacts."""
    folder = run / directory
    try:
        folder.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=folder, prefix=f'{attempt}-',
                                         suffix='.unchecked.json', delete=False) as out:
            out.write(text)
        print(f'consult: unchecked reply saved to {out.name}', file=sys.stderr)
        log(run, f'{attempt}: lookup failed', f'{error}\n\nUnchecked reply: {out.name}')
    except (OSError, UnicodeError) as archive_error:
        print(f'consult: cannot archive unchecked reply ({attempt}): {archive_error}', file=sys.stderr)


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
        text, notes = turn(run, state, None, None, side)
        source.parent.mkdir(exist_ok=True)
        atomic(source, text)
        prompted = harness in PROMPTED_PROVIDERS  # It has no native review command.
        progress.update(phase='raw-complete', source_sha=sha256(source),
                        review_kind='prompted' if prompted else 'native')
        if prompted:
            progress['review_prompt_sha'] = (grok if harness == 'grok' else antigravity).REVIEW_PROMPT_SHA
        save(run, state)
        log(run, f'{side} ({harness}) runs a prompted blind review (no native review command)' if prompted
            else f'{side} ({harness}) runs its own /review', text + notes)
        if not args.compact:
            print(text + notes)
        elif notes:
            print(notes)
    if args.compact:
        print(f'Raw {side} review: {source}')
        print(f'Reconcile both raw reviews against the registry before discussion: {run / "candidates.json"}')
    binding = inventory_binding(state, side)
    text, _ = turn(run, state, STRUCTURE.format(review=source.read_text().strip()) + inventory_note(state, side),
                   INVENTORY, side, brief=False)
    progress['inventory_attempts'] = attempt = progress.get('inventory_attempts', 0) + 1
    try:
        found = inventory(text, state, side, run)
    except (InvalidListing, FindingLocation) as error:  # Never a provider or lookup failure.
        saved = run / 'sources' / f'{side}-inventory-{attempt:03}.invalid.json'
        atomic(saved, text)
        progress['inventory_invalid'] = progress.get('inventory_invalid', 0) + 1
        _, holder, key = side_of(state, side)
        progress['retry_hint'] = {**binding, 'codes': [error.hint], 'session': holder[key], 'attempt': attempt}
        ended = progress['inventory_invalid'] >= INVALID_LIMIT
        if ended:
            state['status'] = 'failed'
        save(run, state)
        log(run, f'{side} ({harness}) listing {attempt} rejected', f'{error}\n\nSaved to {saved}.')
        raise Failed(f'{error}. No IDs were used; the listing is in {saved}'
                     + (f'. That is {INVALID_LIMIT} invalid listings in a row: the run has failed' if ended
                        else '; findings may be retried and resumes the same session')) from None
    except Failed as error:  # Keep the listing attempt and retry binding as they were on disk.
        archive_unchecked(run, 'sources', f'{side}-inventory-{attempt:03}', text, error)
        raise
    added = append(run, state, registry, found)
    progress['phase'] = 'inventory-complete'
    progress['inventory_invalid'] = 0
    drop_inventory_hint(state, side)
    save(run, state)
    found = listed(added) or 'none: the review is clean'
    log(run, f'{side} ({harness}) lists its findings', found)
    if args.compact:
        print(f'Registered {side} IDs: ' + (', '.join(c['id'] for c in added) or 'none'))
    else:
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
            if parent['digest'] != state.get('previous_digest') or parent['path'] != state['previous']:
                raise Failed('previous snapshot changed or lacks a pin from new, restart with the intended parent')
        place_in_chain(state, parent)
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
            # The user's earlier risk acceptance, from pinned ancestors, for a rediscovery to cite.
            recovered, replies = accepted_risk_sources(parent, {s['id'] for s in bundle['sources']})
            bundle['sources'].extend(recovered)
            bundle['responses'].extend(replies)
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
            state['branch_discovery'] = bool(
                parent and not state['discover']
                and discovery.inherited_branch_discovery(state['repo'], parent['discovery_anchor'],
                                                         state['head'], state['base_sha'],
                                                         parent['discovery_pins'], state['replacement_digest']))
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


def place_in_chain(state, parent):
    """The run's place in its review -> fix -> follow-up chain, refused over budget unless the
    user authorized it at `new`. Checked here, after the parent is validated under its lock."""
    depth = parent['chain_depth'] + 1 if parent else 1
    discoveries = (parent['discovery_runs'] if parent else 0) + int(bool(state['discover']))
    over = ([f'run {depth} of a chain capped at {MAX_CHAIN_DEPTH}'] if depth > MAX_CHAIN_DEPTH else []) \
        + ([f'discovery run {discoveries} of {MAX_DISCOVERY_RUNS}']
           if state['discover'] and discoveries > MAX_DISCOVERY_RUNS else [])
    if over and not state['allow_extra_followup']:
        options = ('start a new candidate-only run without --discover, ' if depth <= MAX_CHAIN_DEPTH else '')
        raise Failed(f'follow-up budget exhausted: this would be {" and ".join(over)}. Merge if the previous '
                     f'verdict allows it, {options}or ask the user: only the user can authorize another run, '
                     'with a new run that passes --allow-extra-followup. Nothing was supplied')
    state.update(chain_depth=depth, discovery_runs=discoveries, over_budget=over)
    if parent:
        state.update(growth_baseline(state['repo'], parent['root_state']))
    if parent and not state['goal'] and parent['goal']:
        state.update(goal=parent['goal'], goal_inherited=True)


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
        prompt = ASSESS.format(source=source_note(run, state),
                                 candidates=json.dumps(projections.candidate_index(registry), indent=1),
                                 ids=', '.join(ids)) + RESOLUTION_GUIDANCE + merge_bar(run, state)
        asked = state.get('registry_sha')
        try:
            text, notes = turn(run, state, prompt, ASSESSMENT, phase='assess',
                                 retry=retry_cause(state['assess_invalid']),
                                 tail=output_checklist('assess', True)
                                 + retry_note(state, 'assess'))
        except BaseException as error:
            state['assess_invalid'] -= 1
            remember_exit(state, 'assess', error, asked)
            save(run, state)
            raise
        try:
            answer = json.loads(text)
        except ValueError:
            answer = None
        try:
            kept, malformed = additions(answer, state, 0, run, registry)
        except BaseException as error:  # A lookup failure consumes no invalid attempt.
            state['assess_invalid'] -= 1
            save(run, state)
            if isinstance(error, Failed):
                archive_unchecked(run, 'sources', f'assessment-{state["assess_attempts"]:03}', text, error)
            raise
        added = append(run, state, registry, kept)  # turn() has just checked scope and repository.
        save(run, state)
        error = None
        try:
            check_assessment(answer, ids, registry, lambda: has_execution(execution_history(run, state)))
        except Failed as caught:
            error = caught
        error = rejection(error, malformed, lambda text: 'invalid assessment additions: ' + text)
        if error is not None:
            remember_rejection(state, 'assess', hint_codes(error, answer is not None), asked)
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
        state.pop('retry_hint', None)
        save(run, state)
        history = execution_history(run, state) if state['verify'] else []
        execution = execution_note(history) if state['verify'] else ''
        log(run, 'independent counterpart assessment', text + notes + execution)
        if args.compact:
            items = {item['id']: item for item in answer['items']}
            print(compact_decisions(run, path, items, added, history, pinned_json(run, 'initial')) + notes)
            print(f'Compare with initial decisions: {run / PINNED["initial"]}')
        else:
            print(text + notes)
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
    commits = reviewed_commits(run, state)
    for n, c in enumerate(given, 1):
        entries.append(added_candidate(state, source, c, keys, f'candidate {n}', [*registry, *entries],
                                       commits, origin='driver-added', round=state['rounds'], source_sha=None))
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
    # Runs opened by an older consult.py (same format) have no 'blind' key and keep their rules.
    text, notes = turn(args.run, state, message, None, phase='ask', record_blind=state.get('blind', True) is None)
    answer = text + notes
    if state['verify']:
        answer += execution_note(execution_history(args.run, state)[-1:])
    log(args.run, 'driver asks', message)
    log(args.run, f'{state["with"]} answers', answer)
    print(answer)
    return OK


def blind_manifest(run, state):
    """What the counterpart could read at the blind question, or None for a run opened before this
    rule. Refuses a plan or investigate review before the blind round: that proves the order, not
    that the question was neutral."""
    if 'blind' not in state:
        return None
    if state['blind'] is None:
        raise Failed('the blind round comes first: send the task alone, without your conclusions, with '
                     '`ask RUN < question.txt`, then review')
    try:
        manifest = json.loads((run / BLIND_SCOPE).read_text())
        if (not isinstance(manifest, dict) or set(manifest) != {'heads', 'files'}
                or not all(isinstance(part, dict) and all(isinstance(value, str) for value in part.values())
                           for part in manifest.values())):
            raise ValueError('not a record of HEAD commits and files')
    except (OSError, ValueError) as error:
        raise Failed(f'cannot use {run / BLIND_SCOPE} ({error}); start a new run with `new`') from None
    return manifest


def cmd_review(args):
    with active_run(args.run) as (state, registry):
        return review(args, state, registry)


def review(args, state, registry):
    run = Path(args.run)
    if candidate_mode(state):
        return review_candidates(run, state, registry, compact=args.compact)
    path = run / 'plan.md'
    try:
        plan = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        raise Failed(f'{path} is missing: create a numbered plan before asking for a review') from None
    except (OSError, UnicodeError) as error:
        raise Failed(f'cannot read {path}: {error}') from None
    if not plan.strip():
        raise Failed(f'{path} is empty: write the plan before asking for a review')
    ids = plan_ids(plan)
    blind = blind_manifest(run, state)
    sha = sha256_text(plan)
    revise(run, state, sha, {'plan.r{}.md': plan})
    note = read_message().strip()
    prompt = REVIEW.format(revision=state['revision'], plan=plan.strip(), ids=', '.join(ids),
                           note=driver_note(note))
    try:
        text, notes = turn(run, state, prompt, VERDICT, phase='review',
                           tail=output_checklist('plan') + retry_note(state, 'plan'), blind=blind)
    except Exited as error:
        if remember_exit(state, 'plan', error, None):
            save(run, state)
        raise
    # Returned verdicts only: a failed provider call neither names an attempt nor counts as invalid.
    # Defaults keep runs opened by an older consult.py (same format) working.
    state['plan_attempts'] = state.get('plan_attempts', 0) + 1
    verdict = None
    try:
        try:
            verdict = json.loads(text)
        except ValueError:
            raise Failed(f'{state["with"]} returned a verdict that is not JSON: {text[:300]}') from None
        validate(verdict, state['revision'], ids, state['with'])
    except Failed as error:
        remember_rejection(state, 'plan', hint_codes(error, isinstance(verdict, dict)), None)
        rounds_dir = run / 'rounds'
        rounds_dir.mkdir(exist_ok=True)
        saved = rounds_dir / f'plan-attempt-{state["plan_attempts"]:03}.invalid.txt'
        saved.write_text(text)
        state['plan_invalid'] = state.get('plan_invalid', 0) + 1
        ended = state['plan_invalid'] >= INVALID_LIMIT
        if ended:
            state['status'] = 'failed'
        save(run, state)
        log(run, f'attempt {state["plan_attempts"]}: invalid verdict on revision {state["revision"]}',
            f'{error}\n\nSaved to {saved}.')
        raise Failed(f'{error}. No round was used; the raw answer is in {saved}'
                     + (f'. That is {INVALID_LIMIT} invalid answers in a row: the run has failed' if ended
                        else '; review may be retried')) from None
    state['plan_invalid'] = 0
    state.pop('retry_hint', None)
    state['rounds'] += 1
    answer = render(verdict) + notes
    log(run, f'round {state["rounds"]}: driver sends revision {state["revision"]}', note or '(plan only)')
    log(run, f'round {state["rounds"]}: {state["with"]} verdict', answer)
    if args.compact:
        print(f'verdict: {verdict["verdict"]}' + notes)
        print(', '.join(f'{item["id"]} {item["position"]}' for item in verdict['items']))
        revision = state['revision']
        print(f'Plan: {run / f"plan.r{revision}.md"}')
        print(f'Full verdict: {run / "transcript.md"}')
    else:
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


def conclude(run, state, code, threads_md=None, verdict=None):
    """Saves the round and prints the line the driver acts on."""
    save(run, state)
    print(f'\nCONSENSUS: {"objections" if code == OBJECTIONS else state["status"]} '
          f'(revision {state["revision"]}, round {state["rounds"]}/{state["max_rounds"]})')
    if verdict:
        print(f'MERGE VERDICT: {verdict}')
    if code != OBJECTIONS:
        print(f'outcome: {run / "outcome.md"}')
    if threads_md:
        print(f'threads: {threads_md}')
    return code


def mark_changes(rows, earlier, round_):
    """Record in each row the round in which either side's decision on it last changed."""
    for id_, row in rows.items():
        before = earlier.get(id_)
        same = before and all(before.get(k) == row.get(k) for k in (
            'driver', 'counterpart', 'wording', 'status', *RELATION_KEYS,
            *('driver_' + k for k in RELATION_KEYS)))
        row['changed'] = before['changed'] if same else round_


def suggested_thread(row, repo, what):
    """The counterpart's suggested thread, with the path proposal.json would need."""
    thread = row['suggestion']
    if not thread['body'].strip():  # A valid thread, but here most likely a field left out.
        raise Failed(f'{what}: the suggested body is blank')
    return {**thread, 'path': located(repo, thread['path'], thread['line'], f'{what} suggestion')}


def acceptable(run, state, registry):
    """(proposal, judged rows, IDs, the round's answer) with the counterpart's suggested threads in
    place of those it objects to in the last round. Raises Failed unless that alone makes every
    candidate agreed."""
    if not state['rounds']:
        raise Failed('there is no review round yet')
    collected(state)
    round_, pins, rows = state['rounds'], source_pins(state), last_items(state)
    last = json.loads((run / 'rounds' / f'{round_:03}.json').read_text())
    if (last['round'], last['revision'], last['proposal_sha'], last['items'], last['sources'], last['scope']) != \
            (round_, state['revision'], state['plan_sha'], rows, pins, state['scope']):
        raise Failed(f'round {round_} and the run state disagree')
    if last['additions'] or last['registry_sha'] != state['registry_sha']:
        raise Failed('candidates were added that the last proposal does not decide')
    proposal = read_proposal(run, state, registry)
    if plan_digest(proposal, state['registry_sha'], pins, state['scope']) != state['plan_sha']:
        raise Failed(f'proposal.json changed after round {round_}')
    ids = [id_ for id_, row in rows.items() if wording_objected(row)]
    if not ids:
        raise Failed('the counterpart objects to no wording')
    for id_ in ids:
        if not isinstance(rows[id_]['suggestion'], dict):
            raise Failed(f'ID {id_}: this round was answered before suggestions were complete threads')
    observed = False
    if state['verify']:  # Only what had run by this round: a later ask or invalid review cannot support its answer.
        history, ledger = execution_history(run, state), last.get('execution')
        if ledger not in history or ledger['phase'] != 'review':
            raise Failed(f'the commands recorded for round {round_} are missing or differ')
        observed = has_execution(history[:history.index(ledger) + 1])
    answer = last['answer']
    check_review_answer(answer, state, [c['id'] for c in registry], registry)
    recorded = {id_: {k: v for k, v in row.items() if k != 'changed'} for id_, row in rows.items()}
    if answer['additions'] or judge(proposal, answer, checks_required(state), observed) != recorded:
        raise Failed(f'the answer saved in round {round_} does not give its recorded decisions')
    problems = []
    for item in proposal['items']:
        if item['id'] in ids:
            try:
                item['thread'] = suggested_thread(rows[item['id']], state['repo'], f'ID {item["id"]}')
            except Failed as error:
                problems.append(str(error))
            if item['thread']['tag'] != "won't fix":
                item.pop('risk_acceptance', None)
    problems = problems or proposal_check(
        proposal, [c['id'] for c in registry], state['repo'], state, registry,
        pinned_json(run, 'bundle')['responses'] if state['mode'] == 'respond' else [])
    if problems:
        raise Failed('; '.join(problems))
    approved = {**answer, 'items': [{**item, 'wording': 'approve'} if item['id'] in ids else item
                                    for item in answer['items']]}
    judged = judge(proposal, approved, checks_required(state), observed)
    still_open = [f'ID {id_} is {row["status"]}' for id_, row in judged.items() if row['status'] != 'agreed']
    if still_open:
        raise Failed('more than wording is open: ' + ', '.join(still_open))
    mark_changes(judged, rows, round_ + 1)
    return proposal, judged, ids, answer


def accept_hint(run, state, registry):
    """What a round that left only wording open tells the driver about `accept`."""
    rows = last_items(state)
    if len(registry) != len(rows) or not all(row['status'] == 'agreed' or wording_objected(row) for row in rows.values()):
        return ''
    try:
        acceptable(run, state, registry)
    except Failed as error:
        return f'\n`accept` cannot end this run: {error}. Revise proposal.json and use `review`.'
    return ('\nOnly wording is open. Check every suggested thread against the code. If all are right, `accept RUN` '
            'takes them as written and ends the run without a provider call; otherwise revise and use `review`.')


def cmd_accept(args):
    run = Path(args.run)
    with active_run(args.run) as (state, registry):
        if not candidate_mode(state):
            raise Failed('accept applies only to review and respond runs')
        try:
            proposal, rows, ids, answer = acceptable(run, state, registry)
        except Failed as error:
            raise Failed(f'nothing was accepted: {error}; use review') from None
        require_base(state)
        with local_scope(run, state):  # Only the check: nothing is written before it has passed.
            pass
        return accept(run, state, registry, proposal, rows, ids, answer)


def accept(run, state, registry, proposal, rows, ids, answer):
    """End the run on the counterpart's own text. The final round is recorded like any other, so that
    archives and follow-ups read it the same way. Killed half-way, the run stays in-progress."""
    state['status'] = 'in-progress'
    save(run, state)
    answered, pins = state['rounds'], source_pins(state)
    plan = render_proposal(proposal, registry)
    revise(run, state, plan_digest(proposal, state['registry_sha'], pins, state['scope']),
           {'proposal.r{}.json': dumps(proposal), 'plan.r{}.md': plan})
    accepted = {'round': answered, 'ids': ids}
    state.update(rounds=answered + 1, last={'items': rows, 'registry': len(registry)}, accepted=accepted,
                 invalid=0, stalls=0)
    state.pop('retry_hint', None)
    atomic(run / 'rounds' / f'{state["rounds"]:03}.json', json.dumps({
        'round': state['rounds'], 'revision': state['revision'], 'proposal_sha': state['plan_sha'],
        'proposal': proposal, 'registry_sha': state['registry_sha'], 'sources': pins, 'scope': state['scope'],
        'answer': answer, 'items': rows, 'additions': [], 'progress': True, 'accepted': accepted},
        indent=1) + '\n')
    atomic(run / 'proposal.json', dumps(proposal))
    (run / 'plan.md').write_text(plan)
    log(run, f'round {state["rounds"]}: driver accepts the wording of ID {", ".join(ids)}',
        f'Taken as written from {state["with"]}\'s round {answered} suggestions, as revision {state["revision"]}. '
        'No provider call.')
    state['status'] = 'agreed'  # In memory: the report needs it. conclude saves it last.
    verdict = review_outcome(run, state, registry, plan, f'Agreed: revision {state["revision"]}', proposal)
    print(f'accepted the counterpart\'s wording of ID {", ".join(ids)}; no provider call')
    return conclude(run, state, AGREED, threads(run, state, proposal, registry), verdict)


def review_candidates(run, state, registry, *, compact=False):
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
                         (PROMPTED_DRIVER_REVIEW if prompted_review(state, 'driver') else DRIVER_REVIEW).format(
                             review=(run / 'sources/driver-review.md').read_text().strip()))
    shown = projections.candidate_index(registry)
    prompt = CANDIDATES.format(revision=state['revision'], sha=state['plan_sha'], proposal=projections.proposal_text(proposal),
                               candidates=json.dumps(shown, indent=1), driver_review=driver_review,
                               ids=', '.join(ids) or 'none: the registry is empty, so "items" is []',
                               note=driver_note(note), **CANDIDATE_TEXT[state['mode']])
    prompt += RESOLUTION_GUIDANCE + merge_bar(run, state)
    if any('risk_acceptance' in item for item in proposal['items']):
        responses = pinned_json(run, 'bundle')['responses']
        by_id = {c['id']: c for c in registry}
        cited = {i['id']: sources.risk_response(i, by_id[i['id']], responses)['excerpt']
                 for i in proposal['items'] if 'risk_acceptance' in i}
        prompt += '\nCited risk acceptance excerpts (quoted data, by candidate ID):\n' + json.dumps(cited)
    # Counted before the call, so that no restart resets it; a call that brought no answer is not one.
    state['attempts'] += 1
    state['invalid'] += 1
    asked = state.get('registry_sha')
    try:
        if responding:
            schema = RESPOND_ANSWER
        else:
            schema = REVIEW_VERIFY_ANSWER if state['verify'] else REVIEW_ANSWER
        text, notes = turn(run, state, prompt, schema, phase='review', retry=retry_cause(state['invalid']),
                           tail=output_checklist('review', checks_required(state))
                           + retry_note(state, 'review', run=run, proposal=proposal, pins=pins))
    except BaseException as error:
        state['invalid'] -= 1
        remember_exit(state, 'review', error, asked)
        save(run, state)
        raise
    round_ = state['rounds'] + 1
    history = execution_history(run, state) if state['verify'] else []
    execution = execution_note(history[-1:]) if state['verify'] else ''
    try:
        answer = json.loads(text)
    except ValueError:
        answer = None
    try:
        kept, malformed = additions(answer, state, round_, run, registry)
    except BaseException as error:  # A lookup failure consumes no invalid attempt.
        state['invalid'] -= 1
        save(run, state)
        if isinstance(error, Failed):
            archive_unchecked(run, 'rounds', f'attempt-{state["attempts"]:03}', text, error)
        raise
    added = append(run, state, registry, kept)  # Even from an otherwise invalid answer.
    rounds_dir = run / 'rounds'
    rounds_dir.mkdir(exist_ok=True)
    error = None
    try:
        check_review_answer(answer, state, ids, registry)
    except Failed as caught:
        error = caught
    error = rejection(error, malformed, lambda text: f'{state["with"]} returned an invalid answer ({text})')
    if error is not None:
        remember_rejection(state, 'review', hint_codes(error, answer is not None), asked)
        if added:
            state['retry_hint']['append'] = {'registry_sha': state['registry_sha'], 'proposal_sha': state['plan_sha']}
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
    state.pop('retry_hint', None)
    state['rounds'] = round_
    rows = judge(proposal, answer, checks_required(state), has_execution(history))
    previous, earlier = state['last'], last_items(state)
    mark_changes(rows, earlier, round_)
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
    table = round_table(rows, added) + notes + execution
    log(run, f'round {round_}: {state["with"]} answers', table)
    if compact:
        path = rounds_dir / f'{round_:03}.json'
        initial = pinned_json(run, 'initial') if responding else None
        print(compact_decisions(run, path, rows, added, history[-1:], initial) + notes)
    else:
        print(table)
    threads_md = verdict = None
    if not unresolved and not added:
        state['status'], code, headline = 'agreed', AGREED, f'Agreed: revision {state["revision"]}'
    elif round_ >= state['max_rounds']:
        state['status'], code, headline = 'no-consensus', NO_CONSENSUS, f'No consensus after {round_} rounds'
    elif state['stalls'] >= 2:
        state['status'], code = 'stalled', NO_CONSENSUS
        headline = f'Stalled after {round_} rounds: two rounds in a row changed nothing'
    else:
        code = OBJECTIONS
        if hint := accept_hint(run, state, registry):
            print(hint)
    if code != OBJECTIONS:
        verdict = review_outcome(run, state, registry, plan, headline, proposal)
        if code == AGREED:
            threads_md = threads(run, state, proposal, registry)
    return conclude(run, state, code, threads_md, verdict)


def cmd_list(args):
    if args.limit < 1:
        raise Failed('list --limit must be positive')
    for row in summaries(STATE_ROOT, args.limit):
        print(json.dumps(row, ensure_ascii=False))
    return OK


def cmd_status(args):
    if args.timing:
        from .timing import timing_report
        load(args.run)
        print(timing_report(Path(args.run)))
        return OK
    if args.chain:
        from .chain_view import chain_report
        print(chain_report(args.run))
        return OK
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
    for note in run_notes(state):
        print(f'Note: {note}')
    if archive:
        print(f'Completed archive; outcome: {Path(args.run) / "outcome.md"}; '
              f'transcript: {Path(args.run) / "transcript.md"}')
    if candidate_mode(state) and state.get('format') == expected_format(state) and type(state.get('verify')) is bool:
        try:
            registry = candidates(args.run, state)
            print('\n' + pending(state, registry, limit=None if args.details else 10))
            if state['mode'] == 'respond' and state['supplied']:
                if args.details:
                    print(validation_index(args.run, state, registry, archived=bool(archive)))
                else:
                    print(f'Source, anchor, reply and unchecked-history limits: {Path(args.run) / PINNED["bundle"]}; '
                          'use --details for the validation index.')
                if state['assessment']:
                    print('Independent assessment (not an agreement)'
                          + ('; initial assessment; awaiting agreement round' if not state['rounds'] else ''))
                    if args.details:
                        print(json.dumps(pinned_json(args.run, 'assessment')['answer'], indent=1))
            if checks_required(state):
                if args.details:
                    print(round_table(last_items(state), []))
                else:
                    for id_, row in last_items(state).items():
                        if row.get('check') == 'blocked':
                            print(f'ID {id_}: check=blocked; {row["reason"][:250]}')
            if state['verify']:
                history = execution_history(args.run, state)
                if args.details:
                    print(execution_note(history))
                else:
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


MUTATING = ('new', 'findings', 'supply', 'assess', 'register', 'ask', 'review', 'accept')


def protected_destination(args):
    """Check the actual mutation target even if the child has a different default root."""
    marker = os.environ.get('CONSENSUS_COUNTERPART')
    if not marker:
        return None
    target = STATE_ROOT if args.verb == 'new' else Path(args.run)
    try:
        root = (platform_policy.canonical_path(target) if args.verb == 'new'
                else platform_policy.canonical_path(target).parent)
        return root if platform_policy.same_location(Path(marker), root, conservative=True) else None
    except (OSError, RuntimeError):
        return target


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--version', action='version', version=f'consensus {config.VERSION}')
    sub = parser.add_subparsers(dest='verb', required=True)
    new = sub.add_parser('new')
    new.add_argument('--with', dest='counterpart', choices=sorted(TURN),
                     help='default: the harness that is not running this')
    new.add_argument('--driver', choices=sorted(DRIVERS), help='override the uniquely detected driving harness')
    new.add_argument('--mode', required=True, choices=sorted(GUIDANCE))
    new.add_argument('--title', required=True)
    new.add_argument('--rounds', type=int, help='default: 6 in review/respond, 3 otherwise')
    new.add_argument('--base', help='for a branch review: the ref it is compared against')
    new.add_argument('--read', action='append', default=[], metavar='PATH',
                     help='antigravity: also grant reads of this file or directory outside the '
                          'repository (repeatable); keep each as narrow as the task allows')
    new.add_argument('--verify', action='store_true', help='capture verification in review; respond always verifies')
    new.add_argument('--previous', metavar='RUN', help='respond: pin a completed parent by absolute path or exact 8-character suffix')
    new.add_argument('--discover', action='store_true', help='respond: two independent reviews before assessment; requires --base')
    new.add_argument('--goal', help='review/respond: what the branch is for and which adversaries are out of '
                                    'scope; findings are judged against it (a follow-up inherits its parent\'s)')
    new.add_argument('--allow-extra-followup', action='store_true',
                     help='respond --previous: run past the follow-up budget; only when the user asked for it')
    new.add_argument('--discovery-scope', choices=discovery.REQUESTED,
                     help='with --discover: full (default) reviews base...HEAD; auto narrows native discovery '
                          'to the commits since a completed linear previous review when safe')
    for verb in ('findings', 'supply', 'assess', 'register', 'ask', 'review', 'accept', 'status', 'roots'):
        sub.add_parser(verb).add_argument('run', help='absolute path or exact 8-character run suffix')
    for verb in ('findings', 'assess', 'review'):
        sub.choices[verb].add_argument('--compact', action='store_true',
                                      help='summarize the turn and print paths to full evidence')
    status_view = sub.choices['status'].add_mutually_exclusive_group()
    status_view.add_argument('--details', action='store_true')
    status_view.add_argument('--timing', action='store_true',
                             help='show provider attempts, timeouts and event labels without message text')
    status_view.add_argument('--chain', action='store_true', help='show the selected completed run and pinned ancestry')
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
            if args.goal is not None and (args.mode not in CANDIDATE_MODES or not args.goal.strip()):
                parser.error('--goal takes a non-blank text and applies only to review or respond')
            if args.allow_extra_followup and not args.previous:
                parser.error('--allow-extra-followup applies only with --previous')
            if args.verify and args.mode not in CANDIDATE_MODES:
                parser.error('--verify is supported only in review or respond mode')
            args.driver = args.driver or driver()
            if not args.driver:
                parser.error(f'pass --driver {"|".join(DRIVERS)}: cannot identify a unique driving harness')
            if args.driver not in DEFAULT_WITH and not args.counterpart:
                others = '|'.join(p for p in PROVIDERS if p != args.driver)
                parser.error(f'a {args.driver} driver needs an explicit --with {others}')
            args.counterpart = args.counterpart or DEFAULT_WITH[args.driver]
            if args.counterpart == args.driver:
                parser.error('driver and counterpart must be different harnesses')
            if args.driver == 'antigravity' and args.mode not in AGY_DRIVER_MODES:
                parser.error(f'antigravity driver supports {", ".join(AGY_DRIVER_MODES)}')
            if args.mode == 'respond':
                args.verify = True
            if args.read and args.counterpart != 'antigravity':
                parser.error('--read applies only to an antigravity counterpart')
            try:
                args.read = [str(antigravity.antigravity_read_path(path, state_root=STATE_ROOT))
                             for path in args.read]
            except Failed as error:
                parser.error(str(error))
    except SystemExit as exit_:
        return USAGE if exit_.code else OK
    try:
        if hasattr(args, 'run'):
            args.run = resolve_run(args.run, STATE_ROOT)
        if args.verb == 'new' and args.previous is not None:
            args.previous = resolve_run(args.previous, STATE_ROOT)
    except Failed as error:
        print(f'consult: {error}', file=sys.stderr)
        return FAILED
    if args.verb in MUTATING and (destination := protected_destination(args)):
        print('consult: this consult.py runs inside a consensus turn on the same state root '
              f'({destination}); a counterpart cannot start or change consensus runs there', file=sys.stderr)
        return FAILED
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, cancel)
    try:
        return {'new': cmd_new, 'findings': cmd_findings, 'supply': cmd_supply, 'assess': cmd_assess,
                'register': cmd_register, 'ask': cmd_ask,
                'review': cmd_review, 'accept': cmd_accept, 'status': cmd_status, 'roots': cmd_roots, 'list': cmd_list}[args.verb](args)
    except Failed as error:
        print(f'consult: {error}', file=sys.stderr)
        return FAILED
    except (Cancelled, KeyboardInterrupt) as error:
        print(f'consult: cancelled ({error or "SIGINT"}); the counterpart\'s process group was stopped, '
              'but commands that left that group may still be running', file=sys.stderr)
        return FAILED

