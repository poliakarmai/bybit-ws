# Strategy Tuning Lane (Task 10)

**Precondition:** Fill funnel telemetry (Task 1), exchange/DB reconciliation (Task 2),
and blocker scoreboard (Task 3) are live and trusted.

## Workflow

1. **Before/after comparison:** every threshold change must be preceded and followed by
   a `fill_funnel_report.py --hours 168` and `no_entry_scoreboard.py --hours 168`.
   Both reports are committed alongside the parameter diff.

2. **Entry price mechanism:** current AE orders sit ~3.4% below market with zero fills.
   Tuning candidates (in order of operator risk):
   - Raise entry discount (`bb.lower * discount`) to bring prices closer to market
   - Decrease SCORE FLOOR threshold (currently blocks 93% of candidates)
   - Widen price tolerance for `priceFit` step rounding
   - Extend order TTL (currently 2h)
   
3. **Gate thresholds:** after any entry price change, run `gate_explainer.py SYMBOL` on
   the gate-reachable symbols from the scoreboard to verify the stop/entry/target chain
   still passes risk rules.

4. **Control:** no strategy parameter change goes live without a tracked before/after
   report in git. After N days at the new thresholds, run the full suite:
   - `fill_funnel_report.py --hours 168`
   - `reconcile_trade_truth.py --hours 168`
   - `no_entry_scoreboard.py --hours 168`
   - `dead_order_report.py`

5. **Rollback:** if fill rate does not improve after 7 days at new thresholds, revert
   to previous parameters and archive the experiment.