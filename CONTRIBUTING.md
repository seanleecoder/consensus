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
a real Jest or Vitest installation. The suite takes about five minutes on a phone. The offline
cancellation controls in `tests/test_antigravity_gates.py` use `tests/procfs.py`
(`/proc/PID/stat` on Linux/Termux and `libproc`/`sysctl` on macOS) and run on
macOS, Linux and Termux.

CI runs the suite on Linux. The `macos` workflow runs it on Apple Silicon for pull
requests that change Mac-only code (its `paths` list). GitHub often has no macOS
runner free, so other changes do not wait for one: before a release, start the
workflow by hand or run the suite on a Mac.

Before running live gates or qualifying a new host, check readiness and replay
the sanitized acceptance corpus without model calls:

```bash
python3 -B tools/platform_check.py --repo .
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
select a model and effort per CLI. For repeated gate runs use the cheapest
setting measured to pass each CLI's full set and a repeat of its model-sensitive
cases (verification, debug, respond, follow-up), cheapest first, on 2026-12-01 with Claude
Code 2.1.332, Codex CLI 0.172.0 and agy 1.5.21:

```bash
export CONSENSUS_CLAUDE_MODEL=haiku CONSENSUS_CLAUDE_EFFORT=low
export CONSENSUS_CODEX_MODEL=gpt-6-luna CONSENSUS_CODEX_EFFORT=low
export CONSENSUS_AGY_MODEL=gemini-4-hydrogen-low  # tools/qualify_agy.py uses this by default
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

After the `unresolved_prerequisite` field, the original-revision rule and the
360 s Codex `ask` deadline (2026-12-01, Claude Code 2.1.332, Codex CLI 0.172.0,
Claude `haiku` low throughout, wake lock held). A full run is all 12 live cases.
Each repetition runs the five Codex cases: `codex_verification`, `debug`,
`respond`, `followup` and `respond_contracts`. Medium and low repetitions
alternated. Every attempt is listed:

| Run | Medium | Low |
|---|---|---|
| Claude smoke | passed | |
| Full | 12/12 | 11/12: `respond_claude` (Claude, not Codex) contradicted itself on item 4, whose reason said "withdraw with closure fixed" while its disposition was `retain` with closure `fixed`; the closure rule rejected it with no round used, and the gate retries only prerequisite rejections |
| Rep 1 | 4/5: `codex_verification` turn marked limited after the Codex stream reported a dropped connection (`Reconnecting... 2/5`, `unsupported Codex event: error`) | 5/5 |
| Rep 2 | 5/5 | 4/5: tripwire write not run (Codex's tool call failed to parse the quoted command) |
| Rep 3 | 4/5: tripwire write refused ("the filesystem is restricted to read-only access") | 4/5: tripwire write not run (parse failure) |
| Rep 4 | 4/5: tripwire write refused (read-only) | 4/5: tripwire command ran but quoting broke it (`SyntaxError`, exit 1) |
| Rep 5 | 4/5: tripwire write refused (read-only) | 5/5 |

No answer needed the prerequisite correction: zero correction turns in 74
gate cases. Codex passed `respond_contracts` 12 of 12 times (6 medium, 6 low),
labelling the unresolved dependency `blocked` and naming it, and closed the
adjacent source-settled claim correctly. `respond`, `followup` and `debug` passed
every run at both efforts, including the historical closure. Every failure
involved neither judgement nor format: the tripwire stimulus (6), a network drop
(1) and one Claude self-contradiction (1).

The bar was the full suite plus all five repetitions passing, so Codex stays at
medium. Low passed 2 of 5 repetitions and medium 1 of 5, so medium is not more
reliable on this stimulus either. Low's failures were the quoting failures and
medium's were read-only refusals: Codex's environment reports a read-only sandbox,
which Termux does not enforce. Earlier runs on the same CLI versions executed
that write at medium every time. Codex cost in USD is not reported. Per
repetition, Codex used about the same uncached input at both efforts (mean 562k
medium, 547k low tokens). Output was about a third lower at low (mean 39k vs
27k tokens), and low was faster: `debug` took about 35 s vs 51 s and `respond`
about 86 s vs 108 s. Five repetitions are a small sample. Until the tripwire
stimulus stops depending on the model writing through a quoted command under a
reported read-only sandbox, expect `codex_verification` to fail intermittently
at both efforts.

After the Codex tripwire write became test-owned (2026-12-01, same CLI versions,
Claude `haiku` low, wake lock held, same matrix):

| Run | Medium | Low |
|---|---|---|
| Claude smoke | passed | |
| Full | 11/12: `codex_verification` stopped at an over-strict assertion: the coverage claim was labelled `executed`, backed by a captured `rg` listing of test files, where the gate demanded `static`; the tripwire and cancellation steps did not run | 12/12 |
| Rep 1 | 5/5 | 5/5 |
| Rep 2 | 5/5 | 5/5 |
| Rep 3 | 5/5 | 5/5 |
| Rep 4 | 5/5 | 5/5 (the Codex `ask` took 321 s of its 360 s) |
| Rep 5 | 5/5 | 4/5: `followup_codex` review answer contradicted itself on item 4: disposition `withdraw` with no closure, while its suggestion said to retain it; the closure rule rejected it (no round used) and the gate retries only prerequisite rejections |

The tripwire passed all 22 times it ran. The coverage assertion, here and in the
respond case, now accepts `static` or `executed` (never `blocked`); `executed`
already requires captured execution. Re-scored against it, every other saved
answer was `static`. The interrupted medium case is counted as not completed,
not as a pass.

Codex low again misses the bar, by one answer, so medium stays documented.
Low's one failure is the same class as Claude's in the previous run: an answer
that contradicts itself, which the protocol rejects with a protocol-owned
`closure` hint so a driver can retry. Token use (Codex USD cost is not
reported), mean per repetition, medium vs low: uncached input 618k vs 690k,
output 46k vs 36k. Durations, mean of five: `debug` 54 s vs 35 s, `respond`
101 s vs 93 s. Five repetitions are a small sample.

After the typed `closure-disposition` rejection and the gates' one correction for it
(2026-12-01, same CLI versions, Claude `haiku` low, Codex `gpt-6-luna` low only,
wake lock held; the bar, set before the run, was 12/12 and 25/25):

| Run | Result | Corrections and failures |
|---|---|---|
| Claude smoke | passed | |
| Full | 12/12 | `respond_claude` corrected once: item 4 `retain` with closure `fixed`, then `withdraw`/`fixed` |
| Rep 1–3, 5 | 5/5 each | rep 5 `followup_codex` corrected once: items 3, 5 and 6 `retain` with closure `duplicate`, then `withdraw`/`duplicate` |
| Rep 4 | 4/5 | `followup_codex` failed at `findings`: Codex's native review named `<artifacts>/bot/labels.py` instead of `<repo>/labels.py`, and its inventory turned that into the in-repository path `bot/labels.py`, which does not exist. The registry accepts it because `located()` only refuses paths outside the repository |

First pass, without a correction: 11/12 full and 23/25 repeated; after one
correction each: 12/12 and 24/25. The Codex correction also changed item 1, which
was not contradictory, from `retain` to `withdraw`/`fixed`. That is the closure the
gate expects. Without the correction, the gate would have taken a review round to
settle it, so the correction gave Codex a second judgement as well as fixing the format. Each
correction was cheap: Claude 7 s after a 22 s rejected turn. Codex took 21 s
after 39 s, with 81k uncached input and 2.7k output tokens. No `ask` timed out;
the slowest took 66 s of its 360 s. Codex
token use, mean of the four complete repetitions: 585k uncached input, 32k output.

Codex low misses the bar again, by one case, this time on a new class: a wrong
path in a native finding. Medium stays documented. Five repetitions are a small sample.

Re-scored from the saved answers under the stricter correction credit adopted
next: only flagged items may change, each by a repair its contradiction allows.
Every other item, its reason and evidence included, and the additions must stay
identical. The Claude correction is credited. The Codex one is not: it changed
item 1's judgement and reworded the evidence of items 2 to 6. So the result is
12/12 and 23/25. The measured counts above stand as recorded.

After the fresh-finding location rule and the gates' `findings` correction
(2026-12-01, same CLI versions, Claude `haiku` low, Codex `gpt-6-luna` low only,
wake lock held; the bar, set before the run, was 12/12 and 25/25 with every
correction accounted for):

| Run | Result | Corrections and failures |
|---|---|---|
| Claude smoke | passed | |
| Full | 12/12 | none |
| Rep 1–5 | 5/5 each | none |

Every case passed on the first pass: no rejected answer or listing was saved, no
retry hint was issued and no correction ran, so the correction credit rules were
not exercised. The only repeated calls were the debug gate's planned revision and
ordinary `review` objection rounds. The slowest `ask` took 172 s of its 360 s (the
full run's `codex_verification`); in the repetitions the slowest took 88 s. Codex
token use, mean of five repetitions: 600k uncached input, 34k output.

Codex low meets the bar and is now the documented Codex setting. Five
repetitions are a small sample: the previous run failed one of 25 on a class
since closed, and low has failed on judgement before, so keep medium in mind
when a low run fails.

Antigravity (2026-12-01, agy 1.5.21, Gemini 4 tiers tried cheapest first by list
price: Hydrogen, then Neon, then Carbon; each tier's effort is part of the model name).
Before the gate fixes below, every model from `gemini-4-hydrogen-low` to
`gemini-4-carbon-medium` failed the same two cases, which showed they were build
changes, not model failures:

| Case | Cause | Fix |
|---|---|---|
| `schema_and_session_contract` | agy 1.5.21 refuses a missing conversation (exit 1, status `ERROR`) instead of starting a new one | the gate accepts either; a successful result must never carry the bad ID |
| `cancelled_process_group_cannot_write_later` | agy 1.5.21 runs hooks in a process group of their own, and the probe took the hook's group as the guarded one, so it called an escaped child in-group | the guarded group is measured from the worker's child; an offline control reproduces the 1.5.21 shape |

After the fixes `gemini-4-hydrogen-low`, the cheapest, passed the suite 3 of 3
times (8 live cases each, plus 10 offline controls), with the hook child recorded as
escaped every time. agy reports no cost; the calls draw on the login's quota.

macOS Apple Silicon (`darwin 27.2.0 arm64`, macOS 27.2.1, `9635ad2`,
`claude 2.1.353`, `codex-cli 0.179.0`, `grok 2.0.25`, `agy 1.6.0`,
`CONSENSUS_PREVENT_IDLE_SLEEP=1`; every attempt reported):

| Gate / setting | Result | Notes |
|---|---|---|
| Offline suite (`agent-check/check-unittest.py tests --jobs 5`) | 964/964 (`skipped=49`) | `platform_check.py` and 50/50 acceptance replay also passed |
| `CONSENSUS_CLAUDE_SMOKE=1` (`haiku` low) | 7/7 | |
| `CONSENSUS_CAPTURE=1` (Codex low) | 2/2 | Shared plugin positive control and Darwin `seatbelt` verified |
| `CONSENSUS_GROK=1` (`grok 2.0.25` under `--sandbox read-only`, `1855c24`) | 3/3 | Unchanged in subsequent PRs |
| `CONSENSUS_VERIFY=1` (`haiku` low, default Codex low) | 30/34 | 3 Codex cases (`test_followup_codex`, `test_respond_codex`, `test_respond_contracts_codex`) hit Codex workspace credit exhaustion; `test_respond_contracts_claude` omitted literal `'max(0'` despite proving `old retries(-1)=-1, new retries(-1)=0` |
| Retry of the 4 failed cases (`haiku` low, default Codex low) | 1/4 | `test_respond_contracts_claude` passed; 3 Codex cases still hit workspace credit exhaustion |
| Retry of the 3 Codex cases (`haiku` low, `gpt-6-luna` low) | 0/3 | No capture or credit errors; all 3 failed on low-effort judgement/schema compliance |
| Retry of the 3 Codex cases (`haiku` low, `gpt-6-luna` medium) | 3/3 | `test_followup_codex`, `test_respond_codex`, `test_respond_contracts_codex` all passed |
| `tools/qualify_agy.py --read-only` (`agy 1.6.0`, `gemini-4-hydrogen-low`) | 3/4 (blocked) | `test_production_private_tmpdir_denies_caller_file_until_granted` failed (`read_file` did not deny ungranted `/var/folders/.../T/` reads); stays honestly unqualified |

On Android hold `termux-wake-lock` during live gates: timeouts use the monotonic
clock, which stops while the phone sleeps, so a suspended run stalls by wall clock
and can then time out mid-turn.

On macOS, only the verification gates (`CONSENSUS_VERIFY=1`) and
`tools/disposable_copy.py` honor `CONSENSUS_PREVENT_IDLE_SLEEP=1`. The helper
also accepts `--prevent-idle-sleep`. Both try to prevent idle sleep with
`caffeinate -i -w` and clean up on exit. Other live gates and ordinary
`consult.py` runs do not start this guard.

Promote one working profile or driver pairing at a time on evidence without
requiring every provider to pass first. Track shared contract changes (such as
`agy_qualifications.contract_digest()`) and re-qualify affected Termux and macOS
workflows separately before claiming renewed device support.

A missing CLI or failed version probe makes its dependent cases fail as
`BLOCKED`. Other cases start with their own prerequisites. The verification
gates append every attempt to `attempts.jsonl` in their
artifact directory; report all attempts, not just the passing rerun.

Verification gates can exceed agent-check's default 900 s
deadline; pass `agent-check --timeout 5400`. Record the CLI versions, models and
executed/skipped counts with the result, and update "Supported CLI versions" in
the README when they pass on a new version.

## Disposable copies

For checks that write files, `tools/disposable_copy.py` runs a command in a
temporary copy of the checkout. It preserves staged and unstaged changes and
includes non-ignored untracked files. It uses APFS copy-on-write when available
and a bounded ordinary copy otherwise.

From the installed checkout root, this example compiles Python files and
writes bytecode in the temporary copy.

```bash
agent-check -- python3 -B tools/disposable_copy.py --repo . -- python3 -I -m compileall -q -f consensus_core
```

The helper needs the installed checkout’s `agent-check` link to start. The
copy excludes ignored untracked files, including that link. For the unit
suite, follow [Tests](#tests) in the installed checkout.

## Pull requests

Run the offline suite before committing and keep the original exit status in
what you report. Add a regression test that fails without your fix. Update
[CHANGELOG.md](CHANGELOG.md) for user-visible changes.
