"""Winning backtested setup from /workspace/kalshi-research (read-only reference).

Research definition (results_rank_ALL5.csv, rank 6 OOS):
    "band 0.95-0.98 @ 6-8m, spot z>=2.0"
    mask = (spread <= 0.03) & (0.95 <= price < 0.98) & (6 <= k <= 8) & (z >= 2.0)
    where k   = (close - t) // 60                      (whole minutes left)
          tau = max(k - 0.5, 0.25)                      (60s RTI averaging window)
          rv  = std(1-min log returns, prior 60 min, min 30, ddof=1)
          z   = ln(spot / strike) / (rv * sqrt(tau))  for YES; negated for NO
    one trade per market: earliest qualifying snapshot (largest k), tie -> higher price side.

Live paper deployment (per Manny's approval) tightens the spread filter to <= $0.01,
uses a fixed $10 stake (whole contracts, as research engine.simulate fixed mode),
holds to settlement, and restricts the universe to 15-minute up/down crypto series.
"""

from __future__ import annotations

import math
import time

from kalshi_bot.fees import taker_fee
from kalshi_bot.models import Action, ContractType, Side, Signal
from kalshi_bot.strategies.base import Strategy, StrategyContext

EXCLUDED_SERIES = {"KXCRYPTOLEAD15M", "KXCRYPTOCOMP15M"}


def is_fifteen_min_updown(series_ticker: str, frequency: str | None = None) -> bool:
    if series_ticker in EXCLUDED_SERIES:
        return False
    if frequency is not None and frequency != "fifteen_min":
        return False
    return series_ticker.endswith("15M")


def minutes_left_k(seconds_to_close: float) -> int:
    """Research k = (close - t) // 60."""
    return int(math.floor(seconds_to_close / 60.0))


def research_z(spot: float, strike: float, rv_per_min: float, k: int) -> float:
    tau = max(k - 0.5, 0.25)
    return math.log(spot / strike) / (rv_per_min * math.sqrt(tau))


def fixed_stake_contracts(stake: float, price: float, fee_multiplier: float = 1.0) -> int:
    """Research engine.simulate fixed mode: C = int(stake / (p + 0.07*p*(1-p)))."""
    if price <= 0.0 or price >= 1.0 or stake <= 0.0:
        return 0
    unit = price + 0.07 * fee_multiplier * price * (1.0 - price)
    c = int(stake / unit)
    while c > 0 and c * price + taker_fee(price, c, fee_multiplier=fee_multiplier) > stake + 1e-9:
        c -= 1
    return c


class ResearchFavoriteZStrategy(Strategy):
    name = "research_fav_95_98_6_8m_z2"

    def __init__(
        self,
        *,
        enabled: bool = False,
        min_price: float = 0.95,
        max_price: float = 0.98,
        max_price_inclusive: bool = False,
        k_min: int = 6,
        k_max: int = 8,
        min_z: float = 2.0,
        max_spread: float = 0.01,
        stake_dollars: float = 10.0,
    ) -> None:
        super().__init__(enabled=enabled)
        self.min_price = min_price
        self.max_price = max_price
        self.max_price_inclusive = max_price_inclusive
        self.k_min = k_min
        self.k_max = k_max
        self.min_z = min_z
        self.max_spread = max_spread
        self.stake_dollars = stake_dollars
        self.traded_markets: set[str] = set()
        self.evaluations = 0
        self.in_window_evaluations = 0
        self.last_reject_reasons: dict[str, int] = {}

    def mark_traded(self, ticker: str) -> None:
        self.traded_markets.add(ticker)

    def _reject(self, reason: str) -> None:
        self.last_reject_reasons[reason] = self.last_reject_reasons.get(reason, 0) + 1
        return None

    def _in_band(self, price: float) -> bool:
        if price < self.min_price - 1e-9:
            return False
        if self.max_price_inclusive:
            return price <= self.max_price + 1e-9
        return price < self.max_price - 1e-9

    def params(self) -> dict:
        return {
            "price_band": [self.min_price, self.max_price],
            "max_price_inclusive": self.max_price_inclusive,
            "k_minutes_left": [self.k_min, self.k_max],
            "window_seconds_left": [self.k_min * 60, (self.k_max + 1) * 60],
            "min_z": self.min_z,
            "max_spread": self.max_spread,
            "stake_dollars": self.stake_dollars,
            "one_trade_per_market": True,
            "hold_to_settlement": True,
        }

    def evaluate(self, ctx: StrategyContext) -> Signal | None:
        if not self.enabled:
            return None
        self.evaluations += 1
        m = ctx.market
        if not is_fifteen_min_updown(m.series_ticker):
            return self._reject("not_15m_updown_series")
        if m.contract_type != ContractType.ABOVE or not m.floor_strike or m.floor_strike <= 0:
            return self._reject("not_above_contract_or_missing_strike")
        if m.ticker in self.traded_markets:
            return self._reject("already_traded_market")

        secs = m.seconds_to_close()
        k = minutes_left_k(secs)
        if not (self.k_min <= k <= self.k_max):
            return self._reject("outside_6_8m_window")
        self.in_window_evaluations += 1

        rv = ctx.research_rv
        if rv is None or rv <= 0.0 or rv != rv:
            return self._reject("rv_unavailable")
        spot = ctx.spot_tick.price
        strike = m.floor_strike
        # bad strike data guard, as research load(): drop if |spot_open/strike - 1| > 2%... use spot here
        if abs(spot / strike - 1.0) > 0.02:
            return self._reject("spot_strike_mismatch_gt_2pct")

        book = ctx.book
        yes_bid, yes_ask = book.best_yes_bid, book.best_yes_ask
        if yes_bid is None or yes_ask is None or not (0 < yes_bid <= yes_ask < 1):
            return self._reject("one_sided_or_invalid_book")
        spread = round(yes_ask - yes_bid, 4)
        if spread > self.max_spread + 1e-9:
            return self._reject("spread_gt_max")

        z_yes = research_z(spot, strike, rv, k)
        cands: list[tuple[Side, float, float]] = []
        no_ask = round(1.0 - yes_bid, 4)
        if self._in_band(yes_ask) and z_yes >= self.min_z - 1e-9:
            cands.append((Side.YES, yes_ask, z_yes))
        if self._in_band(no_ask) and -z_yes >= self.min_z - 1e-9:
            cands.append((Side.NO, no_ask, -z_yes))
        if not cands:
            return self._reject("no_side_in_band_with_z")

        # tie -> higher price side (research pick_first)
        side, price, z = max(cands, key=lambda c: c[1])
        contracts = fixed_stake_contracts(self.stake_dollars, price, m.fee_multiplier)
        if contracts < 1:
            return self._reject("stake_too_small")

        from statistics import NormalDist

        return Signal(
            strategy=self.name,
            ticker=m.ticker,
            side=side,
            action=Action.BUY,
            limit_price=price,
            contracts=contracts,
            model_prob=round(NormalDist().cdf(z), 6),
            net_edge=round(NormalDist().cdf(z) - price, 6),
            reason=(
                f"research_fav k={k} ({secs:.0f}s left) {side.value} ask={price:.4f} "
                f"spread={spread:.4f} z={z:.3f} rv={rv:.6f} spot={spot} strike={strike}"
            ),
            created_at_mono=time.perf_counter(),
            created_at_ts=time.time(),
        )
