"""Normal-distribution fair-value engine matching /workspace/kalshi-research/engine.py.

Settlement model:
  Kalshi crypto contracts settle on the simple average of the last 60 seconds of
  CF Benchmarks RTI before close_time (effectively centered near close - 30s).
  Therefore effective variance horizon tau_minutes = max(minutes_left - 0.5, 0.25).

  For an ABOVE contract (spot >= floor_strike):
      z = ln(spot / floor_strike) / (sigma_per_min * sqrt(tau_minutes))
      p_yes = Phi(z)

  For a BELOW contract (spot <= cap_strike):
      z = ln(spot / cap_strike) / (sigma_per_min * sqrt(tau_minutes))
      p_yes = 1 - Phi(z)

  For a RANGE contract (floor_strike <= spot <= cap_strike):
      p_yes = Phi(z_floor) - Phi(z_cap)

  Net edge after exact Kalshi fees (taking the ask):
      yes_edge = p_yes - yes_ask - fee(yes_ask)
      no_edge  = p_no  - no_ask  - fee(no_ask)
"""

from __future__ import annotations

import math
import time
from datetime import datetime, timezone
from statistics import NormalDist

from kalshi_bot.fees import fee_per_contract
from kalshi_bot.models import ContractType, FairValueResult, Market, OrderBook

_NORM = NormalDist()


def probability_above(spot: float, strike: float, sigma_per_min: float, tau_minutes: float) -> tuple[float, float]:
    """Return (P(S_T >= strike), z_score)."""
    if spot <= 0.0 or strike <= 0.0:
        raise ValueError("spot and strike must be positive")
    denom = max(sigma_per_min * math.sqrt(max(tau_minutes, 1e-4)), 1e-9)
    z = math.log(spot / strike) / denom
    p = _NORM.cdf(z)
    return min(max(p, 1e-6), 1.0 - 1e-6), z


def compute_fair_value(
    market: Market,
    spot: float,
    sigma_per_min: float,
    book: OrderBook | None = None,
    *,
    now: datetime | None = None,
    is_maker: bool = False,
) -> FairValueResult | None:
    """Compute fair probability and net edge after Kalshi fees and spread."""
    if not market.coin or spot <= 0.0 or sigma_per_min <= 0.0:
        return None

    ref = now or datetime.now(timezone.utc)
    secs_left = market.seconds_to_close(ref)
    if secs_left <= 0.0:
        return None

    mins_left = secs_left / 60.0
    # Adjust for 60s RTI settlement averaging window (variance ~ k - 0.5 minutes)
    tau_minutes = max(mins_left - 0.5, 0.25)

    p_yes: float
    z_score: float | None = None

    if market.contract_type == ContractType.ABOVE and market.floor_strike:
        p_yes, z_score = probability_above(spot, market.floor_strike, sigma_per_min, tau_minutes)
    elif market.contract_type == ContractType.BELOW and market.cap_strike:
        p_above, z_ab = probability_above(spot, market.cap_strike, sigma_per_min, tau_minutes)
        p_yes = 1.0 - p_above
        z_score = -z_ab
    elif market.contract_type == ContractType.RANGE and market.floor_strike and market.cap_strike:
        p_above_floor, _ = probability_above(spot, market.floor_strike, sigma_per_min, tau_minutes)
        p_above_cap, _ = probability_above(spot, market.cap_strike, sigma_per_min, tau_minutes)
        p_yes = min(max(p_above_floor - p_above_cap, 1e-6), 1.0 - 1e-6)
        mid_strike = math.sqrt(market.floor_strike * market.cap_strike)
        _, z_score = probability_above(spot, mid_strike, sigma_per_min, tau_minutes)
    else:
        return None

    p_no = 1.0 - p_yes

    yes_ask = book.best_yes_ask if (book and book.best_yes_ask is not None) else market.yes_ask
    no_ask = book.best_no_ask if (book and book.best_no_ask is not None) else market.no_ask
    spread = book.yes_spread if (book and book.yes_spread is not None) else (
        round(market.yes_ask - market.yes_bid, 4)
        if (market.yes_ask is not None and market.yes_bid is not None)
        else None
    )

    yes_fee = (
        fee_per_contract(
            yes_ask,
            is_maker=is_maker,
            fee_multiplier=market.fee_multiplier,
            fee_type=market.fee_type,
        )
        if yes_ask is not None
        else None
    )
    no_fee = (
        fee_per_contract(
            no_ask,
            is_maker=is_maker,
            fee_multiplier=market.fee_multiplier,
            fee_type=market.fee_type,
        )
        if no_ask is not None
        else None
    )

    yes_edge = round(p_yes - yes_ask - yes_fee, 5) if (yes_ask is not None and yes_fee is not None) else None
    no_edge = round(p_no - no_ask - no_fee, 5) if (no_ask is not None and no_fee is not None) else None

    return FairValueResult(
        ticker=market.ticker,
        coin=market.coin,
        spot=spot,
        p_yes=round(p_yes, 6),
        p_no=round(p_no, 6),
        z_score=round(z_score, 4) if z_score is not None else None,
        sigma_per_min=sigma_per_min,
        tau_minutes=round(tau_minutes, 4),
        yes_ask=yes_ask,
        no_ask=no_ask,
        yes_fee=yes_fee,
        no_fee=no_fee,
        yes_edge=yes_edge,
        no_edge=no_edge,
        spread=spread,
        computed_at=time.time(),
    )
