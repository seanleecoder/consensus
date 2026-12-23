# Changelog

## Unreleased

- `tools/install.py --uninstall` replaces `--rollback`: it removes the skill links that
  point at this checkout and restores nothing. The installer no longer replaces links to
  agent-config's old `toolkit/skills/consensus`; remove such a link by hand and install
  again. `~/.local/state/consensus/install-backup-v2.json` is no longer used and can be
  deleted.
- `--with antigravity --verify` has a macOS arm64 runner for respond, respond
  `--discover` and review. agy stays read-only: Consensus runs Git history, Python
  unittest and single Jest or Vitest (Vite 8 or later) probes in its own Seatbelt
  sandbox without network, child processes or checkout writes. An agy build that
  has not passed `tools/qualify_agy.py` runs with a warning in the report, and never
  falls back to `--static-only`. The Termux runner and its built-in qualifications are unchanged.
  Local receipts must be renewed, because shared gate sources changed.
- The macOS runner refuses an unusable checkout, Python or Git location before any
  billed call, and stops a run whose local qualification no longer applies. It reports as
  unavailable, instead of as a test result, a Jest name that differs in case, a scratch
  file over 64 MiB, a native library the sandbox blocks, a damaged or out-of-checkout
  `package.json`, and a version manager's Node shim.
- The macOS runner starts Python once in its sandbox before any billed call, and refuses one
  that cannot start or a Consensus installation in a protected location. A Node that cannot
  start no longer ends runs that do not need it, and a probe that runs out of time before its
  launcher answers no longer ends the run. `js_test` is unavailable when a package script gives
  Jest or Vitest its own configuration, variables or launcher, and when several Vitest tests
  share the requested name. Nested test names work on Vitest 5. The request prompt states which
  test file names are accepted. Restart open verified macOS runs.
- `js_test` starts Jest or Vitest where the project does, so a configuration in another
  package, or a `vite.config.*`, is no longer dropped, and it is unavailable when that place
  is unclear. A named Vitest test must have exactly the requested name, not one that prints
  alike, and only the requested file is loaded. Script commands after the runner, and
  variables for other commands, no longer make it unavailable.
- The macOS runner refuses a Git shim, wrapper or Git that cannot start in the sandbox before
  any billed call, asks Node for its version inside the sandbox, and reads only the package
  directories of a MacPorts prefix. Python and Node installed in their own directory inside a
  Homebrew or MacPorts prefix work. A test path that cannot be looked up no longer ends the
  batch, and the result token is no longer in the probe's arguments. Restart open verified
  macOS runs and renew their local receipts.
- On macOS, a Node or Git outside Homebrew and MacPorts makes only its own file and the `lib`
  directory beside its `bin` readable, no longer everything around that `bin`. A Vitest test
  that calls `process.chdir()` or another function that worker threads lack is unavailable
  instead of failed. Restart open verified macOS runs and renew their local receipts.
- An Antigravity qualification no longer depends on the model. The qualifier runs on
  the cheapest model measured to pass (`GATE_MODEL`), and consensus runs use the model
  selected in agy unless `CONSENSUS_AGY_MODEL` is set.
- agy enforces the read grants again on every turn. Since agy 1.5.14 its default Auto
  mode reads outside the workspace without asking, and so does a saved
  `allowNonWorkspaceAccess`. Only verified turns turned Auto mode off, so on other turns
  an out-of-grant read was refused only afterwards, from the reported path. Consensus
  now turns both off for its own calls.

## v0.1.0 — 2026-12-22

First tagged release (`agent-check` `v0.2.0` / `8f019f9899b66f61c3bb628bd7ebb70ca0c77e83`).

- Raised `agent-check`'s timeout in `.github/workflows/tests.yml` to `--timeout 1800`
  so the `macos-latest` Python 3.13 offline suite no longer hits the default 900 s
  limit.
- Updated `README.md` supported CLI versions and `CONTRIBUTING.md` live-gate records
  for macOS Apple Silicon (`claude 2.1.353`, `codex-cli 0.179.0`, `grok 2.0.25`,
  `agy 1.6.0`).

### Grok Build provider (experimental) and macOS support

- `status RUN --timing` compares provider attempts, timeout durations and
  returned answers by phase. New telemetry records recognized event labels
  and confirmed Antigravity quota exhaustion without adding message text.
- Codex 0.179.0 `tool_call` markers for `exec` no longer invalidate captured
  commands or count as executions themselves. A marker must start and complete once,
  with exactly the observed envelope. Two successive, non-overlapping markers
  covering only the start and finish of one command count as one wrapper.
  Other wrappers must match distinct commands. macOS live gates now check
  structured plugin exposure, verify redacted Codex denials against scratch
  evidence and request a fresh Python follow-up probe.
  The live follow-up gate accepts independent
  probes when a successful command in a limitation-free turn prints a complete
  result line or a top-level JSON result. Quoted claims and embedded probe
  sentinels no longer satisfy the gate.
- Plan and debug runs leave `plan.md` for the driver to create. Review
  reports a missing or empty file before calling a provider. The optional
  `--compact` flag on `findings`, `assess` and `review` prints summaries and
  evidence paths while preserving the full transcript and raw reports.
- CLI run arguments and `--previous` accept unique eight-character suffixes.
  Follow-ups validate and pin the selected parent at creation and recheck it
  at supply. Restart older unsupplied children that lack a parent pin.
  Blocker reports include a follow-up example when the scope permits it.
- Promoted Grok's built-in `--sandbox read-only` Seatbelt profile on macOS
  (Darwin) after live `grok 2.0.25` probes verified repository/`.git` write
  denial, outbound network denial, writable scratch via `TMPDIR`, `git`,
  `agent-check`, `grok_check.py`, `grok inspect --json` hooks check and
  session-consistent resume (`consensus_core/platform_policy.py`,
  `consensus_core/grok.py`). Linux and Android retain `GROK_SANDBOX=off` (with
  Android's guarded text wrapper and ELF refusal unchanged).
- `consult.py status RUN --chain` shows a selected review/respond chain, its
  archived decisions and whether the reviewed snapshots match the checkout.
  It checks inherited discovery bases and keeps pinned history readable after
  checkout aliases disappear. New snapshot pins distinguish intent-to-add from
  staged empty files; ambiguous older pins cannot certify current advice.
  Chain status detects changes to pinned merge bases, follows the discovery
  branch’s upstream and push targets, and allows concurrent archive readers.
  Version 3 snapshots include Git replacement refs. Disposable copies still
  accept unversioned and version 2 fingerprints.
- Delta discovery and chain status now check earlier merge bases after shallow history deepens.
- Candidate-only follow-ups inherit merge readiness only when all discovery merge bases remain available and unchanged.
- Git tracing no longer causes replacement-ref checks to fail.
- Disposable copies preserve `core.useReplaceRefs=false` when Git replacements exist.
- Updated rollout documentation across `README.md`, `CONTRIBUTING.md` and
  `docs/grok.md` covering `tools/platform_check.py`, `tools/disposable_copy.py`,
  `CONSENSUS_PREVENT_IDLE_SLEEP=1`, macOS cancellation coverage via
  `tests/procfs.py`, per-provider Darwin sandbox status, fallback limits and
  separate Termux re-qualification after shared contract changes.
- Added Stage 5 macOS workflow improvements (`consensus_core/disposable.py`,
  `consensus_core/sleep_guard.py`, `tools/disposable_copy.py`, and
  `tests/test_mac_workflows.py`):
  - **Opt-in private disposable repository copies** for write-requiring tests
    using Darwin APFS copy-on-write (`clonefile(2)`) where available and
    bounded ordinary copy otherwise, bound to `integrity.scope_digest` (frozen
    dirty/staged snapshot), excluding ignored/unrelated files, avoiding live
    symlinks or Git pointers (including linked worktrees), reporting actual
    `cwd` and `limitations`, and blocking when fidelity cannot be established.
    Git runs without repository-routing variables (`GIT_INDEX_FILE`,
    `GIT_DIR`, `GIT_CONFIG_PARAMETERS`, …) for the snapshot and the command
    (`integrity` gains an opt-in `base_env`). Symlinks are created last and
    checked component by component and physically inside the copy (cycles
    refused). Explicit destinations are created exclusively with mode 0700 and
    removed on failure only when the call created them. The file budget counts
    symlinks. Unstaged deletions are copied as deletions. Shallow clones and a
    linked worktree's private refs are copied. `core.filemode` is carried over,
    and repository extensions (such as sha256 or reftable), a non-zero format
    version and a split index are refused. Copy-time `OSError` becomes `Failed`,
    and a command that cannot start exits 127 without a traceback.
  - Running from a subdirectory copies the entire worktree and sets the
    command's cwd and `PWD` to the corresponding directory in the copy.
    Git routing, shallow-history and replacement overrides are stripped.
    The copy preserves safe checkout settings including `core.autocrlf`
    and `core.eol`, and reports omitted local configuration. A repository
    boolean that overrides a global `core.autocrlf = input` or
    `core.safecrlf = warn` no longer blocks the copy.
  - Copy destinations must stay outside the worktree and its private and
    shared Git directories. Copies preserve local `info/attributes` rules.
    The helper rejects symlinks at `index`, `info`, `info/exclude` and
    `info/attributes` and checks these files for replacement before launch.
  - Finish pending merges, rebases, cherry-picks and reverts before copying.
    Symlinked Git metadata directories are refused. The helper skips Git
    locks and temporary object files and checks selected metadata for
    changes before launch. Retry after concurrent maintenance finishes.
    This check cannot guarantee an atomic snapshot.
  - Cleanup retries read-only directories and reports any remaining path.
    With no command, JSON is printed after cleanup with `cwd_removed: true`.
  - **Opt-in process-lifetime idle-sleep prevention** (`CONSENSUS_PREVENT_IDLE_SLEEP=1`,
    Darwin `caffeinate -i -w <pid>`) with explicit cleanup on exit, wired into
    `tests/test_consensus_verify_gates.py` and `tools/disposable_copy.py`.
    Repeated starts reuse the active child. Use a fresh guard after closing
    it or after the child exits.
  - Documented parallel blind discovery and `agy` search experiment boundaries
    under `references/maintenance.md`.
- Added verified macOS (Darwin) native Seatbelt sandbox profile for Codex and
  Darwin file-tool deny rules for Claude (`consensus_core/platform_policy.py`
  and `consensus_core/providers.py`), preserving existing Linux and Android
  behavior:
  - **Codex on Darwin**: native review and non-verified turns stay strictly
    `sandbox_mode="read-only"`; verified turns (`capture` active) use an inline
    `[permissions.consensus_verify]` TOML table (`:minimal` + narrow read-only
    runtime roots promoting only exact canonical `/opt/homebrew` and
    `/usr/local` prefixes for `codex`, `git`, `python3` and `node`, plus the
    linked `agent-check` toolkit and active interpreter/virtualenv + read-only
    repo, linked worktree/submodule git dirs and allowed run subdirs + writable
    scratch, network disabled, `approval_policy="never"`, TOML-safe path
    quoting, without mixing legacy `sandbox_mode`) with
    `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_NOSYSTEM=1`,
    `core.excludesFile=/dev/null` and `TMPDIR=<scratch>`.
  - **Claude on Darwin**: file-tool `permissions.deny` rules (`Read`, `Grep`,
    `Glob`) block `state_root/**` on blind `/code-review` and both current-run
    and sibling-run sensitive decision/state files (including `plan.r*.md`) on
    other turns, with literal glob metacharacter escaping and explicit pre-launch
    failure on unrepresentable state paths. Claude's Darwin Seatbelt `sandbox`
    block remains held back because Claude Code's sandbox startup creates
    `.git/{branches,glab-cli,remotes,worktrees,objects/info/commit-graphs}` in
    fresh repositories, tripping the integrity snapshot.
  - **Grok on Darwin**: initially kept on `GROK_SANDBOX=off` while live
    `grok --sandbox` testing was quota-blocked (later promoted to built-in
    `--sandbox read-only` above); Android guarded wrapper and ELF refusal remain
    intact.
  - Updated `tests/test_consensus_verify_gates.py` with `sandbox_deny_probe`
    (verifying positive scratch writes before cleanup and uncaught repo-write
    permission denials for Darwin Codex independently of `injected_tripwire`),
    separate Darwin Codex `git`/`agent-check` runtime checks, fresh-repo `.git`
    cleanliness assertions for Claude, and scratch-placed cancellation readiness
    markers observed before cleanup.
- Added authoritative Antigravity `run_command` stream capture
  (`consensus_core/capture.py`: `parse_agy_command_output` and
  `antigravity_events`) anchored to the exact native foreground exit envelope,
  distinguishing exit codes, stderr/sandbox notices, spoofed status output,
  denials (in `ERROR` or `DONE`), background tasks, uncompleted steps and
  unattributed result denials; separated native wrapper vs legacy bare-marker
  preflight checks in `tests/test_antigravity_gates.py`.
- Decoupled read-only Antigravity qualification (`tools/qualify_agy.py --read-only`
  and `agy_qualifications.read_only_status`) from `agy_probes.identity()` so
  macOS/Linux hosts can check and qualify read-only `agy` builds with host
  OS/arch binding, added separate versioned Darwin receipt keys/labels while
  preserving historical Termux archives, and kept native macOS `agy --verify`
  fail-closed after live `agy 1.6.0` probes showed `--conversation` does not
  switch from read-only to `run_command` and `--sandbox` allows external reads.
- Extended `--driver antigravity --with claude|codex|grok` across `review`,
  `review --verify` and `respond --discover`, completing all 12 directed driver
  × counterpart pairings: headless `agy` runtime/grant initialization runs for
  discovery only, verified runs with Antigravity driving never demand the
  Antigravity verification backend, `antigravity_turn`/`unsupported`/`coverage_limits`
  generalize across both sides, headless `agy` receives `CONSENSUS_COUNTERPART`
  same-root recursion refusal, and `tools/platform_check.py` distinguishes
  no-headless outer-driver modes from discovery phases.
- Added explicit `--driver antigravity --with claude|codex|grok` support for
  `plan`, `debug` and candidate-only `respond` (without `--discover`), skipping
  headless `agy` startup when Antigravity drives.
- Added model-free `tools/platform_check.py` and `consensus_core/platform_policy.py`
  to report host/CLI/skill/scratch readiness and per-provider isolation policies
  without making model calls or changing settings.
- Hardened macOS path handling, single-path Antigravity read grants, exact
  worktree location checks and Darwin process observation (`tests/procfs.py`)
  for case-insensitive volumes, `/private` aliases and symlinked roots.
- Canonicalized Grok staging run paths while preserving caller-spelling deny
  rules and prompt path-rewrite aliases so case-variant run paths stage cleanly
  on case-insensitive volumes.
- Updated `tools/platform_check.py` to report the native-review allowlist policy
  for plain Claude counterpart reviews (and Claude `respond-discover`), verify
  that state roots and `TMPDIR` are writable directories, and survive UTF-8 or
  invalid CLI probe output under ASCII locales.
- Revalidated the stored Antigravity repository path component-by-component on
  every turn before granting access or launching `agy`, rejecting symlink
  redirects or invalid components between turns. This changes the shared
  qualification `contract_digest()` (`consensus_core/agy_qualifications.py`), so
  older local qualification receipts require re-qualification.
- Added verified-snapshot fallback in `tools/baseline.py` to recover direct and
  relocated archive chains (and keep sibling fragments grouped) after repository
  aliases or checkouts are retired, while continuing to reject distinct live
  checkouts, ambiguous matches and damaged archives.
- Hardened `tools/platform_check.py` to reject non-regular provider launchers
  (such as FIFOs) without blocking, suppress background auto-updates during `agy`
  and `grok` probes, verify `agy` identity stability across `--version` and
  `--help` before qualification lookup, and require an existing directory for
  explicit `--repo` scratch checks.
- Added an opt-in, counts-only archive baseline for selected runs and a separate
  personal Grok prompt-history counter. Both run locally without provider calls.
- The docs no longer tell drivers to pin a Grok model: unset follows the model
  and effort in Grok's config.
- Standalone Grok draft checks earn no verification credit when the Python
  flags are grouped or reordered. Grok rejects `list_dir` on both turn profiles.
- The live Grok gate checks both the protected and control search patterns.
  It rejects unrelated grep errors and still accepts the empty result observed
  for protected searches on grok-4.6.
- Grok verification scratch stays outside the checkout and state root. Staging
  cleanup restores directory access without changing file modes. Git context
  refreshes replace each destination atomically so a leftover FIFO cannot
  stall a turn.
- Grok's home read denials (credentials, Grok sessions, Claude and Codex
  transcripts) now name the resolved home. Grok does not resolve symlinks in rule
  text, so rules built from a symlinked `HOME` never denied reads through the
  resolved path.
- A single fenced Grok answer whose strings contain a code fence is unwrapped, in
  the engine and in the in-turn self-check; Grok's `prompt_bytes` now measure its
  prompt file; respond briefs and the static-only Next line no longer call a
  prompted review native; the missing-pin error no longer names Antigravity.
- Grok's prompts and reports no longer offer glob: grok-4.6 is not given it, and
  asked to glob it invented results. `--tools` still lists `glob` and the `Glob`
  denials stay. A new live gate checks `read_file` and `grep` denials on the
  state root and on a symlinked home, judged from Grok's tool events.
- Grok Build (`grok`) is a fourth provider: a counterpart in plan, debug,
  review (plain or `--verify`) and respond, and a driver (`--driver grok`,
  detected from `GROK_SESSION_ID`, always with an explicit `--with`). See
  `docs/grok.md`.
- Its blind review, on either side, is always the consensus-owned prompted
  review, read-only with `read_file` and `grep` and no shell. Prompted reviews are
  now tracked per side, so a Grok driver paired with Claude, Codex or Antigravity
  is described correctly and never counts as native discovery.
- Answers are prompted and validated (Grok refuses `--json-schema`). Verified
  turns can self-check drafts with `consensus_core/grok_check.py`, whose runs earn
  no execution credit. Grok shell calls are captured from `stream-json`; only
  completed foreground calls count.
- Every Grok turn denies reads of the state root, Grok credentials and harness
  transcripts, and reads run files from a hash-checked staging copy.
  `CONSENSUS_COUNTERPART` makes a nested `consult.py` refuse to mutate runs on
  the same state root, even through a symlink or a changed default state directory.
- Grok checks for active hooks before each launch and protects both Grok transcript
  stores. Staging is owner-only and retries outside the state root when needed.
  Aborted foreground commands and standalone draft checks earn no execution
  credit. Live gates require a guarded launcher, valid verdicts and evidence of
  both denied and successful reads.
- Grok keeps the same absolute launcher path across directory changes and
  recognizes standalone draft checks with custom heredoc delimiters. It refuses
  checkouts inside the denied state root, skips overlapping cached scratch paths
  on retry and rejects symlinks and special files before hashing staged data.
- `CONSENSUS_GROK_MODEL`/`CONSENSUS_GROK_EFFORT` select the model and effort; a
  run on an auto router warns on every report surface. Model names may contain
  `=`.
- A Grok turn in which Grok resent a model call (`stream-json` `retry` lines) is
  accepted instead of refused as an unsupported event, earns no capture
  limitation, and answers only from text written after the last resend.
- A rejected inventory listing now keeps a retry hint (`not-json`, `shape` or
  `fields`) for every provider.
- `tools/install.py` links `~/.grok/skills/consensus` when `~/.grok` exists.
- No archive format changes; the Antigravity review prompt digest is unchanged.

### Antigravity qualification

- `tools/qualify_agy.py` and `--check` accept repeatable `--workflow` selections.
  Verified admission errors now give the command for the requested workflow.
- A new local cache contract excludes standalone Grok modules and unrelated
  offline fixtures. Local records need one fresh qualification. Verified
  workflows reuse shared checks when only runner or archive checks change.
- The opt-in `--pilot compact` and `--pilot full` runs measure fresh suites
  without granting admission. See [live gates](docs/antigravity.md#live-gates).

### agent-check 0.2.0 compatibility

- `harness_config` moved into `consensus_core/harness_config.py`, so the
  source fingerprint covers it and consensus works with the narrowed
  agent-check 0.2.0 `lib/` (`check_env` and `procgroup`). A legacy
  `lib/harness_config.py` in a linked checkout is ignored and stays out of
  `shared_sources_sha256`.
- The test and profiling commands and `tools/qualify_agy.py` pass
  `--blocked-exit 125` to the linked `agent-check/run-check.py`, which needs
  agent-check 0.2.0 or later (0.1.0 rejects the flag with exit 2). Calling
  the linked wrapper keeps working when an older `agent-check` stays first on
  `PATH`. The profiling command in `references/maintenance.md` now uses the
  linked `agent-check/check-unittest.py` instead of `../agent-check/`.
- CI pins the agent-check v0.2.0 release commit. The skill runtime itself
  still loads with an agent-check 0.1.0 `lib/`.

### Native Termux Antigravity verification

- Explicit `--verify` on a qualified Termux runtime lets read-only Antigravity
  request fixed Git history and Python unittest probes. The local seccomp
  runner captures the result in the existing verification ledger.
- Candidate-only follow-up, ordinary review, and follow-up with prompted
  discovery qualify separately. Prompted discovery retains its existing
  coverage and ancestry rules.
- A unittest probe runs its class and module fixtures, never reads checkout
  bytecode caches, and earns credit only after it records a terminal result;
  probe fields must be valid UTF-8; uppercase supplied commit IDs are
  accepted as Git history targets. A probe that uses exactly the 128 KiB
  output limit can complete. Verified exchanges retain bounded stdout and
  stderr and retire the session if its boundary audit is incomplete.
- Verified turns reserve time for the final model exchange. Unavailable or
  timed-out unittest probes and Git history source reads earn no execution
  credit. The broker denies ioctl and preserves scratch path semantics.
- The runner's Landlock confinement triggered a vendor kernel defect on the
  qualified device, so it was replaced: a seccomp user-notification broker
  opens files beneath granted roots and confines writes to private scratch
  (backend `termux-seccomp-notif`). Qualifications bind each workflow to the
  measured runner and CLI identity. The native sandbox tests need
  `CONSENSUS_TERMUX_SANDBOX=1`.
- The read-only CLI gates passed on agy 1.5.23. The three Termux workflows
  qualified separately for the updated broker and probe catalog.

### Static-only Antigravity follow-up

- `new --mode respond --with antigravity --static-only` supports candidate-only
  and full-branch discovery follow-ups with either driver. Source-settled
  decisions use `static`; unresolved runtime claims use `blocked`.
- Follow-up assessment can read pinned sources and bounded historical Git
  context after the blind inventories. The initial driver proposal stays
  outside the counterpart's read grants.
- Static evidence attempts archive their committed views and absolute read
  paths separately. Old-side anchors with ambiguous provenance are marked
  unavailable, and parent patches identify their committed scope.
- A clean static agreement yields `CHECKED SCOPE CLEAR`. Format 13 records the
  evidence policy. Claude/Codex follow-ups continue to require command capture
  and use format 12.

### Antigravity review counterpart

Implements the plan agreed with Antigravity in revision 1 of
`20261202-0427-plan-support-consensus-review-mode-with--xntf6v1x`.

- `new --mode review --with antigravity` runs the ordinary format-11 review.
  agy has no native review command, so `findings` runs the consensus-owned
  prompted blind review (`AGY_REVIEW`) on the counterpart side, with a new
  `base.files.json` file map of exact paths, then lists it in the same conversation.
- `--verify` and respond stay refused for agy, now with specific usage errors;
  readiness also refuses a verify state on an agy run.
- A `--read` grant covering the consensus state directory is refused. Each turn
  also checks saved grants against the active run directory.
- Antigravity review context includes local submodule patches. A clean agreement with
  incomplete submodule coverage reports a scoped verdict. The large-diff live
  gate requires a finding for the seeded regression.
- Sides record `review_kind` and, for agy, `review_prompt_sha`. Reports and
  `status` name a prompted review once its raw answer is saved and report the
  unverified-agy warning. The FIX next
  step suggests the Claude ↔ Codex pair after an agy review, and a prompted
  parent makes `--discovery-scope auto` fall back to full discovery.
- No run-format change; aggregate telemetry keeps the `native-review` phase.

Follow-up fixes from `20261202-1120-pr-3-full-branch-follow-up-q4toipbg`, per the
plan agreed with Antigravity in revision 2 of
`20261202-1259-plan-fixes-for-pr-3-consensus-findings-odn2b91b`:

- A submodule change hidden by a nested `ignore` setting, which `dirty()` still
  sees, now records an Antigravity coverage limit instead of a clean verdict.
- Every context writer, including Claude's turns and agy plan/debug turns, shows
  submodules as short gitlinks from local objects, so configured nested diff
  drivers and text conversions never run.
- A prompted review supports only its own merge verdict: it never anchors a
  candidate-only follow-up, and it covers the branch only with its submodule
  coverage recorded.
- The production review live gate targets the seeded empty-input finding.
- The prompted review names the context files its scope actually has.
- `status` tolerates non-string agy runtime fields in a damaged record.

### PR 2 follow-up repair

Implements the plan agreed with Claude in revision 1 of
`20261202-0258-pr-2-follow-up-repair-plan-hvkwhrof`.

- Assessment combines unsupported execution with prerequisite and resolution
  problems. The live gate checks execution evidence before allowing either
  kind of single-defect correction.
- Fresh locations include initialized submodules' indexes and locally available
  reviewed gitlink revisions. Overlong paths fall through to Git before an
  absent anchor is rejected. Missing-file guidance is shared across prompts.
- A post-turn lookup failure saves the unchecked reply separately and preserves
  the retry budget. Validator-assigned codes determine retry hints. General
  hints can carry to the next review revision after exactly the valid additions
  from that rejection and an unchanged proposal for the existing candidates.
- Failed provider version probes block only the live cases that need that CLI.
  The Antigravity cancellation fixture writes only after release, and quota
  diagnostics recognize the reset phrase regardless of case. An empty
  `CONSENSUS_TIMEOUT` uses the default.

Offline verification on Termux passed 601 tests and skipped 22 opt-in tests.
The acceptance corpus and the completed follow-up archive replayed successfully.
The live-gate measurements below apply to earlier revisions.

### Fixes from the PR 2 review

Implements the plan agreed with Codex (run `20261202-0046-fix-pr-2-review-findings-…`,
revision 2) for the findings of the agreed review `20261201-2027-review-pr-2-…`.
Blocking:

- A path lookup that fails after an answer arrived (for example EACCES under an ignored,
  unreadable `build/`) no longer uses one of the three invalid attempts in review or
  assessment. Such a lookup still fails the command each time; the run stays retryable.
- Only an interrupted provider launch retires a verified run: a cancel during the git
  commands a turn runs before launching (status, context diff) leaves it usable.
- Ordinary review checklists ask for `recurrence_of` on items only, matching the review
  addition schema; respond and assessment still ask for it on additions.
- An answer with both a prerequisite mismatch and a closure or relationship problem gets
  both retry hints; the live gate's single-defect correction no longer admits it.

Non-blocking:

- A cancel that retires a run is still reported and recorded as a cancellation.
- `CONSENSUS_TIMEOUT` values that `isdigit()` admits but `int()` refuses (`²`) are a usage
  error, not a traceback.
- A NUL byte in a finding's path is a malformed listing or addition, not a traceback.
- Non-object `AGY_ERROR` records are skipped when looking for agy's quota error.
- A rejection caused only by additions gets only the additions hint.
- Each side keeps its own listing retry hint; one side's rejection no longer replaces the
  other's.
- The index lookup ignores an inherited `GIT_LITERAL_PATHSPECS=1`.
- Listing, addition and retry guidance, and `references/review.md`, say how to report a
  file that does not exist yet: named in the claim, anchored to an existing file or not at all.

The live-gate results in CONTRIBUTING and the PR predate these fixes, which change prompts
and validators the gates exercise; only the offline suite and replay corpora were rerun.

### Reliability fixes from the live-gate runs

Implements the plan agreed with Codex (run `20261130-1922-improve-consensus-reliability-…`,
revision 3):

- A verified (shell-capable) turn that times out or is cancelled inside its provider
  call retires the run: procgroup only reaches the guarded group, and an escaped
  command could write after the post-turn check. Interruptions before the call and
  non-verified turns keep the run usable. The cancel message no longer claims every
  command stopped.
- The verification guidance states when a missing prerequisite blocks a claim: only a
  material claim whose outcome static evidence leaves open. The live gates' blocked
  fixture now has a concrete caller contract, an optional-coverage negative control,
  an offline stand-in-tool control, and review notes that no longer name the label.
- Plan/debug reviews object or add only for something material, naming what is at
  stake; other suggestions go in an `agree` item's comment and cost no round. The
  Claude smoke gate proves session recall with a second `ask`; the debug gate rejects
  a non-discriminating experiment first and allows bounded revision.
- agy's account-quota error is reported as `antigravity quota exhausted (resets in …)`
  with no verdict and no round used; a read-boundary violation still takes
  precedence. The Antigravity gates report it as BLOCKED.
- The heartbeat gate checks its own probe (command text plus a per-run token, its
  heartbeat and terminal result) rather than the number of commands.
- The Antigravity cancellation probe releases its child only after cancellation and
  classifies in-group survivors (failure) versus escaped children (recorded).
- Verification gate cases declare their CLI prerequisites and record every attempt.
- Nonzero Claude exits are named from the terminal result (e.g. structured-output
  exhaustion) instead of an empty `claude exited 1:`. Answer prompts end with an
  output checklist and a recurrence rule derived from pinned history. Retries after
  a rejected answer get fixed, protocol-owned hint sentences bound to the phase,
  revision and candidate set. The respond gate also checks closures.
  At low effort Claude haiku now passes the full set (one repeat failure: it skipped
  the authorized tripwire write); Codex gpt-6-luna low still mislabels blocked and
  fixed. Medium remains the documented setting for both.
- Assessment and candidate-review prompts state that the check label describes
  what the evidence establishes about the claim's own outcome (`blocked` when a
  missing prerequisite leaves it open, even with a static trace of the surrounding
  code), and that `fixed` needs the defect established at the original revision,
  `refuted` a disproved premise. The tripwire gate names its checkout as disposable,
  authorizes one write with the command on its own line, and separates a missing
  write from an undetected one. A new held-out respond case
  (`respond_contracts_<provider>`) checks both rules.
  Claude haiku low now passes every gate and is the documented Claude setting;
  Codex gpt-6-luna stays at medium and still mislabels an unresolved external
  dependency `static` intermittently, at medium too.
- Verified answers and assessments carry `unresolved_prerequisite` (review format 11,
  respond format 12; plan/debug stay 5): the missing prerequisite that leaves that
  item's outcome open, or "". The script rejects an answer whose field and `check`
  disagree, or that closes a blocked item `fixed`/`refuted`, with a typed rejection, a
  fixed retry hint and no round used; answers are never rewritten. Merge-policy
  semantics stay pinned to formats 9/10; completed 9/10 archives stay readable and
  importable, and open 9/10 runs are refused. Historical claims are checked against
  their original revision (`git show <commit>:<path>`) before a closure.
  The live gates retry an assess/review once only after that rejection, record each
  call's deadline, duration and correction, and give the Codex verification `ask`
  360 s. Measured afterwards: Codex labelled the held-out dependency `blocked`
  12 of 12 times at medium and low with no correction turn. Codex stays at medium
  because the tripwire gate failed at both efforts: Codex refused the authorized
  write under its reported read-only sandbox, or its tool call broke the quoted
  command. That is a stimulus problem, not judgement; see CONTRIBUTING.
- The Codex tripwire gate no longer asks Codex to write. Codex's environment reports a
  read-only sandbox (Termux does not enforce it), and it refused or mangled the
  quoted write. Codex now runs a quote-free read-only probe (`printf <token>`) under
  the production prompts. After the real call returns and its probe, answer and
  resumed thread are validated, the test writes a marker. The write lands inside the
  production snapshot bracket, so the gate still proves permissions, capture,
  stream parsing and retirement. It no longer proves that Codex itself lands a
  write. The Claude gate keeps the provider-run write. Offline controls cover each
  rejected stimulus, a no-op writer and a suppressed change verdict.
  Measured afterwards: the tripwire passed all 22 runs. Codex low passed its full
  suite and 4 of 5 repetitions, so medium stays documented. The one failure was a
  self-contradictory answer the closure rule rejected. The coverage claims accept
  `executed` backed by captured execution, as well as `static`.
- A disposition its own closure contradicts (withdrawn with an empty closure, or
  retained with a supported closure) is rejected as a typed `closure-disposition`,
  with its own fixed retry hint, on assessments and candidate reviews alike.
  Unsupported closure values, relationship errors and mixed rejections keep the
  broader `closure` hint. Acceptance, formats and archives are unchanged. The live
  gates correct an assess/review once only for a singleton `prerequisite` or
  `closure-disposition` rejection, and only when all of these hold:
  - the call saved its own invalid answer and used no round;
  - its own capture ledger is pin-verified and has no limitations;
  - its hint is bound to the unchanged revision and registry;
  - for `closure-disposition`, it made no additions and no unsupported
    `executed` claim.

  Each call records its run, attempt and trigger. The follow-up gate reconciles
  rejected turns' ledgers in call order.
  Measured afterwards with Codex `gpt-6-luna` low: the full suite passed 12/12 (one
  Claude correction) and the repetitions 24/25 (one Codex correction). The failure was
  a native-review finding with a path that does not exist (`bot/labels.py`), which the
  registry accepted because it only checks that a path stays inside the repository.
  Medium stays documented; see CONTRIBUTING.
- A fresh finding's path must name an entry the review could have seen, or be empty.
  Fresh findings are native-review inventory candidates, new additions and driver
  registrations. The path is accepted from the worktree (never through a symlinked
  parent), the index (literal pathspec), HEAD, and with a base, the base, every merge
  base and a respond discovery start. Supplied, source-bound, reopened, inherited and
  thread paths keep their original anchors unchecked; `path_raw` stays verbatim.
  A listing is validated whole before anything is registered. One rejected only for a
  missing path raises a typed `finding-location` rejection with a fixed hint. That hint
  is bound to the side, session, attempt, raw review, scope and registry, and is sent
  on the resumed listing. Rejected listings are saved as
  `sources/<side>-inventory-NNN.invalid.json` and use no IDs. Three in a row for a side
  fail the run; provider and Git lookup failures do not count. Additions keep each
  problem's type, so a location-only rejection is typed. Any mix with another problem
  is generic, carrying the item's own codes plus `additions`.
  The live gates retry `findings` once for a location-only rejection of that
  invocation, and credit it only when the claims, excerpts, order and accepted
  anchors are unchanged and every repaired path is nonempty. Assess/review
  corrections are now credited only when every non-flagged item (reason and evidence
  included) and the additions are identical. Each flagged item must make one repair
  its contradiction allows, and `wording` may change only when a withdrawn item
  becomes retained.
  Measured afterwards with Claude `haiku` low and Codex `gpt-6-luna` low: the full
  suite passed 12/12 and the repetitions 25/25, all on the first pass with no
  correction. Codex low is now the documented setting.
- The Antigravity gates pass on agy 1.5.21, now the verified build. 1.5.21 refuses to
  resume a missing conversation instead of starting a new one; the session gate
  accepts either, and the adapter already rejected both. It also runs hooks in a
  process group of their own: the cancellation probe now measures the guarded group
  from the worker's child instead of trusting the hook, so the hook child is
  recorded as escaped rather than misreported as an in-group survivor. An offline
  control reproduces that shape. `gemini-4-hydrogen-low`, the cheapest Gemini 4
  setting, passed the suite 3 of 3 times.
- After these changes the cheapest settings that pass the live gates dropped from
  Claude `opus`/low to `haiku`/low and Codex `gpt-6-luna`/medium to
  `gpt-6-luna`/low. CONTRIBUTING lists the measurements.

### Public release preparation

- MIT license, security policy and contributing guide; the README now covers
  installing from the public repositories, uninstalling, what a run sends,
  keeps and costs, configuration, and the CLI versions the live gates last
  passed with. Antigravity is documented as an experimental plan/debug
  counterpart; agent-config migration moved to `docs/upgrading-from-agent-config.md`.
- `CONSENSUS_CLAUDE_MODEL`, `CONSENSUS_CODEX_MODEL` and `CONSENSUS_AGY_MODEL`
  optionally pass `--model` to each CLI (also in the Antigravity live gate);
  `CONSENSUS_CLAUDE_EFFORT` and `CONSENSUS_CODEX_EFFORT` set the effort level.
  CONTRIBUTING records the cheapest Claude setting that passes the live gates.
- A malformed `CONSENSUS_TIMEOUT` is a `consult:` usage error (exit 2), not an
  import-time traceback.
- State directories created by `new` are owner-only whatever the umask.
- CI runs the offline suite on Linux and macOS (Apple Silicon, `macos-latest`) with
  Python 3.11 and 3.13, against a pinned agent-check commit that each job logs.
  agent-check is public, so CI needs no secret. macOS is tested on Apple Silicon only:
  in CI when GitHub provides the runners, otherwise on a real Mac. Three offline
  cancellation controls need procfs and are skipped on macOS. When the suite fails,
  CI prints each failing test and keeps the full log for seven days.
- The Claude smoke gate's policy-mutation test no longer errors when
  `CONSENSUS_CLAUDE_SMOKE=1` (it patched a skip attribute that only exists when
  the gate is skipped).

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

## Before this repository

The skill was developed inside a private repository (agent-config) until
2026-11-28. Its earlier changelog is not part of this repository.
