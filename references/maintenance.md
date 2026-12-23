# Implementation and measurement

## Modules

`consult.py` is the isolated-mode CLI. Internal modules form a one-way import graph.
Configuration and errors feed the process, storage, integrity and protocol layers.
Provider modules use those layers and capture, sources and rendering. Registry, reports
and orchestration sit above provider dispatch.

- `providers.py` owns counterpart dispatch and the Claude and Codex adapters;
  `harness_config.py` holds the environment allowlist and headless Claude defaults.
- `antigravity.py` owns the Antigravity adapter, including the prompted review that
  replaces a native review command. `agy_probes.py` with `termux_policy.py`, and
  `darwin_probes.py` with `darwin_policy.py`, run its verification probes. The digests of
  the Termux pair key the built-in qualifications, so put macOS changes in the macOS pair.
- Shared helpers (`check_env`, `procgroup`) live in agent-check's `lib/`, linked as
  `agent-check` at this repository's root and put on `sys.path` by
  `consensus_core/agent_check.py`.

Subprocess fixtures copy the entire package, `tools/` and agent-check's runtime
(`copy_agent_check` in `tests/test_consensus.py`). Mutation helpers locate a unique
anchor across the module sources and fail when it disappears. Unit mocks patch the
module that looks up the function, including imported helpers used by an adapter.

## Acceptance boundaries

Run focused tests through agent-check after each protocol change, and the whole suite
([CONTRIBUTING](../CONTRIBUTING.md#tests)) and the opt-in gates at coherent boundaries.
Missing prerequisites or credits are blocked, never passing. Keep original exits and
counts. Never raise default deadlines to disguise a regression. Real cancellation,
timeout and heartbeat tests keep their durations; other coordination uses bounded
ready-file handshakes. Add `--durations 15` to the suite command to find slow cases.

Assessment intentionally differs from discussion. It sees no initial driver proposal,
needs a nonblank causal reason and evidence, and rejects unobserved execution for the
entire assessment. Discussion may count a schema-valid answer with a blank reason or
evidence as an incomplete ID and use a round. Both preserve valid additions from invalid
answers, pin raw answers and cap consecutive invalid attempts. Do not merge these gates.

Keep the resumable inventory call. All 184 native reviews inspected on 2026-11-02 were
prose, so there is no structured artifact to read instead. Do not infer a clean review
from prose or regexes, or alter provider-owned review prompts.

## Replay and aggregate

```sh
agent-check -- python3 -I -B tools/replay.py --corpus tests/fixtures/consensus/acceptance.json
agent-check -- python3 -I -B tools/replay.py --run RUN_A --run RUN_B
agent-check -- python3 -I -B tools/aggregate.py --root ~/.local/state/agent-config/consensus
```

Replay takes the existing lock read-only, validates all registry, source and execution
pins, and refuses a busy run, a missing lock or an unsupported in-flight format. It never
rewrites an archive. A run can move to another parent directory while keeping its
generated name. Successful JSON goes to stdout and diagnostics to stderr with exit 1.
Corpus acceptance cannot accept a round containing additions. Respond corpus cases may
provide `findings_history` in the item shape of `sources/history.json`; it is separate
from `history`, the command-execution evidence, and defaults to `[]`.

Aggregate validates each run as replay does and emits one row per candidate and one timing
row per run. Every run it cannot read is listed with its reason, and it exits 1 only when
no run was read. Plan and debug runs are excluded. Missing timing is `null` and labelled
`unknown` or `partial`, never zero; only a phase the run state disabled counts as zero.
The `native_review_*` columns include prompted reviews: `review_kind` in `state.json`
tells them apart. Regenerate `tests/fixtures/consensus/aggregate.golden.json` with
`UPDATE_GOLDEN=1` only for an intended format change.

## Measurements

`metrics.jsonl` is append-only optional telemetry, never agreement evidence. Unknown
counters remain unknown.

- Compare latency only between runs with matching workflow, code, runtime, source
  coverage and checks. Agreement and candidate volume are observations, not correctness.
- Provider `total_cost_usd` is session-cumulative: never sum it per call. Cache traffic is
  not unique prompt length.
- `prompt_bytes` is the CLI's stdin, or Grok's prompt file, without system prompts and
  session history. `output_bytes` is the native stdout stream. CLI time includes tool
  execution; phase time also includes setup and integrity checks.
- `runtime.json` records implementation, Python and OS metadata. `source_sha256` covers
  `consult.py`, `consensus_core/` and the loaded agent-check helpers and guidance template,
  whose hashes are also listed in `shared_sources_sha256`. Pin provider builds separately
  with the live gates' runtime artifact.

`status RUN --timing` groups provider CLI invocations by phase, side and provider. A start
without a result stays unfinished, and retries inside a provider stream are events within
one attempt. The timeout sum covers only timeouts with known durations. A returned answer
may still fail validation. The last event is a fixed label without a timestamp, so it
establishes neither progress nor quota exhaustion. The view never reads failure messages,
changes limits or launches a retry.

## Deferred experiments

None is enabled. Each needs matched measurements and its own tested design first.

- **Reaffirmation:** reuse a counterpart's last decision only when candidate, proposal,
  evidence, source and runtime hashes all match, with every final decision materialized.
- **Parallel blind discovery:** needs separate source snapshots and per-side state under
  one lock and coordinator. Do not remove the same-run lock.
- **Antigravity search:** only under the same explicit read grants, or with an index built
  from phase-allowed sources.
- **Interrupted-run recovery:** a pre-turn manifest and process liveness do not establish
  trustworthy history. Interrupted runs stay refused.
- **Per-ID assessment:** a malformed or unobserved assessment stays unsuccessful. Never
  adopt a partial answer or relabel it static.

Lower quality, skipped independence, looser snapshots and fewer rounds are not efficiency
fixes. Follow-up discovery narrows only under the rules in
[follow-up](follow-up.md#discovery-scope).
