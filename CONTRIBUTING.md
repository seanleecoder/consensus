# Contributing

Issues and pull requests are welcome. Maintainer rules for agents and humans
working in this repository are in [AGENTS.md](AGENTS.md); module layout,
acceptance boundaries and the replay/aggregate tools are in
[references/maintenance.md](references/maintenance.md).

## Tests

The offline suite uses fake providers and real Git and makes no model calls.
Run it from the repository root through agent-check's wrapper, with agent-check
linked by `tools/install.py`:

```bash
agent-check --log "$TMPDIR/consensus-tests.log" -- python3 -B agent-check/check-unittest.py tests --jobs 5
```

An empty collection is a failure, and a missing prerequisite is reported as
blocked, not passed. It takes about five minutes on a phone.

## Live gates

Opt-in gates make real, billed model calls against synthetic fixture
repositories. Run them after a CLI update and before a release:

| Variable | Module |
|---|---|
| `CONSENSUS_CLAUDE_SMOKE=1` | `tests.test_consensus_harness` |
| `CONSENSUS_CAPTURE=1` | `tests.test_consensus.CodexCapture` |
| `CONSENSUS_VERIFY=1` | `tests.test_consensus_verify_gates` |
| `CONSENSUS_AGY=1` | `tests.test_antigravity_gates` ([docs](docs/antigravity.md)) |

```bash
CONSENSUS_VERIFY=1 agent-check --timeout 5400 -- python3 -B -m unittest tests.test_consensus_verify_gates -v
```

`CONSENSUS_{CLAUDE,CODEX,AGY}_MODEL` and `CONSENSUS_{CLAUDE,CODEX}_EFFORT`
select a model and effort per CLI. For repeated gate runs use the cheapest
setting measured to pass each CLI's full set and a repeat of its model-sensitive
cases (verification, debug, respond), cheapest first, on 2026-12-01 with Claude
Code 2.1.332 and Codex CLI 0.172.0:

```bash
export CONSENSUS_CLAUDE_MODEL=haiku CONSENSUS_CLAUDE_EFFORT=medium
export CONSENSUS_CODEX_MODEL=gpt-6-luna CONSENSUS_CODEX_EFFORT=medium
```

| Setting | Result |
|---|---|
| Claude `haiku` low | fails `followup_claude`: no schema-valid assessment after 5 structured-output retries |
| Claude `haiku` medium | passes the smoke gate, all six Claude verification cases and the repeat (about $0.16 reported for the six, against about $4.71 for `opus` low) |
| Codex `gpt-6-luna` low | fails `respond_codex`: an invalid assessment (bad `recurrence_of`) |
| Codex `gpt-6-luna` medium | passes all four Codex cases and the repeat (Claude at `haiku` medium for the two-harness cases) |

After the output checklist, recurrence rule and retry hints (2026-12-01, same CLI
versions; the other CLI held at medium; every attempt listed):

| Setting | Full set | Repeat | Failures |
|---|---|---|---|
| Claude `haiku` low | 7/7 incl. smoke (and the formerly failing follow-up) | 3/4 | `claude_verification`: did not run the authorized fixture write, so the tripwire control had nothing to catch |
| Codex `gpt-6-luna` low | 3/4 | 3/4 | `respond_codex` 3 of 3 attempts: valid answers, but claim 3 labelled `static` instead of `blocked` (twice) and item 4 closed `refuted` instead of `fixed` (once) |

Both stay at medium. The format failures are gone; what remains is judgement and
instruction-following at low effort. Before the materiality, blocked-fixture and
heartbeat changes, `haiku` failed at every effort and only `opus` low passed
reliably, so re-measure after changing guidance or gates. Model behaviour still varies run to
run; a single failure of a model-sensitive case is evidence, not proof, and every
attempt is reported.

On Android hold `termux-wake-lock` during live gates: timeouts use the monotonic
clock, which stops while the phone sleeps, so a suspended run stalls by wall clock
and can then time out mid-turn.

A case whose CLI is missing fails as `BLOCKED` (never skipped or passed), and
the verification gates append every attempt to `attempts.jsonl` in their
artifact directory; report all attempts, not just the passing rerun.

Verification gates can exceed agent-check's default 900 s
deadline; pass `agent-check --timeout 5400`. Record the CLI versions, models and
executed/skipped counts with the result, and update "Supported CLI versions" in
the README when they pass on a new version.

## Pull requests

Run the offline suite before committing and keep the original exit status in
what you report. Add a regression test that fails without your fix. Update
[CHANGELOG.md](CHANGELOG.md) for user-visible changes.
