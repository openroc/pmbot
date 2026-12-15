"""Execution engine: the safety chain from signal to fill."""
from __future__ import annotations

import random
from decimal import Decimal

import pytest

from pmbot.errors import TransportError
from pmbot.execution.broker import Broker, OrderAck, OrderState
from pmbot.execution.engine import ExecutionEngine
from pmbot.execution.paper import PaperBroker
from pmbot.models import Order, OrderStatus, Portfolio, Side
from pmbot.monitoring import ErrorMonitor
from pmbot.risk.guards import GuardConfig, GuardSet
from pmbot.risk.manager import RiskManager
from pmbot.strategy.base import Action, Signal

from .conftest import make_book


class FlakyBroker(Broker):
    """Fails the first N attempts with a transient error."""

    name = "flaky"

    def __init__(self, failures: int = 1, accept: bool = True):
        self.failures = failures
        self.accept = accept
        self.calls: list[Order] = []
        self.client_ids: list[str] = []

    def place_order(self, order: Order) -> OrderAck:
        self.calls.append(order)
        self.client_ids.append(order.client_order_id)
        if len(self.calls) <= self.failures:
            raise TransportError("temporary network failure")
        return OrderAck(
            client_order_id=order.client_order_id,
            exchange_order_id="EX-1",
            status=OrderStatus.MATCHED,
            filled_size=order.size,
            avg_price=order.price,
            accepted=self.accept,
            error="" if self.accept else "rejected by exchange",
        )

    def cancel_order(self, client_order_id: str) -> bool:
        return True

    def get_state(self, client_order_id: str) -> OrderState | None:
        return None


def build_engine(broker, settings, portfolio=None) -> ExecutionEngine:
    portfolio = portfolio or Portfolio(cash=Decimal(str(settings.risk.bankroll)))
    risk = RiskManager(settings.risk, portfolio, clock=lambda: 1_700_000_000.0)
    guards = GuardSet(
        GuardConfig(
            tick_size=Decimal(str(settings.execution.price_tick)),
            min_size=Decimal(str(settings.risk.min_order_size)),
            max_size=Decimal(str(settings.risk.max_order_size)),
            max_price_deviation=Decimal(str(settings.risk.max_price_deviation)),
            duplicate_window_s=settings.execution.duplicate_window_s,
        ),
        clock=lambda: 1_700_000_000.0,
    )
    monitor = ErrorMonitor()
    engine = ExecutionEngine(broker, risk, guards, monitor, settings, sleep=lambda _s: None)
    return engine


def signal(action: Action = Action.BUY, price: str = "0.51") -> Signal:
    return Signal(
        action=action,
        token_id="TOK",
        price=Decimal(price),
        confidence=0.8,
        size_weight=1.0,
        reason="test",
        strategy="test",
    )


def test_successful_execution_updates_portfolio(settings):
    broker = FlakyBroker(failures=0)
    engine = build_engine(broker, settings)
    result = engine.execute(signal(), book=make_book())
    assert result.ok
    assert len(broker.calls) == 1
    assert broker.calls[0].price == Decimal("0.51")
    assert engine.risk.portfolio.cash < Decimal("1000")
    assert engine.risk.portfolio.positions["TOK"].size > 0


def test_transient_failure_is_retried_with_same_idempotency_key(settings):
    broker = FlakyBroker(failures=1)
    engine = build_engine(broker, settings)
    result = engine.execute(signal(), book=make_book())
    assert result.attempts == 2
    assert result.ok
    assert broker.client_ids[0] == broker.client_ids[1]


def test_permanent_failure_is_reported(settings):
    broker = FlakyBroker(failures=99)
    engine = build_engine(broker, settings)
    result = engine.execute(signal(), book=make_book())
    assert not result.ok
    assert result.rule == "order_submission_failed"
    assert result.attempts == settings.execution.max_attempts


def test_repeated_failures_trip_the_kill_switch(settings):
    settings.network.circuit_failure_threshold = 2
    broker = FlakyBroker(failures=99)
    engine = build_engine(broker, settings)
    # Different prices so that the duplicate guard does not hide the failures.
    engine.execute(signal(price="0.51"), book=make_book())
    engine.execute(signal(price="0.52"), book=make_book())
    assert engine.guards.kill_switch is True


def test_duplicate_order_is_blocked_by_guards(settings):
    # With the per-market cap removed the sizing is stable, so the second
    # request is byte-for-byte the same order and must be suppressed.
    settings.risk.max_position_per_market = 1.0
    broker = FlakyBroker(failures=0)
    engine = build_engine(broker, settings)
    first = engine.execute(signal(), book=make_book())
    second = engine.execute(signal(), book=make_book())
    assert first.ok
    assert not second.ok
    assert second.rule == "duplicate_order"
    assert len(broker.calls) == 1


def test_kill_switch_blocks_orders(settings):
    broker = FlakyBroker(failures=0)
    engine = build_engine(broker, settings)
    engine.guards.engage_kill_switch("test")
    result = engine.execute(signal(), book=make_book())
    assert not result.ok
    assert result.rule == "kill_switch"
    assert broker.calls == []


def test_position_limit_blocks_oversized_order(settings):
    broker = FlakyBroker(failures=0)
    engine = build_engine(broker, settings)
    settings.risk.max_position_per_market = 0.01  # 10 USD of a 1000 USD bankroll
    result = engine.execute(signal(), book=make_book())
    # sizing respects the limit, so the order is either small or blocked
    if result.ok:
        assert broker.calls[0].size * broker.calls[0].price <= Decimal("10")
    else:
        assert result.rule in {"max_position_per_market", "min_cash_reserve"}


def test_non_actionable_signal_is_ignored(settings):
    broker = FlakyBroker(failures=0)
    engine = build_engine(broker, settings)
    result = engine.execute(signal(Action.HOLD), book=make_book())
    assert not result.ok
    assert broker.calls == []


def test_close_action_flattens_position(settings):
    broker = FlakyBroker(failures=0)
    engine = build_engine(broker, settings)
    engine.execute(signal(), book=make_book())
    engine.guards.mark_sent(broker.calls[0])
    close_signal = Signal(action=Action.CLOSE, token_id="TOK", price=Decimal("0.49"))
    result = engine.execute(close_signal, book=make_book())
    assert result.ok
    assert broker.calls[-1].side is Side.SELL


def test_close_order_survives_a_cheap_wide_book(settings):
    """A stop-loss on a cheap token must reach the broker.

    A closing order is priced on the touch (bid 0.010) while the guard
    compares against the mid (0.035) - a 71 % deviation, far over the 5 %
    band.  The band must not stop the bot from flattening a position, so the
    closing order has to be sent at the touch price.
    """
    broker = FlakyBroker(failures=0)
    portfolio = Portfolio(cash=Decimal("1000"))
    portfolio.position("TOK").size = Decimal("100")
    portfolio.position("TOK").avg_price = Decimal("0.035")
    engine = build_engine(broker, settings, portfolio)
    book = make_book(bid="0.01", ask="0.06")
    close_signal = Signal(action=Action.CLOSE, token_id="TOK", price=Decimal("0.035"))
    result = engine.execute(close_signal, book=book)
    assert result.ok, result.reason
    assert broker.calls[-1].price == Decimal("0.01")
    assert broker.calls[-1].reduce_only is True
