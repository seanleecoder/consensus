"""Read-only aggregation of retained review/respond runs: one outcome row per
candidate, and assessment time against candidate count. Never calls providers,
never writes. A run that cannot be read is refused by name, never skipped."""
from pathlib import Path
import argparse
import json
import sys

from .errors import Failed
from .protocol import candidate_mode, last_items
from .readiness import completed_archive
from .replay import inspect

MAX_RUNS = 1000
# Provider phases that make up the time to settle candidates, and discovery.
TIMED_PHASES = {'assess': 'assess', 'review': 'judging', 'native-review': 'native_review',
                'inventory': 'inventory'}


def candidate_rows(name, state, registry):
    if state['last'] is not None and (not isinstance(state['last'], dict) or 'items' not in state['last']):
        raise ValueError('malformed outcome: last must be an object with items')
    last = last_items(state)
    required = {'driver', 'counterpart', 'status'}
    if not isinstance(last, dict) or any(not isinstance(row, dict) or not required.issubset(row)
                                         for row in last.values()):
        raise ValueError('malformed outcome: items must map IDs to objects with driver, counterpart and status')
    rows = []
    for c in registry:
        row = last.get(c['id'], {})  # Validated above: a present row always has the required keys.
        rows.append({'run': name, 'mode': state['mode'], 'run_status': state['status'],
                     'id': c['id'], 'origin': c.get('origin'), 'path': c.get('path'), 'line': c.get('line'),
                     'driver': row.get('driver'), 'counterpart': row.get('counterpart'),
                     'status': row.get('status', 'not answered'), 'closure': row.get('closure'),
                     'driver_closure': row.get('driver_closure'), 'duplicate_of': row.get('duplicate_of'),
                     'recurrence_of': row.get('recurrence_of'), 'check': row.get('check'),
                     'changed_round': row.get('changed')})
    return rows


def timing_row(name, state, report):
    phases = report['phases'] or {}
    # Chain position is None for records from before chain budgets (formats 5-8).
    row = {'run': name, 'mode': state['mode'], 'candidates': report['candidates'],
           'chain_depth': state.get('chain_depth'), 'discovery_runs': state.get('discovery_runs')}
    # Engine guards establish disabled phases independently of telemetry.
    inapplicable = {'assess'} if state['mode'] == 'review' else set()
    if state['mode'] == 'respond' and state.get('discover') is False:
        inapplicable.update(('native-review', 'inventory'))
    seconds = []
    for phase, key in TIMED_PHASES.items():
        info = phases.get(phase)
        absent = 0 if phase in inapplicable else None
        row[key + '_calls'] = info['model_calls'] if info else absent
        row[key + '_seconds'] = info['phase_elapsed_seconds'] if info else absent
        if phase not in inapplicable:
            seconds.append(row[key + '_seconds'])
    # Unknown is never zero: no telemetry, unusable telemetry, or a phase whose
    # start/end records do not pair up each leave a None in the row.
    row['telemetry'] = ('unknown' if all(s is None for s in seconds)
                        else 'complete' if all(s is not None for s in seconds) else 'partial')
    row['limitations'] = report['measurement_limitations']
    return row


def runs_under(root):
    root = Path(root)
    children = sorted(p for p in root.iterdir() if p.is_dir())
    if not children:
        raise ValueError(f'no run directories under {root}')
    return children


def aggregate(runs):
    if len(runs) > MAX_RUNS:
        raise ValueError(f'more than {MAX_RUNS} runs')
    result = {'runs_read': 0, 'runs_refused': [], 'runs_excluded': [], 'candidates': [], 'timing': [],
              'quality': 'not inferred from historical agreement'}
    for run in runs:
        name = str(run)  # Fallback when absolute identification itself fails (e.g. a deleted cwd).
        try:
            name = str(Path(run).absolute())
            report, state, registry = inspect(run)
            if not candidate_mode(state):
                result['runs_excluded'].append({'run': name, 'mode': state['mode']})
                continue
            if not completed_archive(state):
                raise ValueError(f'not a completed run (status {state["status"]}, format {state.get("format")})')
            rows = candidate_rows(name, state, registry)
        except (OSError, ValueError, KeyError, TypeError, Failed) as error:
            result['runs_refused'].append({'run': name, 'reason': str(error) or type(error).__name__})
            continue
        result['runs_read'] += 1
        result['candidates'] += rows
        result['timing'].append(timing_row(name, state, report))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--run', action='append', help='a run directory; repeatable')
    group.add_argument('--root', type=Path, help='every directory directly under this one is a run')
    parser.add_argument('--baseline', action='store_true',
                        help='counts-only cohort and chain measurements; requires explicit --run inputs')
    args = parser.parse_args(argv)
    if args.baseline:
        if not args.run:
            parser.error('--baseline needs explicit --run inputs')
        if len(args.run) > MAX_RUNS:
            parser.error(f'--baseline accepts at most {MAX_RUNS} runs')
        from .baseline import archive_baseline
        result = archive_baseline(args.run)
        print(json.dumps(result, indent=1))
        return 0 if result['coverage']['readable_runs'] else 1
    try:
        result = aggregate(args.run or runs_under(args.root))
    except (OSError, ValueError) as error:
        print('aggregate failed: ' + str(error), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=1))
    print(f'aggregate: read {result["runs_read"]}, refused {len(result["runs_refused"])}, '
          f'excluded {len(result["runs_excluded"])} run(s)', file=sys.stderr)
    # Refusals are listed, not fatal: a retained archive always holds open runs.
    # Nothing read at all is a failure, never an empty success.
    return 0 if result['runs_read'] else 1
