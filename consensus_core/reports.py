"""Reports boundary for the consensus CLI."""
from pathlib import Path
import json
import shlex
import textwrap

from .capture import execution_history, execution_note
from . import discovery
from .config import (
    BLOCKING_TAGS, DEFAULT_WITH, GROWTH_FACTOR, GROWTH_FLOOR, MAX_CHAIN_DEPTH, MAX_DISCOVERY_RUNS, PINNED,
    PROMPTED_PROVIDERS, RELATION_KEYS, SIDES, static_respond,
)
from .protocol import checks_required, decisions, last_items
from .readiness import pre_bundle_archive
from .registry import history_items, lineage_note, pinned_json
from .rendering import cell, earlier_note, prompted_review, round_table, run_notes, suggested, where, wording_objected
from .storage import resolve_run
from .errors import Failed
from .config import STATE_ROOT
from .sources import head_mismatch, provenance, risk_response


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


def historical_evidence_note(run, state):
    root = Path(run).resolve()
    indexes = []
    for entry in state.get('static_evidence', []):
        index = (root / entry['index']).resolve()
        if index.is_relative_to(root / 'evidence') and index.is_file():
            indexes.append(f'{entry["phase"]}: {index}')
    if indexes:
        return 'Archived historical evidence by turn:\n' + '\n'.join(f'- {index}' for index in indexes)
    for legacy in ('context', 'evidence/legacy-context'):
        index = root / legacy / 'original-revisions.json'
        if index.is_file():
            return f'Legacy historical evidence (turn attribution unavailable): {index}'
    return 'No historical evidence index has been recorded.'


def validation_index(run, state, registry, archived=False):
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
             lineage_note(run, state, archived)]
    if static_respond(state):
        lines.append(historical_evidence_note(run, state))
    kind = 'discovery' if any(prompted_review(state, side) for side in SIDES) else 'native discovery'
    if state['discover']:
        lines.append(f'Fresh {kind}: ' + discovery.describe(run, state)
                     + ' Both inventories required. Independent by session/prompt, not filesystem containment.')
    else:
        lines.append(f'No fresh {kind}: candidate validation only, no regression all-clear.')
    for s in bundle['sources']:
        lines += source_lines(f'Source {s["id"]}', s['source'], state)
    lines += ['', '| ID / root | Source ref / URL | Original anchor | Current location status | Previous | Current result |',
              '| --- | --- | --- | --- | --- | --- |']
    # Final tags are carried in the archived proposal, not inferred from a human reply.
    final = json.loads((Path(run) / f'proposal.r{state["revision"]}.json').read_text())['items'] \
        if state['revision'] else []
    final_by_id = {i['id']: i for i in final}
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
            item = final_by_id.get(c['id'], mine)
            tag = (item.get('thread') or {}).get('tag')
            if tag == "won't fix":
                result += (' (accepted risk; not fixed)' if risk_response(item, c, bundle['responses'])
                           else ' (unconfirmed risk; no cited user decision)')
            else:
                result += {'fix': ' (still open, possibly partial)', 'discuss': ' (limited/uncertain)'}.get(tag, '')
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
        closure = h['decision'].get('closure') or h.get('accepted') or 'unknown'
        if h.get('accepted') and not h.get('risk_acceptance'):
            closure += ' (unconfirmed risk; no cited user decision)'
        lines.append(f'- {h["candidate"]["root_id"]}: {h["candidate"]["claim"]}; '
                     f'previous closure {closure}; not freshly checked.')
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


def non_blocking(state, registry):
    """Candidates both sides agreed are valid but do not block the merge."""
    last = last_items(state)
    return [c for c in registry if (row := last.get(c['id'])) and row['status'] == 'agreed'
            and row.get('closure') == row.get('driver_closure') == 'non-blocking']


def merge_verdict(state, registry, proposal):
    """(kind, verdict, blocking or unresolved IDs). Clean verdicts depend on discovery coverage."""
    if state['status'] != 'agreed':
        last = last_items(state)
        return 'UNRESOLVED', 'UNRESOLVED — USER DECIDES', [c['id'] for c in registry
                                                         if last.get(c['id'], {}).get('status') != 'agreed']
    blockers = [i['id'] for i in decisions(proposal)
                if i['disposition'] == 'retain' and i['thread']['tag'] in BLOCKING_TAGS]
    depth = state.get('chain_depth') or 1
    if not blockers:
        if not static_respond(state) and (state.get('branch_discovery') or discovery.based_discovery(state)):
            if state.get('dirty') is not False:
                return 'READY_DIRTY', 'READY TO MERGE — COMMIT AND PUSH REVIEWED CHANGES', []
            return 'READY', 'READY TO MERGE', []
        return 'SCOPED', 'CHECKED SCOPE CLEAR', []
    if depth >= MAX_CHAIN_DEPTH:
        return 'CHAIN', 'CHAIN LIMIT — USER DECIDES', blockers
    return 'FIX', f'FIX BLOCKERS ({len(blockers)}), budget left {MAX_CHAIN_DEPTH - depth} run(s)', blockers


def stat_text(stat):
    return f'+{stat["insertions"]}/-{stat["deletions"]} in {stat["files"]} file(s)'


def chain_lines(state):
    """The run's place in its chain, the branch's growth since the chain's first review, and
    whether the run restarted or overran a chain."""
    depth, discoveries = state.get('chain_depth') or 1, state.get('discovery_runs') or 0
    line = f'Chain: run {depth}/{MAX_CHAIN_DEPTH}, discovery {discoveries}/{MAX_DISCOVERY_RUNS}'
    root, now = state.get('root_stat'), state.get('diff_stat')
    growth = []
    if root and now:
        line += f'; branch diff {stat_text(root)} at the first review, now {stat_text(now)}'
        grown = now['insertions'] + now['deletions']
        first = root['insertions'] + root['deletions']
        if grown > GROWTH_FACTOR * first and grown - first >= GROWTH_FLOOR:
            growth.append(f'**Warning:** the branch diff has more than {GROWTH_FACTOR}x the changed lines of its '
                          'first review. Consider rethinking the design before another round of patches.')
    lines = [line + '.', *growth]
    if state.get('over_budget'):
        lines.append(f'**Over budget, authorized by the user** (--allow-extra-followup): '
                     f'{"; ".join(state["over_budget"])}.')
    if warning := earlier_note(state):
        lines.append(f'**Warning:** {warning}')
    goal = state.get('goal')
    lines.append(f'Goal{" (inherited)" if state.get("goal_inherited") else ""}: {goal}' if goal
                 else 'Goal: none stated; findings were judged against the title and the default threat model.')
    return lines


FIX_FIRST = ('Fix only the blocking IDs above. Each fix adds at most one regression test for its own finding, '
             'with no new gates or hardening beyond it. ')

NEXT = {'READY': 'Merge. No follow-up review is needed; the non-blocking findings below are optional.',
        'READY_DIRTY': 'Commit and push the exact reviewed changes before merging. '
                       'This review covers those changes.',
        'SCOPED': 'The checked scope has no open blockers. '
                  'This chain has no confirmed branch-wide discovery for the current branch range.',
        'FIX': FIX_FIRST + 'Then run a candidate-only follow-up without `--discover`.',
        'CHAIN': ('The user decides: merge as is, verify the remaining blockers with a candidate-only run (needs '
                  'the user\'s --allow-extra-followup), or split further hardening into a new branch.'),
        'UNRESOLVED': 'The user decides the unresolved candidates. See "Not agreed" for details.'}


def followup_example(run, state, discover):
    if run is None:
        return ''
    if discover and not state.get('base_sha'):
        return ' Choose a comparison base before starting discovery.'
    path = Path(run).resolve()
    token = path.name.rsplit('-', 1)[-1]
    try:
        use_short = resolve_run(token, STATE_ROOT) == str(path)
    except Failed:
        use_short = False
    previous = token if use_short else str(path)
    script = Path(__file__).resolve().parents[1] / 'consult.py'
    command = [f'python3 -I -B {shlex.quote(str(script))} new',
               f'--mode respond --previous {shlex.quote(previous)}']
    if discover:
        command.append('--discover --base ' + shlex.quote(state['base_sha']))
    command.append('--title "Follow up" </dev/null')
    return '\n\nFrom the reviewed checkout with Claude or Codex driving, after owner approval\n\n    ' + \
        ' \\\n      '.join(command)


def next_action(state, kind, run=None):
    """The Next line. While discovery budget remains, a blocker fix is followed by a full-branch
    re-review, preferably from the other harness (recommended, never enforced)."""
    if kind == 'SCOPED' and static_respond(state):
        if state.get('branch_discovery'):
            coverage = 'Earlier native reviews cover the branch range.'
        elif discovery.based_discovery(state):
            coverage = ('Full-branch prompted discovery completed.'
                        if all(prompted_review(state, side) for side in SIDES)
                        else 'Full-branch native and prompted discovery completed.')
        elif state.get('discover'):
            coverage = 'Full-branch discovery has coverage limits.'
        else:
            coverage = 'The checked scope covers the registered findings.'
        dirty = ' The reviewed checkout includes uncommitted changes.' if state.get('dirty') else ''
        return ('The checked scope has no open blockers. Static-only follow-up cannot establish merge readiness. '
                + coverage + dirty)
    if kind == 'FIX' and (state.get('discovery_runs') or 0) < MAX_DISCOVERY_RUNS:
        driver, other = state.get('driver'), state.get('with')
        if driver in PROMPTED_PROVIDERS and other in DEFAULT_WITH:
            swap = (f' (for example {other} driving with {DEFAULT_WITH[other]} as counterpart, so that both '
                    'reviews are native)')
        elif driver and other in DEFAULT_WITH:
            swap = f' (for example {other} driving with {driver} as counterpart)'
        elif driver in DEFAULT_WITH and other == 'antigravity':
            swap = (f' (for example {DEFAULT_WITH[driver]} driving with {driver} as '
                    'counterpart for a verified follow-up with native discovery; Antigravity respond requires --static-only '
                    'or --verify on a qualified runtime)')
        elif driver in DEFAULT_WITH and other == 'grok':
            swap = (f' (for example {DEFAULT_WITH[driver]} driving with {driver} as counterpart, so that both '
                    'reviews are native)')
        elif driver in PROMPTED_PROVIDERS and other in PROMPTED_PROVIDERS:
            swap = ' (for example claude driving with codex as counterpart, so that both reviews are native)'
        else:
            swap = ''
        return (FIX_FIRST + 'Then run a full-branch follow-up, '
                f'preferably from the other harness{swap}: fresh full reviews found blockers that the first '
                'review missed.' + followup_example(run, state, True))
    if kind == 'FIX':
        return NEXT[kind] + followup_example(run, state, False)
    return NEXT[kind]


def verdict_section(state, registry, proposal, run=None):
    kind, verdict, ids = merge_verdict(state, registry, proposal)
    by_id = {c['id']: c for c in registry}
    items = {i['id']: i for i in decisions(proposal)}
    last = last_items(state)
    lines = [f'## Merge verdict: {verdict}\n', *chain_lines(state), '']
    if ids:
        lines.append('Unresolved:' if kind == 'UNRESOLVED' else 'Blocking:')
        for id_ in ids:
            thread = items.get(id_, {}).get('thread') or {}
            label = f'[{thread["tag"]}] {thread["title"].strip()}' if thread else by_id[id_]['claim']
            if kind == 'UNRESOLVED' and id_ not in last:
                label = f'[pending] {label}'
            location = thread if kind != 'UNRESOLVED' and 'path' in thread else by_id[id_]
            lines.append(f'- **{id_}** {where(location)}{label}')
        lines.append('')
    lines.append(f'Next: {next_action(state, kind, run)}\n')
    deferred = non_blocking(state, registry)
    if deferred:
        lines.append('## Valid, non-blocking (does not block merge)\n')
        lines += [f'- **{c["id"]}** {where(c)}{c["claim"]}\n  why not blocking: {last[c["id"]]["driver_reason"]}'
                  for c in deferred]
        lines.append('')
    return verdict, '\n'.join(lines)


def review_outcome(run, state, registry, plan, headline, proposal):
    """The merge verdict first, then one row per registered candidate: where it came from, each
    side's last decision, and the round in which any of that last changed. Disputes show both
    sides' case. Returns the verdict."""
    last = last_items(state)
    verdict, section = verdict_section(state, registry, proposal, run)
    reviewed_head = f'HEAD {(state["head"] or "none")[:12]}'
    if state.get('dirty'):
        reviewed_head += ' with uncommitted working-tree changes'
    elif state.get('dirty') is None:
        reviewed_head += ' and working tree (cleanliness unverified)'
    parts = [f'# {headline}\n', f'{state["title"]} — {state["mode"]}, counterpart {state["with"]}, driver {state["driver"]}, '
             f'{state["rounds"]} round(s), proposal sha256 {state["plan_sha"][:12]}, '
             f'{reviewed_head}\n',
             *(f'**Note:** {note}\n' for note in run_notes(state)),
             section,
             '## Candidates\n\n| ID | Origin | Claim | Driver | Counterpart | Status | Last changed |\n'
             '| --- | --- | --- | --- | --- | --- | --- |']
    disputed = []
    for c in registry:
        row = last.get(c['id'])
        if not row:
            parts.append(f'| {c["id"]} | {c["origin"]} | {cell(c["claim"])} | — | — | not answered | — |')
            pending = f'- **{c["id"]}** {where(c)}{c["claim"]} (pending, added in round {c["round"]})'
            for field in ('reason', 'evidence'):
                if c.get(field):
                    pending += f'\n  {field}: {c[field]}'
            disputed.append(pending)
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
    if checks_required(state):
        evidence = round_table(last, [])
        if state['verify']:
            evidence += '\n' + execution_note(execution_history(run, state))
        parts.append(evidence + '\n')
    (run / 'outcome.md').write_text('\n'.join(parts))
    return verdict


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
             *(f'Note: {note}\n' for note in run_notes(state)),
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
    deferred = non_blocking(state, registry)
    if deferred:  # A reference list for the author, never paste blocks.
        parts.append('## Non-blocking (does not block merge)\n\n'
                     + '\n'.join(f'- **{c["id"]}** {where(c)}{c["claim"]}' for c in deferred) + '\n')
    (run / 'threads.md').write_text('\n'.join(parts))
    return run / 'threads.md'
