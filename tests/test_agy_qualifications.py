"""Offline tests for the qualification job and production admission lookup."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from consensus_core import agy_probes, agy_qualifications as qualifications, config, rendering
from consensus_core.errors import Failed
from consensus_core.storage import dumps
from tests import test_antigravity_gates as gates
from tools import qualify_agy
import check_run
import procgroup

AGY = {'version': 'candidate', 'sha256': 'a' * 64, 'path': '/fixture/agy'}
RUNNER = {'backend': 'termux-seccomp-notif', 'machine': 'aarch64', 'android_api': 24, 'kernel': 'kernel',
          'policy_sha256': 'b' * 64, 'catalog_sha256': 'c' * 64,
          'python_sha256': 'd' * 64, 'git_sha256': 'e' * 64}


class Qualification(unittest.TestCase):
    def setUp(self):
        state = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, XDG_STATE_HOME=state))
        os.environ.pop('CONSENSUS_AGY_MODEL', None)
        self.enterContext(mock.patch.object(config, 'AGY_PROBE_QUALIFICATIONS', {}))
        self.agy = self.enterContext(mock.patch.object(qualify_agy.antigravity, 'antigravity_runtime',
                                                      return_value=AGY))
        self.runner = self.enterContext(mock.patch.object(agy_probes, 'identity', return_value=RUNNER))
        self.enterContext(mock.patch.object(qualify_agy.antigravity, 'verification_runner', return_value=agy_probes))
        self.contract = self.enterContext(mock.patch.object(qualifications, 'contract_digest', return_value='contract'))
        self.stage = self.enterContext(mock.patch.object(qualify_agy, 'run_stage', side_effect=self.write_stage))
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.errors = self.enterContext(redirect_stderr(StringIO()))

    def write_stage(self, stage, evidence, *, timeout=None, status='passed', details=()):
        evidence.mkdir()
        required = list(gates.qualification_cases()[stage])
        passed = required if status == 'passed' else []
        model = qualifications.selected_model()
        (evidence / 'summary.json').write_text(dumps({
            'required': required, 'passed': passed, 'model': model, 'status': status, 'details': list(details),
        }))
        (evidence / 'runtime.json').write_text(dumps(self.agy.return_value))
        if stage in gates.VERIFIED_GATES and passed:
            (evidence / f'termux-{stage}.json').write_text(dumps({
                'agy': self.agy.return_value, 'runner': self.runner.return_value, 'model': model, 'workflow': stage,
            }))
        return gates.QUALIFICATION_EXIT[status]

    def stages(self):
        return [call.args[0] for call in self.stage.call_args_list]

    def test_check_is_read_only_and_exact_hits_use_no_gates(self):
        self.assertEqual(qualify_agy.main(['--check']), 1)
        self.assertFalse(qualifications.directory().exists())
        self.stage.assert_not_called()
        self.assertEqual(qualify_agy.main([]), 0)
        self.assertEqual(self.stages(), ['read-only', *qualifications.WORKFLOWS])
        self.stage.reset_mock()
        self.assertEqual(qualify_agy.main(['--check']), 0)
        self.assertEqual(qualify_agy.main([]), 0)
        self.stage.assert_not_called()
        self.assertEqual(qualifications.require_qualification(AGY, RUNNER, 'review')['source'], 'local')

    def test_read_only_qualification_is_decoupled_from_termux_runner_and_binds_host(self):
        self.runner.side_effect = Failed('runner unavailable: requires AArch64 Android')
        with mock.patch.object(qualify_agy.platform_policy, 'is_android', return_value=False), \
                mock.patch.object(qualify_agy.platform_policy, 'platform_kind', return_value='darwin'):
            self.assertEqual(qualify_agy.main(['--check', '--read-only']), 1)
            self.assertFalse(qualifications.directory().exists())
            self.stage.assert_not_called()
            self.assertIn('--read-only', self.errors.getvalue())

            # --check without --read-only reports read-only status and the unavailable runner cleanly.
            self.assertEqual(qualify_agy.main(['--check']), 1)
            self.assertIn('runner unavailable', self.errors.getvalue())

            # Pilot never publishes a read-only receipt.
            self.assertEqual(qualify_agy.main(['--pilot', 'compact', '--read-only']), 0)
            self.assertEqual(self.stages(), ['compact-read-only'])
            self.assertIsNone(qualifications.read_only_provenance(AGY))

            # Full --read-only publishes a host-bound receipt without asking for a verification runner.
            self.stage.reset_mock()
            self.assertEqual(qualify_agy.main(['--read-only']), 0)
            self.assertEqual(self.stages(), ['read-only'])
            self.assertEqual(qualifications.read_only_provenance(AGY)['source'], 'local')
            self.stage.reset_mock()
            self.assertEqual(qualify_agy.main(['--check', '--read-only']), 0)
            self.assertEqual(qualify_agy.main(['--read-only']), 0)
            self.stage.assert_not_called()

            # Changing host OS/arch misses the saved read-only receipt.
            with mock.patch.object(qualifications, 'host_identity',
                                   return_value={'platform': 'linux', 'machine': 'x86_64'}):
                self.assertIsNone(qualifications.read_only_provenance(AGY))

    def test_darwin_backend_receipts_stay_separate_from_termux_and_render_mac_labels(self):
        darwin_runner = {
            'backend': 'darwin-native-v1', 'platform': 'darwin', 'machine': 'arm64',
            'os_release': '27.2.0', 'policy_sha256': '1' * 64, 'catalog_sha256': '4' * 64,
            'sandbox_exec_sha256': '5' * 64, 'base_profile_sha256': '6' * 64,
            'python_sha256': '2' * 64, 'git_sha256': '3' * 64, 'node': {'sha256': '7' * 64},
        }
        darwin_name, darwin_key = qualifications.cache_entry('verified', AGY, runner=darwin_runner, scope='review')
        termux_name, _ = qualifications.cache_entry('verified', AGY, runner=RUNNER, scope='review')
        ro_name, _ = qualifications.cache_entry('contract', AGY)
        self.assertTrue(darwin_name.startswith('darwin-'))
        self.assertTrue(termux_name.startswith('termux-'))
        self.assertTrue(ro_name.startswith('read-only-'))
        self.assertNotEqual(darwin_name, termux_name)
        self.assertEqual(set(darwin_key['identity']['runner']), set(qualifications.DARWIN_RUNNER_FIELDS))
        self.assertFalse(qualifications.built_in_scope(AGY, darwin_runner, 'review'))
        # Another Node reuses the receipt; another catalog, profile or sandbox-exec does not.
        def name(**change):
            return qualifications.cache_entry('verified', AGY, runner={**darwin_runner, **change},
                                              scope='review')[0]
        self.assertEqual(name(node={'sha256': '8' * 64}), darwin_name)
        for field in ('policy_sha256', 'catalog_sha256', 'sandbox_exec_sha256', 'base_profile_sha256', 'os_release'):
            self.assertNotEqual(name(**{field: 'changed'}), darwin_name, field)

        with self.assertRaisesRegex(Failed, 'unqualified on this macOS runtime'):
            qualifications.require_qualification(AGY, darwin_runner, 'review')

        with qualifications.job_lock() as root:
            ev_ro = root / 'attempt-v2-1/read-only/summary.json'
            ev_mac = root / 'attempt-v2-1/review/darwin-review.json'
            ev_ro.parent.mkdir(parents=True)
            ev_mac.parent.mkdir(parents=True)
            qualifications.save_local(root, 'contract', AGY, ev_ro, None)
            # Shared read-only alone cannot admit a Darwin verified workflow.
            with self.assertRaisesRegex(Failed, 'unqualified on this macOS runtime'):
                qualifications.require_qualification(AGY, darwin_runner, 'review')
            verified = qualifications.workflow_contract('contract')
            qualifications.save_local(root, verified, AGY, ev_mac, None, runner=darwin_runner, scope='review')
            prov = qualifications.require_qualification(AGY, darwin_runner, 'review')
            self.assertEqual(prov['source'], 'local')
            self.assertEqual(prov['evidence'], str(ev_mac))
            # Separate Termux runner stays unqualified.
            with self.assertRaisesRegex(Failed, 'unqualified on this Termux runtime'):
                qualifications.require_qualification(AGY, RUNNER, 'review')

        mac_notes = rendering.run_notes({
            'antigravity_runner': darwin_runner,
            'antigravity_verify_qualification': {'source': 'local', 'evidence': '/fixture/mac'},
        })
        self.assertTrue(any('use the native macOS darwin-native-v1 runner' in note for note in mac_notes), mac_notes)
        self.assertIn('Antigravity local macOS qualification evidence: /fixture/mac', mac_notes)
        self.assertFalse(any('Termux' in note for note in mac_notes))

    def test_scope_selection_controls_admission_status_and_remediation(self):
        review = ['--workflow', 'review']
        self.assertEqual(qualify_agy.main(['--check', *review]), 1)
        self.stage.assert_not_called()
        self.assertIn('--workflow review', self.errors.getvalue())
        self.assertEqual(qualify_agy.main(review * 2), 0)
        self.assertEqual(self.stages(), ['read-only', 'review'])
        self.assertNotIn('all three', self.output.getvalue())
        self.stage.reset_mock()
        self.assertEqual(qualify_agy.main(['--check', *review]), 0)
        self.assertEqual(qualify_agy.main(review), 0)
        self.assertEqual(qualify_agy.main(['--check']), 1)
        self.stage.assert_not_called()
        with self.assertRaisesRegex(Failed, '--workflow respond-discover'):
            qualifications.require_qualification(AGY, RUNNER, 'respond-discover')
        self.assertEqual(qualify_agy.main([*review, '--workflow', 'respond-discover']), 0)
        self.assertEqual(self.stages(), ['respond-discover'])
        self.stage.reset_mock()
        self.assertEqual(qualify_agy.main([]), 0)
        self.assertEqual(self.stages(), ['respond'])

    def test_pilots_run_fresh_and_cannot_promote_any_stage(self):
        for profile in ('compact', 'full'):
            with self.subTest(profile=profile):
                self.stage.reset_mock()
                self.assertEqual(qualify_agy.main(['--pilot', profile, '--workflow', 'respond']), 0)
                shared = 'compact-read-only' if profile == 'compact' else 'read-only'
                self.assertEqual(self.stages(), [shared, 'respond'])
                path = self.stage.call_args.args[1].parent / 'pilot.json'
                pilot = json.loads(path.read_text())
                self.assertEqual((pilot['profile'], pilot['workflows']), (profile, ['respond']))
                self.assertEqual((pilot['agy'], pilot['runner']), (AGY, RUNNER))
                self.assertIsNone(qualifications.read_only_provenance(AGY))
                with self.assertRaisesRegex(Failed, 'unqualified'):
                    qualifications.require_qualification(AGY, RUNNER, 'respond')
        self.assertEqual(qualify_agy.main([]), 0)
        old = qualifications.require_qualification(AGY, RUNNER, 'respond')
        self.stage.reset_mock()
        self.stage.side_effect = lambda *a, **kw: self.write_stage(*a, **kw, status='gate-failed')
        self.assertEqual(qualify_agy.main(['--pilot', 'compact']), 1)
        self.assertEqual(self.stages(), ['compact-read-only'])
        self.assertEqual(qualifications.require_qualification(AGY, RUNNER, 'respond'), old)

    def test_verified_contract_change_reuses_shared_only(self):
        self.assertEqual(qualify_agy.main([]), 0)
        self.stage.reset_mock()
        with mock.patch.object(qualifications, 'workflow_contract', return_value='changed'):
            self.assertEqual(qualify_agy.main(['--workflow', 'review']), 0)
            self.assertEqual(self.stages(), ['review'])
            with self.assertRaisesRegex(Failed, 'unqualified'):
                qualifications.require_qualification(AGY, RUNNER, 'respond')

    def test_runner_only_change_reuses_read_only_but_build_or_contract_change_does_not(self):
        self.assertEqual(qualify_agy.main([]), 0)
        self.stage.reset_mock()
        self.runner.return_value = {**RUNNER, 'git_sha256': 'f' * 64}
        self.assertEqual(qualify_agy.main([]), 0)
        self.assertEqual(self.stages(), list(qualifications.WORKFLOWS))
        self.stage.reset_mock()
        self.agy.return_value = {**AGY, 'sha256': '1' * 64}
        self.assertEqual(qualify_agy.main([]), 0)
        self.assertEqual(self.stages(), ['read-only', *qualifications.WORKFLOWS])
        self.stage.reset_mock()
        self.contract.return_value = 'changed'
        self.assertEqual(qualify_agy.main([]), 0)
        self.assertEqual(self.stages(), ['read-only', *qualifications.WORKFLOWS])

    def test_incomplete_read_only_gates_block_termux_and_admission(self):
        self.stage.side_effect = lambda stage, evidence, **kw: self.write_stage(
            stage, evidence, status='gate-failed', **kw)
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
        def partial(stage, evidence, **kw):
            status = 'gate-failed' if stage == 'review' else 'passed'
            return self.write_stage(stage, evidence, status=status, **kw)

        self.stage.side_effect = partial
        self.assertEqual(qualify_agy.main([]), 1)
        self.assertEqual(self.stages(), ['read-only', *qualifications.WORKFLOWS])
        existing = {scope: qualifications.require_qualification(AGY, RUNNER, scope)
                    for scope in ('respond', 'respond-discover')}
        for scope, entry in existing.items():
            self.assertEqual(Path(entry['evidence']).name, f'termux-{scope}.json')
        with self.assertRaisesRegex(Failed, 'unqualified'):
            qualifications.require_qualification(AGY, RUNNER, 'review')
        self.assertIn('review gates did not all pass', self.errors.getvalue())
        self.assertIn('is qualified for: respond, respond-discover', self.output.getvalue())
        self.stage.reset_mock()
        self.assertEqual(qualify_agy.main([]), 1)
        self.assertEqual(self.stages(), ['review'])
        self.stage.reset_mock()
        self.stage.side_effect = self.write_stage
        self.assertEqual(qualify_agy.main([]), 0)
        self.assertEqual(self.stages(), ['review'])
        for scope, entry in existing.items():
            self.assertEqual(qualifications.require_qualification(AGY, RUNNER, scope), entry)

    def test_quota_and_cancellation_stop_without_admitting_the_candidate(self):
        def blocked(stage, evidence, **kw):
            status = 'blocked' if stage == 'review' else 'passed'
            return self.write_stage(stage, evidence, status=status, details=['agy quota exhausted'], **kw)

        self.stage.side_effect = blocked
        self.assertEqual(qualify_agy.main([]), 1)
        self.assertIn('quota exhausted', self.errors.getvalue())
        self.assertEqual(self.stages(), ['read-only', 'respond', 'review'])
        self.assertEqual(qualifications.require_qualification(AGY, RUNNER, 'respond')['source'], 'local')
        self.stage.reset_mock()
        self.stage.side_effect = KeyboardInterrupt
        self.assertEqual(qualify_agy.main([]), 130)
        self.assertEqual(self.stages(), ['review'])
        with self.assertRaisesRegex(Failed, 'unqualified'):
            qualifications.require_qualification(AGY, RUNNER, 'review')

    def test_termux_scopes_share_the_time_budget(self):
        with mock.patch.object(qualify_agy, 'time', mock.Mock(monotonic=mock.Mock(side_effect=[0, 20, 5400]))):
            self.assertEqual(qualify_agy.main([]), 1)
        self.assertEqual(self.stages(), ['read-only', 'respond'])
        self.assertEqual([call.kwargs['timeout'] for call in self.stage.call_args_list], [5400, 5380])
        self.assertIn('time budget exhausted before the review gate', self.errors.getvalue())
        self.assertEqual(qualifications.require_qualification(AGY, RUNNER, 'respond')['source'], 'local')

    def test_wrapper_cleanup_failure_stops_after_an_earlier_clean_workflow(self):
        def cleanup_failure(stage, evidence, **kw):
            if stage != 'review':
                return self.write_stage(stage, evidence, **kw)
            self.write_stage(stage, evidence, status='gate-failed', **kw)
            with mock.patch.object(check_run.procgroup, 'run', side_effect=procgroup.CleanupError):
                return check_run.run([sys.executable, '-B', '-c', 'pass'])

        self.stage.side_effect = cleanup_failure
        self.assertEqual(qualify_agy.main([]), 1)
        self.assertEqual(self.stages(), ['read-only', 'respond', 'review'])
        for reason in ('process cleanup failed', 'wrapper exit 1 after gate exit 10', 'review/gate.log'):
            self.assertIn(reason, self.errors.getvalue())
        self.assertEqual(qualifications.require_qualification(AGY, RUNNER, 'respond')['source'], 'local')
        for scope in ('review', 'respond-discover'):
            with self.assertRaisesRegex(Failed, 'unqualified'):
                qualifications.require_qualification(AGY, RUNNER, scope)

    def test_real_gate_runner_reports_passes_before_suite_teardown_failure(self):
        class Fixture(unittest.TestCase):
            qualification_artifacts = None

            def test_pass(self):
                self.assertEqual(4, 2 + 2)

            @classmethod
            def tearDownClass(cls):
                raise OSError('fixture cleanup failed')

        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with (mock.patch.object(gates, 'AntigravityGates', Fixture),
              mock.patch.object(gates, 'qualification_cases', return_value={'review': ('test_pass',)})):
            (tmp / 'runtime.json').write_text(dumps(AGY))
            code = gates.run_qualification('review', tmp)
            self.assertEqual(code, gates.QUALIFICATION_EXIT['suite-error'])
            with self.assertRaisesRegex(Failed, r'teardown failed.*tearDownClass.*Reported passes: test_pass'):
                qualify_agy.stage_passed(tmp, ('test_pass',), AGY, None, code)
            with mock.patch.object(Fixture, 'tearDownClass'):
                code = gates.run_qualification('review', tmp)
                self.assertTrue(qualify_agy.stage_passed(tmp, ('test_pass',), AGY, None, code))
                counters = json.loads((tmp / 'measurements.json').read_text())
                self.assertEqual(counters['provider_calls'], 0)
                self.assertGreaterEqual(counters['seconds'], counters['cases']['test_pass']['seconds'])

    def test_mid_gate_identity_drift_refuses_promotion(self):
        def drift(stage, evidence, **kw):
            code = self.write_stage(stage, evidence, **kw)
            self.agy.return_value = {**AGY, 'sha256': '0' * 64}
            return code

        self.stage.side_effect = drift
        self.assertEqual(qualify_agy.main([]), 1)
        self.assertIn('changed during qualification', self.errors.getvalue())
        self.assertEqual(self.stages(), ['read-only'])
        self.assertIsNone(qualifications.read_only_provenance(AGY))

    def test_incorrect_termux_identity_is_refused(self):
        def corrupt(stage, evidence, **kw):
            code = self.write_stage(stage, evidence, **kw)
            if stage == 'review':
                record = evidence / 'termux-review.json'
                data = json.loads(record.read_text())
                data['runner']['python_sha256'] = '0' * 64
                record.write_text(dumps(data))
            return code

        self.stage.side_effect = corrupt
        self.assertEqual(qualify_agy.main([]), 1)
        self.assertEqual(self.stages(), ['read-only', 'respond', 'review'])
        self.assertIn('different runtime, model selection or workflow', self.errors.getvalue())
        with self.assertRaisesRegex(Failed, 'unqualified'):
            qualifications.require_qualification(AGY, RUNNER, 'review')

    def test_job_lock_prevents_a_second_suite(self):
        with qualifications.job_lock():
            self.assertEqual(qualify_agy.main([]), 1)
        self.assertIn('another Antigravity qualification is running', self.errors.getvalue())
        self.stage.assert_not_called()

    def test_malformed_record_and_symlink_are_refused_before_any_gates(self):
        with qualifications.job_lock() as root:
            verified = qualifications.workflow_contract('contract')
            name, _ = qualifications.cache_entry(verified, AGY, runner=RUNNER, scope='review')
            path = root / name
            path.write_text('broken')
            path.chmod(0o600)
        for symlink, diagnosis in ((False, 'invalid Antigravity qualification record'),
                                   (True, 'cannot use local Antigravity qualification')):
            with self.subTest(diagnosis=diagnosis):
                if symlink:
                    path.unlink()
                    path.symlink_to(root / 'lock')
                before = set(root.iterdir())
                self.errors.seek(0)
                self.errors.truncate()
                with self.assertRaisesRegex(Failed, diagnosis):
                    qualifications.require_qualification(AGY, RUNNER, 'review')
                self.assertEqual(qualify_agy.main(['--check']), 1)
                self.assertIn(str(path), self.errors.getvalue())
                self.assertEqual(qualify_agy.main([]), 1)
                self.stage.assert_not_called()
                self.assertEqual(set(root.iterdir()), before)
        path.unlink()
        self.assertEqual(qualify_agy.main([]), 0)
        self.assertEqual(self.stages(), ['read-only', *qualifications.WORKFLOWS])

    def test_a_qualification_covers_every_model_and_records_the_one_the_gates_used(self):
        with mock.patch.dict(os.environ, CONSENSUS_AGY_MODEL='model-a'):
            self.assertEqual(qualify_agy.main([]), 0)
            a = qualifications.require_qualification(AGY, RUNNER, 'review')
            self.assertEqual(a['model'], 'model-a')
        for model in ('', 'model-b'):
            with mock.patch.dict(os.environ, CONSENSUS_AGY_MODEL=model), self.subTest(model=model):
                self.assertEqual(qualifications.require_qualification(AGY, RUNNER, 'review'), a)
                self.assertEqual(qualifications.read_only_provenance(AGY)['model'], 'model-a')
                self.stage.reset_mock()
                self.assertEqual(qualify_agy.main([]), 0)
                self.stage.assert_not_called()

    def test_only_the_qualifier_defaults_to_the_cheapest_model(self):
        for chosen, expected in (('', qualify_agy.GATE_MODEL), ('model-b', 'model-b')):
            with mock.patch.dict(os.environ, CONSENSUS_AGY_MODEL=chosen), self.subTest(chosen=chosen):
                qualify_agy.use_gate_model()
                self.assertEqual(qualifications.selected_model(), expected)
        # A consensus call passes no --model, so agy uses the model selected in agy.
        with mock.patch.dict(os.environ, CONSENSUS_AGY_MODEL=''):
            self.assertIsNone(qualifications.selected_model())

    def test_pruning_preserves_published_legacy_and_ambiguous_attempts(self):
        with qualifications.job_lock() as root:
            legacy = root / 'attempt-legacy'
            legacy.mkdir(mode=0o700)
            published = qualifications.new_attempt(root)
            qualifications.protect_attempt(published)
            attempts = [qualifications.new_attempt(root) for _ in range(7)]
            external_link = root / 'attempt-v2-99'
            external_link.symlink_to(legacy, target_is_directory=True)
            ambiguous = root / 'attempt-v2-100'
            ambiguous.mkdir()
            ambiguous.chmod(0o755)
            qualifications.prune_attempts(root)
            for path in (legacy, published, ambiguous, *attempts[-5:]):
                self.assertTrue(path.is_dir(), path)
            self.assertTrue(external_link.is_symlink())
            for path in attempts[:2]:
                self.assertFalse(path.exists(), path)

    def test_reports_use_legacy_pairs_and_render_each_local_evidence_path(self):
        version, digest = ('1.5.23', '80e838f1f54a923d9387b882b0aeb324b338ae46d5766fc3d1682fdf03186b35')
        legacy = {'antigravity_runtime': {'version': version, 'sha256': digest}}
        self.assertEqual(rendering.unverified_note(legacy), '')
        self.assertIn('has not passed', rendering.unverified_note(
            {'antigravity_runtime': {'version': version, 'sha256': '0' * 64}}))
        self.assertIn('has not passed', rendering.unverified_note(
            {**legacy, 'antigravity_read_only_qualification': None}))
        state = {**legacy, 'antigravity_read_only_qualification': {'source': 'local', 'evidence': '/fixture/shared'},
                 'antigravity_verify_qualification': {'source': 'built-in'}}
        shared = 'Antigravity local read-only qualification evidence: /fixture/shared'
        self.assertEqual(rendering.run_notes(state), [shared])
        state['antigravity_verify_qualification'] = {'source': 'local', 'evidence': '/fixture/scoped'}
        self.assertEqual(rendering.run_notes(state), [shared, 'Antigravity local Termux qualification evidence: /fixture/scoped'])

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
        with self.assertRaisesRegex(Failed, 'cannot check Antigravity read grant'):
            qualifications.check_grants(('bad\x00path',))

    def test_evidence_symlinks_and_inaccessible_paths_are_converted_to_qualification_errors(self):
        with qualifications.job_lock() as root:
            real_evidence = root / 'attempt-v2-1/read-only'
            real_evidence.mkdir(parents=True)
            name, key = qualifications.cache_entry('contract', AGY)
            receipt = root / name

            def write_receipt(evidence_path):
                receipt.write_text(dumps({**key, 'evidence': str(evidence_path), 'model': None}))
                receipt.chmod(0o600)

            # Valid control passes.
            write_receipt(real_evidence)
            self.assertEqual(qualifications.load_local(root, 'contract', AGY)['evidence'], str(real_evidence))

            # Outside symlink pointing into the store must be rejected lexically.
            outside_link = root.parent / 'outside-link'
            outside_link.symlink_to(root)
            write_receipt(outside_link / 'attempt-v2-1/read-only')
            with self.assertRaises(qualifications.LocalQualificationError):
                qualifications.load_local(root, 'contract', AGY)

            # Inside symlink pointing out of the store must be rejected after resolution.
            outside_dir = root.parent / 'outside-dir'
            outside_dir.mkdir()
            inside_link = root / 'escape-link'
            inside_link.symlink_to(outside_dir)
            write_receipt(inside_link / 'read-only')
            with self.assertRaises(qualifications.LocalQualificationError):
                qualifications.load_local(root, 'contract', AGY)

            # Embedded NUL in evidence raises LocalQualificationError, not raw ValueError.
            write_receipt(str(root / 'bad\x00evidence'))
            with self.assertRaises(qualifications.LocalQualificationError):
                qualifications.load_local(root, 'contract', AGY)

            # Inaccessible path inside root raises LocalQualificationError, not raw PermissionError.
            if not (hasattr(os, 'geteuid') and os.geteuid() == 0):
                locked = root / 'locked'
                locked.mkdir(mode=0o700)
                locked.chmod(0)
                try:
                    write_receipt(locked / 'evidence')
                    with self.assertRaises(qualifications.LocalQualificationError):
                        qualifications.load_local(root, 'contract', AGY)
                finally:
                    locked.chmod(0o700)

        # job_lock converts setup OSError to Failed, without swallowing body OSError.
        with self.assertRaisesRegex(OSError, 'body error'):
            with qualifications.job_lock():
                raise OSError('body error')
        if not (hasattr(os, 'geteuid') and os.geteuid() == 0):
            blocked = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'denied'
            blocked.mkdir()
            blocked.chmod(0)
            try:
                with (mock.patch.dict(os.environ, XDG_STATE_HOME=str(blocked / 'state')),
                      self.assertRaisesRegex(Failed, 'cannot initialize Antigravity qualification')):
                    with qualifications.job_lock():
                        pass
            finally:
                blocked.chmod(0o700)

    def test_empty_or_misclassified_compact_profile_is_refused(self):
        for invalid in ((), ('test_missing_gate',), gates.COMPACT_GATES * 2):
            with self.subTest(invalid=invalid), mock.patch.object(gates, 'COMPACT_GATES', invalid):
                with self.assertRaisesRegex(ValueError, 'invalid compact'):
                    gates.qualification_cases()
        self.assertEqual(gates.qualification_cases()['compact-read-only'], gates.COMPACT_GATES)

    def test_new_live_gate_must_be_classified(self):
        with mock.patch.object(gates.AntigravityGates, 'test_new_gate', lambda _: None, create=True):
            with self.assertRaisesRegex(ValueError, 'test_new_gate'):
                gates.qualification_cases()


class GateContracts(unittest.TestCase):
    def test_actual_contract_dependencies(self):
        root = qualifications.agent_check.ROOT
        original = Path.read_bytes

        def contracts():
            shared = qualifications.contract_digest()
            return shared, qualifications.workflow_contract(shared)

        baseline = contracts()
        for relative, affected in (
                ('consensus_core/grok.py', (False, False)),
                ('consensus_core/grok_check.py', (False, False)),
                ('tests/test_consensus.py', (False, False)),
                ('tools/aggregate.py', (False, False)),
                ('tools/baseline.py', (False, False)),
                ('tools/prompt_counts.py', (False, False)),
                ('tests/procfs.py', (True, True)),
                ('consensus_core/antigravity.py', (True, True)),
                ('consensus_core/engine.py', (True, True)),
                ('agent-check/run-check.py', (True, True)),
                ('consensus_core/replay.py', (False, True)),
                ('consensus_core/aggregate.py', (False, True))):
            with self.subTest(relative=relative):
                target = root / relative
                before = original(target)
                self.assertTrue(before)

                def changed(path):
                    return before + b'\n# gate mutation\n' if path == target else original(path)

                with mock.patch.object(Path, 'read_bytes', changed):
                    self.assertNotEqual(target.read_bytes(), before)
                    current = contracts()
                self.assertEqual(tuple(a != b for a, b in zip(baseline, current)), affected)

    def test_gate_measurements_count_native_exchanges_and_retry_phases(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        run = root / 'agent-config/consensus/run'
        run.mkdir(parents=True)
        (run / 'state.json').write_text('{}')
        events = [{'provider': 'codex', 'event': 'provider-call-start'},
                  {'provider': 'antigravity', 'event': 'runtime-check-start'},
                  {'provider': 'antigravity', 'event': 'phase-start', 'retry_cause': 'invalid'},
                  {'provider': 'antigravity', 'event': 'provider-call-start'},
                  {'provider': 'antigravity', 'event': 'provider-call', 'usage': {'output_tokens': 10}},
                  {'provider': 'antigravity', 'event': 'provider-call-start'}]
        (run / 'metrics.jsonl').write_text('\n'.join(json.dumps(row) for row in events))
        case = mock.Mock(direct_calls=1, state_dirs={root})
        self.assertEqual(gates.gate_measurements(case),
                         {'provider_calls': 3, 'retry_phases': 1, 'observed_tokens': {'output_tokens': 10}})
        self.assertIsNone(gates.gate_measurements(mock.Mock(direct_calls=1, state_dirs=set()))['observed_tokens'])


class RunStage(unittest.TestCase):
    def test_run_stage_declares_blocked_exit_to_wrapper(self):
        # The real linked wrapper labels the gate's exit: blocked only for its blocked code.
        calls, real = [], procgroup.run

        def spy(cmd, **kwargs):
            result = real(cmd, **kwargs, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            calls.append((cmd, result.stderr))
            return result

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(qualify_agy.procgroup, 'run', side_effect=spy))
        for status, label in (('blocked', 'blocked'), ('gate-failed', 'failed')):
            code = gates.QUALIFICATION_EXIT[status]
            with self.subTest(status=status), mock.patch.object(qualify_agy, 'LAUNCH', f'raise SystemExit({code})'):
                with redirect_stdout(StringIO()):
                    self.assertEqual(qualify_agy.run_stage('review', root / status, timeout=30), code)
                self.assertIn(f'agent-check: {label} (exit {code})', calls[-1][1])
        for cmd, _ in calls:
            wrapper = cmd[:cmd.index('--')]
            self.assertIn('--blocked-exit', wrapper)
            self.assertEqual(wrapper[wrapper.index('--blocked-exit') + 1], str(gates.QUALIFICATION_EXIT['blocked']))
