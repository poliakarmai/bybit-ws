#!/usr/bin/env python3
"""No-entry scoreboard: why the bot did not enter.

Counts blocker events over a window, names the dominant blocker, and classifies the
situation as either `no-score market` or `filters killed candidates`.
"""
from __future__ import annotations

import argparse
import datetime as dt
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bybit_ws import EVENTS_LOG  # noqa: E402

_TS_RE = re.compile(r'^\[(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] ')

BLOCKER_RULES = [
    ('auto_entry', lambda ln: re.search(r'\] Авто-вход [A-Z0-9]+', ln) is not None),
    ('auto_cancel', lambda ln: re.search(r'🗑️ Авто-снятие:', ln) is not None),
    ('score_floor', lambda ln: 'SCORE FLOOR' in ln),
    ('ob_block', lambda ln: 'OB BLOCK' in ln),
    ('conc_block', lambda ln: 'CONC BLOCK' in ln),
    ('gate', lambda ln: '🧮 GATE' in ln),
    ('mtf', lambda ln: 'MTF filter' in ln or 'MTF FILTER' in ln),
    ('chase', lambda ln: 'погоня за ценой' in ln or 'CHASE' in ln),
]


def parse_ts(value: str) -> dt.datetime:
    return dt.datetime.strptime(value, '%Y-%m-%d %H:%M:%S').replace(tzinfo=dt.timezone.utc)


def build_scoreboard(lines):
    counts = Counter()
    seen_cancel = set()
    for line in lines:
        m = _TS_RE.match(line)
        if not m:
            continue
        for name, pred in BLOCKER_RULES:
            if not pred(line):
                continue
            if name == 'auto_cancel':
                minute = m.group('ts')[:16]
                sym = (re.search(r'Авто-снятие:\s*([A-Z0-9]+)', line) or [None, ''])[1] or ''
                key = (minute, sym)
                if key in seen_cancel:
                    continue
                seen_cancel.add(key)
            counts[name] += 1
            break
    return {'counts': dict(counts), **summarize_counts(dict(counts))}


BLOCKERS = ['score_floor', 'ob_block', 'conc_block', 'mtf', 'chase']


def summarize_counts(counts):
    blockers = {name: int(counts.get(name) or 0) for name in BLOCKERS}
    total_blocked = sum(blockers.values())
    gate_reached = int(counts.get('gate') or 0) > 0
    non_score = blockers['score_floor']
    classification = 'no-score market' if (non_score > 0 and non_score == total_blocked) else 'filters killed candidates'
    dominant_name = max((n for n in blockers if blockers[n] > 0), key=lambda n: blockers[n], default=None)
    dominant = {
        'name': dominant_name,
        'count': blockers[dominant_name] if dominant_name else 0,
        'share': round(blockers[dominant_name] / total_blocked * 100, 1) if dominant_name and total_blocked else 0.0,
    }
    return {'classification': classification, 'gate_reached': gate_reached, 'dominant_blocker': dominant}


def render_summary(result: dict, hours: int) -> str:
    counts = result['counts']
    order = ['score_floor', 'ob_block', 'conc_block', 'mtf', 'chase', 'gate', 'auto_entry', 'auto_cancel']
    parts = [f'{k}={counts.get(k, 0)}' for k in order]
    dom = result['dominant_blocker']
    dom_s = f" {dom['name']}={dom['count']} ({dom['share']}%)" if dom['name'] else ''
    gate = 'GATE=yes' if result['gate_reached'] else 'GATE=no'
    return f"{hours}h [{result['classification']}] {gate} dominant{dom_s} | {' '.join(parts)}"


def read_lines(log_path: Path, since: dt.datetime):
    with log_path.open(encoding='utf-8', errors='ignore') as fh:
        for line in fh:
            m = _TS_RE.match(line)
            if not m:
                continue
            if parse_ts(m.group('ts')) < since:
                continue
            yield line.rstrip('\n')


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--hours', type=int, default=24)
    ap.add_argument('--log', type=Path, default=Path(EVENTS_LOG))
    args = ap.parse_args(argv)
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=args.hours)
    counts = build_scoreboard(read_lines(args.log, since))['counts']
    result = {'counts': counts}
    result.update(summarize_counts(counts))
    print(render_summary(result, args.hours))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
