"""Counts-only projection of an explicitly selected local archive cohort."""
from collections import Counter, defaultdict
from pathlib import Path
import hashlib
import json
import math
import os
import re
import stat

from consensus_core import agent_check, platform_policy  # noqa: F401 — metrics uses the shared check_env
from consensus_core.config import (
    DISPOSITIONS, DRIVERS, GUIDANCE, PINNED, PROVIDERS, TAGS, TERMINAL,
)
from consensus_core.errors import Failed
from consensus_core.integrity import entry, plan_digest
from consensus_core.metrics import number
from consensus_core.protocol import candidate_mode, closures_for, since
from consensus_core.readiness import completed_archive, expected_format, readable
from consensus_core.registry import pin_path, source_pins
from consensus_core.replay import LIMIT, read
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
        with local_file(run, 'metrics.jsonl').open('rb') as source:
            raw = source.read(LIMIT + 1)
    except UNREADABLE:
        return {'coverage': 'unavailable'}
    if len(raw) > LIMIT:
        return {'coverage': 'unavailable'}
    # NDJSON uses LF, not the Unicode line separators accepted by splitlines().
    for line in raw.removesuffix(b'\n').split(b'\n') if raw else ():
        try:
            row = json.loads(line.decode('utf-8'))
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
    artifacts = state.get('artifacts', {})
    if not isinstance(artifacts, dict):
        return 'unknown'
    if 'discovery' not in artifacts:
        base = state.get('base_sha')
        return ('full' if completed_archive(state) and not since(state, 'pinned_scope')
                and isinstance(base, str) and base.strip() else 'unknown')
    try:
        manifest = matched_json(run, PINNED['discovery'], artifacts['discovery'])
        return manifest['effective'] if manifest['effective'] in ('full', 'delta') else 'unknown'
    except UNREADABLE:
        return 'unknown'


def archive_registry(run, state):
    registry = matched_json(run, 'candidates.json', state['registry_sha'])
    if not isinstance(registry, list) or [c['id'] for c in registry] != [
            str(i) for i in range(1, len(registry) + 1)]:
        raise ValueError('invalid registry')
    return registry


def verified_round(run, state, registry, decisions, pins):
    """Return a consistent last saved round, never a draft proposal or a stale round."""
    rounds, revision = counter(state.get('rounds')), counter(state.get('revision'))
    if not rounds or not revision or decisions is None:
        raise ValueError('no final decisions')
    saved = json.loads(read(local_file(run, f'rounds/{rounds:03}.json')))
    proposal, additions = saved['proposal'], saved['additions']
    if not isinstance(additions, list) or (additions and
            [c['id'] for c in registry[-len(additions):]] != additions):
        raise ValueError('invalid round additions')
    before = registry[:-len(additions)] if additions else registry
    expected = {c['id'] for c in before}
    items = proposal['items']
    sha = plan_digest(proposal, sha256_text(dumps(before)), pins, state['scope'])
    if ((saved['proposal_sha'], state['plan_sha']) != (sha, sha) or counter(saved['revision']) != revision
            or saved['registry_sha'] != state['registry_sha'] or saved['items'] != decisions
            or not isinstance(items, list) or len(items) != len(expected)
            or {item['id'] for item in items} != expected or set(decisions) != expected
            or any(item['disposition'] != decisions[item['id']]['driver']
                   or item.get('closure') != decisions[item['id']].get('driver_closure')
                   for item in items)):
        raise ValueError('round disagrees with archive')
    return saved


def final_tags(run, state, registry, decisions):
    try:
        saved = verified_round(run, state, registry, decisions, source_pins(state))
        return {item['id']: (item.get('thread') or {}).get('tag') for item in saved['proposal']['items']}
    except UNREADABLE:
        return None


def decision_rows(state):
    last = state.get('last', {})
    if last is None:
        return {}
    if isinstance(last, dict) and isinstance(last.get('items'), dict):
        return last['items']
    return None


def finding_outcome(rows, identifier, tags, state):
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
    if tags is not None and identifier in tags and row.get('status') == 'agreed' \
            and row['driver'] == row['counterpart']:
        if row['driver'] == 'withdraw':
            if not since(state, 'structured') and 'closure' not in row and 'driver_closure' not in row:
                return 'withdrawn'
            closure = row.get('closure')
            if closure != row.get('driver_closure') or closure not in closures_for(state):
                return 'unknown'
            return 'non-blocking' if closure == 'non-blocking' else 'withdrawn'
        tag = tags[identifier]
        if tag in TAGS:
            return tag
    return 'unknown'


def findings(run, state):
    try:
        registry = archive_registry(run, state)
    except UNREADABLE:
        return None
    rows = decision_rows(state)
    tags = final_tags(run, state, registry, rows)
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
        outcome = finding_outcome(rows, c['id'], tags, state)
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


def verify_blob(path, expected):
    """Hash a pinned file without buffering more than one chunk or exceeding LIMIT."""
    digest, left = hashlib.sha256(), LIMIT
    with path.open('rb') as source:
        while chunk := source.read(min(64 * 1024, left + 1)):
            left -= len(chunk)
            if left < 0:
                raise ValueError('archive artifact exceeds size limit')
            digest.update(chunk)
    if digest.hexdigest() != expected:
        raise ValueError('archive hash mismatch')


def _valid_repo_path(path):
    return isinstance(path, str) and bool(path) and '\0' not in path and os.path.isabs(path)


def _repo_path_state(path):
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return 'missing', None
    except (OSError, ValueError):
        return 'incompatible', None
    if not stat.S_ISDIR(info.st_mode):
        return 'incompatible', None
    return 'dir', info


def repo_relation(first, second):
    """Classify two recorded repository paths as 'same', 'unavailable', or 'incompatible'."""
    if not _valid_repo_path(first) or not _valid_repo_path(second):
        return 'incompatible'
    if first == second:
        return 'same'
    state_a, info_a = _repo_path_state(first)
    state_b, info_b = _repo_path_state(second)
    if state_a == 'incompatible' or state_b == 'incompatible':
        return 'incompatible'
    if state_a == 'dir' and state_b == 'dir':
        return 'same' if os.path.samestat(info_a, info_b) else 'incompatible'
    try:
        if platform_policy.same_location(first, second):
            return 'same'
    except (OSError, RuntimeError, ValueError):
        return 'incompatible'
    return 'unavailable'


def same_repo(first, second):
    """Compare recorded repository paths by exact match or filesystem location."""
    return repo_relation(first, second) == 'same'


def make_repo_key():
    """Per-call canonicalizer returning the first recorded string for the same repository."""
    seen = []

    def key(repo):
        if not _valid_repo_path(repo):
            return None
        for existing in seen:
            if same_repo(repo, existing):
                return existing
        seen.append(repo)
        return repo

    return key


def child_parent_digest(run, state):
    pins = state['artifacts']
    bundle = matched_json(run, PINNED['bundle'], pins['bundle'])
    name = 'sources/parent-snapshot.json'
    snapshot = matched_json(run, name, pins[name])
    digest = entry(json.dumps(snapshot, sort_keys=True))
    parent_repo = snapshot['state'].get('repo')
    if (digest != bundle['parent']['digest'] or not completed_archive(snapshot['state'])
            or repo_relation(parent_repo, state['repo']) == 'incompatible'):
        raise ValueError('invalid parent snapshot')
    return digest, parent_repo


def selected_parent_digest(run, state, wanted):
    registry = archive_registry(run, state)
    decisions, pins = decision_rows(state), source_pins(state)
    saved = verified_round(run, state, registry, decisions, pins)
    proposal = json.loads(read(local_file(run, f'proposal.r{state["revision"]}.json')))
    if (saved['proposal'] != proposal or saved['sources'] != pins or saved['scope'] != state['scope']
            or (state['status'] == 'agreed' and
                (saved['additions'] or any(row['status'] != 'agreed' for row in decisions.values())))):
        raise ValueError('parent final round disagrees with archive')
    blobs = {pin_path(k): digest for k, digest in pins.items() if digest}
    snapshot = {'state': state, 'registry': registry, 'proposal': proposal, 'round': saved, 'files': blobs}
    digest = entry(json.dumps(snapshot, sort_keys=True))
    if digest not in wanted:
        return None
    for name, sha in blobs.items():
        verify_blob(local_file(run, name), sha)
    return digest


def snapshot_identity(run, state, identify, *args):
    """Relocation is optional evidence; a bad pin or busy archive leaves a fragment."""
    try:
        local_file(run, 'lock')
        with locked(run, create=False):
            current = json.loads(read(local_file(run, 'state.json')))
            if current == state:
                return identify(run, current, *args)
    except UNREADABLE:
        return None
    return None


def relocated_parents(states, parents, attempt_only, repo_key):
    requested, direct_fallback, relocated_children, child_snapshots = defaultdict(set), {}, {}, {}
    for child, parent in parents.items():
        if not isinstance(parent, Path):
            continue
        state = states[child]
        if parent in states:
            if repo_relation(state['repo'], states[parent]['repo']) != 'unavailable':
                continue
            if (parent in attempt_only or not candidate_mode(states[parent])
                    or not completed_archive(states[parent])):
                continue
            snap = snapshot_identity(child, state, child_parent_digest)
            if snap:
                digest, parent_repo = snap
                snap_key = repo_key(parent_repo)
                if snap_key is not None:
                    child_snapshots[child] = snap
                    direct_fallback[child] = (parent, snap_key, digest)
                    requested[snap_key].add(digest)
            continue
        snap = snapshot_identity(child, state, child_parent_digest)
        if snap:
            digest, parent_repo = snap
            snap_key = repo_key(parent_repo)
            if snap_key is not None:
                child_snapshots[child] = snap
                relocated_children[child] = (snap_key, digest)
                requested[snap_key].add(digest)
    verified_parents, matches = {}, defaultdict(list)
    for run, state in states.items():
        if run in attempt_only or not candidate_mode(state) or not completed_archive(state):
            continue
        key = repo_key(state['repo'])
        wanted = requested.get(key) if key is not None else None
        if wanted:
            digest = snapshot_identity(run, state, selected_parent_digest, wanted)
            if digest:
                verified_parents[run] = (key, digest)
                matches[key, digest].append(run)
    links = {}
    for child, (parent, snap_key, digest) in direct_fallback.items():
        if parent != child and verified_parents.get(parent) == (snap_key, digest):
            links[child] = parent
    for child, (snap_key, digest) in relocated_children.items():
        candidates = [
            p for p in matches[snap_key, digest]
            if p != child and repo_relation(states[child]['repo'], states[p]['repo']) != 'incompatible'
        ]
        if len(candidates) == 1:
            links[child] = candidates[0]
    return links, child_snapshots


def chain_key(path, states, attempt_only, parents, relocated, repo_key, child_snapshots=None):
    """Follow recorded parents inside the cohort. Missing ancestors leave fragments."""
    seen = set()
    cursor = path
    while cursor not in seen:
        seen.add(cursor)
        state = states[cursor]
        parent = parents[cursor]
        if parent is False:
            break
        if parent is None:
            return ('rooted', cursor)
        key = repo_key(state['repo'])
        if key is None:
            break
        if cursor in relocated:
            parent = relocated[cursor]
            if not candidate_mode(states[parent]):
                break
            if parent in attempt_only:
                return ('fragment', parent, repo_key(states[parent]['repo']) or key)
            cursor = parent
            continue
        if parent not in states:
            snap = (child_snapshots or {}).get(cursor)
            if snap is not None:
                digest, snap_repo = snap
                snap_key = repo_key(snap_repo)
                if snap_key is not None:
                    return ('fragment', parent, snap_key, digest)
            return ('fragment', parent, key)
        if repo_key(states[parent]['repo']) != key or not candidate_mode(states[parent]):
            break
        if parent in attempt_only:
            return ('fragment', parent, key)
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
    parents = {run: previous(state) for run, state in states.items()
               if run not in attempt_only and candidate_mode(state)}
    repo_key = make_repo_key()
    relocated, child_snapshots = relocated_parents(states, parents, attempt_only, repo_key)
    grouped = defaultdict(list)
    for run in sorted(parents):
        grouped[chain_key(run, states, attempt_only, parents, relocated, repo_key, child_snapshots)].append(details[run])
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
