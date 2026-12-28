"""Математика трейдинга: проверка системы по формулам из руководства SanchoDT.

Что считается (все величины — на сделку, в R = единицах риска):

  * ``expectancy_r`` — матожидание ``WR × avg_win − (1 − WR) × avg_loss`` в R,
    перевод в $ и диапазон (ниже 0 — убыточна, +0.2..+0.5 — рабочее преимущество);
  * ``be_winrate`` — винрейт безубыточности ``1 / (1 + RR)`` и запас ``WR − BE``;
  * ``wr_bounds`` — границы нормы винрейта (Wilson) для данного n: выход за них
    означает, что система работает не так, как показывал бэктест;
  * ``streak_*`` — вероятность серии из k убытков подряд за n сделок и
    предельная длина серии, которая ещё укладывается в норму (P ≤ alpha);
  * ``verdict`` — четыре условия проверки стратегии из руководства.

Единица риска (1R) по умолчанию — медиана модуля убыточных сделок: в
``trade_history`` не хранится план стоп-лосса закрытой сделки, а фактические
убытки и есть наблюдённый риск. Явный риск на сделку можно передать снаружи
(``risk_basis='fixed'`` + ``risk_usd=...``).

Издержки: PnL берётся нетто (``pnl − комиссия_открытия + фандинг``), как в
``stats_validation`` — жирный WR без издержек это ложный WR.

Модуль stdlib-only и не импортирует пакет ``bybit_ws`` (``__init__`` ходит в сеть).
Запуск::

    python3 -m bybit_ws.math_check
    python3 -m bybit_ws.math_check --strategy auto_entry --json
"""

from __future__ import annotations

import argparse
import json
import math
import sys

from stats_validation import DEFAULT_DB, DEFAULT_OPEN_FEE_SHARE, Trade, load_trades

#: Нижняя граница устойчивого преимущества, R (руководство: +0.2..+0.5R).
EDGE_MIN = 0.2
#: Верхняя граница: выше — обычно признак малой выборки.
EDGE_MAX = 0.5
#: Уровень значимости для «серии убытков ещё в норме».
STREAK_ALPHA = 0.01


def be_winrate(rr: float | None) -> float | None:
    """Винрейт безубыточности: ``риск / (риск + прибыль) = 1 / (1 + RR)``."""
    if rr is None or rr <= 0:
        return None
    return 1.0 / (1.0 + rr)


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    mid = len(s) // 2
    if len(s) % 2:
        return s[mid]
    return (s[mid - 1] + s[mid]) / 2.0


def risk_unit(pnls: list[float], risk_usd: float | None = None) -> float:
    """1R в долларах: явный риск или медиана модуля убыточных сделок."""
    if risk_usd is not None and risk_usd > 0:
        return float(risk_usd)
    losses = [abs(p) for p in pnls if p < 0]
    return _median(losses) if losses else 0.0


def expectancy_r(
    pnls: list[float],
    risk_usd: float | None = None,
) -> dict:
    """Матожидание в R и всё, что из него следует.

    ``pnls`` — результаты сделок в $ (уже нетто по издержкам). Возвращает
    словарь: ``n``, ``winrate``, ``avg_win_r``, ``avg_loss_r``, ``rr``,
    ``expectancy_r``, ``expectancy_usd``, ``be_winrate``, ``edge`` (WR − BE),
    ``profit_factor``, ``risk_usd``, ``band`` (диапазон из руководства).
    """
    n = len(pnls)
    if n == 0:
        return {
            'n': 0, 'winrate': None, 'avg_win_r': None, 'avg_loss_r': None,
            'rr': None, 'expectancy_r': None, 'expectancy_usd': None,
            'be_winrate': None, 'edge': None, 'profit_factor': None,
            'risk_usd': 0.0, 'band': 'нет данных',
        }

    unit = risk_unit(pnls, risk_usd)
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    wr = len(wins) / n
    avg_win = _mean(wins)
    avg_loss = abs(_mean(losses))
    rr = (avg_win / avg_loss) if avg_loss > 0 else None
    e_usd = _mean(pnls)
    e_r = (e_usd / unit) if unit > 0 else None
    be = be_winrate(rr)
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))

    return {
        'n': n,
        'winrate': wr,
        'avg_win_r': (avg_win / unit) if unit > 0 else None,
        'avg_loss_r': (avg_loss / unit) if unit > 0 else None,
        'rr': rr,
        'expectancy_r': e_r,
        'expectancy_usd': e_usd,
        'be_winrate': be,
        'edge': (wr - be) if be is not None else None,
        'profit_factor': (gross_win / gross_loss) if gross_loss > 0 else None,
        'risk_usd': unit,
        'band': band_of(e_r),
    }


def band_of(expectancy: float | None) -> str:
    """Диапазон ожидания по руководству: <0 / до +0.1 / +0.2..+0.5 / >+0.5."""
    if expectancy is None:
        return 'нет данных'
    if expectancy < 0:
        return 'убыточна'
    if expectancy < EDGE_MIN:
        return 'преимущество минимально (съедят комиссии)'
    if expectancy <= EDGE_MAX:
        return 'устойчивое преимущество'
    return 'выше +0.5R — проверить выборку'


def wr_bounds(wr: float, n: int, z: float = 1.96) -> tuple[float, float]:
    """Границы нормы винрейта: интервал Вильсона для доли ``wr`` на ``n`` сделках.

    На бэктесте WR 40% интервал даёт ≈31–50% при n=100, 35–46% при n=300,
    37–43% при n=1000 — ровно «границы нормы» из руководства.
    """
    if n <= 0:
        return (0.0, 1.0)
    z2 = z * z
    denom = 1.0 + z2 / n
    centre = wr + z2 / (2.0 * n)
    spread = z * math.sqrt(wr * (1.0 - wr) / n + z2 / (4.0 * n * n))
    return (max(0.0, (centre - spread) / denom), min(1.0, (centre + spread) / denom))


def seq_loss_streak(pnls: list[float]) -> int:
    """Самая длинная фактическая серия убыточных сделок подряд."""
    best = cur = 0
    for p in pnls:
        cur = cur + 1 if p <= 0 else 0
        best = max(best, cur)
    return best


def streak_prob(n: int, p_loss: float, k: int) -> float:
    """P(хотя бы одна серия из ≥ k убытков подряд в n сделках).

    Точный DP по длине текущей серии (не приближение): состояния 0..k,
    k — поглощающее «событие произошло».
    """
    if k <= 0:
        return 1.0
    if n <= 0 or k > n:
        return 0.0
    cur = [0.0] * k
    cur[0] = 1.0
    hit = 0.0
    for _ in range(n):
        nxt = [0.0] * k
        for s, v in enumerate(cur):
            if v == 0.0:
                continue
            nxt[0] += v * (1.0 - p_loss)
            if s + 1 >= k:
                hit += v * p_loss
            else:
                nxt[s + 1] += v * p_loss
        cur = nxt
    return hit


def streak_limit(n: int, wr: float, alpha: float = STREAK_ALPHA) -> int:
    """Предельная длина серии убытков: наименьшее k с P(серия ≥ k) ≤ alpha.

    Это и есть «граница нормы»: серия такой длины и длиннее встречается реже
    alpha во всех циклах. Чем длиннее серия, тем меньше её вероятность, поэтому
    граница — первый k, где P проваливается под alpha.
    """
    if n <= 0:
        return 0
    p_loss = 1.0 - wr
    if p_loss <= 0.0:
        return n
    lo, hi = 1, n + 1
    while lo < hi:
        mid = (lo + hi) // 2
        if streak_prob(n, p_loss, mid) <= alpha:
            hi = mid
        else:
            lo = mid + 1
    return lo


def drawdown_recovery(dd: float) -> float:
    """Сколько нужно заработать после просадки ``dd`` (доля), чтобы вернуться.

    −20% → +25%, −50% → +100%: восстановление несимметрично.
    """
    if dd <= 0.0:
        return 0.0
    if dd >= 1.0:
        return math.inf
    return dd / (1.0 - dd)


def verdict(
    pnls: list[float],
    risk_usd: float | None = None,
    *,
    alpha: float = STREAK_ALPHA,
    min_trades: int = 100,
) -> dict:
    """Четыре условия проверки стратегии из руководства.

    1. журнал от 100 сделок; 2. ожидание > 0; 3. WR > винрейта безубыточности;
    4. дисперсия в норме: WR в границах интервала и серия убытков не длиннее
    предела (для WR из выборки).
    """
    stats = expectancy_r(pnls, risk_usd)
    n = stats['n']
    wr = stats['winrate'] or 0.0
    lo, hi = wr_bounds(wr, n) if n else (0.0, 1.0)
    obs_streak = seq_loss_streak(pnls)
    limit_k = streak_limit(n, wr, alpha) if n else 0
    checks = {
        'journal_100': n >= min_trades,
        'expectancy_positive': (stats['expectancy_r'] or 0.0) > 0,
        'winrate_above_breakeven': (stats['edge'] or 0.0) > 0,
        'dispersion_normal': obs_streak <= limit_k if n else False,
    }
    return {
        'stats': stats,
        'checks': checks,
        'ok': all(checks.values()),
        'wr_bounds': (lo, hi),
        'observed_streak': obs_streak,
        'streak_limit': limit_k,
        'streak_probability': (
            streak_prob(n, 1.0 - wr, obs_streak) if n and obs_streak else 0.0
        ),
    }


def net_pnls(trades: list[Trade], open_fee_share: float = DEFAULT_OPEN_FEE_SHARE) -> list[float]:
    """Результаты сделок в $ нетто по издержкам (открытие + фандинг)."""
    return [t.net_pnl(open_fee_share) for t in trades]


def _pct(value: float | None, digits: int = 1) -> str:
    return 'N/A' if value is None else f'{value * 100:.{digits}f}%'


def _ratio(value: float | None, digits: int = 2) -> str:
    if value is None:
        return 'N/A'
    if math.isinf(value):
        return '∞'
    return f'{value:.{digits}f}'


def _num(value: float | None, digits: int = 2) -> str:
    if value is None:
        return 'N/A'
    if math.isinf(value):
        return '∞'
    return f'{value:+.{digits}f}'


def main(argv: list[str] | None = None) -> int:
    """CLI: читает state.db, печатает разбор по формулам руководства.

    Exit: 0 — все четыре условия выполнены, 2 — нет, 1 — нет закрытых сделок.
    """
    p = argparse.ArgumentParser(description='Математика трейдинга: проверка системы в R')
    p.add_argument('--db', default=DEFAULT_DB, help='Путь к state.db')
    p.add_argument('--strategy', default=None, help="Фильтр по strategy")
    p.add_argument('--exclude-manual', action='store_true',
                   help='Исключить ручные сделки (manual=1)')
    p.add_argument('--risk-usd', type=float, default=None,
                   help='Явная сумма риска на сделку ($); по умолчанию медиана убытка')
    p.add_argument('--alpha', type=float, default=STREAK_ALPHA)
    p.add_argument('--json', action='store_true', help='Вывод в JSON')
    args = p.parse_args(argv)

    trades = load_trades(args.db, strategy=args.strategy,
                         exclude_manual=args.exclude_manual)
    if not trades:
        print('Нет закрытых сделок под заданным фильтром', file=sys.stderr)
        return 1

    pnls = net_pnls(trades)
    res = verdict(pnls, args.risk_usd, alpha=args.alpha)

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
        return 0 if res['ok'] else 2

    st = res['stats']
    lo, hi = res['wr_bounds']
    print(f"=== математика трейдинга: {st['n']} закрытых сделок "
          f"(стратегия {args.strategy or 'любая'})")
    print(f"   1R = ${st['risk_usd']:.2f} "
          f"({'задано' if args.risk_usd else 'медиана убытка'})")
    print(f"   винрейт           = {_pct(st['winrate'])} "
          f"(норма {_pct(lo)} … {_pct(hi)})")
    print(f"   средняя прибыль   = {_num(st['avg_win_r'])}R   "
          f"средний убыток = {_num(st['avg_loss_r'])}R   RR = {_ratio(st['rr'])}")
    print(f"   ожидание          = {_num(st['expectancy_r'])}R "
          f"(${_num(st['expectancy_usd'])})  → {st['band']}")
    print(f"   винрейт безубыт.  = {_pct(st['be_winrate'])}   "
          f"запас WR−BE = {_num(st['edge'] and st['edge'] * 100)} п.п.")
    print(f"   профит-фактор     = {_ratio(st['profit_factor'])}")
    print(f"   серия убытков     = {res['observed_streak']} подряд "
          f"(предел {res['streak_limit']}, P={res['streak_probability']:.1%})")
    print('   условия: ' + ', '.join(
        f"{k}={'да' if v else 'нет'}" for k, v in res['checks'].items()))
    print(f"   ВЕРДИКТ: {'система жизнеспособна' if res['ok'] else 'не проходит'}")
    return 0 if res['ok'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
