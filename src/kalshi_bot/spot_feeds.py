"""Low-latency async real-time crypto spot feeds with rolling realized volatility.

Connects to public WebSockets:
  - Primary: Coinbase Exchange WS (wss://ws-feed.exchange.coinbase.com)
  - Secondary / Fallback: Binance.US WS (wss://stream.binance.us:9443/stream)

Note on settlement index:
  Kalshi settles crypto contracts on CF Benchmarks Real Time Index (RTI, e.g. BRTI),
  using the simple average of the last 60 seconds before expiration. CF Benchmarks
  RTI is a composite of major USD spot exchanges (including Coinbase). Public
  Coinbase/Binance.US spot feeds closely track RTI in real time without requiring
  a paid CF Benchmarks enterprise license.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from typing import Any

import websockets

from kalshi_bot.models import SpotTick

logger = logging.getLogger(__name__)

COINBASE_WS_URL = "wss://ws-feed.exchange.coinbase.com"
BINANCE_US_WS_BASE = "wss://stream.binance.us:9443/stream"

COINBASE_PRODUCT_MAP: dict[str, str] = {
    "BTC": "BTC-USD",
    "ETH": "ETH-USD",
    "SOL": "SOL-USD",
    "XRP": "XRP-USD",
    "DOGE": "DOGE-USD",
    "BNB": "BNB-USD",
    "HYPE": "HYPE-USD",
    "TON": "TON-USD",
    "LTC": "LTC-USD",
    "BCH": "BCH-USD",
    "ADA": "ADA-USD",
    "AVAX": "AVAX-USD",
    "LINK": "LINK-USD",
    "DOT": "DOT-USD",
    "NEAR": "NEAR-USD",
    "ZEC": "ZEC-USD",
    "SUI": "SUI-USD",
    "SHIB": "SHIB-USD",
    "PEPE": "PEPE-USD",
}

BINANCE_US_SYMBOL_MAP: dict[str, str] = {
    "BTC": "btcusd",
    "ETH": "ethusd",
    "SOL": "solusd",
    "XRP": "xrpusd",
    "DOGE": "dogeusd",
    "BNB": "bnbusd",
    "LTC": "ltcusd",
    "BCH": "bchusd",
    "ADA": "adausd",
    "AVAX": "avaxusd",
    "LINK": "linkusd",
    "DOT": "dotusd",
    "NEAR": "nearusd",
    "ZEC": "zecusd",
    "SUI": "suiusd",
}

MINUTES_PER_YEAR = 525_600.0


class SpotFeedManager:
    """Maintains latest spot prices, short-term price history, and rolling 1m realized vol."""

    def __init__(
        self,
        coins: list[str] | None = None,
        *,
        default_annualized_vol: float = 0.65,
        on_tick: Callable[[SpotTick], Awaitable[None]] | None = None,
    ) -> None:
        self.coins: set[str] = set(
            coins or ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "NEAR", "ZEC", "HYPE", "TON", "ADA", "BCH"]
        )
        # Research-style minute closes keyed by candle START time (epoch s), from
        # Coinbase REST 1-min candles + live ticks bucketed the same way.
        self._candle_closes: dict[str, dict[int, float]] = defaultdict(dict)
        self.seeded_coins: set[str] = set()
        self.default_sigma_per_min = default_annualized_vol / math.sqrt(MINUTES_PER_YEAR)
        self.on_tick = on_tick

        self._latest: dict[str, SpotTick] = {}
        # High-frequency ticks for lag detection: deque[(ts, price)]
        self._recent_ticks: dict[str, deque[tuple[float, float]]] = defaultdict(lambda: deque(maxlen=600))
        # 1-minute bucket closes for realized volatility: deque[(minute_bucket, price)]
        self._minute_closes: dict[str, deque[tuple[int, float]]] = defaultdict(lambda: deque(maxlen=120))

        self._running = False
        self._tasks: list[asyncio.Task[None]] = []
        self.coinbase_connected = False
        self.binance_connected = False

    def record_tick(self, tick: SpotTick) -> None:
        self._latest[tick.coin] = tick
        self._recent_ticks[tick.coin].append((tick.timestamp, tick.price))

        minute_bucket = int(tick.timestamp // 60)
        self._candle_closes[tick.coin][minute_bucket * 60] = tick.price
        cc = self._candle_closes[tick.coin]
        if len(cc) > 400:
            for k in sorted(cc)[:-300]:
                cc.pop(k, None)
        mc = self._minute_closes[tick.coin]
        if mc and mc[-1][0] == minute_bucket:
            mc[-1] = (minute_bucket, tick.price)
        else:
            mc.append((minute_bucket, tick.price))

    def get_latest(self, coin: str) -> SpotTick | None:
        return self._latest.get(coin.upper())

    def spot_age_seconds(self, coin: str, now: float | None = None) -> float | None:
        tick = self.get_latest(coin)
        if tick is None:
            return None
        ref = now if now is not None else time.time()
        return max(0.0, ref - tick.timestamp)

    def recent_return_bps(self, coin: str, lookback_seconds: float, now: float | None = None) -> float | None:
        """Log return in basis points over the last lookback_seconds."""
        ticks = self._recent_ticks.get(coin.upper())
        if not ticks or len(ticks) < 2:
            return None
        ref = now if now is not None else ticks[-1][0]
        cutoff = ref - lookback_seconds
        latest_price = ticks[-1][1]
        base_price: float | None = None
        for ts, px in ticks:
            if ts <= cutoff:
                base_price = px
            else:
                if base_price is None:
                    base_price = px
                break
        if not base_price or base_price <= 0.0 or latest_price <= 0.0:
            return None
        return math.log(latest_price / base_price) * 1e4

    def realized_vol_per_min(self, coin: str, *, min_samples: int = 5) -> float:
        """Compute rolling 1-minute log-return std dev, falling back to default vol."""
        mc = self._minute_closes.get(coin.upper())
        if not mc or len(mc) < min_samples + 1:
            return self.default_sigma_per_min
        rets: list[float] = []
        items = list(mc)
        for i in range(1, len(items)):
            m0, p0 = items[i - 1]
            m1, p1 = items[i]
            dt_min = max(1, m1 - m0)
            if p0 > 0 and p1 > 0:
                rets.append(math.log(p1 / p0) / math.sqrt(dt_min))
        if len(rets) < min_samples:
            return self.default_sigma_per_min
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / max(1, len(rets) - 1)
        sigma = math.sqrt(max(var, 1e-12))
        # Blend gently with prior when sample count is small (< 30 mins)
        weight = min(1.0, len(rets) / 30.0)
        return weight * sigma + (1.0 - weight) * self.default_sigma_per_min

    def research_rv(self, coin: str, now: float | None = None, *, window: int = 60, min_periods: int = 30) -> float | None:
        """Realized vol exactly as /workspace/kalshi-research/build_panel.py.

        rv = std(log returns of 1-min closes over the prior 60 minutes, min 30 periods,
        sample std ddof=1), evaluated at the close of the last completed minute
        (research: rv.reindex(t - 60) where t is the snapshot time).
        Returns None when fewer than min_periods returns are available.
        """
        ref = now if now is not None else time.time()
        last_start = (int(ref // 60) - 1) * 60  # candle start whose close == last minute boundary
        cc = self._candle_closes.get(coin.upper())
        if not cc:
            return None
        # forward-fill missing minutes like research reindex(...).ffill()
        closes: list[float] = []
        keys = sorted(k for k in cc if k <= last_start)
        if not keys:
            return None
        first = max(keys[0], last_start - (window + 5) * 60)
        prev: float | None = None
        for k in keys:
            if k < first:
                prev = cc[k]
        t = first
        while t <= last_start:
            if t in cc:
                prev = cc[t]
            if prev is not None:
                closes.append(prev)
            t += 60
        if len(closes) < 2:
            return None
        rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes)) if closes[i] > 0 and closes[i - 1] > 0]
        rets = rets[-window:]
        if len(rets) < min_periods:
            return None
        mean = sum(rets) / len(rets)
        var = sum((x - mean) ** 2 for x in rets) / (len(rets) - 1)
        return math.sqrt(max(var, 0.0))

    async def seed_history(self) -> None:
        """Seed 1-min closes from Coinbase public REST candles (no auth)."""
        import httpx

        now = int(time.time())
        async with httpx.AsyncClient(timeout=15.0) as client:
            for coin in sorted(self.coins):
                pid = COINBASE_PRODUCT_MAP.get(coin)
                if not pid:
                    continue
                try:
                    resp = await client.get(
                        f"https://api.exchange.coinbase.com/products/{pid}/candles",
                        params={"granularity": 60},
                    )
                    if resp.status_code != 200:
                        logger.warning("Candle seed %s failed: HTTP %s", pid, resp.status_code)
                        continue
                    rows = resp.json()
                    cc = self._candle_closes[coin]
                    for row in rows:
                        start = int(row[0])
                        if start + 60 <= now:  # completed candles only
                            cc.setdefault(start, float(row[4]))
                    self.seeded_coins.add(coin)
                except Exception as exc:
                    logger.warning("Candle seed %s error: %s", pid, exc)
        logger.info("Seeded 1-min candle history for %d coins: %s", len(self.seeded_coins), sorted(self.seeded_coins))

    async def start(self) -> None:
        self._running = True
        self._tasks = [
            asyncio.create_task(self._run_coinbase(), name="spot-coinbase"),
            asyncio.create_task(self._run_binance_us(), name="spot-binance-us"),
        ]

    async def stop(self) -> None:
        self._running = False
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def _emit(self, tick: SpotTick) -> None:
        self.record_tick(tick)
        if self.on_tick:
            await self.on_tick(tick)

    async def _run_coinbase(self) -> None:
        products = [COINBASE_PRODUCT_MAP[c] for c in sorted(self.coins) if c in COINBASE_PRODUCT_MAP]
        reverse_map = {v: k for k, v in COINBASE_PRODUCT_MAP.items()}
        if not products:
            return

        backoff = 1.0
        while self._running:
            try:
                async with websockets.connect(
                    COINBASE_WS_URL, ping_interval=20, ping_timeout=20
                ) as ws:
                    sub = {
                        "type": "subscribe",
                        "product_ids": products,
                        "channels": ["ticker"],
                    }
                    await ws.send(json.dumps(sub))
                    self.coinbase_connected = True
                    backoff = 1.0
                    logger.info("Connected to Coinbase WS for %d pairs", len(products))
                    async for raw in ws:
                        if not self._running:
                            break
                        data: dict[str, Any] = json.loads(raw)
                        if data.get("type") != "ticker":
                            continue
                        pid = data.get("product_id")
                        price_str = data.get("price")
                        if pid in reverse_map and price_str:
                            tick = SpotTick(
                                coin=reverse_map[pid],
                                price=float(price_str),
                                timestamp=time.time(),
                                source="coinbase",
                                bid=float(data["best_bid"]) if data.get("best_bid") else None,
                                ask=float(data["best_ask"]) if data.get("best_ask") else None,
                            )
                            await self._emit(tick)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.coinbase_connected = False
                logger.warning("Coinbase WS error (%s), reconnecting in %.1fs", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)
        self.coinbase_connected = False

    async def _run_binance_us(self) -> None:
        symbols = [BINANCE_US_SYMBOL_MAP[c] for c in sorted(self.coins) if c in BINANCE_US_SYMBOL_MAP]
        reverse_map = {v.upper(): k for k, v in BINANCE_US_SYMBOL_MAP.items()}
        if not symbols:
            return

        streams = "/".join(f"{s}@bookTicker" for s in symbols)
        url = f"{BINANCE_US_WS_BASE}?streams={streams}"
        backoff = 1.0
        while self._running:
            try:
                async with websockets.connect(url, ping_interval=20, ping_timeout=20) as ws:
                    self.binance_connected = True
                    backoff = 1.0
                    logger.info("Connected to Binance.US WS for %d pairs", len(symbols))
                    async for raw in ws:
                        if not self._running:
                            break
                        msg = json.loads(raw)
                        data = msg.get("data", msg)
                        sym = (data.get("s") or "").upper()
                        bid_s = data.get("b")
                        ask_s = data.get("a")
                        if sym in reverse_map and bid_s and ask_s:
                            bid = float(bid_s)
                            ask = float(ask_s)
                            mid = (bid + ask) / 2.0
                            coin = reverse_map[sym]
                            # Prefer Coinbase when fresh (<2s) for shared coins, always record for BNB/others
                            existing = self._latest.get(coin)
                            now = time.time()
                            if existing and existing.source == "coinbase" and (now - existing.timestamp) < 2.0:
                                continue
                            tick = SpotTick(
                                coin=coin,
                                price=mid,
                                timestamp=now,
                                source="binance_us",
                                bid=bid,
                                ask=ask,
                            )
                            await self._emit(tick)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.binance_connected = False
                logger.warning("Binance.US WS error (%s), reconnecting in %.1fs", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)
        self.binance_connected = False
