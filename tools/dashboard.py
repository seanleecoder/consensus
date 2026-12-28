"""One private, read-only snapshot of recent consensus runs."""
import argparse
from collections import Counter
import json
import math
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from consensus_core import config, readiness, replay, timing  # noqa: E402

# Match the entire suffix search space of storage.resolve_run, including
# lookalikes outside the displayed window. Only display generated names.
NAME = re.compile(r'\d{8}-\d{4}-.+-([a-z0-9_]{8})')
GENERATED = re.compile(r'[0-9]{8}-[0-9]{4}-[a-z0-9-]{1,40}-[a-z0-9_]{8}')
ATTENTION = ('open', 'in-progress', 'stalled')
STATUSES = (*config.TERMINAL, 'open', 'in-progress', 'failed', 'aborted')


def observed(run):
    try:
        records, malformed = timing.attempts(run / 'metrics.jsonl')
        known = [value for row, _ in records if (value := timing.duration(row)) is not None]
        total = math.fsum(known)
    except (OSError, ValueError, OverflowError, RecursionError):
        return 'unknown'
    if not known:
        return 'unknown'
    suffix = ' partial' if malformed or len(known) < len(records) else ''
    seconds = timing.seconds(total) if total < 1e9 else f'{total:.3g}s'
    return seconds + suffix


def counter(value):
    return str(value) if type(value) is int and 0 <= value <= 999999 else '?'


def card(run, ambiguous):
    stamp = run.name[:13]
    print(f'\n{stamp}  {"ambiguous ID" if ambiguous else run.name[-8:]}')
    path = run / 'state.json'
    try:
        if run.is_symlink() or path.is_symlink() or not path.is_file():
            raise ValueError()
        state = json.loads(replay.read(path))
        if not isinstance(state, dict) or state.get('mode') not in tuple(config.GUIDANCE):
            raise ValueError()
        mode = state['mode']
        if type(state.get('format')) is not int or state['format'] != readiness.expected_format(state):
            print('  Unsupported format')
            return False
    except (OSError, ValueError, RecursionError):
        print('  Unreadable state')
        return False

    status = timing.label(state.get('status'), STATUSES)
    driver = timing.label(state.get('driver'), config.DRIVERS)
    other = timing.label(state.get('with'), config.PROVIDERS)
    rounds = counter(state.get('rounds'))
    maximum = counter(state.get('max_rounds'))
    print(f'{"*" if status in ATTENTION else " "} {mode}  {status} rounds {rounds}/{maximum}')
    print(f'  {driver} -> {other}')
    print(f'  Provider time: {observed(run)}')
    if mode in ('review', 'respond'):
        depth = counter(state.get('chain_depth'))
        discovery = counter(state.get('discovery_runs'))
        print(f'  Chain depth {depth}  discoveries {discovery}')
    return (not ambiguous and 'unknown' not in (status, driver, other)
            and '?' not in (rounds, maximum) and maximum != '0' and driver != other)


def snapshot(root, limit):
    try:
        if root.is_symlink():
            raise ValueError()
        names = [entry.name for entry in root.iterdir()]
    except FileNotFoundError:
        print('Archive missing.')
        return 1
    except (OSError, ValueError):
        print('Archive unavailable.')
        return 1

    counts = Counter(match[1] for name in names if (match := NAME.fullmatch(name)))
    runs = sorted((name for name in names if GENERATED.fullmatch(name)), reverse=True)
    window = runs[:limit]
    print(f'Recent runs: {len(window)} of {len(runs)}')
    skipped = len(names) - len(runs)
    if skipped:
        print(f'Other entries skipped: {skipped}')
    if not names:
        print('Empty archive.')
    incomplete = 0
    for name in window:
        if not card(root / name, counts[name[-8:]] > 1):
            incomplete += 1
    if incomplete:
        print(f'\nIncomplete entries: {incomplete}')
    return int(bool(incomplete))


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally repeats arbitrary input in error messages.
        self.exit(2, 'Usage: dashboard.py [--limit N] (1 to 50)\n')


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--limit', type=int, default=10, help='newest runs to inspect (1 to 50)')
    args = parser.parse_args()
    if not 1 <= args.limit <= 50:
        parser.error('limit must be between 1 and 50')
    return snapshot(config.STATE_ROOT, args.limit)


if __name__ == '__main__':
    raise SystemExit(main())
