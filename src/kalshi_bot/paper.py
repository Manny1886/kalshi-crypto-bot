"""Realistic paper-trading broker that simulates fills against the live Kalshi orderbook.

Rules:
  - Taking orders only fill if live orderbook depth is available at or better than limit_price.
  - Walks ask levels (derived from opposite-side bids) to compute exact VWAP and partial fills.
  - Charges exact Kalshi quadratic taker fees on each filled level.
  - Locks collateral until settlement, settles positions when markets close, and tracks
    cash, equity, realized P&L, fees, win rate, and trade count.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass

from kalshi_bot.fees import taker_fee
from kalshi_bot.models import (
    Action,
    Fill,
    Market,
    Order,
    OrderBook,
    OrderStatus,
    Position,
    Side,
)


@dataclass(slots=True)
class PaperStats:
    starting_capital: float
    cash: float
    locked_collateral: float
    equity: float
    realized_pnl: float
    total_fees: float
    total_fills: int
    settled_trades: int
    wins: int
    losses: int
    win_rate: float | None


class PaperBroker:
    """In-memory paper exchange matching orders strictly against live OrderBook liquidity."""

    def __init__(self, starting_capital: float = 210.0) -> None:
        self.starting_capital = starting_capital
        self.cash = starting_capital
        self.total_fees = 0.0
        self.realized_pnl = 0.0
        self.wins = 0
        self.losses = 0
        self.positions: dict[tuple[str, Side], Position] = {}
        self.settled_positions: list[Position] = []
        self.fills: list[Fill] = []

    @property
    def locked_collateral(self) -> float:
        return sum(p.cost_basis for p in self.positions.values() if not p.settled)

    @property
    def equity(self) -> float:
        return self.cash + self.locked_collateral

    def market_exposure(self, ticker: str) -> float:
        return sum(
            p.cost_basis
            for (t, _), p in self.positions.items()
            if t == ticker and not p.settled
        )

    def simulate_limit_buy(
        self,
        order: Order,
        market: Market,
        book: OrderBook,
        *,
        now_ts: float | None = None,
    ) -> list[Fill]:
        """Walk the live orderbook ask levels up to order.limit_price and execute available fills."""
        ts = now_ts if now_ts is not None else time.time()
        if order.action != Action.BUY:
            order.status = OrderStatus.REJECTED
            order.reject_reason = "paper_broker_only_simulates_buy_to_settlement"
            order.updated_at = ts
            return []

        ask_levels = book.ask_levels_for(order.side)
        remaining = order.contracts
        new_fills: list[Fill] = []
        total_notional = 0.0
        total_fee = 0.0
        total_filled = 0

        for lvl in ask_levels:
            if remaining <= 0:
                break
            if lvl.price > order.limit_price + 1e-9:
                break
            avail = int(lvl.size)
            if avail <= 0:
                continue
            take = min(remaining, avail)
            # Check cash affordability at this level
            while take > 0:
                fee = taker_fee(lvl.price, take, fee_multiplier=market.fee_multiplier)
                cost = take * lvl.price + fee
                if cost <= self.cash + 1e-9:
                    break
                take -= 1
            if take <= 0:
                break

            fee = taker_fee(lvl.price, take, fee_multiplier=market.fee_multiplier)
            cost = take * lvl.price + fee
            self.cash -= cost
            self.total_fees += fee
            total_notional += take * lvl.price
            total_fee += fee
            total_filled += take
            remaining -= take

            fill = Fill(
                fill_id=f"paper-{uuid.uuid4().hex[:12]}",
                client_order_id=order.client_order_id,
                exchange_order_id=order.exchange_order_id or f"paper-ord-{order.client_order_id[:8]}",
                ticker=order.ticker,
                side=order.side,
                action=order.action,
                price=lvl.price,
                contracts=take,
                fee=fee,
                timestamp=ts,
                mode="PAPER",
            )
            self.fills.append(fill)
            new_fills.append(fill)

        if total_filled == 0:
            order.status = OrderStatus.CANCELED
            order.reject_reason = "no_liquidity_at_limit_price"
            order.updated_at = ts
            return []

        order.exchange_order_id = order.exchange_order_id or f"paper-ord-{order.client_order_id[:8]}"
        order.filled_contracts = total_filled
        order.avg_fill_price = round(total_notional / total_filled, 5)
        order.total_fee = round(total_fee, 4)
        order.status = OrderStatus.FILLED if total_filled == order.contracts else OrderStatus.PARTIAL
        order.updated_at = ts

        key = (order.ticker, order.side)
        cost_basis = total_notional + total_fee
        if key in self.positions:
            pos = self.positions[key]
            new_count = pos.contracts + total_filled
            pos.avg_entry_price = round(
                (pos.avg_entry_price * pos.contracts + total_notional) / new_count, 5
            )
            pos.contracts = new_count
            pos.total_fees = round(pos.total_fees + total_fee, 4)
            pos.cost_basis = round(pos.cost_basis + cost_basis, 4)
        else:
            self.positions[key] = Position(
                ticker=order.ticker,
                side=order.side,
                contracts=total_filled,
                avg_entry_price=order.avg_fill_price,
                total_fees=round(total_fee, 4),
                cost_basis=round(cost_basis, 4),
                close_time=market.close_time,
            )

        return new_fills

    def settle_market(self, ticker: str, yes_won: bool) -> list[Position]:
        """Settle all open paper positions for ticker given the binary outcome."""
        settled_now: list[Position] = []
        for side in (Side.YES, Side.NO):
            key = (ticker, side)
            pos = self.positions.pop(key, None)
            if pos is None:
                continue
            won = yes_won if side == Side.YES else (not yes_won)
            payout = float(pos.contracts) if won else 0.0
            pnl = payout - pos.cost_basis
            self.cash += payout
            self.realized_pnl += pnl
            if pnl >= 0:
                self.wins += 1
            else:
                self.losses += 1
            pos.settled = True
            pos.settlement_value = payout
            pos.realized_pnl = round(pnl, 4)
            self.settled_positions.append(pos)
            settled_now.append(pos)
        return settled_now

    def stats(self) -> PaperStats:
        settled = self.wins + self.losses
        return PaperStats(
            starting_capital=round(self.starting_capital, 4),
            cash=round(self.cash, 4),
            locked_collateral=round(self.locked_collateral, 4),
            equity=round(self.equity, 4),
            realized_pnl=round(self.realized_pnl, 4),
            total_fees=round(self.total_fees, 4),
            total_fills=len(self.fills),
            settled_trades=settled,
            wins=self.wins,
            losses=self.losses,
            win_rate=round(self.wins / settled, 4) if settled > 0 else None,
        )
