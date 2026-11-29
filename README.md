# consensus

A skill that lets Claude Code and Codex (and Antigravity, for plans and
debugging) agree **before** anything is implemented or posted: review findings,
follow-up reviews after fixes and replies, supplied findings, an implementation
plan, or the next debugging experiment. Start it from either CLI in words ("get
consensus with Codex on …"). Your harness drives; the other one is called
headless through `consult.py`, resumes the same thread each round, and answers
every item with agree, object or add. A run ends in a **report**, never an
implementation. Protocol, guarantees and limits: [`SKILL.md`](SKILL.md) and
[`references/`](references/); the merge verdict and chain budget:
[`references/merge-verdict.md`](references/merge-verdict.md).

This repository is the skill directory itself: the harnesses link to its root.

## Requirements

- Android (Termux) or another POSIX system with Python 3.11+ and Git.
- [agent-check](../agent-check): its `lib/` provides `check_env`,
  `harness_config` and `procgroup`, and its wrapper runs verification commands.
  It is a dependency, not vendored.
- The counterpart CLIs you use: `claude`, `codex`, optionally `agy`.

## Install

```bash
git clone <agent-check repository> ~/src/personal/agent-check
git clone <this repository> ~/src/personal/consensus
python3 -B ~/src/personal/agent-check/install-checks.py
python3 -B ~/src/personal/consensus/tools/install.py
```

`tools/install.py` links agent-check as `agent-check` at this repository's root
(gitignored; `AGENT_CHECK_ROOT` names another checkout, default the sibling
`../agent-check`), then links the repository as the `consensus` skill:

| Harness | Link |
|---|---|
| Claude Code | `~/.claude/skills/consensus` |
| Codex | `~/.agents/skills/consensus` |
| Antigravity | `~/.gemini/config/plugins/agent-config/skills/consensus`, only when agent-config has registered that plugin |

Antigravity discovers skills through installed plugins; only agent-config's
plugin layout has been verified with `agy`, so the installer joins it rather
than registering a second plugin. It needs no `work/env` or other agent-config
configuration.

Links run this checkout in place: a `git pull` needs no reinstall.

### Upgrading from agent-config

Before this split the skill lived in agent-config's `toolkit/skills/consensus`.
The installer recognises links to any `…/toolkit/skills/consensus` (also
dangling ones), records them in `~/.local/state/consensus/install-backup-v2.json`
and replaces them. It refuses any other existing entry, before changing
anything. To go back:

```bash
python3 -B ~/src/personal/consensus/tools/install.py --rollback
```

The installer records the checkout it ran from and replaces the record atomically
before each link changes. Run rollback from that checkout. Rollback restores each
recorded link, or removes a link that did not exist, while it still points at the
installing checkout. Entries already in their original state are reported as such.
Other replacements are left alone while the remaining links are restored. A
successful rollback consumes the record.

The installer can adopt the legacy `install-backup.json` when the installed links
identify a single owner. It preserves ambiguous legacy records and conflicting
journals for inspection. The versioned filename also keeps older installer copies
from consuming new rollback records.

## Runs and the archive

Every run lives under `$XDG_STATE_HOME/agent-config/consensus/` (default
`~/.local/state/agent-config/consensus/`); the path predates the split and is
kept so existing archives stay in place. Completed older runs stay readable;
`consult.py list` summarises them. Read-only tools, no provider calls:

```bash
python3 -I -B tools/replay.py --run RUN                 # pins, ledgers, telemetry
python3 -I -B tools/replay.py --corpus tests/fixtures/consensus/acceptance.json
python3 -I -B tools/aggregate.py --root ~/.local/state/agent-config/consensus
```

## Tests

Offline, with fake providers and real Git, through agent-check's runner:

```bash
agent-check --log "$TMPDIR/consensus-tests.log" -- python3 -B ../agent-check/check-unittest.py tests --jobs 5
```

About five minutes on the phone. An empty collection is a failure. Opt-in live
gates make real model calls: `CONSENSUS_VERIFY=1` (`tests.test_consensus_verify_gates`),
`CONSENSUS_CAPTURE=1` (`tests.test_consensus.CodexCapture`), `CONSENSUS_AGY=1`
(`tests.test_antigravity_gates`, see [docs/antigravity.md](docs/antigravity.md))
and `CONSENSUS_CLAUDE_SMOKE=1` (`tests.test_consensus_harness`). Run them with
`python3 -B -m unittest MODULE -v` from the repository root after a CLI update.

History: [CHANGELOG.md](CHANGELOG.md).
