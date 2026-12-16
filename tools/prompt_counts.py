"""Opt-in local Grok prompt-history counts; never prints histories or filenames."""
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
import argparse
import hashlib
import json
import os
import re
import stat
import sys

LIMIT = 16 * 1024 * 1024
CONSENSUS_MARKER = 'You are taking part in an active consensus run. Do not use the consensus skill'
PLAN = re.compile(r'\bplan(?:s|ning)?\b', re.I)
NONBLOCKER = re.compile(r'\bnon[- ]?block(?:ing|ers?)\b', re.I)


def timestamp(value):
    if type(value) in (float, int):
        return datetime.fromtimestamp(value / 1000 if abs(value) >= 100_000_000_000 else value, timezone.utc)
    if isinstance(value, str):
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            return stamp
    raise ValueError('timestamp needs a timezone')


def in_agent_host(path):
    return any(part.casefold() == 'agent-host' for part in path.parts)


def read_history(name, seen_paths, seen_files):
    """Return one bounded snapshot, or None for a previously read source."""
    name = Path(name)
    if name.name != 'prompt_history.jsonl' or in_agent_host(name.absolute()):
        raise ValueError('not a prompt history')
    source = name.resolve(strict=True)
    if source.name != 'prompt_history.jsonl' or in_agent_host(source) or not source.is_file():
        raise ValueError('not a prompt history')
    if source in seen_paths:
        return None
    with source.open('rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('not a regular prompt history')
        identity = (info.st_dev, info.st_ino)
        if identity in seen_files:
            seen_paths.add(source)
            return None
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError('history too large')
    seen_paths.add(source)
    seen_files.add(identity)
    return raw


def prompt_text(row):
    if isinstance(row, str) and row.strip():
        return row  # Untimed legacy history.
    if isinstance(row, dict):
        values = [row[key] for key in ('text', 'prompt', 'content', 'input') if key in row]
        if values and isinstance(values[0], str) and values[0].strip() and all(v == values[0] for v in values):
            return values[0]
    raise ValueError('unrecognized prompt row')


def count_histories(histories, *, since=None, until=None):
    coverage = Counter(inputs=len(histories))
    counts = dict.fromkeys(('shell', 'non_shell', 'consensus_marker', 'explicit_headless',
                           'ambiguous_non_shell', 'ambiguous_plan_and_nonblocker'), 0)
    seen_paths, seen_files, seen_digests = set(), set(), set()
    for history in histories:
        try:
            raw = read_history(history, seen_paths, seen_files)
        except (OSError, ValueError, RuntimeError):
            coverage['unreadable_inputs'] += 1
            continue
        if raw is None:
            coverage['duplicate_inputs'] += 1
            continue
        digest = hashlib.sha256(raw).digest()
        if digest in seen_digests:
            coverage['duplicate_inputs'] += 1
            continue
        seen_digests.add(digest)
        coverage['readable_sources'] += 1
        for line in raw.splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                text = prompt_text(row)
            except (ValueError, RecursionError):
                coverage['unknown_rows'] += 1
                continue
            metadata = row if isinstance(row, dict) else {}
            try:
                stamp = timestamp(metadata.get('timestamp'))
            except (OSError, OverflowError, ValueError):
                coverage['unknown_timestamp_rows'] += 1
                if since is not None or until is not None:
                    continue
            else:
                if (since is not None and stamp < since) or (until is not None and stamp >= until):
                    coverage['outside_window_rows'] += 1
                    continue
            coverage['counted_rows'] += 1
            if (metadata.get('type') == 'shell' or metadata.get('mode') == 'shell'
                    or metadata.get('is_shell') is True or text.lstrip().startswith('!')):
                counts['shell'] += 1
                continue
            counts['non_shell'] += 1
            if CONSENSUS_MARKER in text:
                counts['consensus_marker'] += 1
            elif metadata.get('headless') is True or metadata.get('mode') == 'headless':
                counts['explicit_headless'] += 1
            else:
                counts['ambiguous_non_shell'] += 1
                if PLAN.search(text) and NONBLOCKER.search(text):
                    counts['ambiguous_plan_and_nonblocker'] += 1
    return {'coverage': dict(coverage), 'counts': counts,
            'basis': 'history rows, not verified human prompts or provider calls'}


class HistoryParser(argparse.ArgumentParser):
    def error(self, _message):
        # argparse's diagnostics can quote the caller's raw arguments.
        self.usage_error('invalid arguments; repeat --history FILE for each input')

    def usage_error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, f'{self.prog}: error: {message}\n')


def main(argv=None):
    parser = HistoryParser(prog='prompt_counts.py', description=__doc__)
    parser.add_argument('--history', required=True, action='append', metavar='FILE',
                        help='explicit personal prompt_history.jsonl; repeat for additional sources')
    parser.add_argument('--since', metavar='ISO8601', help='inclusive start with UTC offset')
    parser.add_argument('--until', metavar='ISO8601', help='exclusive end with UTC offset')
    args = parser.parse_args(argv)
    try:
        since, until = (timestamp(v) if v is not None else None for v in (args.since, args.until))
        if since is not None and until is not None and since >= until:
            raise ValueError('empty window')
    except ValueError:
        parser.usage_error('use timezone-qualified ISO 8601 bounds with since < until')
    result = count_histories(args.history, since=since, until=until)
    print(json.dumps(result, indent=1))
    return 0 if result['coverage'].get('readable_sources') else 1


if __name__ == '__main__':
    sys.exit(main())
