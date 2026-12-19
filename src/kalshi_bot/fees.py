"""Exact Kalshi fee schedule math and price-level rounding.

Verified against Kalshi Fee Schedule (effective Jul 7, 2026) and /trade-api/v2/series:
  - Standard taker fee: ceil_to_0.0001(0.07 * fee_multiplier * C * P * (1 - P))
  - Maker fee (for series with fee_type == 'quadratic_with_maker_fees'):
      ceil_to_0.0001(0.0175 * fee_multiplier * C * P * (1 - P))
  - Some series have fee_multiplier == 0 (zero fee).
  - Direct API members are billed rounded up to $0.0001 (1/100th of a cent).
  - Standard tapered_deci_cent price grid:
      $0.0010 increments in [0.001, 0.10] and [0.90, 0.999],
      $0.0100 increments in [0.10, 0.90].
"""

from __future__ import annotations

import math

TAKER_RATE = 0.07
MAKER_RATE = 0.0175
FEE_PRECISION = 10_000  # $0.0001 rounding increment


def _ceil_subcent(raw_dollars: float) -> float:
    if raw_dollars <= 0.0:
        return 0.0
    return math.ceil(raw_dollars * FEE_PRECISION - 1e-9) / FEE_PRECISION


def taker_fee(price: float, contracts: int | float, fee_multiplier: float = 1.0) -> float:
    """Compute Kalshi taker fee in dollars for contracts at price (in dollars 0..1)."""
    if contracts <= 0 or fee_multiplier <= 0.0 or price <= 0.0 or price >= 1.0:
        return 0.0
    raw = TAKER_RATE * fee_multiplier * float(contracts) * price * (1.0 - price)
    return _ceil_subcent(raw)


def maker_fee(
    price: float,
    contracts: int | float,
    fee_multiplier: float = 1.0,
    fee_type: str = "quadratic",
) -> float:
    """Compute Kalshi maker fee in dollars.

    Standard 'quadratic' series have $0 maker fee; 'quadratic_with_maker_fees'
    charges 0.0175 * fee_multiplier * C * P * (1 - P).
    """
    if fee_type != "quadratic_with_maker_fees":
        return 0.0
    if contracts <= 0 or fee_multiplier <= 0.0 or price <= 0.0 or price >= 1.0:
        return 0.0
    raw = MAKER_RATE * fee_multiplier * float(contracts) * price * (1.0 - price)
    return _ceil_subcent(raw)


def fee_per_contract(
    price: float,
    *,
    is_maker: bool = False,
    fee_multiplier: float = 1.0,
    fee_type: str = "quadratic",
) -> float:
    """Per-contract fee in dollars (for 1 contract)."""
    if is_maker:
        return maker_fee(price, 1, fee_multiplier=fee_multiplier, fee_type=fee_type)
    return taker_fee(price, 1, fee_multiplier=fee_multiplier)


def breakeven_probability(
    price: float,
    *,
    is_maker: bool = False,
    fee_multiplier: float = 1.0,
    fee_type: str = "quadratic",
) -> float:
    """Minimum win probability required to break even on a $1 binary contract."""
    return price + fee_per_contract(
        price, is_maker=is_maker, fee_multiplier=fee_multiplier, fee_type=fee_type
    )


def round_to_kalshi_tick(
    price: float,
    *,
    structure: str = "tapered_deci_cent",
    direction: str = "nearest",
) -> float:
    """Round a dollar price to Kalshi's valid price grid, clamped to [0.001, 0.999]."""
    clamped = min(max(price, 0.001), 0.999)
    if structure == "tapered_deci_cent" and (clamped < 0.10 or clamped > 0.90):
        step = 0.001
    else:
        step = 0.01

    scaled = clamped / step
    if direction == "down":
        ticks = math.floor(scaled + 1e-12)
    elif direction == "up":
        ticks = math.ceil(scaled - 1e-12)
    else:
        ticks = round(scaled)

    rounded = round(ticks * step, 4)
    return min(max(rounded, 0.001), 0.999)


def max_affordable_contracts(
    budget_dollars: float,
    price: float,
    *,
    is_maker: bool = False,
    fee_multiplier: float = 1.0,
    fee_type: str = "quadratic",
) -> int:
    """Largest whole contract count whose total cost (C * price + fee) fits in budget."""
    if budget_dollars <= 0.0 or price <= 0.0 or price >= 1.0:
        return 0
    unit_est = price + fee_per_contract(
        price, is_maker=is_maker, fee_multiplier=fee_multiplier, fee_type=fee_type
    )
    c = int(budget_dollars / unit_est)
    while c > 0:
        f = (
            maker_fee(price, c, fee_multiplier=fee_multiplier, fee_type=fee_type)
            if is_maker
            else taker_fee(price, c, fee_multiplier=fee_multiplier)
        )
        if c * price + f <= budget_dollars + 1e-9:
            return c
        c -= 1
    return 0
