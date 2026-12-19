"""Unit tests for starter strategies, orderbook delta parsing, and OrderEngine idempotency."""

from datetime import datetime, timedelta, timezone
import time

import pytest

from kalshi_bot.client import apply_orderbook_delta, KalshiRestClient, parse_orderbook_payload
from kalshi_bot.config import Settings
from kalshi_bot.fair_value import compute_fair_value
from kalshi_bot.models import ContractType, Market, OrderBook, OrderStatus, PriceLevel, Side, SpotTick
from kalshi_bot.orders import OrderEngine
from kalshi_bot.paper import PaperBroker
from kalshi_bot.risk import RiskManager
from kalshi_bot.storage import TradeStore
from kalshi_bot.strategies import HighProbabilityFavoritesStrategy, SpotLagStrategy, StrategyContext


def _ctx(spot: float = 50250.0, yes_bid: float = 0.81, no_bid: float = 0.17, move_bps: float = 18.0):
    now_dt = datetime.now(timezone.utc)
    now_ts = time.time()
    m = Market(
        ticker="KXBTC15M-STRAT",
        series_ticker="KXBTC15M",
        event_ticker="KXBTC15M-EV",
        title="BTC 15m",
        status="active",
        close_time=now_dt + timedelta(minutes=6),
        coin="BTC",
        contract_type=ContractType.ABOVE,
        floor_strike=50000.0,
    )
    book = OrderBook(
        ticker=m.ticker,
        yes_bids=[PriceLevel(yes_bid, 100.0)],
        no_bids=[PriceLevel(no_bid, 100.0)],  # yes_ask = 0.83
        updated_at=now_ts,
    )
    tick = SpotTick(coin="BTC", price=spot, timestamp=now_ts, source="coinbase")
    fv = compute_fair_value(m, spot=spot, sigma_per_min=0.001, book=book, now=now_dt)
    assert fv is not None
    return StrategyContext(
        market=m,
        book=book,
        spot_tick=tick,
        fair_value=fv,
        recent_spot_return_bps=move_bps,
        available_cash=210.0,
        max_dollars_per_market=15.0,
        current_market_exposure=0.0,
    )


def test_strategies_disabled_by_default():
    ctx = _ctx()
    assert HighProbabilityFavoritesStrategy().evaluate(ctx) is None
    assert SpotLagStrategy().evaluate(ctx) is None


def test_favorites_and_lag_strategies_fire_when_enabled():
    ctx = _ctx(spot=50250.0, yes_bid=0.81, no_bid=0.17, move_bps=20.0)
    fav = HighProbabilityFavoritesStrategy(enabled=True, min_prob=0.80, min_edge=0.025)
    sig_fav = fav.evaluate(ctx)
    assert sig_fav is not None
    assert sig_fav.side == Side.YES
    assert sig_fav.contracts >= 1
    assert sig_fav.net_edge >= 0.025

    lag = SpotLagStrategy(enabled=True, min_spot_move_bps=12.0, min_edge=0.03)
    sig_lag = lag.evaluate(ctx)
    assert sig_lag is not None
    assert sig_lag.side == Side.YES


def test_orderbook_snapshot_and_delta_application():
    snap = {
        "orderbook_fp": {
            "yes_dollars": [["0.4000", "10.00"], ["0.4500", "20.00"]],
            "no_dollars": [["0.5000", "15.00"]],
        }
    }
    book = parse_orderbook_payload("KXBTC15M-X", snap, ts=100.0)
    assert book.best_yes_bid == 0.45
    assert book.best_yes_ask == 0.50
    apply_orderbook_delta(book, {"side": "yes", "price_dollars": "0.4500", "delta_fp": "-20.00"}, ts=101.0)
    assert book.best_yes_bid == 0.40
    apply_orderbook_delta(book, {"side": "no", "price_dollars": "0.5200", "delta_fp": "30.00"}, ts=102.0)
    assert book.best_no_bid == 0.52
    assert book.best_yes_ask == 0.48


@pytest.mark.asyncio
async def test_order_engine_paper_mode_and_idempotency(tmp_path):
    settings = Settings(LIVE_TRADING=False, SQLITE_DB_PATH=str(tmp_path / "trades.db"))
    rest = KalshiRestClient()
    rm = RiskManager(settings)
    paper = PaperBroker(starting_capital=210.0)
    store = TradeStore(settings.sqlite_db_path)
    await store.init()
    engine = OrderEngine(settings, rest, rm, paper, store)

    ctx = _ctx()
    sig = HighProbabilityFavoritesStrategy(enabled=True).evaluate(ctx)
    assert sig is not None

    o1 = await engine.submit_signal(sig, ctx.market, ctx.book, spot_age_seconds=0.5)
    o2 = await engine.submit_signal(sig, ctx.market, ctx.book, spot_age_seconds=0.5)
    assert o1.status == OrderStatus.FILLED
    assert o1.client_order_id == o2.client_order_id  # idempotent dedupe
    assert o1.signal_to_order_ms is not None and o1.signal_to_order_ms >= 0.0

    orders_db = await store.recent_orders()
    fills_db = await store.recent_fills()
    assert len(orders_db) == 1
    assert len(fills_db) == 1

    await rest.close()
    await store.close()
