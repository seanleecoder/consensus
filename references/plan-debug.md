## Protocol: plan and debug mode

1. **Investigate first, alone.** Read the code and gather evidence until you hold a
   view of your own. Draft it into `RUN/plan.md`, but do not send it yet. With
   Antigravity, pass a narrow `--read PATH` at `new` for each required external path.
   See the [adapter](../docs/antigravity.md#consensus-provider)
   for the scope and recovery rules.
2. **Blind round.** `ask` with the task only: scope, constraints, what the user asked,
   **not your conclusions**. Compare its answer with your draft; that difference is the
   point of the exercise.
3. **Merge** into `plan.md` as numbered items (`1.`, `2.`, …), with evidence:
   - **plan** — steps, files touched, risks, and how the result will be verified.
   - **debug** — hypotheses ranked by evidence, and the **next experiment**, chosen
     to tell the leading hypotheses apart. Agree on what to test, not on a fix.
4. **Review loop.** `review`, with a note answering the previous round's objections
   item by item: correct → change `plan.md`; wrong → rebut it with evidence. The
   counterpart objects or adds only for something material and names the requirement,
   correctness issue or experimental inference at stake; non-material suggestions come
   as comments on `agree` items. Consider them, but they need no new revision.
