# Cursor CLI as a consensus provider

**Experimental, and meant to be temporary.** The legacy Cursor CLI (`cursor-agent`) can be the
counterpart in every mode and can drive every mode. It is here for accounts that cannot use
[Grok Build](grok.md) yet; see [Removing it](#removing-it). The adapter was developed against
`cursor-agent` 2026.12.23 on Termux; the live gates also passed with that version on macOS arm64.

```sh
# Claude Code or Codex driving, Cursor as counterpart:
python3 -I -B ~/.claude/skills/consensus/consult.py new --mode review --with cursor --base origin/main \
  --title "Review" </dev/null
# Cursor driving (CURSOR_CONVERSATION_ID identifies it); --with is always explicit:
python3 -I -B ~/.agents/skills/consensus/consult.py new --mode plan --with codex --title "Plan" </dev/null
```

## Native review

The first `findings` turn sends one message with Cursor's own two review commands:

```text
/review-bugbot and /review-security: run both reviews on the branch changes in the repository at REPO, with commit SHA as the base branch.
```

Without a base it asks for `only the uncommitted changes`. The review counts as native, like Claude's
`/code-review` and Codex's `review`, and can narrow a follow-up's discovery. Consensus accepts it only when
the event stream proves that

- Bugbot and Security Review each ran exactly once, in the foreground, on exactly this repository and base;
- both returned a report, and neither opened with "could not …". "The diff is empty" is accepted only when
  local Git agrees that there is nothing to review;
- the main agent changed neither reviewer's prompt, and besides starting them only read, searched or looked up
  tools.

An added `Custom Instructions:` line is refused even when it sounds harmless: recorded ones told Security Review
not to look for vulnerabilities.

The selected model starts the reviewers, and some models avoid Security Review. GPT-6.3 Astra High added such
a line in three of five recorded reviews. When the prompt asked it not to, it did not start Security Review in any
of eight. Consensus refuses these reviews; Auto Intelligence completed one, and Gemini Neon High all four of its
reviews of tiny test repositories.

A review refused for an added instruction or a missing reviewer names the model and leaves the run as it was: no
report is kept and no selection saved. To repeat it in the same run, select another model in Cursor and run the same
`findings` command again, or name one for that command only:

```sh
CONSENSUS_CURSOR_MODEL=MODEL python3 -I -B consult.py findings RUN --side SIDE </dev/null
```

The variable then covers both turns of the command, the review and the inventory of its findings. The first later
turn without it takes the selection that Cursor has at that time.

`sources/<side>-review.md` holds both full reports, not the main agent's summary. The
wording matters. A prompt with `Full Repository Path:` or `Diff:` lines makes `/review-bugbot` take itself
for the reviewer, and Bugbot never runs. A checkout with its own skill or command named `review-bugbot` or
`review-security` replaces Cursor's, so consensus refuses to review it with Cursor.

## Model selection

Leave `CONSENSUS_CURSOR_MODEL` unset: turns then use the model selected in Cursor, with its effort, context
size, fast and max mode. Consensus reads the selection from Cursor's own `cli-config.json`, in
`CURSOR_CONFIG_DIR`, `$XDG_CONFIG_HOME/cursor` or `~/.cursor`, whichever Cursor itself would use. Without a
selection there, Cursor uses the account's default.

- The first completed turn fixes the choice for its side of the run. A selection changed later applies to the
  next run.
- `CONSENSUS_CURSOR_MODEL` replaces the selection, and nothing of it is copied. Effort is part of Cursor's
  model names, so there is no effort variable. A turn with the variable does not change the side's saved
  selection: a later turn without it uses that one again.
- A side whose turns without the variable are older than this feature stays on the account's default, which those
  turns used.
- A file that is damaged or has another shape than expected stops the turn before it starts Cursor. So does a
  damaged saved selection in `state.json`: name a model with the variable, or start a new run.
- The private configuration that consensus generates from the selection must stay within 1 MiB, like the file it
  reads. A larger one stops the turn before it starts Cursor.
- Cursor silently runs its default when it no longer offers the selected model. The run then warns, with the
  selection and the model that ran. A max mode that Cursor changed counts as replaced too.
- The selection can be an auto router, which picks a model per request. The run then warns once, as
  [for Grok](grok.md#model-selection).

`state.json` records for every turn in `cursor_models` the `model` that Cursor reported, the `selection` it was
given, and `replaced` when it did not use that selection. Turns without the variable also record `settings`, the
copied keys, from which later turns take the side's selection. Bugbot and Security Review can use other models
inside; Cursor decides that and does not report it.

## Isolation

- **Fixed directories.** Each side of a run has `RUN/cursor/<side>/{cwd,config,home}`. Cursor files a chat
  under its config directory and working directory, and it reports success for a session it cannot find.
  So both stay the same for the whole run, and before each resume consensus checks that the chat is stored.
- **Empty working directory.** The repository is added with `--add-dir`, so that the checkout's hooks and
  rules do not load. The consensus state root must be outside every Git checkout.
- **Private configuration.** It holds the run's permissions and, from the user's `cli-config.json`, only the
  model selection. Cursor replaces a configuration that it cannot load by its defaults, without the run's
  permissions. So the copied values are checked first, and a run where this happened is retired, also
  when that turn failed, timed out or was cancelled.
- **Private home.** Headless Cursor runs the user's Cursor and Claude Code hooks. During a turn `HOME`
  holds links to everything in the real home except `.claude`, `.claude.json`, `.cursor`, `.agents`,
  `.codex` and `.grok`. The links are removed when the turn ends.
- **Permissions.** Reads of the state root, of login files and of other harnesses' transcripts are denied,
  as are all edits and MCP tools. Only verified turns have a shell. Their `Shell` rules deny
  `git push`, `git remote`, `git fetch` and any command containing `consult.py`. Rules match command text
  only: a shell `cat` can still read a denied path, and a shell command can still write to the repository.
  The repository tripwire is the integrity check. This also holds on macOS, where verified Codex and Grok turns
  run under a Seatbelt profile: Cursor's own sandbox stays off, and nothing else confines its shell.
- **`--force` on verified turns.** Without it a headless Cursor refuses every command that redirects input
  or output. Deny rules still win.
- **Login on macOS.** Cursor keeps its login in the Keychain, which it finds through the linked `~/Library`. A
  login stored in a file (`AGENT_CLI_CREDENTIAL_STORE=file`) is not passed on to turns.
- **Environment.** Turns receive the same allowlisted environment as Claude and Grok turns.
- Run files are read from a staged read-only copy, and answers are prompted and validated, both
  [as for Grok](grok.md#what-differs-from-claude-code-and-codex).

## Verification capture

`shellToolCall` events are read [as for Grok](grok.md#verification-capture). Cursor's shell starts in the empty
directory, so one plain leading `cd DIR &&` is ignored when the self-check command is recognized. A command
that moves to the background, for example at its timeout, earns no credit.

## Termux

`cursor-agent` on `PATH` must be a wrapper script whose last command is `exec INTERPRETER … seccomp-exec.py …`,
with no other `exec` and no `index.js` before it. Cursor's own launcher is a script too, but without that
guard its Landlock sandbox can reboot the phone. Consensus refuses anything else on Android. The check
catches mistakes; it does not prove that a script is safe.

### Resume on Termux

Cursor's bundle keeps a fallback directory under `/tmp`, which Termux does not have, so `--resume` fails with
an error that names `/tmp`. Set the constant in the installed `index.js` to Termux's own temporary directory,
keep the original file, and repeat this after every Cursor update.

## Live gates

`CONSENSUS_CURSOR=1` runs `tests.test_cursor_gates` (billed). Hold `termux-wake-lock` on Android:

```bash
CONSENSUS_CURSOR=1 agent-check --timeout 1800 --blocked-exit 125 -- python3 -B -m unittest tests.test_cursor_gates -v
```

They cover a plan verdict and a resumed question, a native review of seeded bugs with and without a base, the
permissions and capture of a verified turn, Cursor driving `consult.py new`, the model selected in Cursor on a
first and a resumed turn, and unchanged digests of the user's own Cursor files. Except for the selection test,
which needs a specific model selected in Cursor, the model is `CONSENSUS_CURSOR_GATE_MODEL` (default
`composer-2.5`). That is a pin for the tests, not a recommendation for runs.

## Removing it

Delete `consensus_core/cursor.py`, this file, `tests/test_cursor.py` and `tests/test_cursor_gates.py`. Then
remove what `grep -rni cursor` still finds in `consensus_core/`, `tests/` and the other docs, except Grok's own mentions:
its Cursor login, the `GROK_CURSOR_*` settings and the denied `~/.cursor` and `~/.config/cursor` paths.
Runs that used Cursor then no longer open, like runs of any removed format.
