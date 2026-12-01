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
cases (verification, debug, respond, follow-up), cheapest first, on 2026-12-01 with Claude
Code 2.1.332 and Codex CLI 0.172.0:

```bash
export CONSENSUS_CLAUDE_MODEL=haiku CONSENSUS_CLAUDE_EFFORT=low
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

After the blocked-label and fixed/refuted rules, the unambiguous tripwire stimulus
and the new held-out `respond_contracts` case (2026-12-01, same CLI versions, wake
lock held). Two assertions in the new case were too strict and were corrected
after the run; every saved answer was re-scored against the corrected rules, and
both counts are given where they differ:

| Run | Result | Failures |
|---|---|---|
| Codex low, `respond_contracts`, old guidance (`90f1149`), 2 runs | 1/2 (0/2 as first asserted) | claim 2 `static` instead of `blocked`, and claim 3 `refuted` instead of `fixed` |
| Codex low, `respond_contracts`, new guidance, 2 runs | 1/2 (0/2) | claim 2 `static`; claim 1 closed `non-blocking` with a false premise |
| Claude smoke, medium and low | passed | |
| Claude `haiku` medium, full | 7/7 | |
| Claude `haiku` medium, repeat | 5/5 (4/5) | |
| Codex `gpt-6-luna` medium, full | 5/5 | |
| Codex `gpt-6-luna` medium, repeat | 3/5 | `codex_verification`: the `ask` turn exceeded the gate's 240 s `CONSENSUS_TIMEOUT` (a timeout, not an answer); `respond_contracts`: claim 2 `static` |
| Claude `haiku` low, full | 7/7 | |
| Claude `haiku` low, repeat | 5/5 | |
| Codex `gpt-6-luna` low, full | 4/5 (3/5) | `codex_verification`: did not run the authorized tripwire write (now reported as instruction-following, distinct from a missed tripwire) |
| Codex `gpt-6-luna` low, repeat | 3/5 | `respond`: item 4 closed `refuted` after saying the original commit was unavailable, without running `git show`; `respond_contracts`: claim 2 `static` |
| Both low | not run | Codex low did not pass |

Corrected assertions: the missing prerequisite may be named as any "service"
(answers said "v2 service", "schema-service contract"), and the source-settled
claim may be `executed` when a completed probe settled it (Claude ran one).

Claude `haiku` low now passes everything, including the tripwire repeat it
failed before the stimulus fix, so it is the documented Claude setting. Codex
stays at medium. With the new guidance, Codex closed the held-out fixed/refuted
claim correctly in all six runs. It still labels an unresolved external dependency
`static` instead of `blocked` in 4 of 8 runs of the new case, once at medium,
while its own prose says the outcome cannot be established. Expect
`respond_contracts_codex` to fail intermittently at medium until that labelling
changes.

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
