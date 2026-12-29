"""One exchange with a counterpart agent harness, for the consensus skill (SKILL.md)."""
from pathlib import Path
import sys

if sys.version_info < (3, 11):
    sys.exit('consult: needs Python 3.11 or newer, not ' + sys.version.split()[0])

# -I deliberately excludes cwd; load only this canonical package. The package
# puts the linked agent-check helpers (check_env, procgroup) on
# sys.path itself (consensus_core/agent_check.py).
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    from consensus_core import engine
except ImportError as error:
    if type(error).__name__ != 'Missing':  # consensus_core.agent_check.Missing names its own remedy.
        raise
    sys.exit(f'consult: {error}')

if __name__ == '__main__':
    sys.exit(engine.main())
