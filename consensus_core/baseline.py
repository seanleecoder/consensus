"""Counts-only projection of an explicitly selected local archive cohort."""
from collections import Counter, defaultdict
from pathlib import Path
import json
import re

from . import agent_check  # noqa: F401 — metrics uses the shared check_env
from .config import DRIVERS, GUIDANCE, PINNED, PROVIDERS, TAGS, TERMINAL
from .errors import Failed
from .integrity import plan_digest
from .metrics import number
from .protocol import candidate_mode, last_items
from .readiness import readable
from .registry import source_pins
from .replay import read
from .storage import dumps, locked, sha256_text

UNREADABLE = (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, Failed)
TIMEOUT = re.compile(r'\S+ timed out after [0-9.eE+-]+s \(CONSENSUS_TIMEOUT\)')
PHASES = {'ask', 'review', 'native-review', 'inventory', 'assess'}
ORIGINS = {'supplied', 'driver-review', 'counterpart-review', 'driver-added', 'counterpart-added'}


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


def calls(run):
    """Keep good lines in partial logs; one start/result pair is one attempt."""
    starts, ends, legacy, malformed = {}, {}, [], 0
    try:
        raw = read(local_file(run, 'metrics.jsonl'))
    except UNREADABLE:
        return {'coverage': 'unavailable'}
    for line in raw.splitlines():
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
        error = row.get('error')
        timeouts.append(int(error == 'timeout' or bool(TIMEOUT.fullmatch(error or '')))
                        if is_end and 'error' in row and (error is None or isinstance(error, str)) else None)
    if not elapsed:
        return {'coverage': 'no-call-records', 'malformed_lines': malformed}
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


def findings(run, state):
    try:
        registry = matched_json(run, 'candidates.json', state['registry_sha'])
        if not isinstance(registry, list) or [c['id'] for c in registry] != [
                str(i) for i in range(1, len(registry) + 1)]:
            raise ValueError('invalid registry')
    except UNREADABLE:
        return None
    try:
        rows = last_items(state)
        if not isinstance(rows, dict) or any(not isinstance(row, dict) or
                not {'driver', 'counterpart', 'status'}.issubset(row) for row in rows.values()):
            raise ValueError('malformed last decisions')
    except UNREADABLE:
        rows = None
    tags = final_tags(run, state, registry, rows) if rows is not None else {}
    result = []
    for c in registry:
        origin = c.get('origin')
        if origin == 'inherited':
            kind = ('inherited' if c.get('parent_id') or c.get('source_id') == 'parent'
                    else 'reopened' if 'previous' in c else 'unknown')
        else:
            kind = 'new' if isinstance(origin, str) and origin in ORIGINS else 'unknown'
        row = rows.get(c['id'], {}) if rows is not None else {}
        tag = tags.get(c['id'])
        if row.get('status') != 'agreed':
            outcome = 'unsettled'
        elif row.get('driver_closure') == row.get('closure') == 'non-blocking':
            outcome = 'non-blocking'
        elif row.get('driver') == row.get('counterpart') == 'withdraw':
            outcome = 'withdrawn'
        elif row.get('driver') == row.get('counterpart') == 'retain' and tag in TAGS:
            outcome = tag
        else:
            outcome = 'unknown'
        root = c.get('root_id')
        result.append((root if isinstance(root, str) and root else None, kind,
                       outcome if rows is not None else 'unknown'))
    return result


def previous(state):
    if state['mode'] == 'review':
        return None
    if state.get('previous') is None:
        return None if 'previous' in state else False
    path = state['previous']
    return Path(path) if isinstance(path, str) and Path(path).is_absolute() else False


def chain_key(path, states):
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
        cursor = parent
    return ('unknown', path)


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
            'attempts': observed([r['calls'].get('attempts_observed') for r in rows]),
            'attempts_observed_by_phase': dict(phases),
            'summed_call_seconds': observed([r['calls'].get('summed_call_seconds', {}).get('sum_observed')
                                            for r in rows]),
            'timeouts': observed([r['calls'].get('timeouts', {}).get('sum_observed') for r in rows]),
            'finding_occurrences': observed([r['findings_observed'] for r in rows if 'findings_observed' in r])}


def tallies(items):
    return {'occurrences': len(items), 'lineage': dict(Counter(k for k, _ in items)),
            'outcomes': dict(Counter(o for _, o in items))}


def archive_baseline(runs):
    coverage = dict(inputs=len(runs), duplicate_inputs=0, unreadable_inputs=0)
    states, details, seen = {}, {}, set()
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
                if state['mode'] not in GUIDANCE or not readable(state) or not isinstance(state['repo'], str):
                    raise ValueError('unsupported state')
                status = state.get('status')
                row = {'mode': state['mode'],
                       'driver': state['driver'] if state.get('driver') in DRIVERS else 'unknown',
                       'counterpart': state['with'] if state.get('with') in PROVIDERS else 'unknown',
                       'status': status if status in (*TERMINAL, 'open', 'in-progress', 'failed', 'aborted')
                       else 'unknown',
                       'scope': scope(run, state), 'calls': calls(run)}
                if candidate_mode(state):
                    items = findings(run, state)
                    row.update(findings=items, findings_observed=len(items) if items is not None else None,
                               chain_depth=counter(state.get('chain_depth')),
                               discovery_runs=counter(state.get('discovery_runs')),
                               override_authorized=int(state['allow_extra_followup'])
                               if type(state.get('allow_extra_followup')) is bool else None,
                               over_budget=int(bool(state['over_budget']))
                               if isinstance(state.get('over_budget'), list) else None)
                states[run], details[run] = state, row
        except UNREADABLE:
            coverage['unreadable_inputs'] += 1
    grouped = defaultdict(list)
    for run in sorted(details):
        if candidate_mode(states[run]):
            grouped[chain_key(run, states)].append(details[run])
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
            'other_run_observations': [r for r in details.values() if r['scope'] == 'not-applicable']}
