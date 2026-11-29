"""Install this checkout as the `consensus` skill for Claude Code, Codex and Antigravity.

    python3 -B tools/install.py              # link agent-check, then the skill
    python3 -B tools/install.py --rollback   # put back what the last install replaced

Needs an agent-check checkout: AGENT_CHECK_ROOT, default a sibling ../agent-check.
It is linked as `agent-check` at this repository's root (gitignored).

Skill links: ~/.claude/skills/consensus, ~/.agents/skills/consensus, and, when
agent-config has registered its Antigravity plugin, that plugin's
skills/consensus (the only plugin layout verified with agy; a second plugin is
not). Each must be absent, already this checkout, or a link to an older
`toolkit/skills/consensus` (agent-config's copy, possibly dangling), which is
recorded and replaced. Anything else is refused before any change is made.
The record is replaced atomically before each link changes. Rollback restores or
removes only links that still point at this checkout and reports any other entry
as left alone. The archive stays at ~/.local/state/agent-config/consensus.
"""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

REPO = Path(__file__).resolve().parents[1]
OLD_SUFFIX = ('toolkit', 'skills', 'consensus')


def targets(home):
    found = [home / '.claude/skills/consensus', home / '.agents/skills/consensus']
    plugin = home / '.gemini/config/plugins/agent-config'
    if (plugin / 'plugin.json').is_file():
        found.append(plugin / 'skills/consensus')
    return found


def manifest(home):
    return home / '.local/state/consensus/install-backup.json'


def agent_check_source(home):
    source = Path(os.environ.get('AGENT_CHECK_ROOT') or REPO.parent / 'agent-check').expanduser()
    if not (source / 'lib/check_env.py').is_file() or not (source / 'run-check.py').is_file():
        raise SystemExit(f'agent-check is missing at {source}: clone it there or set AGENT_CHECK_ROOT')
    return source.resolve()


def classify(target):
    """'absent', 'current', 'old' or a refusal reason."""
    if not target.is_symlink():
        return 'absent' if not target.exists() else f'refusing to replace a non-link entry: {target}'
    text = os.readlink(target)
    if target.resolve() == REPO:
        return 'current'
    if Path(text).parts[-3:] == OLD_SUFFIX:
        return 'old'
    return f'refusing to replace a link to {text}: {target}'


def link(path, destination):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.install-tmp')
    if temporary.is_symlink() or temporary.exists():
        temporary.unlink()
    temporary.symlink_to(destination)
    temporary.replace(path)


def publish(record, previous):
    """Replace the rollback record atomically: an interrupted or failed write leaves the
    previous record intact (no power-loss durability is claimed)."""
    record.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f'.{record.name}.', suffix='.tmp', dir=record.parent)
    try:
        with os.fdopen(descriptor, 'w') as out:
            out.write(json.dumps(previous, indent=2) + '\n')
        os.replace(temporary, record)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def install(home):
    source = agent_check_source(home)
    own = REPO / 'agent-check'
    if own.exists() and not own.is_symlink():
        raise SystemExit(f'refusing to replace a non-link entry: {own}')
    plans = {target: classify(target) for target in targets(home)}
    refused = [state for state in plans.values() if state not in ('absent', 'current', 'old')]
    if refused:
        raise SystemExit('\n'.join(refused))
    link(own, source)
    print(f'agent-check: {own} -> {source}')
    record = manifest(home)
    previous = json.loads(record.read_text()) if record.exists() else {}
    for target, state in plans.items():
        if state == 'current':
            print(f'unchanged: {target}')
            continue
        # Only the first replacement is remembered, so a reinstall never loses the original.
        previous.setdefault(str(target), os.readlink(target) if state == 'old' else None)
        publish(record, previous)  # Before the link changes, so a failure leaves a usable record.
        link(target, REPO)
        print(f'{"replaced" if state == "old" else "linked"}: {target} -> {REPO}')
    return 0


def rollback(home):
    record = manifest(home)
    if not record.exists():
        raise SystemExit(f'nothing to roll back: {record} does not exist')
    previous = json.loads(record.read_text())
    for name, old in previous.items():
        target = Path(name)
        # Only a link that still points here is ours: a file, a directory, a missing entry
        # or a link elsewhere was changed after the install (or never linked) and is kept.
        if not (target.is_symlink() and target.resolve() == REPO):
            why = 'changed since install' if os.path.lexists(target) else 'missing'
            print(f'left alone ({why}): {target}')
            continue
        if old is None:
            target.unlink()
            print(f'removed: {target}')
        else:
            link(target, old)
            print(f'restored: {target} -> {old}')
    record.unlink()
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--rollback', action='store_true', help='restore the links the last install replaced')
    args = parser.parse_args(argv)
    home = Path(os.environ.get('HOME') or Path.home())
    return rollback(home) if args.rollback else install(home)


if __name__ == '__main__':
    sys.exit(main())
