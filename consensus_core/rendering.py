"""Rendering boundary for the consensus CLI."""
import json
import textwrap

from .config import (
    CURSOR_AUTO_ROUTER, GROK_AUTO_ROUTER, PROMPTED_PROVIDERS, RELATION_KEYS, SIDES,
)
from .protocol import decisions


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


def selection_text(selection):
    """The model selected in Cursor, from a record that may be damaged."""
    selection = selection if isinstance(selection, dict) else {}
    model, parameters, max_mode = (selection.get(key) for key in ('modelId', 'parameters', 'maxMode'))
    if not isinstance(model, str) or not model:
        return 'an unrecorded model'
    values = [f'{item["id"]}={item["value"]}' for item in (parameters if isinstance(parameters, list) else ())
              if isinstance(item, dict) and all(isinstance(item.get(key), str) for key in ('id', 'value'))]
    if isinstance(max_mode, bool):
        values.append(f'max mode={"on" if max_mode else "off"}')
    return f'the selected {model}' + (f' ({", ".join(values)})' if values else '')


def model_parts(state, provider):
    """The warnings by kind: 'router' for Grok or Cursor turns on an auto router, which picks the model per
    request, or on an unrecorded model without an explicit non-auto choice; 'replaced' for Cursor turns that
    did not run the model selected in Cursor."""
    router = CURSOR_AUTO_ROUTER if provider == 'cursor' else GROK_AUTO_ROUTER
    models = state.get(f'{provider}_models')
    if not isinstance(models, list):
        return {}
    flagged, replaced = [], []
    for record in models:
        if not isinstance(record, dict):
            continue
        if provider == 'cursor' and record.get('replaced') is True:
            replaced.append(f'Cursor ran {record.get("model")} instead of {selection_text(record.get("selection"))}, '
                            'which it did not accept.')
        model, explicit = record.get('model'), record.get('explicit')
        unknown = model == 'unknown' and not (isinstance(explicit, str) and explicit
                                               and not router.fullmatch(explicit))
        if record.get('auto_router') is True or unknown:
            flagged.append(str(model))
    parts = {'replaced': ' '.join(dict.fromkeys(replaced))} if replaced else {}
    if flagged:
        other = '' if provider == 'cursor' else ', which may not be a Grok model,'
        parts['router'] = (f'{provider.capitalize()} ran on an auto-routing model ({", ".join(dict.fromkeys(flagged))}): '
                           f'the router picks the model per request{other} and only the router name is recorded.')
    return parts


def join_model_parts(parts, provider):
    """The warnings with what to do about them."""
    if not parts:
        return ''
    variable = f'CONSENSUS_{provider.upper()}_MODEL'
    hint = (f'For the next run, select an available, specific model in Cursor or set {variable}.'
            if provider == 'cursor' else f'Set {variable} to a specific model for reproducible runs.')
    return ' '.join((*parts.values(), hint))


def model_note(state, provider):
    """Every model warning of the run, for the report surfaces."""
    return join_model_parts(model_parts(state, provider), provider)


NAMED_CHANGES = 10


def blind_note(state):
    """Plan and investigate: what changed between the blind question and the latest review."""
    blind = state.get('blind')
    changed = blind.get('changed') if isinstance(blind, dict) else None
    if not isinstance(changed, list) or not changed:
        return ''
    # A file name can hold line breaks, backquotes or bytes that are not UTF-8.
    names = [cell(str(name).encode('utf-8', 'backslashreplace').decode()) for name in changed[:NAMED_CHANGES]]
    more = f' and {len(changed) - NAMED_CHANGES} more' if len(changed) > NAMED_CHANGES else ''
    return (f'The repository changed after the blind question (HEAD {str(blind.get("head") or "none")[:12]}): '
            f'{", ".join(names)}{more}. The blind answer describes the earlier state.')


def accepted_note(state):
    accepted = state.get('accepted')
    return (f'Wording of ID {", ".join(accepted["ids"])} accepted from the counterpart\'s round {accepted["round"]} '
            'suggestions; no further provider call.') if accepted else ''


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
    notes = [accepted_note(state), blind_note(state), review_provenance(state), review_coverage_note(state), runner_note,
             *(model_note(state, provider) for provider in ('grok', 'cursor'))]
    return [note for note in notes if note]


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
    if warning := ' '.join(filter(None, (model_note(state, provider) for provider in ('grok', 'cursor')))):
        parts.append(f'**Warning:** {warning}\n')
    if state.get('blind'):
        changed = blind_note(state)
        parts.append(f'**Warning:** {changed}\n' if changed else
                     'Blind question answered before the first review, on the same HEAD and files as the last one.\n')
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
    text = row['suggestion']
    if isinstance(text, dict):  # Older runs store one free text.
        heading = f'[{text["tag"]}] {where(text)}{text["title"]}' if any(text.values()) else ''
        text = '\n\n'.join(filter(None, (heading, text['body'])))
    return textwrap.indent(text.strip() or '(no text given)', indent)


def wording_objected(row):
    return row['driver'] == row['counterpart'] == 'retain' and row['wording'] == 'object'
