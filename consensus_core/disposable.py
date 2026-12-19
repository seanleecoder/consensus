"""Opt-in private disposable repository copies for write-requiring tests.

Uses Darwin APFS copy-on-write (clonefile(2)) where available and falls back to
bounded ordinary file copying otherwise. Every copy is bound to the frozen
dirty/staged snapshot (integrity.scope_digest), excludes gitignored/unrelated
data, avoids symlinks or Git pointers back to the live tree, reports actual cwd
and copy limitations, and blocks (raises Failed) if fidelity cannot be verified.
"""
from __future__ import annotations

import ctypes
import errno
import os
from pathlib import Path
import shutil
import stat
import tempfile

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
    if stats['total_files'] >= max_files:
        raise Failed(f'disposable copy exceeded bounded file count limit ({max_files})')
    st = os.lstat(src)
    if not stat.S_ISREG(st.st_mode):
        raise Failed(f'disposable copy cannot safely copy non-regular file {src}')
    dst.parent.mkdir(parents=True, exist_ok=True)
    if allow_clone and _darwin_clonefile(src, dst):
        stats['cloned_files'] += 1
        stats['total_files'] += 1
        return
    if allow_clone and platform_policy.is_darwin() and not stats['clone_fallback_noted']:
        stats['clone_fallback_noted'] = True
        stats['limitations'].append('APFS copy-on-write unavailable for destination; used bounded ordinary copy')
    remaining = max_bytes - stats['copied_bytes']
    copied = _copy_regular_bounded(src, dst, st, remaining_bytes=remaining)
    stats['copied_files'] += 1
    stats['copied_bytes'] += copied
    stats['total_files'] += 1


def _copy_tree_regular(src_root: Path, dst_root: Path, stats: dict, *, allow_clone: bool,
                       max_bytes: int, max_files: int, skip_names: frozenset[str] = frozenset()) -> None:
    """Copy a directory tree of regular files (no symlinks) with CoW or bounded fallback."""
    if not src_root.exists():
        return
    for directory, dirs, files in os.walk(src_root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in skip_names)
        rel_dir = Path(directory).relative_to(src_root)
        target_dir = dst_root / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in sorted(files):
            if name in skip_names:
                continue
            src_path = Path(directory) / name
            st = os.lstat(src_path)
            if stat.S_ISLNK(st.st_mode):
                raise Failed(f'disposable copy refused symlink inside Git metadata: {src_path}')
            if not stat.S_ISREG(st.st_mode):
                raise Failed(f'disposable copy refused special file inside Git metadata: {src_path}')
            _copy_file_cow_or_bounded(
                src_path, target_dir / name, stats,
                allow_clone=allow_clone, max_bytes=max_bytes, max_files=max_files,
            )


def _check_relative_symlink_within_repo(repo_canon: Path, rel_path: Path, link_target: str) -> None:
    """Ensure a symlink stays strictly inside repo_canon and never points back to live trees."""
    if os.path.isabs(link_target):
        raise Failed(
            f'disposable copy blocked: symlink {rel_path.as_posix()!r} uses absolute target '
            f'{link_target!r} (would link outside disposable copy)'
        )
    # Check lexical resolution relative to the symlink's parent inside repo_canon.
    resolved = Path(os.path.normpath(str((repo_canon / rel_path).parent / link_target)))
    if not platform_policy.path_within(resolved, repo_canon):
        raise Failed(
            f'disposable copy blocked: symlink {rel_path.as_posix()!r} -> {link_target!r} '
            'escapes the repository root'
        )


def _materialize_self_contained_git(repo_canon: Path, dest_canon: Path, stats: dict, *,
                                    allow_clone: bool, max_bytes: int, max_files: int) -> None:
    """Create a self-contained dest/.git directory with no pointers back to the live repository."""
    git_dir_raw = integrity.git(repo_canon, 'rev-parse', '--path-format=absolute', '--git-dir').decode().strip()
    common_raw = integrity.git(repo_canon, 'rev-parse', '--path-format=absolute', '--git-common-dir').decode().strip()
    git_dir = platform_policy.canonical_path(git_dir_raw)
    common_dir = platform_policy.canonical_path(common_raw)

    alternates = common_dir / 'objects/info/alternates'
    if alternates.exists() or alternates.is_symlink():
        raise Failed(
            'disposable copy blocked: repository uses objects/info/alternates; '
            'cannot guarantee self-contained fidelity without pointers back to live object stores'
        )

    dest_git = dest_canon / '.git'
    dest_git.mkdir(parents=True, exist_ok=False)

    # Copy shared object store and refs from common_dir (never worktrees/, hooks/, or live config).
    for subdir in ('objects', 'refs'):
        src_sub = common_dir / subdir
        if src_sub.is_dir():
            _copy_tree_regular(
                src_sub, dest_git / subdir, stats,
                allow_clone=allow_clone, max_bytes=max_bytes, max_files=max_files,
                skip_names=frozenset({'alternates'}),
            )
    for meta_file in ('packed-refs', 'HEAD'):
        src_file = (git_dir / meta_file) if meta_file == 'HEAD' else (common_dir / meta_file)
        if src_file.is_file() and not src_file.is_symlink():
            _copy_file_cow_or_bounded(
                src_file, dest_git / meta_file, stats,
                allow_clone=allow_clone, max_bytes=max_bytes, max_files=max_files,
            )
    # Copy per-worktree staged index and optional exclude rules from git_dir/common_dir.
    index_file = git_dir / 'index'
    if index_file.is_file() and not index_file.is_symlink():
        _copy_file_cow_or_bounded(
            index_file, dest_git / 'index', stats,
            allow_clone=allow_clone, max_bytes=max_bytes, max_files=max_files,
        )
    exclude_file = common_dir / 'info/exclude'
    if exclude_file.is_file() and not exclude_file.is_symlink():
        _copy_file_cow_or_bounded(
            exclude_file, dest_git / 'info/exclude', stats,
            allow_clone=allow_clone, max_bytes=max_bytes, max_files=max_files,
        )

    # Minimal clean config: zero live remotes, zero core.worktree, zero hooksPath.
    ci = platform_policy.volume_case_insensitive(dest_canon) is True
    (dest_git / 'config').write_text(
        '[core]\n'
        '\trepositoryformatversion = 0\n'
        '\tfilemode = true\n'
        '\tbare = false\n'
        f'\tignorecase = {"true" if ci else "false"}\n'
    )


class DisposableCopy:
    """Handle for a private disposable repository copy with explicit cleanup and reporting."""

    def __init__(self, *, path: Path, source_repo: Path, scope_digest: str, copy_mode: str,
                 cloned_files: int, copied_files: int, copied_bytes: int, total_files: int,
                 limitations: list[str], owns_parent: Path | None = None):
        self.path = path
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
            'cwd': str(self.path),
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
        self._cleaned = True
        target = self._owns_parent if self._owns_parent is not None else self.path
        if target.exists():
            shutil.rmtree(target)

    def __enter__(self) -> 'DisposableCopy':
        return self

    def __exit__(self, *_exc) -> None:
        self.cleanup()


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
    (exact integrity.scope_digest equality) cannot be established.
    """
    repo_canon = platform_policy.canonical_path(repo)
    if not repo_canon.is_dir():
        raise Failed(f'disposable copy source is not a directory: {repo}')

    source_scope = integrity.scope_digest({'repo': str(repo_canon), 'base_sha': base_sha})
    if expected_scope is not None and source_scope != expected_scope:
        raise Failed(
            f'disposable copy blocked: repository snapshot {source_scope[:12]} does not match '
            f'expected frozen scope {expected_scope[:12]}'
        )

    # Refuse repositories with initialized submodules (gitdir pointers cannot be safely cloned flat).
    staged_raw = integrity.git(repo_canon, 'ls-files', '--stage', '-z')
    submodules = list(integrity.initialized_gitlinks(repo_canon, staged_raw))
    if submodules:
        raise Failed(
            'disposable copy blocked: initialized submodules are present '
            f'({", ".join(sorted(submodules))}); fidelity without live Git pointers cannot be established'
        )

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
        if platform_policy.paths_overlap(dest_canon, repo_canon):
            raise Failed(f'disposable copy destination {destination} must not overlap live repository {repo}')
        if dest_canon.exists():
            raise Failed(f'disposable copy destination already exists: {destination}')

    stats = {
        'cloned_files': 0,
        'copied_files': 0,
        'copied_bytes': 0,
        'total_files': 0,
        'clone_fallback_noted': False,
        'limitations': [],
    }
    try:
        dest_canon.mkdir(parents=True, exist_ok=False)
        _materialize_self_contained_git(
            repo_canon, dest_canon, stats,
            allow_clone=allow_clone, max_bytes=max_bytes, max_files=max_files,
        )

        # Copy ONLY tracked + non-ignored untracked entries (excludes gitignored/unrelated data).
        for rel_str in dict.fromkeys(integrity.repository_entries(repo_canon)):
            rel_clean = rel_str.rstrip('/')
            src_path = repo_canon / rel_clean
            dst_path = dest_canon / rel_clean
            st = os.lstat(src_path)
            if stat.S_ISLNK(st.st_mode):
                target = os.readlink(src_path)
                _check_relative_symlink_within_repo(repo_canon, Path(rel_clean), target)
                dst_path.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(target, dst_path)
                stats['total_files'] += 1
            elif stat.S_ISDIR(st.st_mode):
                if os.path.lexists(src_path / '.git'):
                    raise Failed(
                        f'disposable copy blocked: nested Git repository {rel_clean!r} '
                        'cannot be copied without risking live pointers'
                    )
                dst_path.mkdir(parents=True, exist_ok=True)
            elif stat.S_ISREG(st.st_mode):
                _copy_file_cow_or_bounded(
                    src_path, dst_path, stats,
                    allow_clone=allow_clone, max_bytes=max_bytes, max_files=max_files,
                )
            else:
                raise Failed(f'disposable copy blocked: unsupported special file {rel_clean!r}')

        # Verify self-containment: no .git pointer file, no commondir/gitdir/alternates.
        dest_git = dest_canon / '.git'
        if not dest_git.is_dir() or dest_git.is_symlink():
            raise Failed('disposable copy blocked: .git is not a self-contained directory')
        for forbidden in ('commondir', 'gitdir', 'objects/info/alternates'):
            if os.path.lexists(dest_git / forbidden):
                raise Failed(f'disposable copy blocked: unexpected Git pointer {forbidden} in copy')

        # Verify exact frozen dirty/staged snapshot fidelity against live source.
        source_after = integrity.scope_digest({'repo': str(repo_canon), 'base_sha': base_sha})
        if source_after != source_scope:
            raise Failed('disposable copy blocked: live repository changed during copy')
        dest_scope = integrity.scope_digest({'repo': str(dest_canon), 'base_sha': base_sha})
        if dest_scope != source_scope:
            raise Failed(
                f'disposable copy blocked: copy snapshot {dest_scope[:12]} does not match '
                f'live snapshot {source_scope[:12]}'
            )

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
            owns_parent=owns_parent,
        )
    except BaseException:
        cleanup_target = owns_parent if owns_parent is not None else dest_canon
        if cleanup_target.exists():
            shutil.rmtree(cleanup_target, ignore_errors=True)
        raise
