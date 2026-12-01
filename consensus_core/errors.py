"""Errors boundary for the consensus CLI."""
import signal


class Failed(Exception):
    pass


class Aborted(Failed):
    """A provider failure after which the run must not continue: turn() marks it aborted."""


class Exited(Failed):
    """A provider process that exited nonzero; its output is kept for diagnostics only.
    hint names a protocol-owned retry hint for a recognized failure (engine.retry_note)."""

    def __init__(self, message, code, stdout, stderr):
        super().__init__(message)
        self.code, self.stdout, self.stderr, self.hint = code, stdout, stderr, None


class PrerequisiteMismatch(Failed):
    """A verified item whose unresolved_prerequisite disagrees with its check, or a blocked item
    closed fixed/refuted. Typed so the retry hint is chosen by type, never by message text."""
    hint = 'prerequisite'


class ClosureDisposition(Failed):
    """Every resolution problem is a disposition/closure contradiction: a withdrawal with an empty
    closure, or a retain carrying a supported closure. Typed so the retry hint is chosen by type;
    an unsupported closure value or a relationship error is never this."""
    hint = 'closure-disposition'


class TimedOut(Failed):
    """A provider process killed at CONSENSUS_TIMEOUT, inside the launch call."""
    in_call = True


def in_call(error):
    """Whether a timeout or cancellation interrupted the provider launch call (process.grouped).
    procgroup exposes no launch callback, so inside the call the launch is uncertain."""
    return bool(getattr(error, 'in_call', False))


class Cancelled(BaseException):
    """SIGTERM or SIGHUP: unwinds like KeyboardInterrupt, so every cleanup below runs."""


def cancel(signum, frame):
    raise Cancelled(signal.Signals(signum).name)
