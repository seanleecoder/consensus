"""Errors boundary for the consensus CLI."""
import signal


class Failed(Exception):
    pass


class Aborted(Failed):
    """A provider failure after which the run must not continue: turn() marks it aborted."""


class Cancelled(BaseException):
    """SIGTERM or SIGHUP: unwinds like KeyboardInterrupt, so every cleanup below runs."""


def cancel(signum, frame):
    raise Cancelled(signal.Signals(signum).name)
