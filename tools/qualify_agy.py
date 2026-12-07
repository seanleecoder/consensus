"""Verify an installed Antigravity build with Consensus's native Termux gates."""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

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


def unqualified_workflows(agy, runner):
    missing = {}
    for scope in agy_qualifications.WORKFLOWS:
        try:
            agy_qualifications.require_qualification(agy, runner, scope)
        except Failed as error:
            missing[scope] = error
    return missing


def check_status(agy, runner, missing=None):
    if missing is None:
        missing = unqualified_workflows(agy, runner)
    version = f'agy {agy["version"]} ({agy["sha256"][:12]})'
    if not missing:
        print(f'{version} is qualified for all three native Termux verification workflows.')
        return 0
    ready = [scope for scope in agy_qualifications.WORKFLOWS if scope not in missing]
    if ready:
        print(f'{version} is qualified for: {", ".join(ready)}.')
    print(f'{version} needs qualification for: {", ".join(missing)}.', file=sys.stderr)
    print(f'Run {agy_qualifications.qualify_command()}', file=sys.stderr)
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
    result = procgroup.run(cmd, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                           timeout=timeout + 30, grace=8,
                           signals=(signal.SIGINT, signal.SIGTERM, signal.SIGHUP))
    return result.returncode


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
    if (not isinstance(summary, dict) or set(summary) != {'required', 'passed', 'model', 'status', 'details'}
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


def qualify_scope(root, attempt, stage, required, snapshot, timeout):
    agy, runner, contract, model = snapshot
    evidence = attempt / stage
    log = evidence / 'gate.log'
    try:
        code = run_stage(stage, evidence, timeout=timeout)
        if not stage_passed(evidence, required, agy, model, code):
            print(f'Antigravity {stage} gates did not all pass. See {log}', file=sys.stderr)
            return False
        if stage == READ_ONLY:
            record, key = evidence / 'summary.json', {}
        else:
            record = evidence / f'termux-{stage}.json'
            data = read_evidence(record)
            if (not isinstance(data, dict) or data.get('agy') != agy or data.get('runner') != runner
                    or 'model' not in data or data['model'] != model or data.get('workflow') != stage):
                raise Failed('Termux gate tested a different runtime, model selection or workflow')
            key = {'runner': runner, 'scope': stage}
        require_unchanged(snapshot)
        agy_qualifications.protect_attempt(attempt)
        agy_qualifications.save_local(root, contract, agy, record, model, **key)
    except (Failed, OSError, subprocess.TimeoutExpired, procgroup.CleanupError) as error:
        raise Failed(f'Antigravity {stage} qualification failed: {error}. See {log}') from None
    return True


def current_identity():
    return (antigravity.antigravity_runtime(), agy_probes.identity(),
            agy_qualifications.contract_digest(), agy_qualifications.selected_model())


def require_unchanged(expected):
    if current_identity() != expected:
        raise Failed('Antigravity, the Termux runner, the gate sources or the model selection changed during qualification. '
                     'Rerun the qualifier.')


def qualify(root):
    agy, runner, contract, model = snapshot = current_identity()
    local_scopes = [scope for scope in agy_qualifications.WORKFLOWS
                    if not agy_qualifications.built_in_scope(agy, runner, scope)]
    if not local_scopes:
        return check_status(agy, runner, {})
    shared = agy_qualifications.load_local(root, contract, agy, model)
    missing = [scope for scope in local_scopes
               if not agy_qualifications.load_local(root, contract, agy, model, runner=runner, scope=scope)]
    if shared and not missing:
        return check_status(agy, runner, {})

    # Import the test definitions only for a qualification job.
    from tests.test_antigravity_gates import qualification_cases
    cases = qualification_cases()
    attempt = agy_qualifications.new_attempt(root)
    try:
        if shared:
            print('Reusing the matching read-only Antigravity qualification.', flush=True)
        elif not qualify_scope(root, attempt, READ_ONLY, cases[READ_ONLY], snapshot, GATE_TIMEOUT):
            return check_status(agy, runner)

        deadline = time.monotonic() + GATE_TIMEOUT
        for scope in missing:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Failed(f'Antigravity Termux time budget exhausted before the {scope} gate')
            qualify_scope(root, attempt, scope, cases[scope], snapshot, remaining)
    except Failed:
        check_status(agy, runner)
        raise
    finally:
        agy_qualifications.prune_attempts(root)
    return check_status(agy, runner)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='check the installed build without running live gates')
    args = parser.parse_args(argv)
    try:
        agy, runner = antigravity.antigravity_runtime(), agy_probes.identity()
        missing = unqualified_workflows(agy, runner)
        if args.check or not missing:
            return check_status(agy, runner, missing)
        with agy_qualifications.job_lock() as root:
            return qualify(root)
    except (Failed, OSError, RuntimeError, ValueError, procgroup.CleanupError, subprocess.TimeoutExpired) as error:
        print(f'qualify-agy: {error}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('qualify-agy: interrupted', file=sys.stderr)
        return 130


if __name__ == '__main__':
    raise SystemExit(main())
