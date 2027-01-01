"""Read-only mobile shortcuts for the consensus archive."""
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import dashboard  # noqa: E402
from consensus_core import (  # noqa: E402
    chain_view, config, discovery, engine, readiness, registry, replay, reports, storage,
)
from consensus_core.errors import Failed  # noqa: E402

HELP = """cs [1-50]     Recent runs (default 10)
cs show ID    Saved outcome
cs time ID    Provider timing
cs chat ID    Saved transcript
cs chain ID   Completed review or respond chain
cs next ID    Prompt for the follow-up review
cs prompts    Reusable prompts

Use the eight-character ID shown by cs.
Show, chat, chain and next can reveal private details."""
FILES = {'show': 'outcome.md', 'chat': 'transcript.md'}
VIEWS = {'time': '--timing', 'chain': '--chain'}
NAMES = {'claude': 'Claude', 'codex': 'Codex', 'cursor': 'Cursor'}
REFUSED = {
    'READY': 'no follow-up was due. The checkout was not checked, see cs chain {id}',
    'READY_DIRTY': 'commit and push exactly the reviewed changes. The checkout was not checked, see cs chain {id}',
    'SCOPED': 'no open blockers in the checked scope. The checkout was not checked, see cs chain {id}',
    'UNRESOLVED': 'you decide the open items first, see cs show {id}',
    'CHAIN': 'the chain is at its limit and you decide, see cs show {id}',
}


def prompts():
    guide = (ROOT / 'docs/mobile.md').read_text(encoding='utf-8')
    section = re.search(r'^## Save the prompts you repeat\n(.*?)(?=^## |\Z)', guide, re.MULTILINE | re.DOTALL)
    rows = re.findall(r'^\| `([a-z]+)` \| ([^|\n]+?) \|$', section[1], re.MULTILINE) if section else []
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


def next_pair(driver, other):
    """(driver, counterpart) for the follow-up, as reports.next_action recommends. Never an
    Antigravity counterpart, which can run respond only on macOS."""
    native = config.DEFAULT_WITH
    if {driver, other} <= {*native, 'cursor'}:
        return other, driver
    if driver in native:
        return native[driver], driver
    if other in native:
        return other, native[other]
    return 'claude', native['claude']


def next_base(state):
    """The recorded base, or its commit when the name is unusual, a pseudo-ref or moves
    with the reviewed branch, here or on a remote."""
    base, sha = state.get('base'), state.get('base_sha')
    if not isinstance(sha, str) or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', sha):
        raise Failed('this run has no comparison base, choose one and write the prompt yourself')
    if not isinstance(base, str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9._/-]*', base):
        return sha
    # A longer name that only ends like the branch, such as release/main, also gives the commit. That is safe.
    branch = str(state.get('branch') or '').removeprefix('refs/heads/')
    moving = re.fullmatch(r'(.*/)?[A-Z_]*HEAD', base) or (branch and f'/{base}'.endswith(f'/{branch}'))
    return sha if moving else base


def base_state(states):
    """The chosen run or, if it recorded no base, the nearest earlier run with one on the same named branch."""
    tip = states[-1]
    for state in reversed(states):
        if state is not tip and (not tip.get('branch') or state.get('branch') != tip['branch']):
            break
        if state.get('base') or state.get('base_sha'):
            return state
    return tip


def follow_up(run, identifier):
    state = storage.load(run)
    if state.get('mode') not in config.CANDIDATE_MODES:
        raise Failed('only review and respond runs have a follow-up')
    if not readiness.completed_archive(state):
        raise Failed('this run is unfinished or has an unsupported format')
    try:
        with registry.archive_snapshot(run) as (saved, files):
            chain = chain_view.pinned_chain(run, saved, files)
        tip = chain[-1][1]
        states = [snapshot['state'] for _, snapshot, *_ in chain]
        discoveries = sum(bool(discovery.ran_discovery(state)) for state in states)
        state = {**tip['state'], 'chain_depth': len(chain), 'discovery_runs': discoveries}
        kind, verdict, _ = reports.merge_verdict(state, tip['registry'], tip['proposal'])
    except chain_view.UNREADABLE:
        # The cause can quote paths or claims from the archive.
        raise Failed('the saved chain cannot be verified, see cs chain') from None
    if kind != 'FIX':
        raise Failed(f'recorded verdict {verdict}: {REFUSED[kind].format(id=identifier)}')
    driver, other = (NAMES[name] for name in next_pair(state.get('driver'), state.get('with')))
    fresh, based = discoveries < config.MAX_DISCOVERY_RUNS, base_state(states)
    task = (f'Discover regressions across the full branch against {next_base(based)}.' if fresh else
            'Check only the existing candidates, without fresh discovery.')
    print(f'Consensus respond, driven by {driver} with {other}, to {identifier}. {task} '
          'Report the merge verdict first, then stop. Do not edit, commit or push.')
    print(f'Paste into {driver}, in the reviewed checkout, after the fixes are committed.'
          + (' Another discovery needs your explicit authorization.' if not fresh else
             ' The base comes from an earlier run of the chain, check it first.' if based is not states[-1] else ''),
          file=sys.stderr)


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
        if action == 'next':
            follow_up(Path(storage.resolve_run(identifier, config.STATE_ROOT)), identifier)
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
