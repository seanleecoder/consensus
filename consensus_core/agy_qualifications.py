"""Local evidence for Antigravity builds that passed the qualification gates."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import stat
import sys
import tempfile

import check_env

from . import agent_check, agy_probes, config, metrics, platform_policy
from .errors import Failed
from .storage import dumps, record, sha256_text

FORMAT = 3
WORKFLOWS = ('respond', 'review', 'respond-discover')
RUNNER_FIELDS = ('backend', 'machine', 'android_api', 'kernel', 'policy_sha256', 'catalog_sha256',
                 'python_sha256', 'git_sha256')
# Node is pinned in each run but left out: the kernel confines a probe whatever Node it runs, and binding
# Node would repeat the billed gates after each Node update.
DARWIN_RUNNER_FIELDS = ('backend', 'platform', 'machine', 'os_release', 'policy_sha256', 'catalog_sha256',
                        'sandbox_exec_sha256', 'base_profile_sha256', 'python_sha256', 'git_sha256')
TOOL = agent_check.ROOT / 'tools/qualify_agy.py'
ATTEMPT_NAME = re.compile(r'attempt-v2-([0-9]{1,20})')
UNPUBLISHED_ATTEMPTS = 5
PUBLISHED = 'published'
UNQUALIFIED = 'unqualified'


class LocalQualificationError(Failed):
    """A local qualification record exists but cannot be used (unsafe or malformed)."""


def qualify_command(scopes=(), *, read_only=False):
    if read_only:
        return shlex.join([sys.executable, '-I', '-B', str(TOOL), '--read-only'])
    flags = [part for scope in scopes for part in ('--workflow', scope)]
    return shlex.join([sys.executable, '-I', '-B', str(TOOL), *flags])


def host_identity(plat=None, machine=None):
    """Bind OS and architecture independently of the local probe runner."""
    return {
        'platform': platform_policy.platform_kind(plat),
        'machine': platform.machine() if machine is None else machine,
    }


def is_darwin_runner(runner):
    return isinstance(runner, dict) and (
        runner.get('platform') == 'darwin' or str(runner.get('backend', '')).startswith('darwin-')
    )


def track(runner):
    """The receipt and evidence file prefix, which keeps the platforms' records apart."""
    return 'darwin' if is_darwin_runner(runner) else 'termux'


def directory():
    return platform_policy.canonical_path(config.state_home()) / 'consensus/agy-qualification'


def protected_directory():
    root = directory()
    # Check both spellings so a replaced state directory cannot introduce a grant.
    return root, platform_policy.canonical_path(root)


def check_grants(paths):
    try:
        protected = protected_directory()
    except (OSError, RuntimeError, ValueError) as error:
        raise Failed(f'cannot check Antigravity qualification directory: {error}') from None
    for path in paths:
        try:
            candidate = platform_policy.canonical_path(path)
            overlapped = any(platform_policy.paths_overlap(candidate, root) for root in protected)
        except (OSError, RuntimeError, ValueError) as error:
            raise Failed(f'cannot check Antigravity read grant {path}: {error}') from None
        if overlapped:
            raise Failed(f'Antigravity read grant overlaps the local qualification directory: {candidate}')


def contract_digest():
    """A stable cache key for this gate contract, separate from archived run fingerprints."""
    root = agent_check.ROOT
    gate_sources = (TOOL, root / 'tests/test_antigravity_gates.py', root / 'tests/procfs.py')
    # Default new runtime modules to shared. Grok's provider is never invoked by these
    # gates. Each runner binds its own policy by digest, and the macOS runner its catalog. Keep agy_probes.py here
    # because its overlap check protects read grants even without verification.
    core = root / 'consensus_core'
    separate = {core / name for name in ('grok.py', 'grok_check.py', 'termux_policy.py',
                                         'darwin_policy.py', 'darwin_probes.py', 'aggregate.py', 'replay.py')}
    digest = hashlib.sha256()
    for path in (*metrics.runtime_sources(root), *gate_sources):
        if path in separate:
            continue
        record(digest, path.relative_to(root).as_posix(), path.read_bytes())
    record(digest, 'agent-check/run-check.py', (agent_check.LINK / 'run-check.py').read_bytes())
    record(digest, 'agent-check/check-guidance.md.in', check_env.GUIDANCE_TEMPLATE.read_bytes())
    for path in sorted(agent_check.LIB.glob('*.py')):
        record(digest, f'agent-check/lib/{path.name}', path.read_bytes())
    return digest.hexdigest()


def workflow_contract(shared):
    """Only verified lifecycles run archive checks. Their key also binds scope and runner."""
    digest = hashlib.sha256()
    record(digest, 'shared', shared.encode())
    for name in ('aggregate.py', 'replay.py'):
        record(digest, name, (agent_check.ROOT / 'consensus_core' / name).read_bytes())
    return digest.hexdigest()


def private_directory(path, *, create=False):
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or path != path.resolve()):
        raise Failed(f'unsafe Antigravity qualification directory: {path}')


def private_file(path, flags):
    descriptor = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        os.close(descriptor)
        raise Failed(f'unsafe Antigravity qualification file: {path}')
    return descriptor


@contextmanager
def job_lock():
    try:
        root = directory()
        if root != root.resolve():
            raise Failed(f'unsafe Antigravity qualification directory: {root}')
        # The reviewed checkout and completed run archive are never qualification storage.
        if any(platform_policy.paths_overlap(root, path) for path in (agent_check.ROOT, config.STATE_ROOT)):
            raise Failed(f'Antigravity qualification directory overlaps the checkout or run archive: {root}')
        private_directory(root, create=True)
        descriptor = private_file(root / 'lock', os.O_RDWR | os.O_CREAT)
    except Failed:
        raise
    except (OSError, RuntimeError, ValueError) as error:
        raise Failed(f'cannot initialize Antigravity qualification directory: {error}') from None
    with os.fdopen(descriptor, 'r+b') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Failed('another Antigravity qualification is running') from None
        yield root


def managed_attempts(root):
    return [(int(match[1]), path) for path in root.iterdir()
            if (match := ATTEMPT_NAME.fullmatch(path.name))]


def new_attempt(root):
    number = max((number for number, _ in managed_attempts(root)), default=0) + 1
    attempt = root / f'attempt-v2-{number}'
    attempt.mkdir(mode=0o700)
    return attempt


def protect_attempt(attempt):
    """Make the protection marker durable before any receipt can refer here."""
    with os.fdopen(private_file(attempt / PUBLISHED, os.O_WRONLY | os.O_CREAT), 'wb') as marker:
        os.fsync(marker.fileno())
    for path in (attempt, attempt.parent):
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def prune_attempts(root):
    """Keep recent unpublished attempts. Call only while holding the job lock."""
    unpublished = []
    try:
        attempts = managed_attempts(root)
    except OSError as error:
        print(f'qualify-agy: cannot list attempts for pruning: {error}', file=sys.stderr)
        return
    for number, path in attempts:
        try:
            private_directory(path)
        except (OSError, RuntimeError, Failed):
            continue
        try:
            (path / PUBLISHED).lstat()
        except FileNotFoundError:
            unpublished.append((number, path))
        except OSError:
            continue  # Preserve ambiguous markers.
    for _, path in sorted(unpublished, reverse=True)[UNPUBLISHED_ATTEMPTS:]:
        try:
            shutil.rmtree(path)
        except OSError as error:
            print(f'qualify-agy: cannot prune unpublished attempt {path}: {error}', file=sys.stderr)


def selected_model():
    flags = config.model_flags('antigravity')
    return flags[-1] if flags else None


def identity(agy, runner=None):
    result = {'version': agy['version'], 'sha256': agy['sha256']}
    if runner is not None:
        fields = DARWIN_RUNNER_FIELDS if is_darwin_runner(runner) else RUNNER_FIELDS
        result['runner'] = {field: runner[field] for field in fields}
    return result


def cache_entry(contract, agy, *, runner=None, scope=None, host=None):
    key = {'format': FORMAT, 'contract_sha256': contract, 'identity': identity(agy, runner)}
    if runner is not None:
        key['workflow'] = scope
        prefix = track(runner)
    else:
        key['host'] = host_identity() if host is None else {'platform': host['platform'], 'machine': host['machine']}
        prefix = 'read-only'
    return f'{prefix}-{sha256_text(dumps(key))}.json', key


def load_local(root, contract, agy, *, runner=None, scope=None):
    name, key = cache_entry(contract, agy, runner=runner, scope=scope)
    path = root / name
    try:
        private_directory(root)
        with os.fdopen(private_file(path, os.O_RDONLY), encoding='utf-8') as stream:
            data = json.loads(stream.read(16385))
    except FileNotFoundError:
        return None
    except ValueError:
        raise LocalQualificationError(f'invalid Antigravity qualification record: {path}') from None
    except (OSError, RuntimeError, Failed) as error:
        raise LocalQualificationError(f'cannot use local Antigravity qualification: {error}') from None
    if (not isinstance(data, dict) or set(data) != {*key, 'evidence', 'model'}
            or dumps({field: data[field] for field in key}) != dumps(key)
            or not isinstance(data['evidence'], str) or not isinstance(data['model'], str | None)):
        raise LocalQualificationError(f'invalid Antigravity qualification record: {path}')
    evidence = Path(data['evidence'])
    if not evidence.is_absolute() or '..' in evidence.parts or not evidence.is_relative_to(root):
        raise LocalQualificationError(f'invalid Antigravity qualification record: {path}')
    try:
        current = root
        for part in evidence.relative_to(root).parts:
            current = current / part
            try:
                info = current.lstat()
            except FileNotFoundError:
                break
            if stat.S_ISLNK(info.st_mode):
                raise LocalQualificationError(f'invalid Antigravity qualification record: {path}')
        within = platform_policy.path_within(evidence, root, conservative=True)
    except LocalQualificationError:
        raise
    except (OSError, RuntimeError, ValueError) as error:
        raise LocalQualificationError(f'cannot use local Antigravity qualification: {error}') from None
    if not within:
        raise LocalQualificationError(f'invalid Antigravity qualification record: {path}')
    return data


def save_local(root, contract, agy, evidence, model, *, runner=None, scope=None):
    """Record the gates' model as information only: they establish what agy enforces, whatever model runs."""
    name, key = cache_entry(contract, agy, runner=runner, scope=scope)
    path = root / name
    if load_local(root, contract, agy, runner=runner, scope=scope):
        return
    data = {**key, 'evidence': str(evidence), 'model': model}
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=root, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(dumps(data))
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def provenance(entry):
    return {'source': 'local', 'contract_sha256': entry['contract_sha256'],
            'record_sha256': sha256_text(dumps(entry)), 'evidence': entry['evidence'],
            'model': entry['model']}


def built_in_read_only(agy):
    return (agy['version'], agy['sha256']) == (config.AGY_VERIFIED_VERSION, config.AGY_VERIFIED_SHA256)


def read_only_status(agy, *, root=None, contract=None):
    """Check read-only qualification independently of agy_probes.identity().

    Raises LocalQualificationError on a malformed local receipt; returns
    {'qualified': bool, 'provenance': dict | None} otherwise.
    """
    if built_in_read_only(agy):
        return {'qualified': True, 'provenance': {'source': 'built-in'}}
    try:
        store = directory() if root is None else root
        digest = contract_digest() if contract is None else contract
    except FileNotFoundError:
        return {'qualified': False, 'provenance': None}
    except (OSError, RuntimeError, Failed) as error:
        raise LocalQualificationError(f'cannot use local Antigravity qualification: {error}') from None
    entry = load_local(store, digest, agy)
    return {'qualified': bool(entry), 'provenance': provenance(entry) if entry else None}


def read_only_provenance(agy):
    try:
        return read_only_status(agy)['provenance']
    except (OSError, RuntimeError, Failed):
        return None


def built_in_scope(agy, runner, scope):
    if is_darwin_runner(runner):
        return False
    try:
        agy_probes.require_qualification(agy, runner, scope)
    except Failed:
        return False
    return True


def require_qualification(agy, runner, scope):
    if built_in_scope(agy, runner, scope):
        return {'source': 'built-in'}
    try:
        root, contract = directory(), contract_digest()
        verified = workflow_contract(contract)
    except FileNotFoundError:
        pass
    except (OSError, RuntimeError, Failed) as error:
        raise LocalQualificationError(f'cannot use local Antigravity qualification: {error}') from None
    else:
        shared = load_local(root, contract, agy)
        scoped = load_local(root, verified, agy, runner=runner, scope=scope)
        if shared and scoped:
            return provenance(scoped)
    runtime_label = 'macOS' if is_darwin_runner(runner) else 'Termux'
    raise Failed(f'Antigravity verified workflow {scope} is unqualified on this {runtime_label} runtime. '
                 f'Run {qualify_command((scope,))}')


def admit(agy, runner, scope):
    """The provenance a verified run records. macOS admits an unqualified build and the run says so, as
    read-only runs do: the runner confirms its own confinement before each probe, whatever agy is installed.
    Termux still refuses, because an earlier runner there could restart the phone."""
    try:
        return require_qualification(agy, runner, scope)
    except LocalQualificationError:
        raise
    except Failed:
        if not is_darwin_runner(runner):
            raise
        return {'source': UNQUALIFIED}
