"""Core domain models.

All monetary values use :class:`decimal.Decimal` to avoid binary float drift
on prices and sizes.  Prices are probabilities in ``[0, 1]`` (Polymarket
markets pay out $1 per winning share); sizes are share counts.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any


def now_ms() -> int:
    """Current wall-clock time in milliseconds."""
    return int(time.time() * 1000)


class Side(str, Enum):
    """Order side."""

    BUY = "BUY"
    SELL = "SELL"

    @property
    def opposite(self) -> "Side":
        return Side.SELL if self is Side.BUY else Side.BUY

    @classmethod
    def parse(cls, value: "str | Side") -> "Side":
        if isinstance(value, Side):
            return value
        text = str(value).strip().upper()
        if text in ("BUY", "B"):
            return cls.BUY
        if text in ("SELL", "S"):
            return cls.SELL
        raise ValueError(f"unknown side: {value!r}")


class OrderType(str, Enum):
    """Order time-in-force / matching type."""

    GTC = "GTC"  # good till cancelled
    FOK = "FOK"  # fill or kill
    FAK = "FAK"  # fill and kill


class OrderStatus(str, Enum):
    """Lifecycle status of an order."""

    PENDING = "PENDING"
    LIVE = "LIVE"
    MATCHED = "MATCHED"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class Token:
    """A tradable outcome token of a binary market."""

    token_id: str
    outcome: str

    @property
    def yes_token_id(self) -> str:
        return self.token_id


@dataclass(frozen=True)
class Market:
    """A Polymarket market (a binary question with two outcome tokens)."""

    market_id: str
    question: str
    condition_id: str = ""
    slug: str = ""
    active: bool = True
    closed: bool = False
    accepting_orders: bool = True
    end_date: str = ""
    liquidity: float = 0.0
    volume: float = 0.0
    tokens: tuple[Token, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    def token_for(self, outcome: str) -> Token | None:
        for token in self.tokens:
            if token.outcome.lower() == outcome.lower():
                return token
        return None

    @property
    def yes(self) -> Token | None:
        return self.token_for("Yes")

    @property
    def no(self) -> Token | None:
        return self.token_for("No")


@dataclass(frozen=True)
class BookLevel:
    """A single price level of an order book."""

    price: Decimal
    size: Decimal


@dataclass
class OrderBook:
    """Snapshot of a CLOB order book for one token.

    ``timestamp`` is the **exchange** timestamp: the moment the book last
    *changed*.  It says something about the market, not about our data, and it
    is written by a clock we do not control.

    ``received_at_ms`` is the **local** timestamp: the moment *we* received
    the snapshot.  Freshness of our own data is judged with this one, so a
    drifting local or exchange clock cannot silently disable the staleness
    protection.
    """

    token_id: str
    bids: list[BookLevel] = field(default_factory=list)  # descending by price
    asks: list[BookLevel] = field(default_factory=list)  # ascending by price
    timestamp: int = field(default_factory=now_ms)
    received_at_ms: int = 0

    # -- helpers -----------------------------------------------------------
    @property
    def best_bid(self) -> Decimal | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> Decimal | None:
        return self.asks[0].price if self.asks else None

    @property
    def mid(self) -> Decimal | None:
        bid, ask = self.best_bid, self.best_ask
        if bid is None or ask is None:
            return None
        return (bid + ask) / Decimal(2)

    @property
    def spread(self) -> Decimal | None:
        bid, ask = self.best_bid, self.best_ask
        if bid is None or ask is None:
            return None
        return ask - bid

    @property
    def is_empty(self) -> bool:
        return not self.bids or not self.asks

    def bid_depth(self, levels: int = 5) -> Decimal:
        return sum((lvl.size for lvl in self.bids[:levels]), Decimal(0))

    def ask_depth(self, levels: int = 5) -> Decimal:
        return sum((lvl.size for lvl in self.asks[:levels]), Decimal(0))

    def imbalance(self, levels: int = 5) -> float:
        """Order-book imbalance in ``[-1, 1]``.

        Positive means buy-side pressure (bids deeper than asks).
        """
        bid = self.bid_depth(levels)
        ask = self.ask_depth(levels)
        total = bid + ask
        if total == 0:
            return 0.0
        return float((bid - ask) / total)

    def vwap_for_buy(self, size: Decimal) -> Decimal | None:
        """Average price paid when sweeping ``size`` shares from the asks."""
        return self._sweep(self.asks, size)

    def vwap_for_sell(self, size: Decimal) -> Decimal | None:
        """Average price received when sweeping ``size`` shares into the bids."""
        return self._sweep(list(reversed(self.bids)), size)

    def _sweep(self, levels: list[BookLevel], size: Decimal) -> Decimal | None:
        remaining = size
        notional = Decimal(0)
        for lvl in levels:
            if remaining <= 0:
                break
            take = min(lvl.size, remaining)
            notional += take * lvl.price
            remaining -= take
        if remaining > 0:
            return None  # not enough liquidity
        if size == 0:
            return None
        return notional / size


@dataclass
class Order:
    """An order intent as produced by a strategy / broker."""

    token_id: str
    side: Side
    price: Decimal
    size: Decimal
    order_type: OrderType = OrderType.GTC
    client_order_id: str = ""
    market_id: str = ""
    created_at: int = field(default_factory=now_ms)
    reduce_only: bool = False

    def notional(self) -> Decimal:
        return self.price * self.size


@dataclass
class Fill:
    """A (partial) execution of an order."""

    order_client_id: str
    token_id: str
    side: Side
    price: Decimal
    size: Decimal
    fee: Decimal = Decimal(0)
    timestamp: int = field(default_factory=now_ms)
    venue: str = "paper"


@dataclass
class Position:
    """Net position in one token."""

    token_id: str
    market_id: str = ""
    size: Decimal = Decimal(0)  # signed: positive = long
    avg_price: Decimal = Decimal(0)
    realized_pnl: Decimal = Decimal(0)
    last_mark: Decimal | None = None

    @property
    def market_value(self) -> Decimal:
        if self.last_mark is None:
            return Decimal(0)
        return self.size * self.last_mark

    @property
    def unrealized_pnl(self) -> Decimal:
        if self.last_mark is None:
            return Decimal(0)
        return (self.last_mark - self.avg_price) * self.size


@dataclass
class Portfolio:
    """Snapshot of the account state."""

    cash: Decimal = Decimal(0)
    positions: dict[str, Position] = field(default_factory=dict)
    realized_pnl: Decimal = Decimal(0)
    fees_paid: Decimal = Decimal(0)

    def position(self, token_id: str) -> Position:
        if token_id not in self.positions:
            self.positions[token_id] = Position(token_id=token_id)
        return self.positions[token_id]

    @property
    def market_value(self) -> Decimal:
        return sum((p.market_value for p in self.positions.values()), Decimal(0))

    @property
    def equity(self) -> Decimal:
        return self.cash + self.market_value

    @property
    def unrealized_pnl(self) -> Decimal:
        return sum((p.unrealized_pnl for p in self.positions.values()), Decimal(0))

    @property
    def total_pnl(self) -> Decimal:
        return self.realized_pnl + self.unrealized_pnl


__all__ = [
    "Token",
    "Market",
    "BookLevel",
    "OrderBook",
    "Order",
    "Fill",
    "Position",
    "Portfolio",
    "Side",
    "OrderType",
    "OrderStatus",
    "now_ms",
]
