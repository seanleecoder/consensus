"""Single-threaded Android/AArch64 exec launcher for the fixed probe catalog."""
import ctypes
import errno
import json
import os
import resource
import sys

# Linux AArch64 UAPI. Restrict known startup, file I/O and process-local operations.
# Landlock supplies the path checks. No sockets, process creation or metadata mutation.
READ = (1 << 2) | (1 << 3)
EXEC = 1 << 0
FILE = 1 << 2
WRITE = 1 << 1
SCRATCH = READ | WRITE | sum(1 << bit for bit in (4, 5, 7, 8, 13, 14))
OUTPUT_LIMIT = 128 * 1024
CPU_LIMIT = 12
SYSCALLS = (
    17, 23, 24, 25, 29, 32, 34, 35, 38,             # cwd, fd, locks, mkdir/unlink/rename
    43, 44, 45, 46, 48, 49, 50, 56, 57, 61, 62,     # file lookup, open, seek
    63, 64, 65, 66, 67, 68, 69, 70, 72, 73,          # file I/O and poll
    78, 79, 80, 82, 83, 93, 94, 96, 98, 99,          # links, stat, sync, exit, futex
    101, 102, 103, 113, 114, 115, 120, 121, 124, 132, 134, 135,  # clocks, scheduler queries, signals
    139, 148, 153, 155, 156, 160, 163, 165, 167,      # process-local/runtime queries
    169, 172, 173, 174, 175, 176, 177, 178, 179,      # time, IDs, sysinfo
    214, 215, 216, 221, 222, 226, 227, 233,           # memory management and exec
    276, 278, 283, 291, 436, 439, 449,                # rename, random, rseq, statx
)
FATAL = (154, 157, 220, 435)  # setpgid, setsid, clone, clone3
# Temporary: kernels whose vendor Landlock support is known to corrupt kernel memory. Refused
# before any Landlock call. A release string cannot cover later firmware or other models, so
# this is not a safety design; it stops tests and gates from reaching the known kernel until
# the runner stops using Landlock.
LANDLOCK_UNSAFE_KERNELS = frozenset({
    '6.12.69-android16-6-p888a996-abogkiS942BXXS6BZK1-4k',
})


class Ruleset(ctypes.Structure):
    _fields_ = [('filesystem', ctypes.c_uint64), ('network', ctypes.c_uint64), ('scope', ctypes.c_uint64)]


class PathRule(ctypes.Structure):
    _layout_ = 'ms'
    _pack_ = 1
    _fields_ = [('allowed', ctypes.c_uint64), ('fd', ctypes.c_int32)]


class Filter(ctypes.Structure):
    _fields_ = [('code', ctypes.c_uint16), ('jt', ctypes.c_uint8),
                ('jf', ctypes.c_uint8), ('value', ctypes.c_uint32)]


class Program(ctypes.Structure):
    _fields_ = [('length', ctypes.c_ushort), ('filters', ctypes.POINTER(Filter))]


def native():
    if sys.platform != 'android' or os.uname().machine != 'aarch64':
        raise OSError('native verification requires AArch64 Android Termux')
    if os.uname().release in LANDLOCK_UNSAFE_KERNELS:
        raise OSError(f'Landlock is unsafe on kernel {os.uname().release} (known vendor kernel defect)')
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    abi = checked(libc.syscall, 444, ctypes.c_void_p(), 0, 1)
    if abi < 6:
        raise OSError(f'Landlock ABI 6 required, found {abi}')
    return libc, abi


def checked(function, *args):
    value = function(*args)
    if value == -1:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return value


def restrict_syscalls(libc):
    allow, kill = 0x7fff0000, 0x80000000
    # seccomp_data.arch = 4, .nr = 0. Check the ABI before comparing syscall numbers.
    instructions = [Filter(0x20, 0, 0, 4), Filter(0x15, 1, 0, 0xc00000b7),
                    Filter(0x06, 0, 0, kill), Filter(0x20, 0, 0, 0)]
    # prlimit64 is needed by Python/Bionic, but it may only address the caller (pid 0).
    instructions.extend((Filter(0x15, 0, 4, 261), Filter(0x20, 0, 0, 16),
                         Filter(0x15, 0, 1, 0), Filter(0x06, 0, 0, allow),
                         Filter(0x06, 0, 0, 0x00050000 | errno.EPERM)))
    for numbers, action in ((FATAL, kill), (SYSCALLS, allow)):
        for number in numbers:
            instructions.extend((Filter(0x15, 0, 1, number), Filter(0x06, 0, 0, action)))
    instructions.append(Filter(0x06, 0, 0, 0x00050000 | errno.EPERM))
    rules = (Filter * len(instructions))(*instructions)
    program = Program(len(instructions), rules)
    checked(libc.prctl, 22, 2, ctypes.byref(program), 0, 0)  # PR_SET_SECCOMP, FILTER


def confine(grants):
    libc, _ = native()
    if ctypes.sizeof(PathRule) != 12:
        raise OSError('unexpected Landlock path rule layout')
    policy = Ruleset((1 << 16) - 1, 0b11, 0b11)
    ruleset = checked(libc.syscall, 444, ctypes.byref(policy), ctypes.c_size_t(ctypes.sizeof(policy)), 0)
    try:
        for path, access in grants:
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                rule = PathRule(access, fd)
                checked(libc.syscall, 445, ruleset, 1, ctypes.byref(rule), 0)
            finally:
                os.close(fd)
        checked(libc.prctl, 38, 1, 0, 0, 0)  # PR_SET_NO_NEW_PRIVS
        checked(libc.syscall, 446, ruleset, 0)
    finally:
        os.close(ruleset)
    restrict_syscalls(libc)


def lower_limit(kind, limit):
    _, hard = resource.getrlimit(kind)
    limit = limit if hard == resource.RLIM_INFINITY else min(limit, hard)
    resource.setrlimit(kind, (limit, limit))


def launch(handshake, spec):
    # The target gets three pipe/file descriptors only. The handshake disappears on exec.
    os.set_inheritable(handshake, False)
    try:
        args, grants = spec['argv'], spec['grants']
        if len(os.listdir('/proc/self/task')) != 1:
            raise OSError('probe launcher must be single-threaded')
        for name in ('stat', 'maps'):
            grants.append((f'/proc/{os.getpid()}/{name}', FILE))
        lower_limit(resource.RLIMIT_CORE, 0)
        lower_limit(resource.RLIMIT_CPU, CPU_LIMIT)
        lower_limit(resource.RLIMIT_FSIZE, OUTPUT_LIMIT + 1)  # The extra byte tells a cut from an exact fit.
        lower_limit(resource.RLIMIT_NOFILE, 64)
        confine(grants)
        os.write(handshake, b'confined\n')
        os.execve(args[0], args, os.environ)
    except (OSError, RuntimeError) as error:
        os.write(handshake, f'launcher: {error}\n'.encode()[:2048])
    return 125


if __name__ == '__main__':
    sys.exit(launch(int(sys.argv[1]), json.loads(sys.argv[2])))
