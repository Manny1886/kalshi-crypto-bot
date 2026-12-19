"""Unit tests for PaperBroker live-orderbook fill simulation and settlement."""

from datetime import datetime, timedelta, timezone

import pytest

from kalshi_bot.fees import taker_fee
from kalshi_bot.models import (
    Action,
    ContractType,
    Market,
    Order,
    OrderBook,
    OrderStatus,
    PriceLevel,
    Side,
)
from kalshi_bot.paper import PaperBroker


def _market() -> Market:
    return Market(
        ticker="KXBTC15M-PAPER",
        series_ticker="KXBTC15M",
        event_ticker="KXBTC15M-EV",
        title="BTC 15m",
        status="active",
        close_time=datetime.now(timezone.utc) + timedelta(minutes=10),
        coin="BTC",
        contract_type=ContractType.ABOVE,
        floor_strike=50000.0,
    )


def test_paper_broker_walks_orderbook_levels_and_rejects_above_limit():
    broker = PaperBroker(starting_capital=210.0)
    m = _market()
    # NO bids at 0.20 (size 5) and 0.18 (size 10) -> YES asks at 0.80 (5) and 0.82 (10)
    book = OrderBook(
        ticker=m.ticker,
        yes_bids=[PriceLevel(0.78, 50)],
        no_bids=[PriceLevel(0.20, 5), PriceLevel(0.18, 10)],
        updated_at=1000.0,
    )

    # Order for 12 YES @ limit 0.82 -> fills 5@0.80 + 7@0.82 = 12
    ord1 = Order(
        client_order_id="cid-1",
        ticker=m.ticker,
        side=Side.YES,
        action=Action.BUY,
        limit_price=0.82,
        contracts=12,
        strategy="test",
    )
    fills = broker.simulate_limit_buy(ord1, m, book, now_ts=1000.0)
    assert len(fills) == 2
    assert ord1.status == OrderStatus.FILLED
    assert ord1.filled_contracts == 12
    expected_fee = taker_fee(0.80, 5) + taker_fee(0.82, 7)
    assert ord1.total_fee == pytest.approx(expected_fee, abs=1e-4)
    assert broker.cash == pytest.approx(210.0 - (5 * 0.80 + 7 * 0.82 + expected_fee), abs=1e-4)

    # Order below best ask (limit 0.75 < 0.80) -> no fill
    ord2 = Order(
        client_order_id="cid-2",
        ticker=m.ticker,
        side=Side.YES,
        action=Action.BUY,
        limit_price=0.75,
        contracts=5,
        strategy="test",
    )
    fills2 = broker.simulate_limit_buy(ord2, m, book, now_ts=1001.0)
    assert fills2 == []
    assert ord2.status == OrderStatus.CANCELED


def test_paper_broker_partial_fill_and_settlement_pnl():
    broker = PaperBroker(starting_capital=210.0)
    m = _market()
    # Only 4 contracts available at YES ask 0.85 (NO bid 0.15)
    book = OrderBook(
        ticker=m.ticker,
        yes_bids=[PriceLevel(0.84, 50)],
        no_bids=[PriceLevel(0.15, 4)],
        updated_at=1000.0,
    )
    ord1 = Order(
        client_order_id="cid-partial",
        ticker=m.ticker,
        side=Side.YES,
        action=Action.BUY,
        limit_price=0.85,
        contracts=10,
        strategy="test",
    )
    fills = broker.simulate_limit_buy(ord1, m, book, now_ts=1000.0)
    assert len(fills) == 1
    assert ord1.status == OrderStatus.PARTIAL
    assert ord1.filled_contracts == 4

    settled = broker.settle_market(m.ticker, yes_won=True)
    assert len(settled) == 1
    fee = taker_fee(0.85, 4)
    expected_pnl = 4.0 - (4 * 0.85 + fee)
    assert settled[0].realized_pnl == pytest.approx(expected_pnl, abs=1e-4)
    st = broker.stats()
    assert st.wins == 1 and st.losses == 0 and st.win_rate == 1.0
    assert st.equity == pytest.approx(210.0 + expected_pnl, abs=1e-4)
