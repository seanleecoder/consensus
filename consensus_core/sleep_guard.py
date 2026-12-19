"""Opt-in process-lifetime idle-sleep prevention for long macOS gates.

Disabled by default. When explicitly enabled on Darwin (for example via
CONSENSUS_PREVENT_IDLE_SLEEP=1), spawns macOS `caffeinate -i -w <pid>` so the
system stays awake while the watched process runs and exits automatically even
on hard termination, with explicit cleanup on context exit.
"""
from __future__ import annotations

import os
import shutil
import subprocess

from . import platform_policy

IDLE_SLEEP_ENV = 'CONSENSUS_PREVENT_IDLE_SLEEP'


def idle_sleep_requested(env=None) -> bool:
    source = os.environ if env is None else env
    return str(source.get(IDLE_SLEEP_ENV, '')).strip() == '1'


def _find_caffeinate(caffeinate_bin=None) -> str | None:
    if caffeinate_bin is not None:
        return caffeinate_bin or None
    if os.path.isfile('/usr/bin/caffeinate') and os.access('/usr/bin/caffeinate', os.X_OK):
        return '/usr/bin/caffeinate'
    return shutil.which('caffeinate')


class IdleSleepGuard:
    """Own at most one caffeinate child. Use a fresh guard after close or child exit."""

    def __init__(self, *, enabled: bool = False, pid: int | None = None,
                 platform_name: str | None = None, caffeinate_bin: str | None = None):
        self._enabled = bool(enabled)
        self._watched_pid = os.getpid() if pid is None else int(pid)
        self._platform_name = platform_name
        self._caffeinate_bin = caffeinate_bin
        self._proc: subprocess.Popen | None = None
        self._closed = False
        self.status = {
            'active': False,
            'mechanism': 'none',
            'pid': None,
            'watched_pid': None,
            'reason': 'disabled',
        }

    def start(self) -> dict:
        if self._closed:
            self.status = {**self.status, 'active': False, 'pid': None, 'reason': 'closed'}
            return dict(self.status)
        if self._proc is not None:
            if self._proc.poll() is not None:
                self._proc = None
                self._closed = True
                self.status = {**self.status, 'active': False, 'pid': None, 'reason': 'caffeinate exited'}
            return dict(self.status)
        if not self._enabled:
            return dict(self.status)
        plat = platform_policy.platform_kind(self._platform_name)
        if plat != 'darwin':
            self.status = {
                'active': False,
                'mechanism': 'none',
                'pid': None,
                'watched_pid': None,
                'reason': f'idle-sleep prevention is Darwin-only (platform={plat})',
            }
            return dict(self.status)
        binary = _find_caffeinate(self._caffeinate_bin)
        if not binary:
            self.status = {
                'active': False,
                'mechanism': 'none',
                'pid': None,
                'watched_pid': self._watched_pid,
                'reason': 'caffeinate executable unavailable',
            }
            return dict(self.status)
        try:
            proc = subprocess.Popen(
                [binary, '-i', '-w', str(self._watched_pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
        except OSError as error:
            self.status = {
                'active': False,
                'mechanism': 'none',
                'pid': None,
                'watched_pid': self._watched_pid,
                'reason': f'caffeinate launch failed: {error.strerror or error}',
            }
            return dict(self.status)
        self._proc = proc
        self.status = {
            'active': True,
            'mechanism': 'darwin-caffeinate',
            'pid': proc.pid,
            'watched_pid': self._watched_pid,
            'reason': None,
        }
        return dict(self.status)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        except OSError:
            pass
        finally:
            self.status = {**self.status, 'active': False, 'pid': None}

    def __enter__(self) -> 'IdleSleepGuard':
        self.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def prevent_idle_sleep(enabled: bool = False, *, pid: int | None = None,
                       platform_name: str | None = None, caffeinate_bin: str | None = None) -> IdleSleepGuard:
    """Create an opt-in IdleSleepGuard context manager."""
    return IdleSleepGuard(
        enabled=enabled, pid=pid, platform_name=platform_name, caffeinate_bin=caffeinate_bin,
    )
