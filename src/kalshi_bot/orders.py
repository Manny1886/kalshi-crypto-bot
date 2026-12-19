"""Order execution engine with idempotent client order IDs, cancel/replace, fill tracking, and reconciliation."""

from __future__ import annotations

import hashlib
import logging
import time
import uuid
from collections import deque
from typing import Any

from kalshi_bot.client import KalshiRestClient
from kalshi_bot.config import Settings
from kalshi_bot.fees import round_to_kalshi_tick
from kalshi_bot.models import (
    Action,
    Fill,
    Market,
    Order,
    OrderBook,
    OrderStatus,
    Position,
    Side,
    Signal,
)
from kalshi_bot.paper import PaperBroker
from kalshi_bot.risk import RiskManager
from kalshi_bot.storage import TradeStore

logger = logging.getLogger(__name__)


def make_idempotent_order_id(
    strategy: str,
    ticker: str,
    side: Side,
    bucket_seconds: int = 5,
    now_ts: float | None = None,
) -> str:
    """Deterministic UUIDv5-style client_order_id to prevent duplicate orders within a short window."""
    ts = now_ts if now_ts is not None else time.time()
    bucket = int(ts // max(1, bucket_seconds))
    raw = f"{strategy}:{ticker}:{side.value}:{bucket}".encode("utf-8")
    digest = hashlib.sha256(raw).digest()[:16]
    return str(uuid.UUID(bytes=digest, version=4))


class OrderEngine:
    """Routes orders to PaperBroker (default) or live KalshiRestClient (only when LIVE_TRADING=true + creds)."""

    def __init__(
        self,
        settings: Settings,
        rest_client: KalshiRestClient,
        risk_manager: RiskManager,
        paper_broker: PaperBroker,
        store: TradeStore,
    ) -> None:
        self.settings = settings
        self.rest = rest_client
        self.risk = risk_manager
        self.paper = paper_broker
        self.store = store

        self.orders: dict[str, Order] = {}
        self.live_positions: dict[tuple[str, Side], Position] = {}
        self.live_cash: float = settings.starting_capital
        self._latencies_ms: deque[float] = deque(maxlen=500)

    @property
    def is_live(self) -> bool:
        return self.settings.is_live_mode

    def available_cash(self) -> float:
        return self.live_cash if self.is_live else self.paper.cash

    def total_open_exposure(self) -> float:
        if self.is_live:
            return sum(p.cost_basis for p in self.live_positions.values() if not p.settled)
        return self.paper.locked_collateral

    def market_exposure(self, ticker: str) -> float:
        if self.is_live:
            return sum(
                p.cost_basis
                for (t, _), p in self.live_positions.items()
                if t == ticker and not p.settled
            )
        return self.paper.market_exposure(ticker)

    def latency_stats_ms(self) -> dict[str, float | int | None]:
        if not self._latencies_ms:
            return {"count": 0, "avg_ms": None, "p50_ms": None, "p95_ms": None, "max_ms": None}
        vals = sorted(self._latencies_ms)
        n = len(vals)
        return {
            "count": n,
            "avg_ms": round(sum(vals) / n, 3),
            "p50_ms": round(vals[n // 2], 3),
            "p95_ms": round(vals[min(n - 1, int(n * 0.95))], 3),
            "max_ms": round(vals[-1], 3),
        }

    async def submit_signal(
        self,
        signal: Signal,
        market: Market,
        book: OrderBook | None,
        *,
        spot_age_seconds: float | None,
        idempotency_window_s: int = 5,
    ) -> Order:
        """Validate signal against RiskManager and execute via PaperBroker or Kalshi REST."""
        await self.store.log_signal(signal)

        cid = make_idempotent_order_id(
            signal.strategy,
            signal.ticker,
            signal.side,
            bucket_seconds=idempotency_window_s,
            now_ts=signal.created_at_ts,
        )
        if cid in self.orders:
            logger.debug("Idempotent duplicate signal ignored: %s", cid)
            return self.orders[cid]

        price = round_to_kalshi_tick(
            signal.limit_price, structure=market.price_level_structure, direction="nearest"
        )
        now_ts = time.time()
        order = Order(
            client_order_id=cid,
            ticker=signal.ticker,
            side=signal.side,
            action=signal.action,
            limit_price=price,
            contracts=signal.contracts,
            strategy=signal.strategy,
            status=OrderStatus.PENDING,
            created_at=now_ts,
            updated_at=now_ts,
            post_only=signal.post_only,
        )

        decision = self.risk.check_order(
            signal,
            market,
            available_cash=self.available_cash(),
            current_market_exposure=self.market_exposure(market.ticker),
            total_open_exposure=self.total_open_exposure(),
            spot_age_seconds=spot_age_seconds,
            book=book,
            now_ts=now_ts,
        )
        if not decision.allowed:
            order.status = OrderStatus.REJECTED
            order.reject_reason = decision.reason
            order.signal_to_order_ms = round((time.perf_counter() - signal.created_at_mono) * 1000.0, 3)
            self.orders[cid] = order
            await self.store.upsert_order(order, self.settings.mode_label)
            logger.info("Order rejected by risk (%s): %s %s", decision.reason, signal.ticker, signal.side.value)
            return order

        self.risk.record_order_submitted(now_ts)
        self.orders[cid] = order

        if not self.is_live:
            assert book is not None
            fills = self.paper.simulate_limit_buy(order, market, book, now_ts=now_ts)
            latency_ms = round((time.perf_counter() - signal.created_at_mono) * 1000.0, 3)
            order.signal_to_order_ms = latency_ms
            self._latencies_ms.append(latency_ms)
            await self.store.upsert_order(order, "PAPER")
            for f in fills:
                await self.store.log_fill(f)
            logger.info(
                "[PAPER] %s %s %s %d@%.4f -> %s (filled=%d, fee=$%.4f, latency=%.2fms)",
                signal.strategy,
                signal.ticker,
                signal.side.value,
                signal.contracts,
                price,
                order.status.value,
                order.filled_contracts,
                order.total_fee,
                latency_ms,
            )
            return order

        # Live execution path (only reachable when LIVE_TRADING=true AND credentials exist)
        try:
            resp = await self.rest.create_order(
                ticker=order.ticker,
                client_order_id=order.client_order_id,
                side=order.side,
                action=order.action,
                price_dollars=order.limit_price,
                contracts=order.contracts,
                post_only=order.post_only,
                exchange_index=market.exchange_index,
            )
            ord_data = resp.get("order", resp)
            order.exchange_order_id = ord_data.get("order_id")
            order.status = OrderStatus.OPEN
            order.updated_at = time.time()
        except Exception as exc:
            order.status = OrderStatus.REJECTED
            order.reject_reason = f"exchange_error: {exc}"
            order.updated_at = time.time()
            logger.error("[LIVE] Order submission failed for %s: %s", order.ticker, exc)

        latency_ms = round((time.perf_counter() - signal.created_at_mono) * 1000.0, 3)
        order.signal_to_order_ms = latency_ms
        self._latencies_ms.append(latency_ms)
        await self.store.upsert_order(order, "LIVE")
        return order

    async def cancel_order(self, client_order_id: str) -> bool:
        order = self.orders.get(client_order_id)
        if not order or order.status in (OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED):
            return False
        if self.is_live and order.exchange_order_id:
            await self.rest.cancel_order(order.exchange_order_id)
        order.status = OrderStatus.CANCELED
        order.updated_at = time.time()
        await self.store.upsert_order(order, self.settings.mode_label)
        return True

    async def cancel_replace(
        self, client_order_id: str, new_price: float, new_contracts: int | None = None
    ) -> Order | None:
        """Amend an open order's price/size (or cancel and replace in paper mode)."""
        order = self.orders.get(client_order_id)
        if not order or order.status not in (OrderStatus.OPEN, OrderStatus.PARTIAL):
            return None
        target_contracts = new_contracts if new_contracts is not None else order.contracts
        new_cid = str(uuid.uuid4())

        if self.is_live and order.exchange_order_id:
            await self.rest.amend_order(
                order.exchange_order_id,
                ticker=order.ticker,
                side=order.side,
                action=order.action,
                client_order_id=order.client_order_id,
                updated_client_order_id=new_cid,
                price_dollars=new_price,
                contracts=target_contracts,
            )

        order.limit_price = round_to_kalshi_tick(new_price)
        order.contracts = target_contracts
        order.updated_at = time.time()
        await self.store.upsert_order(order, self.settings.mode_label)
        return order

    async def handle_live_fill(self, msg: dict[str, Any]) -> Fill | None:
        """Ingest a fill notification from Kalshi WebSocket 'fill' channel."""
        fill_id = str(msg.get("trade_id") or msg.get("fill_id") or uuid.uuid4().hex)
        order_id = msg.get("order_id")
        ticker = msg.get("market_ticker") or msg.get("ticker")
        if not ticker:
            return None
        side = Side.YES if str(msg.get("side", "yes")).lower() == "yes" else Side.NO
        action = Action.BUY if str(msg.get("action", "buy")).lower() == "buy" else Action.SELL
        price = float(msg.get("yes_price_dollars") or msg.get("price_dollars") or 0.0)
        if side == Side.NO and "no_price_dollars" in msg:
            price = float(msg["no_price_dollars"])
        count = int(float(msg.get("count_fp") or msg.get("count") or 0))
        fee = float(msg.get("fee_dollars") or 0.0)
        ts = time.time()

        matched_cid = ""
        for cid, o in self.orders.items():
            if o.exchange_order_id == order_id:
                matched_cid = cid
                o.filled_contracts += count
                o.total_fee = round(o.total_fee + fee, 4)
                o.status = OrderStatus.FILLED if o.filled_contracts >= o.contracts else OrderStatus.PARTIAL
                o.updated_at = ts
                await self.store.upsert_order(o, "LIVE")
                break

        fill = Fill(
            fill_id=fill_id,
            client_order_id=matched_cid,
            exchange_order_id=order_id,
            ticker=ticker,
            side=side,
            action=action,
            price=price,
            contracts=count,
            fee=fee,
            timestamp=ts,
            mode="LIVE",
        )
        await self.store.log_fill(fill)
        return fill

    async def reconcile_positions(self) -> dict[tuple[str, Side], Position]:
        """Reconcile local position state with Kalshi REST (live) or PaperBroker (paper)."""
        if not self.is_live:
            return self.paper.positions

        bal = await self.rest.get_balance()
        if "balance" in bal:
            self.live_cash = float(bal["balance"]) / 100.0
        elif "balance_dollars" in bal:
            self.live_cash = float(bal["balance_dollars"])

        raw_positions = await self.rest.get_positions()
        reconciled: dict[tuple[str, Side], Position] = {}
        for rp in raw_positions:
            ticker = rp.get("ticker")
            pos_val = int(float(rp.get("position_fp") or rp.get("position") or 0))
            if not ticker or pos_val == 0:
                continue
            side = Side.YES if pos_val > 0 else Side.NO
            contracts = abs(pos_val)
            exposure = float(rp.get("market_exposure_dollars") or (float(rp.get("market_exposure") or 0) / 100.0))
            reconciled[(ticker, side)] = Position(
                ticker=ticker,
                side=side,
                contracts=contracts,
                avg_entry_price=round(exposure / contracts, 4) if contracts else 0.0,
                total_fees=float(rp.get("fees_paid_dollars") or 0.0),
                cost_basis=exposure,
            )
        self.live_positions = reconciled
        return self.live_positions
