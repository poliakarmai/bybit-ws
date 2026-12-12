"""Статистическая валидация стратегий: отличать edge от шума.

Реализует четыре пункта ТЗ (2026-12-04):

  П.5 **Де-корреляция выборки** (``decorrelate``) — сделки по одному инструменту
      с пересекающимся удержанием или открытые с интервалом меньше окна
      де-корреляции схлопываются в один независимый сетап. Сырое `n` сделок
      систематически завышает значимость: 899 строк в БД — это не 899
      независимых наблюдений, а меньше.

  П.3 **Поправка на множественность** (``adjusted_alpha``, ``holm``,
      ``benjamini_hochberg``) — при переборе гипотез порог значимости обязан
      делиться на их число. Одна комбинация параметров = одна гипотеза.

  П.1 **Порог валидации** (``required_trades``) — сколько сделок нужно, чтобы
      заявленный per-trade Sharpe был отличим от нуля при заданных α и мощности.
      Издержки (комиссия открытия, funding) вычитаются ДО расчёта μ/σ.

  П.2 **Advantage-метрика** (``advantage_parametric``/``advantage_bootstrap``) —
      ``|PS − PF|``, только для бэктеста и синтетики: в live ground truth нет,
      поэтому PS невычислим (функция требует явно заданный planted_mu).

П.4 (топ-N по score) сознательно НЕ реализован: конфликтует с правилом
BB-scoring ≥ 5.5/10 и требует пересчёта хард-лимитов маржи (вердикт ревью).

Издержки: ``trade_history.pnl`` — это Bybit ``closedPnl``, то есть нетто по
сделке **без комиссии открытия и без фандинга** (см. AGENTS.md, «Три денежных
потока»). Поэтому корректная поправка — ``pnl − комиссия_открытия + фандинг``;
вычитать весь ``fees`` нельзя (закрывающая комиссия уже внутри ``pnl``,
двойной счёт), а не вычитать ничего нельзя тоже — малый edge без издержек
это ложный edge.

Модуль намеренно stdlib-only и НЕ импортирует пакет ``bybit_ws``: пакетный
``__init__.py`` при импорте читает конфиг и ходит в сеть (замер: ~9 с),
статистике это не нужно.

Запуск::

    python3 -m bybit_ws.stats_validation
    python3 -m bybit_ws.stats_validation --exclude-manual --n-hypotheses 48
    python3 -m bybit_ws.stats_validation --window 8 --json
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import sqlite3
import sys
from collections import defaultdict
from dataclasses import dataclass, field

# ── Константы ────────────────────────────────────────────────────────────────

#: Окно де-корреляции по умолчанию (часы) — фолбэк, когда истории мало.
#: Штатно окно выводится из данных (``derive_window_hours``): p75 времени
#: удержания, зажатое в [1, 24] ч. На снимке 899 сделок это дало ≈5.0 ч и
#: effective n = 457 при сыром n = 899. Константа 4 ч — тот же порядок
#: величины, если строк меньше 20 и p75 не посчитать.
DEFAULT_DECORR_WINDOW_H = 4.0

#: Доля ``fees``, приходящаяся на ОТКРЫТИЕ (закрывающая уже внутри ``pnl``).
#: Нейтральная оценка «пополам»: точное разбиение из БД не восстановить.
DEFAULT_OPEN_FEE_SHARE = 0.5

DEFAULT_DB = os.path.expanduser('~/.local/share/bybit-ws/state.db')


# ── Нормальное распределение (stdlib, без numpy/scipy) ───────────────────────

def norm_cdf(x: float) -> float:
    """Φ(x) — CDF стандартного нормального распределения (erf, |ε| < 1.5e-7)."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def norm_ppf(p: float) -> float:
    """Φ⁻¹(p) — квантиль стандартного нормального (Acklam, |ε| < 1.2e-9)."""
    if not 0.0 < p < 1.0:
        return float('-inf') if p <= 0.0 else float('inf')
    a = (-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
         1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00)
    b = (-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
         6.680131188771972e+01, -1.328068155288572e+01)
    c = (-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
         -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00)
    d = (7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00,
         3.754408661907416e+00)
    p_low, p_high = 0.02425, 1.0 - 0.02425
    if p < p_low:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
               ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    if p > p_high:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
                ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    q = p - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / \
           (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)


def _quantile(sorted_vals: list[float], p: float) -> float:
    """Квантиль по уже отсортированному списку (линейная интерполяция)."""
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = p * (len(sorted_vals) - 1)
    lo, hi = math.floor(pos), math.ceil(pos)
    if lo == hi:
        return sorted_vals[int(pos)]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


# ── Сделки ───────────────────────────────────────────────────────────────────

@dataclass
class Trade:
    """Закрытая сделка с издержками, приведёнными к PnL."""

    symbol: str
    entry_at: float          # unix seconds
    closed_at: float         # unix seconds
    pnl: float               # Bybit closedPnl: net закрытия, БЕЗ комиссии открытия и фандинга
    fees: float = 0.0        # openFee + closeFee
    funding: float = 0.0     # signed cash_flow (минус = заплатили)
    strategy: str = ''
    manual: int = 0
    id: int | None = None

    def net_pnl(self, open_fee_share: float = DEFAULT_OPEN_FEE_SHARE) -> float:
        """PnL за вычетом всех издержек, ещё не сидящих в ``pnl``.

        ``fees`` содержит обе ноги, а ``pnl`` — только закрывающую, поэтому
        вычитается доля открытия; фандинг прибавляется со своим знаком.
        """
        return self.pnl - self.fees * open_fee_share + self.funding

    @property
    def hold_hours(self) -> float:
        """Вычисляемое свойство: время удержания сделки в часах, не хранимое поле.

        Считается из ``closed_at - entry_at`` (unix seconds), результат зажат
        снизу нулём через ``max(0.0, ...)``: если ``closed_at < entry_at``
        (рассинхрон часов или битые данные), отрицательная длительность молча
        превращается в 0.0, а не в исключение.
        """
        return max(0.0, (self.closed_at - self.entry_at) / 3600.0)


@dataclass
class Setup:
    """Один независимый сетап — кластер коррелированных сделок."""

    symbol: str
    trades: list[Trade] = field(default_factory=list)
    start_at: float = 0.0
    end_at: float = 0.0
    net_pnl: float = 0.0

    @property
    def size(self) -> int:
        """Вычисляемое свойство: число сделок в сетапе (``len(self.trades)``).

        Отдельным полем не хранится — пересчитывается при каждом обращении,
        поэтому отражает любые изменения списка ``trades`` уже после создания
        ``Setup``.
        """
        return len(self.trades)


def load_trades(
    db_path: str = DEFAULT_DB,
    strategy: str | None = None,
    exclude_manual: bool = False,
) -> list[Trade]:
    """Прочитать закрытые сделки из ``trade_history`` + фандинг из ``funding_log``.

    Фандинг атрибутируется по (symbol, ts ∈ [entry_at, closed_at]) — иначе
    денежный поток не привязать к сделке: в БД он лежит отдельной таблицей.
    """
    db = os.path.expanduser(db_path)
    if not os.path.exists(db):
        raise FileNotFoundError(f'БД не найдена: {db}')

    conn = sqlite3.connect(f'file:{db}?mode=ro', uri=True)
    try:
        sql = ('SELECT id, symbol, entry_at, closed_at, pnl, fees, strategy, manual '
               'FROM trade_history WHERE closed_at IS NOT NULL AND pnl IS NOT NULL')
        params: list[object] = []
        if strategy:
            sql += ' AND strategy = ?'
            params.append(strategy)
        if exclude_manual:
            sql += ' AND COALESCE(manual, 0) = 0'
        rows = conn.execute(sql, params).fetchall()

        funding: dict[str, list[tuple[float, float]]] = defaultdict(list)
        try:
            for sym, ts, flow in conn.execute(
                    'SELECT symbol, ts, cash_flow FROM funding_log'):
                funding[sym].append((float(ts), float(flow or 0)))
        except sqlite3.Error:
            pass  # таблицы нет (старая БД) — фандинг просто не учитываем
    finally:
        conn.close()

    trades: list[Trade] = []
    for tid, sym, entry, closed, pnl, fees, strat, manual in rows:
        f = 0.0
        if entry is not None and closed is not None and sym in funding:
            f = sum(flow for ts, flow in funding[sym] if entry <= ts <= closed)
        trades.append(Trade(
            symbol=sym or '',
            entry_at=float(entry or 0),
            closed_at=float(closed or 0),
            pnl=float(pnl or 0),
            fees=float(fees or 0),
            funding=f,
            strategy=strat or '',
            manual=int(manual or 0),
            id=tid,
        ))
    trades.sort(key=lambda t: t.entry_at)
    return trades


# ── П.5. Де-корреляция выборки ───────────────────────────────────────────────

def derive_window_hours(trades: list[Trade], lo: float = 1.0,
                        hi: float = 24.0) -> tuple[float, str]:
    """Окно де-корреляции, выведенное из данных (а не выдуманное).

    Берётся p75 времени удержания: повторный вход внутри типичного удержания
    прошлой сделки — это та же идея, а не новое наблюдение. Значение
    зажимается в [lo, hi], чтобы выбросы не растянули окно на недели.
    """
    holds = sorted(t.hold_hours for t in trades if t.hold_hours > 0)
    if len(holds) < 20:
        return DEFAULT_DECORR_WINDOW_H, (
            f'мало данных (n={len(holds)}), взято константное окно '
            f'{DEFAULT_DECORR_WINDOW_H:g} ч')
    p75 = _quantile(holds, 0.75)
    win = min(max(p75, lo), hi)
    return win, (f'p75 времени удержания = {p75:.2f} ч '
                 f'(n={len(holds)}) → окно {win:.2f} ч')


def decorrelate(trades: list[Trade], window_hours: float = DEFAULT_DECORR_WINDOW_H,
                open_fee_share: float = DEFAULT_OPEN_FEE_SHARE) -> list[Setup]:
    """Схлопнуть коррелированные сделки в независимые сетапы.

    Правило ТЗ: сделки по одному инструменту с пересекающимися периодами
    удержания **или** открытые с интервалом меньше окна де-корреляции —
    одно наблюдение. Реализуется жадно по возрастанию времени входа:
    сделка присоединяется к текущему сетапу, пока её вход раньше
    ``max(конец_сетапа, последний_вход + окно)``.

    Возвращает сетапы, отсортированные по времени начала.
    """
    by_symbol: dict[str, list[Trade]] = defaultdict(list)
    for t in trades:
        by_symbol[t.symbol].append(t)

    window_s = max(0.0, window_hours) * 3600.0
    setups: list[Setup] = []

    for symbol, group in by_symbol.items():
        group.sort(key=lambda t: (t.entry_at, t.closed_at))
        current: list[Trade] = []
        end_at = 0.0
        last_entry = 0.0

        def flush(group_trades: list[Trade], sym: str) -> None:
            """Свернуть накопленные сделки символа в ``Setup`` и добавить его в ``setups``.

            Побочный эффект: мутирует внешний список ``setups``, возвращает
            ``None`` (ранний ``return`` — только для пустой группы). Границы
            сетапа — min(``entry_at``) / max(``closed_at``), ``net_pnl`` —
            сумма ``net_pnl(open_fee_share)`` по сделкам.
            """
            if not group_trades:
                return
            setups.append(Setup(
                symbol=sym,
                trades=list(group_trades),
                start_at=min(t.entry_at for t in group_trades),
                end_at=max(t.closed_at for t in group_trades),
                net_pnl=sum(t.net_pnl(open_fee_share) for t in group_trades),
            ))

        for t in group:
            horizon = max(end_at, last_entry + window_s)
            if current and t.entry_at < horizon:
                current.append(t)
                end_at = max(end_at, t.closed_at)
                last_entry = max(last_entry, t.entry_at)
            else:
                flush(current, symbol)
                current = [t]
                end_at = t.closed_at
                last_entry = t.entry_at
        flush(current, symbol)

    setups.sort(key=lambda s: (s.start_at, s.symbol))
    return setups


def moments(values: list[float]) -> dict:
    """μ, σ и per-trade Sharpe (μ/σ, без аннуализации)."""
    n = len(values)
    if n == 0:
        return {'n': 0, 'mean': 0.0, 'stdev': 0.0, 'sharpe': 0.0}
    mu = sum(values) / n
    if n < 2:
        return {'n': 1, 'mean': mu, 'stdev': 0.0, 'sharpe': 0.0}
    var = sum((v - mu) ** 2 for v in values) / (n - 1)
    sd = math.sqrt(var)
    return {'n': n, 'mean': mu, 'stdev': sd,
            'sharpe': (mu / sd) if sd > 0 else 0.0}


def decorrelation_report(
    trades: list[Trade],
    window_hours: float = DEFAULT_DECORR_WINDOW_H,
    open_fee_share: float = DEFAULT_OPEN_FEE_SHARE,
) -> dict:
    """Итог де-корреляции: сырое n, effective n и пересчитанный μ/σ.

    Оба Sharpe считаются на издержках: разница между ними — ровно тот
    «воздух», который даёт мнимая независимость наблюдений.
    """
    setups = decorrelate(trades, window_hours, open_fee_share)
    naive = moments([t.net_pnl(open_fee_share) for t in trades])
    effective = moments([s.net_pnl for s in setups])
    sizes = [s.size for s in setups]
    raw_n = len(trades)
    return {
        'raw_n': raw_n,
        'effective_n': len(setups),
        'collapse_ratio': (len(setups) / raw_n) if raw_n else 0.0,
        'largest_setup': max(sizes) if sizes else 0,
        'singleton_setups': sum(1 for s in sizes if s == 1),
        'window_hours': window_hours,
        'open_fee_share': open_fee_share,
        'naive': naive,
        'effective': effective,
        'setups': setups,
    }


# ── П.3. Поправка на множественное тестирование ──────────────────────────────

def hypothesis_count(**dimensions: int) -> int:
    """Сколько гипотез перебрано: произведение размеров сетки.

    Одна комбинация параметров стратегии = одна гипотеза (ТЗ).
    """
    count = 1
    for name, size in dimensions.items():
        if size < 1:
            raise ValueError(f'{name} должно быть ≥ 1, получено {size}')
        count *= size
    return count


def adjusted_alpha(k: int, alpha: float = 0.05, method: str = 'bonferroni') -> float:
    """Скорректированный порог значимости как функция числа гипотез k.

    ``bonferroni`` — α/k: контроль FWER, максимально консервативно, но k
    известно до прогона (размер сетки), а цена ложного edge — реальные деньги,
    поэтому это дефолт. ``sidak`` — 1−(1−α)^(1/k), тот же FWER, чуть мощнее
    и корректнее при независимых тестах.

    Для поправок, которым нужны p-значения (Holm, BH-FDR), — ``holm`` и
    ``benjamini_hochberg`` ниже.
    """
    if k < 1:
        raise ValueError(f'k должно быть ≥ 1, получено {k}')
    if not 0.0 < alpha < 1.0:
        raise ValueError(f'alpha должно быть в (0, 1), получено {alpha}')
    if method == 'bonferroni':
        return alpha / k
    if method == 'sidak':
        return 1.0 - (1.0 - alpha) ** (1.0 / k)
    raise ValueError(f'неизвестный метод {method!r} (bonferroni | sidak)')


def bonferroni(pvalues: list[float], alpha: float = 0.05) -> dict:
    """Поправка Бонферрони на списке p-значений."""
    k = len(pvalues)
    thr = adjusted_alpha(max(k, 1), alpha, 'bonferroni')
    return {
        'method': 'bonferroni',
        'k': k,
        'threshold': thr,
        'significant': [p <= thr for p in pvalues],
        'any_significant': any(p <= thr for p in pvalues),
    }


def holm(pvalues: list[float], alpha: float = 0.05) -> dict:
    """Поправка Холма (step-down): FWER как у Бонферрони, но мощнее."""
    k = len(pvalues)
    order = sorted(range(k), key=lambda i: pvalues[i])
    flags = [False] * k
    thresholds = [0.0] * k
    for rank, idx in enumerate(order, start=1):
        thresholds[idx] = alpha / (k - rank + 1)
    for rank, idx in enumerate(order, start=1):
        if pvalues[idx] <= alpha / (k - rank + 1):
            flags[idx] = True
        else:
            break  # step-down: первое непрошедшее закрывает хвост
    return {
        'method': 'holm',
        'k': k,
        'thresholds': thresholds,
        'significant': flags,
        'any_significant': any(flags),
    }


def benjamini_hochberg(pvalues: list[float], alpha: float = 0.05) -> dict:
    """Контроль FDR (Benjamini–Hochberg, step-up).

    Допускает долю ложных открытий среди отвергнутых гипотез. Осмысленно на
    этапе исследовательского перебора, где несколько ложных срабатываний
    приемлемы ради сохранения мощности; для промоушена в live — Бонферрони.
    """
    k = len(pvalues)
    order = sorted(range(k), key=lambda i: pvalues[i])
    flags = [False] * k
    cutoff_rank = -1
    for rank, idx in enumerate(order, start=1):
        if pvalues[idx] <= alpha * rank / k:
            cutoff_rank = rank
    if cutoff_rank > 0:
        for rank, idx in enumerate(order, start=1):
            if rank <= cutoff_rank:
                flags[idx] = True
    return {
        'method': 'benjamini-hochberg',
        'k': k,
        'thresholds': [alpha * (rank + 1) / k for rank in range(k)],
        'significant': flags,
        'any_significant': any(flags),
    }


# ── П.1. Порог валидации ─────────────────────────────────────────────────────

def required_trades(sharpe: float, alpha: float = 0.05, power: float = 0.8) -> float:
    """Минимальное число независимых наблюдений: q = (z_α + z_β)² / (μ/σ)².

    ``sharpe`` — per-trade μ/σ (НЕ аннуализированный). ``power`` = 1−β.
    Для Sharpe ≤ 0 требуемое n бесконечно: отрицательный/нулевой edge
    не становится значимым ни при каком объёме данных.
    """
    if not 0.0 < alpha < 1.0:
        raise ValueError(f'alpha должно быть в (0, 1), получено {alpha}')
    if not 0.0 < power < 1.0:
        raise ValueError(f'power должно быть в (0, 1), получено {power}')
    if sharpe <= 0.0:
        return math.inf
    z_alpha = norm_ppf(1.0 - alpha)
    z_beta = norm_ppf(power)
    return (z_alpha + z_beta) ** 2 / (sharpe ** 2)


def validation_threshold(
    sharpe: float,
    available_n: int,
    k: int = 1,
    alpha: float = 0.05,
    power: float = 0.8,
    method: str = 'bonferroni',
) -> dict:
    """Полный расчёт порога: сырой α, скорректированный α и вердикт.

    Вердикт — сравнение доступных независимых наблюдений с требуемым.
    """
    adj = adjusted_alpha(k, alpha, method) if k > 1 else alpha
    q_raw = required_trades(sharpe, alpha, power)
    q_adj = required_trades(sharpe, adj, power)
    ok = math.isfinite(q_adj) and available_n >= q_adj
    return {
        'sharpe': sharpe,
        'available_n': available_n,
        'k': k,
        'alpha': alpha,
        'adjusted_alpha': adj,
        'power': power,
        'method': method,
        'required_n_raw': q_raw,
        'required_n_adjusted': q_adj,
        'validated': ok,
        'shortfall': max(0.0, q_adj - available_n) if math.isfinite(q_adj) else math.inf,
    }


# ── П.2. Advantage-метрика (только бэктест/синтетика) ────────────────────────

def advantage_parametric(sharpe: float, n: int, alpha: float = 0.05) -> dict:
    """``|PS − PF|`` в параметрическом приближении.

    PS (мощность) = Φ(d√n − z_α), PF (ложное срабатывание) = α.
    Здесь ``n`` — число НЕЗАВИСИМЫХ наблюдений, то есть effective n после
    де-корреляции: подстановка сырого n завышает PS.
    """
    if n < 1:
        raise ValueError(f'n должно быть ≥ 1, получено {n}')
    z_alpha = norm_ppf(1.0 - alpha)
    if sharpe > 0:
        ps = norm_cdf(sharpe * math.sqrt(n) - z_alpha)
    else:
        ps = norm_cdf(-z_alpha)
    return {'PS': ps, 'PF': alpha, 'advantage': abs(ps - alpha),
            'sharpe': sharpe, 'n': n, 'alpha': alpha}


def advantage_bootstrap(
    base_returns: list[float],
    n: int,
    planted_mu: float,
    alpha: float = 0.05,
    n_sims: int = 2000,
    seed: int = 42,
) -> dict:
    """``|PS − PF|`` бутстрапом на синтетике с ИЗВЕСТНЫМ истинным edge.

    ``planted_mu`` — тот edge, который мы сами заложили в данные; без ground
    truth метрика не определена, поэтому в live её не считают. Отсутствие
    ``planted_mu`` — ошибка, а не тихий дефолт: иначе на живых сделках
    получился бы красивый и бессмысленный PS.

    PF меряется на центрированной выборке (истинный edge = 0), PS — на
    сдвинутой на ``planted_mu``.
    """
    if planted_mu is None:
        raise ValueError('advantage_bootstrap требует planted_mu: '
                         'на live ground truth нет, PS невычислим')
    if len(base_returns) < 2:
        raise ValueError('нужно ≥ 2 наблюдений в base_returns')
    if n < 1:
        raise ValueError(f'n должно быть ≥ 1, получено {n}')

    mu = sum(base_returns) / len(base_returns)
    centered = [r - mu for r in base_returns]
    shifted = [r + planted_mu for r in centered]
    z_crit = norm_ppf(1.0 - alpha)
    rng = random.Random(seed)

    def detection_rate(pool: list[float]) -> float:
        """Доля из ``n_sims`` симуляций, где t-статистика превысила ``z_crit``.

        Тянет с замещением выборки размера ``n`` из ``pool`` общим
        ``random.Random(seed)``, поэтому порядок вызовов влияет на результат —
        ``ps`` и ``pf`` считаются подряд на одном генераторе. При ``sd == 0``
        статистика вырождается (``inf`` при ``m > 0``, иначе ``0.0``), чтобы
        деление на ноль не роняло прогон.
        """
        hits = 0
        for _ in range(n_sims):
            sample = [pool[rng.randrange(len(pool))] for _ in range(n)]
            m = sum(sample) / n
            var = sum((v - m) ** 2 for v in sample) / (n - 1) if n > 1 else 0.0
            sd = math.sqrt(var)
            stat = (m / sd) * math.sqrt(n) if sd > 0 else (math.inf if m > 0 else 0.0)
            if stat > z_crit:
                hits += 1
        return hits / n_sims

    ps = detection_rate(shifted)
    pf = detection_rate(centered)
    return {'PS': ps, 'PF': pf, 'advantage': abs(ps - pf),
            'planted_mu': planted_mu, 'n': n, 'alpha': alpha,
            'n_sims': n_sims}


# ── Оркестрация ──────────────────────────────────────────────────────────────

def validate(
    trades: list[Trade],
    k: int = 1,
    alpha: float = 0.05,
    power: float = 0.8,
    method: str = 'bonferroni',
    window_hours: float | None = None,
    open_fee_share: float = DEFAULT_OPEN_FEE_SHARE,
) -> dict:
    """Сквозной прогон: де-корреляция → поправка → порог → вердикт."""
    if window_hours is None:
        window_hours, window_reason = derive_window_hours(trades)
    else:
        window_reason = 'задано явно'

    report = decorrelation_report(trades, window_hours, open_fee_share)
    eff = report['effective']
    threshold = validation_threshold(
        eff['sharpe'], report['effective_n'], k=k, alpha=alpha,
        power=power, method=method)

    out = {
        'window_hours': window_hours,
        'window_reason': window_reason,
        'raw_n': report['raw_n'],
        'effective_n': report['effective_n'],
        'collapse_ratio': report['collapse_ratio'],
        'largest_setup': report['largest_setup'],
        'singleton_setups': report['singleton_setups'],
        'naive': report['naive'],
        'effective': eff,
        'threshold': threshold,
        'setups': report['setups'],
    }
    return out


def _fmt(value: float, digits: int = 2) -> str:
    if value is None:
        return 'N/A'
    if math.isinf(value):
        return '∞'
    return f'{value:.{digits}f}'


def main(argv: list[str] | None = None) -> int:
    """CLI-точка входа: читает БД, прогоняет валидацию и печатает отчёт.

    Возвращает код выхода для shell: 1 — под фильтром нет закрытых сделок,
    0 — edge подтверждён, 2 — не подтверждён (шум). Печатает читаемый отчёт
    либо JSON при ``--json``; код выхода и печатный вердикт опираются на одно
    и то же поле ``res['threshold']['validated']``.
    """
    p = argparse.ArgumentParser(
        description='Статистическая валидация стратегий: edge против шума')
    p.add_argument('--db', default=DEFAULT_DB, help='Путь к state.db')
    p.add_argument('--strategy', default=None, help="Фильтр по strategy (например 'auto')")
    p.add_argument('--exclude-manual', action='store_true',
                   help='Исключить ручные сделки (manual=1)')
    p.add_argument('--window', type=float, default=None,
                   help='Окно де-корреляции, часы (по умолчанию выводится из данных)')
    p.add_argument('--n-hypotheses', type=int, default=1,
                   help='Число перебранных гипотез k (одна комбинация параметров = одна)')
    p.add_argument('--alpha', type=float, default=0.05)
    p.add_argument('--power', type=float, default=0.8)
    p.add_argument('--method', default='bonferroni', choices=['bonferroni', 'sidak'])
    p.add_argument('--open-fee-share', type=float, default=DEFAULT_OPEN_FEE_SHARE,
                   help='Доля fees, приходящаяся на открытие (закрывающая уже в pnl)')
    p.add_argument('--json', action='store_true', help='Вывод в JSON')
    args = p.parse_args(argv)

    trades = load_trades(args.db, strategy=args.strategy,
                         exclude_manual=args.exclude_manual)
    if not trades:
        print('Нет закрытых сделок под заданным фильтром', file=sys.stderr)
        return 1

    res = validate(trades, k=args.n_hypotheses, alpha=args.alpha,
                   power=args.power, method=args.method,
                   window_hours=args.window,
                   open_fee_share=args.open_fee_share)

    if args.json:
        payload = {key: val for key, val in res.items() if key != 'setups'}
        payload['summary_json'] = True
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return 0 if res['threshold']['validated'] else 2

    th = res['threshold']
    print(f"=== статистическая валидация: {len(trades)} закрытых сделок")
    print(f"фильтр: strategy={args.strategy or 'любая'}, "
          f"manual={'исключены' if args.exclude_manual else 'включены'}")
    print(f"издержки: комиссия открытия = {args.open_fee_share:.0%} от fees, "
          f"фандинг учтён")

    print('\n── П.5 де-корреляция выборки')
    print(f"   окно: {res['window_hours']:.2f} ч ({res['window_reason']})")
    print(f"   сырое n      = {res['raw_n']}")
    print(f"   effective n  = {res['effective_n']}  "
          f"(сжатие {res['collapse_ratio']:.2f}, "
          f"крупнейший сетап {res['largest_setup']}, "
          f"одиночных {res['singleton_setups']})")
    na, ef = res['naive'], res['effective']
    print(f"   μ/σ сырое        = {na['sharpe']:+.4f}  "
          f"(μ={na['mean']:+.4f}, σ={na['stdev']:.4f}, n={na['n']})")
    print(f"   μ/σ де-коррел.   = {ef['sharpe']:+.4f}  "
          f"(μ={ef['mean']:+.4f}, σ={ef['stdev']:.4f}, n={ef['n']})")
    if na['sharpe'] and na['sharpe'] > 0 and ef['sharpe'] > 0:
        print(f"   завышение Sharpe сырым n: ×{na['sharpe'] / ef['sharpe']:.2f}")

    print('\n── П.3 поправка на множественность')
    print(f"   гипотез k = {th['k']} → α {th['alpha']} → "
          f"{th['adjusted_alpha']:.6f} ({th['method']})")

    print('\n── П.1 порог валидации')
    print(f"   μ/σ (де-коррел.) = {th['sharpe']:+.4f}, "
          f"α={th['alpha']}, power={th['power']}")
    print(f"   требуется n (сырой α)      = {_fmt(th['required_n_raw'], 1)}")
    print(f"   требуется n (с поправкой)  = {_fmt(th['required_n_adjusted'], 1)}")
    print(f"   доступно независимых       = {th['available_n']}")
    verdict = 'EDGE подтверждён' if th['validated'] else 'НЕ подтверждён (шум)'
    print(f"   ВЕРДИКТ: {verdict}")
    if not th['validated'] and math.isfinite(th['shortfall']):
        print(f"   не хватает {th['shortfall']:.0f} независимых наблюдений")

    return 0 if th['validated'] else 2


if __name__ == '__main__':
    raise SystemExit(main())