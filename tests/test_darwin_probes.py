"""Typed requests, runner selection and native macOS probe controls."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from tests.test_antigravity_gates import FAKE_JEST, fake_jest
from consensus_core import (
    agy_probes, agy_qualifications, antigravity, capture, config, darwin_policy as policy, darwin_probes as probes,
    engine, platform_policy, rendering,
)
from consensus_core.errors import Aborted, BudgetExhausted, Failed
from consensus_core.integrity import git, head, snapshot
from consensus_core.storage import sha256

NODE = shutil.which('node')
IDENTITY = ('-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgsign=false')
# A Vitest stand-in: the 'vitest/node' surface js_test uses. Its native loader refuses a marked config.
FAKE_VITEST = r'''
import {existsSync, writeFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import path from 'node:path';
const {runCLI} = createRequire(import.meta.url)('./jest.js');
export async function startVitest(mode, [file], options, vite) {
  if (options.pool !== 'threads' || !vite.cacheDir) throw new Error('unexpected options');
  if (options.configLoader === 'native' && existsSync('vitest.config.ts')) throw new Error('cannot load config');
  const {results} = await runCLI({_: [file], testNamePattern: options.testNamePattern});
  const [suite] = results.testResults;
  const tests = suite.testResults.map(test => ({result: () => ({
    state: test.status === 'pending' ? 'skipped' : test.status, errors: test.failureDetails})}));
  return {state: {getUnhandledErrors: () => [], getTestModules: () => [{
    moduleId: file, errors: () => suite.testExecError ? [suite.testExecError] : [],
    children: {allTests: () => tests, allSuites: () => []}}]}};
}
'''


def write(root, files):
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


def fake_vitest(vite='8.1.0'):
    return {'package.json': '{"devDependencies": {"vitest": "*"}}',
            'node_modules/vitest/package.json': '{"name": "vitest", "version": "5.0.0", "exports": '
                                                '{"./node": {"types": "./node.d.ts", "default": "./node.mjs"}}}',
            'node_modules/vitest/node.mjs': FAKE_VITEST, 'node_modules/vitest/jest.js': FAKE_JEST,
            'node_modules/vite/package.json': json.dumps({'name': 'vite', 'version': vite})}


class Fixture(unittest.TestCase):
    def setUp(self):
        self.root = platform_policy.canonical_path(
            self.enterContext(tempfile.TemporaryDirectory(prefix='darwin-probe-')))
        self.repo, self.scratch, self.run_ = [self.root / name for name in ('repo', 'scratch', 'run')]
        for path in (self.repo, self.scratch, self.run_):
            path.mkdir()

    def assertCredit(self, result, code):
        self.assertEqual((result['status'], result['exit_code']), ('completed', code), result['output'])
        self.assertIs(result['metadata']['terminal_result'], True)
        self.assertTrue(capture.has_execution([{'commands': [result], 'limitations': []}]))

    def assertNoCredit(self, result, reason=''):
        self.assertEqual(result['status'], 'uncompleted', result)
        self.assertIn(reason, result['output'])
        self.assertFalse(capture.has_execution([{'commands': [result], 'limitations': []}]))


class Requests(unittest.TestCase):
    def test_js_requests_extend_the_shared_catalog(self):
        commit = 'a' * 40
        valid = [dict(kind='js_test', path='packages/a b/src/x.test.tsx', target='suite renders $1 (ok)'),
                 dict(kind='js_test', path='src/__tests__/helper.mjs', target=''),
                 dict(kind='git_history', path='old name.py', target=commit)]
        self.assertEqual(probes.requests({'probes': valid}, [commit]), valid)
        self.assertEqual(probes.requests({'probes': [dict(kind='unittest', path='test_a.py', target='A.test_b')]}, []),
                         [dict(kind='unittest', path='test_a.py', target='A.test_b')])
        for change in ({'path': '../x.test.ts'}, {'path': '/x.test.ts'}, {'path': '.git/x.test.ts'}, {'path': ''},
                       {'path': 'node_modules/a/x.test.js'}, {'path': 'src/x.ts'}, {'path': 'x.test.py'},
                       {'path': '__tests__'}, {'target': 'a\nb'}, {'target': 'x' * 1025}, {'target': None},
                       {'target': '\ud800'}, {'cwd': '/tmp'}, {'kind': 'shell'}, {'kind': ['js_test']}):
            with self.subTest(change=change), self.assertRaises(Failed):
                probes.requests({'probes': [valid[2], {**valid[0], **change}]}, [commit])
        for batch in ({'probes': [valid[1]] * 4}, {'probes': [{'kind': 'js_test', 'path': 'a.test.js'}]},
                      {'probes': [valid[2]]}, {}, []):
            with self.subTest(batch=batch), self.assertRaises(Failed):
                probes.requests(batch, [])

    def test_the_termux_catalog_is_unchanged_and_refuses_js(self):
        with self.assertRaises(Failed):
            agy_probes.requests({'probes': [dict(kind='js_test', path='a.test.js', target='')]}, [])
        self.assertNotIn('js_test', json.dumps(agy_probes.REQUEST))
        self.assertIn('js_test', json.dumps(probes.REQUEST))
        self.assertIn('macOS sandbox', probes.VERIFY_GUIDANCE)
        self.assertNotIn('Termux', probes.VERIFY_GUIDANCE + probes.REQUEST_GUIDANCE)
        # Both digests key the built-in Termux qualifications: change the macOS modules instead.
        digests = (sha256(Path(agy_probes.policy.__file__)), sha256(Path(agy_probes.__file__)))
        self.assertTrue(any(key[6:8] == digests for key in config.AGY_PROBE_QUALIFICATIONS))


class Profile(Fixture):
    def test_paths_are_parameters_and_denials_come_last(self):
        odd = '/tmp/a") (allow default) ("'
        text, parameters = policy.profile([odd, '/r2'], ['/state'], files=['/worker.py'])
        self.assertEqual(parameters, {'READ0': odd, 'READ1': '/r2', 'FILE0': '/worker.py', 'DENY0': '/state'})
        for value in parameters.values():
            self.assertNotIn(value, text)
        rules = text.splitlines()
        self.assertEqual(rules[1:4], ['(deny default)', '(import "system.sb")', '(deny process-fork)'])
        self.assertEqual(rules[-2:], ['(deny file-read* file-read-metadata file-write* (subpath (param "DENY0")))', '(deny network*)'])
        self.assertEqual(sum('allow file-write*' in rule for rule in rules), 1)
        read_only, _ = policy.profile(['/r'], ['/state'], writable=False)
        self.assertNotIn('allow file-write*', read_only)
        argv = policy.command(text, parameters, ['/bin/x'])
        self.assertIn(f'READ0={odd}', argv)
        with self.assertRaisesRegex(OSError, 'NUL'):
            policy.command(text, {'READ0': 'a\0b'}, [])

    def test_the_launcher_needs_a_denial_not_just_a_failure(self):
        def raising(error):
            def action():
                raise error
            return action
        policy.refused(raising(PermissionError(1, 'denied')), 'read')
        for action, message in ((lambda: None, 'was not denied'),
                                (raising(FileNotFoundError(2, 'absent')), 'without a sandbox denial'),
                                (raising(ConnectionRefusedError(61, 'refused')), 'without a sandbox denial')):
            with self.subTest(message=message), self.assertRaisesRegex(OSError, message):
                policy.refused(action, 'read')
        # Unconfined, the checkout canary would be created: the launcher removes it and refuses.
        sentinel, canary = self.root / 'sentinel', self.repo / 'canary'
        sentinel.write_text('x')
        with self.assertRaisesRegex(OSError, 'protected read was not denied'):
            policy.confirm(str(sentinel), str(canary))
        with mock.patch.object(policy.os, 'open', side_effect=[PermissionError(1, 'x'), os.open(os.devnull, os.O_RDONLY)]), \
                mock.patch.object(policy.os, 'unlink') as unlink, \
                self.assertRaisesRegex(OSError, 'checkout write was not denied'):
            policy.confirm(str(sentinel), str(canary))
        unlink.assert_called_once_with(str(canary))

    def test_native_needs_darwin_on_arm64(self):
        for system, machine in (('linux', 'arm64'), ('darwin', 'x86_64')):
            with self.subTest(system=system), mock.patch.object(policy.sys, 'platform', system), \
                    mock.patch.object(policy.platform, 'machine', return_value=machine), \
                    self.assertRaisesRegex(Failed, 'macOS runner unavailable: .*arm64'):
                probes.identity()

    def test_grants_refuse_broad_and_protected_locations(self):
        git(self.repo, 'init', '-q', '--template=')
        home = self.root / 'home'
        tool = home / 'tools/bin/tool'
        write(home, {'tools/bin/tool': '', '.ssh/key': '', 'state/run/x': ''})
        runtime = {'python': str(tool)}
        with (mock.patch.object(probes.Path, 'home', return_value=home),
              mock.patch.object(probes, 'STATE_ROOT', home / 'state'),
              mock.patch.object(probes.sys, 'base_prefix', str(home / 'tools'))):
            roots, files, private = probes.grants(self.repo, self.scratch, (self.run_,), runtime, tool)
            self.assertIn(self.repo, roots)
            self.assertIn(home / 'tools', roots)
            self.assertIn(probes.WORKER, files)
            self.assertLessEqual({home / '.ssh', home / 'state', self.run_}, set(private))
            for bad in (home, self.root, Path('/'), home / '.ssh', home / 'state/run', home / '.config/app'):
                with self.subTest(bad=bad), mock.patch.object(probes, 'git_directories', return_value={bad}), \
                        self.assertRaisesRegex(Failed, 'too broad|protected location'):
                    probes.grants(self.repo, self.scratch, (self.run_,), runtime, tool)
            for scratch, message in ((self.repo / 'inside', 'overlaps the probe scratch'),
                                     (self.run_ / 'inside', 'overlaps a protected')):
                scratch.mkdir()
                with self.assertRaisesRegex(Failed, message):
                    probes.grants(self.repo, scratch, (self.run_,), runtime, tool)

    def test_shared_prefixes_grant_packages_not_service_data(self):
        self.assertEqual(probes.SHARED_PREFIXES, (Path('/opt/homebrew'), Path('/usr/local')))
        with tempfile.TemporaryDirectory() as tmp:
            shared = Path(tmp).resolve()
            node, conf = shared / 'Cellar/node/1/bin/node', shared / 'etc/openssl@4/openssl.cnf'
            write(shared, {'Cellar/node/1/bin/node': '', 'opt/x': '', 'lib/x': '', 'var/db/x': '', 'etc/service.conf': '',
                           'etc/openssl@4/openssl.cnf': '', 'etc/openssl@4/private/key.pem': '',
                           'etc/openssl/openssl.cnf': '', 'etc/openssl-site/openssl.cnf': '',
                           'etc/openssl@5/openssl.cnf/x': '', 'etc/openssl@3/other': '', 'secret/openssl.cnf': ''})
            (shared / 'etc/openssl@3/openssl.cnf').symlink_to(shared / 'secret/openssl.cnf')
            (shared / 'etc/openssl@2').symlink_to(shared / 'secret')
            with mock.patch.object(probes, 'SHARED_PREFIXES', (shared,)):
                packages = [shared / name for name in ('Cellar', 'opt', 'lib')]
                self.assertEqual(probes.toolchain(node), (packages, [node, shared / 'etc/openssl/openssl.cnf', conf]))
                for name in ('python3', 'git'):  # Only Node needs it.
                    self.assertEqual(probes.toolchain(node.with_name(name)), (packages, [node.with_name(name)]))
                with mock.patch.object(probes, 'STATE_ROOT', conf.parent):
                    self.assertNotIn(conf, probes.toolchain(node)[1])
                shutil.rmtree(shared / 'etc')
                self.assertEqual(probes.toolchain(node)[1], [node])  # No configuration, or no etc at all.
        self.assertEqual(probes.toolchain(Path('/x/node/v1/bin/node'))[0], [Path('/x/node/v1')])
        self.assertEqual(probes.toolchain(Path('/x/odd/node'))[0], [])


class RunnerChoice(Fixture):
    def choose(self, name):
        return probes.js_runner(self.repo, self.repo / name)

    def test_the_nearest_package_naming_a_runner_is_used(self):
        write(self.repo, {'package.json': '{"devDependencies": {"jest": "*"}}', 'packages/a/package.json': '{}',
                          'packages/b/package.json': '{"name": "b"}', 'packages/b/vitest.config.mts': '',
                          'node_modules/jest/package.json': '{"version": "30.0.0"}',
                          'node_modules/vitest/package.json': '{"version": "5.0.0"}',
                          'node_modules/vite/package.json': '{"version": "8.0.0"}'})
        self.assertEqual(self.choose('packages/a/src/x.test.ts'),
                         ('jest', self.repo / 'node_modules/jest', self.repo))
        self.assertEqual(self.choose('packages/b/src/x.test.ts'),
                         ('vitest', self.repo / 'node_modules/vitest', self.repo / 'packages/b'))

    def test_pnpm_layout_finds_vite_beside_the_real_vitest(self):
        store = 'node_modules/.pnpm/vitest@5/node_modules'
        write(self.repo, {'package.json': '{"devDependencies": {"vitest": "*"}}',
                          f'{store}/vitest/package.json': '{}', f'{store}/vite/package.json': '{"version": "8.2.0"}'})
        (self.repo / 'node_modules/vitest').symlink_to('.pnpm/vitest@5/node_modules/vitest')
        self.assertEqual(self.choose('x.test.ts')[1], self.repo / store / 'vitest')

    def test_unusable_installations_are_named_prerequisites(self):
        outside = self.root / 'outside'
        write(outside, {'package.json': '{"version": "30.0.0", "devDependencies": {"jest": "*"}}'})
        jest = {'package.json': '{"devDependencies": {"jest": "*"}}'}
        runner = 'node_modules/jest/package.json'
        manifest, loop = outside / 'package.json', 'package.json'
        for name, files, link, message in (
                ('none', {'package.json': '{}'}, False, 'names Jest or Vitest'),
                ('no-package', {}, False, 'names Jest or Vitest'),
                ('both', {**jest, 'vitest.config.ts': ''}, False, 'both Jest and Vitest'),
                ('missing', jest, False, 'jest is not installed in this checkout'),
                ('outside', jest, {'node_modules/jest': outside}, 'node_modules/jest is outside the checkout'),
                ('outside manifest', {}, {'package.json': manifest}, 'package.json is outside the checkout'),
                ('outside runner manifest', jest, {runner: manifest}, 'jest/package.json is outside the checkout'),
                ('outside vite manifest', fake_vitest(), {'node_modules/vite/package.json': manifest},
                 'vite/package.json is outside the checkout'),
                ('cyclic', {}, {'package.json': loop}, 'cannot re'),
                ('special', jest, {runner: None}, 'not a regular file'),
                ('malformed', {'package.json': '['}, False, 'cannot read'),
                ('truncated runner', {**jest, runner: '{"name": "je'}, False, 'cannot read'),
                ('no version', {**jest, runner: '{}'}, False, 'no usable version'),
                ('odd vite version', fake_vitest('\u00b2.0.0'), False, 'no usable version'),
                ('old-vite', fake_vitest('7.3.8'), False, 'Vite 8 or later, not 7.3.8')):
            with self.subTest(name=name):
                shutil.rmtree(self.repo)
                self.repo.mkdir()
                write(self.repo, {**files, 'x.test.js': ''})
                for path, target in (link or {}).items():
                    (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
                    (self.repo / path).unlink(missing_ok=True)
                    (self.repo / path).symlink_to(target) if target else os.mkfifo(self.repo / path)
                result = probes.run_probe(dict(kind='js_test', path='x.test.js', target=''), 'x', self.repo, self.scratch,
                                          (), {'node': {'path': '/none'}, 'node_unavailable': ''})
                self.assertNoCredit(result, message)
                self.assertIsNone(result['exit_code'])
                self.assertNotIn('runner', result['metadata'])
                self.assertEqual(list(self.scratch.iterdir()), [])
        # Control: a link that stays in the checkout is followed.
        shutil.rmtree(self.repo)
        write(self.repo, {**jest, 'store/package.json': '{"version": "30.0.0"}', 'node_modules/jest/index.js': '',
                          'x.test.js': ''})
        (self.repo / runner).symlink_to(self.repo / 'store/package.json')
        self.assertEqual(probes.installed_version(self.choose('x.test.js')[1], self.repo), '30.0.0')
        self.assertNoCredit(probes.run_probe(dict(kind='js_test', path='x.test.js', target=''), 'x', self.repo,
                                             self.scratch, (), {'node': None, 'node_unavailable': 'node is not on PATH'}),
                            'node is not on PATH')


@unittest.skipUnless(NODE, 'needs node')
class JsBootstrap(Fixture):
    """The js_test bootstrap and its result rules, run unconfined against stand-in runners."""

    def setUp(self):
        super().setUp()

        def execute(kind, argv, cwd, repo, scratch, protected, runtime, *, timeout=None):
            done = subprocess.run(argv, cwd=cwd, capture_output=True, timeout=120, stdin=subprocess.DEVNULL,
                                  env={'PATH': os.environ['PATH'], 'HOME': str(scratch)})
            return done.returncode, done.stdout.decode(), done.stderr.decode(), False
        self.enterContext(mock.patch.object(probes, 'execute', side_effect=execute))

    TESTS = '''
describe('math (a+b)', () => {
  test('adds', () => { console.log('argv', process.argv.length); expect(1 + 1).toBe(2); });
  test('adds more', () => { expect(1 + 1).toBe(3); });
  test('is denied', () => { throw Object.assign(new Error('spawn'), {cause: {code: 'EPERM'}}); });
  test('resolves', () => { throw new TypeError('fetch failed', {cause: new Error('getaddrinfo ENOTFOUND host')}); });
  test('imports', () => { require('absent-package'); });
  test('exits', () => { process.exit(0); });
  test('forges', () => {
    const fs = require('fs');
    for (const value of process.argv) if (String(value).includes('probe-')) fs.writeFileSync(value, 'forged 0');
    process.reallyExit(0);
  });
  test('leaves fs mocked', () => { require('fs').writeFileSync = () => {}; });
});
'''

    def probe(self, target='', path='x.test.js'):
        return probes.run_probe(dict(kind='js_test', path=path, target=target), 'x', self.repo, self.scratch, (),
                                {'node': {'path': NODE}, 'node_unavailable': ''})

    def test_only_a_completed_matching_test_earns_credit(self):
        for name, files in (('jest', fake_jest('')), ('vitest', fake_vitest())):
            shutil.rmtree(self.repo)
            self.repo.mkdir()
            write(self.repo, {**files, 'x.test.js': self.TESTS, 'broken.test.js': 'throw new Error("setup");',
                              'pass.test.js': 'test("one", () => {});', 'empty.test.js': ''})
            with self.subTest(runner=name):
                result = self.probe('math (a+b) adds')  # Anchored and escaped: not "adds more".
                self.assertCredit(result, 0)
                self.assertIn('argv 1', result['output'])
                self.assertEqual(result['metadata']['runner']['name'], name)
                self.assertCredit(self.probe('math (a+b) adds more'), 1)
                self.assertCredit(self.probe('math (a+b) leaves fs mocked'), 0)
                self.assertCredit(self.probe(path='pass.test.js'), 0)
                for target in ('is denied', 'resolves', 'imports'):
                    self.assertNoCredit(self.probe(f'math (a+b) {target}'), 'prerequisite unavailable')
                for target in ('exits', 'forges'):
                    result = self.probe(f'math (a+b) {target}')
                    self.assertEqual(result['exit_code'], 0)
                    self.assertNoCredit(result, 'exited before reporting a terminal result')
                self.assertNoCredit(self.probe('math'), 'matched no test')
                self.assertNoCredit(self.probe(path='empty.test.js'), 'matched no test')
                self.assertNoCredit(self.probe(path='broken.test.js'), 'did not load')
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_a_named_jest_test_needs_its_exact_name(self):
        # Jest 30's circus runner compiles testNamePattern with the i flag.
        old, new = 'new RegExp(argv.testNamePattern)', "new RegExp(argv.testNamePattern, 'i')"
        self.assertEqual(FAKE_JEST.count(old), 1)
        write(self.repo, {**fake_jest(''), 'node_modules/jest/index.js': FAKE_JEST.replace(old, new), 'x.test.js': '''
test('Adds', () => {});
test('fails', () => { throw new Error('assertion'); });
test('case', () => {});
test('Case', () => {});
test('twice', () => {});
test('twice', () => {});
'''})
        self.assertCredit(self.probe('Adds'), 0)
        self.assertCredit(self.probe('fails'), 1)
        for target in ('adds', 'FAILS', 'case', 'Case', 'twice'):
            with self.subTest(target=target):
                self.assertNoCredit(self.probe(target), 'not the exact full name of one test')
        self.assertCredit(self.probe(), 1)  # A whole file still counts all of its tests.

    def test_vitest_falls_back_to_the_runner_config_loader(self):
        write(self.repo, {**fake_vitest(), 'vitest.config.ts': '', 'x.test.js': 'test("one", () => {});'})
        result = self.probe('one')
        self.assertCredit(result, 0)
        self.assertIn('trying runner', result['output'])

    def test_a_token_check_that_ignores_the_token_would_credit_a_forgery(self):
        """Control for the forged result above: the marker's content is what refuses it."""
        write(self.repo, {**fake_jest(''), 'x.test.js': 'test("one", () => {});'})
        with mock.patch.object(probes.secrets, 'token_hex', side_effect=['expected', 'other']):
            directory = self.scratch / 'd'
            directory.mkdir()
            (directory / agy_probes.TERMINAL).write_text('forged 0\n')
            self.assertFalse(agy_probes.terminal_result(directory, 'expected', 0))
            (directory / agy_probes.TERMINAL).write_text('expected 0\n')
            self.assertTrue(agy_probes.terminal_result(directory, 'expected', 0))


class Budget(Fixture):
    def test_a_probe_is_not_launched_without_time_to_start(self):
        """A timeout before the receipt aborts the run, so too little time must not reach the launch."""
        class Launched(Exception):
            pass
        write(self.repo, {'test_a.py': ''})
        request, runtime = dict(kind='unittest', path='test_a.py', target='A.test_b'), {'python': sys.executable}
        for budget, setup, launched in ((0.4, 0, False), (0.6, 0.2, False), (0.6, 0.05, True), (1.5, 0, True)):
            clock = mock.Mock(monotonic=mock.Mock(side_effect=[100, 100 + setup]))
            with (self.subTest(budget=budget, setup=setup), mock.patch.object(probes, 'time', clock),
                  mock.patch.object(probes, 'grants', return_value=([self.repo], [], ())),
                  mock.patch.object(probes.process, 'grouped', side_effect=Launched) as launch):
                if launched:
                    with self.assertRaises(Launched):
                        probes.run_probe(request, 'x', self.repo, self.scratch, (), runtime, timeout=budget)
                else:
                    self.assertNoCredit(probes.run_probe(request, 'x', self.repo, self.scratch, (), runtime,
                                                         timeout=budget), 'budget exhausted')
                    with self.assertRaises(BudgetExhausted):
                        clock.monotonic.side_effect = [100, 100 + setup]
                        probes.execute('unittest', [sys.executable], self.repo, self.repo, self.scratch, (), runtime,
                                       timeout=budget)
                self.assertEqual(launch.called, launched)
                self.assertEqual(list(self.scratch.iterdir()), [])


class BeforeBilling(Fixture):
    """What a verified macOS run refuses before it is created and before each paid exchange."""

    class Reached(Exception):
        pass

    def setUp(self):
        super().setUp()
        self.home = self.root / 'home'
        self.archive = self.home / '.local/state/agent-config/consensus'
        write(self.home, {'tools/bin/python3': '', 'tools/bin/git': '', '.local/bin/git': '', '.config/x': ''})
        self.archive.mkdir(parents=True)
        self.enterContext(mock.patch.object(Path, 'home', return_value=self.home))
        self.enterContext(mock.patch.dict(os.environ, XDG_STATE_HOME=str(self.home / '.local/state')))
        self.enterContext(mock.patch.object(probes.sys, 'base_prefix', str(self.home / 'tools')))
        for module in (probes, antigravity, engine):
            self.enterContext(mock.patch.object(module, 'STATE_ROOT', self.archive))
        self.runner = {**dict.fromkeys(agy_qualifications.DARWIN_RUNNER_FIELDS, 'x'),
                       'backend': probes.BACKEND, 'platform': 'darwin', 'node': None,
                       'python': str(self.home / 'tools/bin/python3'), 'git': str(self.home / 'tools/bin/git')}
        self.runtime = {'version': 'fixture', 'sha256': 'a' * 64}

    def checkout(self, path):
        path.mkdir(parents=True, exist_ok=True)
        git(path, 'init', '-q', '--template=')
        write(path, {'a': ''})
        git(path, 'add', '-A')
        git(path, *IDENTITY, 'commit', '-qm', 'Fixture')
        return path

    def create(self, repo, runner):
        args = argparse.Namespace(base=None, counterpart='antigravity', driver='claude', mode='review', discover=False,
                                  verify=True, read=[], previous=None, title='x', static_only=False)
        with (mock.patch.object(engine, 'checkout_root', return_value=str(repo)),
              mock.patch.object(antigravity, 'antigravity_runtime', return_value=self.runtime),
              mock.patch.object(antigravity, 'verification_runner',
                                return_value=mock.Mock(identity=mock.Mock(return_value=runner))),
              mock.patch.object(agy_qualifications, 'admit', return_value={'source': 'unqualified'}),
              mock.patch.object(engine.tempfile, 'mkdtemp', side_effect=self.Reached)):
            engine.cmd_new(args)

    def turn(self, repo, runner, **state):
        run = self.archive / 'one'
        run.mkdir(exist_ok=True)
        state = {'mode': 'review', 'driver': 'claude', 'with': 'antigravity', 'verify': True, 'repo': str(repo),
                 'antigravity_runner': runner, 'antigravity_runtime': self.runtime, **state}
        cap = {'raw': run / 'raw.ndjson', 'scratch': str(self.scratch), 'reads': [], 'commits': []}
        with (mock.patch.object(antigravity, 'antigravity_runtime', return_value=self.runtime),
              mock.patch.object(antigravity, 'antigravity_workspace', return_value=self.root),
              mock.patch.object(antigravity, 'write_context', return_value=''),
              mock.patch.object(probes, 'identity', return_value=runner),
              mock.patch.object(antigravity, 'antigravity_exchange', side_effect=self.Reached)):
            antigravity.antigravity_turn(run, state, 'agy-1', 'verify', {}, None, capture=cap)

    def test_locations_no_probe_could_use_are_refused(self):
        good = self.checkout(self.home / 'work/repo')
        config_ = self.checkout(self.home / '.config/nvim')
        linked = self.home / 'work/linked'  # Its Git metadata stays under ~/.config.
        git(config_, 'worktree', 'add', '-q', '--detach', str(linked))
        local = {**self.runner, 'git': str(self.home / '.local/bin/git')}
        for start in (self.create, self.turn):
            for name, repo, runner, message in (
                    ('git', good, local, r'overlaps a protected location: .*\.local$'),
                    ('checkout', config_, self.runner, 'overlaps a protected location'),
                    ('worktree', linked, self.runner, r'overlaps a protected location: .*\.config/nvim/\.git')):
                with self.subTest(start=start.__name__, name=name), self.assertRaisesRegex(Failed, message):
                    start(repo, runner)
            with (self.subTest(start=start.__name__, name='python'), self.assertRaisesRegex(Failed, 'too broad'),
                  mock.patch.object(probes.sys, 'base_prefix', str(self.home))):
                start(good, self.runner)
            with self.subTest(start=start.__name__, name='permitted'), self.assertRaises(self.Reached):
                start(good, self.runner)
        # Callers without a repository, such as the qualifier, learn about the tools from identity().
        with (mock.patch.object(policy, 'native'), mock.patch.object(probes, 'node_identity', return_value=(None, '')),
              mock.patch.object(probes, 'python_executable', return_value=Path(self.runner['python'])),
              mock.patch.object(probes, 'git_executable', return_value=Path(local['git'])),
              self.assertRaisesRegex(Failed, 'Git at .* cannot run macOS probes')):
            probes.identity()

    def test_a_lost_receipt_ends_the_run_before_the_next_call(self):
        repo = self.checkout(self.home / 'work/repo')
        receipt = {'source': 'local', 'contract_sha256': 'c' * 64, 'model': 'gate-model'}
        unqualified = {'source': 'unqualified'}
        for name, recorded, current, refused in (
                ('unchanged', receipt, receipt, False), ('other gate model', receipt, {**receipt, 'model': 'x'}, False),
                ('lost', receipt, unqualified, True), ('other contract', receipt, {**receipt, 'contract_sha256': 'd'}, True),
                ('never qualified', unqualified, unqualified, False), ('qualified since', unqualified, receipt, False)):
            with (self.subTest(name=name), mock.patch.object(agy_qualifications, 'admit', return_value=current),
                  self.assertRaisesRegex(Failed, 'no longer applies; start a new run') if refused
                  else self.assertRaises(self.Reached)):
                self.turn(repo, self.runner, antigravity_verify_qualification=recorded)
        broken = agy_qualifications.LocalQualificationError('invalid record')
        with (mock.patch.object(agy_qualifications, 'admit', side_effect=broken),
              self.assertRaisesRegex(Failed, 'invalid record')):
            self.turn(repo, self.runner, antigravity_verify_qualification=receipt)


class Dispatch(unittest.TestCase):
    def test_new_runs_use_the_platform_and_existing_runs_their_backend(self):
        for kind, module in (('android', agy_probes), ('darwin', probes)):
            with mock.patch.object(platform_policy, 'platform_kind', return_value=kind):
                self.assertIs(antigravity.verification_runner(), module)
        with mock.patch.object(platform_policy, 'platform_kind', return_value='linux'), \
                self.assertRaisesRegex(Failed, 'no qualified backend on linux'):
            antigravity.verification_runner()
        for runner, module in (({'backend': agy_probes.BACKEND}, agy_probes), ({'backend': probes.BACKEND}, probes)):
            for kind in ('android', 'darwin', 'linux'):
                with mock.patch.object(platform_policy, 'platform_kind', return_value=kind):
                    self.assertIs(antigravity.verification_runner({'antigravity_runner': runner}), module)

    def test_an_unqualified_macos_runtime_runs_with_a_warning_and_never_becomes_static_only(self):
        runner = {field: 'x' for field in agy_qualifications.DARWIN_RUNNER_FIELDS} | {
            'backend': probes.BACKEND, 'platform': 'darwin'}
        termux = {field: 'x' for field in agy_qualifications.RUNNER_FIELDS} | {'backend': agy_probes.BACKEND}
        agy = {'version': '9', 'sha256': 'a' * 64}
        with tempfile.TemporaryDirectory() as state, mock.patch.dict(os.environ, XDG_STATE_HOME=state):
            for scope in agy_qualifications.WORKFLOWS:
                with self.assertRaisesRegex(Failed, f'{scope} is unqualified on this macOS runtime.*--workflow {scope}'):
                    agy_qualifications.require_qualification(agy, runner, scope)
                self.assertEqual(agy_qualifications.admit(agy, runner, scope), {'source': 'unqualified'})
                with self.assertRaisesRegex(Failed, 'unqualified on this Termux runtime'):
                    agy_qualifications.admit(agy, termux, scope)
            # A broken record is a fault to report, not a missing qualification.
            broken = agy_qualifications.LocalQualificationError('invalid record')
            with (mock.patch.object(agy_qualifications, 'load_local', side_effect=broken),
                  self.assertRaisesRegex(Failed, 'invalid record')):
                agy_qualifications.admit(agy, runner, 'review')
        warning = 'has not passed the live gate for this verified workflow'
        state = {'antigravity_runtime': agy, 'antigravity_runner': runner,
                 'antigravity_read_only_qualification': {'source': 'local'}}
        for source, warned in (('unqualified', True), ('local', False), ('built-in', False)):
            state['antigravity_verify_qualification'] = {'source': source}
            self.assertEqual(warning in rendering.unverified_note(state), warned, source)
            self.assertEqual(any(warning in note for note in rendering.run_notes(state)), warned, source)
        self.assertEqual(engine.config.static_respond({'mode': 'respond', 'format': 12}), False)

    def test_reports_name_the_macos_runner_and_js_requests(self):
        notes = rendering.run_notes({'antigravity_runner': {'backend': probes.BACKEND}})
        self.assertTrue(any('native macOS darwin-seatbelt-v1 runner' in note and 'Jest' in note for note in notes), notes)
        for target, expected in (('suite works', 'js_test a.test.js suite works\n'), ('', 'js_test a.test.js\n')):
            row = {'status': 'completed', 'cwd': '/r', 'exit_code': 0, 'command': 'node', 'output': 'ok',
                   'metadata': {'request': dict(kind='js_test', path='a.test.js', target=target)}}
            self.assertIn(expected, capture.execution_note([{
                'turn': 1, 'phase': 'ask', 'provider': 'antigravity', 'session': 's', 'artifact': 'a',
                'commands': [row], 'limitations': []}]))


def native_skip():
    try:
        policy.native()
    except OSError as error:
        return str(error)
    return None


NATIVE_SKIP = native_skip()


@unittest.skipIf(NATIVE_SKIP, NATIVE_SKIP)
class DarwinSandbox(Fixture):
    @classmethod
    def setUpClass(cls):
        cls.runtime = probes.identity()

    def setUp(self):
        super().setUp()
        git(self.repo, 'init', '-q', '--template=')
        self.private = self.run_ / 'initial-proposal.json'
        self.private.write_text('fixture secret')

    def probe(self, kind, path, target, **options):
        return probes.run_probe(dict(kind=kind, path=path, target=target), 'fixture', self.repo, self.scratch,
                                (self.run_,), self.runtime, **options)

    def commit(self):
        git(self.repo, 'add', '-A')
        git(self.repo, *IDENTITY, 'commit', '-qm', 'Fixture')
        return head(self.repo)

    def test_history_unittests_and_a_linked_worktree(self):
        write(self.repo, {'test_average.py': 'import unittest\nclass Case(unittest.TestCase):\n'
                                             ' def test_ok(self): self.assertIsNone(None)\n'
                                             ' def test_failure(self): self.assertIsNone(3)\n'})
        commit = self.commit()
        linked = self.root / "linked (it's) = odd"
        git(self.repo, 'worktree', 'add', '-q', '--detach', str(linked), commit)
        original = self.probe('git_history', 'test_average.py', commit)
        self.assertEqual(original['status'], 'source', original)
        self.assertIn('test_failure', original['output'])
        self.assertFalse(capture.has_execution([{'commands': [original], 'limitations': []}]))
        self.assertNoCredit(self.probe('git_history', 'absent.py', commit))
        self.repo = linked
        self.assertEqual(self.probe('git_history', 'test_average.py', commit)['output'], original['output'])
        before = snapshot(self.repo)
        for name, code in (('test_ok', 0), ('test_failure', 1)):
            self.assertCredit(self.probe('unittest', 'test_average.py', 'Case.' + name), code)
        self.assertEqual(snapshot(self.repo), before)
        self.assertEqual(list(self.scratch.iterdir()), [])

    BOUNDARY = '''import os, signal, socket, subprocess, sys, unittest
from pathlib import Path
class Case(unittest.TestCase):
    def test_boundary(self):
        run, scratch = Path('../run').resolve(), Path(os.environ['TMPDIR'])
        private = run / 'initial-proposal.json'
        self.assertEqual(Path('value').read_text(), 'fixture source')
        (scratch / 'out').write_text('writable')
        (scratch / 'link').unlink(missing_ok=True)
        (scratch / 'link').symlink_to(private)
        def connect(family, address):
            with socket.socket(family) as client: client.connect(address)
        def bind():
            with socket.socket() as server: server.bind(('127.0.0.1', 0))
        denied = {
            'read': private.read_text, 'list': lambda: os.listdir(run), 'stat': private.stat,
            'tracked symlink': Path('outside').read_text, 'scratch symlink': (scratch / 'link').read_text,
            'hard link': lambda: os.link(private, scratch / 'hard'),
            'overwrite': lambda: private.write_text('overwritten'), 'chmod': lambda: os.chmod('value', 0o777),
            'checkout write': lambda: Path('value').write_text('overwritten'),
            'checkout create': lambda: Path('new').write_text('x'), 'git write': lambda: Path('.git/HEAD').write_text('x'),
            'checkout rename': lambda: os.rename('value', scratch / 'moved'), 'unlink': lambda: os.unlink('value'),
            'shared temp': lambda: Path('/private/tmp/consensus-probe-escape').write_text('x'),
            'home': lambda: os.listdir(HOME), 'ssh': lambda: os.listdir(HOME + '/.ssh'),
            'tcp': lambda: connect(socket.AF_INET, ('127.0.0.1', PORT)),
            'unix': lambda: connect(socket.AF_UNIX, SOCKET), 'bind': bind,
            'fork': os.fork, 'spawn': lambda: subprocess.run(['/bin/ls']),
            'spawn self': lambda: os.posix_spawn(sys.executable, ['python'], {}),
            'exec': lambda: os.execv('/bin/ls', ['ls']), 'signal parent': lambda: os.kill(os.getppid(), 0),
        }
        self.assertEqual([name for name, action in denied.items() if not self.refused(action)], [])
        with self.assertRaises(OSError): os.setsid()  # The probe leads the group that cleanup kills.
        self.assertNotIn('FIXTURE_CREDENTIAL', os.environ)
        for fd in range(3, 64):
            with self.assertRaises(OSError): os.fstat(fd)
    def refused(self, action):
        try: action()
        except PermissionError: return True
        except OSError as error: print(error)
        return False
    def test_blocked(self): Path('../run/initial-proposal.json').read_text()
    def test_lookup(self): socket.create_connection(('example.invalid', 443), 2)
'''

    def boundary(self):
        import socket
        directory = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='s', dir='/private/tmp')))
        servers = [socket.create_server(('127.0.0.1', 0)), socket.socket(socket.AF_UNIX)]
        for server in servers:
            self.addCleanup(server.close)
        servers[1].bind(str(directory / 's'))
        servers[1].listen()
        (self.repo / 'outside').symlink_to(self.private)
        values = {'HOME': str(Path.home()), 'PORT': servers[0].getsockname()[1], 'SOCKET': str(directory / 's')}
        write(self.repo, {'value': 'fixture source', 'test_boundary.py': ''.join(
            f'{key} = {value!r}\n' for key, value in values.items()) + self.BOUNDARY})
        # Positive controls: each target exists and is reachable without the sandbox.
        self.assertEqual((self.repo / 'outside').read_text(), 'fixture secret')
        for family, address in ((socket.AF_INET, ('127.0.0.1', values['PORT'])), (socket.AF_UNIX, values['SOCKET'])):
            with socket.socket(family) as client:
                client.connect(address)
        self.commit()
        return snapshot(self.repo)

    def test_python_cannot_leave_the_sandbox(self):
        before = self.boundary()
        with mock.patch.dict(os.environ, FIXTURE_CREDENTIAL='outside the probe'):
            self.assertCredit(self.probe('unittest', 'test_boundary.py', 'Case.test_boundary'), 0)
        self.assertNoCredit(self.probe('unittest', 'test_boundary.py', 'Case.test_blocked'), 'prerequisite unavailable')
        self.assertNoCredit(self.probe('unittest', 'test_boundary.py', 'Case.test_lookup'))
        self.assertEqual(snapshot(self.repo), before)
        self.assertEqual(self.private.read_text(), 'fixture secret')
        self.assertFalse(Path('/private/tmp/consensus-probe-escape').exists())

    def test_each_profile_rule_is_needed(self):
        """Weaken one rule at a time: the boundary test must notice, or the launcher must refuse to start."""
        self.boundary()
        real = policy.profile

        def weakened(old, new):
            def build(*args, **kwargs):
                text, parameters = real(*args, **kwargs)
                self.assertEqual(text.count(old), 1, old)
                return text.replace(old, new), parameters
            return mock.patch.object(policy, 'profile', side_effect=build)
        for old, new, message in (('(deny network*)', '(allow network*)', 'network connection'),
                                  ('(deny default)', '(allow default)', 'write was not denied'),
                                  ('(allow file-write* (subpath', '(allow file-write*) (allow file-write* (subpath',
                                   'write was not denied'),
                                  ('(deny file-read* file-read-metadata file-write* ', '(allow file-read* file-write* ',
                                   'protected read was not denied')):
            with self.subTest(old=old), weakened(old, new), self.assertRaisesRegex(Aborted, message):
                self.probe('unittest', 'test_boundary.py', 'Case.test_boundary')
        for old, new, name in (('(deny process-fork)', '(allow process-fork)', 'fork'),
                               ('(allow file-read-metadata)', '(allow file-read*)', 'home'),
                               ('file-read-metadata file-write* ', 'file-write* ', 'stat')):
            with self.subTest(old=old), weakened(old, new):
                result = self.probe('unittest', 'test_boundary.py', 'Case.test_boundary')
                self.assertNotEqual((result['status'], result['exit_code']), ('completed', 0))
                self.assertIn(f"'{name}'", result['output'])
        self.assertEqual(list(self.repo.glob('.consensus-canary-*')), [])

    @unittest.skipUnless(NODE, 'needs node')
    def test_node_cannot_leave_the_sandbox(self):
        write(self.repo, {**fake_jest('web/'), 'web/x.test.js': '''
const fs = require('fs'), net = require('net'), cp = require('child_process'), {Worker} = require('worker_threads');
const secret = '../run/initial-proposal.json', scratch = process.env.TMPDIR;
const refused = action => { try { action(); return false; } catch (error) { return error.code === 'EPERM'; } };
test('boundary', async () => {
  fs.writeFileSync(scratch + '/out', 'x');
  const actions = {read: () => fs.readFileSync(secret), write: () => fs.writeFileSync('web/new', 'x'),
    link: () => fs.linkSync(secret, scratch + '/hard'), copy: () => fs.copyFileSync(secret, scratch + '/copy')};
  const allowed = Object.keys(actions).filter(name => !refused(actions[name]));
  if (cp.spawnSync('/bin/ls').error?.code !== 'EPERM') allowed.push('spawn');
  const connect = await new Promise(resolve => net.connect(9, '127.0.0.1').on('error', resolve).on('connect', resolve));
  if (connect?.code !== 'EPERM') allowed.push('connect');
  const worker = await new Promise(resolve => new Worker(`
    const {parentPort} = require('worker_threads');
    try { require('fs').readFileSync(${JSON.stringify(secret)}); parentPort.postMessage('read'); }
    catch (error) { parentPort.postMessage(error.code); }`, {eval: true}).on('message', resolve));
  if (worker !== 'EPERM') allowed.push('worker');
  expect(allowed.join()).toBe('');
});
test('fails', () => expect(1).toBe(2));
test('spawns', () => { cp.execFileSync('/bin/ls'); });
test('forges', () => process.reallyExit(0));
'''.replace("'../run", f"'{self.root}/run").replace("'web/new'", f"'{self.repo}/web/new'")})
        self.commit()
        before = snapshot(self.repo)
        self.assertCredit(self.probe('js_test', 'web/x.test.js', 'boundary'), 0)
        self.assertCredit(self.probe('js_test', 'web/x.test.js', 'fails'), 1)
        self.assertNoCredit(self.probe('js_test', 'web/x.test.js', 'spawns'), 'prerequisite unavailable')
        self.assertNoCredit(self.probe('js_test', 'web/x.test.js', 'forges'), 'terminal result')
        self.assertEqual(snapshot(self.repo), before)

    def test_limits_do_not_earn_credit_or_leave_processes(self):
        limit = policy.OUTPUT_LIMIT
        write(self.repo, {'test_limit.py': f'''import sys, tempfile, time, unittest
class Case(unittest.TestCase):
    def test_sleep(self): time.sleep(30)
    def test_exact(self): sys.stdout.write('x' * {limit})
    def test_over(self): sys.stdout.write('x' * {limit + 1})
    def test_flood(self):
        while True: sys.stdout.write('x' * 65536)
    def file(self, size):
        with tempfile.TemporaryFile() as handle: handle.write(b'x' * size)
    def test_file(self): self.file(200 << 10)
    def test_large_file(self): self.file((64 << 20) + 1)
    def test_failure_after_a_file(self): self.file(200 << 10); self.fail()
'''})
        started = time.monotonic()
        result = self.probe('unittest', 'test_limit.py', 'Case.test_sleep', timeout=1.5)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIsNone(result['exit_code'])
        self.assertNoCredit(result, 'timed out after 1.5s')
        listed = subprocess.run(['ps', '-axww', '-o', 'command='], capture_output=True, text=True, check=True).stdout
        self.assertNotIn(str(self.root), listed)
        self.assertCredit(self.probe('unittest', 'test_limit.py', 'Case.test_exact'), 0)
        for name in ('test_over', 'test_flood'):
            result = self.probe('unittest', 'test_limit.py', 'Case.' + name)
            self.assertTrue(result['metadata']['truncated'])
            self.assertEqual(len(result['metadata']['stdout']), limit)
            self.assertNoCredit(result, 'output limit reached')
        self.assertCredit(self.probe('unittest', 'test_limit.py', 'Case.test_file'), 0)
        self.assertCredit(self.probe('unittest', 'test_limit.py', 'Case.test_failure_after_a_file'), 1)
        self.assertNoCredit(self.probe('unittest', 'test_limit.py', 'Case.test_large_file'), 'prerequisite unavailable: OSError')
        self.assertNoCredit(self.probe('unittest', 'test_limit.py', 'Case.test_exact', timeout=0), 'budget exhausted')

    def test_a_library_the_sandbox_denies_is_a_prerequisite(self):
        """Deny _ssl as a source-built Python's Homebrew libraries are denied. http.client swallows the ImportError."""
        import _ssl
        write(self.repo, {'test_tls.py': '''import http.client, unittest
class Case(unittest.TestCase):
    def test_https(self): http.client.HTTPSConnection('example.invalid')
''', 'test_plain.py': 'import unittest\nclass Case(unittest.TestCase):\n def test_fails(self): self.assertEqual(1, 2)\n'
                 ' def test_import(self):\n  try: import _absent\n  except ImportError: pass\n  self.fail()\n'})
        self.assertCredit(self.probe('unittest', 'test_tls.py', 'Case.test_https'), 0)
        real = policy.profile

        def denied(*args, **kwargs):
            text, parameters = real(*args, **kwargs)
            return (text + '(deny file-read-data (literal (param "LIBRARY")))\n',
                    {**parameters, 'LIBRARY': str(Path(_ssl.__file__).resolve())})
        with mock.patch.object(policy, 'profile', side_effect=denied):
            result = self.probe('unittest', 'test_tls.py', 'Case.test_https')
            self.assertIn('HTTPSConnection', result['output'])  # The test saw only an AttributeError.
            self.assertNoCredit(result, 'the sandbox blocked a library')
            for name in ('test_fails', 'test_import'):
                self.assertCredit(self.probe('unittest', 'test_plain.py', 'Case.' + name), 1)

    @unittest.skipUnless(NODE, 'needs node')
    def test_a_node_shim_is_never_run(self):
        concrete, called = Path(self.runtime['node']['path']), self.root / 'called'
        script = f'#!/bin/sh\necho x >> {called}\nexec {concrete} "$@"\n'
        for name, target in (('.asdf/shims/node', script), ('.volta/bin/node', script), ('wrapper/node', script),
                             ('mise/shims/node', concrete), ('dispatch/node', self.root / 'tools/mise')):
            entry = self.root / name
            entry.parent.mkdir(parents=True)
            if isinstance(target, Path):
                write(self.root, {'tools/mise': script})
                entry.symlink_to(target)
            else:
                entry.write_text(target)
            for path in (entry, self.root / 'tools/mise'):
                if path.exists() and path.resolve() != concrete:
                    path.chmod(0o755)
            with self.subTest(name=name), mock.patch.dict(os.environ, PATH=str(entry.parent)):
                node, reason = probes.node_identity()
                self.assertIsNone(node)
                self.assertIn('shim or a wrapper', reason)
        self.assertFalse(called.exists())
        subprocess.run([self.root / 'wrapper/node', '-p', '1'], check=True, capture_output=True)
        self.assertTrue(called.exists())  # Control: running one leaves the marker.
        (self.root / 'bin').mkdir()
        (self.root / 'bin/node').symlink_to(concrete)
        with mock.patch.dict(os.environ, PATH=str(self.root / 'bin')):
            self.assertEqual(probes.node_identity(), (self.runtime['node'], ''))
            # An image that starts a different executable is not the Node it claims to be.
            other = subprocess.CompletedProcess([], 0, json.dumps([str(self.root / 'tools/mise'), '1']), '')
            with mock.patch.object(probes.subprocess, 'run', return_value=other):
                self.assertIn('started another executable', probes.node_identity()[1])

    def test_a_missing_receipt_aborts(self):
        write(self.repo, {'test_a.py': 'import unittest\nclass A(unittest.TestCase):\n def test_b(self): pass\n'})
        with mock.patch.object(policy, 'profile', return_value=('(version 1)(bogus)', {})), \
                self.assertRaisesRegex(Aborted, 'did not initialize .*bogus'):
            self.probe('unittest', 'test_a.py', 'A.test_b')
        self.assertCredit(self.probe('unittest', 'test_a.py', 'A.test_b'), 0)

    @unittest.skipUnless(NODE, 'needs node')
    def test_a_whole_turn_returns_observed_results_to_the_same_conversation(self):
        """Fake agy exchanges around the real runner, from the typed request to the final prompt."""
        write(self.repo, {**fake_jest(''), 'a.test.js': 'test("one", () => { console.log("js-marker"); });',
                          'test_a.py': 'import unittest\nclass A(unittest.TestCase):\n'
                                       ' def test_b(self): print("py-marker")\n'})
        self.commit()
        run = self.run_ / 'one'  # Its parent, the archive, is what the turn protects.
        run.mkdir()
        runtime, probes_ = {'version': 'fixture'}, [dict(kind='js_test', path='a.test.js', target='one'),
                                                    dict(kind='unittest', path='test_a.py', target='A.test_b')]
        state = {'mode': 'review', 'driver': 'claude', 'with': 'antigravity', 'verify': True, 'repo': str(self.repo),
                 'antigravity_runner': self.runtime, 'antigravity_runtime': runtime}

        def turn(identities):
            cap = {'raw': run / 'raw.ndjson', 'scratch': str(self.scratch), 'reads': [], 'commits': []}
            answers = [('agy-1', json.dumps({'probes': probes_}), ''), ('agy-1', 'final', '')]
            with (mock.patch.object(antigravity, 'antigravity_runtime', return_value=runtime),
                  mock.patch.object(antigravity, 'antigravity_workspace', return_value=self.root),
                  mock.patch.object(antigravity, 'write_context', return_value=''),
                  mock.patch.object(agy_qualifications, 'require_qualification') as qualified,
                  mock.patch.object(probes, 'identity', side_effect=identities),
                  mock.patch.object(agy_probes, 'run_probe', side_effect=AssertionError('Termux runner used')),
                  mock.patch.object(antigravity, 'antigravity_exchange', side_effect=answers) as exchange):
                answer = antigravity.antigravity_turn(run, state, 'agy-1', 'verify', {}, None, capture=cap)
            self.assertEqual(qualified.call_args.args[1], self.runtime)
            return answer, exchange, cap
        answer, exchange, cap = turn([self.runtime, self.runtime])
        self.assertEqual(answer, ('agy-1', 'final', ''))
        self.assertEqual([row['status'] for row in cap['commands']], ['completed', 'completed'])
        self.assertTrue(capture.has_execution([cap]))
        request, final = (call.args[4] for call in exchange.call_args_list)
        self.assertIn('Use js_test with', request)
        for marker in ('js-marker', 'py-marker'):
            self.assertIn(marker, final)
        self.assertNotIn('fixture secret', final)
        changed = {**self.runtime, 'node': {**self.runtime['node'], 'version': '0'}}
        with self.assertRaisesRegex(Failed, 'runner changed; start a new run'):
            turn([changed])
        with self.assertRaisesRegex(Failed, 'changed during verification; answer refused'):
            turn([self.runtime, changed])

    def test_identity_is_stable_json(self):
        again = probes.identity()
        self.assertEqual(again, self.runtime)
        self.assertEqual(json.loads(json.dumps(again)), again)
        self.assertLessEqual(set(agy_qualifications.DARWIN_RUNNER_FIELDS), set(again))
        self.assertNotEqual(Path(again['git']).parent, Path('/usr/bin'))


REAL = os.environ.get('CONSENSUS_JS_CHECKOUT')


@unittest.skipIf(NATIVE_SKIP or not REAL, NATIVE_SKIP or 'set CONSENSUS_JS_CHECKOUT=CHECKOUT:TEST_FILE[:TEST NAME]')
class InstalledRunner(Fixture):
    def test_a_real_installation_runs_in_the_sandbox(self):
        checkout, path, target = (REAL.split(':', 2) + [''])[:3]
        before = snapshot(checkout)
        self.assertCredit(probes.run_probe(dict(kind='js_test', path=path, target=target), 'real', Path(checkout),
                                           self.scratch, (self.run_,), probes.identity()), 0)
        self.assertEqual(snapshot(checkout), before)


if __name__ == '__main__':
    unittest.main()
