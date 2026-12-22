"""Typed Antigravity verification requests and observed macOS probe results.

The macOS counterpart of agy_probes, whose digest keys the built-in Termux qualifications: import
its helpers, and make macOS changes here.
"""
from pathlib import Path
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import sysconfig
import tempfile
import time

from . import agy_probes, agy_qualifications, darwin_policy as policy, platform_policy, process
from .config import LOCAL_OBJECTS, QUIET_GIT, STATE_ROOT
from .errors import Aborted, BudgetExhausted, Cancelled, Failed
from .integrity import git_directories
from .protocol import validate_utf8
from .storage import sha256

BACKEND = 'darwin-seatbelt-v1'
WORKER = Path(policy.__file__).resolve()
MAX_PROBES = agy_probes.MAX_PROBES
PROBE_TIMEOUT = 60  # The longest probe; the caller sizes the turn's probe budget from it.
STARTUP = 0.5  # Do not launch with less left: a timeout before the receipt aborts the run.
JS = 'js_test'
LIMITS = {  # kind: (seconds, resource limits). RLIMIT_CPU ends a spin that ignores the wall clock.
    JS: (PROBE_TIMEOUT, {'RLIMIT_CPU': 60, 'RLIMIT_FSIZE': 64 << 20, 'RLIMIT_NOFILE': 1024, 'RLIMIT_CORE': 0}),
    # Output has its own cap, so a test's files get the same room as a js_test's.
    'unittest': (agy_probes.PROBE_TIMEOUT, {'RLIMIT_CPU': 12, 'RLIMIT_FSIZE': 64 << 20,
                                            'RLIMIT_NOFILE': 256, 'RLIMIT_CORE': 0}),
    None: (agy_probes.PROBE_TIMEOUT, {'RLIMIT_CPU': 12, 'RLIMIT_FSIZE': policy.OUTPUT_LIMIT + 1,
                                      'RLIMIT_NOFILE': 256, 'RLIMIT_CORE': 0}),
}
REQUEST = json.loads(json.dumps(agy_probes.REQUEST))
REQUEST['properties']['probes']['items']['properties']['kind']['enum'] = [
    'git_history', 'unittest', JS, 'unsupported']
REQUEST_GUIDANCE = '''For this response, call finish with a probes array only. An empty array is valid.
Use git_history with a repo-relative file and an exact allowed commit as target.
Use unittest with an existing repo-relative test_*.py file and a Class.test_method target.
Use js_test with an existing repo-relative Jest or Vitest test file. Its target is one test's exact full name,
with the describe names and the test name joined by single spaces, or empty to run the whole file.
Use unsupported with an empty path and name the required prerequisite in target.
Consensus runs at most three probes. Select a unittest or js_test for runtime behavior when a matching test exists.
Git history supplies source evidence for check=static. Test targets must work in one process,
without networking, child processes or checkout writes, and with dependencies already installed in the checkout.
Allowed Git commits: '''
VERIFY_GUIDANCE = agy_probes.VERIFY_GUIDANCE.replace('single-process Termux sandbox', 'single-process macOS sandbox')
if VERIFY_GUIDANCE == agy_probes.VERIFY_GUIDANCE:
    raise ImportError('agy_probes.VERIFY_GUIDANCE no longer names its sandbox')

JS_FILE = re.compile(r'.+\.(?:test|spec)\.[cm]?[jt]sx?')
JS_SOURCE = re.compile(r'.+\.[cm]?[jt]sx?')
RUNNERS = ('jest', 'vitest')
CONFIG = re.compile(r'(jest|vitest)\.config\.(?:[cm]?[jt]s|json)')
VERSION = re.compile(r'[0-9]{1,6}\.[0-9A-Za-z.+-]{1,100}')
VITE_MAJOR = 8  # Earlier versions transform through an esbuild child process, which the sandbox denies.
# A name lookup never reaches the resolver from the sandbox, so Python reports it as gaierror
# rather than the PermissionError the shared unittest bootstrap recognizes.
PYTHON_PREREQUISITE = re.compile(r'^socket\.gaierror: ', re.MULTILINE)


def adapted(source, *changes):
    for old, new in changes:
        if source.count(old) != 1:
            raise ImportError(f'agy_probes.UNITTEST no longer has one {old.strip()!r}')
        source = source.replace(old, new)
    return source


# The shared bootstrap plus two sandbox effects. A file over RLIMIT_FSIZE raises EFBIG, because Python
# ignores SIGXFSZ. An extension module whose library is not granted fails to load, and callers such as
# http.client swallow that ImportError and fail later, so the loader itself has to remember it.
UNITTEST = adapted(
    agy_probes.UNITTEST,
    ('import importlib\n', 'import errno\nimport importlib\nimport importlib.machinery\n'),
    ('        if isinstance(current, (ModuleNotFoundError, PermissionError)):\n',
     '        if isinstance(current, (ModuleNotFoundError, PermissionError)) or (\n'
     '                isinstance(current, OSError) and current.errno == errno.EFBIG):\n'),
    ('sys.pycache_prefix = cache\n', '''sys.pycache_prefix = cache
blocked = []

def watch(name):
    load = getattr(importlib.machinery.ExtensionFileLoader, name)
    def watched(self, *args):
        try:
            return load(self, *args)
        except ImportError as error:
            if 'file system sandbox blocked' in str(error):
                blocked.append(str(error))
            raise
    setattr(importlib.machinery.ExtensionFileLoader, name, watched)

watch('create_module')
watch('exec_module')
'''),
    ('if result.errors or result.failures or result.unexpectedSuccesses:\n', '''if blocked:
    print(f'unittest prerequisite unavailable: the sandbox blocked a library: {blocked[0]}', file=sys.stderr)
    raise SystemExit(125)
if result.errors or result.failures or result.unexpectedSuccesses:
'''))

# Runs the project's own Jest or Vitest through its API, in this process. The token is written only after
# the runner returns, and argv is cleared first, so a test that exits early or writes its own report earns
# nothing. References are taken before any test can replace a method on a shared core module.
# A failure caused by the sandbox or a missing package is an unavailable prerequisite (125), not a failure.
JS_BOOTSTRAP = r'''
const fs = require('fs'), path = require('path'), {createRequire} = require('module'), {pathToFileURL} = require('url');
const {writeFileSync} = fs, exit = process.exit.bind(process), out = process.stdout, err = process.stderr;
const outWrite = out.write.bind(out), errWrite = err.write.bind(err);
const [runner, directory, file, target, scratch, marker, token] = process.argv.slice(1);
process.argv.length = 1;
const pattern = target && '^' + target.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '$';
const missing = new RegExp('\\b(?:EPERM|EACCES|EFBIG|ERR_MODULE_NOT_FOUND|MODULE_NOT_FOUND)\\b|\\bgetaddrinfo E[A-Z_]+'
                           + '|Cannot find (?:module|package)\\b');
function prerequisite(value, depth = 0, seen = new Set()) {
  if (typeof value === 'string') return missing.test(value) ? value.slice(0, 500) : '';
  if (!value || typeof value !== 'object' || depth > 6 || seen.has(value)) return '';
  seen.add(value);
  const parts = Array.isArray(value) ? value
    : ['code', 'message', 'stack', 'cause', 'errors', 'error'].map(key => value[key]);
  for (const part of parts) { const found = prerequisite(part, depth + 1, seen); if (found) return found; }
  return '';
}
function finish(code, note) {
  if (note) errWrite(note + '\n');
  if (code !== 125) writeFileSync(marker, `${token} ${code}\n`);
  outWrite('', () => errWrite('', () => exit(code)));
}
function decide(passed, failed, broken, reasons, inexact) {
  const reason = failed || broken ? prerequisite(reasons) : '';
  if (reason) return finish(125, `js_test prerequisite unavailable: ${reason}`);
  if (broken) return finish(125, 'js_test file or its setup did not load');
  if (!passed && !failed) return finish(125, 'js_test target matched no test that ran');
  if (inexact) return finish(125, 'js_test target is not the exact full name of one test that ran');
  finish(failed ? 1 : 0);
}
async function jest() {
  const {runCLI} = require(directory);
  const {results} = await runCLI({
    _: [file], $0: '', runTestsByPath: true, runInBand: true, ci: true, watch: false, watchAll: false, watchman: false,
    coverage: false, collectCoverage: false, notify: false, verbose: true, reporters: ['default'],
    cacheDirectory: path.join(scratch, 'jest'), ...(pattern && {testNamePattern: pattern}),
  }, [process.cwd()]);
  const suites = results.testResults.filter(suite => suite.testFilePath === file);
  const tests = suites.flatMap(suite => suite.testResults);
  const count = status => tests.filter(test => test.status === status).length;
  const failed = count('failed');
  // Jest ignores case in testNamePattern, so the pattern alone can run another test, or several.
  const ran = tests.filter(test => test.status === 'passed' || test.status === 'failed');
  decide(count('passed'), failed, results.numRuntimeErrorTestSuites || (!failed && !results.success),
         [suites.map(suite => [suite.testExecError, suite.failureMessage]),
          tests.map(test => [test.failureDetails, test.failureMessages])],
         target && (ran.length !== 1 || ran[0].fullName !== target));
}
async function vitest() {
  const entry = createRequire(path.join(directory, 'package.json')).resolve('vitest/node');
  const {startVitest} = await import(pathToFileURL(entry));
  const start = configLoader => startVitest('test', [file], {
    run: true, watch: false, pool: 'threads', fileParallelism: false, configLoader, coverage: {enabled: false},
    reporters: ['verbose'], ui: false, update: false, passWithNoTests: true, ...(pattern && {testNamePattern: pattern}),
  }, {cacheDir: path.join(scratch, 'vite')});
  // The default loader writes its bundle beside the config. native cannot load every config.
  let context;
  try { context = await start('native'); } catch (error) {
    errWrite(`native config loader failed, trying runner: ${String(error && error.message).slice(0, 300)}\n`);
    context = await start('runner');
  }
  const modules = context.state.getTestModules().filter(module => module.moduleId === file);
  const results = modules.flatMap(module => [...module.children.allTests()].map(test => test.result()));
  const count = state => results.filter(result => result.state === state).length;
  const errors = [...modules.flatMap(module => module.errors()), ...context.state.getUnhandledErrors()];
  const suites = modules.flatMap(module => [...module.children.allSuites()].flatMap(suite => suite.errors()));
  decide(count('passed'), count('failed'), errors.length + suites.length,
         [errors, suites, results.map(result => result.errors)]);
}
(runner === 'jest' ? jest() : vitest()).catch(
  error => finish(125, `js_test runner failed: ${String((error && error.stack) || error).slice(0, 2000)}`));
'''


def python_executable():
    """The interpreter image. A framework build's bin/python respawns Python.app, which needs a second
    executable grant, so launch that image directly."""
    base = Path(sys.base_prefix).resolve(strict=True)
    application = base / 'Resources/Python.app/Contents/MacOS/Python'
    if sysconfig.get_config_var('PYTHONFRAMEWORK') and application.is_file():
        return application.resolve(strict=True)
    return Path(sys.executable).resolve(strict=True)


def git_executable():
    """The Git image: /usr/bin/git is a launcher that starts the selected developer directory's Git."""
    found = shutil.which('git')
    if not found:
        raise OSError('git is not on PATH')
    path = Path(found).resolve(strict=True)
    if path.parent != Path('/usr/bin'):
        return path
    done = subprocess.run(['/usr/bin/xcrun', '--find', 'git'], stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=60)
    path = Path(done.stdout.strip() or '/')
    if done.returncode or not path.is_file():
        raise OSError(f'xcrun cannot find git: {done.stderr.strip()[:300]}')
    return path.resolve(strict=True)


SHARED_PREFIXES = (Path('/opt/homebrew'), Path('/usr/local'))
OPENSSL = re.compile(r'openssl(?:@[0-9][0-9.]*)?')


def openssl_configuration(shared):
    """Homebrew's own openssl.cnf files. One that is redirected or protected is left out, never followed."""
    private = protected_paths()
    return [path for path in sorted((shared / 'etc').glob('openssl*/openssl.cnf'))
            if OPENSSL.fullmatch(path.parent.name) and platform_policy.canonical_path(path) == path
            and stat.S_ISREG(path.lstat().st_mode)
            and not any(platform_policy.paths_overlap(path, location) for location in private)]


def toolchain(executable, prefix=None):
    """(directories, files) one tool needs. Homebrew's var and etc hold service data, so the shared prefixes
    contribute their package directories. Node also exits at startup if it may not read its OpenSSL
    configuration; Python and Git do not need it."""
    for shared in SHARED_PREFIXES:
        if executable.is_relative_to(shared):
            return ([path for path in (shared / 'Cellar', shared / 'opt', shared / 'lib') if path.is_dir()],
                    [executable, *(openssl_configuration(shared) if executable.name == 'node' else ())])
    if prefix is None and executable.parent.name == 'bin':
        prefix = executable.parent.parent
    return ([prefix] if prefix else []), [executable]


def protected_paths(extra=()):
    home = Path.home()
    return tuple(dict.fromkeys(platform_policy.canonical_path(path) for path in (
        *extra, STATE_ROOT, agy_qualifications.directory(), home / '.gemini', home / '.ssh', home / '.config')))


def check_grant(path, protected):
    home = platform_policy.canonical_path(Path.home())
    if path == Path('/') or platform_policy.path_within(home, path):
        raise Failed(f'macOS probe grant is too broad: {path}')
    if any(platform_policy.paths_overlap(path, private) for private in protected):
        raise Failed(f'macOS probe grant overlaps a protected location: {path}')


def check_tool(executable, prefix=None):
    for root in toolchain(executable, prefix)[0]:
        check_grant(platform_policy.canonical_path(root), protected_paths())


MACH_O = (b'\xcf\xfa\xed\xfe', b'\xca\xfe\xba\xbe', b'\xca\xfe\xba\xbf')  # 64-bit, and both universal headers.


def concrete_node(found):
    """The Node image behind a PATH entry. A version manager's shim (asdf, mise, Volta, nodenv) chooses a version
    from the directory it runs in, so running one here could name another Node than the project's: refuse it unrun."""
    entry = Path(found).absolute()
    path = platform_policy.canonical_path(entry, strict=True)
    shim = any('shims' in item.parts or item.parts[-3:-1] == ('.volta', 'bin') for item in (entry, path))
    if not shim and path.name == 'node' and path.is_file():
        with path.open('rb') as image:
            if image.read(4) in MACH_O:
                return path
    raise OSError(f'{entry} is a version manager shim or a wrapper, not Node itself; put the bin directory of the '
                  'Node this project uses first on PATH')


def node_identity():
    """The Node image PATH selects, or why js_test is unavailable."""
    found = shutil.which('node')
    if not found:
        return None, 'node is not on PATH'
    try:
        path = concrete_node(found)
        done = subprocess.run([str(path), '-p', 'JSON.stringify([process.execPath, process.versions.node])'], cwd='/',
                              env={'PATH': '/usr/bin:/bin'}, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=20)
        if done.returncode:
            raise OSError(f'exit {done.returncode}: {done.stderr.strip()}')
        name, version = json.loads(done.stdout)
        if platform_policy.canonical_path(name, strict=True) != path:
            raise OSError(f'{path} started another executable, {name}')
        check_tool(path)
        return {'path': str(path), 'version': version, 'sha256': sha256(path)}, ''
    except (OSError, ValueError, TypeError, subprocess.SubprocessError, Failed) as error:
        return None, f'node is unusable: {str(error)[:300]}'


def identity():
    try:
        policy.native()
        python, git = python_executable(), git_executable()
        for name, tool, prefix in (('Python', python, Path(sys.base_prefix)), ('Git', git, None)):
            try:
                check_tool(tool, prefix)
            except Failed as error:
                raise Failed(f'{name} at {tool} cannot run macOS probes: {error}. Use a {name} installed '
                             'elsewhere') from None
        node, reason = node_identity()
        return {'backend': BACKEND, 'platform': 'darwin', 'machine': os.uname().machine,
                'os_release': os.uname().release, 'policy_sha256': sha256(WORKER),
                'catalog_sha256': sha256(Path(__file__)),
                'sandbox_exec_sha256': sha256(Path(policy.SANDBOX_EXEC)),
                'base_profile_sha256': sha256(Path(policy.BASE_PROFILE)),
                'python': str(python), 'python_sha256': sha256(python),
                'git': str(git), 'git_sha256': sha256(git),
                'node': node, 'node_unavailable': reason}
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise Failed(f'Antigravity verified macOS runner unavailable: {error}') from None


def js_path(path):
    parts = path.split('/')
    return ('node_modules' not in parts and (JS_FILE.fullmatch(parts[-1]) or
                                             ('__tests__' in parts[:-1] and JS_SOURCE.fullmatch(parts[-1]))))


def requests(answer, commits):
    """Reject the entire batch before performing checkout lookup or starting a probe."""
    shared = answer
    if isinstance(answer, dict) and isinstance(answer.get('probes'), list):
        # The shared validator owns every other kind and the batch shape. It sees each js_test as an
        # unsupported request, which has the same field rules.
        shared = {**answer, 'probes': [
            {'kind': 'unsupported', 'path': '', 'target': JS}
            if isinstance(item, dict) and set(item) == {'kind', 'path', 'target'} and item['kind'] == JS else item
            for item in answer['probes']]}
    agy_probes.requests(shared, commits)
    for item in answer['probes']:
        if item['kind'] != JS:
            continue
        if any(not isinstance(value, str) or len(value) > 1024 or any(ord(char) < 32 for char in value)
               for value in item.values()):
            raise Failed('invalid Antigravity probe fields')
        for key, value in item.items():
            validate_utf8(value, f'invalid Antigravity probe {key}')
        if any(part in ('', '.', '..', '.git') for part in item['path'].split('/')):
            raise Failed('Antigravity probe path must name a repository-relative file')
        if not js_path(item['path']):
            raise Failed('unsupported Antigravity probe kind or arguments')
    return answer['probes']


class Unavailable(Exception):
    """A js_test prerequisite is missing. The probe reports it and earns no credit."""


def contained(path, repo):
    """path's real location, which must lie in the checkout."""
    try:
        real = platform_policy.canonical_path(path)
        inside = platform_policy.path_within(real, repo)
    except (OSError, RuntimeError, ValueError) as error:
        raise Unavailable(f'cannot resolve {path}: {error}') from None
    if not inside:
        raise Unavailable(f'{path} is outside the checkout')
    return real


def manifest(directory, repo):
    """A package.json. This process is not sandboxed, so it only reads a regular file in the checkout."""
    name = directory / 'package.json'
    real = contained(name, repo)
    try:
        if not stat.S_ISREG(real.lstat().st_mode):
            raise OSError('not a regular file')
        with open(os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), encoding='utf-8') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise OSError('not a regular file')
            data = json.load(stream)
    except (OSError, ValueError, RecursionError) as error:
        raise Unavailable(f'cannot read {name}: {error}') from None
    if not isinstance(data, dict):
        raise Unavailable(f'{name} is not an object')
    return data


def installed_version(directory, repo):
    version = manifest(directory, repo).get('version')
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise Unavailable(f'{directory / "package.json"} has no usable version')
    return version


def named_runners(directory, repo):
    """The runners a package declares as a dependency or configures."""
    data = manifest(directory, repo)
    declared = {name for key in ('dependencies', 'devDependencies', 'optionalDependencies', 'peerDependencies')
                if isinstance(data.get(key), dict) for name in data[key]}
    try:
        entries = os.listdir(directory)
    except OSError as error:
        raise Unavailable(f'cannot list {directory}: {error}') from None
    configured = {match[1] for entry in entries if (match := CONFIG.fullmatch(entry))}
    return {name for name in RUNNERS if name in declared or name in configured or name in data}


def installed(name, start, repo):
    """The real directory Node would load name from, which must lie in the checkout."""
    for parent in (start, *start.parents):
        candidate = parent / name if parent.name == 'node_modules' else parent / 'node_modules' / name
        real = contained(candidate, repo)
        if os.path.lexists(real / 'package.json'):
            return real
        if parent == repo:
            break
    raise Unavailable(f'{name} is not installed in this checkout')


def js_runner(repo, test):
    """(runner, its directory, package directory) for one test file: the nearest package that names one."""
    for package in test.parents:
        if os.path.lexists(package / 'package.json') and (names := named_runners(package, repo)):
            break
        if package == repo:
            raise Unavailable('no package.json at or above the test names Jest or Vitest')
    if len(names) > 1:
        raise Unavailable(f'{package / "package.json"} names both Jest and Vitest')
    name = names.pop()
    directory = installed(name, package, repo)
    if name == 'vitest':
        version = installed_version(installed('vite', directory, repo), repo)
        if int(version.split('.')[0]) < VITE_MAJOR:
            raise Unavailable(f'Vitest probes need Vite {VITE_MAJOR} or later, not {version}')
    return name, directory, package


def grants(repo, scratch, protected, runtime, executable):
    """(read directories, single files, protected locations), all canonical and checked. scratch may be None
    before a run has one."""
    canonical = platform_policy.canonical_path
    private = protected_paths(protected)
    python = Path(runtime['python'])
    roots, files = [repo, *git_directories(repo)], [WORKER]
    for tool in dict.fromkeys((python, executable)):
        directories, names = toolchain(tool, Path(sys.base_prefix) if tool == python else None)
        roots.extend(directories)
        files.extend(names)
    roots = sorted({canonical(path) for path in roots})
    for path in roots:
        check_grant(path, private)
        if scratch and platform_policy.paths_overlap(path, scratch):
            raise Failed(f'macOS probe grant overlaps the probe scratch: {path}')
    if scratch and any(platform_policy.paths_overlap(scratch, path) for path in private):
        raise Failed('macOS probe scratch overlaps a protected location')
    return roots, files, private


def check_setup(repo, runtime, protected=(), scratch=None):
    """Refuse, before a run exists or a call is billed, a location every probe would refuse."""
    repo = platform_policy.canonical_path(repo)
    scratch = scratch and platform_policy.canonical_path(scratch)
    for tool in (runtime['python'], runtime['git']):
        grants(repo, scratch, protected, runtime, Path(tool))


def environment(scratch, kind):
    env = {**QUIET_GIT, **LOCAL_OBJECTS, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
           'GIT_TERMINAL_PROMPT': '0', 'GIT_PAGER': 'cat', 'PATH': '/usr/bin:/bin', 'HOME': str(scratch),
           'TMPDIR': str(scratch), 'LANG': 'C.UTF-8', 'PYTHONDONTWRITEBYTECODE': '1'}
    if kind == JS:
        env.update(CI='1', NODE_ENV='test', NO_COLOR='1', XDG_CACHE_HOME=str(scratch), NEXT_TELEMETRY_DISABLED='1')
    return env


def execute(kind, argv, cwd, repo, scratch, protected, runtime, *, timeout=None):
    """Run one fixed argv in the sandbox. Returns (exit code or None on timeout, stdout, stderr, capped).
    timeout, the turn's remaining budget, can only shorten the kind's own limit."""
    seconds, limits = LIMITS.get(kind, LIMITS[None])
    limit = seconds if timeout is None else min(seconds, timeout)
    if limit < STARTUP:
        raise BudgetExhausted('Antigravity verification budget exhausted before a probe')
    deadline = time.monotonic() + limit
    roots, files, private = grants(repo, scratch, protected, runtime, Path(argv[0]))
    # Beside scratch, not in it: the launcher must find this one unreadable.
    guard = Path(tempfile.mkdtemp(prefix='consensus-guard-', dir=scratch.parent)).resolve()
    read, write = os.pipe()
    cleanup_errors = []
    try:
        sentinel = guard / 'sentinel'
        sentinel.write_text('unreadable from a probe\n')
        text, parameters = policy.profile(roots, (*private, guard), files=files, writable=kind != 'git_history')
        parameters.update(LAUNCHER=runtime['python'], TARGET=argv[0], SCRATCH=str(scratch))
        spec = {'argv': argv, 'limits': limits, 'sentinel': str(sentinel),
                'canary': str(repo / f'.consensus-canary-{secrets.token_hex(8)}')}
        launcher = [runtime['python'], '-I', '-B', str(WORKER), str(write), json.dumps(spec)]
        stdout, stderr = process.CappedStream(policy.OUTPUT_LIMIT), process.CappedStream(policy.OUTPUT_LIMIT)
        remaining = deadline - time.monotonic()
        if remaining < STARTUP:
            raise BudgetExhausted('Antigravity verification budget exhausted before a probe')
        try:
            with stdout as out, stderr as err:
                code, _, _ = process.grouped(policy.command(text, parameters, launcher), timeout=remaining,
                                             stdout_file=out, stderr_file=err, cwd=cwd, env=environment(scratch, kind),
                                             pass_fds=(write,), on_cleanup_error=cleanup_errors.append)
        except subprocess.TimeoutExpired:
            if cleanup_errors:
                raise Aborted('Antigravity macOS probe timed out and process cleanup failed') from None
            code = None
        except (Cancelled, KeyboardInterrupt) as error:
            error.in_call = True
            raise
        except (OSError, Failed) as error:
            raise Aborted(f'Antigravity macOS probe process failed: {error}') from None
        os.set_blocking(read, False)
        try:
            receipt = os.read(read, 4096)
        except BlockingIOError:
            receipt = b''
    finally:
        os.close(write)
        os.close(read)
        shutil.rmtree(guard, ignore_errors=True)
    if receipt != policy.RECEIPT:
        detail = (receipt or bytes(stderr.prefix()[:2048])).decode(errors='replace').strip()
        if code is None:
            raise Aborted(f'macOS probe timed out before confirming confinement: {detail}')
        raise Aborted(f'macOS probe sandbox or exec did not initialize (exit {code}): {detail}')
    over = [len(stream.data) > policy.OUTPUT_LIMIT for stream in (stdout, stderr)]
    broken = [stream.issue for stream, cut in zip((stdout, stderr), over, strict=True) if stream.issue and not cut]
    if broken:
        raise Aborted(f'Antigravity macOS probe output capture failed: {broken[0]}')
    out, err = (bytes(stream.prefix()).decode(errors='replace') for stream in (stdout, stderr))
    return code, out, err, any(over)


def run_probe(request, id_, repo, scratch, protected, runtime, *, timeout=None):
    kind, path, target = request['kind'], request['path'], request['target']
    repo, scratch = platform_policy.canonical_path(repo), platform_policy.canonical_path(scratch)
    record = {'id': id_, 'cwd': str(repo), 'exit_code': None, 'status': 'uncompleted',
              'metadata': {'backend': BACKEND, 'request': request, 'argv': []}}
    if timeout is not None and timeout < STARTUP:
        return {**record, 'command': '(probe not started)', 'output': 'Antigravity probe budget exhausted'}
    if kind == 'unsupported':
        return {**record, 'command': '(unsupported probe)', 'output': f'Unresolved prerequisite: {target}'}
    cwd, directory, token = repo, None, secrets.token_hex(16)
    if kind == 'git_history':
        argv = [runtime['git'], '--no-pager', '--no-replace-objects', '-c', 'core.preloadIndex=false',
                '-c', 'index.threads=1', '-c', 'pack.threads=1', '-c', 'core.fsmonitor=false',
                '-c', 'core.hooksPath=/dev/null', 'cat-file', 'blob', f'{target}:{path}']
    else:
        absolute = repo / path
        if platform_policy.canonical_path(absolute) != absolute or not absolute.is_file():
            return {**record, 'command': f'(unavailable {kind})', 'output': 'Test file is absent or not canonical'}
        if kind == JS:
            try:
                if not runtime['node']:
                    raise Unavailable(runtime['node_unavailable'])
                runner, installation, cwd = js_runner(repo, absolute)
                version = installed_version(installation, repo)
            except Unavailable as error:
                return {**record, 'command': '(unavailable js_test)', 'output': f'Unresolved prerequisite: {error}'}
    try:
        if kind != 'git_history':
            # A private directory per probe: caches and the terminal result file.
            directory = Path(tempfile.mkdtemp(prefix='probe-', dir=scratch))
            marker = str(directory / agy_probes.TERMINAL)
            if kind == JS:
                record['cwd'] = str(cwd)
                record['metadata']['runner'] = {'name': runner, 'version': version}
                argv = [runtime['node']['path'], '--input-type=commonjs', '-e', JS_BOOTSTRAP, runner, str(installation),
                        str(absolute), target, str(directory), marker, token]
            else:
                argv = [runtime['python'], '-I', '-B', '-c', UNITTEST, path, *target.split('.'),
                        str(directory / 'pycache'), marker, token]
        record['command'] = shlex.join(argv)
        record['metadata']['argv'] = argv
        code, out, err, capped = execute(kind, argv, cwd, repo, scratch, protected, runtime, timeout=timeout)
        terminal = directory is None or agy_probes.terminal_result(directory, token, code)
    except BudgetExhausted as error:
        return {**record, 'output': str(error)}
    finally:
        if directory:
            shutil.rmtree(directory, ignore_errors=True)
    seconds = LIMITS.get(kind, LIMITS[None])[0]
    if code is None:
        reason = f'Antigravity macOS probe timed out after {min(seconds, timeout or seconds):g}s'
    else:
        record['exit_code'] = code if code >= 0 else None
        unavailable = ((kind == 'git_history' and code != 0) or code == 125
                       or (kind == 'unittest' and code == 1 and PYTHON_PREREQUISITE.search(err)))
        if capped or code < 0 or unavailable or not terminal:
            reason = ('output limit reached' if capped else 'CPU limit reached' if code == -signal.SIGXCPU
                      else f'probe terminated by signal {-code}' if code < 0 else 'requested input or test unavailable'
                      if unavailable else f'{kind} exited before reporting a terminal result')
        else:
            reason = ''
            record['status'] = 'source' if kind == 'git_history' else 'completed'
    result = {'stdout': out, 'stderr': err, 'signal': -code if code is not None and code < 0 else None,
              'truncated': capped}
    if directory:
        result['terminal_result'] = terminal
    record['metadata'].update(result)
    record['output'] = '\n'.join(part for part in (out, err, reason) if part)
    return record
