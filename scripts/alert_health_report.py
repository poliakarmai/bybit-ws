#!/usr/bin/env python3
"""Alert health report: classify alert delivery failures.
"""
from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bybit_ws import EVENTS_LOG  # noqa: E402

_CLASSIFIERS = [
    ('ntfy_quota', lambda ln: 'ntfy' in ln and '429' in ln),
    ('platform_lock', lambda ln: 'lock file exists' in ln or 'Permission denied' in ln),
    ('unconfigured', lambda ln: 'no platform configured' in ln or 'Telegram send failed' in ln and 'lock' not in ln),
]

_TS_RE = re.compile(r'^\[(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] ')


def classify_line(line: str):
    for name, pred in _CLASSIFIERS:
        if pred(line):
            return name, name
    return None


def build_report(lines):
    counts = Counter()
    seen_signatures = set()
    for line in lines:
        m = _TS_RE.match(line)
        if not m:
            continue
        cls = classify_line(line)
        if cls is None:
            continue
        name, sig = cls
        counts[name] += 1
        seen_signatures.add(sig)
    return {'counts': dict(counts), 'incidents': len(seen_signatures)}


def read_lines(log_path: Path):
    with log_path.open(encoding='utf-8', errors='ignore') as fh:
        for line in fh:
            yield line.rstrip('\n')


def render_report(report: dict, total_lines: int) -> str:
    out = f"total_lines_checked={total_lines} incidents={report['incidents']}\n"
    for name, count in sorted(report['counts'].items()):
        out += f"  {name}={count}\n"
    return out.strip()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--log', type=Path, default=Path(EVENTS_LOG))
    args = ap.parse_args(argv)
    lines = list(read_lines(args.log))
    report = build_report(lines)
    print(render_report(report, len(lines)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())