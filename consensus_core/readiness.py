"""Readiness boundary for the consensus CLI."""
from pathlib import Path

from .config import (
    AGY_MODES, ARCHIVE_FORMATS, DEFAULT_WITH, FORMAT, GUIDANCE, RESPOND_FORMAT, REVIEW_FORMAT,
    STATIC_RESPOND_FORMAT, TERMINAL, static_respond,
)
from .errors import Failed
from .protocol import candidate_mode


def diagnostic_state(state):
    """Require a fully formed core record before opening a diagnostic write target.

    Candidate/source/ledger pins are checked separately, under the run lock.
    Optional telemetry is deliberately absent from this eligibility check.
    """
    strings = ('repo', 'driver', 'with')
    counters = ('format', 'revision', 'rounds', 'max_rounds', 'execution_attempts')
    nullable = ('base', 'base_sha', 'head', 'thread', 'plan_sha')
    return (all(isinstance(state.get(k), str) and state[k] for k in strings)
            and isinstance(state.get('title'), str)
            and Path(state['repo']).is_absolute()
            and state['driver'] in DEFAULT_WITH
            and state['with'] in (*DEFAULT_WITH, 'antigravity')
            and state['driver'] != state['with']
            and (state['with'] != 'antigravity' or state['mode'] in AGY_MODES)
            and all(type(state.get(k)) is int and state[k] >= 0 for k in counters)
            and state['max_rounds'] > 0
            and all(k in state and (state[k] is None or isinstance(state[k], str)) for k in nullable)
            and type(state.get('briefed')) is bool
            and 'dirty' in state and (state['dirty'] is None or type(state['dirty']) is bool)
            and isinstance(state.get('executions'), list))


def expected_format(state):
    if static_respond(state):
        return STATIC_RESPOND_FORMAT
    return RESPOND_FORMAT if state['mode'] == 'respond' else REVIEW_FORMAT if state['mode'] == 'review' else FORMAT


def completed_archive(state):
    """A finished review/respond record of any supported format: readable, never writable."""
    return (candidate_mode(state) and state.get('format') in ARCHIVE_FORMATS
            and state.get('status') in TERMINAL)


def pre_bundle_archive(state):
    """A completed format-5 respond record that pinned one supplied envelope, before bundles/history."""
    return completed_archive(state) and state['format'] == 5 and 'bundle' not in state.get('artifacts', {})


def readable(state):
    """Replay/status may read this record: current format, or a completed archive."""
    return completed_archive(state) or state.get('format') == expected_format(state)


def unusable(state):
    if state.get('mode') not in GUIDANCE \
            or state.get('format') != expected_format(state):
        return 'run created by an older consult.py; start a new run with `new`'
    static = static_respond(state)
    if (type(state.get('verify')) is not bool or (state['verify'] and not candidate_mode(state))
            or (static and (state.get('with') != 'antigravity' or state['verify']
                            or state.get('executions') != [] or state.get('execution_attempts') != 0))
            or (state['mode'] == 'respond' and not static and not state['verify'])
            or (state['verify'] and state.get('with') == 'antigravity'
                and not isinstance(state.get('antigravity_runner'), dict))):
        return 'run has invalid or missing verify state; start a new run with `new`'
    if state['status'] == 'in-progress':
        return ('a turn ended before its repository check finished; the repository is unverified: '
                'inspect it, then start a new run with `new`. A counterpart that outlived the killed '
                'consult.py may still be running')
    if state['status'] != 'open':
        return f'run is {state["status"]}; start a new one with `new`'
    return None


def open_or_fail(state):
    if unusable(state):
        raise Failed(unusable(state))
