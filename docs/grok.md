# Grok Build as a consensus provider

**Experimental; live gates pending.** Grok Build (`grok`) can be the counterpart in
plan, debug, review (plain or `--verify`) and respond, and it can drive a run. The
offline suite covers the adapter against probe-shaped streams from grok 2.0.13
(daemon route, Cursor team login). Parity with Claude Code and Codex is not claimed
until the [live gates](#live-gates) pass.

```sh
# Claude Code or Codex driving, Grok as counterpart:
python3 -I -B ~/.claude/skills/consensus/consult.py new --mode review --with grok --base origin/main \
  --title "Review" </dev/null
# Grok driving (GROK_SESSION_ID identifies it); --with is always explicit:
python3 -I -B ~/.grok/skills/consensus/consult.py new --mode plan --with codex --title "Plan" </dev/null
```

`tools/install.py` links `~/.grok/skills/consensus` when `~/.grok` exists. It never
creates `~/.grok`, and consensus never changes Grok's login, `auth.json`,
`config.toml` or `trusted_folders.toml`.

## Model selection

`CONSENSUS_GROK_MODEL` and `CONSENSUS_GROK_EFFORT` work like the other providers'
variables: `--model` and `--effort` are passed only when set, otherwise Grok uses
its own default. That default can be an **auto router** (`auto-smart`), which picks
a model per request, possibly not a Grok model; the stream's `init.model` then names
only the router. Every answered Grok turn records `init.model` in
`state.json` (`grok_models`). When a recorded model is an auto router, or is
unrecorded without an explicit non-auto `CONSENSUS_GROK_MODEL`, the run warns once
on stderr and in `transcript.md`, and the warning appears in `status`, `outcome.md`
and `threads.md`. Set `CONSENSUS_GROK_MODEL` (for example `grok-4.6`) for
reproducible runs.

## What differs from Claude Code and Codex

These are limits of the Cursor login, found by probes, not choices:

- **No schema enforcement.** Grok refuses `--json-schema` and system-prompt
  replacement. Each answer's schema travels in the prompt, under a versioned
  instruction block (its digest is recorded as `grok_answer_sha`). The answer is the
  final assistant message, never the stream's `result.result` (which concatenates
  every message). It is accepted as the whole message, or as its sole code fence.
  The engine validates it as it validates every provider's answers, with the same
  invalid-answer budget. When Grok resends a failed model call (a 5xx, a dropped or
  refused connection, an empty or idle reply), `stream-json` writes a
  `retry`/`starting` line, after the held text of the failed call as an assistant
  message. Such a turn is accepted under every other check, and its answer is the
  last assistant message after the last `retry`: with none, it is empty and the turn
  fails. A run that runs out of resends writes no `result` and still fails. The
  shape is from the grok 2.0.13 headless docs; no probe has caught one yet.
  On verified turns Grok is asked to check its draft with
  `consensus_core/grok_check.py` against a staged `answer-spec.json`. The checker
  reuses the protocol checks, reads no run state and takes no lock. Its runs are
  recorded with status `validator` and never earn execution credit.
- **Permission modes do not limit the shell.** Turns without verification get no
  `run_terminal_cmd` at all: their tools are `read_file,grep,glob`. Verified turns
  add `run_terminal_cmd` with `--always-approve`. `search_tool` and `use_tool` are
  removed, and subagents, plan mode and web search are disabled.
- **No trustworthy native review.** Bugbot received no diff and guessed its base, so
  Grok's `findings` turn, on either side, is always the consensus-owned prompted
  blind review (`GROK_REVIEW`; `review_kind: prompted`). It runs without a shell and
  reads staged context: `status.txt`, `diff.txt`, `log.txt`, `base.diff`,
  `base.files.json` and `submodules.diff`. A prompted review never counts as native
  discovery: `--discovery-scope auto` keeps the full branch. A clean agreement reaches
  `READY TO MERGE` only with complete submodule coverage.
- **No cost.** Token counts come from `result.usage`; cost stays unknown.

## Isolation

Every Grok turn runs with an allowlisted environment and the following settings:

- `GROK_SANDBOX=off`, memory, workflows, telemetry and the auto-updater off, and all
  ten `GROK_{CLAUDE,CURSOR}_{SKILLS,HOOKS,RULES,MCPS,AGENTS}_ENABLED=false`.
- `--deny` rules for `Read`, `Grep` and `Glob` on the consensus state root, on
  `~/.grok/auth*`, `~/.grok/agent-host/**`, `~/.claude/projects/**` and
  `~/.codex/sessions/**`. Shell rules deny `git push`, `git remote`, `git fetch` and
  any command containing `consult.py`; `MCPTool(*)` is denied too. A state root or
  home path containing rule syntax (`*?[](),\`) is refused.
- Run files are read from a fresh read-only staging copy outside the state root and
  the repository. It holds the context, the pinned sources the phase allows and the
  earlier execution ledgers. The prompt names the copies. Their hashes are checked
  after the turn, and the copy is deleted.
- `CONSENSUS_COUNTERPART=<state root>` makes a `consult.py` started inside the turn
  refuse `new`, `findings`, `supply`, `assess`, `register`, `ask` and `review` on that
  state root. The skill stays visible to Grok through `~/.agents/skills`, so the
  prompt also says not to use it.
- A turn fails if stderr says a `--tools`/`--disallowed-tools` entry names no tool
  (Grok then drops the allowlist). It also fails on any tool call outside the turn's
  profile: subagents, edits, web, MCP, `search_tool`/`use_tool`, or a shell on a
  read-only turn.
- On Android the adapter refuses an ELF `grok` on `PATH`: run Grok through its guarded
  text wrapper. Consensus never passes `--sandbox` and never enables Landlock, which
  has rebooted this vendor kernel.

Shell `--deny` rules match command text statically. On verified turns they are
defence in depth, not containment. The repository tripwire and the staged-copy hash
check stay the integrity checks. A concurrently running run's staging copy is a
random sibling under `$TMPDIR` and stays readable. A draft that mentions `consult.py`
makes the validator's heredoc match the `consult.py` deny rule. Grok then replies
without the self-check, and the engine still validates the answer.

## Verification capture

Grok's `shellToolCall` events are correlated by `call_id`. Only `success` (exit 0)
or `failure` with an integer `exitCode` and `isBackground: false` is a completed
command. A background command (including a foreground one moved there by its
timeout) is recorded as `background` and earns no credit. A refused command is
`denied`; any other shape is `uncompleted` and adds a capture limitation. A `retry`
line adds none; an unknown event type, or a `system` event other than `init`, does.
`--no-wait-for-background` ends the turn when the answer is complete and stops its
background jobs. A command that backgrounds a process itself (`sleep 120 &`)
returns at once and is an ordinary completed command, as it is for Claude and
Codex; Grok does not track the process it started.

## Live gates

`CONSENSUS_GROK=1` runs `tests.test_grok_gates` (billed). Hold `termux-wake-lock` on
Android:

```bash
CONSENSUS_GROK=1 agent-check/run-check.py --timeout 5400 -- python3 -B -m unittest tests.test_grok_gates -v
```

The gates cover:

- the model gate: an unset model, `auto-smart` and a pinned model with
  `CONSENSUS_GROK_EFFORT=low`, and the warning on every surface;
- the invalid-answer rate over `CONSENSUS_GROK_REPEAT` plan runs;
- a prompted blind review of committed and untracked seeded bugs;
- a verified turn: a state-root canary that `cat` must not reveal, a background
  `sleep` earning no credit and not holding the turn, and a denied `consult.py`;
- Grok driving `consult.py new` with Claude, Codex and Antigravity;
- unchanged digests of `~/.grok/auth.json`, `config.toml` and
  `trusted_folders.toml`.

Every gate but the model gate pins `CONSENSUS_GROK_MODEL` (default `grok-4.6`).
