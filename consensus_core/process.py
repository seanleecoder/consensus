"""Process boundary for the consensus CLI."""
from contextlib import nullcontext
import os
import select
import signal
import subprocess
import sys
from threading import Event, Thread
import time

import procgroup

from . import metrics
from .config import TIMEOUT
from .errors import Cancelled, CaptureIncomplete, Exited, Failed, TimedOut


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


def grouped(argv, stdin=None, timeout=None, stdout_file=None, stderr_file=None, *,
            on_cleanup_error=None, **popen):
    """Existing tuple contract over shared process-group cleanup (see procgroup)."""
    try:
        result = procgroup.run(
            argv, input=stdin, timeout=timeout,
            stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
            stdout=stdout_file if stdout_file is not None else subprocess.PIPE,
            stderr=stderr_file if stderr_file is not None else subprocess.PIPE,
            signals=(signal.SIGTERM, signal.SIGINT, signal.SIGHUP),
            on_cleanup_error=on_cleanup_error or (lambda error: print('consult: process cleanup failed',
                                                                      file=sys.stderr)),
            **popen)
    except procgroup.CleanupError:
        raise Failed('process cleanup failed') from None
    return result.returncode, result.stdout, result.stderr


class CappedStream:
    """Drain a provider pipe while procgroup owns the process. Retain one overflow byte."""

    def __init__(self, limit):
        self.limit = limit
        self.data = bytearray()
        self.stop = Event()
        self.issue = ''

    def __enter__(self):
        self.reader, self.writer = os.pipe()
        try:
            self.thread = Thread(target=self.drain)
            self.thread.start()
        except BaseException:
            os.close(self.reader)
            os.close(self.writer)
            raise
        return self.writer

    def drain(self):
        try:
            poller = select.poll()
            poller.register(self.reader, select.POLLIN)
            while not self.stop.is_set():
                if not poller.poll(50):
                    continue
                chunk = os.read(self.reader, min(65536, self.limit + 1 - len(self.data)))
                if not chunk:
                    return
                self.data.extend(chunk)
                if len(self.data) > self.limit:
                    self.issue = 'exceeded the verification capture limit'
                    return  # Close the pipe so the provider cannot keep writing past the cap.
            self.issue = 'capture pipe did not reach EOF after process cleanup'
        except OSError as error:
            self.issue = f'could not read the capture pipe: {error}'
        finally:
            os.close(self.reader)

    def __exit__(self, *_):
        os.close(self.writer)
        try:
            self.thread.join(0.5)
        finally:
            self.stop.set()
            self.thread.join()

    def prefix(self):
        return self.data[:self.limit]


def capture_result(argv, prompt, cwd, env, diagnostics, raw, model, timeout, limit, stdin=None):
    """Bound both audit streams before they reach a file or subprocess.communicate()."""
    try:
        output = raw.open('wb', buffering=0)
    except OSError as error:
        raise Failed(f'cannot write capture at {raw}: {error.strerror or error}') from None

    stdout, stderr = CappedStream(limit), CappedStream(limit)
    failure = None
    code = None
    launched = False
    with output:
        started = time.monotonic()
        invocation = metrics.start(started, prompt, model=model)
        try:
            with stdout as out_fd, stderr as err_fd:
                launched = True
                code, _, _ = grouped(argv, prompt if stdin is None else stdin, timeout, stdout_file=out_fd,
                                     stderr_file=err_fd,
                                     text=True, cwd=cwd, env=env)
        except (Cancelled, KeyboardInterrupt) as error:
            error.in_call = launched
            failure = error
        except subprocess.TimeoutExpired:
            failure = TimedOut(f'{argv[0]} timed out after {timeout:g}s (CONSENSUS_TIMEOUT)')
        except (FileNotFoundError, PermissionError) as error:
            launched = False  # Exec was refused, so there is no provider stream to audit.
            failure = Failed(f'cannot run {argv[0]}: {error.strerror or error}')
        except (OSError, Failed) as error:
            kind = CaptureIncomplete if launched else Failed
            failure = kind(f'cannot capture {argv[0]}: {error}')

        out_bytes, err_bytes = stdout.prefix(), stderr.prefix()
        issues = [f'{name}: {stream.issue}' for name, stream in (('stdout', stdout), ('stderr', stderr))
                  if stream.issue]
        try:
            if output.write(out_bytes) != len(out_bytes):
                issues.append('short write of captured stdout')
            if diagnostics and launched:
                diagnostics.write_bytes(err_bytes)
        except OSError as error:
            issues.append(f'could not retain provider diagnostics: {error}')

    try:
        errors = 'replace' if failure or code else 'strict'
        out, err = out_bytes.decode(errors=errors), err_bytes.decode(errors=errors)
    except UnicodeError:
        issues.append('provider capture is not valid UTF-8')
        out, err = out_bytes.decode(errors='replace'), err_bytes.decode(errors='replace')
    if issues and launched and not isinstance(failure, (Cancelled, KeyboardInterrupt)):
        failure = CaptureIncomplete(f'{argv[0]}: ' + ', '.join(issues))
    if failure is not None:
        metrics.call(started, prompt, out, err, error=str(failure), model=model, invocation_id=invocation)
        raise failure
    return checked_result(argv, prompt, started, invocation, model, code, out, err)


def bounded_result(argv, prompt, cwd, env=None, diagnostics=None, raw=None, model=True, *,
                   timeout=None, raw_limit=None, stdin=None):
    """A grouped, bounded call; optionally retain stderr, including on failure.
    model=False marks a probe (not a model call) in telemetry. Telemetry measures prompt; the
    child receives it on stdin unless stdin names other input (a prompt passed as a file)."""
    timeout = TIMEOUT if timeout is None else timeout
    if raw_limit is not None:
        return capture_result(argv, prompt, cwd, env, diagnostics, raw, model, timeout, raw_limit, stdin)
    try:
        stream = raw.open('w') if raw else nullcontext()
    except OSError as error:
        raise Failed(f'cannot write capture at {raw}: {error.strerror or error}') from None
    try:
        with stream as output:
            started = time.monotonic()
            invocation = metrics.start(started, prompt, model=model)
            try:
                code, out, err = grouped(argv, prompt if stdin is None else stdin, timeout, stdout_file=output,
                                         text=True, cwd=cwd, env=env)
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
    if raw:
        out = raw.read_text(errors='replace' if code else 'strict')
    return checked_result(argv, prompt, started, invocation, model, code, out, err)


def checked_result(argv, prompt, started, invocation, model, code, out, err):
    metrics.call(started, prompt, out, err, error=f'exit {code}' if code else None,
                 model=model, invocation_id=invocation)
    if code:
        raise Exited(f'{argv[0]} exited {code}: {err.strip()[-600:]}', code, out, err)
    return out, err


def bounded(argv, prompt, cwd, env=None, model=True):
    """A counterpart's stdout: argv with prompt on stdin, grouped and bounded by TIMEOUT."""
    return bounded_result(argv, prompt, cwd, env, model=model)[0]
