"""Install this checkout as the `consensus` skill for Claude Code, Codex, Antigravity and Grok.

    python3 -B tools/install.py               # link agent-check, then the skill
    python3 -B tools/install.py --uninstall   # remove the skill links to this checkout

Needs an agent-check checkout: AGENT_CHECK_ROOT, default a sibling ../agent-check.
It is linked as `agent-check` at this repository's root (gitignored).

Skill links: ~/.claude/skills/consensus, ~/.agents/skills/consensus,
~/.grok/skills/consensus when ~/.grok exists (Grok Build is installed; nothing
else under ~/.grok is touched), and, when agent-config has registered its
Antigravity plugin, that plugin's skills/consensus (the only plugin layout
verified with agy; a second plugin is not). Each must be absent or already this
checkout. Anything else is refused before any change is made.
Uninstall removes only links that still point at this checkout. The archive stays
at ~/.local/state/agent-config/consensus.
"""
import argparse
import fcntl
import os
from pathlib import Path
import sys

if sys.version_info < (3, 11):
    sys.exit('install: needs Python 3.11 or newer, not ' + sys.version.split()[0])

REPO = Path(__file__).resolve().parents[1]


def targets(home):
    found = [home / '.claude/skills/consensus', home / '.agents/skills/consensus']
    if (home / '.grok').is_dir():
        found.append(home / '.grok/skills/consensus')
    plugin = home / '.gemini/config/plugins/agent-config'
    if (plugin / 'plugin.json').is_file():
        found.append(plugin / 'skills/consensus')
    return found


def agent_check_source(home):
    source = Path(os.environ.get('AGENT_CHECK_ROOT') or REPO.parent / 'agent-check').expanduser()
    if not (source / 'lib/check_env.py').is_file() or not (source / 'run-check.py').is_file():
        raise SystemExit(f'agent-check is missing at {source}: clone it there or set AGENT_CHECK_ROOT')
    return source.resolve()


def classify(target):
    """'absent', 'current' or a refusal reason."""
    if not target.is_symlink():
        return 'absent' if not target.exists() else f'refusing to replace a non-link entry: {target}'
    if target.resolve() == REPO:
        return 'current'
    return f'refusing to replace a link to {os.readlink(target)}: {target}'


def link(path, destination):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.install-tmp')
    if temporary.is_symlink() or temporary.exists():
        temporary.unlink()
    temporary.symlink_to(destination)
    temporary.replace(path)


def install(home):
    source = agent_check_source(home)
    own = REPO / 'agent-check'
    if own.exists() and not own.is_symlink():
        raise SystemExit(f'refusing to replace a non-link entry: {own}')
    plans = {target: classify(target) for target in targets(home)}
    refused = [state for state in plans.values() if state not in ('absent', 'current')]
    if refused:
        raise SystemExit('\n'.join(refused))
    link(own, source)
    print(f'agent-check: {own} -> {source}')
    for target, state in plans.items():
        if state == 'current':
            print(f'unchanged: {target}')
        else:
            link(target, REPO)
            print(f'linked: {target} -> {REPO}')
    return 0


def uninstall(home):
    for target in targets(home):
        # Only a link that still points here is ours.
        if target.is_symlink() and target.resolve() == REPO:
            target.unlink()
            print(f'removed: {target}')
        elif os.path.lexists(target):
            print(f'left alone (not a link to this checkout): {target}')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--uninstall', action='store_true', help='remove the skill links to this checkout')
    args = parser.parse_args(argv)
    home = Path(os.environ.get('HOME') or Path.home()).absolute()
    directory = home / '.local/state/consensus'
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / 'install.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return uninstall(home) if args.uninstall else install(home)


if __name__ == '__main__':
    sys.exit(main())
