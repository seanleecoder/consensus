"""Put the agent-check checkout's lib/ on sys.path before any helper import.

check_env and procgroup live in the agent-check repository. The
consensus installer (tools/install.py) links that checkout as `agent-check` at this repository's
root (gitignored; AGENT_CHECK_ROOT, default a sibling ../agent-check). This
module adds the link's *resolved* lib/ directory, so runtime provenance labels
the helpers `lib/<name>.py` wherever either checkout lives. It is part of the
package, so the source fingerprint covers it.
"""
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
LINK = ROOT / 'agent-check'
LIB = LINK.resolve() / 'lib'
MINIMUM = (0, 2, 0)


class Missing(ImportError):
    pass


if not (LIB / 'check_env.py').is_file():
    raise Missing(f'agent-check is missing at {LINK}: clone it (default: beside this checkout) and run '
                  f'python3 -B {ROOT / "tools/install.py"} (AGENT_CHECK_ROOT names another checkout)')
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))
import check_env  # noqa: E402

_version = str(getattr(check_env, 'VERSION', 'older than 0.2.0'))
_release = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)', _version)
if not _release or tuple(map(int, _release.groups())) < MINIMUM:
    raise Missing(f'agent-check at {LIB.parent} is {_version}; consensus needs '
                  f'{".".join(map(str, MINIMUM))} or newer: update that checkout')
