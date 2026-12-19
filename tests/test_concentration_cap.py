"""Клампинг маржи в бюджет концентрации вместо блокировки входа.

Дефект (19.12.2026): `confluence_mult` ×1.5 поднимал легальный минимальный лот
($5) до $7.5, а `check_symbol_concentration` резал вход целиком — 104 блока за
сутки, ноль сделок. Минимальный лот обязан проходить всегда; урезаться должна
только добавка сверх бюджета.

Негативный контроль: без вызова cap_margin_by_concentration в auto_entry маржа
остаётся $7.5 и тест «cap применён на плане из auto_entry-пути» падает.
"""

import pytest

from bybit_ws.risk_manager import MAX_RISK_PER_SYMBOL_PCT, cap_margin_by_concentration


def test_cap_reduces_bonus_but_keeps_min_margin():
    """equity $65, бюджет 5% = $3.25, min_margin $5 → $7.5 урезается до $5, не в блок."""
    capped = cap_margin_by_concentration('BTCUSDT', 7.5, {}, equity=65.0, min_margin=5.0)
    assert capped == pytest.approx(5.0)


def test_cap_does_not_touch_margin_inside_budget():
    """Маржа уже в бюджете — не меняется (негативный контроль на избыточное урезание)."""
    capped = cap_margin_by_concentration('BTCUSDT', 2.0, {}, equity=100.0, min_margin=1.0)
    assert capped == pytest.approx(2.0)


def test_cap_allows_larger_margin_on_big_account():
    """На крупном счёте бюджет больше минимального лота — режется по проценту, а не по полу."""
    # equity $1000 → бюджет $50; маржа 60 → cap 50
    capped = cap_margin_by_concentration('BTCUSDT', 60.0, {}, equity=1000.0, min_margin=5.0)
    assert capped == pytest.approx(50.0)


def test_cap_accounts_for_existing_exposure():
    """Уже есть позиция по символу — её маржа вычитается из бюджета."""
    positions = {'BTCUSDT': {'margin': 4.0}}
    # бюджет 5% от 200 = 10, минус 4 = 6; маржа 20 → 6
    capped = cap_margin_by_concentration('BTCUSDT', 20.0, positions, equity=200.0, min_margin=5.0)
    assert capped == pytest.approx(6.0)


def test_cap_survives_bad_equity_type():
    """Битый equity не должен превращаться в нулевую маржу (fail-open на вход, не на блок)."""
    assert cap_margin_by_concentration('BTCUSDT', 7.5, {}, equity=None, min_margin=5.0) == 7.5


def test_capped_margin_passes_concentration_check(monkeypatch):
    """Ключевая гарантия: после клампа check_symbol_concentration НЕ блокирует.

    Логика прод-пути: margin → cap → check. Тест повторяет её на тех же числах,
    что в проде 18.12 ($7.5 / equity $85).
    """
    from bybit_ws import risk_manager

    monkeypatch.setattr(risk_manager, '_get_wallet_balance',
                        lambda: {'equity': 85.0, 'availableBalance': 85.0,
                                 'totalWalletBalance': 85.0})

    equity, min_margin = 85.0, 5.0
    capped = cap_margin_by_concentration('BTCUSDT', 7.5, {}, equity, min_margin)
    ok, reason, pct = risk_manager.check_symbol_concentration('BTCUSDT', capped, {})
    assert ok, f'после клампа вход всё равно заблокирован: {reason} ({pct:.1%})'
    assert capped == pytest.approx(min_margin)
    # и что блок действительно был бы без клампа — это и есть негативный контроль
    ok_raw, reason_raw, _ = risk_manager.check_symbol_concentration('BTCUSDT', 7.5, {})
    assert not ok_raw, 'без клампа $7.5 обязан блокироваться, иначе тест ничего не проверяет'


def test_budget_constant_is_five_percent():
    """Порог зафиксирован: смена константы меняет поведение клампа — тест это заметит."""
    assert MAX_RISK_PER_SYMBOL_PCT == pytest.approx(0.05)