"""RpcTradeMixin: часть HTTP-API bybit-ws (распил rpc.py).

Тела методов перенесены вербатим из монолита; MRO собирается в rpc.RPCHandler."""

import time

from . import rpc_transport as _rt
from .alerts import add_alert, log_event
from .rpc_state import _guard_paused, rpc_state

# Таймфреймы RPC /scan в секундах (для гейта: порог свежести = max(300, 2×tf))
TF_SECONDS_MAP = {'D': 86400, 'W': 604800, '4h': 14400, '1h': 3600,
                  '15m': 900, '5m': 300, '3m': 180}


def build_scan_gate_plan(s: dict, capital: float, tf_seconds: float,
                         atr, data_age_s, day_pnl_pct, resolved_calls: int) -> dict:
    """Гейт-план для сигнала скана — уровни по конвенциям, которые бот
    показывает юзеру (gridsignal-bot.py format_signal_*_full):

    LONG:  entry=lower*0.97, stop=lower*0.93 (конвенция auto_sl), target=middle;
    SHORT: entry=price*1.02, stop=entry*(1+sl_pct), target=middle,
           sl_pct=5% для шлака C/D и 7% для S/A/B (детерминированно, как в боте).

    Гейт валидирует РЕАЛЬНЫЙ стоп, а не абстрактный (скилл bybit-ws-ops:
    R:R считать от той же конвенции стопа, что выставляет прод). ATR=None →
    nan → fail-closed NO-GO 'atr отсутствует' (конвенция auto_entry).
    """
    mode = str(s.get('mode', 'LONG')).upper()
    middle = s.get('middle_bb') or 0
    if mode == 'SHORT':
        entry = (s.get('price') or 0) * 1.02
        tier = s.get('tier', 'C')
        sl_pct = 0.05 if tier in ('C', 'D') else 0.07
        stop = entry * (1 + sl_pct)
    else:
        lower = s.get('lower_bb') or 0
        entry = lower * 0.97
        stop = lower * 0.93
    return {
        'capital': capital, 'side': 'short' if mode == 'SHORT' else 'long',
        'entry': entry, 'stop': stop, 'target': middle,
        'atr': atr if atr is not None else float('nan'),
        # Фандинг (31.12.2026) — обязательное правило гейта: ставка из
        # тикера (s['funding']), интервал — из поля, если есть. Плечо тут
        # неизвестно (скан advisory) → 1x, стоимость в % ноционала.
        'funding_rate': s['funding'] if s.get('funding') is not None else float('nan'),
        'funding_interval_h': s.get('funding_interval_h') or 8.0,
        'leverage': 1.0,
        # Лимитный вход: юзер входит лимиткой на уровне entry — в момент
        # исполнения last_close ≈ entry, и правило погони (калиброванное для
        # market-входов auto_entry) структурно выполнено. Сравнение planned
        # entry с текущей ценой было бы category error для лимитки.
        'last_close': entry,
        'data_age_s': data_age_s,
        'adv_usd': s.get('turnover', 0),
        'tf_seconds': tf_seconds, 'instrument': 'perp',
        # Мин. лот: advisory-скан не знает лимиты инструмента → правило
        # пропускается (benign default гейта), не fail-closed.
        'min_order_amt': 0.0, 'min_order_qty': 0.0,
        'p_win': 0.5, 'resolved_calls': resolved_calls,
        'day_pnl_pct': day_pnl_pct,
    }


def _fetch_atr_and_age(sym: str, interval: str, tf_seconds: float):
    """ATR(14) и возраст данных (сек от конца последнего ЗАКРЫТОГО бара).

    WS kline-кеш монитора → REST-фолбэк. fail-closed: (None, inf) если
    свечей нет — гейт выдаст NO-GO с честной причиной, а не выдуманный ATR.
    Время в кеше и REST — миллисекунды (Bybit 'start'), нормализуем в секунды.
    """
    from .ws_client import get_kline
    rows = None                                   # [(start_s, high, low, close)]
    klines = get_kline(sym, interval)
    if klines and len(klines) >= 15:
        rows = _parse_kline_rows(klines)
    if not rows:
        try:
            from . import api
            r = api.bybit('GET', f'/v5/market/kline?category=linear&symbol={sym}'
                                 f'&interval={interval}&limit=25')
            bars = (r or {}).get('result', {}).get('list', []) or []
            parsed = _parse_kline_rows(list(reversed(bars)))   # Bybit: новые первыми
            if len(parsed) >= 15:
                rows = parsed
        except Exception as e:
            log_event(f'⚠️ rpc scan: ATR kline fetch failed {sym}: '
                      f'{type(e).__name__}: {e}')
    if not rows:
        return None, float('inf')

    trs = []
    for i in range(1, len(rows)):
        prev_c = rows[i - 1][3]
        _, h, l, _ = rows[i]
        trs.append(max(h - l, abs(h - prev_c), abs(l - prev_c)))
    tail = trs[-14:]
    atr = sum(tail) / len(tail) if tail else None

    now_s = time.time()
    closed = [row for row in rows if row[0] + tf_seconds <= now_s]
    if not closed:
        return atr, float('inf')                  # все бары незакрыты → возраст не проверен
    return atr, now_s - (closed[-1][0] + tf_seconds)


def _parse_kline_rows(bars: list) -> list:
    """Строки свечей → [(start_s, high, low, close)]; битые строки пропускаются."""
    out = []
    for bar in bars:
        try:
            start = float(bar[0])
            start_s = start / 1000.0 if start > 1e12 else start
            out.append((start_s, float(bar[2]), float(bar[3]), float(bar[4])))
        except (TypeError, ValueError, IndexError):
            continue
    return out


def _attach_gate_verdicts(candidates: list, interval: str, body: dict) -> None:
    """Прикрепить гейт-вердикт (gate.check) к топ-N сигналам скана.

    Account-level поля (day_pnl_pct, resolved_calls) — общие для всех сигналов,
    считаются один раз. capital — из запроса (депозит юзера бота) или
    get_deposit() (equity счёта, кеш 2 мин). Ошибка гейта на символе → NO-GO
    с причиной, а не падение скана.
    """
    from . import gate
    from .journal import calibration as _cal

    tf_seconds = float(TF_SECONDS_MAP.get(interval, 86400))
    try:
        resolved = _cal.resolved_calls_count()
    except Exception:
        resolved = 0
    try:
        from .auto_entry import _gate_day_pnl_pct
        day_pnl = _gate_day_pnl_pct()
    except Exception as e:
        log_event(f'⚠️ rpc scan: day_pnl_pct недоступен ({type(e).__name__}: {e})')
        day_pnl = None
    try:
        from .position_sizing import get_deposit
        capital = float(body.get('capital') or 0) or get_deposit()
    except Exception:
        capital = 0.0

    for s in candidates:
        try:
            atr, age_s = _fetch_atr_and_age(s['symbol'], interval, tf_seconds)
            plan = build_scan_gate_plan(s, capital, tf_seconds, atr, age_s,
                                        day_pnl, resolved)
            res = gate.check(plan)
        except Exception as e:
            res = {'verdict': 'NO-GO', 'qty': 0.0,
                   'reasons': [f'гейт не посчитан: {type(e).__name__}: {e}']}
        reasons = res.get('reasons')
        s['gate'] = {'verdict': res.get('verdict', 'NO-GO'),
                     'qty': res.get('qty', 0.0),
                     'reasons': reasons[:2] if isinstance(reasons, list) else []}


class RpcTradeMixin:
    """Торговые эндпоинты HTTP-API (POST): скан, вход/закрытие позиции, расчётqty, перевод SL."""
    def _handle_scan(self, body: dict):
        """POST /scan — Bollinger Grid скан (WS-кеш + параллельный REST).

        Принимает: {"mode": "long|short", "limit": 5, "interval": "D",
                    "symbols": ["BTCUSDT"]}  # опционально: скан конкретных тикеров
        Возвращает: топ-N сигналов за ~5-10 секунд (даже при холодном кеше).

        Без ``symbols`` — как раньше: топ-50 по обороту. С ``symbols`` сканируются
        только запрошенные тикеры, и порог BB% не применяется (запросили конкретный
        тикер — отдаём его состояние даже вне зоны входа, score при этом честный).
        """
        import threading
        from concurrent.futures import ThreadPoolExecutor, as_completed

        mode = body.get('mode', 'long')
        if mode not in ('long', 'short'):
            return _rt._error(self, 'Invalid mode', f'mode must be long/short, got {mode}', 400)

        interval = body.get('interval', 'D')
        if interval not in ('D', 'W', '4h', '1h', '15m', '5m', '3m'):
            return _rt._error(self, 'Invalid interval', f'interval={interval}', 400)

        try:
            limit = int(body.get('limit', 5))
        except (ValueError, TypeError):
            return _rt._error(self, 'Invalid limit', 'limit must be an integer', 400)
        if limit < 1 or limit > 20:
            return _rt._error(self, 'Invalid limit', 'limit must be 1-20', 400)

        # Явный список тикеров (для /scan TICKER в ботах): иначе скан идёт по топ-50
        # оборота и запрошенного символа там может не быть вообще.
        symbols = body.get('symbols', body.get('symbol'))
        requested: list[str] = []
        if symbols:
            if isinstance(symbols, str):
                symbols = [symbols]
            if not isinstance(symbols, list):
                return _rt._error(self, 'Invalid symbols', 'symbols must be a list of strings', 400)
            for raw_sym in symbols:
                sym = str(raw_sym).strip().upper()
                if not sym.endswith('USDT') or not sym.isalnum():
                    return _rt._error(self, 'Invalid symbol', f'bad symbol: {raw_sym}',
                                  400, 'invalid_symbol')
                requested.append(sym)
            if len(requested) > 20:
                return _rt._error(self, 'Too many symbols', 'symbols limit is 20', 400)

        try:
            from . import api
            from .ws_client import get_bb

            # Топ-50 тикеров по обороту (один REST-запрос)
            ticker_resp = api.bybit('GET', '/v5/market/tickers?category=linear')
            if ticker_resp.get('retCode') != 0:
                return _rt._error(self, 'API error', ticker_resp.get('retMsg', '?'), 500)

            tickers = ticker_resp.get('result', {}).get('list', [])
            tickers.sort(key=lambda t: float(t.get('turnover24h', 0)), reverse=True)
            funding_map = {t['symbol']: float(t.get('fundingRate') or 0)
                           for t in tickers}

            # Мемкоины и ETF/акции — НЕ крипта для скан-ботов. ETF-лист расширяемый.
            # Explicit-запрос (/scan SOXLUSDT) всё же разрешён — фильтруется только автоподбор.
            BLACKLIST = {'TRUMPUSDT', 'MELANIAUSDT', 'BONKUSDT', 'FLOKIUSDT', 'WIFUSDT'}
            ETF_SYMBOLS = {'SOXLUSDT', 'SNDKUSDT', 'KORUUSDT', 'SKHYNIXUSDT', 'MSTRUSDT',
                           'SOXSUSDT', 'MUUSDT', 'SKHYUSDT', 'TSLAUSDT', 'NVDAUSDT',
                           'XAUUSDT', 'XAGUSDT', 'AAPLUSDT', 'QQQUSDT', 'MSFTUSDT',
                           'AVGOUSDT', 'GOOGLUSDT', 'SPYUSDT', 'METAUSDT', 'MRVLUSDT',
                           'HOODUSDT', 'COINUSDT', 'TQQQUSDT', 'PLTRUSDT', 'AMZNUSDT',
                           'SNXXUSDT'}

            # Фаза 1: WS-кеш (мгновенно)
            if requested:
                wanted = set(requested)
                have = {t['symbol'] for t in tickers}
                tickers = [t for t in tickers if t['symbol'] in wanted]
                # Тикера может не быть в tickers (делистнут/другая категория) — пробуем напрямую.
                for sym in requested:
                    if sym not in have:
                        tickers.append({'symbol': sym, 'lastPrice': 0, 'turnover24h': 0})
            else:
                # автоподбор: исключить ETF/акции, чтобы пользователи видели крипту
                tickers = [t for t in tickers if t['symbol'] not in ETF_SYMBOLS]

            ws_hits = []
            rest_needed = []
            for t in tickers:
                sym = t['symbol']
                if not sym.endswith('USDT') or sym in BLACKLIST:
                    continue
                bb = get_bb(sym, interval)
                if bb is not None:
                    ws_hits.append((sym, bb, float(t.get('lastPrice', 0)), float(t.get('turnover24h', 0))))
                else:
                    rest_needed.append(sym)
                if not requested and len(ws_hits) + len(rest_needed) >= 50:
                    break

            # Фаза 2: параллельный REST для промахов (10 потоков)
            rest_results = {}
            if rest_needed:
                _rt._load_bb_cache()
                lock = threading.Lock()
                def _fetch_one(sym):
                    bb = _rt._get_bb_for_symbol(sym, interval)
                    with lock:
                        rest_results[sym] = bb
                    return sym

                with ThreadPoolExecutor(max_workers=10) as pool:
                    futures = {pool.submit(_fetch_one, s): s for s in rest_needed}
                    try:
                        for _ in as_completed(futures, timeout=45):
                            pass  # результаты в rest_results
                    except TimeoutError as e:
                        # Часть REST-фетчей не успела (холодный кеш). Раньше это летело в
                        # catch-all → HTTP 500, и потребители (бот) показывали «нет данных».
                        # Теперь отдаём то, что успели собрать.
                        log_event(f'⚠️ rpc: REST fetch timeout (partial results): {type(e).__name__}: {e}')

                _rt._save_bb_cache()

            # Фаза 3: сборка
            candidates = []
            for sym, bb, mark, turnover in ws_hits:
                self._score_candidate(candidates, sym, bb, mark, mode, interval,
                                      turnover=turnover, force=bool(requested),
                                      funding=funding_map.get(sym, 0.0))
            ticker_map = {t["symbol"]: float(t.get("turnover24h", 0)) for t in tickers}
            for sym, bb in rest_results.items():
                if bb:
                    # Найти mark из tickers
                    mark = 0.0
                    for t in tickers:
                        if t['symbol'] == sym:
                            mark = float(t.get('lastPrice', 0))
                            break
                    self._score_candidate(candidates, sym, bb, mark, mode, interval,
                                          turnover=ticker_map.get(sym, 0),
                                          force=bool(requested),
                                          funding=funding_map.get(sym, 0.0))

            candidates.sort(key=lambda s: s['score'], reverse=True)
            top = candidates[:limit]
            # Гейт-вердикт для топ-N (v5.1): GO/GO SMALLER/NO-GO по gate.check
            _attach_gate_verdicts(top, interval, body)
            _rt._json_response(self, top)

        except Exception as e:
            import logging
            logging.getLogger('bybit.rpc').error(f'Scan error: {e}')
            return _rt._error(self, 'Internal scan error', str(e)[:500], 500)


    def _score_candidate(self, candidates, sym, bb, mark, mode, interval, turnover=0.0,
                         force=False, funding=0.0):
        """Добавить кандидата через 9-метричный скоринг (signal_scoring, v5.1).

        Источники метрик: BB — WS-кеш/REST-кеш монитора; RSI и серия дней —
        из bb-dict (REST-кеш) либо досчитываются по WS kline-кешу; W-BB —
        WS-кеш (монитор подписан на W); M-BB недоступен → wm деградирует до
        одностороннего (3). absent-данные дают честную деградацию (rsi→1,
        streak→0), а не выдуманные значения. force=True (явный запрос
        тикера) — порог скоринга не применяется, авто-пропуски остаются.
        """
        from . import signal_scoring
        from .ws_client import get_bb, get_kline

        bb_pos = bb.get('bb_pct', 50)

        # ── Досчёт RSI / серии дней по kline-кешу, если нет в bb-кеше ──
        rsi = bb.get('bb_rsi')
        streak = bb.get('bb_down_days', 0)
        klines = get_kline(sym, interval)
        if klines and len(klines) >= 15:
            closes = [float(k[4]) for k in klines]
            if rsi is None:
                w = closes[-15:]
                gains = sum(max(w[j] - w[j - 1], 0) for j in range(1, len(w)))
                losses = sum(max(w[j - 1] - w[j], 0) for j in range(1, len(w)))
                rsi = 100 - (100 / (1 + gains / max(losses, 0.0001)))
            if mode == 'long' and not bb.get('bb_down_days'):
                streak = 0
                for j in range(len(closes) - 1, 0, -1):
                    if closes[j] < closes[j - 1]:
                        streak += 1
                    else:
                        break
            elif mode == 'short':
                streak = 0
                for j in range(len(closes) - 1, 0, -1):
                    if closes[j] > closes[j - 1]:
                        streak += 1
                    else:
                        break

        # ── Ширина BB: из bb-dict или из upper/lower/sma (REST-кеш) ──
        width = bb.get('bb_width')
        if width is None:
            up, lo, sm = bb.get('bb_upper'), bb.get('bb_lower'), bb.get('bb_sma')
            if up and lo and sm:
                width = (up - lo) / sm * 100
            else:
                width = 0.0

        # ── W-BB из кеша (M-BB в кеше монитора нет — деградация wm) ──
        bb_w = get_bb(sym, 'W')
        w_pos = bb_w.get('bb_pct') if bb_w else None

        tier = signal_scoring.TIER_MAP.get(sym, 'E')
        metrics = {
            'symbol': sym, 'tier': tier,
            'bb_pos': bb_pos, 'bb_width': width,
            'streak_days': streak, 'turnover': turnover, 'funding': funding,
            'w_pos': w_pos, 'm_pos': None, 'rsi': rsi,
        }
        result = (signal_scoring.score_short(metrics) if mode == 'short'
                  else signal_scoring.score_long(metrics))
        if not result:
            return                                   # авто-пропуск (tier E / BB / оборот)

        if not force:
            threshold = 3.5 if mode == 'long' else 3.0   # пороги как в scanner.scan()
            if result['score'] < threshold:
                return

        cand = {
            'symbol': sym,
            'side': 'Buy' if mode == 'long' else 'Sell',
            'score': result['score'],
            'price': mark,
            'bb_pct': round(bb_pos, 1),
            'bb_pos': round(bb_pos, 1),
            'lower_bb': bb.get('bb_lower'),
            'upper_bb': bb.get('bb_upper'),
            'middle_bb': bb.get('bb_sma'),
            'turnover': turnover,
            'funding': funding,
            'tier': tier,
            'rsi': round(rsi, 1) if rsi is not None else None,
            'mode': mode.upper(),
            'interval': interval,
        }
        if mode == 'long':
            cand['down_days'] = streak
        else:
            cand['up_days'] = streak
        candidates.append(cand)


    def _handle_enter(self, body: dict):
        """POST /enter — ручной вход в позицию.

        Принимает: {"symbol": "XRPUSDT", "side": "Buy|Sell", "qty": 10,
                      "sl": 0.50, "tp": 0.55, "confirm": true}
        Если confirm: true — исполнение. Если false — только превью.
        """
        # ── Пауза (kill switch / pause): новых входов нет, закрывать можно ──
        paused_reason = _guard_paused(rpc_state)
        if paused_reason:
            return _rt._error(self, 'Trading paused', paused_reason, 409, 'paused')

        # ── Идемпотентность ──
        idem_key = self.headers.get('Idempotency-Key', '')
        if idem_key:
            cached = _rt._idem_cache.get(idem_key)
            if cached and time.time() - cached['ts'] < 3600:
                return _rt._json_response(self, cached['response'], 200)
        # ── Валидация ──
        symbol = body.get('symbol', '').strip().upper()
        if not symbol or not symbol.endswith('USDT'):
            return _rt._error(self, 'Invalid symbol', 'symbol must be like XRPUSDT', 400, 'invalid_symbol')

        side = body.get('side', '').strip()
        if side not in ('Buy', 'Sell'):
            return _rt._error(self, 'Invalid side', "side must be 'Buy' (LONG) or 'Sell' (SHORT)", 400, 'invalid_side')

        try:
            qty = float(body.get('qty', 0))
        except (ValueError, TypeError):
            return _rt._error(self, 'Invalid qty', 'qty must be a number', 422, 'invalid_qty')

        if qty <= 0:
            return _rt._error(self, 'Invalid qty', 'qty must be positive', 422, 'invalid_qty')

        sl = body.get('sl')
        if sl is not None:
            try:
                sl = float(sl)
            except (ValueError, TypeError):
                return _rt._error(self, 'Invalid sl', 'sl must be a number', 400)

        tp = body.get('tp')
        if tp is not None:
            try:
                tp = float(tp)
            except (ValueError, TypeError):
                return _rt._error(self, 'Invalid tp', 'tp must be a number', 400)

        # ── Плечо (ручной путь): только явное, без дефолтов из конфига ──
        leverage = body.get('leverage')
        if leverage is not None:
            try:
                leverage = int(leverage)
            except (ValueError, TypeError):
                return _rt._error(self, 'Invalid leverage', 'leverage must be an integer', 400, 'invalid_leverage')
            if leverage < 1 or leverage > 100:
                return _rt._error(self, 'Invalid leverage', 'Must be 1-100', 400, 'invalid_leverage')

        # ── Проверка существующей позиции ──
        existing = _rt._get_position(symbol)
        if existing:
            return _rt._error(self, 'Position already exists',
                          f'{symbol} already has an open {existing["side"]} position of size {existing["size"]}',
                          409, 'position_exists')

        # ── Подтверждение (двухэтапный вход) ──
        confirm = body.get('confirm', False)
        if not confirm:
            # Превью-режим: возвращаем что БУДЕТ сделано
            preview = {
                'symbol': symbol,
                'side': side,
                'qty': qty,
                'leverage': leverage,
                'sl': _rt._round_price(sl) if sl else None,
                'tp': _rt._round_price(tp) if tp else None,
                'confirm_required': True,
                'message': 'Send with confirm: true to execute',
            }
            return _rt._json_response(self, preview)

        # ── Плечо Алексея → биржа (до ордера). Не задал — ничего не навязываем ──
        _rt._apply_manual_leverage(symbol, leverage)

        # ── Размещение ордера ──
        # Валидация qty
        if not isinstance(qty, (int, float)) or qty <= 0:
            return _rt._error(self, 'Invalid qty', 'qty must be a positive number')
        try:
            qty_int = int(qty)
            qty_str = str(qty_int) if qty == qty_int else str(qty)
        except (ValueError, TypeError):
            qty_str = str(qty)

        order_type = body.get('order_type', 'Market')
        limit_price = body.get('price')
        
        if order_type == 'Limit' and limit_price:
            # Limit order
            order_result = _rt._api_call('POST', '/v5/order/create', {
                'category': 'linear',
                'symbol': symbol,
                'side': side,
                'orderType': 'Limit',
                'qty': qty_str,
                'price': str(limit_price),
                'timeInForce': 'GTC',
                'positionIdx': 0,
            })
            # Retry с hedge positionIdx (Sell=2, Buy=1)
            if order_result.get('retCode') != 0 and 'position idx' in order_result.get('retMsg', ''):
                order_result = _rt._api_call('POST', '/v5/order/create', {
                    'category': 'linear',
                    'symbol': symbol,
                    'side': side,
                    'orderType': 'Limit',
                    'qty': qty_str,
                    'price': str(limit_price),
                    'timeInForce': 'GTC',
                    'positionIdx': _rt._hedge_idx(side),
                })
        else:
            # Market order
            order_result = _rt._api_call('POST', '/v5/order/create', {
                'category': 'linear',
                'symbol': symbol,
                'side': side,
                'orderType': 'Market',
                'qty': qty_str,
                'timeInForce': 'IOC',
                'positionIdx': 0,
            })
            # Retry с hedge positionIdx (Sell=2, Buy=1)
            if order_result.get('retCode') != 0 and 'position idx' in order_result.get('retMsg', ''):
                order_result = _rt._api_call('POST', '/v5/order/create', {
                    'category': 'linear',
                    'symbol': symbol,
                    'side': side,
                    'orderType': 'Market',
                    'qty': qty_str,
                    'timeInForce': 'IOC',
                    'positionIdx': _rt._hedge_idx(side),
                })

        if order_result.get('retCode') != 0:
            err_msg = order_result.get('retMsg', 'Unknown error')
            status = 400
            error_code = 'order_failed'
            if 'margin' in err_msg.lower() or 'balance' in err_msg.lower() or 'insufficient' in err_msg.lower():
                status = 402
                error_code = 'insufficient_margin'
                err_msg = f'Insufficient margin: {err_msg}'
            elif '110001' in err_msg:
                status = 422
                error_code = 'invalid_qty'
            elif 'symbol' in err_msg.lower() or 'not found' in err_msg.lower():
                status = 404
                error_code = 'symbol_not_found'
            return _rt._error(self, 'Order failed', err_msg, status, error_code)

        order_id = order_result.get('result', {}).get('orderId', 'unknown')

        result = {
            'status': 'ok',
            'symbol': symbol,
            'side': side,
            'qty': qty,
            'order_id': order_id,
        }

        # ── Ожидание появления позиции (polling) ──
        pos = None
        for _ in range(6):  # до 3 секунд
            time.sleep(0.5)
            pos = _rt._get_position(symbol)
            if pos is not None:
                break

        # ── Пометить как ручную: self-learn исключает, но SL/TP бот ставит сам.
        #    Плечо — фактическое (позиция уже видна), одним вызовом: второй вызов
        #    перезаписал бы note и auto_sltp=True. ──
        actual_lev = pos.get('leverage') if pos else None
        result['leverage'] = actual_lev if actual_lev is not None else leverage
        if leverage is not None:
            result['leverage_requested'] = leverage
        try:
            from .manual_positions import mark_manual_position
            from .state_db import db as _diag_db
            # BB/RSI из кеша скана (24ч) — иначе в trade_history у ручных входов NULL.
            _bb = _rt._get_bb_for_symbol(symbol) or {}
            _reason = (body.get('reason') or 'manual').strip()[:100]
            mark_manual_position(symbol, side=side, note=_reason, auto_sltp=True,
                                 leverage=result['leverage'],
                                 bb_pct=_bb.get('bb_pct'), rsi=_bb.get('bb_rsi'),
                                 margin=pos.get('positionIM') if pos else None)
            # SL/TP «на память»: ручной TP — обычный limit-ордер, в снепшоте его нет,
            # а closed-pnl отдаёт stopLoss/takeProfit=null (exit_reason был по знаку PnL).
            if pos:
                _diag_db.save_position_sltp(symbol, side, sl, tp, entry=pos.get('entry'))
        except Exception as e:
            from .alerts import log_event
            log_event(f'⚠️ mark_manual_position failed for {symbol} {side}: {e}')

        # ── Размещение SL ──
        if sl is not None and sl > 0:
            if pos is None:
                result['sl'] = {'price': _rt._round_price(sl), 'status': 'failed',
                                'detail': 'позиция не появилась за 3с — SL не поставлен'}
            else:
                # Use actual positionIdx (hedge-safe)
                actual_idx = pos.get('positionIdx', 0)
                sl_result = _rt._api_call('POST', '/v5/position/trading-stop', {
                    'category': 'linear',
                    'symbol': symbol,
                    'positionIdx': actual_idx,
                    'stopLoss': str(_rt._round_price(sl)),
                    'slTriggerBy': 'MarkPrice',
                })
                if sl_result.get('retCode') == 0:
                    result['sl'] = {'price': _rt._round_price(sl), 'status': 'placed'}
                else:
                    result['sl'] = {
                        'price': _rt._round_price(sl), 'status': 'failed',
                        'detail': sl_result.get('retMsg', '?')
                    }

        # ── Размещение TP ──
        if tp is not None and tp > 0:
            tp_side = 'Sell' if side == 'Buy' else 'Buy'
            if (side == 'Buy' and tp > sl) or (side == 'Sell' and tp < sl) or sl is None:
                tp_result = _rt._api_call('POST', '/v5/order/create', {
                    'category': 'linear',
                    'symbol': symbol,
                    'side': tp_side,
                    'orderType': 'Limit',
                    'qty': qty_str,
                    'price': str(_rt._round_price(tp)),
                    'positionIdx': pos.get('positionIdx', 0) if pos else 0,
                    'timeInForce': 'GTC',
                    'reduceOnly': True,
                })
                if tp_result.get('retCode') == 0:
                    result['tp'] = {'price': _rt._round_price(tp), 'status': 'placed'}
                else:
                    result['tp'] = {
                        'price': _rt._round_price(tp), 'status': 'failed',
                        'detail': tp_result.get('retMsg', '?')
                    }
            else:
                result['tp'] = {
                    'price': _rt._round_price(tp), 'status': 'skipped',
                    'detail': 'TP price is on wrong side of SL — would be redundant'
                }

        # ── Алерт о входе ──
        direction = '📈 LONG' if side == 'Buy' else '📉 SHORT'
        add_alert('ENTRY', f'{direction} {symbol}: вход {qty} шт. по рынку, SL={_rt._round_price(sl) if sl else "нет"}, TP={_rt._round_price(tp) if tp else "нет"}')

        # ── Кэшировать для идемпотентности ──
        if idem_key:
            _rt._idem_cache[idem_key] = {'ts': time.time(), 'response': result}

        return _rt._json_response(self, result, 200)


    def _handle_calc_qty(self, body: dict):
        """POST /calc_qty — рассчитать размер позиции по % риска.

        Принимает: {symbol, risk_pct, leverage, entry?}
        Возвращает: {qty, min_qty, max_qty, entry_price, message}
        """
        symbol = body.get('symbol', '').strip().upper()
        if not symbol or not symbol.endswith('USDT'):
            return _rt._error(self, 'Invalid symbol', 'symbol must be like XRPUSDT', 400)

        try:
            risk_pct = float(body.get('risk_pct', 5.0))
            leverage = int(body.get('leverage', 3))
        except (ValueError, TypeError):
            return _rt._error(self, 'Invalid params', 'risk_pct and leverage must be numbers', 400)

        if risk_pct <= 0 or risk_pct > 100:
            return _rt._error(self, 'Invalid risk_pct', 'Must be 1-100', 400)
        if leverage < 1 or leverage > 100:
            return _rt._error(self, 'Invalid leverage', 'Must be 1-100', 400)

        # ── Баланс (уровень счёта, не монеты USDT) ──
        try:
            bal_data = _rt._bybit_api('GET', '/v5/account/wallet-balance?accountType=UNIFIED')
            acc = (bal_data.get('result', {}).get('list') or [{}])[0]
            balance = float(acc.get('totalWalletBalance') or acc.get('totalEquity') or 0)
        except Exception:
            balance = 0

        if balance <= 0:
            return _rt._error(self, 'No balance', 'Wallet balance is zero', 402)

        # ── Цена входа ──
        entry = body.get('entry')
        if not entry:
            ticker_data = _rt._bybit_api('GET', f'/v5/market/tickers?category=linear&symbol={symbol}')
            tickers = ticker_data.get('result', {}).get('list', [])
            entry = float(tickers[0].get('lastPrice', 0)) if tickers else 0
        else:
            entry = float(entry)

        if entry <= 0:
            return _rt._error(self, 'No price', 'Cannot determine entry price', 400)

        # ── Мин. лот ──
        try:
            info_data = _rt._bybit_api('GET', f'/v5/market/instruments-info?category=linear&symbol={symbol}')
            instruments = info_data.get('result', {}).get('list', [])
            min_qty = float(instruments[0].get('lotSizeFilter', {}).get('minOrderQty', 1)) if instruments else 1
            qty_step = float(instruments[0].get('lotSizeFilter', {}).get('qtyStep', 1)) if instruments else 1
        except Exception:
            min_qty, qty_step = 1, 1

        # ── Расчёт ──
        risk_amount = balance * (risk_pct / 100)
        position_value = risk_amount * leverage
        qty = position_value / entry

        # Округление до шага лота
        qty = max(min_qty, round(qty / qty_step) * qty_step)
        qty = round(qty, 6)

        _rt._json_response(self, {
            'symbol': symbol,
            'entry_price': round(entry, 6),
            'qty': qty,
            'min_qty': min_qty,
            'risk_amount': round(risk_amount, 2),
            'position_value': round(position_value, 2),
            'balance': round(balance, 2),
            'risk_pct': risk_pct,
            'leverage': leverage,
            'message': f'{risk_pct}% от ${balance:.0f} = ${risk_amount:.0f} ×{leverage} → {qty} {symbol}',
        })


    def _handle_close(self, body: dict):
        """POST /close — закрыть позицию рынком.

        Принимает: {"symbol": "XRPUSDT"}
        """
        symbol = body.get('symbol', '').strip().upper()
        if not symbol or not symbol.endswith('USDT'):
            return _rt._error(self, 'Invalid symbol', 'symbol must be like XRPUSDT', 400)

        pos = _rt._get_position(symbol)
        if not pos:
            return _rt._error(self, 'No position',
                          f'No open position found for {symbol}', 404)

        close_side = 'Sell' if pos['side'] == 'Buy' else 'Buy'
        qty_str = str(int(pos['size'])) if pos['size'] == int(pos['size']) else str(pos['size'])

        close_result = _rt._api_call('POST', '/v5/order/create', {
            'category': 'linear',
            'symbol': symbol,
            'side': close_side,
            'orderType': 'Market',
            'qty': qty_str,
            'positionIdx': pos['positionIdx'],
            'timeInForce': 'IOC',
            'reduceOnly': True,
        })

        if close_result.get('retCode') != 0:
            return _rt._error(self, 'Close failed',
                          close_result.get('retMsg', 'Unknown error'), 400)

        order_id = close_result.get('result', {}).get('orderId', 'unknown')

        # ── Алерт о закрытии ──
        pnl = round((pos['mark'] - pos['entry']) * pos['size'] * (1 if pos['side'] == 'Buy' else -1), 2)
        # -- Фаза 5.3: запись исхода в A/B тест --
        try:
            from .ab_test import record_outcome_for_symbol
            record_outcome_for_symbol(symbol, 'MANUAL', pos['mark'], pnl)
        except Exception as e:
            log_event(f'⚠️ rpc: A/B test outcome record: {type(e).__name__}: {e}')
        direction = '📈 LONG' if pos['side'] == 'Buy' else '📉 SHORT'
        entry_str = str(pos['entry'])
        mark_str = str(pos['mark'])
        add_alert('TP', f'{direction} {symbol}: закрыт, PnL=${pnl}, вход={entry_str}, выход={mark_str}')

        return _rt._json_response(self, {
            'status': 'ok',
            'symbol': symbol,
            'closed_side': pos['side'],
            'size': pos['size'],
            'entry': pos['entry'],
            'mark': pos['mark'],
            'close_side': close_side,
            'order_id': order_id,
        })


    def _handle_move_sl(self, body: dict):
        """POST /move_sl — передвинуть стоп-лосс."""
        symbol = body.get('symbol', '').strip().upper()
        if not symbol or not symbol.endswith('USDT'):
            return _rt._error(self, 'Invalid symbol', 'symbol must be like XRPUSDT', 400)

        new_sl = body.get('stop_loss')
        if new_sl is None:
            return _rt._error(self, 'Invalid stop_loss', 'stop_loss is required', 400)
        try:
            new_sl_float = float(new_sl)
        except (ValueError, TypeError):
            return _rt._error(self, 'Invalid stop_loss', 'Must be a valid number', 400)
        if new_sl_float <= 0:
            return _rt._error(self, 'Invalid stop_loss', 'Must be > 0', 400)
        new_sl = new_sl_float  # дальше используем float

        pos = _rt._get_position(symbol)
        if not pos:
            return _rt._error(self, 'No position',
                          f'No open position for {symbol}', 404)

        old_sl = pos.get('stopLoss', 'none')
        result = _rt._api_call('POST', '/v5/position/trading-stop', {
            'category': 'linear',
            'symbol': symbol,
            'positionIdx': pos.get('positionIdx', 0),
            'stopLoss': str(new_sl),
            'slTriggerBy': 'MarkPrice',
            'tpslMode': 'Full',
        })

        if result is None:
            return _rt._error(self, 'SL update failed', 'API call returned no response', 502)
        if result.get('retCode') == 0:
            add_alert('SL', f'{symbol}: SL {old_sl} → {new_sl}')
            return _rt._json_response(self, {
                'status': 'ok',
                'symbol': symbol,
                'old_sl': old_sl,
                'new_sl': new_sl,
            })
        else:
            return _rt._error(self, 'SL update failed',
                          result.get('retMsg', 'Unknown'), 400)


    def _handle_set_tp(self, body: dict):
        """POST /set-tp — установить Take Profit для позиции."""
        symbol = body.get('symbol', '')
        tp_price = float(body.get('tp_price', 0))
        if not symbol or tp_price <= 0:
            _rt._json_response(self, {'success': False, 'error': 'symbol and tp_price required'}, 400)
            return

        # Fetch current position
        from .main_async import get_positions
        positions = get_positions() if callable(get_positions) else {}
        pos = positions.get(symbol)
        if not pos:
            _rt._json_response(self, {'success': False, 'error': f'No position for {symbol}'}, 404)
            return

        side = pos.get('side', 'Buy')
        idx = pos.get('positionIdx', 0)
        qty = float(pos.get('size', 0))
        if qty <= 0:
            _rt._json_response(self, {'success': False, 'error': 'Position has 0 size'}, 400)
            return

        try:
            from .api import place_take_profit
            place_take_profit(symbol, idx, side, qty, tp_price)
            _rt._json_response(self, {
                'success': True,
                'symbol': symbol,
                'tp_price': tp_price,
                'side': side,
            })
        except Exception as e:
            _rt._json_response(self, {'success': False, 'error': str(e)}, 500)


    def _handle_emergency_close(self):
        """Emergency close: MARKET close ALL positions. Use: POST /emergency_close"""
        try:
            from .api import fetch_positions
            from .risk_manager import emergency_close_all
            positions = fetch_positions()
            if not positions:
                _rt._json_response(self, {"status": "ok", "closed": 0, "message": "No open positions"})
                return
            result = emergency_close_all("MANUAL via RPC /emergency_close", positions)
            _rt._json_response(self, {"status": "ok", **result})
        except Exception as e:
            _rt._json_response(self, {"status": "error", "message": str(e)}, 500)


    def _handle_kill_switch(self):
        """Kill switch: MARKET close ALL + pause bot. Use: POST /kill_switch"""
        from .rpc import rpc_state
        rpc_state['paused'] = True
        rpc_state['paused_at'] = time.time()
        rpc_state['paused_reason'] = 'kill_switch activated'
        self._handle_emergency_close()

