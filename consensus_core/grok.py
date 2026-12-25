"""Grok Build as a consensus provider: counterpart in every mode, and driver.

On the Cursor login Grok refuses --json-schema, its permission modes do not limit the
shell, and its native review (Bugbot) guesses its base. So answers are prompted and
validated, read-only turns get no shell at all, and the blind review is always the
consensus-owned prompted review. Run files are read from a per-turn staging copy: every
turn denies reads of the consensus state root, Grok's credentials and harness transcripts.
"""
from pathlib import Path
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import uuid

import check_env

from . import discovery, harness_config, platform_policy
from .capture import command_events, lenient_events, stream_events
from .config import (
    GROK_ANSWER, GROK_ANSWER_VERSION, GROK_AUTO_ROUTER, GROK_DENIED_HOME, GROK_DENY, GROK_DISALLOWED_TOOLS,
    GROK_EVENTS, GROK_FLAGS, GROK_ISOLATION, GROK_NO_RECURSION, GROK_READ_TOOLS, GROK_REVIEW, GROK_REVIEW_SCOPES,
    GROK_RULE_SYNTAX, GROK_SELF_CHECK, GROK_TOOLS, GROK_VERIFY_TOOLS, INVENTORY, MODEL_ENV, QUIET_GIT, TIMEOUT,
    model_flags,
)
from .discovery import ran_discovery
from .errors import Exited, Failed
from .integrity import review_context, write_context
from .process import bounded_result, grouped
from .rendering import denied_note, review_coverage_note
from .storage import sha256_text

# Identifies the consensus-owned review and answer instructions, independently of run paths.
REVIEW_PROMPT_SHA = sha256_text(json.dumps([GROK_REVIEW, GROK_REVIEW_SCOPES], sort_keys=True))
ANSWER_SHA = sha256_text(json.dumps([GROK_ANSWER_VERSION, GROK_ANSWER, GROK_SELF_CHECK]))
CHECKER = Path(__file__).resolve().parent / 'grok_check.py'

READ_FUNCTIONS = frozenset({'glob', 'grep'})
VERIFY_FUNCTIONS = READ_FUNCTIONS | {'get_command_or_subagent_output'}
EVENTS = GROK_EVENTS
VOIDED = re.compile(r'\bnames? no tool\b', re.IGNORECASE)
FENCE = re.compile(r'```(?:json)?[ \t]*\n(.*?)\n?```', re.DOTALL)


def android():
    return platform_policy.is_android()


def executable(env):
    """grok on PATH: on Android, the guarded text wrapper, never the ELF agent-host, whose
    Landlock sandbox has rebooted this vendor kernel."""
    path = shutil.which('grok', path=env.get('PATH'))
    if not path:
        raise Failed('grok is not on PATH')
    # Inspection and launch change cwd to the checkout. Keep the wrapper selected here.
    try:
        path = str(Path(path).absolute())
    except OSError as error:
        raise Failed(f'cannot make the Grok launcher path absolute: {error}') from None
    if android():
        try:
            with open(path, 'rb') as file:
                magic = file.read(4)
        except OSError as error:
            raise Failed(f'cannot inspect {path}: {error.strerror or error}') from None
        if magic == b'\x7fELF':
            raise Failed(f'{path} is an ELF binary: on Android run Grok through its guarded wrapper '
                         '(see docs/grok.md); consensus never starts an unguarded Grok')
    return path


def check_hooks(path, repo, env):
    """Inspect in the launch context. Hook commands and diagnostics may contain private data."""
    try:
        code, out, _ = grouped([path, 'inspect', '--json'], cwd=repo, env=env, timeout=min(20, TIMEOUT))
        inventory = json.loads(out) if code == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError, RecursionError):
        inventory = None
    hooks = inventory.get('hooks') if isinstance(inventory, dict) else None
    if not isinstance(hooks, list) or inventory.get('errors') or inventory.get('loadErrors'):
        raise Failed('cannot verify Grok hooks; check grok inspect --json in this repository')
    for row in hooks:
        source = row.get('source') if isinstance(row, dict) else None
        if not (isinstance(row, dict) and row.get('disabled') is True
                and all(isinstance(row.get(k), str) and row[k].strip() for k in ('event', 'hookType', 'target'))
                and isinstance(source, dict) and isinstance(source.get('type'), str) and source['type'].strip()
                and not row.get('error') and not row.get('loadError')
                and row.get('compatibilityStatus', 'disabled') == 'disabled'):
            raise Failed('active or ambiguous Grok hooks; disable them and check grok inspect --json')


def grok_env(state_root, verified=False, *, scratch=None):
    """A child environment for Grok; the parent's is never changed. CONSENSUS_COUNTERPART
    makes a consult.py started inside the turn refuse to mutate this state root."""
    sandbox = platform_policy.grok_sandbox_profile()
    extra = {**GROK_ISOLATION, 'GROK_SANDBOX': sandbox, 'CONSENSUS_COUNTERPART': str(state_root)}
    if verified:
        extra['PYTHONDONTWRITEBYTECODE'] = '1'
        if sandbox != 'off' and scratch is not None:
            extra['TMPDIR'] = str(platform_policy.canonical_path(scratch))
    return harness_config.base_env(**QUIET_GIT, **extra)


def check_checkout(repo, state_root, name='Grok'):
    """The resolved checkout must remain readable under the state-root denial."""
    try:
        repo_path = platform_policy.canonical_path(repo)
        state_path = platform_policy.canonical_path(state_root)
        repo_in_state = platform_policy.path_within(repo_path, state_path, conservative=True)
        state_in_repo = platform_policy.path_within(state_path, repo_path, conservative=True)
    except (OSError, RuntimeError) as error:
        raise Failed(f'cannot verify {name} checkout placement: {error}') from None
    if repo_in_state:
        raise Failed(f'{name} read denials cover the checkout inside the consensus state root; '
                     'set XDG_STATE_HOME so the state root and checkout are disjoint')
    if state_in_repo:
        raise Failed('run artifacts must live outside the repository; set XDG_STATE_HOME accordingly')


def denied_roots(state_root, name='Grok'):
    """Every spelling of the state root and the home directory that a read denial must name. Rule text
    is matched without resolving symlinks: a rule written through one never denies the resolved path."""
    home_paths = list(dict.fromkeys(str(path) for path in (
        Path.home().resolve(), platform_policy.canonical_path(Path.home()))))
    roots = list(dict.fromkeys(str(path) for path in (
        state_root, Path(state_root).resolve(), platform_policy.canonical_path(state_root))))
    for text in (*roots, *home_paths):
        if set(text) & GROK_RULE_SYNTAX:
            raise Failed(f'{text} contains {name} permission-rule syntax ({"".join(sorted(GROK_RULE_SYNTAX))}); '
                         'move it (set XDG_STATE_HOME for the state root) so that its read denial is exact')
    return roots, home_paths


def deny_rules(state_root):
    """--deny flags for every turn: deny beats allow and has no exceptions."""
    roots, home_paths = denied_roots(state_root)
    rules = [f'{tool}({root}/**)' for root in roots for tool in GROK_READ_TOOLS]
    rules += [f'{tool}({home}/{relative})' for home in home_paths
              for relative in GROK_DENIED_HOME for tool in GROK_READ_TOOLS]
    return [arg for rule in (*rules, *GROK_DENY) for arg in ('--deny', rule)]


def grok_argv(path, prompt_file, session, new_session, verified, state_root):
    tools = GROK_VERIFY_TOOLS if verified else GROK_TOOLS
    sandbox = platform_policy.grok_sandbox_profile()
    sandbox_flags = ['--sandbox', sandbox] if sandbox != 'off' else []
    argv = [path, '--prompt-file', str(prompt_file), *GROK_FLAGS, *sandbox_flags, *model_flags('grok'),
            '--tools', tools, '--disallowed-tools', GROK_DISALLOWED_TOOLS, *deny_rules(state_root)]
    argv += ['--always-approve'] if verified else []
    return argv + (['-r', session] if session else ['-s', new_session])


def review_prompt(scope):
    return GROK_REVIEW.format(scope=GROK_REVIEW_SCOPES['base' if scope else 'worktree'],
                              range_note=f'\nThe committed range is `git diff {scope}`.' if scope else '')


def model_record(events):
    """{model, explicit, auto_router} from the init event: init.model is what Grok ran on,
    or the router's name. Consensus never reads Grok's configuration."""
    init = next((e for e in events if e.get('type') == 'system' and e.get('subtype') == 'init'), {})
    model = init.get('model')
    model = model if isinstance(model, str) and model else 'unknown'
    explicit = os.environ.get(MODEL_ENV['grok']) or None
    auto = any(isinstance(name, str) and GROK_AUTO_ROUTER.fullmatch(name) for name in (explicit, model))
    return {'model': model, 'explicit': explicit, 'auto_router': bool(auto)}


def error_message(events):
    errors = [e.get('message') for e in events if e.get('type') == 'error']
    return '; '.join(str(m) for m in errors if m)[:600]


def audit(events, verified):
    """Fail on any tool call outside the turn's profile: a voided allowlist, an edit or an MCP
    call must never reach an accepted answer."""
    allowed = VERIFY_FUNCTIONS if verified else READ_FUNCTIONS
    for event in events:
        if event.get('type') != 'tool_call':
            continue
        call = event.get('tool_call')
        if not isinstance(call, dict):
            raise Failed('grok returned a malformed tool call')
        kinds = [key for key in call if key not in ('startedAtMs', 'completedAtMs')]
        if len(kinds) != 1:
            raise Failed(f'grok returned an unrecognized tool call {sorted(kinds)}; turn refused')
        kind = kinds[0]
        if kind == 'readToolCall' or (kind == 'shellToolCall' and verified):
            continue
        if kind == 'function':
            function = call['function']
            name = function.get('name') if isinstance(function, dict) else None
            if name in allowed:
                continue
            raise Failed(f'grok called {name!r}, outside this turn\'s tool profile; turn refused')
        raise Failed(f'grok called {kind}, outside this turn\'s tool profile; turn refused')


def final_message(events, provider='grok'):
    """The text of the last assistant message after the last retry: the answer. Before a retry
    line Grok writes the held text of the failed or discarded model call as an assistant message,
    which is never the answer: with no assistant message after the last retry, the answer is empty.
    result.result concatenates every message, narration before tool calls included, and is never used."""
    for event in reversed(events):
        if event.get('type') == 'retry':
            return ''
        if event.get('type') != 'assistant':
            continue
        message = event.get('message')
        content = message.get('content') if isinstance(message, dict) else None
        if not isinstance(content, list):
            raise Failed(f'{provider} returned a malformed assistant message')
        return ''.join(block.get('text', '') for block in content
                       if isinstance(block, dict) and block.get('type') == 'text' and isinstance(block.get('text'), str))
    return ''


def answer_json(text):
    """The reply's JSON object text, unchanged: the whole message, or the content of its sole
    code fence (tag json or none). Anything else is returned as is, for the engine to reject."""
    stripped = text.strip()
    candidates = [stripped]
    # fullmatch's group runs to the final closing fence, so fences inside JSON strings stay inside.
    if fenced := FENCE.fullmatch(stripped):
        candidates.append(fenced.group(1).strip())
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return candidate
    return text


def accepted(out, err, expected, provider='grok', known=EVENTS):
    """The stream's events, after every acceptance check of a turn."""
    if VOIDED.search(err or ''):
        raise Failed(f'{provider} ignored a tool restriction ({VOIDED.search(err).group(0)}): '
                     f'{err.strip()[:300]}; turn refused')
    events = stream_events(out, provider)
    if message := error_message(events):
        raise Failed(f'{provider} reported an error: {message}')
    unknown = sorted({str(e.get('type')) for e in events if e.get('type') not in known})
    if unknown:
        raise Failed(f'{provider} printed unsupported event types {unknown}; turn refused')
    results = [e for e in events if e.get('type') == 'result']
    if len(results) != 1 or events[-1].get('type') != 'result':
        raise Failed(f'{provider} stream needs exactly one terminal result')
    result = results[0]
    if result.get('subtype') != 'success' or result.get('is_error') is not False:
        raise Failed(f'{provider} turn failed: {json.dumps(result)[:600]}')
    sessions = {e['session_id'] for e in events if 'session_id' in e}
    if sessions != {expected}:
        raise Failed(f'{provider} reported session(s) {sorted(map(str, sessions))}, expected {expected}')
    return events


def scratch_outside(repo, state_root, name='Grok'):
    """Allocate staging or verification scratch outside both the checkout and denied tree."""
    try:
        excluded = (platform_policy.canonical_path(repo), platform_policy.canonical_path(state_root))
        # On retry exclude the state root from every candidate, including tempfile's cache.
        for outside in excluded:
            scratch = check_env.scratch(outside=outside)
            try:
                root = platform_policy.canonical_path(scratch.name, strict=True)
            except (OSError, RuntimeError):
                scratch.cleanup()
                raise
            if not any(platform_policy.paths_overlap(root, path) for path in excluded):
                return scratch
            scratch.cleanup()
    except (OSError, RuntimeError) as error:  # Includes check_env.Unavailable.
        raise Failed(f'cannot allocate {name} scratch; set TMPDIR outside the state root and repository') from error
    raise Failed(f'{name} scratch overlaps the state root or repository; set TMPDIR outside both')


class Staging:
    """A per-turn read-only copy of the run files a turn may read, outside the state root
    and the repository. The prompt names the copies; their hashes are checked after the turn."""

    def __init__(self, repo, state_root, name='Grok'):
        self.name = name
        self.scratch = scratch_outside(repo, state_root, name)
        try:
            self.root = Path(self.scratch.name).resolve(strict=True)
            self.identity = self.root.lstat()
        except (OSError, RuntimeError) as error:
            self.scratch.cleanup()
            raise Failed(f'cannot stage {name} files; set TMPDIR outside the state root and repository') from error
        self.mapping, self.hashes = {}, {}

    def add(self, source, relative):
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        self.mapping[str(source)] = str(target)
        self.hashes[target] = hashlib.sha256(target.read_bytes()).hexdigest()
        return target

    def write(self, relative, data):
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        self.hashes[target] = hashlib.sha256(data).hexdigest()
        return target

    def directory(self, source, relative):
        for path in sorted(Path(source).iterdir()):
            if path.is_file() and not path.is_symlink():
                self.add(path, Path(relative) / path.name)
        self.mapping[str(source)] = str(self.root / relative)

    def alias(self, run, caller_run):
        """Also map the run's files as the caller spelled its path."""
        if caller_run == run:
            return
        for source, target in list(self.mapping.items()):
            try:
                rel = Path(source).relative_to(run)
            except ValueError:
                continue
            self.mapping.setdefault(str(caller_run / rel), target)

    def seal(self):
        for path in sorted(self.root.rglob('*'), reverse=True):
            path.chmod(0o400 if path.is_file() else 0o500)
        self.root.chmod(0o500)

    def map(self, text):
        for source in sorted(self.mapping, key=len, reverse=True):
            text = text.replace(source, self.mapping[source])
        return text

    def check(self):
        refused = f'{self.name.lower()} changed its staged run files during the turn; answer refused: '
        try:
            root = self.root.lstat()
            if not stat.S_ISDIR(root.st_mode) or not os.path.samestat(root, self.identity):
                raise Failed(refused + str(self.root))
            found = set()
            for path in self.root.rglob('*'):
                mode = path.lstat().st_mode
                if stat.S_ISDIR(mode):
                    continue
                if not stat.S_ISREG(mode):
                    raise Failed(refused + str(path))
                found.add(path)
            changed = sorted(str(path) for path, digest in self.hashes.items()
                             if path not in found or hashlib.sha256(path.read_bytes()).hexdigest() != digest)
            extra = sorted(str(path) for path in found - self.hashes.keys())
        except OSError as error:
            raise Failed(refused + str(error)) from None
        if changed or extra:
            raise Failed(refused + ', '.join(changed + extra))

    def cleanup(self):
        # Never traverse a replacement link as the starting point of rglob.
        if self.root.is_symlink() or not self.root.is_dir():
            self.root.unlink(missing_ok=True)
            self.scratch.cleanup()
            return
        # Unlink needs directory access. Changing file modes would affect other hard links.
        for path in (self.root, *self.root.rglob('*')):
            try:
                if stat.S_ISDIR(path.lstat().st_mode):
                    path.chmod(stat.S_IRWXU)
            except OSError:
                pass
        self.scratch.cleanup()


def answer_spec(state, schema, facts, provider='grok'):
    """What grok_check.py needs to judge a draft, from state the engine already holds (facts:
    the registered IDs): never proposal.json or initial-proposal.json."""
    spec = {'version': GROK_ANSWER_VERSION, 'schema': schema, 'counterpart': provider,
            'state': {key: state.get(key) for key in ('mode', 'verify', 'revision', 'plan_sha')}}
    properties = schema.get('properties', {}) if isinstance(schema, dict) else {}
    if 'proposal_sha' in properties:
        spec['kind'] = 'review'
    elif set(schema.get('required', ())) == {'items', 'additions'} and 'revision' not in properties:
        spec['kind'] = 'assessment'
    else:
        spec['kind'] = 'schema'
    if spec['kind'] != 'schema':
        spec['ids'] = list((facts or {}).get('ids', []))
    return spec


def stage_run_files(staging, run, state, blind, schema, verified, sources):
    """Copy what this phase may read: the context; in respond the pinned sources the engine
    names for the phase; on verified turns the earlier execution ledgers. Blind and inventory
    turns get no sources."""
    context = run / 'context'
    if context.is_dir():
        staging.directory(context, 'context')
    if blind or schema == INVENTORY:
        return
    for path in sources:
        path = Path(path)
        staging.add(path, Path('sources') / path.relative_to(run / 'sources'))
    if verified:
        for pin in state.get('executions', []):
            ledger = Path('executions', f'{pin["turn"]:03}', 'commands.json')
            staging.add(run / ledger, ledger)


def grok_turn(run, state, session, prompt, schema, scope, capture=None, *, side='counterpart', sources=(),
              facts=None):
    caller_run = Path(run).resolve()
    run = platform_policy.canonical_path(caller_run)
    repo = Path(state['repo'])
    state_root = caller_run.parent
    check_checkout(repo.resolve(), state_root)
    verified = capture is not None
    blind = prompt is None
    if blind and (session or verified):
        raise Failed('grok runs its prompted review only as the first turn of a review thread')
    env = grok_env(state_root, verified, scratch=capture['scratch'] if verified else None)
    path = executable(env)
    check_hooks(path, repo, env)
    limits, extra = None, []
    if blind:
        extra, limits = review_context(repo, scope)
        prompt = review_prompt(scope)
    shell = ('You have a shell (run_terminal_cmd) for this verification discussion.' if verified
             else 'You have no shell: read with read_file and grep.')
    preamble = write_context(repo, run / 'context', scope, shell, delta=discovery.delta_range(run, state), extra=extra)
    if ran_discovery(state):
        if blind and (run / 'context' / 'submodules.diff').is_file():
            preamble += f'Read {run / "context" / "submodules.diff"} for the local submodule patches.\n'
        if limitation := review_coverage_note(state, limits, side) if limits is not None else review_coverage_note(state):
            preamble += limitation + '\n'
    staging = Staging(repo, state_root)
    try:
        stage_run_files(staging, run, state, blind, schema, verified, sources)
        staging.alias(run, caller_run)
        text = (GROK_NO_RECURSION + f'The repository to investigate is {repo}. Run files outside it are read-only '
                f'copies under {staging.root}.\n' + preamble + prompt)
        if schema:
            text += GROK_ANSWER.format(schema=json.dumps(schema))
            if verified:
                spec = staging.write('answer-spec.json', json.dumps(answer_spec(state, schema, facts)).encode())
                command = shlex.join(['python3', '-I', '-B', str(CHECKER), str(spec)])
                text += GROK_SELF_CHECK.format(command=command)
            state.setdefault('grok_answer_sha', {})[side] = ANSWER_SHA
        mapped = staging.map(text)
        prompt_file = staging.write('prompt.md', mapped.encode())
        staging.seal()
        new_session = None if session else str(uuid.uuid4())
        argv = grok_argv(path, prompt_file, session, new_session, verified, state_root)
        try:
            # The prompt travels in --prompt-file: measure it, send nothing on stdin.
            out, err = bounded_result(argv, mapped, str(repo), env, raw=capture['raw'] if verified else None,
                                      stdin='')
        except Exited as failure:
            detail = error_message(lenient_events(failure.stdout or '')) or failure.stderr.strip()[-600:]
            raise Exited(f'grok exited {failure.code}: {detail or "no error event and nothing on stderr"}',
                         failure.code, failure.stdout, failure.stderr) from None
        expected = session or new_session
        events = accepted(out, err, expected)
        audit(events, verified)
        staging.check()
        validator = (str(CHECKER), str(staging.root / 'answer-spec.json')) if verified and schema else None
        if verified:
            capture.update(command_events('grok', events, validator=validator))
        answer = final_message(events)
        state['turn_model'] = model_record(events)
    finally:
        staging.cleanup()
    if limits is not None:
        state['sides'][side]['coverage_limits'] = limits
    return expected, answer_json(answer) if schema else answer, denied_note(denials(events))


def denials(events):
    """The shell commands Grok's permission policy refused, for the turn's notes."""
    denied = []
    for event in events:
        call = event.get('tool_call') if event.get('type') == 'tool_call' else None
        shell = call.get('shellToolCall') if isinstance(call, dict) else None
        result = shell.get('result') if isinstance(shell, dict) else None
        if isinstance(result, dict) and isinstance(result.get('spawnError'), dict):
            command = result['spawnError'].get('command')
            denied.append(command if isinstance(command, str) else '?')
    return denied
