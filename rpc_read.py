"""RpcReadMixin: часть HTTP-API bybit-ws (распил rpc.py).

Тела методов перенесены вербатим из монолита; MRO собирается в rpc.RPCHandler."""

import json
import time

from . import rpc_transport as _rt
from .alerts import log_event
from .rpc_state import rpc_state
from .state_db import db as _db


class RpcReadMixin:
    """Read-only эндпоинты HTTP-API: состояние, позиции, ордера, метрики, риск, сигналы, конфиг."""
    def _handle_index(self):
        _rt._json_response(self, {
            "service": "bybit-ws-rpc",
            "api_version": _rt.API_VERSION,
            "endpoints": [
                "/rpc/all", "/rpc/positions", "/rpc/orders",
                "/rpc/health", "/rpc/trades", "/rpc/alerts", "/rpc/metrics", "/rpc/risk",
                "/rpc/signals", "/rpc/config", "/rpc/paths", "/rpc/ab_test_report", "/rpc/ab_status",
                "/rpc/risk_full", "/rpc/circuit_breaker", "/rpc/onchain",
                "/health", "/positions", "/orders", "/metrics", "/risk", "/signals", "/config",
                "POST /scan", "POST /enter", "POST /close", "POST /calc_qty", "POST /move_sl", "POST /reset-token",
                "POST /reload-config", "POST /pause", "POST /resume", "POST /logs",
            ]
        })


    def _handle_paths(self):
        """GET /rpc/paths — все пути установки bybit-ws для внешних агентов."""
        import os
        paths = {
            "state_db": os.path.expanduser("~/.local/share/bybit-ws/state.db"),
            "events_log": os.path.expanduser("~/.local/share/bybit-ws/events.log"),
            "alerts_log": os.path.expanduser("~/.local/share/bybit-ws/alerts.log"),
            "rpc_port": 8766,
            "rpc_host": "127.0.0.1",
            "repo": os.path.expanduser("~/bybit-ws"),
            "config_file": os.path.expanduser("~/.config/bybit-ws/config.yaml"),
            "service": "bybit-ws",
            "restart_command": "systemctl --user restart bybit-ws",
            "deploy_command": "bash ~/bybit-ws/deploy.sh",
            "venv": os.path.expanduser("~/bybit-ws/.venv"),
        }
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(paths, indent=2).encode())


    def _handle_all(self):
        """Все данные одним запросом — для дашборда (из SQLite SSOT)."""
        # Позиции из SQLite (SSOT), алерты/метрики из JSON (backup)
        positions_db = _db.get_positions()
        positions_raw = positions_db if positions_db else _rt._load_json(_rt.DATA_DIR / "positions.json")
        orders_raw = _rt._load_json(_rt.DATA_DIR / "orders.json")
        metrics = _rt._load_json(_rt.DATA_DIR / "metrics.json")

        positions = []
        if isinstance(positions_raw, dict):
            for sym, p in positions_raw.items():
                if isinstance(p, dict):
                    p = dict(p)
                    p["symbol"] = sym
                positions.append(p)

        orders = []
        if isinstance(orders_raw, dict):
            for oid, o in orders_raw.items():
                if isinstance(o, dict):
                    o = dict(o)
                    if "symbol" not in o:
                        o["symbol"] = oid.split("_")[0] if "_" in oid else "???"
                orders.append(o)

        alerts = []
        af = _rt.DATA_DIR / "new_alerts.txt"
        if af.exists():
            for line in _rt._read_file(af).split("\n"):
                line = line.strip()
                if line:
                    atype = "info"
                    if any(c in line for c in ["🛑", "⚠️", "🚀", "💸"]):
                        atype = "stop"
                    elif any(c in line for c in ["📌", "📈", "📉"]):
                        atype = "entry"
                    elif "🎯" in line:
                        atype = "tp"
                    alerts.append({"type": atype, "msg": line})

        trades = []
        tf = _rt.DATA_DIR / "trades.jsonl"
        if tf.exists():
            with open(tf) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            trades.append(json.loads(line))
                        except Exception as e:
                            import logging
                            logging.getLogger('bybit.rpc').warning(f'trade parse: {e}')

        _rt._json_response(self, {
            "positions": positions,
            "orders": orders,
            "alerts": alerts,
            "metrics": metrics,
            "trades": trades,
            "monitor": {
                "alive": rpc_state["alive"],
                "uptime": int(time.time() - rpc_state["started_at"]),
                "cycle_count": rpc_state["cycle_count"],
                "paused": rpc_state["paused"],
            },
        })


    def _handle_positions(self):
        positions_db = _db.get_positions()
        positions = positions_db if positions_db else _rt._load_json(_rt.DATA_DIR / "positions.json")
        result = []
        if isinstance(positions, dict):
            for sym, p in positions.items():
                if isinstance(p, dict):
                    p = dict(p)
                    p["symbol"] = sym
                result.append(p)
        result = _rt._enrich_positions_with_bb(result)
        _rt._json_response(self, result)


    def _handle_orders(self):
        orders_raw = _rt._load_json(_rt.DATA_DIR / "orders.json")
        result = []
        if isinstance(orders_raw, dict):
            for oid, o in orders_raw.items():
                if isinstance(o, dict):
                    o = dict(o)
                    if "symbol" not in o:
                        o["symbol"] = oid.split("_")[0] if "_" in oid else "???"
                result.append(o)
        _rt._json_response(self, result)


    def _handle_balance(self):
        """GET /balance — стоимость счёта (USD) для linear фьючерсов.

        Уровень СЧЁТА, не монеты USDT: в UTA USDT-баланс отрицательный, когда
        средства в других монетах (30.10.2026: coin −5.58 при equity $500).
        """
        try:
            data = _rt._bybit_api('GET', '/v5/account/wallet-balance?accountType=UNIFIED')
            if data.get('retCode') != 0:
                return _rt._error(self, 'Balance API error', data.get('retMsg', ''), 502)
            acc = (data.get('result', {}).get('list') or [{}])[0]
            balance = float(acc.get('totalWalletBalance') or 0)
            available = float(acc.get('totalAvailableBalance') or 0)
            equity = float(acc.get('totalEquity') or balance)
            _rt._json_response(self, {
                'asset': 'USD',
                'balance': round(balance, 2),
                'available': round(available, 2),
                'equity': round(equity, 2),
            })
        except Exception as e:
            _rt._error(self, 'Balance fetch failed', str(e), 500)


    def _handle_health(self):
        alive = False
        hf = _rt.DATA_DIR / "health.txt"
        if hf.exists():
            try:
                alive = time.time() - float(_rt._read_file(hf)) < 180
            except Exception as e:
                import logging
                logging.getLogger('bybit.rpc').warning(f'health parse: {e}')

        # Торговая готовность (#6): пауза или circuit breaker → новые входы запрещены.
        # Импорт локальный: rpc тянет risk_manager лениво, как и остальные хендлеры.
        try:
            from .risk_manager import is_circuit_breaker_active
            cb_active = bool(is_circuit_breaker_active())
        except Exception:
            cb_active = False

        _rt._json_response(self, {
            "status": "alive" if alive else "stale",
            "alive": alive,
            "uptime": int(time.time() - rpc_state["started_at"]),
            "cycle_count": rpc_state["cycle_count"],
            "last_cycle": rpc_state["last_cycle"],
            "cycle_duration": rpc_state["cycle_duration"],
            "paused": rpc_state["paused"],
            "circuit_breaker_active": cb_active,
            "trading_ready": not rpc_state["paused"] and not cb_active,
        })


    def _handle_dashboard(self):
        """Serve the web dashboard HTML."""
        import os as _os
        dash_file = _os.path.join(_os.path.dirname(_os.path.dirname(__file__)), "web", "dashboard.html")
        if not _os.path.exists(dash_file):
            _rt._error(self, "Not found", "Dashboard file missing", 404)
            return
        with open(dash_file) as f:
            html = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(html.encode())


    def _handle_trades(self):
        trades = []
        tf = _rt.DATA_DIR / "trades.jsonl"
        if tf.exists():
            with open(tf) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            trades.append(json.loads(line))
                        except Exception as e:
                            import logging
                            logging.getLogger('bybit.rpc').warning(f'trade parse: {e}')

        limit = 100
        if "?limit=" in self.path:
            try:
                limit = int(self.path.split("limit=")[1].split("&")[0])
            except Exception as e:
                import logging
                logging.getLogger('bybit.rpc').warning(f'limit parse: {e}')

        _rt._json_response(self, trades[-limit:])


    def _handle_alerts(self):
        alerts = []
        af = _rt.DATA_DIR / "new_alerts.txt"
        if af.exists():
            for line in _rt._read_file(af).split("\n"):
                line = line.strip()
                if line:
                    alerts.append({"msg": line})
        _rt._json_response(self, alerts[-30:])


    def _handle_metrics(self):
        metrics = _rt._load_json(_rt.DATA_DIR / "metrics.json")
        _rt._json_response(self, metrics)


    def _handle_metrics_prometheus(self):
        """GET /metrics — Prometheus-совместимый текстовый формат."""
        lines = []
        # Позиции
        positions = _db.get_positions() or _rt._load_json(_rt.DATA_DIR / "positions.json")
        if isinstance(positions, dict):
            longs = sum(1 for p in positions.values() if p.get('side') == 'Buy')
            shorts = sum(1 for p in positions.values() if p.get('side') == 'Sell')
            total_upnl = sum(float(p.get('upnl', 0)) for p in positions.values())
            lines.append('# HELP bybit_ws_active_positions Current open positions')
            lines.append('# TYPE bybit_ws_active_positions gauge')
            lines.append(f'bybit_ws_active_positions{{side="long"}} {longs}')
            lines.append(f'bybit_ws_active_positions{{side="short"}} {shorts}')
            lines.append('# HELP bybit_ws_unrealized_pnl Unrealized PnL')
            lines.append('# TYPE bybit_ws_unrealized_pnl gauge')
            lines.append(f'bybit_ws_unrealized_pnl {total_upnl:.2f}')

        # Health
        lines.append('# HELP bybit_ws_uptime_seconds Monitor uptime')
        lines.append('# TYPE bybit_ws_uptime_seconds gauge')
        lines.append(f'bybit_ws_uptime_seconds {int(time.time() - rpc_state["started_at"])}')
        lines.append('# HELP bybit_ws_cycle_duration_seconds Last cycle duration')
        lines.append('# TYPE bybit_ws_cycle_duration_seconds gauge')
        lines.append(f'bybit_ws_cycle_duration_seconds {rpc_state["cycle_duration"]:.3f}')
        lines.append('# HELP bybit_ws_cycle_count Total cycles')
        lines.append('# TYPE bybit_ws_cycle_count counter')
        lines.append(f'bybit_ws_cycle_count {rpc_state["cycle_count"]}')

        # ── Entry Judge (LLM-вето): счётчики «с запуска» ──
        try:
            try:
                from .entry_judge import judge_stats
            except ImportError:
                from entry_judge import judge_stats
            js = judge_stats()
        except Exception:
            js = {}
        if js:
            lines.append('# HELP bybit_ws_judge_calls Entry judge invocations (post-skip)')
            lines.append('# TYPE bybit_ws_judge_calls counter')
            lines.append(f'bybit_ws_judge_calls {js.get("calls", 0)}')
            lines.append('# HELP bybit_ws_judge_verdicts_total Judge verdicts by verdict')
            lines.append('# TYPE bybit_ws_judge_verdicts_total counter')
            lines.append(f'bybit_ws_judge_verdicts_total{{verdict="pass"}} {js.get("pass", 0)}')
            lines.append(f'bybit_ws_judge_verdicts_total{{verdict="revise"}} {js.get("revise", 0)}')
            lines.append('# HELP bybit_ws_judge_errors_total Judge script errors and junk output')
            lines.append('# TYPE bybit_ws_judge_errors_total counter')
            lines.append(f'bybit_ws_judge_errors_total {js.get("errors", 0)}')
            lines.append('# HELP bybit_ws_judge_timeouts_total Judge timeouts')
            lines.append('# TYPE bybit_ws_judge_timeouts_total counter')
            lines.append(f'bybit_ws_judge_timeouts_total {js.get("timeouts", 0)}')
            lines.append('# HELP bybit_ws_judge_breaker_hits_total Times circuit breaker was open')
            lines.append('# TYPE bybit_ws_judge_breaker_hits_total counter')
            lines.append(f'bybit_ws_judge_breaker_hits_total {js.get("breaker_hits", 0)}')
            lines.append('# HELP bybit_ws_judge_fallback_open_total Degraded-mode entries (fail-open)')
            lines.append('# TYPE bybit_ws_judge_fallback_open_total counter')
            lines.append(f'bybit_ws_judge_fallback_open_total {js.get("fallback_open", 0)}')
            lines.append('# HELP bybit_ws_judge_cache_hits_total Verdict cache hits')
            lines.append('# TYPE bybit_ws_judge_cache_hits_total counter')
            lines.append(f'bybit_ws_judge_cache_hits_total {js.get("cache_hits", 0)}')
            lines.append('# HELP bybit_ws_judge_last_latency_ms Last judge call latency')
            lines.append('# TYPE bybit_ws_judge_last_latency_ms gauge')
            lines.append(f'bybit_ws_judge_last_latency_ms {js.get("last_latency_ms", 0.0)}')

        # Daily PnL
        metrics = _rt._load_json(_rt.DATA_DIR / "metrics.json")
        today_key = None
        import datetime
        for k in sorted(metrics.keys(), reverse=True):
            if k.startswith("20") and len(k) >= 8:
                try:
                    d = datetime.datetime.strptime(k[:10], "%Y-%m-%d")  # noqa: DTZ007 — дата
                    if d.date() == datetime.datetime.now(datetime.UTC).date():
                        today_key = k
                        break
                except Exception as e:
                    log_event(f'⚠️ rpc: metrics date key parse (daily pnl): {type(e).__name__}: {e}')
        daily_pnl = metrics.get(today_key, {}).get("pnl_total", 0) if today_key else 0
        lines.append('# HELP bybit_ws_daily_pnl Daily realized PnL')
        lines.append('# TYPE bybit_ws_daily_pnl gauge')
        lines.append(f'bybit_ws_daily_pnl {daily_pnl:.2f}')

        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(('\n'.join(lines) + '\n').encode())


    def _handle_risk(self):
        """GET /rpc/risk — risk limits and current usage."""
        metrics = _rt._load_json(_rt.DATA_DIR / "metrics.json")
        positions = _rt._load_json(_rt.DATA_DIR / "positions.json")

        risk_cfg = _rt._risk_limits()
        max_daily_loss = risk_cfg.get("max_daily_loss", 50)
        max_total_margin = risk_cfg.get("max_total_margin", 300)

        last_trade_date = None
        for date_key, entry in sorted(metrics.items(), reverse=True):
            if date_key.startswith("20") and len(date_key) >= 8:
                try:
                    import datetime
                    d = datetime.datetime.strptime(date_key[:10], "%Y-%m-%d")  # noqa: DTZ007 — дата
                    if d.date() == datetime.datetime.now(datetime.UTC).date():
                        last_trade_date = date_key
                        break
                except Exception as e:
                    log_event(f'⚠️ rpc: metrics date key parse (daily loss): {type(e).__name__}: {e}')

        daily_loss = metrics.get(last_trade_date, {}).get("pnl_total", 0) if last_trade_date else 0
        # Добавляем unrealized PnL из positions.json
        unrealized = sum(float(p.get("upnl", 0) or 0) for p in positions.values()) if positions else 0
        daily_loss = round(daily_loss + unrealized, 2)
        total_margin = sum(float(p.get("margin", 0) or p.get("positionIM", 0)) for p in positions.values())
        position_count = len(positions)

        blocked = daily_loss <= -max_daily_loss or total_margin >= max_total_margin
        reasons = []
        if daily_loss <= -max_daily_loss:
            reasons.append(f"daily_loss (${abs(daily_loss):.2f}) >= max_daily_loss (${max_daily_loss})")
        if total_margin >= max_total_margin:
            reasons.append(f"total_margin (${total_margin:.2f}) >= max_total_margin (${max_total_margin})")

        _rt._json_response(self, {
            "blocked": blocked,
            "reasons": reasons,
            "daily_loss": round(daily_loss, 2),
            "max_daily_loss": max_daily_loss,
            "total_margin": round(total_margin, 2),
            "max_total_margin": max_total_margin,
            "position_count": position_count,
            "remaining_daily_loss": round(max_daily_loss - abs(daily_loss), 2),
            "remaining_margin": round(max_total_margin - total_margin, 2),
        })


    def _handle_risk_full(self):
        """GET /rpc/risk_full — полный отчёт risk-менеджера:
        daily PnL, маржа, корреляции, circuit_breaker, max_positions."""
        try:
            from .risk_manager import get_risk_full
            report = get_risk_full()
            _rt._json_response(self, report)
        except Exception as e:
            _rt._error(self, 'Risk full error', str(e), 500)


    def _handle_signals(self):
        """GET /rpc/signals — сигналы из BB% позиций (мгновенно, без API)."""
        result = {"long": [], "short": []}

        try:
            positions_db = _db.get_positions()
            positions = positions_db if positions_db else _rt._load_json(_rt.DATA_DIR / "positions.json")
            if not isinstance(positions, dict):
                positions = {}

            enriched = []
            for sym, p in positions.items():
                if not isinstance(p, dict):
                    continue
                p = dict(p)
                p["symbol"] = sym
                enriched.append(p)

            enriched = _rt._enrich_positions_with_bb(enriched)

            for p in enriched:
                sym = p.get("symbol", "")
                side = p.get("side", "")
                bb_pct = p.get("bb_pct")
                rsi = p.get("bb_rsi")
                mark = p.get("mark")
                entry = p.get("entry")

                if bb_pct is None:
                    continue

                try:
                    bb_pct = float(bb_pct)
                    rsi = float(rsi) if rsi else None
                    mark = float(mark) if mark else 0
                    entry = float(entry) if entry else 0
                except (ValueError, TypeError):
                    continue

                signal = {
                    "symbol": sym,
                    "side": side,
                    "bb_pct": round(bb_pct, 1),
                    "rsi": round(rsi, 0) if rsi else None,
                    "mark": mark,
                    "entry": entry,
                }

                if side == "Buy" and bb_pct < 35:
                    score = round(max(0, (35 - bb_pct) * 0.3 + max(0, 40 - (rsi or 50)) * 0.1, 1))
                    signal["score"] = score
                    signal["signal"] = "LONG"
                    result["long"].append(signal)
                elif side == "Sell" and bb_pct > 65:
                    score = round(max(0, (bb_pct - 65) * 0.3 + max(0, (rsi or 50) - 60) * 0.1, 1))
                    signal["score"] = score
                    signal["signal"] = "SHORT"
                    result["short"].append(signal)

            result["long"].sort(key=lambda s: s["score"], reverse=True)
            result["short"].sort(key=lambda s: s["score"], reverse=True)

        except Exception as e:
            import logging
            logging.getLogger('bybit.rpc').warning(f'Signals error: {e}')

        _rt._json_response(self, result)


    def _handle_symbol_stats(self):
        """GET /rpc/symbol_stats — per-symbol PnL из trade_history."""
        import sqlite3
        db_path = _rt.DATA_DIR / "state.db"
        if not db_path.exists():
            _rt._json_response(self, {"error": "no database"})
            return
        db = sqlite3.connect(str(db_path))
        cur = db.cursor()
        cur.execute("""
            SELECT symbol,
                   count(*) as cnt,
                   round(sum(pnl),2) as total_pnl,
                   round(avg(pnl),2) as avg_pnl,
                   round(sum(case when pnl>0 then 1 else 0 end)*100.0/count(*),1) as win_rate
            FROM trade_history
            GROUP BY symbol HAVING cnt>=2
            ORDER BY total_pnl DESC
        """)
        rows = []
        for row in cur.fetchall():
            rows.append({
                "symbol": row[0], "trades": row[1], "total_pnl": row[2],
                "avg_pnl": row[3], "win_rate": row[4]
            })
        db.close()
        _rt._json_response(self, {"symbols": rows})


    def _handle_get_config(self):
        """GET /rpc/config — текущая конфигурация без секретов."""
        try:
            from .config import get_config
            cfg = get_config()
            # Удаляем секреты
            safe = dict(cfg)
            if 'api' in safe:
                safe['api'] = dict(safe['api'])
                safe['api'].pop('key', None)
                safe['api'].pop('secret', None)
            if 'rpc' in safe and 'auth_token' in safe['rpc']:
                safe['rpc'] = dict(safe['rpc'])
                safe['rpc']['auth_token'] = '***' if safe['rpc']['auth_token'] else ''
            _rt._json_response(self, safe)
        except Exception as e:
            _rt._error(self, 'Config read error', str(e), 500)


    def _handle_analyze_history(self):
        """GET /rpc/analyze_history — анализ торговой истории (Trade Journal)."""
        try:
            from .journal.adapter import load_from_sqlite
            result = load_from_sqlite()
            _rt._json_response(self, result)
        except Exception as e:
            _rt._error(self, 'Journal analysis error', str(e), 500)


    def _handle_ab_test_report(self):
        """GET /rpc/ab_test_report — отчёт A/B-тестирования ML Gate."""
        try:
            from .ab_test import get_report as _ab_report
            report = _ab_report()
            _rt._json_response(self, report)
        except Exception as e:
            _rt._error(self, 'AB test error', str(e), 500)


    def _handle_ab_status(self):
        """GET /rpc/ab_status — текущий статус A/B тестов стратегий."""
        try:
            from .ab_test import get_status as _ab_status
            status = _ab_status()
            _rt._json_response(self, status)
        except Exception as e:
            _rt._error(self, 'AB status error', str(e), 500)


    def _handle_onchain(self):
        """GET /rpc/onchain — последний снимок ончейн-метрик (onchain.json)."""
        import json
        path = _rt.DATA_DIR / "onchain.json"
        if not path.exists():
            _rt._json_response(self, {"ok": False, "reason": "no data"})
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            log_event(f"⚠️ rpc onchain read: {type(e).__name__}: {e}")
            _rt._json_response(self, {"ok": False, "reason": "bad json"})
            return
        _rt._json_response(self, data)
