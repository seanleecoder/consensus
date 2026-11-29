"""Integrity boundary for the consensus CLI."""
import hashlib
import json
import os
import stat

from .config import CLAUDE_BASE, CLAUDE_CONTEXT, CLAUDE_DELTA, NO_FILTERS, QUIET_GIT
from .errors import Failed
from .process import grouped
from .storage import record


def git(repo, *args, quiet=False):
    """git's stdout; any failure raises. With quiet, exit 1 and no stderr is an empty
    answer, as for an unborn or detached HEAD, not a failure. Grouped like a counterpart
    turn: `git status` and `git diff` run configured clean filters, which can fork."""
    try:
        code, out, err = grouped(['git', '-C', str(repo), *args], env={**os.environ, **QUIET_GIT})
    except OSError as error:  # No git to start: the same diagnostic as an unreadable snapshot path.
        raise Failed(f'cannot read {error.filename or "git"}: {error.strerror or error}') from None
    if code and not (quiet and code == 1 and not err.strip()):
        raise Failed(f'git {args[0]} in {repo} failed: {err.decode(errors="replace").strip()}')
    return out


def head(repo, rev='HEAD'):
    """rev's commit, or None if it names none (for HEAD: a repository with no commits)."""
    return git(repo, 'rev-parse', '-q', '--verify', f'{rev}^{{commit}}', quiet=True).strip().decode() or None


def current_branch(repo):
    return git(repo, 'symbolic-ref', '--quiet', 'HEAD', quiet=True).decode().strip() or None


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


def scope_digest(state):
    """What a review run reviewed: the pinned base, then the snapshot's walk with each
    repository's HEAD and staged entries (`ls-files --stage`) in place of its git
    directory. So every commit, staging change and file content change moves it, binary
    files and dirty submodules included, which a textual diff misses ("Binary files
    differ", "-dirty"), while a fetch or a gc, which rewrite only git's own files, do not."""
    manifest = walk(state['repo'], True)
    return entry(state['base_sha'] or '', *(field for key in sorted(manifest, key=repr)
                                            for field in (repr(key), manifest[key])))


def walk(repo, scope):
    manifest = {}
    try:
        add_repo(manifest, repo, '', scope)
    except OSError as error:  # Unreadable is unverified: fail, never a traceback or a skip.
        raise Failed(f'cannot read {error.filename or repo}: {error.strerror or error}') from None
    return manifest


def repository_entries(repo):
    paths = git(repo, 'ls-files', '-z', '--cached', '--others', '--exclude-standard')
    return (os.fsdecode(path) for path in paths.split(b'\0') if path)


def repository_files(repo):
    """Repo-relative files, including files in initialized submodules."""
    staged = git(repo, 'ls-files', '--stage', '-z')
    submodules = {os.fsdecode(entry.split(b'\t', 1)[1]) for entry in staged.split(b'\0')
                  if entry.startswith(b'160000 ')}
    for name in dict.fromkeys(repository_entries(repo)):
        path = os.path.join(repo, name.rstrip('/'))
        if not os.path.isdir(path) or os.path.islink(path):
            yield name
        elif name in submodules and os.path.lexists(os.path.join(path, '.git')):
            for child in repository_files(path):
                yield f'{name}/{child}'


def add_repo(manifest, repo, prefix, scope):
    if scope:
        manifest[prefix, 'HEAD'] = head(repo) or 'unborn'
        manifest[prefix, 'stage'] = entry(git(repo, 'ls-files', '-z', '--stage'))
    else:
        # Git's own state as files, not as answers to queries: each query family missed
        # something (symrefs, intent-to-add, a middle stash entry's reflog).
        manifest[prefix, '.git'] = fingerprint(os.path.join(repo, '.git'))
        dirs = git(repo, 'rev-parse', '--path-format=absolute', '--git-dir', '--git-common-dir').decode().splitlines()
        for gitdir in dict.fromkeys(dirs):
            add_tree(manifest, gitdir, prefix)
    for name in repository_entries(repo):
        add_path(manifest, os.path.join(repo, name), prefix + name, scope)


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


def add_path(manifest, path, name, scope):
    if os.path.isdir(path) and not os.path.islink(path):
        if os.path.lexists(os.path.join(path, '.git')):
            # A submodule, or an untracked repository (listed as `name/`): a repository of its own.
            add_repo(manifest, path, name.rstrip('/') + '/', scope)
            return
        for child in sorted(os.listdir(path)):  # An uninitialized submodule: a gitlink with no repository.
            add_path(manifest, os.path.join(path, child), f'{name}/{child}', scope)
    manifest[name] = fingerprint(path)


def changes(before, after):
    return sorted(f'{key[0] or "."} {key[1]}' if isinstance(key, tuple) else key
                  for key in before.keys() | after.keys() if before.get(key) != after.get(key))


def write_context(repo, directory, scope=None, shell='You have no shell.', delta=None, extra=()):
    """A counterpart's view of git state, as files, and the preamble: a shell-free one has
    no shell to ask. With a scope range, also the committed changes in it, which a branch
    review needs and an uncommitted diff lacks. With a follow-up's narrowed discovery
    range, also delta.diff: the changes since the previous review. extra holds further
    (name, bytes) files."""
    directory.mkdir(exist_ok=True)
    if scope:
        (directory / 'base.diff').write_bytes(git(repo, 'diff', scope, *NO_FILTERS))
    if delta:
        (directory / 'delta.diff').write_bytes(git(repo, 'diff', delta, *NO_FILTERS))
    else:
        (directory / 'delta.diff').unlink(missing_ok=True)
    status = git(repo, 'status', '--untracked-files=all')
    if head(repo):
        diff = git(repo, 'diff', 'HEAD', *NO_FILTERS)
        log = git(repo, 'log', '-20', '--format=%h %ad %an%n    %s', '--date=short')
    else:
        diff = git(repo, 'diff', '--cached', *NO_FILTERS) + git(repo, 'diff', *NO_FILTERS)
        log = b'no commits yet\n'
    for name, data in (('status.txt', status), ('diff.txt', diff), ('log.txt', log), *extra):
        (directory / name).write_bytes(data)
    return CLAUDE_CONTEXT.format(shell=shell, context=directory,
                                 base=(CLAUDE_BASE.format(range=scope) if scope else '')
                                 + (CLAUDE_DELTA.format(range=delta) if delta else ''))


def dirty(repo):
    # --ignore-submodules=none: a submodule's configured ignore=all must not hide changes a
    # reviewer could read from the merge verdict's cleanliness check.
    return bool(git(repo, 'status', '--porcelain', '--untracked-files=normal', '--ignore-submodules=none').strip())
