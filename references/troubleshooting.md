# Protocol guarantees and maintenance

## Exit codes — act on them, not on how the answer reads

| Code | Meaning | Do |
|---|---|---|
| 0 | Agreed on the current revision | Stop. Write **the report** below. Do not implement |
| 3 | Objections, or in review mode unresolved IDs or additions | Revise or rebut, `review` again |
| 4 | Round limit (`no-consensus`), or in review mode two rounds in a row in which nothing moved (`stalled`) | Stop. Write the report, with every unresolved item from `outcome.md` and both sides' case; the user decides |
| 1 | Failure | Stop and report the message verbatim. Never treat it as agreement |
| 2 | Usage error | Fix the command |

Agreement is decided by the script, not by you. In plan and debug mode it needs a
schema-valid verdict for the revision sent, with every item `agree`. In review mode it
needs an answer for the revision sent that decides every registered ID, each with a
reason and evidence, every disposition equal to yours, the wording of every thread you
both retain approved, and no additions. Both reviews clean (an empty proposal) and
every candidate withdrawn by both are agreements too.

An invalid review-mode answer (not JSON, the wrong revision, an ID missing, repeated or
unknown, a malformed addition) is exit 1 and uses no round: its raw text is kept in
`rounds/attempt-NNN.invalid.json`, its valid additions are registered, and `review` may
be retried. Three invalid answers in a row end the run as `failed`. A counterpart
round with a blank reason or evidence is not invalid: that ID is `incomplete`.

A round makes progress if the counterpart changed a disposition or wording, the set of
unresolved IDs changed, or the registry grew. Rewording only your argument is not
progress: the counterpart gets one round to answer it, and a second round without
movement ends the run as `stalled`.


## Constraints an agent must know

- **Do not touch the repository while a turn runs.** The tripwire below sees changes,
  not who made them: your edit during a turn aborts the run as the harness's. Wait for
  `findings`, `assess`, `ask` and `review` to finish. In review/respond, do not touch it between
  calls either: the scope check refuses the run.
- **No harness may edit the repository.** After every turn — also one that failed,
  timed out or was cancelled, and the driver side's review and listing included —
  `consult.py` kills what is left of the harness's process group, then compares a
  content hash of each tracked and non-ignored untracked file and of git's own files
  (the git and common directories, objects and index included, and each `.git`
  pointer), for submodules, nested repositories and linked worktrees too, with the one
  taken before. It aborts the run for good if anything changed or the repository cannot
  be read. Its own git calls run the same way, each in a process group killed when git
  exits, so a clean filter cannot leave a writer behind. Gitignored paths, files outside
  the repository and alternate object stores are not checked, and a process that left
  the group with `setsid()` or `setpgid()` survives the kill. The live verification
  cancellation probe observed both Claude and Codex shell children doing this; fixture
  children are cleaned explicitly by the gate. Cancelling the harness does not guarantee its commands stopped.
  The kill is `toolkit/lib/procgroup.py`'s; its docstrings state the remaining limits.
- **Review/respond scope check** is a second hash, taken inside that bracket before every
  call: the pinned base, each repository's HEAD and staged entries, and the contents of
  every tracked and non-ignored untracked file, submodules included. It leaves out
  git's object store and refs, so a fetch or a gc passes.
  Respond freezes at `supply`, including before any counterpart turn; local imports
  and registry changes also run inside the repository check.
- **The registry and the raw reviews are hashed in `state.json`.** Editing, removing or
  renumbering a candidate on disk refuses the run (exit 1) from every command. Add
  candidates only with `register`; never edit `candidates.json` or `sources/`.
- **Reads leave git's files alone only in consult.py's environment:** it gives every
  git it starts, and both harnesses, `GIT_OPTIONAL_LOCKS=0`, `core.fsmonitor=false`
  and `diff.autoRefreshIndex=false`, so `git status` and `git diff` do not rewrite a
  stale index. That avoids writes; it does not prevent them. A command that discards
  the environment or overrides it still writes, and the check catches it.
- **An interrupted turn retires the run.** The run is `in-progress` on disk from before
  the first snapshot until the second passes. If `consult.py` dies in between —
  SIGKILL, an OOM kill, Android's phantom-process killer, a second signal — the run is
  refused from then on (exit 1, "unverified"): inspect the repository and start a new
  run. A harness that outlived the killed `consult.py` may still be running. Runs
  made by an older `consult.py` are refused the same way, and one `consult.py` at a
  time may work on a run (a second exits 1).
- **Codex** keeps its shell, so it can run tests, but a test that writes a tracked or
  non-ignored file aborts the run. Its read-only sandbox **is not enforced under
  Termux** (a write succeeds), so snapshots provide repository change detection. User config, MCP
  servers, connectors, plugins, browser and computer use, and hooks are off; a loopback
  capture of its outgoing request proves that for plugins (opt-in:
  `CONSENSUS_CAPTURE=1 agent-check -- work/local/venv/bin/python -B -m unittest toolkit.tests.test_consensus.CodexCapture`,
  re-run after a Codex update), but app connectors never load against loopback, so
  their removal rests on `--disable apps`. The model catalog still forces code-mode
  `exec` and sub-agent tools; sub-agents run under the same flags. Its review is
  `codex exec review --base <base sha>` (`--uncommitted` without a base), under the
  same flags. It takes no instructions with `--base`; later turns resume its thread.
- **Claude** ordinarily has no shell in `ask`, `review` and its listing turn — only Read, Grep and
  Glob, no MCP — because Bash prefix rules cannot exclude `git diff --output=PATH`. It
  gets `git status`, the uncommitted diff and the log as files in `RUN/context/`, and
  cannot run tests there. Review runs with explicit `--verify` gain Bash only in
  post-collection discussions; respond gains Bash from `assess` onward. Its review is
  `/code-review <base sha>...<HEAD>` (the working tree without a base), which needs git
  and finder sub-agents. That native turn gets Agent, plus Bash limited to
  `git diff|log|show|status|blame|merge-base|rev-parse|ls-files` and `ls`. A
  `git diff --output=FILE` outside the repository would go unseen there, an exposure
  Codex's shell has on every turn. Denied calls are listed under the answer.
- **Antigravity** is a plan/debug counterpart with read/search tools and `finish` only.
  It launches from a controlled workspace with `inheritCustomizations: false`, and
  a fresh global configuration directory excludes MCP startup before agent selection.
  The target repository is read by absolute paths; attaching it with `--add-dir`
  would let it shadow the controlled agent. The existing login is used in place;
  normal settings and trust are not changed. Like Claude it reads git state from
  `RUN/context/` and cannot run tests. Every answer uses `structured_output`, even
  free-text `ask`; the response string may legitimately be empty. Denials are listed
  under the answer, and the latest native stderr is in `RUN/antigravity/stderr.txt`.
  The verified Termux agy 1.4.4 build is pinned by resolved path, version and SHA-256,
  checked before each turn and before accepting its answer, with its updater disabled
  per process. Failed calls preserve their original error or cancellation; the shared
  repository check still runs. A CLI update requires revalidating the
  [live gates](../../../tests/test_antigravity_gates.py)
  and updating the pin; there is no automatic fallback to another provider.
- **For a branch review, pass `--base <ref>` to `new`** (e.g. `--base origin/main`),
  whichever counterpart you use. The ref is resolved to a commit once, at `new`, and
  every turn's prompt states the scope as `git diff <base commit>...<HEAD commit>`; a
  fetch or a deleted ref mid-run does not move it. Claude also gets that diff as
  `base.diff`, since it cannot ask git outside its review turn.
- **Plan items** (plan and debug mode) **are numbered** `1.`, `2.`, … at the start of a
  line. The verdict must answer each number exactly once; a verdict that skips one is a
  failure, not a pass.
- **In review mode, `ask`** is refused until both reviews are collected, and is never a
  round or a vote: only `review` answers count.
  In respond mode, `ask` and `review` require successful supply and assessment.
- The repository must be a git repository: the tripwire needs it.
- Runs live under `~/.local/state/agent-config/consensus/`, never in the repository.
- One counterpart per run, one counterpart thread per run: every turn resumes the same
  session, so it remembers earlier rounds, its own /review included. The driver side's
  review has a session of its own, which only its listing resumes. `CONSENSUS_TIMEOUT`
  (seconds, default 900) bounds a turn.

See [maintenance](maintenance.md) for extraction boundaries, replay, acceptance and deferred experiments.
