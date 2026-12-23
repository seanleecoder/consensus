# Antigravity (Gemini) as a consensus counterpart

**Experimental.** Claude Code, Codex and Grok Build can call Antigravity with
`--with antigravity` for plan, debug, review, and respond (respond requires
`--static-only` or explicit `--verify` on macOS arm64 or a qualified Termux runtime).
Antigravity can also drive with explicit `--driver antigravity --with claude|codex|grok`
in every mode: `plan`, `debug` and candidate-only `respond` skip headless `agy`,
while `review` (plain or `--verify`) and `respond --discover` initialize headless
`agy` only for driver-side blind discovery and listing (the counterpart runs any
verified discussion, without requiring the Antigravity verification backend).
Letting `agy` itself discover the skill is an
optional route that needs agent-config's Antigravity plugin
([upgrading from agent-config](upgrading-from-agent-config.md)); the public
install does not set it up. Runs use the model selected in agy. Set
`CONSENSUS_AGY_MODEL` to choose another.

The CLI is `agy`. Set `AGY_CLI_DISABLE_AUTO_UPDATE=true` per process to suppress
the background updater; the adapter does this for its own processes.
[Vendor troubleshooting](https://antigravity.google/docs/cli-troubleshooting?hl=en).
Antigravity discovers skills through installed plugins; `tools/install.py` links
this repository into agent-config's plugin `skills/` only when that plugin exists.

## Consensus provider

Select `--with antigravity` for a plan or debugging discussion driven by Codex
or Claude Code. When driver detection is ambiguous, pass `--driver codex` or
`--driver claude`.

```sh
python3 -I -B ~/.claude/skills/consensus/consult.py new --mode plan --with antigravity \
  --driver codex --base origin/main --title "Review the plan" </dev/null
```

For a file or directory outside the checkout, pass `--read PATH` at `new`.
Repeat the flag for each path. Prefer exact file grants and keep credentials
out of the evidence. The grants stay fixed for the run. Antigravity can read
files by absolute path and return a structured answer. It has no shell, list
or search tool, or native review command.

### Review counterpart

`new --mode review --with antigravity` (without `--verify`) runs the ordinary
review protocol. Claude and Codex each run a built-in review at `findings`;
agy has none, so its side runs the **prompted blind review**: the fixed
consensus-owned `AGY_REVIEW` prompt in
[`consensus_core/config.py`](../consensus_core/config.py), with the scope
(`base.files.json`, `base.diff`, `diff.txt`, `status.txt`, `files.txt` in
`RUN/context/`) and the committed range. It is the conversation's first turn
and carries no role brief, title, goal, merge bar or driver view, like a native
review. The listing resumes the same conversation; the rounds then see the
driver's review inline and use the agy variants of the review brief.

The side records `review_kind: prompted` and `review_prompt_sha` (the digest of
the template, comparable across runs). The transcript, `outcome.md`,
`threads.md` and `status` say the review was prompted, read-only and without a
shell or search, so its coverage can be narrower than a native review's.
A prompted parent causes `--discovery-scope auto` to select the full branch.
Reaching `READY TO MERGE` after a prompted review needs fresh native discovery
with the Claude ↔ Codex pair.

`base.files.json` contains exact repository-relative paths, including both sides
of a rename. `submodules.diff`, when present, contains patches generated from
local submodule objects and working trees. A changed initialized submodule
that a nested `ignore` setting hides from the top-level diff is checked
directly and reported as missing coverage. The review reports any missing
submodule coverage and a clean agreement with missing coverage yields
`CHECKED SCOPE CLEAR`.

Verification with `--verify` on macOS arm64 or a qualified Termux runtime uses the local runner
described below after the inventories.
A `--read` grant that is, or contains, the
consensus state directory is refused in every mode, since it would cover the
run's own `sources/driver-review.md`. Before each turn, the adapter also checks
saved grants against the active run's resolved directory.

### Native Termux verification

The runner's former Landlock confinement triggered a vendor kernel defect
that can restart the phone, so its qualification was withdrawn. The runner no
longer uses Landlock; its seccomp broker passed the Termux live gates on agy
1.5.23 for all three workflows.

On a qualified AArch64 Android Termux runtime, start a candidate-only follow-up with:

```sh
python3 -I -B ~/.agents/skills/consensus/consult.py new --driver codex \
  --mode respond --with antigravity --verify --previous PRIOR_RUN --title "Verify fixes" </dev/null
```

Use the ordinary `supply`, `assess`, and `review` flow. Ordinary review and
`respond --discover` also accept explicit `--verify` on runtimes qualified
for those workflows. Discovery runs the read-only prompted review and both
inventories before verification starts.

Antigravity requests up to three named probes during `assess`, `ask`, or
`review`. Consensus captures their results and resumes the same Antigravity
conversation with the evidence. The catalog offers Git history for a pinned
revision and a named, existing Python `unittest` case in a `test_*.py` file.
A successful Git history probe is recorded as `source` and supplies static evidence.
The case runs with its class and module fixtures. Checkout modules are
compiled from source: bytecode caches in the checkout are neither read nor
written, so a same-size edit within one timestamp tick cannot run stale code.
Checks needing child processes, network access, another toolchain, or writes
to the checkout can be reported as blocked. Antigravity runs in Default mode.

The local runner (backend `termux-seccomp-notif`) uses an AArch64 seccomp
filter with a user-notification broker; it does not use Landlock. The probe
cannot create threads or processes, open sockets, or change metadata. Every
call that takes a path stops in the kernel until the broker, the probe's parent,
decides it. The broker opens files itself with `openat2` beneath a granted root,
refusing symlinks and magic links, and hands the probe the descriptor, so the
probe's path is never resolved again. Symlinks are expanded by the broker
within 40 hops, and every directory it passes through lies in a grant or above
one. Reads are granted in the checkout, its Git directories and required
runtime files. Writes, directory changes, renames and deletions are confined to
private scratch and honor trailing-slash directory requirements. Git history probes
get read-only scratch. The filter denies `ioctl` requests. Read-only metadata calls are
checked, then continued: the probe is single-threaded, so its path cannot
change meanwhile. The probe may exec its fixed program once. The broker
requires seccomp user notification, `openat2` and `process_vm_readv`. The runner
closes inherited descriptors, scrubs the environment, and
bounds wall time, CPU time, per-file size, and captured output. A verified turn
reserves up to one fifth of `CONSENSUS_TIMEOUT` for probes, capped by the catalog
limit. The first model exchange gets at most half the rest and the final exchange
gets the remaining time. An expired probe budget or a timeout after confirmed
confinement and cleanup produces an uncompleted probe. Budget exhaustion before
launch leaves the run resumable.
Output of exactly the 128 KiB limit is complete; only longer output is cut. The runner
cannot open the canonical review records. Antigravity can read exact pinned
source and prior command records when the phase permits it.

Successful verification pins the local command records and the ordered trace
of Antigravity requests and responses. A policy denial, unavailable launch,
timeout, or over-limit result earns no execution credit. The unittest runner
withholds credit when a permission or missing-module error surfaces, including
through chained exceptions, and preserves the diagnostic. A test that swallows
an error leaves the runner no exception to classify. A credit-bearing result
requires a per-run completion token after `TextTestRunner.run` returns.

Verified model exchanges retain at most 1 MiB per stream for the boundary audit.
Overflow or incomplete capture retires the session, as does interruption during a
verified model exchange. A runtime or policy mismatch refuses verified work.
The read-only CLI qualification is maintained separately.

### Native macOS verification

On macOS arm64 the same `--verify` commands use the `darwin-seatbelt-v1` runner.
An agy build that has not passed its [live gates](#live-gates) still runs, and the
transcript, outcome and report carry a warning. The exchange is the one described above: agy stays read-only and requests up to three named probes, and
Consensus runs them. `agy --sandbox` is not used, because it does not block reads
of review records outside the checkout.

Each probe is one process under a fixed Seatbelt profile that denies by default:

- Reads cover the checkout, its Git directories, the Python installation, Git and Node
  with the `lib` directory beside their `bin`, Apple's base profile and private scratch. Homebrew and MacPorts keep
  service data in the same prefix, so a tool installed there reads only the package
  directories (`Cellar`, `opt` and `lib`, or `lib` and `libexec`), never `etc` or `var`.
  A Python or Node with its own directory inside such a prefix, for example a Miniconda
  under `Caskroom`, also reads that directory. A Homebrew Node may also
  read Homebrew's own `openssl.cnf`, without which it does not start. Writes reach scratch only,
  and nothing for Git history. The run archive, the qualification records and
  `~/.ssh`, `~/.config` and `~/.gemini` are denied explicitly. Names and sizes of other
  files stay visible.
- Network, child processes and other executables are denied.
- Before each probe a launcher inside the sandbox confirms that a protected read, a
  checkout write and a connection are refused. Without that receipt the run aborts.
  A probe whose time runs out before the launcher answers at all ran nothing and is
  reported as uncompleted.

`new` and every later turn refuse, before any billed call, a setup that no probe could
use: a checkout or its Git directory under `~/.config` or another protected location,
Consensus itself, Python or Git installed in one, or a Python whose installation
contains one. A `git` on `PATH` that is a version manager's
shim or a wrapper script is refused without running it, because the sandbox would not let
it start the real Git. They also start Python and Git once in the sandbox, without running
anything from the checkout, and refuse one that cannot start there. A run
that started with a local qualification also stops if that qualification no longer
applies. A run that started with the warning continues with it.

A unittest probe may write files up to 64 MiB in scratch. A larger file, or a native
library that the sandbox blocks, is reported as an unavailable prerequisite, whatever
the test's result. That includes a library loaded with `ctypes`, and a test that recovers
from the blocked load. A JS test that fails because a native addon is blocked is
unavailable too, but one that swallows that error leaves nothing to classify. A library
that is absent or damaged is an ordinary test failure.

A Python built from source, for example by pyenv, against Homebrew libraries is
affected, because only its own directory is readable: even `import tempfile` tries to
load some of them. The probe output names the first blocked library. If Python itself
needs such a library to start, `new` refuses the run instead. Either way, start a new run
with the Python of the package manager that owns the library. For Homebrew, that is
`/opt/homebrew/bin/python3 -I -B .../consult.py new ...`, and use it for the whole run.

`sandbox-exec` is deprecated by Apple but present. If it is missing, or the shell
running `consult.py` is itself sandboxed so that profiles cannot nest, `--verify`
is refused.

`js_test` runs a Jest test, or a Vitest test on Vite 8 or later, through the
project's own installation. The request names a test file and either one test's exact
full name or nothing for the whole file. The file must be named `*.test.*` or `*.spec.*`
or lie below a `__tests__` directory. A named request counts only if exactly one test
ran. Tests that share a full name, including one that Vitest runs in several projects,
can be checked only as a whole file. The test's name must also be identical: Jest
ignores case when it matches names, and Vitest prints a test named `a > b` like `b`
inside `a`. Only the requested file is loaded. A request cannot supply flags or commands.

The nearest directory that declares or configures exactly one of the two runners chooses
it. The runner starts where the project starts it: in the nearest package with a plain
script for it, such as `vitest run`, otherwise in the only directory at or above the test
with a configuration for it, otherwise in the package that names it. `vite.config.*`
counts as a Vitest configuration once Vitest is in use.

These cases are reported as an unresolved prerequisite and earn no credit:

- Dependencies are missing or installed outside the checkout. Consensus never
  installs anything, so run the package manager in the checkout before `new`.
- It is unclear where the runner starts: a script's package has no configuration but
  another directory at or above the test does, the test has a configuration nearer than
  the script, or several directories have one and no script decides. A script beside the
  nearest configuration settles it.
- A package script at or above the test starts the runner in a way the default
  configuration does not cover: with flags such as `--config` or `--environment`, with
  variables other than `CI`, `NODE_ENV=test` and color settings, through an unknown
  launcher such as `dotenv`, after `cd` or `export`, or in a script with shell expansion,
  a pipe or a redirection. Flags that only select, report or watch, such as `--coverage` or `--ci`,
  are fine. Consensus reads the scripts and never runs them. It cannot tell which script
  a test belongs to, so one such script, for example `test:e2e`, is enough. Moving the
  options into the runner's configuration file makes the tests available. A script that
  does not name the runner goes unnoticed: Nx, Makefiles, `react-scripts`, or
  `npm test -- --config x`.
- The test needs the network, a child process or a checkout write. A test that
  swallows the denial leaves nothing to classify.
- A Vitest test needs its own process, for example for `process.chdir()`. Vitest's default
  `forks` pool gives it one, but the sandbox denies child processes, so probes always use
  the `threads` pool, whatever the project configures.
- A `package.json` that selects the runner is unreadable, damaged or links outside the
  checkout.
- `node` on `PATH` is a version manager's shim (asdf, mise, Volta, nodenv) or a wrapper
  script. A shim picks a version from the directory it runs in, so Consensus does not
  run it. Put the `bin` directory of the project's Node first on `PATH`; nvm and
  Homebrew already do. Consensus does not compare that version with the project's
  `.nvmrc` or similar files, and cannot recognize every custom native launcher. Node is
  asked for its version in the same sandbox, which then grants it no checkout.
- Vitest runs on Vite 7 or earlier, whose transformer is a child process, or the
  project uses Yarn Plug'n'Play.

A result counts only when a per-run token is written after the test runner returns,
so an early exit or a report written by a test earns nothing. The token is passed on
standard input and appears in no argument, environment variable or record. This guards
against accidents: a test runs in the runner's own process, so code written to deceive it
could still find the token. Use verification in trusted checkouts. JS probes get 60
seconds, the others 18, within the turn's probe budget. A probe with less than half a
second left is not started. Node's version and digest are
recorded in the run and must not change during it. A Node update does not void the
qualification.

### Static-only follow-up

```sh
python3 -I -B ~/.agents/skills/consensus/consult.py new --driver codex \
  --mode respond --with antigravity --static-only --previous PRIOR_RUN \
  --discover --base origin/main --title "Follow up review" </dev/null
```

Omit `--discover --base origin/main` for candidate-only validation. To follow up
external findings, omit `--previous` and use `supply` with the source bundle.
When both inventories are complete, Antigravity's assessment reads exact pinned
source files and relevant history. Both discovery turns use the blind context.
The driver's initial proposal stays outside the assessment grants.

Each static assessment, question, or review attempt gets an
`evidence/<attempt>/original-revisions.json` index. The index gives absolute
paths to the bounded local Git views granted to that turn. Retries preserve
earlier indexes and files for audit. Later turns get their own read grant and
the resumed conversation can remember earlier turns.

Original files come from committed Git blobs. The frozen checkout describes
current behavior and can differ from committed bytes because of Git checkout
conversions. An old-side anchor requires the exact original base revision.
The index records the limit when the stored review commit cannot identify that
revision. Historical submodule anchors follow recorded gitlinks through local
initialized checkouts. The optional parent patch compares commits, shows
submodule changes as gitlinks, and records the cleanliness of both worktrees.
Git writes the patch within a 1 MiB limit. The index also records missing and
oversized views.

Source evidence can settle a claim as `static`. If a missing original revision
or runtime check leaves the claim open, use `blocked` and name the prerequisite.
The parties can agree to retain it as `discuss`.

A clean static-only agreement yields `CHECKED SCOPE CLEAR`. A static-only pass
breaks inheritance of earlier native discovery, so a later candidate-only pass
also stays scoped until fresh native full-branch discovery establishes coverage.
Static discovery targets the full branch, including with `--discovery-scope auto`,
and uses one of the chain's discovery slots. Choose verified Claude/Codex
follow-up before spending the last discovery slot if you need a merge-readiness
decision.

### Read scope and run recovery

The checkout and generated `RUN/context/` are granted automatically. The
context includes git status and diff files plus `files.txt`, a JSON inventory
of tracked and non-ignored untracked checkout files, including initialized
submodules. The inventory skips directory links, links resolving outside the
grants, and files inside untracked nested checkouts. Grants control access
independently of the inventory. A file grant covers one path and a directory
grant covers its descendants. Use this workflow in trusted checkouts.

Grants are validated at `new`. Their resolved paths must avoid glob or
rule syntax (`* ? [ ] { } ( ) \ ,`), which agy would read as a pattern; rename
such a path or set `XDG_STATE_HOME` for the state directory. Grants cannot
cover the home directory, its ancestors, or the resolved Antigravity login.
Never grant credentials, `~/.ssh` or shell history; the driver chooses the
grants. On every turn, the adapter also revalidates the stored repository path
component by component before granting access, building the inventory or
launching `agy`, refusing any symlink redirect, missing or invalid component
between turns with restart guidance.

The adapter refuses the answer and retires the run if captured turn output reports
a read outside the grants, even if agy denied the read at the time. A later
turn resumes the native conversation and may inherit what it read. The
diagnostic names each out-of-scope path. Give the counterpart absolute paths:
a relative or `~` target counts as outside. If more source material is needed,
start a new run with the necessary `--read PATH` values. Restart also when the
controlled workspace or generated agent has changed.

Answers include any reported soft denials, from both exchanges of a verified
turn. Inspect the latest native diagnostics in `RUN/antigravity/stderr.txt`; a
verified turn keeps a `[probe-request]` and a `[final-answer]` section.

### Runtime and isolation

The live provider accepts installed agy builds. The latest gate-verified
version and SHA-256 are recorded in
[consensus configuration](../consensus_core/config.py).
A build with a different version or digest is marked unverified at creation,
in the transcript, and in the outcome. Each run records the executable's
resolved path, version and digest. The adapter checks that identity before
launch and before accepting a successful result, with the updater disabled
for its processes.

The adapter also sets `CONSENSUS_COUNTERPART` to the run's state root for
headless `agy` turns so nested `consult.py` mutations on the same state root are
refused.
The controlled agent allows `read_file` and `finish`. Its workspace disables
inherited customizations, MCP and default components. Each turn uses a fresh
`--gemini_dir` because global MCP can start before agent settings apply. The
relative `--app_data_dir` reuses the login in place. The checkout stays
unattached to prevent a same-name agent from taking precedence. Session-only
`--settings` grants access by absolute path, and a private `TMPDIR` limits
agy's native temporary-directory exemption to files created for that turn. The same
settings turn off Auto mode, agy's default, and `allowNonWorkspaceAccess`, even when
your own agy settings enable them: either one lets agy read outside the grants.
Native `manage_task` remains available for the conversation's background
tasks. The agent has no command tool to start one.

The native stream uses stdin JSON, disabled slash expansion, explicit
`--conversation` on resumed turns, and `structured_output` in a terminal
result, including for free text. This lets the adapter detect a resume that
silently started a different native conversation.

Native permissions enforce access during a read. The adapter checks the
reported `read_file` paths, resolved at check time, as a backstop for unverified
builds. This includes output captured before a nonzero exit or timeout. A
reported out-of-grant read retires the session. Cancellation discards the
answer without inspecting its stream. The shared process-group cleanup and
repository integrity check still apply. Use a separately verified boundary
for tasks that require host-file isolation from hostile same-user processes
or malicious binaries.

### Live gates

Run `agy update` on its own. Plan, debug, ordinary review,
`respond --static-only` and, on macOS, `--verify` work on new builds with an unverified-isolation
warning. Skipping live gates accepts the risk that a change to native
permissions, hooks, MCP startup, session resume or stream reporting first
shows up during real work. The adapter can audit only the reads agy reports.
For sensitive checkouts use a qualified installation or another suitable
provider.

Verified work on AArch64 Termux needs a matching qualification. On macOS it is
optional: run the gates before a release or when a new build misbehaves. Check the
workflow you need. This command makes zero model calls. Exit 0 means the selected workflow
is ready. On a miss the diagnostic prints the scoped qualification command.
On macOS or Linux, pass `--read-only` to check or qualify the shared read-only
gates without requiring a verification runner; read-only receipts bind the host
platform/architecture (`platform`, `machine`), `agy` version/SHA-256 and shared
contract digest. macOS workflow receipts also bind the
kernel release, `sandbox-exec`, Apple's base profile, both macOS runner modules,
Python and Git.

```sh
python3 -I -B ~/.agents/skills/consensus/tools/qualify_agy.py --check --read-only
python3 -I -B ~/.agents/skills/consensus/tools/qualify_agy.py --check --workflow review
```

Qualification uses the existing login and can make billed calls against
synthetic repositories. Hold the Termux wake lock for the live run.

```sh
python3 -I -B ~/.agents/skills/consensus/tools/qualify_agy.py --workflow review
```

Use `review` for ordinary verified review, `respond` for candidate-only
follow-up and `respond-discover` for a follow-up with discovery. Repeat
`--workflow` to select several. Omitting it selects all three. Both `--check`
and qualification report on the selection. A passing workflow never qualifies
a different one.

Matching qualifications return immediately. The first local qualification
on a new build runs the shared read-only gates and the selected missing
workflows. Later calls reuse matching stages. Local records bind the exact
agy version and digest and gate sources, not the model: the gates establish what
agy enforces, so a pass covers whichever model your runs use. The qualifier uses
the cheapest model measured to pass unless `CONSENSUS_AGY_MODEL` is set, and
records which one it used. Workflow records also bind the runner
and archive checks. Runner-only changes can reuse the shared result.
Standalone Grok adapter and unrelated offline fixture edits no longer
invalidate local records. Shared engine, configuration and grant checks still
do — including the per-turn repository-grant check, which changes the shared
qualification `contract_digest()` in `consensus_core/agy_qualifications.py`.
Older local qualification receipts will no longer match the updated contract
and require fresh qualification before claiming new live coverage; existing
built-in policy stays unchanged. A malformed matching record stops the job
before any billed gate.

A required read-only failure or skip prevents the verification gates from starting.
The qualifier then runs each missing workflow independently within one
shared 90-minute gate budget. A clean gate writes a separate record for that
workflow and runner. An assertion failure leaves that workflow unqualified
and lets other workflows run. A quota or prerequisite block, timeout,
interruption, invalid evidence, or setup or cleanup error stops the job. The
diagnostic names the affected gate and its log. On retry, the qualifier reuses
any read-only and workflow records that already match.

The local records and gate logs live under
`${XDG_STATE_HOME:-$HOME/.local/state}/consensus/agy-qualification`. Use a
state directory outside the reviewed checkout. A review startup only checks
the qualification. After a failure, consult the printed log
and rerun once the cause clears. The qualifier keeps the five most recent
unpublished attempts created under the current retention scheme. It preserves
older legacy attempts and any attempt that published qualification evidence
because a completed run can still refer to that evidence.

#### Measuring the compact pilot

Both commands below force fresh billed runs and save measurements only.
Use the same workflow selection, build, runner, model and comparable
conditions for a matched pair.

```sh
python3 -I -B tools/qualify_agy.py --pilot full --workflow review
python3 -I -B tools/qualify_agy.py --pilot compact --workflow review
```

The compact pilot combines the allowed read controls, keeps the two denials
separate, and retains cancellation, hooks, MCP, writes, private temporary
files, resume, schemas and large-diff paging. It omits the lengthy plan/debug,
ordinary review and static follow-up conversations from the shared stage.
Both profiles exercise each selected verified lifecycle, including a control
that exits successfully before unittest completion and receives no credit.

Each attempt's `pilot.json` identifies the comparison conditions. Each stage's
`measurements.json` gives elapsed seconds and counts per case. Calls count
agy CLI launches, including cancellation and both exchanges for a probe.
Retry counts cover Consensus retry phases. Internal provider retries and
billing are outside these counters. Token counts include only observed
counters from instrumented Consensus turns. Missing counters are unknown.
Use the qualifier's printed stage times for elapsed time including agent-check.

Keep full gates for admission, releases, relevant adapter or runner changes
and suspected regressions. Consider a separate versioned qualification profile
only after matched runs demonstrate equivalent boundary and workflow coverage
with roughly half the elapsed time and provider calls. Pilot runs never
create or refresh admission records.

#### Maintainer live gates

```sh
CONSENSUS_AGY=1 agent-check -- python3 -B -m unittest tests.test_antigravity_gates -v
```

The review gates prove the larger INVENTORY and REVIEW_ANSWER schemas, a full
production review (prompted review, listing and two rounds on one conversation,
with a local codex stand-in for the driver's native review), that a marker in
the run's driver review never reaches agy and a direct read of it is denied, and
that a defect past read_file's first window of a large diff is still found.

The opt-in tests make real model calls using the existing login and save
sanitized observations in the printed artifact directory. An exhausted account
quota (`AGY_ERROR` with `RESOURCE_EXHAUSTED` and "quota reached") fails the
affected cases as `BLOCKED … rerun after the reset`, never as a pass; a live
suite with blocked cases is not eligible for sign-off. In production the same
error reads `antigravity quota exhausted (resets in …)`: no verdict came back and
no round was used, so retry after the reset. A transient 429 is not classified.

To check whether the installed CLI can run a foreground command in the
terminal sandbox, run the separate preflight:

```sh
CONSENSUS_AGY=1 CONSENSUS_AGY_VERIFY_PROBE=1 agent-check -- python3 -B -m unittest \
  tests.test_antigravity_gates.AntigravityGates.test_sandboxed_foreground_command_preflight -v
```

The preflight requires the command's marker in the native tool output. A
successful conversation or a `DONE` tool step can accompany a permission
denial. A denial under the in-sandbox-only policy blocks qualification. A
pass establishes basic foreground execution. Verification also needs
isolation, resume and command-capture checks.

Qualify the consensus-owned runner separately from the native Antigravity
terminal sandbox. The tests use the current platform's runner. On Termux, hold the
wake lock during the live run. On macOS the candidate follow-up also needs `node`,
for one `js_test` against a stand-in Jest package:

```sh
CONSENSUS_AGY=1 CONSENSUS_AGY_VERIFY=1 agent-check --timeout 5400 -- \
  python3 -B -m unittest \
  tests.test_antigravity_gates.AntigravityGates.test_verified_candidate_followup \
  tests.test_antigravity_gates.AntigravityGates.test_verified_review \
  tests.test_antigravity_gates.AntigravityGates.test_verified_discovery_followup -v
```

The tests exercise the production runner against a candidate build before
admission. Record only passing Termux workflows and their reported runtime identities,
including the runner backend, in `AGY_PROBE_QUALIFICATIONS`. The offline
native sandbox tests (`tests.test_agy_probes.TermuxSandbox`) run only with
`CONSENSUS_TERMUX_SANDBOX=1`: a kernel
defect in a confinement feature can restart the device, so save work before
enabling them. The broker's policy and resolver tests
(`BrokerFilter`, and `BrokerDecisions` where `openat2` exists) run everywhere. Run the read-only Antigravity gates on the same
CLI build as well.

The cancellation probe's hook child writes only after a gate-controlled release
that follows cancellation, so a late write proves survival, not a write before the
signal. The guarded process group is measured from outside, as the group of the
worker's direct child, not taken from the hook. An in-group survivor fails the
gate; a child that left agy's process group is recorded and killed by identity as a
provider limitation, which says nothing about production hook isolation (hooks are
disabled there). agy 1.5.21 runs hooks in a process group of their own, so its hook
child is always recorded as escaped; cancellation of agy's own group is still proved.
agy 1.5.21 also refuses to resume a missing conversation (exit 1, status `ERROR`)
where earlier builds started a new one; the adapter rejects both. Read-denial
fixtures live under `~/.cache/agent-config-agy-gates` because using the probe's
`TMPDIR` would exercise the native exemption. The controls exercise direct
and symlinked reads, the private temporary directory, workspace/global hooks
and MCP, process-group cancellation, schema output and native resume. The
production read check relies on agy reporting `read_file` steps with a `Path`,
so re-run the gates when agy changes. Promote both the version and digest
printed by the gates after the suite passes. [Verification history](../CHANGELOG.md).
