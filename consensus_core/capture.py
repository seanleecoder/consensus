"""Capture boundary for the consensus CLI."""
from pathlib import Path
import json
import re

import check_env

from .config import CLAUDE_VERIFY_TOOLS
from .errors import Failed
from .storage import sha256


def ndjson_lines(out):
    """Split NDJSON on newline only. str.splitlines() also breaks on U+2028,
    U+2029 and NEL, which may appear literally inside valid JSON strings.
    Its other separators (CR, VT, FF, U+001C-U+001E) must be escaped there."""
    return out.split('\n')


def lenient_events(out):
    """The parsable JSON objects in out, skipping prose lines. Never an execution-stream validator."""
    events = []
    for line in ndjson_lines(out):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def stream_events(out, provider):
    try:
        events = [json.loads(line) for line in ndjson_lines(out) if line.strip()]
    except ValueError:
        raise Failed(f'{provider} printed malformed or truncated NDJSON') from None
    if not events or not all(isinstance(e, dict) for e in events):
        raise Failed(f'{provider} printed a non-object event or no events')
    return events


def claude_field(container, key, kind, what, default):
    """container[key] when it has the expected type, default when absent. Any other shape is
    malformed: never skipped, since a skipped denial could change execution attribution."""
    value = container.get(key, default)
    if not isinstance(value, kind):
        raise Failed(f'claude returned a malformed {what}')
    return value


def claude_denials(event):
    """A Claude result event's permission denials (null or absent: none), each as
    (tool_use_id, tool_name, command); shared by captured and ordinary turns."""
    denials = event.get('permission_denials')
    if denials is None:
        return []
    if not isinstance(denials, list):
        raise Failed('claude returned malformed permission_denials')
    found = []
    for denial in denials:
        if not isinstance(denial, dict):
            raise Failed('claude returned a malformed permission denial')
        input_ = claude_field(denial, 'tool_input', dict, 'permission denial input', {})
        found.append((
            claude_field(denial, 'tool_use_id', (str, type(None)), 'permission denial tool_use_id', None),
            claude_field(denial, 'tool_name', str, 'permission denial tool_name', '?'),
            claude_field(input_, 'command', (str, type(None)), 'permission denial command', None),
        ))
    return found


def command_events(provider, events):
    """Observed activity only. Missing metadata stays null; requests/denials are not
    executions. Unknown formats are visible and cannot certify an executed claim."""
    commands, limitations = {}, []
    cwd = None
    if provider == 'codex':
        for event in events:
            kind, item = event.get('type'), event.get('item', {})
            if kind in ('item.started', 'item.updated', 'item.completed'):
                if not isinstance(item, dict):
                    raise Failed('codex returned a malformed item event')
                if item.get('type') == 'command_execution':
                    id_ = item.get('id')
                    if not isinstance(id_, str) or not isinstance(item.get('command'), str):
                        raise Failed('codex returned a malformed command event')
                    code = item.get('exit_code')
                    completed = (kind == 'item.completed' and type(code) is int
                                 and item.get('status') in ('completed', 'failed'))
                    commands[id_] = {'id': id_, 'command': item['command'], 'cwd': item.get('cwd'),
                                     'output': item.get('aggregated_output'), 'exit_code': code,
                                     'status': 'completed' if completed else 'uncompleted',
                                     'metadata': {'event': kind, 'status': item.get('status')}}
                    if kind == 'item.completed' and not completed:
                        limitations.append(f'unrecognized command completion {id_}')
                elif item.get('type') not in ('agent_message', 'reasoning', 'todo_list'):
                    limitations.append(f'unsupported Codex item: {item.get("type")}')
            elif kind not in ('thread.started', 'turn.started', 'turn.completed'):
                limitations.append(f'unsupported Codex event: {kind}')
    else:
        uses, results, denials = {}, {}, set()
        progress = set()
        for event in events:
            kind = event.get('type')
            if kind == 'system' and event.get('subtype') == 'init':
                cwd = event.get('cwd')
            elif kind in ('assistant', 'user'):
                content = claude_field(event, 'message', dict, 'message', {}).get('content', [])
                if not isinstance(content, list):
                    raise Failed('claude returned malformed message content')
                for block in content:
                    if not isinstance(block, dict):
                        raise Failed('claude returned a non-object message block')
                    if block.get('type') == 'tool_use':
                        uses[block.get('id')] = block
                        if block.get('name') not in (*CLAUDE_VERIFY_TOOLS.split(','), 'StructuredOutput'):
                            limitations.append(f'unsupported Claude tool: {block.get("name")}')
                    elif block.get('type') == 'tool_result':
                        results[block.get('tool_use_id')] = (block, event)
                for meta in claude_field(event, 'tool_result_meta', list, 'tool_result_meta', []):
                    if not isinstance(meta, dict):
                        raise Failed('claude returned a malformed tool_result_meta entry')
                    decision = claude_field(meta, 'permission_decision', dict, 'permission decision', {})
                    if decision.get('decision') in ('deny', 'reject'):
                        denials.add(meta.get('id'))
            elif kind == 'result':
                for tool_use_id, tool_name, _ in claude_denials(event):
                    if tool_use_id:
                        denials.add(tool_use_id)
                    elif tool_name == 'Bash':
                        limitations.append('Bash denial without tool_use_id; execution cannot be correlated')
            elif kind == 'tool_progress':
                # Native Bash heartbeats have synthetic IDs; only their parent
                # names a real tool use. Progress never supplies completion data.
                parent, id_, elapsed = (event.get('parent_tool_use_id'), event.get('tool_use_id'),
                                        event.get('elapsed_time_seconds'))
                if (event.get('heartbeat') is True and event.get('tool_name') == 'Bash'
                        and isinstance(parent, str) and parent and isinstance(id_, str)
                        and re.fullmatch(re.escape(parent) + r'-heartbeat-\d+', id_)
                        and type(elapsed) in (int, float) and 0 <= elapsed < float('inf')):
                    progress.add(parent)
                else:
                    limitations.append('unrecognized Claude tool_progress')
            elif kind not in ('system', 'rate_limit_event'):
                limitations.append(f'unsupported Claude event: {kind}')
        for parent in sorted(progress):
            if uses.get(parent, {}).get('name') != 'Bash':
                limitations.append(f'Claude tool_progress for unknown or non-Bash tool use {parent}')
        for id_, use in uses.items():
            if use.get('name') != 'Bash':  # StructuredOutput never counts as Bash.
                continue
            command = claude_field(use, 'input', dict, 'Bash request', {}).get('command')
            if not isinstance(id_, str) or not isinstance(command, str):
                raise Failed('claude returned a malformed Bash request')
            block, event = results.get(id_, ({}, {}))
            native = event.get('tool_use_result')
            output = block.get('content')
            background = isinstance(native, dict) and bool(native.get('backgroundTaskId'))
            # Foreground failures use a string wrapper in Claude 2.1.310. Require
            # both its error flag and the matching native wrapper; stdout alone
            # (even "Exit code 7") is never exit metadata.
            error_exit = (re.match(r'Exit code ([1-9]\d*)(?:\n|$)', output)
                          if block.get('is_error') is True and isinstance(output, str)
                          and isinstance(native, str) and native == 'Error: ' + output else None)
            terminal = (isinstance(native, dict) and not background
                        and isinstance(native.get('stdout'), str) and isinstance(native.get('stderr'), str)
                        and native.get('interrupted') is False) or error_exit is not None
            executed = id_ not in denials and terminal
            code = native.get('exitCode', native.get('exit_code')) if isinstance(native, dict) else None
            if error_exit is not None:
                code = int(error_exit[1])
            commands[id_] = {'id': id_, 'command': command, 'cwd': cwd, 'output': output,
                             'exit_code': code, 'status': ('denied' if id_ in denials else
                                                         'completed' if executed else
                                                         'background' if background else 'uncompleted'),
                             'metadata': {'is_error': block.get('is_error'), 'native': native,
                                          'permission': event.get('tool_result_meta')}}
            if id_ not in denials and not executed and not background:
                limitations.append(f'Bash request {id_} has no recognized completed execution')
        for id_, (block, event) in results.items():
            if id_ not in uses:
                limitations.append(f'unmatched Claude tool result: {id_}')
    if any(c['status'] == 'uncompleted' for c in commands.values()):
        limitations.append('uncompleted command requests are not execution evidence')
    return {'commands': list(commands.values()), 'limitations': list(dict.fromkeys(limitations))}


def execution_history(run, state):
    """Hash-pinned cumulative artifacts, on the same frozen source and counterpart."""
    history = []
    for pin in state['executions']:
        n = pin['turn']
        root = Path(run) / 'executions' / f'{n:03}'
        if sha256(root / 'raw.ndjson') != pin['raw_sha'] or sha256(root / 'commands.json') != pin['sha']:
            raise Failed(f'execution ledger {n} does not match its hash; run refused')
        data = json.loads((root / 'commands.json').read_text())
        if data['scope'] != state['scope'] or data['provider'] != state['with'] \
                or data['session'] != state['thread'] or data['turn'] != n:
            raise Failed(f'execution ledger {n} has wrong scope, provider, session or turn; run refused')
        if state['mode'] == 'respond' and (data.get('source_sha') != state['supplied']['sha']
                                         or data.get('initial_sha') != state['initial']['sha']):
            raise Failed(f'execution ledger {n} has wrong supplied source or initial draft; run refused')
        if state['with'] == 'antigravity' and (not state.get('antigravity_runner')
                                                or data.get('runner') != state['antigravity_runner']):
            raise Failed(f'execution ledger {n} has wrong Antigravity runner identity; run refused')
        history.append(data)
    return history


def execution_note(history):
    lines = ['\nObserved counterpart commands (cumulative; source-bound, not proof of candidate truth):']
    if not history:
        lines.append('No completed commands observed yet.')
    for turn_ in history:
        lines.append(f'Turn {turn_["turn"]} ({turn_["phase"]}, {turn_["provider"]}, '
                     f'session {turn_["session"]}): {turn_["artifact"]}')
        for command in turn_['commands']:
            request = (command.get('metadata') or {}).get('request')
            target = ''
            if isinstance(request, dict) and request.get('kind') == 'unittest':
                target = f'unittest {request["path"]} {request["target"]}\n  '
            lines.append(f'- {command["status"]}; cwd={command["cwd"]!r}; exit={command["exit_code"]!r}; '
                         f'{target}{command["command"][:1000]}\n  output: {str(command["output"])[:1000]}')
        if not turn_['commands']:
            lines.append('No command activity observed in this turn.')
        if turn_['limitations']:
            lines.append('Capture incomplete: ' + '; '.join(turn_['limitations'])
                         + '. Re-run CONSENSUS_VERIFY=1 python3 -m unittest '
                         'tests.test_consensus_verify_gates -v on the installed runtimes.')
    return '\n'.join(lines)


def has_execution(history):
    return any(not t['limitations'] and any(c['status'] == 'completed' for c in t['commands']) for t in history)


def verification_scratch(repo):
    """Use writable system tmp, even when TMPDIR points inside the reviewed tree."""
    try:
        return check_env.scratch(outside=repo)
    except check_env.Unavailable as error:
        raise Failed('verification needs a writable system temporary directory outside the repository') from error
