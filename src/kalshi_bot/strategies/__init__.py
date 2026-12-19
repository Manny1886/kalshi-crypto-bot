"""Pluggable strategy interface and built-in starter strategies."""

from kalshi_bot.strategies.base import Strategy, StrategyContext
from kalshi_bot.strategies.favorites import HighProbabilityFavoritesStrategy
from kalshi_bot.strategies.lag import SpotLagStrategy
from kalshi_bot.strategies.research_fav import ResearchFavoriteZStrategy

__all__ = [
    "Strategy",
    "StrategyContext",
    "HighProbabilityFavoritesStrategy",
    "SpotLagStrategy",
    "ResearchFavoriteZStrategy",
]
