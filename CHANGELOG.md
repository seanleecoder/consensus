# Changelog

consensus follows [Semantic Versioning](https://semver.org). While the version is 0.x, a minor
release may change commands, options, modes and run formats; every such change is listed under
**Breaking**.

## Unreleased

### Breaking

- **A review needs something to compare.** `review --base REF` and `respond --discover --base REF` are refused when HEAD
  has no committed changes compared with `REF`, for example when `REF` is the branch's own remote ref after a push. Both
  sides reviewed nothing there, and the run could still end as ready to merge. The check runs at `new` and again before
  the first provider call. To review only uncommitted changes, leave out `--base`.

## v0.3.0 — 2027-01-01

Tested with agent-check v0.3.0 by the offline suite on Linux. The macOS suite was not run for this release. Since v0.2.0,
only the Cursor live gates on macOS and two Antigravity live checks on Termux were run. The README lists the
[CLI versions last tested](README.md#supported-cli-versions).

If you use Antigravity as counterpart, update from v0.2.0: reviews with it fail there. Run formats are unchanged, and an
open run that failed this way can continue after the update.

### Added

- `cs next ID` prints a one-line prompt for the follow-up of a review, to paste into the agent that drives it. It
  follows the chain budget, also after the fixes are committed, and starts nothing.
- `cs prompts` also lists templates for planning the fixes of a review and for implementing an agreed plan.

### Changed

- Consensus now starts the Cursor CLI on macOS too, as counterpart and for its own reviews as driver. The live gates
  passed there with `cursor-agent` 2026.12.23. Cursor's shell in verified turns has no system sandbox, unlike those of
  Codex and Grok on macOS ([docs](docs/cursor.md#isolation)).
- Grok and Cursor turns are also denied reads of `~/.cursor/auth*`, where Cursor on macOS can keep a login file, and of
  `~/Library/Application Support/Cursor`, where its desktop app keeps its login.
- When the repository changes during a turn, the message no longer blames the counterpart: it also names an edit, or a
  fetch or commit here or in a linked worktree, as a possible cause. SKILL.md, the README and the references now say that a
  fetch during a turn aborts the run. Two references called a fetch safe without saying that this holds only between
  calls.
- The uninstall steps cover the `cs` command and the installer's state folder.

### Fixed

- With Antigravity as counterpart, every `review` round of a review or respond run failed in v0.2.0 with
  `INVALID_ARGUMENT ... enum[0]: cannot be empty`. Gemini refuses a list of allowed values that contains an empty one, so
  the answer schema no longer lists the tags of a suggested thread. The prompt and the retry hint name them, and the
  local check still refuses any other tag.

## v0.2.0 — 2026-12-29

Tested with agent-check v0.3.0 by the offline suite on Linux. The live gates and the macOS suite were not run for this
release. The README lists the [CLI versions last tested](README.md#supported-cli-versions).

### Breaking

- **Mode `debug` is replaced by `investigate`.** It covers debugging, audits, decisions and comparisons, and ends in
  a conclusion, ranked options or the next experiment, never in a fix. An open `debug` run needs a new run.
- **Only the current run formats are read:** 11 (review), 12 (respond) and 5 (plan and investigate). Reviews and
  responds in formats 5 to 10, and static-only responds (13), can no longer be a `--previous` parent, or be opened by
  `roots`, `status --chain` or `tools/replay.py`. `status` shows only their result, and their files stay as they are.
  To follow up on one, supply its findings as a source.
- **`respond --static-only` is removed.** `respond` always verifies.
- **Antigravity verifies only on macOS arm64.** Elsewhere `new` refuses `respond --with antigravity` and
  `review --verify --with antigravity`, and names the other counterparts. Plan, investigate and plain review work
  everywhere. The Termux runner and `tools/qualify_agy.py` are gone; `~/.local/state/consensus/agy-qualification` can
  be deleted.
- **The blind round is enforced.** In `plan` and `investigate`, `review` refuses until an `ask` has completed, and an
  `agree` item without evidence is an invalid answer. Runs that are already open keep the old order.
- **Objections to a thread name the complete wanted thread** (tag, path, line, title and body) instead of free text.
  An open run whose last round has the old form needs one more `review`.
- **`recurrence_of` is removed** from proposals, answers, assessments and `register`. When a fixed finding comes back,
  reopen its historical root. Completed runs that store the field still work; in an open run, delete it from
  `proposal.json`.
- **`tools/install.py --uninstall` replaces `--rollback`.** It removes the skill links that point at this checkout and
  restores nothing. The installer no longer replaces links to agent-config's old `toolkit/skills/consensus`: remove
  such a link by hand and install again. `~/.local/state/consensus/install-backup-v2.json` can be deleted.
- **Removed tools and settings:** `tools/aggregate.py`, `tools/prompt_counts.py`, `tools/platform_check.py`,
  `tools/disposable_copy.py` and `CONSENSUS_PREVENT_IDLE_SLEEP`. `consult.py new` still refuses an unusable setup. For
  a check that writes files, copy the checkout to scratch first; on macOS, run long gates under `caffeinate -i`.
- **agent-check older than 0.2.0 is refused.**

### Added

- The Cursor CLI can be the counterpart or the driver in every mode, with its own Bugbot and Security Review as native
  review ([docs](docs/cursor.md)). A driving Cursor is recognized by `CURSOR_CONVERSATION_ID`. Turns use the model and
  effort selected in Cursor unless `CONSENSUS_CURSOR_MODEL` is set. Support is experimental and temporary, and
  consensus does not start `cursor-agent` on macOS.
- `accept RUN` for `review` and `respond`: when only the wording of retained threads is open and the driver agrees with
  the counterpart's text, it takes that text as written and ends the run without another provider call.
- Antigravity can verify on macOS arm64 in review and respond. agy stays read-only: consensus runs Git history, Python
  unittest and single Jest or Vitest (Vite 8 or later) probes in its own Seatbelt sandbox, without network, child
  processes or checkout writes. An unusable setup is refused before any billed call
  ([docs](docs/antigravity.md#native-macos-verification)).
- A dashboard of recent runs for narrow screens (`tools/dashboard.py`), and an optional `cs` command for outcomes,
  transcripts, timings, chains and prompt templates ([docs](docs/mobile.md)).
- `consult.py --version`. `runtime.json` of a new run also records the consensus and agent-check versions.
- `plan` and `investigate` warn, and `outcome.md` says, when HEAD or files changed after the blind question.
- The outcome of a `respond` run lists the candidates that the two sides first decided differently, and who moved.

### Changed

- The merge-blocking bar says how to judge a defect that shows only in an unusual case: a lasting loss or wrong record
  blocks; a wrong result that soon corrects itself, or a visible and recoverable failure, does not.
- Antigravity runs use the model selected in agy unless `CONSENSUS_AGY_MODEL` is set.
- A missing or old agent-check, or a Python older than 3.11, is one line with the remedy instead of a traceback.
- The README installs a tagged agent-check release instead of its `main` branch.
- For contributors: a local offline suite skips the mutation gates and the repeats with a second provider. CI always
  runs them; `CONSENSUS_FULL_SUITE=1` runs them locally. Live gates are optional for a release.

### Fixed

- agy enforces the read grants again on every turn. Since agy 1.5.14 its default Auto mode, and a saved
  `allowNonWorkspaceAccess`, read outside the workspace without asking, and only verified turns turned Auto mode off.
  On other turns such a read was refused only afterwards. Consensus now turns both off for its own calls.
- Grok turns are also denied reads of the Claude Code, Codex, Antigravity and Cursor logins, and of Cursor's chats and
  project records.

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
