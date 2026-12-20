"""Чистка фантомных строк trade_history (пункт 3, 20.12.2026).

Удаляет незакрытые записи (closed_at IS NULL или exit_price=0) с pnl=0,
без exit_reason, без manual=1, старше 19.12 — артефакты record_entry
ноябрьской версии, которым не соответствовала ни одна позиция.
Бэкап: state.db.bak-20261220.
"""
import sqlite3

DB = '/home/openclaw/.local/share/bybit-ws/state.db'
CUTOFF = 1797724800  # 2026-12-20 00:00 EET — всё раньше считаем фантомами


def stats(c):
    return dict(
        total=c.execute("select count(*) from trade_history").fetchone()[0],
        pending=c.execute("select count(*) from trade_history where closed_at is null or exit_price=0").fetchone()[0],
        pnl=round(c.execute("select coalesce(sum(pnl),0) from trade_history").fetchone()[0], 2),
        positions=c.execute("select count(*) from positions").fetchone()[0],
    )


def main():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    before = stats(c)

    cand = list(c.execute("""select id,symbol,entry_at from trade_history
        where (closed_at is null or exit_price=0) and coalesce(pnl,0)=0
          and exit_reason is null and coalesce(manual,0)=0 and entry_at < ?""", (CUTOFF,)))
    print('кандидатов:', len(cand), '| id', min(r['id'] for r in cand), '-', max(r['id'] for r in cand))

    c.execute('BEGIN')
    c.executemany("delete from trade_history where id=?", [(r['id'],) for r in cand])
    c.commit()

    after = stats(c)
    print('ДО   :', before)
    print('ПОСЛЕ:', after)
    print('удалено:', before['total'] - after['total'], '| pnl не изменился:', before['pnl'] == after['pnl'])
    print('integrity:', c.execute('pragma integrity_check').fetchone()[0])
    rest = list(c.execute("select id,symbol,entry_at from trade_history where closed_at is null or exit_price=0"))
    print('осталось незакрытых:', len(rest), [(r['id'], r['symbol']) for r in rest])


if __name__ == '__main__':
    main()
