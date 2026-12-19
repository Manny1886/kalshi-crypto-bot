"""Unit tests for RiskManager limits, kill switch, blackout window, and stale data guards."""

from datetime import datetime, timedelta, timezone

from kalshi_bot.config import Settings
from kalshi_bot.models import Action, ContractType, Market, OrderBook, PriceLevel, Side, Signal
from kalshi_bot.risk import RiskManager


def _setup(mins_left: float = 5.0, now_ts: float = 1_766_000_000.0):
    settings = Settings(
        STARTING_CAPITAL=210.0,
        MAX_DOLLARS_PER_MARKET=15.0,
        MAX_OPEN_EXPOSURE_DOLLARS=63.0,
        DAILY_LOSS_LIMIT_DOLLARS=25.0,
        MAX_ORDERS_PER_MINUTE=3,
        NO_TRADE_FINAL_SECONDS=45.0,
        ALLOW_FINAL_SECONDS_TRADING=False,
        STALE_SPOT_MAX_SECONDS=10.0,
        STALE_BOOK_MAX_SECONDS=15.0,
    )
    rm = RiskManager(settings)
    now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    market = Market(
        ticker="KXBTC15M-RISK",
        series_ticker="KXBTC15M",
        event_ticker="KXBTC15M-EV",
        title="BTC 15m",
        status="active",
        close_time=now_dt + timedelta(minutes=mins_left),
        coin="BTC",
        contract_type=ContractType.ABOVE,
        floor_strike=50000.0,
    )
    book = OrderBook(
        ticker=market.ticker,
        yes_bids=[PriceLevel(0.80, 100)],
        no_bids=[PriceLevel(0.18, 100)],
        updated_at=now_ts - 1.0,
    )
    signal = Signal(
        strategy="test",
        ticker=market.ticker,
        side=Side.YES,
        action=Action.BUY,
        limit_price=0.82,
        contracts=10,
        model_prob=0.90,
        net_edge=0.07,
        reason="test",
        created_at_mono=0.0,
        created_at_ts=now_ts,
    )
    return rm, market, book, signal, now_dt, now_ts


def test_risk_allows_valid_order():
    rm, market, book, sig, now_dt, now_ts = _setup()
    d = rm.check_order(
        sig,
        market,
        available_cash=210.0,
        current_market_exposure=0.0,
        total_open_exposure=0.0,
        spot_age_seconds=1.0,
        book=book,
        now_dt=now_dt,
        now_ts=now_ts,
    )
    assert d.allowed is True


def test_risk_blocks_stale_spot_and_stale_book():
    rm, market, book, sig, now_dt, now_ts = _setup()
    d1 = rm.check_order(
        sig, market, available_cash=210.0, current_market_exposure=0.0,
        total_open_exposure=0.0, spot_age_seconds=12.0, book=book, now_dt=now_dt, now_ts=now_ts,
    )
    assert not d1.allowed and "stale_spot" in d1.reason

    book.updated_at = now_ts - 20.0
    d2 = rm.check_order(
        sig, market, available_cash=210.0, current_market_exposure=0.0,
        total_open_exposure=0.0, spot_age_seconds=1.0, book=book, now_dt=now_dt, now_ts=now_ts,
    )
    assert not d2.allowed and "stale_orderbook" in d2.reason


def test_risk_blocks_final_seconds_blackout():
    rm, market, book, sig, now_dt, now_ts = _setup(mins_left=0.5)  # 30s < 45s
    d = rm.check_order(
        sig, market, available_cash=210.0, current_market_exposure=0.0,
        total_open_exposure=0.0, spot_age_seconds=1.0, book=book, now_dt=now_dt, now_ts=now_ts,
    )
    assert not d.allowed and "final_seconds_blackout" in d.reason


def test_risk_blocks_market_and_open_exposure_caps():
    rm, market, book, sig, now_dt, now_ts = _setup()
    d_mkt = rm.check_order(
        sig, market, available_cash=210.0, current_market_exposure=10.0,
        total_open_exposure=10.0, spot_age_seconds=1.0, book=book, now_dt=now_dt, now_ts=now_ts,
    )
    assert not d_mkt.allowed and "max_dollars_per_market" in d_mkt.reason

    d_tot = rm.check_order(
        sig, market, available_cash=210.0, current_market_exposure=0.0,
        total_open_exposure=60.0, spot_age_seconds=1.0, book=book, now_dt=now_dt, now_ts=now_ts,
    )
    assert not d_tot.allowed and "max_open_exposure" in d_tot.reason


def test_risk_daily_loss_triggers_kill_switch_and_rate_limit():
    rm, market, book, sig, now_dt, now_ts = _setup()
    for _ in range(3):
        rm.record_order_submitted(now_ts)
    d_rate = rm.check_order(
        sig, market, available_cash=210.0, current_market_exposure=0.0,
        total_open_exposure=0.0, spot_age_seconds=1.0, book=book, now_dt=now_dt, now_ts=now_ts,
    )
    assert not d_rate.allowed and "max_orders_per_minute" in d_rate.reason

    rm.record_realized_pnl(-26.0, now=now_dt)
    assert rm.kill_switch_active is True
    d_ks = rm.check_order(
        sig, market, available_cash=210.0, current_market_exposure=0.0,
        total_open_exposure=0.0, spot_age_seconds=1.0, book=book, now_dt=now_dt, now_ts=now_ts + 120.0,
    )
    assert not d_ks.allowed and "kill_switch_active" in d_ks.reason
