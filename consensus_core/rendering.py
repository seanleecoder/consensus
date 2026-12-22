"""Rendering boundary for the consensus CLI."""
import json
import textwrap

from .config import (
    AGY_PRIOR_VERIFIED_BUILDS, AGY_VERIFIED_SHA256, AGY_VERIFIED_VERSION, GROK_AUTO_ROUTER, PROMPTED_PROVIDERS,
    RELATION_KEYS, SIDES, static_respond,
)
from .protocol import decisions


def unverified_note(state):
    """A run's warning when its agy is not the executable the live gates last passed on:
    the version alone would also vouch for a different build that prints it."""
    runtime = state.get('antigravity_runtime')
    version, digest = (runtime.get('version'), runtime.get('sha256')) if isinstance(runtime, dict) else (None, None)
    if 'antigravity_read_only_qualification' in state:
        provenance = state['antigravity_read_only_qualification']
        qualified = isinstance(provenance, dict) and provenance.get('source') in ('built-in', 'local')
    else:
        qualified = ((version, digest) == (AGY_VERIFIED_VERSION, AGY_VERIFIED_SHA256)
                     or (version, digest) in AGY_PRIOR_VERIFIED_BUILDS)
    if not isinstance(version, str) or not isinstance(digest, str):
        return ''  # None or malformed: status also reads broken records.
    build, notes = f'agy {version} (sha256 {digest[:12]})', []
    if not qualified:
        notes.append(f'{build} has not passed the Antigravity live '
                     f'gates (last passed on {AGY_VERIFIED_VERSION}, sha256 {AGY_VERIFIED_SHA256[:12]}); '
                     'its read-only isolation is unverified.')
    verified = state.get('antigravity_verify_qualification')
    if isinstance(verified, dict) and verified.get('source') == 'unqualified':
        notes.append(f'{build} has not passed the live gate for this verified workflow. Its checks still run in '
                     "Consensus's own sandbox, which is confirmed before each one.")
    return ' '.join(notes)


def side_record(state, side):
    """state['sides'][side], or {} when absent or malformed (status also reads broken records)."""
    sides = state.get('sides')
    record = sides.get(side) if isinstance(sides, dict) else None
    return record if isinstance(record, dict) else {}


def side_harness(state, side):
    """The harness on side: the counterpart ('with') or the driver."""
    return state.get('with') if side == 'counterpart' else state.get('driver')


def prompted_review(state, side='counterpart'):
    """Whether side's discovery review was the consensus-owned prompted review rather than a
    native review command. Antigravity and Grok have none, on either side; a record without
    review_kind is native unless its harness is one of those."""
    recorded = side_record(state, side).get('review_kind')
    if recorded is not None:
        return recorded == 'prompted'
    return (side_harness(state, side) in PROMPTED_PROVIDERS
            and (state.get('mode') == 'review' or (state.get('mode') == 'respond' and state.get('discover'))))


def static_respond_note(state):
    if not static_respond(state):
        return ''
    return ('Static-only Antigravity follow-up. The counterpart can read source evidence and cannot run commands. '
            'A clean agreement yields CHECKED SCOPE CLEAR. Full-branch discovery uses a chain discovery slot.')


def review_provenance(state):
    """The report lines naming each side's prompted review, or ''."""
    lines = []
    for side in SIDES:
        record = side_record(state, side)
        if not prompted_review(state, side) or record.get('phase') not in ('raw-complete', 'inventory-complete'):
            continue
        digest = str(record.get('review_prompt_sha') or 'unrecorded')
        harness = side_harness(state, side)
        tools = ('with read_file and grep, without a shell' if harness == 'grok' else
                 'with read_file alone, without a shell, search or directory listing')
        lines.append(f'The {side} ({harness}) has no native review command: its review was the consensus '
                     f'review prompt (sha256 {digest[:12]}), run blind and read-only {tools}. '
                     'Its coverage can be narrower than a native review.')
    return ' '.join(lines)


def review_coverage_note(state, limits=None, side=None):
    """Coverage limits recorded by the prompted reviews, or prepared for side's first turn."""
    notes = []
    for side_ in (side,) if limits is not None else SIDES:
        found = limits if limits is not None else side_record(state, side_).get('coverage_limits')
        if not isinstance(found, list) or not found or not all(isinstance(limit, str) for limit in found):
            continue
        harness = side_harness(state, side_ or 'counterpart')
        label = 'Antigravity review' if harness == 'antigravity' else f'The {side_ or "counterpart"} ({harness}) review'
        notes.append(f'{label} has incomplete submodule coverage. ' + '. '.join(found) + '.')
    return ' '.join(notes)


def grok_model_note(state):
    """The warning for Grok turns that ran on an auto router, which picks the model per request
    (possibly not a Grok model), or on an unrecorded model without an explicit non-auto choice."""
    models = state.get('grok_models')
    if not isinstance(models, list):
        return ''
    flagged = []
    for record in models:
        if not isinstance(record, dict):
            continue
        model, explicit = record.get('model'), record.get('explicit')
        unknown = model == 'unknown' and not (isinstance(explicit, str) and explicit
                                               and not GROK_AUTO_ROUTER.fullmatch(explicit))
        if record.get('auto_router') is True or unknown:
            flagged.append(str(model))
    if not flagged:
        return ''
    return (f'Grok ran on an auto-routing model ({", ".join(dict.fromkeys(flagged))}): the router picks the model per '
            'request, which may not be a Grok model, and only the router name is recorded. Set '
            'CONSENSUS_GROK_MODEL to a specific model for reproducible runs.')


def run_notes(state):
    """The non-empty provenance, coverage and verification notes every report surface shows."""
    runner = state.get('antigravity_runner')
    # Archived runs keep the wording of the backend they ran with.
    darwin_runner = isinstance(runner, dict) and str(runner.get('backend', '')).startswith('darwin-')
    if darwin_runner:
        runner_note = (f'Verified Antigravity checks use the native macOS {runner["backend"]} runner for fixed Git '
                       'history and single-process unittest, Jest or Vitest probes.')
    elif runner:
        kind = ('Landlock/seccomp' if isinstance(runner, dict) and runner.get('backend') == 'termux-landlock-seccomp'
                else 'seccomp-broker')
        runner_note = (f'Verified Antigravity checks use the native Termux {kind} runner for fixed Git history '
                       'and single-process unittest probes.')
    else:
        runner_note = ''
    notes = [review_provenance(state), review_coverage_note(state), static_respond_note(state), runner_note,
             grok_model_note(state)]
    verify_label = 'macOS' if darwin_runner else 'Termux'
    for label, key in (('read-only', 'antigravity_read_only_qualification'),
                       (verify_label, 'antigravity_verify_qualification')):
        qualification = state.get(key)
        if isinstance(qualification, dict) and qualification.get('source') == 'local':
            evidence = qualification.get('evidence')
            if isinstance(evidence, str) and evidence:
                notes.append(f'Antigravity local {label} qualification evidence: {evidence}')
    return [note for note in (*notes, unverified_note(state)) if note]


def driver_note(note):
    return f'\nThe driver adds:\n\n{note}\n' if note else ''


def denied_note(denied):
    return f'\n\n(denied tool calls: {"; ".join(denied)})' if denied else ''


def render(verdict):
    lines = [f'verdict: {verdict["verdict"]} (revision {verdict["revision"]})']
    for i in verdict['items']:
        lines.append(f'- [{i["position"]}] {i["id"]}: {i["comment"]}')
        if i['evidence']:
            lines.append(f'    evidence: {i["evidence"]}')
    return '\n'.join(lines)


def outcome(run, state, plan, verdict, headline):
    open_items = [i for i in verdict['items'] if i['position'] != 'agree']
    parts = [f'# {headline}\n', f'{state["title"]} — {state["mode"]}, counterpart {state["with"]}, '
             f'{state["rounds"]} round(s), plan sha256 {state["plan_sha"][:12]}, '
             f'HEAD {(state["head"] or "none")[:12]}\n']
    for warning in (unverified_note(state), grok_model_note(state)):
        if warning:
            parts.append(f'**Warning:** {warning}\n')
    if open_items:
        parts.append('## Still disputed\n\n' + '\n'.join(
            f'- **{i["id"]}** ({i["position"]}): {i["comment"]}\n  evidence: {i["evidence"]}'
            for i in open_items) + '\n')
    parts += [f'## Plan, revision {state["revision"]}\n\n{plan.strip()}\n',
              f'## Last verdict\n\n{render(verdict)}\n', f'Transcript: {run / "transcript.md"}\n']
    (run / 'outcome.md').write_text('\n'.join(parts))


def listed(added):
    return '\n'.join(f'- {c["id"]}: {where(c)}{c["claim"]}' for c in added)


def where(c):
    """A location as `path:line `, `path `, or nothing."""
    return f'`{c["path"]}{":" + c["line"] if c["line"] else ""}` ' if c['path'] else ''


def earlier_note(state):
    found = state.get('earlier_runs') or []
    if not found:
        return ''
    parent = state.get('earlier_parent')
    prefix = f'{len(found)} completed consensus run(s) overlap this review. A fresh run restarts the follow-up budget.'
    if parent:
        return (f'{prefix} Continue the chain with `respond --previous {parent}` '
                'unless the user asked for a fresh review.')
    return f'{prefix} Check the prior review history to identify the intended branch and chain tip.'


def cell(text):
    return ' '.join(str(text).split()).replace('|', '\\|') or '—'


def render_proposal(proposal, registry):
    """plan.md in review mode: proposal.json for reading, with each candidate's claim."""
    by_id = {c['id']: c for c in registry}
    parts = ['# Proposal\n', 'Rendered from proposal.json, which is what is sent and judged; edit that, '
             'not this.\n']
    for item in decisions(proposal):
        c = by_id[item['id']]
        lines = [f'{item["id"]}. **{item["disposition"]}** {where(c)}{c["claim"]} ({c["origin"]})']
        if item['thread']:
            t = item['thread']
            lines.append(f'   Thread [{t["tag"]}] {where(t) or "general comment "}— {t["title"]}')
            lines += [f'   > {line}' if line else '   >' for line in t['body'].strip().splitlines()]
        lines += [f'   Reason: {item["reason"].strip()}', f'   Evidence: {item["evidence"].strip()}']
        if 'closure' in item:
            lines.append('   Resolution: ' + json.dumps({k: item[k] for k in RELATION_KEYS}))
        parts.append('\n'.join(lines) + '\n')
    if not proposal['items']:
        parts.append('No active candidates registered; see the report for discovery and input coverage.\n')
    return '\n'.join(parts)


def compact_decisions(run, artifact, items, added, history, initial=None):
    """Show every decision and limitation. Keep long evidence in the saved turn."""
    lines = []
    original = {item['id']: item for item in initial['items']} if initial else {}
    fields = (*RELATION_KEYS, 'check', 'limitation', 'unresolved_prerequisite')
    for id_, row in items.items():
        if 'status' in row:
            decision = (f'{row["status"]}, changed round {row["changed"]}, '
                        f'driver={row["driver"]}, counterpart={row["counterpart"]}, wording={row["wording"]}')
        else:
            decision = row['disposition']
        details = [f'{key}={row[key]}' for key in fields if row.get(key)]
        if id_ in original:
            before = original[id_]
            current = row['driver'] if 'driver' in row else row['disposition']
            prefix = 'driver_' if 'driver' in row else ''
            if current != before['disposition']:
                details.append(f'initial={before["disposition"]}')
            for key in RELATION_KEYS:
                if before.get(key) != row.get(prefix + key):
                    details.append(f'initial_{key}={before.get(key) or "none"}')
        for key in RELATION_KEYS:
            if row.get('driver_' + key) != row.get(key) and 'driver_' + key in row:
                details.append(f'driver_{key}={row["driver_" + key] or "none"}')
        lines.append(f'ID {id_}: ' + ', '.join([decision, *details]))
    if not items:
        lines.append('No existing IDs to decide.')
    if added:
        lines.append('Added IDs: ' + ', '.join(c['id'] for c in added))
        lines.append(f'Registry: {run / "candidates.json"}')
    for turn in history:
        commands = turn['commands']
        problems = [f'{c["status"]} exit={c["exit_code"]}' for c in commands
                    if c['status'] != 'completed' or c['exit_code'] != 0]
        lines.append(f'Commands ({len(commands)}): {turn["artifact"]}')
        if problems:
            lines.append('Check command results: ' + ', '.join(problems))
        if turn['limitations']:
            lines.append('Capture incomplete: ' + '; '.join(turn['limitations']))
    lines.extend([f'Full evidence: {artifact}', f'Transcript: {run / "transcript.md"}'])
    return '\n'.join(lines)


def round_table(rows, added):
    lines = ['| ID | Driver | Driver\'s reason | Counterpart | Counterpart\'s reason | Evidence | Status |',
             '| --- | --- | --- | --- | --- | --- | --- |']
    for id_, row in rows.items():
        theirs = row['counterpart'] + (' (wording: object)' if wording_objected(row) else '')
        lines.append(f'| {id_} | {row["driver"]} | {cell(row["driver_reason"])} | {theirs} | {cell(row["reason"])} '
                     f'| {cell(row["evidence"])} | {row["status"]} |')
    if not rows:
        lines.append('| — | | | | | | no candidates |')
    for id_, row in rows.items():
        if 'closure' in row:
            lines.append(f'\nID {id_}: driver resolution '
                         + json.dumps({k: row['driver_' + k] for k in RELATION_KEYS})
                         + '; counterpart resolution ' + json.dumps({k: row[k] for k in RELATION_KEYS}))
        if 'check' in row:
            lines.append(f'\nID {id_}: check={row["check"]}. {row["limitation"]}')
            if row.get('unresolved_prerequisite'):
                lines.append(f'  Unresolved prerequisite: {row["unresolved_prerequisite"]}')
    if added:
        lines.append('\nAdded by the counterpart: ' + '; '.join(f'{c["id"]} {where(c)}{c["claim"]}' for c in added))
    objections = [(id_, row) for id_, row in rows.items() if wording_objected(row)]
    if objections:  # Verbatim, outside the table: a cell would flatten a thread body's line breaks.
        lines.append("\nWording objections, with the text the counterpart would post instead:")
        lines += [f'\n{id_}:\n{suggested(row)}' for id_, row in objections]
    return '\n'.join(lines)


def suggested(row, indent='    '):
    return textwrap.indent(row['suggestion'].strip() or '(no text given)', indent)


def wording_objected(row):
    return row['driver'] == row['counterpart'] == 'retain' and row['wording'] == 'object'
