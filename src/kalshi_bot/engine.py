"""Main async BotEngine coordinating discovery, spot feeds, books, fair value, strategies, and orders."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any

from kalshi_bot.auth import KalshiSigner
from kalshi_bot.client import KalshiRestClient, KalshiWebSocketClient
from kalshi_bot.config import Settings
from kalshi_bot.discovery import CryptoMarketDiscovery
from kalshi_bot.fair_value import compute_fair_value
from kalshi_bot.models import FairValueResult, OrderBook, SpotTick
from kalshi_bot.orders import OrderEngine
from kalshi_bot.paper import PaperBroker
from kalshi_bot.risk import RiskManager
from kalshi_bot.spot_feeds import SpotFeedManager
from kalshi_bot.storage import TradeStore
from kalshi_bot.strategies import (
    ResearchFavoriteZStrategy,
    HighProbabilityFavoritesStrategy,
    SpotLagStrategy,
    Strategy,
    StrategyContext,
)

logger = logging.getLogger(__name__)


class BotEngine:
    """Top-level async orchestrator for the Kalshi crypto bot."""

    def __init__(self, settings: Settings, strategies: list[Strategy] | None = None) -> None:
        self.settings = settings
        self.signer: KalshiSigner | None = None
        if settings.has_credentials:
            assert settings.kalshi_api_key_id and settings.kalshi_private_key_path
            self.signer = KalshiSigner.from_file(
                settings.kalshi_api_key_id, settings.kalshi_private_key_path
            )

        self.rest = KalshiRestClient(base_url=settings.rest_base_url, signer=self.signer)
        self.discovery = CryptoMarketDiscovery(
            self.rest,
            max_tracked_markets=settings.max_tracked_markets,
            fifteen_min_only=settings.fifteen_min_only,
        )
        self.risk = RiskManager(settings)
        self.paper = PaperBroker(starting_capital=settings.starting_capital)
        self.store = TradeStore(settings.sqlite_db_path)
        self.orders = OrderEngine(settings, self.rest, self.risk, self.paper, self.store)
        self.spot_feeds = SpotFeedManager(
            default_annualized_vol=settings.default_annualized_vol,
            on_tick=self._on_spot_tick,
        )
        self.ws_client: KalshiWebSocketClient | None = None
        if self.signer is not None:
            self.ws_client = KalshiWebSocketClient(
                settings.ws_url,
                self.signer,
                on_orderbook=self._on_orderbook_update,
                on_fill=self._on_ws_fill,
            )

        self.strategies: list[Strategy] = strategies if strategies is not None else [
            HighProbabilityFavoritesStrategy(
                enabled=settings.strategy_favorites_enabled,
                min_prob=settings.favorites_min_prob,
                max_price=settings.favorites_max_price,
                min_edge=settings.favorites_min_edge,
                max_spread=settings.favorites_max_spread,
            ),
            SpotLagStrategy(
                enabled=settings.strategy_lag_enabled,
                min_spot_move_bps=settings.lag_min_spot_move_bps,
                min_edge=settings.lag_min_edge,
                max_spread=settings.lag_max_spread,
            ),
            ResearchFavoriteZStrategy(
                enabled=settings.strategy_research_fav_enabled,
                min_price=settings.research_fav_min_price,
                max_price=settings.research_fav_max_price,
                max_price_inclusive=settings.research_fav_max_price_inclusive,
                k_min=settings.research_fav_k_min,
                k_max=settings.research_fav_k_max,
                min_z=settings.research_fav_min_z,
                max_spread=settings.research_fav_max_spread,
                stake_dollars=settings.research_fav_stake_dollars,
            ),
        ]
        self.research_strategies = [s for s in self.strategies if isinstance(s, ResearchFavoriteZStrategy)]
        # series liquidity: volume traded over the lookback window, per 15m series
        self.series_recent_volume: dict[str, float] = {}
        self.restored_state: dict[str, Any] = {}

        self.orderbooks: dict[str, OrderBook] = {}
        self.fair_values: dict[str, FairValueResult] = {}
        self.started_at: float = 0.0
        self.evaluations_count: int = 0
        self.signals_count: int = 0
        self._running = False
        self._tasks: list[asyncio.Task[None]] = []
        self._eval_lock = asyncio.Lock()

    async def start(self) -> None:
        self.started_at = time.time()
        self._running = True
        await self.store.init()
        await self._restore_paper_state()
        logger.info(
            "Starting Kalshi BotEngine in %s mode (%s) | strategies=%s",
            self.settings.mode_label,
            self.settings.rest_base_url,
            [(s.name, s.enabled) for s in self.strategies],
        )

        # Initial market discovery
        await self.discovery.refresh_markets()
        coins = self.discovery.active_coins()
        if coins:
            self.spot_feeds.coins.update(coins)

        await self.spot_feeds.seed_history()
        await self.spot_feeds.start()
        await self._refresh_series_liquidity()
        self._tasks.append(asyncio.create_task(self._discovery_loop(), name="discovery-loop"))
        self._tasks.append(asyncio.create_task(self._candle_seed_loop(), name="candle-seed-loop"))

        if self.ws_client is not None:
            await self.ws_client.subscribe_markets(
                list(self.discovery.markets.keys()), include_fills=self.settings.is_live_mode
            )
            self._tasks.append(
                asyncio.create_task(
                    self.ws_client.run(include_fills=self.settings.is_live_mode),
                    name="kalshi-ws",
                )
            )
        else:
            # Public unauthenticated REST polling for orderbooks in paper mode without API keys
            self._tasks.append(
                asyncio.create_task(self._orderbook_poll_loop(), name="orderbook-poll-loop")
            )

        self._tasks.append(asyncio.create_task(self._settlement_loop(), name="settlement-loop"))

    async def stop(self) -> None:
        self._running = False
        if self.ws_client is not None:
            await self.ws_client.stop()
        await self.spot_feeds.stop()
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        await self.rest.close()
        await self.store.close()
        logger.info("Kalshi BotEngine stopped cleanly.")

    async def _restore_paper_state(self) -> None:
        if self.settings.is_live_mode or not self.settings.paper_restore_state:
            return
        try:
            self.restored_state = await self.store.restore_paper(self.paper, self.risk)
            traded = await self.store.filled_tickers()
            for s in self.research_strategies:
                s.traded_markets.update(traded)
            if self.restored_state.get("fills") or traded:
                logger.info("Restored paper state from %s: %s, traded markets=%d",
                            self.settings.sqlite_db_path, self.restored_state, len(traded))
        except Exception:
            logger.exception("Paper state restore failed")

    async def _refresh_series_liquidity(self) -> None:
        now = int(time.time())
        since = now - int(self.settings.research_fav_liquidity_lookback_hours * 3600)
        for s in list(self.discovery.series.values()):
            if s.frequency != "fifteen_min" or not s.ticker.endswith("15M"):
                continue
            try:
                data = await self.rest.request(
                    "GET", "/markets",
                    params={"series_ticker": s.ticker, "limit": 200, "min_close_ts": since, "max_close_ts": now},
                )
                self.series_recent_volume[s.ticker] = round(
                    sum(float(m.get("volume_fp") or 0) for m in data.get("markets", [])), 2
                )
            except Exception as exc:
                logger.debug("Liquidity refresh failed for %s: %s", s.ticker, exc)

    async def _candle_seed_loop(self) -> None:
        n = 0
        while self._running:
            await asyncio.sleep(300.0)
            if not self._running:
                break
            try:
                await self.spot_feeds.seed_history()
                n += 1
                if n % 12 == 0:
                    await self._refresh_series_liquidity()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Candle reseed failed: %s", exc)

    async def _discovery_loop(self) -> None:
        while self._running:
            await asyncio.sleep(self.settings.discovery_refresh_seconds)
            if not self._running:
                break
            try:
                await self.discovery.refresh_markets()
                if self.ws_client is not None and self.ws_client.connected:
                    await self.ws_client.subscribe_markets(
                        list(self.discovery.markets.keys()),
                        include_fills=self.settings.is_live_mode,
                    )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Discovery refresh failed: %s", exc)

    async def _orderbook_poll_loop(self) -> None:
        sem = asyncio.Semaphore(8)

        async def _poll_one(ticker: str) -> None:
            async with sem:
                try:
                    book = await self.rest.get_orderbook(ticker, depth=10)
                    await self._on_orderbook_update(book)
                except Exception as exc:
                    logger.debug("Orderbook poll error for %s: %s", ticker, exc)

        while self._running:
            tickers = list(self.discovery.markets.keys())
            if tickers:
                await asyncio.gather(*(_poll_one(t) for t in tickers))
            await asyncio.sleep(self.settings.orderbook_poll_seconds)

    async def _settlement_loop(self) -> None:
        """Check closed paper positions against Kalshi market results and settle P&L."""
        while self._running:
            await asyncio.sleep(15.0)
            if not self._running or self.settings.is_live_mode:
                continue
            now = datetime.now(timezone.utc)
            open_tickers = {
                t
                for (t, _), pos in self.paper.positions.items()
                # close_time None = restored from SQLite after a restart; check via API
                if not pos.settled and (pos.close_time is None or pos.close_time <= now)
            }
            for ticker in open_tickers:
                try:
                    raw = await self.rest.get_market(ticker)
                    if raw.get("close_time"):
                        ct = datetime.fromisoformat(raw["close_time"].replace("Z", "+00:00"))
                        for (t, _), pos in self.paper.positions.items():
                            if t == ticker and pos.close_time is None:
                                pos.close_time = ct
                        if ct > now:
                            continue
                    result = (raw.get("result") or "").lower()
                    if result in ("yes", "no"):
                        settled = self.paper.settle_market(ticker, yes_won=(result == "yes"))
                        for pos in settled:
                            self.risk.record_realized_pnl(pos.realized_pnl)
                            await self.store.log_settlement(pos, time.time())
                            logger.info(
                                "[PAPER SETTLE] %s %s result=%s pnl=$%+.4f",
                                pos.ticker,
                                pos.side.value,
                                result,
                                pos.realized_pnl,
                            )
                except Exception as exc:
                    logger.debug("Settlement check failed for %s: %s", ticker, exc)

    async def _on_ws_fill(self, msg: dict[str, Any]) -> None:
        await self.orders.handle_live_fill(msg)

    async def _on_spot_tick(self, tick: SpotTick) -> None:
        # Evaluate tracked markets for this coin when a fresh spot tick arrives
        for market in list(self.discovery.markets.values()):
            if market.coin == tick.coin and market.ticker in self.orderbooks:
                await self._evaluate_market(market.ticker)

    async def _on_orderbook_update(self, book: OrderBook) -> None:
        self.orderbooks[book.ticker] = book
        await self._evaluate_market(book.ticker)

    async def _evaluate_market(self, ticker: str) -> None:
        market = self.discovery.markets.get(ticker)
        book = self.orderbooks.get(ticker)
        if not market or not book or not market.coin:
            return
        spot_tick = self.spot_feeds.get_latest(market.coin)
        if spot_tick is None:
            return

        research_rv = self.spot_feeds.research_rv(market.coin)
        sigma = research_rv if research_rv else self.spot_feeds.realized_vol_per_min(market.coin)
        fv = compute_fair_value(market, spot_tick.price, sigma, book)
        if fv is None:
            return

        self.fair_values[ticker] = fv
        self.evaluations_count += 1

        move_bps = self.spot_feeds.recent_return_bps(
            market.coin, self.settings.lag_lookback_seconds
        )
        spot_age = self.spot_feeds.spot_age_seconds(market.coin)

        async with self._eval_lock:
            for strat in self.strategies:
                if not strat.enabled:
                    continue
                ctx = StrategyContext(
                    market=market,
                    book=book,
                    spot_tick=spot_tick,
                    fair_value=fv,
                    recent_spot_return_bps=move_bps,
                    available_cash=self.orders.available_cash(),
                    max_dollars_per_market=self.settings.max_dollars_per_market,
                    current_market_exposure=self.orders.market_exposure(ticker),
                    research_rv=research_rv,
                )
                signal = strat.evaluate(ctx)
                if signal is not None:
                    self.signals_count += 1
                    order = await self.orders.submit_signal(
                        signal, market, book, spot_age_seconds=spot_age
                    )
                    if isinstance(strat, ResearchFavoriteZStrategy) and order.filled_contracts > 0:
                        # one trade per market (a risk-rejected or unfilled attempt may retry in-window)
                        strat.mark_traded(ticker)

    def health_snapshot(self) -> dict[str, Any]:
        return {
            "status": "ok" if self._running else "stopped",
            "mode": self.settings.mode_label,
            "env": self.settings.kalshi_env,
            "uptime_seconds": round(time.time() - self.started_at, 1) if self.started_at else 0.0,
            "kill_switch_active": self.risk.kill_switch_active,
            "kill_switch_reason": self.risk.kill_switch_reason,
            "feeds": {
                "coinbase_ws": self.spot_feeds.coinbase_connected,
                "binance_us_ws": self.spot_feeds.binance_connected,
                "kalshi_ws": self.ws_client.connected if self.ws_client else False,
            },
            "discovered_series": len(self.discovery.series),
            "tracked_markets": len(self.discovery.markets),
            "orderbooks_cached": len(self.orderbooks),
            "fifteen_min_only": self.settings.fifteen_min_only,
            "live_trading_flag": self.settings.live_trading,
        }

    def _universe_snapshot(self) -> list[dict[str, Any]]:
        out = []
        now = time.time()
        for ticker, m in sorted(self.discovery.markets.items(), key=lambda kv: (kv[1].series_ticker, kv[0])):
            book = self.orderbooks.get(ticker)
            tick = self.spot_feeds.get_latest(m.coin) if m.coin else None
            spread = None
            if book and book.best_yes_bid is not None and book.best_yes_ask is not None:
                spread = round(book.best_yes_ask - book.best_yes_bid, 4)
            out.append({
                "series": m.series_ticker,
                "ticker": ticker,
                "coin": m.coin,
                "strike": m.floor_strike,
                "seconds_to_close": round(m.seconds_to_close(), 0),
                "yes_bid": book.best_yes_bid if book else None,
                "yes_ask": book.best_yes_ask if book else None,
                "spread": spread,
                "book_age_s": round(now - book.updated_at, 1) if book else None,
                "spot": tick.price if tick else None,
                "spot_age_s": round(now - tick.timestamp, 1) if tick else None,
                "spot_live": bool(tick and now - tick.timestamp <= self.settings.stale_spot_max_seconds),
                "series_volume_lookback": self.series_recent_volume.get(m.series_ticker),
            })
        return out

    def stats_snapshot(self) -> dict[str, Any]:
        paper_stats = self.paper.stats()
        return {
            "mode": self.settings.mode_label,
            "live_trading_flag": self.settings.live_trading,
            "strategies": [
                {"name": s.name, "enabled": s.enabled} for s in self.strategies
            ],
            "research_strategy": [
                {
                    "name": s.name,
                    "enabled": s.enabled,
                    "params": s.params(),
                    "traded_markets": len(s.traded_markets),
                    "evaluations": s.evaluations,
                    "in_window_evaluations": s.in_window_evaluations,
                    "reject_reasons": dict(sorted(s.last_reject_reasons.items(), key=lambda kv: -kv[1])),
                }
                for s in self.research_strategies
            ],
            "universe_15m": self._universe_snapshot(),
            "research_rv_per_min": {
                c: (round(v, 8) if (v := self.spot_feeds.research_rv(c)) is not None else None)
                for c in sorted(self.spot_feeds._latest)
            },
            "restored_state": self.restored_state,
            "evaluations": self.evaluations_count,
            "signals": self.signals_count,
            "orders_total": len(self.orders.orders),
            "latency_ms": self.orders.latency_stats_ms(),
            "risk": {
                "kill_switch_active": self.risk.kill_switch_active,
                "daily_realized_pnl": round(self.risk.daily_realized_pnl, 4),
                "orders_last_minute": self.risk.orders_last_minute(),
                "max_open_exposure_dollars": self.settings.max_open_exposure_dollars,
                "current_open_exposure": round(self.orders.total_open_exposure(), 4),
            },
            "paper": {
                "starting_capital": paper_stats.starting_capital,
                "cash": paper_stats.cash,
                "locked_collateral": paper_stats.locked_collateral,
                "equity": paper_stats.equity,
                "realized_pnl": paper_stats.realized_pnl,
                "total_fees": paper_stats.total_fees,
                "total_fills": paper_stats.total_fills,
                "settled_trades": paper_stats.settled_trades,
                "wins": paper_stats.wins,
                "losses": paper_stats.losses,
                "win_rate": paper_stats.win_rate,
            },
            "spot_prices": {
                c: {
                    "price": t.price,
                    "source": t.source,
                    "age_s": round(time.time() - t.timestamp, 2),
                }
                for c, t in sorted(self.spot_feeds._latest.items())
            },
        }
