# Changelog

## Unreleased

- `consult.py --version` names the release. `runtime.json` of a new run also records it, with the agent-check version.
- `consult.py` refuses agent-check older than 0.2.0. A missing or old agent-check, or a Python older than 3.11, is
  now one line with the remedy instead of a traceback. `tools/install.py` also refuses an old Python.
- New command `accept RUN` for `review` and `respond`. When only the wording of retained threads is open and the
  driver agrees with the counterpart's text, it takes that text as written and ends the run without another
  provider call. The report names the accepted IDs.
- A counterpart that objects to a thread now answers with the complete thread it wants (tag, path, line, title and
  body) instead of free text. An open run whose last round has the old form needs one more `review`.
- Grok turns are also denied reads of the Claude Code, Codex and Antigravity logins, as Cursor turns already were.
- The merge-blocking bar now says how to judge a defect that shows only in an unusual case: a lasting loss or
  wrong record blocks; a wrong result that soon corrects itself, or a visible and recoverable failure, does not.
- In `plan` and `investigate`, `review` now refuses until an `ask` has completed, so the blind round cannot be
  skipped. An `agree` item without evidence is an invalid answer. Runs that are already open keep the old order.
- `plan` and `investigate` warn, and `outcome.md` says, when HEAD or files changed after the blind question.
- The outcome of a `respond` run lists the candidates that the two sides first decided differently, and who moved.
- The Cursor CLI can be the counterpart or the driver in every mode, with its own Bugbot and Security
  Review as native review ([docs](docs/cursor.md)). Consensus recognizes a driving Cursor by
  `CURSOR_CONVERSATION_ID` and does not start `cursor-agent` on macOS. Support is experimental and temporary.
- Cursor turns use the model and effort selected in Cursor unless `CONSENSUS_CURSOR_MODEL` is set. Until now they
  always ran on the account's default, usually an auto router, so a run can now cost more or less and counts
  against the limits of the selected model.
- Grok turns are also denied reads of Cursor's login, chats and project records.
- New mode `investigate` replaces `debug`. It covers debugging, audits, decisions and
  comparisons, and ends in a conclusion, ranked options or the next experiment, never in a
  fix. Finished `debug` runs stay readable; an open one needs a new run.
- Antigravity verification runs only on macOS arm64, and without any qualification: the
  Termux runner, the local receipts and `tools/qualify_agy.py` are gone, and so are the
  unverified-build warnings. `respond --with antigravity` now always verifies; elsewhere
  `new` refuses it and names the other counterparts. Plan, investigate and plain review with
  Antigravity still work everywhere. `~/.local/state/consensus/agy-qualification` is no
  longer used and can be deleted.
- Removed `respond --static-only`.
- Consensus reads only its current run formats: 11 (review), 12 (respond) and 5 (plan and
  investigate). Reviews and responds in formats 5 to 10, and static-only responds (13), can no longer
  be a `--previous` parent, or be opened by `roots`, `status --chain` or `tools/replay.py`.
  `status` shows only their result. Their files stay as they are; to follow up on one, supply
  its findings as a source.
- Removed `recurrence_of` from proposals, answers, assessments and `register`. When a fixed
  finding comes back, reopen its historical root instead. Completed runs that store the field
  still work; in an open run, delete it from `proposal.json`.
- Removed the statistics tools `tools/aggregate.py` (with `--baseline`) and
  `tools/prompt_counts.py`. `status --timing`, `status --chain` and `tools/replay.py` stay,
  and runs keep the same records.
- Removed `tools/platform_check.py`, `tools/disposable_copy.py` and the
  `CONSENSUS_PREVENT_IDLE_SLEEP` setting. `consult.py new` still refuses an unusable
  setup. For a check that writes files, copy the checkout to scratch first; on macOS, run
  long gates under `caffeinate -i`.
- A local offline suite skips the mutation gates and the repeats with a second provider.
  CI always runs them; `CONSENSUS_FULL_SUITE=1` runs them locally.
- Shortened CONTRIBUTING, this changelog and the maintenance reference.
- `tools/install.py --uninstall` replaces `--rollback`: it removes the skill links that
  point at this checkout and restores nothing. The installer no longer replaces links to
  agent-config's old `toolkit/skills/consensus`; remove such a link by hand and install
  again. `~/.local/state/consensus/install-backup-v2.json` is no longer used and can be
  deleted.
- `--with antigravity --verify` has a macOS arm64 runner for respond, respond
  `--discover` and review. agy stays read-only: Consensus runs Git history, Python
  unittest and single Jest or Vitest (Vite 8 or later) probes in its own Seatbelt
  sandbox without network, child processes or checkout writes.
- The macOS runner refuses an unusable checkout, Python or Git location before any
  billed call. It reports as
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
  macOS runs.
- On macOS, a Node or Git outside Homebrew and MacPorts makes only its own file and the `lib`
  directory beside its `bin` readable, no longer everything around that `bin`. A Vitest test
  that calls `process.chdir()` or another function that worker threads lack is unavailable
  instead of failed. Restart open verified macOS runs.
- Consensus runs use the model selected in agy unless `CONSENSUS_AGY_MODEL` is set.
- agy enforces the read grants again on every turn. Since agy 1.5.14 its default Auto
  mode reads outside the workspace without asking, and so does a saved
  `allowNonWorkspaceAccess`. Only verified turns turned Auto mode off, so on other turns
  an out-of-grant read was refused only afterwards, from the reported path. Consensus
  now turns both off for its own calls.

## v0.1.0 — 2026-12-22

First tagged release, tested with `agent-check` v0.2.0. The detailed entries are in
this file at the tag: `git show v0.1.0:CHANGELOG.md`.

- **Providers.** Claude Code and Codex are supported. Antigravity is an experimental
  counterpart in plan, debug, review and respond (`--static-only`, or `--verify` on a
  qualified Termux runtime) and an explicit driver. Grok Build is an experimental
  counterpart and driver in every mode.
- **Reviews.** Every review and follow-up ends with a merge verdict. Valid findings below
  the merge-blocking bar close as `non-blocking`. A chain has at most three runs, two of
  them with fresh discovery.
- **Verification.** Verified answers name an `unresolved_prerequisite`. A verified turn
  that times out or is cancelled retires the run. Invalid answers use no round and
  get a fixed retry hint.
- **Formats.** Reviews use format 11, verified respond 12, static-only respond 13 and
  plan/debug 5. Completed archives from format 5 on stay readable. Older open review and
  respond runs must be restarted.
- **macOS.** Codex and Grok run in Seatbelt sandboxes on verified turns. Claude gets
  file-tool deny rules.
- **Command line.** Short run IDs, `--compact`, `status --chain` and `status --timing`.
- **Repository.** The skill moved here from agent-config on 2026-11-28 and needs
  agent-check 0.2.0 or later for its test commands.
