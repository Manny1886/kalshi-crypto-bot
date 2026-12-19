"""Pluggable Strategy base class and evaluation context."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from kalshi_bot.models import FairValueResult, Market, OrderBook, Signal, SpotTick


@dataclass(slots=True)
class StrategyContext:
    market: Market
    book: OrderBook
    spot_tick: SpotTick
    fair_value: FairValueResult
    recent_spot_return_bps: float | None
    available_cash: float
    max_dollars_per_market: float
    current_market_exposure: float
    research_rv: float | None = None  # research-style 60x1m realized vol (per sqrt-minute)


class Strategy(ABC):
    """Base interface for all Kalshi trading strategies.

    Strategies are disabled by default until backtests approve them.
    """

    name: str = "base"

    def __init__(self, *, enabled: bool = False) -> None:
        self.enabled = enabled

    @abstractmethod
    def evaluate(self, ctx: StrategyContext) -> Signal | None:
        """Return a Signal if the strategy wants to trade, else None."""
