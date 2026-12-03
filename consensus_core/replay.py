"""Bounded offline measurement of retained runs; never calls providers or saves state."""
from pathlib import Path
import argparse
import json
import os
import statistics
import sys
import time

from .capture import execution_history, has_execution
from .config import static_respond
from .errors import Failed
from .protocol import agreed, candidate_mode, check_review_answer, checks_required, judge, plan_ids, validate
from .readiness import readable
from .registry import candidates, proposal_check
from .storage import locked

LIMIT = 16 * 1024 * 1024


def read(path):
    with Path(path).open('rb') as source:
        data = source.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError(f'replay input exceeds {LIMIT} bytes: {path}')
    return data.decode('utf-8')


def summarize(records):
    calls = [r for r in records if r.get('event') == 'provider-call']
    completed = {r.get('invocation_id') for r in calls if r.get('invocation_id')}
    # Cancellation/SIGKILL can leave only a start checkpoint. Count that CLI
    # invocation, with unknown duration/output/usage, rather than inventing zero.
    calls += [{**r, 'elapsed_seconds': None, 'output_bytes': None, 'usage': {}}
              for r in records if r.get('event') == 'provider-call-start'
              and r.get('invocation_id') not in completed]
    phases = {}
    for row in calls:
        phases.setdefault(row['phase'], []).append(row)
    result = {}
    for phase, rows in phases.items():
        elapsed = [r['elapsed_seconds'] for r in rows if r['elapsed_seconds'] is not None]
        output = [r['output_bytes'] for r in rows if r['output_bytes'] is not None]
        answers = [r['final_answer_bytes'] for r in records
                   if r.get('event') == 'phase-output' and r.get('phase') == phase]
        phase_ends = [r['elapsed_seconds'] for r in records
                      if r.get('event') == 'phase-end' and r.get('phase') == phase]
        phase_starts = sum(r.get('event') == 'phase-start' and r.get('phase') == phase for r in records)
        result[phase] = {'model_calls': len(rows),
                         'model_calls_basis': 'observed CLI invocations, not confirmed network requests',
                         'elapsed_seconds': sum(elapsed) if len(elapsed) == len(rows) else None,
                         'observed_elapsed_seconds': sum(elapsed) if elapsed else None,
                         'elapsed_variance': statistics.pvariance(elapsed) if elapsed else None,
                         'prompt_bytes': sum(r['prompt_bytes'] for r in rows),
                         'output_bytes': sum(output) if len(output) == len(rows) else None,
                         'final_answer_bytes': sum(answers) if len(answers) == len(rows) else None,
                         'phase_elapsed_seconds': sum(phase_ends)
                         if phase_ends and len(phase_ends) == phase_starts else None,
                         'retry_causes': [r['retry_cause'] for r in rows if r.get('retry_cause')],
                         'usage': {}}
        # Counts say which observations were available. Never present a partial
        # sum as a complete total, and never add session-cumulative costs.
        for key in ('uncached_input_tokens', 'cache_write_tokens', 'cache_read_tokens', 'output_tokens'):
            values = [r.get('usage', {}).get(key) for r in rows]
            known = [v for v in values if v is not None]
            result[phase]['usage'][key] = {'observed_sum': sum(known) if known else None,
                                          'known_calls': len(known), 'total_calls': len(rows)}
        result[phase]['session_cumulative_cost_usd'] = [
            r.get('usage', {}).get('session_cumulative_cost_usd') for r in rows]
    return result


def run_report(run):
    return inspect(run)[0]


def inspect(run):
    """(report, state, registry), all read under one read-only lock hold, so a
    caller never pairs a validated report with a registry read later."""
    # Check contention before reading files that a healthy writer replaces in
    # stages. Existing locks are opened read-only; replay creates no artifacts.
    run = Path(run)
    with locked(run, create=False):
        state = json.loads(read(run / 'state.json'))
        if not isinstance(state, dict):
            raise ValueError('run state is not an object')
        if not readable(state):
            raise ValueError('unsupported run format')
        total, count = 0, 0
        for directory, dirs, files in os.walk(run):
            if Path(directory) == run and static_respond(state) and 'evidence' in dirs:
                # The optional historical views are not inputs to replay.
                dirs.remove('evidence')
            count += len(dirs) + len(files)
            if count > 5000:
                raise ValueError('replay run exceeds 5000 entries')
            for name in files:
                path = Path(directory) / name
                if path.is_file():
                    size = path.stat().st_size
                    total += size
                    if size > LIMIT or total > 8 * LIMIT:
                        raise ValueError('replay run exceeds per-file or total byte budget')
        started = time.monotonic()
        # Validates all pinned ledgers, including scope/session/source IDs, once.
        history = execution_history(run, state) if state.get('verify') else []
        registry = candidates(run, state, history_checked=True) if candidate_mode(state) else []
        limitations = []
        phases, runtime = None, None
        if (run / 'metrics.jsonl').exists():
            try:
                records = [json.loads(line) for line in read(run / 'metrics.jsonl').splitlines()]
                phases = summarize(records)
            except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
                limitations.append('optional telemetry unusable; metrics unknown: ' + str(error))
        if (run / 'runtime.json').exists():
            try:
                runtime = json.loads(read(run / 'runtime.json'))
                if not isinstance(runtime, dict):
                    raise ValueError('runtime metadata is not an object')
            except (OSError, ValueError) as error:
                runtime = None
                limitations.append('optional runtime metadata unusable: ' + str(error))
        return ({'run': str(run), 'mode': state['mode'], 'driver': state['driver'],
                'counterpart': state['with'], 'status': state['status'], 'candidates': len(registry),
                'ledgers': len(history), 'replay_seconds': time.monotonic() - started,
                'runtime': runtime, 'measurement_limitations': limitations,
                'telemetry_available': (run / 'metrics.jsonl').exists(),
                'phases': phases,
                'quality': 'not inferred from historical agreement',
                'command_seconds': None}, state, registry)


def corpus_report(path):
    corpus = json.loads(read(path))
    if not isinstance(corpus, list) or not corpus or len(corpus) > 1000:
        raise ValueError('corpus must contain 1..1000 cases')
    rows = []
    for case in corpus:
        started = time.monotonic()
        try:
            if case['state']['mode'] in ('plan', 'debug'):
                validate(case['answer'], case['state']['revision'], plan_ids(case['plan']), case['state']['with'])
                accepted = agreed(case['answer'])
            else:
                # Corpus locations are synthetic paths relative to its directory;
                # these validators normalize anchors without reading target code.
                findings_history = case.get('findings_history', []) if case['state']['mode'] == 'respond' else []
                problems = proposal_check(case['proposal'], case['ids'], str(Path(path).resolve().parent),
                                          case['state'], case['registry'], findings_history,
                                          responses=case.get('responses'))
                if problems:
                    raise Failed('; '.join(problems))
                check_review_answer(case['answer'], case['state'], case['ids'], case['registry'], findings_history)
                observed = has_execution(case.get('history', []))
                judged = judge(case['proposal'], case['answer'], checks_required(case['state']), observed)
                # Valid additions keep a live round open; malformed additions
                # invalidate it. Either way, a nonempty list cannot be accepted.
                accepted = not case['answer']['additions'] and all(r['status'] == 'agreed' for r in judged.values())
        except Failed:
            accepted = False
        if accepted != case['accepted']:
            raise ValueError('acceptance mismatch: ' + case['name'])
        rows.append({'name': case['name'], 'accepted': accepted,
                     'elapsed_seconds': time.monotonic() - started})
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--run', action='append', help='repeat for matched runs on pinned source/runtime')
    group.add_argument('--corpus', type=Path)
    args = parser.parse_args(argv)
    try:
        result = [run_report(run) for run in args.run] if args.run else corpus_report(args.corpus)
        print(json.dumps(result, indent=2))
        return 0
    except (OSError, ValueError, KeyError, TypeError, Failed) as error:
        print('replay failed: ' + str(error), file=sys.stderr)
        return 1
