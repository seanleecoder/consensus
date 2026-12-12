"""Check a Grok draft answer before it is sent: python3 -I -B grok_check.py SPEC < draft.json

SPEC is the turn's answer-spec.json, written by consensus into the turn's read-only staging
directory. The draft is judged with the engine's own schema and protocol checks. This takes
no run lock and reads no run state (not RUN/lock, proposal.json or initial-proposal.json),
so it cannot deadlock on the turn that runs it. Exit 0: the draft passes these checks; the
engine still re-checks everything, including additions, locations and executed claims.
"""
from pathlib import Path
import json
import sys

# -I excludes the script's directory; load only this checkout's package, like consult.py.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from consensus_core import protocol  # noqa: E402
from consensus_core.grok import answer_json  # noqa: E402  (the engine's own fence rule)
from consensus_core.config import static_respond  # noqa: E402
from consensus_core.errors import Failed  # noqa: E402

TYPES = {'object': dict, 'array': list, 'string': str, 'boolean': bool}


def schema_problems(value, schema, where='answer'):
    """The draft against the subset of JSON Schema the answer schemas use."""
    kind = schema.get('type')
    if kind == 'integer':
        if type(value) is not int:
            return [f'{where} must be an integer']
    elif kind in TYPES and not isinstance(value, TYPES[kind]):
        return [f'{where} must be a JSON {kind}']
    if 'enum' in schema and value not in schema['enum']:
        return [f'{where} must be one of {schema["enum"]}']
    problems = []
    if kind == 'object':
        properties = schema.get('properties', {})
        missing = [key for key in schema.get('required', []) if key not in value]
        if missing:
            problems.append(f'{where} is missing {missing}')
        if schema.get('additionalProperties') is False:
            extra = sorted(key for key in value if key not in properties)
            if extra:
                problems.append(f'{where} has keys the schema does not allow: {extra}')
        for key, sub in properties.items():
            if key in value:
                problems += schema_problems(value[key], sub, f'{where}.{key}')
    elif kind == 'array' and 'items' in schema:
        for n, item in enumerate(value):
            problems += schema_problems(item, schema['items'], f'{where}[{n}]')
    return problems


def check(spec, text):
    """Problems with the draft, [] when it passes."""
    try:
        answer = json.loads(answer_json(text))
    except ValueError as error:
        return [f'not a single JSON object ({error}); reply with the JSON object only']
    if not isinstance(answer, dict):
        return ['not a JSON object']
    problems = schema_problems(answer, spec['schema'])
    if problems:
        return problems
    state = {**spec['state'], 'with': spec.get('counterpart', 'grok')}
    ids = spec.get('ids', [])
    registry = [{'id': id_} for id_ in ids]
    history = spec.get('history', [])
    try:
        if spec['kind'] == 'review':
            protocol.check_review_answer(answer, state, ids, registry, history)
        elif spec['kind'] == 'assessment':
            protocol.check_assessment(answer, ids, protocol.prerequisite_required(state), registry, history,
                                      protocol.closures_for(state), lambda: True, static=static_respond(state))
    except Failed as error:
        parts = getattr(error, 'parts', None) or [error]
        return [str(part) for part in parts]
    return []


def main(argv):
    if len(argv) != 2:
        print('usage: python3 -I -B grok_check.py ANSWER_SPEC < draft.json', file=sys.stderr)
        return 2
    try:
        spec = json.loads(Path(argv[1]).read_text())
    except (OSError, ValueError) as error:
        print(f'grok_check: cannot read {argv[1]}: {error}', file=sys.stderr)
        return 2
    problems = check(spec, sys.stdin.read())
    if problems:
        print('grok_check: fix the draft:\n' + '\n'.join(f'- {problem}' for problem in problems))
        return 1
    print('grok_check: the draft passes the schema and protocol checks. The engine still checks additions, '
          'locations and executed claims.')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
