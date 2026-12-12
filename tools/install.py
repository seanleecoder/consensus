"""Install this checkout as the `consensus` skill for Claude Code, Codex, Antigravity and Grok.

    python3 -B tools/install.py              # link agent-check, then the skill
    python3 -B tools/install.py --rollback   # put back what the last install replaced

Needs an agent-check checkout: AGENT_CHECK_ROOT, default a sibling ../agent-check.
It is linked as `agent-check` at this repository's root (gitignored).

Skill links: ~/.claude/skills/consensus, ~/.agents/skills/consensus,
~/.grok/skills/consensus when ~/.grok exists (Grok Build is installed; nothing
else under ~/.grok is touched), and, when agent-config has registered its
Antigravity plugin, that plugin's skills/consensus (the only plugin layout
verified with agy; a second plugin is not). Each must be absent, already this checkout, or a link to an older
`toolkit/skills/consensus` (agent-config's copy, possibly dangling), which is
recorded and replaced. Anything else is refused before any change is made.
The versioned record names the installing checkout and is replaced atomically
before each link changes. Rollback restores or removes only links that still
point at the recorded checkout. The archive stays at
~/.local/state/agent-config/consensus.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import sys
import tempfile

REPO = Path(__file__).resolve().parents[1]
OLD_SUFFIX = ('toolkit', 'skills', 'consensus')


def targets(home):
    found = [home / '.claude/skills/consensus', home / '.agents/skills/consensus']
    if (home / '.grok').is_dir():
        found.append(home / '.grok/skills/consensus')
    plugin = home / '.gemini/config/plugins/agent-config'
    if (plugin / 'plugin.json').is_file():
        found.append(plugin / 'skills/consensus')
    return found


def manifest(home):
    return home / '.local/state/consensus/install-backup-v2.json'


def read_record(path):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        if not os.path.lexists(path):
            return None
        raise SystemExit(f'cannot read rollback record {path}: target is missing') from None
    except (OSError, ValueError) as error:
        raise SystemExit(f'cannot read rollback record {path}: {error}') from None
    if not isinstance(value, dict):
        raise SystemExit(f'invalid rollback record {path}')
    return value


def original_links(value, path):
    if not isinstance(value, dict) or any(not Path(target).is_absolute() or (old is not None and not isinstance(old, str))
                                          for target, old in value.items()):
        raise SystemExit(f'invalid rollback link map in {path}')
    return value


def rollback_record(home):
    """Read a journal only after checking ownership. Do not retire a legacy file here."""
    record = manifest(home)
    legacy = record.with_name('install-backup.json')
    saved = read_record(record)
    if saved is not None:
        if (set(saved) != {'format', 'checkout', 'links'}
                or saved['format'] != 2 or not isinstance(saved['checkout'], str)):
            raise SystemExit(f'invalid rollback record {record}')
        if saved['checkout'] != str(REPO):
            raise SystemExit(f'refusing to use rollback record owned by {saved["checkout"]}: {record}')
        previous = original_links(saved['links'], record)
        legacy_map = read_record(legacy)
        if legacy_map is not None and original_links(legacy_map, legacy) != previous:
            raise SystemExit(f'refusing to use conflicting rollback records {record} and {legacy}')
        return previous, legacy if legacy_map is not None else None

    legacy_map = read_record(legacy)
    if legacy_map is None:
        return None, None
    previous = original_links(legacy_map, legacy)
    owners = set()
    for name, old in previous.items():
        target = Path(name)
        if target.is_symlink() and os.readlink(target) != old:
            destination = target.resolve()
            if destination == REPO or (destination / 'tools/install.py').is_file():
                owners.add(destination)
    if owners != {REPO}:
        raise SystemExit(f'refusing to use rollback record with unconfirmed checkout ownership: {legacy}')
    return previous, legacy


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
            out.write(json.dumps({'format': 2, 'checkout': str(REPO), 'links': previous}, indent=2) + '\n')
        os.replace(temporary, record)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def adopt(record, legacy, previous):
    if legacy is not None:
        if not record.exists():
            publish(record, previous)
        legacy.unlink()


def install(home):
    record = manifest(home)
    previous, legacy = rollback_record(home)
    previous = {} if previous is None else previous
    source = agent_check_source(home)
    own = REPO / 'agent-check'
    if own.exists() and not own.is_symlink():
        raise SystemExit(f'refusing to replace a non-link entry: {own}')
    plans = {target: classify(target) for target in targets(home)}
    refused = [state for state in plans.values() if state not in ('absent', 'current', 'old')]
    if refused:
        raise SystemExit('\n'.join(refused))
    adopt(record, legacy, previous)
    link(own, source)
    print(f'agent-check: {own} -> {source}')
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
    previous, legacy = rollback_record(home)
    if previous is None:
        raise SystemExit(f'nothing to roll back: {record} does not exist')
    # Preserve a proven owner even if an interrupted rollback restores its only matching link.
    adopt(record, legacy, previous)
    for name, old in previous.items():
        target = Path(name)
        # Only a link that still points here is ours: a file, a directory, a missing entry
        # or a link elsewhere was changed after the install (or never linked) and is kept.
        if not (target.is_symlink() and target.resolve() == REPO):
            if target.is_symlink() and os.readlink(target) == old:
                print(f'left alone (already original): {target}')
            elif not os.path.lexists(target):
                why = 'already absent' if old is None else 'missing'
                print(f'left alone ({why}): {target}')
            else:
                print(f'left alone (changed since install): {target}')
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
    home = Path(os.environ.get('HOME') or Path.home()).absolute()
    directory = manifest(home).parent
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / 'install.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return rollback(home) if args.rollback else install(home)


if __name__ == '__main__':
    sys.exit(main())
