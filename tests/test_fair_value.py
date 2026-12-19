"""Unit tests for the normal-distribution fair-value engine."""

from datetime import datetime, timedelta, timezone

import pytest

from kalshi_bot.fair_value import compute_fair_value, probability_above
from kalshi_bot.models import ContractType, Market, OrderBook, PriceLevel


def _make_market(
    *,
    ctype: ContractType = ContractType.ABOVE,
    floor: float | None = 50000.0,
    cap: float | None = None,
    mins_left: float = 10.0,
) -> Market:
    now = datetime(2026, 12, 18, 23, 0, 0, tzinfo=timezone.utc)
    return Market(
        ticker="KXBTC15M-TEST",
        series_ticker="KXBTC15M",
        event_ticker="KXBTC15M-EV",
        title="BTC price up in next 15 mins?",
        status="active",
        close_time=now + timedelta(minutes=mins_left),
        coin="BTC",
        contract_type=ctype,
        floor_strike=floor,
        cap_strike=cap,
    )


def test_at_the_money_is_50_percent():
    p, z = probability_above(spot=50000.0, strike=50000.0, sigma_per_min=0.001, tau_minutes=10.0)
    assert p == pytest.approx(0.5, abs=1e-6)
    assert z == pytest.approx(0.0, abs=1e-6)


def test_deep_in_the_money_approaches_one():
    p, z = probability_above(spot=51000.0, strike=50000.0, sigma_per_min=0.001, tau_minutes=5.0)
    assert p > 0.99
    assert z > 2.5


def test_compute_fair_value_edge_after_fees():
    now = datetime(2026, 12, 18, 23, 0, 0, tzinfo=timezone.utc)
    m = _make_market(floor=50000.0, mins_left=5.0)
    # yes_ask = 1 - 0.30 = 0.70, no_ask = 1 - 0.68 = 0.32, spread = 0.02
    book = OrderBook(
        ticker=m.ticker,
        yes_bids=[PriceLevel(price=0.68, size=100.0)],
        no_bids=[PriceLevel(price=0.30, size=100.0)],
        updated_at=now.timestamp(),
    )
    fv = compute_fair_value(m, spot=50200.0, sigma_per_min=0.001, book=book, now=now)
    assert fv is not None
    assert fv.tau_minutes == pytest.approx(4.5, abs=1e-4)  # 5.0 - 0.5 settlement adjustment
    assert fv.yes_ask == pytest.approx(0.70, abs=1e-4)
    assert fv.no_ask == pytest.approx(0.32, abs=1e-4)
    assert fv.spread == pytest.approx(0.02, abs=1e-4)
    assert fv.p_yes > 0.95
    assert fv.yes_edge is not None and fv.yes_edge > 0.20


def test_range_contract_probability():
    now = datetime(2026, 12, 18, 23, 0, 0, tzinfo=timezone.utc)
    m = _make_market(ctype=ContractType.RANGE, floor=49900.0, cap=50100.0, mins_left=10.0)
    fv = compute_fair_value(m, spot=50000.0, sigma_per_min=0.001, now=now)
    assert fv is not None
    assert 0.30 < fv.p_yes < 0.75
    assert fv.p_yes + fv.p_no == pytest.approx(1.0, abs=1e-5)
