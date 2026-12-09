"""Strategy interface and signal model.

A strategy turns market state into a :class:`Signal`.  It never places orders
and never sizes positions against risk limits - the risk manager and the
execution engine own those decisions.  A strategy only expresses *intent*
(``BUY``/``SELL``/``CLOSE``/``HOLD``), a reference price and a confidence.
"""
from __future__ import annotations

import abc
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any

from ..models import OrderBook, Portfolio


class Action(str, Enum):
    """What the strategy wants to happen."""

    BUY = "BUY"
    SELL = "SELL"
    CLOSE = "CLOSE"  # flatten the position in this token
    HOLD = "HOLD"


@dataclass
class Signal:
    """A trading intent produced by a strategy."""

    action: Action
    token_id: str
    price: Decimal | None = None
    market_id: str = ""
    confidence: float = 0.0
    size_weight: float = 1.0  # fraction of the risk budget the strategy asks for
    reason: str = ""
    strategy: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def is_actionable(self) -> bool:
        return self.action in (Action.BUY, Action.SELL, Action.CLOSE)

    def describe(self) -> str:
        price = f"{self.price:.4f}" if self.price is not None else "n/a"
        return (
            f"{self.action.value} {self.token_id[:10]} @ {price} "
            f"conf={self.confidence:.2f} [{self.strategy}] {self.reason}"
        )


@dataclass
class StrategyContext:
    """Everything a strategy is allowed to look at."""

    book: OrderBook
    portfolio: Portfolio
    history: list[OrderBook] = field(default_factory=list)
    now_ms: int = 0


class Strategy(abc.ABC):
    """Base class for trading strategies."""

    name: str = "base"

    def __init__(self, **params: Any) -> None:
        self.params = params

    @abc.abstractmethod
    def on_book(self, context: StrategyContext) -> Signal:
        """Return a signal for the given market state."""

    def on_start(self) -> None:  # pragma: no cover - hook
        """Called once before the trading loop starts."""

    def on_stop(self) -> None:  # pragma: no cover - hook
        """Called once after the trading loop stops."""

    def describe(self) -> str:
        return f"{self.name}({self.params})"


__all__ = ["Action", "Signal", "Strategy", "StrategyContext"]
