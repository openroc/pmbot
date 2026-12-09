"""Broker interface.

A broker turns an :class:`~pmbot.models.Order` into an exchange acknowledgement
and can report/cancel live orders.  Two implementations exist:

* :class:`pmbot.execution.live.LiveBroker` - talks to the Polymarket CLOB.
* :class:`pmbot.execution.paper.PaperBroker` - simulates matching locally.
"""
from __future__ import annotations

import abc
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from ..models import Fill, Order, OrderStatus


@dataclass
class OrderAck:
    """Acknowledgement returned by a broker."""

    client_order_id: str
    exchange_order_id: str = ""
    status: OrderStatus = OrderStatus.PENDING
    filled_size: Decimal = Decimal(0)
    avg_price: Decimal = Decimal(0)
    accepted: bool = False
    error: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def remaining(self) -> Decimal:
        return self.filled_size


@dataclass
class OrderState:
    """Current state of an order as seen by the broker."""

    client_order_id: str
    status: OrderStatus
    filled_size: Decimal = Decimal(0)
    avg_price: Decimal = Decimal(0)
    fills: list[Fill] = field(default_factory=list)
    error: str = ""


class Broker(abc.ABC):
    """Abstract order execution venue."""

    name = "abstract"

    @abc.abstractmethod
    def place_order(self, order: Order) -> OrderAck:
        """Submit an order."""

    @abc.abstractmethod
    def cancel_order(self, client_order_id: str) -> bool:
        """Cancel a live order. Returns ``True`` when the cancel succeeded."""

    @abc.abstractmethod
    def get_state(self, client_order_id: str) -> OrderState | None:
        """Return the current state of an order, or ``None`` if unknown."""

    def open_orders(self) -> list[OrderState]:  # pragma: no cover - optional
        return []

    def close(self) -> None:  # pragma: no cover - optional
        return None


__all__ = ["Broker", "OrderAck", "OrderState"]
