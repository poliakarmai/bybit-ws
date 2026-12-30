"""On-chain метрики BTC для наблюдения за рыночными режимами.

Источник: https://api.bitcoin-data.com/v1 (бесплатный тир: 10 запросов/час, 15/день).
Кэш: 24 часа в ~/.local/share/bybit-ws/onchain.json.

Метрики:
- cvdd: Cumulative Value Days Destroyed (сырое значение, не нормализованное)
- mayer-multiple: цена / 200-дневная MA
- investor-price: средняя цена покупки всех монет
- nupl: Net Unrealized Profit/Loss
- puell-multiple: дневной доход майнеров / 365-дневная MA

Режимы (приоритет по убыванию):
1. invalidated: price < 42000
2. breakout_watch: price >= 126000
3. entry_zone: investor_price * 0.90 <= price <= investor_price * 1.05
4. neutral: все остальные случаи

SIP (Supply in Profit) не подключён — нет источника на бесплатном тире.
Масштаб CVDD не подтверждён — используем сырое значение без нормализации.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

import httpx

from .alerts import log_event
from .api import bybit
from .constants import DATA_DIR
from .file_utils import safe_json_write

ONCHAIN_CACHE = os.path.join(DATA_DIR, "onchain.json")
CACHE_TTL = 86400  # 24 часа
RETRY_TTL = 3600  # неудачный прогон (429/сеть): пробуем снова через час


def fetch_onchain_metrics(timeout: float = 10.0) -> dict[str, Any]:
    """Получить 5 ончейн-метрик с bitcoin-data.com.

    Returns:
        {"metrics": {...}, "errors": {...}, "from_cache": False}
    """
    metrics = {}
    errors = {}
    
    endpoints = {
        "cvdd": "cvdd",
        "mayer-multiple": "mayerMultiple",
        "investor-price": "investorPrice",
        "nupl": "nupl",
        "puell-multiple": "puellMultiple",
    }
    
    for slug, field in endpoints.items():
        try:
            url = f"https://api.bitcoin-data.com/v1/{slug}/last"
            response = httpx.get(url, timeout=timeout)
            response.raise_for_status()
            data = response.json()
            
            # Проверка на ошибку API
            if "error" in data:
                errors[slug] = f"API error: {data['error']}"
                continue
            
            # Извлечение значения (поле может быть вложенным)
            if field in data:
                value = data[field]
            elif "value" in data:
                value = data["value"]
            else:
                errors[slug] = f"Field '{field}' not found in response"
                continue
            
            # Преобразование значения
            if value is None or value == "":
                errors[slug] = "Empty value"
                continue
            
            metrics[slug] = {
                "value": float(value),
                "d": data.get("d", ""),
                "unixTs": data.get("unixTs", 0),
                "delayed": data.get("delayed", False),
            }
        
        except httpx.TimeoutException:
            errors[slug] = "Timeout"
        except httpx.HTTPStatusError as e:
            errors[slug] = f"HTTP {e.response.status_code}"
        except Exception as e:
            errors[slug] = f"{type(e).__name__}: {e}"
            log_event(f"⚠️ onchain fetch {slug}: {type(e).__name__}: {e}")
    
    return {"metrics": metrics, "errors": errors, "from_cache": False}


def compute_bbw(closes: list[float], period: int = 20, mult: float = 2.0) -> float | None:
    """Bollinger Band Width: (upper - lower) / middle * 100.

    Args:
        closes: список цен закрытия (последняя — текущая)
        period: период для SMA и std
        mult: множитель для std

    Returns:
        BBW в процентах или None если недостаточно данных
    """
    if len(closes) < period:
        return None
    
    window = closes[-period:]
    middle = sum(window) / period
    std = (sum((x - middle) ** 2 for x in window) / period) ** 0.5
    
    upper = middle + mult * std
    lower = middle - mult * std
    
    return (upper - lower) / middle * 100


def pct_below_200dma_30d(closes: list[float]) -> float | None:
    """Доля из последних 30 закрытий ниже своей 200-дневной SMA.

    Args:
        closes: список цен закрытия (последняя — текущая)

    Returns:
        Доля [0.0, 1.0] или None если недостаточно данных
    """
    if len(closes) < 230:
        return None
    
    below_count = 0
    for i in range(30):
        idx = len(closes) - 1 - i
        if idx < 199:
            break
        
        dma200 = sum(closes[idx - 199:idx + 1]) / 200
        if closes[idx] < dma200:
            below_count += 1
    
    return below_count / 30


def build_observation(
    price: float,
    metrics: dict[str, dict],
    closes_m: list[float],
    closes_d: list[float],
) -> dict[str, Any]:
    """Собрать observation dict из метрик и цен.

    Args:
        price: текущая цена BTC
        metrics: метрики от fetch_onchain_metrics
        closes_m: месячные закрытия (для BBW)
        closes_d: дневные закрытия (для pct_below_200dma_30d)

    Returns:
        Полный observation dict
    """
    # Извлечение значений метрик
    mayer = metrics.get("mayer-multiple", {}).get("value")
    investor_price = metrics.get("investor-price", {}).get("value")
    cvdd_raw = metrics.get("cvdd", {}).get("value")
    nupl = metrics.get("nupl", {}).get("value")
    puell = metrics.get("puell-multiple", {}).get("value")
    
    # Вычисление производных метрик
    bbw = compute_bbw(closes_m, period=20, mult=2.0)
    pct_below = pct_below_200dma_30d(closes_d)
    
    # Сборка дат и stale метрик
    dates = {}
    stale = []
    for slug, data in metrics.items():
        if data.get("d"):
            dates[slug] = data["d"]
        if data.get("delayed"):
            stale.append(slug)
    
    # Вычисление флагов режима
    entry_zone = False
    if investor_price is not None:
        entry_zone = (investor_price * 0.90 <= price <= investor_price * 1.05)
    
    invalidated = price < 42000
    breakout_watch = price >= 126000
    
    # Определение режима (приоритет по убыванию)
    if invalidated:
        mode = "invalidated"
    elif breakout_watch:
        mode = "breakout_watch"
    elif entry_zone:
        mode = "entry_zone"
    else:
        mode = "neutral"
    
    return {
        "price": price,
        "mayer": mayer,
        "investor_price": investor_price,
        "cvdd_raw": cvdd_raw,
        "nupl": nupl,
        "puell": puell,
        "bbw": bbw,
        "pct_below_200dma_30d": pct_below,
        "dates": dates,
        "stale": stale,
        "errors": {},
        "entry_zone": entry_zone,
        "invalidated": invalidated,
        "breakout_watch": breakout_watch,
        "mode": mode,
    }


def check(now: float | None = None, *, fetch=None) -> str:
    """Суточная точка входа: проверить ончейн-метрики и вернуть алерт если режим изменился.

    Args:
        now: текущее время (для тестов)
        fetch: функция для получения метрик (для тестов)

    Returns:
        Текст алерта или пустая строка если режим не изменился
    """
    if now is None:
        now = time.time()
    
    if fetch is None:
        fetch = fetch_onchain_metrics
    
    # Проверка кэша
    if os.path.exists(ONCHAIN_CACHE):
        mtime = os.path.getmtime(ONCHAIN_CACHE)
        try:
            with open(ONCHAIN_CACHE) as f:
                cached = json.load(f)
        except (OSError, ValueError) as e:
            log_event(f"⚠️ onchain cache read: {type(e).__name__}: {e}")
            cached = {}
        # Неудачный прогон (все метрики в 429) держим в кэше 1 ч, а не 24 ч,
        # иначе дневной лимит бесплатного тира 10 запросов/час запирает слой на сутки.
        # Старые снимки (без поля ok) считаем неуспешными, если в них есть errors —
        # иначе первый прогон с 429 запирал слой на сутки.
        cached_ok = cached.get("ok", not cached.get("errors"))
        cache_ttl = CACHE_TTL if cached_ok else RETRY_TTL
        if now - mtime < cache_ttl:
            return ""  # Кэш ещё свежий, алерт не нужен
    
    # Получение метрик
    result = fetch()
    metrics = result["metrics"]
    errors = result["errors"]
    
    # Получение цен BTC
    try:
        # Месячные свечи для BBW
        kline_m = bybit(
            "GET",
            "/v5/market/kline?category=linear&symbol=BTCUSDT&interval=M&limit=25",
        )
        closes_m = [float(c[4]) for c in reversed(kline_m["result"]["list"])]
        
        # Дневные свечи для pct_below_200dma_30d
        kline_d = bybit(
            "GET",
            "/v5/market/kline?category=linear&symbol=BTCUSDT&interval=D&limit=260",
        )
        closes_d = [float(c[4]) for c in reversed(kline_d["result"]["list"])]
        
        # Текущая цена (последнее дневное закрытие)
        price = closes_d[-1] if closes_d else 0.0
    
    except Exception as e:
        log_event(f"⚠️ onchain: failed to fetch BTC klines: {type(e).__name__}: {e}")
        errors["btc_klines"] = f"{type(e).__name__}: {e}"
        closes_m = []
        closes_d = []
        price = 0.0
    
    # Сборка observation
    observation = build_observation(price, metrics, closes_m, closes_d)
    observation["errors"] = errors
    observation["ok"] = not errors
    observation["timestamp"] = now
    observation["from_cache"] = False
    
    # Читаем предыдущий режим ДО перезаписи
    prev_mode = None
    prev_ok = True
    if os.path.exists(ONCHAIN_CACHE):
        try:
            with open(ONCHAIN_CACHE) as f:
                prev = json.load(f)
            prev_mode = prev.get("mode")
            prev_ok = bool(prev.get("ok", True))
        except (OSError, ValueError) as e:
            log_event(f"⚠️ onchain prev read: {type(e).__name__}: {e}")
    
    # Сохранение в кэш
    safe_json_write(ONCHAIN_CACHE, observation)
    
    # Логирование одной строкой
    stale_str = f"stale={observation['stale']}" if observation["stale"] else ""
    errors_str = f"errors={list(errors.keys())}" if errors else ""
    log_msg = (
        f"⛓️ ONCHAIN price={price:.2f} mayer={observation.get('mayer')} "
        f"investor={observation.get('investor_price')} bbw={observation.get('bbw')} "
        f"mode={observation['mode']}"
    )
    if stale_str:
        log_msg += f" {stale_str}"
    if errors_str:
        log_msg += f" {errors_str}"
    log_event(log_msg)
    
    # Если режим изменился — вернуть алерт
    if prev_mode is not None and prev_ok and observation["ok"] and prev_mode != observation["mode"]:
        return f"⛓️ On-chain режим изменился: {prev_mode} → {observation['mode']} (price={price:.2f})"
    
    return ""
