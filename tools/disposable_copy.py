#!/usr/bin/env python3
"""Opt-in CLI helper to run a write-requiring command in a private disposable repository copy.

Uses consensus_core.disposable (APFS copy-on-write where available, bounded ordinary
copy otherwise), verifies frozen dirty/staged snapshot fidelity before executing,
prints the JSON copy report to stderr (or stdout when no command is supplied), and
cleans up the disposable copy on exit. Report-only cwd is historical after cleanup.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from consensus_core import disposable, sleep_guard  # noqa: E402
from consensus_core.errors import Failed  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description='Copy the whole repository and run in the corresponding subdirectory. '
                    'Without a command, report the former cwd after deleting the copy.',
        epilog='Uses minimal Git configuration. Finish pending operations first. '
               'Retry after concurrent Git maintenance completes.',
    )
    parser.add_argument('--repo', default='.', help='Starting directory in a Git worktree (default: current directory).')
    parser.add_argument('--base-sha', default=None, help='Optional base SHA bound into scope_digest.')
    parser.add_argument('--expected-scope', default=None, help='Optional expected scope_digest; blocks on mismatch.')
    parser.add_argument('--no-clone', action='store_true', help='Force bounded ordinary copy instead of APFS clonefile.')
    parser.add_argument('--max-bytes', type=int, default=disposable.DEFAULT_MAX_BYTES,
                        help='Maximum ordinary-copy byte budget.')
    parser.add_argument('--max-files', type=int, default=disposable.DEFAULT_MAX_FILES,
                        help='Maximum file count budget.')
    parser.add_argument('--prevent-idle-sleep', action='store_true',
                        help='Opt-in Darwin process-lifetime idle-sleep prevention during the command.')
    parser.add_argument('command', nargs=argparse.REMAINDER,
                        help='Optional command after `--` to run with cwd set to the disposable copy.')
    args = parser.parse_args(argv)

    cmd = list(args.command)
    if cmd and cmd[0] == '--':
        cmd = cmd[1:]

    status = 0
    prevent = args.prevent_idle_sleep or sleep_guard.idle_sleep_requested()
    try:
        with sleep_guard.prevent_idle_sleep(enabled=prevent) as guard:
            with disposable.create_disposable_copy(
                args.repo,
                expected_scope=args.expected_scope,
                base_sha=args.base_sha,
                max_bytes=args.max_bytes,
                max_files=args.max_files,
                allow_clone=not args.no_clone,
            ) as copy:
                report = {**copy.report(), 'idle_sleep_guard': guard.status}
                if cmd:
                    print(json.dumps(report), file=sys.stderr, flush=True)
                    env = disposable.git_env()
                    env['PWD'] = str(copy.cwd)
                    try:
                        status = subprocess.run(cmd, cwd=copy.cwd, env=env).returncode
                    except OSError as error:
                        print(f'disposable_copy: cannot run {cmd[0]}: {error.strerror or error}', file=sys.stderr)
                        status = 127
            if not cmd:
                print(json.dumps({**report, 'cwd_removed': True}, indent=2))
            return status
    except Failed as error:
        print(f'disposable_copy: {error}', file=sys.stderr)
        return status or 1


if __name__ == '__main__':
    raise SystemExit(main())
