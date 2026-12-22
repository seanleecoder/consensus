# Verification

## Verification-enabled discussions

After both inventories, `--verify` explicitly starts a checking phase in the existing
counterpart session, superseding the native review's finder/no-verify instructions.
Claude/Codex respond uses this same contract from its first independent `assess`
onward. Claude receives Bash plus Read/Grep/Glob. Codex keeps its shell.
In an explicitly opted-in `respond --with antigravity --static-only` run, both
assessment and review use only `static` and `blocked` with the same prerequisite
and blocked-agreement rules. In `--verify` runs on a
qualified Termux or macOS runtime, Antigravity requests bounded Git history and
Python unittest probes, and on macOS single Jest or Vitest tests. The
consensus-owned runner executes them and captures their results. Git history
supplies static evidence. A successful source read alone earns no execution
credit. See the
adapter documentation for [Termux](../docs/antigravity.md#native-termux-verification)
and [macOS](../docs/antigravity.md#native-macos-verification).
Each verified counterpart answer
must add `check`: `executed`, `static` or `blocked`, for every registered ID, including
later additions. Inspect runtime/platform support, reachable inputs/callers, changed-code
causation, intentional behavior and duplicates. Prefer a bounded probe for runtime claims;
rerun the driver's quoted probe when useful. Static evidence needs source locations and
a causal trace; executable evidence needs exact commands, cwd/runtime, expected versus
observed output and exit status. Do not force every issue into a runnable reproduction.

Denials, missing dependencies and command startup failures are `blocked`, never a
refutation. Name the missing tool, variable or prerequisite when known, distinguishing
known absence from an undiagnosed failure. A missing prerequisite blocks a *material* claim
only when static evidence leaves its outcome open; independent static evidence can still
settle a different claim (one that only asks for optional coverage, say) or justify a
scope decision, judged by the merge-blocking bar with `check=static`. The label states
what the evidence establishes about that claim's outcome: `static` when a source trace
settles it, `blocked` when a missing prerequisite leaves it open, even if the evidence
offered is a static trace of the surrounding code.
From review format 11 and respond format 12, every verified item and assessment also
carries `unresolved_prerequisite`: the missing prerequisite that leaves that item's
outcome open, or `""` when the evidence settles it. The script rejects an answer
whose field and label disagree (named exactly when `check=blocked`) or that closes a
blocked item `fixed` or `refuted`; the rejection uses no round, keeps the raw answer
and sends a fixed retry hint. Shape and coverage errors are reported first.
Assessment then collects prerequisite, closure or relationship problems and
execution claims without a recognized completed command into one rejection
with the applicable hints. The live gate excludes unsupported execution from
either kind of single-defect correction.
Blocked checks can agree only when **both retain**,
the driver uses a **discuss** thread and the counterpart **approves its wording**. That
wording must explain the limitation; the script checks the observable combination, not
the meaning of prose. Blocked withdrawals are incomplete. Withdraw duplicates or out-of-scope
claims with independent static evidence and `check=static`.

`PYTHONDONTWRITEBYTECODE=1` is set. Use the supplied writable system scratch directory
outside the repository for fixtures/output. A test needing tree or git writes must use
a disposable copy or report the restriction; there is no automatic copy service.
Pass `-B` explicitly to Python, including with `-I`/`-E`, which ignore the environment
variable and can otherwise write bytecode into the reviewed tree.
Claude receives only the `HARNESS_ENV` allowlist in
[`consensus_core/config.py`](../consensus_core/config.py) and protocol settings; Codex
inherits the driver environment. Missing project variables or toolchain setup can block
Claude. Do not copy credentials or `BUN_OPTIONS` across to overcome that restriction.

`RUN/executions/NNN/` holds raw NDJSON and a normalized command ledger, hash-pinned in
state and bound to the frozen source, provider and session. Metadata absent from a native
event stays absent (Claude success may omit exit status). Bash results and denials are
correlated by tool_use_id; StructuredOutput is not Bash. Requests, denials and transport
errors do not count as completed execution; completed nonzero tests do. Background
launches grant no completion credit; use a foreground probe.
Claude's informational `tool_progress` heartbeats are accepted only with `heartbeat=true`,
`tool_name=Bash`, a known Bash `parent_tool_use_id`, a synthetic
`<parent>-heartbeat-N` tool ID and finite nonnegative numeric elapsed time (not boolean).
They grant no completion credit; malformed progress and unknown parents remain capture
limitations. Extra envelope fields are allowed; session validation still applies.
Codex 0.179.0 wraps each shell command in a bare `tool_call` marker pair: exactly
`{type, item}` on `item.started`/`item.completed`, with `item` exactly `{id, type: tool_call,
tool: exec}` and a nonblank string id. Markers grant no credit. A marker that is
started twice, completed without a start, never completed or wraps no `command_execution`
becomes a capture limitation. Each marker must be assignable to a distinct command ID
observed while it was open. Overlap is allowed, but an unrelated command cannot make up
for two markers that both saw only the same command. Any other `tool_call` shape also
limits capture. Work hidden inside a wrapped command is not in the stream. The Seatbelt
profile and the snapshot tripwire remain the integrity boundary.
Claude's native nonzero error wrapper supplies its exit code. Successful stdout beginning
with `Exit code N` remains ordinary output with missing exit metadata left unset. The reusable
history includes verified `ask` and `review` turns, including a turn whose final decision
was invalid. Current commands appear under each answer and in its valid round record;
`status`, `outcome.md` and later prompts show/link cumulative evidence. Failed attempts'
raw output is also retained; they never add reusable commands.

An `executed` classification with no recognized completed command in this cumulative
history is incomplete. This catches claims with no observed execution; a command count
does **not** attest each candidate's truth or relevance. External runtimes/dependencies
are not frozen: keep runtime/prerequisite evidence and recheck when they change.
Unknown capture formats are visibly incomplete and do not supply execution credit;
malformed/truncated streams fail the turn. Re-run the committed live gate after either
Claude or Codex updates, before relying on capture:

```bash
CONSENSUS_VERIFY=1 agent-check --timeout 5400 -- python3 -B -m unittest tests.test_consensus_verify_gates -v
```

The module outlasts agent-check's default 900 s deadline. Each case declares its
prerequisites (`REQUIRES`): native discovery and the full follow-up need both CLIs,
the other cases only their counterpart; a missing one fails that case as `BLOCKED`,
never a pass. Every attempt (case, outcome, duration, model/effort settings, the
consult verb in flight on failure) is appended to `attempts.jsonl` beside
`runtime.json` in the printed artifact directory.

The Claude heartbeat gate must observe progress during a bounded foreground command;
absence is a failure, not a pass. It identifies its probe by command text and a per-run
output token and requires that command's own heartbeat and terminal result; other
commands the model runs are recorded as diagnostics, not failures. Historical hash-pinned ledgers are never rewritten.
An open run affected by unsupported heartbeats may recover with a new clean captured
turn on the same frozen source/session; failed or retired runs, or changed source,
require a new run. Keep executed evidence classified honestly rather than relabeling
it static to bypass capture validation.

Shell access permits indirect writes on platforms without enforced CLI sandboxing.
On macOS, verified Codex turns use an inline Seatbelt `consensus_verify` profile
(read-only repository/worktree/runtime roots, writable scratch only, global/system
Git config disabled, network disabled); Claude's Darwin Seatbelt `sandbox` block is
held back because Claude Code's sandbox startup creates `.git` subdirectories in
fresh repositories and trips the integrity snapshot, so verified Claude Bash
remains unrestricted on macOS (Darwin file-tool `permissions.deny` rules on
`Read`/`Grep`/`Glob` cover current-run and sibling-run sensitive files including
`plan.r*.md`, and fail before launch on unrepresentable state-path characters),
and on macOS Grok uses its built-in `--sandbox read-only` Seatbelt profile
(writable scratch via `TMPDIR`, denied repo/`.git` writes, no network) alongside
`--deny` rules and staging (Linux and Termux keep `GROK_SANDBOX=off`). The post-turn snapshot
tripwire always runs as an independent check; gitignored/external files and escaped
process groups remain outside it. Codex's read-only setting is not enforced on Termux.


## Runtime recovery and bounded checks

Run the documented check via the explicit `agent-check -- COMMAND ARGUMENTS`
wrapper before treating the known Termux Node/interpreter startup faults as
irreparable. Preserve exit status, name missing prerequisites and keep scratch
outside Git. Do not copy credentials or BUN_OPTIONS into a restricted environment.
A native stage whose launch cannot receive custom guidance or run a check keeps
that limitation: recover in the subsequent authorized verification phase. Never
append instructions to Codex --base review or expand Claude native shell access.

Use one bounded discriminating probe for related claims where possible. Reuse
relevant captured same-run evidence for wording-only rounds, while retaining the
counterpart's freedom to challenge relevance or rerun. Broaden tests for remaining
integration uncertainty. A reference is evidence access, not proof of per-ID truth.
