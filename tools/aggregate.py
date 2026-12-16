"""Read-only per-candidate outcomes and assessment time across retained runs (no provider calls)."""
from pathlib import Path
import argparse
import json
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from consensus_core import aggregate  # noqa: E402


class BaselineParser(argparse.ArgumentParser):
    def error(self, _message):
        self.usage_error('invalid arguments; repeat --run DIR for each input')

    def usage_error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, f'{self.prog}: error: {message}\n')


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    options = argv[:argv.index('--')] if '--' in argv else argv
    if '--baseline' not in options and options not in (['-h'], ['--help']):
        return aggregate.main(argv)

    parser = BaselineParser(prog='aggregate.py', description=__doc__, allow_abbrev=False)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--run', action='append', help='a run directory; repeatable')
    group.add_argument('--root', help='every directory directly under this one is a run')
    parser.add_argument('--baseline', action='store_true',
                        help='counts-only cohort and chain measurements; requires explicit --run inputs')
    args = parser.parse_args(argv)
    if not args.run:
        parser.usage_error('--baseline needs explicit --run inputs; repeat --run DIR for each input')
    if len(args.run) > aggregate.MAX_RUNS:
        parser.usage_error(f'--baseline accepts at most {aggregate.MAX_RUNS} runs')
    from tools.baseline import archive_baseline
    result = archive_baseline(args.run)
    print(json.dumps(result, indent=1))
    return 0 if result['coverage']['readable_runs'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
