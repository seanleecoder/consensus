# Changelog

## 2026-11-29 — full-branch follow-up fixes

- Merge readiness checks initialized nested submodules and verifies edits
  hidden by index flags using a temporary index limited to the flagged paths.
- New rollback journals are tied to the installing checkout. They preserve
  the original link payloads, support identifiable legacy owners, and report
  entries already in their original state.
- Antigravity checks reported read paths on nonzero exits and timeouts.
  Claude rejects malformed denial lists and denial fields before they can
  affect execution credit.
- Follow-ups pin each recovered acceptance source once and retain its
  original review HEAD as historical provenance.
- Non-verified runs can use safely ignored state directories. Mutating
  commands validate the location before creating a missing lock.
- Corrupt run state and unwritable capture files have normal diagnostics.
  A denied capture open records no provider invocation.

## 2026-11-29 — whole-repository review fixes

Fixes every finding of the first whole-repository consensus review, as agreed
in the follow-up plan with Codex:

- `tools/install.py --rollback` restores or removes only links that still point
  at this checkout and continues past anything else; the rollback record is
  replaced atomically before each link changes.
- A failed initial repository snapshot no longer strands a run `in-progress`.
- The runtime fingerprint enumerates `consult.py` and `consensus_core/` only;
  a clean checkout's `source_sha256` is unchanged.
- `status --details` of a completed follow-up still prints the validation index
  when the reviewed checkout has moved or gone.
- Run artifacts inside the checkout are refused in every mode, not only with
  `--verify`; existing runs there are refused for mutation.
- Merge-verdict cleanliness ignores `submodule.*.ignore`.
- Plan/debug keep invalid verdicts under `rounds/` and fail after three in a row.
- A missing `git` or provider executable is a `consult:` error, not a traceback;
  provider telemetry closes the call.
- Malformed Claude event shapes are a normal failure without execution credit.
- A follow-up's bundle recovers each accepted risk's pinned user reply, so a
  rediscovered finding can reopen its root and stay `won't fix`.

## 2026-11-28 — own repository

- The skill moved out of agent-config (`toolkit/skills/consensus`) into this
  repository, whose root is the skill directory. History of the moved files is
  kept. `toolkit/consensus-{replay,aggregate}.py` became `tools/{replay,aggregate}.py`;
  the consensus-provider part of agent-config's Antigravity adapter became
  `docs/antigravity.md`; `tools/install.py` wires the harnesses without
  agent-config. Shared helpers come from a linked agent-check checkout
  (`consensus_core/agent_check.py`); provenance labels are unchanged. The source
  fingerprint now skips `tests/`, `tools/` and the link. The archive path is unchanged.

## Before the split (agent-config `docs/STATE.md`, 2026-11-02 to 2026-11-24)

Entries as recorded in agent-config; paths and commands refer to its layout
(`toolkit/skills/consensus`, `toolkit/tests`, `toolkit/check-offline.py`).

- **Consensus merge verdict and chain budget (2026-11-23).** Implemented the plan
  agreed with Antigravity (run `20261123-2241-stopping-rules-…`, revision 2) after
  three review → fix → follow-up chains ran 9, 12 and 9 runs without a clean
  follow-up. Review format 9 and respond format 10 add:
  - `new --goal` (branch goal and threat model; inherited at supply, kept out of
    the listing prompt);
  - a merge-blocking bar in every assess/review prompt, with a stricter bar for
    `--previous` follow-ups;
  - the `non-blocking` withdrawal closure (formats 7/8 keep the legacy set);
  - closing of agreed non-blocking and retain + won't fix findings in children;
  - a chain budget of 3 runs and 2 discovery runs, checked at supply, with
    `--allow-extra-followup` as the user's override;
  - a warning when a fresh run restarts the budget on a reviewed branch;
  - a `MERGE VERDICT` (UNRESOLVED > READY > CHAIN LIMIT > FIX BLOCKERS) at the
    top of `outcome.md`, with a chain line, a diff-growth warning and a
    non-blocking section.

  See `references/merge-verdict.md`.

  **Amended after V1 (2026-11-24).** A fresh Claude reviewer and Codex
  blind-labelled the 148 findings that both reviewers kept in the November chains.
  Late fresh full reviews kept 21 findings, and both models call 10 of them
  blockers, all in the original change. Late delta follow-ups kept 107, and both
  call 8 of them blockers.

  So `--discover` now defaults to a full-branch re-review (`auto` delta narrowing
  is opt-in). A full follow-up uses `FOLLOW_UP_FULL_BAR`: missed original-change
  blockers count, new fix-code hardening does not. The Next line recommends running
  pass 2 from the other harness. With no `--goal`, the default threat model also
  excludes the installed harness binaries.

  These are owner decisions D1–D4, agreed with Antigravity (revision 2).
  Verification of the amended branch is below.

  Verification:
  - Toolkit: 716 tests pass, 24 opt-in skips; the clean baseline ran 680. The
    new guards have mutation gates; one gate first passed because its negative
    control called the in-process module, and now checks the real assess prompts.
  - Corpus: 12 acceptance cases accept non-blocking only in formats 9/10, and
    only by agreement.
  - Archive: aggregate over the real archive read the same 159 runs, refused
    the same 57 and excluded the same 27 as the base code. All 6,955 archive
    file hashes were unchanged, with a control proving that a changed hash is
    detected.
  - Real chain: `roots` on the agy chain's last run reports depth 6 with 6
    discovery runs, so its third discovery run would have been refused.
  - Other suites: standup 115, drafts 62, jobs 27 and Sentry 7 pass, as do the
    personal and harness checks.

  No skill discovery or wiring change.

- **Consensus aggregation respond timing (2026-11-14).** Implemented the action
  agreed with Claude against `b4c0753` (ID 4). Respond runs with explicit
  `discover=false` report native-review and inventory as independently known zero
  and exclude them from timing completeness. Missing applicable observations
  and absent legacy discovery metadata remain unknown.

  Verification: the new regression failed before the fix; all seven aggregation
  tests pass afterward, including completed respond workflows using fake providers
  with and without discovery, lost-observation controls and archive preservation. The real
  archive check read 116 runs (1,338 candidate rows), refused 56 and excluded 19;
  all 4,542 file hashes across 171 completed archives were unchanged, with a
  mutation control proving that the hash check detects changed bytes. All offline
  suites passed: toolkit 617 tests (20 opt-in skips) in 348.687 seconds, standup
  115, drafts 62, jobs 27, Sentry 7, personal 133 assertions and harness controls.
  The test child restored default SIGHUP before exec for the known inherited
  ignored signal. System-scratch logs use the `consensus-aggregate-respond-fix-`
  prefix: `before.log`, `focused.log`, `archives.log` and `offline.log`.
  No skill discovery or wiring change.

- **Consensus aggregation follow-up fixes (2026-11-14).** Implemented the three
  actions agreed with Claude against `54864e3` (IDs 4, 6 and 9). Review-mode
  assess values are independently known zero and do not affect timing
  completeness; genuinely missing applicable observations remain unknown.
  Empty outcome objects and rows missing required fields become named refusals,
  while absent rounds and newly added unanswered candidates remain readable.
  Failed absolute-path identification now refuses only that input using its
  original label, preserving healthy results when the working directory is gone.

  Verification: the three regression methods failed before the fixes; all six
  aggregation tests pass afterward, including missing-observation, unanswered
  candidate and archive-preservation controls. The real archive check read 115
  runs (1,328 candidate rows), refused 56 and excluded 19; all 4,498 file hashes
  across 170 completed archives were unchanged. The canonical offline run passed:
  toolkit 616 tests (20 opt-in skips) in 388.426 seconds, standup 115, drafts 62,
  jobs 27, Sentry 7, personal 133 assertions and harness controls. Its test child
  restored default SIGHUP before exec to avoid the known inherited ignored
  signal; no test or runner policy changed. System-scratch logs use the
  `consensus-aggregate-followup-fixes-` prefix: `before.log`, `focused.log`,
  `archives.log` and `offline.log`. No skill discovery or wiring change.

- **Consensus aggregation review fixes (2026-11-13).** Implemented the three
  actions agreed with Claude against `8776189` (IDs 1, 2 and 5). Missing phase
  observations remain null, with unknown/partial telemetry instead of measured
  zero. Malformed outcome objects become named refusals without losing healthy
  runs in the batch. All output rows identify runs by absolute path, preserving
  distinct parent directories and a usable identity for `--run .`.

  Verification: all three new regression methods failed before the fixes; all
  five aggregation tests pass afterward, including healthy controls and archive
  preservation. The real archive check read 114 runs (1,316 candidate rows),
  refused 56 and excluded 19; hashes of 4,455 files across 169 completed archives
  were unchanged. The full offline run collected 615 toolkit tests with 20
  opt-in skips; its only failing methods were process-group and nested-cancellation
  checks inheriting this session's ignored SIGHUP. All 21 process-group/cancellation
  checks passed when the test child restored default SIGHUP before exec, without
  code changes. Standup 115, drafts 62, jobs 27, Sentry 7, personal 133 assertions
  and harness controls passed. System-scratch logs use the
  `consensus-aggregate-fixes-` prefix: `offline.log` and `signal-default.log`.
  No skill discovery or wiring change.

- **Consensus implementation digest framing (2026-11-06).** Implemented the
  action agreed with Claude against `631a19a` (ID 8). Package file paths and
  contents now use the existing length-prefixed record helper, so different valid
  Python layouts cannot alias through ambiguous concatenation.

  Verification: the valid-layout collision regression failed before the fix,
  then all 53 focused checks passed, including shared-helper provenance and
  installation-relocation controls. All three real legacy archives passed status
  and replay with original/copied file hashes unchanged. System-scratch logs:
  `consensus-framing-before.log`, `consensus-framing-focused.log` and
  `consensus-framing-archives.log`. No skill discovery or wiring change.

- **Consensus runtime provenance and lock diagnostics (2026-11-05).** Implemented
  the two actions agreed with Claude against `276843c` (IDs 7 and 10). Runtime
  fingerprints include the loaded shared harness/environment/process helpers and
  the check-guidance template, with individual hashes and installation-independent
  labels. Older runtime metadata remains unchanged and lacks this helper provenance.
  Read-only access to a lockless legacy record still refuses without writing, but
  identifies the missing lock separately from a missing run. State-inspection
  errors also keep the normal diagnostic path.

  Verification: the new regressions failed before the fixes (all four shared
  inputs and the missing-lock message), then 52 focused checks passed on the final
  code. Controls cover restoring helper bytes, moving an installation, read-only
  lock refusal, a lock-restored disposable record and state-inspection failure.
  All three real legacy archives passed status and replay with original/copied
  file hashes unchanged. The canonical toolkit run passed 518 tests in 1241.082 s
  with 20 opt-in skips, using the documented invocation-only extended deadlines;
  the final focused run also covers the state-inspection refinement.
  System-scratch logs use the `consensus-provenance-lock-` prefix: `before.log`,
  `final-focused.log`, `error-path.log`, `archives.log` and `toolkit.log`.
  No skill discovery or wiring change.

- **Consensus malformed replay state (2026-11-05).** Implemented the action
  agreed with Claude against `dc99f6b` (ID 6). Replay rejects a decoded non-object
  state before reading its fields, using the normal `replay failed:` diagnostic
  with exit 1 and empty stdout instead of an uncaught traceback.

  Verification: the regression failed for all five non-object JSON types before
  the fix, then all 47 focused respond/lifecycle/corpus/telemetry/architecture
  checks passed. All three real legacy archives passed status and replay with
  original and copied file hashes unchanged. Logs in system scratch:
  `consensus-state-object-before.log`, `consensus-state-object-focused.log` and
  `consensus-state-object-archives.log`. No skill discovery or wiring change.

- **Consensus legacy status source pointer (2026-11-05).** Implemented the
  remaining action agreed with Claude against `95b304e` (ID 7). Concise status
  points completed pre-bundle respond archives to `sources/supplied.json`;
  modern runs still point to `sources/bundle.json`.

  Verification: the regression failed before the fix, then all 46 focused
  respond/lifecycle/corpus/telemetry/architecture checks passed. All three real
  legacy archives passed concise/detailed status and replay, with the concise
  pointer naming an existing file and every original/copied file hash unchanged.
  Logs in system scratch: `consensus-source-pointer-before.log`,
  `consensus-source-pointer-focused.log` and `consensus-source-pointer-archives.log`.
  No skill discovery or wiring change.

- **Consensus archive status and corpus history (2026-11-04).** Implemented the
  two actions agreed with Claude against `a1b9ff0` (IDs 3 and 5). Detailed status
  renders original source metadata and anchors for completed pre-bundle format-5
  respond archives after checking their pins. Corpus cases accept explicit
  `findings_history` for both respond closure validators; `history` remains
  command-execution evidence.

  Verification: both regressions failed before the fixes, then all 23 focused
  checks passed. Corpus controls cover both providers, absent/unfixed historical
  roots and the separation from execution credit. All three real legacy archives
  passed concise/detailed status and replay (6/6/9 candidates, 4/2/2 ledgers), with
  original and copied file hashes unchanged. A modified legacy source still fails
  pin validation. Logs are in system scratch: `consensus-status-history-before.log`,
  `consensus-status-history-focused.log` and `consensus-status-history-archives.log`.
  Canonical toolkit verification passed: 515 tests in 1460.313 s, with 20 opt-in
  skips, using the documented invocation-only extended deadlines. Its log is
  `consensus-status-history-toolkit.log`.
  No skill discovery or wiring change.

- **Consensus replay follow-up fixes (2026-11-03).** Implemented the two actions
  agreed with Claude against `d680ba2` (IDs 12 and 15). Replay shares completed
  archive eligibility with the reader, including historical respond-format-5
  records, and sends failure diagnostics to stderr while preserving JSON success
  output and exit 1 on failure. Unsupported in-flight formats remain refused;
  registry/source/execution pin validation and archived bytes are unchanged.

  Verification: both new regressions failed before the fixes; all 21 focused
  lifecycle/telemetry checks passed afterward, including both harness orientations
  and corrupted-evidence controls. All three real legacy respond archives replayed
  successfully (6/6/9 candidates, 4/2/2 ledgers); original and copied files retained
  their hashes. Missing-run replay returned exit 1 with empty stdout and its
  diagnostic on stderr. Canonical toolkit verification passed: 512 tests in
  1277.021 s, with 20 opt-in skips, using the documented invocation-only extended
  deadlines. Logs are in system scratch: `consensus-replay-fixes-before.log`,
  `consensus-replay-fixes-focused.log`, `consensus-replay-fixes-archives.log` and
  `consensus-replay-fixes-toolkit.log`. No skill discovery or wiring change.

- **Remaining consensus review fixes (2026-11-03).** Implemented the four actions
  agreed with Claude against `b1134b8`. New runs initialize their lock so read-only
  replay works before any other command. A run can move to another parent while
  retaining its generated directory name: manifests use the canonical validated
  ledger location and preserve pinned bytes, while foreign run names, execution
  turns and filenames still fail. The durations compatibility test simulates
  Python 3.12 for its forwarding assertion, so it runs on every interpreter. The
  README names the extracted verification reference accurately.

  Verification: the two new regression cases failed before the fixes (all four
  modes for new-run replay, both provider orientations for relocation). The focused
  23-test run passed afterward. The compatibility case passed in separate native
  Python 3.14 and simulated Python 3.11 processes; no actual 3.11 interpreter is
  installed. All 38 acceptance cases passed, and all three retained review
  archives replayed with unchanged file bytes. Full offline verification passed:
  toolkit 509 tests (20 opt-in skips) in 1595.202 s, standup 114, drafts 61, jobs 27,
  Sentry 7, personal 133 assertions and harness controls. The invocation used the
  documented 1800-second leaf / 3600-second outer deadlines; defaults are unchanged.
  Logs are in system scratch: `consensus-final-fixes-before.log`,
  `consensus-final-fixes-focused.log`, `consensus-final-fixes-compat.log`,
  `consensus-final-fixes-replay.log` and `consensus-final-fixes-offline.log`.
  No new skill or wiring change; no installer run.

- **Consensus follow-up fixes (2026-11-03).** Implemented the four actions agreed
  with Claude against `821d81d`. Existing relative-path ledgers now use their
  canonical hash-validated location without rewriting pinned history; absolute
  wrong-run references still fail. Corpus acceptance checks proposal preconditions
  and rejects any round with additions, valid or malformed. Review and assessment
  retry counters no longer label unrelated questions as retries. Retained-run
  replay acquires the existing lock read-only before reading mutable pins, so a
  healthy writer reports contention instead of an instruction to restart.

  Regression evidence: all four focused checks failed before these fixes. The
  30-test focused pure/lifecycle run passed afterward; the replay CLI passed all
  38 acceptance cases, including 16 new rejection controls across review/respond
  and both provider orientations. Both retained review archives replayed with
  unchanged file bytes. Full offline verification passed: toolkit 507 tests
  (20 opt-in skips) in 1371.850 s, standup 114, drafts 61, jobs 27, Sentry 7,
  personal 133 assertions and harness controls. The invocation used the documented
  1800-second leaf / 3600-second outer deadlines; repository defaults are unchanged.
  Logs are in system scratch: `consensus-followup-before.log`,
  `consensus-followup-focused.log`, `consensus-followup-replay.log`,
  `consensus-followup-archives.log` and `consensus-followup-offline.log`.
  No new skill or wiring change; no installer run.

- **Consensus review fixes (2026-11-03).** Implemented the six fixes agreed with
  Claude on the reliability branch. Corpus replay now validates format-7 closure
  and relationship constraints; all ordinary-review fixtures explicitly use that
  format, with six additional rejection controls across both providers. Timeout
  telemetry reads retained stdout rather than recording a false zero; an unreadable
  capture preserves the timeout and leaves its measurement unknown. Default checks
  omit the Python 3.12-only `durations` keyword; explicit profiling on Python 3.11
  reports a missing version prerequisite. Existing run locks are checked before
  diagnosing an interrupted turn, without adding diagnostics to invalid records.
  New execution ledgers store absolute artifact paths, independent of later caller
  directories. Completed legacy archives show their summary and report paths
  without an active-run restart warning; archived bytes are never rewritten.

  Verification: all six regression cases failed against the reviewed code, then
  the focused 60-test run passed. The replay CLI passed all 22 acceptance cases,
  and status read a retained format-5 archive with eight candidates successfully.
  The full offline run collected 504 toolkit tests (20 opt-in skips) in 1480.829 s;
  its sole failure was the existing status mutation's now-stale text anchor. That
  anchor was updated and the full affected mutation gate passed on rerun (130.377 s).
  No production code changed after the full run. Standup 114, drafts 61, jobs 27,
  Sentry 7, personal 133 assertions and harness controls passed. The invocation
  used the documented 1800-second leaf / 3600-second outer deadlines; repository
  defaults remain unchanged. Logs are in system scratch: `consensus-six-before.log`,
  `consensus-six-focused.log`, `consensus-six-offline.log`, `consensus-six-replay.log`
  and `consensus-six-mutation.log`.
  Python 3.11 compatibility is covered by an API simulation, not an installed
  Python 3.11 interpreter. No new skill or wiring change; no installer run.

- **Consensus reliability and measurement (2026-11-02).** The canonical skill is
  now a 130-line router with phase-specific references. Mixed external findings,
  replies and regression discovery route through respond discovery; raw-source
  completeness, independent assessment, every-ID decisions and report-only stopping
  remain mandatory. `consult.py` is a thin isolated-mode entry point into
  `consensus_core/`: protocol, integrity, storage, sources/registry, providers,
  capture, orchestration and rendering/reporting. Shared toolkit helpers and
  provider permissions remain unchanged. Subprocess fixtures copy the whole package
  and replay entry point; mutation anchors fail when absent. Pure protocol/capture
  tests are separated from subprocess contracts. Snapshot, native command parsing,
  judging, assessment validation and closure-validator ASTs were preserved.

  New ordinary reviews use **format 7**, with explicit fixed/refuted/duplicate/
  out-of-scope closure and relationship agreement. Plan/debug remain 5 and respond
  remains 6. Unsupported in-flight ordinary reviews stop before provider calls;
  completed format-5/6/7 candidate archives remain importable without rewriting.
  Legacy withdrawals remain unknown and conservative. Prompt projections remove
  duplicate claims and cumulative output excerpts while retaining full proposals,
  every active ID, provenance/history limits and hash-bound command manifests.
  Unknown candidate fields force the full entry; full raw-source audits remain.

  New runs append optional timing/usage to `metrics.jsonl`. CLI input, native
  output and decoded answer bytes are distinguished; cache read/write/uncached
  input stay separate. Provider total_cost_usd is labeled session-cumulative and
  never added as per-call cost. Interrupted CLI attempts retain start checkpoints
  with unknown duration/output/usage. Malformed optional usage warns; malformed
  execution streams still fail. `list` and concise `status` expose lifecycle,
  phases and failures (`--details` includes full evidence). Diagnostic writes need
  a validated active record and its lock; parent/root lookups and completed,
  malformed or unverified entries remain read-only. Missing active state preserves
  the primary failure in an ancillary record without repair. Zero-exit native
  parsing failures retain decoded stdout/stderr too. Both regressions failed before
  their fixes and passed afterward. Runtime guidance explicitly requires trying the
  documented agent-check wrapper before declaring known startup faults irreparable;
  blind native review commands and shell permissions are unchanged.

  Verification: the canonical coordinator passed toolkit **498 tests, 20 opt-in
  skips**, standup 114, drafts 61, jobs 27, Sentry 7, personal 133 assertions and
  harness controls. Two later diagnostic regressions passed in a 28-test focused
  pure/contract run; current toolkit collection is **500**. The actual replay CLI
  passed a valid ledger control and refused changed hashes, missing raw captures
  and wrong turn identity without modifying the fixture archives. Read-only replay
  of retained candidate runs validated source/execution pins for **64 runs / 94 ledgers**; 30 older-format
  records were refused. Skill validation and reference-link controls passed.
  Ten live verification/debug/respond/follow-up workflows have passing results,
  including the previously credit-blocked Codex respond and follow-up gates, plus
  Codex plugin isolation, Claude plan/session resume and both native guidance
  captures. Runtime evidence: Claude 2.1.316, Codex 0.163.0. Cancellation gates again
  observed escaped shell children and cleaned their fixture children explicitly;
  the process-group limit remains. Antigravity's existing pin is unchanged.

  **Performance target met (2026-11-07) with parallel workers.** The toolkit suite
  runs one process per test class (5 workers on the 10-core phone), longest first;
  the follow-up mutation gate is now one test per control/mutant case
  (`check_parallel_split`). Same commit: serial 568 tests in **1465.7 s**, parallel
  568 tests in **268.5 / 283.7 / 269.6 s**; the whole canonical
  `check-offline.py` (all suites, default 900 s deadlines) passed 3/3 in **305 /
  322 / 317 s**. Every serially ranked test appeared in each parallel run; the
  runner reconciles every discovered ID against worker reports. Earlier history:
  the baseline collected 479 tests and hit
  its 900-second leaf deadline. The passing 498-test toolkit run took **1291.046 s**,
  using an invocation-only 1800-second leaf / 3600-second outer deadline. Repository
  defaults remain 900 seconds. `--durations N` now profiles the canonical runner;
  the three large mutation controls took approximately 132 / 57 / 36 seconds.
  Real cancellation/timeout/heartbeat durations were retained. A 12-pair isolated
  `--help` startup sample measured median 0.231 s before extraction and 0.142 s
  after; it does not establish model-workflow savings. Broader matched provider
  calibration remains unmeasured; the sanitized corpus includes protocol, planning,
  native-stream, mixed-source and calibration seeds. Inspection of 184 retained
  native reports found only prose/non-JSON, so inventory calls remain. Incremental
  reaffirmation, parallel discovery, interrupted-run recovery and provisional
  assessment remain deferred pending separate protocols and measured benefit.
  [Maintenance, replay commands and deferred designs](../toolkit/skills/consensus/references/maintenance.md).
  Evidence is retained in system scratch: `consensus-offline-acceptance.log`,
  `consensus-diagnostics-final.log`, `consensus-replay-negative-controls.log`,
  `consensus-debug-live-revised.log`, `consensus-live-acceptance.log` (four fixture
  lookup failures, corrected in `consensus-live-capture-rerun.log`),
  `consensus-profile-gates.log`, `consensus-guidance-capture.log` and
  `consensus-final-replay-audit.json`. No new skill or wiring change; no installer run.


## Earlier entries (agent-config `docs/STATE.md`, 2026-10 to 2026-11-25)

The feature log kept under the skill's entry in agent-config, as recorded there.

- `toolkit/skills/consensus/` — driver and counterpart harness (Codex or Claude
  Code) agree on a plan before anything is implemented; user-level, so every repo
  ([README](../README.md#consensus-between-harnesses), [SKILL.md](../toolkit/skills/consensus/SKILL.md)).
  - **Claude progress capture (2026-10-31):** native `tool_progress` Bash heartbeats
    no longer invalidate an otherwise complete execution ledger. Recognition requires
    the observed heartbeat flag, synthetic ID, finite nonnegative numeric elapsed time
    and a known Bash parent; progress never supplies completion credit. Malformed
    progress and genuine unknown events still block credit. Regressions reproduce
    the original failure in review and respond assessment, then pass with the parser
    fix; mutation controls detect both removed recognition and credit without a
    terminal result. Focused verification passed 9 tests, including those controls.
    Read-only replay of 11 affected ledgers accepted all 47 heartbeats, preserving
    all 196 completed-command records and removing only the heartbeat limitation.
    A new live 40-second foreground-command gate must observe a correlated heartbeat;
    it passed with Claude 2.1.316. Historical ledgers remain hash-pinned and unchanged.
    Open runs may recover on a new clean captured turn on the same source/session;
    failed/retired or source-changed runs need restarting. No format bump or migration.
    Full offline verification passed: toolkit 455 tests (18 opt-in skips), standup
    114, drafts 61, jobs 27, Sentry 7, personal 133 assertions and harness controls.
    This invocation used the canonical coordinator with an invocation-only 1800-second
    leaf deadline and a 3600-second outer deadline; repository defaults are unchanged.
    Six of eight live gates passed with Claude 2.1.316 and Codex 0.163.0, including
    the heartbeat, native nonzero/stdout, both verification/cancellation workflows,
    Claude follow-up and Claude respond. Codex follow-up and respond failed when
    the workspace ran out of credits; native session logs confirm
    `usage_limit_exceeded` for both. Those two gates remain blocked pending credits,
    not passing. Evidence is retained in system scratch under
    `consensus-heartbeat-offline.log`, `consensus-heartbeat-live.log` and
    `consensus-verify-gates-4jjhoek4/`. The whitespace check passed.
  Live with both counterparts since 2026-10-18; its own review with Codex found
  6 holes in the blind round, and a second branch review agreed in 2 rounds. A
  third round (2026-10-18) retired runs a killed turn leaves unverified, pinned
  `--base` for both counterparts, and replaced the git-state queries with hashing
  git's own files; implementing it found that `git diff` rewrites a stale index
  despite `GIT_OPTIONAL_LOCKS=0`, settled in a follow-up run (gotcha 17).
  On 2026-10-20 a review's blind round became each harness's built-in /review
  (`findings`: `codex exec review --base`, Claude's `/code-review` with read-only
  git), runs end in a report instead of an implementation, review items are tagged
  `[fix]`/`[discuss]`/`[won't fix]` with a location, and an agreed review is written
  out as `threads.md`, merge request threads to paste. Its header ties the line numbers
  to HEAD only for a `--base` run whose agreeing turn saw a clean tree. `--with` defaults to the
  other harness. Live: both findings turns, a Codex review agreed in one round that
  remembered its /review, and Codex driving a Claude findings turn.
  Later on 2026-10-20 a real review agreed although the driver had sent one of seven
  candidates and explained the other six only in a note: agreement covered only the
  items in `plan.md`. Review mode now keeps every candidate in a hashed, append-only
  registry (`candidates.json`), filled by both sides' built-in reviews run headless
  (`findings --side driver|counterpart`), each listed by its own session, plus
  `register` and the counterpart's additions. The driver's `proposal.json` and the
  counterpart's answer must each retain or withdraw every ID with a reason and
  evidence. Agreement is computed from matching dispositions and approved thread
  wording. A dispute ends at the round cap (review default 6) or after two rounds
  without movement (`stalled`, exit 4). A scope digest (HEAD, staged entries and file
  contents, not git's object store) refuses any call after the reviewed code changes.
  Run format 4. The acceptance table and a three-round fixture with each harness as
  counterpart are in `test_consensus.py`. Mutation probes confirmed that bypassing the
  proposal coverage check, the answer coverage check or the disposition comparison
  fails their tests. Live, on a planted-bug repository: with Codex as counterpart
  (Claude's driver-side review), agreed in 2 rounds after Codex's correct objection to
  a thread's wording. With Claude as counterpart (Codex's driver-side review), agreed
  in 1 round. Not seen live: Codex returning an absolute path in a listing (it did in
  the spec's experiment). Its conversion is covered only by the fake tests.
  Posting the threads as GitLab draft notes was built and dropped the same day:
  three review rounds found eleven holes in it (a write token sent to any host or
  redirect, unknown write outcomes, ownership of drafts by text), none in the
  consensus itself, for a gain copy-paste covers. If it returns, make it a separate
  work skill that reads threads, not part of this one.
  - **Follow-up reviews (2026-10-30):** respond gains `--previous RUN` and
    `--discover --base REF`. Supply imports a consistency-checked completed parent
    and any new source/reply bundle; optional native reviews of the full current
    branch precede independent verified assessment and per-ID negotiation. Fresh
    sessions/ledgers never inherit old execution credit. Root finding IDs survive
    generations; known closed history is separate from active candidates, and
    legacy withdrawals with unknown closure are reconsidered. Final-round additions
    remain pending: parent proposal validation reconstructs the pre-addition
    registry hash. Parent files are copied as exact, deduplicated blobs; old state
    and counterpart decisions remain recorded history, not authenticated agreement.
    Replies have source IDs, refs, author/time, mapping and provider flags; resolved
    or "fixed" claims do not close findings. Withdrawal closure and relationship
    targets must agree and count toward progress. Existing findings stay validation
    results; only new discoveries become thread blocks. New respond runs use
    format 6, while review/plan/debug keep 5. Actual old/new loader refusal was
    checked before provider dispatch. The nonempty public GitHub acquisition check
    fetched three inline-comment pages, three review-submission pages and five
    conversation pages at one item per page, preserved the original question and
    both replies, and rejected a fabricated-reply control. This validates acquisition
    and import, not correctness of the remote code; live GitLab acquisition is
    unvalidated. All seven live gates passed with Claude 2.1.314 and Codex 0.163.0,
    including candidate-only and discovery-enabled follow-ups in both orientations,
    command capture and cancellation controls. Escaped fixture children were recorded
    and cleaned by the gates; containment limits are unchanged. Toolkit offline
    verification passed: 413 tests, 17 opt-in skips, including failure controls.
    The suite took 1137 seconds; this invocation extended the coordinator's leaf
    deadline to 1800 seconds (the repository's default remains 900). Skill validation,
    actual old-loader refusal, source-bound reply import and whitespace controls
    also passed. Earlier credit/startup and timing interruptions were not counted
    as passes; the corrected complete runs above supply the verification.
    Protocol and examples: [follow-up.md](../toolkit/skills/consensus/references/follow-up.md).
    A subsequent consensus review agreed on five fixes: inherited findings now
    receive fresh child IDs with remapped duplicate hints; batch target validation
    tolerates unnumbered additions; supplied historical roots use the same exact-claim
    and provenance checks as registration; agreed-empty parents retain usable closed
    history; invalid previous-run paths cannot create stray lock files. Regression
    cases reproduced all five failures before the fixes and cover both harness
    orientations, subsequent generations, supplied/discovered additions and replies.
    Toolkit offline verification passed: 423 tests, 17 opt-in skips, in 980 seconds
    with an invocation-only 1800-second suite deadline. The whitespace check passed
    alongside a failing trailing-space control; repository defaults are unchanged.
    A follow-up consensus also corrected parents whose stored registry contains
    only closed findings: empty input and mapped replies-only children now import
    the closed history without discovery. Regression coverage checks both registry
    representations and both harness orientations, with a mutation control that
    restores the old registry-based emptiness check.
    The next consensus produced four fixes: parent imports use existing
    read-only locks without creating stray files; anonymous paste roots are scoped
    to their run while explicit roots and PR/MR identities are preserved; discovery
    stays pending until both inventories complete; `roots PRIOR_RUN` provides a
    read-only legacy/current root lookup before supplying mapped replies.
    All 59 follow-up tests passed in both harness orientations, including 12
    mutation controls. A real legacy review yielded 11 deterministic roots
    without changing archive files or permissions; a wrong-checkout control
    refused lookup without changing that archive.
    A further follow-up aligned implicit roots for source-bound registration,
    assessment/round additions and supplied items, preventing a provider comment
    from splitting into two active lineages. The guide and refusal diagnostic
    explain keeping complete raw snapshots while mapping already-inherited
    comments through replies. Status handles missing-mode state with the existing
    unsupported-run diagnostic. The live follow-up gate retries valid objections
    with fixture clarification within the run's remaining round budget; failures
    and terminal non-agreement still fail the gate.
    Verification passed: 71 follow-up tests with 14 mutation controls, plus
    185 adjacent tests with one opt-in capture test skipped. Both live follow-up
    gates passed; Claude's parent negotiated a wording objection in two rounds.
    A real completed archive returned 44 roots without changing bytes or modes.
    No new skill or installer wiring.
    The next agreed correction derives PR/MR comment roots from source kind,
    review URL and comment ref, excluding bundle aliases and display labels.
    Refetched metadata therefore preserves closed identities and cannot duplicate
    active inherited findings. Regression coverage includes both provider kinds,
    distinct review/comment controls and a mutation restoring the old identity.
    Existing archived roots stay unchanged; reopening an older identity uses its
    explicit historical root.
    Verification: 75 follow-up tests (15 mutation controls) and 146 core consensus
    tests passed, with one opt-in capture skip. The canonical toolkit run hit its
    inner 900-second limit; split runs covered all 459 collected tests. The other
    238 tests had 17 opt-in skips and one notification duration failure (45s
    observed versus 40s expected); all 44 notification tests passed on rerun.
    The follow-up agreed on two remaining fixes. Imports now recover stable
    provider/comment bindings from pinned ancestor snapshots and reuse the stored
    root even for pre-fix parents; explicit choices resolve ambiguous histories.
    Native review findings from dirty parent content get no inferred commit
    anchor, while explicit source anchors survive. Both properties persist into
    grandchildren; tests include unavailable original archives and mutation
    controls that remove each fix.
    Split offline toolkit checks passed: 87 follow-up tests (18 mutation controls),
    146 core tests (one opt-in skip), and 238 remaining tests (17 opt-in skips).
    Actual `aa2d5f6` provider and dirty-review parents passed compatibility probes;
    the whitespace check and its deliberate-failure control also passed.
    The next agreed fix rejects resolved-root collisions during individual
    addition validation. Assessment and review preserve valid entries around a
    conflicting entry, archive the invalid answer and apply their normal retry
    limits. Regressions cover PR/MR aliases, active and same-batch collisions,
    distinct-comment controls, clean retries and three-invalid-attempt failure.
    The new cases reproduced eight failures before the fix; all six test methods
    passed afterward across both harness fixtures. The complete canonical toolkit
    suite passed: 477 collected, 459 passed and 18 opt-in skips, including 19
    mutation controls. This invocation used an 1800-second leaf deadline and a
    2100-second outer deadline; repository defaults are unchanged. Whitespace
    validation and its deliberate-failure control also passed.
    The latest agreed P3 fix normalizes malformed-parent `AttributeError` failures
    at the existing import boundary. Both `roots` and `supply` now give the normal
    malformed-snapshot diagnostic for wrong-type decision maps. Regression checks
    reproduce the old tracebacks, preserve parent bytes and unsupplied child state,
    and restore valid input to prove that lookup and import still succeed without
    starting a harness. A mutation control removes the added exception handling.
    Both harness fixtures reproduced four failures before the fix and passed
    afterward. Split toolkit checks completed successfully: 146 core tests (one
    opt-in skip), 95 follow-up tests (20 mutation controls), and 238 remaining
    tests (17 opt-in skips): 479 collected, 461 passed and 18 opt-in skips.
    Whitespace validation and its deliberate-failure control also passed.
  - **Narrowed follow-up discovery (2026-11-07):** all 24 recent follow-ups re-ran
    both native reviews over the full branch (e.g. 50 files for a 3-file fix).
    `--discovery-scope auto` (default) now targets `prior-HEAD...HEAD` when the
    parent ran discovery, both checkouts were clean, history is linear with an
    unchanged merge base and no merges; otherwise full, with the reason pinned in
    `sources/discovery.json` alongside the coverage chain. Interaction checks move
    to investigation/assessment, which keep the full branch; inherited findings
    are unaffected. Respond format 8; format-6 archives import as full coverage.
    Plan agreed with Codex (plan run 20261107-1755). Fake-provider tests prove
    orchestration, not model recall; no live interaction-regression gate yet.
  - **Supplied findings / respond (2026-10-29):** candidate-only `new --mode respond` skips native
    discovery reviews. `supply` imports a hashed raw snapshot/listing and freezes
    local code; the driver investigates and pins its initial proposal before the
    counterpart's independent, candidate-only `assess`. Verification is mandatory
    from that first turn, using the existing shell/capture/ledger contract, then
    the regular per-ID agreement loop. Sources, initial decisions and assessments
    are hash-pinned; interrupted imports/turns cannot silently resume. Unknown or
    rebased comment anchors remain visible and assessable, and the report compares
    review-head metadata with the judged local HEAD. Supplied comments are
    validation results, never duplicate new-thread paste blocks; only genuinely
    new additions become draft threads. Acquisition stays read-only driver work,
    with pagination/status recorded; source completeness remains unproven by the
    protocol. Existing format-5 review/plan/debug runs keep their schema and gates;
    the old loader refuses respond's mandatory verification before any provider.
    Offline cases and mutation controls cover both orientations, omitted IDs,
    tampering, retries, source drift, blocked checks and output separation. Live
    gates add true, false, previously fixed and blocked claims for both providers.
    Verification: toolkit passed (369 tests, 15 opt-in skips); all five live gates
    passed with Claude 2.1.312 and Codex 0.163.0, including both respond directions.
    Gate expectations preserve real wording objections and inspect command text
    rather than documentation appearing in captured output. An independent pasted
    findings workflow agreed in one round; actual old-loader and failure controls
    also passed. Those initial paginated GitHub probes returned no review comments;
    the nonempty acquisition check was subsequently completed in the follow-up work above.
    Follow-up fixes accept raw JSON excerpts as well as decoded leaves, reject
    unpaired surrogates before importing, and check registry/source pins after
    every reviewer turn before accepting its answer. Respond registration usage
    names its required source-reference fields.
    Workflow/schema/prompts: [respond.md](../toolkit/skills/consensus/references/respond.md).
    No new skill or installer wiring.
  - **Antigravity counterpart (2026-10-22):** `--with antigravity` supports plan
    and debug from either existing driver. agy 1.4.4 was pinned (removed 2026-11-19, below) by resolved executable,
    version and SHA-256, checked before each turn and answer acceptance, with
    per-process updater suppression. The working directory and agent are controlled, global discovery
    uses a fresh directory, and `inheritCustomizations:false` excludes inherited
    hooks. Global MCP otherwise starts before agent restrictions apply, and
    `--add-dir` lets a target repository shadow the agent: neither is used to expose
    the source tree. Absolute read/search and generated git-context files work with
    the original login in place; no credentials, settings or trust are copied or edited.
    All answers use structured output; resume fallback, malformed/incomplete results,
    executable drift and repository changes refuse agreement. Native stderr is kept.
    Post-call validation runs only after a successful call, preserving setup errors,
    timeouts and cancellation without starting another runtime check on failure;
    the shared repository check still runs on every exit.
    The opt-in gates cover actual writes, project/global hooks and MCP startup,
    manifest/symlink plugins, agent collisions, session memory, cancellation and
    production plan/debug exchanges. Offline tests cover the parser, drivers and
    shared process/tripwire behavior. Review and Antigravity driving remain unsupported.
    Missing or ambiguous driver markers now require `--driver claude|codex` for all
    counterparts; the current format-5 guard requires restarting earlier runs. See
    [the adapter](../adapters/antigravity.md#consensus-provider).
  - **Candidate verification (2026-10-25):** review `new --verify` enables Bash for
    Claude only after both native inventories; Codex keeps its shell. Every answer ID
    needs executed/static/blocked. Blocked agrees only as a retained, approved discuss
    thread; an executed claim needs observed completion in the cumulative source-bound
    ledger, including earlier ask/round turns. Raw events and normalized commands live
    outside the repository and are hash-pinned; unknown capture is visibly incomplete.
    Commands do not attest individual candidate truth, and external runtimes are not
    frozen. Claude retains HARNESS_ENV while Codex inherits the driver environment;
    named missing project prerequisites can block Claude. Both get bytecode disabled
    and system scratch; tests needing writes must use a copy or report the restriction.
    The tripwire's ignored/external/process-group gaps and Termux's unenforced read-only
    setting remain. Live Claude and Codex shell children escaped via separate process
    groups during cancellation; the gate records this and cleans its own sleepers
    explicitly. Group cleanup does not guarantee shell commands stop. Format 5 retires
    all older in-flight runs; completed reports stay readable. Claude background
    launches grant no completion credit; native foreground nonzero error wrappers do.
    Successful stdout saying `Exit code N` leaves missing exit metadata unset. Attempt
    numbers are persisted before scratch setup, and cleanup errors cannot skip the
    repository check or mask the original turn outcome. Offline toolkit checks passed
    (268 tests, 10 opt-in skips); the three live checks passed with Claude 2.1.310 and
    Codex 0.163.0, including isolated nonzero/stdout controls. Re-run the committed opt-in
    [verification gates](../toolkit/tests/test_consensus_verify_gates.py) after either
    CLI updates. No new skill or installer run.
  - **Shared helpers (2026-10-26):** standup, notifications and consensus use
    `toolkit/agent-check/lib/procgroup.py`; caller wrappers retain their result/exception types.
    Cancellation is deferred until Popen yields its handle, and cleanup pipe
    draining has a deadline. A failed cleanup has a distinct error; cancellation
    during cleanup supersedes an earlier ordinary failure, including timeout,
    while the first cancellation stays primary. Signal-handler exceptions are
    tracked separately from cleanup failures, even for Exception-based handlers.
    A follow-up review covered signals during restoration of original handlers:
    their traceback preserves cancellation identity, and an interrupted setter
    is retried. Fixture liveness treats ESRCH while reading an open `/proc` stat
    as stopped. The resume acceptance check now uses a random token independent
    of paths and checks counterpart evidence; an offline control rejects missing
    memory even with a stable session ID. The corrected live check passed.
    Cleanup still cannot reach escaped
    groups, and the existing kill-after-reap PGID reuse race remains documented.
    `harness_config.py` owns the platform environment allowlist and common Claude
    flags/settings. Consensus now disables Chrome and nonessential traffic, while
    preserving project read-deny rules, sessions and native slash commands. See the
    [policy table](../adapters/claude.md). The timer-based dispatcher stays separate.
    Verification: toolkit, standup, Slack/Jira, jobs, Sentry and personal offline
    suites passed, including the personal harness self-test and helper mutation
    probes. All three live Claude/Codex verification gates and the new Claude
    plan/session-resume check passed. Escaped shell children were observed and
    cleaned by the existing live gate; the group limit is unchanged.
    The review's macOS zombie-only EPERM concern remains unverified on that OS;
    macOS support was removed on 2026-10-17. Strict PermissionError handling is
    retained for the supported Termux runtime rather than hiding a failed kill.
  - **Known gaps:** not wired on a personal-only setup (`install.sh` needs
    `work/env`).
  - **Live-browsing release split.** The Antigravity provider lives in
    `consensus_core/antigravity.py`. The first release retains existing read grants,
    native session resume, and the post-turn read check. The packet pilot stays at
    `204ab77` for separate evaluation and archive access. Current usage and gate
    instructions live in the [Antigravity adapter](../adapters/antigravity.md#consensus-provider).
  - **agy 1.5.x and no version pin (2026-11-19):** agy self-updated to 1.5.12 and
    the 1.4.4 pin refused every run. The pin is gone: any version runs, a run refuses
    a mid-run executable change, and a version other than `AGY_VERIFIED_VERSION` (the
    last one the live gates passed on) is reported as unverified. On 1.5.x headless
    reads outside the workspace are auto-denied (except under `$TMPDIR`), so each call
    grants the repository and `RUN/context/` through session-only `--settings`. 1.5
    folds Read/Glob/Grep into `read_file`, which cannot list or search, so the agent
    allowlist is `read_file, finish` and the counterpart gets `RUN/context/files.txt`.
    `manage_task` is granted implicitly but cannot start anything. Gate fixtures moved
    from `$TMPDIR` to `~/.cache`, where a new gate proves ungranted reads are denied;
    an earlier 1.5.12 gate run had passed falsely in `$TMPDIR`. Since agy 1.5.2,
    workspace plugin manifests skip entries outside the repository root, so the
    isolation gate's plugin control moved inside the attached repository.
    A task about files outside the repository (a Termux setup plan reading
    `~/.bashrc`) failed on the first denied read, so `new --read PATH` adds narrow,
    run-fixed grants; the prompt lists all grants and a failure names the reads
    outside them. `--read` refuses the home directory, its parents and `~/.gemini`.
    Review rounds (2026-11-20/21) added: the unverified label keys on version and
    SHA-256; a returned turn whose stream reports a read resolving outside the grants
    (a symlink included) refuses the answer and aborts the run, since a resumed
    conversation could repeat the contents; grant paths with glob/rule characters are
    refused; `new` refuses a state directory whose `RUN/context` could not be granted;
    and a live gate shows agy itself denies a read through a repository symlink to an
    ungranted file. `AGY_VERIFIED_VERSION` is 1.5.13 (sha256 `9eb98c2b…`).
  - **Slimmed after the merge verdict (2026-11-25):** later follow-up rounds had grown
    the agy change from about 400 to 2,600 lines by defending against same-user
    processes and a misbehaving agy, both outside the threat model in
    [merge-verdict.md](../toolkit/skills/consensus/references/merge-verdict.md). Removed,
    by plan agreed with Antigravity: cancellation deferral around the read check;
    scanning failed, timed-out and cancelled turns (spooled byte capture, damaged step
    records, strict UTF-8); withholding agy stdout from `failures.jsonl`; re-validating
    grant targets and kinds between turns; rename-into-place context writes; the
    SSH/history/archive refusals and control-character checks for `--read`; and the
    live gates that only tracked stream-format drift. `process.py`, `metrics.py` and
    `procgroup.py` match main again.
