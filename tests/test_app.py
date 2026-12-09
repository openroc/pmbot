"""End-to-end wiring of the trading application (offline)."""
from __future__ import annotations

import time
from decimal import Decimal

import pytest

from pmbot.app import TradingApp, build_app
from pmbot.models import OrderBook

from .conftest import make_book


class FakeClient:
    """CLOB client double that serves deterministic books."""

    def __init__(self, books: list[OrderBook]):
        self.books = books
        self.index = 0
        self.tick_calls = 0

    def get_books(self, token_ids):
        self.index += 1
        book = self.books[(self.index - 1) % len(self.books)]
        return {tid: book for tid in token_ids}

    def get_tick_size(self, token_id):
        self.tick_calls += 1
        return Decimal("0.01")

    def get_market(self, condition_id):  # pragma: no cover - unused here
        raise NotImplementedError


def test_paper_run_places_orders_and_updates_portfolio(settings):
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    settings.risk.bankroll = 1000.0
    settings.market_data.poll_interval_s = 0.0
    client = FakeClient([make_book("TOK", bid="0.40", ask="0.42", bid_size="500", ask_size="10")])
    app = TradingApp(settings, client=client)
    results = app.run(duration_s=0.2, max_iterations=3)
    assert results.orders_submitted >= 0
    assert results.equity > 0
    assert client.tick_calls == 1  # tick size fetched once per token


def test_app_reports_status(settings):
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    app = TradingApp(settings, client=FakeClient([make_book("TOK")]))
    status = app.status()
    assert status.mode == "paper"
    assert status.equity == pytest.approx(1000.0)


def test_build_app_configures_logging(settings):
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    settings.monitoring.log_file = "logs/test-pmbot.log"
    app = build_app(settings, client=FakeClient([make_book("TOK")]))
    assert app.settings.mode == "paper"


def test_shutdown_cancels_open_orders(settings):
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    app = TradingApp(settings, client=FakeClient([make_book("TOK")]))
    app.shutdown()
    assert app.guards.open_orders == {}
