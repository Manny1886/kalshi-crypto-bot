"""Core domain models for markets, orderbooks, spot feeds, signals, orders, and fills."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Literal


class Side(str, Enum):
    YES = "yes"
    NO = "no"


class Action(str, Enum):
    BUY = "buy"
    SELL = "sell"


class OrderStatus(str, Enum):
    PENDING = "pending"
    OPEN = "open"
    PARTIAL = "partial"
    FILLED = "filled"
    CANCELED = "canceled"
    REJECTED = "rejected"


class ContractType(str, Enum):
    ABOVE = "above"        # Spot >= floor_strike
    BELOW = "below"        # Spot <= cap_strike
    RANGE = "range"        # floor_strike <= Spot <= cap_strike
    UNKNOWN = "unknown"


@dataclass(slots=True)
class SeriesInfo:
    ticker: str
    title: str
    frequency: str
    fee_type: str = "quadratic"
    fee_multiplier: float = 1.0
    coin: str | None = None


@dataclass(slots=True)
class Market:
    ticker: str
    series_ticker: str
    event_ticker: str
    title: str
    status: str
    close_time: datetime
    open_time: datetime | None = None
    coin: str | None = None
    contract_type: ContractType = ContractType.UNKNOWN
    floor_strike: float | None = None
    cap_strike: float | None = None
    yes_bid: float | None = None
    yes_ask: float | None = None
    no_bid: float | None = None
    no_ask: float | None = None
    last_price: float | None = None
    volume: float = 0.0
    open_interest: float = 0.0
    fee_type: str = "quadratic"
    fee_multiplier: float = 1.0
    exchange_index: int = 0
    price_level_structure: str = "tapered_deci_cent"

    def seconds_to_close(self, now: datetime | None = None) -> float:
        ref = now or datetime.now(timezone.utc)
        return (self.close_time - ref).total_seconds()


@dataclass(slots=True)
class PriceLevel:
    price: float   # Dollars in [0.001, 0.999]
    size: float    # Contracts (fixed-point float, e.g. 120.0)


@dataclass(slots=True)
class OrderBook:
    """Kalshi orderbook stores YES bids and NO bids.

    Crossing the book:
      - Buying YES takes against NO bids at yes_ask = 1.0 - no_bid_price.
      - Buying NO takes against YES bids at no_ask = 1.0 - yes_bid_price.
    """

    ticker: str
    yes_bids: list[PriceLevel] = field(default_factory=list)  # sorted descending by price
    no_bids: list[PriceLevel] = field(default_factory=list)   # sorted descending by price
    updated_at: float = 0.0  # epoch seconds

    @property
    def best_yes_bid(self) -> float | None:
        return self.yes_bids[0].price if self.yes_bids else None

    @property
    def best_no_bid(self) -> float | None:
        return self.no_bids[0].price if self.no_bids else None

    @property
    def best_yes_ask(self) -> float | None:
        if not self.no_bids:
            return None
        return round(1.0 - self.no_bids[0].price, 4)

    @property
    def best_no_ask(self) -> float | None:
        if not self.yes_bids:
            return None
        return round(1.0 - self.yes_bids[0].price, 4)

    @property
    def yes_spread(self) -> float | None:
        if self.best_yes_bid is None or self.best_yes_ask is None:
            return None
        return round(self.best_yes_ask - self.best_yes_bid, 4)

    def ask_levels_for(self, side: Side) -> list[PriceLevel]:
        """Return synthetic ask levels sorted ascending by ask price."""
        source = self.no_bids if side == Side.YES else self.yes_bids
        return [PriceLevel(price=round(1.0 - lvl.price, 4), size=lvl.size) for lvl in source]


@dataclass(slots=True)
class SpotTick:
    coin: str
    price: float
    timestamp: float       # epoch seconds
    source: str
    bid: float | None = None
    ask: float | None = None


@dataclass(slots=True)
class FairValueResult:
    ticker: str
    coin: str
    spot: float
    p_yes: float
    p_no: float
    z_score: float | None
    sigma_per_min: float
    tau_minutes: float
    yes_ask: float | None
    no_ask: float | None
    yes_fee: float | None
    no_fee: float | None
    yes_edge: float | None
    no_edge: float | None
    spread: float | None
    computed_at: float


@dataclass(slots=True)
class Signal:
    strategy: str
    ticker: str
    side: Side
    action: Action
    limit_price: float
    contracts: int
    model_prob: float
    net_edge: float
    reason: str
    created_at_mono: float   # time.perf_counter() for latency measurement
    created_at_ts: float     # time.time()
    post_only: bool = False
    is_maker: bool = False


@dataclass(slots=True)
class Order:
    client_order_id: str
    ticker: str
    side: Side
    action: Action
    limit_price: float
    contracts: int
    strategy: str
    status: OrderStatus = OrderStatus.PENDING
    exchange_order_id: str | None = None
    filled_contracts: int = 0
    avg_fill_price: float = 0.0
    total_fee: float = 0.0
    created_at: float = 0.0
    updated_at: float = 0.0
    signal_to_order_ms: float | None = None
    reject_reason: str | None = None
    post_only: bool = False


@dataclass(slots=True)
class Fill:
    fill_id: str
    client_order_id: str
    exchange_order_id: str | None
    ticker: str
    side: Side
    action: Action
    price: float
    contracts: int
    fee: float
    timestamp: float
    mode: Literal["PAPER", "LIVE"] = "PAPER"


@dataclass(slots=True)
class Position:
    ticker: str
    side: Side
    contracts: int
    avg_entry_price: float
    total_fees: float
    cost_basis: float
    close_time: datetime | None = None
    settled: bool = False
    settlement_value: float = 0.0
    realized_pnl: float = 0.0
