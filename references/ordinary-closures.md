# Ordinary review closure protocol

New ordinary reviews require `closure`, `duplicate_of` and `recurrence_of` strings
in every proposal and counterpart item. Retain uses empty closure. Withdraw uses
fixed, refuted, duplicate, out-of-scope or non-blocking: valid, but below the
[merge-blocking bar](merge-verdict.md). Duplicate names another current ID;
cycles/self/unknown targets are refused. Recurrence names a known fixed historical
root; an ordinary review with no imported history cannot invent that relationship.
Both agents must agree on closure/relationships as well as disposition and wording.
An answer whose only resolution problems are dispositions their own closures
contradict (withdrawn with no closure, or retained with one) is rejected with the
fixed `closure-disposition` retry hint; any other closure or relationship error
keeps the broader `closure` hint. Neither uses a round, and acceptance is unchanged.
Blocked withdrawals remain incomplete. A user can record risk acceptance in
`respond` by citing an explicit pinned active-user reply with `risk_acceptance`.

Verified answers also carry `unresolved_prerequisite` ([verification](verification.md)).
Ordinary reviews use format 11. Runs in an older format are refused before any provider
call, open or completed; nothing rewrites them.
Structured withdrawals with agreed closure import as closed history. Agreed
retain + `won't fix` stays active on direct import without a valid citation.
An agreed citation imports as closed history. New full discovery may explicitly reopen
or identify recurrence. Preserve every
candidate/duplicate ID, canonical target and agreed wording. No broad migration
or automatic archive repair is introduced.
