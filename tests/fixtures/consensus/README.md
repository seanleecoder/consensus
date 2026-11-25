# Sanitized consensus acceptance corpus

`acceptance.json` supplies deterministic protocol outcomes in both counterpart
orientations: ordinary review, candidate-only respond, missing-ID, wrong-revision
and blocked-withdrawal controls. Ordinary review cases explicitly use format 7,
with invalid-closure, retain-with-closure and duplicate-cycle negative controls
for both providers. Review and respond also reject rounds with valid or malformed
additions, blank proposal reasons and invalid proposal closures in both orientations.
The `non-blocking` cases accept that closure in review format 9 and respond format 10,
reject it in formats 7 and 8, and reject a round where the counterpart retains the
candidate or picks a different closure.
It contains synthetic source descriptions only.
These are acceptance expectations, not labels inferred from historical agreement.
`planning.json` adds plan/debug coverage and missing-ID controls.
`execution-streams.json` holds sanitized native shapes with terminal-result and
malformed optional-usage controls for both providers. `mixed-sources.json` keeps
paginated-source provenance, old anchors, a false fixed claim, an explicit user
risk decision and an unmapped third-party instruction together as quoted data.

`calibration.json` records contrasting intended/defective behavior, baseline
causation, unusual supported inputs, spec deviations, optional refactors,
hypothetical futures and unsupported fixed claims. Read the caller/requirement
rationale before labeling a candidate. It is a calibration seed, not a measured
provider accuracy or false-positive rate.

The subprocess suites remain the workflow corpus: test_consensus covers fresh
review, plan/debug and interrupted capture; test_consensus_respond covers
candidate-only independent assessment and invalid answers; test_consensus_followup
covers linked discovery, multiple sources, original anchors, mapped/unmapped and
contradictory replies, history and active-user decisions. Their fake providers
exercise both orientations without contacting services. Real opt-in verification,
cancellation and heartbeat gates remain required at acceptance boundaries.

Do not copy raw private retained runs into this directory. The read-only replay
helper can validate those runs in place, including ledger identity and hash pins,
while keeping optional metrics unknown for old runs.
