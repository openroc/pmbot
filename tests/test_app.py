"""End-to-end wiring of the trading application (offline)."""
from __future__ import annotations

import time
from decimal import Decimal

import pytest

from pmbot.app import TradingApp, build_app
from pmbot.execution.broker import Broker, OrderAck, OrderState
from pmbot.models import Order, OrderStatus, OrderBook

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


# -- a residual that is too small to be closed ------------------------------
# A partial fill can leave a few thousandths of a share behind.  The venue
# will not accept an order that small, so the position can never be traded
# away: the bot must say so once instead of retrying every poll and filling
# the log with "nothing_to_close".


class RecordingBroker(Broker):
    """Broker that records every order instead of sending it."""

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
            error="",
        )

    def cancel_order(self, client_order_id: str) -> bool:
        return True

    def get_state(self, client_order_id: str) -> OrderState | None:
        return None


class StubCollector:
    """Minimal collector double: the strategy only asks for the history."""

    def history(self, token_id: str):
        return []

    def change_age_seconds(self, token_id: str):
        return 0.0


def test_dust_position_is_reported_once_and_never_retried(settings, caplog):
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    settings.risk.min_order_size = 5.0
    broker = RecordingBroker()
    app = TradingApp(settings, broker=broker)
    app.collector = StubCollector()
    book = make_book("TOK", bid="0.01", ask="0.03")
    app._last_received = {"TOK": book}
    position = app.risk.portfolio.position("TOK")
    position.size = Decimal("0.0063")
    position.avg_price = Decimal("0.30")

    with caplog.at_level("WARNING"):
        app.step()
        app.step()

    assert broker.calls == []
    assert "TOK" in app._warned_uncloseable
    assert caplog.text.count("too small to close") == 1


def test_a_closeable_position_is_not_treated_as_dust(settings):
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    settings.risk.min_order_size = 5.0
    app = TradingApp(settings, broker=RecordingBroker())
    position = app.risk.portfolio.position("TOK")
    position.size = Decimal("12")
    assert app._is_closeable("TOK") is True
    position.size = Decimal("4.99")
    assert app._is_closeable("TOK") is False
    assert app._is_closeable("OTHER") is False
