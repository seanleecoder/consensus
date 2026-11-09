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
    parent provenance limits, discovery scope (delta or full, the fallback reason and the
    earlier runs covering the rest), replies considered/unmapped and unchecked
    history. Supplied/inherited findings are validation results, not new-thread drafts.
  - **debug** — the experiment and what each result would mean.
- **Not agreed** (4 only): each open item with both sides' decision, reason and evidence.
- **Next — the user chooses:**
  1. **Implement** the agreed revision: the plan, or the review's `fix` threads.
  2. **MR review threads** (an agreed review): give the path of `RUN/threads.md`.
  3. Nothing: the run stays on disk.

Do not start any of them until the user picks one.


## If the user picks Implement

Implement the agreed revision. If it has to change materially — a step proves wrong,
the scope grows — stop and either start a new run for the changed plan (an agreed run
is closed) or ask the user. A silent deviation turns the agreement into fiction.
