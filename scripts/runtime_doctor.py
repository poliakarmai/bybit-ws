#!/usr/bin/env python3
"""Runtime doctor: repo vs service vs probe tree.
"""
from __future__ import annotations

import os
import sys
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bybit_ws.constants import DATA_DIR  # noqa: E402

HOME = Path.home()
PROBE = HOME / '.local' / 'lib' / 'bybit_ws'


def doctor():
    lines = []
    lines.append(f'repo={ROOT}')
    lines.append(f'data_dir={DATA_DIR}')
    # probe tree
    if PROBE.exists():
        if PROBE.is_symlink():
            target = os.readlink(str(PROBE))
            lines.append(f'probe_tree={PROBE} -> {target}')
        else:
            lines.append(f'probe_tree={PROBE} (real dir)')
    else:
        lines.append(f'probe_tree={PROBE} MISSING')

    # service info
    try:
        r = subprocess.run(
            ['systemctl', '--user', 'show', 'bybit-ws'],
            capture_output=True, text=True, timeout=15
        )
        for line in r.stdout.splitlines():
            if line.startswith('WorkingDirectory='):
                lines.append(f'service_workdir={line.split("=",1)[1]}')
            elif line.startswith('ExecMainPID='):
                lines.append(f'service_pid={line.split("=",1)[1]}')
            elif line.startswith('ActiveEnterTimestamp='):
                lines.append(f'service_started={line.split("=",1)[1]}')
    except Exception as e:
        lines.append(f'service_status=error: {e}')

    # drift check core files
    for mod in ('auto_entry.py', 'main_async.py', 'state_db.py'):
        repo_f = ROOT / 'bybit_ws' / mod
        if not repo_f.exists():
            repo_f = ROOT / mod
        lines.append(f'  {mod} repo={repo_f.exists()}')
        probe_f = PROBE / mod
        if probe_f.exists():
            probe_same = repo_f.exists()
            if probe_same:
                diff = subprocess.run(
                    ['diff', '-q', str(repo_f), str(probe_f)],
                    capture_output=True, text=True, timeout=10
                )
                lines.append(f'  {mod} probe drifts={diff.returncode != 0}')
            else:
                lines.append(f'  {mod} probe exists, repo missing')

    return '\n'.join(lines)


def main():
    print(doctor())
    return 0


if __name__ == '__main__':
    raise SystemExit(main())