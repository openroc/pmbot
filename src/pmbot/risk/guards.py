"""Pre-trade guards (order hygiene).

These checks run on *every* order, immediately before it reaches a broker:

* **kill switch** - a global stop that blocks all new orders,
* **duplicate suppression** - the same order (token/side/price/size) cannot be
  sent twice inside ``duplicate_window_s``,
* **price bounds** - ``0 < price < 1`` and the price must sit within
  ``max_price_deviation`` of the reference price (a reduce-only closing order
  is exempt from the deviation band - it is priced on the touch),
* **tick rounding** - prices are rounded to the market tick size,
* **size bounds** - minimum and maximum order size,
* **idempotency** - every order gets a stable ``client_order_id`` that is
  reused across retries so a retry can never create a second order.
"""
from __future__ import annotations

import hashlib
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable

from ..errors import RiskViolation
from ..logging_setup import get_logger
from ..models import Order

logger = get_logger("guards")


def _fingerprint(token_id: str, side: str, price: Decimal, size: Decimal) -> str:
    raw = f"{token_id}|{side}|{price:.6f}|{size:.4f}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


@dataclass
class GuardConfig:
    """Tunables for the guard set."""

    tick_size: Decimal = Decimal("0.01")
    min_size: Decimal = Decimal("5")
    max_size: Decimal = Decimal("500")
    max_price_deviation: Decimal = Decimal("0.05")
    duplicate_window_s: float = 60.0
    max_open_orders: int = 8
    # Per-token tick sizes as reported by the exchange (0.1 / 0.01 / 0.001 / 0.0001).
    tick_sizes: dict[str, Decimal] = field(default_factory=dict)


class GuardSet:
    """Order-hygiene guards."""

    def __init__(
        self,
        config: GuardConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
        client_id_factory: Callable[[], str] | None = None,
    ) -> None:
        self.config = config
        self._clock = clock
        self._client_id_factory = client_id_factory or (lambda: uuid.uuid4().hex)
        self._recent: deque[tuple[float, str]] = deque()
        self._kill_switch = False
        self._open_orders: dict[str, Order] = {}
        self.rejected: list[dict[str, Any]] = []

    # -- kill switch --------------------------------------------------------
    @property
    def kill_switch(self) -> bool:
        return self._kill_switch

    def engage_kill_switch(self, reason: str = "") -> None:
        """Stop all new orders (existing orders are cancelled by the engine)."""
        self._kill_switch = True
        logger.error("KILL SWITCH engaged: %s", reason or "no reason given")

    def release_kill_switch(self) -> None:
        """Re-enable trading (explicit operator action only)."""
        self._kill_switch = False
        logger.warning("kill switch released")

    # -- open order tracking ------------------------------------------------
    def register_open(self, order: Order) -> None:
        self._open_orders[order.client_order_id] = order

    def resolve_open(self, client_order_id: str) -> None:
        self._open_orders.pop(client_order_id, None)

    @property
    def open_orders(self) -> dict[str, Order]:
        return dict(self._open_orders)

    def cancel_all_open(self) -> list[str]:
        """Return the ids of all open orders and clear the registry."""
        ids = list(self._open_orders)
        self._open_orders.clear()
        return ids

    # -- checks -------------------------------------------------------------
    def check_kill_switch(self) -> None:
        if self._kill_switch:
            raise RiskViolation("kill_switch", "trading halted by the kill switch")

    def check_duplicate(self, order: Order) -> None:
        """Reject an order identical to a recent one inside the duplicate window."""
        self._prune()
        fingerprint = _fingerprint(order.token_id, order.side.value, order.price, order.size)
        if any(fp == fingerprint for _, fp in self._recent):
            raise RiskViolation(
                "duplicate_order",
                f"duplicate of a recent order ({order.side.value} {order.token_id} "
                f"@ {order.price} x {order.size})",
            )

    def check_price_bounds(self, order: Order, reference_price: Decimal | None = None) -> None:
        if not (Decimal(0) < order.price < Decimal(1)):
            raise RiskViolation("price_out_of_range", f"price {order.price} outside (0, 1)")
        tick = self.tick_size_for(order.token_id)
        if tick > 0 and (order.price % tick) != 0:
            raise RiskViolation(
                "price_tick",
                f"price {order.price} is not a multiple of the tick size {tick}",
            )
        if order.reduce_only:
            # A closing order is priced on the *touch* of the book, because the
            # mid would rest inside the spread and never fill.  On a cheap
            # token the touch is far from the mid in relative terms: a bid of
            # 0.010 against a mid of 0.035 is a 71 % deviation, so the band
            # would block every stop-loss and every take-profit - the bot would
            # open positions it is then forbidden to close.  The band exists to
            # catch a fat-finger *entry* price, not to trap a position, so
            # reduce-only orders skip it.  The absolute bounds (0 < price < 1)
            # and the tick check above still apply to them.
            return
        if reference_price is not None and reference_price > 0:
            deviation = abs(order.price - reference_price) / reference_price
            if deviation > self.config.max_price_deviation:
                raise RiskViolation(
                    "max_price_deviation",
                    f"price {order.price} deviates {deviation:.2%} from reference "
                    f"{reference_price} (limit {self.config.max_price_deviation:.2%})",
                )

    def check_size(self, order: Order) -> None:
        # A reduce-only order (closing a residual position) is exempt from
        # both size bounds.  A dust position left over by a partial fill
        # would otherwise never be closable, and a position that grew past
        # the per-order limit could never be flattened either - the bot would
        # hold a position it is not allowed to get rid of.
        if order.reduce_only:
            return
        if order.size < self.config.min_size:
            raise RiskViolation("min_order_size", f"size {order.size} below {self.config.min_size}")
        if order.size > self.config.max_size:
            raise RiskViolation("max_order_size", f"size {order.size} above {self.config.max_size}")

    def check_open_orders(self, order: Order | None = None) -> None:
        # A reduce-only order flattens a position, so it must never be blocked
        # by the open-order cap: a bot that is not allowed to close would hold
        # a losing position and could not stop the loss.
        if order is not None and order.reduce_only:
            return
        if len(self._open_orders) >= self.config.max_open_orders:
            raise RiskViolation(
                "max_open_orders",
                f"{len(self._open_orders)} open orders (limit {self.config.max_open_orders})",
            )

    def validate(self, order: Order, reference_price: Decimal | None = None) -> None:
        """Run every guard; raises :class:`RiskViolation` on the first failure."""
        try:
            self.check_kill_switch()
            self.check_open_orders(order)
            self.check_duplicate(order)
            self.check_price_bounds(order, reference_price)
            self.check_size(order)
        except RiskViolation as exc:
            self.rejected.append({"rule": exc.rule, "reason": str(exc), "ts": self._clock()})
            raise

    # -- helpers ------------------------------------------------------------
    def tick_size_for(self, token_id: str | None) -> Decimal:
        """Tick size of a token (falls back to the configured default)."""
        if token_id and token_id in self.config.tick_sizes:
            return self.config.tick_sizes[token_id]
        return self.config.tick_size

    def set_tick_size(self, token_id: str, tick: Decimal) -> None:
        """Remember the exchange-reported tick size of a token."""
        if tick > 0:
            self.config.tick_sizes[token_id] = tick

    def round_price(self, price: Decimal, token_id: str | None = None) -> Decimal:
        """Round a price to the market tick size (nearest tick)."""
        tick = self.tick_size_for(token_id)
        if tick <= 0:
            return price
        return (price / tick).quantize(Decimal("1")) * tick

    def new_client_order_id(self, order: Order) -> str:
        """Generate a stable idempotency key for an order."""
        if not order.client_order_id:
            order.client_order_id = self._client_id_factory()
        return order.client_order_id

    def mark_sent(self, order: Order) -> None:
        """Record an order as sent so duplicates are suppressed."""
        fingerprint = _fingerprint(order.token_id, order.side.value, order.price, order.size)
        self._recent.append((self._clock(), fingerprint))

    def _prune(self) -> None:
        cutoff = self._clock() - self.config.duplicate_window_s
        while self._recent and self._recent[0][0] < cutoff:
            self._recent.popleft()


__all__ = ["GuardSet", "GuardConfig"]
