"""Starter Strategy B: Spot-to-Kalshi Lag (disabled by default).

Triggers when real-time spot makes a sharp move (>= min_spot_move_bps over the
recent lookback window) and the Kalshi orderbook lags behind fair value enough
to leave a positive net edge after exact Kalshi taker fees.
"""

from __future__ import annotations

import time

from kalshi_bot.fees import max_affordable_contracts
from kalshi_bot.models import Action, ContractType, Side, Signal
from kalshi_bot.strategies.base import Strategy, StrategyContext


class SpotLagStrategy(Strategy):
    name = "spot_lag"

    def __init__(
        self,
        *,
        enabled: bool = False,
        min_spot_move_bps: float = 12.0,
        min_edge: float = 0.03,
        max_spread: float = 0.05,
        min_price: float = 0.10,
        max_price: float = 0.92,
    ) -> None:
        super().__init__(enabled=enabled)
        self.min_spot_move_bps = min_spot_move_bps
        self.min_edge = min_edge
        self.max_spread = max_spread
        self.min_price = min_price
        self.max_price = max_price

    def evaluate(self, ctx: StrategyContext) -> Signal | None:
        if not self.enabled:
            return None

        move_bps = ctx.recent_spot_return_bps
        if move_bps is None or abs(move_bps) < self.min_spot_move_bps:
            return None

        fv = ctx.fair_value
        if fv.spread is None or fv.spread > self.max_spread:
            return None

        # Directional alignment: up move favors YES on ABOVE (and NO on BELOW)
        if ctx.market.contract_type == ContractType.ABOVE:
            target_side = Side.YES if move_bps > 0 else Side.NO
        elif ctx.market.contract_type == ContractType.BELOW:
            target_side = Side.NO if move_bps > 0 else Side.YES
        else:
            return None

        if target_side == Side.YES:
            ask_price, prob, edge = fv.yes_ask, fv.p_yes, fv.yes_edge
        else:
            ask_price, prob, edge = fv.no_ask, fv.p_no, fv.no_edge

        if ask_price is None or edge is None:
            return None
        if not (self.min_price <= ask_price <= self.max_price):
            return None
        if edge < self.min_edge:
            return None

        remaining_budget = min(
            ctx.available_cash,
            max(0.0, ctx.max_dollars_per_market - ctx.current_market_exposure),
        )
        contracts = max_affordable_contracts(
            remaining_budget,
            ask_price,
            is_maker=False,
            fee_multiplier=ctx.market.fee_multiplier,
            fee_type=ctx.market.fee_type,
        )
        if contracts < 1:
            return None

        return Signal(
            strategy=self.name,
            ticker=ctx.market.ticker,
            side=target_side,
            action=Action.BUY,
            limit_price=ask_price,
            contracts=contracts,
            model_prob=prob,
            net_edge=edge,
            reason=f"spot_lag move={move_bps:+.1f}bps p={prob:.3f} ask={ask_price:.3f} edge={edge:+.3f}",
            created_at_mono=time.perf_counter(),
            created_at_ts=time.time(),
        )
