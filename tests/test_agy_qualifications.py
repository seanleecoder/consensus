"""Offline tests for the qualification job and production admission lookup."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from consensus_core import agy_qualifications as qualifications, config, rendering
from consensus_core.errors import Failed
from consensus_core.storage import dumps
from tests import test_antigravity_gates as gates
from tools import qualify_agy

AGY = {'version': 'candidate', 'sha256': 'a' * 64, 'path': '/fixture/agy'}
RUNNER = {'backend': 'termux-seccomp-notif', 'machine': 'aarch64', 'android_api': 24, 'kernel': 'kernel',
          'policy_sha256': 'b' * 64, 'catalog_sha256': 'c' * 64,
          'python_sha256': 'd' * 64, 'git_sha256': 'e' * 64}


class Qualification(unittest.TestCase):
    def setUp(self):
        state = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, XDG_STATE_HOME=state))
        self.enterContext(mock.patch.object(config, 'AGY_PROBE_QUALIFICATIONS', {}))
        self.agy = self.enterContext(mock.patch.object(qualify_agy.antigravity, 'antigravity_runtime',
                                                      return_value=AGY))
        self.runner = self.enterContext(mock.patch.object(qualify_agy.agy_probes, 'identity', return_value=RUNNER))
        self.contract = self.enterContext(mock.patch.object(qualifications, 'contract_digest', return_value='contract'))
        self.stage = self.enterContext(mock.patch.object(qualify_agy, 'run_stage', side_effect=self.write_stage))
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.errors = self.enterContext(redirect_stderr(StringIO()))

    def write_stage(self, stage, evidence, *, passed=None):
        evidence.mkdir()
        required = list(gates.qualification_cases()[stage])
        passed = required if passed is None else passed
        (evidence / 'summary.json').write_text(dumps({'required': required, 'passed': passed}))
        (evidence / 'runtime.json').write_text(dumps(self.agy.return_value))
        if stage == 'termux':
            for scope, gate in gates.VERIFIED_GATES.items():
                if gate in passed:
                    (evidence / f'termux-{scope}.json').write_text(dumps({
                        'agy': self.agy.return_value, 'runner': self.runner.return_value,
                    }))
        return int(passed != required)

    def stages(self):
        return [call.args[0] for call in self.stage.call_args_list]

    def test_check_is_read_only_and_exact_hits_use_no_gates(self):
        self.assertEqual(qualify_agy.main(['--check']), 1)
        self.assertFalse(qualifications.directory().exists())
        self.stage.assert_not_called()
        self.assertEqual(qualify_agy.main([]), 0)
        self.assertEqual(self.stages(), ['read-only', 'termux'])
        self.stage.reset_mock()
        self.assertEqual(qualify_agy.main(['--check']), 0)
        self.assertEqual(qualify_agy.main([]), 0)
        self.stage.assert_not_called()
        self.assertEqual(qualifications.require_qualification(AGY, RUNNER, 'review')['source'], 'local')

    def test_runner_only_change_reuses_read_only_but_build_or_contract_change_does_not(self):
        self.assertEqual(qualify_agy.main([]), 0)
        self.stage.reset_mock()
        self.runner.return_value = {**RUNNER, 'git_sha256': 'f' * 64}
        self.assertEqual(qualify_agy.main([]), 0)
        self.assertEqual(self.stages(), ['termux'])
        self.stage.reset_mock()
        self.agy.return_value = {**AGY, 'sha256': '1' * 64}
        self.assertEqual(qualify_agy.main([]), 0)
        self.assertEqual(self.stages(), ['read-only', 'termux'])
        self.stage.reset_mock()
        self.contract.return_value = 'changed'
        self.assertEqual(qualify_agy.main([]), 0)
        self.assertEqual(self.stages(), ['read-only', 'termux'])

    def test_incomplete_read_only_gates_block_termux_and_admission(self):
        self.stage.side_effect = lambda stage, evidence: self.write_stage(
            stage, evidence, passed=list(gates.qualification_cases()[stage][:-1]))
        self.assertEqual(qualify_agy.main([]), 1)
        self.assertEqual(self.stages(), ['read-only'])
        with self.assertRaisesRegex(Failed, 'unqualified'):
            qualifications.require_qualification(AGY, RUNNER, 'respond')
        self.stage.side_effect = self.write_stage
        self.assertEqual(qualify_agy.main([]), 0)
        name, _ = qualifications.cache_entry('contract', AGY)
        (qualifications.directory() / name).unlink()
        with self.assertRaisesRegex(Failed, 'unqualified'):
            qualifications.require_qualification(AGY, RUNNER, 'respond')

    def test_termux_failure_promotes_only_workflows_that_passed(self):
        def partial(stage, evidence):
            passed = [gates.VERIFIED_GATES['respond']] if stage == 'termux' else None
            return self.write_stage(stage, evidence, passed=passed)

        self.stage.side_effect = partial
        self.assertEqual(qualify_agy.main([]), 1)
        self.assertEqual(qualifications.require_qualification(AGY, RUNNER, 'respond')['source'], 'local')
        with self.assertRaisesRegex(Failed, 'unqualified'):
            qualifications.require_qualification(AGY, RUNNER, 'review')
        self.assertIn('Termux gates did not all pass', self.errors.getvalue())

    def test_quota_and_cancellation_stop_without_admitting_the_candidate(self):
        self.stage.side_effect = Failed('BLOCKED: agy quota exhausted')
        self.assertEqual(qualify_agy.main([]), 1)
        self.assertIn('quota exhausted', self.errors.getvalue())
        self.assertEqual(self.stages(), ['read-only'])
        self.stage.reset_mock()
        self.stage.side_effect = KeyboardInterrupt
        self.assertEqual(qualify_agy.main([]), 130)
        self.assertEqual(self.stages(), ['read-only'])
        with self.assertRaisesRegex(Failed, 'unqualified'):
            qualifications.require_qualification(AGY, RUNNER, 'review')

    def test_mid_gate_identity_drift_refuses_promotion(self):
        def drift(stage, evidence):
            code = self.write_stage(stage, evidence)
            self.agy.return_value = {**AGY, 'sha256': '0' * 64}
            return code

        self.stage.side_effect = drift
        self.assertEqual(qualify_agy.main([]), 1)
        self.assertIn('changed during qualification', self.errors.getvalue())
        self.assertEqual(self.stages(), ['read-only'])
        self.assertIsNone(qualifications.read_only_provenance(AGY))

    def test_incorrect_termux_identity_is_refused(self):
        def corrupt(stage, evidence):
            code = self.write_stage(stage, evidence)
            if stage == 'termux':
                record = evidence / 'termux-review.json'
                data = json.loads(record.read_text())
                data['runner']['python_sha256'] = '0' * 64
                record.write_text(dumps(data))
            return code

        self.stage.side_effect = corrupt
        self.assertEqual(qualify_agy.main([]), 1)
        self.assertIn('different runtime for review', self.errors.getvalue())
        with self.assertRaisesRegex(Failed, 'unqualified'):
            qualifications.require_qualification(AGY, RUNNER, 'review')

    def test_job_lock_prevents_a_second_suite(self):
        with qualifications.job_lock():
            self.assertEqual(qualify_agy.main([]), 1)
        self.assertIn('another Antigravity qualification is running', self.errors.getvalue())
        self.stage.assert_not_called()

    def test_malformed_record_and_symlink_are_never_admitted(self):
        self.assertEqual(qualify_agy.main([]), 0)
        name, _ = qualifications.cache_entry('contract', AGY, RUNNER)
        path = qualifications.directory() / name
        path.write_text('broken')
        with self.assertRaisesRegex(Failed, 'invalid Antigravity qualification record'):
            qualifications.require_qualification(AGY, RUNNER, 'review')
        path.unlink()
        path.symlink_to(qualifications.directory() / 'lock')
        with self.assertRaisesRegex(Failed, 'cannot use local Antigravity qualification'):
            qualifications.require_qualification(AGY, RUNNER, 'review')

    def test_missing_contract_keeps_built_in_admission_and_archived_provenance(self):
        self.assertEqual(qualify_agy.main([]), 0)
        state = {'antigravity_runtime': AGY,
                 'antigravity_read_only_qualification': qualifications.read_only_provenance(AGY)}
        self.contract.side_effect = FileNotFoundError('gate sources missing')
        self.assertIsNone(qualifications.read_only_provenance(AGY))
        self.assertEqual(rendering.unverified_note(state), '')
        with self.assertRaisesRegex(Failed, 'unqualified'):
            qualifications.require_qualification(AGY, RUNNER, 'review')
        key = (RUNNER['backend'], AGY['version'], AGY['sha256'],
               *(RUNNER[field] for field in qualifications.RUNNER_FIELDS[1:]))
        with mock.patch.object(config, 'AGY_PROBE_QUALIFICATIONS', {key: ('review',)}):
            self.assertEqual(qualifications.require_qualification(AGY, RUNNER, 'review')['source'], 'built-in')

    def test_store_and_artifacts_cannot_be_granted_to_the_counterpart(self):
        store = qualifications.directory()
        for path in (store.parent, store, store / 'attempt-test/read-only'):
            with self.subTest(path=path), self.assertRaisesRegex(Failed, 'overlaps the local qualification'):
                qualifications.check_grants((path,))
        qualifications.check_grants((store.parent / 'unrelated',))

    def test_new_live_gate_must_be_classified(self):
        with mock.patch.object(gates.AntigravityGates, 'test_new_gate', lambda _: None, create=True):
            with self.assertRaisesRegex(ValueError, 'test_new_gate'):
                gates.qualification_cases()
