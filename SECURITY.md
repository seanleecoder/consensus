# Security policy

consensus starts other coding agents headless, lets them read your repository
and, in verified discussions, run shell commands. Its integrity checks detect
repository changes; they do not contain a process (see "What a run sends, keeps
and costs" in the [README](README.md) and
[troubleshooting](references/troubleshooting.md) for the documented limits).

## Reporting a vulnerability

Please report suspected vulnerabilities privately through GitHub's
**Report a vulnerability** button on this repository's Security tab
(private vulnerability reporting). Do not open a public issue for them.
Include the output of `consult.py --version`, the consensus and agent-check commits,
the versions of the CLIs involved (`claude`, `codex`, `agy`, `grok` or `cursor-agent`,
each with `--version`), the platform, and
the smallest reproduction you have. Redact credentials and private code.

This is a personal project maintained on a best-effort basis. Fixes land on
`main`; there are no maintained release branches.

## In scope

- A counterpart changing the repository or other files without the run being
  aborted, where the documentation says the change is detected.
- Agreement, a merge verdict or execution credit produced from input that the
  documentation says is refused (wrong revision, missing IDs, denied or
  malformed execution events, altered pins).
- Credentials or environment variables reaching a provider or the run archive
  beyond what the README describes.
- The installer replacing or deleting entries it did not create.

Hostile processes running as the same user and the installed harness binaries
themselves are outside the default threat model (see
[merge verdict](references/merge-verdict.md)).
