"""Regression tests for the portfolio limits that blocked closing orders.

The incident (2026-12-14 paper run): the portfolio was at 62.56 % total
exposure against a 60 % limit, so ``check_limits()`` refused every order -
including the stop-loss that was supposed to *reduce* that exposure::

    stop-loss not executed (max_total_exposure): total exposure 62.56%
    exceeds limit 60.00%

The bot held a losing position because the guard that is supposed to bound
its risk prevented it from getting rid of it.

Every limit in :meth:`RiskManager.check_limits` and
:meth:`RiskManager.evaluate` exists to keep *new* risk in check.  A
reduce-only order can only shrink the risk it is measured against, so it is
exempt from them.  Stopping trading altogether stays the kill switch's job.

Each test names the finding it protects, so a change that re-introduces the
defect fails with a message that points at the original problem.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from pmbot.config import RiskConfig
from pmbot.errors import RiskViolation
from pmbot.execution.broker import Broker, OrderAck, OrderState
from pmbot.execution.engine import ExecutionEngine
from pmbot.models import Fill, Order, OrderStatus, Portfolio, Side
from pmbot.monitoring import ErrorMonitor
from pmbot.risk.guards import GuardConfig, GuardSet
from pmbot.risk.manager import RiskManager
from pmbot.strategy.base import Action, Signal

from .conftest import make_book


def _config(**overrides) -> RiskConfig:
    values = dict(
        bankroll=1000.0,
        risk_per_trade=0.02,
        max_position_per_market=0.25,
        max_total_exposure=0.60,
        max_daily_loss=0.10,
        max_drawdown=0.25,
        min_cash_reserve=0.10,
        max_price_deviation=0.05,
        min_order_size=5.0,
        max_order_size=500.0,
    )
    values.update(overrides)
    return RiskConfig(**values)


def _manager(portfolio: Portfolio, **overrides) -> RiskManager:
    """A risk manager over an already-prepared portfolio.

    The manager records the day-start equity when it is constructed, so the
    portfolio has to be in its final shape *before* the manager exists.
    """
    return RiskManager(_config(**overrides), portfolio, clock=lambda: 1_700_000_000.0)


def _long_portfolio(*, cash: str = "750", mark: str = "2.50", size: str = "100") -> Portfolio:
    """A portfolio holding one long of 100 shares bought at 2.50."""
    portfolio = Portfolio(cash=Decimal(cash))
    position = portfolio.position("TOK")
    position.size = Decimal(size)
    position.avg_price = Decimal("2.50")
    position.last_mark = Decimal(mark)
    return portfolio


# ---------------------------------------------------------------------------
# G3 - the combination limits must not block a closing order
# ---------------------------------------------------------------------------
def test_total_exposure_limit_does_not_block_a_close():
    """The observed failure: 62.56 % exposure blocked every stop-loss."""
    # 250 of position against an equity of 350 -> 71 % exposure, over the 60 %
    # limit.  The portfolio is built before the manager, so the day-start
    # equity is 350 and there is no daily loss to trip over.
    portfolio = _long_portfolio(cash="100")
    manager = _manager(portfolio)
    assert manager.total_exposure > manager.config.max_total_exposure

    decision = manager.evaluate(
        side=Side.SELL,
        price=Decimal("2.50"),
        token_id="TOK",
        size=Decimal("100"),
        reduce_only=True,
    )
    assert decision.approved, decision.reason


def test_daily_loss_limit_does_not_block_a_close():
    portfolio = _long_portfolio(cash="750")
    manager = _manager(portfolio)
    # The mark drops: equity falls from 1 000 to 850, a 15 % daily loss.
    portfolio.position("TOK").last_mark = Decimal("1.00")
    assert manager.daily_loss_fraction > manager.config.max_daily_loss

    decision = manager.evaluate(
        side=Side.SELL,
        price=Decimal("1.00"),
        token_id="TOK",
        size=Decimal("100"),
        reduce_only=True,
    )
    assert decision.approved, decision.reason


def test_drawdown_limit_does_not_block_a_close():
    # Equity is cash *plus* the marked value of the position, so the position
    # (100 shares at 2.50) is worth 250 throughout this test.
    portfolio = _long_portfolio(cash="1000")  # equity 1 250 = the day's start
    manager = _manager(portfolio)
    # The equity climbs first (the peak) and then falls back to its starting
    # level: no daily loss at all, but a 32 % drawdown from the peak of 1 850.
    portfolio.cash = Decimal("1600")
    manager.check_limits()  # records the new peak equity
    portfolio.cash = Decimal("1000")
    assert manager.daily_loss_fraction == 0.0
    assert manager.drawdown > manager.config.max_drawdown

    decision = manager.evaluate(
        side=Side.SELL,
        price=Decimal("2.50"),
        token_id="TOK",
        size=Decimal("100"),
        reduce_only=True,
    )
    assert decision.approved, decision.reason


def test_order_rate_limit_does_not_block_a_close():
    portfolio = _long_portfolio()
    manager = _manager(portfolio, max_orders_per_minute=1)
    manager.register_order()
    manager.register_order()
    assert manager.orders_last_minute >= manager.config.max_orders_per_minute

    decision = manager.evaluate(
        side=Side.SELL,
        price=Decimal("2.50"),
        token_id="TOK",
        size=Decimal("100"),
        reduce_only=True,
    )
    assert decision.approved, decision.reason


def test_daily_order_limit_does_not_block_a_close():
    portfolio = _long_portfolio()
    manager = _manager(portfolio, max_orders_per_day=1)
    manager.register_order()
    manager.register_order()
    assert len(manager._order_times) >= manager.config.max_orders_per_day

    decision = manager.evaluate(
        side=Side.SELL,
        price=Decimal("2.50"),
        token_id="TOK",
        size=Decimal("100"),
        reduce_only=True,
    )
    assert decision.approved, decision.reason


def test_check_limits_accepts_a_reduce_only_order():
    """``check_limits`` itself must not raise for a closing order."""
    portfolio = _long_portfolio(cash="100")
    manager = _manager(portfolio, max_orders_per_minute=0, max_orders_per_day=0)
    manager.check_limits(reduce_only=True)  # must not raise


def test_a_short_cover_is_not_blocked_by_the_cash_reserve():
    """Covering a short needs cash, but the reserve may not trap it."""
    portfolio = Portfolio(cash=Decimal("20"))
    position = portfolio.position("TOK")
    position.size = Decimal("-100")
    position.avg_price = Decimal("2.50")
    position.last_mark = Decimal("2.50")
    manager = _manager(portfolio)
    # The cover costs 250 while the cash reserve only leaves 18 spendable -
    # but a short that cannot be covered is a short that keeps losing.
    assert portfolio.cash < Decimal("250")

    decision = manager.evaluate(
        side=Side.BUY,
        price=Decimal("2.50"),
        token_id="TOK",
        size=Decimal("100"),
        reduce_only=True,
    )
    assert decision.approved, decision.reason


# ---------------------------------------------------------------------------
# G3 - the exemptions must not open the door to new risk
# ---------------------------------------------------------------------------
def test_an_entry_is_still_blocked_by_the_total_exposure_limit():
    portfolio = _long_portfolio(cash="100")
    manager = _manager(portfolio)
    assert manager.total_exposure > manager.config.max_total_exposure

    decision = manager.evaluate(
        side=Side.BUY,
        price=Decimal("2.50"),
        token_id="TOK2",
        size=Decimal("10"),
    )
    assert not decision.approved
    assert decision.rule == "max_total_exposure"


def test_an_entry_is_still_blocked_by_the_daily_loss_limit():
    portfolio = _long_portfolio(cash="750")
    manager = _manager(portfolio)
    portfolio.position("TOK").last_mark = Decimal("1.00")

    decision = manager.evaluate(
        side=Side.BUY,
        price=Decimal("0.50"),
        token_id="TOK2",
        size=Decimal("10"),
    )
    assert not decision.approved
    assert decision.rule == "max_daily_loss"


def test_an_entry_is_still_blocked_by_the_drawdown_limit():
    portfolio = _long_portfolio(cash="1000")  # equity 1 250 = the day's start
    manager = _manager(portfolio)
    portfolio.cash = Decimal("1600")
    manager.check_limits()  # records the peak of 1 850
    portfolio.cash = Decimal("1000")

    decision = manager.evaluate(
        side=Side.BUY,
        price=Decimal("0.50"),
        token_id="TOK2",
        size=Decimal("10"),
    )
    assert not decision.approved
    assert decision.rule == "max_drawdown"


def test_an_entry_is_still_blocked_by_the_order_rate_limit():
    portfolio = _long_portfolio()
    manager = _manager(portfolio, max_orders_per_minute=1)
    manager.register_order()
    manager.register_order()

    decision = manager.evaluate(
        side=Side.BUY,
        price=Decimal("0.50"),
        token_id="TOK2",
        size=Decimal("10"),
    )
    assert not decision.approved
    assert decision.rule == "max_orders_per_minute"


def test_an_entry_is_still_blocked_by_the_cash_reserve():
    portfolio = Portfolio(cash=Decimal("50"))
    manager = _manager(portfolio)

    decision = manager.evaluate(
        side=Side.BUY,
        price=Decimal("0.50"),
        token_id="TOK",
        size=Decimal("100"),
    )
    assert not decision.approved
    assert decision.rule in {"min_cash_reserve", "max_position_per_market"}


def test_a_close_does_not_get_a_free_pass_on_a_zero_size():
    """The exemption is about the limits, not about broken orders."""
    portfolio = _long_portfolio()
    manager = _manager(portfolio)

    decision = manager.evaluate(
        side=Side.SELL,
        price=Decimal("2.50"),
        token_id="TOK",
        size=Decimal("0"),
        reduce_only=True,
    )
    assert not decision.approved
    assert decision.rule == "non_positive_size"


def test_the_exemption_does_not_change_the_order_counting():
    """A closing order still has to be registered, so the rate limits count it."""
    portfolio = _long_portfolio()
    manager = _manager(portfolio, max_orders_per_minute=1)
    decision = manager.evaluate(
        side=Side.SELL,
        price=Decimal("2.50"),
        token_id="TOK",
        size=Decimal("100"),
        reduce_only=True,
    )
    assert decision.approved
    manager.register_order()
    with pytest.raises(RiskViolation) as excinfo:
        manager.check_limits()
    assert excinfo.value.rule == "max_orders_per_minute"


# ---------------------------------------------------------------------------
# G3 - the whole chain: a stop-loss has to reach the broker
# ---------------------------------------------------------------------------
class RecordingBroker(Broker):
    """Broker that accepts everything and remembers the orders."""

    name = "recording"

    def __init__(self) -> None:
        self.calls: list[Order] = []

    def place_order(self, order: Order) -> OrderAck:
        self.calls.append(order)
        return OrderAck(
            client_order_id=order.client_order_id,
            exchange_order_id="EX-1",
            status=OrderStatus.MATCHED,
            filled_size=order.size,
            avg_price=order.price,
            accepted=True,
        )

    def cancel_order(self, client_order_id: str) -> bool:
        return True

    def get_state(self, client_order_id: str) -> OrderState | None:
        return None


def _engine(broker, settings, portfolio) -> ExecutionEngine:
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
    )


def test_a_stop_loss_reaches_the_broker_while_the_portfolio_is_over_the_limit(settings):
    """End-to-end: the guard must not swallow the closing order."""
    settings.risk.max_total_exposure = 0.60
    settings.risk.max_daily_loss = 0.10
    settings.risk.max_drawdown = 0.25

    # A portfolio that is over the total-exposure limit and already deep in a
    # daily loss - exactly the state in which the paper run dropped the stop.
    # The prices are Polymarket probabilities, so they have to stay in (0, 1).
    portfolio = Portfolio(cash=Decimal("20"))
    position = portfolio.position("TOK")
    position.size = Decimal("100")
    position.avg_price = Decimal("0.50")
    position.last_mark = Decimal("0.50")

    broker = RecordingBroker()
    engine = _engine(broker, settings, portfolio)
    # Equity is 20 + 50 = 70, so the position makes up 71 % of it.
    assert engine.risk.total_exposure > engine.risk.config.max_total_exposure

    close_signal = Signal(
        action=Action.CLOSE,
        token_id="TOK",
        price=Decimal("0.50"),
        confidence=0.0,
        size_weight=1.0,
        reason="stop loss",
        strategy="risk_stop",
    )
    result = engine.execute(close_signal, book=make_book(bid="0.48", ask="0.52"))
    assert result.ok, result.reason
    assert broker.calls
    assert broker.calls[-1].reduce_only is True
    assert broker.calls[-1].side is Side.SELL
