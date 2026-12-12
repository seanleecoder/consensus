"""Process identities used by live cancellation controls."""
from pathlib import Path


def process_info(pid):
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        return {'pid': pid, 'state': fields[0], 'parent': int(fields[1]), 'group': int(fields[2]),
                'session': int(fields[3]), 'start': fields[19]}
    except FileNotFoundError:
        return None


def direct_children(pid):
    # Android need not expose /proc/PID/task/PID/children. Read stat only; never
    # collect process command lines or environments from unrelated processes.
    children = []
    for path in Path('/proc').iterdir():
        if path.name.isdigit():
            try:
                info = process_info(int(path.name))
            except PermissionError:
                continue
            if info and info['parent'] == pid:
                children.append(info['pid'])
    return children
