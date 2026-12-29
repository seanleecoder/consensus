"""Optional append-only telemetry. Never an agreement or execution authority."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import hashlib
import json
import math
import platform
import sys
import time
import uuid

import check_env

from .capture import lenient_events
from .config import VERSION
from .storage import atomic, dumps, record

_CURRENT = ContextVar('consensus_metrics', default=None)


def warn(message):
    # Optional telemetry must also remain optional under PYTHONWARNINGS=error.
    try:
        print('consult: telemetry warning: ' + message, file=sys.stderr)
    except (OSError, UnicodeError):
        pass


def append(run, name, record):
    try:
        path = Path(run) / name
        if path.is_symlink():
            raise OSError('telemetry target is a symlink')
        with path.open('a', encoding='utf-8') as out:
            out.write(json.dumps(record, allow_nan=False) + '\n')
    except (OSError, ValueError, TypeError) as error:
        warn(str(error))


def runtime_sources(root):
    """The source fingerprint covers consult.py and consensus_core/ only, as when the skill
    lived in a toolkit tree: a .venv, a scratch script, tests/ or tools/ in the checkout are
    not the runtime. One combined sort keeps a clean checkout's digest unchanged."""
    root = Path(root)
    return sorted([root / 'consult.py', *(root / 'consensus_core').rglob('*.py')])


def runtime(root):
    digest = hashlib.sha256()
    for path in runtime_sources(root):
        record(digest, 'file', path.relative_to(root).as_posix(), path.read_bytes())
    # Every loaded agent-check lib/ helper plus the guidance it renders, labelled
    # relative to the agent-check checkout so moving an installation keeps the
    # fingerprint.
    lib = check_env.TOOLKIT / 'lib'
    loaded = {Path(module.__file__) for module in list(sys.modules.values())
              if getattr(module, '__file__', None)}
    shared = {path.relative_to(check_env.TOOLKIT).as_posix(): path
              for path in [*(path for path in loaded if path.parent == lib),
                           check_env.GUIDANCE_TEMPLATE]}
    shared_hashes = {}
    for name, path in sorted(shared.items()):
        shared_hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        record(digest, 'shared', name, shared_hashes[name])
    return {'version': VERSION, 'agent_check_version': check_env.VERSION,
            'source_sha256': digest.hexdigest(), 'shared_sources_sha256': shared_hashes,
            'python': sys.version,
            'executable': sys.executable, 'platform': platform.platform()}


def write_runtime(run, root):
    try:
        # Metadata is optional, just like counters. A failed write must not
        # change whether an otherwise valid run can reach agreement.
        atomic(Path(run) / 'runtime.json', dumps(runtime(root)))
    except (OSError, ValueError, TypeError) as error:
        warn(str(error))


def number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


EVENT_TYPES = ('assistant', 'thinking', 'tool_call', 'retry', 'connection', 'result', 'error',
               'item.started', 'item.completed', 'turn.completed', 'turn.failed')
AGY_EVENT_TYPES = ('init', 'step_update')
LAST_EVENTS = (*EVENT_TYPES, *AGY_EVENT_TYPES, 'tool_call.started', 'tool_call.completed', 'result.error')


def last_event(events, provider=None):
    # Closed labels only. Never copy a type, tool name or message from an unknown event.
    if provider == 'antigravity':
        for event in reversed(events):
            kind = event.get('event')
            if kind == 'result':
                result = event.get('result')
                return 'result' if isinstance(result, dict) and result.get('status') == 'SUCCESS' else 'result.error'
            if kind in AGY_EVENT_TYPES:
                return kind
        return None
    for event in reversed(events):
        kind = event.get('type')
        if kind == 'result' and event.get('is_error') is True:
            return 'result.error'
        if kind == 'tool_call' and event.get('subtype') in ('started', 'completed'):
            return 'tool_call.' + event['subtype']
        if kind in EVENT_TYPES:
            return kind
    return None


def usage(provider, output):
    return event_usage(provider, lenient_events(output))


def event_usage(provider, events):
    """Read only observed terminal usage; missing or malformed stays unknown.

    Codex input includes cached input. Claude input/cache-write/cache-read are
    separate counters, and so are the camelCase ones of Grok and Cursor, which report no cost. Neither is a count of unique prompt bytes or session cost.
    """
    result = {'uncached_input_tokens': None, 'cache_write_tokens': None,
              'cache_read_tokens': None, 'output_tokens': None,
              'session_cumulative_cost_usd': None, 'native_duration_ms': None}
    # Non-captured Codex can include informational prose, so unparsable lines are
    # skipped. This parser is not the execution-stream validator and must not repair that stream.
    terminal = [e for e in events if e.get('type') ==
                ('turn.completed' if provider == 'codex' else 'result')]
    if len(terminal) != 1:
        return result
    event = terminal[0]
    raw = event.get('usage')
    if raw is not None:
        if not isinstance(raw, dict):
            warn('malformed optional provider usage; counters unknown')
        else:
            keys = ({'input_tokens': 'uncached_input_tokens', 'cached_input_tokens': 'cache_read_tokens',
                     'output_tokens': 'output_tokens'} if provider == 'codex' else
                    {'inputTokens': 'uncached_input_tokens', 'cacheWriteTokens': 'cache_write_tokens',
                     'cacheReadTokens': 'cache_read_tokens', 'outputTokens': 'output_tokens'} if provider in ('grok', 'cursor') else
                    {'input_tokens': 'uncached_input_tokens', 'cache_creation_input_tokens': 'cache_write_tokens',
                     'cache_read_input_tokens': 'cache_read_tokens', 'output_tokens': 'output_tokens'})
            invalid = any(k in raw and (type(raw[k]) is not int or raw[k] < 0) for k in keys)
            if provider == 'codex' and 'input_tokens' in raw and 'cached_input_tokens' in raw and not invalid:
                invalid = raw['cached_input_tokens'] > raw['input_tokens']
            if invalid:
                warn('malformed optional provider usage; counters unknown')
            else:
                for key, target in keys.items():
                    result[target] = raw.get(key)
                if provider == 'codex':
                    total, cached = raw.get('input_tokens'), raw.get('cached_input_tokens')
                    result['uncached_input_tokens'] = total - cached if total is not None and cached is not None else None
    for key, target in (('total_cost_usd', 'session_cumulative_cost_usd'),
                        ('duration_ms', 'native_duration_ms')):
        if key in event:
            if number(event[key]):
                result[target] = event[key]
            else:
                warn('malformed optional ' + key + '; value unknown')
    return result


def record_context(context):
    return {k: v for k, v in context.items() if k != 'run' and not k.startswith('_')}


@contextmanager
def phase(run, *, phase, side, provider, retry_cause=None):
    context = {'run': Path(run), 'phase': phase, 'side': side, 'provider': provider,
               'call_id': uuid.uuid4().hex, 'retry_cause': retry_cause}
    token = _CURRENT.set(context)
    started = time.monotonic()
    append(run, 'metrics.jsonl', {'event': 'phase-start', **record_context(context),
                                'monotonic': started})
    try:
        yield
    except BaseException as error:
        append(run, 'failures.jsonl', {
            **record_context(context), 'event': 'phase-failure',
            'exception': type(error).__name__, 'message': str(error),
            **context.get('_native', {})})
        raise
    finally:
        ended = time.monotonic()
        append(run, 'metrics.jsonl', {'event': 'phase-end', **record_context(context),
                                    'monotonic': ended, 'elapsed_seconds': ended - started})
        _CURRENT.reset(token)


def start(started, prompt, *, model=True):
    context = _CURRENT.get()
    if context is None:
        return None
    identifier = uuid.uuid4().hex
    record = record_context(context)
    record.update(event='provider-call-start' if model else 'runtime-check-start',
                  invocation_id=identifier, monotonic_start=started, prompt_bytes=len(prompt.encode()))
    append(context['run'], 'metrics.jsonl', record)
    return identifier


def call(started, prompt, output, stderr, *, error=None, model=True, invocation_id=None):
    context = _CURRENT.get()
    if context is None:
        return
    if model:
        # Retain decoded native output until parsing and integrity checks finish.
        # A zero process exit can still be a failed provider turn or stream.
        context['_native'] = {'stdout': output, 'stderr': stderr}
    ended = time.monotonic()
    record = record_context(context)
    events = lenient_events(output)
    if model:
        record['last_event'] = last_event(events, context['provider'])
    record.update(event='provider-call' if model else 'runtime-check', monotonic_start=started, monotonic_end=ended,
                  elapsed_seconds=ended - started, prompt_bytes=len(prompt.encode()),
                  output_bytes=len(output.encode()), error=error,
                  prompt_bytes_basis=('CLI stdin or --prompt-file UTF-8 bytes; '
                                      'excludes system prompts and session history'),
                  output_bytes_basis='native stdout stream UTF-8 bytes',
                  invocation_id=invocation_id, command_seconds=None, usage=event_usage(context['provider'], events))
    append(context['run'], 'metrics.jsonl', record)
    if error:
        # Full diagnostics are ancillary; capture/ledger validation stays authoritative.
        append(context['run'], 'failures.jsonl', {**record, 'stdout': output, 'stderr': stderr})
        # Logged in full once; the phase-failure record need not repeat the streams.
        context.pop('_native', None)


def account_exhausted():
    # Only the provider adapter can confirm this after its integrity checks.
    context = _CURRENT.get()
    if context is not None:
        context['account_exhausted'] = True


def answer(text):
    context = _CURRENT.get()
    if context is not None:
        append(context['run'], 'metrics.jsonl', {
            **record_context(context),
            'event': 'phase-output', 'final_answer_bytes': len(text.encode('utf-8'))})
