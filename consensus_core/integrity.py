"""Integrity boundary for the consensus CLI."""
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

import check_env

from .config import CLAUDE_BASE, CLAUDE_CONTEXT, CLAUDE_DELTA, LOCAL_OBJECTS, NO_FILTERS, QUIET_GIT, SUBMODULE_DIFF
from .errors import Failed
from .process import file_size_limited, grouped
from .storage import record

SCOPE_VERSION = 3
SCOPE_VERSIONS = (2, SCOPE_VERSION)


def git(repo, *args, quiet=False, index=None, extra_env=None, stdout_file=None, stdout_limit=None, base_env=None,
        reject_warnings=False):
    """git's stdout; any failure raises. With quiet, exit 1 and no stderr is an empty
    answer, as for an unborn or detached HEAD, not a failure. Grouped like a counterpart
    turn: `git status` and `git diff` run configured clean filters, which can fork.
    extra_env overrides inherited variables for this one call; base_env, when given,
    replaces os.environ as what is inherited. stdout_limit
    caps writes to the regular stdout file via the child process's file-size limit."""
    env = {**(os.environ if base_env is None else base_env), **QUIET_GIT, **(extra_env or {})}
    if index is not None:
        env['GIT_INDEX_FILE'] = str(index)
    argv = ['git', '-C', str(repo), *args]
    if stdout_limit is not None:
        argv = file_size_limited(argv, stdout_limit)
    try:
        code, out, err = grouped(argv, env=env, stdout_file=stdout_file)
    except OSError as error:  # No git to start: the same diagnostic as an unreadable snapshot path.
        raise Failed(f'cannot read {error.filename or "git"}: {error.strerror or error}') from None
    if (reject_warnings and err.strip()) or (code and not (quiet and code == 1 and not err.strip())):
        raise Failed(f'git {args[0]} in {repo} failed: {err.decode(errors="replace").strip()}')
    return out


def head(repo, rev='HEAD', *, extra_env=None, base_env=None):
    """rev's commit, or None if it names none (for HEAD: a repository with no commits)."""
    resolved = git(repo, 'rev-parse', '-q', '--verify', f'{rev}^{{commit}}', quiet=True, extra_env=extra_env,
                   base_env=base_env)
    return resolved.strip().decode() or None


def current_branch(repo, *, extra_env=None):
    return git(repo, 'symbolic-ref', '--quiet', 'HEAD', quiet=True, extra_env=extra_env).decode().strip() or None


def entry(*fields):
    digest = hashlib.sha256()
    record(digest, *fields)
    return digest.hexdigest()


def plan_digest(proposal, registry_sha, pins, scope):
    return entry(json.dumps(proposal, sort_keys=True, separators=(',', ':')), registry_sha, *pins.values(), scope)


def snapshot(repo):
    """{what: hash} for everything a counterpart could change in repo.

    Per repository: its `.git` entry (a worktree's or submodule's pointer file lies
    outside the directories below), then every entry under its git directory and
    common directory, objects and index included, keyed (prefix, absolute path). Per
    path (keyed by name): every tracked or non-ignored untracked file by its contents,
    symlinks by target, recursing into submodules and nested repositories. Timestamps
    are not used: a write can leave them unchanged. Reads leave the index alone only
    under QUIET_GIT, which consult.py gives every git it starts. Any OSError, from a
    path or from git, is a Failed naming what failed. Codex's read-only sandbox is not enforced
    under Termux, so these snapshots provide repository change detection. The keys that differ
    between two snapshots name what changed. Alternate object stores outside the git
    directories are not covered.
    """
    return walk(repo, False)


def scope_digest(state, base_env=None):
    """Pin the reviewed trees, index, working files and version-specific Git inputs."""
    return scope_fingerprint(state, base_env=base_env)[0]


def replacement_refs(repo, base_env=None):
    """Read the full mapping, including packed refs. Git may warn and skip a broken ref."""
    env = os.environ if base_env is None else base_env
    if any(key in env for key in ('GIT_REPLACE_REF_BASE', 'GIT_NO_REPLACE_OBJECTS')):
        raise Failed('Git replacement configuration is overridden')
    # Keep trace output off stderr so genuine ref warnings still fail the read.
    env = {key: value for key, value in env.items() if not key.startswith('GIT_TRACE')}
    refs = git(repo, 'for-each-ref', '--sort=refname', '--format=%(refname) %(objectname)', 'refs/replace/',
               extra_env=LOCAL_OBJECTS, base_env=env, reject_warnings=True)
    if not refs:
        return None
    enabled = git(repo, 'config', '--bool', '--get', 'core.useReplaceRefs', quiet=True,
                  extra_env=LOCAL_OBJECTS, base_env=env, reject_warnings=True)
    return entry(enabled.strip() != b'false', refs)


NO_REPLACEMENTS = entry()


def replacement_pin(state):
    """An old archive can only be reused in the absence of live replacements."""
    if 'scope_version' not in state or state['scope_version'] == 2:
        return NO_REPLACEMENTS
    if state['scope_version'] == SCOPE_VERSION:
        return state.get('replacement_digest')
    return None


def scope_fingerprint(state, base_env=None, *, check_legacy_index=False):
    """Return scope, legacy index ambiguity and the independently comparable replacement pin."""
    versioned = 'scope_version' in state
    version = state.get('scope_version')
    if versioned and (type(version) is not int or version not in SCOPE_VERSIONS):
        raise Failed('unsupported scope fingerprint version')
    empty_blobs = {} if versioned or check_legacy_index else None
    manifest = walk(state['repo'], True, base_env, empty_blobs=empty_blobs)
    if versioned:
        for prefix, (repo, paths) in empty_blobs.items():
            manifest[prefix, 'intent-to-add'] = entry(*intent_to_add(repo, paths, base_env=base_env))
    # Only repositories with mappings contribute. Adding a normal submodule in a
    # linear follow-up must not by itself change the discovery replacement pin.
    replacements = None
    if version == SCOPE_VERSION or check_legacy_index:
        mappings = []
        for prefix, (repo, _) in sorted(empty_blobs.items()):
            mapping = replacement_refs(repo, base_env)
            if mapping is not None:
                mappings.extend((os.fsencode(prefix), mapping))
        replacements = entry(*mappings)
    domain = (f'scope-v{version}',) if versioned else ()
    if version == SCOPE_VERSION:
        domain += (replacements,)
    fields = (field for key in sorted(manifest, key=repr) for field in (repr(key), manifest[key]))
    ambiguous = not versioned and any(paths for _, paths in (empty_blobs or {}).values())
    return entry(*domain, state['base_sha'] or '', *fields), ambiguous, replacements


def walk(repo, scope, base_env=None, *, empty_blobs=None):
    manifest = {}
    try:
        add_repo(manifest, repo, '', scope, base_env, empty_blobs)
    except OSError as error:  # Unreadable is unverified: fail, never a traceback or a skip.
        raise Failed(f'cannot read {error.filename or repo}: {error.strerror or error}') from None
    return manifest


def repository_entries(repo, base_env=None, *, extra_env=None):
    paths = git(repo, 'ls-files', '-z', '--cached', '--others', '--exclude-standard',
                extra_env=extra_env, base_env=base_env)
    return (os.fsdecode(path) for path in paths.split(b'\0') if path)


def initialized_gitlinks(repo, staged):
    """Submodule paths with their own Git metadata in the worktree."""
    for item in staged.split(b'\0'):
        if not item.startswith(b'160000 '):
            continue
        _, name = item.split(b'\t', 1)
        name = os.fsdecode(name)
        path = os.path.join(repo, name)
        if not os.path.islink(path) and os.path.isdir(path) and os.path.lexists(os.path.join(path, '.git')):
            yield name


def repository_files(repo):
    """Repo-relative files, including files in initialized submodules."""
    submodules = set(initialized_gitlinks(repo, git(repo, 'ls-files', '--stage', '-z')))
    for name in dict.fromkeys(repository_entries(repo)):
        path = os.path.join(repo, name.rstrip('/'))
        if not os.path.isdir(path) or os.path.islink(path):
            yield name
        elif name in submodules:
            for child in repository_files(path):
                yield f'{name}/{child}'


def stage_zero_empty_blobs(repo, staged, base_env=None):
    """The stage listing uses the empty blob for intent-to-add, omitting its index flag."""
    if not staged:
        return set()
    empty = git(repo, 'hash-object', '-t', 'blob', '--stdin', '--no-filters',
                extra_env=LOCAL_OBJECTS, base_env=base_env).strip()
    paths = (row.split(b'\t', 1) for row in staged.split(b'\0') if row)
    return {path for meta, path in paths if meta.split()[1:] == [empty, b'0']}


def intent_to_add(repo, paths, base_env=None):
    if not paths:
        return ()
    # With the empty tree as the baseline, every ordinary staged path appears as an
    # addition, even if its blob matches HEAD. Intent-to-add paths are omitted.
    empty = git(repo, 'hash-object', '-t', 'tree', '--stdin',
                extra_env=LOCAL_OBJECTS, base_env=base_env).strip().decode('ascii')
    indexed = git(repo, 'diff-index', '--cached', '--ita-invisible-in-index', '--name-only', '-z', '--no-renames',
                  '--ignore-submodules=none', *NO_FILTERS, empty, '--',
                  extra_env=LOCAL_OBJECTS, base_env=base_env)
    return sorted(paths.difference(indexed.split(b'\0')))


def add_repo(manifest, repo, prefix, scope, base_env=None, empty_blobs=None):
    if scope:
        manifest[prefix, 'HEAD'] = head(repo, extra_env=LOCAL_OBJECTS, base_env=base_env) or 'unborn'
        staged = git(repo, 'ls-files', '-z', '--stage', extra_env=LOCAL_OBJECTS, base_env=base_env)
        manifest[prefix, 'stage'] = entry(staged)
        if empty_blobs is not None:
            empty_blobs[prefix] = (repo, stage_zero_empty_blobs(repo, staged, base_env=base_env))
    else:
        # Git's own state as files, not as answers to queries: each query family missed
        # something (symrefs, intent-to-add, a middle stash entry's reflog).
        manifest[prefix, '.git'] = fingerprint(os.path.join(repo, '.git'))
        dirs = git(repo, 'rev-parse', '--path-format=absolute', '--git-dir', '--git-common-dir',
                   base_env=base_env).decode().splitlines()
        for gitdir in dict.fromkeys(dirs):
            add_tree(manifest, gitdir, prefix)
    for name in repository_entries(repo, base_env, extra_env=LOCAL_OBJECTS if scope else None):
        add_path(manifest, os.path.join(repo, name), prefix + name, scope, base_env, empty_blobs)


def add_tree(manifest, root, prefix):
    def unreadable(error):
        raise error  # os.walk skips unreadable directories unless told otherwise.
    for directory, dirs, files in os.walk(root, onerror=unreadable):  # Symlinks are recorded, never followed.
        dirs.sort()
        for name in sorted(dirs + files):
            path = os.path.join(directory, name)
            manifest[prefix, path] = fingerprint(path)


def fingerprint(path):
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return 'missing'
    if stat.S_ISLNK(st.st_mode):
        return entry('symlink', st.st_mode, os.readlink(path))
    if stat.S_ISREG(st.st_mode):
        with open(path, 'rb') as f:  # Streamed: a pack or an untracked file may be larger than memory.
            return entry('file', st.st_mode, hashlib.file_digest(f, 'sha256').digest())
    return entry('dir' if stat.S_ISDIR(st.st_mode) else 'other', st.st_mode)


def add_path(manifest, path, name, scope, base_env=None, empty_blobs=None):
    if os.path.isdir(path) and not os.path.islink(path):
        if os.path.lexists(os.path.join(path, '.git')):
            # A submodule, or an untracked repository (listed as `name/`): a repository of its own.
            add_repo(manifest, path, name.rstrip('/') + '/', scope, base_env, empty_blobs)
            return
        for child in sorted(os.listdir(path)):  # An uninitialized submodule: a gitlink with no repository.
            add_path(manifest, os.path.join(path, child), f'{name}/{child}', scope, base_env, empty_blobs)
    manifest[name] = fingerprint(path)


def changes(before, after):
    return sorted(f'{key[0] or "."} {key[1]}' if isinstance(key, tuple) else key
                  for key in before.keys() | after.keys() if before.get(key) != after.get(key))


def write_context_file(path, data):
    """Replace the entry without opening a previous destination, which could be a FIFO."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(data)
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def write_context(repo, directory, scope=None, shell='You have no shell.', delta=None, extra=()):
    """A counterpart's view of git state, as files, and the preamble: a shell-free one has
    no shell to ask. With a scope range, also the committed changes in it, which a branch
    review needs and an uncommitted diff lacks. With a follow-up's narrowed discovery
    range, also delta.diff: the changes since the previous review. extra holds further
    (name, bytes) files. Submodules show as short gitlinks, read from local objects only."""
    directory.mkdir(exist_ok=True)

    def patch(*revisions):
        return git(repo, 'diff', *SUBMODULE_DIFF, *NO_FILTERS, *revisions, '--', extra_env=LOCAL_OBJECTS)

    if scope:
        write_context_file(directory / 'base.diff', patch(scope))
    if delta:
        write_context_file(directory / 'delta.diff', patch(delta))
    else:
        (directory / 'delta.diff').unlink(missing_ok=True)
    status = git(repo, 'status', '--untracked-files=all', extra_env=LOCAL_OBJECTS)
    if head(repo, extra_env=LOCAL_OBJECTS):
        diff = patch('HEAD')
        log = git(repo, 'log', '-20', '--format=%h %ad %an%n    %s', '--date=short', extra_env=LOCAL_OBJECTS)
    else:
        diff = patch('--cached') + patch()
        log = b'no commits yet\n'
    for name, data in (('status.txt', status), ('diff.txt', diff), ('log.txt', log), *extra):
        write_context_file(directory / name, data)
    return CLAUDE_CONTEXT.format(shell=shell, context=directory,
                                 base=(CLAUDE_BASE.format(range=scope) if scope else '')
                                 + (CLAUDE_DELTA.format(range=delta) if delta else ''))


class Uncovered(Failed):
    """A changed submodule whose local patch cannot be produced; its message is the coverage limit."""


def review_gitlinks(repo, revisions):
    """Changed gitlinks with literal paths and the object IDs of their gitlink sides."""
    raw = git(repo, 'diff', '--raw', '-z', '--no-abbrev', '--no-renames', *SUBMODULE_DIFF,
              *NO_FILTERS, *revisions, '--', extra_env=LOCAL_OBJECTS)
    entries = iter(raw.split(b'\0')[:-1])
    for metadata, path in zip(entries, entries, strict=True):
        before, after, old_id, new_id, _ = metadata.removeprefix(b':').split()
        old = old_id.decode() if before == b'160000' else None
        new = new_id.decode() if after == b'160000' else None
        if old or new:
            yield os.fsdecode(path), old, new


def review_submodule_patch(repo, path, old_id, new_id, worktree):
    """Produce a local patch and say whether deeper changes need coverage."""
    if not old_id or not new_id:
        raise Uncovered('submodule was added, removed or replaced')
    submodule = repo / path
    if submodule.resolve() != submodule or not submodule.is_dir():
        raise Uncovered('submodule checkout is unavailable')
    top = git(submodule, 'rev-parse', '--show-toplevel', extra_env=LOCAL_OBJECTS)
    if Path(os.fsdecode(top.removesuffix(b'\n'))).resolve() != submodule:
        raise Uncovered('submodule checkout is unavailable')
    revisions = (old_id,) if worktree else (old_id, new_id)
    deeper = next(review_gitlinks(submodule, revisions), None)
    if worktree and not deeper:  # A nested ignore setting can hide a deeper gitlink from this diff.
        deeper = any(dirty(submodule / child, root=repo) for child in staged_gitlinks(submodule))
    untracked = worktree and git(submodule, 'ls-files', '-z', '--others', '--exclude-standard',
                                 extra_env=LOCAL_OBJECTS)
    patch = git(submodule, 'diff', *SUBMODULE_DIFF, *NO_FILTERS, f'--src-prefix=a/{path}/',
                f'--dst-prefix=b/{path}/', *revisions, '--', extra_env=LOCAL_OBJECTS)
    return patch, deeper, untracked


def staged_gitlinks(repo):
    """Initialized submodule paths of repo's index."""
    return initialized_gitlinks(repo, git(repo, 'ls-files', '--stage', '-z', extra_env=LOCAL_OBJECTS))


def review_submodules(repo, scope):
    """Build patches and explicit coverage limits for the same scopes as write_context."""
    scopes = [('committed range', (scope,), False)] if scope else []
    if head(repo):
        scopes.append(('working tree', ('HEAD',), True))
    else:
        scopes.extend([('index', ('--cached',), False), ('working tree', (), True)])
    patches, limits = [], []
    for label, revisions, worktree in scopes:
        emitted = set()
        for path, old_id, new_id in review_gitlinks(repo, revisions):
            emitted.add(path)
            name = json.dumps(path)
            try:
                patch, deeper, untracked = review_submodule_patch(repo, path, old_id, new_id, worktree)
            except Uncovered as error:
                limits.append(f'{name} ({label}): {error}')
                continue
            except (Failed, OSError, RuntimeError):
                limits.append(f'{name} ({label}): could not generate a local patch')
                continue
            if patch:
                patches.append(f'Submodule {name} ({label})\n'.encode() + patch)
            if deeper:
                limits.append(f'{name} ({label}): deeper submodule changes lack patches')
            if untracked:
                limits.append(f'{name} ({label}): untracked submodule content is outside the patch')
        if worktree:  # A nested ignore setting can hide a changed submodule from the top-level diff.
            for path in staged_gitlinks(repo):
                if path in emitted:
                    continue
                name = json.dumps(path)
                try:
                    changed = dirty(repo / path, root=repo)
                except (Failed, OSError, RuntimeError):
                    limits.append(f'{name} ({label}): could not check submodule working tree')
                    continue
                if changed:
                    limits.append(f'{name} ({label}): deeper or hidden submodule changes lack patches')
    return b'\n'.join(patches), limits


def review_context(repo, scope):
    """The prompted blind review's extra context files and its submodule coverage limits:
    base.files.json for a based scope, and submodules.diff when any local patch exists."""
    extra = []
    if scope:
        raw_paths = git(repo, 'diff', '--name-only', '-z', '--no-renames', *SUBMODULE_DIFF, *NO_FILTERS,
                        scope, '--', extra_env=LOCAL_OBJECTS)
        changed = [os.fsdecode(path) for path in raw_paths.split(b'\0') if path]
        extra.append(('base.files.json', (json.dumps(changed, indent=2) + '\n').encode()))
    patches, limits = review_submodules(repo, scope)
    if patches:
        extra.append(('submodules.diff', patches))
    return extra, limits


def git_directories(repo):
    return {Path(os.fsdecode(git(repo, 'rev-parse', '--path-format=absolute', flag).removesuffix(b'\n'))).resolve()
            for flag in ('--git-dir', '--git-common-dir')}


def ignored_directory(repo, relative):
    """True only when Git excludes the directory itself and the snapshot won't enter it."""
    if not git(repo, 'check-ignore', '--', './' + relative.as_posix() + '/', quiet=True):
        return False
    prefix = relative.as_posix()
    entries = (path.rstrip('/') for path in repository_entries(repo))
    return not any(path == prefix or path.startswith(prefix + '/') or prefix.startswith(path + '/')
                   for path in entries)


def index_scratch(root, repo):
    excluded = {Path(root).resolve(), *git_directories(root)}
    if repo != root:
        excluded.update(git_directories(repo))
    candidates = (*(os.environ.get(key) for key in ('TMPDIR', 'TEMP', 'TMP')),
                  check_env.prefix(os.environ) / 'tmp', '/tmp', '/var/tmp', '/usr/tmp')
    for candidate in dict.fromkeys(p for p in candidates if p):
        try:
            directory = Path(candidate).resolve()
            if (any(directory.is_relative_to(path) for path in excluded)
                    or any((parent / '.git').exists() for parent in (directory, *directory.parents))):
                continue
            return tempfile.TemporaryDirectory(prefix='consensus-index-', dir=directory)
        except (OSError, RuntimeError):
            continue
    raise Failed('no writable scratch directory outside the checkout and its Git directories for the index check')


def hidden_changes(repo, root, flags, staged):
    gitlinks = {item.split(b'\t', 1)[1] for item in staged.split(b'\0') if item.startswith(b'160000 ')}
    paths = []
    for item in flags.split(b'\0'):
        flag, name = item[:1], item[2:]
        if not (flag.islower() or flag == b'S') or name in gitlinks:
            continue
        path = os.fsdecode(name)
        if flag in (b'S', b's'):
            try:
                os.lstat(os.path.join(repo, path))
            except FileNotFoundError:  # A sparse path can be absent without being deleted.
                continue
        paths.append(path)
    if not paths:
        return False
    settings = ('--literal-pathspecs', '-c', 'core.ignoreStat=false', '-c', 'core.splitIndex=false',
                '-c', 'core.sparseCheckout=false', '-c', 'index.sparse=false')
    with index_scratch(root, repo) as directory:
        index = Path(directory) / 'index'
        git(repo, *settings, 'read-tree', 'HEAD', index=index)
        status = ('status', '--porcelain=v1', '-z', '--untracked-files=no', '--no-renames',
                  '--ignore-submodules=none', '--')
        # Use literal pathspecs so the refresh itself never filters unrelated files.
        batch, size = [], 0
        for path in paths:
            encoded = len(os.fsencode(path)) + 1
            if batch and size + encoded > 32 * 1024:
                if git(repo, *settings, *status, *batch, index=index):
                    return True
                batch, size = [], 0
            batch.append(path)
            size += encoded
        return bool(git(repo, *settings, *status, *batch, index=index))


def dirty(repo, *, root=None):
    """Check each initialized submodule with its ignore config overridden locally."""
    if git(repo, 'status', '--porcelain', '--untracked-files=normal', '--ignore-submodules=none').strip():
        return True
    # An unmerged gitlink already made status dirty, so only stage-0 links reach recursion.
    root = repo if root is None else root
    staged = git(repo, 'ls-files', '--stage', '-z')
    try:
        if hidden_changes(repo, root, git(repo, 'ls-files', '-v', '-z'), staged):
            return True
        return any(dirty(os.path.join(repo, name), root=root) for name in initialized_gitlinks(repo, staged))
    except OSError as error:
        raise Failed(f'cannot check cleanliness in {repo}: {error}') from None
