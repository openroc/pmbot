"""Paper broker - deterministic local simulation of the CLOB.

The paper broker models the parts of the venue that matter for a trading
system:

* order latency (lognormal-ish, seeded),
* partial fills limited by the resting liquidity in the book,
* average fill price from sweeping the book levels (so a wide book fills
  worse than the touch price),
* configurable rejection rate to exercise the failure paths,
* optional fees.

Everything is driven by a seeded :class:`random.Random`, so a paper run with
the same seed and the same inputs produces exactly the same fills.
"""
from __future__ import annotations

import random
from decimal import Decimal
from typing import Callable

from ..logging_setup import get_logger
from ..models import Fill, Order, OrderBook, OrderStatus, Side
from .broker import Broker, OrderAck, OrderState

logger = get_logger("paper")

BookProvider = Callable[[str], OrderBook | None]


class PaperBroker(Broker):
    """Simulated venue used for paper trading and backtests."""

    name = "paper"

    def __init__(
        self,
        book_provider: BookProvider,
        *,
        fill_ratio: float = 1.0,
        rejection_rate: float = 0.0,
        latency_ms_mean: float = 120.0,
        latency_ms_std: float = 40.0,
        fee_bps: float = 0.0,
        partial_fill_ratio: float = 0.35,
        seed: int = 7,
        rng: random.Random | None = None,
    ) -> None:
        self.book_provider = book_provider
        self.fill_ratio = fill_ratio
        self.rejection_rate = rejection_rate
        self.latency_ms_mean = latency_ms_mean
        self.latency_ms_std = latency_ms_std
        self.fee_bps = fee_bps
        self.partial_fill_ratio = partial_fill_ratio
        self.rng = rng or random.Random(seed)
        self._states: dict[str, OrderState] = {}
        self._counter = 0
        self.submitted = 0
        self.rejected = 0

    # -- Broker API ---------------------------------------------------------
    def place_order(self, order: Order) -> OrderAck:
        self.submitted += 1
        if self.rejection_rate > 0 and self.rng.random() < self.rejection_rate:
            self.rejected += 1
            ack = OrderAck(
                client_order_id=order.client_order_id,
                status=OrderStatus.REJECTED,
                accepted=False,
                error="simulated rejection (paper broker)",
                raw={"venue": "paper", "rejected": True},
            )
            self._states[order.client_order_id] = OrderState(
                client_order_id=order.client_order_id,
                status=OrderStatus.REJECTED,
                error=ack.error,
            )
            logger.warning("paper broker rejected %s: %s", order.client_order_id, ack.error)
            return ack

        book = self.book_provider(order.token_id)
        if book is None or book.is_empty:
            ack = OrderAck(
                client_order_id=order.client_order_id,
                status=OrderStatus.REJECTED,
                accepted=False,
                error="no book available for token",
            )
            self._states[order.client_order_id] = OrderState(
                client_order_id=order.client_order_id,
                status=OrderStatus.REJECTED,
                error=ack.error,
            )
            return ack

        filled_size, avg_price = self._simulate_fill(order, book)
        latency = self._latency()
        fee = (filled_size * avg_price * Decimal(str(self.fee_bps)) / Decimal(10000)).quantize(
            Decimal("0.00000001")
        )
        fill = Fill(
            order_client_id=order.client_order_id,
            token_id=order.token_id,
            side=order.side,
            price=avg_price,
            size=filled_size,
            fee=fee,
            venue="paper",
        )
        status = OrderStatus.MATCHED if filled_size >= order.size else OrderStatus.LIVE
        state = OrderState(
            client_order_id=order.client_order_id,
            status=status,
            filled_size=filled_size,
            avg_price=avg_price,
            fills=[fill] if filled_size > 0 else [],
        )
        self._states[order.client_order_id] = state
        # Every accepted order gets its own exchange id.  A constant id made
        # it impossible to tell two paper orders apart in the logs and in the
        # recorded data.
        exchange_order_id = f"paper-{self._counter}"
        self._counter += 1
        logger.debug(
            "paper fill %s %s %s @ %s (%s shares, latency %dms)",
            order.side.value, order.token_id[:8], order.size, avg_price, filled_size, latency,
        )
        return OrderAck(
            client_order_id=order.client_order_id,
            exchange_order_id=exchange_order_id,
            status=status,
            filled_size=filled_size,
            avg_price=avg_price,
            accepted=True,
            raw={"venue": "paper", "latency_ms": latency},
        )

    def cancel_order(self, client_order_id: str) -> bool:
        state = self._states.get(client_order_id)
        if state is None:
            return False
        if state.status in (OrderStatus.MATCHED, OrderStatus.CANCELED, OrderStatus.REJECTED):
            return False
        state.status = OrderStatus.CANCELED
        return True

    def get_state(self, client_order_id: str) -> OrderState | None:
        return self._states.get(client_order_id)

    def open_orders(self) -> list[OrderState]:
        return [s for s in self._states.values() if s.status is OrderStatus.LIVE]

    # -- internals ----------------------------------------------------------
    def _simulate_fill(self, order: Order, book: OrderBook) -> tuple[Decimal, Decimal]:
        """Return (filled size, average price) for the order.

        The order is treated as a *limit* order: only resting levels that
        satisfy the limit price can fill it.  A sell limit at 0.46 can never
        be filled at 0.42, no matter how thin the book is - the remainder
        simply rests on the book.
        """
        if order.side is Side.BUY:
            levels = book.asks
        else:
            levels = book.bids

        size = order.size * Decimal(str(self.fill_ratio))
        if size < order.size and self.rng.random() < self.partial_fill_ratio:
            size = max(Decimal(0), order.size * Decimal(str(self.partial_fill_ratio)))
        if size <= 0:
            return Decimal(0), Decimal(0)

        filled = Decimal(0)
        notional = Decimal(0)
        remaining = size
        for level in levels:
            if order.side is Side.BUY and level.price > order.price:
                break
            if order.side is Side.SELL and level.price < order.price:
                break
            take = min(remaining, level.size)
            if take <= 0:
                continue
            filled += take
            notional += take * level.price
            remaining -= take
            if remaining <= 0:
                break

        if filled <= 0:
            return Decimal(0), Decimal(0)
        vwap = notional / filled
        return _quantize(filled), _quantize(vwap)

    def _latency(self) -> int:
        if self.latency_ms_std <= 0:
            return int(self.latency_ms_mean)
        return max(1, int(self.rng.gauss(self.latency_ms_mean, self.latency_ms_std)))


def _quantize(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.000001"), rounding="ROUND_DOWN")


__all__ = ["PaperBroker"]
