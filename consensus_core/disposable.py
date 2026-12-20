"""Opt-in private disposable repository copies for write-requiring tests.

Uses Darwin APFS copy-on-write (clonefile(2)) where available and falls back to
bounded ordinary file copying otherwise. Every copy is bound to the frozen
dirty/staged snapshot (integrity.scope_digest), excludes gitignored/unrelated
data, avoids symlinks or Git pointers back to the live tree, reports actual cwd
and copy limitations, and blocks (raises Failed) if fidelity cannot be verified.
Git runs with repository-routing variables removed (git_env), so an inherited
GIT_INDEX_FILE or GIT_DIR can neither select the snapshot nor redirect writes.
"""
from __future__ import annotations

import ctypes
import errno
import os
from pathlib import Path
import shutil
import stat

import check_env

from . import integrity, platform_policy
from .errors import Failed

DEFAULT_MAX_BYTES = 256 * 1024 * 1024  # 256 MiB ordinary-copy budget.
DEFAULT_MAX_FILES = 20_000
_CLONE_NOFOLLOW = 0x0001
_COPY_CHUNK_BYTES = 64 * 1024
_CLONE_FALLBACK_ERRNOS = frozenset({
    errno.EXDEV,
    errno.ENOTSUP,
    getattr(errno, 'EOPNOTSUPP', errno.ENOTSUP),
    errno.ENOSYS,
    errno.EINVAL,
})
_CLONEFILE_LIBC = None
_MAX_LINK_HOPS = 40
# Ref namespaces private to each worktree; only direct children of refs/.
_WORKTREE_PRIVATE_REFS = frozenset({'bisect', 'worktree', 'rewritten'})
# Variables that route Git to another repository, index or object store, or inject
# configuration (such as core.worktree) on the command line.
GIT_ROUTING_ENV = frozenset({
    'GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY',
    'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_COMMON_DIR', 'GIT_NAMESPACE',
    'GIT_CONFIG_PARAMETERS', 'GIT_CONFIG_COUNT', 'GIT_CONFIG', 'GIT_SHALLOW_FILE',
    'GIT_REPLACE_REF_BASE', 'GIT_NO_REPLACE_OBJECTS', 'GIT_QUARANTINE_PATH',
})
_GIT_CONFIG_PREFIXES = ('GIT_CONFIG_KEY_', 'GIT_CONFIG_VALUE_')


def git_env(env=None) -> dict:
    """A copy of env (default os.environ) without repository-routing Git variables."""
    source = os.environ if env is None else env
    return {key: value for key, value in source.items()
            if key not in GIT_ROUTING_ENV and not key.startswith(_GIT_CONFIG_PREFIXES)}


def _darwin_clonefile(src: Path, dst: Path) -> bool:
    """Attempt APFS copy-on-write clonefile(2) on Darwin.

    Returns True on success, False when clonefile is unsupported for this source/dest
    pair (cross-volume, non-APFS, etc.), and raises OSError on unexpected I/O errors.
    """
    global _CLONEFILE_LIBC
    if not platform_policy.is_darwin():
        return False
    if _CLONEFILE_LIBC is None:
        libc = ctypes.CDLL(None, use_errno=True)
        fn = getattr(libc, 'clonefile', None)
        if fn is None:
            return False
        fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
        fn.restype = ctypes.c_int
        _CLONEFILE_LIBC = fn
    ctypes.set_errno(0)
    rc = _CLONEFILE_LIBC(os.fsencode(src), os.fsencode(dst), _CLONE_NOFOLLOW)
    if rc == 0:
        return True
    err = ctypes.get_errno()
    if err in _CLONE_FALLBACK_ERRNOS:
        return False
    raise OSError(err, os.strerror(err), str(src))


def _reserve_entry(stats: dict, max_files: int) -> None:
    """Count one more created entry (file or link) against the file budget."""
    if stats['total_files'] >= max_files:
        raise Failed(f'disposable copy exceeded bounded file count limit ({max_files})')
    stats['total_files'] += 1


def _copy_regular_bounded(src: Path, dst: Path, st: os.stat_result, *, remaining_bytes: int) -> int:
    """Copy a regular file in bounded chunks, preserving mode bits; return bytes copied."""
    if st.st_size > remaining_bytes:
        raise Failed(
            f'disposable copy exceeded bounded ordinary-copy size limit while copying {src.name}'
        )
    copied = 0
    with open(src, 'rb') as fin, open(dst, 'wb') as fout:
        while True:
            chunk = fin.read(_COPY_CHUNK_BYTES)
            if not chunk:
                break
            copied += len(chunk)
            if copied > remaining_bytes:
                raise Failed(
                    f'disposable copy exceeded bounded ordinary-copy size limit while copying {src.name}'
                )
            fout.write(chunk)
    os.chmod(dst, stat.S_IMODE(st.st_mode))
    return copied


def _copy_file_cow_or_bounded(src: Path, dst: Path, stats: dict, *, allow_clone: bool, max_bytes: int, max_files: int) -> None:
    st = os.lstat(src)
    if not stat.S_ISREG(st.st_mode):
        raise Failed(f'disposable copy cannot safely copy non-regular file {src}')
    _reserve_entry(stats, max_files)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if allow_clone and _darwin_clonefile(src, dst):
        stats['cloned_files'] += 1
        return
    if allow_clone and platform_policy.is_darwin() and not stats['clone_fallback_noted']:
        stats['clone_fallback_noted'] = True
        stats['limitations'].append('APFS copy-on-write unavailable for destination; used bounded ordinary copy')
    remaining = max_bytes - stats['copied_bytes']
    copied = _copy_regular_bounded(src, dst, st, remaining_bytes=remaining)
    stats['copied_files'] += 1
    stats['copied_bytes'] += copied


def _raise_walk_error(error: OSError) -> None:
    raise error  # os.walk skips unreadable directories unless told otherwise.


_METADATA_CHANGED = 'Git metadata changed during disposable copy; retry after maintenance'


def _check_operation(git_dir: Path) -> None:
    for marker in ('MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'REBASE_HEAD',
                   'rebase-merge', 'rebase-apply', 'sequencer'):
        if os.path.lexists(git_dir / marker):
            raise Failed(f'disposable copy blocked: finish or abort the Git operation ({marker}) first')


def _metadata_stat(path: Path) -> os.stat_result:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise Failed(f'disposable copy refused symlink inside Git metadata: {path}')
    return info


def _metadata_manifest(git_dir: Path, common: Path, max_files: int) -> dict:
    """Track source, inode, size and mtime to catch replacements before handoff."""
    files = {}

    def record(path, name, *, optional=False):
        try:
            info = _metadata_stat(path)
        except FileNotFoundError:
            if optional:
                return
            raise
        if not stat.S_ISREG(info.st_mode):
            raise Failed(f'disposable copy refused special file inside Git metadata: {path}')
        if len(files) >= max_files:
            raise Failed(f'disposable copy exceeded bounded file count limit ({max_files})')
        files[name] = (path, info.st_ino, info.st_size, info.st_mtime_ns)

    def tree(base, name, skip=()):
        root = base / name
        if not stat.S_ISDIR(_metadata_stat(root).st_mode):
            raise Failed(f'disposable copy expected Git directory: {root}')
        for directory, dirs, names in os.walk(root, onerror=_raise_walk_error):
            parent = Path(directory)
            if parent == root:
                dirs[:] = [d for d in dirs if d not in skip]
            for child in dirs:
                _metadata_stat(parent / child)
            for child in names:
                if child.endswith('.lock') or (name == 'objects' and child.startswith('tmp_')):
                    continue
                path = parent / child
                record(path, path.relative_to(base))

    try:
        tree(common, 'objects')
        if Path('objects/info/alternates') in files:
            raise Failed('disposable copy blocked: repository uses objects/info/alternates')
        linked = git_dir != common
        tree(common, 'refs', _WORKTREE_PRIVATE_REFS if linked else ())
        if linked and os.path.lexists(git_dir / 'refs'):
            _metadata_stat(git_dir / 'refs')
            for namespace in sorted(_WORKTREE_PRIVATE_REFS):
                name = Path('refs') / namespace
                if os.path.lexists(git_dir / name):
                    tree(git_dir, name)
        record(git_dir / 'HEAD', Path('HEAD'))
        record(git_dir / 'index', Path('index'), optional=True)
        for name in ('packed-refs', 'shallow'):
            record(common / name, Path(name), optional=True)
        info_dir = common / 'info'
        try:
            info = _metadata_stat(info_dir)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISDIR(info.st_mode):
                raise Failed(f'disposable copy expected Git directory: {info_dir}')
            for name in ('exclude', 'attributes'):
                record(info_dir / name, Path('info') / name, optional=True)
    except FileNotFoundError:
        raise Failed(_METADATA_CHANGED) from None
    return files


def _check_link_target(rel_path: Path, link_target: str) -> None:
    """Refuse a link target that is absolute or climbs above the repository root at any step.

    Checked component by component, so a target that leaves the root and re-enters it
    (`../<repo name>/f`, or excess `..` that a lexical normpath would clamp at `/`) is refused.
    """
    if os.path.isabs(link_target):
        raise Failed(
            f'disposable copy blocked: symlink {rel_path.as_posix()!r} uses absolute target '
            f'{link_target!r} (would link outside disposable copy)'
        )
    depth = len(rel_path.parent.parts)
    for component in link_target.split('/'):
        if component in ('', '.'):
            continue
        depth += -1 if component == '..' else 1
        if depth < 0:
            raise Failed(
                f'disposable copy blocked: symlink {rel_path.as_posix()!r} -> {link_target!r} '
                'escapes the repository root'
            )


def _source_parent_state(repo_canon: Path, rel_path: Path) -> str:
    """'ok', or 'missing' when an ancestor is absent; Failed when an ancestor is a symlink.

    A cached entry under a directory that the working tree replaced with a symlink would
    otherwise be read, and written in the copy, through that link.
    """
    current = repo_canon
    for component in rel_path.parent.parts:
        current = current / component
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return 'missing'
        if stat.S_ISLNK(st.st_mode):
            raise Failed(
                f'disposable copy blocked: {rel_path.as_posix()!r} lies under symlink '
                f'{current.relative_to(repo_canon).as_posix()!r}'
            )
    return 'ok'


def _resolve_in_copy(root: Path, rel: str) -> None:
    """Resolve the copied link at rel physically, refusing any step outside root.

    Follows each symlink met with at most _MAX_LINK_HOPS hops (more is a cycle). Every
    intermediate directory stays inside root; a dangling final component is allowed when
    its resolved parent is inside the copy. Anything else unresolvable is refused.
    """
    root_s = str(root)
    pending = list(Path(rel).parts)
    current = root_s
    hops = 0
    while pending:
        component = pending.pop(0)
        if component in ('', '.'):
            continue
        if component == '..':
            if current == root_s:
                raise Failed(f'disposable copy blocked: symlink {rel!r} resolves outside the copy')
            current = os.path.dirname(current)
            continue
        candidate = os.path.join(current, component)
        try:
            st = os.lstat(candidate)
        except (FileNotFoundError, NotADirectoryError):
            if pending:
                raise Failed(f'disposable copy blocked: symlink {rel!r} cannot be resolved inside the copy') from None
            return  # Dangling final component under a parent inside the copy.
        if stat.S_ISLNK(st.st_mode):
            hops += 1
            if hops > _MAX_LINK_HOPS:
                raise Failed(f'disposable copy blocked: symlink {rel!r} has a cycle')
            target = os.readlink(candidate)
            if os.path.isabs(target):
                raise Failed(f'disposable copy blocked: symlink {rel!r} resolves through an absolute link')
            pending = target.split('/') + pending
            continue
        if pending and not stat.S_ISDIR(st.st_mode):
            raise Failed(f'disposable copy blocked: symlink {rel!r} cannot be resolved inside the copy')
        current = candidate


def _check_repository_format(repo_canon: Path, env: dict) -> bool:
    """Refuse formats the copy cannot carry self-contained; return the effective core.filemode."""
    raw = integrity.git(repo_canon, 'config', '--local', '-z', '--get-regexp', r'^extensions\.',
                        quiet=True, base_env=env)
    extensions = sorted(item.split(b'\n', 1)[0].decode(errors='replace')
                        for item in raw.split(b'\0') if item)
    if extensions:
        raise Failed(
            'disposable copy blocked: repository extensions are not supported '
            f'({", ".join(extensions)}); a self-contained faithful copy cannot be established'
        )
    version = integrity.git(repo_canon, 'config', '--local', '--get', 'core.repositoryformatversion',
                            quiet=True, base_env=env).decode().strip()
    if version not in ('', '0'):
        raise Failed(f'disposable copy blocked: repository format version {version} is not supported')
    shared_index = integrity.git(repo_canon, 'rev-parse', '--shared-index-path', base_env=env).decode().strip()
    if shared_index:
        raise Failed('disposable copy blocked: the index is split (core.splitIndex); '
                     'a self-contained faithful copy cannot be established')
    filemode = integrity.git(repo_canon, 'config', '--type=bool', '--get', 'core.filemode',
                             quiet=True, base_env=env).decode().strip()
    return filemode != 'false'  # Git's effective default is true.


def _copy_checkout_settings(repo: Path, config: Path, env: dict) -> None:
    """Transfer effective scalar checkout settings only, never executable drivers or paths."""
    choices = {
        'core.autocrlf': {'input'},
        'core.eol': {'lf', 'crlf', 'native'},
        'core.safecrlf': {'warn'},
        'core.symlinks': set(),
        'core.precomposeunicode': set(),
        'core.usereplacerefs': set(),
    }
    pattern = r'^core\.(' + '|'.join(key.split('.')[1] for key in choices) + ')$'
    raw = integrity.git(repo, 'config', '--includes', '-z', '--get-regexp', pattern,
                        quiet=True, base_env=env)
    values = {}
    for item in raw.split(b'\0'):
        if item:
            # A valueless key (no newline) is Git's implicit true; `key =` is an explicit empty (false).
            key, sep, value = item.partition(b'\n')
            values[key.decode()] = (bool(sep), os.fsdecode(value).lower())
    for key, (has_value, value) in values.items():
        if has_value and value in choices[key]:
            pass
        elif key == 'core.eol':
            raise Failed('disposable copy blocked: invalid core.eol')
        elif not has_value:
            value = 'true'
        else:
            # Parse only the effective value: shadowed entries such as a global
            # `autocrlf = input` must not be re-read as booleans.
            value = integrity.git(repo, 'config', '--no-includes', '--file', os.devnull, '--type=bool',
                                  f'--default={value}', '--get', key, base_env=env).decode().strip()
        integrity.git(repo, 'config', '--file', str(config), key, value, base_env=env)


def _git_directories(repo_canon: Path, env: dict) -> tuple[Path, Path]:
    def git_path(flag):
        raw = integrity.git(repo_canon, 'rev-parse', '--path-format=absolute', flag, base_env=env)
        return platform_policy.canonical_path(os.fsdecode(raw.removesuffix(b'\n')))

    return git_path('--git-dir'), git_path('--git-common-dir')


def _materialize_self_contained_git(repo_canon: Path, dest_canon: Path, stats: dict, *,
                                    git_dir: Path, common_dir: Path, allow_clone: bool,
                                    max_bytes: int, max_files: int, env: dict):
    """Select and copy shared Git metadata and the selected worktree's private state."""
    _check_operation(git_dir)
    filemode = _check_repository_format(repo_canon, env)
    manifest = _metadata_manifest(git_dir, common_dir, max_files)
    dest_git = dest_canon / '.git'
    dest_git.mkdir()
    for name in ('objects', 'refs'):
        (dest_git / name).mkdir()
    copy_args = dict(allow_clone=allow_clone, max_bytes=max_bytes, max_files=max_files)
    try:
        for name, (source, *_) in manifest.items():
            _copy_file_cow_or_bounded(source, dest_git / name, stats, **copy_args)
    except FileNotFoundError:
        raise Failed(_METADATA_CHANGED) from None

    # Minimal clean config: zero live remotes, zero core.worktree, zero hooksPath.
    ci = platform_policy.volume_case_insensitive(dest_canon) is True
    (dest_git / 'config').write_text(
        '[core]\n'
        '\trepositoryformatversion = 0\n'
        f'\tfilemode = {"true" if filemode else "false"}\n'
        '\tbare = false\n'
        f'\tignorecase = {"true" if ci else "false"}\n'
    )

    _copy_checkout_settings(repo_canon, dest_git / 'config', env)
    stats['limitations'].append('Minimal local Git config omits identity, remotes, hooks and custom drivers')
    return manifest


def _remove_owned_tree(target: Path) -> None:
    """Retry read-only fixtures without changing files, links or the parent of target."""
    def unlock(directory):
        mode = directory.lstat().st_mode
        if stat.S_ISDIR(mode):
            directory.chmod(stat.S_IMODE(mode) | stat.S_IRWXU)

    try:
        try:
            shutil.rmtree(target)
        except PermissionError:
            unlock(target)
            for directory, dirs, _ in os.walk(target, onerror=_raise_walk_error):
                for child in dirs:
                    unlock(Path(directory) / child)
            shutil.rmtree(target)
    except OSError as error:
        if isinstance(error, FileNotFoundError) and not os.path.lexists(target):
            return
        raise Failed(f'disposable copy cleanup failed at {target}: {error}') from error


class DisposableCopy:
    """Handle for a private disposable repository copy with explicit cleanup and reporting."""

    def __init__(self, *, path: Path, source_repo: Path, scope_digest: str, copy_mode: str,
                 cloned_files: int, copied_files: int, copied_bytes: int, total_files: int,
                 limitations: list[str], owns_parent: Path | None = None):
        self.path = path
        self.cwd = path
        self.source_repo = source_repo
        self.scope_digest = scope_digest
        self.copy_mode = copy_mode
        self.cloned_files = cloned_files
        self.copied_files = copied_files
        self.copied_bytes = copied_bytes
        self.total_files = total_files
        self.limitations = list(limitations)
        self._owns_parent = owns_parent
        self._cleaned = False

    def report(self) -> dict:
        return {
            'cwd': str(self.cwd),
            'source_repo': str(self.source_repo),
            'scope_digest': self.scope_digest,
            'copy_mode': self.copy_mode,
            'cloned_files': self.cloned_files,
            'copied_files': self.copied_files,
            'copied_bytes': self.copied_bytes,
            'total_files': self.total_files,
            'limitations': list(self.limitations),
        }

    def cleanup(self) -> None:
        if self._cleaned:
            return
        _remove_owned_tree(self._owns_parent if self._owns_parent is not None else self.path)
        self._cleaned = True

    def __enter__(self) -> 'DisposableCopy':
        return self

    def __exit__(self, *_exc) -> None:
        self.cleanup()


def _scope_digest(repo: Path, scope_options: dict, env: dict) -> str:
    return integrity.scope_digest({'repo': str(repo), **scope_options}, base_env=env)


def create_disposable_copy(
    repo,
    *,
    destination=None,
    expected_scope: str | None = None,
    base_sha: str | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_files: int = DEFAULT_MAX_FILES,
    allow_clone: bool = True,
) -> DisposableCopy:
    """Create an opt-in private disposable copy of `repo` bound to its frozen snapshot.

    Uses APFS copy-on-write (clonefile) on Darwin where available, falling back to
    bounded ordinary copy otherwise. Excludes ignored/unrelated files, avoids links
    or Git pointers back to the live repository, and raises Failed if fidelity
    (exact integrity.scope_digest equality) cannot be established. An explicit
    destination must not exist. It is created private (0700) and removed on failure
    only when this call created it. For subdirectory inputs, path is the full copy
    root and cwd is the corresponding starting directory within it.
    """
    env = git_env()
    start = platform_policy.canonical_path(repo)
    if not start.is_dir():
        raise Failed(f'disposable copy source is not a directory: {repo}')
    raw = integrity.git(start, 'rev-parse', '--show-toplevel', base_env=env)
    repo_canon = platform_policy.canonical_path(os.fsdecode(raw.removesuffix(b'\n')))
    try:
        offset = platform_policy.relative_within(start, repo_canon)
    except ValueError as error:
        raise Failed(f'invalid disposable copy starting directory: {error}') from None

    # The CLI receives a bare digest. Keep legacy reports by default and select
    # the version once, before copying, using the domain-separated fingerprints.
    scope_options = {'base_sha': base_sha}
    source_scope = _scope_digest(repo_canon, scope_options, env)
    if expected_scope is not None and source_scope != expected_scope:
        for version in integrity.SCOPE_VERSIONS:
            scope_options['scope_version'] = version
            source_scope = _scope_digest(repo_canon, scope_options, env)
            if source_scope == expected_scope:
                break
        else:
            raise Failed(
                f'disposable copy blocked: repository snapshot {source_scope[:12]} does not match '
                f'expected frozen scope {expected_scope[:12]}'
            )

    # Refuse repositories with initialized submodules (gitdir pointers cannot be safely cloned flat).
    staged_raw = integrity.git(repo_canon, 'ls-files', '--stage', '-z', base_env=env)
    submodules = list(integrity.initialized_gitlinks(repo_canon, staged_raw))
    if submodules:
        raise Failed(
            'disposable copy blocked: initialized submodules are present '
            f'({", ".join(sorted(submodules))}); fidelity without live Git pointers cannot be established'
        )

    git_dir, common_dir = _git_directories(repo_canon, env)
    owns_parent: Path | None = None
    if destination is None:
        try:
            scratch = check_env.scratch(outside=repo_canon)
        except check_env.Unavailable as error:
            raise Failed(f'disposable copy needs a writable scratch directory outside the repo: {error}') from None
        owns_parent = platform_policy.canonical_path(scratch.name)
        # Disarm TemporaryDirectory's own finalizer so DisposableCopy.cleanup() owns removal.
        scratch._finalizer.detach()
        dest_canon = owns_parent / 'repo'
    else:
        dest_canon = platform_policy.canonical_path(destination)

    stats = {
        'cloned_files': 0,
        'copied_files': 0,
        'copied_bytes': 0,
        'total_files': 0,
        'clone_fallback_noted': False,
        'limitations': [],
    }
    created = False
    try:
        try:
            # A linked worktree or separate Git directory can store metadata outside the checkout.
            for live in {repo_canon, git_dir, common_dir}:
                if platform_policy.paths_overlap(owns_parent or dest_canon, live):
                    raise Failed(f'disposable copy destination {dest_canon} must not overlap live repository {live}')
            if owns_parent is None:
                dest_canon.parent.mkdir(parents=True, exist_ok=True)
            try:
                # Exclusive and private at creation: the umask can only narrow 0700.
                dest_canon.mkdir(mode=0o700)
            except FileExistsError:
                raise Failed(f'disposable copy destination already exists: {destination or dest_canon}') from None
            created = True
            copy = _materialize(repo_canon, dest_canon, stats, env=env, scope_options=scope_options,
                                git_dir=git_dir, common_dir=common_dir,
                                source_scope=source_scope, allow_clone=allow_clone,
                                max_bytes=max_bytes, max_files=max_files)
        except OSError as error:
            raise Failed(
                f'disposable copy failed: {error.filename or dest_canon}: {error.strerror or error}'
            ) from None
        copy.cwd = copy.path / offset
        if not copy.cwd.is_dir() or not platform_policy.path_within(copy.cwd.resolve(), copy.path):
            raise Failed(f'disposable copy starting directory is absent or outside the copy: {offset}')
        copy._owns_parent = owns_parent
        return copy
    except BaseException as original:
        cleanup_target = owns_parent if owns_parent is not None else (dest_canon if created else None)
        if cleanup_target is not None:
            try:
                _remove_owned_tree(cleanup_target)
            except Failed as cleanup_error:
                raise Failed(f'{original}. {cleanup_error}') from original
        raise


def _materialize(repo_canon: Path, dest_canon: Path, stats: dict, *, env: dict, scope_options: dict,
                 git_dir: Path, common_dir: Path,
                 source_scope: str, allow_clone: bool, max_bytes: int, max_files: int) -> DisposableCopy:
    copy_args = dict(allow_clone=allow_clone, max_bytes=max_bytes, max_files=max_files)
    manifest = _materialize_self_contained_git(
        repo_canon, dest_canon, stats, env=env, git_dir=git_dir, common_dir=common_dir, **copy_args,
    )

    # Copy ONLY tracked + non-ignored untracked entries (excludes gitignored/unrelated data).
    # Directories and regular files first; links last, so no copy write traverses a copied link.
    links: list[tuple[str, str]] = []
    for rel_str in dict.fromkeys(integrity.repository_entries(repo_canon, env)):
        rel_clean = rel_str.rstrip('/')
        rel_path = Path(rel_clean)
        if _source_parent_state(repo_canon, rel_path) == 'missing':
            continue  # Deleted with its directory; fingerprint records it as missing.
        src_path = repo_canon / rel_clean
        dst_path = dest_canon / rel_clean
        try:
            st = os.lstat(src_path)
        except FileNotFoundError:
            continue  # Unstaged deletion: absent in the copy, as in the live tree.
        if stat.S_ISLNK(st.st_mode):
            target = os.readlink(src_path)
            _check_link_target(rel_path, target)
            links.append((rel_clean, target))
        elif stat.S_ISDIR(st.st_mode):
            if os.path.lexists(src_path / '.git'):
                raise Failed(
                    f'disposable copy blocked: nested Git repository {rel_clean!r} '
                    'cannot be copied without risking live pointers'
                )
            dst_path.mkdir(parents=True, exist_ok=True)
        elif stat.S_ISREG(st.st_mode):
            _copy_file_cow_or_bounded(src_path, dst_path, stats, **copy_args)
        else:
            raise Failed(f'disposable copy blocked: unsupported special file {rel_clean!r}')
    for rel_clean, target in links:
        _reserve_entry(stats, max_files)
        dst_path = dest_canon / rel_clean
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, dst_path)
    for rel_clean, _target in links:
        _resolve_in_copy(dest_canon, rel_clean)

    # Verify self-containment: no .git pointer file, no commondir/gitdir/alternates.
    dest_git = dest_canon / '.git'
    if not dest_git.is_dir() or dest_git.is_symlink():
        raise Failed('disposable copy blocked: .git is not a self-contained directory')
    for forbidden in ('commondir', 'gitdir', 'objects/info/alternates'):
        if os.path.lexists(dest_git / forbidden):
            raise Failed(f'disposable copy blocked: unexpected Git pointer {forbidden} in copy')

    # Verify exact frozen dirty/staged snapshot fidelity against live source.
    source_after = _scope_digest(repo_canon, scope_options, env)
    if source_after != source_scope:
        raise Failed('disposable copy blocked: live repository changed during copy')
    dest_scope = _scope_digest(dest_canon, scope_options, env)
    if dest_scope != source_scope:
        raise Failed(
            f'disposable copy blocked: copy snapshot {dest_scope[:12]} does not match '
            f'live snapshot {source_scope[:12]}'
        )

    _check_operation(git_dir)
    if manifest != _metadata_manifest(git_dir, common_dir, max_files):
        raise Failed(_METADATA_CHANGED)

    if stats['cloned_files'] and stats['copied_files']:
        copy_mode = 'mixed'
    elif stats['cloned_files']:
        copy_mode = 'apfs-clonefile'
    else:
        copy_mode = 'bounded-copy'

    return DisposableCopy(
        path=dest_canon,
        source_repo=repo_canon,
        scope_digest=dest_scope,
        copy_mode=copy_mode,
        cloned_files=stats['cloned_files'],
        copied_files=stats['copied_files'],
        copied_bytes=stats['copied_bytes'],
        total_files=stats['total_files'],
        limitations=stats['limitations'],
    )
