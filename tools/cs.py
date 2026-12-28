"""Read-only mobile shortcuts for the consensus archive."""
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import dashboard  # noqa: E402
from consensus_core import config, engine, readiness, replay, storage  # noqa: E402
from consensus_core.errors import Failed  # noqa: E402

HELP = """cs [1-50]     Recent runs (default 10)
cs show ID    Saved outcome
cs time ID    Provider timing
cs chat ID    Saved transcript
cs chain ID   Completed review or respond chain
cs prompts    Reusable prompts

Use the eight-character ID shown by cs.
Show, chat and chain can reveal private details."""
FILES = {'show': 'outcome.md', 'chat': 'transcript.md'}
VIEWS = {'time': '--timing', 'chain': '--chain'}


def prompts():
    guide = (ROOT / 'docs/mobile.md').read_text(encoding='utf-8')
    rows = re.findall(r'^\| `([a-z]+)` \| (Consensus .+?) \|$', guide, re.MULTILINE)
    if not rows:
        raise Failed('no prompt templates found in docs/mobile.md')
    for key, text in rows:
        print(f'{key}  {text}')


def document(action, run):
    state = storage.load(run)
    if state.get('mode') not in tuple(config.GUIDANCE) or state.get('format') != readiness.expected_format(state):
        raise Failed('unsupported archive format')
    path = run / FILES[action]
    if path.is_symlink() or not path.is_file():
        raise Failed(f'{path.name} unavailable for this run')
    text = replay.read(path)
    # Archived model output is untrusted terminal text.
    sys.stdout.write(''.join(c if c.isprintable() or c in '\n\t' else ascii(c)[1:-1] for c in text))


def main(args):
    if not args:
        return dashboard.snapshot(config.STATE_ROOT, 10)
    if len(args) == 1:
        if args[0] in ('-h', '--help'):
            print(HELP)
            return 0
        if args[0] == 'prompts':
            prompts()
            return 0
        if re.fullmatch(r'[1-9]|[1-4][0-9]|50', args[0]):
            return dashboard.snapshot(config.STATE_ROOT, int(args[0]))
    if len(args) == 2 and re.fullmatch(r'[a-z0-9_]{8}', args[1]):
        action, identifier = args
        if action in VIEWS:
            return engine.main(['status', identifier, VIEWS[action]])
        if action in FILES:
            document(action, Path(storage.resolve_run(identifier, config.STATE_ROOT)))
            return 0
    print(HELP, file=sys.stderr)
    return 2


if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv[1:]))
    except BrokenPipeError:
        sys.exit(1)
    except (Failed, OSError, ValueError, RecursionError) as error:
        sys.exit(f'cs: {error}')
