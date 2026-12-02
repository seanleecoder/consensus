"""Protocol boundary for the consensus CLI."""
from collections import Counter

from .config import (
    ANSWER, ANSWER_KEYS, ASSESS_KEYS, CANDIDATE_MODES, CHECKS, CLOSURES, COMMIT_ID, DISPOSITIONS,
    FEATURE_FORMATS, ITEM, ITEM_KEYS, LEGACY_CLOSURES, POSITIONS, PREREQUISITE, RELATION_KEYS,
    RESPOND_VERIFY_KEYS, VERDICT, VERIFY_KEYS, WORDING,
)
from .errors import ClosureDisposition, Failed, PrerequisiteMismatch


def plan_ids(plan):
    ids = ITEM.findall(plan)
    if not ids:
        raise Failed('plan.md has no numbered items (`1. ...` at the start of a line)')
    repeated = sorted(i for i, n in Counter(ids).items() if n > 1)
    if repeated:
        raise Failed(f'plan.md numbers an item twice: {repeated}')
    return ids


def coverage(given, ids):
    """(missing, unknown or repeated): the IDs given, against ids, each expected once."""
    counts = Counter(given)
    return [i for i in ids if i not in counts], sorted(i for i, n in counts.items() if i not in ids or n > 1)


def validate(verdict, revision, ids, counterpart):
    """The verdict exactly as VERDICT declares it, for this revision, covering every plan item once."""
    def bad(why):
        return Failed(f'{counterpart} returned an invalid verdict ({why})')
    if not isinstance(verdict, dict) or set(verdict) != set(VERDICT['required']):
        raise bad('top-level keys')
    if type(verdict['revision']) is not int:
        raise bad('revision is not an integer')
    if verdict['revision'] != revision:
        raise Failed(f'{counterpart} answered revision {verdict["revision"]}, not {revision}')
    if verdict['verdict'] not in VERDICT['properties']['verdict']['enum']:
        raise bad('verdict')
    if not isinstance(verdict['items'], list):
        raise bad('items is not a list')
    for item in verdict['items']:
        if not isinstance(item, dict) or set(item) != ITEM_KEYS:
            raise bad('item keys')
        if not all(isinstance(item[k], str) for k in ITEM_KEYS - {'position'}) or item['position'] not in POSITIONS:
            raise bad(f'item {item.get("id")!r} fields')
    missing, extra = coverage((i['id'] for i in verdict['items'] if i['position'] != 'add'), ids)
    if missing or extra:
        raise Failed(f'{counterpart} did not answer each plan item exactly once: missing {missing}, '
                     f'unknown or repeated {extra}')


def agreed(verdict):
    return verdict['verdict'] == 'agree' and all(i['position'] == 'agree' for i in verdict['items'])


def candidate_mode(state):
    return state.get('mode') in CANDIDATE_MODES


def by_root(history):
    return {h['candidate']['root_id']: h for h in history}


def validate_utf8(text, what):
    try:
        text.encode('utf-8')
    except UnicodeEncodeError:
        raise Failed(f'{what}: needs valid UTF-8 text (no unpaired surrogates)') from None


def string_fields(raw, keys, what):
    if not isinstance(raw, dict) or set(raw) != set(keys) or not all(isinstance(raw[k], str) for k in keys):
        raise Failed(f'{what}: needs exactly the string fields {sorted(keys)}')
    for key in keys:
        validate_utf8(raw[key], f'{what} {key}')


def commit_id(value, what):
    if value and not COMMIT_ID.fullmatch(value):
        raise Failed(f'{what}: commit must be a full literal object ID or empty')


def fixed_history(item):
    return bool(item and item['closed'] and item['decision'].get('closure') == 'fixed')


def since(state, feature):
    """Whether the record's mode and format have a feature of FEATURE_FORMATS."""
    first = FEATURE_FORMATS[feature].get(state.get('mode'))
    return first is not None and state.get('format', 0) >= first


def merge_policy(state):
    """Whether the record uses the merge-verdict closure and accepted-risk policy."""
    return since(state, 'merge')


def prerequisite_required(state):
    """Whether this record's verified items carry unresolved_prerequisite."""
    return since(state, 'prerequisite')


def prerequisite_problems(items):
    """Items whose named prerequisite disagrees with their check, or blocked items closed
    fixed/refuted. Only registered IDs are named, after coverage has been checked."""
    problems = []
    for item in items:
        if bool(item[PREREQUISITE].strip()) != (item['check'] == 'blocked'):
            problems.append(f'ID {item["id"]}: unresolved_prerequisite must be named exactly when check is blocked')
        elif item['check'] == 'blocked' and item.get('closure') in ('fixed', 'refuted'):
            problems.append(f'ID {item["id"]}: a blocked check cannot support fixed or refuted')
    return problems


def closures_for(state):
    """Archives before non-blocking keep the legacy set of withdrawal closures."""
    return CLOSURES if merge_policy(state) else LEGACY_CLOSURES


CONTRADICTION = 'ID {}: withdraw needs a closure; retain needs empty closure'


def resolution_problems(items, registry, history, closures=CLOSURES):
    problems, links = [], {}
    ids = {c['id'] for c in registry}
    past = by_root(history)
    for item in items:
        if not all(isinstance(item.get(k), str) for k in RELATION_KEYS):
            problems.append('closure and relationship targets must be strings')
            continue
        id_, closure, target, recurrence = (item[k] for k in ('id', *RELATION_KEYS))
        if (item['disposition'] == 'withdraw' and closure not in closures) \
                or (item['disposition'] == 'retain' and closure != ''):
            problems.append(CONTRADICTION.format(id_))
        if (closure == 'duplicate') != bool(target) or target and (target not in ids or target == id_):
            problems.append(f'ID {id_}: duplicate closure needs another active duplicate_of ID, otherwise empty')
        if recurrence and not fixed_history(past.get(recurrence)):
            problems.append(f'ID {id_}: recurrence_of must name a known fixed historical root')
        links[id_] = target
    for id_ in links:
        visited, current = set(), id_
        while current in links and links[current]:
            if current in visited:
                problems.append(f'ID {id_}: duplicate cycle')
                break
            visited.add(current)
            current = links[current]
    return problems


def contradicts(item, closures):
    """A disposition its own closure contradicts: withdrawn without a closure, or retained with a
    supported one. An unsupported value is a bad value, not a contradiction."""
    closure = item.get('closure')
    return (item.get('disposition') == 'withdraw' and closure == '') \
        or (item.get('disposition') == 'retain' and closure in closures)


def resolution_failure(prefix, problems, items, closures=CLOSURES):
    """The rejection for resolution problems; typed only when every one is a contradiction."""
    contradictions = {CONTRADICTION.format(i.get('id')) for i in items
                      if isinstance(i, dict) and contradicts(i, closures)}
    kind = ClosureDisposition if problems and set(problems) <= contradictions else Failed
    return kind(prefix + '; '.join(problems))


def structured_decisions(state):
    return since(state, 'structured')


def combined(prerequisite, resolution):
    """One rejection for an answer's semantic problems. A kind found alone keeps its own (possibly
    typed) error; both together are generic, carrying both errors as parts so that each one's
    hint is sent and neither validator order masks the other."""
    if prerequisite is None or resolution is None:
        return prerequisite or resolution
    mixed = Failed(f'{prerequisite}; {resolution}')
    mixed.parts = [prerequisite, resolution]
    return mixed


def check_review_answer(answer, state, ids, registry, history):
    """Every acceptance check a candidate round makes on the answer itself; the replay corpus shares it."""
    prerequisite = answer_prerequisite(answer, state, ids)
    resolution = None
    if structured_decisions(state):
        problems = resolution_problems(answer['items'], registry, history, closures_for(state))
        if problems:
            resolution = resolution_failure('invalid closure/relationships: ', problems, answer['items'],
                                            closures_for(state))
    error = combined(prerequisite, resolution)
    if error is not None:
        raise error


def check_answer(answer, state, ids):
    """The answer exactly as ANSWER declares it, for this revision, deciding every
    registered ID once; its additions are checked one by one in additions()."""
    error = answer_prerequisite(answer, state, ids)
    if error is not None:
        raise error


def answer_prerequisite(answer, state, ids):
    """check_answer's shape, field and coverage checks, which raise; then the prerequisite
    mismatch, returned (or None) so that it can be classified with the resolution problems."""
    counterpart = state['with']

    def bad(why):
        return Failed(f'{counterpart} returned an invalid answer ({why})')
    if not isinstance(answer, dict) or set(answer) != set(ANSWER['required']):
        raise bad('not JSON with exactly the keys ' + ', '.join(ANSWER['required']))
    if type(answer['revision']) is not int or not isinstance(answer['proposal_sha'], str):
        raise bad('revision or proposal_sha type')
    if (answer['revision'], answer['proposal_sha']) != (state['revision'], state['plan_sha']):
        raise bad(f'it answered revision {answer["revision"]} ({answer["proposal_sha"][:12]}), not '
                  f'{state["revision"]} ({state["plan_sha"][:12]})')
    if not isinstance(answer['items'], list) or not isinstance(answer['additions'], list):
        raise bad('items or additions is not a list')
    keys = RESPOND_VERIFY_KEYS if state.get('mode') == 'respond' else \
        VERIFY_KEYS if state.get('verify') else ANSWER_KEYS
    if structured_decisions(state) and state.get('mode') != 'respond':
        keys = (*keys, *RELATION_KEYS)
    prerequisite = 'check' in keys and prerequisite_required(state)
    if prerequisite:
        keys = (*keys, PREREQUISITE)
    for item in answer['items']:
        if not isinstance(item, dict) or set(item) != set(keys) \
                or not all(isinstance(item[k], str) for k in keys):
            raise bad('item keys or types')
        if item['disposition'] not in DISPOSITIONS or item['wording'] not in WORDING:
            raise bad(f'item {item["id"]!r}: disposition or wording')
        if state.get('verify') and item['check'] not in CHECKS:
            raise bad(f'item {item["id"]!r}: check must be executed, static or blocked')
    missing, extra = coverage((i['id'] for i in answer['items']), ids)
    if missing or extra:
        raise bad(f'not every registered ID exactly once: missing {missing}, unknown or repeated {extra}')
    problems = prerequisite_problems(answer['items']) if prerequisite else []
    if problems:
        return PrerequisiteMismatch(f'{counterpart} returned an invalid answer ({"; ".join(problems)})')
    return None


def judge(proposal, answer, verify=False, observed=False):
    """{id: decisions and status} for one valid answer. Incomplete: the counterpart left a
    reason or evidence blank. Disputed: the dispositions differ. Wording: both retain and
    the counterpart objects to the thread's text."""
    theirs = {i['id']: i for i in answer['items']}
    rows = {}
    for mine in decisions(proposal):
        other = theirs[mine['id']]
        if not (other['reason'].strip() and other['evidence'].strip()):
            status = 'incomplete'
        elif other['disposition'] != mine['disposition']:
            status = 'disputed'
        elif mine['disposition'] == 'retain' and other['wording'] != 'approve':
            status = 'wording'
        else:
            status = 'agreed'
        responding = 'closure' in mine
        if responding and status == 'agreed' and any(mine[k] != other[k] for k in RELATION_KEYS):
            status = 'disputed'
        limitation = ''
        if verify:
            if other['check'] == 'executed' and not observed:
                limitation = 'executed claimed without recognized completed command in cumulative history'
            if other['check'] == 'blocked' and not (
                    mine['disposition'] == other['disposition'] == 'retain'
                    and mine['thread']['tag'] == 'discuss' and other['wording'] == 'approve'):
                limitation = 'blocked check requires both retain, a discuss thread and approved limitation wording'
            if limitation:
                status = 'incomplete'
        rows[mine['id']] = {'driver': mine['disposition'], 'driver_reason': mine['reason'],
                            'driver_evidence': mine['evidence'], 'counterpart': other['disposition'],
                            'reason': other['reason'], 'evidence': other['evidence'], 'wording': other['wording'],
                            'suggestion': other['suggestion'], 'status': status}
        if verify:
            rows[mine['id']].update(check=other['check'], limitation=limitation)
        if responding:
            rows[mine['id']].update({k: other[k] for k in RELATION_KEYS})
            rows[mine['id']].update({'driver_' + k: mine[k] for k in RELATION_KEYS})
    return rows


def validate_assessment(answer, ids, prerequisite=True):
    error = assessment_prerequisite(answer, ids, prerequisite)
    if error is not None:
        raise error


def check_assessment(answer, ids, prerequisite, registry, history, closures):
    """Every acceptance check on an assessment's items: shape and coverage raise first, then the
    prerequisite and resolution problems are classified together (combined)."""
    mismatch = assessment_prerequisite(answer, ids, prerequisite)
    problems = resolution_problems(answer['items'], registry, history, closures)
    resolution = resolution_failure('invalid assessment: ', problems, answer['items'], closures) if problems else None
    error = combined(mismatch, resolution)
    if error is not None:
        raise error


def assessment_prerequisite(answer, ids, prerequisite=True):
    """validate_assessment's shape and coverage checks, which raise; then the prerequisite
    mismatch, returned (or None)."""
    if not isinstance(answer, dict) or set(answer) != {'items', 'additions'} \
            or not isinstance(answer['items'], list) or not isinstance(answer['additions'], list):
        raise Failed('invalid assessment: expected items and additions lists')
    keys = (*ASSESS_KEYS, PREREQUISITE) if prerequisite else ASSESS_KEYS
    for item in answer['items']:
        string_fields(item, keys, 'assessment item')
        if item['disposition'] not in DISPOSITIONS or item['check'] not in CHECKS \
                or not item['reason'].strip() or not item['evidence'].strip():
            raise Failed('invalid assessment: disposition, check, reason or evidence')
    missing, extra = coverage((i['id'] for i in answer['items']), ids)
    if missing or extra:
        raise Failed(f'invalid assessment: missing {missing}, unknown or repeated {extra}')
    problems = prerequisite_problems(answer['items']) if prerequisite else []
    if problems:
        return PrerequisiteMismatch('invalid assessment: ' + '; '.join(problems))
    return None


def decisions(proposal):
    return sorted(proposal['items'], key=lambda i: int(i['id']))


def last_items(state):
    """{id: both sides' decisions} as of the last valid round."""
    return state['last']['items'] if state['last'] else {}
