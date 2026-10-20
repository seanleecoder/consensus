---
name: consensus
description: Reach agreement with a second agent harness (Codex or Claude Code) on a code review's findings (both run their built-in /review), an implementation plan, or the next debugging step, then report the outcome — an agreed review also as merge request threads ready to paste — instead of implementing it. Works from either harness. Use when the user asks to get consensus, a second opinion, sign-off, or agreement from Codex or Claude, or to have the agents agree before anyone writes code or posts a review.
---

# Consensus

You are the **driver**: whichever harness the user is talking to, Claude Code or Codex.
The **counterpart** is the other one, run headless by `consult.py`. It investigates on
its own and answers each plan item with agree, object or add. You and the counterpart
exchange messages directly through `consult.py`, so the user is not the relay.

**Consensus ends in a report, not an implementation.** Once the run ends, you stop,
report, and let the user choose: implement, post the review's threads themselves, or
nothing.

`consult.py` is in this skill's directory: `~/.claude/skills/consensus/` in Claude
Code, `~/.agents/skills/consensus/` in Codex. Run it with `python3 -I`, from inside the
repository the task is about, and **always give it stdin** (`<<'EOF'`, a file, or `</dev/null`). A `findings`, `ask` or `review`
call blocks while the counterpart works, often for several minutes.

```
python3 -I consult.py new --mode review|plan|debug --title "..." [--with codex|claude] [--rounds 3] [--base REF]
python3 -I consult.py findings RUN </dev/null        # review mode, first turn: the counterpart's own /review
python3 -I consult.py ask    RUN <<'EOF' … EOF       # free-text question, no plan sent
python3 -I consult.py review RUN <<'EOF' … EOF       # sends RUN/plan.md, returns a verdict
python3 -I consult.py status RUN
```

`new` prints `RUN`: a directory holding `plan.md` (yours to write), `transcript.md`,
and `outcome.md` once the run ends; an agreed review adds `threads.md`.

`--with` defaults to the harness you are not, read from `CLAUDECODE` (Claude Code's
shell) and `CODEX_THREAD_ID` (Codex's). If both are set, because one harness was started
from the other, or neither is, `new` exits 2: pass `--with` yourself, naming the harness
you are not.

## Driving from Claude Code or Codex

| | Claude Code | Codex |
|---|---|---|
| Your own /review | The `code-review` skill (`/review` is its alias), target `<base sha>...HEAD`, or none for the working tree. Never `--fix` or `--comment`. | `/review` is a TUI command you cannot type into your own session. Run its headless form: `codex exec review --base <base sha> -c 'sandbox_mode="read-only"' </dev/null` (`--uncommitted` instead of `--base` without one). |
| Long calls | Bash stops at 10 minutes and a turn may take 15 (`CONSENSUS_TIMEOUT`). Run `findings`, `ask` and `review` with `run_in_background` and wait for the notification. | Give each call a timeout above 960000 ms. If the call returns while still running, keep polling it until it exits. |
| Sandbox | — | On Termux the sandbox is not enforced. Elsewhere, `consult.py` writes `~/.local/state` and starts `claude`, which needs the network: request escalated permissions for it. |

Use the pinned base commit (`status` shows `base_sha`), so that both reviews cover
the same changes. While a call runs, start no second one on the same run: the lock
refuses it.

## Protocol

1. **Investigate first, alone.** In review mode, start with your own /review (above),
   then check each finding against the code yourself: a finding you cannot confirm
   does not go in. In plan and debug mode, read the code and gather evidence until you
   hold a view of your own. Draft it into `RUN/plan.md`, but do not send it yet.
2. **Blind round.** The counterpart forms its view without anchoring on yours.
   - **review** — `findings RUN </dev/null`: the counterpart runs its own /review on
     the same scope, with no message from you. It must be the run's first turn.
   - **plan / debug** — `ask` with the task only: scope, constraints, what the user
     asked, **not your conclusions**.

   Compare its answer with your draft; that difference is the point of the exercise.
   Note which findings each /review found: the report says so.
3. **Merge** into `plan.md` as numbered items (`1.`, `2.`, …). Keep what survived
   comparison, with evidence. What an item is depends on the mode:
   - **review** — one item per finding, in this shape (`review` refuses another):

     ```
     1. [fix] `src/app.py:42` Division by zero when the list is empty
        `average([])` raises ZeroDivisionError: line 42 divides by len(xs) unguarded.
        Return None for an empty list, or raise ValueError with a message.
     ```

     The tag is `[fix]`, `[discuss]` or `[won't fix]` (give the reason). The location
     is optional, a line on the **new** side of the diff, as `path:line` or
     `path:line-line`. Write the title and body for the merge request's author: they
     go **verbatim** into `threads.md`, for the user to paste as review threads. Put
     the evidence in them, and nothing about the driver, the counterpart or the rounds.
     A review that may become threads needs `--base` at `new`, and the changes already
     committed and pushed, so that line numbers refer to a commit the merge request
     shows. If they are not, ask the user to commit and push them. **Never commit or
     push yourself:** publishing is the user's step.
   - **plan** — steps, files touched, risks, and how the result will be verified.
   - **debug** — hypotheses ranked by evidence, and the **next experiment**, chosen
     to tell the leading hypotheses apart. Agree on what to test, not on a fix.
4. **Review loop.** `review`, with a note answering the previous round's objections
   item by item. Read each objection and check it against the code:
   - correct → change `plan.md` (the revision number goes up by itself);
   - wrong → keep the item and rebut it in the next note **with evidence**.

   Never accept an objection only because it was raised, and never repeat a rebuttal
   without new evidence.

## Exit codes — act on them, not on how the verdict reads

| Code | Meaning | Do |
|---|---|---|
| 0 | Agreed on the current revision | Stop. Write **the report** below. Do not implement |
| 3 | Objections | Revise or rebut, `review` again |
| 4 | Round limit, no consensus | Stop. Write the report, with the disputed items from `outcome.md` and both positions with evidence; the user decides |
| 1 | Failure | Stop and report the message verbatim. Never treat it as agreement |
| 2 | Usage error | Fix the command |

Agreement is decided by the script, not by you: code 0 requires a schema-valid verdict
for the revision sent, with every item `agree`.

## The report

When a run ends (0 or 4), you change nothing: no edits, no commits, no comments. Tell
the user, concisely:

- **Outcome:** agreed or not, the revision, the rounds, the counterpart, and the paths
  of `outcome.md` and `transcript.md`.
- **Items:**
  - **review** — each finding as tag, `path:line` and one line. Give which /review
    found it (yours, the counterpart's, both, or neither: added while you merged).
    `[won't fix]` items go last, each with its reason.
  - **plan** — the steps.
  - **debug** — the experiment and what each result would mean.
- **Disputed** (4 only): each open item with both positions and their evidence.
- **Next — the user chooses:**
  1. **Implement** the agreed revision: the plan, or the review's `[fix]` items.
  2. **MR review threads** (an agreed review): give the path of `RUN/threads.md`.
  3. Nothing: the run stays on disk.

Do not start any of them until the user picks one.

## MR review threads

When a review run is agreed, `consult.py` writes `RUN/threads.md` from the agreed
revision. It has one block per `[fix]` and `[discuss]` item: the location as heading,
then the title and body verbatim, ready to paste on that line of the merge request's
diff. An item without a location is a general comment. `[won't fix]` items are listed
last, not to be posted. The header names the reviewed commit and vouches for its line
numbers only when that is true. It warns instead when the run had no `--base`, or when
the agreeing turn saw uncommitted or untracked changes, which every review reads too.

## If the user picks Implement

Implement the agreed revision. If it has to change materially — a step proves wrong,
the scope grows — stop and either start a new run for the changed plan (an agreed run
is closed) or ask the user. A silent deviation turns the agreement into fiction.

## Constraints an agent must know

- **Do not touch the repository while a turn runs.** The tripwire below sees changes,
  not who made them: your edit during a counterpart's turn aborts the run as the
  counterpart's. Wait for `findings`, `ask` and `review` to finish.
- **The counterpart must not edit the repository.** After every turn — also one that
  failed, timed out or was cancelled — `consult.py` kills what is left of the
  counterpart's process group, then compares a content hash of each tracked and
  non-ignored untracked file and of git's own files (the git and common directories,
  objects and index included, and each `.git` pointer), for submodules, nested
  repositories and linked worktrees too, with the one taken before. It aborts the run
  for good if anything changed or the repository cannot be read. Its own git calls
  run the same way, each in a process group killed when git exits, so a clean filter
  cannot leave a writer behind. Gitignored paths, files outside the repository and
  alternate object stores are not checked, and a process that left the group with
  `setsid()` survives the kill.
- **Reads leave git's files alone only in consult.py's environment:** it gives every
  git it starts, and both counterparts, `GIT_OPTIONAL_LOCKS=0`, `core.fsmonitor=false`
  and `diff.autoRefreshIndex=false`, so `git status` and `git diff` do not rewrite a
  stale index. That avoids writes; it does not prevent them. A command that discards
  the environment or overrides it still writes, and the check catches it.
- **An interrupted turn retires the run.** The run is `in-progress` on disk from before
  the first snapshot until the second passes. If `consult.py` dies in between —
  SIGKILL, an OOM kill, Android's phantom-process killer, a second signal — the run is
  refused from then on (exit 1, "unverified"): inspect the repository and start a new
  run. A counterpart that outlived the killed `consult.py` may still be running. Runs
  made by an older `consult.py` are refused the same way, and one `consult.py` at a
  time may work on a run (a second exits 1).
- **Codex as counterpart** keeps its shell, so it can run tests, but a test that writes
  a tracked or non-ignored file aborts the run. Its read-only sandbox **is not
  enforced under Termux** (a write succeeds), so the tripwire is the guarantee. User
  config, MCP servers, connectors, plugins, browser and computer use, and hooks are off;
  a loopback capture of its outgoing request proves that for plugins (opt-in:
  `CONSENSUS_CAPTURE=1 python3 -m unittest toolkit.tests.test_consensus.CodexCapture`,
  re-run after a Codex update), but app connectors never load against loopback, so
  their removal rests on `--disable apps`. The model catalog still forces code-mode
  `exec` and sub-agent tools; sub-agents run under the same flags. Its `findings` turn
  is `codex exec review --base <base sha>` (`--uncommitted` without a base), under the
  same flags. It takes no instructions with `--base`, and later turns resume its thread.
- **Claude as counterpart** has no shell in `ask` and `review` — only Read, Grep and
  Glob, no MCP — because Bash prefix rules cannot exclude `git diff --output=PATH`. It
  gets `git status`, the uncommitted diff and the log as files in `RUN/context/`, and
  cannot run tests. Pick Codex when the question needs code executed. Its `findings`
  turn is `/code-review <base sha>...<HEAD>` (the working tree without a base), which
  needs git and finder sub-agents. That turn alone gets Agent, plus Bash limited to
  `git diff|log|show|status|blame|merge-base|rev-parse|ls-files` and `ls`. A
  `git diff --output=FILE` outside the repository would go unseen there, an exposure
  Codex's shell has on every turn. Denied calls are listed under the answer.
- **For a branch review, pass `--base <ref>` to `new`** (e.g. `--base origin/main`),
  whichever counterpart you use. The ref is resolved to a commit once, at `new`, and
  every turn's prompt states the scope as `git diff <base commit>...<HEAD commit>`; a
  fetch or a deleted ref mid-run does not move it. Claude also gets that diff as
  `base.diff`, since it cannot ask git outside `findings`.
- **Plan items are numbered** `1.`, `2.`, … at the start of a line. An item runs to
  the next item or the next `#` heading. The verdict must answer each number exactly
  once; a verdict that skips one is a failure, not a pass.
- The repository must be a git repository: the tripwire needs it.
- Runs live under `~/.local/state/agent-config/consensus/`, never in the repository.
- One counterpart per run, one thread per run: every turn resumes the same session, so
  it remembers earlier rounds, its own /review included. `CONSENSUS_TIMEOUT` (seconds,
  default 900) bounds a turn.
