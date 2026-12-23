# consensus

A skill that lets Claude Code and Codex agree **before** anything is implemented
or posted: review findings, follow-up reviews after fixes and replies, supplied
findings, an implementation plan, or the next debugging experiment. Start it from
either CLI in words ("get consensus with Codex on …"). Your harness drives; the
other one is called headless through `consult.py`, resumes the same thread each
round, and answers every item with agree, object or add. A run ends in a
**report**, never an implementation. Protocol, guarantees and limits:
[`SKILL.md`](SKILL.md) and [`references/`](references/); the merge verdict and
chain budget: [`references/merge-verdict.md`](references/merge-verdict.md).

This repository is the skill directory itself: the harnesses link to its root.

**Support status**

| Counterpart | Modes | Status |
|---|---|---|
| Claude Code ↔ Codex | review, respond, plan, debug | Supported |
| Antigravity (`agy`) | plan, debug, review, static-only respond, explicit verification on macOS arm64 and qualified Termux runtimes, and explicit `--driver antigravity --with claude\|codex\|grok` across all modes (headless `agy` for discovery only) | Experimental ([docs](docs/antigravity.md)) |
| Grok Build (`grok`) | plan, debug, review (plain or `--verify`) and respond, as counterpart or driver; blind reviews are always prompted | Experimental ([live gates](docs/grok.md#live-gates)) |

## Requirements

- Python 3.11+ and Git on Linux, macOS or Android (Termux). Development and the
  live gates run on Termux; the offline suite also runs in CI on Linux, and on
  macOS (Apple Silicon) for Mac-only code and before a release.
- [agent-check](https://github.com/seanleecoder/agent-check), a separate
  repository: its `lib/` provides `check_env` and `procgroup`,
  and its wrapper runs verification commands. It is a dependency, not vendored.
- The CLIs you pair, installed and logged in: `claude` (Claude Code) and
  `codex` (Codex CLI); optionally `agy`. See [Supported CLI versions](#supported-cli-versions).

## Install

Clone both repositories side by side, in any directory you like:

```bash
git clone https://github.com/seanleecoder/agent-check.git
git clone https://github.com/seanleecoder/consensus.git
python3 -B agent-check/install-checks.py    # installs the agent-check command in ~/.local/bin
python3 -B consensus/tools/install.py       # links agent-check into consensus, then the skill
```

`tools/install.py` links agent-check as `agent-check` at this repository's root
(gitignored; `AGENT_CHECK_ROOT` names another checkout, default the sibling
`../agent-check`), then links the repository as the `consensus` skill:

| Harness | Link |
|---|---|
| Claude Code | `~/.claude/skills/consensus` |
| Codex | `~/.agents/skills/consensus` |

It refuses to replace any existing entry it does not recognise, before changing
anything. Links run the checkout in place: a `git pull` needs no reinstall. Pull
both repositories together; a consensus revision is tested against the
agent-check `main` of the same date (see [CHANGELOG.md](CHANGELOG.md)). CI pins
the agent-check commit it tests against in `.github/workflows/tests.yml`.

To check the install, open a session in any Git repository and ask for
"consensus with Codex on a plan to …" (from Claude Code) or "… with Claude"
(from Codex). From a shell, `python3 -I -B ~/.claude/skills/consensus/consult.py list </dev/null`
lists past runs without calling a model.

### Uninstall

```bash
python3 -B consensus/tools/install.py --rollback
```

Run it from the checkout that installed. It removes the links that install
created (or restores what they replaced) while they still point at this
checkout, and leaves anything else alone. Then delete the checkouts and, if you
want, the run archive (below). agent-check's README explains how to uninstall
its command.

Upgrading from an older layout in which the skill lived inside agent-config:
see [docs/upgrading-from-agent-config.md](docs/upgrading-from-agent-config.md).

## What a run sends, keeps and costs

- **Every exchange is a real model call** on the account each CLI is logged in
  to, billed or counted against that account's quota. A plan/debug run is a
  blind round plus up to 3 review rounds. Review and discovery-enabled follow-up
  run two independent reviews and inventories. Review/respond allow up to 6
  rounds and retries of invalid answers.
- **Time.** Each provider turn is bounded by `CONSENSUS_TIMEOUT` (default 900 s);
  `findings` makes two such turns, so one call can take over 30 minutes. The timeout
  counts time the device is awake: on Android a sleeping phone stretches a turn by
  wall clock (hold `termux-wake-lock` for long runs).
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
  the ELF binary). In every mode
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
| `CONSENSUS_CLAUDE_MODEL`, `CONSENSUS_CODEX_MODEL`, `CONSENSUS_AGY_MODEL`, `CONSENSUS_GROK_MODEL` | Optional model passed as `--model` to that CLI; unset uses the CLI's default. A Grok run on an auto router (`auto-smart`) warns: the router picks the model per request. |
| `CONSENSUS_CLAUDE_EFFORT`, `CONSENSUS_CODEX_EFFORT`, `CONSENSUS_GROK_EFFORT` | Optional effort level (`low`, `medium`, `high`, …): Claude and Grok `--effort`, Codex `model_reasoning_effort`. Antigravity encodes effort in its model names. |
| `XDG_STATE_HOME` | Parent of the run archive (default `~/.local/state`). |
| `AGENT_CHECK_ROOT` | agent-check checkout for `tools/install.py` (default `../agent-check`). |
| `CONSENSUS_PREVENT_IDLE_SLEEP` | Set to `1` on macOS to opt in to process-lifetime idle-sleep prevention (`caffeinate -i -w`) during long gates or `tools/disposable_copy.py`, with cleanup on exit. |

## Runs and the archive

Every run lives under `$XDG_STATE_HOME/agent-config/consensus/` (default
`~/.local/state/agent-config/consensus/`). The `agent-config` segment is a
historical name kept so existing archives stay in place; nothing else from
agent-config is needed. Completed runs are never rewritten and stay readable;
`consult.py list` summarises them. Delete a run directory to discard it.

These read-only tools make no model calls. By default, `platform_check.py`
probes local provider CLIs with `--version` and `--help`. Pass
`--no-cli-probe` to skip those probes.

```bash
python3 -B tools/platform_check.py --repo .             # host, CLI, scratch and policy readiness
python3 -I -B consult.py status RUN --chain            # archived review chain and current applicability
python3 -I -B consult.py status RUN --timing           # provider attempts and timeouts without message text
python3 -I -B tools/replay.py --run RUN                 # pins, ledgers, telemetry
python3 -I -B tools/replay.py --corpus tests/fixtures/consensus/acceptance.json
python3 -I -B tools/aggregate.py --root ~/.local/state/agent-config/consensus
```

Opt-in disposable copy for write-requiring tests (APFS copy-on-write on macOS
where available, bounded ordinary copy otherwise; bound to `scope_digest`,
cleaned up on exit):

```bash
python3 -B tools/disposable_copy.py --repo . -- COMMAND ARGUMENTS
```

For a local baseline, explicitly select a personal archive cohort:

```bash
python3 -I -B tools/aggregate.py --baseline --run RUN_A --run RUN_B
```

The baseline reports observed attempts, timeouts and summed provider CLI call
seconds (not cost or wall time), plus review scope, overrides and candidate
outcomes by chain and finding root. Chain and root numbers are local to the
report. If a parent archive moved or a recorded repository alias/checkout was later
retired, the baseline can link it when the child's verified pinned parent
snapshot matches the selected parent (exact match for a direct `previous` path,
or a unique selected match when relocated) and the recorded paths are not
incompatible live checkouts. Siblings with matching verified pinned parent
snapshots stay grouped in one fragment across retired aliases without being
promoted to rooted. Missing, ambiguous or unverifiable parents leave fragments,
as do parents available only for legacy telemetry. Recognized older unfinished
runs contribute status and observed call telemetry, not chain or finding counts.

Missing or damaged metadata stays unknown. For attempts, call seconds and
timeouts, cohort and chain totals separate complete (`known`), `partial` and
`unknown` runs. `sum_observed` includes usable data from partial runs, not an
estimate of missing calls. Seconds and timeouts also report `calls_known` and
`calls_unknown` for recorded attempts, including starts with no result. A log
with malformed lines and no usable calls is `malformed`, not `no-call-records`.
Recorded outcomes are measurements, not merge decisions. The report contains
no archive paths or finding text.

Prompt counts are a separate opt-in. Pass only known personal
`prompt_history.jsonl` files from Grok's `sessions` directory:

```bash
python3 -I -B tools/prompt_counts.py --history "$PERSONAL_HISTORY" \
  --since 2026-12-13T13:05:00Z --until 2026-12-15T09:00:00Z
```

Bounds are optional and use `[since, until)`; untimed rows are unknown for a
bounded window. Repeated paths, links to the same file, and byte-identical
sources count once, even if a repeated live file grows between reads.
Unreadable sources and unrecognized or partial rows have separate coverage
counters. Shell rows, consensus boilerplate and explicitly marked headless
rows are distinguished; unmarked rows are ambiguous, not verified human
prompts. The tool doesn't discover histories, read paths with an `agent-host`
component (matched case-insensitively), or print paths or prompt text.

## Supported CLI versions

The adapters depend on specific CLI flags and JSON event shapes (for example
`claude --json-schema`, `codex exec --output-schema`, `codex exec review --base`,
`agy --json-schema`). Developed and tested against:

| CLI | Version |
|---|---|
| Claude Code | 2.1.332 (Termux live gates); 2.1.353 (macOS arm64 full live gates, `haiku` low) |
| Codex CLI | 0.172.0 (Termux live gates); 0.179.0 (macOS arm64 full live gates under Seatbelt `consensus_verify`, `gpt-6-luna` medium, plus `CodexCapture`) |
| Antigravity | 1.5.25 for read-only mode (`AGY_VERIFIED_VERSION` in `consensus_core/config.py`); macOS `agy 1.6.0` read-only driver/counterpart observed, macOS `agy 1.6.2` `--verify` gates passed for all three workflows (`gemini-4-hydrogen-low`) |
| Grok Build | 2.0.13 (offline fixture baseline); macOS `2.0.25` verified under built-in `--sandbox read-only` |

Antigravity builds without matching gate results run labelled unverified,
except that Termux refuses `--verify`. The verification runners have separate workflow qualifications for
exact CLI and runner identities: `AGY_PROBE_QUALIFICATIONS` for Termux, local
receipts only for macOS. Shared
contract changes require separate Termux re-qualification before claiming
renewed device support. On macOS, Codex's verified inline Seatbelt profile and
Grok's built-in `--sandbox read-only` profile are active, while Claude's Darwin
Seatbelt block (`.git` startup directory creation) remains held back until gated.

A CLI update that changes these surfaces makes a call fail with a `consult:`
error. On Termux, [qualify the verified workflow you
need](docs/antigravity.md#live-gates) after updating agy. For other CLI updates,
run the [live gates](CONTRIBUTING.md) or report the failure with the CLI version.

## Contributing, security, license

- Tests, live gates and maintainer rules: [CONTRIBUTING.md](CONTRIBUTING.md).
- Report vulnerabilities privately: [SECURITY.md](SECURITY.md).
- History: [CHANGELOG.md](CHANGELOG.md).
- License: [MIT](LICENSE).
