# Grok Build as a consensus provider

**Experimental.** Grok Build (`grok`) can be the counterpart in
plan, investigate, review (plain or `--verify`) and respond, and it can drive a run. The
offline suite covers the adapter against probe-shaped streams from grok 2.0.13
(daemon route, Cursor team login). Use the [live gates](#live-gates) to check
the installed version and login.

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

Leave `CONSENSUS_GROK_MODEL` and `CONSENSUS_GROK_EFFORT` unset by default. They
work like the other providers' variables: `--model` and `--effort` are passed only
when set, otherwise Grok uses its own default. That default can be an **auto router** (`auto-smart`), which picks
a model per request, possibly not a Grok model; the stream's `init.model` then names
only the router. Every answered turn records it in `state.json` (`grok_models`). When a recorded model is an auto router, or is
unrecorded without an explicit non-auto `CONSENSUS_GROK_MODEL`, the run warns once
on stderr and in `transcript.md`, and the warning appears in `status`, `outcome.md`
and `threads.md`. Unset follows `[models] default` and `default_reasoning_effort`
in Grok's own config and does not warn when that default is a specific model. Set
`CONSENSUS_GROK_MODEL` only to override it at the user's request or when that
default is an auto router.

## What differs from Claude Code and Codex

These are limits of the Cursor login, found by probes, not choices:

- **No schema enforcement.** Grok refuses `--json-schema` and system-prompt
  replacement. Each answer's schema travels in the prompt, under a versioned
  instruction block (its digest is recorded as `grok_answer_sha`). The answer is the
  final assistant message, never the stream's `result.result` (which concatenates
  every message). It is accepted as the whole message, or as its sole code fence.
  The engine validates it as it validates every provider's answers, with the same
  invalid-answer budget. When Grok resends a failed model call itself, the answer is the
  last assistant message after the last `retry` line; with none, the turn fails. That
  shape is from the grok 2.0.13 headless docs; no probe has caught one yet.
  On verified turns Grok is asked to check its draft with
  `consensus_core/grok_check.py` against a staged `answer-spec.json`. The checker
  reuses the protocol checks, reads no run state and takes no lock. A standalone
  checker command is recorded as `validator` and earns no execution credit; a compound
  command is recorded as one shell call.
- **Permission modes do not limit the shell.** Turns without verification get no
  `run_terminal_cmd` at all: their allowlist is `read_file,grep,glob`. Prompts name only
  `read_file` and `grep`: grok-4.6 is not offered `glob`, and invented results when a
  live turn asked for it. Verified turns add `run_terminal_cmd` with `--always-approve`.
  `search_tool` and `use_tool` are removed, and subagents, plan mode and web search are
  disabled.
- **No trustworthy native review.** Bugbot received no diff and guessed its base, so
  Grok's `findings` turn, on either side, is always the consensus-owned prompted
  blind review (`GROK_REVIEW`; `review_kind: prompted`). It runs without a shell and
  reads staged context: `status.txt`, `diff.txt`, `log.txt`, `base.diff`,
  `base.files.json` and `submodules.diff`. A prompted review never counts as native
  discovery: `--discovery-scope auto` keeps the full branch. A clean agreement reaches
  `READY TO MERGE` only with a base and complete submodule coverage.
- **No cost.** Token counts come from `result.usage`; cost stays unknown.

## Isolation

Every Grok turn runs with an allowlisted environment and the following settings:

- Memory, workflows, telemetry and the auto-updater are off, and all ten
  `GROK_{CLAUDE,CURSOR}_{SKILLS,HOOKS,RULES,MCPS,AGENTS}_ENABLED=false`.
- On macOS, `--sandbox read-only`. It blocks repository and `.git` writes and outbound
  network, and still permits reads, `git`, `agent-check`, `grok_check.py` and writable
  scratch (tested with grok 2.0.25). `--sandbox strict` is not used because it refuses
  external prompt files and does not isolate the network there.
- On Linux and Android, `GROK_SANDBOX=off` and no `--sandbox`, so Landlock stays off. On
  Android it has rebooted this vendor kernel. There Grok must run through its guarded text
  wrapper: an ELF `grok` on `PATH` is refused.
- Before each launch, including a resume, the guarded executable runs
  `grok inspect --json` in the same directory and environment. The turn proceeds
  only if the hook list is empty or every entry is explicitly disabled. Waiting
  for folder trust alone is insufficient. Inspection times out after 20 seconds
  or `CONSENSUS_TIMEOUT`, whichever is shorter. Configuration may still change
  between inspection and launch.
- `--deny` rules for `Read`, `Grep` and `Glob` on the consensus state root, on
  `~/.grok/auth*`, `~/.grok/agent-host/**`, `~/.grok/sessions/**`, `~/.claude/projects/**`,
  `~/.codex/sessions/**`, `~/.config/cursor/auth*`, `~/.cursor/auth*`, `~/.cursor/chats/**`, `~/.cursor/projects/**`,
  `~/Library/Application Support/Cursor/**` and the logins of
  the other harnesses (`~/.claude/.credentials.json`, `~/.claude.json`, `~/.codex/auth*`,
  `~/.gemini/antigravity-cli/**`). Shell rules deny `git push`, `git remote`,
  `git fetch` and
  any command containing `consult.py`; `MCPTool(*)` is denied too. A state root or
  home path containing rule syntax (`*?[](),\`) is refused. Rules name resolved
  paths: Grok does not resolve symlinks in rule text, so a rule written through a
  symlinked `HOME` or state root would never deny reads through the resolved path.
  When Grok is either driver or counterpart, the resolved checkout and state root
  must be separate.
  A checkout inside the state root would itself be covered by the read denials.
- Run files are read from a fresh read-only staging copy. It holds the context, the pinned
  sources the phase allows and the earlier execution ledgers. After the turn consensus
  rejects a copy that was changed, or replaced by a symlink, FIFO or other special file,
  and removes it.
- Staging and writable verification scratch are separate directories, both outside the
  checkout and the state root.
- `CONSENSUS_COUNTERPART=<state root>` makes a `consult.py` started inside the turn
  refuse `new`, `findings`, `supply`, `assess`, `register`, `ask`, `review` and `accept` on that
  state root. Existing runs are checked by resolved path even if the child has
  a different `XDG_STATE_HOME`. The skill stays visible to Grok through `~/.agents/skills`, so the
  prompt also says not to use it.
- A turn fails if stderr says a `--tools`/`--disallowed-tools` entry names no tool
  (Grok then drops the allowlist). It also fails on any tool call outside the turn's
  profile, including subagents, edits, web, MCP, `list_dir`, `search_tool`,
  `use_tool` or a shell on a read-only turn.
- The adapter makes the selected launcher path absolute before changing directories.
  Hook inspection and the turn use that same path even with relative `PATH` entries.

Shell `--deny` rules match command text statically. On verified turns they are
defence in depth, not containment. The repository tripwire and the staged-copy hash
check stay the integrity checks. Processes running as the same user can still
read concurrent staging copies. A draft that mentions `consult.py`
makes the validator's heredoc match the `consult.py` deny rule. Grok then replies
without the self-check, and the engine still validates the answer.

## Verification capture

Grok's `shellToolCall` events are correlated by `call_id`. Only `success` (exit 0)
or `failure` with an integer `exitCode` and `isBackground: false` is a completed
command, provided it was not aborted. A foreground abort is `uncompleted` even
when the exit code is `-1`. The ledger retains `aborted` and `abortReason` when
supplied and records a capture limitation. A background command (including a foreground one moved there by its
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
CONSENSUS_GROK=1 agent-check --timeout 5400 --blocked-exit 125 -- python3 -B -m unittest tests.test_grok_gates -v
```

An opted-in run fails if the guarded launcher is unavailable. The gates cover

- the model gate: an unset model, `auto-smart` and a pinned model with
  `CONSENSUS_GROK_EFFORT=low`, and the warning on every surface;
- the invalid-answer rate over `CONSENSUS_GROK_REPEAT` plan runs (positive integer,
  default 3). Each run must produce one valid verdict. Saved rejections count
  even after a successful retry.
- a prompted blind review of committed and untracked seeded bugs;
- a verified turn with a policy denial for the exact protected `cat` command, a
  successful read of a separate repository token, a background `sleep` earning
  no credit and a denied `consult.py` command.
- a read-only turn in which `read_file` is denied on the state root and every protected
  home path, and `grep` is denied or finds nothing under the state root and
  `.claude/projects`, while a repository control succeeds. An empty `grep` result alone
  cannot show why nothing matched;
- Grok driving `consult.py new` with Claude, Codex and Antigravity;
- unchanged digests of `~/.grok/auth.json`, `config.toml` and
  `trusted_folders.toml`.

Every gate but the model gate pins the model from `CONSENSUS_GROK_GATE_MODEL` (default
`grok-4.6`) and ignores your `CONSENSUS_GROK_MODEL`. The pin keeps the tests reproducible.
It is not a recommendation for runs.
