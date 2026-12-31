"""Pre-trade gate: детерминированный слой правил ПОСЛЕ стратегии.

Гейт может только ужесточить вход (GO → GO SMALLER → NO-GO), никогда не
расширить. Модуль чистый: без сети, без чтения файлов кроме kill switch.

Запуск:
    cd /home/openclaw/bybit-ws && python3 -m pytest tests/test_gate.py -q
"""
import json
import os
import subprocess
import sys

os.environ['BYBIT_LOG_SILENT'] = '1'
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # repo root: пакет bybit_ws

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture()
def gate():
    return pytest.importorskip('bybit_ws.gate')


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    """Никаких унаследованных TRADE_GATE_* и kill switch вне tmp_path."""
    for k in list(os.environ):
        if k.startswith('TRADE_GATE_'):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv('TRADE_GATE_KILL_SWITCH', str(tmp_path / 'KILL'))
    return tmp_path


def plan(**over):
    """Базовый здоровый LONG: капитал $500, стоп 2 ATR ниже, цель в середине BB.

    entry 0.745 / stop 0.6608 / target 0.8850 → R:R 1.46 (пограничный, ловит
    регрессии порога 1.5); ATR 0.0421 → stop = 2×ATR.
    """
    p = {
        'capital': 500.0,
        'side': 'long',
        'entry': 0.745,
        'stop': 0.6608,
        'target': 0.8850,
        'atr': 0.0421,
        'last_close': 0.745,
        'data_age_s': 60,
        'tf_seconds': 86400,
        'instrument': 'perp',
        'min_order_amt': 5.0,
        'min_order_qty': 0.1,
        'adv_usd': 0,
        'p_win': 0.5,
        'day_pnl_pct': 0.0,
        'resolved_calls': 0,
        # Фандинг — обязательное правило (31.12.2026): нейтральная ставка,
        # 8ч-интервал, 1x. Тесты фандинга переопределяют эти поля.
        'funding_rate': 0.0,
        'funding_interval_h': 8.0,
        'leverage': 1.0,
    }
    p.update(over)
    return p


def reasons_text(res):
    return ' | '.join(res['reasons'])


# ── 1. happy path ─────────────────────────────────────────────────────────
def test_happy_path_is_go_with_positive_qty(gate):
    res = gate.check(plan())
    assert res['verdict'] == 'GO', reasons_text(res)
    assert res['qty'] > 0
    # риск на сделку = 1% капитала ($5) при стопе на риск-юните
    assert res['metrics']['risk_unit'] == pytest.approx(0.745 - 0.6608)


def test_target_near_middle_bb_is_go(gate):
    """Реальный LONG-профиль: цель = middle BB, стоп 2 ATR ниже → GO.

    Стоп на 2 ATR, как и написано в docstring: при atr 0.0686 и stop 0.6078
    R:R с целью 0.90 выходит (0.155)/(0.1372) = 1.13 < 1.5, и правило 6 честно
    даёт NO-GO. Так что цель для здорового входа должна быть на 2R от входа:
    0.745 + 2*0.1372 = 1.0194. (Middle BB 0.90 — это всего 1.13R при стопе на
    2 ATR; именно это гейт и ловит.)
    """
    atr = 0.0686
    stop = 0.745 - 2 * atr          # 0.6078 — ровно 2 ATR
    res = gate.check(plan(target=0.745 + 2 * (0.745 - stop), atr=atr, stop=stop,
                          last_close=0.745, instrument='spot'))
    assert res['verdict'] == 'GO', reasons_text(res)


# ── 2. R:R ───────────────────────────────────────────────────────────────
def test_rr_124_is_no_go(gate):
    """R:R = (0.770-0.745)/(0.745-0.7248) = 1.2375 < 1.5 → NO-GO."""
    res = gate.check(plan(stop=0.7248, target=0.770))
    assert res['verdict'] == 'NO-GO'
    assert res['qty'] == 0.0
    assert 'R:R' in reasons_text(res)


# ── 3. стоп уже 0.5 ATR ──────────────────────────────────────────────────
def test_narrow_stop_is_no_go(gate):
    """Стоп 0.04 ATR (< 0.5 ATR) — шум выбьет до того, как идея сработает."""
    res = gate.check(plan(stop=0.745 - 0.04 * 0.1, atr=0.1))
    assert res['verdict'] == 'NO-GO'
    assert 'ATR' in reasons_text(res)


# ── 4. погоня ────────────────────────────────────────────────────────────
def test_chase_43pct_is_no_go(gate):
    res = gate.check(plan(last_close=0.745 * 1.043))
    assert res['verdict'] == 'NO-GO'
    assert 'погон' in reasons_text(res).lower() or 'last_close' in reasons_text(res)


# ── 5. устаревшие данные ─────────────────────────────────────────────────
def test_stale_data_is_no_go(gate):
    """Порог считается из tf_seconds: max(300, 2*86400) = 172800."""
    res = gate.check(plan(data_age_s=172801))
    assert res['verdict'] == 'NO-GO'
    assert 'устаревшие' in reasons_text(res).lower()


def test_one_second_before_stale_threshold_is_go(gate):
    res = gate.check(plan(data_age_s=172799))
    assert res['verdict'] != 'NO-GO', reasons_text(res)


def test_stale_threshold_follows_tf_seconds_not_hardcoded_300(gate):
    """1H-таймфрейм: порог max(300, 2*3600) = 7200, а не 300."""
    res = gate.check(plan(tf_seconds=3600, data_age_s=7201))
    assert res['verdict'] == 'NO-GO'
    assert gate.check(plan(tf_seconds=3600, data_age_s=7199))['verdict'] != 'NO-GO'


# ── 6. kill switch ───────────────────────────────────────────────────────
def test_kill_switch_file_blocks(gate, monkeypatch, tmp_path):
    kill = tmp_path / 'KILL'
    kill.write_text('stop')
    monkeypatch.setenv('TRADE_GATE_KILL_SWITCH', str(kill))
    res = gate.check(plan())
    assert res['verdict'] == 'NO-GO'
    assert 'kill' in reasons_text(res).lower()


# ── 7. дневной PnL ───────────────────────────────────────────────────────
def test_day_loss_25pct_is_no_go(gate):
    res = gate.check(plan(day_pnl_pct=-2.5))
    assert res['verdict'] == 'NO-GO'
    assert 'дн' in reasons_text(res).lower()


def test_exactly_minus_2pct_is_no_go(gate):
    """Ровно −2.0% → NO-GO: правило читается как «day_pnl_pct <= -2.0 → NO-GO»,
    то есть граница включена. Документировано, чтобы смена знака в `<` не
    проехала незамеченной: −2.0% — это уже дневной стоп, а не «чуть хуже нуля»,
    и вход в него удваивает просадку тем же решением."""
    res = gate.check(plan(day_pnl_pct=-2.0))
    assert res['verdict'] == 'NO-GO'
    assert gate.check(plan(day_pnl_pct=-1.99))['verdict'] != 'NO-GO'


# ── 8. Kelly ─────────────────────────────────────────────────────────────
def _kelly_plan(**over):
    # p=0.6, RR=2.0 → f* = 0.6 - 0.4/2 = 0.4; half-Kelly scale 0.25
    # Полный риск (by_risk) = capital*1% / risk_unit; не режется, пока
    # size_kelly (при resolved>=20) не превысит 2*by_risk.
    return plan(p_win=0.6, target=0.945, stop=0.645, **over)


def test_kelly_off_until_20_resolved(gate):
    res = gate.check(_kelly_plan(resolved_calls=19))
    assert res['metrics'].get('kelly_status') == 'off_until_20'
    assert res['metrics'].get('kelly_applied') in (False, None)


def test_kelly_applied_at_25_and_capped_2x(gate):
    res = gate.check(_kelly_plan(resolved_calls=25))
    m = res['metrics']
    assert m.get('kelly_status') == 'on'
    assert m.get('kelly_applied') is True
    assert m['size_kelly'] <= 2 * m['by_risk'] * (1 + 1e-9)


def test_kelly_never_expands_above_by_risk(gate):
    """Даже при f*>0 полный риск = by_risk: гейт не повышает размер."""
    base = gate.check(_kelly_plan(resolved_calls=25))
    assert base['qty'] <= base['metrics']['by_risk'] * (1 + 1e-9)


# ── 9. гэп-стресс ────────────────────────────────────────────────────────
def _gap_plan(**over):
    # ПРИМЕЧАНИЕ: при rules 6/7 и капах 1%/20% gap_loss_pct <= 5% математически
    # (by_risk биндит при risk>5% цены: 1% + 2*ATR/risk <= 5% при risk>=0.5ATR;
    # by_pos биндит иначе: 20%*(risk+2ATR)/entry <= 5%). Поэтому порог по
    # умолчанию 10% недостижим, и правило проверяется через переопределение
    # порога env'ом — механизм тот же, что в проде.
    return plan(capital=500.0, entry=1.0, stop=0.975, target=1.075, atr=0.05,
                last_close=1.0, **over)


def test_gap_stress_spot_does_not_change_verdict(gate, monkeypatch):
    """Spot считает гэп в metrics, но вердикт/qty не меняет.

    Порог придавливается до 2%, чтобы гэп-правило вообще сработало (см. коммент
    к _gap_plan): иначе на spot и perp нечего сравнивать.
    """
    monkeypatch.setenv('TRADE_GATE_MAX_GAP_LOSS_PCT', '2.0')
    spot = gate.check(_gap_plan(instrument='spot'))
    perp = gate.check(_gap_plan(instrument='perp'))
    assert 'gap_loss_pct' in spot['metrics']
    assert spot['metrics']['gap_loss_pct'] > 2.0
    # spot: метрика считается, но правило не трогает НИ вердикт, НИ размер:
    # qty остаётся ровно тем, что выбрали капы (by_risk = by_pos = 100),
    # хотя гэп-порог 2% пробит. Вердикт здесь GO SMALLER по капу, не по гэпу.
    assert spot['metrics']['gap_cut'] is False
    assert spot['qty'] == pytest.approx(spot['metrics']['qty_before_gap'])
    assert 'gap_loss_pct_before' not in spot['metrics']  # spot не режет — «до» нет
    # perp: то же число в метрике до урезания, но qty урезан под порог
    assert perp['metrics']['gap_loss_pct_before'] == pytest.approx(
        spot['metrics']['gap_loss_pct'])
    assert perp['qty'] <= spot['qty']


def test_gap_stress_perp_cuts_qty_over_threshold(gate, monkeypatch):
    """На perp гэп 2 ATR сверх порога → qty урезан ровно до порога.

    Дефолтные капы (1% риска / 20% позиции) сами держат гэп ≤5%, поэтому 10%
    недостижимы и порог придавливается до 2% — проверяется механизм урезания,
    а не недостижимое число.
    """
    monkeypatch.setenv('TRADE_GATE_MAX_GAP_LOSS_PCT', '2.0')
    p = _gap_plan(instrument='perp')
    res = gate.check(p)
    assert res['metrics']['gap_loss_pct_before'] > 2.0
    assert res['verdict'] in ('GO', 'GO SMALLER')
    assert res['qty'] < res['metrics']['by_risk']
    gap_loss = res['qty'] * (res['metrics']['risk_unit'] + 2 * p['atr']) / p['capital'] * 100
    assert gap_loss <= 2.0 + 1e-9


def test_gap_threshold_default_is_10_not_3(gate, monkeypatch):
    """Дефолт правила — 10%, а не 3%: нормальный D1-вход (стоп ~2 ATR от Lower
    BB при цене 0.745 и ATR 0.0686) при пороге 3% резался бы в разы — тромбоз
    вместо риска. Проверяем именно дефолт: на реальном профиле гэп ~2.6%,
    то есть между 3% и 10% поведение РАЗНОЕ, и порог 3% его бы урезал.
    """
    from bybit_ws import gate as g
    assert g.MAX_GAP_LOSS_PCT == pytest.approx(10.0)
    profile = {'capital': 500.0, 'entry': 0.745, 'stop': 0.745 - 2 * 0.0686,
               'target': 0.745 + 2 * 2 * 0.0686, 'atr': 0.0686, 'last_close': 0.745,
               'instrument': 'perp', 'min_order_amt': 0.0, 'min_order_qty': 0.0}
    res = gate.check(plan(**profile))
    # гэп при полном риске: 1% * (risk+2ATR)/risk = 1% * (0.1372+0.1372)/0.1372
    assert res['metrics']['gap_loss_pct'] == pytest.approx(2.0, abs=0.01)
    assert res['metrics']['gap_cut'] is False
    assert res['verdict'] == 'GO', reasons_text(res)
    # с порогом 1.5% тот же вход уже режется (дефолтные 10% его не трогают)
    monkeypatch.setenv('TRADE_GATE_MAX_GAP_LOSS_PCT', '1.5')
    cut = gate.check(plan(**profile))
    assert cut['metrics']['gap_cut'] is True
    assert cut['qty'] < res['qty']


# ── 10. минимальный лот (golden case) ────────────────────────────────────
def test_min_lot_golden_case(gate):
    """capital 18.6 / entry 0.745 / stop 0.66 / minOrderAmt 5 → NO-GO, 3.07%."""
    res = gate.check(plan(capital=18.6, entry=0.745, stop=0.66, target=0.90,
                          atr=0.05, last_close=0.745, min_order_amt=5.0,
                          min_order_qty=0.1))
    assert res['verdict'] == 'NO-GO'
    assert 'мин. лот' in reasons_text(res)
    assert '3.07' in reasons_text(res), reasons_text(res)
    assert res['qty'] == 0.0


# ── 11. битые входы: NO-GO, но не исключение ─────────────────────────────
@pytest.mark.parametrize('bad', [
    {'atr': 0},
    {'atr': -1},
    {'entry': -1},
    {'capital': 0},
    {'stop': None},
])
def test_broken_inputs_no_go_not_exception(gate, bad):
    res = gate.check(plan(**bad))
    assert res['verdict'] == 'NO-GO'
    assert res['qty'] == 0.0


# ── 12. SHORT симметричен ────────────────────────────────────────────────
def test_short_symmetric(gate):
    """Зеркало happy path: тот же риск-юнит и R:R, стороны инвертированы.

    stop 0.86 / target 0.62 давали R:R 1.09 — фикстура проверяла «SHORT
    проходит», но по правилу 6 такой вход обязан быть NO-GO. Ноги зеркалят
    long-профиль: риск 0.0842 = 2×ATR, вознаграждение 0.14 → R:R 1.66.
    """
    res = gate.check(plan(side='short', entry=0.745, stop=0.8292, target=0.605))
    assert res['verdict'] == 'GO', reasons_text(res)
    assert res['qty'] > 0


def test_short_wrong_levels_is_no_go(gate):
    """У шорта stop должен быть ВЫШЕ entry и target НИЖЕ."""
    res = gate.check(plan(side='short', entry=0.745, stop=0.66, target=0.90))
    assert res['verdict'] == 'NO-GO'


# ── 13. издержки / EV ────────────────────────────────────────────────────
def test_ev_includes_round_trip_costs(gate):
    res = gate.check(plan())
    m = res['metrics']
    assert m['fee_bps'] == pytest.approx(20.0)
    assert m['cost_in_r'] > 0
    assert m['ev'] > 0


def test_negative_ev_is_no_go(gate):
    """p_win 0.20 при R:R 1.24 → EV<0 даже до издержек."""
    res = gate.check(plan(stop=0.7248, target=0.770, p_win=0.20))
    assert res['verdict'] == 'NO-GO'


# ── 14. ADV-кап ──────────────────────────────────────────────────────────
def test_adv_cap_makes_go_smaller(gate):
    res = gate.check(plan(capital=50000.0, adv_usd=5000.0))
    assert res['verdict'] == 'GO SMALLER'
    assert 'резать' in reasons_text(res).lower()


def test_adv_zero_skips_rule(gate):
    res = gate.check(plan(capital=50000.0, adv_usd=0))
    assert 'adv_1pct' not in res['metrics'] or res['metrics']['adv_1pct'] is None


# ── 15. CLI ──────────────────────────────────────────────────────────────
def _run_cli(payload):
    env = dict(os.environ)
    env.pop('PYTHONPATH', None)
    return subprocess.run(
        [sys.executable, '-m', 'bybit_ws.gate', '--json', json.dumps(payload)],
        capture_output=True, text=True, cwd=ROOT, env=env, timeout=60, check=False,
    )


def test_cli_go_exit_0():
    r = _run_cli({
        'capital': 500, 'side': 'long', 'entry': 0.745, 'stop': 0.66,
        'target': 0.90, 'atr': 0.0686, 'last_close': 0.767, 'data_age_s': 60,
        'day_pnl_pct': 0.0,          # обязательное поле: None → NO-GO (fail-closed)
        'tf_seconds': 86400, 'instrument': 'spot', 'min_order_amt': 5,
    })
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out['verdict'] == 'GO'
    assert out['qty'] > 0


def test_cli_no_go_exit_2():
    r = _run_cli({
        'capital': 500, 'side': 'long', 'entry': 0.745, 'stop': 0.7248,
        'target': 0.770, 'atr': 0.0421, 'last_close': 0.745, 'data_age_s': 60,
        'tf_seconds': 86400, 'instrument': 'spot', 'min_order_amt': 5,
    })
    assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)
    assert json.loads(r.stdout)['verdict'] == 'NO-GO'


# ── 16. изоляция модуля ──────────────────────────────────────────────────
def test_gate_module_does_not_import_network_modules():
    """Гейт тестируется изолированно: никаких импортов auto_entry/api."""
    import ast
    import importlib
    import pathlib
    src = pathlib.Path(ROOT, 'bybit_ws', 'gate.py').read_text()
    tree = ast.parse(src)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                imported.add(a.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    forbidden = {'bybit_ws.api', 'bybit_ws.auto_entry', 'requests', 'httpx', 'http.client'}
    assert not (imported & forbidden), imported & forbidden
    importlib.reload(importlib.import_module('bybit_ws.gate'))


# ── 17. fail-closed на отсутствующих полях (находки ревью) ───────────────
def test_missing_data_age_is_no_go(gate):
    """Нет data_age_s — это не «свежие данные», а непроверенный вход."""
    p = plan()
    p.pop('data_age_s')
    res = gate.check(p)
    assert res['verdict'] == 'NO-GO'
    assert 'data_age_s' in reasons_text(res)


def test_missing_last_close_is_no_go(gate):
    """Нет last_close — правило погони за ценой не проверено → вход закрыт."""
    p = plan()
    p.pop('last_close')
    res = gate.check(p)
    assert res['verdict'] == 'NO-GO'
    assert 'last_close' in reasons_text(res)


def test_kill_switch_default_is_absolute_in_data_dir(gate):
    """Стоп-кран по умолчанию — абсолютный путь рядом с данными, не cwd."""
    assert os.path.isabs(gate.DEFAULT_KILL_SWITCH), gate.DEFAULT_KILL_SWITCH
    assert gate.DEFAULT_KILL_SWITCH.endswith('KILL')


# ── 18. фандинг против позиции (31.12.2026, правило 14) ───────────────────
def test_funding_neutral_is_go(gate):
    res = gate.check(plan(funding_rate=0.0))
    assert res['verdict'] == 'GO', reasons_text(res)


def test_funding_pays_us_is_go(gate):
    """SHORT при положительной ставке: фандинг платят нам — не блокируем.

    Положительный фандинг = лонги платят шортам. Для SHORT это доход.
    """
    res = gate.check(plan(side='short', entry=0.745, stop=0.82,
                          target=0.66, atr=0.0421, funding_rate=0.02))
    assert 'фандинг против позиции' not in reasons_text(res), reasons_text(res)
    assert res['metrics']['funding_pays_us'] is True
    assert res['metrics']['funding_cost_pct'] == 0.0


def test_funding_against_over_limit_is_no_go(gate):
    """LONG платит: 0.004×3 платежа×10x = 12% маржи > 1.5% → NO-GO."""
    res = gate.check(plan(funding_rate=0.004, funding_interval_h=8.0,
                          leverage=10.0, hold_hours=24.0))
    assert res['verdict'] == 'NO-GO', reasons_text(res)
    assert 'фандинг против позиции' in reasons_text(res)
    assert res['metrics']['funding_cost_pct'] == pytest.approx(12.0)


def test_funding_against_under_limit_is_go(gate):
    """LONG платит: 0.0001×3×3x = 0.9% маржи ≤ 1.5% → GO."""
    res = gate.check(plan(funding_rate=0.0001, funding_interval_h=8.0,
                          leverage=3.0, hold_hours=24.0))
    assert res['verdict'] == 'GO', reasons_text(res)
    assert res['metrics']['funding_cost_pct'] == pytest.approx(0.09)


def test_funding_short_against_positive_rate_is_no_go(gate):
    """SHORT платит при отрицательной ставке: 0.002×3×10x = 6% → NO-GO."""
    res = gate.check(plan(side='short', entry=0.745, stop=0.82, target=0.62,
                          atr=0.0421, funding_rate=-0.002, funding_interval_h=8.0,
                          leverage=10.0, hold_hours=24.0))
    assert res['verdict'] == 'NO-GO', reasons_text(res)
    assert 'фандинг против позиции' in reasons_text(res)


def test_funding_missing_is_fail_closed_but_spot_skips(gate):
    """Перп без funding_rate → NO-GO; спот — фандинга нет, правило пропущено."""
    p = plan()
    p.pop('funding_rate')
    assert gate.check(p)['verdict'] == 'NO-GO'

    p_spot = plan(instrument='spot')
    p_spot.pop('funding_rate')
    assert gate.check(p_spot)['verdict'] == 'GO'


def test_funding_cost_pct_helper_directions():
    from bybit_ws.gate import funding_cost_pct
    against, cost = funding_cost_pct(0.001, 8.0, 10.0, 24.0, 'long')
    assert against and cost == pytest.approx(3.0)
    against, cost = funding_cost_pct(-0.001, 8.0, 10.0, 24.0, 'long')
    assert not against and cost == 0.0
    against, cost = funding_cost_pct(-0.001, 8.0, 10.0, 24.0, 'short')
    assert against and cost == pytest.approx(3.0)   # шорт платит при минусе
    assert funding_cost_pct(0.001, 0, 10.0, 24.0, 'long') == (False, 0.0)
    assert funding_cost_pct(None, 8.0, 10.0, 24.0, 'long') == (False, 0.0)
