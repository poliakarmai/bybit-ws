"""Pre-trade gate: детерминированный слой правил ПОСЛЕ стратегии.

LLM-судья (`entry_judge`) читает тексты и не видит числа сделки. Этот модуль —
наоборот: только числа, никаких моделей. Контракт односторонний —
**гейт может лишь ужесточить вход**: GO → GO SMALLER → NO-GO, обратно никогда.

Модуль чистый: без сети, без импортов из `api`/`auto_entry`, единственное
чтение с диска — файл kill switch. Поэтому тестируется изолированно.

Правила (пороги переопределяются env `TRADE_GATE_<NAME>`):

| # | правило | дефолт |
|---|---------|--------|
| 1 | kill switch файл существует → NO-GO | `KILL` |
| 2 | дневной PnL ≤ −2.0% → NO-GO | −2.0 |
| 3 | atr/entry/capital ≤ 0 → NO-GO (fail-closed) | — |
| 4 | уровни: long stop<entry<target, short target<entry<stop | — |
| 5 | данные старше max(300, 2×tf) → NO-GO | — |
| 6 | R:R ≥ 1.5 | 1.5 |
| 7 | стоп ≥ 0.5×ATR | 0.5 |
| 8 | |entry−last_close| ≤ 1 ATR и ≤ 3% | 1.0 / 3.0 |
| 9 | EV = p·RR − (1−p) − cost_in_r > 0 | fee 20 bps, slip 0.05 ATR |
| 10 | размер: 1% риска, 20% позиции, 1% ADV, Kelly-кап с 20 резолвов | 1 / 20 / 1 |
| 12 | минимальный лот не влезает в 1% риска → NO-GO | — |
| 13 | гэп-стресс 2×ATR на perp ≤ 10% счёта | 10.0 |
| 14 | стоимость фандинга против позиции за hold ≤ 1.5% маржи | 1.5 |
| 15 | funding_rate отсутствует → NO-GO (fail-closed) | — |

CLI:
    python3 -m bybit_ws.gate --json '{"capital":500,"side":"long",...}'
    exit 0 — GO/GO SMALLER, 2 — NO-GO.
"""
import json
import math
import os
import sys

# ── Пороги по умолчанию ──
try:                          # kill switch живёт рядом с данными, а не в cwd
    from .constants import DATA_DIR as _DATA_DIR
    DEFAULT_KILL_SWITCH = os.path.join(_DATA_DIR, 'KILL')
except Exception:             # constants недоступны (изолированный импорт) — cwd
    DEFAULT_KILL_SWITCH = os.path.abspath('KILL')
MAX_DAY_LOSS_PCT = 2.0       # дневной стоп: хуже −2% не входим
MIN_RR = 1.5                 # ниже 1.5 R:R издержки съедают половину эджа
MIN_STOP_ATR = 0.5           # стоп ближе 0.5 ATR — это шум, а не идея
MAX_CHASE_ATR = 1.0          # вход не дальше 1 ATR от last_close
MAX_CHASE_PCT = 3.0          # ...и не дальше 3% цены
FEE_BPS = 20.0               # round-trip taker: 2 × 10 bps
SLIP_ATR = 0.05              # проскальзывание в ATR
RISK_PCT = 1.0               # риск на сделку, % капитала
MAX_POS_PCT = 20.0           # позиция не больше 20% капитала
ADV_PCT = 1.0                # не больше 1% дневного оборота
KELLY_SCALE = 0.25           # доля Kelly (полный Kelly пережигает)
KELLY_MIN_CALLS = 20         # до 20 резолвов Kelly не применяется вообще
KELLY_CAP_X = 2.0            # и не больше 2× базового риска
MAX_GAP_LOSS_PCT = 10.0      # гэп 2 ATR на perp не должен стоить >10% счёта
STALE_MIN_S = 300            # нижняя граница свежести данных
FUNDING_COST_MAX_PCT = 1.5   # фандинг ПРОТИВ позиции за hold: не больше % маржи
FUNDING_DEFAULT_INTERVAL_H = 8.0
FUNDING_DEFAULT_HOLD_H = 24.0   # = TIME_EXIT_MAX_HOURS: дольше позицию не держим


def _env(name, default):
    """Порог из TRADE_GATE_<NAME>; мусор в env не ломает гейт."""
    raw = os.environ.get(f'TRADE_GATE_{name}')
    if not raw:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _num(plan, key, default=float('nan')):
    """Число из плана; None/мусор/нечисло → NaN (никогда не исключение)."""
    try:
        val = float(plan.get(key, default))
    except (TypeError, ValueError):
        return float('nan')
    return val if math.isfinite(val) else float('nan')


def _opt(plan, key, default):
    """Число из плана с дефолтом вместо NaN (для необязательных полей)."""
    val = _num(plan, key)
    return default if math.isnan(val) else val


def funding_cost_pct(rate, interval_h, leverage, hold_hours, side) -> tuple:
    """Стоимость фандинга ПРОТИВ позиции за hold, в % маржи.

    Возвращает (against, cost_pct): against=True, если фандинг платим мы
    (LONG платит при rate > 0, SHORT при rate < 0). Считается в % маржи:
    |rate| × (hold_hours / interval_h) × leverage × 100.
    Общий хелпер для гейта и авто-шорта — одна формула на всех.
    """
    if rate is None or interval_h is None or interval_h <= 0:
        return False, 0.0
    against = (rate < 0) if str(side).lower() == 'short' else (rate > 0)
    if not against:
        return False, 0.0
    n_pay = hold_hours / interval_h
    return True, abs(rate) * n_pay * max(leverage, 1.0) * 100.0


def check(plan):
    """Прогнать план через правила. Возвращает verdict/qty/reasons/metrics.

    Args:
        plan: capital, side ('long'|'short'), entry, stop, target, atr,
            last_close, data_age_s, tf_seconds, instrument ('spot'|'perp'),
            min_order_amt, min_order_qty, adv_usd (0/None — правило
            пропускается), p_win (0.5), day_pnl_pct (0.0),
            resolved_calls (0).

    Returns:
        dict: {'verdict': 'GO'|'GO SMALLER'|'NO-GO', 'qty': float,
        'reasons': [str], 'metrics': dict}. NO-GO всегда с qty=0.0.
        Битый план (atr=0, entry<0, stop=None) даёт NO-GO, а не исключение.
    """
    kill_switch = os.environ.get('TRADE_GATE_KILL_SWITCH', DEFAULT_KILL_SWITCH)
    max_day_loss = _env('MAX_DAY_LOSS_PCT', MAX_DAY_LOSS_PCT)
    min_rr = _env('MIN_RR', MIN_RR)
    min_stop_atr = _env('MIN_STOP_ATR', MIN_STOP_ATR)
    max_chase_atr = _env('MAX_CHASE_ATR', MAX_CHASE_ATR)
    max_chase_pct = _env('MAX_CHASE_PCT', MAX_CHASE_PCT)
    fee_bps = _env('FEE_BPS', FEE_BPS)
    slip_atr = _env('SLIP_ATR', SLIP_ATR)
    risk_pct = _env('RISK_PCT', RISK_PCT)
    max_pos_pct = _env('MAX_POS_PCT', MAX_POS_PCT)
    adv_pct = _env('ADV_PCT', ADV_PCT)
    kelly_scale = _env('KELLY_SCALE', KELLY_SCALE)
    kelly_min_calls = _env('KELLY_MIN_CALLS', KELLY_MIN_CALLS)
    kelly_cap_x = _env('KELLY_CAP_X', KELLY_CAP_X)
    max_gap_pct = _env('MAX_GAP_LOSS_PCT', MAX_GAP_LOSS_PCT)
    stale_min_s = _env('STALE_MIN_S', STALE_MIN_S)

    fail = []      # жёсткие причины → NO-GO
    notes = []     # урезания размера → GO SMALLER
    metrics = {}

    side = str(plan.get('side') or 'long').lower()
    instrument = str(plan.get('instrument') or 'perp').lower()
    capital = _num(plan, 'capital')
    entry = _num(plan, 'entry')
    stop = _num(plan, 'stop')
    target = _num(plan, 'target')
    atr = _num(plan, 'atr')
    last_close = _opt(plan, 'last_close', None)
    data_age_s = _opt(plan, 'data_age_s', None)
    tf_seconds = _opt(plan, 'tf_seconds', 86400.0)
    min_order_amt = _opt(plan, 'min_order_amt', 0.0)
    min_order_qty = _opt(plan, 'min_order_qty', 0.0)
    adv_usd = _opt(plan, 'adv_usd', 0.0)
    p_win = _opt(plan, 'p_win', 0.5)
    day_pnl_pct = _opt(plan, 'day_pnl_pct', None)
    resolved_calls = int(_opt(plan, 'resolved_calls', 0.0))
    order_type = str(plan.get('order_type') or 'market').lower()
    funding_rate = _num(plan, 'funding_rate')
    funding_interval_h = _opt(plan, 'funding_interval_h', FUNDING_DEFAULT_INTERVAL_H)
    leverage = _opt(plan, 'leverage', 1.0)
    hold_hours = _opt(plan, 'hold_hours', FUNDING_DEFAULT_HOLD_H)
    max_funding_pct = _env('FUNDING_COST_MAX_PCT', FUNDING_COST_MAX_PCT)

    metrics.update({
        'side': side, 'instrument': instrument, 'p_win': p_win,
        'fee_bps': fee_bps, 'resolved_calls': resolved_calls,
        'day_pnl_pct': day_pnl_pct,
    })

    # ── 1. kill switch ──
    try:
        if os.path.exists(kill_switch):
            fail.append(f'kill switch активен ({kill_switch})')
    except OSError as e:
        # fail-closed: нечитаемый путь стоп-крана — это не «правило не сработало»
        fail.append(f'kill switch не проверен ({kill_switch}): {type(e).__name__}: {e}')

    # ── 2. дневной стоп (граница включена: −2.0% — это уже стоп) ──
    if day_pnl_pct is None:
        # fail-closed: «источника нет» — не то же самое, что «PnL ровно ноль»
        fail.append('day_pnl_pct отсутствует — дневной лимит не проверен')
    elif day_pnl_pct <= -max_day_loss:
        fail.append(f'дневной PnL {day_pnl_pct:.2f}% ≤ −{max_day_loss:.1f}% — дневной стоп')

    # ── 3. битые входы: fail-closed, но без исключений ──
    broken = []
    for name, val in (('capital', capital), ('entry', entry), ('stop', stop),
                      ('target', target), ('atr', atr)):
        if math.isnan(val):
            broken.append(f'{name} отсутствует')
    for name, val in (('capital', capital), ('entry', entry), ('atr', atr)):
        if not math.isnan(val) and val <= 0:
            broken.append(f'{name} {val:g} ≤ 0')
    if broken:
        fail.append('битые входы: ' + ', '.join(broken))

    # ── 4. уровни ──
    if not broken:
        levels_ok = (target < entry < stop) if side == 'short' else (stop < entry < target)
        if not levels_ok:
            need = 'target<entry<stop' if side == 'short' else 'stop<entry<target'
            fail.append(f'уровни {side.upper()} нарушены: нужен {need}, '
                        f'получено {stop:g}/{entry:g}/{target:g}')

    # ── 5. свежесть данных: порог из таймфрейма, а не хардкод 300 ──
    stale_after_s = max(stale_min_s, 2 * tf_seconds)
    metrics['stale_after_s'] = stale_after_s
    metrics['data_age_s'] = data_age_s
    if data_age_s is None:
        # fail-closed: отсутствие поля — это не «свежие данные», а непроверенный вход
        fail.append('data_age_s отсутствует — свежесть данных не проверена')
    elif data_age_s > stale_after_s:
        fail.append(f'устаревшие данные: {data_age_s:.0f}s > {stale_after_s:.0f}s '
                    f'({tf_seconds:.0f}s TF)')
    if last_close is None:
        fail.append('last_close отсутствует — правило погони за ценой не проверено')

    if not broken:
        risk_unit = abs(entry - stop)
        reward = abs(target - entry)
        metrics['risk_unit'] = risk_unit
        metrics['reward_unit'] = reward

        # ── 6. R:R ──
        rr = reward / risk_unit if risk_unit > 0 else 0.0
        metrics['rr'] = rr
        if rr < min_rr:
            fail.append(f'R:R {rr:.2f} < {min_rr:.1f} — цель не оплачивает риск')

        # ── 7. стоп не в шуме ──
        if risk_unit < min_stop_atr * atr:
            fail.append(f'стоп {risk_unit:.4g} < {min_stop_atr:.2f}×ATR '
                        f'({min_stop_atr * atr:.4g}) — выбьет шумом')

        # ── 8. погоня за ценой ──
        short = side == 'short'
        if last_close is not None:          # отсутствие поля уже попало в fail выше
            gap_abs = abs(entry - last_close)
            gap_pct = gap_abs / last_close * 100 if last_close > 0 else 0.0
            chase_atr = gap_abs / atr if atr > 0 else 0.0
            metrics['chase_atr'] = chase_atr
            metrics['chase_pct'] = gap_pct
            # Направленная погоня: для LONG платим вверх, если вход ВЫШЕ рынка;
            # для SHORT — если вход НИЖЕ рынка. Лимитка на откате (вход ниже
            # рынка для LONG) ничего не догоняет: она исполнится только если
            # цена вернётся к уровню, иначе истечёт по TTL. Раньше правило
            # считало |entry − last_close| и блокировало КАЖДУЮ лимитку в
            # откате (NEAR 20.12: вход 1.79 при рынке 2.33 → «погоня 3.5 ATR»,
            # при том что цена физически не может «убежать» от лимитки).
            paying_up = (entry < last_close) if short else (entry > last_close)
            if order_type != 'limit':
                # Для маркет-ордера направление не спасает: план, отличающийся
                # от рынка, всё равно исполнится по рынку — проверяем |gap|.
                paying_up = True
            metrics['paying_up'] = paying_up
            metrics['order_type'] = order_type
            if paying_up and (chase_atr > max_chase_atr or gap_pct > max_chase_pct):
                fail.append(f'погоня за ценой: вход {entry:g} vs last_close {last_close:g} '
                            f'= {chase_atr:.2f} ATR / {gap_pct:.2f}% '
                            f'(лимит {max_chase_atr:.1f} ATR и {max_chase_pct:.1f}%)')

        # ── 9. издержки и EV ──
        cost_in_r = 0.0
        if entry > 0 and risk_unit > 0:
            cost_in_r = (fee_bps / 10000.0 + slip_atr * atr / entry) * entry / risk_unit
        ev = p_win * rr - (1 - p_win) - cost_in_r
        metrics['cost_in_r'] = cost_in_r
        metrics['ev'] = ev
        if ev <= 0:
            fail.append(f'EV {ev:+.3f}R ≤ 0 при p_win {p_win:.2f}, R:R {rr:.2f}, '
                        f'издержки {cost_in_r:.3f}R')

        # ── 10. размеры: риск, позиция, оборот, Kelly ──
        by_risk = capital * risk_pct / 100.0 / risk_unit
        by_pos = capital * max_pos_pct / 100.0 / entry
        metrics['by_risk'] = by_risk
        metrics['by_pos'] = by_pos
        caps = {'by_risk': by_risk, 'by_pos': by_pos}

        if adv_usd > 0:
            adv_1pct = adv_usd * adv_pct / 100.0 / entry
            metrics['adv_1pct'] = adv_1pct
            caps['adv_1pct'] = adv_1pct
        else:
            metrics['adv_1pct'] = None  # 0/None → правило пропускается

        # Kelly — только после 20 резолвнутых прогнозов: на меньшей выборке
        # p_win ещё шум, и f* уводит размер в случайную сторону.
        metrics['kelly_status'] = 'off_until_20'
        metrics['kelly_applied'] = False
        metrics['size_kelly'] = None
        if resolved_calls >= kelly_min_calls and rr > 0:
            f_star = p_win - (1 - p_win) / rr
            metrics['kelly_f_star'] = f_star
            if f_star > 0:
                size_kelly = min(capital * kelly_scale * f_star / risk_unit,
                                 kelly_cap_x * by_risk)
                metrics['kelly_status'] = 'on'
                metrics['kelly_applied'] = True
                metrics['size_kelly'] = size_kelly
                caps['size_kelly'] = size_kelly
            else:
                metrics['kelly_status'] = 'on_no_edge'

        binding = min(caps, key=lambda k: caps[k])
        qty = caps[binding]
        metrics['binding_cap'] = binding
        metrics['qty_before_gap'] = qty

        # ── 13. гэп-стресс: 2×ATR против позиции ──
        gap_loss_pct = qty * (risk_unit + 2 * atr) / capital * 100
        metrics['gap_loss_pct'] = gap_loss_pct
        metrics['gap_cut'] = False
        if instrument == 'perp' and gap_loss_pct > max_gap_pct:
            per_unit = risk_unit + 2 * atr
            cut = min(qty, capital * max_gap_pct / 100.0 / per_unit) if per_unit > 0 else qty
            metrics['gap_cut'] = True
            metrics['gap_cut_from'] = qty
            metrics['gap_loss_pct_before'] = gap_loss_pct
            metrics['gap_loss_pct'] = cut * per_unit / capital * 100
            notes.append(f'гэп-стресс perp: {gap_loss_pct:.1f}% счёта на 2×ATR, '
                         f'резать {qty:.4g} → {cut:.4g}')
            qty = cut
            binding = 'gap_stress'
            metrics['binding_cap'] = binding

        metrics['qty'] = qty
        metrics['risk_usd'] = qty * risk_unit
        metrics['notional'] = qty * entry

        # ── 12. минимальный лот против 1% риска ──
        lot_qty = max(min_order_qty, min_order_amt / entry if entry > 0 else 0.0)
        if lot_qty > 0 and (qty * entry < min_order_amt or qty < min_order_qty):
            risk_pct_of_capital = lot_qty * risk_unit / capital * 100
            fail.append(f'мин. лот {lot_qty:.2f} ед. = ${lot_qty * entry:.2f} '
                        f'не влезает в {risk_pct:.0f}% риска: '
                        f'{risk_pct_of_capital:.2f}% капитала на стопе')
            metrics['min_lot_qty'] = lot_qty
            metrics['min_lot_risk_pct'] = risk_pct_of_capital

        # ── 11. урезание относительно полного риска ──
        if qty < by_risk * 0.999:
            notes.append(f'резать до {binding} ({qty:.4g} ед.)')

    # ── 14. фандинг против позиции: стоимость удержания ≤ FUNDING_COST_MAX_PCT ──
    # Обязательное правило (31.12.2026): ставка берётся из тикера биржи,
    # интервал — fundingIntervalHour, плечо — плана. Стоимость считается в %%
    # МАРЖИ: |rate| × (hold / interval) × leverage × 100. На споте фандинга нет
    # — правило пропускается. Нет ставки на перпе → fail-closed NO-GO.
    metrics['funding_rate'] = None if math.isnan(funding_rate) else funding_rate
    metrics['funding_interval_h'] = funding_interval_h
    metrics['leverage'] = leverage
    metrics['hold_hours'] = hold_hours
    metrics['funding_cost_pct'] = None
    metrics['funding_pays_us'] = None
    if instrument != 'spot':
        if math.isnan(funding_rate):
            fail.append('funding_rate отсутствует — стоимость фандинга не проверена')
        else:
            against, cost_pct = funding_cost_pct(
                funding_rate, funding_interval_h, leverage, hold_hours, side)
            metrics['funding_pays_us'] = not against
            metrics['funding_cost_pct'] = cost_pct
            metrics['funding_payments'] = hold_hours / funding_interval_h if funding_interval_h > 0 else 0.0
            if against and cost_pct > max_funding_pct:
                fail.append(
                    f'фандинг против позиции: {cost_pct:.2f}% маржи за {hold_hours:.0f}ч '
                    f'(ставка {funding_rate * 100:+.4f}%/{funding_interval_h:g}ч, '
                    f'плечо {leverage:g}x, лимит {max_funding_pct:.1f}%)')

    # ── 15. вердикт: NO-GO всегда с qty=0.0 ──
    if fail:
        return {'verdict': 'NO-GO', 'qty': 0.0, 'reasons': fail + notes,
                'metrics': metrics}
    if notes:
        return {'verdict': 'GO SMALLER', 'qty': metrics['qty'],
                'reasons': notes, 'metrics': metrics}
    return {'verdict': 'GO', 'qty': metrics['qty'], 'reasons': notes,
            'metrics': metrics}


def main(argv=None):
    """CLI: `python3 -m bybit_ws.gate --json '<plan>'` → JSON и exit-код."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if '--json' not in argv:
        sys.stderr.write("usage: python3 -m bybit_ws.gate --json '<plan json>'\n")
        return 2
    try:
        plan = json.loads(argv[argv.index('--json') + 1])
    except (IndexError, ValueError) as e:
        sys.stderr.write(f'битый JSON плана: {e}\n')
        return 2
    if not isinstance(plan, dict):
        sys.stderr.write('план должен быть JSON-объектом\n')
        return 2
    res = check(plan)
    sys.stdout.write(json.dumps(res, ensure_ascii=False) + '\n')
    return 0 if res['verdict'] in ('GO', 'GO SMALLER') else 2


if __name__ == '__main__':
    sys.exit(main())