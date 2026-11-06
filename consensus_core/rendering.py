"""Rendering boundary for the consensus CLI."""
import json
import textwrap

from .config import RELATION_KEYS
from .protocol import decisions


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
