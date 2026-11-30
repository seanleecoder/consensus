# Changelog

## Unreleased — public release preparation

- MIT license, security policy and contributing guide; the README now covers
  installing from the public repositories, uninstalling, what a run sends,
  keeps and costs, configuration, and the CLI versions the live gates last
  passed with. Antigravity is documented as an experimental plan/debug
  counterpart; agent-config migration moved to `docs/upgrading-from-agent-config.md`.
- `CONSENSUS_CLAUDE_MODEL`, `CONSENSUS_CODEX_MODEL` and `CONSENSUS_AGY_MODEL`
  optionally pass `--model` to each CLI (also in the Antigravity live gate);
  `CONSENSUS_CLAUDE_EFFORT` and `CONSENSUS_CODEX_EFFORT` set the effort level.
  CONTRIBUTING records the cheapest Claude setting that passes the live gates.
- A malformed `CONSENSUS_TIMEOUT` is a `consult:` usage error (exit 2), not an
  import-time traceback.
- State directories created by `new` are owner-only whatever the umask.
- CI runs the offline suite on Linux and macOS with Python 3.11 and 3.13.
- The Claude smoke gate's policy-mutation test no longer errors when
  `CONSENSUS_CLAUDE_SMOKE=1` (it patched a skip attribute that only exists when
  the gate is skipped).

## 2026-11-29 — full-branch follow-up fixes

- Merge readiness checks initialized nested submodules and verifies edits
  hidden by index flags using a temporary index limited to the flagged paths.
- New rollback journals are tied to the installing checkout. They preserve
  the original link payloads, support identifiable legacy owners, and report
  entries already in their original state.
- Antigravity checks reported read paths on nonzero exits and timeouts.
  Claude rejects malformed denial lists and denial fields before they can
  affect execution credit.
- Follow-ups pin each recovered acceptance source once and retain its
  original review HEAD as historical provenance.
- Non-verified runs can use safely ignored state directories. Mutating
  commands validate the location before creating a missing lock.
- Corrupt run state and unwritable capture files have normal diagnostics.
  A denied capture open records no provider invocation.

## 2026-11-29 — whole-repository review fixes

Fixes every finding of the first whole-repository consensus review, as agreed
in the follow-up plan with Codex:

- `tools/install.py --rollback` restores or removes only links that still point
  at this checkout and continues past anything else; the rollback record is
  replaced atomically before each link changes.
- A failed initial repository snapshot no longer strands a run `in-progress`.
- The runtime fingerprint enumerates `consult.py` and `consensus_core/` only;
  a clean checkout's `source_sha256` is unchanged.
- `status --details` of a completed follow-up still prints the validation index
  when the reviewed checkout has moved or gone.
- Run artifacts inside the checkout are refused in every mode, not only with
  `--verify`; existing runs there are refused for mutation.
- Merge-verdict cleanliness ignores `submodule.*.ignore`.
- Plan/debug keep invalid verdicts under `rounds/` and fail after three in a row.
- A missing `git` or provider executable is a `consult:` error, not a traceback;
  provider telemetry closes the call.
- Malformed Claude event shapes are a normal failure without execution credit.
- A follow-up's bundle recovers each accepted risk's pinned user reply, so a
  rediscovered finding can reopen its root and stay `won't fix`.

## 2026-11-28 — own repository

- The skill moved out of agent-config (`toolkit/skills/consensus`) into this
  repository, whose root is the skill directory. History of the moved files is
  kept. `toolkit/consensus-{replay,aggregate}.py` became `tools/{replay,aggregate}.py`;
  the consensus-provider part of agent-config's Antigravity adapter became
  `docs/antigravity.md`; `tools/install.py` wires the harnesses without
  agent-config. Shared helpers come from a linked agent-check checkout
  (`consensus_core/agent_check.py`); provenance labels are unchanged. The source
  fingerprint now skips `tests/`, `tools/` and the link. The archive path is unchanged.

## Before this repository

The skill was developed inside a private repository (agent-config) until
2026-11-28. Its earlier changelog is not part of this repository.
