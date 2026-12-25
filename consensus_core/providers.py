"""Counterpart dispatch and the Claude and Codex adapters."""
from pathlib import Path
import json
import os
import tempfile

from . import antigravity, cursor, discovery, grok, harness_config, platform_policy
from .capture import claude_denials, command_events, lenient_events, stream_events
from .config import (
    CLAUDE_REVIEW_ALLOWED, CLAUDE_REVIEW_TOOLS, CLAUDE_TOOLS, CLAUDE_VERIFY_TOOLS,
    CODEX_DISABLED, QUIET_GIT, harness_env, model_flags,
)
from .errors import Exited, Failed
from .integrity import git_directories, write_context
from .process import bounded_result
from .rendering import denied_note


def codex_flags(last, phase='ask', **sandbox_kwargs):
    return ['--ignore-user-config', '--ignore-rules', *model_flags('codex'),
            *[arg for feature in CODEX_DISABLED for arg in ('--disable', feature)],
            *platform_policy.codex_sandbox_args(phase, **sandbox_kwargs), '--json', '-o', str(last)]


def codex_argv(thread, last, schema_path, phase='ask', **sandbox_kwargs):
    argv = ['codex', 'exec', *(['resume', thread] if thread else []),
            *codex_flags(last, phase, **sandbox_kwargs)]
    return argv + (['--output-schema', str(schema_path)] if schema_path else []) + ['-']


def codex_review_argv(base_sha, last):
    """Codex's /review, headless. It takes no instructions alongside --base (clap refuses
    both), and starts a thread that `exec resume` continues with the review in context."""
    return ['codex', 'exec', 'review', *(['--base', base_sha] if base_sha else ['--uncommitted']),
            *codex_flags(last, 'native-review')]


def codex_env():
    """A child environment for Codex; the parent's is never changed."""
    return {**os.environ, **QUIET_GIT}


def codex_turn(run, state, session, prompt, schema, scope, capture=None):
    with tempfile.TemporaryDirectory(prefix='consensus-') as tmp:
        last, schema_path = Path(tmp) / 'last.txt', Path(tmp) / 'schema.json'
        if schema:
            schema_path.write_text(json.dumps(schema))
        if prompt is None:
            # The native range's start: a follow-up's narrowed start, else the pinned base.
            argv = codex_review_argv(scope.split('...')[0] if scope else state['base_sha'], last)
        elif capture is not None:
            readable = [Path(run) / 'executions']
            if state['mode'] == 'respond' and (Path(run) / 'sources').exists():
                readable.append(Path(run) / 'sources')
            git_dirs = git_directories(state['repo']) if platform_policy.platform_kind() == 'darwin' else ()
            argv = codex_argv(
                session, last, schema and schema_path, phase='verify',
                repo=state['repo'], scratch=capture['scratch'],
                readable_dirs=readable, git_dirs=git_dirs,
                state_root=Path(run).resolve().parent,
            )
        else:
            argv = codex_argv(session, last, schema and schema_path)
        env = codex_env()
        if capture is not None:
            env['PYTHONDONTWRITEBYTECODE'] = '1'
            if platform_policy.platform_kind() == 'darwin':
                env['GIT_CONFIG_GLOBAL'] = '/dev/null'
                env['GIT_CONFIG_NOSYSTEM'] = '1'
                env['TMPDIR'] = str(platform_policy.canonical_path(capture['scratch']))
                # Silence git's ~/.config/git/ignore EPERM warning under :minimal Seatbelt.
                count = int(env.get('GIT_CONFIG_COUNT', '0'))
                env['GIT_CONFIG_COUNT'] = str(count + 1)
                env[f'GIT_CONFIG_KEY_{count}'] = 'core.excludesFile'
                env[f'GIT_CONFIG_VALUE_{count}'] = '/dev/null'
        out, _ = bounded_result(argv, prompt or '', state['repo'], env,
                                raw=capture['raw'] if capture is not None else None)
        if capture is not None:
            events = stream_events(out, 'codex')
        else:
            events = lenient_events(out)  # Codex prints the odd non-JSON line; the checks below decide.
        if not any(e.get('type') == 'turn.completed' for e in events):
            errors = [e for e in events if e.get('type') in ('turn.failed', 'error')]
            raise Failed(f'codex turn did not complete: {json.dumps(errors)[:600]}')
        thread = next((e.get('thread_id') for e in events if e.get('type') == 'thread.started'), None)
        if capture is not None:
            if sum(e.get('type') == 'turn.completed' for e in events) != 1 \
                    or events[-1].get('type') != 'turn.completed' \
                    or [e.get('thread_id') for e in events if e.get('type') == 'thread.started'] != [thread]:
                raise Failed('codex verification stream has missing or ambiguous terminal/session events')
            capture.update(command_events('codex', events))
        return thread, last.read_text() if last.exists() else '', ''


def claude_result(stdout):
    """Claude's single terminal result from JSON or stream-JSON stdout, or None when it is
    missing, malformed or ambiguous. Used for diagnostics only, never to accept an answer."""
    candidates = [e for e in lenient_events(stdout or '') if e.get('type') == 'result']
    if not candidates:
        try:
            event = json.loads(stdout or '')
        except ValueError:
            return None
        candidates = [event] if isinstance(event, dict) and event.get('type') == 'result' else []
    return candidates[0] if len(candidates) == 1 else None


def claude_exit(failure):
    """A nonzero Claude exit, named from its terminal result where possible (the CLI reports
    structured-output exhaustion on stdout with an empty stderr). The turn still fails."""
    result = claude_result(failure.stdout)
    if result is None:
        detail = failure.stderr.strip()[-600:] or 'no terminal result on stdout and nothing on stderr'
    elif result.get('is_error') is False and result.get('subtype') == 'success':
        detail = 'it reported success, but a nonzero exit is a failure'
    else:
        errors = result.get('errors')
        named = [str(result.get(k)) for k in ('subtype', 'terminal_reason') if result.get(k)]
        texts = [str(e) for e in errors] if isinstance(errors, list) else []
        detail = '; '.join(named + texts)[:600] or failure.stderr.strip()[-600:] or 'an error result without detail'
    error = Exited(f'claude exited {failure.code}: {detail}', failure.code, failure.stdout, failure.stderr)
    if result is not None and result.get('subtype') == 'error_max_structured_output_retries':
        error.hint = 'structured-output'
    return error


def claude_turn(run, state, session, prompt, schema, scope, capture=None):
    blind_review = prompt is None
    readable_dirs = []
    if blind_review:  # Its /review (code-review) on the run's scope; without a base, the current diff.
        tools, allowed, extra = CLAUDE_REVIEW_TOOLS, CLAUDE_REVIEW_ALLOWED, []
        prompt = ' '.join(['/code-review', *([scope] if scope else [])])
    else:
        context = Path(run) / 'context'
        tools = allowed = CLAUDE_VERIFY_TOOLS if capture is not None else CLAUDE_TOOLS
        extra = ['--add-dir', str(context)]
        readable_dirs.append(context)
        delta = discovery.delta_range(run, state)  # None outside respond --discover.
        if capture is not None:
            prompt = write_context(state['repo'], context, scope,
                                   'You have Bash for this verification discussion.', delta=delta) + prompt
            executions = Path(run) / 'executions'
            extra += ['--add-dir', str(capture['scratch']), '--add-dir', str(executions)]
            readable_dirs.append(executions)
            if state['mode'] == 'respond':
                sources = Path(run) / 'sources'
                extra += ['--add-dir', str(sources)]
                readable_dirs.append(sources)
        else:
            prompt = write_context(state['repo'], context, scope, delta=delta) + prompt
    settings = harness_config.claude_settings(
        **platform_policy.claude_sandbox_settings(
            repo=state['repo'],
            run=run,
            state_root=Path(run).resolve().parent,
            scratch=capture['scratch'] if capture is not None else None,
            readable_dirs=readable_dirs,
            blind_review=blind_review,
        )
    )
    argv = ['claude', '-p', '--output-format', 'stream-json' if capture is not None else 'json',
            *(['--verbose'] if capture is not None else []), *harness_config.CLAUDE_FLAGS, *model_flags('claude'),
            '--tools', tools, '--allowedTools', allowed, '--disallowedTools', 'mcp__*',
            '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}', *extra,
            '--settings', json.dumps(settings)]
    argv += ['--resume', session] if session else []
    argv += ['--json-schema', json.dumps(schema)] if schema else []
    env = harness_env(harness_config.claude_env, ENABLE_CLAUDEAI_MCP_SERVERS='false',
                      **({'PYTHONDONTWRITEBYTECODE': '1'} if capture is not None else {}))
    try:
        out, _ = bounded_result(argv, prompt, state['repo'], env,
                                raw=capture['raw'] if capture is not None else None)
    except Exited as failure:
        raise claude_exit(failure) from None
    try:
        if capture is not None:
            events = stream_events(out, 'claude')
            results = [e for e in events if e.get('type') == 'result']
            if len(results) != 1 or events[-1].get('type') != 'result':
                raise Failed('claude verification stream needs exactly one terminal result')
            event = results[0]
            if any(e.get('session_id', event.get('session_id')) != event.get('session_id') for e in events):
                raise Failed('claude verification stream has mismatched session IDs')
            capture.update(command_events('claude', events))
        else:
            event = json.loads(out)
    except ValueError:
        raise Failed('claude printed no JSON result') from None
    if not isinstance(event, dict) or event.get('type') != 'result' or event.get('is_error') is not False \
            or event.get('subtype') != 'success':
        raise Failed(f'claude turn failed: {json.dumps(event)[:600]}')
    if schema and not isinstance(event.get('structured_output'), dict):
        raise Failed('claude returned no structured verdict')
    text = json.dumps(event['structured_output']) if schema else event.get('result') or ''
    denied = [command or tool_name for _, tool_name, command in claude_denials(event)]
    return event.get('session_id'), text, denied_note(denied)


TURN = {'codex': codex_turn, 'claude': claude_turn, 'antigravity': antigravity.antigravity_turn,
        'grok': grok.grok_turn, 'cursor': cursor.cursor_turn}


def side_of(state, side):
    """(harness, the dict holding its session and briefed flag, the session's key). The
    counterpart's is the run's thread; the driver side's own review is kept apart from it."""
    if side == 'counterpart':
        return state['with'], state, 'thread'
    return state['driver'], state['sides']['driver'], 'session'
