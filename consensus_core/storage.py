"""Storage boundary for the consensus CLI."""
from contextlib import contextmanager
from pathlib import Path
import fcntl
import hashlib
import json
import sys

from .errors import Failed


@contextmanager
def locked(run, *, create=True, shared=False):
    """Writers require exclusive access. Archive readers can share an existing lock.
    create controls file creation independently of the lock mode."""
    try:
        state_exists = (Path(run) / 'state.json').is_file()
    except OSError as error:
        raise Failed(f'cannot inspect consensus run at {run}: {error.strerror}') from None
    if not state_exists:
        raise Failed(f'no consensus run at {run}')
    lock = Path(run) / 'lock'
    try:
        f = open(lock, 'a' if create else 'r')
    except FileNotFoundError:
        raise Failed(f'missing consensus lock at {lock}; read-only access requires an existing lock') from None
    except OSError as error:
        raise Failed(f'cannot open consensus lock at {lock}: {error.strerror}') from None
    with f:
        try:
            mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            fcntl.flock(f, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Failed(f'another consult.py is running {run}') from None
        yield


def dumps(value):
    """The one on-disk JSON layout; registry hashes are recomputed from it."""
    return json.dumps(value, indent=1) + '\n'


def sha256_text(text):
    return hashlib.sha256(text.encode()).hexdigest()


def record(digest, *fields):
    """Feed length-prefixed fields to a digest; shared by integrity entries and runtime fingerprints."""
    for field in fields:
        data = field if isinstance(field, bytes) else str(field).encode()
        digest.update(len(data).to_bytes(8, 'big') + data)


def sha256(path):
    """The file's SHA-256, or None if it does not exist."""
    try:
        with open(path, 'rb') as f:
            return hashlib.file_digest(f, 'sha256').hexdigest()
    except FileNotFoundError:
        return None


def load(run):
    path = Path(run) / 'state.json'
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        raise Failed(f'no consensus run at {run}') from None
    except (OSError, ValueError) as error:
        raise Failed(f'cannot read consensus state at {path}: {error}') from None
    if not isinstance(state, dict):
        raise Failed(f'consensus state at {path} is not a JSON object')
    return state


def save(run, state):
    atomic(Path(run) / 'state.json', dumps(state))


def atomic(path, text):
    tmp = path.with_name(path.name + '.tmp')
    if isinstance(text, bytes):
        tmp.write_bytes(text)
    else:
        tmp.write_text(text, encoding='utf-8')
    tmp.replace(path)


def log(run, heading, body):
    with open(Path(run) / 'transcript.md', 'a') as f:
        f.write(f'\n## {heading}\n\n{body.rstrip()}\n')


def read_message():
    return '' if sys.stdin.isatty() else sys.stdin.read()
