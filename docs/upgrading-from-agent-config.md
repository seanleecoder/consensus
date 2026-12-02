# Upgrading from agent-config

Before it became its own repository, the skill lived in agent-config's
`toolkit/skills/consensus`. New installs can skip this page.

`tools/install.py` recognises links to any `…/toolkit/skills/consensus` (also
dangling ones), records them in `~/.local/state/consensus/install-backup-v2.json`
and replaces them. It refuses any other existing entry, before changing
anything. To go back:

```bash
python3 -B consensus/tools/install.py --rollback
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

Runs stay under `~/.local/state/agent-config/consensus/`, so archives made before
the split remain where they were and stay readable.

When agent-config has registered its Antigravity plugin
(`~/.gemini/config/plugins/agent-config`), the installer also links the skill
into that plugin's `skills/`, so `agy` itself can discover it. That discovery
route is optional and needs agent-config; see [Antigravity](antigravity.md).
