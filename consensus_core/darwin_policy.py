"""Darwin probe confinement: a fixed Seatbelt profile and the launcher that runs inside it.

The profile denies by default and imports Apple's system.sb for what every process needs to start.
It grants reads in the checkout, its Git directories and the toolchain, writes in private scratch
only, one executable besides the launcher, and no fork, so a probe is always a single process.
Paths reach the profile as sandbox-exec -D parameters and are never part of its text.

The launcher starts inside the sandbox. It confirms that the kernel refuses a sentinel read, a
checkout write and a connection, lowers its limits, sends a receipt and execs the fixed argv.
File metadata (names, sizes) outside the protected locations stays visible to a probe.

profile() is pure and importable anywhere; platform checks happen in native().
"""
import errno
import json
import os
import platform
import resource
import socket
import subprocess
import sys

SANDBOX_EXEC = '/usr/bin/sandbox-exec'
BASE_PROFILE = '/System/Library/Sandbox/Profiles/system.sb'
OUTPUT_LIMIT = 128 * 1024
DENIED = (errno.EPERM, errno.EACCES)
RECEIPT = b'confined\n'


def profile(reads, denies, *, files=(), writable=True):
    """(SBPL text, parameters) for the granted directories, single files and protected locations.
    The caller adds LAUNCHER, TARGET and SCRATCH. The last matching rule wins, so denials come last."""
    parameters = {}

    def paths(prefix, values, kind):
        rules = []
        for number, value in enumerate(values):
            parameters[f'{prefix}{number}'] = str(value)
            rules.append(f'({kind} (param "{prefix}{number}"))')
        return ' '.join(rules)

    granted = ' '.join(part for part in (paths('READ', reads, 'subpath'), paths('FILE', files, 'literal')) if part)
    lines = ['(version 1)', '(deny default)', '(import "system.sb")',
             '(deny process-fork)',
             '(allow process-exec (literal (param "LAUNCHER")) (literal (param "TARGET")))',
             '(allow signal (target self))',
             '(allow file-read-metadata)',
             f'(allow file-read* {granted} (subpath (param "SCRATCH")))']
    if writable:
        lines.append('(allow file-write* (subpath (param "SCRATCH")))')
    if denies:
        # The metadata grant above names its operation, so only a denial that names it too overrides it.
        lines.append(f'(deny file-read* file-read-metadata file-write* {paths("DENY", denies, "subpath")})')
    lines.append('(deny network*)')
    return '\n'.join(lines) + '\n', parameters


def command(text, parameters, argv):
    if any('\0' in value for value in parameters.values()):
        raise OSError('probe path contains a NUL byte')
    defines = [part for key, value in parameters.items() for part in ('-D', f'{key}={value}')]
    return [SANDBOX_EXEC, *defines, '-p', text, *argv]


def native():
    """Confirm this host can apply a profile, or raise OSError. sandbox-exec cannot nest inside a
    sandbox that forbids it, for example a harness that sandboxes the shell running consult.py."""
    if sys.platform != 'darwin' or platform.machine() != 'arm64':
        raise OSError('native macOS verification requires Darwin on arm64')
    for path in (SANDBOX_EXEC, BASE_PROFILE):
        if not os.path.isfile(path):
            raise OSError(f'{path} is missing')
    try:
        done = subprocess.run([SANDBOX_EXEC, '-p', '(version 1)(allow default)', '/usr/bin/true'],
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    except subprocess.TimeoutExpired:
        raise OSError('sandbox-exec did not answer') from None
    if done.returncode:
        detail = done.stderr.decode(errors='replace').strip()[:300]
        raise OSError(f'sandbox-exec cannot apply a profile here (exit {done.returncode}): {detail}')


def lower_limit(kind, limit):
    _, hard = resource.getrlimit(kind)
    limit = limit if hard == resource.RLIM_INFINITY else min(limit, hard)
    resource.setrlimit(kind, (limit, limit))


def refused(action, what):
    """action must fail because the sandbox denied it. Any other outcome means no confinement."""
    try:
        action()
    except OSError as error:
        if error.errno in DENIED:
            return
        raise OSError(f'{what} failed without a sandbox denial: {error}') from None
    raise OSError(f'{what} was not denied')


def confirm(sentinel, canary):
    refused(lambda: os.close(os.open(sentinel, os.O_RDONLY)), 'protected read')

    def write():
        os.close(os.open(canary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        os.unlink(canary)  # Only reached without confinement: leave the checkout as it was.
    refused(write, 'checkout write')

    def connect():
        with socket.socket() as client:
            client.settimeout(2)
            client.connect(('127.0.0.1', 9))
    refused(connect, 'network connection')


def launch(handshake, spec):
    os.set_inheritable(handshake, False)  # The receipt descriptor disappears on exec.
    try:
        confirm(spec['sentinel'], spec['canary'])
        for name, limit in spec['limits'].items():
            lower_limit(getattr(resource, name), limit)
        os.write(handshake, RECEIPT)
        os.execve(spec['argv'][0], spec['argv'], dict(os.environ))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        os.write(handshake, f'launcher: {error}\n'.encode(errors='replace')[:2048])
    return 125


if __name__ == '__main__':
    raise SystemExit(launch(int(sys.argv[1]), json.loads(sys.argv[2])))
