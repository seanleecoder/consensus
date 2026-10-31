---
name: consensus
description: Reach agreement with a second harness on a fresh review, follow-up review after code changes or human replies, supplied findings, an implementation plan, or a debugging step, then report instead of implementing. Use for consensus, second opinions or sign-off with Codex or Claude Code. Antigravity is an optional counterpart for plan/debug.
---

# Consensus

You are the **driver**: whichever harness the user is talking to, Claude Code or Codex.
The **counterpart** defaults to the other one; Antigravity CLI is also available for
plan and debug mode with `--with antigravity`. It runs headless through `consult.py`, investigates on
its own and answers every item you send it. You and the counterpart exchange messages
directly through `consult.py`, so the user is not the relay.

**Consensus ends in a report, not an implementation.** Once the run ends, you stop,
report, and let the user choose: implement, post the review's threads themselves, or
nothing.

`consult.py` is in this skill's directory: `~/.claude/skills/consensus/` in Claude
Code, `~/.agents/skills/consensus/` in Codex. Run it with `python3 -I`, from inside the
repository the task is about, and **always give it stdin** (`<<'EOF'`, a file, or `</dev/null`). A `findings`, `assess`, `ask` or `review`
call blocks while a harness works, often for several minutes.

```
python3 -I -B consult.py new --mode review|respond|plan|debug --title "..." [--with codex|claude|antigravity] [--driver codex|claude] [--rounds N] [--base REF] [--verify]
python3 -I -B consult.py new --mode respond --previous PRIOR_RUN --discover --base REF --title "Follow up" </dev/null
python3 -I -B consult.py roots PRIOR_RUN </dev/null            # read-only lookup before mapping replies
python3 -I -B consult.py supply RUN < source.json            # respond: saved source and findings
python3 -I -B consult.py assess RUN </dev/null                # respond: independent candidate validation
python3 -I consult.py findings RUN --side driver </dev/null   # review: your harness's own /review, headless
python3 -I consult.py findings RUN </dev/null                 # review: the counterpart's own /review
python3 -I consult.py register RUN <<'EOF' [...] EOF          # review/respond: add missed or new candidates
python3 -I consult.py ask    RUN <<'EOF' … EOF       # free-text question, never a round
python3 -I consult.py review RUN <<'EOF' … EOF       # sends plan.md (review: proposal.json), returns the answer
python3 -I consult.py status RUN                     # review: also what is still unresolved
```

`new` prints `RUN`, a directory holding `transcript.md`, and `outcome.md` once the run
ends. In plan and debug mode you write `RUN/plan.md`. In review/respond you write
`RUN/proposal.json`; `consult.py` keeps `candidates.json` (the registry), `sources/`
(both raw reviews), `rounds/` (each answer) and renders `plan.md` from your proposal.
An agreed review/respond run adds `threads.md`. `--rounds` defaults to 6 in those modes, 3 otherwise.
For substantive candidate verification, start with `new --mode review --verify`.
The option is explicit per run and applies only to post-collection `ask` and `review`;
both native blind reviews and their inventories keep their existing permissions.
Ordinary review without `--verify`, plan/debug and Antigravity keep their existing behavior.
Respond implies verification, beginning with `assess`. New respond runs use format 6;
restart old respond runs, or import a completed one as historical input. Ordinary
review/plan/debug keep format 5 and their existing gates.
Completed older outcome/transcript files remain readable and are never rewritten.

The driver is detected from `CLAUDECODE` (Claude Code's shell) and `CODEX_THREAD_ID`
(Codex's). If both or neither are set, pass `--driver claude|codex`, including when
you explicitly pass `--with`. An explicit `--driver` overrides detection. The driver
and counterpart must differ. Omitted `--with` still defaults to the other harness.
Antigravity cannot drive this skill, and `--with antigravity` in review/respond is refused
before creating a run: its native review workflow has not been verified.

## Driving from Claude Code or Codex

| | Claude Code | Codex |
|---|---|---|
| Long calls | Bash stops at 10 minutes and a turn may take 15 (`CONSENSUS_TIMEOUT`). Run `findings`, `ask` and `review` with `run_in_background` and wait for the notification. | Give each call a timeout above 960000 ms (`findings` makes two turns: above 1920000). If the call returns while still running, keep polling it until it exits. |
| Sandbox | — | On Termux the sandbox is not enforced. Elsewhere, `consult.py` writes `~/.local/state` and starts `claude`, which needs the network: request escalated permissions for it. |

Do not run an interactive /review of your own in review mode: `findings --side driver`
runs your harness's built-in review headless, on the run's pinned scope, and stores its
output verbatim. While a call runs, start no second one on the same run: the lock
refuses it.

## Protocol: respond mode

For **existing findings**, read [references/respond.md](references/respond.md):
the input schema, acquisition, `supply` → driver investigation/initial draft →
independent `assess` → agreement loop, and example prompts. Candidate-only respond
skips native discovery. Every active imported finding receives explicit decisions,
including agreement on whether a withdrawal means fixed, refuted, duplicate or out-of-scope.

For **follow-ups after new code or human responses**, read
[references/follow-up.md](references/follow-up.md). Use respond with `--previous RUN`
for a local parent, and `--discover --base REF` when asked about fixes **and new
regressions**. Supply the frozen inputs, collect both native blind reviews, then
investigate, assess and negotiate. Never reopen an old run across code changes.

## Protocol: review mode

1. **Collect both reviews.** `findings RUN --side driver </dev/null` and
   `findings RUN </dev/null`, in either order; neither session sees the other. Each
   runs one harness's built-in review, stores it in `RUN/sources/<side>-review.md`, then
   resumes the same session to list its findings as JSON, which become numbered
   candidates in `RUN/candidates.json` (`origin`: `driver-review` or
   `counterpart-review`). If the listing fails, run the same `findings` again: it
   resumes that session and lists again, without reviewing again. A side whose
   listing completed, empty or not, cannot be collected again.
2. **Check the registry against both raw reports.** A listing can drop a finding.
   Read `sources/`, and `register` anything missing, weak candidates included:

   ```
   python3 -I consult.py register RUN <<'EOF'
   [{"claim": "average() divides by zero for []", "path": "src/a.py", "line": "42", "reason": "in the counterpart's review, not listed"}]
   EOF
   ```

3. **Investigate every candidate yourself**, against the code, running targeted behavior
   checks where useful. Keep exact commands, working directory/runtime, expected and observed
   results and exit status in your proposal's evidence. A clean result needs a positive
   control showing that the probe detects failure. The script has no driver-side execution
   checkbox: you are responsible for the evidence and its relevance.
4. **Write `RUN/proposal.json`**, deciding **every** registered ID exactly once:

   ```json
   {"items": [
     {"id": "1", "disposition": "retain", "reason": "...", "evidence": "src/a.py:42 divides by len(xs)",
      "thread": {"tag": "fix", "path": "src/a.py", "line": "42",
                 "title": "Division by zero when the list is empty",
                 "body": "`average([])` raises ZeroDivisionError. Return None for an empty list."}},
     {"id": "2", "disposition": "withdraw", "reason": "Duplicate of 1.", "evidence": "same line", "thread": null}
   ]}
   ```

   `withdraw` with a reason and evidence instead of leaving a candidate out: `review`
   refuses a proposal that misses, repeats or invents an ID, or has a blank reason or
   evidence, before anything is sent. A duplicate is withdrawn, naming the ID that stays.
   A retained candidate's `thread` is what may be posted: `tag` is `fix`, `discuss` or
   `won't fix`; `path` is repo-relative and `line` is `N` or `N-M` on the **new** side
   of the diff, both optional; `title` and `body` go **verbatim** into `threads.md`, for
   the merge request's author: nothing about the driver, the counterpart or the rounds.
   Arguments for the counterpart go in `reason` and `evidence`. A review that may become
   threads needs `--base` at `new`, and the changes already committed and pushed, so that
   line numbers refer to a commit the merge request shows. If they are not, ask the user
   to commit and push them before the run. **Never commit or push yourself.**
5. **Review loop.** `review`, with a note if you have one. The counterpart decides every
   ID on its own, approves or objects to the wording of each thread you both retain,
   and may add candidates. The per-ID table shows each status: `agreed`, `disputed`
   (dispositions differ), `wording` (both retain, it objects: the text it would post
   instead is printed under the table, in `transcript.md`, and by `status`),
   `incomplete` (missing evidence or a verification gate below failed). For each open ID check
   its case against the code:
   - correct → change `proposal.json` (the revision number goes up by itself);
   - wrong → keep your decision and rebut it in the next note **with evidence**.

   An added candidate is registered with a new ID, and the next `review` is refused
   until your proposal decides it. Never change a decision only because it was
   challenged, and never repeat a rebuttal without new evidence.

The code under review is frozen by the first `findings`: a commit, a staging change or
an edited, added or deleted file afterwards makes every later call exit 1 ("the reviewed
code changed"). Start a new run then. A `git fetch` does not count.

### Verification-enabled discussions

After both inventories, `--verify` explicitly starts a checking phase in the existing
counterpart session, superseding the native review's finder/no-verify instructions.
Respond uses this same contract from its first independent `assess` onward.
Claude receives Bash plus Read/Grep/Glob; Codex keeps its shell. Each counterpart answer
must add `check`: `executed`, `static` or `blocked`, for every registered ID, including
later additions. Inspect runtime/platform support, reachable inputs/callers, changed-code
causation, intentional behavior and duplicates. Prefer a bounded probe for runtime claims;
rerun the driver's quoted probe when useful. Static evidence needs source locations and
a causal trace; executable evidence needs exact commands, cwd/runtime, expected versus
observed output and exit status. Do not force every issue into a runnable reproduction.

Denials, missing dependencies and command startup failures are `blocked`, never a
refutation. Name the missing tool, variable or prerequisite when known, distinguishing
known absence from an undiagnosed failure. Blocked checks can agree only when **both retain**,
the driver uses a **discuss** thread and the counterpart **approves its wording**. That
wording must explain the limitation; the script checks the observable combination, not
the meaning of prose. Blocked withdrawals are incomplete. Withdraw duplicates or out-of-scope
claims with independent static evidence and `check=static`.

`PYTHONDONTWRITEBYTECODE=1` is set. Use the supplied writable system scratch directory
outside the repository for fixtures/output. A test needing tree or git writes must use
a disposable copy or report the restriction; there is no automatic copy service.
Pass `-B` explicitly to Python, including with `-I`/`-E`, which ignore the environment
variable and can otherwise write bytecode into the reviewed tree.
Claude receives only the `HARNESS_ENV` allowlist in `consult.py` and protocol settings; Codex
inherits the driver environment. Missing project variables or toolchain setup can block
Claude. Do not copy credentials or `BUN_OPTIONS` across to overcome that restriction.

`RUN/executions/NNN/` holds raw NDJSON and a normalized command ledger, hash-pinned in
state and bound to the frozen source, provider and session. Metadata absent from a native
event stays absent (Claude success may omit exit status). Bash results and denials are
correlated by tool_use_id; StructuredOutput is not Bash. Requests, denials and transport
errors do not count as completed execution; completed nonzero tests do. Background
launches grant no completion credit; use a foreground probe.
Claude's informational `tool_progress` heartbeats are accepted only with `heartbeat=true`,
`tool_name=Bash`, a known Bash `parent_tool_use_id`, a synthetic
`<parent>-heartbeat-N` tool ID and finite nonnegative numeric elapsed time (not boolean).
They grant no completion credit; malformed progress and unknown parents remain capture
limitations. Extra envelope fields are allowed; session validation still applies.
Claude's native nonzero error wrapper supplies its exit code. Successful stdout beginning
with `Exit code N` remains ordinary output with missing exit metadata left unset. The reusable
history includes verified `ask` and `review` turns, including a turn whose final decision
was invalid. Current commands appear under each answer and in its valid round record;
`status`, `outcome.md` and later prompts show/link cumulative evidence. Failed attempts'
raw output is also retained; they never add reusable commands.

An `executed` classification with no recognized completed command in this cumulative
history is incomplete. This catches claims with no observed execution; a command count
does **not** attest each candidate's truth or relevance. External runtimes/dependencies
are not frozen: keep runtime/prerequisite evidence and recheck when they change.
Unknown capture formats are visibly incomplete and do not supply execution credit;
malformed/truncated streams fail the turn. Re-run the committed live gate after either
Claude or Codex updates, before relying on capture:

```bash
CONSENSUS_VERIFY=1 agent-check -- work/local/venv/bin/python -B -m unittest toolkit.tests.test_consensus_verify_gates -v
```

The Claude heartbeat gate must observe progress during a bounded foreground command;
absence is a failure, not a pass. Historical hash-pinned ledgers are never rewritten.
An open run affected by unsupported heartbeats may recover with a new clean captured
turn on the same frozen source/session; failed or retired runs, or changed source,
require a new run. Keep executed evidence classified honestly rather than relabeling
it static to bypass capture validation.

Shell access permits indirect writes. The tripwire has the scope described below;
gitignored/external files and escaped process groups remain outside it. Codex's
read-only setting is not enforced on Termux. Verification does not add containment.

## Protocol: plan and debug mode

1. **Investigate first, alone.** Read the code and gather evidence until you hold a
   view of your own. Draft it into `RUN/plan.md`, but do not send it yet.
2. **Blind round.** `ask` with the task only: scope, constraints, what the user asked,
   **not your conclusions**. Compare its answer with your draft; that difference is the
   point of the exercise.
3. **Merge** into `plan.md` as numbered items (`1.`, `2.`, …), with evidence:
   - **plan** — steps, files touched, risks, and how the result will be verified.
   - **debug** — hypotheses ranked by evidence, and the **next experiment**, chosen
     to tell the leading hypotheses apart. Agree on what to test, not on a fix.
4. **Review loop.** `review`, with a note answering the previous round's objections
   item by item: correct → change `plan.md`; wrong → rebut it with evidence.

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

## The report

When a run ends (0 or 4), you change nothing: no edits, no commits, no comments. Tell
the user, concisely:

- **Outcome:** agreed, `no-consensus` or `stalled`, the revision, the rounds, the
  counterpart, and the paths of `outcome.md` and `transcript.md`.
- **Items:**
  - **review** — `outcome.md`'s table, one row per candidate: ID, which review it came
    from (or who added it), the claim, each side's final decision, its status and the
    round it last changed. Retained items with tag, `path:line` and title first;
    `won't fix` and withdrawn items last, each with its reason.
  - **plan** — the steps.
  - **respond** — the per-candidate decisions with source refs, original anchor limits,
    judged local HEAD and any review-head mismatch, blocked checks and changed initial
    driver decisions. For follow-ups include previous/current resolution, stable root IDs,
    parent provenance limits, discovery scope, replies considered/unmapped and unchecked
    history. Supplied/inherited findings are validation results, not new-thread drafts.
  - **debug** — the experiment and what each result would mean.
- **Not agreed** (4 only): each open item with both sides' decision, reason and evidence.
- **Next — the user chooses:**
  1. **Implement** the agreed revision: the plan, or the review's `fix` threads.
  2. **MR review threads** (an agreed review): give the path of `RUN/threads.md`.
  3. Nothing: the run stays on disk.

Do not start any of them until the user picks one.

## MR review threads

When a review run is agreed, `consult.py` writes `RUN/threads.md` from the agreed
proposal. It has one block per retained `fix` or `discuss` candidate: the location as
heading, then the title and body verbatim, ready to paste on that line of the merge
request's diff. A thread without a location is a general comment. Retained `won't fix`
items are listed last, not to be posted; withdrawn ones are absent. With nothing to
post it says "No findings to post." The header names the reviewed commit and vouches
for its line numbers only when that is true. It warns instead when the run had no
`--base`, or when the reviewed tree had uncommitted or untracked changes, which every
review reads too.

In respond mode, supplied findings appear as a source-linked validation index.
Only genuinely new additions produce paste-ready thread blocks; this avoids
reposting an existing review comment. The report never claims the whole PR/MR is clean.

## If the user picks Implement

Implement the agreed revision. If it has to change materially — a step proves wrong,
the scope grows — stop and either start a new run for the changed plan (an agreed run
is closed) or ask the user. A silent deviation turns the agreement into fiction.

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
  [live gates](../../tests/test_antigravity_gates.py)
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
