"""One exchange with a counterpart agent harness, for the consensus skill (SKILL.md)."""
from pathlib import Path
import sys

# -I deliberately excludes cwd; load only this canonical package and toolkit helpers.
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / 'lib'))
import agent_check_lib  # noqa: E402,F401  (check_env, harness_config, procgroup)
sys.path.insert(0, str(HERE))
from consensus_core import engine

if __name__ == '__main__':
    sys.exit(engine.main())
