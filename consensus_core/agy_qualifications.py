"""Local evidence for Antigravity builds that passed the qualification gates."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import sys
import tempfile

import check_env

from . import agent_check, agy_probes, config, metrics
from .errors import Failed
from .storage import dumps, record, sha256_text

FORMAT = 1
WORKFLOWS = ('respond', 'review', 'respond-discover')
RUNNER_FIELDS = agy_probes.RUNNER_FIELDS
TOOL = agent_check.ROOT / 'tools/qualify_agy.py'


class LocalQualificationError(Failed):
    """A local qualification record exists but cannot be used (unsafe or malformed)."""


def qualify_command():
    return shlex.join([sys.executable, '-I', '-B', str(TOOL)])


def directory():
    return config.state_home().resolve() / 'consensus/agy-qualification'


def protected_directory():
    root = directory()
    # Check both spellings so a replaced state directory cannot introduce a grant.
    return root, root.resolve()


def check_grants(paths):
    protected = protected_directory()
    for path in paths:
        candidate = Path(path).resolve()
        if any(agy_probes.overlaps(candidate, root) for root in protected):
            raise Failed(f'Antigravity read grant overlaps the local qualification directory: {candidate}')


def contract_digest():
    """A stable cache key for this gate contract, separate from archived run fingerprints."""
    root = agent_check.ROOT
    gate_sources = (TOOL, root / 'tests/test_antigravity_gates.py', root / 'tests/test_consensus.py')
    digest = hashlib.sha256()
    for path in (*metrics.runtime_sources(root), *gate_sources):
        record(digest, path.relative_to(root).as_posix(), path.read_bytes())
    record(digest, 'agent-check/run-check.py', (agent_check.LINK / 'run-check.py').read_bytes())
    record(digest, 'agent-check/check-guidance.md.in', check_env.GUIDANCE_TEMPLATE.read_bytes())
    for path in sorted(agent_check.LIB.glob('*.py')):
        record(digest, f'agent-check/lib/{path.name}', path.read_bytes())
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
    root = directory()
    if root != root.resolve():
        raise Failed(f'unsafe Antigravity qualification directory: {root}')
    # The reviewed checkout and completed run archive are never qualification storage.
    if any(agy_probes.overlaps(root, path.resolve()) for path in (agent_check.ROOT, config.STATE_ROOT)):
        raise Failed(f'Antigravity qualification directory overlaps the checkout or run archive: {root}')
    private_directory(root, create=True)
    with os.fdopen(private_file(root / 'lock', os.O_RDWR | os.O_CREAT), 'r+b') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Failed('another Antigravity qualification is running') from None
        yield root


def identity(agy, runner=None):
    result = {'version': agy['version'], 'sha256': agy['sha256']}
    if runner is not None:
        result['runner'] = {field: runner[field] for field in RUNNER_FIELDS}
    return result


def cache_entry(contract, agy, runner=None):
    key = {'format': FORMAT, 'contract_sha256': contract, 'identity': identity(agy, runner)}
    track = 'termux' if runner is not None else 'read-only'
    return f'{track}-{sha256_text(dumps(key))}.json', key


def load_local(root, contract, agy, runner=None):
    name, key = cache_entry(contract, agy, runner)
    path = root / name
    try:
        private_directory(root)
        with os.fdopen(private_file(path, os.O_RDONLY), encoding='utf-8') as stream:
            data = json.loads(stream.read(16385))
    except FileNotFoundError:
        return None
    except ValueError:
        raise Failed(f'invalid Antigravity qualification record: {path}') from None
    if (not isinstance(data, dict) or set(data) != {*key, 'workflows', 'model', 'evidence'}
            or dumps({field: data[field] for field in key}) != dumps(key)
            or (data['model'] is not None and not isinstance(data['model'], str))
            or not isinstance(data['evidence'], str)
            or not Path(data['evidence']).is_absolute()
            or not Path(data['evidence']).is_relative_to(root)
            or '..' in Path(data['evidence']).parts):
        raise Failed(f'invalid Antigravity qualification record: {path}')
    scopes = data['workflows']
    if (not isinstance(scopes, list) or not all(isinstance(scope, str) and scope in WORKFLOWS for scope in scopes)
            or len(scopes) != len(set(scopes)) or bool(scopes) != (runner is not None)):
        raise Failed(f'invalid Antigravity qualification workflows: {path}')
    return data


def save_local(root, contract, agy, evidence, model, *, runner=None, scopes=()):
    name, key = cache_entry(contract, agy, runner)
    path = root / name
    # Refuse to replace an unsafe or malformed entry, even under the job lock.
    load_local(root, contract, agy, runner)
    data = {**key, 'workflows': list(scopes), 'model': model, 'evidence': str(evidence)}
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


def local_entry(agy, runner=None):
    """The saved record for this build (and runner), or None if there is none.
    A Termux record counts only beside the read-only record for the same build and contract."""
    root, contract = directory(), contract_digest()
    if runner is not None and not load_local(root, contract, agy):
        return None
    return load_local(root, contract, agy, runner)


def read_only_provenance(agy):
    if built_in_read_only(agy):
        return {'source': 'built-in'}
    try:
        entry = local_entry(agy)
    except (OSError, RuntimeError, Failed):
        entry = None
    return provenance(entry) if entry else None


def require_qualification(agy, runner, scope):
    if scope in agy_probes.built_in_scopes(agy, runner):
        return {'source': 'built-in'}
    try:
        entry = local_entry(agy, runner)
    except FileNotFoundError:
        entry = None
    except (OSError, RuntimeError, Failed) as error:
        raise LocalQualificationError(f'cannot use local Antigravity qualification: {error}') from None
    if entry and scope in entry['workflows']:
        return provenance(entry)
    raise Failed(f'Antigravity verified workflow {scope} is unqualified on this Termux runtime. '
                 f'Run {qualify_command()}')
