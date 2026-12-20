"""Read-only, message-free diagnostics from optional provider telemetry."""
from collections import defaultdict
import json
import math
import re

from .config import PROMPTED_PROVIDERS, PROVIDERS, SIDES
from .metrics import LAST_EVENTS, number
from .replay import LIMIT

TIMEOUT = re.compile(
    r'(?P<launcher>[^\r\n]+) timed out after '
    r'(?P<seconds>[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)s \(CONSENSUS_TIMEOUT\)')
EXIT_ERROR = re.compile(r'exit -?[1-9][0-9]*')
PHASES = ('ask', 'review', 'native-review', 'inventory', 'assess')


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


def attempts(path, limit):
    """Pair start/end checkpoints, preserving launch order and unfinished attempts."""
    if path.is_symlink() or not path.is_file():
        raise ValueError('not a regular metrics file')
    with path.open('rb') as source:
        raw = source.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('metrics file too large')
    starts, ends, ordered, outcomes = {}, {}, {}, {}
    conflicts = set()
    malformed = 0
    for line in raw.removesuffix(b'\n').split(b'\n') if raw else ():
        try:
            row = json.loads(line.decode('utf-8'))
            event = row['event']
            if not isinstance(event, str):
                raise ValueError('invalid event')
            phase_id = row.get('call_id')
            if event in ('phase-output', 'phase-end') and isinstance(phase_id, str) and phase_id:
                if event == 'phase-output' and type(row.get('final_answer_bytes')) is int and row['final_answer_bytes'] > 0:
                    outcomes[phase_id] = 'answer'
                elif row.get('account_exhausted') is True:
                    outcomes[phase_id] = 'quota'
            if event not in ('provider-call-start', 'provider-call'):
                continue
            start = event == 'provider-call-start'
            key = row.get('invocation_id')
            if key is None and not start:
                key = len(ordered)  # Legacy rows have no start checkpoint.
            elif not isinstance(key, str) or not key:
                raise ValueError('invalid invocation identifier')
            target = starts if start else ends
            if key in target and row != target[key]:
                conflicts.add(key)
                malformed += 1
                continue
            target[key] = row
            ordered.setdefault(key, None)
        except (ValueError, KeyError, TypeError, RecursionError):
            malformed += 1
    # Only the last invocation can return the phase's answer or account error.
    results = []
    for key in reversed(ordered):
        row = ends[key] if key in ends else starts[key]
        phase_id = row.get('call_id')
        outcome = outcomes.pop(phase_id, None) if isinstance(phase_id, str) else None
        if key in conflicts:
            row = {'event': row['event']}
            outcome = None
        results.append((row, outcome))
    return results[::-1], malformed, len(starts.keys() - ends.keys())


def duration(row):
    elapsed = row.get('elapsed_seconds')
    try:
        return elapsed if row['event'] == 'provider-call' and number(elapsed) else None
    except OverflowError:
        return None


def label(value, allowed):
    return value if value in allowed else 'unknown'


def cause(row, outcome, last):
    if row['event'] == 'provider-call-start':
        return 'unfinished'
    timed_out = bool(timeout_observation(row))
    quota = outcome == 'quota' and row.get('provider') == 'antigravity'
    if timed_out and quota:
        return 'account quota exhausted (timeout)'
    if timed_out:
        return 'timeout'
    if quota:
        return 'account quota exhausted'
    if last in ('error', 'turn.failed', 'result.error'):
        return 'provider error'
    error = row.get('error')
    if isinstance(error, str) and EXIT_ERROR.fullmatch(error):
        return 'nonzero exit'
    if error == 'process error':
        return 'process error'
    if 'error' in row and error is None:
        return 'answer returned' if outcome == 'answer' else 'exit 0, answer unknown'
    return 'unknown'


def seconds(value):
    return f'{value:.1f}s' if value is not None else 'unknown'


def timing_report(run):
    try:
        records, malformed, _ = attempts(run / 'metrics.jsonl', LIMIT)
    except (OSError, ValueError):
        return 'Provider timing unavailable.'
    lines = ['Observed provider calls (CLI time including tools).']
    if malformed:
        lines.append(f'Partial telemetry: {malformed} malformed or conflicting record(s).')
    if not records:
        return '\n'.join([*lines, 'No provider call records. Attempts and durations unknown.'])
    groups = defaultdict(list)
    for row, outcome in records:
        key = (label(row.get('phase'), PHASES), label(row.get('side'), SIDES),
               label(row.get('provider'), PROVIDERS))
        last = label(row.get('last_event'), LAST_EVENTS)
        groups[key].append((cause(row, outcome, last), duration(row), last, bool(timeout_observation(row))))
    for (phase, side, provider), calls in groups.items():
        kind = ' (prompted)' if phase == 'native-review' and provider in PROMPTED_PROVIDERS else ''
        lines.append(f'{phase}{kind} / {side} / {provider}: {len(calls)} attempt(s)')
        for n, (reason, elapsed, last, _) in enumerate(calls, 1):
            lines.append(f'  {n}. {reason}, {seconds(elapsed)}, last event={last}')
        lost = [t for _, t, _, timed_out in calls if timed_out]
        answers = [t for reason, t, _, _ in calls if reason == 'answer returned' and t is not None]
        if lost:
            known = [t for t in lost if t is not None]
            total = sum(known, 0.0) if known else None
            if total is not None and not math.isfinite(total):
                total = None
            partial = ' (partial)' if len(known) < len(lost) else ''
            lines.append(f'  Observed timeout time: {seconds(total)}{partial}. '
                         f'Slowest recorded answer: {seconds(max(answers, default=None))}.')
    return '\n'.join(lines)
