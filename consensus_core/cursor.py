"""The legacy Cursor CLI (cursor-agent) as a consensus provider: counterpart in every mode, and driver.

Its native review is Cursor's own /review-bugbot and /review-security, run together. Answers are
prompted and validated, as for Grok, whose staging and answer helpers this module reuses. Cursor
is started in an empty directory with a private home, because a checkout's and the user's hooks
otherwise run in headless turns. It keys chats by config directory and working directory and
reports success for a session it does not know, so both stay fixed for the run and every resume
is checked against the stored chat. See docs/cursor.md, which also says how to remove this again.
"""
from pathlib import Path
import json
import os
import re
import shlex
import shutil
import stat
import uuid

from . import discovery, grok, harness_config, platform_policy
from .capture import command_events, lenient_events
from .config import (
    CURSOR_AUTO_ROUTER, CURSOR_DENIED_HOME, CURSOR_DENY, CURSOR_EVENTS, CURSOR_FLAGS, CURSOR_HOME_EXCLUDED, CURSOR_REVIEW,
    CURSOR_REVIEW_TOOLS, CURSOR_SCOPES, CURSOR_TOOLS, CURSOR_VERIFY_DENY, CURSOR_VERIFY_NOTE,
    CURSOR_VERIFY_TOOLS, GROK_ANSWER, GROK_NO_RECURSION, GROK_SELF_CHECK, LOCAL_OBJECTS, MODEL_ENV, NO_FILTERS,
    QUIET_GIT, SUBMODULE_DIFF, model_flags,
)
from .errors import Aborted, Exited, Failed
from .integrity import git, write_context
from .process import bounded_result
from .rendering import denied_note
from .storage import atomic

REVIEWERS = {'bugbot': 'Bugbot', 'security-review': 'Security Review'}
COMMANDS = ('review-bugbot', 'review-security')
ROUTED = re.compile(r'\A\s*> Auto routed to [^\n]*(?:\n+|\Z)')
REFUSED = re.compile(r'\A(?:Bugbot|Security review) could(?: not|n[\'’]t) ', re.IGNORECASE)
EMPTY_DIFF = re.compile(r'\A(?:Bugbot|Security review) could not start because the diff in .+ is empty\.?\Z',
                        re.IGNORECASE)
# The guard as the script that an interpreter runs, not as an argument of something else.
GUARD = re.compile(r'exec[ \t]+"?[^\s"]+"?(?:[ \t]+-[A-Za-z]+)*[ \t]+"?[^\s"]*seccomp-exec\.py"?(?:[ \t]|\Z)')
CALL_FIELDS = frozenset({'startedAtMs', 'completedAtMs', 'toolCallId', 'hookAdditionalContexts'})
READS = frozenset({'readToolCall', 'grepToolCall', 'globToolCall'})
MODEL_FIELDS = {'modelId': str, 'displayModelId': str, 'displayName': str, 'displayNameShort': str, 'aliases': list,
                'maxMode': bool}
CONFIG_LIMIT = 1 << 20
SCOPE_LABELS = ('Full Repository Path:', 'Diff:', 'Base Branch:')


def headless(counterpart, driver, mode, discover):
    """Whether a run starts cursor-agent itself: as counterpart, or for a driving Cursor's own review."""
    return counterpart == 'cursor' or (driver == 'cursor' and (mode == 'review' or bool(discover)))


def check_platform():
    if platform_policy.is_darwin():
        raise Failed('consensus does not start the Cursor CLI on macOS yet: its live gates have only run on Termux. '
                     'Driving with Cursor in plan, investigate and respond without --discover works there')


def check_location(repo, state_root):
    """Run folders hold Cursor's working directory: a Git checkout around them would bring its own hooks."""
    grok.check_checkout(repo, state_root, 'Cursor')
    root = platform_policy.canonical_path(state_root)
    for directory in (root, *root.parents):
        if (directory / '.git').exists():
            raise Failed(f'the consensus state root is inside the Git checkout {directory}, whose Cursor hooks would '
                         'run; set XDG_STATE_HOME to a directory outside any checkout')


def guarded(text):
    """Whether a wrapper script ends by exec'ing the guard and starts Cursor no other way.
    A check against mistakes, not a shell parser."""
    lines = text.replace('\\\n', ' ').splitlines()
    commands = [line for line in lines if line.strip() and not line.lstrip().startswith('#')]
    return (text.startswith('#!') and bool(commands) and bool(GUARD.match(commands[-1]))
            and not any(re.search(r'(?<![\w-])exec(?![\w-])|index\.js', line) for line in commands[:-1]))


def executable(env):
    """cursor-agent on PATH. On Android only the guarded wrapper: Cursor's own launcher is a script too,
    and without the seccomp guard its Landlock sandbox can reboot this vendor kernel."""
    path = shutil.which('cursor-agent', path=env.get('PATH'))
    if not path:
        raise Failed('cursor-agent is not on PATH')
    path = str(Path(path).absolute())
    if platform_policy.is_android():
        try:
            with open(path, 'rb') as file:
                text = file.read()
        except OSError as error:
            raise Failed(f'cannot inspect {path}: {error.strerror or error}') from None
        if not guarded(text.decode(errors='replace')):
            raise Failed(f'{path} is not the guarded cursor-agent wrapper (see docs/cursor.md); on Android consensus '
                         'never starts an unguarded Cursor')
    return path


def private_directory(path, mode=0o700):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise Failed(f'{path} is not a directory; start a new run')
    path.chmod(mode)
    return path


def user_config():
    """The user's own cli-config.json, in Cursor's order of directories."""
    own, xdg = (os.environ.get(name, '') for name in ('CURSOR_CONFIG_DIR', 'XDG_CONFIG_HOME'))
    directory = Path(own) if own.strip() else Path(xdg) / 'cursor' if xdg.strip() else Path.home() / '.cursor'
    return directory / 'cli-config.json'


def model_settings(data, wrong):
    """The model keys of a decoded cli-config.json or saved copy of one; {} without a model. Only these keys, and
    only with the types of Cursor's schema: a config it cannot validate is replaced by defaults without our deny
    rules. wrong turns a reason, which never quotes a value, into the error to raise."""
    def typed(value, kind, key):
        if type(value) is not kind or (key.endswith('modelId') and not value):
            raise wrong(f'{key} is not as expected')
        return value

    def parameters(value, key):
        return [{name: typed(typed(item, dict, key).get(name), str, key) for name in ('id', 'value')}
                for item in typed(value, list, key)]

    typed(data, dict, 'the content')
    found, options = {}, {}
    if 'selectedModel' in data:
        chosen = typed(data['selectedModel'], dict, 'selectedModel')
        found['selectedModel'] = {'modelId': typed(chosen.get('modelId'), str, 'selectedModel.modelId'),
                                  'parameters': parameters(chosen.get('parameters'), 'selectedModel.parameters')}
    if 'model' in data:
        model = typed(data['model'], dict, 'model')
        typed(model.get('modelId'), str, 'model.modelId')
        found['model'] = {name: typed(model[name], kind, f'model.{name}') for name, kind in MODEL_FIELDS.items()
                          if name in model}
        for alias in found['model'].get('aliases', ()):
            typed(alias, str, 'model.aliases')
    if 'modelParameters' in data:
        saved = typed(data['modelParameters'], dict, 'modelParameters')
        options['modelParameters'] = {name: parameters(saved[name], 'modelParameters') for name in
                                      dict.fromkeys(entry['modelId'] for entry in found.values()) if name in saved}
    for name in ('hasChangedDefaultModel', 'maxMode'):
        if name in data:
            options[name] = typed(data[name], bool, name)
    return {**found, **options} if found else {}


def read_selection(path):
    """The model keys of a cli-config.json; {} without the file or a model."""
    def wrong(why):
        return Failed(f'cannot take the selected Cursor model from {path}: {why}. Repair the file, or set '
                      f'{MODEL_ENV["cursor"]} to name a model')

    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise wrong('it is not a regular file')
        with open(path, 'rb') as file:
            raw = file.read(CONFIG_LIMIT + 1)
    except FileNotFoundError:
        if path.is_symlink():
            raise wrong('it is a broken link') from None
        return {}
    except OSError as error:
        raise wrong(error.strerror or type(error).__name__) from None
    if len(raw) > CONFIG_LIMIT:
        raise wrong('it is larger than 1 MiB')
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise wrong('it is not valid JSON') from None
    return model_settings(data, wrong)


def choice(selection):
    """The model ID and parameters the user chose, or None when Cursor's default applies."""
    if 'selectedModel' in selection:
        return selection['selectedModel']
    if 'model' in selection and selection.get('hasChangedDefaultModel'):
        return {'modelId': selection['model']['modelId'], 'parameters': []}
    return None


def max_modes(selection):
    """Both places where Cursor keeps max mode; None where it is absent."""
    return selection.get('maxMode'), selection.get('model', {}).get('maxMode')


def max_mode_changed(before, after):
    """Whether Cursor changed max mode. Adding or dropping a false field changes nothing."""
    old, new = max_modes(before), max_modes(after)
    return any(None not in pair and pair[0] != pair[1] for pair in zip(old, new)) or any(old) != any(new)


def was_replaced(before, after):
    """Whether Cursor ran something else than the choice, which it does silently for a model it no longer offers."""
    chosen = choice(before)
    if chosen is None:
        return False
    if max_mode_changed(before, after):
        return True
    old, new = (selection.get('model', {}).get('modelId') for selection in (before, after))
    if 'selectedModel' not in before:  # Its fallback resets the flag; moving the choice to selectedModel does not.
        return not after.get('hasChangedDefaultModel') and new != old
    used = after.get('selectedModel') or {'modelId': new}
    kept = {item['id']: item['value'] for item in used.get('parameters', ())}
    # Without an earlier ID to compare, a variant such as some-model-high is Cursor's name for the choice.
    variant = old is None and new is not None and new.startswith(chosen['modelId'] + '-')
    return (used['modelId'] != chosen['modelId'] or not (variant or new in (None, old, chosen['modelId']))
            or any(kept.get(item['id']) != item['value'] for item in chosen['parameters']))


class Layout:
    """RUN/cursor/<side>/{cwd,config,home}: Cursor's working directory, configuration and home."""

    def __init__(self, run, side):
        root = private_directory(run / 'cursor') / side
        private_directory(root)
        self.cwd = private_directory(root / 'cwd', 0o500)
        self.config = private_directory(root / 'config')
        self.home = private_directory(root / 'home')
        self.settings = self.config / 'cli-config.json'
        self.check_empty()

    def check_empty(self):
        if self.cwd.is_symlink() or any(self.cwd.iterdir()):
            raise Failed(f'{self.cwd} must stay an empty directory; turn refused')

    def rejected(self):
        """Whether Cursor could not load a config of ours: it then renames it and runs on its own defaults."""
        return os.path.lexists(self.config / 'cli-config.json.bad')

    def configure(self, state_root, verified, selection=None):
        """The model selection, the phase's permissions, and the opt-out that keeps this CLI from switching to
        Grok Build."""
        if self.rejected():
            raise Failed(f'Cursor rejected its configuration in {self.config} earlier; start a new run')
        roots, homes = grok.denied_roots(state_root, 'Cursor')
        deny = [f'Read({root}/**)' for root in roots]
        deny += [f'Read({home}/{relative})' for home in homes for relative in CURSOR_DENIED_HOME]
        deny += [*CURSOR_DENY, *(CURSOR_VERIFY_DENY if verified else ('Shell(*)',))]
        content = json.dumps({
            **(selection or {}), 'version': 1, 'channel': 'static',
            'permissions': {'allow': ['Shell(*)'] if verified else [], 'deny': deny}}, indent=1).encode()
        if len(content) > CONFIG_LIMIT:  # read_selection would refuse it after the paid turn.
            raise Failed('the configuration that consensus generates for Cursor from the selected model\'s settings '
                         f'would be larger than 1 MiB. Set {MODEL_ENV["cursor"]} to name a model')
        atomic(self.settings, content)
        opt_out = self.config / 'grok-switch-opt-out.json'
        if not opt_out.exists():
            atomic(opt_out, json.dumps({'schema': 1, 'optedOutAt': '2026-01-01T00:00:00.000Z'}))

    def link_home(self):
        """The real home without the harness folders, so that no user hook, rule, skill or MCP server loads."""
        self.unlink_home()
        for entry in sorted(Path.home().iterdir()):
            target = self.home / entry.name
            if entry.name not in CURSOR_HOME_EXCLUDED and not os.path.lexists(target):
                target.symlink_to(entry)

    def unlink_home(self):
        """Leave no link behind: tools that size or copy an archived run would follow it."""
        for entry in list(self.home.iterdir()):
            if entry.is_symlink():
                entry.unlink()

    def chats(self, session):
        """The chat keys that hold a stored session."""
        found = []
        for store in (self.config / 'chats').glob(f'*/{session}/store.db'):
            status = store.lstat()
            if stat.S_ISREG(status.st_mode) and status.st_size:
                found.append(store.parent.parent.name)
        return sorted(found)


def check_resumable(record, layout, session):
    """Cursor starts an empty chat, and reports success, for a session it cannot find."""
    record = record if isinstance(record, dict) else {}
    if record.get('cwd') != str(layout.cwd) or layout.chats(session) != [record.get('chat')]:
        raise Failed(f'Cursor session {session} is not stored for this run directory, so resuming it would lose the '
                     'discussion; start a new run')


def check_commands(repo):
    """A checkout's own skill or command of the same name replaces Cursor's review command."""
    for folder in ('.cursor', '.claude', '.codex', '.grok', '.agents'):
        for kind in ('skills', 'skills-cursor', 'commands'):
            directory = Path(repo) / folder / kind
            if not directory.is_dir():
                continue
            for entry in directory.iterdir():
                text = ''
                manifest = entry / 'SKILL.md' if entry.is_dir() else entry
                try:
                    text = manifest.read_text(errors='replace')[:4096] if manifest.is_file() else ''
                except OSError:
                    pass
                named = re.search(r'^name:[ \t]*["\']?([\w-]+)', text, re.M)
                if entry.name.split('.')[0] in COMMANDS or (named and named[1] in COMMANDS):
                    raise Failed(f'{entry} replaces a Cursor review command, so Bugbot or Security Review would not '
                                 'run; use another harness for this review')


def review_prompt(repo, base_sha):
    """Plain words only: with "Full Repository Path:" lines /review-bugbot takes itself for the reviewer."""
    return CURSOR_REVIEW.format(scope=CURSOR_SCOPES['base' if base_sha else 'worktree'].format(repo=repo, base=base_sha))


def tool_call(event):
    """(kind, body) of a tool_call event."""
    call = event.get('tool_call')
    kinds = [key for key in call if key not in CALL_FIELDS] if isinstance(call, dict) else []
    if len(kinds) != 1 or not isinstance(call[kinds[0]], dict):
        raise Failed(f'cursor returned an unrecognized tool call {sorted(kinds)}; turn refused')
    return kinds[0], call[kinds[0]]


def audit(events, verified):
    """Fail on any tool call outside the turn's profile."""
    for event in events:
        if event.get('type') == 'tool_call':
            kind, _ = tool_call(event)
            if kind not in READS and not (verified and kind == 'shellToolCall'):
                raise Failed(f'cursor called {kind}, outside this turn\'s tool profile; turn refused')


def unrouted(text):
    """The text without the line an auto router puts first, and whether it had one."""
    stripped = ROUTED.sub('', text, count=1)
    return stripped, stripped != text


def reported_model(events):
    """The model name in Cursor's init event, or None."""
    init = next((e for e in events if e.get('type') == 'system' and e.get('subtype') == 'init'), {})
    model = init.get('model')
    return model if isinstance(model, str) and model else None


def model_refusal(events, why):
    """A native review that the main agent's model did not start as asked: another model can, in the same run."""
    model = reported_model(events)
    return Failed(f'{why}; review refused. This depends on the model that starts the reviewers'
                  f'{f", here {model}" if model else ""}. Select another model in Cursor, or set '
                  f'{MODEL_ENV["cursor"]} for this one command, and run the same findings command again')


def native_report(events, repo, base_sha, empty_scope):
    """Both reviewers' full reports, once the stream proves that each ran exactly once on this scope."""
    expected = [f'Full Repository Path: {repo}',
                *(('Diff: branch changes', f'Base Branch: {base_sha}') if base_sha else ('Diff: uncommitted changes',))]
    started, reports, routed = {}, {}, False
    for event in events:
        if event.get('type') != 'tool_call':
            continue
        kind, body = tool_call(event)
        if event.get('subtype') not in ('started', 'completed') \
                or not isinstance(event.get('call_id'), str) or not event['call_id']:
            raise Failed(f'cursor returned a malformed {kind} event; review refused')
        if kind in READS or kind == 'getMcpToolsToolCall':
            continue  # The main agent may read, and look up tools: neither reaches the reviewers or their reports.
        args = body.get('args') if isinstance(body.get('args'), dict) else {}
        if kind != 'taskToolCall':
            raise Failed(f'cursor called {kind} instead of leaving the review to Bugbot and Security Review; '
                         'review refused')
        type_ = args.get('subagentType')
        custom = type_.get('custom') if isinstance(type_, dict) else None
        name = custom.get('name') if isinstance(custom, dict) else None
        if name not in REVIEWERS:
            raise Failed(f'cursor started an unexpected subagent {json.dumps(type_)[:80]}; review refused')
        label, prompt = REVIEWERS[name], args.get('prompt')
        lines = [line.strip() for line in prompt.splitlines() if line.strip()] if isinstance(prompt, str) else []
        if lines != expected:
            if [line for line in lines if line.startswith(SCOPE_LABELS)] == expected:
                added = ' '.join(line for line in lines if line not in expected)
                raise model_refusal(events, f'{label} was given instructions beside its scope: {added[:300]}')
            raise Failed(f'{label} was started on another scope than this run\'s; review refused: {lines[:4]}')
        if event.get('subtype') == 'started':
            if name in started or event['call_id'] in started.values():
                raise Failed(f'{label} was started more than once; review refused')
            started[name] = event['call_id']
            continue
        if name not in started or started[name] != event['call_id'] or name in reports:
            raise Failed(f'{label} has an unmatched result; review refused')
        result = body.get('result')
        success = result.get('success') if isinstance(result, dict) else None
        if not isinstance(success, dict) or success.get('isBackground') is not False:
            raise Failed(f'{label} did not finish in the foreground: {json.dumps(result)[:300]}')
        steps = success.get('conversationSteps')
        messages = [step['assistantMessage'].get('text') for step in steps if isinstance(step, dict)
                    and isinstance(step.get('assistantMessage'), dict)] if isinstance(steps, list) else []
        parts = [unrouted(text) for text in messages if isinstance(text, str)]
        routed = routed or any(flag for _, flag in parts)
        report = '\n\n'.join(text.strip() for text, _ in parts if text.strip())
        if not report:
            raise Failed(f'{label} returned an empty report; review refused')
        for text, _ in parts:  # A refusal can follow a message of opening narration.
            if REFUSED.match(text.strip()) and not (empty_scope and EMPTY_DIFF.match(text.strip())):
                raise Failed(f'{label} did not review the changes: {text.strip()[:300]}')
        reports[name] = report
    if missing := [label for name, label in REVIEWERS.items() if name not in reports]:
        raise model_refusal(events, f'{" and ".join(missing)} did not run')
    return '\n\n'.join(f'# {label}\n\n{reports[name]}' for name, label in REVIEWERS.items()) + '\n', routed


def scope_is_empty(state, scope):
    """Whether local Git agrees that there is nothing to review."""
    return not state['dirty'] and (not scope or not git(
        state['repo'], 'diff', '--name-only', '--no-renames', *SUBMODULE_DIFF, *NO_FILTERS, scope, '--',
        extra_env=LOCAL_OBJECTS).strip())


def saved_settings(state, side):
    """The model keys for the side's turns without CONSENSUS_CURSOR_MODEL, or None before its first such turn."""
    def wrong(why):
        return Failed(f'cannot use the Cursor model settings saved for the {side} side of this run: {why}. Set '
                      f'{MODEL_ENV["cursor"]} to name a model for this turn, or start a new run')

    records = state.get('cursor_models')
    records = [record for record in (records if isinstance(records, list) else ())
               if isinstance(record, dict) and record.get('side') == side]
    for record in records:
        if 'settings' in record:
            return model_settings(record['settings'], wrong)
    # Before consensus read the selection, turns ran on the account's default and recorded neither key.
    if any('explicit' in record and record['explicit'] is None and 'selection' not in record for record in records):
        return {}
    return None


def model_record(events, routed, selection=None, replaced=False, settings=None):
    """{model, explicit, auto_router, selection}: a router reports only its own name, or prefixes its answers.
    replaced is there only when Cursor did not run the selection, and settings, the model keys that the turn
    started with, only without CONSENSUS_CURSOR_MODEL."""
    model = reported_model(events) or 'unknown'
    explicit = os.environ.get(MODEL_ENV['cursor']) or None
    auto = routed or any(name and CURSOR_AUTO_ROUTER.fullmatch(name) for name in (explicit, model))
    return {'model': model, 'explicit': explicit, 'auto_router': bool(auto), 'selection': selection,
            **({'replaced': True} if replaced else {}), **({} if settings is None else {'settings': settings})}


def denials(events):
    """What Cursor's permissions refused, for the turn's notes."""
    denied = []
    for event in events:
        if event.get('type') != 'tool_call' or event.get('subtype') != 'completed':
            continue
        kind, body = tool_call(event)
        result = body.get('result') if isinstance(body.get('result'), dict) else {}
        args = body.get('args') if isinstance(body.get('args'), dict) else {}
        error = result.get('error')
        if kind == 'shellToolCall' and any(key in result for key in ('permissionDenied', 'rejected', 'spawnError')):
            denied.append(str(args.get('command', '?')))
        elif isinstance(error, dict) and 'permission denied' in json.dumps(error).lower():
            denied.append(f'{kind.removesuffix("ToolCall")} {args.get("path") or args.get("targetDirectory") or "?"}')
    return denied


def launch(argv, prompt, layout, env, raw, session):
    """The stream of one cursor-agent process; the home links exist only while it runs."""
    try:
        layout.link_home()
        return bounded_result(argv, prompt, str(layout.cwd), env, raw=raw)
    except Exited as failure:
        detail = grok.error_message(lenient_events(failure.stdout or '')) or failure.stderr.strip()[-600:]
        hint = ('. Cursor cannot resume here because its bundle uses /tmp: see "Resume on Termux" in docs/cursor.md'
                if session and re.search(r'cursor-agent-persist|\'/tmp', failure.stderr or '') else '')
        raise Exited(f'cursor-agent exited {failure.code}: {detail or "nothing on stderr"}{hint}',
                     failure.code, failure.stdout, failure.stderr) from None
    finally:
        layout.unlink_home()


def cursor_turn(run, state, session, prompt, schema, scope, capture=None, *, side='counterpart', sources=(),
                facts=None):
    check_platform()
    caller_run = Path(run).resolve()
    run = platform_policy.canonical_path(caller_run)
    repo, state_root = Path(state['repo']), caller_run.parent
    check_location(repo.resolve(), state_root)
    verified, native = capture is not None, prompt is None
    if native and (session or verified):
        raise Failed('cursor runs its own review only as the first turn of a review thread')
    layout = Layout(run, side)
    chats = state.setdefault('cursor_chats', {})
    if session:
        check_resumable(chats.get(side), layout, session)
    env = harness_config.base_env(
        **QUIET_GIT, CONSENSUS_COUNTERPART=str(state_root), HOME=str(layout.home), CURSOR_CONFIG_DIR=str(layout.config),
        **({'PYTHONDONTWRITEBYTECODE': '1'} if verified else {}))
    path = executable(env)
    named = model_flags('cursor')
    # The first completed turn fixes the side's model: the engine records only accepted answers.
    selection = {} if named else saved_settings(state, side)
    if selection is None:
        selection = read_selection(user_config())
    layout.configure(state_root, verified, selection)
    base_sha = scope.split('...')[0] if native and scope else None
    tools = CURSOR_REVIEW_TOOLS if native else CURSOR_VERIFY_TOOLS if verified else CURSOR_TOOLS
    new_session = None if session else str(uuid.uuid4())
    argv = [path, *CURSOR_FLAGS, *(['--force'] if verified else []), '--add-dir', str(repo), *named,
            '--allowed-tools', tools, *(['--resume', session] if session else ['--new-session-id', new_session])]
    staging = grok.Staging(repo, state_root, 'Cursor')
    try:
        if native:
            check_commands(repo)
            text = review_prompt(repo, base_sha)
        else:
            text = turn_prompt(run, state, prompt, schema, scope, staging, side=side, sources=sources, facts=facts,
                               verified=verified, caller_run=caller_run)
        staging.seal()
        rejection = (f'Cursor rejected its configuration in {layout.config} and ran without the permissions of '
                     'this run')
        try:
            out, err = launch(argv, text, layout, env, capture['raw'] if verified else None, session)
        except BaseException as error:  # Also a timeout or cancellation: the run must not continue.
            if not layout.rejected():
                raise
            raise Aborted(f'{rejection}. Also: {str(error) or type(error).__name__}') from error
        if layout.rejected():
            raise Aborted(rejection)
        expected = session or new_session
        events = grok.accepted(out, err, expected, 'cursor', CURSOR_EVENTS)
        if native:
            answer, routed = native_report(events, str(repo), base_sha, scope_is_empty(state, scope))
        else:
            audit(events, verified)
            answer, routed = unrouted(grok.final_message(events, 'cursor'))
        staging.check()
        layout.check_empty()
        if verified:
            validator = (str(grok.CHECKER), str(staging.root / 'answer-spec.json')) if schema else None
            capture.update(command_events('cursor', events, validator=validator))
        keys = layout.chats(expected)
        if len(keys) != 1 or (session and keys != [chats[side]['chat']]):
            raise Failed('Cursor did not store this session where the next turn would look for it')
        after = read_selection(layout.settings) if selection else {}
        chats[side] = {'cwd': str(layout.cwd), 'chat': keys[0]}
        chosen = choice(selection)
        if chosen and max_mode_changed(selection, after):  # Otherwise the warning could name no difference.
            chosen = {**chosen, 'maxMode': any(max_modes(selection))}
        state['turn_model'] = model_record(events, routed, chosen, was_replaced(selection, after),
                                           None if named else selection)
    finally:
        staging.cleanup()
    return expected, grok.answer_json(answer) if schema else answer, denied_note([] if native else denials(events))


def turn_prompt(run, state, prompt, schema, scope, staging, *, side, sources, facts, verified, caller_run):
    """A prompted turn's message, naming staged copies instead of files under the denied state root."""
    shell = ('You have a shell for this verification discussion.' if verified
             else 'You have no shell: read with your Read and Grep tools.')
    preamble = write_context(state['repo'], run / 'context', scope, shell, delta=discovery.delta_range(run, state))
    grok.stage_run_files(staging, run, state, False, schema, verified, sources)
    staging.alias(run, caller_run)
    text = (GROK_NO_RECURSION + f'The repository to investigate is {state["repo"]}. Your working directory is empty on '
            f'purpose: use absolute paths. Run files are read-only copies under {staging.root}.\n')
    if verified:
        text += CURSOR_VERIFY_NOTE.format(repo=shlex.quote(state['repo']))
    text += preamble + prompt
    if schema:
        text += GROK_ANSWER.format(schema=json.dumps(schema))
        if verified:
            spec = staging.write('answer-spec.json',
                                 json.dumps(grok.answer_spec(state, schema, facts, 'cursor')).encode())
            text += GROK_SELF_CHECK.format(command=shlex.join(['python3', '-I', '-B', str(grok.CHECKER), str(spec)]))
        state.setdefault('cursor_answer_sha', {})[side] = grok.ANSWER_SHA
    return staging.map(text)
