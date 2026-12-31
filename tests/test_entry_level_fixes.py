"""Регрессии входа 20.12.2026: двойной дисконт, конвенция стопа, погоня, потолок.

Контекст: 7 суток 0 исполнений. Лимитка NEAR стояла на 23% ниже рынка, GATE
всегда отвечал NO-GO по двум причинам сразу, `BYBIT_GATE_ENFORCE=0` превращал
вердикт в телеметрию, TTL 2ч снимал ордер и цикл ставил ту же цену.

Четыре дефекта:
1. `_entry_discount` — произведение 0.95 × 0.95 = 0.9025 < стопа 0.93, вход
   ниже стопа у 22/22 символов конфига;
2. `_gate_stop_price` — стоп считался как `lower × 0.93` и оказывался ВЫШЕ
   входа, когда вход стоит под полосой (NEAR: entry 1.79, «стоп» 1.845);
3. `gate.check` п.8 — `|entry − last_close|` блокировал любую лимитку на откате;
4. `_entry_level_price` — уровня на 20%+ под рынком за TTL не достичь.

Запуск:
    cd /home/openclaw/bybit-ws && python3 -m pytest tests/test_entry_level_fixes.py -q
"""
import os
import sys

os.environ['BYBIT_LOG_SILENT'] = '1'
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest


@pytest.fixture()
def ae():
    return pytest.importorskip('bybit_ws.auto_entry')


@pytest.fixture()
def gate(tmp_path, monkeypatch):
    for k in list(os.environ):
        if k.startswith('TRADE_GATE_'):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv('TRADE_GATE_KILL_SWITCH', str(tmp_path / 'KILL'))
    return pytest.importorskip('bybit_ws.gate')


# ── 1. дисконт: минимум, а не произведение ───────────────────────────────
def test_discount_takes_min_not_product(ae):
    """0.95 × 0.95 = 0.9025 уводил вход ниже стопа 0.93 — берём 0.95."""
    assert ae._entry_discount(0.95, 0.95) == pytest.approx(0.95)


def test_discount_regime_can_tighten(ae):
    """Режим строже per-symbol → применяется режимный (может только ужесточить)."""
    assert ae._entry_discount(0.97, 0.90) == pytest.approx(0.90)


def test_discount_never_multiplies(ae):
    """Регрессия: произведение давало 0.9025 (0.95×0.95) и 0.855 (0.95×0.90).

    После фикса стоп гейта перестал считаться от BB (он ATR-based), поэтому
    «дисконт ≥ 0.93» больше не инвариант: HIGH_VOL даёт 0.90 — это ЗАКОННО,
    режим ужесточает вход. Инвариант теперь другой: результат равен минимуму
    входов, никогда не произведение.
    """
    cases = ((0.95, 0.95), (0.95, 0.90), (0.97, 0.93), (0.95, 0.92))
    for sym_d, reg_d in cases:
        eff = ae._entry_discount(sym_d, reg_d)
        assert eff == pytest.approx(min(sym_d, reg_d))
        assert eff != pytest.approx(sym_d * reg_d) or sym_d == reg_d


def test_discount_bad_input_falls_back_to_one(ae):
    """Мусор в конфиге не превращает вход в нулевую цену."""
    assert ae._entry_discount(None, None) == pytest.approx(1.0)
    assert ae._entry_discount('', 0) == pytest.approx(1.0)
    assert ae._entry_discount(-0.5, 'x') == pytest.approx(1.0)


# ── 2. стоп гейта: всегда ниже входа, по конвенции unified_sl ────────────
def test_gate_stop_is_below_entry_when_entry_under_lower_band(ae):
    """NEAR 20.12: entry 1.79 при lower 1.984 — прежний BB×0.93 давал стоп ВЫШЕ входа."""
    entry, atr, lev = 1.7904, 0.1829, 10
    stop = ae._gate_stop_price(entry, atr, lev)
    assert stop < entry, f'стоп {stop} не ниже входа {entry}'
    # Прежняя формула (источник дефекта) — для контраста
    assert 1.9837 * 0.93 > entry


def test_gate_stop_distance_clamped_3_to_10_pct(ae):
    """Конвенция unified_sl._calc_default_sl: clamp(1.5×ATR/entry, 3%, 10%).

    Верхний предел дополнительно режется клампом ликвидации 0.8/lev,
    поэтому на 10x потолок — 8%, а не 10%.
    """
    assert ae._entry_stop_distance(100.0, 50.0, 10) == pytest.approx(0.08)   # 0.8/10
    assert ae._entry_stop_distance(100.0, 50.0, 5) == pytest.approx(0.10)    # 0.8/5 = 16% → 10%
    # ATR микроскопический → пол 3%
    assert ae._entry_stop_distance(100.0, 0.001, 10) == pytest.approx(0.03)
    # 1.5 × 1 / 100 = 1.5% → поднимается до пола 3%
    assert ae._entry_stop_distance(100.0, 1.0, 10) == pytest.approx(0.03)


def test_gate_stop_respects_liq_edge_on_high_leverage(ae):
    """На 75x потолок 10% ушёл бы за ликвидацию (0.8/75 = 1.07%)."""
    dist = ae._entry_stop_distance(100.0, 50.0, 75)
    assert dist <= 0.8 / 75 + 1e-9, f'стоп {dist} за границей ликвидации'


def test_gate_stop_zero_entry_is_safe(ae):
    """Нулевой вход не даёт отрицательной цены стопа."""
    assert ae._gate_stop_price(0, 1.0, 10) == 0.0


# ── 3. погоня: лимитка на откате не блокируется ──────────────────────────
def _plan(**over):
    p = {
        'capital': 500.0, 'side': 'long', 'entry': 0.745, 'stop': 0.6608,
        'target': 0.8850, 'atr': 0.0421, 'last_close': 0.745, 'data_age_s': 60,
        'tf_seconds': 86400, 'instrument': 'perp', 'min_order_amt': 5.0,
        'min_order_qty': 0.1, 'adv_usd': 0, 'p_win': 0.5, 'day_pnl_pct': 0.0,
        'resolved_calls': 0, 'order_type': 'limit',
        # фандинг — обязательное правило (31.12.2026): нейтральная ставка
        'funding_rate': 0.0, 'funding_interval_h': 8.0, 'leverage': 1.0,
    }
    p.update(over)
    return p


def _reasons(res):
    return ' | '.join(res['reasons'])


def test_limit_entry_below_market_is_not_chase(gate):
    """Лимитка LONG на откате (вход ниже рынка) — не погоня, вход разрешён."""
    res = gate.check(_plan(entry=0.70, stop=0.62, last_close=0.82,
                           target=0.90, order_type='limit'))
    assert 'погон' not in _reasons(res).lower(), _reasons(res)
    assert res['metrics']['paying_up'] is False


def test_limit_entry_above_market_is_chase(gate):
    """Лимитка LONG выше рынка — платим вверх, погоня ловится."""
    res = gate.check(_plan(entry=0.82, stop=0.75, last_close=0.745,
                           target=0.95, order_type='limit'))
    assert res['verdict'] == 'NO-GO'
    assert 'погон' in _reasons(res).lower(), _reasons(res)


def test_market_order_keeps_old_strict_behaviour(gate):
    """Тип market → прежнее строгое правило |gap| (проверяется и на откате)."""
    plan = _plan(entry=0.70, stop=0.62, last_close=0.82, target=0.90)
    plan.pop('order_type')          # поле отсутствует = market
    res = gate.check(plan)
    assert res['metrics']['order_type'] == 'market'
    assert res['verdict'] == 'NO-GO'
    assert 'погон' in _reasons(res).lower(), _reasons(res)


def test_short_limit_above_market_is_not_chase(gate):
    """SHORT-лимитка выше рынка — тоже откат, а не погоня."""
    res = gate.check(_plan(side='short', entry=0.95, stop=1.05, target=0.80,
                           last_close=0.845, order_type='limit'))
    assert 'погон' not in _reasons(res).lower(), _reasons(res)
    assert res['metrics']['paying_up'] is False


def test_short_limit_below_market_is_chase(gate):
    """SHORT-лимитка ниже рынка — платим вниз за исполнение."""
    res = gate.check(_plan(side='short', entry=0.70, stop=0.78, target=0.60,
                           last_close=0.845, order_type='limit'))
    assert res['verdict'] == 'NO-GO'
    assert 'погон' in _reasons(res).lower(), _reasons(res)


# ── 4. потолок входа от рынка ───────────────────────────────────────────
def test_level_capped_near_market(ae):
    """NEAR-кейс: lower×0.95 на 19% под рынком → подвинуто к 3%/1 ATR."""
    bb = {'lower': 1.9837, 'cur': 2.333}
    price, capped = ae._entry_level_price(bb, 0.95, 2.333, 0.1829)
    assert capped is True
    assert price >= 2.333 - 0.1829 - 1e-9, f'уровень {price} дальше 1 ATR от рынка'
    assert price < 2.333, 'потолок не должен поднимать вход выше рынка'


def test_level_not_capped_when_already_close(ae):
    """Уровень в пределах 3% от рынка не трогаем (потолок не срабатывает)."""
    bb = {'lower': 2.32, 'cur': 2.333}          # 2.32 × 0.95 = 2.204 → -5.5%… берём 1.0
    price, capped = ae._entry_level_price(bb, 1.0, 2.333, 0.1829)
    assert capped is False
    assert price == pytest.approx(round(2.32, 4))


def test_level_cap_uses_slip_pct_when_atr_huge(ae):
    """ATR больше процента рынка — срабатывает процентный предел, не ATR."""
    bb = {'lower': 1.0, 'cur': 100.0}
    price, capped = ae._entry_level_price(bb, 0.95, 100.0, 50.0, slip=0.03)
    assert capped is True
    assert price == pytest.approx(97.0)


def test_level_default_slip_is_1pct(ae):
    """Решение 28.12.2026: дефолтный потолок 1 % от рынка (было 3 %)."""
    bb = {'lower': 1.0, 'cur': 100.0}
    price, capped = ae._entry_level_price(bb, 0.95, 100.0, 50.0)
    assert capped is True
    assert price == pytest.approx(99.0)


def test_level_env_slip_overrides_default(ae, monkeypatch):
    """BYBIT_ENTRY_MAX_SLIP переопределяет дефолт потолка."""
    monkeypatch.setenv('BYBIT_ENTRY_MAX_SLIP', '0.02')
    bb = {'lower': 1.0, 'cur': 100.0}
    price, capped = ae._entry_level_price(bb, 0.95, 100.0, 50.0)
    assert capped is True
    assert price == pytest.approx(98.0)


def test_level_no_cur_returns_raw_level(ae):
    """Нет текущей цены — не выдумываем потолок."""
    bb = {'lower': 1.9837, 'cur': None}
    price, capped = ae._entry_level_price(bb, 0.95, None, 0.1)
    assert capped is False
    assert price == pytest.approx(round(1.9837 * 0.95, 4))


def test_level_bad_slip_falls_back(ae):
    """Мусор в env не превращает потолок в NaN (и не меняет дефолт 1 %)."""
    bb = {'lower': 1.0, 'cur': 10.0}
    price, capped = ae._entry_level_price(bb, 0.95, 10.0, 0.0, slip='junk')
    assert capped is True
    assert price == pytest.approx(9.9)


# ── 5. пропуск из-за нулевой маржи больше не молчит ─────────────────────
def test_sizing_skip_message_score_floor(ae):
    """ONDO 20.12: score 24/55 (норм. 4.8) → маржа 0 и НИ ОДНОЙ строки в логе."""
    msg = ae._sizing_skip_message('ONDOUSDT', 24, 4.8)
    assert 'SCORE FLOOR' in msg
    assert 'ONDOUSDT' in msg
    assert '24' in msg, f'raw-скор потерялся: {msg}'


def test_sizing_skip_message_lock_or_deposit(ae):
    """Маржа 0 при достаточном скоре — другая причина, другая метка."""
    msg = ae._sizing_skip_message('BTCUSDT', 40, 8.0)
    assert 'SIZING ZERO' in msg
    assert 'SCORE FLOOR' not in msg
    assert 'BTCUSDT' in msg


def test_sizing_skip_message_never_empty(ae):
    """Инвариант: ни один пропуск не бывает безымянным."""
    for raw, norm in ((0, 0), (27, 5.4), (28, 5.6), (55, 10)):
        msg = ae._sizing_skip_message('XUSDT', raw, norm)
        assert msg and 'XUSDT' in msg, f'пустое сообщение для {raw}/{norm}'