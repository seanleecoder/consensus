"""Read-only ancillary diagnostics. No path becomes writable through this module."""
from pathlib import Path
import json


def last_record(path, predicate):
    """The newest JSON object in the file's last 64 KiB that satisfies predicate, else None."""
    try:
        with Path(path).open('rb') as source:
            source.seek(0, 2)
            source.seek(max(0, source.tell() - 65536))
            lines = source.read().splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and predicate(row):
            return row
    return None


def latest_failure(run):
    row = last_record(Path(run) / 'failures.jsonl',
                      lambda r: r.get('event') in ('command-failure', 'phase-failure'))
    return row and str(row.get('exception', 'failure')) + ': ' + str(row.get('message', ''))


def latest_phase(run):
    row = last_record(Path(run) / 'metrics.jsonl', lambda r: isinstance(r.get('phase'), str))
    return row and row['phase']


def summaries(root, limit=20):
    if not Path(root).exists():
        return []
    result = []
    for path in sorted(Path(root).iterdir(), reverse=True):
        if path.is_symlink() or not path.is_dir():
            continue
        try:
            state = json.loads((path / 'state.json').read_text())
            row = {k: state.get(k) for k in ('mode', 'status', 'title', 'with', 'rounds')}
            row.update(run=str(path), last_failure=latest_failure(path),
                       last_phase=latest_phase(path),
                       phases={k: v.get('phase') for k, v in state.get('sides', {}).items()})
        except (OSError, ValueError, AttributeError):
            row = {'run': str(path), 'status': 'unreadable', 'last_phase': latest_phase(path),
                   'last_failure': latest_failure(path) or 'invalid state; inspect manually'}
        result.append(row)
        if len(result) >= limit:
            break
    return result
