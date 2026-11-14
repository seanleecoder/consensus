"""Read-only per-candidate outcomes and assessment time across retained runs (no provider calls)."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'lib'))
sys.path.insert(0, str(ROOT / 'skills/consensus'))
from consensus_core import aggregate

if __name__ == '__main__':
    raise SystemExit(aggregate.main())
