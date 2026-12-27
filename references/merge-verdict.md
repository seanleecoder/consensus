# Merge verdict and chain budget

A review followed by fix-and-follow-up rounds must end. Agreeing that a claim is
*true* is not the same as agreeing that it *blocks the merge*. Unless both questions
are asked, every valid edge case is fixed. The fix adds code, and the next discovery
finds new edge cases in that code. Three chains in November 2026 (9, 12 and 9
runs) ended this way, and none produced a clean follow-up. One branch grew from
383 to 2,639 inserted lines while it chased adversaries that nobody had put in
scope.

## State the goal once

Pass `--goal` on a chain's first run (`review`, or the first `respond`). It holds
one or two sentences: what the branch is for, and which inputs or adversaries are
out of scope.

```sh
python3 -I -B consult.py new --mode review --verify --base origin/main --title "Review" \
  --goal "Let consensus run on agy 1.5. Out of scope: hostile same-user processes and a malicious agy binary." </dev/null
```

The counterpart's role brief carries it, and a `--previous` child inherits it at
`supply` unless it passes its own. It never reaches the findings listing prompt,
so the listing stays a verbatim inventory. Without a goal, the brief says to infer
the purpose from the task, and the report says that no goal was stated. The
default threat model then applies: hostile processes running as the same user and
the installed harness binaries are out of scope, unless the changes defend against
them. For a branch that does defend against them, state `--goal`.

## The merge-blocking bar

Every review and respond decision is judged against this bar. The exact prompt
text is `MERGE_BAR` in `config.py`.

| Decision | When |
| --- | --- |
| retain + `fix` | A defect this branch causes or exposes that breaks realistic use for the goal. That covers primary behaviour broken, a regression, a silent wrong result or data loss, a security or boundary violation within the threat model, and a test that falsely passes on core behaviour. |
| retain + `discuss` | Such a defect that cannot be verified, or a real requirement ambiguity. |
| withdraw + `non-blocking` | A valid claim below the bar: inputs or adversaries outside the threat model, hardening beyond the goal, diagnostic imprecision, test style, fallback coverage, wording. The reason says the claim is valid and why it does not block this merge. |
| retain + `won't fix` | Risk the user explicitly accepted in a pinned response cited by the proposal. Available in respond mode. |

When a defect shows only in an unusual case, its effect decides:

| Effect | Blocks |
| --- | --- |
| A lasting loss, or a wrong record that stays | yes |
| A wrong result that soon corrects itself | no |
| A visible failure the user can recover from | no |

Security, boundary and data-loss defects within the threat model are never
`non-blocking`. Both sides must agree on the closure: retain against non-blocking
is disputed. A blocked check still cannot substantiate a withdrawal.

**Follow-ups** (`respond --previous`) add a bar chosen by their frozen discovery scope:

- **Full re-review** (the default with `--discover`; `FOLLOW_UP_FULL_BAR`). A new
  candidate blocks when it meets the bar: a missed blocker in the original change,
  a broken or incomplete inherited fix, or a blocking regression. It stays
  non-blocking when it is new hardening of fix code, a defect in a test that exists
  only to cover a non-blocker, or a rediscovered non-blocker whose impact has not
  worsened. Rediscovered accepted risk stays retain + `won't fix`.
- **Delta (`--discovery-scope auto`) or candidate-only** (`FOLLOW_UP_BAR`). A new
  candidate blocks only if it shows an inherited fix broken or incomplete, or a
  blocking regression introduced since the previous review.

A standalone `respond` without `--previous` keeps the ordinary bar.

Parents carry agreed `non-blocking` findings and agreed `won't fix`
findings with a valid `risk_acceptance` citation into a child as closed history.
They appear under "Historical findings not reassessed" and can be reopened by
`root_id`. On direct import, a `won't fix` tag without that evidence stays active.

## Chain budget

| Counter | Limit | Counts |
| --- | --- | --- |
| `chain_depth` | 3 | A review or a respond without `--previous` is 1; each child adds 1 |
| `discovery_runs` | 2 | A review counts 1; each run with `--discover` adds 1 |

`supply` refuses an over-budget child, after validating the parent and before
anything is frozen or sent. Its message names the available options. When only
the discovery limit is exhausted, start a new candidate-only run without
`--discover`. A candidate-only child retains the historical discovery count and
incurs only the depth limit. Only the user can
authorize another run, with `new … --allow-extra-followup`. The outcome then
records it as over budget. `consult.py roots PARENT` prints the parent's counters
and the limits, counted from its pinned parent snapshots.

A fresh `review` (or a `respond` without `--previous`) on a branch that already
has completed runs prints a warning and records it, because it restarts the
budget. Based runs look for prior reviews of the same named branch and check
its reflog for earlier unmerged tips after an amend. Base-less runs look for the
same checkout and exact HEAD. Previous links identify the remaining chain tips.
Only a unique tip with confirmed branch identity is suggested as a parent.
Detached records without branch identity can still produce an overlap
warning.
Never start one, or pass `--allow-extra-followup`, unless the user asked.

## Lifecycle

1. `review --verify --base REF --goal …`. If READY TO MERGE, merge.
2. Fix only the blockers. Then run `respond --previous RUN1 --discover --base REF`,
   a full-branch re-review, preferably from the other harness: swap `--driver` and
   `--with`. After an Antigravity review, use the Claude ↔ Codex pair for a
   merge-readiness decision. Prompted Antigravity discovery uses a slot and
   cannot anchor later readiness or delta discovery. If READY TO MERGE, merge.
3. Only if blockers remain: fix them, then run a candidate-only
   `respond --previous RUN2` (no `--discover`). Then merge, or the user decides.

"Fix all kept findings" means the blocking IDs. Fix a non-blocker only if the user
names it. Each fix adds at most one regression test for its own finding, with no
new gates or hardening beyond it.

### Why pass 2 re-reviews the full branch (V1, 2026-11-24)

A fresh Claude reviewer and Codex blind-labelled the 148 findings that both
reviewers kept in the November chains. Later fresh full reviews kept 21 findings;
both models call 10 of them blockers, in the original change. Examples: a NUL in a
grep pattern crashing the tool server, a symlink inside a granted directory reaching
home secrets, and glob characters widening a grant. The agy ones surfaced only after
the other harness drove. Later delta follow-ups kept 107 findings; both models call
8 of them blockers, mostly in fix code. A delta pass 2 would have shipped the 10.

## The verdict

Every review/respond `outcome.md` opens with one verdict, which `consult.py` also
prints as `MERGE VERDICT:`. They are checked in this order:

| Verdict | When | Next |
| --- | --- | --- |
| UNRESOLVED — USER DECIDES | The run ended in no-consensus or stall | The user decides the open items, including pending final-round additions |
| READY TO MERGE | Agreed, with no retained fix/discuss, a clean checkout and confirmed discovery for the current branch range | Merge without another follow-up |
| READY TO MERGE — COMMIT AND PUSH REVIEWED CHANGES | Coverage is confirmed and the review includes a dirty or unverified working tree | Commit and push the exact reviewed changes before merging. They can use the completed review. |
| CHECKED SCOPE CLEAR | Agreed, with no retained fix/discuss, and no confirmed discovery for the current branch range | The checked findings or changes have no open blockers |
| CHAIN LIMIT — USER DECIDES | Blockers remain at depth 3 | Merge as is, verify with an authorized candidate-only run, or split the work |
| FIX BLOCKERS (N), budget left k run(s) | Otherwise | Fix the listed IDs, then follow up |

A candidate-only run can reuse its most recent pinned based discovery only when
that review had a clean checkout and the reviewed tip is an ancestor of the
current HEAD with the same unique merge base and no intervening merges.

Below the verdict come the following lines:

- the chain line (`Chain: run d/3, discovery n/2`) and comparable branch diff counts when available;
- a warning when the branch diff has more than twice the changed lines of its first
  review and grew by at least 100 lines. A candidate-only follow-up can reuse the
  first run's base for this comparison. The warning requires a clean first checkout
  and the same available, unique merge base for both measurements;
- the goal;
- the blocking IDs;
- the **Valid, non-blocking** section.

`threads.md` lists non-blockers in a footer and never as paste blocks.

## Inspect a completed chain

Use `consult.py list` to find the completed review or respond archive you want
to inspect, then run `python3 -I -B consult.py status RUN --chain </dev/null`.
The view shows that run and its pinned ancestors, oldest first. Pick a tip
explicitly when a chain forks; the command never picks a sibling or follows a
newer run. It does not write archives or call providers.

Each entry shows the archived verdict, review scope, provider-call telemetry,
budget and any recorded override. Blocker changes use stable finding roots,
since a finding's local ID can change between runs. Unresolved
verdicts do not imply that previously listed blockers were fixed. An ancestor
can still be displayed if its original archive moved; its optional call
telemetry is unknown unless the original archive still matches the pinned copy.
Each run's recorded checkout is checked separately, so a renamed or unavailable
ancestor checkout does not hide its pinned decisions.

`current` means the recorded checkout, branch, HEAD, base and full scope
fingerprint matched at inspection time. `historical` means a known mismatch;
`unknown` means a checkout, ref or pin could not be verified. For a review
before the first commit, an explicit null HEAD matches only on the same unborn
branch with no base and an unchanged scope. A missing HEAD pin or a ref pointing
to an unavailable object cannot establish a match.

A candidate-only follow-up without its own base must also match the discovery
base it inherited. For expressions relative to HEAD or the same advancing local
branch (such as `HEAD~1`), status uses the commit pinned at discovery. It still
checks independently moving refs such as `origin/main` against their live values.
Unqualified upstream and push selectors (`@{u}`, `@{upstream}`, `@{push}`) follow
the discovery branch even if the child switches branches. If that branch or
its tracking target cannot be verified, the inherited snapshot is `unknown`.

Both explicit and inherited ranges require a locally available merge base.
If shallow history cuts it off, the snapshot is `unknown`. When the review
recorded a unique merge base, a different live merge base makes the snapshot
`historical`, and multiple live merge bases make it `unknown`. Git can identify
a shallow checkout, but a different merge base beyond its boundary stays hidden
until more history is available. For runs without a unique pin (including dirty
root reviews and ambiguous ranges), status checks only that
a merge base is available.

Version 3 snapshots record Git replacement refs and whether Git uses them in
each checkout, including initialized submodules. Adding, removing or retargeting
a mapping can change the reviewed diff without moving either tip. A change to
any mapping makes the snapshot historical, even if unrelated to that diff.
Inherited coverage and delta discovery also require matching replacement state.
Delta discovery and new candidate-only follow-ups that inherit merge readiness
require an available, unchanged merge base for every discovery since and
including the last full review. Consensus ignores `GIT_TRACE*` variables when
it reads replacement refs.
Overriding replacement behavior with `GIT_NO_REPLACE_OBJECTS` or
`GIT_REPLACE_REF_BASE` prevents verification and new freezes.

Unversioned and version 2 archives remain readable. With replacement refs
present, their replacement state is unknown. Without refs, the old comparison
still applies and cannot detect a replacement removed since the review.

Staged entries and file contents must also match.
New runs distinguish an intent-to-add entry (`git add -N`) from a staged empty
file. An older fingerprint that cannot distinguish them reports `unknown` even
if its hash matches. Committing previously reviewed dirty changes also changes
the snapshot. The archived verdict remains visible, but only a current selected
tip supplies a current next step. A damaged required pin is an error, and no
archived override grants another run.
