# Contributing

Issues and pull requests are welcome. Maintainer rules for agents and humans
working in this repository are in [AGENTS.md](AGENTS.md); module layout,
acceptance boundaries and the replay/aggregate tools are in
[references/maintenance.md](references/maintenance.md).

## Tests

The offline suite uses fake providers and real Git and makes no model calls.
Run it from the repository root through the linked agent-check checkout (0.2.0
or later, linked by `tools/install.py`):

```bash
python3 -B agent-check/run-check.py --blocked-exit 125 --log "$TMPDIR/consensus-tests.log" -- python3 -B agent-check/check-unittest.py tests --jobs 5
```

An empty collection is a failure, and a missing prerequisite is reported as
blocked, not passed. The native Termux sandbox tests are skipped unless
`CONSENSUS_TERMUX_SANDBOX=1` is set (see [docs](docs/antigravity.md#live-gates));
report them as blocked when they did not run. The native macOS sandbox tests
(`tests.test_darwin_probes.DarwinSandbox`) run by default on macOS arm64 and are
skipped where `sandbox-exec` cannot apply a profile. Set
`CONSENSUS_JS_CHECKOUT=CHECKOUT:TEST_FILE[:TEST NAME]` to also run one passing test of
a real Jest or Vitest installation. The offline
cancellation controls in `tests/test_antigravity_gates.py` use `tests/procfs.py`
(`/proc/PID/stat` on Linux/Termux and `libproc`/`sysctl` on macOS) and run on
macOS, Linux and Termux.

The mutation gates and the suites repeated with Claude as the counterpart take over
40% of the time, so a local run skips them. CI always runs them. To run everything
locally, for example before changing what those tests cover, set `CONSENSUS_FULL_SUITE=1`.

CI runs the full suite on Linux. The `macos` workflow runs it on Apple Silicon for pull
requests that change Mac-only code (its `paths` list). GitHub often has no macOS
runner free, so other changes do not wait for one: before a release, start the
workflow by hand or run the suite on a Mac.

Before running live gates, replay the sanitized acceptance corpus without model calls:

```bash
agent-check -- python3 -I -B tools/replay.py --corpus tests/fixtures/consensus/acceptance.json
```

## Live gates

Opt-in gates make real, billed model calls against synthetic fixture
repositories. Run full gates before a release and when investigating
regressions. After an agy update, Termux needs its verified workflows
qualified again; macOS runs them with a warning until then.
Use the [Antigravity gate instructions](docs/antigravity.md#live-gates) for
scope selection, the unverified read-only option and the measurement pilot.
For other providers, run the relevant gates after a CLI update.

| Variable | Module |
|---|---|
| `CONSENSUS_CLAUDE_SMOKE=1` | `tests.test_consensus_harness` |
| `CONSENSUS_CAPTURE=1` | `tests.test_consensus.CodexCapture` |
| `CONSENSUS_VERIFY=1` | `tests.test_consensus_verify_gates` |
| `CONSENSUS_AGY=1` | `tests.test_antigravity_gates` ([docs](docs/antigravity.md)) |
| `CONSENSUS_GROK=1` | `tests.test_grok_gates` ([docs](docs/grok.md#live-gates)) |

```bash
CONSENSUS_VERIFY=1 agent-check --timeout 5400 -- python3 -B -m unittest tests.test_consensus_verify_gates -v
```

`CONSENSUS_{CLAUDE,CODEX,AGY}_MODEL` and `CONSENSUS_{CLAUDE,CODEX}_EFFORT`
select a model and effort per CLI. Use the cheapest settings measured to pass:

```bash
export CONSENSUS_CLAUDE_MODEL=haiku CONSENSUS_CLAUDE_EFFORT=low
export CONSENSUS_CODEX_MODEL=gpt-6-luna CONSENSUS_CODEX_EFFORT=low
export CONSENSUS_AGY_MODEL=gemini-4-hydrogen-low  # tools/qualify_agy.py uses this by default
```

| Setting | Last measured result |
|---|---|
| Claude `haiku` low + Codex `gpt-6-luna` low, Termux | 2026-12-01, Claude Code 2.1.332, Codex CLI 0.172.0: full set 12/12, five repetitions 25/25, no corrections |
| Antigravity `gemini-4-hydrogen-low`, Termux | 2026-12-01, agy 1.5.21: 3 of 3 runs |
| Claude `haiku` low, macOS arm64 | Claude Code 2.1.353: passes; `respond_contracts_claude` needed one retry |
| Codex, macOS arm64 | Codex CLI 0.179.0: `followup`, `respond` and `respond_contracts` failed at low effort and passed at `medium` |
| Grok, macOS arm64 | grok 2.0.25 under `--sandbox read-only`: 3/3 |

Five repetitions are a small sample. When Codex fails a judgement case at low effort,
repeat it at `medium` before suspecting the code. Re-measure after changing guidance or
gates. The full measurement log is in this file at tag `v0.1.0`.

Rules for a gate run:

- Report every attempt, not only the passing rerun. The verification gates append each
  one to `attempts.jsonl` in their artifact directory. A single failure of a
  model-sensitive case is evidence, not proof.
- A missing CLI or failed version probe makes its dependent cases fail as `BLOCKED`,
  never pass.
- The gates retry a call once, and only for a rejection whose hint is `prerequisite`,
  `closure-disposition` or `finding-location`. Everything else in the answer must stay
  identical for the retry to count.
- On Android hold `termux-wake-lock`: timeouts use the monotonic clock, which stops
  while the phone sleeps. On macOS run the gates under `caffeinate -i`.
- Record the CLI versions, models and executed/skipped counts, and update "Supported
  CLI versions" in the README when they pass on a new version.
- Promote one provider or pairing at a time. After a shared contract change
  (`agy_qualifications.contract_digest()`), qualify the affected Termux and macOS
  workflows again before claiming device support.

## Pull requests

Run the offline suite before committing and keep the original exit status in
what you report. Add a regression test that fails without your fix. Update
[CHANGELOG.md](CHANGELOG.md) for user-visible changes.
