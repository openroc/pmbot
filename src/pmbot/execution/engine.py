"""Execution engine.

The engine is the only component that may talk to a broker.  It enforces the
full safety chain for every order:

1. the signal must be actionable,
2. the order is sized by the risk manager,
3. the order passes the pre-trade guards (kill switch, duplicates, price band,
   size bounds),
4. the portfolio-level risk limits are re-checked immediately before sending,
5. the order is submitted with a stable idempotency key and retried on
   transient failures only,
6. the resulting fills are applied to the portfolio,
7. consecutive failures trip the kill switch.

Every rejection is reported as an :class:`ExecutionResult` with the rule that
blocked it - nothing is silently swallowed.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable

from ..config import Settings
from ..errors import ApiError, AuthError, PMBotError, RiskViolation, TransportError
from ..logging_setup import get_logger
from ..models import Fill, Order, OrderBook, OrderStatus, Side
from ..monitoring import ErrorMonitor
from ..risk.guards import GuardSet
from ..risk.manager import RiskManager
from ..strategy.base import Action, Signal
from .broker import Broker, OrderAck, OrderState

logger = get_logger("execution")


@dataclass
class ExecutionResult:
    """Outcome of one execution attempt."""

    ok: bool = False
    reason: str = ""
    rule: str = ""
    order: Order | None = None
    ack: OrderAck | None = None
    fills: list[Fill] = field(default_factory=list)
    attempts: int = 0
    context: dict[str, Any] = field(default_factory=dict)

    @property
    def filled_size(self) -> Decimal:
        return sum((f.size for f in self.fills), Decimal(0))


class ExecutionEngine:
    """Turns signals into orders, safely."""

    def __init__(
        self,
        broker: Broker,
        risk_manager: RiskManager,
        guards: GuardSet,
        monitor: ErrorMonitor,
        settings: Settings,
        *,
        sleep=time.sleep,
        wait_for_fills: bool = True,
        on_fill: Callable[[Fill], None] | None = None,
    ) -> None:
        self.broker = broker
        self.risk = risk_manager
        self.guards = guards
        self.monitor = monitor
        self.settings = settings
        self._sleep = sleep
        self.wait_for_fills = wait_for_fills
        # Optional sink for executed fills (the market-data recorder uses it
        # so that paper trades end up in the ``fills`` table).
        self.on_fill = on_fill
        self.consecutive_failures = 0
        self.stats = {"submitted": 0, "filled": 0, "rejected": 0, "failed": 0, "blocked": 0}
        # When an order was sent and is still resting at the venue.  The
        # timestamp is what the sweeper uses to pull an order that never
        # completed - without it a partially filled order would occupy one of
        # the ``max_open_orders`` slots forever.
        self._resting_since: dict[str, float] = {}

    # -- public API --------------------------------------------------------
    def execute(
        self,
        signal: Signal,
        *,
        book: OrderBook | None = None,
        reference_price: Decimal | None = None,
    ) -> ExecutionResult:
        """Execute a signal. Never raises for expected failures."""
        if not signal.is_actionable:
            return ExecutionResult(ok=False, reason=signal.reason or "signal is not actionable", rule="no_action")

        try:
            order = self._build_order(signal, book=book, reference_price=reference_price)
        except RiskViolation as exc:
            self.stats["blocked"] += 1
            return ExecutionResult(ok=False, reason=str(exc), rule=exc.rule)

        reference = reference_price
        if reference is None and book is not None:
            reference = book.mid

        # Mark the position to the current mid before any risk evaluation, so
        # that equity (and therefore the loss/drawdown limits) reflects reality.
        if book is not None and book.mid is not None:
            self.risk.portfolio.position(signal.token_id).last_mark = book.mid

        # Guards (kill switch, duplicates, price band, size).
        try:
            self.guards.validate(order, reference_price=reference)
        except RiskViolation as exc:
            self.stats["blocked"] += 1
            logger.warning("order blocked by guard [%s]: %s", exc.rule, exc)
            return ExecutionResult(ok=False, reason=str(exc), rule=exc.rule, order=order)

        # Portfolio-level limits, evaluated right before sending.
        decision = self.risk.evaluate(
            side=order.side,
            price=order.price,
            token_id=order.token_id,
            size=order.size,
            weight=signal.size_weight,
            reduce_only=order.reduce_only,
        )
        if not decision.approved:
            self.stats["blocked"] += 1
            return ExecutionResult(
                ok=False, reason=decision.reason, rule=decision.rule, order=order, context=decision.context
            )

        self.risk.register_order()
        self.guards.mark_sent(order)
        self.guards.register_open(order)
        self._resting_since[order.client_order_id] = time.monotonic()
        self.stats["submitted"] += 1

        ack, attempts, error = self._submit_with_retries(order)
        result = ExecutionResult(order=order, ack=ack, attempts=attempts)
        if ack is None:
            self.stats["failed"] += 1
            self.consecutive_failures += 1
            self.monitor.record_error("order_submission", error or "unknown error", token_id=order.token_id)
            if self.consecutive_failures >= self.settings.network.circuit_failure_threshold:
                self.guards.engage_kill_switch(
                    f"{self.consecutive_failures} consecutive order failures"
                )
            self._resolve_open(order.client_order_id)
            result.ok = False
            result.reason = error or "order submission failed"
            result.rule = "order_submission_failed"
            return result

        if not ack.accepted:
            self.stats["rejected"] += 1
            self.monitor.record_error("order_rejected", ack.error, token_id=order.token_id)
            self._resolve_open(order.client_order_id)
            result.ok = False
            result.reason = ack.error or "order rejected"
            result.rule = "order_rejected"
            return result

        self.consecutive_failures = 0
        fills = self._collect_fills(order, ack)
        for fill in fills:
            self.risk.apply_fill(fill)
            self._publish_fill(fill)
        result.fills = fills
        filled = result.filled_size
        result.ok = bool(fills) and filled >= order.size
        if not fills:
            # An order that did not fill at all is a different event from an
            # order that filled partially: "partially filled" made a dead
            # order look like a normal outcome.
            result.reason = "not filled"
            result.rule = "not_filled"
        elif not result.ok:
            result.reason = f"partially filled ({filled} of {order.size})"
            result.rule = "partially_filled"
        if fills:
            self.stats["filled"] += 1
        # The guard registration is released inside ``_collect_fills``: only
        # there is it known whether the order actually completed.  An order
        # that is only partially filled is still resting at the venue and
        # keeps its slot until it is pulled (see ``sweep_resting_orders``).
        return result

    def _publish_fill(self, fill: Fill) -> None:
        """Hand a fill to the optional recorder callback."""
        if self.on_fill is None:
            return
        try:
            self.on_fill(fill)
        except Exception:  # noqa: BLE001 - recording must not break trading
            logger.exception("could not record fill %s", fill.order_client_id)

    def cancel_all_open(self) -> int:
        """Cancel every open order (used on shutdown / kill switch)."""
        cancelled = 0
        for client_order_id in self.guards.open_orders:
            try:
                if self.broker.cancel_order(client_order_id):
                    cancelled += 1
            except Exception:  # noqa: BLE001 - best effort
                logger.exception("failed to cancel order %s", client_order_id)
            finally:
                self._resolve_open(client_order_id)
        self._resting_since.clear()
        return cancelled

    # -- internals ---------------------------------------------------------
    def _build_order(
        self, signal: Signal, *, book: OrderBook | None, reference_price: Decimal | None
    ) -> Order:
        reduce_only = signal.action is Action.CLOSE
        binding = "reduce_only"
        if reduce_only:
            position = self.risk.portfolio.positions.get(signal.token_id)
            size = abs(position.size) if position else Decimal(0)
            side = Side.SELL if (position and position.size > 0) else Side.BUY
            # A close must be priced on the side that can actually fill: a
            # long is closed by hitting the bid, a short by lifting the ask.
            # Using the mid price would rest the order inside the spread and
            # it would never trade.
            price = self._close_price(book, side, signal.price)
        else:
            side = Side.BUY if signal.action is Action.BUY else Side.SELL
            price = signal.price
            if price is None and book is not None:
                price = book.best_ask if side is Side.BUY else book.best_bid
            if price is None:
                raise RiskViolation("no_price", "signal has no price and no book is available")
            size, binding = self.risk.size_order_explained(
                side=side,
                price=price,
                token_id=signal.token_id,
                weight=signal.size_weight,
                depth=_reachable_depth(book, side, price),
            )

        price = self.guards.round_price(price, signal.token_id)
        size = size.quantize(Decimal("0.01"), rounding="ROUND_DOWN")
        if size <= 0:
            # Nothing executable was sized.  Report the rule that actually bit
            # instead of letting ``check_size`` claim "size 0.00 below 5.0":
            # a position that already uses its whole per-market allowance is
            # the usual reason a signal stops being tradable.
            if reduce_only:
                raise RiskViolation(
                    "nothing_to_close",
                    f"no open position to close on token {signal.token_id[:12]}",
                )
            headroom = self.risk.market_headroom(
                side=side, price=price, token_id=signal.token_id
            )
            if headroom <= 0:
                raise RiskViolation(
                    "max_position_per_market",
                    "per-market position limit already reached "
                    f"({self.settings.risk.max_position_per_market:.0%} of equity); "
                    "no headroom left on this token",
                )
            raise RiskViolation(
                "no_size", f"sizing produced no executable size at price {price}"
            )
        min_size = self.guards.config.min_size
        if not reduce_only and size < min_size:
            # The size is not zero, it is just too small to be sent.  Name the
            # limit that produced it: "size 0.53 below 5.0" sent the operator
            # looking for a minimum-size problem while the real cause was an
            # exhausted per-market allowance or a thin book.
            raise RiskViolation(
                _short_size_rule(binding),
                _short_size_reason(
                    binding,
                    size=size,
                    min_size=min_size,
                    headroom=self.risk.market_headroom(
                        side=side, price=price, token_id=signal.token_id
                    ),
                ),
            )
        order = Order(
            token_id=signal.token_id,
            side=side,
            price=price,
            size=size,
            market_id=signal.market_id,
            reduce_only=reduce_only,
        )
        self.guards.new_client_order_id(order)
        return order

    @staticmethod
    def _close_price(book: OrderBook | None, side: Side, fallback: Decimal | None) -> Decimal:
        """Price of a closing order: the touch price of the closing side."""
        if book is not None:
            if side is Side.SELL:
                touch = book.best_bid
            else:
                touch = book.best_ask
            if touch is not None:
                return touch
        if fallback is not None:
            return fallback
        raise RiskViolation("no_price", "cannot close the position without a price")

    def _submit_with_retries(self, order: Order) -> tuple[OrderAck | None, int, str]:
        attempts = 0
        last_error = ""
        max_attempts = max(1, self.settings.execution.max_attempts)
        for attempt in range(1, max_attempts + 1):
            attempts = attempt
            try:
                ack = self.broker.place_order(order)
                return ack, attempts, ""
            except (TransportError, ApiError) as exc:
                last_error = str(exc)
                logger.warning(
                    "order submission attempt %d/%d failed: %s", attempt, max_attempts, exc
                )
                self.monitor.record_error("order_submission_retry", last_error)
                if attempt < max_attempts:
                    self._sleep(self.settings.execution.retry_backoff_s * attempt)
            except AuthError as exc:
                # Authentication problems are not transient - fail fast.
                return None, attempts, f"authentication error: {exc}"
            except PMBotError as exc:
                return None, attempts, str(exc)
        return None, attempts, last_error or "order submission failed"

    def _collect_fills(self, order: Order, ack: OrderAck) -> list[Fill]:
        """Gather fills from the broker, waiting for completion when needed."""
        state = self.broker.get_state(order.client_order_id)
        fills = list(state.fills) if state is not None else []
        deadline = time.monotonic() + self.settings.execution.order_timeout_s
        while (
            self.wait_for_fills
            and not fills
            and ack.status is OrderStatus.LIVE
            and time.monotonic() < deadline
        ):
            self._sleep(0.2)
            state = self.broker.get_state(order.client_order_id)
            if state is None:
                break
            fills = list(state.fills)
            if state.status in (OrderStatus.MATCHED, OrderStatus.CANCELED, OrderStatus.REJECTED):
                break
        if not fills and ack.filled_size > 0:
            fills = [
                Fill(
                    order_client_id=order.client_order_id,
                    token_id=order.token_id,
                    side=order.side,
                    price=ack.avg_price or order.price,
                    size=ack.filled_size,
                    venue="live",
                )
            ]
        # The status that decides the fate of the guard registration is the
        # *current* status of the order, not the snapshot that came back with
        # the ack.  A partially filled order comes back as ``LIVE`` and keeps
        # resting at the venue - it must keep its slot, otherwise the broker
        # would hold an order the risk manager no longer knows about.
        status = state.status if state is not None else ack.status
        if status is OrderStatus.LIVE:
            if not self.wait_for_fills or time.monotonic() >= deadline:
                # The order is still resting.  In the synchronous (backtest)
                # mode there is no queue to wait for, so it is pulled right
                # away.  In the live mode the order keeps its slot and the
                # sweeper pulls it once it has rested longer than the
                # timeout.
                if self.settings.execution.cancel_on_timeout:
                    self.broker.cancel_order(order.client_order_id)
                self._resolve_open(order.client_order_id)
        else:
            # The order is done: filled, cancelled or rejected.  Its slot is
            # free again.
            self._resolve_open(order.client_order_id)
        return fills

    def _resolve_open(self, client_order_id: str) -> None:
        """Release the guard slot of an order that is no longer resting."""
        self.guards.resolve_open(client_order_id)
        self._resting_since.pop(client_order_id, None)

    def sweep_resting_orders(self, *, now: float | None = None) -> int:
        """Pull orders that are still resting and release their guard slots.

        An order that is partially filled stays open at the venue.  Without
        this sweep such an order occupies one of the ``max_open_orders``
        slots forever, and a stop-loss order is then blocked by the very
        orders it is supposed to replace.

        Returns the number of orders the venue confirmed as cancelled.
        """
        if not self.settings.execution.cancel_on_timeout:
            # The operator asked for resting orders to be kept - the slot
            # stays occupied on purpose.
            return 0
        now = time.monotonic() if now is None else now
        timeout = float(self.settings.execution.order_timeout_s)
        swept = 0
        for client_order_id, submitted in list(self._resting_since.items()):
            if now - submitted < timeout:
                continue
            state: OrderState | None = None
            try:
                state = self.broker.get_state(client_order_id)
            except Exception:  # noqa: BLE001 - the sweep must never raise
                logger.exception("could not read the state of %s", client_order_id)
            if state is not None and state.status is not OrderStatus.LIVE:
                # The venue already finished the order (filled or cancelled).
                self._resolve_open(client_order_id)
                continue
            cancelled = False
            try:
                cancelled = self.broker.cancel_order(client_order_id)
            except Exception:  # noqa: BLE001 - the sweep must never raise
                logger.exception("failed to cancel the stale order %s", client_order_id)
            self._resolve_open(client_order_id)
            if cancelled:
                swept += 1
                logger.info(
                    "cancelled the stale resting order %s after %.0fs",
                    client_order_id,
                    now - submitted,
                )
            else:
                logger.info(
                    "released the stale resting order %s after %.0fs (the cancel was "
                    "not confirmed by the venue)",
                    client_order_id,
                    now - submitted,
                )
        return swept


__all__ = ["ExecutionEngine", "ExecutionResult"]


#: Rule names for the limits that can leave a sized order below the minimum
#: order size.  Each one names a different operator action, so the report has
#: to be specific.
_SHORT_SIZE_RULES = {
    "headroom": "insufficient_headroom",
    "depth": "insufficient_depth",
    "cash": "insufficient_cash",
    "max_order_size": "min_order_size",
}


def _short_size_rule(binding: str) -> str:
    """Map the binding size limit to the rule that is reported."""
    return _SHORT_SIZE_RULES.get(binding, "min_order_size")


def _short_size_reason(
    binding: str,
    *,
    size: Decimal,
    min_size: Decimal,
    headroom: Decimal,
) -> str:
    """Explain why the sized order is below the minimum order size."""
    if binding == "headroom":
        return (
            f"the per-market position limit leaves only {size} shares "
            f"(headroom {headroom:.2f}), which is below the minimum order "
            f"size {min_size}"
        )
    if binding == "depth":
        return (
            f"the reachable liquidity only allows {size} shares, which is "
            f"below the minimum order size {min_size}"
        )
    if binding == "cash":
        return (
            f"the available cash only allows {size} shares, which is below "
            f"the minimum order size {min_size}"
        )
    return f"size {size} below {min_size}"


def _reachable_depth(
    book: OrderBook | None,
    side: Side,
    limit_price: Decimal | None,
    levels: int = 5,
) -> Decimal | None:
    """Resting size a limit order at ``limit_price`` can actually reach.

    A limit order only fills against the levels it crosses: a buy at
    ``limit_price`` hits the asks priced at or below it, a sell hits the bids
    priced at or above it.  Counting the top of the book regardless of the
    limit produced orders that were far larger than the liquidity at the
    touch; they stayed half filled and the remainder had to be unwound in
    many pieces.

    ``None`` means "unknown" (no book, no price); ``0`` means "nothing is
    reachable at this price", which must not be treated as "no limit".
    """
    if book is None or limit_price is None or limit_price <= 0:
        return None
    if side is Side.BUY:
        reachable = [lvl for lvl in book.asks[:levels] if lvl.price <= limit_price]
    else:
        reachable = [lvl for lvl in book.bids[:levels] if lvl.price >= limit_price]
    return sum((lvl.size for lvl in reachable), Decimal(0))
