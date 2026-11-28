"""One exchange with a counterpart agent harness, for the consensus skill (SKILL.md)."""
from pathlib import Path
import sys

# -I deliberately excludes cwd; load only this canonical package. The package
# puts the linked agent-check helpers (check_env, harness_config, procgroup) on
# sys.path itself (consensus_core/agent_check.py).
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from consensus_core import engine

if __name__ == '__main__':
    sys.exit(engine.main())
