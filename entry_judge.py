"""
Entry Judge — pre-entry валидация сигнала через LLM-судью (прямой DeepSeek, режим signal).
Вызывается перед ордером: если verdict=revise → пропускаем вход.

Feature flag: BYBIT_ENTRY_JUDGE_ENABLED=1
Зависимость: ~/.hermes/scripts/cross-model-judge.py + DEEPSEEK_API_KEY (прямой api.deepseek.com)
"""

import json
import os
import subprocess
import time

JUDGE_SCRIPT = os.path.expanduser("~/.hermes/scripts/cross-model-judge.py")
JUDGE_TIMEOUT = 20  # секунд: прямой DeepSeek отвечает ~2-4с, 5с резало живые вызовы (17.10)
JUDGE_ENABLED = os.environ.get("BYBIT_ENTRY_JUDGE_ENABLED", "0") == "1"

# Символы которые НИКОГДА не судим (чёрный список)
JUDGE_BLACKLIST = {
    # Слишком волатильные — судья не успевает
}

# Минимальный score для вызова судьи (не тратим токены на слабые сигналы)
JUDGE_MIN_SCORE = 20

# Кеш вердиктов (TTL=300с — не гоняем LLM на одинаковые сигналы)
_judge_verdict_cache: dict[str, tuple[float, dict]] = {}
_JUDGE_VERDICT_CACHE_TTL = 300

# ── LLM Circuit Breaker ──
_llm_failures = 0
_llm_disabled_until = 0.0
LLM_FAILURE_THRESHOLD = 3
LLM_COOLDOWN = 3600  # 1 час

# ── Телеметрия судьи (01.11.2026) ─────────────────────────────────────────
# Счётчики живут в памяти процесса: rpc-сервер крутится в отдельном потоке
# того же процесса, поэтому /metrics читает их напрямую. Рестарт обнуляет —
# это счётчики «с запуска», а не историческая статистика (её даёт events.log).
_stats = {
    "calls": 0,          # сколько раз судью реально спросили (после всех skip-ов)
    "pass": 0,
    "revise": 0,
    "errors": 0,         # скрипт упал / вернул мусор
    "timeouts": 0,
    "breaker_hits": 0,   # сработал открытый брейкер
    "fallback_open": 0,  # длинный аутедж → детерминированный путь
    "cache_hits": 0,
    "last_latency_ms": 0.0,
}


def judge_stats() -> dict:
    """Снимок счётчиков судьи для /metrics. Не бросает."""
    return dict(_stats)


def judge_entry(
    symbol: str,
    side: str,
    score: int,
    bb_pos: float,
    entry_price: float,
    cur_price: float = 0.0,
    sl_price: float | None = None,
    tp_price: float | None = None,
    funding_rate: float = 0.0,
    bb_lower: float = 0.0,
    bb_upper: float = 0.0,
    mtf_confluence: int = 0,
    regime: str = "NEUTRAL",
) -> dict:
    """
    Прогнать сигнал через cross-model judge.

    Returns:
        {"verdict": "pass"|"revise", "blocking_issues": [...], "confidence": 0.0-1.0}
    """
    if not JUDGE_ENABLED:
        return {"verdict": "pass", "blocking_issues": [], "confidence": 1.0, "notes": "judge disabled"}

    global _llm_failures, _llm_disabled_until

    _stats["calls"] += 1

    if symbol in JUDGE_BLACKLIST:
        return {"verdict": "pass", "blocking_issues": [], "confidence": 1.0, "notes": "blacklisted"}

    if score < JUDGE_MIN_SCORE:
        return {"verdict": "pass", "blocking_issues": [], "confidence": 1.0, "notes": "low score skip"}

    if not os.path.exists(JUDGE_SCRIPT):
        return {
            "verdict": "revise",
            "blocking_issues": ["Judge script not found"],
            "confidence": 0.0,
            "notes": "no script",
        }

    # Формируем контекст для судьи
    sl_info = f"SL=${sl_price:.4f}" if sl_price else "SL=not set"
    tp_info = f"TP=${tp_price:.4f}" if tp_price else "TP=not set"
    mtf_info = f"MTF confluence: {mtf_confluence}/3" if mtf_confluence else ""

    # Насколько лимитка стоит ниже полосы — это ДИЗАЙН стратегии (вход в пролив),
    # а не ошибка сигнала. Без этой строки судья блокировал 100% лонгов «entry
    # below the lower band», хотя bb_pos относится к текущей цене, а не к ордеру.
    band_gap = ''
    if bb_lower and entry_price and entry_price < bb_lower:
        band_gap = (f"Note: entry is a LIMIT order placed "
                    f"{(1 - entry_price / bb_lower) * 100:.1f}% below BB lower by design "
                    f"(dip-buy); BB position above refers to the CURRENT price. "
                    f"Being below the band is expected — do not reject for that alone.\n")

    signal_context = f"""Signal: {side} {symbol}
Current price: ${cur_price or entry_price:.4f} → BB position {bb_pos:.1f}% (0%=lower band, 50%=middle, 100%=upper band; <0 = below lower, >100 = above upper)
Entry: ${entry_price:.4f} (limit order — for a dip-buy it sits BELOW the lower band by design)
{sl_info}  {tp_info}
Score: {score}/50
BB: lower=${bb_lower:.4f} upper=${bb_upper:.4f}
Funding: {funding_rate*100:.4f}%
{mtf_info}
{band_gap}
Analyze this trading signal. Is this a reasonable entry?
Check:
1. Is the CURRENT price near the lower band (LONG) / upper band (SHORT)? For LONG, bb_pos ≤ 25 is oversold and valid — a small positive bb_pos (e.g. 10%) is still the lower half, NOT a contradiction.
2. Is SL wide enough (at least 2-3% from entry) and on the correct side?
3. Is the score adequate (≥25 is decent, ≥35 is strong)?
4. Any red flags (negative funding, extreme volatility)?
"""

    try:
        # ── LLM Circuit Breaker: 3 падения → отключение на 1ч ──
        now = time.time()
        if now < _llm_disabled_until:
            remaining = int(_llm_disabled_until - now)
            _stats["breaker_hits"] += 1
            # Fallback: если Judge отключен >1ч, переключаемся в fail-open с повышенным min_score
            if remaining > 3600:
                _stats["fallback_open"] += 1
                return {
                    "verdict": "pass",
                    "blocking_issues": [f"Judge fallback: LLM disabled >{remaining}s, fail-open mode"],
                    "confidence": 0.3,
                    "notes": "fallback_fail_open",
                }
            return {
                "verdict": "revise",
                "blocking_issues": [
                    f"LLM circuit open — Entry Judge disabled for {remaining}s"
                ],
                "confidence": 0.0,
                "notes": "circuit_breaker",
            }

        # ── Кеш вердиктов ──
        cache_key = f"{symbol}:{side}:{score}:{bb_pos:.0f}:{funding_rate:.4f}:{sl_price}:{tp_price}"
        now = time.time()
        if cache_key in _judge_verdict_cache:
            ts, cached = _judge_verdict_cache[cache_key]
            if now - ts < _JUDGE_VERDICT_CACHE_TTL:
                _stats["cache_hits"] += 1
                return cached

        _t0 = time.monotonic()
        proc = subprocess.run(  # noqa: PLW1510 — returncode/stdout обрабатывается ниже
            ["python3", JUDGE_SCRIPT, "--mode", "signal", "--json", "-"],
            input=signal_context,
            capture_output=True,
            text=True,
            timeout=JUDGE_TIMEOUT,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            result = json.loads(proc.stdout)
            _judge_verdict_cache[cache_key] = (now, result)
            _llm_failures = 0  # успех → сброс счётчика
            _stats["last_latency_ms"] = round((time.monotonic() - _t0) * 1000, 1)
            if result.get("verdict") == "pass":
                _stats["pass"] += 1
            else:
                _stats["revise"] += 1
            return result
        else:
            # Судья не ответил или ошибка — БЛОКИРУЕМ вход (fail-closed)
            _stats["errors"] += 1
            _llm_failures += 1
            if _llm_failures >= LLM_FAILURE_THRESHOLD:
                _llm_disabled_until = time.time() + LLM_COOLDOWN
            return {
                "verdict": "revise",
                "blocking_issues": ["Judge script error"],
                "confidence": 0.0,
                "notes": f"judge error ({_llm_failures}/{LLM_FAILURE_THRESHOLD}): {proc.stderr[:100] if proc.stderr else 'no output'}",
            }
    except subprocess.TimeoutExpired:
        _stats["timeouts"] += 1
        _llm_failures += 1
        if _llm_failures >= LLM_FAILURE_THRESHOLD:
            _llm_disabled_until = time.time() + LLM_COOLDOWN
        return {
            "verdict": "revise",
            "blocking_issues": [f"Judge timeout ({JUDGE_TIMEOUT}s)"],
            "confidence": 0.0,
            "notes": f"judge timeout ({_llm_failures}/{LLM_FAILURE_THRESHOLD})",
        }
    except Exception as e:
        _stats["errors"] += 1
        _llm_failures += 1
        if _llm_failures >= LLM_FAILURE_THRESHOLD:
            _llm_disabled_until = time.time() + LLM_COOLDOWN
        return {
            "verdict": "revise",
            "blocking_issues": [],
            "confidence": 0.0,
            "notes": f"judge error ({_llm_failures}/{LLM_FAILURE_THRESHOLD}): {e}",
        }


def should_enter(
    symbol: str,
    side: str,
    score: int,
    bb_pos: float,
    entry_price: float,
    **kwargs,
) -> tuple[bool, str]:
    """
    Быстрый вызов: True если можно входить, False если судья заблокировал.

    Returns: (can_enter, reason)
    """
    if not JUDGE_ENABLED:
        return True, "judge disabled"

    verdict = judge_entry(symbol, side, score, bb_pos, entry_price, **kwargs)

    if verdict.get("verdict") == "pass":
        return True, f"judge pass (confidence: {verdict.get('confidence', 0):.0%})"

    blocking_issues = verdict.get("blocking_issues", ["unknown"])
    issues_str = '; '.join(blocking_issues[:3])

    # Log counterfactual entry (best-effort, never raises)
    try:
        from state_db import db
        db.log_counterfactual(
            symbol, side, score, bb_pos, entry_price,
            verdict.get('confidence', 0.0), issues_str)
    except Exception as e:
        try:
            from alerts import log_event
            log_event(f"counterfactual log failed: {e}")
        except Exception:
            pass

    return False, f"judge blocked: {issues_str}"


# Кеш результатов (на время жизни процесса, TTL=60s)
_judge_cache: dict[str, tuple[float, dict]] = {}
_JUDGE_CACHE_TTL = 60


def judge_entry_cached(
    symbol: str,
    side: str,
    score: int,
    bb_pos: float,
    entry_price: float,
    **kwargs,
) -> dict:
    """Судья с кешированием результатов на 60 секунд."""
    cache_key = f"{symbol}:{side}"
    now = time.time()

    if cache_key in _judge_cache:
        ts, cached_result = _judge_cache[cache_key]
        if now - ts < _JUDGE_CACHE_TTL:
            return cached_result

    result = judge_entry(symbol, side, score, bb_pos, entry_price, **kwargs)
    _judge_cache[cache_key] = (now, result)
    return result
