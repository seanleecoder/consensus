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
select a model and effort per CLI. Several gates assert model behaviour
(agreeing on a correct plan in one round, running exactly the requested
command, classifying an unrunnable check as blocked), so cheap settings fail
them. Measured for the Claude gates (Claude Code 2.1.332, 2026-11-30):

| Claude model / effort | Result |
|---|---|
| `haiku` default, medium, high | fails the plan smoke, heartbeat and debug gates |
| `sonnet` low, medium | fail the blocked-check classification (verification / respond) |
| `sonnet` high | passes the full set once, but `debug_claude` passed 1 of 4 runs |
| `opus` low | passes the full set; `debug_claude` 3 of 3, blocked-check gates 2 of 2 |

On Android hold `termux-wake-lock` during live gates: timeouts use the monotonic
clock, which stops while the phone sleeps, so a suspended run stalls by wall clock
and can then time out mid-turn.

A case whose CLI is missing fails as `BLOCKED` (never skipped or passed), and
the verification gates append every attempt to `attempts.jsonl` in their
artifact directory; report all attempts, not just the passing rerun.

Use `CONSENSUS_CLAUDE_MODEL=opus CONSENSUS_CLAUDE_EFFORT=low` for repeated
Claude gate runs (about twice the reported cost of `sonnet` high, which is
flaky). `CONSENSUS_CODEX_MODEL=gpt-6-luna` passed the Codex verification, debug
and follow-up gates but failed the respond gate's blocked classification; the
Codex combination is not yet measured. Verification gates can exceed agent-check's default 900 s
deadline; pass `agent-check --timeout 5400`. Record the CLI versions, models and
executed/skipped counts with the result, and update "Supported CLI versions" in
the README when they pass on a new version.

## Pull requests

Run the offline suite before committing and keep the original exit status in
what you report. Add a regression test that fails without your fix. Update
[CHANGELOG.md](CHANGELOG.md) for user-visible changes.
