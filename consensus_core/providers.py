"""Providers boundary for the consensus CLI."""
from pathlib import Path
import json
import os
import re
import shutil
import tempfile

import check_env
import harness_config

from . import discovery
from .capture import command_events, lenient_events, stream_events
from .config import (
    AGY_AGENT, AGY_AGENT_NAME, AGY_SHA256, AGY_TEXT, AGY_VERSION, CLAUDE_REVIEW_ALLOWED,
    CLAUDE_REVIEW_TOOLS, CLAUDE_TOOLS, CLAUDE_VERIFY_TOOLS, CODEX_DISABLED, DEFAULT_WITH, QUIET_GIT,
    harness_env,
)
from .errors import Failed
from .integrity import git, write_context
from .process import bounded, bounded_result
from .rendering import denied_note
from .storage import sha256


def codex_flags(last):
    return ['--ignore-user-config', '--ignore-rules', *[arg for feature in CODEX_DISABLED for arg in ('--disable', feature)],
            '-c', 'sandbox_mode="read-only"', '-c', 'approval_policy="never"', '--json', '-o', str(last)]


def codex_argv(thread, last, schema_path):
    argv = ['codex', 'exec', *(['resume', thread] if thread else []), *codex_flags(last)]
    return argv + (['--output-schema', str(schema_path)] if schema_path else []) + ['-']


def codex_review_argv(base_sha, last):
    """Codex's /review, headless. It takes no instructions alongside --base (clap refuses
    both), and starts a thread that `exec resume` continues with the review in context."""
    return ['codex', 'exec', 'review', *(['--base', base_sha] if base_sha else ['--uncommitted']), *codex_flags(last)]


def codex_env(cwd):
    """A child environment for the Codex launcher; the parent's is never changed."""
    return check_env.codex_launch_env({**os.environ, **QUIET_GIT}, cwd)


def codex_turn(run, state, session, prompt, schema, scope, capture=None):
    with tempfile.TemporaryDirectory(prefix='consensus-') as tmp:
        last, schema_path = Path(tmp) / 'last.txt', Path(tmp) / 'schema.json'
        if schema:
            schema_path.write_text(json.dumps(schema))
        if prompt is None:
            # The native range's start: a follow-up's narrowed start, else the pinned base.
            argv = codex_review_argv(scope.split('...')[0] if scope else state['base_sha'], last)
        else:
            argv = codex_argv(session, last, schema and schema_path)
        env = codex_env(state['repo'])
        if capture is not None:
            env['PYTHONDONTWRITEBYTECODE'] = '1'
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
        return thread, last.read_text() if last.exists() else '', []


def claude_turn(run, state, session, prompt, schema, scope, capture=None):
    if prompt is None:  # Its /review (code-review) on the run's scope; without a base, the current diff.
        tools, allowed, extra = CLAUDE_REVIEW_TOOLS, CLAUDE_REVIEW_ALLOWED, []
        prompt = ' '.join(['/code-review', *([scope] if scope else [])])
    else:
        context = Path(run) / 'context'
        tools = allowed = CLAUDE_VERIFY_TOOLS if capture is not None else CLAUDE_TOOLS
        extra = ['--add-dir', str(context)]
        delta = discovery.delta_range(run, state)  # None outside respond --discover.
        if capture is not None:
            prompt = write_context(state['repo'], context, scope,
                                   'You have Bash for this verification discussion.', delta=delta) + prompt
            extra += ['--add-dir', str(capture['scratch']), '--add-dir', str(Path(run) / 'executions')]
            if state['mode'] == 'respond':
                extra += ['--add-dir', str(Path(run) / 'sources')]
        else:
            prompt = write_context(state['repo'], context, scope, delta=delta) + prompt
    argv = ['claude', '-p', '--output-format', 'stream-json' if capture is not None else 'json',
            *(['--verbose'] if capture is not None else []), *harness_config.CLAUDE_FLAGS,
            '--tools', tools, '--allowedTools', allowed, '--disallowedTools', 'mcp__*',
            '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}', *extra,
            '--settings', json.dumps(harness_config.claude_settings())]
    argv += ['--resume', session] if session else []
    argv += ['--json-schema', json.dumps(schema)] if schema else []
    env = harness_env(harness_config.claude_env, cwd=state['repo'], ENABLE_CLAUDEAI_MCP_SERVERS='false',
                      **({'PYTHONDONTWRITEBYTECODE': '1'} if capture is not None else {}))
    out, _ = bounded_result(argv, prompt, state['repo'], env,
                            raw=capture['raw'] if capture is not None else None)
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
    denied = [d.get('tool_input', {}).get('command') or d.get('tool_name', '?')
              for d in event.get('permission_denials') or []]
    return event.get('session_id'), text, denied


def antigravity_env():
    return harness_env(AGY_CLI_DISABLE_AUTO_UPDATE='true', AGENT_NOTIFY='0')


def antigravity_config(gemini):
    """Flags for a fresh global discovery root that uses the login in place."""
    return ['--gemini_dir', str(gemini), '--app_data_dir',
            os.path.relpath(Path.home() / '.gemini/antigravity-cli', gemini)]


def antigravity_runtime():
    """Check the resolved executable, without loading a project or making a model call."""
    executable = shutil.which('agy')
    if not executable:
        raise Failed('antigravity requires agy on PATH')
    try:
        path = Path(executable).resolve(strict=True)
        before = sha256(path)
        out = bounded([str(path), '--version'], '', tempfile.gettempdir(), antigravity_env(), model=False)
        after = sha256(path)
        if before != after or Path(shutil.which('agy') or '').resolve() != path:
            raise Failed('antigravity executable changed during verification')
    except OSError as error:
        raise Failed(f'cannot verify antigravity executable: {error}') from None
    version = out.strip()
    if (version, after) != (AGY_VERSION, AGY_SHA256):
        raise Failed(f'unsupported agy build ({version}); revalidate the Antigravity gates before updating the pin')
    return {'path': str(path), 'version': version, 'sha256': after}


def antigravity_result(out, err, session, schema):
    events = stream_events(out, 'antigravity')
    results = [event.get('result') for event in events if event.get('event') == 'result']
    if len(results) != 1 or events[-1].get('event') != 'result' or not isinstance(results[0], dict):
        raise Failed('antigravity did not return exactly one terminal result')
    result = results[0]
    if result.get('status') != 'SUCCESS':
        raise Failed(f'antigravity turn did not succeed: {result.get("status")!r}')
    identifier = result.get('conversation_id')
    init_ids = [event.get('conversation_id') for event in events if event.get('event') == 'init']
    if not isinstance(identifier, str) or not identifier.strip() or init_ids != [identifier] \
            or (session and identifier != session):
        raise Failed('antigravity returned missing or mismatched conversation IDs')
    if re.search(r'conversation[^\n]*(?:not found|starting (?:a )?new)', err, re.I):
        raise Failed('antigravity resumed a missing conversation by starting a new one')
    denials = result.get('denied_actions', [])
    if not isinstance(denials, list) or not all(isinstance(d, dict) for d in denials):
        raise Failed('antigravity returned malformed denied_actions')
    denied = [str(d.get('display_name') or d.get('action') or 'unknown tool') for d in denials]
    if re.search(r'auto.denied|permission.denied', err, re.I):
        denied.append('Antigravity reported a permission denial; see antigravity/stderr.txt')
    structured = result.get('structured_output')
    if not isinstance(structured, dict):
        raise Failed('antigravity returned no structured answer; inspect antigravity/stderr.txt'
                     + denied_note(denied))
    if schema:
        text = json.dumps(structured)
    else:
        if set(structured) != {'answer'} or not isinstance(structured['answer'], str):
            raise Failed('antigravity returned an invalid text-answer envelope')
        text = structured['answer']
    return identifier, text, denied


def antigravity_workspace(run, create=True):
    """Only our agent may be discovered here. Never --add-dir the target repository:
    on 1.4.4 its same-name agent wins. Read external absolute paths instead."""
    workspace = Path(run) / 'antigravity/workspace'
    agents = workspace / '.agents/agents'
    agent = agents / f'{AGY_AGENT_NAME}.md'
    if workspace.parent.is_symlink() or workspace.is_symlink():
        raise Failed('antigravity controlled workspace is a symlink')
    if not workspace.exists():
        if not create:
            raise Failed('antigravity controlled workspace disappeared')
        workspace.mkdir(parents=True)
        git(workspace, 'init', '-q', '--template=')
        agents.mkdir(parents=True)
        agent.write_text(AGY_AGENT)
    if agents.parent.is_symlink() or agents.is_symlink():
        raise Failed('antigravity controlled agent directory is a symlink')
    if (workspace / '.git').is_symlink() or not (workspace / '.git').is_dir() \
            or agent.is_symlink() or not agent.is_file() or agent.read_text() != AGY_AGENT \
            or set(p.name for p in workspace.iterdir()) != {'.git', '.agents'} \
            or set(p.name for p in agents.parent.iterdir()) != {'agents'} \
            or set(p.name for p in agents.iterdir()) != {agent.name}:
        raise Failed('antigravity controlled agent or workspace changed; start a new run')
    return workspace


def antigravity_turn(run, state, session, prompt, schema, scope, capture=None):  # Never verifies.
    if state['mode'] not in ('plan', 'debug') or state['driver'] not in DEFAULT_WITH or prompt is None:
        raise Failed('antigravity supports only a Claude or Codex driver in plan/debug mode; native review is unverified')
    runtime = state.get('antigravity_runtime')
    if not isinstance(runtime, dict) or antigravity_runtime() != runtime:
        raise Failed('antigravity runtime is missing or changed; start a new verified run')
    workspace = antigravity_workspace(run)
    context = Path(run) / 'context'
    prompt = (f'The repository to investigate is {state["repo"]}. '
              'Read and search absolute paths directly.\n\n'
              + write_context(state['repo'], context, scope) + prompt)
    message = json.dumps({'event': 'user', 'message': {'content': prompt}}) + '\n'
    # Global MCP starts before inheritCustomizations takes effect. Give each
    # call a fresh global discovery root, retaining the login in its original
    # app-data directory. Neither credentials nor settings are copied/edited.
    with tempfile.TemporaryDirectory(prefix='consensus-agy-config-') as tmp:
        gemini = Path(tmp)
        (gemini / 'config').mkdir()
        argv = [runtime['path'], *antigravity_config(gemini), '--agent', AGY_AGENT_NAME, '--input-format', 'stream-json',
                '--output-format', 'stream-json', '--disable-slash-commands',
                '--print-timeout=0', '--json-schema', json.dumps(schema or AGY_TEXT)]
        if session:
            argv += ['--conversation', session]
        out, err = bounded_result(argv, message, workspace, antigravity_env(),
                                   Path(run) / 'antigravity/stderr.txt')
    # Refuse a changed runtime/agent before accepting an answer. A failed call
    # has no answer to accept: preserve its error or cancellation without
    # starting more processes. turn() still verifies the repository on failure.
    if antigravity_runtime() != runtime:
        raise Failed('antigravity runtime changed during the turn; answer refused')
    antigravity_workspace(run, create=False)
    return antigravity_result(out, err, session, schema)


TURN = {'codex': codex_turn, 'claude': claude_turn, 'antigravity': antigravity_turn}


def side_of(state, side):
    """(harness, the dict holding its session and briefed flag, the session's key). The
    counterpart's is the run's thread; the driver side's own review is kept apart from it."""
    if side == 'counterpart':
        return state['with'], state, 'thread'
    return state['driver'], state['sides']['driver'], 'session'
