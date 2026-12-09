"""Paper broker matching behaviour."""
from __future__ import annotations

import random
from decimal import Decimal

import pytest

from pmbot.execution.paper import PaperBroker
from pmbot.models import Order, OrderStatus, Side

from .conftest import make_book


def order(**kwargs) -> Order:
    defaults = dict(
        token_id="TOK",
        side=Side.BUY,
        price=Decimal("0.51"),
        size=Decimal("10"),
        client_order_id="cid",
    )
    defaults.update(kwargs)
    return Order(**defaults)


def test_buy_fills_at_best_ask():
    book = make_book(bid="0.49", ask="0.51")
    broker = PaperBroker(lambda _t: book, seed=1, rng=random.Random(1))
    ack = broker.place_order(order())
    assert ack.accepted
    assert ack.status is OrderStatus.MATCHED
    assert ack.filled_size == Decimal("10")
    assert ack.avg_price == Decimal("0.51")


def test_sweep_pays_worse_prices_for_larger_orders():
    book = make_book(bid="0.49", ask="0.51", ask_size="10")
    broker = PaperBroker(lambda _t: book, seed=2, rng=random.Random(2))
    # A marketable buy (limit 0.53) walks the book: 10 at 0.51 and 15 at 0.52.
    ack = broker.place_order(order(price=Decimal("0.53"), size=Decimal("25")))
    assert ack.avg_price > Decimal("0.51")
    assert ack.filled_size == Decimal("25")


def test_limit_price_is_never_violated():
    """A limit order may never fill at a worse price than its limit."""
    book = make_book(bid="0.49", ask="0.51", ask_size="10")
    broker = PaperBroker(lambda _t: book, seed=2, rng=random.Random(2))
    # Only 10 shares rest at 0.51; the rest of the book is above the limit.
    ack = broker.place_order(order(price=Decimal("0.51"), size=Decimal("25")))
    assert ack.filled_size == Decimal("10")
    assert ack.avg_price == Decimal("0.51")
    assert ack.status is OrderStatus.LIVE


def test_partial_fill_when_liquidity_is_thin():
    book = make_book(bid="0.49", ask="0.51", ask_size="1")
    broker = PaperBroker(lambda _t: book, seed=3, rng=random.Random(3))
    ack = broker.place_order(order(size=Decimal("100")))
    assert ack.accepted
    assert Decimal(0) < ack.filled_size < Decimal("100")
    assert ack.status is OrderStatus.LIVE


def test_rejection_rate_is_respected():
    book = make_book()
    broker = PaperBroker(lambda _t: book, rejection_rate=1.0, seed=4, rng=random.Random(4))
    ack = broker.place_order(order())
    assert not ack.accepted
    assert ack.status is OrderStatus.REJECTED
    assert broker.rejected == 1


def test_no_book_rejects_order():
    broker = PaperBroker(lambda _t: None, seed=5, rng=random.Random(5))
    ack = broker.place_order(order())
    assert not ack.accepted


def test_cancel_order():
    book = make_book(bid="0.49", ask="0.51", ask_size="1")
    broker = PaperBroker(lambda _t: book, seed=6, rng=random.Random(6))
    broker.place_order(order(size=Decimal("100")))
    assert broker.cancel_order("cid") is True
    state = broker.get_state("cid")
    assert state is not None and state.status is OrderStatus.CANCELED
    assert broker.cancel_order("cid") is False


def test_fill_ratio_limits_size():
    book = make_book()
    broker = PaperBroker(
        lambda _t: book, fill_ratio=0.5, partial_fill_ratio=0.0, seed=7, rng=random.Random(7)
    )
    ack = broker.place_order(order(size=Decimal("100")))
    assert ack.filled_size == Decimal("50")
