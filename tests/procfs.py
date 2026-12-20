"""Process identities used by live and offline cancellation controls."""
import ctypes
import errno
import os
from pathlib import Path
import struct
import sys

_DARWIN_PROC_PIDTBSDINFO = 3
_DARWIN_BSDINFO_SIZE = 136
_DARWIN_KINFO_SIZE = 648
_DARWIN_CTL_KERN = 1
_DARWIN_KERN_PROC = 14
_DARWIN_KERN_PROC_PID = 1
_DARWIN_SZOMB = 5
_DARWIN_STATES = {1: 'I', 2: 'R', 3: 'S', 4: 'T', _DARWIN_SZOMB: 'Z'}
_DARWIN_LIBS = None


class ProcessObservationError(RuntimeError):
    """Raised when process state is ambiguous or cannot be reliably observed."""


def _darwin_libs():
    global _DARWIN_LIBS
    if _DARWIN_LIBS is None:
        libproc = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
        libproc.proc_pidinfo.argtypes = [
            ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int,
        ]
        libproc.proc_pidinfo.restype = ctypes.c_int
        libproc.proc_listchildpids.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        libproc.proc_listchildpids.restype = ctypes.c_int
        libc = ctypes.CDLL(None, use_errno=True)
        libc.sysctl.argtypes = [
            ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t,
        ]
        libc.sysctl.restype = ctypes.c_int
        _DARWIN_LIBS = (libproc, libc)
    return _DARWIN_LIBS


def _darwin_kinfo_proc(pid):
    """Query KERN_PROC_PID via sysctl to distinguish absent processes from zombies."""
    _, libc = _darwin_libs()
    mib = (ctypes.c_int * 4)(_DARWIN_CTL_KERN, _DARWIN_KERN_PROC, _DARWIN_KERN_PROC_PID, pid)
    capacity = _DARWIN_KINFO_SIZE * 4
    while True:
        buf = ctypes.create_string_buffer(capacity)
        size = ctypes.c_size_t(capacity)
        ctypes.set_errno(0)
        ret = libc.sysctl(mib, 4, buf, ctypes.byref(size), None, 0)
        if ret == 0:
            break
        err = ctypes.get_errno()
        if err == errno.ENOMEM and capacity < _DARWIN_KINFO_SIZE * 64:
            capacity *= 2
            continue
        if err == errno.ESRCH:
            return None
        if err == errno.EPERM:
            raise PermissionError(err, os.strerror(err))
        raise ProcessObservationError(f'sysctl KERN_PROC_PID failed for pid {pid}: errno {err}')
    if size.value == 0:
        return None
    if size.value != _DARWIN_KINFO_SIZE:
        raise ProcessObservationError(f'unexpected Darwin kinfo_proc size {size.value} for pid {pid}')
    sec, usec = struct.unpack_from('<qi', buf.raw, 0)
    p_stat, = struct.unpack_from('<B', buf.raw, 36)
    rpid, = struct.unpack_from('<i', buf.raw, 40)
    ppid, = struct.unpack_from('<i', buf.raw, 560)
    pgid, = struct.unpack_from('<i', buf.raw, 564)
    if rpid != pid:
        raise ProcessObservationError(f'Darwin kinfo_proc pid mismatch: got {rpid}, expected {pid}')
    return {'pid': rpid, 'stat': p_stat, 'parent': ppid, 'group': pgid, 'start': f'{sec}.{usec:06d}'}


def _darwin_bsdinfo(pid):
    libproc, _ = _darwin_libs()
    buf = ctypes.create_string_buffer(_DARWIN_BSDINFO_SIZE)
    ctypes.set_errno(0)
    ret = libproc.proc_pidinfo(pid, _DARWIN_PROC_PIDTBSDINFO, 0, buf, _DARWIN_BSDINFO_SIZE)
    err = ctypes.get_errno()
    if ret == _DARWIN_BSDINFO_SIZE:
        _, status, _, rpid, ppid = struct.unpack_from('<5I', buf.raw, 0)
        pgid, = struct.unpack_from('<I', buf.raw, 100)
        sec, usec = struct.unpack_from('<2Q', buf.raw, 120)
        if rpid != pid:
            raise ProcessObservationError(f'Darwin proc_pidinfo pid mismatch: got {rpid}, expected {pid}')
        return {'pid': rpid, 'status': status, 'parent': ppid, 'group': pgid, 'start': f'{sec}.{usec:06d}'}, 0
    if ret > 0:
        raise ProcessObservationError(f'unexpected Darwin proc_pidinfo size {ret} for pid {pid}')
    if err == errno.EPERM:
        raise PermissionError(err, os.strerror(err))
    return None, err


def _darwin_process_info(pid):
    for attempt in range(2):
        bsd, err = _darwin_bsdinfo(pid)
        if bsd is not None:
            try:
                session = os.getsid(pid)
            except ProcessLookupError:
                pass  # Process exited or turned zombie between proc_pidinfo and getsid; recheck via sysctl.
            else:
                return {'pid': bsd['pid'], 'state': _DARWIN_STATES.get(bsd['status'], '?'),
                        'parent': bsd['parent'], 'group': bsd['group'], 'session': session,
                        'start': bsd['start']}
        kinfo = _darwin_kinfo_proc(pid)
        if kinfo is None:
            return None
        if kinfo['stat'] == _DARWIN_SZOMB:
            return {'pid': kinfo['pid'], 'state': 'Z', 'parent': kinfo['parent'],
                    'group': kinfo['group'], 'session': None, 'start': kinfo['start']}
        if attempt == 0:
            continue
        raise ProcessObservationError(
            f'ambiguous Darwin process observation for pid {pid}: proc_pidinfo errno={err}, '
            f'kinfo_proc stat={kinfo["stat"]}')
    raise ProcessObservationError(f'ambiguous Darwin process observation for pid {pid}')


def _darwin_direct_children(pid):
    libproc, _ = _darwin_libs()
    capacity = 64
    while capacity <= 65536:
        buf = (ctypes.c_int32 * capacity)()
        ctypes.set_errno(0)
        count = libproc.proc_listchildpids(pid, buf, ctypes.sizeof(buf))
        if count < 0:
            err = ctypes.get_errno()
            if err == errno.ESRCH:
                return []
            if err == errno.EPERM:
                raise PermissionError(err, os.strerror(err))
            raise ProcessObservationError(f'Darwin proc_listchildpids failed for pid {pid}: errno {err}')
        if count < capacity:
            return [int(buf[i]) for i in range(count) if buf[i] > 0]
        capacity *= 2
    raise ProcessObservationError(f'Darwin proc_listchildpids exceeded capacity for pid {pid}')


def supported():
    """Whether reliable process observation is available on this host."""
    if Path('/proc/self/stat').exists():
        return True
    if sys.platform == 'darwin':
        try:
            info = _darwin_process_info(os.getpid())
        except (OSError, ProcessObservationError):
            return False
        return bool(info and info['pid'] == os.getpid() and info['start'])
    return False


def process_info(pid):
    if Path('/proc/self/stat').exists():
        try:
            fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
            return {'pid': pid, 'state': fields[0], 'parent': int(fields[1]), 'group': int(fields[2]),
                    'session': int(fields[3]), 'start': fields[19]}
        except (FileNotFoundError, ProcessLookupError):
            # A process can vanish before open (ENOENT) or before the subsequent read (ESRCH).
            return None
    if sys.platform == 'darwin':
        return _darwin_process_info(pid)
    raise ProcessObservationError(f'process observation is unsupported on {sys.platform}')


def direct_children(pid):
    if Path('/proc/self/stat').exists():
        # Android need not expose /proc/PID/task/PID/children. Read stat only; never
        # collect process command lines or environments from unrelated processes.
        children = []
        for path in Path('/proc').iterdir():
            if path.name.isdigit():
                try:
                    info = process_info(int(path.name))
                except PermissionError:
                    continue
                if info and info['parent'] == pid:
                    children.append(info['pid'])
        return children
    if sys.platform == 'darwin':
        return _darwin_direct_children(pid)
    raise ProcessObservationError(f'process observation is unsupported on {sys.platform}')
