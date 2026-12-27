## Protocol: plan and investigate mode

1. **Investigate first, alone.** Read the code and gather evidence until you hold a
   view of your own. Create `RUN/plan.md` for your draft. The `new` command
   leaves that path absent. Keep the draft private during the blind round. With
   Antigravity, pass a narrow `--read PATH` at `new` for each required external path.
   See the [adapter](../docs/antigravity.md#consensus-provider)
   for the scope and recovery rules.
2. **Blind round.** `ask` with the task only: scope, constraints, what the user asked,
   **not your conclusions**. Compare its answer with your draft; that difference is the
   point of the exercise. `review` refuses until an `ask` has completed. This proves the
   order, not that your question was neutral. The first completed `ask` also records HEAD
   and the files; if they differ at a later `review`, it warns, and `outcome.md` names what
   changed. Judge whether the blind answer still applies, or start a new run.
3. **Merge** into `plan.md` as numbered items (`1.`, `2.`, …), with evidence:
   - **plan** — steps, files touched, risks, and how the result will be verified.
   - **investigate** — findings, each with evidence (`file:line`, output), and what is
     still unknown. End with a conclusion, ranked options, or the **next experiment**
     and what each result would mean. Call a cause confirmed only if an observation
     rules out the competing explanations. No fix and no implementation steps.
4. **Review loop.** `review`, with a note answering the previous round's objections
   item by item: correct → change `plan.md`; wrong → rebut it with evidence. The
   counterpart objects or adds only for something material and names the requirement,
   correctness issue or experimental inference at stake; non-material suggestions come
   as comments on `agree` items, each of which needs evidence. Consider them, but they
   need no new revision.
   If the file is missing or blank, write the numbered plan and retry in the
   same run. The refusal uses no round. With `review RUN --compact`, read
   the full comments and evidence in the printed transcript path before revising.
