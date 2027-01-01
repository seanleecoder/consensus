# Fresh review

## Protocol: review mode

1. **Collect both reviews.** `findings RUN --side driver </dev/null` and
   `findings RUN </dev/null`, in either order; neither session sees the other. Each
   runs one harness's built-in review (Antigravity has none: its counterpart side runs
   the consensus-owned prompted blind review, `AGY_REVIEW`, recorded as
   `review_kind: prompted`), stores it in `RUN/sources/<side>-review.md`, then
   resumes the same session to list its findings as JSON, which become numbered
   candidates in `RUN/candidates.json` (`origin`: `driver-review` or
   `counterpart-review`). A listed path must name an entry in the worktree, the index,
   HEAD or the old side of the reviewed diff (base and merge base), or be empty.
   Inside an initialized submodule, the lookup includes its index and locally
   available reviewed gitlink commits. If the listing fails, run the same
   `findings` again. It resumes that session and lists
   again, without reviewing again. A rejected listing is kept in
   `sources/<side>-inventory-NNN.invalid.json` and uses no IDs; one rejected only for a
   missing path gets a fixed `finding-location` hint on the retry, and three rejected
   listings in a row for a side end the run as `failed` (provider and Git lookup failures
   do not count). A side whose listing completed, empty or not, cannot be collected again.
2. **Check the registry against both raw reports.** A listing can drop a finding.
   Read `sources/`, and `register` anything missing, weak candidates included:

   ```
   python3 -I consult.py register RUN <<'EOF'
   [{"claim": "average() divides by zero for []", "path": "src/a.py", "line": "42", "reason": "in the counterpart's review, not listed"}]
   EOF
   ```

   A registered path, like a listed one, must exist. For a finding about a file that does
   not exist yet (a missing test or migration), name that file in the claim and use the
   path of an existing file that should use it, or an empty path and line.

3. **Investigate every candidate yourself**, against the code, running targeted behavior
   checks where useful. Keep exact commands, working directory/runtime, expected and observed
   results and exit status in your proposal's evidence. A clean result needs a positive
   control showing that the probe detects failure. The script has no driver-side execution
   checkbox: you are responsible for the evidence and its relevance.
4. **Write `RUN/proposal.json`**, deciding **every** registered ID exactly once:

   ```json
   {"items": [
     {"id": "1", "disposition": "retain", "reason": "...", "evidence": "src/a.py:42 divides by len(xs)",
      "closure": "", "duplicate_of": "",
      "thread": {"tag": "fix", "path": "src/a.py", "line": "42",
                 "title": "Division by zero when the list is empty",
                 "body": "`average([])` raises ZeroDivisionError. Return None for an empty list."}},
     {"id": "2", "disposition": "withdraw", "reason": "Duplicate of 1.", "evidence": "same line", "thread": null,
      "closure": "duplicate", "duplicate_of": "1"}
   ]}
   ```

   `withdraw` with a reason and evidence instead of leaving a candidate out: `review`
   refuses a proposal that misses, repeats or invents an ID, or has a blank reason or
   evidence, before anything is sent. A duplicate is withdrawn, naming the ID that stays.
   Ordinary reviews use [closures](ordinary-closures.md): both agents
   must also agree on fixed/refuted/duplicate/out-of-scope/non-blocking and relationship
   targets. Judge each against the [merge-blocking bar](merge-verdict.md): a valid
   finding that does not block the merge is withdrawn as non-blocking.
   A retained candidate's `thread` is what may be posted. Use `fix` or `discuss` in
   ordinary review. Record a user's later risk acceptance in `respond` with a
   pinned reply. `path` is repo-relative and `line` is `N` or `N-M` on the **new** side
   of the diff, both optional; `title` and `body` go **verbatim** into `threads.md`, for
   the merge request's author: nothing about the driver, the counterpart or the rounds.
   Arguments for the counterpart go in `reason` and `evidence`. A review that may become
   threads needs `--base` at `new`, and the changes already committed and pushed, so that
   line numbers refer to a commit the merge request shows. If they are not, ask the user
   to commit and push them before the run. **Never commit or push yourself.** A base without
   committed changes up to HEAD, such as the branch's own remote ref after a push, is
   refused. Leave out `--base` to review only uncommitted changes.
5. **Review loop.** `review`, with a note if you have one. The counterpart decides every
   ID on its own, approves or objects to the wording of each thread you both retain,
   and may add candidates. The per-ID table shows each status: `agreed`, `disputed`
   (dispositions differ), `wording` (both retain, it objects: the text it would post
   instead is printed under the table, in `transcript.md`, and by `status`),
   `incomplete` (missing evidence or a verification gate below failed). For each open ID check
   its case against the code:
   - correct → change `proposal.json` (the revision number goes up by itself);
   - wrong → keep your decision and rebut it in the next note **with evidence**.

   When only wording is open, the round says so. Check every suggested thread (tag,
   location, title, body) against the code first. If all are right, `accept RUN` takes them
   as written and ends the run as agreed, without another provider call. `outcome.md` and
   `threads.md` name the accepted IDs. If you would change any of them, edit
   `proposal.json` and use `review`. `accept` refuses when anything else is open, when
   `proposal.json` or the registry changed since the round, or when a suggestion is
   unusable (a blank body or title, a wrong location or tag). Changed code ends the run.

   An added candidate is registered with a new ID, and the next `review` is refused
   until your proposal decides it. Never change a decision only because it was
   challenged, and never repeat a rebuttal without new evidence.

The code under review is frozen by the first `findings`: a commit, a staging change or
an edited, added or deleted file afterwards makes every later call exit 1 ("the reviewed
code changed"). Start a new run then. A `git fetch` between calls does not count, but during
a call it aborts the run.


## MR review threads

When a review run is agreed, `consult.py` writes `RUN/threads.md` from the agreed
proposal. It has one block per retained `fix` or `discuss` candidate: the location as
heading, then the title and body verbatim, ready to paste on that line of the merge
request's diff. A thread without a location is a general comment. Withdrawn items
are omitted. With nothing to
post it says "No findings to post." The header names the reviewed commit and vouches
for its line numbers only when that is true. It warns instead when the run had no
`--base`, or when the reviewed tree had uncommitted or untracked changes, which every
review reads too.

In respond mode, supplied findings appear as a source-linked validation index.
Only genuinely new additions produce paste-ready thread blocks; this avoids
reposting an existing review comment. The report never claims the whole PR/MR is clean.
