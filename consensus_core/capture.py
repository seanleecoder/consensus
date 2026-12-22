"""Capture boundary for the consensus CLI."""
from pathlib import Path
import json
import re
import shlex

import check_env

from .config import CLAUDE_VERIFY_TOOLS, GROK_PLAIN_EVENTS
from .errors import Failed
from .storage import sha256

# Exact native agy run_command foreground completion wrapper observed on agy 1.5.32 / 1.6.0.
# Anchored at position 0 so command output mimicking "Command exited with code 0." is never
# misparsed as exit metadata.
AGY_COMMAND_OUTPUT = re.compile(
    r'Command exited with code (?P<code>\d+)\.'
    r'(?:\n\n(?P<notice>There were sandbox errors[^\n]+))?'
    r'\n\n(?:Command output:\n(?P<output>.*)|No output from the command\.)\Z',
    re.DOTALL,
)
AGY_BACKGROUND_OUTPUT = re.compile(r'Tool is running as a background task with task id: (?P<task_id>[^\s]+)')


def parse_agy_command_output(output):
    """Parse agy's native foreground run_command output envelope, or return None.

    Returns (exit_code, command_output, sandbox_notice) only on an exact full match.
    Never matches bare substrings, background notices, error strings or model prose.
    """
    if not isinstance(output, str):
        return None
    match = AGY_COMMAND_OUTPUT.fullmatch(output)
    if not match:
        return None
    return int(match['code']), (match['output'] if match['output'] is not None else ''), match['notice']


def _agy_error_text(error):
    if isinstance(error, str):
        return error
    if isinstance(error, dict):
        message = error.get('message')
        if isinstance(message, str) and message:
            return message
        return json.dumps(error, sort_keys=True)
    return ''


def _agy_denial_error(text):
    return bool(re.search(r'permission|denied', text, re.I))


def antigravity_events(events, *, cwd=None, session=None):
    """Antigravity's run_command step_update events, correlated by step_index and session.

    Only a DONE run_command step with no error and an exact native foreground exit envelope
    counts as completed execution. Background tasks, denials (in ERROR or DONE), uncompleted
    steps, duplicate terminal step_indexes, mismatched conversations or unattributed result
    denials never earn execution credit.
    """
    if not events or not all(isinstance(event, dict) for event in events):
        raise Failed('antigravity returned malformed stream events')
    results = [event.get('result') for event in events if event.get('event') == 'result']
    if len(results) != 1 or events[-1].get('event') != 'result' or not isinstance(results[0], dict):
        raise Failed('antigravity verification stream needs exactly one terminal result')
    result = results[0]
    conv_id = result.get('conversation_id')
    if not isinstance(conv_id, str) or not conv_id.strip() or (session and conv_id != session):
        raise Failed('antigravity verification stream has missing or mismatched conversation_id')
    init_ids = [event.get('conversation_id') for event in events if event.get('event') == 'init']
    if init_ids and any(identifier != conv_id for identifier in init_ids):
        raise Failed('antigravity verification stream has mismatched init conversation_id')
    denials = result.get('denied_actions')
    if denials is not None and (not isinstance(denials, list) or not all(isinstance(d, dict) for d in denials)):
        raise Failed('antigravity returned malformed denied_actions')
    command_denial_reported = any(
        d.get('action') == 'command' or d.get('display_name') in ('Bash', 'run_command')
        for d in (denials or ())
    )

    commands, terminal_seen, limitations = {}, set(), []
    for event in events:
        if event.get('event') != 'step_update':
            continue
        step = event.get('step_update')
        if not isinstance(step, dict):
            raise Failed('antigravity returned a malformed step_update')
        step_conv = step.get('conversation_id')
        if step_conv is not None and step_conv != conv_id:
            raise Failed('antigravity verification stream has mismatched step conversation_id')
        if step.get('tool_name') != 'run_command':
            continue
        step_index = step.get('step_index')
        info = step.get('tool_info')
        params = info.get('parameters') if isinstance(info, dict) else None
        command = params.get('CommandLine') if isinstance(params, dict) else None
        if type(step_index) is not int or step_index < 0 or not isinstance(command, str):
            raise Failed('antigravity returned a malformed run_command step')
        step_id = f'step-{step_index}'
        state = step.get('state')
        record = commands.setdefault(step_id, {
            'id': step_id, 'command': command, 'cwd': cwd, 'output': None,
            'exit_code': None, 'status': 'uncompleted',
            'metadata': {'step_index': step_index, 'state': state},
        })
        if state == 'ACTIVE':
            continue
        if step_index in terminal_seen:
            record['status'] = 'uncompleted'
            record['exit_code'] = None
            limitations.append(f'duplicate terminal Antigravity run_command step {step_index}')
            continue
        if state == 'ERROR':
            terminal_seen.add(step_index)
            err_text = _agy_error_text(info.get('error'))
            record['output'] = err_text or info.get('output')
            record['metadata'] = {'step_index': step_index, 'state': state, 'error': info.get('error')}
            if _agy_denial_error(err_text):
                record['status'] = 'denied'
            else:
                record['status'] = 'uncompleted'
                limitations.append(f'Antigravity run_command step {step_index} ended in ERROR')
        elif state == 'DONE':
            terminal_seen.add(step_index)
            raw_error = info.get('error')
            raw_output = info.get('output')
            if raw_error:
                err_text = _agy_error_text(raw_error)
                record['output'] = err_text or raw_output
                record['metadata'] = {'step_index': step_index, 'state': state, 'error': raw_error}
                if _agy_denial_error(err_text):
                    record['status'] = 'denied'
                else:
                    record['status'] = 'uncompleted'
                    limitations.append(f'Antigravity run_command step {step_index} reported an error inside DONE')
            elif isinstance(raw_output, str) and AGY_BACKGROUND_OUTPUT.match(raw_output):
                record['status'] = 'background'
                record['output'] = raw_output
                record['metadata'] = {'step_index': step_index, 'state': state, 'background': True}
            elif (parsed := parse_agy_command_output(raw_output)) is not None:
                code, body, sandbox_notice = parsed
                record['status'] = 'completed'
                record['exit_code'] = code
                record['output'] = body
                record['metadata'] = {'step_index': step_index, 'state': state, 'sandbox_notice': sandbox_notice}
            else:
                record['status'] = 'uncompleted'
                record['output'] = raw_output
                record['metadata'] = {'step_index': step_index, 'state': state}
                if isinstance(raw_output, str) and _agy_denial_error(raw_output):
                    record['status'] = 'denied'
                else:
                    limitations.append(
                        f'Antigravity run_command step {step_index} has no recognized foreground exit envelope'
                    )
        else:
            limitations.append(f'Antigravity run_command step {step_index} has unrecognized state {state!r}')

    if result.get('status') != 'SUCCESS':
        limitations.append(f'Antigravity terminal result did not succeed: {result.get("status")!r}')
    if command_denial_reported and not any(c['status'] == 'denied' for c in commands.values()):
        limitations.append('unattributed Antigravity command denial; execution cannot be correlated')
    if any(c['status'] == 'uncompleted' for c in commands.values()):
        limitations.append('uncompleted command requests are not execution evidence')
    return {'commands': list(commands.values()), 'limitations': list(dict.fromkeys(limitations))}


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


def grok_validator(command, validator):
    """Recognize only the staged checker with a single stdin redirection."""
    if not validator:
        return False
    header, newline, body = command.removesuffix('\n').partition('\n')
    lexer = shlex.shlex(header, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ''
    try:
        tokens = list(lexer)
    except ValueError:
        return False
    # The last four tokens are the checker, spec, redirection and its operand.
    if not tokens or tokens[0] != 'python3' or tokens[-4:-2] != list(validator):
        return False
    if tokens[1:-4] not in (['-I', '-B'], ['-B', '-I'], ['-IB'], ['-BI']):
        return False
    redirect, delimiter = tokens[-2:]
    if redirect == '<':
        return not newline and bool(delimiter)
    if redirect != '<<' or not delimiter or not newline:
        return False
    lines = body.split('\n')
    return lines[-1] == delimiter and delimiter not in lines[:-1]


def grok_events(events, validator=None):
    """Grok's shellToolCall events, correlated by call_id. Only a success or an integer exit
    with isBackground false completed; background and aborted commands never earn credit."""
    commands, limitations = {}, []
    cwd = None
    for event in events:
        kind = event.get('type')
        if kind == 'system' and event.get('subtype') == 'init':
            cwd = event.get('cwd')
            continue
        if kind != 'tool_call':
            if kind not in GROK_PLAIN_EVENTS:
                limitations.append(f'unsupported Grok event: {kind}')
            continue
        call, id_, phase = event.get('tool_call'), event.get('call_id'), event.get('subtype')
        if not isinstance(call, dict) or not isinstance(id_, str) or phase not in ('started', 'completed'):
            raise Failed('grok returned a malformed tool call event')
        if 'readToolCall' in call:
            continue
        if 'function' in call:
            function = call['function']
            name = function.get('name') if isinstance(function, dict) else None
            if name not in ('glob', 'grep', 'get_command_or_subagent_output'):
                limitations.append(f'unsupported Grok tool: {name}')
            continue
        shell = call.get('shellToolCall')
        if not isinstance(shell, dict):
            limitations.append('unsupported Grok tool: ' + ','.join(sorted(map(str, call))))
            continue
        args = shell.get('args')
        command = args.get('command') if isinstance(args, dict) else None
        if not isinstance(command, str):
            raise Failed('grok returned a malformed shell request')
        record = commands.setdefault(id_, {'id': id_, 'command': command, 'cwd': cwd, 'output': None,
                                           'exit_code': None, 'status': 'uncompleted', 'metadata': {}})
        if phase == 'started':
            continue
        result = shell.get('result')
        outcome = None
        if isinstance(result, dict):
            outcome = next((key for key in ('success', 'failure', 'spawnError') if isinstance(result.get(key), dict)), None)
        detail = result[outcome] if outcome else {}
        background = result.get('isBackground') if isinstance(result, dict) else None
        code = 0 if outcome == 'success' else detail.get('exitCode') if outcome == 'failure' else None
        record['metadata'] = {'outcome': outcome, 'isBackground': background,
                              'outputTruncated': detail.get('outputTruncated'),
                              'outputTotalBytes': detail.get('outputTotalBytes')}
        record['metadata'].update({k: detail[k] for k in ('aborted', 'abortReason') if k in detail})
        record['output'] = detail.get('stdout') if outcome != 'spawnError' else detail.get('error')
        if outcome == 'spawnError':
            record['status'] = 'denied'
        elif outcome in ('success', 'failure') and background is True:
            record['status'] = 'background'
        elif detail.get('aborted') is True:
            record['status'] = 'uncompleted'
            record['exit_code'] = None
        elif outcome in ('success', 'failure') and background is False and type(code) is int:
            record['exit_code'] = code
            record['status'] = 'validator' if grok_validator(command, validator) else 'completed'
        else:
            limitations.append(f'Grok shell call {id_} has no recognized completed execution')
    if any(c['status'] == 'uncompleted' for c in commands.values()):
        limitations.append('uncompleted command requests are not execution evidence')
    return {'commands': list(commands.values()), 'limitations': list(dict.fromkeys(limitations))}


def _codex_markers_paired(wrapped):
    """Can each marker take a distinct command it observed while open?"""
    owner = {}

    def assign(marker):
        # Follow occupied commands to their owners until we find a free one.
        pending = [marker]
        previous = {marker: None}
        while pending:
            current = pending.pop()
            for command in wrapped[current]:
                if command not in owner:
                    # Reassign along the path back to the new marker.
                    owner[command] = current
                    while current != marker:
                        current, command = previous[current]
                        owner[command] = current
                    return True
                other = owner[command]
                if other not in previous:
                    previous[other] = current, command
                    pending.append(other)
        return False

    return all(assign(marker) for marker in wrapped)


def _codex_marker_commands(boundaries, closed, lifecycles):
    """Merge only adjacent, isolated start/finish wrappers of one command."""
    paired = {marker: {id_ for id_, kind in observations if kind != 'item.updated'}
              for marker, observations in closed.items()}
    for index in range(len(boundaries) - 3):
        left, end, right, finish = boundaries[index:index + 4]
        if left != end or right != finish or left not in paired or right not in paired:
            continue
        if len(closed[left]) != 1:
            continue
        id_, kind = closed[left][0]
        if (kind == 'item.started' and closed[right] == [(id_, 'item.completed')]
                and lifecycles[id_] == ['item.started', 'item.completed']):
            del paired[right]
    return paired


def command_events(provider, events, validator=None, *, cwd=None, session=None):
    """Observed activity only. Missing metadata stays null; requests/denials are not
    executions. Unknown formats are visible and cannot certify an executed claim."""
    if provider == 'grok':
        return grok_events(events, validator)
    if provider == 'antigravity':
        return antigravity_events(events, cwd=cwd, session=session)
    if provider not in ('codex', 'claude'):
        raise Failed(f'no execution capture for {provider}')
    commands, limitations = {}, []
    cwd = None
    if provider == 'codex':
        # Codex 0.179.0 wraps each shell command in a bare tool_call/exec marker pair. A marker
        # earns no credit; it is accepted only when it opens, closes once and wraps a captured
        # command_execution. Work hidden inside a wrapped command is not in the stream: the
        # Seatbelt profile and the snapshot tripwire remain the integrity boundary.
        open_markers, closed_markers = {}, {}
        boundaries, lifecycles = [], {}
        for event in events:
            kind, item = event.get('type'), event.get('item', {})
            if kind in ('item.started', 'item.updated', 'item.completed'):
                if not isinstance(item, dict):
                    raise Failed('codex returned a malformed item event')
                if item.get('type') == 'command_execution':
                    id_ = item.get('id')
                    if not isinstance(id_, str) or not isinstance(item.get('command'), str):
                        raise Failed('codex returned a malformed command event')
                    lifecycle = lifecycles.setdefault(id_, [])
                    if kind in ('item.started', 'item.completed') and kind in lifecycle:
                        limitations.append(f'duplicate Codex command {kind} {id_}')
                    lifecycle.append(kind)
                    for wrapped in open_markers.values():
                        wrapped.append((id_, kind))
                    code = item.get('exit_code')
                    completed = (kind == 'item.completed' and type(code) is int
                                 and item.get('status') in ('completed', 'failed'))
                    commands[id_] = {'id': id_, 'command': item['command'], 'cwd': item.get('cwd'),
                                     'output': item.get('aggregated_output'), 'exit_code': code,
                                     'status': 'completed' if completed else 'uncompleted',
                                     'metadata': {'event': kind, 'status': item.get('status')}}
                    if kind == 'item.completed' and not completed:
                        limitations.append(f'unrecognized command completion {id_}')
                elif (kind in ('item.started', 'item.completed') and set(event) == {'type', 'item'}
                      and item.get('type') == 'tool_call' and item.get('tool') == 'exec'
                      and set(item) == {'id', 'type', 'tool'}
                      and isinstance(item['id'], str) and item['id'].strip()):
                    marker = item['id']
                    if kind == 'item.started':
                        if marker in open_markers or marker in closed_markers:
                            limitations.append(f'duplicate Codex exec marker start {marker}')
                        else:
                            boundaries.append(marker if not open_markers else None)
                            open_markers[marker] = []
                    elif marker not in open_markers:
                        limitations.append(f'unmatched Codex exec marker completion {marker}')
                    else:
                        boundaries.append(marker if len(open_markers) == 1 else None)
                        closed_markers[marker] = open_markers.pop(marker)
                        if not any(k != 'item.updated' for _, k in closed_markers[marker]):
                            limitations.append(f'Codex exec marker {marker} without command execution')
                elif item.get('type') not in ('agent_message', 'reasoning', 'todo_list'):
                    limitations.append(f'unsupported Codex item: {item.get("type")}')
            elif kind not in ('thread.started', 'turn.started', 'turn.completed'):
                limitations.append(f'unsupported Codex event: {kind}')
        limitations.extend(f'uncompleted Codex exec marker {marker}' for marker in open_markers)
        closed_markers = _codex_marker_commands(boundaries, closed_markers, lifecycles)
        if len(closed_markers) > len(commands):
            limitations.append('more Codex exec markers than command executions')
        elif all(closed_markers.values()) and not _codex_markers_paired(closed_markers):
            limitations.append('Codex exec markers cannot be paired with distinct command executions')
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
            if isinstance(request, dict) and request.get('kind') in ('unittest', 'js_test'):
                target = f'{request["kind"]} {request["path"]} {request["target"]}'.rstrip() + '\n  '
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
