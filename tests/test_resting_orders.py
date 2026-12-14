"""Regression tests for the resting-order leak found in the 2026-12-14 paper run.

The incident: eight partially filled orders kept their guard slot forever.
``max_open_orders`` was therefore reached and every stop-loss order was
blocked by the very orders it was supposed to replace - for 3.5 hours.

Each test names the finding it protects, so a change that re-introduces the
defect fails with a message that points at the original problem.
"""
from __future__ import annotations

import time
from decimal import Decimal

import pytest

from pmbot.app import TradingApp
from pmbot.config import Settings
from pmbot.errors import RiskViolation
from pmbot.execution.broker import Broker, OrderAck, OrderState
from pmbot.execution.engine import ExecutionEngine
from pmbot.execution.paper import PaperBroker
from pmbot.models import Fill, Order, OrderStatus, Portfolio, Side
from pmbot.monitoring import ErrorMonitor
from pmbot.risk.guards import GuardConfig, GuardSet
from pmbot.risk.manager import RiskManager
from pmbot.strategy.base import Action, Signal

from .conftest import make_book


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
class PartialFillBroker(Broker):
    """Broker that fills part of the order and leaves the rest resting.

    This is the shape of the incident: the ack reports ``LIVE`` because the
    order was not filled completely, and the remainder stays open at the
    venue.
    """

    name = "partial"

    def __init__(self, *, filled_ratio: float = 0.1, raise_on_cancel: bool = False):
        self.filled_ratio = filled_ratio
        self.raise_on_cancel = raise_on_cancel
        self.states: dict[str, OrderState] = {}
        self.cancelled: list[str] = []

    def place_order(self, order: Order) -> OrderAck:
        filled = (order.size * Decimal(str(self.filled_ratio))).quantize(Decimal("0.01"))
        status = OrderStatus.MATCHED if filled >= order.size else OrderStatus.LIVE
        fills = (
            [
                Fill(
                    order_client_id=order.client_order_id,
                    token_id=order.token_id,
                    side=order.side,
                    price=order.price,
                    size=filled,
                    venue="test",
                )
            ]
            if filled > 0
            else []
        )
        self.states[order.client_order_id] = OrderState(
            client_order_id=order.client_order_id,
            status=status,
            filled_size=filled,
            avg_price=order.price,
            fills=fills,
        )
        return OrderAck(
            client_order_id=order.client_order_id,
            exchange_order_id="EX-1",
            status=status,
            filled_size=filled,
            avg_price=order.price,
            accepted=True,
        )

    def cancel_order(self, client_order_id: str) -> bool:
        if self.raise_on_cancel:
            raise RuntimeError("the venue is unreachable")
        self.cancelled.append(client_order_id)
        state = self.states.get(client_order_id)
        if state is None or state.status is not OrderStatus.LIVE:
            return False
        state.status = OrderStatus.CANCELED
        return True

    def get_state(self, client_order_id: str) -> OrderState | None:
        return self.states.get(client_order_id)


def build_engine(broker, settings, *, wait_for_fills: bool = True) -> ExecutionEngine:
    portfolio = Portfolio(cash=Decimal(str(settings.risk.bankroll)))
    risk = RiskManager(settings.risk, portfolio, clock=lambda: 1_700_000_000.0)
    guards = GuardSet(
        GuardConfig(
            tick_size=Decimal(str(settings.execution.price_tick)),
            min_size=Decimal(str(settings.risk.min_order_size)),
            max_size=Decimal(str(settings.risk.max_order_size)),
            max_price_deviation=Decimal(str(settings.risk.max_price_deviation)),
            duplicate_window_s=settings.execution.duplicate_window_s,
            max_open_orders=settings.risk.max_open_orders,
        ),
        clock=lambda: 1_700_000_000.0,
    )
    return ExecutionEngine(
        broker,
        risk,
        guards,
        ErrorMonitor(),
        settings,
        sleep=lambda _s: None,
        wait_for_fills=wait_for_fills,
    )


def buy_signal(token_id: str = "TOK", price: str = "0.51") -> Signal:
    return Signal(
        action=Action.BUY,
        token_id=token_id,
        price=Decimal(price),
        confidence=0.8,
        size_weight=1.0,
        reason="test",
        strategy="test",
    )


def close_signal(token_id: str = "TOK", price: str = "0.49") -> Signal:
    return Signal(
        action=Action.CLOSE,
        token_id=token_id,
        price=Decimal(price),
        confidence=1.0,
        size_weight=1.0,
        reason="stop loss",
        strategy="risk_stop",
    )


def make_order(client_order_id: str = "cid", *, reduce_only: bool = False) -> Order:
    return Order(
        token_id="TOK",
        side=Side.BUY,
        price=Decimal("0.51"),
        size=Decimal("50"),
        client_order_id=client_order_id,
        reduce_only=reduce_only,
    )


# ---------------------------------------------------------------------------
# R1 - a partially filled order must not keep its guard slot forever
# ---------------------------------------------------------------------------
def test_r1_partial_fill_releases_the_guard_slot(settings):
    """The synchronous venue pulls the remainder at once - the slot is free."""
    broker = PartialFillBroker()
    engine = build_engine(broker, settings, wait_for_fills=False)
    result = engine.execute(buy_signal(), book=make_book())
    assert result.rule == "partially_filled"
    assert engine.guards.open_orders == {}
    assert broker.cancelled, "the resting remainder must be pulled"


def test_r1_a_resting_order_keeps_its_slot_until_it_is_swept(settings):
    """In the live mode the order rests - but only until the sweeper runs."""
    broker = PartialFillBroker()
    engine = build_engine(broker, settings, wait_for_fills=True)
    result = engine.execute(buy_signal(), book=make_book())
    assert result.rule == "partially_filled"
    assert len(engine.guards.open_orders) == 1


# ---------------------------------------------------------------------------
# R2 - the sweeper pulls the stale resting orders
# ---------------------------------------------------------------------------
def test_r2_the_sweeper_pulls_an_order_that_rested_too_long(settings):
    broker = PartialFillBroker()
    engine = build_engine(broker, settings, wait_for_fills=True)
    engine.execute(buy_signal(), book=make_book())
    timeout = settings.execution.order_timeout_s
    swept = engine.sweep_resting_orders(now=time.monotonic() + timeout + 1)
    assert swept == 1
    assert engine.guards.open_orders == {}
    assert broker.cancelled


def test_r2_the_sweeper_leaves_a_fresh_order_alone(settings):
    broker = PartialFillBroker()
    engine = build_engine(broker, settings, wait_for_fills=True)
    engine.execute(buy_signal(), book=make_book())
    assert engine.sweep_resting_orders(now=time.monotonic()) == 0
    assert len(engine.guards.open_orders) == 1
    assert broker.cancelled == []


def test_r2_the_sweeper_releases_an_order_the_venue_already_filled(settings):
    """A late fill frees the slot without a cancel."""
    broker = PartialFillBroker()
    engine = build_engine(broker, settings, wait_for_fills=True)
    engine.execute(buy_signal(), book=make_book())
    # The venue reports the order as matched in the meantime.
    state = next(iter(broker.states.values()))
    state.status = OrderStatus.MATCHED
    timeout = settings.execution.order_timeout_s
    swept = engine.sweep_resting_orders(now=time.monotonic() + timeout + 1)
    assert swept == 0
    assert engine.guards.open_orders == {}
    assert broker.cancelled == []


def test_r2_the_sweeper_survives_a_broken_venue(settings):
    """A failing cancel must not stop the bot - and must not leak the slot."""
    broker = PartialFillBroker(raise_on_cancel=True)
    engine = build_engine(broker, settings, wait_for_fills=True)
    engine.execute(buy_signal(), book=make_book())
    timeout = settings.execution.order_timeout_s
    assert engine.sweep_resting_orders(now=time.monotonic() + timeout + 1) == 0
    assert engine.guards.open_orders == {}


def test_r2_the_sweep_is_skipped_when_cancelling_is_disabled(settings):
    settings.execution.cancel_on_timeout = False
    broker = PartialFillBroker()
    engine = build_engine(broker, settings, wait_for_fills=True)
    engine.execute(buy_signal(), book=make_book())
    timeout = settings.execution.order_timeout_s
    assert engine.sweep_resting_orders(now=time.monotonic() + timeout + 1) == 0
    assert len(engine.guards.open_orders) == 1


# ---------------------------------------------------------------------------
# R3 - the incident itself: eight partial fills must not block the bot
# ---------------------------------------------------------------------------
def test_r3_eight_partial_fills_do_not_block_the_next_order(settings):
    """The exact shape of the 2026-12-14 incident."""
    settings.risk.max_open_orders = 8
    broker = PartialFillBroker()
    engine = build_engine(broker, settings, wait_for_fills=False)
    for index in range(8):
        result = engine.execute(buy_signal(token_id=f"TOK{index}"), book=make_book(f"TOK{index}"))
        assert result.rule == "partially_filled"
    assert engine.guards.open_orders == {}
    # The next order is not blocked by the open-order limit any more.
    result = engine.execute(buy_signal(token_id="TOK9"), book=make_book("TOK9"))
    assert result.rule != "max_open_orders"


def test_r3_the_stop_loss_is_not_blocked_by_resting_entry_orders(settings):
    """A stop-loss must never be blocked by the open-order limit."""
    settings.risk.max_open_orders = 2
    broker = PartialFillBroker()
    engine = build_engine(broker, settings, wait_for_fills=True)
    engine.execute(buy_signal(token_id="TOK0"), book=make_book("TOK0"))
    engine.execute(buy_signal(token_id="TOK1"), book=make_book("TOK1"))
    assert len(engine.guards.open_orders) == 2
    # A third *entry* order is blocked ...
    blocked = engine.execute(buy_signal(token_id="TOK2"), book=make_book("TOK2"))
    assert blocked.rule == "max_open_orders"
    # ... but the stop-loss of an existing position is not.
    position = engine.risk.portfolio.position("TOK0")
    position.size = Decimal("50")
    position.avg_price = Decimal("0.50")
    stop = engine.execute(close_signal(token_id="TOK0"), book=make_book("TOK0"))
    assert stop.rule != "max_open_orders"
    assert stop.order is not None and stop.order.reduce_only


def test_r3_a_reduce_only_order_passes_the_open_order_guard(settings):
    """A reduce-only order is exempt from the open-order cap."""
    settings.risk.max_open_orders = 1
    guards = GuardSet(
        GuardConfig(tick_size=Decimal("0.01"), min_size=Decimal("5"), max_size=Decimal("500"),
                    max_price_deviation=Decimal("0.05"), max_open_orders=1),
        clock=lambda: 1_700_000_000.0,
    )
    guards.register_open(make_order("a"))
    with pytest.raises(RiskViolation) as excinfo:
        guards.validate(make_order("b"))
    assert excinfo.value.rule == "max_open_orders"
    # The same order as a close passes.
    guards.validate(make_order("c", reduce_only=True))


# ---------------------------------------------------------------------------
# R4 - the paper app never accumulates resting orders
# ---------------------------------------------------------------------------
class FakeClient:
    """CLOB client double that serves deterministic books."""

    def __init__(self, books):
        self.books = books
        self.index = 0

    def get_books(self, token_ids):
        self.index += 1
        book = self.books[(self.index - 1) % len(self.books)]
        return {tid: book for tid in token_ids}

    def get_tick_size(self, token_id):
        return Decimal("0.01")

    def get_market(self, condition_id):  # pragma: no cover - unused here
        raise NotImplementedError


def test_r4_the_paper_app_does_not_leave_orders_behind(settings):
    """The paper venue fills partially - the app must not hoard the slots."""
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    book = make_book("TOK", bid="0.40", ask="0.42", bid_size="500", ask_size="500")
    broker = PaperBroker(book_provider=lambda token_id: book, fill_ratio=0.1)
    app = TradingApp(settings, broker=broker)
    result = app.engine.execute(buy_signal("TOK", price="0.42"), book=book)
    assert result.rule == "partially_filled"
    assert app.guards.open_orders == {}


def test_r4_the_engine_uses_the_paper_venue_without_waiting(settings):
    """The paper venue is synchronous - waiting for fills would block the loop."""
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    app = TradingApp(settings, client=FakeClient([make_book("TOK")]))
    assert app.engine.wait_for_fills is False


def test_r4_the_heartbeat_reports_the_open_orders(settings):
    """The incident was invisible: the heartbeat never showed the 8 slots."""
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    app = TradingApp(settings, client=FakeClient([make_book("TOK")]))
    assert app.status().open_orders == 0
