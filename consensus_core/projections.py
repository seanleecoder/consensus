"""Phase-specific model views; full pinned artifacts remain the audit authority."""
from pathlib import Path, PurePosixPath
import json
import os
import stat
import tempfile

from .config import COMMIT_ID, LOCAL_OBJECTS, NO_FILTERS, SUBMODULE_DIFF
from .errors import Failed
from .integrity import git, head
from .sources import LITERAL_PATHSPECS, located, worktree_entries, worktree_mode


HISTORICAL_FILE_LIMIT = 1024 * 1024
HISTORICAL_BLOB_BUDGET = 8 * HISTORICAL_FILE_LIMIT


def historical_head(repo, revision):
    try:
        return head(repo, revision, extra_env=LOCAL_OBJECTS)
    except Failed:
        return None


def tree_entry(repo, commit, path):
    listing = git(repo, 'ls-tree', '-z', '--full-tree', commit, '--', path,
                  extra_env={**LOCAL_OBJECTS, **LITERAL_PATHSPECS})
    target = os.fsencode(path)
    for entry in listing.split(b'\0'):
        fields, _, name = entry.partition(b'\t')
        if name == target:
            return tuple(fields.decode('ascii').split())
    return None


def enclosing_gitlink(repo, commit, path):
    for directory in reversed(PurePosixPath(path).parents[:-1]):
        prefix = directory.as_posix()
        entry = tree_entry(repo, commit, prefix)
        if entry is None:
            break
        mode, kind, object_id = entry
        if mode == '160000' and kind == 'commit':
            return prefix, object_id
        if kind != 'tree':
            break
    return None


def historical_submodule(repo, path):
    try:
        if not any(name == path and stat.S_ISDIR(mode) for name, mode in worktree_entries(repo, path)):
            return None
        mode = worktree_mode(repo, f'{path}/.git') or 0
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            return None
        child = os.path.join(repo, path)
        top = os.fsdecode(git(child, 'rev-parse', '--show-toplevel', extra_env=LOCAL_OBJECTS).removesuffix(b'\n'))
        return child if os.path.realpath(top) == os.path.realpath(child) else None
    except Failed:
        return None


def historical_file(repo, commit, path, checkout):
    """Find the cited blob's owner and whether its commit matches the clean checkout."""
    missing_commit = 'original commit unavailable locally'
    while True:
        if not (resolved := historical_head(repo, commit)):
            return missing_commit, None
        try:
            entry = tree_entry(repo, resolved, path)
            if entry is not None:
                mode, kind, object_id = entry
                if kind != 'blob' or not stat.S_ISREG(int(mode, 8)):
                    return 'original path is not a regular file', None
                return 'original blob available', (repo, object_id, checkout)
            gitlink = enclosing_gitlink(repo, resolved, path)
        except Failed:
            return 'original tree could not be read from local objects', None
        if gitlink is None:
            return 'path absent from original commit', None
        prefix, commit = gitlink
        if not (child := historical_submodule(repo, prefix)):
            return 'original submodule checkout unavailable locally', None
        repo, path = child, path[len(prefix) + 1:]
        checkout = checkout and historical_head(repo, 'HEAD') == commit
        missing_commit = 'original submodule commit unavailable locally'


def historical_blob(repo, commit, path, budget, *, checkout=False):
    status, target = historical_file(repo, commit, path, checkout)
    if target is None:
        return status, None
    owner, object_id, checkout = target
    if checkout and readable_checkout_file(repo, path):
        return 'original commit is current HEAD; consult the clean checkout', None
    try:
        size = int(git(owner, 'cat-file', '-s', object_id, extra_env=LOCAL_OBJECTS))
        if size > min(budget, HISTORICAL_FILE_LIMIT):
            return 'original blob exceeds the historical context byte budget', None
        data = git(owner, 'cat-file', 'blob', object_id, extra_env=LOCAL_OBJECTS)
    except Failed:
        return 'original blob could not be read from local objects', None
    if b'\x00' in data:
        return 'original blob is binary', None
    try:
        data.decode('utf-8')
    except UnicodeDecodeError:
        return 'original blob is not UTF-8', None
    return status, data


def historical_patch(repo, parent, current):
    if not (current and COMMIT_ID.fullmatch(parent) and historical_head(repo, parent)):
        return 'parent or current commit unavailable locally', None
    limit = HISTORICAL_FILE_LIMIT + 1
    succeeded = True
    unavailable = 'parent patch could not be read from local objects', None
    try:
        with tempfile.TemporaryFile() as output:
            try:
                git(repo, 'diff', *SUBMODULE_DIFF, *NO_FILTERS, parent, current, '--',
                    extra_env=LOCAL_OBJECTS, stdout_file=output, stdout_limit=limit)
            except Failed:
                succeeded = False
            output.seek(0)
            data = output.read(limit)
    except OSError:
        return unavailable
    # Git can fail on the first write past the cap. The extra byte proves overflow either way.
    if len(data) > HISTORICAL_FILE_LIMIT:
        return 'parent patch exceeds the historical context byte budget', None
    if not succeeded:
        return unavailable
    return 'available; submodule changes shown as gitlinks', data


def readable_checkout_file(repo, path):
    try:
        regular = any(name == path and stat.S_ISREG(mode) for name, mode in worktree_entries(repo, path))
    except Failed:
        return False
    return regular and os.access(Path(repo) / path, os.R_OK)


def historical_context(repo, current, dirty, parent, registry):
    """Local source views for a shell-free assessment. A missing view remains visible."""
    extra, originals = [], {}
    patch = {'prior_head': parent, 'head': current, 'status': 'no distinct parent revision'}
    if parent and parent != current:
        patch['status'], data = historical_patch(repo, parent, current)
        if data is not None:
            patch['file'] = 'parent.diff'
            extra.append((patch['file'], data))
    budget, seen = HISTORICAL_BLOB_BUDGET, {}
    for candidate in registry:
        commit, path = candidate.get('orig_commit'), candidate.get('orig_path') or candidate.get('path')
        candidate_id = candidate['id']
        record = originals[candidate_id] = {'commit': commit, 'path': path}
        if not (commit and path and COMMIT_ID.fullmatch(commit)):
            record['status'] = 'no original commit and path anchor'
            continue
        path = located(repo, path, '', 'original anchor')
        if not path:
            record['status'] = 'no original file path'
            continue
        key = commit.lower(), path
        if key in seen:  # Candidates citing one original share its file and its budget.
            record.update(seen[key])
            continue
        status, data = historical_blob(repo, commit, path, budget, checkout=key[0] == current and not dirty)
        record['status'] = status
        if data is not None:
            budget -= len(data)
            name = f'original-{len(originals)}.txt'
            extra.append((name, data))
            record['file'] = name
        seen[key] = {k: record[k] for k in ('status', 'file') if k in record}
    extra.append(('original-revisions.json', json.dumps({'parent_patch': patch, 'candidates': originals},
                                                       indent=2).encode() + b'\n'))
    return extra


def candidate_index(registry):
    """Exclude storage bookkeeping; preserve every semantic/source/history field.

    Unknown fields force the complete entry, so a future format cannot silently
    lose a new limitation. History stays complete until a separately tested
    revision-relative projection exists.
    """
    fields = ('id', 'origin', 'claim', 'path', 'line', 'excerpt', 'reason', 'evidence',
              'root_id', 'source_id', 'ref', 'url', 'orig_path', 'orig_line', 'orig_side',
              'orig_commit', 'location_status', 'previous', 'reopens', 'recurrence_of',
              'duplicate_of', 'closure', 'provider_keys', 'source_sha', 'path_raw')
    known = set(fields) | {'round'}
    return [{key: c[key] for key in fields if key in c} if set(c) <= known else dict(c)
            for c in registry]


def proposal_text(proposal):
    # Candidate claims already appear in the index. This is the complete current
    # proposal, including wording and reasons, without duplicating those claims.
    return json.dumps(proposal, ensure_ascii=False, separators=(',', ':'))


def execution_manifest(run, state, history):
    """A complete short index of history, which must come from capture.execution_history:
    that already checked each ledger's hashes, scope, session and sources against the pins."""
    root = Path(run).resolve()
    pins = {pin['turn']: pin for pin in state['executions']}
    rows = []
    for turn in history:
        ledger = Path('executions', f'{turn["turn"]:03}', 'commands.json')
        artifact = (root / ledger).resolve()
        recorded = Path(turn['artifact'])
        # Earlier binaries stored relative paths without the caller's cwd.
        # Their location cannot be reconstructed after chdir. The canonical
        # ledger above was already read and hash/identity-checked by capture;
        # use it without rewriting the pinned historical record.
        # An absolute path from a run moved to another parent still ends in
        # its generated run name, turn and ledger filename; content, session
        # and source pins were already validated by execution_history.
        if (recorded.is_absolute() and recorded.resolve() != artifact
                and recorded.parts[-4:] != (root.name, *ledger.parts)):
            raise Failed('execution manifest reference belongs to another run')
        pin = pins[turn['turn']]
        rows.append({'turn': turn['turn'], 'phase': turn['phase'], 'provider': turn['provider'],
                     'session': turn['session'], 'artifact': str(artifact), 'sha256': pin['sha'],
                     'raw_sha256': pin['raw_sha'], 'limitations': turn['limitations'],
                     'commands': [{'tool_id': c['id'], 'status': c['status'], 'exit_code': c['exit_code']}
                                  for c in turn['commands']]})
    return ('\nObserved counterpart command manifest (cumulative; source-bound, not proof of candidate truth). '
            'Read referenced full commands/output for relevance; history is reconstructible from these artifacts.'
            + (' No completed commands observed yet.\n' if not rows else '\n')
            + json.dumps(rows, separators=(',', ':')))
