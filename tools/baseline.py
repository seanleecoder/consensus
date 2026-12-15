"""Counts-only projection of an explicitly selected local archive cohort."""
from collections import Counter, defaultdict
from pathlib import Path
import json
import math
import re

from consensus_core import agent_check  # noqa: F401 — metrics uses the shared check_env
from consensus_core.config import (
    DISPOSITIONS, DRIVERS, GUIDANCE, PINNED, PROVIDERS, TAGS, TERMINAL,
)
from consensus_core.errors import Failed
from consensus_core.integrity import plan_digest
from consensus_core.metrics import number
from consensus_core.protocol import candidate_mode
from consensus_core.readiness import expected_format, readable
from consensus_core.registry import source_pins
from consensus_core.replay import read
from consensus_core.storage import dumps, locked, sha256_text

UNREADABLE = (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, Failed)
TIMEOUT = re.compile(
    r'(?P<launcher>[^\r\n]+) timed out after '
    r'(?P<seconds>[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)s \(CONSENSUS_TIMEOUT\)')
EXIT_ERROR = re.compile(r'exit -?[1-9][0-9]*')
PHASES = {'ask', 'review', 'native-review', 'inventory', 'assess'}
ORIGINS = {'supplied', 'driver-review', 'counterpart-review', 'driver-added', 'counterpart-added'}
UNFINISHED = ('open', 'in-progress', 'failed', 'aborted')
HISTORICAL = {'review': (5, 7, 9), 'respond': (5, 6, 8, 10)}


def local_file(run, name):
    path = (run / name).resolve()
    if not path.is_relative_to(run) or not path.is_file():
        raise ValueError('not a regular local artifact')
    return path


def matched_json(run, name, digest):
    text = read(local_file(run, name))
    if not digest or sha256_text(text) != digest:
        raise ValueError('archive hash mismatch')
    return json.loads(text)


def observed(values):
    known = [value for value in values if value is not None]
    return {'sum_observed': sum(known) if known else None,
            'known': len(known), 'unknown': len(values) - len(known)}


def counter(value):
    return value if type(value) is int and value >= 0 else None


def timeout_observation(row):
    if row['event'] != 'provider-call' or 'error' not in row:
        return None
    error = row['error']
    if error is None:
        return 0
    if not isinstance(error, str):
        return None
    if error == 'timeout':
        return 1
    if EXIT_ERROR.fullmatch(error):
        return 0
    match = TIMEOUT.fullmatch(error)
    if (match and match['launcher'].strip() and not error.startswith(('cannot run ', 'cannot capture '))
            and math.isfinite(float(match['seconds']))):
        return 1
    # Capture errors can replace the original timeout in older and current logs.
    return None


def calls(run):
    """Keep good lines in partial logs; one start/result pair is one attempt."""
    starts, ends, legacy, malformed = {}, {}, [], 0
    try:
        raw = read(local_file(run, 'metrics.jsonl'))
    except UNREADABLE:
        return {'coverage': 'unavailable'}
    # NDJSON uses LF, not the Unicode line separators accepted by splitlines().
    for line in raw.removesuffix('\n').split('\n') if raw else ():
        try:
            row = json.loads(line)
            event = row['event']
            if not isinstance(event, str):
                raise ValueError('invalid event')
            if event not in ('provider-call-start', 'provider-call'):
                continue
            start = event == 'provider-call-start'
            identifier = row.get('invocation_id')
            if identifier is None and not start:
                legacy.append(row)
            elif isinstance(identifier, str) and identifier:
                target = starts if start else ends
                if identifier in target and row != target[identifier]:
                    malformed += 1
                else:
                    target[identifier] = row
            else:
                raise ValueError('invalid invocation identifier')
        except UNREADABLE:
            malformed += 1
    unfinished = [row for key, row in starts.items() if key not in ends]
    elapsed, timeouts, phases = [], [], Counter()
    for row in [*legacy, *ends.values(), *unfinished]:
        phase = row.get('phase')
        phases[phase if isinstance(phase, str) and phase in PHASES else 'unknown'] += 1
        is_end = row['event'] == 'provider-call'
        duration = row.get('elapsed_seconds')
        try:
            elapsed.append(duration if is_end and number(duration) else None)
        except OverflowError:
            elapsed.append(None)
        timeouts.append(timeout_observation(row))
    if not elapsed:
        return {'coverage': 'malformed' if malformed else 'no-call-records', 'malformed_lines': malformed}
    return {'coverage': 'partial' if malformed or None in elapsed or None in timeouts else 'observed',
            'malformed_lines': malformed, 'unfinished': len(unfinished),
            'attempts_observed': len(elapsed), 'by_phase': dict(phases),
            'summed_call_seconds': observed(elapsed), 'timeouts': observed(timeouts)}


def scope(run, state):
    if state['mode'] == 'review':
        return 'full' if state.get('base_sha') else 'working-tree' if 'base_sha' in state else 'unknown'
    if state['mode'] != 'respond':
        return 'not-applicable'
    if state.get('discover') is False:
        return 'candidates'
    if state.get('discover') is not True:
        return 'unknown'
    try:
        manifest = matched_json(run, PINNED['discovery'], state['artifacts']['discovery'])
        return manifest['effective'] if manifest['effective'] in ('full', 'delta') else 'unknown'
    except UNREADABLE:
        return 'unknown'


def final_tags(run, state, registry, decisions):
    """Classify the last saved round, never a draft proposal or a stale round."""
    try:
        rounds = state['rounds']
        if type(rounds) is not int or rounds < 1:
            return {}
        saved = json.loads(read(local_file(run, f'rounds/{rounds:03}.json')))
        proposal, additions = saved['proposal'], saved['additions']
        before = [c for c in registry if c['id'] not in additions]
        pins = source_pins(state)
        sha = plan_digest(proposal, sha256_text(dumps(before)), pins, state['scope'])
        if (saved['proposal_sha'], state['plan_sha']) != (sha, sha) or saved['revision'] != state['revision'] \
                or saved['registry_sha'] != state['registry_sha'] or saved['items'] != decisions \
                or {item['id'] for item in proposal['items']} != {c['id'] for c in before}:
            return {}
        return {item['id']: (item.get('thread') or {}).get('tag') for item in proposal['items']}
    except UNREADABLE:
        return {}


def decision_rows(state):
    last = state.get('last', {})
    if last is None:
        return {}
    if isinstance(last, dict) and isinstance(last.get('items'), dict):
        return last['items']
    return None


def finding_outcome(rows, identifier, tag):
    if rows is None:
        return 'unknown'
    if identifier not in rows:
        return 'unsettled'
    row = rows[identifier]
    if (not isinstance(row, dict) or row.get('driver') not in DISPOSITIONS
            or row.get('counterpart') not in DISPOSITIONS):
        return 'unknown'
    if row.get('status') in ('disputed', 'wording', 'incomplete'):
        return 'unsettled'
    if row.get('status') == 'agreed' and row['driver'] == row['counterpart']:
        if row['driver'] == 'withdraw':
            return 'non-blocking' if row.get('driver_closure') == row.get('closure') == 'non-blocking' else 'withdrawn'
        if tag in TAGS:
            return tag
    return 'unknown'


def findings(run, state):
    try:
        registry = matched_json(run, 'candidates.json', state['registry_sha'])
        if not isinstance(registry, list) or [c['id'] for c in registry] != [
                str(i) for i in range(1, len(registry) + 1)]:
            raise ValueError('invalid registry')
    except UNREADABLE:
        return None
    rows = decision_rows(state)
    tags = final_tags(run, state, registry, rows) if rows is not None else {}
    result = []
    for c in registry:
        origin = c.get('origin')
        if origin == 'inherited':
            parent_id = c.get('parent_id')
            if isinstance(parent_id, str) and parent_id.strip():
                kind = 'inherited'
            elif parent_id is None and isinstance(c.get('previous'), dict):
                kind = 'reopened'
            else:
                kind = 'unknown'
        else:
            kind = 'new' if isinstance(origin, str) and origin in ORIGINS else 'unknown'
        outcome = finding_outcome(rows, c['id'], tags.get(c['id']))
        root = c.get('root_id')
        result.append((root if isinstance(root, str) and root else None, kind, outcome))
    return result


def previous(state):
    if state['mode'] == 'review':
        return None
    if state.get('previous') is None:
        return None if 'previous' in state else False
    path = state['previous']
    if not isinstance(path, str) or '\0' in path or not Path(path).is_absolute():
        return False
    parent = Path(path)
    try:
        try:
            return parent.resolve(strict=True)
        except FileNotFoundError:
            # Missing ancestors still have a path and form fragments. In
            # newer Python, non-strict resolution also suppresses symlink loops.
            return parent.resolve()
    except (OSError, RuntimeError, ValueError):
        return False


def chain_key(path, states, attempt_only):
    """Follow recorded parents inside the cohort. Missing ancestors leave fragments."""
    seen = set()
    cursor = path
    while cursor not in seen:
        seen.add(cursor)
        state = states[cursor]
        parent = previous(state)
        if parent is False:
            break
        if parent is None:
            return ('rooted', cursor)
        if parent not in states:
            return ('fragment', parent, state['repo'])
        if states[parent]['repo'] != state['repo'] or not candidate_mode(states[parent]):
            break
        if parent in attempt_only:
            return ('fragment', parent, state['repo'])
        cursor = parent
    return ('unknown', path)


def call_summary(rows, metric):
    """Track coverage per run and, for timings/timeouts, per recorded call."""
    attempts = metric == 'attempts'
    result = {'sum_observed': None, 'known': 0, 'partial': 0, 'unknown': 0}
    if not attempts:
        result.update(calls_known=0, calls_unknown=0)
    for row in rows:
        calls = row['calls']
        partial = bool(calls.get('malformed_lines'))
        if attempts:
            value = calls.get('attempts_observed')
        else:
            observation = calls.get(metric, {})
            value = observation.get('sum_observed')
            result['calls_known'] += observation.get('known', 0)
            result['calls_unknown'] += observation.get('unknown', 0)
            partial |= bool(observation.get('unknown'))
        if value is None:
            result['unknown'] += 1
            continue
        result['partial' if partial else 'known'] += 1
        result['sum_observed'] = (result['sum_observed'] or 0) + value
    return result


def summary(rows):
    phases = Counter()
    for r in rows:
        phases.update(r['calls'].get('by_phase', {}))
    return {'runs': len(rows), 'modes': dict(Counter(r['mode'] for r in rows)),
            'statuses': dict(Counter(r['status'] for r in rows)),
            'scopes': dict(Counter(r['scope'] for r in rows)),
            'override_authorizations': observed([r['override_authorized'] for r in rows
                                                 if r['scope'] != 'not-applicable']),
            'over_budget_runs': observed([r['over_budget'] for r in rows if r['scope'] != 'not-applicable']),
            'telemetry': dict(Counter(r['calls']['coverage'] for r in rows)),
            'attempts': call_summary(rows, 'attempts'),
            'attempts_observed_by_phase': dict(phases),
            'summed_call_seconds': call_summary(rows, 'summed_call_seconds'),
            'timeouts': call_summary(rows, 'timeouts'),
            'finding_occurrences': observed([r['findings_observed'] for r in rows if 'findings_observed' in r])}


def tallies(items):
    return {'occurrences': len(items), 'lineage': dict(Counter(k for k, _ in items)),
            'outcomes': dict(Counter(o for _, o in items))}


def budget_status(state):
    items = state.get('over_budget')
    if not isinstance(items, list) or any(not isinstance(item, str) or not item.strip() for item in items):
        return None
    if not counter(state.get('chain_depth')) or counter(state.get('discovery_runs')) is None:
        return None
    if state['mode'] == 'respond' and not isinstance(state.get('supplied'), dict):
        return None
    return int(bool(items))


def attempt_only_archive(state):
    mode, fmt = state['mode'], state.get('format')
    historical = fmt in HISTORICAL.get(mode, ())
    # Reuse normal readiness for existing formats, but reject mode/format
    # mismatches even where the generic completed-archive check accepts them.
    if type(fmt) is not int or (not historical and fmt != expected_format(state)):
        raise ValueError('unsupported state format')
    if readable(state):
        return False
    if historical and state.get('status') in UNFINISHED:
        return True
    raise ValueError('unsupported state status')


def archive_baseline(runs):
    coverage = dict(inputs=len(runs), duplicate_inputs=0, unreadable_inputs=0)
    states, details, seen = {}, {}, set()
    attempt_only = set()
    for path in runs:
        try:
            run = Path(path).resolve()
            if run in seen:
                coverage['duplicate_inputs'] += 1
                continue
            seen.add(run)
            local_file(run, 'lock')
            with locked(run, create=False):
                state = json.loads(read(local_file(run, 'state.json')))
                if state['mode'] not in GUIDANCE or not isinstance(state['repo'], str):
                    raise ValueError('unsupported state')
                legacy_attempts = attempt_only_archive(state)
                status = state.get('status')
                row = {'mode': state['mode'],
                       'driver': state['driver'] if state.get('driver') in DRIVERS else 'unknown',
                       'counterpart': state['with'] if state.get('with') in PROVIDERS else 'unknown',
                       'status': status if status in (*TERMINAL, *UNFINISHED)
                       else 'unknown',
                       'scope': 'unknown' if legacy_attempts else scope(run, state), 'calls': calls(run)}
                if legacy_attempts:
                    row.update(findings_observed=None, override_authorized=None, over_budget=None)
                    attempt_only.add(run)
                elif candidate_mode(state):
                    items = findings(run, state)
                    row.update(findings=items, findings_observed=len(items) if items is not None else None,
                               chain_depth=counter(state.get('chain_depth')),
                               discovery_runs=counter(state.get('discovery_runs')),
                               override_authorized=int(state['allow_extra_followup'])
                               if type(state.get('allow_extra_followup')) is bool else None,
                               over_budget=budget_status(state))
                states[run], details[run] = state, row
        except UNREADABLE:
            coverage['unreadable_inputs'] += 1
    grouped = defaultdict(list)
    for run in sorted(details):
        if run not in attempt_only and candidate_mode(states[run]):
            grouped[chain_key(run, states, attempt_only)].append(details[run])
    roots, chains = {}, []
    for n, (key, rows) in enumerate(grouped.items(), 1):
        by_root, unknown = defaultdict(list), []
        for r in rows:
            for root, kind, outcome in r.pop('findings') or []:
                if root is None:
                    unknown.append((kind, outcome))
                else:
                    alias = roots.setdefault(root, len(roots) + 1)
                    by_root[alias].append((kind, outcome))
        chains.append({'chain': n, 'lineage': key[0], **summary(rows), 'run_observations': rows,
                       'roots': [{'root': root, **tallies(items)} for root, items in by_root.items()],
                       'unknown_root': tallies(unknown)})
    return {'coverage': {**coverage, 'readable_runs': len(details)},
            'cohort': summary(list(details.values())),
            'chains': chains,
            'legacy_attempt_only_observations': [r for run, r in details.items() if run in attempt_only],
            'other_run_observations': [r for r in details.values() if r['scope'] == 'not-applicable']}
