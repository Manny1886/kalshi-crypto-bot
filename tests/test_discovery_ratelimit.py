"""Discovery must keep previously seen markets when a series fetch is rate-limited."""

from datetime import datetime, timedelta, timezone

import pytest

from kalshi_bot.discovery import CryptoMarketDiscovery
from kalshi_bot.models import SeriesInfo


class FakeRest:
    def __init__(self):
        self.fail: set[str] = set()
        close = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        self.close = close

    async def get_series(self, *, category=None):
        return [
            {"ticker": "KXBTC15M", "title": "BTC 15 min", "frequency": "fifteen_min"},
            {"ticker": "KXETH15M", "title": "ETH 15 min", "frequency": "fifteen_min"},
        ]

    async def get_markets(self, *, series_ticker=None, status="open", limit=200, cursor=None):
        if series_ticker in self.fail:
            raise RuntimeError("429 too many requests")
        return ([{
            "ticker": f"{series_ticker}-T", "event_ticker": series_ticker, "title": "x",
            "status": "active", "close_time": self.close, "strike_type": "greater_or_equal",
            "floor_strike": 100.0,
        }], "")


@pytest.mark.asyncio
async def test_rate_limited_series_keeps_cached_markets():
    rest = FakeRest()
    d = CryptoMarketDiscovery(rest, fifteen_min_only=True)
    await d.refresh_markets()
    assert set(d.markets) == {"KXBTC15M-T", "KXETH15M-T"}
    rest.fail.add("KXETH15M")
    await d.refresh_markets()
    assert set(d.markets) == {"KXBTC15M-T", "KXETH15M-T"}
    assert d.rate_limited_series_last_refresh == ["KXETH15M"]
