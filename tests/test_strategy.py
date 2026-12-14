"""Strategy signal generation."""
from __future__ import annotations

from decimal import Decimal

import pytest

from pmbot.models import BookLevel, OrderBook, Portfolio
from pmbot.strategy.base import Action, StrategyContext
from pmbot.strategy.strategies import MomentumStrategy, OrderBookImbalanceStrategy, create_strategy

from .conftest import make_book


def bid_heavy_book() -> OrderBook:
    book = OrderBook(token_id="TOK")
    book.bids = [BookLevel(price=Decimal("0.49"), size=Decimal("500"))]
    book.asks = [BookLevel(price=Decimal("0.51"), size=Decimal("10"))]
    return book


def ask_heavy_book() -> OrderBook:
    book = OrderBook(token_id="TOK")
    book.bids = [BookLevel(price=Decimal("0.49"), size=Decimal("10"))]
    book.asks = [BookLevel(price=Decimal("0.51"), size=Decimal("500"))]
    return book


def context(book: OrderBook, history=None) -> StrategyContext:
    return StrategyContext(book=book, portfolio=Portfolio(), history=history or [])


def measured_history(count: int = 20) -> list[OrderBook]:
    """A history wide enough for the edge gate to let an entry through.

    The imbalance strategy refuses to open a position in a market it has not
    measured yet, so the signal tests have to give it something to measure.
    """
    return [
        make_book(
            bid=str(Decimal("0.30") + Decimal("0.01") * i),
            ask=str(Decimal("0.32") + Decimal("0.01") * i),
        )
        for i in range(count)
    ]


def test_reversion_fades_bid_heavy_book():
    strategy = OrderBookImbalanceStrategy(threshold=0.3, min_depth=0.0, max_spread=0.1)
    signal = strategy.on_book(context(bid_heavy_book(), history=measured_history()))
    assert signal.action is Action.SELL
    assert signal.price == Decimal("0.49")


def test_reversion_buys_ask_heavy_book():
    strategy = OrderBookImbalanceStrategy(threshold=0.3, min_depth=0.0, max_spread=0.1)
    signal = strategy.on_book(context(ask_heavy_book(), history=measured_history()))
    assert signal.action is Action.BUY
    assert signal.price == Decimal("0.51")


def test_momentum_mode_follows_the_book():
    strategy = OrderBookImbalanceStrategy(
        threshold=0.3, min_depth=0.0, max_spread=0.1, mode="momentum"
    )
    signal = strategy.on_book(context(bid_heavy_book(), history=measured_history()))
    assert signal.action is Action.BUY


def test_an_unmeasured_market_is_not_traded():
    """Before the fix the very first signals opened a position blind."""
    strategy = OrderBookImbalanceStrategy(threshold=0.3, min_depth=0.0, max_spread=0.1)
    signal = strategy.on_book(context(bid_heavy_book(), history=measured_history(5)))
    assert signal.action is Action.HOLD
    assert "warming up" in signal.reason


def test_wide_spread_produces_no_signal():
    strategy = OrderBookImbalanceStrategy(threshold=0.3, min_depth=0.0, max_spread=0.01)
    signal = strategy.on_book(context(bid_heavy_book()))
    assert signal.action is Action.HOLD
    assert "spread" in signal.reason


def test_thin_book_produces_no_signal():
    strategy = OrderBookImbalanceStrategy(threshold=0.3, min_depth=1000.0, max_spread=0.5)
    signal = strategy.on_book(context(bid_heavy_book()))
    assert signal.action is Action.HOLD
    assert "depth" in signal.reason


def test_balanced_book_produces_no_signal():
    strategy = OrderBookImbalanceStrategy(threshold=0.3, min_depth=0.0, max_spread=0.5)
    signal = strategy.on_book(context(make_book()))
    assert signal.action is Action.HOLD


def test_momentum_strategy_needs_history():
    strategy = MomentumStrategy(lookback=3, threshold=0.01)
    signal = strategy.on_book(context(make_book(), history=[make_book()]))
    assert signal.action is Action.HOLD
    assert "history" in signal.reason


def test_momentum_strategy_signals_on_rising_mid():
    rising = [make_book(bid="0.40", ask="0.42"), make_book(bid="0.45", ask="0.47"), make_book(bid="0.50", ask="0.52")]
    strategy = MomentumStrategy(lookback=2, threshold=0.05)
    signal = strategy.on_book(context(rising[-1], history=rising))
    assert signal.action is Action.BUY
    assert signal.confidence > 0


def test_create_strategy_by_name():
    strategy = create_strategy("order_book_imbalance", {"threshold": 0.4})
    assert isinstance(strategy, OrderBookImbalanceStrategy)
    assert strategy.threshold == 0.4


def test_unknown_strategy_raises():
    with pytest.raises(ValueError):
        create_strategy("does-not-exist")
