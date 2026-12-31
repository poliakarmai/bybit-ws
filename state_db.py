"""StateDB — SQLite-хранилище для bybit-ws.

Замена 15 JSON-файлов на одну транзакционную базу.
WAL-режим: читатели не блокируют писателей.

Схема:
  trade_history   — аудит сделок (PnL, комиссии, стратегия)
  positions       — кэш открытых позиций
  short_state     — состояние автошорта
  pump_state      — трекинг пампов
  x10_limits      — дневной лимит x10 убытков
  x10_positions   — трекинг x10 позиций
  cooldowns        — кулдауны (SL/TP/входы)
  alert_dedup      — дедупликация алертов

Использование:
    from .state_db import db
    db.save_short_state(sym, {...})
    data = db.get_short_state(sym)
"""

import json
import os
import sqlite3
import threading
import time
from datetime import UTC, datetime

DATA_DIR = os.path.expanduser('~/.local/share/bybit-ws')
DB_PATH = os.path.join(DATA_DIR, 'state.db')

SCHEMA = """
CREATE TABLE IF NOT EXISTS trade_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    strategy TEXT,
    entry_price REAL,
    exit_price REAL,
    size REAL,
    pnl REAL,
    fees REAL DEFAULT 0,
    entry_at INTEGER,
    closed_at INTEGER,
    bb_pct REAL,
    rsi REAL,
    entry_reason TEXT,
    dca_count INTEGER DEFAULT 0,
    partial_tp_count INTEGER DEFAULT 0,
    exit_reason TEXT,
    hold_hours REAL,
    manual INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_trade_symbol ON trade_history(symbol);
CREATE INDEX IF NOT EXISTS idx_trade_closed ON trade_history(closed_at);

CREATE TABLE IF NOT EXISTS positions (
    symbol TEXT PRIMARY KEY,
    side TEXT,
    entry REAL,
    mark REAL,
    size REAL,
    leverage REAL,
    stop_loss REAL,
    take_profit REAL,
    position_idx INTEGER DEFAULT 0,
    upnl REAL DEFAULT 0,
    liq_price REAL,
    updated_at INTEGER
);

CREATE TABLE IF NOT EXISTS short_state (
    symbol TEXT PRIMARY KEY,
    last_short_ts INTEGER,
    entry_price REAL,
    qty REAL,
    bb_pct REAL,
    is_junk INTEGER DEFAULT 0,
    dca_level INTEGER DEFAULT 0,
    state_json TEXT
);

CREATE TABLE IF NOT EXISTS pump_state (
    symbol TEXT PRIMARY KEY,
    first_seen_ts INTEGER,
    peak_price REAL,
    alerts_json TEXT,
    daily_pump INTEGER DEFAULT 0,
    weekly_pump INTEGER DEFAULT 0,
    short_entry_ts INTEGER,
    manual INTEGER DEFAULT 0,
    state_json TEXT
);

CREATE TABLE IF NOT EXISTS x10_limits (
    date TEXT NOT NULL,
    strategy TEXT NOT NULL,
    losses INTEGER DEFAULT 0,
    pnl REAL DEFAULT 0,
    stopped_at INTEGER,
    PRIMARY KEY (date, strategy)
);

CREATE TABLE IF NOT EXISTS x10_positions (
    symbol TEXT PRIMARY KEY,
    strategy TEXT,
    entry_price REAL,
    size REAL,
    opened_at INTEGER,
    state_json TEXT
);

CREATE TABLE IF NOT EXISTS cooldowns (
    key TEXT PRIMARY KEY,
    until INTEGER
);

CREATE TABLE IF NOT EXISTS alert_dedup (
    key TEXT PRIMARY KEY,
    last_at INTEGER
);

-- Config/state table for key-value storage
CREATE TABLE IF NOT EXISTS kv_store (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS risk_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL,
    symbol TEXT,
    "check" TEXT,
    passed INTEGER,
    reason TEXT,
    margin REAL,
    equity REAL
);
CREATE TABLE IF NOT EXISTS counterfactual_entries (
    symbol TEXT,
    side TEXT,
    score INTEGER,
    bb_pos REAL,
    entry_price REAL,
    confidence REAL,
    issues TEXT,
    ts INTEGER
);
"""


_NOW = object()  # sentinel для closed_at: не передан → «сейчас», передан None → ещё открыта


class StateDB:
    """Thread-safe SQLite database for bybit-ws state."""

    def __init__(self, path=None):
        self.path = path or DB_PATH
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._conn = None
        # ponytail: один глобальный RLock на все writes (asyncio-цикл + RPC-поток);
        # per-thread lock, если throughput станет узким местом.
        # RLock, а не Lock: conn ленивый, первый write берёт lock и для init.
        self._lock = threading.RLock()

    @property
    def conn(self):
        """Ленивое подключение. Соединение одно на процесс (check_same_thread=False),
        писатели из разных потоков сериализуются self._lock в write-методах."""
        if self._conn is None:
            with self._lock:
                if self._conn is None:
                    self._conn = sqlite3.connect(self.path, check_same_thread=False)
                    self._conn.execute("PRAGMA journal_mode=WAL")
                    self._conn.execute("PRAGMA synchronous=NORMAL")
                    self._conn.execute("PRAGMA busy_timeout=5000")
                    self._conn.executescript(SCHEMA)
                    self._migrate()
                    self._conn.commit()
        return self._conn

    def _migrate(self):
        """Добавить колонки manual/leverage/external_id в существующую БД (migration)."""
        cols = [d[1] for d in self.conn.execute("PRAGMA table_info(trade_history)")]
        if 'manual' not in cols:
            self.conn.execute("ALTER TABLE trade_history ADD COLUMN manual INTEGER DEFAULT 0")
        if 'leverage' not in cols:
            self.conn.execute("ALTER TABLE trade_history ADD COLUMN leverage INTEGER")
        if 'external_id' not in cols:
            self.conn.execute("ALTER TABLE trade_history ADD COLUMN external_id TEXT")
        # Снимок входа (01.11.2026): что было в момент входа, а не при закрытии.
        # Заполняется из entry_diag при закрытии позиции (см. add_trade в _import_bybit_trades).
        for _col, _typ in (('score', 'REAL'), ('regime', 'TEXT'),
                           ('funding', 'REAL'), ('confluence', 'INTEGER')):
            if _col not in cols:
                self.conn.execute(f"ALTER TABLE trade_history ADD COLUMN {_col} {_typ}")
        # Аудит #20: external_id должен быть уникальным, но ALTER TABLE не умеет
        # ADD CONSTRAINT — только частичный UNIQUE-индекс (NULL = старые записи,
        # их не блокируем). Сначала чистим дубли, иначе CREATE INDEX упадёт.
        dup_ids = [r[0] for r in self.conn.execute("""
            SELECT id FROM trade_history t
            WHERE external_id IS NOT NULL
              AND id > (SELECT MIN(id) FROM trade_history
                        WHERE external_id = t.external_id)""")]
        if dup_ids:
            self.conn.execute(
                f"DELETE FROM trade_history WHERE id IN ({','.join('?' * len(dup_ids))})",
                dup_ids)
            print(f"[state_db] migration #20: удалено дублей external_id: {len(dup_ids)}")
        self.conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_trade_history_external_id
            ON trade_history(external_id) WHERE external_id IS NOT NULL""")
        # Фандинг (отдельный денежный поток, не входит в closedPnl).
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS funding_log (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              symbol TEXT NOT NULL,
              cash_flow REAL NOT NULL,      -- знак как у Bybit: минус = заплатили
              fee_rate REAL,
              ts INTEGER NOT NULL,          -- unix seconds
              external_id TEXT UNIQUE       -- transaction-log id, дедуп
            );
            CREATE INDEX IF NOT EXISTS idx_funding_ts ON funding_log(ts);
            CREATE INDEX IF NOT EXISTS idx_funding_sym ON funding_log(symbol, ts);
        """)

    # ── trade_history ─────────────────────────────────────────

    def _cols(self, table):
        """Получить имена колонок таблицы."""
        return [d[1] for d in self.conn.execute(f"PRAGMA table_info({table})")]

    def _row_dict(self, row, table):
        """Преобразовать строку в dict {col: value}."""
        cols = self._cols(table)
        return dict(zip(cols, row))

    def add_trade(self, symbol, side, strategy, entry_price, exit_price,
                  size, pnl, fees=0.0, entry_at=None, closed_at=_NOW,
                  bb_pct=None, rsi=None, entry_reason=None,
                  dca_count=0, partial_tp_count=0, exit_reason=None, hold_hours=None,
                  manual=0, leverage=None, external_id=None,
                  score=None, regime=None, funding=None, confluence=None):
        """Вставить строку в trade_history и сразу закоммитить её.

        Возвращает id вставленной строки (int из last_insert_rowid()), а не объект сделки.
        closed_at по умолчанию — сентинел _NOW: аргумент не передан → int(time.time()),
        явный None → NULL в БД, то есть позиция считается ещё открытой (по closed_at IS NULL
        её ищут inc_dca_for_symbol/inc_partial_tp_for_symbol). entry_at=None заменяется
        на текущее время, manual приводится к int, остальные поля пишутся как есть.
        Повторный external_id упирается в уникальный индекс idx_trade_history_external_id
        и даёт sqlite3.IntegrityError — здесь он не перехватывается. Запись идёт под self._lock.
        """
        with self._lock:
            self.conn.execute("""INSERT INTO trade_history
                (symbol, side, strategy, entry_price, exit_price, size, pnl, fees, entry_at, closed_at,
                 bb_pct, rsi, entry_reason, dca_count, partial_tp_count, exit_reason, hold_hours, manual,
                 leverage, external_id, score, regime, funding, confluence)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (symbol, side, strategy, entry_price, exit_price, size, pnl,
                 fees, entry_at or int(time.time()),
                 int(time.time()) if closed_at is _NOW else closed_at,
                 bb_pct, rsi, entry_reason, dca_count, partial_tp_count, exit_reason, hold_hours,
                 int(manual), leverage, external_id, score, regime, funding, confluence))
            self.conn.commit()
            return self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    def record_entry(self, symbol, side, strategy, entry_price, size,
                     bb_pct=None, rsi=None, entry_reason=None,
                     score=None, regime=None, funding=None, confluence=None):
        """Записать контекст входа (без exit_price/pnl — позиция открыта).

        closed_at=None уходит в БД как NULL: раньше `closed_at or now` превращал
        открытую позицию в «закрытую сейчас» — inc_dca/inc_partial_tp ищут
        closed_at IS NULL и никогда её не находили, а статистика дня считала
        незакрытую сделку закрытой.

        score/regime/funding/confluence пишутся С ПЕРВОГО ДНЯ (06.12.2026):
        раньше в record_entry уходили только bb_pct/rsi/entry_reason, а score/regime
        складывались отдельно в entry_diag kv — строка открытой позиции оставалась
        с NULL, и любой анализ «дискриминации скоринга» по trade_history слепнул.
        """
        return self.add_trade(
            symbol=symbol, side=side, strategy=strategy,
            entry_price=entry_price, exit_price=0, size=size, pnl=0,
            bb_pct=bb_pct, rsi=rsi, entry_reason=entry_reason,
            score=score, regime=regime, funding=funding, confluence=confluence,
            closed_at=None,  # ещё не закрыта
        )

    def update_trade_exit(self, trade_id, exit_price, pnl, exit_reason=None, hold_hours=None):
        """Обновить сделку при закрытии."""
        with self._lock:
            self.conn.execute("""UPDATE trade_history
                SET exit_price=?, pnl=?, exit_reason=?, hold_hours=?, closed_at=?
                WHERE id=?""",
                (exit_price, pnl, exit_reason, hold_hours, int(time.time()), trade_id))
            self.conn.commit()

    def find_open_trade(self, symbol, entry_side=None, entry_price=None, tol_pct=2.0):
        """Открытая строка входа (record_entry) по символу/стороне/цене.

        Нужна при импорте closed-pnl: Bybit иногда отдаёт запись закрытия с
        `createdTime ≈ updatedTime` (время входа потеряно), и тогда единственный
        достоверный источник времени входа — наша строка, записанная по факту
        филла. Сторона — сторона ВХОДА ('Buy' для LONG). Цена сверяется с
        допуском `tol_pct`; при нескольких кандидатах берётся ближайшая по цене,
        затем самая свежая. Возвращает dict-строку trade_history или None.
        """
        q = ("SELECT * FROM trade_history WHERE symbol=? AND closed_at IS NULL"
             + (" AND side=?" if entry_side else "")
             + " ORDER BY id DESC LIMIT 20")
        params = [symbol] + ([entry_side] if entry_side else [])
        rows = [self._row_dict(r, "trade_history")
                for r in self.conn.execute(q, params).fetchall()]
        if not rows:
            return None
        try:
            px = float(entry_price or 0)
        except (TypeError, ValueError):
            px = 0.0
        if px <= 0:
            return rows[0]
        def _dist(row):
            try:
                rp = float(row.get('entry_price') or 0)
            except (TypeError, ValueError):
                return float('inf')
            if rp <= 0:
                return float('inf')
            return abs(rp - px) / px * 100.0
        best = min(rows, key=_dist)
        return best if _dist(best) <= tol_pct else None

    def close_open_trade(self, trade_id, exit_price, pnl, size=None, fees=0.0,
                         exit_reason=None, hold_hours=None, closed_at=None,
                         external_id=None, leverage=None, manual=None, strategy=None):
        """Закрыть строку, созданную `record_entry`, вместо вставки дубля.

        Обновляет exit-поля открытой строки и ставит `closed_at` (момент
        закрытия из closed-pnl, а не «сейчас»). `size` перезаписывается, если
        передан: импорт видит фактический объём закрытия. `strategy`
        перезаписывается, только если передана непустая (атрибуция по префиксу
        orderLinkId точнее, чем имя, записанное при постановке лимитки).
        """
        sets = ["exit_price=?", "pnl=?", "fees=?", "exit_reason=?",
                "hold_hours=?", "closed_at=?"]
        params = [exit_price, pnl, fees, exit_reason, hold_hours,
                  int(closed_at if closed_at is not None else time.time())]
        if size is not None:
            sets.append("size=?")
            params.append(size)
        if external_id is not None:
            sets.append("external_id=?")
            params.append(external_id)
        if leverage is not None:
            sets.append("leverage=?")
            params.append(leverage)
        if manual is not None:
            sets.append("manual=?")
            params.append(int(manual))
        if strategy:
            sets.append("strategy=?")
            params.append(strategy)
        params.append(trade_id)
        with self._lock:
            self.conn.execute(
                f"UPDATE trade_history SET {', '.join(sets)} "
                "WHERE id=? AND closed_at IS NULL", params)
            self.conn.commit()

    def update_trade_dca(self, trade_id):
        """Инкрементировать счётчик DCA."""
        with self._lock:
            self.conn.execute(
                "UPDATE trade_history SET dca_count = dca_count + 1 WHERE id=?", (trade_id,))
            self.conn.commit()

    def update_trade_partial_tp(self, trade_id):
        """Инкрементировать счётчик partial TP."""
        with self._lock:
            self.conn.execute(
                "UPDATE trade_history SET partial_tp_count = partial_tp_count + 1 WHERE id=?", (trade_id,))
            self.conn.commit()

    def inc_dca_for_symbol(self, symbol):
        """Инкрементировать DCA для последней незакрытой сделки по символу."""
        with self._lock:
            self.conn.execute(
                # подзапрос вместо UPDATE..ORDER BY..LIMIT: тот требует сборки SQLite
                # с SQLITE_ENABLE_UPDATE_DELETE_LIMIT (в части сборок — syntax error,
                # а вызывающий код глотает исключение и счётчик молча не растёт)
                "UPDATE trade_history SET dca_count = dca_count + 1 WHERE id = ("
                "SELECT id FROM trade_history WHERE symbol=? AND closed_at IS NULL "
                "ORDER BY id DESC LIMIT 1)", (symbol,))
            self.conn.commit()

    def inc_partial_tp_for_symbol(self, symbol):
        """Инкрементировать partial TP для последней незакрытой сделки по символу."""
        with self._lock:
            self.conn.execute(
                # подзапрос вместо UPDATE..ORDER BY..LIMIT: тот требует сборки SQLite
                # с SQLITE_ENABLE_UPDATE_DELETE_LIMIT (в части сборок — syntax error,
                # а вызывающий код глотает исключение и счётчик молча не растёт)
                "UPDATE trade_history SET partial_tp_count = partial_tp_count + 1 WHERE id = ("
                "SELECT id FROM trade_history WHERE symbol=? AND closed_at IS NULL "
                "ORDER BY id DESC LIMIT 1)", (symbol,))
            self.conn.commit()

    def get_trades(self, symbol=None, since=None, limit=100):
        """Выбрать сделки из trade_history как список dict-ов (не sqlite3.Row).

        symbol фильтрует по точному совпадению, since — по closed_at > ?, поэтому открытые
        сделки с closed_at IS NULL под фильтр since не попадают. Сортировка closed_at DESC,
        к ней применяется limit (по умолчанию 100, верхней границы нет).
        Возвращает [] на пустой выборке; коммита не делает.
        """
        q = "SELECT * FROM trade_history WHERE 1=1"
        params = []
        if symbol:
            q += " AND symbol=?"
            params.append(symbol)
        if since:
            q += " AND closed_at > ?"
            params.append(since)
        q += " ORDER BY closed_at DESC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(q, params).fetchall()
        return [self._row_dict(r, "trade_history") for r in rows]

    def get_pnl_summary(self, since=None):
        """Суммарный PnL за период."""
        q = "SELECT SUM(pnl) as total_pnl, SUM(fees) as total_fees, COUNT(*) as trades FROM trade_history"
        params = []
        if since:
            q += " WHERE closed_at > ?"
            params.append(since)
        row = self.conn.execute(q, params).fetchone()
        return {'total_pnl': row[0] or 0, 'total_fees': row[1] or 0, 'trades': row[2] or 0}

    # ── positions ──────────────────────────────────────────────

    def save_positions(self, positions_dict):
        """Сохранить снепшот позиций (замена positions.json)."""
        with self._lock:
            now = int(time.time())
            with self.conn:
                self.conn.execute("DELETE FROM positions")
                for sym, p in positions_dict.items():
                    self.conn.execute("""INSERT OR REPLACE INTO positions
                        (symbol, side, entry, mark, size, leverage, stop_loss, take_profit,
                         position_idx, upnl, liq_price, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (sym, p.get('side'), p.get('entry'), p.get('mark'), p.get('size'),
                         p.get('leverage'), p.get('stopLoss'), p.get('takeProfit'),
                         p.get('positionIdx', 0), p.get('upnl', 0), p.get('liqPrice'), now))
                    # SL/TP «на память» для exit_reason: closed-pnl их отдаёт null,
                    # а снепшот позиции затирается при закрытии.
                    self.save_position_sltp(sym, p.get('side'), p.get('stopLoss'),
                                            p.get('takeProfit'), entry=p.get('entry'))

    def get_positions(self):
        """Получить все открытые позиции."""
        rows = self.conn.execute("SELECT * FROM positions").fetchall()
        return {r[0]: self._row_dict(r, "positions") for r in rows}

    # ── short_state ────────────────────────────────────────────

    def save_short_state(self, symbol, data):
        """Сохранить состояние автошорта (замена short_positions.json)."""
        with self._lock:
            self.conn.execute("""INSERT OR REPLACE INTO short_state
                (symbol, last_short_ts, entry_price, qty, bb_pct, is_junk, dca_level, state_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (symbol, data.get('last_short_ts'), data.get('entry_price'), data.get('qty'),
                 data.get('bb_pct'), int(data.get('is_junk', False)), data.get('dca_level', 0),
                 json.dumps(data)))
            self.conn.commit()

    def get_short_state(self, symbol=None):
        """Получить состояние автошорта для символа или все."""
        if symbol:
            row = self.conn.execute("SELECT * FROM short_state WHERE symbol=?", (symbol,)).fetchone()
            if not row:
                return None
            return self._row_dict(row, "short_state")
        rows = self.conn.execute("SELECT * FROM short_state").fetchall()
        return {r[0]: self._row_dict(r, "short_state") for r in rows}

    def get_all_short_state(self):
        """Получить все short_state как dict symbol→data (совместимость со старым API)."""
        result = {}
        for sym, data in self.get_short_state().items():
            result[sym] = data
        return result

    # ── pump_state ─────────────────────────────────────────────

    def save_pump_state(self, symbol, data):
        """Сохранить состояние пампа (замена pumps.json)."""
        with self._lock:
            self.conn.execute("""INSERT OR REPLACE INTO pump_state
                (symbol, first_seen_ts, peak_price, alerts_json, daily_pump, weekly_pump,
                 short_entry_ts, manual, state_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (symbol, data.get('first_seen_ts'), data.get('peak_price'),
                 json.dumps(data.get('alerts', [])),
                 int(data.get('daily_pump', False)), int(data.get('weekly_pump', False)),
                 data.get('short_entry_ts'), int(data.get('manual', False)),
                 json.dumps(data)))
            self.conn.commit()

    def get_pump_state(self, symbol=None):
        """Получить pump_state для символа или все."""
        if symbol:
            row = self.conn.execute("SELECT * FROM pump_state WHERE symbol=?", (symbol,)).fetchone()
            if not row:
                return {}
            data = self._row_dict(row, "pump_state")
            data['alerts'] = json.loads(data.get('alerts_json', '[]'))
            data['daily_pump'] = bool(data.get('daily_pump'))
            data['weekly_pump'] = bool(data.get('weekly_pump'))
            data['manual'] = bool(data.get('manual'))
            return {k: v for k, v in data.items() if v is not None}
        rows = self.conn.execute("SELECT * FROM pump_state").fetchall()
        result = {}
        for r in rows:
            data = self._row_dict(r, "pump_state")
            data['alerts'] = json.loads(data.get('alerts_json', '[]'))
            data['daily_pump'] = bool(data.get('daily_pump'))
            data['weekly_pump'] = bool(data.get('weekly_pump'))
            data['manual'] = bool(data.get('manual'))
            result[r[0]] = {k: v for k, v in data.items() if v is not None}
        return result

    def get_all_pump_state(self):
        """dict symbol→data (совместимость)."""
        return self.get_pump_state()

    # ── x10 ────────────────────────────────────────────────────

    def save_x10_limits(self, date, strategy, data):
        """Записать дневной лимит x10 в x10_limits и сразу закоммитить.

        Ключ строки — пара (date, strategy), поэтому INSERT OR REPLACE перезаписывает запись
        того же дня и стратегии целиком. Отсутствующие в data поля получают значения
        по умолчанию: losses=0, pnl=0, stopped_at=None.
        Счётчики не инкрементируются, а пишутся готовыми; возвращает None, запись под self._lock.
        """
        with self._lock:
            self.conn.execute("""INSERT OR REPLACE INTO x10_limits (date, strategy, losses, pnl, stopped_at)
                VALUES (?, ?, ?, ?, ?)""",
                (date, strategy, data.get('losses', 0), data.get('pnl', 0), data.get('stopped_at')))
            self.conn.commit()

    def get_x10_limits(self):
        """Прочитать все лимиты x10 как dict вида {"<date>:<strategy>": row_dict}.

        Ключ собирается склейкой date и strategy через двоеточие, при этом сам row_dict
        содержит и date, и strategy. На пустой таблице возвращает {}, значения не
        подменяются и не разбираются. Чтение идёт без self._lock, коммита не делает.
        """
        rows = self.conn.execute("SELECT * FROM x10_limits").fetchall()
        result = {}
        for r in rows:
            d = self._row_dict(r, "x10_limits")
            key = f"{d['date']}:{d['strategy']}"
            result[key] = d
        return result

    def save_x10_position(self, symbol, data):
        """Сохранить x10-позицию в x10_positions (INSERT OR REPLACE по symbol) и закоммитить.

        В колонки раскладываются strategy, entry_price, size, opened_at; если opened_at
        в data отсутствует — подставляется int(time.time()). Весь data целиком уходит
        в state_json через json.dumps, поэтому лишние ключи не теряются.
        Возвращает None, запись идёт под self._lock.
        """
        with self._lock:
            self.conn.execute("""INSERT OR REPLACE INTO x10_positions
                (symbol, strategy, entry_price, size, opened_at, state_json)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (symbol, data.get('strategy'), data.get('entry_price'), data.get('size'),
                 data.get('opened_at', int(time.time())), json.dumps(data)))
            self.conn.commit()

    def get_x10_positions(self):
        """Прочитать все x10-позиции как dict symbol → row_dict.

        state_json при чтении не парсится и остаётся исходной JSON-строкой — разбирать её
        должен вызывающий. На пустой таблице возвращает {}, коммита не делает.
        """
        rows = self.conn.execute("SELECT * FROM x10_positions").fetchall()
        return {r[0]: self._row_dict(r, "x10_positions") for r in rows}

    def remove_x10_position(self, symbol):
        """Удалить строку x10_positions по symbol и сразу закоммитить.

        Отсутствие такой позиции не ошибка: DELETE просто не трогает ни одной строки.
        Возвращает None; сколько строк удалено, наружу не сообщается.
        """
        with self._lock:
            self.conn.execute("DELETE FROM x10_positions WHERE symbol=?", (symbol,))
            self.conn.commit()

    # ── cooldowns ──────────────────────────────────────────────

    def set_cooldown(self, key, seconds):
        """Установить кулдаун на N секунд."""
        with self._lock:
            until = int(time.time()) + seconds
            self.conn.execute("INSERT OR REPLACE INTO cooldowns (key, until) VALUES (?, ?)", (key, until))
            self.conn.commit()

    def is_cooling_down(self, key):
        """Проверить, активен ли кулдаун."""
        row = self.conn.execute("SELECT until FROM cooldowns WHERE key=?", (key,)).fetchone()
        if not row:
            return False
        return time.time() < row[0]

    def get_cooldown_remaining(self, key):
        """Оставшееся время кулдауна (сек), 0 если не активен."""
        row = self.conn.execute("SELECT until FROM cooldowns WHERE key=?", (key,)).fetchone()
        if not row:
            return 0
        return max(0, row[0] - int(time.time()))

    def clear_cooldown(self, key):
        """Снять кулдаун: удалить строку с данным key из cooldowns и закоммитить.

        Если записи нет, DELETE ничего не меняет и исключения не будет. Возвращает None;
        другие кулдауны не затрагиваются — в отличие от clean_expired_cooldowns,
        который сносит все истёкшие разом.
        """
        with self._lock:
            self.conn.execute("DELETE FROM cooldowns WHERE key=?", (key,))
            self.conn.commit()

    def clean_expired_cooldowns(self):
        """Удалить истекшие кулдауны."""
        with self._lock:
            now = int(time.time())
            self.conn.execute("DELETE FROM cooldowns WHERE until < ?", (now,))
            self.conn.commit()

    # ── alert_dedup ────────────────────────────────────────────

    def should_alert(self, key, cooldown_seconds):
        """Проверить, можно ли отправить алерт. True = можно, False = дубликат."""
        with self._lock:
            row = self.conn.execute("SELECT last_at FROM alert_dedup WHERE key=?", (key,)).fetchone()
            now = int(time.time())
            if row and (now - row[0]) < cooldown_seconds:
                return False
            self.conn.execute("INSERT OR REPLACE INTO alert_dedup (key, last_at) VALUES (?, ?)", (key, now))
            self.conn.commit()
            return True

    def clean_old_alerts(self, max_age=86400):
        """Удалить старые записи дедупликации (>24ч)."""
        with self._lock:
            cutoff = int(time.time()) - max_age
            self.conn.execute("DELETE FROM alert_dedup WHERE last_at < ?", (cutoff,))
            self.conn.commit()

    # ── kv_store ───────────────────────────────────────────────

    def set_kv(self, key, value):
        """Записать значение в kv_store (INSERT OR REPLACE по key) и сразу закоммитить.

        Не-строковые значения предварительно сериализуются через json.dumps, а строки
        пишутся как есть — поэтому get_kv вернёт для них ту же строку, а не разобранный объект.
        Возвращает None, запись идёт под self._lock.
        """
        with self._lock:
            self.conn.execute("INSERT OR REPLACE INTO kv_store (key, value) VALUES (?, ?)",
                              (key, json.dumps(value) if not isinstance(value, str) else value))
            self.conn.commit()

    def get_kv(self, key, default=None):
        """Прочитать значение из kv_store по key.

        Возвращает default, если ключа нет. Найденное значение прогоняется через json.loads,
        поэтому dict/list/числа возвращаются разобранными; если строка не является валидным
        JSON (JSONDecodeError) или значение не строка (TypeError), возвращается сырое
        содержимое колонки. Чтение идёт без self._lock, коммита не делает.
        """
        row = self.conn.execute("SELECT value FROM kv_store WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row[0])
        except (json.JSONDecodeError, TypeError):
            return row[0]

    def pop_kv(self, key, default=None):
        """Прочитать значение из kv_store и удалить запись (pop-семантика).

        Возвращает default, если ключа нет; найденное значение разбирается так же,
        как в get_kv. Чтение и удаление идут под self._lock, коммит — сразу.
        """
        with self._lock:
            row = self.conn.execute("SELECT value FROM kv_store WHERE key=?", (key,)).fetchone()
            if not row:
                return default
            self.conn.execute("DELETE FROM kv_store WHERE key=?", (key,))
            self.conn.commit()
        try:
            return json.loads(row[0])
        except (json.JSONDecodeError, TypeError):
            return row[0]

    # ── entry diagnostics ─────────────────────────────────────

    def save_entry_diagnostic(self, symbol, side, bb_pct=None, rsi=None, entry_reason=None, **extra):
        """Сохранить контекст входа (телеметрия) — переживает закрытие позиции.

        Ключ: entry_diag:{symbol}:{side} (Buy/Sell).
        Используется _import_bybit_trades для записи bb_pct/rsi/entry_reason в trade_history.
        extra: score/min_score/regime/leverage/margin — что было известно в момент входа.
        """
        key = f"entry_diag:{symbol}:{side}"
        payload = {
            'bb_pct': bb_pct,
            'rsi': rsi,
            'entry_reason': entry_reason,
            'ts': int(time.time()),
        }
        payload.update({k: v for k, v in extra.items() if v is not None})
        self.set_kv(key, payload)

    # ── SL/TP позиции (для честного exit_reason) ───────────────

    def save_position_sltp(self, symbol, side, stop_loss=None, take_profit=None, entry=None):
        """Запомнить SL/TP открытой позиции; переживает её закрытие.

        Bybit в /v5/position/closed-pnl отдаёт stopLoss/takeProfit=null, а снепшот
        positions затирается каждым циклом — без этой памяти механизм выхода
        приходится угадывать по знаку PnL (та и была ошибка).
        Пустые поля не затирают уже известный уровень: ручной TP — обычный
        limit-ордер, в снепшоте позиции его нет.
        """
        key = f"sltp:{symbol}:{side}"
        cur = self.get_kv(key)
        cur = cur if isinstance(cur, dict) else {}
        cur['sl'] = stop_loss if stop_loss else cur.get('sl')
        cur['tp'] = take_profit if take_profit else cur.get('tp')
        if entry:
            cur['entry'] = entry
        cur['ts'] = int(time.time())
        self.set_kv(key, cur)

    def get_position_sltp(self, symbol, entry_side, entry_price=None, entry_tol=0.005):
        """SL/TP, которые мы держали у этой позиции. None — данных нет (честный Unknown).

        entry_tol: если запомненная цена входа расходится с avgEntryPrice сделки,
        это память от другой (уже закрытой) позиции — не используем.
        """
        val = self.get_kv(f"sltp:{symbol}:{entry_side}")
        if not isinstance(val, dict):
            return None
        try:
            if entry_price and val.get('entry') and abs(float(val['entry']) - float(entry_price)) / float(entry_price) > entry_tol:
                return None
        except (TypeError, ValueError, ZeroDivisionError):
            return None
        return val

    def get_entry_diagnostic(self, symbol, side):
        """Получить и удалить контекст входа (pop-семантика)."""
        with self._lock:
            key = f"entry_diag:{symbol}:{side}"
            val = self.get_kv(key)
            if val is not None:
                self.conn.execute("DELETE FROM kv_store WHERE key=?", (key,))
                self.conn.commit()
            return val if isinstance(val, dict) else None

    def get_entry_diagnostic_for_close(self, symbol, closing_side):
        """Диагностика входа по стороне ЗАКРЫТИЯ из closed-pnl.

        Bybit closed-pnl отдаёт сторону ЗАКРЫВАЮЩЕГО ордера (Sell закрывает LONG),
        а diag пишется стороной ВХОДА (auto_entry: 'Buy', auto_short: 'Sell').
        Сторона входа противоположна стороне закрытия.
        """
        entry_side = 'Sell' if closing_side == 'Buy' else 'Buy'
        return self.get_entry_diagnostic(symbol, entry_side)

    # ── counterfactual entries ───────────────────────────────────────

    def log_counterfactual(self, symbol, side, score, bb_pos, entry_price, confidence, issues):
        """Log a rejected entry signal for counterfactual PnL analysis."""
        with self._lock:
            self.conn.execute("""INSERT INTO counterfactual_entries
                (symbol, side, score, bb_pos, entry_price, confidence, issues, ts)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (symbol, side, score, bb_pos, entry_price, confidence, issues, int(time.time())))
            self.conn.commit()

    def get_counterfactual(self, since=None):
        """Get counterfactual entries, optionally filtered by timestamp."""
        q = "SELECT * FROM counterfactual_entries"
        params = []
        if since:
            q += " WHERE ts > ?"
            params.append(since)
        q += " ORDER BY ts DESC"
        rows = self.conn.execute(q, params).fetchall()
        return [self._row_dict(r, "counterfactual_entries") for r in rows]

    # ── risk decision journal (#7) ──────────────────────────────

    def add_risk_decision(self, symbol, check, passed, reason='', margin=0.0, equity=0.0):
        """Записать решение риск-проверки (аудит: почему вход отклонён/разрешён).

        `check` — имя проверки ('concentration', 'daily_loss', 'correlation',
        'circuit_breaker', ...). В SQL имя колонки в кавычках: CHECK — ключевое слово.
        """
        with self._lock:
            self.conn.execute(
                'INSERT INTO risk_decisions (ts, symbol, "check", passed, reason, margin, equity) '
                'VALUES (?, ?, ?, ?, ?, ?, ?)',
                (time.time(), symbol, check, 1 if passed else 0, reason,
                 float(margin or 0), float(equity or 0)))
            self.conn.commit()

    def get_risk_decisions(self, since=None, limit=100):
        """Последние решения риск-проверок (свежие первыми)."""
        q, params = 'SELECT * FROM risk_decisions', []
        if since:
            q += ' WHERE ts > ?'
            params.append(since)
        q += ' ORDER BY id DESC LIMIT ?'
        params.append(limit)
        rows = self.conn.execute(q, params).fetchall()
        return [self._row_dict(r, 'risk_decisions') for r in rows]

    # ── maintenance ────────────────────────────────────────────

    def vacuum(self):
        """Оптимизация БД."""
        with self._lock:
            self.conn.execute("VACUUM")

    def close(self):
        """Закрыть соединение SQLite и обнулить его, чтобы следующий self.conn создал новое.

        Коммита перед закрытием не делает: незакоммиченные изменения отбрасываются
        (все пишущие методы коммитят сами). Повторный вызов безопасен — при
        self._conn is None ничего не происходит.
        """
        if self._conn:
            self._conn.close()
            self._conn = None


# Глобальный экземпляр
db = StateDB()


# ═══════════════════════════════════════════════════════════
# Async StateDB (Фаза 4.7 — asyncio-миграция)
# ═══════════════════════════════════════════════════════════

import asyncio


class AsyncStateDB:
    """Async-обёртка над SQLite через aiosqlite."""

    def __init__(self):
        self._db = None
        self._lock = asyncio.Lock()

    async def _ensure_db(self):
        if self._db is None:
            import aiosqlite
            os.makedirs(DATA_DIR, exist_ok=True)
            self._db = await aiosqlite.connect(DB_PATH)
            await self._db.execute('PRAGMA journal_mode=WAL')
            await self._db.execute('PRAGMA busy_timeout=5000')
            await self._db.executescript(SCHEMA)
        return self._db

    async def get_positions(self):
        """Прочитать таблицу positions через собственное aiosqlite-соединение.

        Возвращает список dict-ов (по одному на строку), а не dict symbol → data, как
        одноимённый метод StateDB. Перед fetchall у соединения выставляется
        row_factory = aiosqlite.Row, поэтому ключи dict — это имена колонок.
        На пустой таблице — пустой список; на StateDB не делегирует.
        """
        import aiosqlite
        db = await self._ensure_db()
        db.row_factory = aiosqlite.Row
        rows = await db.execute('SELECT * FROM positions')
        return [dict(r) for r in await rows.fetchall()]

    async def save_positions(self, positions_dict):
        """Сохранить снепшот позиций (batch-замена)."""
        db = await self._ensure_db()
        now = int(time.time())
        async with self._lock:
            await db.execute('DELETE FROM positions')
            for sym, p in positions_dict.items():
                await db.execute('''
                    INSERT INTO positions (symbol, side, entry, mark, size, leverage,
                        stop_loss, take_profit, position_idx, upnl, liq_price, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    sym, p.get('side'), p.get('entry', 0), p.get('mark', 0),
                    p.get('size', 0), p.get('leverage', 0), p.get('stopLoss', 0),
                    p.get('takeProfit', 0), p.get('positionIdx', 0),
                    p.get('upnl', 0), p.get('liqPrice', 0), now
                ))
            await db.commit()

    async def update_position(self, symbol, data):
        """Вставить или перезаписать одну позицию в positions (INSERT OR REPLACE по symbol).

        Отсутствующие в data поля уходят как None, position_idx по умолчанию 0,
        updated_at — int(time.time()). Коммит выполняется сразу после execute.
        self._lock здесь не берётся (в отличие от save_positions), возвращает None.
        """
        db = await self._ensure_db()
        await db.execute('''
            INSERT OR REPLACE INTO positions (symbol, side, entry, mark, size, leverage,
                stop_loss, take_profit, position_idx, upnl, liq_price, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            symbol, data.get('side'), data.get('entry'), data.get('mark'),
            data.get('size'), data.get('leverage'), data.get('stopLoss'),
            data.get('takeProfit'), data.get('positionIdx', 0),
            data.get('upnl'), data.get('liqPrice'), int(time.time())
        ))
        await db.commit()

    async def log_trade(self, symbol, side, strategy, entry_price, exit_price, size, pnl, fees=0):
        """Дописать сделку в trade_history и сразу закоммитить.

        Пишет только сокращённый набор колонок: symbol, side, strategy, entry_price,
        exit_price, size, pnl, fees. closed_at = int(time.time()), а entry_at
        записывается как NULL; остальные колонки получают значения по умолчанию схемы.
        Возвращает None, id вставленной строки наружу не отдаётся.
        """
        db = await self._ensure_db()
        now = int(time.time())
        await db.execute('''
            INSERT INTO trade_history (symbol, side, strategy, entry_price, exit_price, size, pnl, fees, entry_at, closed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
        ''', (symbol, side, strategy, entry_price, exit_price, size, pnl, fees, now))
        await db.commit()

    async def get_metrics(self, date=None):
        """Собрать дневную сводку по trade_history за date (по умолчанию сегодня, UTC).

        Фильтр — date(closed_at, 'unixepoch') = date, то есть закрытые сделки этого дня.
        Возвращает dict с ключами tp_real, sl_real, entry (счётчики int) и tp_list, sl_list
        (списки {'symbol', 'pnl'}, pnl округлён до 4 знаков).
        Сделки со side='Buy' считаются только в entry и в tp_real/sl_real не попадают;
        среди остальных pnl > 0 идёт в tp_real, всё прочее (включая ноль) — в sl_real.
        """
        if date is None:
            date = datetime.now(UTC).strftime('%Y-%m-%d')
        db = await self._ensure_db()
        # Агрегация
        rows = await db.execute('''
            SELECT side, COUNT(*) as count, SUM(pnl) as total_pnl
            FROM trade_history WHERE date(closed_at, 'unixepoch') = ?
            GROUP BY side
        ''', (date,))
        result = {'tp_real': 0, 'sl_real': 0, 'entry': 0, 'tp_list': [], 'sl_list': []}
        for r in await rows.fetchall():
            side, count, pnl = r
            if side == 'Buy':
                result['entry'] = count
            elif pnl and pnl > 0:
                result['tp_real'] += count
            else:
                result['sl_real'] += count
        # Детализация: какие монеты TP / SL
        trades = await db.execute('''
            SELECT symbol, pnl FROM trade_history
            WHERE date(closed_at, 'unixepoch') = ?
            ORDER BY closed_at DESC
        ''', (date,))
        tp_list = []
        sl_list = []
        async for t in trades:
            symbol, pnl = t
            if pnl > 0:
                tp_list.append({'symbol': symbol, 'pnl': round(pnl, 4)})
            else:
                sl_list.append({'symbol': symbol, 'pnl': round(pnl, 4)})
        result['tp_list'] = tp_list
        result['sl_list'] = sl_list
        return result

    async def should_alert(self, key, cooldown_sec):
        """Проверить дедупликацию алерта по key и при разрешении отметить его отправку.

        Возвращает False, если в alert_dedup есть запись моложе cooldown_sec секунд,
        и в этом случае ничего не пишет. Иначе делает INSERT OR REPLACE с текущим
        int(time.time()) и коммитит, после чего возвращает True — то есть True уже
        фиксирует факт алерта. На StateDB.should_alert не делегирует.
        """
        db = await self._ensure_db()
        now = int(time.time())
        row = await db.execute('SELECT last_at FROM alert_dedup WHERE key = ?', (key,))
        existing = await row.fetchone()
        if existing and (now - existing[0]) < cooldown_sec:
            return False
        await db.execute('INSERT OR REPLACE INTO alert_dedup (key, last_at) VALUES (?, ?)', (key, now))
        await db.commit()
        return True

    async def set_kv(self, key, value):
        """Записать key в kv_store и сразу закоммитить, приводя значение через str(value).

        В отличие от синхронного StateDB.set_kv здесь нет json.dumps: dict/list попадут
        в колонку своим Python-представлением, и парного разбора в AsyncStateDB.get_kv тоже нет.
        Возвращает None; на StateDB не делегирует, работает через своё aiosqlite-соединение.
        """
        db = await self._ensure_db()
        await db.execute('INSERT OR REPLACE INTO kv_store (key, value) VALUES (?, ?)', (key, str(value)))
        await db.commit()

    async def get_kv(self, key, default=None):
        """Прочитать kv_store[key] через aiosqlite и вернуть значение как есть.

        Возвращает default, если ключа нет; json.loads не применяется, поэтому наружу уходит
        ровно тот текст, что лежит в колонке — парной к set_kv этой же обёртки.
        Коммита не делает, на StateDB.get_kv не делегирует.
        """
        db = await self._ensure_db()
        row = await db.execute('SELECT value FROM kv_store WHERE key = ?', (key,))
        result = await row.fetchone()
        return result[0] if result else default

    async def vacuum(self):
        """Выполнить VACUUM через aiosqlite, чтобы сжать файл базы.

        Коммита и вызова StateDB.vacuum здесь нет — операция идёт на собственном соединении
        обёртки; self._lock не берётся, возвращает None.
        """
        db = await self._ensure_db()
        await db.execute('VACUUM')

    async def close(self):
        """Закрыть aiosqlite-соединение и обнулить ссылку на него.

        Коммита перед закрытием нет, поэтому незакоммиченные изменения теряются.
        Повторный вызов безопасен: при self._db is None ничего не происходит,
        а следующая операция создаст соединение заново через _ensure_db.
        """
        if self._db:
            await self._db.close()
            self._db = None


# Глобальный async-экземпляр
adb = AsyncStateDB()
