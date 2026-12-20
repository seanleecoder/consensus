"""Read-only view of the exact archived ancestry of a selected review/respond."""
from pathlib import Path
import json
import os
import re

from . import discovery, integrity, reports
from .config import LOCAL_OBJECTS, MAX_CHAIN_DEPTH, MAX_DISCOVERY_RUNS, PINNED
from .errors import Failed
from .metrics import number
from .protocol import merge_policy, since
from .readiness import completed_archive
from .registry import ancestry, archive_snapshot, legacy_root
from .replay import read, summarize

UNREADABLE = (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, OverflowError, Failed)
UNKNOWN_CALLS = 'Provider calls: unknown; summed call time: unknown'


def identity(saved):
    return integrity.entry(json.dumps(saved, sort_keys=True))


def pinned_chain(run, saved, files):
    """Follow only parent copies pinned by the selected run, never sibling or live state."""
    chain, seen, wanted = [], set(), None
    for snapshot, sources, blobs in ancestry(saved, files):
        state = snapshot['state']
        digest = identity(snapshot)
        repo = state.get('repo')
        # Imports already checked checkout identity. A pinned edge must stay readable
        # even after a rename (and even after the symlink used at import disappears).
        if not completed_archive(state) or not isinstance(repo, str) or not Path(repo).is_absolute() or run in seen or (
                wanted is not None and digest != wanted):
            raise Failed('pinned parent does not match the recorded chain')
        seen.add(run)
        manifest = snapshot['files']
        path = PINNED['discovery']
        data = None
        if path in manifest:
            data = discovery.validate_manifest(json.loads(blobs[manifest[path]]), state)
            scope = data['effective']
        elif state['mode'] == 'review':
            scope = 'full branch' if state.get('base_sha') else 'working tree'
        elif state.get('discover') is True:
            if since(state, 'pinned_scope'):
                raise Failed('missing pinned discovery scope')
            scope = 'full branch (legacy)'
        elif state.get('discover') is False:
            scope = 'candidates only'
        else:
            scope = 'unknown'
        recorded_mb = discovery.recorded_merge_base(state, data, 'parent' in sources)
        chain.append((run, snapshot, digest, scope, recorded_mb))
        path = PINNED['bundle']
        bundle = json.loads(blobs[manifest[path]]) if path in manifest else {}
        parent = bundle.get('parent')
        if 'parent' not in sources:
            if parent or state.get('previous'):
                raise Failed('missing pinned parent snapshot')
            break
        previous = Path(parent['path'])
        if not previous.is_absolute():
            raise Failed('pinned parent path is not absolute')
        run, wanted = previous, parent['digest']
        if not wanted:
            raise Failed('missing pinned parent digest')
    return list(reversed(chain))


def inherited_target(repo, anchor, branch):
    """Resolve checkout-relative bases at discovery time, independent refs at inspection time."""
    ref = anchor.get('base')
    if not ref:
        return None
    # Git resolves HEAD@{u} and @{u} against the currently checked-out branch.
    # An explicit selector takes a short branch name, not refs/heads/<name>.
    selector = re.match(r'^(?:HEAD|@)?(@\{(?i:u|upstream|push)\}.*)$', ref)
    if selector:
        original = anchor.get('branch')
        if not isinstance(original, str) or not original.startswith('refs/heads/'):
            return None
        if not integrity.head(repo, original, extra_env=LOCAL_OBJECTS):
            return None
        return original.removeprefix('refs/heads/') + selector[1]
    # Split only at revision operators. Names like HEAD-base and @work are independent.
    root = re.split(r'[~^]|@\{', ref, maxsplit=1)[0]
    if re.search(r'@\{(?:u|upstream|push|-\d+)\}', ref, re.IGNORECASE):
        return ref
    if root in ('HEAD', '@') or ref.startswith('@{'):
        return anchor['base_sha']
    if not branch or branch != anchor.get('branch') or not branch.startswith('refs/heads/'):
        return ref
    if root == branch:
        return anchor['base_sha']
    if root in (branch.removeprefix('refs/'), branch.removeprefix('refs/heads/')):
        # A tag can shadow the short branch name. Only exempt an unambiguous branch.
        full = integrity.git(repo, 'rev-parse', '-q', '--verify', '--symbolic-full-name',
                             '--end-of-options', root, quiet=True, extra_env=LOCAL_OBJECTS)
        if not full.strip():
            return None
        if full.decode().strip() == branch:
            return anchor['base_sha']
    return ref


def recorded_unborn(state):
    branch = state.get('branch')
    return ('head' in state and state['head'] is None and isinstance(branch, str)
            and re.fullmatch(r'refs/heads/.+', branch) and not state.get('base')
            and 'base_sha' in state and state['base_sha'] is None and not state.get('branch_discovery'))


def checkout_match(state, inherited_base=None, expected_mb=None, coverage=None, pins=()):
    """Only the exact checkout, refs, and scope hash can make a result current."""
    try:
        repo = Path(state['repo'])
        if not repo.is_absolute() or not repo.is_dir():
            return 'unknown', 'recorded checkout unavailable'
        if any(os.environ.get(key) for key in ('GIT_DIR', 'GIT_COMMON_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE')):
            return 'unknown', 'Git directory or index is overridden'
        top = Path(os.fsdecode(integrity.git(repo, 'rev-parse', '--show-toplevel', extra_env=LOCAL_OBJECTS)
                               .removesuffix(b'\n')))
        if top != repo:
            return 'unknown', 'recorded path is not the Git checkout root'
        base = state.get('base')
        inherited_sha = inherited_base.get('base_sha') if inherited_base else None
        unborn = recorded_unborn(state) and inherited_base is None

        def anchors():
            head = integrity.head(repo, extra_env=LOCAL_OBJECTS)
            branch = integrity.current_branch(repo, extra_env=LOCAL_OBJECTS)
            # HEAD^{commit} also fails when the ref points to an unavailable object.
            if unborn and head is None and integrity.git(repo, 'rev-parse', '-q', '--verify', 'HEAD',
                                                         quiet=True, extra_env=LOCAL_OBJECTS):
                raise Failed('HEAD exists but cannot be resolved to a commit')
            target = inherited_target(repo, inherited_base, state.get('branch')) if inherited_base else None
            return (head, branch, integrity.replacement_refs(repo),
                    integrity.head(repo, base, extra_env=LOCAL_OBJECTS) if base else None,
                    integrity.head(repo, target, extra_env=LOCAL_OBJECTS) if target else None)

        head, branch, _, base_sha, resolved_inherited = before = anchors()
        if (state.get('head') or unborn) and state['head'] != head:
            return 'historical', 'HEAD changed'
        if 'branch' in state and branch != state['branch']:
            return 'historical', 'branch changed'
        if base_sha and state.get('base_sha') and base_sha != state['base_sha']:
            return 'historical', 'base ref moved'
        if resolved_inherited and inherited_sha and resolved_inherited != inherited_sha:
            return 'historical', 'inherited discovery base ref moved'
        if (not (unborn or (head and state.get('head'))) or 'branch' not in state or 'base_sha' not in state
                or not state.get('scope') or (base and not base_sha) or base_sha != state['base_sha']
                or type(state.get('dirty')) is not bool):
            return 'unknown', 'snapshot pins or refs unavailable'
        if inherited_base is not None and not (resolved_inherited and inherited_sha):
            return 'unknown', 'inherited discovery base ref unavailable'
        scope, ambiguous_index, replacements = integrity.scope_fingerprint(state, check_legacy_index=True)
        range_base = base_sha or inherited_sha
        bases = discovery.merge_bases(repo, range_base, head, extra_env=LOCAL_OBJECTS) if range_base else []
        if anchors() != before:
            return 'unknown', 'checkout refs changed during inspection'
        if integrity.replacement_pin(state) != replacements:
            if state.get('scope_version') != integrity.SCOPE_VERSION:
                return 'unknown', 'legacy scope cannot verify Git replacement refs'
            if not state.get('replacement_digest'):
                return 'unknown', 'missing Git replacement pin'
            return 'historical', 'Git replacement refs changed'
        if coverage is not None and coverage.get('replacement_digest') != replacements:
            if not coverage.get('replacement_digest') or coverage.get('legacy_replacements'):
                return 'unknown', 'inherited Git replacement pin unavailable'
            return 'historical', 'inherited Git replacement refs changed'
        if scope != state['scope']:
            return 'historical', 'index or working-tree snapshot changed'
        if ambiguous_index:
            return 'unknown', 'legacy index pin cannot verify intent-to-add'
        if range_base and not bases:
            return 'unknown', 'reviewed range merge base unavailable'
        if expected_mb:
            if len(bases) != 1:
                return 'unknown', 'reviewed range merge base ambiguous'
            if bases[0] != expected_mb:
                return 'historical', 'reviewed range merge base changed'
        if any(pins):
            if len(bases) != 1:
                return 'unknown', 'reviewed range merge base ambiguous'
            if any(pin and pin != bases[0] for pin in pins):
                return 'historical', 'inherited discovery merge base changed'
        if len(pins) > 1 and None in pins:
            return 'unknown', 'inherited discovery merge base unavailable'
        return 'current', 'exact recorded snapshot matches'
    except UNREADABLE:
        return 'unknown', 'recorded checkout or snapshot unreadable'


def provider_calls(run):
    path = run / 'metrics.jsonl'
    try:
        if path.is_symlink() or not path.is_file():
            return UNKNOWN_CALLS
        phases = summarize([json.loads(line) for line in read(path).removesuffix('\n').split('\n')])
        if not phases:
            return UNKNOWN_CALLS
        calls = sum(info['model_calls'] for info in phases.values())
        times = [info['observed_elapsed_seconds'] for info in phases.values()
                 if number(info['observed_elapsed_seconds'])]
        partial = any(not number(info['elapsed_seconds']) for info in phases.values())
        elapsed = (f'{sum(times):.1f}s' + (' (partial)' if partial else '')
                   if times and number(sum(times)) else 'unknown')
        return f'Provider calls: {calls} observed; summed call time: {elapsed}'
    except UNREADABLE:
        return UNKNOWN_CALLS


def parent_calls(run, digest):
    """Metrics aren't pinned. Attach them only if the live archive is the exact copied revision."""
    try:
        with archive_snapshot(run) as (saved, _):
            if identity(saved) == digest:
                return provider_calls(run)
    except UNREADABLE:
        pass
    return UNKNOWN_CALLS


def blocker_label(root, identifier, tag=None):
    suffix = f', {tag}' if tag else ''
    return f'ID {identifier} ({root}{suffix})'


def blocker_changes(before, after):
    if before is None or after is None:
        return 'Blocker changes: unknown (requires two settled verdicts)'
    changes = []
    for root in sorted(before.keys() | after.keys()):
        previous, current = before.get(root), after.get(root)
        if previous is None:
            changes.append('added ' + blocker_label(root, *current))
        elif current is None:
            changes.append('no longer blocking: ' + blocker_label(root, *previous))
        elif previous != current:
            changes.append(f'{blocker_label(root, *previous)} -> {blocker_label(root, *current)}')
    return 'Blocker changes: ' + ('; '.join(changes) if changes else 'none')


def chain_report(run):
    try:
        return render_chain(Path(run).resolve())
    except UNREADABLE as error:
        raise Failed(f'chain unknown: {error}; no current verdict') from None


def render_chain(run):
    with archive_snapshot(run) as (saved, files):
        chain = pinned_chain(run, saved, files)
        tip_calls = provider_calls(run)
    lines = ['Review chain (selected run and its pinned ancestors only).',
             'Recorded agreement is not merge readiness. No review or override is started.']
    before, discoveries, anchor = None, 0, None
    for depth, (path, snapshot, digest, scope, recorded_mb) in enumerate(chain, 1):
        state = snapshot['state']
        if discoveries is not None:
            if state['mode'] == 'respond' and type(state.get('discover')) is not bool:
                discoveries = None
            else:
                discoveries += discovery.ran_discovery(state)
        state = {**state, 'chain_depth': depth, 'discovery_runs': discoveries}
        registry, proposal = snapshot['registry'], snapshot['proposal']
        inherited_base = None
        expected_mb = recorded_mb
        coverage = None
        pins = [recorded_mb]
        if scope == 'delta':
            pins = (anchor['pins'] if anchor else [None]) + pins
        if state.get('branch_discovery') is True:
            coverage = anchor if anchor and anchor.get('dirty') is False else {}
            if not state.get('base'):
                inherited_base = coverage
            expected_mb = recorded_mb or coverage.get('merge_base')
            pins = coverage.get('pins', [])
        current, why = checkout_match(state, inherited_base, expected_mb, coverage, pins)
        boundary, new_anchor = discovery.inheritance_boundary(state)
        if boundary:
            # Keep the discovery branch alongside its pins only for this read-only view.
            anchor = ({**new_anchor, 'branch': state.get('branch'), 'merge_base': recorded_mb, 'pins': pins,
                       'legacy_replacements': state.get('scope_version') != integrity.SCOPE_VERSION}
                      if new_anchor else None)
        if state['status'] != 'agreed' or merge_policy(state):
            kind, verdict, ids = reports.merge_verdict(state, registry, proposal)
        else:
            kind, verdict, ids = None, 'UNKNOWN — LEGACY MERGE POLICY', []
        roots = {item['id']: legacy_root(item, digest) for item in registry}
        tags = {item['id']: (item.get('thread') or {}).get('tag') for item in proposal['items']}
        blockers = ({roots[i]: (i, tags[i]) for i in ids}
                    if kind not in (None, 'UNRESOLVED') else None)
        branch = state.get('branch', 'unknown') or '(detached)'
        head = state.get('head') or ('unborn' if recorded_unborn(state) else 'unknown')
        base = state.get('base') or ('none' if 'base_sha' in state and state['base_sha'] is None else 'unknown')
        dirty = {True: 'yes', False: 'no'}.get(state.get('dirty'), 'unknown')
        inherited_line = []
        if inherited_base is not None:
            ref, sha = inherited_base.get('base'), inherited_base.get('base_sha')
            inherited_line = ['   Inherited discovery base: ' + (f'{ref} ({sha})' if ref and sha else 'unknown')]
        lines += ['', f'{depth}. {json.dumps(str(path), ensure_ascii=False)}',
                  f'   {state["mode"]}: {state["status"]}; revision {state["revision"]}; '
                  f'{state.get("driver", "unknown")} → {state.get("with", "unknown")}; scope: {scope}',
                  f'   Checkout: {json.dumps(state["repo"], ensure_ascii=False)}; branch: {branch}',
                  f'   Base: {base} ({state.get("base_sha") or "—"}); HEAD: {head}',
                  *inherited_line,
                  f'   Dirty: {dirty}; snapshot: {state.get("scope") or "unknown"}',
                  f'   Snapshot: {current} ({why})',
                  '   ' + (tip_calls if path == run else parent_calls(path, digest))]
        if discoveries is not None:
            lines += ['   ' + line for line in reports.chain_lines(state)]
        else:
            lines.append(f'   Chain: run {depth}/{MAX_CHAIN_DEPTH}, discovery unknown/{MAX_DISCOVERY_RUNS}.')
        override = state.get('allow_extra_followup')
        lines.append('   Override authorization: ' + ('recorded' if override is True
                                                      else 'none' if override is False else 'unknown'))
        lines.append(f'   Archived verdict: {verdict}')
        label = 'Unresolved' if kind == 'UNRESOLVED' else 'Blockers'
        known = kind is not None
        listed = ', '.join(blocker_label(roots[i], i, tags.get(i) if blockers is not None else None) for i in ids)
        lines.append(f'   {label}: ' + ((listed or 'none') if known else 'unknown'))
        if depth > 1:
            lines.append('   ' + blocker_changes(before, blockers))
        before = blockers
    if current != 'current':
        next_ = 'The selected verdict is not current. Check the current change before acting on it.'
    elif kind is None:
        next_ = 'No merge recommendation is available for this legacy verdict.'
    elif discoveries is None and kind == 'FIX':
        next_ = 'Resolve the blocking IDs. Discovery budget is unknown; no follow-up is suggested.'
    else:
        next_ = reports.next_action(state, kind, run)
    return '\n'.join([*lines, '', f'Owner decision: {next_}'])
