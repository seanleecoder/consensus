# AGENTS.md — consensus

This repository is the `consensus` skill: `SKILL.md`, `consult.py` and
`consensus_core/` are what harnesses load; `references/` holds the protocol
details SKILL.md routes to. `tools/` holds the installer and read-only archive
tools; `tests/` the offline suite and opt-in live gates.

## Rules

1. **agent-check is a dependency, not vendored.** `consensus_core/agent_check.py`
   puts the linked checkout's `lib/` on `sys.path`. Runtime provenance labels
   those helpers `lib/<name>.py` and `check-guidance.md.in`; keep that.
2. **The source fingerprint covers `consult.py` and `consensus_core/` only**
   (`metrics.runtime_sources` enumerates exactly those; anything else in the
   checkout, such as `tests/`, `tools/`, `agent-check` or a `.venv`, is not hashed).
3. **Completed archives are never rewritten.** Tools read only the
   current formats (`readiness.expected_format`); older runs stay as plain files. The archive
   path `~/.local/state/agent-config/consensus` is kept on purpose.
4. **Run the suite before committing** (CONTRIBUTING → Tests) through agent-check.
   Missing prerequisites and empty collections are not passes.
5. **Every scripted edit asserts its anchor; every "0 hits" result is paired
   with a probe that returns hits.** Mutation helpers in the tests fail when an
   anchor disappears — keep it that way.
6. **Propose, never publish.** The skill stops at a report; so do agents
   working here.
