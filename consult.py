"""One exchange with a counterpart agent harness, for the consensus skill (SKILL.md).

The driving agent runs the protocol; this script is the part that must not be
left to judgement: it keeps one counterpart thread per run, numbers plan
revisions, decides from structured output whether the counterpart agreed, and
aborts if the counterpart changed the repository.

  consult.py new [--with codex|claude] --mode review|plan|debug --title T [--rounds N] [--base REF]
  consult.py findings RUN             review mode, first turn: the counterpart's own /review
  consult.py ask RUN      < message   free-text answer; no plan is sent
  consult.py review RUN   < note      sends plan.md, expects a verdict
  consult.py status RUN

Exit codes: 0 agreed on the current revision, 3 objections (another round),
4 round limit reached without agreement, 1 failure, 2 usage. Nothing that
failed can exit 0: agreement is only ever read from a verdict that validated,
answered the revision sent, covered every plan item, and agreed on all of them.
"""
import argparse
from collections import Counter
from contextlib import contextmanager
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap

STATE_ROOT = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / 'agent-config/consensus'
TIMEOUT = int(os.environ.get('CONSENSUS_TIMEOUT', '900'))
OK = AGREED = 0  # Agreement is review's success; every other verb's is plain OK.
OBJECTIONS, NO_CONSENSUS, FAILED, USAGE = 3, 4, 1, 2
# Runs of another format were made by an older consult.py: 1 left no trace of an
# interrupted turn, 2 sent the role brief with the first turn, which findings now skips.
FORMAT = 3
# Ordinary reads must not rewrite the index or wake an fsmonitor daemon, since git's
# metadata is hashed as files: for consult's own git calls and both counterparts.
# GIT_OPTIONAL_LOCKS=0 stops `git status` refreshing a stale index but not `git diff`;
# diff.autoRefreshIndex=false stops that (probed, and it beats repository config).
# Avoidance, not enforcement; anything that still writes trips the check.
QUIET_GIT = {'GIT_OPTIONAL_LOCKS': '0', 'GIT_CONFIG_COUNT': '2',
             'GIT_CONFIG_KEY_0': 'core.fsmonitor', 'GIT_CONFIG_VALUE_0': 'false',
             'GIT_CONFIG_KEY_1': 'diff.autoRefreshIndex', 'GIT_CONFIG_VALUE_1': 'false'}
# Git's diff view runs configured programs and normalises content; never let it.
NO_FILTERS = ('--no-ext-diff', '--no-textconv')

POSITIONS = ('agree', 'object', 'add')
ITEM_KEYS = {'id', 'position', 'evidence', 'comment'}
VERDICT = {
    'type': 'object', 'additionalProperties': False, 'required': ['revision', 'verdict', 'items'],
    'properties': {
        'revision': {'type': 'integer'},
        'verdict': {'type': 'string', 'enum': ['agree', 'object']},
        'items': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False, 'required': sorted(ITEM_KEYS),
            'properties': {'id': {'type': 'string'}, 'position': {'type': 'string', 'enum': list(POSITIONS)},
                           'evidence': {'type': 'string'}, 'comment': {'type': 'string'}}}}}}

# Claude gets no shell: Bash prefix rules cannot exclude `git diff --output=PATH`,
# and rg/git grep run programs of the caller's choosing. Git state arrives as files
# in RUN/context instead. MCP servers and claude.ai connectors are off.
CLAUDE_TOOLS = 'Read,Grep,Glob'
# Except for its own /review (findings), which reads git and starts finder sub-agents:
# read-only git and ls. `git diff --output=PATH` can still write outside the repository,
# where the tripwire does not look; accepted, as Codex's unrestricted shell is.
GIT_READS = ('diff', 'log', 'show', 'status', 'blame', 'merge-base', 'rev-parse', 'ls-files')
CLAUDE_REVIEW_TOOLS = 'Read,Grep,Glob,Agent,Bash'
CLAUDE_REVIEW_ALLOWED = ','.join(['Read,Grep,Glob,Agent', *(f'Bash(git {verb} *)' for verb in GIT_READS), 'Bash(ls *)'])
# standup's allowlisted environment: an inherited BUN_OPTIONS preload with a
# relative path makes claude exit before it starts, from any other cwd.
CLAUDE_ENV = ('HOME', 'PATH', 'PREFIX', 'TMPDIR', 'LANG', 'USER', 'ANDROID_ROOT', 'ANDROID_DATA',
              'LD_LIBRARY_PATH', 'SSL_CERT_FILE', 'SSL_CERT_DIR')
# Codex keeps its shell (it may run tests) and loses everything that reaches beyond
# it: user config (its MCP servers), rules, connectors, plugins, browser and computer
# use, hooks. The model catalog still forces code-mode exec and collaboration tools;
# sub-agents run under these same flags. Proven on the outgoing request by
# test_consensus.CodexCapture, except connectors, which never load against loopback.
CODEX_DISABLED = ('apps', 'plugins', 'remote_plugin', 'browser_use', 'browser_use_external', 'computer_use',
                  'in_app_browser', 'multi_agent', 'hooks')

ROLE = """You are the counterpart in a consensus protocol with another AI coding agent, the
driver. Before anything is implemented, the two of you must agree on a plan of action
for this task. The human sees the outcome, not each round.

Rules:
- Do not modify any file in the repository. The run checks the tree after every turn
  and aborts if anything changed. Read, search and run read-only commands freely.
- Form your own view from the code and the evidence. Do not defer to the driver.
- Never concede a point without new evidence or a better argument, and never object
  without evidence (file:line, command output, a concrete failing case). Name what
  convinced you when you change your mind.
- Agreement is per revision. If the plan changes, judge the new text afresh.

Mode: {mode}. {guidance}

Task: {title}
"""
REVIEWED = """Earlier in this thread you reviewed these changes with your own built-in code
review, before seeing the driver's view: that review is your independent position.
"""
CLAUDE_CONTEXT = """You have no shell. The repository's git state as of this turn is in
{context}: status.txt, diff.txt (all uncommitted changes) and log.txt{base}. Read files
directly for anything else.

"""
CLAUDE_BASE = ', and base.diff: the committed changes in scope (`git diff {range}`)'
SCOPE = """Scope: the changes from {base} ({base_sha:.12}) to HEAD ({head_sha:.12}):
`git diff {base_sha}...{head_sha}`. The base is fixed for this run; HEAD and uncommitted
changes are as of this turn.

"""
GUIDANCE = {
    'review': "The plan lists review findings, each tagged [fix], [discuss] or [won't fix], with a "
              "location and a body written for the merge request's author, which may be posted "
              "verbatim as a review thread. Check that each finding is real, its tag justified and "
              "its location right, and add findings the plan missed.",
    'plan': "The plan lists implementation steps, files touched, risks and how the result will "
            "be verified. Check that it solves the task, fits the codebase, and that the "
            "verification would actually catch a failure.",
    'debug': "The plan ranks hypotheses by evidence and names the next experiment. Agree on what "
             "to test next, not on a fix: the experiment must tell the leading hypotheses apart.",
}
REVIEW = """Plan revision {revision}:

<plan>
{plan}
</plan>
{note}
Reply with exactly one item per plan item ({ids}), its id being the number alone, and an
"add" item, with an id of your choosing, for each thing the plan is missing. "verdict" is
"agree" only if every item is "agree" and you have nothing to add. Set "revision" to {revision}."""


class Failed(Exception):
    pass


# ---- the repository tripwire ---------------------------------------------------

def grouped(argv, stdin=None, timeout=None, **popen):
    """(returncode, stdout, stderr) of argv, run in a session of its own whose process
    group is killed on every exit, success included: a child it left in the background
    could otherwise write after the final snapshot. A descendant that calls setsid() has
    left the group and is not reached. Raises TimeoutExpired after the kill."""
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, **popen)
    try:
        out, err = proc.communicate(stdin, timeout=timeout)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # Nothing left in the group.
        proc.wait()
    return proc.returncode, out, err


def git(repo, *args, quiet=False):
    """git's stdout; any failure raises. With quiet, exit 1 and no stderr is an empty
    answer, as for an unborn or detached HEAD, not a failure. Grouped like a counterpart
    turn: `git status` and `git diff` run configured clean filters, which can fork."""
    code, out, err = grouped(['git', '-C', str(repo), *args], env={**os.environ, **QUIET_GIT})
    if code and not (quiet and code == 1 and not err.strip()):
        raise Failed(f'git {args[0]} in {repo} failed: {err.decode(errors="replace").strip()}')
    return out


def head(repo, rev='HEAD'):
    """rev's commit, or None if it names none (for HEAD: a repository with no commits)."""
    return git(repo, 'rev-parse', '-q', '--verify', f'{rev}^{{commit}}', quiet=True).strip().decode() or None


def record(digest, *fields):
    for field in fields:
        data = field if isinstance(field, bytes) else str(field).encode()
        digest.update(len(data).to_bytes(8, 'big') + data)


def entry(*fields):
    digest = hashlib.sha256()
    record(digest, *fields)
    return digest.hexdigest()


def snapshot(repo):
    """{what: hash} for everything a counterpart could change in repo.

    Per repository: its `.git` entry (a worktree's or submodule's pointer file lies
    outside the directories below), then every entry under its git directory and
    common directory, objects and index included, keyed (prefix, absolute path). Per
    path (keyed by name): every tracked or non-ignored untracked file by its contents,
    symlinks by target, recursing into submodules and nested repositories. Timestamps
    are not used: a write can leave them unchanged. Reads leave the index alone only
    under QUIET_GIT, which consult.py gives every git it starts. Any OSError, from a
    path or from git, is a Failed naming what failed. Codex's read-only sandbox is not enforced
    under Termux, so this is the guarantee, not a backstop. The keys that differ
    between two snapshots name what changed. Alternate object stores outside the git
    directories are not covered.
    """
    manifest = {}
    try:
        add_repo(manifest, repo, '')
    except OSError as error:  # Unreadable is unverified: fail, never a traceback or a skip.
        raise Failed(f'cannot read {error.filename or repo}: {error.strerror or error}') from None
    return manifest


def add_repo(manifest, repo, prefix):
    # Git's own state as files, not as answers to queries: each query family missed
    # something (symrefs, intent-to-add, a middle stash entry's reflog).
    manifest[prefix, '.git'] = fingerprint(os.path.join(repo, '.git'))
    dirs = git(repo, 'rev-parse', '--path-format=absolute', '--git-dir', '--git-common-dir').decode().splitlines()
    for gitdir in dict.fromkeys(dirs):
        add_tree(manifest, gitdir, prefix)
    for name in filter(None, git(repo, 'ls-files', '-z', '--cached', '--others', '--exclude-standard').split(b'\0')):
        name = os.fsdecode(name)
        add_path(manifest, os.path.join(repo, name), prefix + name)


def add_tree(manifest, root, prefix):
    def unreadable(error):
        raise error  # os.walk skips unreadable directories unless told otherwise.
    for directory, dirs, files in os.walk(root, onerror=unreadable):  # Symlinks are recorded, never followed.
        dirs.sort()
        for name in sorted(dirs + files):
            path = os.path.join(directory, name)
            manifest[prefix, path] = fingerprint(path)


def fingerprint(path):
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return 'missing'
    if stat.S_ISLNK(st.st_mode):
        return entry('symlink', st.st_mode, os.readlink(path))
    if stat.S_ISREG(st.st_mode):
        with open(path, 'rb') as f:  # Streamed: a pack or an untracked file may be larger than memory.
            return entry('file', st.st_mode, hashlib.file_digest(f, 'sha256').digest())
    return entry('dir' if stat.S_ISDIR(st.st_mode) else 'other', st.st_mode)


def add_path(manifest, path, name):
    if os.path.isdir(path) and not os.path.islink(path):
        if os.path.lexists(os.path.join(path, '.git')):
            # A submodule, or an untracked repository (listed as `name/`): a repository of its own.
            add_repo(manifest, path, name.rstrip('/') + '/')
            return
        for child in sorted(os.listdir(path)):  # An uninitialized submodule: a gitlink with no repository.
            add_path(manifest, os.path.join(path, child), f'{name}/{child}')
    manifest[name] = fingerprint(path)


def changes(before, after):
    return sorted(f'{key[0] or "."} {key[1]}' if isinstance(key, tuple) else key
                  for key in before.keys() | after.keys() if before.get(key) != after.get(key))


def write_context(repo, directory, scope=None):
    """Claude's view of git state, as files, and the preamble that names them: it has no
    shell to ask. With a scope range, also the committed changes in it, which a branch
    review needs and an uncommitted diff lacks."""
    directory.mkdir(exist_ok=True)
    if scope:
        (directory / 'base.diff').write_bytes(git(repo, 'diff', scope, *NO_FILTERS))
    status = git(repo, 'status', '--untracked-files=all')
    if head(repo):
        diff = git(repo, 'diff', 'HEAD', *NO_FILTERS)
        log = git(repo, 'log', '-20', '--format=%h %ad %an%n    %s', '--date=short')
    else:
        diff = git(repo, 'diff', '--cached', *NO_FILTERS) + git(repo, 'diff', *NO_FILTERS)
        log = b'no commits yet\n'
    for name, data in (('status.txt', status), ('diff.txt', diff), ('log.txt', log)):
        (directory / name).write_bytes(data)
    return CLAUDE_CONTEXT.format(context=directory, base=CLAUDE_BASE.format(range=scope) if scope else '')


# ---- running a counterpart turn ------------------------------------------------

class Cancelled(BaseException):
    """SIGTERM or SIGHUP: unwinds like KeyboardInterrupt, so every cleanup below runs."""


def cancel(signum, frame):
    raise Cancelled(signal.Signals(signum).name)


def bounded(argv, prompt, cwd, env=None):
    """A counterpart's stdout: argv with prompt on stdin, grouped and bounded by TIMEOUT."""
    try:
        code, out, err = grouped(argv, prompt, TIMEOUT, text=True, cwd=cwd, env=env)
    except subprocess.TimeoutExpired:
        raise Failed(f'{argv[0]} timed out after {TIMEOUT}s (CONSENSUS_TIMEOUT)') from None
    if code:
        raise Failed(f'{argv[0]} exited {code}: {err.strip()[-600:]}')
    return out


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


def codex_turn(run, state, prompt, schema, scope):
    with tempfile.TemporaryDirectory(prefix='consensus-') as tmp:
        last, schema_path = Path(tmp) / 'last.txt', Path(tmp) / 'schema.json'
        if schema:
            schema_path.write_text(json.dumps(schema))
        if prompt is None:
            argv = codex_review_argv(state['base_sha'], last)
        else:
            argv = codex_argv(state.get('thread'), last, schema and schema_path)
        events = []
        for line in bounded(argv, prompt or '', state['repo'], {**os.environ, **QUIET_GIT}).splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue  # Codex prints the odd non-JSON line; the checks below decide.
        if not any(e.get('type') == 'turn.completed' for e in events):
            errors = [e for e in events if e.get('type') in ('turn.failed', 'error')]
            raise Failed(f'codex turn did not complete: {json.dumps(errors)[:600]}')
        thread = next((e.get('thread_id') for e in events if e.get('type') == 'thread.started'), None)
        return thread, last.read_text() if last.exists() else '', []


def claude_turn(run, state, prompt, schema, scope):
    if prompt is None:  # Its /review (code-review) on the run's scope; without a base, the current diff.
        tools, allowed, extra = CLAUDE_REVIEW_TOOLS, CLAUDE_REVIEW_ALLOWED, []
        prompt = ' '.join(['/code-review', *([scope] if scope else [])])
    else:
        context = Path(run) / 'context'
        tools = allowed = CLAUDE_TOOLS
        extra = ['--add-dir', str(context)]
        prompt = write_context(state['repo'], context, scope) + prompt
    argv = ['claude', '-p', '--output-format', 'json', '--permission-mode', 'dontAsk',
            '--tools', tools, '--allowedTools', allowed, '--disallowedTools', 'mcp__*',
            '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}', *extra,
            '--settings', json.dumps({'disableAllHooks': True, 'autoMemoryEnabled': False})]
    argv += ['--resume', state['thread']] if state.get('thread') else []
    argv += ['--json-schema', json.dumps(schema)] if schema else []
    env = {key: os.environ[key] for key in CLAUDE_ENV if key in os.environ}
    env.update(QUIET_GIT, ENABLE_CLAUDEAI_MCP_SERVERS='false')
    try:
        event = json.loads(bounded(argv, prompt, state['repo'], env))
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


TURN = {'codex': codex_turn, 'claude': claude_turn}


def turn(run, state, prompt, schema):
    """One counterpart turn, bracketed by the repository check. A prompt of None runs the
    counterpart's own /review on the run's scope instead of sending it a message; the
    role brief then waits for the first message.

    The run is `in-progress` on disk from before the first snapshot until the second
    one passes. A consult.py killed in between (SIGKILL, OOM, Android's phantom-process
    killer, a second signal mid-check) leaves it so, and unusable() refuses it: the
    next turn's snapshot would otherwise absorb whatever the counterpart wrote.
    """
    repo = state['repo']
    state['head'] = head(repo)  # The commit this turn saw; outcome.md and threads.md name the agreeing turn's.
    scope = None
    if state['base_sha']:
        if not head(repo, state['base_sha']):
            raise Failed(f'the pinned base {state["base_sha"]} ({state["base"]}) is no longer in {repo}')
        scope = f'{state["base_sha"]}...{state["head"]}'
        if prompt is not None:
            prompt = SCOPE.format(base=state['base'], base_sha=state['base_sha'], head_sha=state['head']) + prompt
    if prompt is not None and not state['briefed']:
        prompt = ROLE.format(mode=state['mode'], guidance=GUIDANCE[state['mode']], title=state['title']) \
            + (REVIEWED if state['thread'] else '') + '\n' + prompt
    state['status'] = 'in-progress'
    save(run, state)
    before = snapshot(repo)
    answered = None
    try:
        # Whether the turn sees uncommitted changes: every review reads the working tree, so
        # threads.md must not tie its locations to HEAD. Inside the bracket: `git status`
        # runs clean filters, which can write.
        state['dirty'] = bool(git(repo, 'status', '--porcelain', '--untracked-files=normal').strip())
        thread, text, denied = TURN[state['with']](run, state, prompt, schema, scope)
        if not thread or (state.get('thread') and thread != state['thread']):
            raise Failed(f'{state["with"]} reported thread {thread!r}, expected {state.get("thread") or "a new one"}')
        if not text.strip():
            raise Failed(f'{state["with"]} returned an empty answer')
        answered = thread
    finally:  # A turn that failed, timed out or was cancelled may still have written.
        try:
            changed = changes(before, snapshot(repo))
            why = changed and (f'{state["with"]} changed the repository during its turn; run aborted. '
                               f'Inspect before continuing: {", ".join(changed)}')
        except Failed as error:  # A repository that cannot be read is not a verified one.
            why = f'could not verify the repository after the turn; run aborted: {error}'
        if why:
            state['status'] = 'aborted'
            save(run, state)
            raise Failed(why) from None
        # Verified: only now is the run usable again, and only a validated thread is kept.
        state['status'] = 'open'
        if answered:
            state['thread'] = answered
            state['briefed'] = state['briefed'] or prompt is not None
        save(run, state)
    return text, denied


@contextmanager
def locked(run):
    """One consult.py per run at a time; the kernel drops the lock even on SIGKILL."""
    try:
        f = open(Path(run) / 'lock', 'a')
    except OSError:
        raise Failed(f'no consensus run at {run}') from None
    with f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Failed(f'another consult.py is running {run}') from None
        yield


# ---- judging a verdict ---------------------------------------------------------

ITEM = re.compile(r'^(\d+)\.\s', re.M)
# A review item's first line: its tag, then optionally where, as `path:line` or `path:line-line`.
FINDING = re.compile(r"\[(fix|discuss|won't fix)\][ \t]*(?:`([^`\s]+?):(\d+(?:-\d+)?)`)?[ \t]*(.*)", re.S)


def plan_ids(plan):
    ids = ITEM.findall(plan)
    if not ids:
        raise Failed('plan.md has no numbered items (`1. ...` at the start of a line)')
    repeated = sorted(i for i, n in Counter(ids).items() if n > 1)
    if repeated:
        raise Failed(f'plan.md numbers an item twice: {repeated}')
    return ids


def items(plan):
    """{id: text} for each numbered item, its text running to the next item or heading."""
    starts = list(ITEM.finditer(plan))
    return {m[1]: re.split(r'^#', plan[m.end():end.start() if end else len(plan)], maxsplit=1, flags=re.M)[0].strip()
            for m, end in zip(starts, starts[1:] + [None])}


def check_findings(plan):
    untagged = [i for i, text in items(plan).items() if not FINDING.match(text)]
    if untagged:
        raise Failed(f"review items must start with [fix], [discuss] or [won't fix]; these do not: {untagged}")


def validate(verdict, revision, ids, counterpart):
    """The verdict exactly as VERDICT declares it, for this revision, covering every plan item once."""
    def bad(why):
        return Failed(f'{counterpart} returned an invalid verdict ({why})')
    if not isinstance(verdict, dict) or set(verdict) != set(VERDICT['required']):
        raise bad('top-level keys')
    if type(verdict['revision']) is not int:
        raise bad('revision is not an integer')
    if verdict['revision'] != revision:
        raise Failed(f'{counterpart} answered revision {verdict["revision"]}, not {revision}')
    if verdict['verdict'] not in VERDICT['properties']['verdict']['enum']:
        raise bad('verdict')
    if not isinstance(verdict['items'], list):
        raise bad('items is not a list')
    for item in verdict['items']:
        if not isinstance(item, dict) or set(item) != ITEM_KEYS:
            raise bad('item keys')
        if not all(isinstance(item[k], str) for k in ITEM_KEYS - {'position'}) or item['position'] not in POSITIONS:
            raise bad(f'item {item.get("id")!r} fields')
    answered = Counter(i['id'] for i in verdict['items'] if i['position'] != 'add')
    if answered != Counter(ids):
        missing = sorted(set(ids) - set(answered))
        extra = sorted(i for i, n in answered.items() if i not in ids or n > 1)
        raise Failed(f'{counterpart} did not answer each plan item exactly once: missing {missing}, '
                     f'unknown or repeated {extra}')


def agreed(verdict):
    return verdict['verdict'] == 'agree' and all(i['position'] == 'agree' for i in verdict['items'])


# ---- run state -----------------------------------------------------------------

def load(run):
    path = Path(run) / 'state.json'
    if not path.is_file():
        raise Failed(f'no consensus run at {run}')
    return json.loads(path.read_text())


def save(run, state):
    tmp = Path(run) / 'state.json.tmp'
    tmp.write_text(json.dumps(state, indent=1) + '\n')
    tmp.replace(Path(run) / 'state.json')


def log(run, heading, body):
    with open(Path(run) / 'transcript.md', 'a') as f:
        f.write(f'\n## {heading}\n\n{body.rstrip()}\n')


def read_message():
    return '' if sys.stdin.isatty() else sys.stdin.read()


# ---- verbs ---------------------------------------------------------------------

def driver():
    """The harness running this consult.py, from the marker each sets in its shell; None
    when neither is set or both are (a harness started from the other inherits its marker)."""
    found = [name for name, marker in (('claude', 'CLAUDECODE'), ('codex', 'CODEX_THREAD_ID')) if os.environ.get(marker)]
    return found[0] if len(found) == 1 else None


def cmd_new(args):
    repo = git(Path.cwd(), 'rev-parse', '--show-toplevel').decode().strip()
    base_sha = args.base and head(repo, args.base)  # Pinned: a fetch mid-run must not move the scope.
    if args.base and not base_sha:  # Now, not on the first turn: a typo must not cost a run.
        raise Failed(f'--base {args.base} is not a commit in {repo}')
    slug = re.sub(r'[^a-z0-9]+', '-', args.title.lower()).strip('-')[:40] or 'run'
    STATE_ROOT.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix=f'{dt.datetime.now():%Y%m%d-%H%M}-{slug}-', dir=STATE_ROOT))
    save(run, {'format': FORMAT, 'with': args.counterpart, 'mode': args.mode, 'title': args.title,
               'repo': repo, 'base': args.base, 'base_sha': base_sha, 'head': None, 'dirty': None, 'thread': None,
               'briefed': False,
               'revision': 0, 'plan_sha': None, 'rounds': 0, 'max_rounds': args.rounds, 'status': 'open'})
    (run / 'plan.md').write_text('')
    (run / 'transcript.md').write_text(f'# {args.title}\n\n{args.mode}, counterpart {args.counterpart}, '
                                       f'repo {repo}\n')
    print(run)
    print(f'counterpart: {args.counterpart}', file=sys.stderr)
    return OK


def cmd_findings(args):
    with locked(args.run):
        return findings(args)


def findings(args):
    run, state = Path(args.run), load(args.run)
    open_or_fail(state)
    if state['mode'] != 'review':
        raise Failed(f'findings runs a code review; this is a {state["mode"]} run: use ask')
    if state['thread']:
        raise Failed('findings is the blind round: it must be the first turn of a run')
    text, denied = turn(run, state, None, None)
    answer = text + denied_note(denied)
    log(run, f'{state["with"]} runs its own /review', answer)
    print(answer)
    return OK


def cmd_ask(args):
    with locked(args.run):
        return ask(args)


def ask(args):
    state = load(args.run)
    open_or_fail(state)
    message = read_message()
    if not message.strip():
        raise Failed('ask needs a message on stdin')
    text, denied = turn(args.run, state, message, None)
    answer = text + denied_note(denied)
    log(args.run, 'driver asks', message)
    log(args.run, f'{state["with"]} answers', answer)
    print(answer)
    return OK


def cmd_review(args):
    with locked(args.run):
        return review(args)


def review(args):
    run, state = Path(args.run), load(args.run)
    open_or_fail(state)
    threads_md = None
    plan = (run / 'plan.md').read_text()
    if not plan.strip():
        raise Failed(f'{run / "plan.md"} is empty: write the plan before asking for a review')
    ids = plan_ids(plan)
    if state['mode'] == 'review':
        check_findings(plan)
    sha = hashlib.sha256(plan.encode()).hexdigest()
    if sha != state['plan_sha']:
        state['revision'] += 1
        state['plan_sha'] = sha
        (run / f'plan.r{state["revision"]}.md').write_text(plan)
    note = read_message().strip()
    prompt = REVIEW.format(revision=state['revision'], plan=plan.strip(), ids=', '.join(ids),
                           note=f'\nThe driver adds:\n\n{note}\n' if note else '')
    text, denied = turn(run, state, prompt, VERDICT)
    state['rounds'] += 1
    try:
        verdict = json.loads(text)
    except ValueError:
        raise Failed(f'{state["with"]} returned a verdict that is not JSON: {text[:300]}') from None
    validate(verdict, state['revision'], ids, state['with'])
    answer = render(verdict) + denied_note(denied)
    log(run, f'round {state["rounds"]}: driver sends revision {state["revision"]}', note or '(plan only)')
    log(run, f'round {state["rounds"]}: {state["with"]} verdict', answer)
    print(answer)
    if agreed(verdict):
        state['status'], code = 'agreed', AGREED
        outcome(run, state, plan, verdict, f'Agreed: revision {state["revision"]}')
        if state['mode'] == 'review':
            threads_md = threads(run, state, plan)
    elif state['rounds'] >= state['max_rounds']:
        state['status'], code = 'no-consensus', NO_CONSENSUS
        outcome(run, state, plan, verdict, f'No consensus after {state["rounds"]} rounds')
    else:
        code = OBJECTIONS
    save(run, state)
    print(f'\nCONSENSUS: {"objections" if code == OBJECTIONS else state["status"]} '
          f'(revision {state["revision"]}, round {state["rounds"]}/{state["max_rounds"]})')
    if code != OBJECTIONS:
        print(f'outcome: {run / "outcome.md"}')
    if threads_md:
        print(f'threads: {threads_md}')
    return code


def cmd_status(args):
    state = load(args.run)
    print(json.dumps(state, indent=1))
    if unusable(state):
        print(f'\n{unusable(state)}')
    return OK


def unusable(state):
    if state.get('format') != FORMAT:
        return 'run created by an older consult.py; start a new run with `new`'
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


def denied_note(denied):
    return f'\n\n(denied tool calls: {"; ".join(denied)})' if denied else ''


def render(verdict):
    lines = [f'verdict: {verdict["verdict"]} (revision {verdict["revision"]})']
    for i in verdict['items']:
        lines.append(f'- [{i["position"]}] {i["id"]}: {i["comment"]}')
        if i['evidence']:
            lines.append(f'    evidence: {i["evidence"]}')
    return '\n'.join(lines)


def outcome(run, state, plan, verdict, headline):
    open_items = [i for i in verdict['items'] if i['position'] != 'agree']
    parts = [f'# {headline}\n', f'{state["title"]} — {state["mode"]}, counterpart {state["with"]}, '
             f'{state["rounds"]} round(s), plan sha256 {state["plan_sha"][:12]}, '
             f'HEAD {(state["head"] or "none")[:12]}\n']
    if open_items:
        parts.append('## Still disputed\n\n' + '\n'.join(
            f'- **{i["id"]}** ({i["position"]}): {i["comment"]}\n  evidence: {i["evidence"]}'
            for i in open_items) + '\n')
    parts += [f'## Plan, revision {state["revision"]}\n\n{plan.strip()}\n',
              f'## Last verdict\n\n{render(verdict)}\n', f'Transcript: {run / "transcript.md"}\n']
    (run / 'outcome.md').write_text('\n'.join(parts))


def threads(run, state, plan):
    """An agreed review as merge request threads to paste: one block per [fix] or [discuss]
    item, its text verbatim from the agreed revision, under its location."""
    commit = (state['head'] or 'no commit')[:12]
    scope = (f'{state["base"]} ({state["base_sha"][:12]})...{commit}' if state['base_sha']
             else f'the working tree at {commit}, without --base')
    if state.get('dirty') is not False:  # Unrecorded counts as dirty: nothing verified it was clean.
        reviewed = (f'{scope}, with uncommitted or untracked changes, which the review read too. Locations may '
                    f'point at lines the merge request does not have: commit and push the changes and review '
                    f'again, or check each location by hand.')
    elif state['base_sha']:
        reviewed = f'{scope}. Line numbers refer to {commit}: check that the merge request is at that commit.'
    else:
        reviewed = f'{scope}: its line numbers may not match the merge request.'
    parts = [f'# Review threads: {state["title"]}\n',
             f'Agreed: revision {state["revision"]}, {state["rounds"]} round(s), counterpart {state["with"]}. '
             f'Reviewed: {reviewed}\n',
             'Each block is one thread: open the diff at its location and paste the text below the '
             'heading. A general comment goes on the merge request itself.\n']
    skipped = []
    for item, text in items(plan).items():
        tag, path, line, rest = FINDING.match(text).groups()
        title, _, more = rest.partition('\n')
        title, where = title.strip(), f'`{path}:{line}`' if path else 'general comment'
        if tag == "won't fix":
            skipped.append(f'- **{item}** {where}: {title}')
            continue
        body = '\n\n'.join(filter(None, [title and f'**{title}**', textwrap.dedent(more).strip()]))
        parts.append(f'## {item}. {where} [{tag}]\n\n{body}\n')
    if skipped:
        parts.append("## Not to post: [won't fix]\n\n" + '\n'.join(skipped) + '\n')
    (run / 'threads.md').write_text('\n'.join(parts))
    return run / 'threads.md'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='verb', required=True)
    new = sub.add_parser('new')
    new.add_argument('--with', dest='counterpart', choices=sorted(TURN),
                     help='default: the harness that is not running this')
    new.add_argument('--mode', required=True, choices=sorted(GUIDANCE))
    new.add_argument('--title', required=True)
    new.add_argument('--rounds', type=int, default=3)
    new.add_argument('--base', help='for a branch review: the ref it is compared against')
    for verb in ('findings', 'ask', 'review', 'status'):
        sub.add_parser(verb).add_argument('run')
    try:
        args = parser.parse_args(argv)
        if args.verb == 'new' and args.rounds < 1:
            parser.error('--rounds must be at least 1')
        if args.verb == 'new' and not args.counterpart:
            args.counterpart = {'claude': 'codex', 'codex': 'claude'}.get(driver())
            if not args.counterpart:
                parser.error('pass --with: cannot tell whether Claude Code or Codex is running this')
    except SystemExit as exit_:
        return USAGE if exit_.code else OK
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, cancel)
    try:
        return {'new': cmd_new, 'findings': cmd_findings, 'ask': cmd_ask, 'review': cmd_review,
                'status': cmd_status}[args.verb](args)
    except Failed as error:
        print(f'consult: {error}', file=sys.stderr)
        return FAILED
    except (Cancelled, KeyboardInterrupt) as error:
        print(f'consult: cancelled ({error or "SIGINT"}); the counterpart was stopped', file=sys.stderr)
        return FAILED


if __name__ == '__main__':
    sys.exit(main())
