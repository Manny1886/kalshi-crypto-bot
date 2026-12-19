"""Risk manager with hard pre-trade checks, rate limits, stale-data guards, and kill switch."""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone

from kalshi_bot.config import Settings
from kalshi_bot.fees import maker_fee, taker_fee
from kalshi_bot.models import Market, OrderBook, Signal


@dataclass(slots=True)
class RiskDecision:
    allowed: bool
    reason: str = "ok"


class RiskManager:
    """Enforces capital, exposure, loss, frequency, expiry, and data-freshness limits."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.kill_switch_active: bool = False
        self.kill_switch_reason: str | None = None
        self.daily_realized_pnl: float = 0.0
        self._daily_date: str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self._order_timestamps: deque[float] = deque()

    def _roll_day_if_needed(self, now_dt: datetime) -> None:
        day = now_dt.strftime("%Y-%m-%d")
        if day != self._daily_date:
            self._daily_date = day
            self.daily_realized_pnl = 0.0
            if self.kill_switch_reason and "daily loss limit" in self.kill_switch_reason.lower():
                self.kill_switch_active = False
                self.kill_switch_reason = None

    def trigger_kill_switch(self, reason: str) -> None:
        self.kill_switch_active = True
        self.kill_switch_reason = reason

    def reset_kill_switch(self) -> None:
        self.kill_switch_active = False
        self.kill_switch_reason = None

    def record_realized_pnl(self, pnl_dollars: float, *, now: datetime | None = None) -> None:
        ref = now or datetime.now(timezone.utc)
        self._roll_day_if_needed(ref)
        self.daily_realized_pnl += pnl_dollars
        if self.daily_realized_pnl <= -self.settings.daily_loss_limit_dollars:
            self.trigger_kill_switch(
                f"Daily loss limit breached ({self.daily_realized_pnl:.2f} <= -{self.settings.daily_loss_limit_dollars:.2f})"
            )

    def record_order_submitted(self, now_ts: float | None = None) -> None:
        ts = now_ts if now_ts is not None else time.time()
        self._order_timestamps.append(ts)
        self._prune_order_timestamps(ts)

    def _prune_order_timestamps(self, now_ts: float) -> None:
        cutoff = now_ts - 60.0
        while self._order_timestamps and self._order_timestamps[0] < cutoff:
            self._order_timestamps.popleft()

    def orders_last_minute(self, now_ts: float | None = None) -> int:
        ts = now_ts if now_ts is not None else time.time()
        self._prune_order_timestamps(ts)
        return len(self._order_timestamps)

    def check_order(
        self,
        signal: Signal,
        market: Market,
        *,
        available_cash: float,
        current_market_exposure: float,
        total_open_exposure: float,
        spot_age_seconds: float | None,
        book: OrderBook | None,
        now_dt: datetime | None = None,
        now_ts: float | None = None,
    ) -> RiskDecision:
        ref_dt = now_dt or datetime.now(timezone.utc)
        ref_ts = now_ts if now_ts is not None else time.time()
        self._roll_day_if_needed(ref_dt)

        if self.kill_switch_active:
            return RiskDecision(False, f"kill_switch_active: {self.kill_switch_reason}")

        if self.daily_realized_pnl <= -self.settings.daily_loss_limit_dollars:
            self.trigger_kill_switch("Daily loss limit breached")
            return RiskDecision(False, "daily_loss_limit_breached")

        if signal.contracts < self.settings.min_order_contracts:
            return RiskDecision(False, f"below_min_contracts ({signal.contracts})")

        if not (0.001 <= signal.limit_price <= 0.999):
            return RiskDecision(False, f"invalid_limit_price ({signal.limit_price})")

        # Stale-data protection
        if spot_age_seconds is None or spot_age_seconds > self.settings.stale_spot_max_seconds:
            return RiskDecision(False, f"stale_spot_data (age={spot_age_seconds})")

        if book is None or (ref_ts - book.updated_at) > self.settings.stale_book_max_seconds:
            book_age = None if book is None else round(ref_ts - book.updated_at, 2)
            return RiskDecision(False, f"stale_orderbook_data (age={book_age})")

        # Final-N-seconds blackout
        secs_left = market.seconds_to_close(ref_dt)
        if secs_left <= 0:
            return RiskDecision(False, "market_closed")
        if (
            not self.settings.allow_final_seconds_trading
            and secs_left < self.settings.no_trade_final_seconds
        ):
            return RiskDecision(
                False,
                f"final_seconds_blackout ({secs_left:.1f}s < {self.settings.no_trade_final_seconds:.0f}s)",
            )

        # Orders-per-minute throttle
        if self.orders_last_minute(ref_ts) >= self.settings.max_orders_per_minute:
            return RiskDecision(False, f"max_orders_per_minute ({self.settings.max_orders_per_minute})")

        # Capital & exposure checks
        fee = (
            maker_fee(
                signal.limit_price,
                signal.contracts,
                fee_multiplier=market.fee_multiplier,
                fee_type=market.fee_type,
            )
            if signal.is_maker
            else taker_fee(
                signal.limit_price,
                signal.contracts,
                fee_multiplier=market.fee_multiplier,
            )
        )
        order_cost = signal.contracts * signal.limit_price + fee

        if order_cost > available_cash + 1e-9:
            return RiskDecision(False, f"insufficient_cash (need={order_cost:.2f}, avail={available_cash:.2f})")

        if current_market_exposure + order_cost > self.settings.max_dollars_per_market + 1e-9:
            return RiskDecision(
                False,
                f"max_dollars_per_market ({current_market_exposure + order_cost:.2f} > {self.settings.max_dollars_per_market:.2f})",
            )

        if total_open_exposure + order_cost > self.settings.max_open_exposure_dollars + 1e-9:
            return RiskDecision(
                False,
                f"max_open_exposure ({total_open_exposure + order_cost:.2f} > {self.settings.max_open_exposure_dollars:.2f})",
            )

        return RiskDecision(True, "ok")
