# Implementation and measurement

`consult.py` is the isolated-mode CLI. Internal modules form a one-way import
graph. Configuration and errors feed the process, storage, integrity and
protocol layers. Provider modules use those layers and capture, sources and
rendering. Registry, reports and orchestration sit above provider dispatch.
`antigravity.py` owns the live Antigravity implementation. `providers.py`
owns counterpart dispatch and the Claude and Codex adapters. Shared helpers
(`check_env`, `harness_config`, `procgroup`) live in agent-check's `lib/`, linked
as `toolkit/agent-check` and put on `sys.path` by `toolkit/lib/agent_check_lib.py`.

Subprocess fixtures copy the entire package, `toolkit/lib` and agent-check's runtime
(helpers and check-guidance template; `agent_check_lib.copy_checkout`).
Mutation helpers locate a unique anchor across actual module sources and fail
when an anchor disappears. Unit mocks patch the module that looks up the
function, including imported helpers used by an adapter.

## Acceptance boundaries

Run focused pure/integration/mutation tests through agent-check after each
extraction or protocol change. Use unittest's `--durations N` report to identify
slow cases. Real cancellation, timeout and heartbeat tests keep their durations;
ordinary coordination should use bounded ready-file/event handshakes.
At coherent boundaries run the canonical offline coordinator and committed
opt-in gates. Missing prerequisites/credits are blocked, never passing. Keep
original exits/counts and distinguish independent judgments from test activity.
Never raise repository default deadlines to disguise test regressions.
Pure validators, command-event normalization and telemetry controls live in
`test_consensus_pure.py`; subprocess lifecycle/mutation contracts live separately.

The 2026-11-02 acceptance measurement needed an explicit longer invocation; the
900-second default target remains unmet. Reproduce that measurement from the repo
root without changing repository defaults:

```sh
agent-check --timeout 3600 --log "$TMPDIR/consensus-offline.log" -- python3 -B - <<'PY'
import functools
import runpy
import sys
sys.path.insert(0, 'toolkit/lib')
import agent_check_lib
import check_run
check_run.run = functools.partial(check_run.run, timeout=1800)
sys.argv = ['toolkit/check-offline.py', '--durations', '15']
runpy.run_path('toolkit/check-offline.py', run_name='__main__')
PY
```

Replay sanitized acceptance cases and matched retained runs with:

```sh
agent-check -- python3 -I -B toolkit/consensus-replay.py --corpus toolkit/tests/fixtures/consensus/acceptance.json
agent-check -- python3 -I -B toolkit/consensus-replay.py --run RUN_A --run RUN_B
```

Retained-run replay takes the existing lock read-only and refuses a busy run
before inspecting its pins. New runs initialize this lock; replay never recreates
a missing lock or rewrites an archive. A run can move to another parent directory
while keeping its generated directory name. Absolute references must still match
that run name, execution turn and ledger filename. Legacy relative ledger paths
use the canonical hash-validated artifact location; their stored bytes remain
unchanged. Corpus acceptance validates proposal preconditions and cannot accept a
round containing additions, valid or malformed.
Respond corpus cases may provide `findings_history` in the same item shape as
`sources/history.json`'s `items`. Both closure validators receive these historical
findings; `history` remains command-execution evidence and cannot be replaced by
findings when granting executed credit. Omitted `findings_history` means `[]`.

Aggregate outcomes across retained review and respond runs with:

```sh
agent-check -- python3 -I -B toolkit/consensus-aggregate.py --root ~/.local/state/agent-config/consensus
```

It validates each run exactly as replay does, under the same read-only lock, and
emits one row per candidate (both sides' last decision, agreement status,
closure, check class) and one timing row per run (calls and phase seconds for
assess, judging, native review and inventory, against candidate count). Every row
identifies its input run by absolute path, including refusals and exclusions;
if absolute identification fails, the refusal uses the original input path. Plan and
debug runs are listed as excluded. Every run it cannot read (busy, missing lock,
unsupported format, not completed, changed pins) is listed with its reason and
counted on stderr; it exits 1 only when no run was read. Timing absent from a
run's telemetry is `null` and labelled `unknown` or `partial`, never zero. Absent
phases remain unknown even when other phases have usable measurements, except
those independently disabled by the run state: review mode cannot run assess,
and respond with explicit `discover=false` cannot run native review or inventory.
Disabled phases are zero and do not affect completeness. Missing legacy discovery
metadata does not establish that discovery was disabled. Missing all applicable
timings still means `unknown`. Its
golden output is `toolkit/tests/fixtures/consensus/aggregate.golden.json`;
regenerate it with `UPDATE_GOLDEN=1` only for an intended format change.

Replay accepts supported completed review/respond archives, including legacy
format-5 respond records, through the shared completed-archive eligibility rule.
Unsupported in-flight formats remain refused, and all registry/source/execution
pins still validate. Successful JSON goes to stdout; failure diagnostics go to
stderr with exit 1, so JSON pipelines preserve the original error.
Detailed status renders original source metadata and anchors for completed
pre-bundle format-5 respond archives without creating bundles or rewriting pins.

Match workflow, pinned code/runtime, source coverage and checks before comparing
latency. Report variance, omissions, blocked classifications, retained wording,
source/reply continuity and missed actionable defects. Historical agreement and
candidate volume are observations, never correctness labels. Synthetic acceptance
cases cover protocol outcomes; subprocess suites supply workflow coverage.
`metrics.jsonl` is append-only optional telemetry, never agreement evidence.
Unknown counters remain unknown. Cache-read/write traffic is not unique prompt
length. Provider total_cost_usd is session-cumulative and must never be summed as
per-call cost. Native duration, wall time and command/test time are different
measurements. No savings are promised without matched live observations.
`prompt_bytes` measures actual CLI stdin, excluding provider system prompts and
session history; `output_bytes` measures the native stdout stream. Decoded final
answer bytes are recorded separately. CLI elapsed time includes tool execution;
phase elapsed time also includes setup and integrity checks. Command/test time
stays unknown when native timestamps cannot establish it. Start checkpoints count
interrupted CLI attempts with unknown duration/output/usage. `runtime.json` records
implementation/Python/OS metadata; pin provider builds separately using the live
gates' runtime artifact before making matched provider comparisons.
New `source_sha256` fingerprints include every loaded agent-check `lib/` Python helper
(today `check_env`, `harness_config` and `procgroup`) plus the check-guidance template.
Their individual hashes are recorded in `shared_sources_sha256` with stable
relative labels, so moving an installation alone does not change the fingerprint.
Package file paths and contents use length-prefixed records to prevent different
source layouts from aliasing the same implementation fingerprint.
Older metadata lacks these shared-source hashes and does not establish equivalent
helper provenance; retained archives are never rewritten. Provider binaries and
external environment/dependency state still need separate matching evidence.

Assessment intentionally differs from discussion: it sees no initial driver
proposal, needs nonblank causal reason/evidence and rejects unobserved execution
for the entire assessment. Discussion may count a schema-valid answer with blank
reason/evidence as an incomplete ID and use a round; verification checks each ID
through judge(). Both preserve valid additions from invalid answers, pin raw
answers and cap consecutive invalid attempts. Do not merge these acceptance gates.

## Native inventory feasibility

A read-only inspection on 2026-11-02 found 184 retained `sources/*-review.md`
artifacts: all prose/non-JSON. Neither provider currently has a demonstrated
complete authoritative structured artifact here. Keep the resumable inventory
call. Do not extract a partial JSON fragment, infer clean from prose/regexes, or
alter provider-owned native review prompts. Re-evaluate only against actual new
artifacts, including empty/multiple findings, normalization, ambiguous/conflicting
payloads and omission controls. Preserve raw reports and every weak candidate.

## Deferred protocol experiments

After matched measurements establish remaining cost, separately design and test:

- Reaffirmation: bind exact candidate, complete proposal, evidence manifest,
  source and runtime hashes to the last successfully answered counterpart revision.
  Materialize every final ID decision; reject omitted IDs. Changed/additional/
  disputed candidates require fresh explicit decisions. Missing baseline, session
  changes, ambiguous registry continuity or context loss require full context.
- Parallel blind discovery: separate source snapshots and per-side state, then a
  coordinator that validates each turn, atomically merges every candidate and owns
  cancellation. Do not remove the existing same-run lock. Benchmark resource
  contention and latency as well as omissions and integrity controls.
- Interrupted-run recovery: a pre-turn manifest and process-group liveness alone
  do not establish trustworthy provider history or checkpoint identity. Account
  for escaped children, concurrent edits and source artifacts before designing a
  recovery protocol. Current interrupted runs remain refused; restart them.
- Provisional/per-ID assessment: a malformed or unobserved executed assessment
  remains unsuccessful. Retain raw diagnostics; do not label it static or adopt
  a partial answer. Targeted repair needs a separately validated protocol.

No experiment is enabled by default. No quality reduction, unconditional delta-only
discovery, skipped independence, looser snapshots or lower round cap is an efficiency
fix. Follow-up discovery narrows only under the pinned eligibility rules in
[follow-up](follow-up.md#discovery-scope), with a recorded fallback and `full` override.
