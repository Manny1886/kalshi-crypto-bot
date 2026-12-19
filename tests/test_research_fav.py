"""Tests for the winning backtested research strategy (95-98c, 6-8 min left, z>=2)."""

import math
import time
from datetime import datetime, timedelta, timezone

import pytest

from kalshi_bot.config import Settings
from kalshi_bot.models import ContractType, Market, OrderBook, OrderStatus, PriceLevel, Side, SpotTick
from kalshi_bot.orders import OrderEngine
from kalshi_bot.paper import PaperBroker
from kalshi_bot.risk import RiskManager
from kalshi_bot.client import KalshiRestClient
from kalshi_bot.spot_feeds import SpotFeedManager
from kalshi_bot.storage import TradeStore
from kalshi_bot.strategies.base import StrategyContext
from kalshi_bot.strategies.research_fav import (
    ResearchFavoriteZStrategy,
    fixed_stake_contracts,
    minutes_left_k,
    research_z,
)

RV = 0.001  # per sqrt-minute


def make_ctx(
    *,
    secs_left: float = 7 * 60 + 30,
    yes_bid: float = 0.955,
    no_bid: float = 0.04,   # yes_ask = 0.96
    spot: float | None = None,
    z_target: float = 2.5,
    series: str = "KXBTC15M",
    rv: float | None = RV,
    ticker: str = "KXBTC15M-TEST-00",
    strike: float = 50000.0,
) -> StrategyContext:
    now = datetime.now(timezone.utc)
    m = Market(
        ticker=ticker, series_ticker=series, event_ticker=series + "-EV", title="15m",
        status="active", close_time=now + timedelta(seconds=secs_left), coin="BTC",
        contract_type=ContractType.ABOVE, floor_strike=strike,
    )
    book = OrderBook(
        ticker=ticker, yes_bids=[PriceLevel(yes_bid, 500.0)], no_bids=[PriceLevel(no_bid, 500.0)],
        updated_at=time.time(),
    )
    k = minutes_left_k(secs_left)
    if spot is None and rv is None:
        spot = strike * 1.004
    if spot is None:
        # choose spot so z_yes == z_target
        spot = strike * math.exp(z_target * rv * math.sqrt(max(k - 0.5, 0.25)))
    tick = SpotTick(coin="BTC", price=spot, timestamp=time.time(), source="coinbase")
    return StrategyContext(
        market=m, book=book, spot_tick=tick, fair_value=None, recent_spot_return_bps=None,
        available_cash=210.0, max_dollars_per_market=15.0, current_market_exposure=0.0,
        research_rv=rv,
    )


def strat(**kw) -> ResearchFavoriteZStrategy:
    return ResearchFavoriteZStrategy(enabled=True, **kw)


def test_disabled_by_default():
    assert ResearchFavoriteZStrategy().evaluate(make_ctx()) is None


def test_happy_path_yes_favorite_fixed_10_dollar_stake():
    s = strat()
    sig = s.evaluate(make_ctx())
    assert sig is not None
    assert sig.side == Side.YES
    assert sig.limit_price == pytest.approx(0.96)
    # research: C = int(10 / (p + 0.07*p*(1-p)))
    assert sig.contracts == int(10 / (0.96 + 0.07 * 0.96 * 0.04)) == 10
    assert "z=" in sig.reason


def test_no_side_favorite_uses_negated_z():
    # NO ask = 1 - yes_bid = 0.96; spot below strike -> z_yes negative -> z_no positive
    ctx = make_ctx(yes_bid=0.04, no_bid=0.955, z_target=-2.5)
    sig = strat().evaluate(ctx)
    assert sig is not None and sig.side == Side.NO
    assert sig.limit_price == pytest.approx(0.96)


@pytest.mark.parametrize("z,expect", [(1.99, False), (2.0, True), (3.5, True), (-2.5, False)])
def test_z_threshold(z, expect):
    sig = strat().evaluate(make_ctx(z_target=z))
    assert (sig is not None) is expect


@pytest.mark.parametrize(
    "secs,expect",
    [(359, False), (360, True), (480, True), (539, True), (540, False), (300, False), (600, False)],
)
def test_entry_window_k_6_to_8(secs, expect):
    # research k = floor(seconds_left / 60); window 6 <= k <= 8 => 360s <= left < 540s
    sig = strat().evaluate(make_ctx(secs_left=secs + 0.5 if secs not in (359,) else secs))
    assert (sig is not None) is expect


@pytest.mark.parametrize(
    "yes_ask,expect",
    [(0.949, False), (0.95, True), (0.97, True), (0.979, True), (0.98, False), (0.985, False)],
)
def test_price_band_research_half_open(yes_ask, expect):
    sig = strat().evaluate(make_ctx(yes_bid=round(yes_ask - 0.005, 4), no_bid=round(1 - yes_ask, 4)))
    assert (sig is not None) is expect


def test_price_band_inclusive_option():
    ctx = make_ctx(yes_bid=0.975, no_bid=0.02)  # yes_ask = 0.98
    assert strat().evaluate(ctx) is None
    assert strat(max_price_inclusive=True).evaluate(ctx) is not None


@pytest.mark.parametrize("spread,expect", [(0.005, True), (0.01, True), (0.011, False), (0.02, False)])
def test_spread_filter(spread, expect):
    yes_ask = 0.965
    sig = strat().evaluate(make_ctx(yes_bid=round(yes_ask - spread, 4), no_bid=round(1 - yes_ask, 4)))
    assert (sig is not None) is expect


def test_one_trade_per_market():
    s = strat()
    ctx = make_ctx()
    assert s.evaluate(ctx) is not None
    s.mark_traded(ctx.market.ticker)
    assert s.evaluate(ctx) is None
    assert s.evaluate(make_ctx(ticker="KXBTC15M-OTHER-00")) is not None


def test_universe_excludes_non_15m_and_coin_race():
    assert strat().evaluate(make_ctx(series="KXBTCD")) is None
    assert strat().evaluate(make_ctx(series="KXCRYPTOLEAD15M")) is None
    assert strat().evaluate(make_ctx(series="KXZEC15M")) is not None


def test_requires_research_rv_and_sane_strike():
    assert strat().evaluate(make_ctx(rv=None)) is None
    assert strat().evaluate(make_ctx(spot=60000.0)) is None  # >2% away from strike


def test_research_z_formula_matches_engine():
    k = 7
    z = research_z(50100.0, 50000.0, RV, k)
    assert z == pytest.approx(math.log(50100.0 / 50000.0) / (RV * math.sqrt(k - 0.5)))


def test_fixed_stake_contracts_matches_research():
    for p in (0.95, 0.96, 0.97, 0.979):
        assert fixed_stake_contracts(10.0, p) == int(10 / (p + 0.07 * p * (1 - p)))


def test_research_rv_matches_pandas_rolling_std():
    pd = pytest.importorskip("pandas")
    import numpy as np

    rng = np.random.default_rng(7)
    closes = 50000 * np.exp(np.cumsum(rng.normal(0, 0.001, 120)))
    base = 1_700_000_000 - (1_700_000_000 % 60)
    fm = SpotFeedManager(["BTC"])
    for i, c in enumerate(closes):
        fm._candle_closes["BTC"][base + i * 60] = float(c)
    now = base + 120 * 60 + 15  # last completed minute closes at base + 120*60
    series = pd.Series(closes)
    expected = np.log(series).diff().rolling(60, min_periods=30).std().iloc[-1]
    assert fm.research_rv("BTC", now=now) == pytest.approx(float(expected), rel=1e-9)
    # too little history -> None
    fm2 = SpotFeedManager(["BTC"])
    for i, c in enumerate(closes[:10]):
        fm2._candle_closes["BTC"][base + i * 60] = float(c)
    assert fm2.research_rv("BTC", now=base + 10 * 60 + 5) is None


@pytest.mark.asyncio
async def test_paper_state_restore_and_traded_markets(tmp_path):
    settings = Settings(LIVE_TRADING=False, SQLITE_DB_PATH=str(tmp_path / "p.db"))
    store = TradeStore(settings.sqlite_db_path)
    await store.init()
    rest = KalshiRestClient()
    paper = PaperBroker(210.0)
    eng = OrderEngine(settings, rest, RiskManager(settings), paper, store)
    ctx = make_ctx()
    sig = strat().evaluate(ctx)
    order = await eng.submit_signal(sig, ctx.market, ctx.book, spot_age_seconds=0.1)
    assert order.status == OrderStatus.FILLED
    cash_after = paper.cash

    store2 = TradeStore(settings.sqlite_db_path)
    await store2.init()
    paper2 = PaperBroker(210.0)
    risk2 = RiskManager(settings)
    info = await store2.restore_paper(paper2, risk2)
    assert info["fills"] == 1 and info["open_positions"] == 1
    assert paper2.cash == pytest.approx(cash_after)
    assert await store2.filled_tickers() == {ctx.market.ticker}

    # settle, then restore again: realized pnl carries over
    settled = paper.settle_market(ctx.market.ticker, yes_won=True)
    for p in settled:
        await store.log_settlement(p, time.time())
    paper3 = PaperBroker(210.0)
    await store2.restore_paper(paper3, RiskManager(settings))
    assert paper3.cash == pytest.approx(paper.cash)
    assert paper3.wins == 1 and not paper3.positions
    await rest.close()
    await store.close()
    await store2.close()
