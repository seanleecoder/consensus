# Antigravity (Gemini) as a consensus counterpart

**Experimental.** Claude Code, Codex and Grok Build can call Antigravity with
`--with antigravity` for plan, investigate, review and respond. Respond, and review with
`--verify`, need macOS on arm64.

Antigravity can also drive, in every mode, with an explicit
`--driver antigravity --with claude|codex|grok`. Plan, investigate and candidate-only respond
then start no headless `agy`; review and `respond --discover` use it only for the
driver's blind review and listing. The counterpart runs any verified discussion, so
driving does not need macOS.

The CLI is `agy`. Runs use the model selected in agy; set `CONSENSUS_AGY_MODEL` to choose
another. The adapter turns the background updater off for its own processes. Set
`AGY_CLI_DISABLE_AUTO_UPDATE=true` to do the same for others
([vendor troubleshooting](https://antigravity.google/docs/cli-troubleshooting?hl=en)).

Letting `agy` discover the skill itself is optional and needs agent-config's Antigravity
plugin (`~/.gemini/config/plugins/agent-config`). `tools/install.py` links this
repository into that plugin only when it exists.

## Consensus provider

Claude Code, Codex and Grok Build can each drive. When driver detection is ambiguous, pass
`--driver claude`, `--driver codex` or `--driver grok`.

```sh
python3 -I -B ~/.agents/skills/consensus/consult.py new --mode plan --with antigravity \
  --driver codex --base origin/main --title "Review the plan" </dev/null
```

For a file or directory outside the checkout, pass `--read PATH` at `new`.
Repeat the flag for each path. Prefer exact file grants and keep credentials
out of the evidence. The grants stay fixed for the run. Antigravity can read
files by absolute path and return a structured answer. It has no shell, list
or search tool, or native review command.

### Review counterpart

agy has no built-in review, so its side of `findings` runs the **prompted blind review**:
the fixed `AGY_REVIEW` prompt in [`consensus_core/config.py`](../consensus_core/config.py),
with the scope files in `RUN/context/` and the committed range. Like a native review, it
carries no role brief, title, goal, merge bar or driver view. The listing and the rounds
resume the same conversation.

The side records `review_kind: prompted` and `review_prompt_sha`, the digest of the
template. The transcript, `outcome.md`, `threads.md` and `status` say the review was
prompted, read-only and without a shell or search, so its coverage can be narrower than a
native review's.

With `--base`, a clean checkout, both inventories and complete submodule coverage, a run
with a prompted review can end in `READY TO MERGE`. It cannot support later runs: a
candidate-only follow-up cannot inherit merge readiness from it, and
`--discovery-scope auto` selects the full branch. Prefer the Claude ↔ Codex pair for the
merge decision, as [merge verdict](../references/merge-verdict.md) advises.

The review reports any missing submodule coverage, including a changed submodule that a
nested `ignore` setting hides. A clean agreement with missing coverage yields
`CHECKED SCOPE CLEAR`.

### Native macOS verification

Respond always verifies. Start a candidate-only follow-up with:

```sh
python3 -I -B ~/.agents/skills/consensus/consult.py new --driver codex \
  --mode respond --with antigravity --previous PRIOR_RUN --title "Verify fixes" </dev/null
```

Then use the ordinary `supply`, `assess` and `review` flow. Ordinary review takes an
explicit `--verify`. Any prompted review and both inventories come before verification. On
any other platform `new` refuses these runs; use Claude, Codex or Grok as the counterpart
there.

agy stays read-only: it requests up to three named probes during `assess`, `ask` or
`review`. Consensus runs them, captures their results and resumes the same conversation
with the evidence.

- **Git history** for a pinned revision. It is recorded as `source` and supplies static
  evidence only.
- **unittest**: one named, existing Python case in a `test_*.py` file, with its class and
  module fixtures. Checkout modules are compiled from source; bytecode caches are ignored.
- **`js_test`**: a Jest test, or a Vitest test on Vite 8 or later, through the project's own
  installation. It runs a whole file or one test by its exact full name. Tests that share a
  full name can be checked only as a whole file.

A denial, an unavailable launch, a timeout or a result over 128 KiB earns no execution
credit. Neither does a unittest case in which a permission or missing-module error
surfaces. Probes use at most one fifth of `CONSENSUS_TIMEOUT`. A turn that is interrupted,
or whose captured stream is incomplete or over 1 MiB, retires the session. A changed agy,
Python, Git, Node or runner refuses to continue the run.

Each probe is one process under a fixed Seatbelt profile that denies by default
(`darwin-seatbelt-v1`; `agy --sandbox` is not used, because it does not block reads of
review records outside the checkout):

- It can read the checkout, its Git directories, the Python, Git and Node installations
  and private scratch. In a Homebrew or MacPorts prefix that means the package directories,
  never `etc` or `var`, except Homebrew's own `openssl.cnf` for Node. The run archive,
  `~/.ssh`, `~/.config` and `~/.gemini` are denied explicitly. Names and sizes of other
  files stay visible.
- It can write only to scratch, up to 64 MiB a file, and nothing for Git history.
- Network, child processes and other executables are denied.
- Before each probe a launcher confirms inside the sandbox that a protected read, a
  checkout write and a connection are refused. Without that receipt the run aborts, unless
  the probe's time ran out before the launcher answered: then nothing ran.

A test runs in the runner's own process. An early exit earns nothing, but code written to
deceive the runner could still forge its result, so verify only trusted checkouts. A test
that swallows a denial or a blocked library leaves nothing to classify.

`new` and every later turn refuse, before any billed call, a setup that no probe could
use. Common causes and remedies:

- The checkout, its Git directory, Consensus, Python or Git is in a protected location
  such as `~/.config`: move it.
- `git` on `PATH` is a version manager's shim or a wrapper script: put the real one first.
- Python was built from source, for example by pyenv, against Homebrew libraries that the
  sandbox blocks. Start a new run with the package manager's Python, for example
  `/opt/homebrew/bin/python3 -I -B .../consult.py new ...`, and use it for the whole run. If
  only a test needs such a library, the probe names it as an unavailable prerequisite.
- `sandbox-exec` is missing, or the shell running `consult.py` is itself sandboxed so that
  profiles cannot nest: `--verify` is unavailable there.

A `js_test` probe reports these as an unresolved prerequisite, without credit:

- Dependencies are missing or installed outside the checkout. Consensus never installs
  anything, so run the package manager in the checkout before `new`.
- `node` on `PATH` is a version manager's shim (asdf, mise, Volta, nodenv) or a wrapper
  script. Put the `bin` directory of the project's Node first on `PATH`; nvm and Homebrew
  already do. Consensus does not compare that version with `.nvmrc` or similar files, and
  cannot recognize every custom launcher.
- It is unclear where the runner starts, or a package script at or above the test starts it
  with options, variables or a launcher that its configuration does not cover. One such
  script, for example `test:e2e`, is enough. Move the options into the runner's
  configuration file. Consensus reads the scripts and never runs them; one that does not
  name the runner (Nx, Makefiles, `react-scripts`) goes unnoticed.
- The test needs the network, a child process or a checkout write, or a Vitest test needs
  its own process, for example for `process.chdir()`: probes always use the `threads` pool.
- Vitest runs on Vite 7 or earlier, or the project uses Yarn Plug'n'Play.

### Read scope and run recovery

The checkout and generated `RUN/context/` are granted automatically. The
context includes git status and diff files plus `files.txt`, a JSON inventory
of tracked and non-ignored untracked checkout files, including initialized
submodules. The inventory skips directory links, links resolving outside the
grants, and files inside untracked nested checkouts. Grants control access
independently of the inventory. A file grant covers one path and a directory
grant covers its descendants. Use this workflow in trusted checkouts.

Grants are validated at `new` and again before each turn:

- Resolved paths must avoid glob or rule syntax (`* ? [ ] { } ( ) \ ,`), which agy would
  read as a pattern. Rename such a path, or set `XDG_STATE_HOME` for the state directory.
- Grants cannot cover the home directory, its ancestors, the resolved Antigravity login or
  the consensus state directory, which holds the run's own `sources/driver-review.md`.
- Never grant credentials, `~/.ssh` or shell history; the driver chooses the grants.
- A repository path that has become a symlink, or is missing, is refused with restart
  guidance.

Native permissions enforce access during a read. As a backstop, the adapter checks the
`read_file` paths agy reports, including output captured before a failure or timeout. A read
outside the grants refuses the answer and retires the run, even if agy denied it, because a
later turn may remember what it read. The audit sees only the reads agy reports, and a
cancelled turn is discarded without inspection. The diagnostic names each path. Give the
counterpart absolute paths: a relative or `~` target counts as outside. If more source
material is needed, start a new run with the necessary `--read PATH` values. Restart also
when the controlled workspace or generated agent has changed.

Answers include any reported soft denials. Inspect the latest native diagnostics in
`RUN/antigravity/stderr.txt`; a verified turn keeps a `[probe-request]` and a
`[final-answer]` section.

### Runtime and isolation

The provider accepts any installed agy build. Each run records the executable's resolved
path, version and digest, and checks them before launch and before accepting a result.

The controlled agent allows only `read_file` and `finish`. Its workspace disables inherited
customizations, MCP and default components, and each turn uses a fresh `--gemini_dir`,
because global MCP can start before agent settings apply. The login is reused in place. The
turn's settings grant access by absolute path and turn off Auto mode, agy's default, and
`allowNonWorkspaceAccess`, even when your own agy settings enable them: either one lets agy
read outside the grants. A private `TMPDIR` limits agy's temporary-directory exemption to
that turn's files. `CONSENSUS_COUNTERPART` makes a nested `consult.py` refuse to change the
same state root.

A resume that silently started a different conversation is detected and refused. The shared
process-group cleanup and repository integrity check still apply. Use a separately verified
boundary for tasks that require host-file isolation from hostile same-user processes or
malicious binaries.

### Live gates

Run `agy update` on its own. New builds work without any admission step. The gates are
for adapter or runner changes and a build that misbehaves, and are optional for a release. Skipping them
accepts the risk that a change to native permissions, hooks, MCP startup, session resume
or stream reporting first shows up during real work. For sensitive checkouts use another
suitable provider. Re-run them when agy changes how it reports `read_file` steps, because the
read audit relies on their `Path`.

```sh
CONSENSUS_AGY=1 agent-check -- python3 -B -m unittest tests.test_antigravity_gates -v
```

These tests make real model calls with the existing login and save sanitized observations
in the printed artifact directory. They cover reads outside the grants, hook and MCP
isolation, cancellation, session resume, and a full plan, investigate and review exchange.

An exhausted account quota (`AGY_ERROR` with `RESOURCE_EXHAUSTED` and "quota reached")
fails the affected cases as `BLOCKED … rerun after the reset`, never as a pass; a live suite
with blocked cases is not eligible for sign-off. In production the same error reads
`antigravity quota exhausted (resets in …)`: no verdict came back and no round was used, so
retry after the reset. A transient 429 is not classified.

The verified workflows run only on macOS arm64. The candidate follow-up also needs `node`,
for one `js_test` against a stand-in Jest package:

```sh
CONSENSUS_AGY=1 CONSENSUS_AGY_VERIFY=1 agent-check --timeout 5400 -- \
  python3 -B -m unittest \
  tests.test_antigravity_gates.AntigravityGates.test_verified_candidate_followup \
  tests.test_antigravity_gates.AntigravityGates.test_verified_review \
  tests.test_antigravity_gates.AntigravityGates.test_verified_discovery_followup -v
```

[Measured results](../CONTRIBUTING.md#live-gates).
