"""Explicit platform policy and filesystem-identity path helpers.

Policies describe what each provider adapter configures per role, phase and platform
without equating Darwin, an available CLI flag or a permission mode with effective
isolation. Path helpers combine normalized paths with filesystem identity (st_dev,
st_ino) and ancestor comparisons so case-insensitive APFS volumes, /private aliases
and symlinked roots stay consistent without global case folding on case-sensitive
volumes.
"""
import ctypes
import errno
import fcntl
import os
from pathlib import Path
import stat
import sys
import unicodedata

from .config import AGY_DRIVER_MODES, AGY_MODES, DRIVERS, PROVIDERS

WORKFLOW_STATES = ('advertised', 'observed', 'qualified', 'blocked')
_DARWIN_F_GETPATH_SIZE = 1024  # macOS MAXPATHLEN and CPython 3.11-3.13 fcntl bytes buffer cap.
_DARWIN_PC_CASE_SENSITIVE = 11  # _PC_CASE_SENSITIVE in Darwin <sys/unistd.h>
_LIBC = None


AGY_DRIVER_DISCOVERY_PHASES = ('review', 'respond-discover')


def agy_driver_phases():
    """Map config.AGY_DRIVER_MODES to workflow phase names so CLI and policy share one source."""
    phases = []
    for mode in AGY_DRIVER_MODES:
        if mode == 'respond':
            phases.extend(('respond-candidate-only', 'respond-discover'))
        else:
            phases.append(mode)
    return tuple(phases)


def is_android(platform_name=None, *, has_android_api=None):
    if platform_name is None:
        name = sys.platform
        api = hasattr(sys, 'getandroidapilevel') if has_android_api is None else has_android_api
        return name == 'android' or bool(api)
    if has_android_api is not None:
        return platform_name == 'android' or bool(has_android_api)
    return platform_name == 'android'


def is_darwin(platform_name=None):
    return (sys.platform if platform_name is None else platform_name) == 'darwin'


def platform_kind(platform_name=None, *, has_android_api=None):
    if is_android(platform_name, has_android_api=has_android_api):
        return 'android'
    name = sys.platform if platform_name is None else platform_name
    if name == 'darwin':
        return 'darwin'
    if name.startswith('linux'):
        return 'linux'
    return name


def android_guidance_applicable(platform_name=None, *, has_android_api=None):
    """Android/Termux-specific runtime guidance applies only on Android."""
    return is_android(platform_name, has_android_api=has_android_api)


def _libc():
    global _LIBC
    if _LIBC is None:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.pathconf.argtypes = [ctypes.c_char_p, ctypes.c_int]
        libc.pathconf.restype = ctypes.c_long
        _LIBC = libc
    return _LIBC


def _darwin_f_getpath(path):
    """On Darwin, return the kernel's canonical on-disk path for an existing directory or
    single-link regular file, or None. Uses a 1024-byte buffer compatible with Python 3.11+."""
    if not is_darwin() or not hasattr(fcntl, 'F_GETPATH'):
        return None
    flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        raw = fcntl.fcntl(fd, fcntl.F_GETPATH, b'\0' * _DARWIN_F_GETPATH_SIZE)
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)
    text = os.fsdecode(raw.split(b'\0', 1)[0])
    return Path(text) if text else None


def _canonical_entry_name(parent_dir, requested_name, target_stat):
    """Preserve requested_name for a multiply-linked file; replace an alias spelling only when
    parent_dir has a unique entry matching both the alias spelling and filesystem identity."""
    try:
        entries = list(os.scandir(parent_dir))
    except OSError:
        return requested_name
    for entry in entries:
        if entry.name == requested_name:
            return requested_name
    if volume_case_insensitive(parent_dir) is not True:
        return requested_name
    norm = (lambda text: unicodedata.normalize('NFD', text).casefold()) if is_darwin() else str.casefold
    wanted = norm(requested_name)
    matches = []
    for entry in entries:
        if norm(entry.name) != wanted:
            continue
        try:
            entry_stat = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if os.path.samestat(entry_stat, target_stat):
            matches.append(entry.name)
    return matches[0] if len(matches) == 1 else requested_name


def existing_anchor(path):
    """Return (deepest_existing_ancestor, missing_tail_parts, ancestor_stat) for a resolved path.

    Missing descendants walk upward to their deepest existing parent. Non-absence errors
    (such as EACCES or ELOOP) propagate so callers reject ambiguous placement.
    """
    current = Path(path)
    tail = []
    while True:
        try:
            info = os.stat(current)
            return current, tuple(reversed(tail)), info
        except OSError as error:
            if error.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG):
                raise
            parent = current.parent
            if parent == current:
                raise
            tail.append(current.name)
            current = parent


def canonical_path(path, *, strict=False):
    """Expand and resolve path, canonicalizing on-disk spelling on Darwin when readable.

    Limits F_GETPATH to directories and single-link regular files: never opens FIFOs,
    sockets or devices, and never lets a different hard link replace the selected entry.
    """
    resolved = Path(path).expanduser().resolve(strict=strict)
    if not is_darwin():
        return resolved
    try:
        anchor, tail, info = existing_anchor(resolved)
    except OSError:
        return resolved
    if stat.S_ISDIR(info.st_mode):
        canonical = _darwin_f_getpath(anchor)
    elif stat.S_ISREG(info.st_mode):
        if info.st_nlink <= 1:
            canonical = _darwin_f_getpath(anchor)
        else:
            parent_canon = _darwin_f_getpath(anchor.parent) if anchor.parent != anchor else anchor
            parent_dir = parent_canon or anchor.parent
            name = _canonical_entry_name(parent_dir, anchor.name, info)
            canonical = parent_dir / name if anchor.parent != anchor else parent_dir
    else:
        # Special files (FIFO, socket, device): canonicalize parent directory only, never open leaf.
        parent_canon = _darwin_f_getpath(anchor.parent) if anchor.parent != anchor else None
        canonical = (parent_canon / anchor.name) if parent_canon is not None else None
    if canonical is None:
        return resolved
    return canonical.joinpath(*tail) if tail else canonical


def volume_case_insensitive(path):
    """True if path's volume is case-insensitive, False if case-sensitive, None if unknown."""
    target = Path(path)
    if is_darwin():
        try:
            result = _libc().pathconf(os.fsencode(target), _DARWIN_PC_CASE_SENSITIVE)
        except OSError:
            result = -1
        if result == 0:
            return True
        if result == 1:
            return False
    # Probe existing case-bearing name without creating files or mutating state.
    probe = target
    while True:
        name = probe.name
        swapped = name.swapcase() if name and any('a' <= c.lower() <= 'z' for c in name) else ''
        if swapped and swapped != name:
            sibling = probe.with_name(swapped)
            try:
                return os.path.samefile(probe, sibling)
            except FileNotFoundError:
                return False
            except OSError:
                return None
        if probe.parent == probe:
            return False if sys.platform.startswith(('linux', 'android')) else None
        probe = probe.parent


def _tail_matches(child_tail, parent_tail, *, case_insensitive):
    if len(child_tail) < len(parent_tail):
        return False
    prefix = child_tail[:len(parent_tail)]
    if prefix == parent_tail:
        return True
    if not case_insensitive:
        return False
    norm = (lambda text: unicodedata.normalize('NFD', text).casefold()) if is_darwin() else str.casefold
    return all(norm(a) == norm(b) for a, b in zip(prefix, parent_tail, strict=True))


def path_within(child, parent, *, conservative=False):
    """Whether child equals or lies inside parent by normalized path or filesystem identity.

    Accounts for symlinks, /private aliases, case-insensitive volumes and missing
    descendants via their existing parents without global case folding on case-sensitive
    volumes. Non-absence OS errors propagate so ambiguous placement is refused.
    """
    child_real = Path(child).expanduser().resolve()
    parent_real = Path(parent).expanduser().resolve()
    if child_real.is_relative_to(parent_real):
        return True
    try:
        parent_stat = os.stat(parent_real)
    except OSError as error:
        if error.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG):
            raise
        parent_stat = None
    if parent_stat is not None:
        current = child_real
        while True:
            try:
                info = os.stat(current)
            except OSError as error:
                if error.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG):
                    raise
            else:
                if os.path.samestat(info, parent_stat):
                    return True
            if current.parent == current:
                return False
            current = current.parent
    # Parent does not exist on disk yet (nor under any volume alias, or os.stat would have succeeded).
    p_anc, p_tail, p_stat = existing_anchor(parent_real)
    c_anc, c_tail, c_stat = existing_anchor(child_real)
    if not c_tail:
        return False  # Child exists on disk while parent does not exist under any alias.
    if os.path.samestat(c_stat, p_stat):
        ci = volume_case_insensitive(p_anc)
        return _tail_matches(c_tail, p_tail, case_insensitive=(ci is True or (ci is None and conservative)))
    return False


def same_location(first, second, *, conservative=False):
    """Whether first and second denote the same location by path or filesystem identity."""
    return (path_within(first, second, conservative=conservative)
            and path_within(second, first, conservative=conservative))


def paths_overlap(first, second, *, conservative=True):
    """Whether either path equals or contains the other."""
    return (path_within(first, second, conservative=conservative)
            or path_within(second, first, conservative=conservative))


def relative_within(child, parent):
    """Return child's relative Path under parent, tolerating /private and case-alias prefixes."""
    child_real = Path(child).expanduser().resolve()
    parent_real = Path(parent).expanduser().resolve()
    if child_real.is_relative_to(parent_real):
        return child_real.relative_to(parent_real)
    try:
        parent_stat = os.stat(parent_real)
    except OSError as error:
        if error.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG):
            raise
        parent_stat = None
    if parent_stat is not None:
        current, tail = child_real, []
        while True:
            try:
                info = os.stat(current)
            except OSError as error:
                if error.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG):
                    raise
            else:
                if os.path.samestat(info, parent_stat):
                    return Path(*reversed(tail)) if tail else Path('.')
            if current.parent == current:
                break
            tail.append(current.name)
            current = current.parent
    else:
        p_anc, p_tail, p_stat = existing_anchor(parent_real)
        c_anc, c_tail, c_stat = existing_anchor(child_real)
        if c_tail and os.path.samestat(c_stat, p_stat):
            ci = volume_case_insensitive(p_anc)
            if _tail_matches(c_tail, p_tail, case_insensitive=(ci is True)):
                rest = c_tail[len(p_tail):]
                return Path(*rest) if rest else Path('.')
    raise ValueError(f'{child} is not within {parent}')


def exact_directory_entry(parent_dir, name):
    """True only when parent_dir contains an entry with the exact filename `name`.

    Prevents case-insensitive or Unicode-normalizing filesystems from accepting a
    different spelling (for example readme.md matching README.md) as a fresh anchor.
    """
    with os.scandir(parent_dir) as entries:
        return any(entry.name == name for entry in entries)


def codex_sandbox_args(phase, *, platform_name=None):
    """Explicit Codex CLI sandbox/approval arguments for phase.

    Preserves current behavior on every platform until a Darwin named profile is
    separately qualified against live gates.
    """
    _ = phase, platform_name
    return ['-c', 'sandbox_mode="read-only"', '-c', 'approval_policy="never"']


def provider_policy(provider, phase, *, role='counterpart', platform_name=None, verify=False, static_only=False):
    """Explicit policy descriptor for one (provider, role, phase, platform) combination.

    Never equates Darwin, an advertised flag or a permission mode with effective isolation.
    """
    plat = platform_kind(platform_name)
    if provider not in PROVIDERS:
        raise ValueError(f'unknown provider: {provider!r}')
    if role not in ('driver', 'counterpart'):
        raise ValueError(f'unknown role: {role!r}')
    notes = []
    if role == 'driver':
        if provider not in DRIVERS:
            return {
                'provider': provider, 'role': role, 'phase': phase, 'platform': plat,
                'supported': False, 'workflow_status': 'blocked',
                'isolation_mechanism': 'none', 'isolation_enforcement': 'none',
                'blocked_reason': f'{provider} is not registered as a driver', 'notes': notes,
            }
        if provider == 'antigravity':
            if phase in AGY_DRIVER_DISCOVERY_PHASES:
                return {
                    'provider': provider, 'role': role, 'phase': phase, 'platform': plat,
                    'supported': True, 'workflow_status': 'advertised',
                    'isolation_mechanism': 'agy-read-only-agent-explicit-read-grants-backstop',
                    'isolation_enforcement': 'unverified-cli-sandbox',
                    'blocked_reason': None,
                    'notes': [
                        'Driver-side discovery runs headless agy blind review and listing with explicit '
                        'read grants and CONSENSUS_COUNTERPART recursion refusal; read-only isolation is '
                        'only qualified on builds that passed the read-only live gates.',
                    ],
                }
            if phase in agy_driver_phases():
                return {
                    'provider': provider, 'role': role, 'phase': phase, 'platform': plat,
                    'supported': True, 'workflow_status': 'advertised',
                    'isolation_mechanism': 'outer-driver-no-headless-agy',
                    'isolation_enforcement': 'detection-tripwire-only',
                    'blocked_reason': None,
                    'notes': ['Explicit --driver antigravity --with claude|codex|grok skips headless agy; '
                              'interactive orchestration still requires live qualification per peer.'],
                }
            return {
                'provider': provider, 'role': role, 'phase': phase, 'platform': plat,
                'supported': False, 'workflow_status': 'blocked',
                'isolation_mechanism': 'none',
                'isolation_enforcement': 'none',
                'blocked_reason': f'unsupported Antigravity driver phase: {phase}',
                'notes': notes,
            }
        if provider == 'grok':
            if plat == 'android':
                notes.append('Android requires the guarded Grok text wrapper; direct ELF agent-host is refused.')
            return {
                'provider': provider, 'role': role, 'phase': phase, 'platform': plat,
                'supported': True, 'workflow_status': 'advertised',
                'isolation_mechanism': 'prompted-read-only-no-shell' if phase in ('native-review', 'inventory')
                                       else 'outer-driver',
                'isolation_enforcement': 'read-only-tools-only' if phase in ('native-review', 'inventory')
                                         else 'detection-tripwire-only',
                'blocked_reason': None, 'notes': notes,
            }
        return {
            'provider': provider, 'role': role, 'phase': phase, 'platform': plat,
            'supported': True, 'workflow_status': 'advertised',
            'isolation_mechanism': 'native-review-cli' if phase == 'native-review' else 'outer-driver',
            'isolation_enforcement': 'detection-tripwire-only',
            'blocked_reason': None, 'notes': notes,
        }

    # Counterpart role policies.
    if provider == 'codex':
        enforced = 'not-enforced-on-platform' if plat == 'android' else 'unverified-cli-sandbox'
        if plat == 'android':
            notes.append('Codex sandbox_mode="read-only" is not enforced on Termux; tripwire detects changes only.')
        elif plat == 'darwin':
            notes.append('Darwin native Codex sandbox enforcement is not yet gate-qualified for consensus exec/resume.')
        return {
            'provider': provider, 'role': role, 'phase': phase, 'platform': plat,
            'supported': True, 'workflow_status': 'advertised',
            'isolation_mechanism': 'codex-read-only-never-approve',
            'isolation_enforcement': enforced,
            'blocked_reason': None, 'notes': notes,
        }
    if provider == 'claude':
        if verify and phase in ('assess', 'ask', 'review'):
            mech, enf = 'claude-dontAsk-bash-allowlisted-env', 'detection-tripwire-only'
            if plat == 'darwin':
                notes.append('Verified Claude turns currently grant unrestricted Bash; Mac native Bash sandboxing '
                             'remains unverified until separately gated.')
        elif phase == 'native-review':
            mech, enf = 'claude-code-review-git-read-allowlist', 'unverified-cli-sandbox'
        else:
            mech, enf = 'claude-dontAsk-read-only-tools-allowlisted-env', 'read-only-tools-only'
        return {
            'provider': provider, 'role': role, 'phase': phase, 'platform': plat,
            'supported': True, 'workflow_status': 'advertised',
            'isolation_mechanism': mech, 'isolation_enforcement': enf,
            'blocked_reason': None, 'notes': notes,
        }
    if provider == 'grok':
        if plat == 'android':
            notes.append('Android requires the guarded Grok text wrapper (GROK_SANDBOX=off); ELF is refused.')
        elif plat == 'darwin':
            notes.append('Grok currently runs with GROK_SANDBOX=off; Darwin --sandbox profile is not yet gated.')
        if verify and phase in ('assess', 'ask', 'review'):
            mech, enf = 'grok-shell-always-approve-deny-rules-staging', 'detection-tripwire-only'
        else:
            mech, enf = 'grok-read-only-no-shell-deny-rules-staging', 'read-only-tools-only'
        return {
            'provider': provider, 'role': role, 'phase': phase, 'platform': plat,
            'supported': True, 'workflow_status': 'advertised',
            'isolation_mechanism': mech, 'isolation_enforcement': enf,
            'blocked_reason': None, 'notes': notes,
        }
    # Antigravity counterpart.
    if verify:
        if plat == 'android':
            return {
                'provider': provider, 'role': role, 'phase': phase, 'platform': plat,
                'supported': True, 'workflow_status': 'blocked',
                'isolation_mechanism': 'termux-seccomp-notif-broker',
                'isolation_enforcement': 'enforced-by-qualified-broker',
                'blocked_reason': 'Requires matching Termux qualification receipt for this agy build and workflow.',
                'notes': ['Only qualified Android/AArch64 Termux runtimes admit verified Antigravity workflows.'],
            }
        return {
            'provider': provider, 'role': role, 'phase': phase, 'platform': plat,
            'supported': False, 'workflow_status': 'blocked',
            'isolation_mechanism': 'unqualified-native-verification',
            'isolation_enforcement': 'none',
            'blocked_reason': (
                f'Antigravity verified workflows have no qualified backend on {plat}; '
                'native macOS verification stays blocked (agy --conversation does not switch '
                'from read-only to run_command and agy --sandbox does not block external file reads).'
                if plat == 'darwin' else
                f'Antigravity verified workflows have no qualified backend on {plat}; '
                'native verification requires separate containment and capture gates.'
            ),
            'notes': ['Do not use the Android seccomp broker on Darwin or downgrade silently to static-only.'],
        }
    if phase == 'respond' and not static_only:
        return {
            'provider': provider, 'role': role, 'phase': phase, 'platform': plat,
            'supported': False, 'workflow_status': 'blocked',
            'isolation_mechanism': 'none', 'isolation_enforcement': 'none',
            'blocked_reason': 'Antigravity respond requires --static-only or a qualified --verify backend.',
            'notes': notes,
        }
    return {
        'provider': provider, 'role': role, 'phase': phase, 'platform': plat,
        'supported': phase in (*AGY_MODES, 'native-review', 'inventory', 'assess', 'ask'),
        'workflow_status': 'advertised',
        'isolation_mechanism': 'agy-read-only-agent-explicit-read-grants-backstop',
        'isolation_enforcement': 'unverified-cli-sandbox',
        'blocked_reason': None,
        'notes': ['Read-only isolation is only qualified on builds that passed the read-only live gates.'],
    }
