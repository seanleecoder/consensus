# Consensus on a phone

## Use cs from any directory

The optional `cs` launcher gives you the dashboard and the following shortcuts.
Replace `abcdefgh` with the exact eight-character ID shown by `cs`.

```sh
cs                 # ten recent runs
cs 5               # five recent runs
cs prompts         # print the prompt templates
cs time abcdefgh   # provider timings
cs show abcdefgh   # outcome
cs chat abcdefgh   # transcript
cs chain abcdefgh  # completed review or respond chain
cs next abcdefgh   # prompt for the follow-up review
```

Open outcomes, transcripts, chain details and follow-up prompts on a private
screen (a prompt can contain a branch name). A run
may have no outcome yet. If an ID is ambiguous, use the full path with
`consult.py` as described below. Use `cs --help` for a reminder.

To install once, run this in Bash from the consensus checkout with
`~/.local/bin` on PATH. It refuses to overwrite an existing command.
The launcher points at this checkout and is independent of the skill installer.

```bash
hash -r  # forget where a removed cs was
if ! command -v cs >/dev/null && [[ -f tools/cs.py && ! -L ~/.local/bin/cs ]]; then
  mkdir -p ~/.local/bin &&
    (set -C
     printf '#!%s\nexec %q -I -B %q "$@"\n' "$BASH" "$(command -v python3)" "$PWD/tools/cs.py" > ~/.local/bin/cs) &&
    chmod 700 ~/.local/bin/cs
fi
```

### Remove cs

Check that the file is this launcher, two lines that name `tools/cs.py`:

```bash
cat ~/.local/bin/cs
```

Only if it is, delete it:

```bash
rm ~/.local/bin/cs
```

Do the same before you move the checkout, then install `cs` again from the new place.

## Save the prompts you repeat

Recall a prompt from input history or save its reusable part as a keyboard
shortcut. The short names below are optional suggestions. Expand them into
ordinary text **before** sending. Replace every bracketed field, check the
counterpart and scope, and keep private task details out of saved snippets.

| Shortcut | Text to send |
| --- | --- |
| `cpa` | Consensus plan with agy for [task and constraints]. |
| `cia` | Consensus investigate with agy why [problem]. Compare [alternatives]. |
| `cpc` | Consensus plan with Claude for [task and constraints]. |
| `cpx` | Consensus plan with Codex for [task and constraints]. |
| `crx` | Consensus review with Codex against [base ref]. Goal is [goal]. |
| `crc` | Consensus review with Claude of the working tree. Goal is [goal]. |
| `crg` | Consensus review with Grok against [base ref]. Goal is [goal]. |
| `cfu` | Consensus respond with Claude to [parent run ID]. Discover regressions across the full branch against [confirmed base ref]. |
| `ccf` | Consensus respond with Codex to [parent run ID]. Check only the existing candidates after [changes]. |
| `cpf` | Consensus plan with agy to fix the blockers from [run ID]. |
| `cim` | Implement the agreed plan from [run ID] and run the documented checks. Do not commit or push. |
| `cip` | Implement the agreed plan from [run ID], run the documented checks, then commit, push and update the PR. Stop and ask before pushing if a check fails or the plan had to change. Do not merge. |

Start in the checkout being judged. Choose a **different** counterpart from
the agent you are using. The first three review examples request plain review.
For execution evidence explicitly request `review --verify`. Respond always
verifies. Keep any requested verification when changing agents. Every exchange
ends in a report. Decide separately whether to implement or publish anything.

`cpf` covers only blockers. To fix a non-blocker too, name its ID after the run
ID. Each fix adds at most one regression test for its own finding. `cim` and
`cip` are not consensus runs. Send `cip` only when you want the change pushed.

## Hand the follow-up to another agent

After the fixes are committed, `cs next` prints one line to paste into the agent
that drives the follow-up. It names the driver, counterpart, parent run, scope
and base, following the [chain budget](../references/merge-verdict.md#chain-budget).
A base that moves with your work, such as the reviewed branch on the remote or
`FETCH_HEAD`, is printed as its recorded commit. If the run has no base, it uses
that of an earlier run in the chain on the same branch and says so.

To use another counterpart, edit the line. `cs next` starts nothing. It refuses
when the recorded verdict needs no follow-up or leaves the next step to you. It
does not look at the checkout: `cs chain` shows whether a verdict is still current.

It reads only the chosen run and its ancestors. It does not notice a newer
follow-up of that run, so pick the latest one. It also cannot tell whether the
fixes exist or are committed.

## Pick a Termux pairing

| Current agent | Plan, investigate, plain review | Verified review or respond |
| --- | --- | --- |
| Claude | Codex, agy, Grok, Cursor | Codex, Grok, Cursor |
| Codex | Claude, agy, Grok, Cursor | Claude, Grok, Cursor |
| agy | Claude, Codex, Grok | Claude, Codex, Grok |
| Grok | Claude, Codex, agy | Claude, Codex |
| Cursor | Claude, Codex, agy, Grok | Claude, Codex, Grok |

For [agy](antigravity.md) as driver, specify `--driver antigravity` and
`--with` when calling the CLI. [Grok](grok.md) and [Cursor](cursor.md) also need an explicit counterpart.
On Termux use only the guarded Grok wrapper on PATH with `GROK_SANDBOX=off`.
Never launch the raw binary or pass `--sandbox`. Grok retains conversations.
Keep sensitive work out of it and do not attach send-capable MCP servers.

## Check progress

From the consensus checkout, run the dashboard once for the ten newest entries
across repositories. Use `--limit N` for 1 to 50. It reads local state without
calling agents, taking locks or checking Git.

```sh
python3 -I -B tools/dashboard.py
```

A star marks recorded open, in-progress or stalled states. An interrupted
run can still say in-progress. Stalled means the discussion stopped progressing.
Neither tells you whether a process is running. Time sums observed provider
calls including tools. Partial means only some durations are known. A question
mark means missing data. The scan reports its window and exits 1 for missing
or incomplete state, including unsupported formats and ambiguous IDs.
Older runs can fall outside the window. An agreed run can still contain blockers.

## Inspect one run privately

The dashboard omits titles, paths and failure text. **Use a private screen**
for the commands below. The list includes those details and can help you
identify a run or disambiguate a suffix. Set RUN to an exact unique eight-character
suffix or an absolute path. Never select a parent by recency alone.

```sh
RUN=abcdefgh  # replace with the chosen ID
python3 -I -B consult.py list --limit 10
python3 -I -B consult.py status "$RUN" --timing
# Completed review or respond only
python3 -I -B consult.py status "$RUN" --chain
```

Before switching drivers, check the selected parent, repository, current
checkout, comparison base and chain budget. Use the existing chain report
for applicability and follow-up guidance. Normally there are at most three
runs and two discovery passes. A second discovery covers the full branch.
The third run checks candidates only. Stop at the limit or an unresolved
verdict. See [follow-up](../references/follow-up.md) and
[merge verdict](../references/merge-verdict.md).
