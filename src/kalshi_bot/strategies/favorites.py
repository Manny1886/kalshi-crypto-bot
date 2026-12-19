"""Starter Strategy A: High-Probability Favorites (disabled by default).

Buys YES or NO on high-probability contracts (e.g., model_prob >= 0.80, ask <= 0.95)
ONLY when the model probability exceeds ask + exact Kalshi taker fee by at least
min_edge and the bid-ask spread is tight.
"""

from __future__ import annotations

import time

from kalshi_bot.fees import max_affordable_contracts
from kalshi_bot.models import Action, Side, Signal
from kalshi_bot.strategies.base import Strategy, StrategyContext


class HighProbabilityFavoritesStrategy(Strategy):
    name = "high_prob_favorites"

    def __init__(
        self,
        *,
        enabled: bool = False,
        min_prob: float = 0.80,
        max_price: float = 0.95,
        min_edge: float = 0.025,
        max_spread: float = 0.04,
    ) -> None:
        super().__init__(enabled=enabled)
        self.min_prob = min_prob
        self.max_price = max_price
        self.min_edge = min_edge
        self.max_spread = max_spread

    def evaluate(self, ctx: StrategyContext) -> Signal | None:
        if not self.enabled:
            return None

        fv = ctx.fair_value
        if fv.spread is None or fv.spread > self.max_spread:
            return None

        candidates: list[tuple[Side, float, float, float]] = []
        if (
            fv.yes_ask is not None
            and fv.yes_edge is not None
            and fv.p_yes >= self.min_prob
            and fv.yes_ask <= self.max_price
            and fv.yes_edge >= self.min_edge
        ):
            candidates.append((Side.YES, fv.yes_ask, fv.p_yes, fv.yes_edge))

        if (
            fv.no_ask is not None
            and fv.no_edge is not None
            and fv.p_no >= self.min_prob
            and fv.no_ask <= self.max_price
            and fv.no_edge >= self.min_edge
        ):
            candidates.append((Side.NO, fv.no_ask, fv.p_no, fv.no_edge))

        if not candidates:
            return None

        # Pick the side with the highest net edge
        side, ask_price, prob, edge = max(candidates, key=lambda x: x[3])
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
            side=side,
            action=Action.BUY,
            limit_price=ask_price,
            contracts=contracts,
            model_prob=prob,
            net_edge=edge,
            reason=f"favorite p={prob:.3f} ask={ask_price:.3f} edge={edge:+.3f}",
            created_at_mono=time.perf_counter(),
            created_at_ts=time.time(),
        )
