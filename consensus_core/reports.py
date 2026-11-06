"""Reports boundary for the consensus CLI."""
from pathlib import Path
import json
import textwrap

from .capture import execution_history, execution_note
from .config import PINNED, RELATION_KEYS
from .protocol import decisions, last_items
from .readiness import pre_bundle_archive
from .registry import history_items, lineage_note, pinned_json
from .rendering import cell, round_table, suggested, where, wording_objected
from .sources import head_mismatch, provenance


def source_lines(label, source, state):
    lines = [f'{label}: {source["label"]} {source["url"]}; '
             f'kind: {source["kind"]}; review HEAD: {source["head"] or "unknown"}; '
             f'retrieval/selection: {source["retrieval"] or "manual paste; completeness unproven"}.']
    if head_mismatch(source, state):
        lines.append('Review-head mismatch: source snapshot and judged local HEAD differ; '
                     'the local revision is the one assessed.')
    return lines


def legacy_validation_index(run, state, registry):
    """Original respond records pinned one envelope; the caller validates its pins before rendering."""
    lines = ['## Legacy supplied findings (validation only)\n',
             f'Local HEAD: {state["head"]}; base: {state["base_sha"] or "not supplied"}.',
             *source_lines('Source', pinned_json(run, 'supplied')['source'], state),
             'Legacy archive: recorded results, not fresh assessment; no bundle/reply history available.',
             'Original anchors are provenance, not verified current locations.',
             '', '| ID | Source ref / URL | Original anchor |', '| --- | --- | --- |']
    for c in registry:
        p = provenance(c)
        anchor = f'{p["orig_path"]}:{p["orig_line"]}'
        lines.append(f'| {c["id"]} | {cell(c.get("ref", "") + " " + p["url"])} | {cell(anchor)} |')
    return '\n'.join(lines) + '\n'


def validation_index(run, state, registry):
    if pre_bundle_archive(state):
        return legacy_validation_index(run, state, registry)
    bundle = pinned_json(run, 'bundle')
    initial = pinned_json(run, 'initial') if state['initial'] else {'items': []}
    initial_by_id = {i['id']: i for i in initial['items']}
    assessed = {i['id']: i for i in pinned_json(run, 'assessment')['answer']['items']} if state['assessment'] else {}
    last = last_items(state)
    lines = ['## Supplied and inherited findings (validation only)\n',
             f'Local HEAD: {state["head"]}; base: {state["base_sha"] or "not supplied"}; '
             f'dirty: {state["dirty"]}; frozen scope: {state["scope"]}.',
             'Agreement covers registered candidates, not the entire PR/MR or input completeness.',
             'Existing findings were already raised; this section contains no new-thread paste blocks.',
             lineage_note(run, state)]
    if state['discover']:
        lines.append(f'Fresh native discovery: full {state["base_sha"]}...{state["head"]}, '
                     'with native working-tree coverage; both inventories required. '
                     'Independent by session/prompt, not filesystem containment.')
    else:
        lines.append('No fresh native discovery: candidate validation only, no regression all-clear.')
    for s in bundle['sources']:
        lines += source_lines(f'Source {s["id"]}', s['source'], state)
    lines += ['', '| ID / root | Source ref / URL | Original anchor | Current location status | Previous | Current result |',
              '| --- | --- | --- | --- | --- | --- |']
    # Final tags are carried in the archived proposal, not inferred from a human reply.
    final = json.loads((Path(run) / f'proposal.r{state["revision"]}.json').read_text())['items'] \
        if state['revision'] else []
    final_tags = {i['id']: i['thread']['tag'] for i in final if i['thread']}
    for c in registry:
        if c['origin'] not in ('supplied', 'inherited'):
            continue
        row = last.get(c['id'], {})
        mine = initial_by_id.get(c['id'], {})
        other = assessed.get(c['id'], {})
        driver = row.get('driver', mine.get('disposition', 'not decided'))
        counterpart = row.get('counterpart', other.get('disposition', 'not assessed'))
        closure = row.get('closure', other.get('closure', ''))
        result = f'{driver} / {counterpart}; closure {row.get("driver_closure", mine.get("closure", ""))} / {closure}'
        if not row and c['id'] in assessed:
            result += ' (initial assessment; awaiting agreement round)'
        if row.get('check', other.get('check')) == 'blocked':
            result += ' (blocked; limited, not substantiated)'
        elif row.get('status') == 'agreed' and driver == 'retain':
            tag = final_tags.get(c['id'], (mine.get('thread') or {}).get('tag', ''))
            result += {'fix': ' (still open, possibly partial)', 'discuss': ' (limited/uncertain)',
                       "won't fix": ' (accepted risk/rationale; not fixed)'}.get(tag, '')
        anchor = f'{c["orig_path"]}:{c["orig_line"]} ({c["orig_side"]}, {c["orig_commit"] or "unknown commit"})'
        previous = c.get('previous', {})
        prior = (f'{previous.get("driver", "pending")} / {previous.get("counterpart", "pending")}; '
                 f'closure {previous.get("closure") or "unknown"}') if previous else 'not previously decided'
        ref = f'{c.get("source_id", "")}:{c["ref"]} {c["url"]}'
        lines.append(f'| {c["id"]} / {c["root_id"]} | {cell(ref)} | {cell(anchor)} | '
                     f'{cell(c["location_status"])} | {cell(prior)} | {cell(result)} |')
    active_roots = {c['root_id'] for c in registry}
    historical = [h for h in history_items(run) if h['candidate']['root_id'] not in active_roots]
    lines += ['', f'Historical findings not reassessed: {len(historical)}. See {Path(run) / PINNED["history"]}.']
    for h in historical:
        lines.append(f'- {h["candidate"]["root_id"]}: {h["candidate"]["claim"]}; '
                     f'previous closure {h["decision"].get("closure", "unknown")}; not freshly checked.')
    lines += ['', 'Human responses (claims/context, not proof of a fix):']
    for response in bundle['responses']:
        mapping = response['root_id'] or 'UNMAPPED/AMBIGUOUS'
        lines.append(f'- {response["source_id"]}:{response["ref"]} -> {mapping}; '
                     f'{response["role"]}, {response["author"]}, {response["time"]}, {response["url"]}; '
                     f'resolved={response["resolved"]}, outdated={response["outdated"]}; '
                     f'reply_to={response["reply_to"]}; {response["excerpt"]}')
    if not bundle['responses']:
        lines.append('None supplied.')
    if state['initial']:
        changed = [f'{i["id"]}: {i["disposition"]} -> {last[i["id"]]["driver"]}' for i in initial['items']
                   if i['id'] in last and (i['disposition'] != last[i['id']]['driver'] or
                       any(i[k] != last[i['id']]['driver_' + k] for k in RELATION_KEYS))]
        lines += ['', 'Driver changes from pinned initial decisions: ' + (', '.join(changed) or 'none')]
    return '\n'.join(lines) + '\n'


def review_outcome(run, state, registry, plan, headline):
    """One row per registered candidate: where it came from, each side's last decision,
    and the round in which any of that last changed. Disputes show both sides' case."""
    last = last_items(state)
    parts = [f'# {headline}\n', f'{state["title"]} — {state["mode"]}, counterpart {state["with"]}, driver {state["driver"]}, '
             f'{state["rounds"]} round(s), proposal sha256 {state["plan_sha"][:12]}, '
             f'HEAD {(state["head"] or "none")[:12]}\n',
             '## Candidates\n\n| ID | Origin | Claim | Driver | Counterpart | Status | Last changed |\n'
             '| --- | --- | --- | --- | --- | --- | --- |']
    disputed = []
    for c in registry:
        row = last.get(c['id'])
        if not row:
            parts.append(f'| {c["id"]} | {c["origin"]} | {cell(c["claim"])} | — | — | not answered | — |')
            continue
        parts.append(f'| {c["id"]} | {c["origin"]} | {cell(c["claim"])} | {row["driver"]} | {row["counterpart"]} '
                     f'| {row["status"]} | round {row["changed"]} |')
        if row['status'] != 'agreed':
            theirs = f'  - counterpart: **{row["counterpart"]}**: {row["reason"]}\n    evidence: {row["evidence"]}'
            if wording_objected(row):
                theirs += f'\n    objects to the wording; suggests:\n{suggested(row, "      ")}'
            disputed.append(f'- **{c["id"]}** {where(c)}{c["claim"]} ({row["status"]})\n'
                            f'  - driver: **{row["driver"]}**: {row["driver_reason"]}\n'
                            f'    evidence: {row["driver_evidence"]}\n{theirs}')
    if not registry:
        parts.append('| — | | No active candidates; see scope and input coverage | | | | |'
                     if state['mode'] == 'respond' else
                     '| — | | No candidates: both reviews were clean | | | | |')
    parts[-1] += '\n'
    if disputed:
        parts.append('## Not agreed\n\n' + '\n'.join(disputed) + '\n')
    if state['mode'] == 'respond':
        parts.append(validation_index(run, state, registry))
    parts += [f'## Proposal, revision {state["revision"]}\n\n{plan.strip()}\n',
              f'Transcript: {run / "transcript.md"}\n']
    if state['verify']:
        parts.append(round_table(last, []) + '\n' + execution_note(execution_history(run, state)) + '\n')
    (run / 'outcome.md').write_text('\n'.join(parts))


def threads(run, state, proposal, registry):
    """An agreed review as merge request threads to paste: one block per retained fix or
    discuss item, its title and body verbatim from the agreed proposal, under its location."""
    commit = (state['head'] or 'no commit')[:12]
    scope = (f'{state["base"]} ({state["base_sha"][:12]})...{commit}' if state['base_sha']
             else f'the working tree at {commit}, without --base')
    if state.get('dirty') is not False:  # Unrecorded counts as dirty: nothing verified it was clean.
        reviewed = (f'{scope}, with uncommitted or untracked changes, which the review read too. Locations may '
                    f'point at lines the merge request does not have: commit and push the changes and review '
                    f'again, or check each location by hand.')
    elif state['base_sha']:
        reviewed = f'{scope}. Line numbers refer to {commit}: check that the merge request is at that commit.'
    else:
        reviewed = f'{scope}: its line numbers may not match the merge request.'
    responding = state['mode'] == 'respond'
    parts = [f'# New finding drafts and supplied validation: {state["title"]}\n' if responding
             else f'# Review threads: {state["title"]}\n',
             f'Agreed: revision {state["revision"]}, {state["rounds"]} round(s), counterpart {state["with"]}. '
             f'Reviewed: {reviewed}\n',
             'Only new non-supplied finding blocks below are draft threads to paste.\n' if responding
             else 'Each block is one thread: open the diff at its location and paste the text below the '
                  'heading. A general comment goes on the merge request itself.\n']
    if responding:
        parts.append(validation_index(run, state, registry))
    supplied_ids = {c['id'] for c in registry if c['origin'] in ('supplied', 'inherited')}
    posted, skipped = 0, []
    for item in decisions(proposal):
        t = item['thread']
        if item['disposition'] != 'retain' or item['id'] in supplied_ids:
            continue
        place = where(t).strip() or 'general comment'
        if t['tag'] == "won't fix":
            skipped.append(f'- **{item["id"]}** {place}: {t["title"].strip()}')
            continue
        body = '\n\n'.join(filter(None, [f'**{t["title"].strip()}**', textwrap.dedent(t['body']).strip()]))
        parts.append(f'## {item["id"]}. {place} [{t["tag"]}]\n\n{body}\n')
        posted += 1
    if not posted:
        parts.append('No new findings to post.\n' if responding else 'No findings to post.\n')
    if skipped:
        parts.append("## Not to post: [won't fix]\n\n" + '\n'.join(skipped) + '\n')
    (run / 'threads.md').write_text('\n'.join(parts))
    return run / 'threads.md'
