"""Protocol boundary for the consensus CLI."""
from collections import Counter

from .config import (
    ANSWER, ANSWER_KEYS, ASSESS_KEYS, CANDIDATE_MODES, CHECKS, CLOSURES, COMMIT_ID, DISPOSITIONS,
    FEATURE_FORMATS, ITEM, ITEM_KEYS, LEGACY_CLOSURES, POSITIONS, PREREQUISITE, RELATION_KEYS,
    RESPOND_VERIFY_KEYS, STATIC_CHECKS, VERDICT, VERIFY_KEYS, WORDING, static_respond,
)
from .errors import ClosureDisposition, Failed, PrerequisiteMismatch, Rejected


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
    def bad(why, code):
        return Rejected(f'{counterpart} returned an invalid verdict ({why})', code)
    if not isinstance(verdict, dict) or set(verdict) != set(VERDICT['required']):
        raise bad('top-level keys', 'shape')
    if type(verdict['revision']) is not int:
        raise bad('revision is not an integer', 'revision')
    if verdict['revision'] != revision:
        raise Rejected(f'{counterpart} answered revision {verdict["revision"]}, not {revision}', 'revision')
    if verdict['verdict'] not in VERDICT['properties']['verdict']['enum']:
        raise bad('verdict', 'shape')
    if not isinstance(verdict['items'], list):
        raise bad('items is not a list', 'shape')
    for item in verdict['items']:
        if not isinstance(item, dict) or set(item) != ITEM_KEYS:
            raise bad('item keys', 'fields')
        if not all(isinstance(item[k], str) for k in ITEM_KEYS - {'position'}) or item['position'] not in POSITIONS:
            raise bad(f'item {item["id"]!r} fields', 'fields')
    missing, extra = coverage((i['id'] for i in verdict['items'] if i['position'] != 'add'), ids)
    if missing or extra:
        raise Rejected(f'{counterpart} did not answer each plan item exactly once: missing {missing}, '
                       f'unknown or repeated {extra}', 'coverage')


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


def checks_required(state):
    return bool(state.get('verify')) or static_respond(state)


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
    """Resolution diagnostics paired with their retry codes."""
    problems, links = [], {}
    ids = {c['id'] for c in registry}
    past = by_root(history)
    for item in items:
        if not all(isinstance(item.get(k), str) for k in RELATION_KEYS):
            problems.append(('closure', 'closure and relationship targets must be strings'))
            continue
        id_, closure, target, recurrence = (item[k] for k in ('id', *RELATION_KEYS))
        if (item['disposition'] == 'withdraw' and closure not in closures) \
                or (item['disposition'] == 'retain' and closure != ''):
            code = 'closure-disposition' if contradicts(item, closures) else 'closure'
            problems.append((code, CONTRADICTION.format(id_)))
        if (closure == 'duplicate') != bool(target) or target and (target not in ids or target == id_):
            problems.append(('closure', f'ID {id_}: duplicate closure needs another active duplicate_of ID, '
                                        'otherwise empty'))
        if recurrence and not fixed_history(past.get(recurrence)):
            problems.append(('recurrence', f'ID {id_}: recurrence_of must name a known fixed historical root'))
        links[id_] = target
    for id_ in links:
        visited, current = set(), id_
        while current in links and links[current]:
            if current in visited:
                problems.append(('closure', f'ID {id_}: duplicate cycle'))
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


def resolution_failure(prefix, problems):
    """Keep the single-defect closure code only for pure disposition contradictions."""
    codes = {code for code, _ in problems}
    message = prefix + '; '.join(problem for _, problem in problems)
    if codes == {'closure-disposition'}:
        return ClosureDisposition(message)
    if 'closure-disposition' in codes:
        codes.remove('closure-disposition')
        codes.add('closure')
    return Rejected(message, *sorted(codes))


def structured_decisions(state):
    return since(state, 'structured')


def combined(*errors):
    """Keep a single error's type, or carry every problem in a mixed rejection."""
    parts = [error for error in errors if error is not None]
    if len(parts) < 2:
        return parts[0] if parts else None
    mixed = Failed('; '.join(map(str, parts)))
    mixed.parts = parts
    return mixed


def check_review_answer(answer, state, ids, registry, history):
    """Every acceptance check a candidate round makes on the answer itself; the replay corpus shares it."""
    prerequisite = answer_prerequisite(answer, state, ids)
    resolution = None
    if structured_decisions(state):
        problems = resolution_problems(answer['items'], registry, history, closures_for(state))
        if problems:
            resolution = resolution_failure('invalid closure/relationships: ', problems)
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

    def bad(why, code):
        return Rejected(f'{counterpart} returned an invalid answer ({why})', code)
    if not isinstance(answer, dict) or set(answer) != set(ANSWER['required']):
        raise bad('not JSON with exactly the keys ' + ', '.join(ANSWER['required']), 'shape')
    if type(answer['revision']) is not int or not isinstance(answer['proposal_sha'], str):
        raise bad('revision or proposal_sha type', 'revision')
    if (answer['revision'], answer['proposal_sha']) != (state['revision'], state['plan_sha']):
        raise bad(f'it answered revision {answer["revision"]} ({answer["proposal_sha"][:12]}), not '
                  f'{state["revision"]} ({state["plan_sha"][:12]})', 'revision')
    if not isinstance(answer['items'], list) or not isinstance(answer['additions'], list):
        raise bad('items or additions is not a list', 'shape')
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
            raise bad('item keys or types', 'fields')
        if item['disposition'] not in DISPOSITIONS or item['wording'] not in WORDING:
            raise bad(f'item {item["id"]!r}: disposition or wording', 'fields')
        if static_respond(state) and item['check'] not in STATIC_CHECKS:
            raise bad(f'item {item["id"]!r}: static-only check must be static or blocked', 'static-check')
        if state.get('verify') and item['check'] not in CHECKS:
            raise bad(f'item {item["id"]!r}: check must be executed, static or blocked', 'fields')
    missing, extra = coverage((i['id'] for i in answer['items']), ids)
    if missing or extra:
        raise bad(f'not every registered ID exactly once: missing {missing}, unknown or repeated {extra}', 'coverage')
    problems = prerequisite_problems(answer['items']) if prerequisite else []
    if problems:
        return PrerequisiteMismatch(f'{counterpart} returned an invalid answer ({"; ".join(problems)})')
    return None


def judge(proposal, answer, checks=False, observed=False):
    """{id: decisions and status} for one valid answer. Incomplete: the counterpart left a
    reason or evidence blank. Disputed: the dispositions differ. Wording: both retain and
    the counterpart objects to the thread's text. checks: items carry a check field."""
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
        if checks:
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
        if checks:
            rows[mine['id']].update(check=other['check'], limitation=limitation)
            if other.get(PREREQUISITE):
                rows[mine['id']][PREREQUISITE] = other[PREREQUISITE]
        if responding:
            rows[mine['id']].update({k: other[k] for k in RELATION_KEYS})
            rows[mine['id']].update({'driver_' + k: mine[k] for k in RELATION_KEYS})
    return rows


def validate_assessment(answer, ids, prerequisite=True):
    error = assessment_prerequisite(answer, ids, prerequisite)
    if error is not None:
        raise error


def check_assessment(answer, ids, prerequisite, registry, history, closures, observed, *, static=False):
    """Validate shape and coverage before collecting all three kinds of semantic problems."""
    mismatch = assessment_prerequisite(answer, ids, prerequisite)
    problems = resolution_problems(answer['items'], registry, history, closures)
    resolution = resolution_failure('invalid assessment: ', problems) if problems else None
    execution = None
    if any(item['check'] == 'executed' for item in answer['items']):
        if static:
            execution = Rejected('invalid assessment: static-only check must be static or blocked', 'static-check')
        elif not observed():
            execution = Rejected('invalid assessment: executed claimed without recognized completed command', 'executed')
    error = combined(mismatch, resolution, execution)
    if error is not None:
        raise error


def assessment_prerequisite(answer, ids, prerequisite=True):
    """validate_assessment's shape and coverage checks, which raise; then the prerequisite
    mismatch, returned (or None)."""
    if not isinstance(answer, dict) or set(answer) != {'items', 'additions'} \
            or not isinstance(answer['items'], list) or not isinstance(answer['additions'], list):
        raise Rejected('invalid assessment: expected items and additions lists', 'shape')
    keys = (*ASSESS_KEYS, PREREQUISITE) if prerequisite else ASSESS_KEYS
    for item in answer['items']:
        try:
            string_fields(item, keys, 'assessment item')
        except Failed as error:
            raise Rejected(str(error), 'fields') from None
        if item['disposition'] not in DISPOSITIONS or item['check'] not in CHECKS \
                or not item['reason'].strip() or not item['evidence'].strip():
            raise Rejected('invalid assessment: disposition, check, reason or evidence', 'fields')
    missing, extra = coverage((i['id'] for i in answer['items']), ids)
    if missing or extra:
        raise Rejected(f'invalid assessment: missing {missing}, unknown or repeated {extra}', 'coverage')
    problems = prerequisite_problems(answer['items']) if prerequisite else []
    if problems:
        return PrerequisiteMismatch('invalid assessment: ' + '; '.join(problems))
    return None


def decisions(proposal):
    return sorted(proposal['items'], key=lambda i: int(i['id']))


def last_items(state):
    """{id: both sides' decisions} as of the last valid round."""
    return state['last']['items'] if state['last'] else {}
