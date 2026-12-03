"""Process boundary for the consensus CLI."""
from contextlib import nullcontext
import signal
import subprocess
import sys
import time

import procgroup

from . import metrics
from .config import TIMEOUT
from .errors import Cancelled, Exited, Failed, TimedOut


FILE_SIZE_LIMIT_LAUNCHER = """\
import os
import resource
import signal
import sys

limit = int(sys.argv[1])
soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
if soft == resource.RLIM_INFINITY or soft > limit:
    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, hard))
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
os.execvp(sys.argv[2], sys.argv[2:])
"""


def file_size_limited(argv, limit):
    """Apply a write limit in the child before exec, leaving the caller's limit intact."""
    return [sys.executable, '-I', '-B', '-c', FILE_SIZE_LIMIT_LAUNCHER, str(limit), *argv]


def grouped(argv, stdin=None, timeout=None, stdout_file=None, stderr_file=None, **popen):
    """Existing tuple contract over shared process-group cleanup (see procgroup)."""
    try:
        result = procgroup.run(
            argv, input=stdin, timeout=timeout,
            stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
            stdout=stdout_file if stdout_file is not None else subprocess.PIPE,
            stderr=stderr_file if stderr_file is not None else subprocess.PIPE,
            signals=(signal.SIGTERM, signal.SIGINT, signal.SIGHUP),
            on_cleanup_error=lambda error: print('consult: process cleanup failed', file=sys.stderr),
            **popen)
    except procgroup.CleanupError:
        raise Failed('process cleanup failed') from None
    return result.returncode, result.stdout, result.stderr


def bounded_result(argv, prompt, cwd, env=None, diagnostics=None, raw=None, model=True, *,
                   timeout=None, raw_limit=None):
    """A grouped, bounded call; optionally retain stderr, including on failure.
    model=False marks a probe (not a model call) in telemetry."""
    timeout = TIMEOUT if timeout is None else timeout
    try:
        stream = raw.open('w') if raw else nullcontext()
    except OSError as error:
        raise Failed(f'cannot write capture at {raw}: {error.strerror or error}') from None
    try:
        with stream as output:
            started = time.monotonic()
            invocation = metrics.start(started, prompt, model=model)
            try:
                code, out, err = grouped(argv, prompt, timeout, stdout_file=output, text=True, cwd=cwd, env=env)
            except (Cancelled, KeyboardInterrupt) as error:
                # Interrupted inside the provider launch: the child may have started. Git and
                # other setup commands also use grouped(), but are never a launch.
                error.in_call = True
                raise
            except OSError as error:
                # procgroup propagates Popen and communicate errors alike, so this does not
                # claim the child never started; the telemetry invocation is still closed.
                metrics.call(started, prompt, '', '', error='process error', model=model, invocation_id=invocation)
                raise Failed(f'cannot run {argv[0]}: {error.strerror or error}') from None
    except subprocess.TimeoutExpired as error:
        def decoded(value):
            return value.decode(errors='replace') if isinstance(value, bytes) else value or ''
        try:
            if raw and raw_limit is not None:
                with raw.open('rb') as partial:
                    out = decoded(partial.read(raw_limit))
            else:
                out = raw.read_text(errors='replace') if raw else decoded(error.stdout)
        except OSError as read_error:
            # Keep the start checkpoint unknown rather than inventing zero bytes
            # or replacing the primary timeout with an ancillary read failure.
            metrics.warn(f'could not read timed-out stdout: {read_error}')
        else:
            metrics.call(started, prompt, out, decoded(error.stderr), error='timeout',
                         model=model, invocation_id=invocation)
        if diagnostics:
            diagnostics.write_text(decoded(error.stderr))
        raise TimedOut(f'{argv[0]} timed out after {timeout:g}s (CONSENSUS_TIMEOUT)') from None
    if diagnostics:
        diagnostics.write_text(err)
    if raw and raw_limit is not None and raw.stat().st_size > raw_limit:
        metrics.call(started, prompt, '', err, error='capture output limit', model=model, invocation_id=invocation)
        raise Failed(f'{argv[0]} exceeded the verification capture limit')
    if raw:
        out = raw.read_text(errors='replace' if code else 'strict')
    metrics.call(started, prompt, out, err, error=f'exit {code}' if code else None,
                 model=model, invocation_id=invocation)
    if code:
        raise Exited(f'{argv[0]} exited {code}: {err.strip()[-600:]}', code, out, err)
    return out, err


def bounded(argv, prompt, cwd, env=None, model=True):
    """A counterpart's stdout: argv with prompt on stdin, grouped and bounded by TIMEOUT."""
    return bounded_result(argv, prompt, cwd, env, model=model)[0]
