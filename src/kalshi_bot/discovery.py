"""Continuous auto-discovery of all open Kalshi crypto series and markets."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Any

from kalshi_bot.client import KalshiRestClient
from kalshi_bot.models import ContractType, Market, SeriesInfo

logger = logging.getLogger(__name__)

# Ordered longest/most-specific first to avoid substring collisions
COIN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("BTC", re.compile(r"(?:^KXBTC|\bBITCOIN\b|\bBTC\b)", re.IGNORECASE)),
    ("ETH", re.compile(r"(?:^KXETH|\bETHEREUM\b|\bETH\b)", re.IGNORECASE)),
    ("SOL", re.compile(r"(?:^KXSOL|\bSOLANA\b|\bSOL\b)", re.IGNORECASE)),
    ("XRP", re.compile(r"(?:^KXXRP|\bRIPPLE\b|\bXRP\b)", re.IGNORECASE)),
    ("DOGE", re.compile(r"(?:^KXDOGE|\bDOGECOIN\b|\bDOGE\b)", re.IGNORECASE)),
    ("BNB", re.compile(r"(?:^KXBNB|\bBNB\b)", re.IGNORECASE)),
    ("LTC", re.compile(r"(?:^KXLTC|\bLITECOIN\b|\bLTC\b)", re.IGNORECASE)),
    ("BCH", re.compile(r"(?:^KXBCH|\bBCH\b)", re.IGNORECASE)),
    ("ADA", re.compile(r"(?:^KXADA|\bCARDANO\b|\bADA\b)", re.IGNORECASE)),
    ("AVAX", re.compile(r"(?:^KXAVAX|\bAVALANCHE\b|\bAVAX\b)", re.IGNORECASE)),
    ("LINK", re.compile(r"(?:^KXLINK|\bCHAINLINK\b|\bLINK\b)", re.IGNORECASE)),
    ("DOT", re.compile(r"(?:^KXDOT|\bPOLKADOT\b|\bDOT\b)", re.IGNORECASE)),
    ("NEAR", re.compile(r"(?:^KXNEAR|\bNEAR\b)", re.IGNORECASE)),
    ("ZEC", re.compile(r"(?:^KXZEC|\bZCASH\b|\bZEC\b)", re.IGNORECASE)),
    ("SUI", re.compile(r"(?:^KXSUI|\bSUI\b)", re.IGNORECASE)),
    ("HYPE", re.compile(r"(?:^KXHYPE|\bHYPERLIQUID\b|\bHYPE\b)", re.IGNORECASE)),
    ("SHIB", re.compile(r"(?:^KXSHIB|\bSHIB\b)", re.IGNORECASE)),
    ("PEPE", re.compile(r"(?:^KXPEPE|\bPEPE\b)", re.IGNORECASE)),
]

# High-liquidity / high-frequency series prioritized when capping tracked markets
PRIORITY_FREQUENCIES = {"fifteen_min": 0, "hourly": 1, "daily": 2, "weekly": 3, "monthly": 4}


def infer_coin(ticker: str, title: str = "") -> str | None:
    for coin, pat in COIN_PATTERNS:
        if pat.search(ticker) or (title and pat.search(title)):
            return coin
    return None


def _parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc)


def _opt_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _infer_contract_type(raw: dict[str, Any], floor_strike: float | None, cap_strike: float | None) -> ContractType:
    st = (raw.get("strike_type") or "").lower()
    if st in ("greater", "greater_or_equal") or (floor_strike is not None and cap_strike is None):
        return ContractType.ABOVE
    if st in ("less", "less_or_equal") or (cap_strike is not None and floor_strike is None):
        return ContractType.BELOW
    if st in ("between", "range") or (floor_strike is not None and cap_strike is not None):
        return ContractType.RANGE
    return ContractType.UNKNOWN


def parse_market(raw: dict[str, Any], series: SeriesInfo) -> Market | None:
    close_time = _parse_dt(raw.get("close_time"))
    if close_time is None:
        return None
    floor_strike = _opt_float(raw.get("floor_strike"))
    cap_strike = _opt_float(raw.get("cap_strike"))
    ticker = raw["ticker"]
    title = raw.get("title", "")
    coin = series.coin or infer_coin(ticker, title)

    return Market(
        ticker=ticker,
        series_ticker=series.ticker,
        event_ticker=raw.get("event_ticker", ""),
        title=title,
        status=raw.get("status", ""),
        close_time=close_time,
        open_time=_parse_dt(raw.get("open_time")),
        coin=coin,
        contract_type=_infer_contract_type(raw, floor_strike, cap_strike),
        floor_strike=floor_strike,
        cap_strike=cap_strike,
        yes_bid=_opt_float(raw.get("yes_bid_dollars")),
        yes_ask=_opt_float(raw.get("yes_ask_dollars")),
        no_bid=_opt_float(raw.get("no_bid_dollars")),
        no_ask=_opt_float(raw.get("no_ask_dollars")),
        last_price=_opt_float(raw.get("last_price_dollars")),
        volume=_opt_float(raw.get("volume_fp")) or 0.0,
        open_interest=_opt_float(raw.get("open_interest_fp")) or 0.0,
        fee_type=series.fee_type,
        fee_multiplier=series.fee_multiplier,
        exchange_index=int(raw.get("exchange_index") or 0),
        price_level_structure=raw.get("price_level_structure") or "tapered_deci_cent",
    )


class CryptoMarketDiscovery:
    """Discovers and continuously refreshes open Kalshi crypto series and markets."""

    def __init__(
        self,
        rest_client: KalshiRestClient,
        *,
        max_tracked_markets: int = 60,
        concurrency: int = 3,
        fifteen_min_only: bool = False,
    ) -> None:
        self.rest = rest_client
        self.max_tracked_markets = max_tracked_markets
        self.fifteen_min_only = fifteen_min_only
        self._sem = asyncio.Semaphore(concurrency)
        self.series: dict[str, SeriesInfo] = {}
        self.markets: dict[str, Market] = {}
        # last successful open-market list per series, reused if a refresh is rate-limited
        self._series_cache: dict[str, list[Market]] = {}
        self.rate_limited_series_last_refresh: list[str] = []
        self.last_refresh_at: float = 0.0

    async def refresh_series(self) -> list[SeriesInfo]:
        raw_series = await self.rest.get_series(category="Crypto")
        parsed: dict[str, SeriesInfo] = {}
        for s in raw_series:
            ticker = s.get("ticker")
            if not ticker:
                continue
            title = s.get("title", "")
            parsed[ticker] = SeriesInfo(
                ticker=ticker,
                title=title,
                frequency=s.get("frequency", "unknown"),
                fee_type=s.get("fee_type") or "quadratic",
                fee_multiplier=float(s.get("fee_multiplier") if s.get("fee_multiplier") is not None else 1.0),
                coin=infer_coin(ticker, title),
            )
        self.series = parsed
        return list(parsed.values())

    async def _fetch_series_open_markets(self, series: SeriesInfo) -> tuple[list[Market], bool]:
        """Return (open markets, ok). ok=False means the fetch failed (e.g. 429 after retries)."""
        async with self._sem:
            try:
                raw_markets, _ = await self.rest.get_markets(
                    series_ticker=series.ticker, status="open", limit=50
                )
            except Exception as exc:
                logger.warning("Discovery fetch failed for %s: %s", series.ticker, exc)
                return [], False
        out: list[Market] = []
        now = datetime.now(timezone.utc)
        for rm in raw_markets:
            m = parse_market(rm, series)
            if m and m.seconds_to_close(now) > 0:
                out.append(m)
        return out, True

    async def refresh_markets(self) -> dict[str, Market]:
        if not self.series:
            await self.refresh_series()

        # Prioritize short-duration & known-coin series first
        ordered_series = sorted(
            self.series.values(),
            key=lambda s: (
                0 if s.coin else 1,
                PRIORITY_FREQUENCIES.get(s.frequency, 10),
                s.ticker,
            ),
        )

        # Query all known-coin series + top remaining series concurrently
        target_series = [s for s in ordered_series if s.coin or s.frequency in PRIORITY_FREQUENCIES]
        if self.fifteen_min_only:
            target_series = [
                s for s in target_series
                if s.frequency == "fifteen_min"
                and s.ticker.endswith("15M")
                and s.ticker not in ("KXCRYPTOLEAD15M", "KXCRYPTOCOMP15M")
            ]
        batches = await asyncio.gather(*(self._fetch_series_open_markets(s) for s in target_series))

        all_open: list[Market] = []
        failed: list[str] = []
        now = datetime.now(timezone.utc)
        for s, (b, ok) in zip(target_series, batches):
            if ok:
                self._series_cache[s.ticker] = b
                all_open.extend(b)
            else:
                # keep the last known markets for this series instead of dropping them
                failed.append(s.ticker)
                all_open.extend(m for m in self._series_cache.get(s.ticker, []) if m.seconds_to_close(now) > 0)
        self.rate_limited_series_last_refresh = failed
        if failed:
            logger.warning("Discovery: %d series failed this refresh, kept cached markets: %s", len(failed), failed)

        # Prioritize 15-min markets first, then highest volume / nearest close
        def _rank(m: Market) -> tuple[int, float, float]:
            freq = self.series.get(m.series_ticker, SeriesInfo(m.series_ticker, "", "")).frequency
            freq_rank = PRIORITY_FREQUENCIES.get(freq, 10)
            return (freq_rank, -m.volume, m.seconds_to_close())

        all_open.sort(key=_rank)
        selected = all_open[: self.max_tracked_markets]
        self.markets = {m.ticker: m for m in selected}
        self.last_refresh_at = asyncio.get_running_loop().time()
        logger.info(
            "Discovery refreshed: %d crypto series, %d open markets found, %d tracked",
            len(self.series),
            len(all_open),
            len(self.markets),
        )
        return self.markets

    def active_coins(self) -> list[str]:
        return sorted({m.coin for m in self.markets.values() if m.coin})
