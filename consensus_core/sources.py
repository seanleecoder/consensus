"""Sources boundary for the consensus CLI."""
import errno
import json
import os
from pathlib import Path
import re
import stat

from . import platform_policy
from .config import LINE, LOCAL_OBJECTS, RESPONSE_KEYS, SOURCE_KEYS
from .errors import Failed, FindingLocation, LookupFailed
from .integrity import entry, git, head
from .protocol import commit_id, string_fields, validate_utf8


def located(repo, path, line, what):
    """A candidate's path relative to repo. A model may give
    an absolute path (Codex does): inside the repository it is made relative, outside it
    is refused, like a line that is not N or N-M."""
    if not isinstance(path, str) or not isinstance(line, str):
        raise Failed(f'{what}: path and line must be strings')
    if line and not LINE.fullmatch(line):
        raise Failed(f'{what}: line {line!r} is not N or N-M')
    if '\0' in path:  # Malformed, never a lookup: no filesystem or Git call accepts it.
        raise Failed(f'{what}: path contains a NUL byte')
    if not path:
        return ''
    full = os.path.normpath(os.path.join(repo, path))  # An absolute path replaces repo.
    for root in dict.fromkeys((os.path.normpath(repo), os.path.realpath(repo))):
        relative = os.path.relpath(full, root)
        if relative != os.pardir and not relative.startswith(os.pardir + os.sep):
            return '' if relative == os.curdir else relative
    if os.path.isabs(path):
        try:
            repo_stat = os.stat(repo)
        except OSError:
            repo_stat = None
        if repo_stat is not None:
            current, tail, matched = Path(full), [], None
            while True:
                try:
                    info = os.stat(current)
                except OSError:
                    pass
                else:
                    if os.path.samestat(info, repo_stat):
                        matched = tuple(reversed(tail))
                if current.parent == current:
                    break
                tail.append(current.name)
                current = current.parent
            if matched is not None:
                return '/'.join(matched)
    raise Failed(f'{what}: path {path!r} is outside the repository {repo}')


LITERAL_PATHSPECS = {'GIT_LITERAL_PATHSPECS': '1', 'GIT_GLOB_PATHSPECS': '0',
                     'GIT_NOGLOB_PATHSPECS': '0', 'GIT_ICASE_PATHSPECS': '0'}


def worktree_mode(repo, path):
    try:
        return os.lstat(os.path.join(repo, path)).st_mode
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG):
            return None
        raise Failed(f'cannot check {path!r} in {repo}: {error.strerror or error}') from None


class _DirectoryListDenied(Failed):
    """os.lstat succeeded, but the parent directory is search-only and cannot be listed."""


def worktree_entries(repo, path):
    """Walk relative components in order, stopping at an absent entry or symlinked parent.
    Requires exact directory-entry names so case-insensitive or normalizing filesystems do
    not accept a differently spelled worktree file as a fresh anchor."""
    parent, current = repo, ''
    for part in path.split('/'):
        current = os.path.join(current, part)
        mode = worktree_mode(repo, current)
        if mode is None:
            return
        try:
            exact = platform_policy.exact_directory_entry(parent, part)
        except OSError as error:
            if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG):
                return
            if error.errno in (errno.EACCES, errno.EPERM):
                raise _DirectoryListDenied(
                    f'cannot check {current!r} in {repo}: {error.strerror or error}') from None
            raise Failed(f'cannot check {current!r} in {repo}: {error.strerror or error}') from None
        if not exact:
            return
        yield current, mode
        if not stat.S_ISDIR(mode):
            return
        parent = os.path.join(repo, current)


def in_worktree(repo, path):
    """Whether path names a worktree entry reached through real directories only."""
    return any(name == path for name, _ in worktree_entries(repo, path))


def in_index(repo, path):
    """Whether the index has path as an entry, or as a directory of indexed entries."""
    target = os.fsencode(path)
    listed = git(repo, 'ls-files', '-z', '--cached', '--', path, extra_env=LITERAL_PATHSPECS).split(b'\0')
    return any(e == target or e.startswith(target + b'/') for e in listed if e)


def in_commit(repo, commit, path):
    """Whether commit's tree has path (resolved through tree objects, so no symlink is followed).
    The commit is verified first: a missing commit is a failure, never an absent path."""
    if not head(repo, commit, extra_env=LOCAL_OBJECTS):
        raise Failed(f'commit {commit} is no longer in {repo}')
    return bool(git(repo, 'rev-parse', '--verify', '--quiet', f'{commit}:{path}',
                    quiet=True, extra_env=LOCAL_OBJECTS).strip())


def gitlink_ids(entries, path, *, staged=False):
    """Read the exact gitlink's object IDs from NUL-delimited index or tree entries."""
    target = os.fsencode(path)
    for entry in entries.split(b'\0'):
        metadata, _, name = entry.partition(b'\t')
        if name == target and metadata.startswith(b'160000 '):
            _, first, last = metadata.split()
            yield (first if staged else last).decode('ascii')


def in_submodule(repo, path, commits):
    """Check the initialized gitlink enclosing path, using only eligible local revisions."""
    parent, separator, _ = path.rpartition('/')
    if not separator:
        return False
    for name, mode in worktree_entries(repo, parent):
        if not stat.S_ISDIR(mode):
            break
        marker = worktree_mode(repo, f'{name}/.git') or 0
        if not (stat.S_ISDIR(marker) or stat.S_ISREG(marker)):
            continue
        staged = git(repo, 'ls-files', '-z', '--stage', '--', name, extra_env=LITERAL_PATHSPECS)
        revisions = list(gitlink_ids(staged, name, staged=True))
        for commit in commits:
            tree = git(repo, 'ls-tree', '-z', '--full-tree', commit, '--', name,
                       extra_env={**LITERAL_PATHSPECS, **LOCAL_OBJECTS})
            revisions.extend(gitlink_ids(tree, name))
        if not revisions:
            continue
        child = os.path.join(repo, name)
        root = os.fsdecode(git(child, 'rev-parse', '--show-toplevel').removesuffix(b'\n'))
        if os.path.realpath(root) != os.path.realpath(child):
            raise Failed(f'gitlink {name!r} in {repo} has no submodule worktree of its own')
        available = [head(child, rev, extra_env=LOCAL_OBJECTS) for rev in dict.fromkeys(('HEAD', *revisions))]
        return present(child, path[len(name) + 1:], list(dict.fromkeys(rev for rev in available if rev)))
    return False


def present(repo, path, commits):
    """Whether the path names an entry in the worktree, index or reviewed trees, including
    initialized submodules. Existence makes it a possible anchor, with relevance left to review."""
    if not path:
        return True
    deferred = None
    try:
        if in_worktree(repo, path):
            return True
    except _DirectoryListDenied as error:
        deferred = error
    if in_index(repo, path) or any(in_commit(repo, c, path) for c in commits):
        return True
    try:
        if in_submodule(repo, path, commits):
            return True
    except _DirectoryListDenied:
        if deferred is not None:
            raise deferred
        raise
    if deferred is not None:
        raise deferred
    return False


def fresh_location(repo, path, commits, what):
    """A fresh finding's normalized path must name an entry (present); supplied, historical and
    thread locations are never checked here, since they may name files that have since gone."""
    try:
        found = present(repo, path, commits)
    except Failed as error:
        raise LookupFailed(f'{what}: cannot check path {path!r}: {error}') from None
    if not found:
        raise FindingLocation(f'{what}: path {path!r} names no entry in the reviewed checkout '
                              'or the old side of its diff')


def normalize_bundle(data, state):
    """Validate all input before freezing; keep source text as data, including replies."""
    if isinstance(data, dict) and set(data) == {'source', 'raw', 'items'}:
        data = {'sources': [{'id': 's1', 'source': data['source'], 'raw': data['raw']}],
                'items': [dict(i, source_id='s1') if isinstance(i, dict) else i for i in data['items']]
                         if isinstance(data['items'], list) else data['items'], 'responses': []}
    if not isinstance(data, dict) or set(data) != {'sources', 'items', 'responses'} \
            or not all(isinstance(data[k], list) for k in data):
        raise Failed('supply needs {source, raw, items} or {sources, items, responses}')
    sources = {}
    for n, item in enumerate(data['sources'], 1):
        if not isinstance(item, dict) or set(item) != {'id', 'source', 'raw'}:
            raise Failed('source entry needs exactly id, source, raw')
        sid = item['id']
        if not isinstance(sid, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', sid) or sid in sources or sid == 'parent':
            raise Failed('source IDs must be unique nonblank identifiers; parent is reserved')
        source = item['source']
        string_fields(source, SOURCE_KEYS, 'source')
        if source['kind'] not in ('pasted', 'pr', 'mr') or not source['label'].strip():
            raise Failed('source needs kind pasted/pr/mr and a nonblank label')
        commit_id(source['head'], 'source head')
        if source['kind'] in ('pr', 'mr'):
            if not state['base_sha']:
                raise Failed('PR/MR supplied findings require --base at new')
            if not source['url'].strip() or not source['retrieval'].strip():
                raise Failed('PR/MR source needs URL and retrieval status/pagination/selection record')
        if not isinstance(item['raw'], str) or not item['raw'].strip():
            raise Failed('supplied raw source must be nonblank text')
        validate_utf8(item['raw'], 'supplied raw source')
        sources[sid] = {**item, 'path': f'sources/raw-{n:03}.txt'}
    if not sources and not state.get('previous'):
        raise Failed('supply needs a real source snapshot or a previous run')
    return {**data, 'sources': list(sources.values())}


def source_map(bundle):
    return {s['id']: s for s in bundle['sources']}


def provider_key(source, ref):
    """A provider-assigned comment identity, independent of a run's aliases."""
    metadata = source['source']
    if ref and metadata['kind'] in ('pr', 'mr'):
        return entry(metadata['kind'], metadata['url'], ref)
    return ''


def source_root(state, source, ref, known=()):
    """Use the same implicit identity for supplied items and source-bound additions."""
    key = provider_key(source, ref)
    if key:
        roots = {c['root_id'] for c in known if key in c.get('provider_keys', [])}
        if len(roots) > 1:
            raise Failed('provider comment matches multiple historical roots; specify an explicit root_id')
        return next(iter(roots), key)
    metadata = source['source']
    identity = (source['id'], metadata['kind'], metadata['url'], metadata['label'], ref)
    if not metadata['url'].strip():
        identity = (state['lineage_namespace'], *identity)
    return entry(*identity)


def validate_responses(bundle, known_roots):
    sources, seen = source_map(bundle), set()
    for response in bundle['responses']:
        string_fields(response, RESPONSE_KEYS, 'response')
        sid, ref = response['source_id'], response['ref']
        if sid not in sources or not ref.strip() or (sid, ref) in seen \
                or not excerpt_present(sources[sid]['raw'], response['excerpt']):
            raise Failed('response needs a known source, unique ref and verbatim excerpt')
        seen.add((sid, ref))
        if response['root_id'] and response['root_id'] not in known_roots:
            raise Failed('response root_id is unknown; use empty for an unmapped/ambiguous reply')
        if response['role'] not in ('active-user', 'third-party'):
            raise Failed('response role must be active-user or third-party')


def risk_response(item, candidate, responses):
    """Find the cited active-user reply for this root; reviewers judge its meaning."""
    citation = item.get('risk_acceptance')
    root = candidate.get('root_id')
    if not root or not isinstance(citation, dict) or set(citation) != {'source_id', 'ref'} \
            or not all(isinstance(value, str) and value.strip() for value in citation.values()):
        return None
    return next((r for r in responses if r['role'] == 'active-user' and r['root_id'] == root
                 and r['source_id'] == citation['source_id'] and r['ref'] == citation['ref']
                 and r['excerpt'].strip()), None)


def head_mismatch(source, state):
    return bool(source['head']) and source['head'].lower() != state['head']


def excerpt_present(raw, excerpt):
    def leaves(value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, list):
            for item in value:
                yield from leaves(item)
        elif isinstance(value, dict):
            for item in value.values():
                yield from leaves(item)
    wanted = ' '.join(excerpt.split())
    if not wanted:
        return False
    if wanted in ' '.join(raw.split()):
        return True
    try:
        texts = leaves(json.loads(raw))
    except ValueError:
        return False
    return any(wanted in ' '.join(text.split()) for text in texts)


def provenance(c, side='', commit=''):
    """Where a historical candidate was first reported; legacy records fall back to its current anchor."""
    return {'orig_path': c.get('orig_path', c['path']), 'orig_line': c.get('orig_line', c['line']),
            'orig_side': c.get('orig_side', side), 'orig_commit': c.get('orig_commit', commit) or '',
            'url': c.get('url', '')}


def reopening(root, claim, history, registry, what, inherited_hint=''):
    """Preserve historical identity and provenance when explicitly reopening a root."""
    message = f'{what}: reopen only an inactive historical root_id'
    if root not in history:
        raise Failed(message)
    # Supply/addition batches can still contain parent-local or unassigned IDs.
    for n, c in enumerate(registry, 1):
        if c.get('root_id') == root:
            if c.get('origin') == 'inherited':
                message += f'; root_id {root} is already inherited as finding {n}{inherited_hint}'
            raise Failed(message)
    previous = history[root]
    original = previous['candidate']
    if claim != original['claim']:
        raise Failed(f'{what}: reopening must preserve the historical claim')
    return {'origin': 'inherited', 'previous': previous['decision'],
            'provider_keys': original.get('provider_keys', []), **provenance(original)}
