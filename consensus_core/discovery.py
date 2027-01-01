"""Which commits a follow-up's two native discovery reviews target.

A follow-up (respond --discover --previous) reviews the full current branch by default:
a chain's second discovery run must also catch what the first review missed (V1 in
references/merge-verdict.md). With --discovery-scope auto it may instead narrow fresh native
discovery to the committed changes since the previous review, but only when the earlier branch content
was provably covered by that review and the history between them is linear. Every
other case falls back to the full current branch with a recorded reason. The choice is
made once, inside supply's frozen bracket, and pinned as sources/discovery.json; native
turns, prompts and reports read only that validated manifest. Assessment of inherited
findings is unaffected: it always judges the full current code.
"""
import json
from pathlib import Path

from .config import NO_FILTERS, PINNED, SIDES, SUBMODULE_DIFF
from .errors import Failed
from .integrity import git, head, replacement_pin, scope_fingerprint
from .rendering import prompted_review, side_harness, side_record

POLICY = 1
REQUESTED = ('auto', 'full')
EFFECTIVE = ('delta', 'full')
KEYS = {'policy', 'requested', 'effective', 'start', 'end', 'base', 'base_sha', 'merge_base',
        'parent_snapshot', 'parent_run', 'parent_head', 'reason', 'chain', 'delta_stat', 'full_stat'}
CHAIN_KEYS = {'run', 'range', 'scope'}


def target(data):
    """The manifest's native range."""
    return f'{data["start"]}...{data["end"]}'


def merge_bases(repo, a, b, *, extra_env=None):
    """Every best common ancestor of a and b; empty when they share none."""
    return git(repo, 'merge-base', '--all', a, b, quiet=True, extra_env=extra_env).decode().split()


def comparison_base(repo, base, tip):
    """A locally available, unambiguous merge base for optional growth statistics."""
    if base and tip and head(repo, base) and head(repo, tip):
        bases = merge_bases(repo, base, tip)
        if len(bases) == 1:
            return bases[0]
    return None


def ran_discovery(state):
    """Whether the run counts as a discovery run: every review, and respond with --discover."""
    return state.get('mode') == 'review' or bool(state.get('discover'))


def based_discovery(state):
    """Whether both inventories cover the pinned branch range. A prompted review covers it only
    with its submodule coverage recorded and complete."""
    return bool(state.get('base_sha') and state.get('head') and ran_discovery(state)
                and all((record := side_record(state, side)).get('phase') == 'inventory-complete'
                        and (record.get('coverage_limits') == [] if prompted_review(state, side)
                             else not record.get('coverage_limits')) for side in SIDES))


def native_discovery(state):
    """Whether a based discovery came from two native reviews: only those anchor later runs."""
    return based_discovery(state) and not any(prompted_review(state, side) for side in SIDES)


def inheritance_boundary(state):
    """Return whether this run replaces earlier coverage and its native anchor, if any."""
    if state.get('mode') == 'respond' and state.get('format') == 13:
        return True, None  # An old static-only follow-up ran no checks: earlier native coverage ends here.
    if not (ran_discovery(state) and state.get('base_sha')):
        return False, None
    if not native_discovery(state):
        return True, None
    return True, {'base': state.get('base'), 'base_sha': state['base_sha'], 'head': state['head'],
                  'dirty': state.get('dirty'), 'replacement_digest': replacement_pin(state)}


def inherited_branch_discovery(repo, anchor, current_head, current_base, pins, replacements=None):
    """A committed discovery range can cover a linear fix on the same branch base."""
    if not anchor or anchor['dirty'] is not False or not current_head:
        return False
    if replacements is None:
        _, _, replacements = scope_fingerprint({'repo': repo, 'base_sha': current_base}, check_legacy_index=True)
    if anchor.get('replacement_digest') != replacements:
        return False
    old_base = anchor['base_sha']
    base = current_base or old_base
    return (linear_continuation(repo, old_base, anchor['head'], base, current_head) is None
            and pins_hold(repo, base, current_head, pins))


def pins_hold(repo, base, current, pins):
    """Every discovery must have recorded the same unique merge base still visible today."""
    if not pins or None in pins:
        return False
    bases = merge_bases(repo, base, current)
    return len(bases) == 1 and all(pin == bases[0] for pin in pins)


def linear_continuation(repo, old_base, old_head, base, current):
    """Why current is not a linear continuation of a committed review of old_base...old_head
    on the same unique merge base, or None."""
    if not old_base or not old_head:
        return 'the previous run had no pinned branch base'
    if not head(repo, old_base) or not head(repo, old_head):
        return "the previous run's commits are unavailable locally"
    if not head(repo, base):
        return 'the current branch base is unavailable locally'
    if merge_bases(repo, old_head, current) != [old_head]:
        return 'the previous HEAD is not an ancestor of the current HEAD (rebased or rewritten)'
    before, now = merge_bases(repo, old_base, old_head), merge_bases(repo, base, current)
    if len(before) != 1 or len(now) != 1:
        return 'the branch merge base is ambiguous'
    if before != now:
        return 'the branch merge base changed since the previous review'
    if git(repo, 'rev-list', '--merges', f'{old_head}..{current}').strip():
        return 'merge commits were added since the previous review'
    return None


def empty_range(repo, rng, **options):
    """Whether a commit range changes no file, not even a submodule that Git is told to ignore."""
    return not git(repo, 'diff', '--name-only', '--no-renames', *SUBMODULE_DIFF, *NO_FILTERS, rng, '--',
                   **options)


def require_changes(mode, repo, base, base_sha, tip):
    """Refuse a discovery run without committed changes: it would review nothing and could still end as ready to
    merge. Uncommitted changes do not count, because a native review may get only the commit range."""
    if empty_range(repo, f'{base_sha}...{tip}'):
        other = ('leave out --base to review uncommitted changes' if mode == 'review'
                 else 'leave out --discover to check only the known findings')
        raise Failed(f'nothing to review: HEAD has no committed changes compared with --base {base} ({base_sha[:12]}). '
                     'Start a new run with the base the branch started from, such as origin/main, commit the changes '
                     f'first, or {other}')


def shortstat(repo, rng):
    return git(repo, 'diff', '--shortstat', *NO_FILTERS, rng).decode().strip() or 'no changes'


def numstat(repo, rng):
    """{files, insertions, deletions} of a range; a binary file counts as a file with no lines."""
    files = insertions = deletions = 0
    # Git quotes path-internal tabs and LF. Unicode line separators can still appear literally.
    for line in git(repo, 'diff', '--numstat', *NO_FILTERS, rng).split(b'\n'):
        if not line:
            continue
        added, removed, _ = line.split(b'\t', 2)
        files += 1
        insertions += int(added) if added.isdigit() else 0
        deletions += int(removed) if removed.isdigit() else 0
    return {'files': files, 'insertions': insertions, 'deletions': deletions}


def recorded_merge_base(state, manifest, has_parent):
    if manifest is not None:
        return manifest['merge_base'] or None
    # Later runs carry the root's growth baseline, not their own range.
    if not has_parent and state['mode'] == 'review' and state.get('root_base') == state.get('base_sha'):
        return state.get('root_merge_base') or None
    return None


def parent_chain(parent):
    """The ranges the parent's discovery covered, oldest first, from its pinned record."""
    state, files = parent['saved']['state'], parent['files']
    recorded = files.get(PINNED['discovery'])
    if recorded is not None:
        manifest = json.loads(recorded)
        validate_shape(manifest)
        return manifest['chain']
    # A review has no manifest: it always covers the full branch.
    return [{'run': parent['path'], 'range': f'{state["base_sha"]}...{state["head"]}', 'scope': 'full'}]


def ineligible(state, parent):
    """Why narrowing is unsafe, or None. Unexpected Git failures raise instead."""
    repo, current = state['repo'], state['head']
    prompted = [side for side in SIDES if prompted_review(state, side)]
    if prompted:
        names = sorted({side_harness(state, side) for side in prompted})
        if names == ['antigravity']:
            return 'prompted Antigravity discovery uses the full branch'
        return 'prompted ' + ' and '.join(name.capitalize() for name in names) + ' discovery uses the full branch'
    if state['discovery_scope'] == 'full':
        return 'full discovery selected (pass --discovery-scope auto to narrow)'
    if not parent:
        return 'no previous run'
    previous = parent['saved']['state']
    if previous['mode'] == 'respond' and not previous.get('discover'):
        return 'the previous run validated findings without fresh discovery'
    if any(previous.get('sides', {}).get(side, {}).get('phase') != 'inventory-complete' for side in SIDES):
        return "the previous run's discovery did not complete both inventories"
    if any(prompted_review(previous, side) for side in SIDES):
        sides = ' and '.join(side for side in SIDES if prompted_review(previous, side))
        return (f"the previous run's {sides} review was a prompted review without a native review command, "
                'so two native reviews did not cover the earlier branch')
    if previous.get('dirty') is not False:
        return 'the previous run reviewed uncommitted changes (or did not record whether it did)'
    if state['dirty']:
        return 'the current checkout has uncommitted changes'
    if not replacement_pin(state) or replacement_pin(previous) != replacement_pin(state):
        return 'Git replacement refs changed or could not be verified'
    reason = linear_continuation(repo, previous.get('base_sha'), previous.get('head'), state['base_sha'], current)
    if reason:
        return reason
    if not pins_hold(repo, state['base_sha'], current, parent.get('discovery_pins')):
        return "the earlier discovery's recorded merge base is unavailable or changed"
    return None


def select(run, state, parent):
    """The manifest for this run. Call inside supply's bracket, after HEAD/dirty are frozen."""
    repo, current, base_sha = state['repo'], state['head'], state['base_sha']
    reason = ineligible(state, parent)
    old_head = parent['saved']['state']['head'] if parent else ''
    delta = reason is None
    start = old_head if delta else base_sha
    own = {'run': str(run), 'range': f'{start}...{current}', 'scope': 'delta' if delta else 'full'}
    bases = merge_bases(repo, base_sha, current)
    return {'policy': POLICY, 'requested': state['discovery_scope'], 'effective': own['scope'],
            'start': start, 'end': current, 'base': state['base'], 'base_sha': base_sha,
            'merge_base': bases[0] if len(bases) == 1 else '',
            'parent_snapshot': parent['digest'] if parent else '', 'parent_run': parent['path'] if parent else '',
            'parent_head': old_head or '',
            'reason': 'linear follow-up of a completed, clean, discovery-covered review' if delta else reason,
            'chain': (parent_chain(parent) if delta else []) + [own],
            'delta_stat': shortstat(repo, f'{old_head}..{current}') if old_head and head(repo, old_head) else '',
            'full_stat': shortstat(repo, f'{base_sha}...{current}')}


def validate_shape(manifest):
    if not isinstance(manifest, dict) or set(manifest) != KEYS:
        raise Failed('discovery manifest is malformed; start a new run with `new`')
    if manifest['policy'] != POLICY or manifest['requested'] not in REQUESTED \
            or manifest['effective'] not in EFFECTIVE:
        raise Failed('discovery manifest has an unsupported policy or scope; start a new run with `new`')
    chain = manifest['chain']
    if not isinstance(chain, list) or not chain or any(
            not isinstance(c, dict) or set(c) != CHAIN_KEYS or c['scope'] not in EFFECTIVE for c in chain):
        raise Failed('discovery manifest has a malformed coverage chain; start a new run with `new`')
    if chain[0]['scope'] != 'full':
        raise Failed('discovery coverage chain does not start at a full-branch review')


def manifest(run, state):
    """The pinned manifest, checked against the frozen run. None when discovery is off or before supply."""
    if not state.get('discover'):
        return None
    path = Path(run) / PINNED['discovery']
    if 'discovery' not in state.get('artifacts', {}):
        if state.get('supplied'):
            raise Failed('discovery scope was not pinned at supply; nothing was sent. Start a new run with `new`')
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise Failed(f'discovery manifest unreadable: {error}') from None
    return validate_manifest(data, state)


def validate_manifest(data, state):
    """Validate a discovery record against its frozen state, including snapshot copies."""
    validate_shape(data)
    expected_start = data['parent_head'] if data['effective'] == 'delta' else state['base_sha']
    if (data['requested'] != state.get('discovery_scope') or data['end'] != state['head']
            or data['base_sha'] != state['base_sha'] or not data['start'] or data['start'] != expected_start
            or data['chain'][-1]['range'] != target(data)
            or data['chain'][-1]['scope'] != data['effective']):
        raise Failed('discovery manifest disagrees with the frozen run; nothing was sent. Start a new run with `new`')
    return data


def native_scope(run, state):
    """The range both native reviews receive."""
    data = manifest(run, state)
    if not data:
        raise Failed('discovery scope is not pinned; supply first')
    return target(data)


def delta_range(run, state):
    """The narrowed range for prompted context, or None when discovery is full or off."""
    data = manifest(run, state)
    return target(data) if data and data['effective'] == 'delta' else None


def prompted_lead(state):
    """Who reviewed the full branch, natively or from the consensus prompt."""
    if state.get('with') == 'antigravity' and not prompted_review(state, 'driver'):
        return 'The driver’s native review and Antigravity’s prompted review targeted the full pinned base...HEAD'
    kinds = [f'the {side}’s ({side_harness(state, side)}) {"prompted" if prompted_review(state, side) else "native"} '
             'review' for side in SIDES]
    return f'{kinds[0][0].upper()}{kinds[0][1:]} and {kinds[1]} targeted the full pinned base...HEAD'


def describe(run, state):
    """One paragraph for prompts and reports: what fresh discovery targeted and what it did not."""
    data = manifest(run, state)
    if data['effective'] == 'full':
        lead = (prompted_lead(state) if any(prompted_review(state, side) for side in SIDES)
                else 'Native discovery covered the full pinned current base...HEAD')
        return f'{lead} scope {target(data)} ({data["full_stat"]}); full selected because {data["reason"]}.'
    earlier = '; '.join(f'{c["scope"]} {c["range"]} (run {c["run"] or "unknown"})' for c in data['chain'][:-1])
    return (f'Native discovery targeted {target(data)} ({data["delta_stat"]}), the committed '
            f'changes since the previous review, not the full branch ({data["full_stat"]}). Earlier branch code '
            f'remained available for interaction checks but was not freshly reviewed in full; earlier ranges '
            f'were covered by: {earlier}. Active inherited findings are reassessed separately against the full '
            f'current code.')


INTERACTION = ('Because fresh discovery was narrowed, check how the changes since the previous review affect '
               'their callers, consumers, shared contracts and earlier branch code ({full}). Add a new finding '
               '(empty source_id/ref/excerpt) when a defect outside the changed files is caused or exposed by '
               'those changes and meets the merge-blocking bar.')


def interaction_note(run, state):
    data = manifest(run, state)
    if not data or data['effective'] != 'delta':
        return ''
    return INTERACTION.format(full=f'git diff {data["base_sha"]}...{data["end"]}')
