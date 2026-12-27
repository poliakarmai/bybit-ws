import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts' / 'no_entry_scoreboard.py'


def _load_module():
    spec = importlib.util.spec_from_file_location('no_entry_scoreboard', SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_scoreboard_counts_and_dedupes_auto_cancel():
    sb = _load_module()
    lines = [
        '[2026-12-27 05:54:04] Авто-вход GRAMUSDT @ $0.6994 score=33 BB=22%',
        '[2026-12-27 05:38:39] 🗑️ Авто-снятие: GRAMUSDT лимитка висела 2ч (qty 71.8 @ $0.695), TTL 2ч — отменена',
        '[2026-12-27 05:38:39] ⚠️ INFO: 🗑️ Авто-снятие: GRAMUSDT лимитка висела 2ч (qty 71.8 @ $0.695), TTL 2ч — отменена',
        '[2026-12-27 05:13:52] 🎯 SCORE FLOOR ONDOUSDT: score=32/55 (< 5.5 норм. порога сайзинга) — маржа 0, вход пропущен',
        '[2026-12-27 05:23:26] 📊 OB BLOCK AVAXUSDT: imbalance: 0.49 < 0.55 (sell pressure — skip LONG, HIGH_VOL)',
        '[2026-12-27 05:23:27] ⚠️ CONC BLOCK AVAXUSDT: Концентрация AVAXUSDT: $9 / $93 = 9.6% > 5% лимита',
        '[2026-12-27 05:14:02] 🧮 GATE [log] ONDOUSDT: GO — —',
    ]
    summary = sb.build_scoreboard(lines)
    assert summary['counts']['auto_entry'] == 1
    assert summary['counts']['auto_cancel'] == 1
    assert summary['counts']['score_floor'] == 1
    assert summary['counts']['ob_block'] == 1
    assert summary['counts']['conc_block'] == 1
    assert summary['counts']['gate'] == 1
    assert summary['dominant_blocker']['name'] in {'score_floor', 'ob_block', 'conc_block'}



def test_classification_no_score_market():
    sb = _load_module()
    summary = sb.summarize_counts({'score_floor': 12, 'ob_block': 0, 'conc_block': 0, 'gate': 0, 'auto_entry': 0, 'auto_cancel': 0})
    assert summary['classification'] == 'no-score market'
    assert summary['gate_reached'] is False



def test_classification_filters_killed_candidates():
    sb = _load_module()
    summary = sb.summarize_counts({'score_floor': 20, 'ob_block': 3, 'conc_block': 2, 'gate': 1, 'auto_entry': 0, 'auto_cancel': 0})
    assert summary['classification'] == 'filters killed candidates'
    assert summary['gate_reached'] is True



def test_render_is_telegram_short():
    sb = _load_module()
    rendered = sb.render_summary({
        'counts': {'score_floor': 20, 'ob_block': 3, 'conc_block': 2, 'gate': 1, 'auto_entry': 0, 'auto_cancel': 0},
        'classification': 'filters killed candidates',
        'gate_reached': True,
        'dominant_blocker': {'name': 'score_floor', 'count': 20, 'share': 80.0},
    }, hours=24)
    assert '24h' in rendered
    assert 'score_floor=20' in rendered
    assert 'filters killed candidates' in rendered
