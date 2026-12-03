"""Android/AArch64 probe launcher with a seccomp user-notification broker.

The launcher forks the probe. The probe lowers its limits, sets no_new_privs, installs one seccomp
filter and execs the fixed argv. Path-taking system calls then wait in the kernel while the launcher,
acting as broker, decides them. Opens run in the broker with openat2 beneath a granted root, refusing
symlinks and magic links, and the broker injects the descriptor (SECCOMP_IOCTL_NOTIF_ADDFD), so the
kernel never reads the probe's path again. Writes are confined to private scratch and also run in the
broker. Read-only metadata calls are checked and then continued: the probe cannot create threads or
processes, so a path it passed cannot change while it waits. Landlock is not used.

The policy and resolver are pure and importable anywhere; platform checks happen in native().
"""
import ctypes
import errno
import json
import os
import resource
import select
import signal
import struct
import sys

OUTPUT_LIMIT = 128 * 1024
CPU_LIMIT = 12
MAX_HOPS = 40
PATH_MAX = 4096
# Linux AArch64 UAPI system call numbers.
ALLOWED = (
    17, 23, 24, 25, 32, 44, 46, 50, 57,             # cwd, fd, locks, fstatfs, ftruncate, fchdir, close
    61, 62, 63, 64, 65, 66, 67, 68, 69, 70, 72, 73,  # getdents, seek, file I/O and poll
    80, 82, 83, 93, 94, 96, 98, 99,                  # fstat, sync, exit, futex
    101, 102, 103, 113, 114, 115, 120, 121, 124, 132, 134, 135,  # clocks, scheduler queries, signals
    139, 148, 153, 155, 156, 160, 163, 165, 167,      # process-local/runtime queries
    169, 172, 173, 174, 175, 176, 177, 178, 179,      # time, IDs, sysinfo
    214, 215, 216, 222, 226, 227, 233,                # memory management
    278, 283, 436, 449,                               # random, membarrier, close_range, futex_waitv
)
NOTIFIED = {34: 'mkdirat', 35: 'unlinkat', 38: 'renameat', 43: 'statfs', 45: 'truncate', 48: 'faccessat',
            49: 'chdir', 56: 'openat', 78: 'readlinkat', 79: 'newfstatat', 221: 'execve', 276: 'renameat2',
            291: 'statx', 439: 'faccessat2'}
FATAL = (154, 157, 220, 435)  # setpgid, setsid, clone, clone3
PRLIMIT64, SECCOMP, PROCESS_VM_READV, RENAMEAT2 = 261, 277, 270, 276
IOCTL = 29
PIDFD_OPEN, OPENAT2, PIDFD_GETFD = 434, 437, 438  # Shared across architectures.
AUDIT_ARCH_AARCH64 = 0xc00000b7
RET_KILL_PROCESS, RET_ERRNO, RET_USER_NOTIF, RET_ALLOW = 0x80000000, 0x00050000, 0x7fc00000, 0x7fff0000
FILTER_FLAG_NEW_LISTENER = 1 << 3
NOTIF_RECV, NOTIF_SEND, NOTIF_ID_VALID, NOTIF_ADDFD = 0xc0502100, 0xc0182101, 0x40082102, 0x40182103
NOTIF_SIZES = (80, 24, 64)  # struct seccomp_notif, seccomp_notif_resp, seccomp_data
RESP_FLAG_CONTINUE, ADDFD_FLAG_SEND = 1, 2
RESOLVE_NO_MAGICLINKS, RESOLVE_NO_SYMLINKS, RESOLVE_BENEATH = 0x02, 0x04, 0x08
CONFINED = RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_MAGICLINKS
AT_FDCWD, AT_SYMLINK_NOFOLLOW, AT_REMOVEDIR, AT_EMPTY_PATH = -100, 0x100, 0x200, 0x1000
# AArch64 open flags as the probe passes them, and the host flag each becomes in the broker.
O_ACCMODE, O_RDONLY, O_CREAT, O_EXCL, O_TRUNC = 0o3, 0, 0o100, 0o200, 0o1000
O_DIRECTORY, O_NOFOLLOW, O_CLOEXEC, O_PATH, O_TMPFILE = 0o40000, 0o100000, 0o2000000, 0o10000000, 0o20000000
HOST_FLAGS = {0o1: 'O_WRONLY', 0o2: 'O_RDWR', O_CREAT: 'O_CREAT', O_EXCL: 'O_EXCL', 0o400: 'O_NOCTTY',
              O_TRUNC: 'O_TRUNC', 0o2000: 'O_APPEND', 0o4000: 'O_NONBLOCK', 0o10000: 'O_DSYNC',
              O_DIRECTORY: 'O_DIRECTORY', O_NOFOLLOW: 'O_NOFOLLOW', 0o200000: 'O_DIRECT',
              0o1000000: 'O_NOATIME', O_CLOEXEC: 'O_CLOEXEC', O_PATH: 'O_PATH'}
CONTINUE = ('continue',)


class Filter(ctypes.Structure):
    _fields_ = [('code', ctypes.c_uint16), ('jt', ctypes.c_uint8),
                ('jf', ctypes.c_uint8), ('value', ctypes.c_uint32)]


class Program(ctypes.Structure):
    _fields_ = [('length', ctypes.c_ushort), ('filters', ctypes.POINTER(Filter))]


class OpenHow(ctypes.Structure):
    _fields_ = [('flags', ctypes.c_uint64), ('mode', ctypes.c_uint64), ('resolve', ctypes.c_uint64)]


class Iovec(ctypes.Structure):
    _fields_ = [('base', ctypes.c_void_p), ('length', ctypes.c_size_t)]


def failure(number, message=None):
    return OSError(number, message or os.strerror(number))


def checked(function, *args):
    value = function(*args)
    if value == -1:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return value


def program():
    """The probe's filter as (code, jt, jf, k): arch check, then kill, notify, allow or deny."""
    deny = RET_ERRNO | errno.EPERM
    # seccomp_data.arch = 4, .nr = 0, .args[0] = 16. Check the ABI before comparing syscall numbers.
    rules = [(0x20, 0, 0, 4), (0x15, 1, 0, AUDIT_ARCH_AARCH64), (0x06, 0, 0, RET_KILL_PROCESS), (0x20, 0, 0, 0),
             # prlimit64 is needed by Python/Bionic, but it may only address the caller (pid 0).
             (0x15, 0, 4, PRLIMIT64), (0x20, 0, 0, 16), (0x15, 0, 1, 0), (0x06, 0, 0, RET_ALLOW), (0x06, 0, 0, deny),
             # No ioctl is needed on the probe's non-terminal descriptors. ENOTTY lets Python
             # fall back to fcntl for descriptor inheritance without exposing filesystem ioctls.
             (0x15, 0, 1, IOCTL), (0x06, 0, 0, RET_ERRNO | errno.ENOTTY)]
    for numbers, action in ((FATAL, RET_KILL_PROCESS), (NOTIFIED, RET_USER_NOTIF), (ALLOWED, RET_ALLOW)):
        for number in numbers:
            rules.extend(((0x15, 0, 1, number), (0x06, 0, 0, action)))
    rules.append((0x06, 0, 0, deny))
    return rules


def host_flags(flags):
    """AArch64 open flags as this host's flags; bits the broker does not pass on are dropped."""
    value = 0
    for bit, name in HOST_FLAGS.items():
        if flags & bit:
            value |= getattr(os, name, 0)
    if flags & O_TMPFILE == O_TMPFILE:
        value |= getattr(os, 'O_TMPFILE', 0)
    return value


def writes(flags):
    if flags & O_PATH:
        return False  # O_PATH ignores every flag but O_DIRECTORY, O_NOFOLLOW and O_CLOEXEC.
    return flags & O_ACCMODE != O_RDONLY or bool(flags & (O_CREAT | O_TRUNC)) or flags & O_TMPFILE == O_TMPFILE


def parts(path):
    return [part for part in path.split('/') if part not in ('', '.')]


def joined(location):
    return '/' + '/'.join(location)


def inside(location, root):
    return list(location[:len(root)]) == list(root)


class Policy:
    """The grants and the resolver. Every intermediate location must lie in a grant or above one, so the
    resolver never walks unrelated directories; final access is checked by kind."""

    def __init__(self, grants, pid):
        self.pid = pid
        for path in (*grants['read'], *([grants['scratch']] if grants['scratch'] else []),
                     *(path for path, _ in grants['files']), grants['executable']):
            if not isinstance(path, str) or not path.startswith('/') or '..' in path.split('/') or path == '/':
                raise ValueError(f'invalid probe grant: {path!r}')
        self.read = [tuple(parts(path)) for path in grants['read']]
        self.scratch = tuple(parts(grants['scratch'])) if grants['scratch'] else None
        self.files = {tuple(parts(path)): bool(writable) for path, writable in grants['files']}
        for name in ('stat', 'maps'):
            self.files[('proc', str(pid), name)] = False
        self.executable = grants['executable']
        self.roots = [*self.read, *([self.scratch] if self.scratch else [])]
        self.grants = [*self.roots, *self.files]
        self.executed = False

    def visible(self, location):
        return any(inside(location, root) or inside(root, location) for root in self.grants)

    def walk(self, path, base, follow):
        """The symlink-free location path names, expanding links with readlink within MAX_HOPS.
        A missing final component is returned for the caller's open or create to report."""
        if path.endswith('/'):
            follow = True  # A trailing slash resolves a final link and names a directory.
        pending = parts(path)
        current = [] if path.startswith('/') else list(base)
        hops = 0
        while pending:
            name = pending.pop(0)
            if name == '..':
                current = current[:-1]
                continue
            if current == ['proc'] and name == 'self':
                name = str(self.pid)  # The broker's own /proc/self is never the probe's.
            elif current == ['proc'] and name == 'thread-self':
                raise failure(errno.EACCES)
            candidate = [*current, name]
            if not self.visible(candidate):
                raise failure(errno.EACCES)
            if not pending and not follow:
                return candidate
            try:
                target = os.readlink(joined(candidate))
            except OSError as error:
                if error.errno == errno.EINVAL:
                    current = candidate
                    continue
                if error.errno == errno.ENOENT and not pending:
                    return candidate
                raise
            hops += 1
            if hops > MAX_HOPS:
                raise failure(errno.ELOOP)
            if target.startswith('/'):
                current = []
            pending[:0] = parts(target)
        return current

    def target(self, location, write):
        """('file', path) for a single-file grant or ('root', root, relative path), else EACCES."""
        location = tuple(location)
        if location in self.files:
            if write and not self.files[location]:
                raise failure(errno.EACCES)
            return 'file', location
        roots = [self.scratch] if write else self.roots
        matches = [root for root in roots if root and inside(location, root)]
        if not matches:
            raise failure(errno.EACCES)
        root = max(matches, key=len)
        return 'root', root, '/'.join(location[len(root):]) or '.'

    def parent(self, path, base):
        """The scratch directory and final name of a path a write names, without following the name."""
        stripped = path.rstrip('/')
        head, slash, name = stripped.rpartition('/')
        if not stripped or name in ('.', '..'):
            raise failure(errno.EINVAL)
        directory = self.walk(head or ('/' if slash else '.'), base, True)
        if self.scratch is None or not inside(directory, self.scratch):
            raise failure(errno.EACCES)
        return self.target(directory, True), name + ('/' if path.endswith('/') else '')


def string_argument(path):
    if not path:
        raise failure(errno.ENOENT)
    return path


class Broker:
    """Decides one notification. Effects run only after confirm(), the NOTIF_ID_VALID check, passes."""

    def __init__(self, policy, libc=None, listener=None):
        self.policy, self.libc, self.listener = policy, libc, listener
        self.fds = {}
        try:
            for root in policy.roots:
                self.fds[root] = os.open(joined(root), os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
            for path in policy.files:
                if path[:-1] not in self.fds:
                    self.fds[path[:-1]] = os.open(joined(path[:-1]), os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError:
            self.close()
            raise
        self.notification = None

    def close(self):
        for fd in self.fds.values():
            os.close(fd)
        self.fds = {}

    def confirm(self):
        identifier = ctypes.c_uint64(self.notification)
        checked(self.libc.ioctl, self.listener, NOTIF_ID_VALID, ctypes.byref(identifier))

    def string(self, address):
        page, data = os.sysconf('SC_PAGESIZE'), b''
        while len(data) < PATH_MAX:
            start = address + len(data)
            size = min(page - start % page, PATH_MAX - len(data))
            chunk = ctypes.create_string_buffer(size)
            local, remote = Iovec(ctypes.addressof(chunk), size), Iovec(start, size)
            read = self.libc.syscall(PROCESS_VM_READV, self.policy.pid, ctypes.byref(local), 1,
                                     ctypes.byref(remote), 1, 0)
            if read <= 0:
                raise failure(errno.EFAULT)
            data += chunk.raw[:read]
            end = data.find(b'\0')
            if end >= 0:
                return os.fsdecode(data[:end])
        raise failure(errno.ENAMETOOLONG)

    def base(self, dirfd):
        dirfd = ctypes.c_int32(dirfd & 0xffffffff).value
        if dirfd != AT_FDCWD and dirfd < 0:
            raise failure(errno.EBADF)
        link = f'/proc/{self.policy.pid}/' + ('cwd' if dirfd == AT_FDCWD else f'fd/{dirfd}')
        try:
            location = os.readlink(link)
        except FileNotFoundError:
            raise failure(errno.EBADF) from None
        if not location.startswith('/'):
            raise failure(errno.ENOTDIR)
        return parts(location)

    def walk(self, dirfd, path, follow):
        return self.policy.walk(path, [] if path.startswith('/') else self.base(dirfd), follow)

    def open_target(self, target, flags, mode, trailing=''):
        flags = host_flags(flags) | os.O_CLOEXEC
        if target[0] == 'file':
            return openat2(self.libc, self.fds[target[1][:-1]], target[1][-1], flags, 0, CONFINED)
        return openat2(self.libc, self.fds[target[1]], target[2] + trailing, flags, mode, CONFINED)

    def open(self, dirfd, path, flags, mode):
        path = string_argument(path)
        follow = not flags & O_NOFOLLOW and flags & (O_CREAT | O_EXCL) != (O_CREAT | O_EXCL)
        target = self.policy.target(self.walk(dirfd, path, follow), writes(flags))
        creates = flags & O_CREAT or flags & O_TMPFILE == O_TMPFILE
        self.confirm()
        fd = self.open_target(target, flags, mode & 0o7777 if creates else 0, '/' if path.endswith('/') else '')
        return 'fd', fd, bool(flags & O_CLOEXEC)

    def metadata(self, dirfd, path, follow, empty=False):
        if not path and empty:
            self.confirm()
            return CONTINUE  # The call addresses a descriptor the broker already granted.
        self.walk(dirfd, string_argument(path), follow)
        self.confirm()
        return CONTINUE

    def scratch_parent(self, dirfd, path):
        path = string_argument(path)
        target, name = self.policy.parent(path, [] if path.startswith('/') else self.base(dirfd))
        return target, name

    def parent_fd(self, target):
        return self.open_target(target, O_PATH | O_DIRECTORY, 0)

    def decide(self, nr, args):
        name = NOTIFIED.get(nr)
        if name == 'openat':
            return self.open(args[0], self.string(args[1]), args[2], args[3])
        if name in ('newfstatat', 'statx', 'faccessat2'):
            flags = args[2] if name == 'statx' else args[3]
            return self.metadata(args[0], self.string(args[1]), not flags & AT_SYMLINK_NOFOLLOW,
                                 bool(flags & AT_EMPTY_PATH))
        if name == 'faccessat':
            return self.metadata(args[0], self.string(args[1]), True)
        if name == 'readlinkat':
            return self.metadata(args[0], self.string(args[1]), False, True)
        if name == 'statfs':
            return self.metadata(AT_FDCWD, self.string(args[0]), True)
        if name == 'chdir':
            path = string_argument(self.string(args[0]))
            location = self.walk(AT_FDCWD, path, True)
            if self.policy.target(location, False)[0] != 'root':
                raise failure(errno.EACCES)
            self.confirm()
            return CONTINUE
        if name == 'execve':
            path = self.string(args[0])
            if self.policy.executed or path != self.policy.executable:
                raise failure(errno.EACCES)
            self.policy.target(self.walk(AT_FDCWD, path, True), False)
            self.confirm()
            self.policy.executed = True
            return CONTINUE
        if name == 'truncate':
            length = ctypes.c_int64(args[1]).value
            if length < 0:
                raise failure(errno.EINVAL)
            if length > OUTPUT_LIMIT + 1:
                raise failure(errno.EFBIG)  # The probe's RLIMIT_FSIZE, which the broker does not share.
            _, fd, _ = self.open(AT_FDCWD, self.string(args[0]), 0o1, 0)
            try:
                os.ftruncate(fd, length)
            finally:
                os.close(fd)
            return 'value', 0
        if name in ('mkdirat', 'unlinkat'):
            flags = 0 if name == 'mkdirat' else args[2]
            if flags & ~AT_REMOVEDIR:
                raise failure(errno.EINVAL)
            try:
                target, entry = self.scratch_parent(args[0], self.string(args[1]))
            except OSError as error:
                if name == 'mkdirat' and error.errno == errno.EINVAL:
                    raise failure(errno.EEXIST) from None
                raise
            self.confirm()
            parent = self.parent_fd(target)
            try:
                if name == 'mkdirat':
                    os.mkdir(entry, args[2] & 0o7777, dir_fd=parent)
                elif flags & AT_REMOVEDIR:
                    os.rmdir(entry, dir_fd=parent)
                else:
                    os.unlink(entry, dir_fd=parent)
            finally:
                os.close(parent)
            return 'value', 0
        if name in ('renameat', 'renameat2'):
            flags = args[4] if name == 'renameat2' else 0
            old, old_name = self.scratch_parent(args[0], self.string(args[1]))
            new, new_name = self.scratch_parent(args[2], self.string(args[3]))
            self.confirm()
            source = self.parent_fd(old)
            try:
                destination = self.parent_fd(new)
                try:
                    if flags:
                        checked(self.libc.syscall, RENAMEAT2, source, os.fsencode(old_name), destination,
                                os.fsencode(new_name), ctypes.c_uint(flags))
                    else:
                        os.rename(old_name, new_name, src_dir_fd=source, dst_dir_fd=destination)
                finally:
                    os.close(destination)
            finally:
                os.close(source)
            return 'value', 0
        raise failure(errno.EPERM)

    def respond(self, value=0, error=0, flags=0):
        response = ctypes.create_string_buffer(struct.pack('<QqiI', self.notification, value, error, flags))
        if self.libc.ioctl(self.listener, NOTIF_SEND, response) != 0 and ctypes.get_errno() != errno.ENOENT:
            raise failure(ctypes.get_errno(), 'seccomp notification response failed')

    def handle(self):
        """Receive and answer one notification. Policy errors answer the call; broker faults deny it."""
        notification = ctypes.create_string_buffer(NOTIF_SIZES[0])
        if self.libc.ioctl(self.listener, NOTIF_RECV, notification) != 0:
            if ctypes.get_errno() in (errno.ENOENT, errno.EINTR):
                return  # The probe left the call (a signal or its exit) before it was received.
            raise failure(ctypes.get_errno(), 'seccomp notification receive failed')
        self.notification, pid, _, nr, arch, _ = struct.unpack_from('<QIIiIQ', notification.raw)
        args = struct.unpack_from('<6Q', notification.raw, 32)
        try:
            if pid != self.policy.pid or arch != AUDIT_ARCH_AARCH64:
                raise failure(errno.EPERM)
            action = self.decide(nr, args)
        except OSError as error:
            action = ('error', error.errno or errno.EACCES)
        except (ValueError, OverflowError, UnicodeError):
            action = ('error', errno.EACCES)
        if action == CONTINUE:
            self.respond(flags=RESP_FLAG_CONTINUE)
        elif action[0] == 'error':
            self.respond(error=-action[1])
        elif action[0] == 'value':
            self.respond(value=action[1])
        else:
            _, fd, cloexec = action
            try:
                request = ctypes.create_string_buffer(struct.pack(
                    '<QIIII', self.notification, ADDFD_FLAG_SEND, fd, 0, os.O_CLOEXEC if cloexec else 0))
                if self.libc.ioctl(self.listener, NOTIF_ADDFD, request) < 0:
                    error = ctypes.get_errno()
                    if error != errno.ENOENT:
                        self.respond(error=-error)  # For example EMFILE under the probe's RLIMIT_NOFILE.
            finally:
                os.close(fd)

    def serve(self, pidfd):
        """Answer notifications until the probe exits."""
        poller = select.poll()
        poller.register(self.listener, select.POLLIN)
        poller.register(pidfd, select.POLLIN)
        while True:
            events = dict(poller.poll())
            if events.get(self.listener, 0) & select.POLLIN:
                self.handle()
            elif events:
                return


def openat2(libc, dirfd, path, flags, mode, resolve):
    how = OpenHow(flags, mode, resolve)
    return checked(libc.syscall, OPENAT2, dirfd, os.fsencode(path), ctypes.byref(how),
                   ctypes.c_size_t(ctypes.sizeof(how)))


def native():
    """libc and the confirmed kernel capabilities, or OSError."""
    if sys.platform != 'android' or os.uname().machine != 'aarch64':
        raise OSError('native verification requires AArch64 Android Termux')
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    action = ctypes.c_uint32(RET_USER_NOTIF)
    try:
        checked(libc.syscall, SECCOMP, 2, 0, ctypes.byref(action))  # SECCOMP_GET_ACTION_AVAIL
    except OSError as error:
        raise OSError(f'seccomp user notification unavailable: {error}') from None
    sizes = (ctypes.c_uint16 * 3)()
    checked(libc.syscall, SECCOMP, 3, 0, ctypes.byref(sizes))  # SECCOMP_GET_NOTIF_SIZES
    if tuple(sizes) != NOTIF_SIZES:
        raise OSError(f'unexpected seccomp notification sizes {tuple(sizes)}')
    root = os.open('/', os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.close(openat2(libc, root, '.', os.O_PATH | os.O_CLOEXEC, 0, CONFINED))
    except OSError as error:
        raise OSError(f'openat2 unavailable: {error}') from None
    finally:
        os.close(root)
    source, copy = ctypes.create_string_buffer(b'probe'), ctypes.create_string_buffer(5)
    local, remote = Iovec(ctypes.addressof(copy), 5), Iovec(ctypes.addressof(source), 5)
    if libc.syscall(PROCESS_VM_READV, os.getpid(), ctypes.byref(local), 1, ctypes.byref(remote), 1, 0) != 5 \
            or copy.raw != b'probe':
        raise OSError('process_vm_readv unavailable')
    return libc, {'seccomp_notif_sizes': list(NOTIF_SIZES), 'openat2': True, 'process_vm_readv': True}


def lower_limit(kind, limit):
    _, hard = resource.getrlimit(kind)
    limit = limit if hard == resource.RLIM_INFINITY else min(limit, hard)
    resource.setrlimit(kind, (limit, limit))


def probe(libc, ready, argv):
    """The forked probe: limits, then the filter, then only a raw write before exec. Nothing after the
    filter may make a notified call before the broker holds the listener, except the exec it awaits."""
    try:
        lower_limit(resource.RLIMIT_CPU, CPU_LIMIT)
        lower_limit(resource.RLIMIT_FSIZE, OUTPUT_LIMIT + 1)  # The extra byte tells a cut from an exact fit.
        lower_limit(resource.RLIMIT_NOFILE, 64)
        rules = program()
        filters = (Filter * len(rules))(*(Filter(*rule) for rule in rules))
        compiled = Program(len(rules), filters)
        environment = os.environ.copy()
        checked(libc.prctl, 38, 1, 0, 0, 0)  # PR_SET_NO_NEW_PRIVS
        listener = checked(libc.syscall, SECCOMP, 1, FILTER_FLAG_NEW_LISTENER, ctypes.byref(compiled))
        os.write(ready, b'%d\n' % listener)
        os.execve(argv[0], argv, environment)
    except BaseException as error:  # noqa: B902 - report anything, then leave without cleanup.
        try:
            os.write(ready, f'probe: {error}\n'.encode(errors='replace')[:1024])
        except OSError:
            pass
    os._exit(125)


def mirror(status):
    """Leave as the probe left: its exit code, or the same signal."""
    if os.WIFSIGNALED(status):
        number = os.WTERMSIG(status)
        try:
            signal.signal(number, signal.SIG_DFL)
        except (OSError, ValueError):
            pass
        os.kill(os.getpid(), number)
        return 128 + number
    return os.waitstatus_to_exitcode(status)


def launch(handshake, spec):
    # The probe gets three pipe/file descriptors only. The handshake disappears on exec.
    os.set_inheritable(handshake, False)
    child = broker = None
    try:
        argv, grants = spec['argv'], spec['grants']
        if argv[0] != grants['executable']:
            raise OSError('probe executable does not match its grant')
        if len(os.listdir('/proc/self/task')) != 1:
            raise OSError('probe launcher must be single-threaded')
        libc, _ = native()
        lower_limit(resource.RLIMIT_CORE, 0)
        ready, ready_write = os.pipe()
        child = os.fork()
        if child == 0:
            os.close(ready)
            probe(libc, ready_write, argv)
        os.close(ready_write)
        try:
            reply = os.read(ready, 1024)
        finally:
            os.close(ready)
        if not reply.endswith(b'\n') or not reply[:-1].isdigit():
            raise OSError(reply.decode(errors='replace').strip() or 'probe exited before confinement')
        pidfd = checked(libc.syscall, PIDFD_OPEN, child, 0)
        try:
            listener = checked(libc.syscall, PIDFD_GETFD, pidfd, int(reply), 0)
            try:
                broker = Broker(Policy(grants, child), libc, listener)
                os.write(handshake, b'confined\n')
                broker.serve(pidfd)
            finally:
                os.close(listener)
        finally:
            os.close(pidfd)
        _, status = os.waitpid(child, 0)
        child = None
        return mirror(status)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
        os.write(handshake, f'launcher: {error}\n'.encode(errors='replace')[:2048])
    finally:
        if broker:
            broker.close()
        if child:
            try:
                os.kill(child, signal.SIGKILL)
                os.waitpid(child, 0)
            except ChildProcessError:
                pass
    return 125


if __name__ == '__main__':
    sys.exit(launch(int(sys.argv[1]), json.loads(sys.argv[2])))
