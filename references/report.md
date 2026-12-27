## The report

When a run ends (0 or 4), you change nothing: no edits, no commits, no comments. Tell
the user, concisely:

- **Merge verdict** (review/respond), first: the `MERGE VERDICT` line and the chain
  line from `outcome.md`, with any diff-growth, over-budget or restarted-chain warning.
- **Outcome:** agreed, `no-consensus` or `stalled`, the revision, the rounds, the
  counterpart, and the paths of `outcome.md` and `transcript.md`.
- **Items:**
  - **review** — `outcome.md`'s table, one row per candidate: ID, which review it came
    from (or who added it), the claim, each side's final decision, its status and the
    round it last changed. Blocking (fix/discuss) items with tag, `path:line` and title
    first; then the valid non-blocking items, kept apart from the blockers; `won't fix`
    and other withdrawn items last, each with its reason.
  - **plan** — the steps.
  - **respond** — the per-candidate decisions with source refs, original anchor limits,
    judged local HEAD and any review-head mismatch, blocked checks, and from
    "Before the exchange" which first decisions differed and who moved. For follow-ups
    include previous/current resolution, stable root IDs,
    parent provenance limits, discovery scope (delta or full, the fallback reason and the
    earlier runs covering the rest), replies considered/unmapped and unchecked
    history. Supplied/inherited findings are validation results, not new-thread drafts.
  - **investigate** — the findings with evidence, what is still unknown, and the
    conclusion, ranked options, or next experiment and what each result would mean.
- **Not agreed** (4 only): each disputed item with both sides' decision, reason and
  evidence, plus any pending final-round addition with the details recorded for it.
- **Next — the user chooses**, led by the verdict:
  1. **READY TO MERGE** allows merging without another follow-up.
  2. **READY TO MERGE — COMMIT AND PUSH REVIEWED CHANGES** requires publishing
     those exact working-tree changes before merging. They can use the completed review.
  3. **CHECKED SCOPE CLEAR** reports agreement within the checked scope.
  4. **Implement** the agreed revision: the plan, or the review's blocking `fix`
     threads only, each with at most one regression test (FIX BLOCKERS). Non-blockers
     only when the user names them. An investigation has nothing to implement: offer a
     `plan` run, or the agreed experiment.
  5. **MR review threads** (an agreed review): give the path of `RUN/threads.md`.
  6. Nothing: the run stays on disk.

  For FIX BLOCKERS, show the optional follow-up command from the current
  `status RUN --chain` when available. It uses the selected parent and, while
  discovery budget remains, its pinned comparison commit. Confirm that base
  still matches the intended scope. If no base was recorded, ask which to use.
  Keep shell continuations intact and run only after the user chooses.

  At CHAIN LIMIT or UNRESOLVED, the user decides; never start another follow-up
  on your own.

Do not start any of them until the user picks one.


## If the user picks Implement

Implement the agreed revision. If it has to change materially — a step proves wrong,
the scope grows — stop and either start a new run for the changed plan (an agreed run
is closed) or ask the user. A silent deviation turns the agreement into fiction.
