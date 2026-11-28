"""Bounded, read-only consensus replay and telemetry report (no provider calls)."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from consensus_core import replay  # noqa: E402

if __name__ == '__main__':
    raise SystemExit(replay.main())
