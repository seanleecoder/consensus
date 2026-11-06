# Ordinary review closure protocol (new format 7)

New ordinary reviews require `closure`, `duplicate_of` and `recurrence_of` strings
in every proposal and counterpart item. Retain uses empty closure. Withdraw uses
fixed, refuted, duplicate or out-of-scope. Duplicate names another current ID;
cycles/self/unknown targets are refused. Recurrence names a known fixed historical
root; an ordinary review with no imported history cannot invent that relationship.
Both agents must agree on closure/relationships as well as disposition and wording.
Blocked withdrawals remain incomplete. Accepted risk stays retain/won't fix.

This changes persisted proposal/decision schemas, so ordinary reviews use format 7.
Plan/debug remain format 5 and respond remains format 6. In-flight old ordinary
reviews are refused before any provider call. Completed format-5/6/7 archives
remain readable and importable as recorded history without rewriting them.
Legacy withdrawals lack structured closure and remain conservatively active.
A new format-7 closed finding imports as closed history into a respond child;
new full discovery may explicitly reopen or identify recurrence. Preserve every
candidate/duplicate ID, canonical target and agreed wording. No broad migration
or automatic archive repair is introduced.
