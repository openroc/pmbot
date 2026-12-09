"""Shared pytest fixtures."""
from __future__ import annotations

import random
from decimal import Decimal

import pytest

from pmbot.config import Settings
from pmbot.models import BookLevel, OrderBook


@pytest.fixture()
def settings() -> Settings:
    """Fast, deterministic settings for tests."""
    s = Settings()
    s.mode = "simulation"
    s.risk.bankroll = 1000.0
    s.risk.min_order_size = 5.0
    s.risk.max_order_size = 500.0
    s.market_data.poll_interval_s = 0.01
    s.market_data.max_staleness_s = 5.0
    s.execution.retry_backoff_s = 0.0
    s.execution.order_timeout_s = 1.0
    return s


def make_book(
    token_id: str = "TOK",
    *,
    bid: str = "0.49",
    ask: str = "0.51",
    bid_size: str = "200",
    ask_size: str = "200",
    levels: int = 5,
    timestamp: int | None = None,
) -> OrderBook:
    """Build a simple symmetric order book."""
    book = OrderBook(token_id=token_id)
    if timestamp is not None:
        book.timestamp = timestamp
    bid_price = Decimal(bid)
    ask_price = Decimal(ask)
    for level in range(levels):
        book.bids.append(BookLevel(price=bid_price, size=Decimal(bid_size)))
        book.asks.append(BookLevel(price=ask_price, size=Decimal(ask_size)))
        bid_price -= Decimal("0.01")
        ask_price += Decimal("0.01")
    return book


@pytest.fixture()
def book() -> OrderBook:
    return make_book()


@pytest.fixture()
def rng() -> random.Random:
    return random.Random(1234)
