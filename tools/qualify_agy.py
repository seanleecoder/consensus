"""Verify an installed Antigravity build with Consensus's native Termux gates."""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from consensus_core import agent_check, agy_probes, agy_qualifications, antigravity, config  # noqa: E402
from consensus_core.errors import Failed  # noqa: E402
import procgroup  # noqa: E402

GATE_TIMEOUT = 5400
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
    print(f'{version} needs qualification for: {", ".join(missing)}.', file=sys.stderr)
    print(f'Run {agy_qualifications.qualify_command()}', file=sys.stderr)
    local_issues = (str(error) for error in missing.values()
                    if isinstance(error, agy_qualifications.LocalQualificationError))
    for issue in dict.fromkeys(local_issues):
        print(issue, file=sys.stderr)
    return 1


def run_stage(stage, evidence):
    evidence.mkdir(mode=0o700)
    log = evidence / 'gate.log'
    print(f'Running {stage} Antigravity gates. Log: {log}', flush=True)
    python = [sys.executable, '-I', '-B']
    cmd = [*python, str(agent_check.LINK / 'run-check.py'), '--log', str(log),
           '--timeout', str(GATE_TIMEOUT), '--', *python, '-c', LAUNCH, str(ROOT), stage, str(evidence)]
    env = {**os.environ, 'CONSENSUS_AGY': '1', 'CONSENSUS_AGY_VERIFY': '1',
           'AGY_CLI_DISABLE_AUTO_UPDATE': 'true'}
    result = procgroup.run(cmd, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                           timeout=GATE_TIMEOUT + 30, grace=8,
                           signals=(signal.SIGINT, signal.SIGTERM, signal.SIGHUP))
    return result.returncode


def read_evidence(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        raise Failed(f'cannot read Antigravity gate evidence at {path}: {error}') from None


def passed_cases(evidence, required, agy, code):
    summary = read_evidence(evidence / 'summary.json')
    if (not isinstance(summary, dict) or set(summary) != {'required', 'passed'}
            or summary['required'] != list(required) or not isinstance(summary['passed'], list)
            or not all(isinstance(case, str) and case in required for case in summary['passed'])
            or len(set(summary['passed'])) != len(summary['passed'])):
        raise Failed(f'invalid Antigravity gate summary at {evidence}')
    passed = summary['passed']
    if code != (0 if len(passed) == len(required) else 1):
        raise Failed(f'Antigravity gate summary disagrees with exit {code} at {evidence}')
    if read_evidence(evidence / 'runtime.json') != agy:
        raise Failed(f'Antigravity gate tested a different executable at {evidence}')
    return passed


def passed_workflows(evidence, cases, agy, runner, code):
    passed = passed_cases(evidence, tuple(cases.values()), agy, code)
    scopes = []
    for scope, case in cases.items():
        if case in passed:
            data = read_evidence(evidence / f'termux-{scope}.json')
            if not isinstance(data, dict) or data.get('agy') != agy or data.get('runner') != runner:
                raise Failed(f'Termux gate tested a different runtime for {scope} at {evidence}')
            scopes.append(scope)
    return scopes


def current_identity():
    return antigravity.antigravity_runtime(), agy_probes.identity(), agy_qualifications.contract_digest()


def require_unchanged(expected):
    if current_identity() != expected:
        raise Failed('Antigravity, the Termux runner or the gate sources changed during qualification. Rerun the qualifier.')


def qualify(root):
    agy, runner, contract = snapshot = current_identity()
    missing = unqualified_workflows(agy, runner)
    if not missing:
        return check_status(agy, runner, missing)

    # Import the test definitions only for a qualification job.
    from tests.test_antigravity_gates import VERIFIED_GATES, qualification_cases
    cases = qualification_cases()
    model_flags = config.model_flags('antigravity')
    model = model_flags[-1] if model_flags else None
    attempt = Path(tempfile.mkdtemp(prefix='attempt-', dir=root))

    if not agy_qualifications.load_local(root, contract, agy):
        read_only = attempt / 'read-only'
        code = run_stage('read-only', read_only)
        # passed_cases has checked that a zero exit means every required case passed.
        passed_cases(read_only, cases['read-only'], agy, code)
        if code:
            raise Failed(f'required Antigravity read-only gates did not all pass. See {read_only / "gate.log"}')
        require_unchanged(snapshot)
        agy_qualifications.save_local(root, contract, agy, read_only / 'summary.json', model)
    else:
        print('Reusing the matching read-only Antigravity qualification.', flush=True)

    termux = attempt / 'termux'
    code = run_stage('termux', termux)
    scopes = passed_workflows(termux, VERIFIED_GATES, agy, runner, code)
    require_unchanged(snapshot)
    if scopes:
        agy_qualifications.save_local(root, contract, agy, termux / 'summary.json', model,
                                      runner=runner, scopes=scopes)
    if code:
        raise Failed(f'required Antigravity Termux gates did not all pass. See {termux / "gate.log"}')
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
