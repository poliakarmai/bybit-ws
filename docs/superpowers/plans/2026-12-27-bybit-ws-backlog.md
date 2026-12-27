# bybit-ws Backlog (2026-12-27)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Increase fill quality, observability, and operator trust in bybit-ws before adding new strategy logic.

**Architecture:** Prioritize truth-of-state and fill funnel visibility over new filters. First make the system explain why it did not trade, then reconcile exchange/accounting truth, then optimize entry mechanics.

**Tech Stack:** Python, Bybit API v5, SQLite, systemd user service, Hermes cron, markdown references.

**Spec:** Live observations and skill audit from 2026-12-27: bybit-ws alive, 0 executions in last 24h, 48 auto-entry placements, 63 auto-cancels, dominant blocker SCORE FLOOR, 4 live buy orders ~3% below market.

## Global Constraints

- Exchange truth beats local DB for trade activity and positions.
- No irreversible trading actions without explicit user intent.
- Canonical verification for code changes: `env -u PYTHONPATH /usr/bin/python3 -m pytest -q -m "not integration"`.
- Every metric/report task must define one SSOT and name its mismatch handling.
- Prefer additive telemetry and scripts before strategy mutations.

## Review Focus

- Fill funnel metrics must distinguish placed orders, filled orders, cancelled orders, and closed trades.
- Any accounting fix must preserve daily PnL logic and not silently rewrite history.
- Operator-facing diagnostics must separate market-no-score from filter-rejection.
- Runtime health checks must prove live code path, not just process existence.
- Any change near entry pricing or gate logic must show effect on real candidate symbols, not synthetic examples.

---

## Priority order

### P0 — do first
1. Fill funnel telemetry
2. Exchange/accounting truth reconciliation
3. No-entry scoreboard

### P1 — next
4. Entry distance / dead-order analyzer
5. Trade-history close attribution cleanup
6. Alert channel and dedup audit
7. Runtime doctor for repo/runtime/probe drift

### P2 — after that
8. Candidate coverage and ticker completeness
9. Gate explainer snapshot
10. Strategy-tuning lane only after telemetry is trustworthy

---

### Task 1: Fill funnel telemetry

**Why now:** Current state shows 48 auto-entry placements and 63 auto-cancels in 24h with 0 executions. We need one source that explains the whole funnel.

**Files:**
- Create: `scripts/fill_funnel_report.py`
- Modify: `bybit_ws/auto_entry.py` (only if a missing event/field blocks the report)
- Modify: `docs/superpowers/plans/2026-12-27-bybit-ws-backlog.md`
- Test: `tests/test_fill_funnel_report.py`

**Deliverable:** A report that prints, for a chosen window: placed / filled / cancelled / expired / still-live counts, grouped by symbol and by hour.

**Acceptance:**
- [ ] Report works for `--hours 24`
- [ ] Counts separate placements from fills
- [ ] Live orders are listed separately from expired ones
- [ ] Output names top 5 symbols by placements and by fills
- [ ] One dry-run on live data captured in report notes

**ROI:** Highest. This tells whether the problem is score scarcity, dead price levels, or post-only non-fills.

---

### Task 2: Exchange/accounting truth reconciliation

**Why now:** Operator trust is weak when `execution/list`, `closed-pnl`, and `trade_history` tell different stories.

**Files:**
- Create: `scripts/reconcile_trade_truth.py`
- Modify: `references/activity-check.md` (if report workflow changes)
- Test: `tests/test_reconcile_trade_truth.py`

**Deliverable:** A reconciliation script that compares exchange executions, exchange closed pnl, and local trade rows for a time window, and classifies mismatches.

**Acceptance:**
- [ ] Mismatch classes: `exchange_only`, `db_only`, `attribution_mismatch`, `open_row_without_position`
- [ ] Live run against a 7d window prints counts per class
- [ ] Script never mutates DB in report mode

**ROI:** High. Prevents false status reports and bad decisions from dirty accounting.

---

### Task 3: No-entry scoreboard

**Why now:** Today the dominant blocker is `SCORE FLOOR`, but operators need one compact daily answer instead of 15 grep chains.

**Files:**
- Create: `scripts/no_entry_scoreboard.py`
- Modify: `references/activity-check.md`
- Test: `tests/test_no_entry_scoreboard.py`

**Deliverable:** One script that prints per-window counts for `SCORE FLOOR`, `OB BLOCK`, `CONC BLOCK`, `MTF`, `CHASE`, `🧮 GATE`, `Авто-вход`, `Авто-снятие`, plus one classification: `no-score market` or `filters killed candidates`.

**Acceptance:**
- [ ] Single command produces scoreboard for 24h
- [ ] Names dominant blocker and its share
- [ ] Detects if at least one candidate reached `🧮 GATE`
- [ ] Output is short enough for Telegram status use

**ROI:** High. Converts noisy logs into one operator answer.

---

### Task 4: Entry distance / dead-order analyzer

**Why now:** Live buy orders are sitting ~3% below market. We need a hard number for how often active orders are simply too far to fill.

**Files:**
- Create: `scripts/dead_order_report.py`
- Test: `tests/test_dead_order_report.py`

**Deliverable:** A report of live entry orders with deviation from market, age, TTL status, and historical refill loop detection.

**Acceptance:**
- [ ] Flags orders older than TTL
- [ ] Flags symbols repeatedly re-posted at near-identical prices
- [ ] Shows deviation bands (`<3%`, `3–10%`, `>10%`)

**ROI:** High. Points straight at price mechanics before touching strategy logic.

---

### Task 5: Trade-history close attribution cleanup

**Why now:** Open rows in `trade_history` are not equivalent to live positions; this pollutes reports and self-learn.

**Files:**
- Create: `scripts/audit_open_rows.py`
- Modify: close-attribution code path if root cause is local and testable
- Test: targeted pytest around attribution and open-row classification

**Deliverable:** A classifier for open rows and a safe plan for cleanup or code fix.

**Acceptance:**
- [ ] Distinguishes fixture rows, orphan rows, and already-closed paired rows
- [ ] Never claims open rows are positions without `position/list`
- [ ] Backups are mandatory before any cleanup mode

**ROI:** Medium-high. Improves trust in local journal without risking live trading.

---

### Task 6: Alert channel and dedup audit

**Why now:** Alert delivery problems can look like trading problems. We need one health report for `Telegram send failed`, ntfy fallback, and digest behavior.

**Files:**
- Create: `scripts/alert_health_report.py`
- Modify: `references/systemd-alerts.md` if workflow changes
- Test: `tests/test_alert_health_report.py`

**Deliverable:** A report that groups alert failures by reason and by hour, instead of raw line counts.

**Acceptance:**
- [ ] Separates lock/fs permission issues, unconfigured platform, and ntfy quota noise
- [ ] Reports “X lines, Y unique incidents”
- [ ] Has one live verification path for `hermes send` from process env

**ROI:** Medium-high. Cuts false panic about “monitor dead / alerts lost”.

---

### Task 7: Runtime doctor for repo/runtime/probe drift

**Why now:** Too much operator time is wasted confusing repo edits, service imports, and probe tree imports.

**Files:**
- Create: `scripts/runtime_doctor.py`
- Modify: `references/deploy-tree-drift.md` if needed
- Test: `tests/test_runtime_doctor.py`

**Deliverable:** One doctor command that prints repo path, live PID, service working directory, probe tree type (symlink vs real dir), and whether target modules differ.

**Acceptance:**
- [ ] Prints three-context model clearly
- [ ] Flags real drift only when files actually differ
- [ ] Works from neutral cwd

**ROI:** Medium. Prevents fake deploy incidents.

---

### Task 8: Candidate coverage and ticker completeness

**Why now:** Expanding universe is pointless if ticker coverage silently drops symbols before scoring.

**Files:**
- Create: `scripts/ticker_coverage_report.py`
- Modify: related universe/ticker formatting code only if a gap is confirmed
- Test: `tests/test_ticker_coverage_report.py`

**Deliverable:** Coverage report: universe size, CLI-covered symbols, API-filled gaps, and final scoreable set.

**Acceptance:**
- [ ] Shows percentage coverage
- [ ] Lists dropped symbols and reason
- [ ] Supports before/after comparison when universe changes

**ROI:** Medium. Prevents fake “strategy expansion” work.

---

### Task 9: Gate explainer snapshot

**Why now:** Gate verdicts are hard to debug when entry/stop/target conventions drift.

**Files:**
- Create: `scripts/gate_explainer.py`
- Test: `tests/test_gate_explainer.py`

**Deliverable:** One-symbol explainer that prints all gate inputs and the exact failing rule, using the same conventions as live code.

**Acceptance:**
- [ ] Works on a real symbol from current config
- [ ] Prints stop convention source
- [ ] Shows whether failure comes from RR, chase, concentration, or missing data

**ROI:** Medium. Speeds up tactical debugging before code edits.

---

### Task 10: Strategy-tuning lane (only after Tasks 1–4)

**Why now:** Any change to orderbook threshold, entry discount, or gate thresholds is premature until fill funnel telemetry is trustworthy.

**Files:**
- Modify: strategy code only after telemetry tasks are green
- Create/Modify: experiment scripts under `scripts/` or `experiments/`
- Test: focused strategy validation tests and live proof recipes

**Deliverable:** A controlled tuning workflow for entry price, TTL, OB threshold, and gate thresholds.

**Acceptance:**
- [ ] Telemetry from Tasks 1–4 is already live
- [ ] Every threshold change has a before/after report
- [ ] No strategy mutation goes straight from historical hunch to live code

**ROI:** Conditional. This is where upside lives, but only after the observability layer is trusted.

---

## Recommendation

Start with **Task 1 → Task 2 → Task 3**. That sequence gives a reliable operator dashboard for “why no trades”, “what actually executed”, and “where the funnel dies” before we touch strategy parameters.
