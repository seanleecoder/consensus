"""Verify an installed Antigravity build with Consensus's native Termux gates."""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from consensus_core import agent_check, agy_probes, agy_qualifications, antigravity  # noqa: E402
from consensus_core.errors import Failed  # noqa: E402
import procgroup  # noqa: E402

GATE_TIMEOUT = 5400
READ_ONLY = 'read-only'
LAUNCH = """\
import sys
sys.path.insert(0, sys.argv[1])
from tests.test_antigravity_gates import run_qualification
raise SystemExit(run_qualification(*sys.argv[2:]))
"""


def unqualified_workflows(agy, runner, scopes):
    missing = {}
    for scope in scopes:
        try:
            agy_qualifications.require_qualification(agy, runner, scope)
        except Failed as error:
            missing[scope] = error
    return missing


def check_status(agy, runner, scopes, missing=None):
    if missing is None:
        missing = unqualified_workflows(agy, runner, scopes)
    version = f'agy {agy["version"]} ({agy["sha256"][:12]})'
    ready = [scope for scope in scopes if scope not in missing]
    if len(ready) == len(agy_qualifications.WORKFLOWS):
        print(f'{version} is qualified for all three native Termux verification workflows.')
    elif ready:
        print(f'{version} is qualified for: {", ".join(ready)}.')
    if not missing:
        return 0
    print(f'{version} needs qualification for: {", ".join(missing)}.', file=sys.stderr)
    print(f'Run {agy_qualifications.qualify_command(missing)}', file=sys.stderr)
    local_issues = (str(error) for error in missing.values()
                    if isinstance(error, agy_qualifications.LocalQualificationError))
    for issue in dict.fromkeys(local_issues):
        print(issue, file=sys.stderr)
    return 1


def run_stage(stage, evidence, *, timeout):
    from tests.test_antigravity_gates import QUALIFICATION_EXIT

    evidence.mkdir(mode=0o700)
    log = evidence / 'gate.log'
    print(f'Running {stage} Antigravity gates. Log: {log}', flush=True)
    python = [sys.executable, '-I', '-B']
    cmd = [*python, str(agent_check.LINK / 'run-check.py'),
           '--blocked-exit', str(QUALIFICATION_EXIT['blocked']), '--log', str(log),
           '--timeout', str(timeout), '--', *python, '-c', LAUNCH, str(ROOT), stage, str(evidence)]
    env = {**os.environ, 'CONSENSUS_AGY': '1', 'CONSENSUS_AGY_VERIFY': '1',
           'AGY_CLI_DISABLE_AUTO_UPDATE': 'true'}
    started = time.monotonic()
    try:
        result = procgroup.run(cmd, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                               timeout=timeout + 30, grace=8,
                               signals=(signal.SIGINT, signal.SIGTERM, signal.SIGHUP))
        return result.returncode
    finally:
        seconds = time.monotonic() - started
        print(f'{stage} elapsed {seconds:.1f}s including agent-check.', flush=True)


def read_evidence(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        raise Failed(f'cannot read Antigravity gate evidence at {path}: {error}') from None


def stage_passed(evidence, required, agy, model, code):
    from tests.test_antigravity_gates import QUALIFICATION_EXIT

    try:
        summary = read_evidence(evidence / 'summary.json')
    except Failed as error:
        raise Failed(f'wrapper exit {code} without readable gate results ({error})') from None
    if (not required or not isinstance(summary, dict)
            or set(summary) != {'required', 'passed', 'model', 'status', 'details'}
            or summary['required'] != list(required) or not isinstance(summary['passed'], list)
            or not all(isinstance(case, str) and case in required for case in summary['passed'])
            or len(set(summary['passed'])) != len(summary['passed'])
            or not isinstance(summary['status'], str) or summary['status'] not in QUALIFICATION_EXIT
            or not isinstance(summary['details'], list)
            or not all(isinstance(detail, str) for detail in summary['details'])):
        raise Failed('invalid Antigravity gate summary')
    if summary['model'] != model:
        raise Failed('Antigravity gate tested a different model selection')
    status = summary['status']
    full_pass = len(summary['passed']) == len(required)
    if (status == 'passed' and not full_pass) or (status == 'gate-failed' and full_pass):
        raise Failed('Antigravity gate status contradicts its reported passes')
    expected = QUALIFICATION_EXIT[status]
    passes = ', '.join(summary['passed']) or 'none'
    if code != expected:
        raise Failed(f'wrapper exit {code} after gate exit {expected}. Reported passes: {passes}')
    if status in ('suite-error', 'blocked'):
        reason = 'suite setup, execution or teardown failed' if status == 'suite-error' else 'qualification blocked'
        details = ', '.join(summary['details']) or 'see gate log'
        raise Failed(f'{reason} (exit {code}, {details}). Reported passes: {passes}')
    if read_evidence(evidence / 'runtime.json') != agy:
        raise Failed('Antigravity gate tested a different executable')
    return status == 'passed'


def qualify_scope(root, attempt, stage, required, snapshot, timeout, *, publish):
    agy, runner, contract, verified, model = snapshot
    evidence = attempt / stage
    log = evidence / 'gate.log'
    try:
        code = run_stage(stage, evidence, timeout=timeout)
        if not stage_passed(evidence, required, agy, model, code):
            print(f'Antigravity {stage} gates did not all pass. See {log}', file=sys.stderr)
            return False
        if stage in (READ_ONLY, 'compact-read-only'):
            record, key = evidence / 'summary.json', {}
        else:
            record = evidence / f'termux-{stage}.json'
            data = read_evidence(record)
            if (not isinstance(data, dict) or data.get('agy') != agy or data.get('runner') != runner
                    or 'model' not in data or data['model'] != model or data.get('workflow') != stage):
                raise Failed('Termux gate tested a different runtime, model selection or workflow')
            key = {'runner': runner, 'scope': stage}
            contract = verified
        require_unchanged(snapshot)
        if publish:
            agy_qualifications.protect_attempt(attempt)
            agy_qualifications.save_local(root, contract, agy, record, model, **key)
    except (Failed, OSError, subprocess.TimeoutExpired, procgroup.CleanupError) as error:
        raise Failed(f'Antigravity {stage} qualification failed: {error}. See {log}') from None
    return True


class GateIdentity(NamedTuple):
    agy: dict
    runner: dict
    shared_contract: str
    workflow_contract: str
    model: str | None


def current_identity():
    contract = agy_qualifications.contract_digest()
    return GateIdentity(antigravity.antigravity_runtime(), agy_probes.identity(), contract,
                        agy_qualifications.workflow_contract(contract), agy_qualifications.selected_model())


def require_unchanged(expected):
    if current_identity() != expected:
        raise Failed('Antigravity, the Termux runner, the gate sources or the model selection changed during qualification. '
                     'Rerun the qualifier.')


def run_gates(root, snapshot, shared, missing, pilot):
    from tests.test_antigravity_gates import qualification_cases

    cases = qualification_cases()
    attempt = agy_qualifications.new_attempt(root)
    stage = 'compact-read-only' if pilot == 'compact' else READ_ONLY
    if pilot:
        print(f'Running {pilot} pilot without publishing qualifications. Evidence: {attempt}', flush=True)
        (attempt / 'pilot.json').write_text(json.dumps({
            'profile': pilot, 'workflows': missing, **snapshot._asdict(),
        }) + '\n')
    try:
        if shared:
            print('Reusing the matching read-only Antigravity qualification.', flush=True)
        elif not qualify_scope(root, attempt, stage, cases[stage], snapshot, GATE_TIMEOUT, publish=not pilot):
            return False

        passed = True
        deadline = time.monotonic() + GATE_TIMEOUT
        for scope in missing:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Failed(f'Antigravity Termux time budget exhausted before the {scope} gate')
            if not qualify_scope(root, attempt, scope, cases[scope], snapshot, remaining, publish=not pilot):
                passed = False
        return passed
    finally:
        agy_qualifications.prune_attempts(root)


def qualify(root, scopes, pilot):
    agy, runner, contract, verified, model = snapshot = current_identity()
    local_scopes = [scope for scope in scopes
                    if not agy_qualifications.built_in_scope(agy, runner, scope)]
    if not local_scopes and not pilot:
        return check_status(agy, runner, scopes, {})
    shared = agy_qualifications.load_local(root, contract, agy, model)
    missing = [scope for scope in local_scopes
               if not agy_qualifications.load_local(root, verified, agy, model, runner=runner, scope=scope)]
    if pilot:
        return 0 if run_gates(root, snapshot, False, scopes, pilot) else 1
    if shared and not missing:
        return check_status(agy, runner, scopes, {})
    try:
        run_gates(root, snapshot, shared, missing, None)
    except Failed:
        check_status(agy, runner, scopes)
        raise
    return check_status(agy, runner, scopes)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--pilot', choices=('compact', 'full'),
                      help='measure a fresh billed suite without saving qualification receipts')
    mode.add_argument('--check', action='store_true', help='check the installed build without running live gates')
    parser.add_argument('--workflow', action='append', choices=agy_qualifications.WORKFLOWS,
                        help='check or qualify only this workflow (repeatable, default: all)')
    args = parser.parse_args(argv)
    scopes = tuple(dict.fromkeys(args.workflow or agy_qualifications.WORKFLOWS))
    try:
        agy, runner = antigravity.antigravity_runtime(), agy_probes.identity()
        missing = unqualified_workflows(agy, runner, scopes)
        if args.check or (not missing and not args.pilot):
            return check_status(agy, runner, scopes, missing)
        with agy_qualifications.job_lock() as root:
            return qualify(root, scopes, args.pilot)
    except (Failed, OSError, RuntimeError, ValueError, procgroup.CleanupError, subprocess.TimeoutExpired) as error:
        print(f'qualify-agy: {error}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('qualify-agy: interrupted', file=sys.stderr)
        return 130


if __name__ == '__main__':
    raise SystemExit(main())
