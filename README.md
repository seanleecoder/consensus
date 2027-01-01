# consensus

A skill that lets Claude Code and Codex agree **before** anything is implemented
or posted: review findings, follow-up reviews after fixes and replies, supplied
findings, an implementation plan, or an investigation of a cause or a decision.
Start it from either CLI in words ("get consensus with Codex on …"). Your harness drives; the
other one is called headless through `consult.py`, resumes the same thread each
round, and answers every item with agree, object or add. A run ends in a
**report**, never an implementation. Protocol, guarantees and limits:
[`SKILL.md`](SKILL.md) and [`references/`](references/); the merge verdict and
chain budget: [`references/merge-verdict.md`](references/merge-verdict.md).

This repository is the skill directory itself: the harnesses link to its root.

**Support status**

| Counterpart | Modes | Status |
|---|---|---|
| Claude Code ↔ Codex | review, respond, plan, investigate | Supported |
| Antigravity (`agy`) | plan, investigate and review; respond and `--verify` on macOS arm64; and explicit `--driver antigravity --with claude\|codex\|grok` across all modes (headless `agy` for discovery only) | Experimental ([docs](docs/antigravity.md)) |
| Grok Build (`grok`) | plan, investigate, review (plain or `--verify`) and respond, as counterpart or driver; blind reviews are always prompted | Experimental ([live gates](docs/grok.md#live-gates)) |
| Cursor CLI (`cursor-agent`) | plan, investigate, review (plain or `--verify`) and respond, as counterpart or driver, with native Bugbot and Security Review | Experimental, temporary ([docs](docs/cursor.md)) |

## Requirements

- Python 3.11+ and Git on Linux, macOS or Android (Termux). Development and the
  live gates run on Termux; the offline suite also runs in CI on Linux, and on
  macOS (Apple Silicon) for changes to Mac-only code.
- [agent-check](https://github.com/seanleecoder/agent-check), a separate
  repository: its `lib/` provides `check_env` and `procgroup`,
  and its wrapper runs verification commands. It is a dependency, not vendored.
- The CLIs you pair, installed and logged in: `claude` (Claude Code) and
  `codex` (Codex CLI); optionally `agy` (Antigravity), `grok` (Grok Build) and
  `cursor-agent` (Cursor CLI). See [Supported CLI versions](#supported-cli-versions).

## Install

Clone both repositories side by side, in any directory you like:

```bash
git clone --branch v0.3.0 https://github.com/seanleecoder/agent-check.git
git clone --branch v0.3.0 https://github.com/seanleecoder/consensus.git
python3 -B agent-check/install-checks.py    # installs the agent-check command in ~/.local/bin
python3 -B consensus/tools/install.py       # links agent-check into consensus, then the skill
```

`tools/install.py` links agent-check as `agent-check` at this repository's root
(gitignored; `AGENT_CHECK_ROOT` names another checkout, default the sibling
`../agent-check`), then links the repository as the `consensus` skill:

| Harness | Link |
|---|---|
| Claude Code | `~/.claude/skills/consensus` |
| Codex, Cursor CLI | `~/.agents/skills/consensus` |
| Grok Build, when `~/.grok` exists | `~/.grok/skills/consensus` |
| Antigravity, when agent-config's plugin is registered | `~/.gemini/config/plugins/agent-config/skills/consensus` |

It refuses to replace any existing entry it does not recognise, before changing
anything. Links run the checkout in place, so an update needs no reinstall: read the
[changelog](CHANGELOG.md), then run `git -C consensus fetch --tags` and check out the new tag.

CI tests consensus against the agent-check release named above, pinned in
`.github/workflows/tests.yml`. Consensus refuses an agent-check older than 0.2.0. When the
[changelog](CHANGELOG.md) names a newer one, run `git -C agent-check fetch --tags` and check
out that tag.

To check the install, open a session in any Git repository and ask for
"consensus with Codex on a plan to …" (from Claude Code) or "… with Claude"
(from Codex). From a shell, `python3 -I -B ~/.claude/skills/consensus/consult.py list </dev/null`
lists past runs without calling a model.

### Uninstall

```bash
python3 -B consensus/tools/install.py --uninstall
```

Run it from the checkout that installed. It removes the links that still point
at this checkout and leaves anything else alone. Then:

1. If you installed the optional `cs` command, [remove it](docs/mobile.md#remove-cs).
2. Unless you use agent-check elsewhere, uninstall it as its README explains, then delete its
   checkout.
3. Delete the consensus checkout, and `~/.local/state/consensus`, which holds only the
   installer's lock file and leftovers of v0.1.0. If you used v0.1.0 with `XDG_STATE_HOME` set,
   also delete `$XDG_STATE_HOME/consensus/agy-qualification`.
4. If you want, delete the run archive (below). It holds all your past runs.

## What a run sends, keeps and costs

- **Every exchange is a real model call** on the account each CLI is logged in
  to, billed or counted against that account's quota. A plan/investigate run is a
  blind round plus up to 3 review rounds. Review and discovery-enabled follow-up
  run two independent reviews and inventories. Review/respond allow up to 6
  rounds and retries of invalid answers.
- **Time.** Each provider turn is bounded by `CONSENSUS_TIMEOUT` (default 900 s);
  `findings` makes two such turns, so one call can take over 30 minutes. The timeout
  counts time the device is awake: on Android a sleeping phone stretches a turn by
  wall clock (hold `termux-wake-lock` for long runs).
- **Leave the repository alone during a turn.** An edit, commit, `git fetch` or `git pull`
  aborts the run, also from another session or an editor that fetches automatically. A
  commit or fetch in a linked worktree counts too. Work in a separate clone meanwhile.
- **What the counterpart sees.** Its prompt includes the plan or proposal, the
  repository's Git status and diff for the run's scope, a list of checkout
  files, and any supplied review threads. It can read files in the repository
  (and paths you grant with `--read` for Antigravity) with its own tools, and
  that content goes to its provider.
- **What it may run.** Codex runs with `sandbox_mode="read-only"` and
  `approval_policy="never"` (on macOS, verified turns switch to an inline
  Seatbelt `consensus_verify` profile with read-only repository/worktree/runtime
  roots, a writable scratch directory outside the checkout, global/system Git
  config disabled, and network disabled) and inherits your environment; Codex's
  own shell-environment policy decides which variables its commands see. On
  Termux that sandbox is **not enforced**. Claude runs with
  `--permission-mode dontAsk`, an allowlisted environment, no hooks, MCP or
  memory, and read-only tools — except in blind `/code-review` (git/ls
  allowlist) and verified discussions (`review --verify`, Claude/Codex
  `respond`), where it receives unrestricted Bash. On macOS, Claude keeps
  file-tool `permissions.deny` rules (`Read`, `Grep`, `Glob`) blocking
  `state_root/**` on `/code-review` and both current-run and sibling-run
  sensitive artifacts (including `plan.r*.md`, `proposal*.json`, `state.json`,
  transcripts and outcomes) on other turns, failing before launch if the state
  path contains characters Claude's permission-pattern parser cannot safely
  represent (`?`, `\`, `(`, `)`). These file-tool rules do not confine verified
  Bash: Claude's native Seatbelt `sandbox` block remains held back because
  Claude Code's sandbox startup creates `.git` subdirectories in fresh
  repositories and trips the integrity snapshot. On macOS, Grok runs under its
  built-in `--sandbox read-only` Seatbelt profile (`GROK_SANDBOX=read-only`,
  writable scratch via `TMPDIR`, denied repository/`.git` writes, network
  disabled) alongside deny rules and staging; on Linux and Termux, Grok stays
  on `GROK_SANDBOX=off` (Android requires the guarded text wrapper and refuses
  the ELF binary). Cursor runs with its own sandbox off, on macOS too, in an empty directory with a private
  home ([docs](docs/cursor.md#isolation)). In every mode
  `consult.py` hashes the repository before and after each turn and aborts the
  run if anything changed; this detects changes, it does not contain them
  ([troubleshooting](references/troubleshooting.md)). Do not run it on a
  repository or machine you would not let either harness work on unattended.
- **What is kept locally.** Each run directory (below) keeps prompts, answers,
  raw provider output, captured command output and copies of supplied sources,
  with owner-only permissions. Nothing is pruned automatically. Each CLI also
  keeps its own session transcripts (for example `~/.claude/projects/`,
  `~/.codex/sessions/`).

## Configuration

| Variable | Effect |
|---|---|
| `CONSENSUS_TIMEOUT` | Seconds per provider turn. Unset or empty uses 900. |
| `CONSENSUS_CLAUDE_MODEL`, `CONSENSUS_CODEX_MODEL`, `CONSENSUS_AGY_MODEL`, `CONSENSUS_GROK_MODEL`, `CONSENSUS_CURSOR_MODEL` | Optional model passed as `--model` to that CLI; unset uses the CLI's default, for Cursor the model and effort selected in it. A Grok or Cursor run on an auto router (`auto-smart`) warns: the router picks the model per request. |
| `CONSENSUS_CLAUDE_EFFORT`, `CONSENSUS_CODEX_EFFORT`, `CONSENSUS_GROK_EFFORT` | Optional effort level (`low`, `medium`, `high`, …): Claude and Grok `--effort`, Codex `model_reasoning_effort`. Antigravity and Cursor encode effort in their model names; without `CONSENSUS_CURSOR_MODEL`, Cursor turns also keep the effort selected in Cursor. |
| `XDG_STATE_HOME` | Parent of the run archive (default `~/.local/state`). |
| `AGENT_CHECK_ROOT` | agent-check checkout for `tools/install.py` (default `../agent-check`). |

## Runs and the archive

Every run lives under `$XDG_STATE_HOME/agent-config/consensus/` (default
`~/.local/state/agent-config/consensus/`). The `agent-config` segment is a
historical name kept so existing archives stay in place; nothing else from
agent-config is needed. Completed runs are never rewritten;
`consult.py list` summarises them. Runs from older formats stay as plain files. Delete a run directory to discard it.

On a phone, use [the mobile prompt reference](docs/mobile.md) and run
`python3 -I -B tools/dashboard.py` for a narrow snapshot of recent runs.
It omits titles, paths and failure messages that can appear in `list`.

These read-only tools make no model calls.

```bash
python3 -I -B consult.py status RUN --chain            # archived review chain and current applicability
python3 -I -B consult.py status RUN --timing           # provider attempts and timeouts without message text
python3 -I -B tools/replay.py --run RUN                 # pins, ledgers, telemetry
python3 -I -B tools/replay.py --corpus tests/fixtures/consensus/acceptance.json
```

## Supported CLI versions

The adapters depend on specific CLI flags and JSON event shapes (for example
`claude --json-schema`, `codex exec --output-schema`, `codex exec review --base`,
`agy --json-schema`). These are the versions last tested. Since v0.2.0,
only the Cursor gates on macOS and two Antigravity checks on Termux were run:

| CLI | Version |
|---|---|
| Claude Code | 2.1.332 (Termux live gates); 2.1.353 (macOS arm64 full live gates, `haiku` low) |
| Codex CLI | 0.172.0 (Termux live gates); 0.179.0 (macOS arm64 full live gates under Seatbelt `consensus_verify`, `gpt-6-luna` medium, plus `CodexCapture`) |
| Antigravity | 1.5.25 for read-only mode; macOS `agy 1.6.0` read-only driver/counterpart observed, macOS `agy 1.6.2` `--verify` gates passed for all three workflows (`gemini-4-hydrogen-low`); 1.6.7 on Termux for the review answer schemas and one review exchange only |
| Grok Build | 2.0.13 (offline fixture baseline); macOS `2.0.25` verified under built-in `--sandbox read-only` |
| Cursor CLI | 2026.12.23 (Termux live gates; macOS arm64 full live gates, `composer-2.5`) |

Newer versions are not blocked; each run records the CLI it used.
On macOS, Codex's verified inline Seatbelt profile and
Grok's built-in `--sandbox read-only` profile are active, while Claude's Darwin
Seatbelt block (`.git` startup directory creation) remains held back until gated.

A CLI update that changes these surfaces makes a call fail with a `consult:`
error. Run the [live gates](CONTRIBUTING.md) or report the failure with the CLI version.

## Contributing, security, license

- Tests, live gates and maintainer rules: [CONTRIBUTING.md](CONTRIBUTING.md).
- Report vulnerabilities privately: [SECURITY.md](SECURITY.md).
- History: [CHANGELOG.md](CHANGELOG.md).
- License: [MIT](LICENSE).
