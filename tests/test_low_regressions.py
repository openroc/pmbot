"""Regression tests for the low-severity findings L1-L13.

Every test names the finding it protects, so a future change that re-introduces
the defect fails with a message that points at the original problem.
"""
from __future__ import annotations

import json
import logging
import time
from decimal import Decimal
from pathlib import Path

import pytest

from pmbot.config import Settings
from pmbot.errors import ApiError, ConfigError, RateLimitError, TransportError
from pmbot.execution.broker import Broker, OrderAck, OrderState
from pmbot.execution.engine import ExecutionEngine
from pmbot.execution.paper import PaperBroker
from pmbot.http import ResilientSession
from pmbot.models import Fill, Order, OrderStatus, Portfolio, Side
from pmbot.monitoring import ErrorMonitor
from pmbot.risk.guards import GuardConfig, GuardSet
from pmbot.risk.manager import RiskManager
from pmbot.strategy.base import Action, Signal, Strategy
from pmbot.strategy.strategies import create_strategy

from .conftest import make_book


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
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


class StubBroker(Broker):
    """Broker whose acknowledgement is fully scripted."""

    name = "stub"

    def __init__(self, *, status=OrderStatus.MATCHED, filled_ratio=0.0, state_fills=None):
        self.status = status
        self.filled_ratio = filled_ratio
        self.state_fills = state_fills
        self.orders: list[Order] = []

    def place_order(self, order: Order) -> OrderAck:
        self.orders.append(order)
        return OrderAck(
            client_order_id=order.client_order_id,
            exchange_order_id="EX-1",
            status=self.status,
            filled_size=order.size * Decimal(str(self.filled_ratio)),
            avg_price=order.price,
            accepted=True,
        )

    def cancel_order(self, client_order_id: str) -> bool:
        return True

    def get_state(self, client_order_id: str) -> OrderState | None:
        if self.state_fills is None:
            return None
        return OrderState(
            client_order_id=client_order_id,
            status=OrderStatus.MATCHED,
            filled_size=sum((f.size for f in self.state_fills), Decimal(0)),
            avg_price=self.state_fills[0].price,
            fills=list(self.state_fills),
        )


def _fill(size: str, price: str = "0.51", side=Side.BUY) -> Fill:
    return Fill(
        order_client_id="cid",
        token_id="TOK",
        side=side,
        price=Decimal(price),
        size=Decimal(size),
        venue="test",
    )


# ---------------------------------------------------------------------------
# L1 - an order that did not fill must not look like a normal outcome
# ---------------------------------------------------------------------------
def test_l1_zero_fill_is_reported_as_not_filled(settings):
    """A dead order was reported as "partially filled"."""
    engine = build_engine(StubBroker(filled_ratio=0.0), settings)
    result = engine.execute(buy_signal(), book=make_book())
    assert not result.ok
    assert result.rule == "not_filled"
    assert result.reason == "not filled"


def test_l1_partial_fill_is_reported_as_partially_filled(settings):
    engine = build_engine(StubBroker(filled_ratio=0.5), settings)
    result = engine.execute(buy_signal(), book=make_book())
    assert not result.ok
    assert result.rule == "partially_filled"
    assert "partially filled" in result.reason


def test_l1_several_fills_are_summed_up(settings):
    """The verdict must use the total volume, not the size of the first fill."""
    fills = [_fill("40"), _fill("60")]
    broker = StubBroker(status=OrderStatus.LIVE, filled_ratio=0.0, state_fills=fills)
    engine = build_engine(broker, settings)
    result = engine.execute(buy_signal(), book=make_book())
    assert result.filled_size == Decimal("100")
    assert result.ok


# ---------------------------------------------------------------------------
# L2 - every paper order gets its own id
# ---------------------------------------------------------------------------
def test_l2_paper_orders_get_unique_exchange_ids(settings):
    book = make_book()
    broker = PaperBroker(lambda _token: book, seed=3)
    first = broker.place_order(
        Order(token_id="TOK", side=Side.BUY, price=Decimal("0.51"), size=Decimal("10"))
    )
    second = broker.place_order(
        Order(token_id="TOK", side=Side.BUY, price=Decimal("0.51"), size=Decimal("10"))
    )
    assert first.exchange_order_id != second.exchange_order_id
    assert first.exchange_order_id == "paper-0"
    assert second.exchange_order_id == "paper-1"


# ---------------------------------------------------------------------------
# L3 - the exposure metric must measure exposure
# ---------------------------------------------------------------------------
def test_l3_exposure_metrics_are_renamed_and_mean_what_they_say(settings):
    from pmbot.simulation.metrics import compute_metrics

    metrics = compute_metrics(
        [1000.0, 1000.0],
        [],
        time_in_market=0.25,
        avg_gross_exposure=0.4,
    )
    data = metrics.as_dict()
    assert "exposure_ratio" not in data
    assert data["time_in_market"] == 0.25
    assert data["avg_gross_exposure"] == 0.4


def test_l3_backtest_reports_the_real_exposure(settings):
    from pmbot.simulation.backtest import BacktestEngine

    class AlwaysBuy(Strategy):
        name = "always_buy"

        def __init__(self) -> None:
            super().__init__()

        def on_book(self, context):  # noqa: ANN001
            book = context.book
            if book.best_ask is None:
                return Signal(
                    action=Action.HOLD,
                    token_id=book.token_id,
                    reason="no ask",
                    strategy=self.name,
                )
            return Signal(
                action=Action.BUY,
                token_id=book.token_id,
                price=book.best_ask,
                confidence=1.0,
                size_weight=1.0,
                reason="test",
                strategy=self.name,
            )

    books = [make_book("TOK", timestamp=int(time.time() * 1000) + i * 1000) for i in range(6)]
    result = BacktestEngine(settings, AlwaysBuy(), seed=5).run(books)
    data = result.metrics.as_dict()
    assert "exposure_ratio" not in data
    assert 0.0 <= data["time_in_market"] <= 1.0
    assert data["avg_gross_exposure"] >= 0.0


# ---------------------------------------------------------------------------
# L4 - a reversal opens a new position, and it has to be tracked
# ---------------------------------------------------------------------------
def test_l4_reversal_opens_a_tracked_position(settings):
    from pmbot.simulation.backtest import _TradeTracker

    tracker = _TradeTracker()
    tracker.on_fill("TOK", Side.BUY, 0.50, 100.0, 1)
    # The sell is larger than the long position: it closes it and opens a
    # short of 50 shares.
    tracker.on_fill("TOK", Side.SELL, 0.60, 150.0, 2)
    assert len(tracker.trades) == 1
    assert tracker.trades[0].size == 100.0
    # The remaining 50 shares are a new short position at 0.60 ...
    assert tracker._entry["TOK"][0] == "SELL"
    assert tracker._entry["TOK"][1] == 0.60
    assert tracker._entry["TOK"][2] == 50.0
    # ... and closing it books a second trade against the *new* entry price.
    tracker.on_fill("TOK", Side.BUY, 0.55, 50.0, 3)
    assert len(tracker.trades) == 2
    assert tracker.trades[1].entry_price == 0.60
    assert tracker.trades[1].size == 50.0


# ---------------------------------------------------------------------------
# L5 - masked() must not leak a secret
# ---------------------------------------------------------------------------
def test_l5_short_secret_is_masked_completely():
    from pmbot.clients.auth import Credentials

    secret = "abcdefghijklm"  # 13 characters
    masked = Credentials(api_secret=secret).masked()
    assert masked["api_secret"] == "***"
    assert secret not in masked["api_secret"]


def test_l5_long_secret_shows_only_a_prefix():
    from pmbot.clients.auth import Credentials

    secret = "abcdefghijklmnopqrstuvwxyz"
    masked = Credentials(api_secret=secret).masked()
    assert masked["api_secret"].startswith("abcd")
    assert "efghij" not in masked["api_secret"]
    assert "26 chars" in masked["api_secret"]


# ---------------------------------------------------------------------------
# L6 - unknown strategy parameters must not be swallowed
# ---------------------------------------------------------------------------
def test_l6_unknown_strategy_parameter_is_rejected():
    with pytest.raises(ConfigError) as excinfo:
        create_strategy("momentum", {"lookbak": 5})
    assert "lookbak" in str(excinfo.value)


def test_l6_known_strategy_parameters_still_work():
    strategy = create_strategy("momentum", {"lookback": 3})
    assert strategy.lookback == 3


# ---------------------------------------------------------------------------
# L7 - the transport must count the failures it actually has
# ---------------------------------------------------------------------------
class _FakeResponse:
    def __init__(self, status_code: int, text: str = "") -> None:
        self.status_code = status_code
        self.text = text
        self.headers: dict[str, str] = {}


class _FakeSession:
    def __init__(self, responses) -> None:
        self.responses = list(responses)
        self.headers: dict[str, str] = {}
        self.proxies: dict[str, str] = {}
        self.calls = 0

    def request(self, method, url, **kwargs):  # noqa: ANN001
        self.calls += 1
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self) -> None:
        pass


def _session_with(responses, **kwargs) -> ResilientSession:
    session = ResilientSession(
        timeout_s=1.0,
        max_retries=1,
        sleep=lambda _s: None,
        session=_FakeSession(responses),
        **kwargs,
    )
    return session


def test_l7_server_error_is_counted_as_a_failure():
    session = _session_with([_FakeResponse(500), _FakeResponse(500)])
    with pytest.raises(TransportError):
        session.get("https://clob.test/book")
    assert session.stats["failures"] == 1
    assert session.stats["requests"] == 2
    assert session.stats["retries"] == 1


def test_l7_rate_limit_is_counted_as_a_failure():
    session = _session_with([_FakeResponse(429), _FakeResponse(429)])
    with pytest.raises(RateLimitError):
        session.get("https://clob.test/book")
    assert session.stats["failures"] == 1


def test_l7_client_error_is_counted_as_a_failure():
    session = _session_with([_FakeResponse(404, "not found")])
    with pytest.raises(ApiError):
        session.get("https://clob.test/book")
    assert session.stats["failures"] == 1


def test_l7_successful_request_is_not_a_failure():
    session = _session_with([_FakeResponse(200, "{}")])
    session.get("https://clob.test/book")
    assert session.stats["failures"] == 0
    assert session.stats["requests"] == 1


def test_l7_failures_are_visible_in_the_status(settings):
    from pmbot.app import TradingApp

    app = TradingApp(settings)
    app.session.stats["requests"] = 7
    app.session.stats["failures"] = 2
    status = app.status()
    assert status.http_requests == 7
    assert status.http_failures == 2


# ---------------------------------------------------------------------------
# L8 - the CLI has to honour the logging and transport configuration
# ---------------------------------------------------------------------------
def _write_config(tmp_path, **monitoring) -> str:
    path = tmp_path / "config.yaml"
    lines = ["mode: paper", "monitoring:"]
    for key, value in monitoring.items():
        # Single quotes: a Windows path contains backslashes, which YAML would
        # interpret as escape sequences in a double-quoted scalar.
        lines.append(f"  {key}: '{value}'")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def test_l8_cli_uses_the_configured_log_file_and_level(tmp_path):
    import argparse

    from pmbot import cli

    log_file = tmp_path / "logs" / "cli.log"
    config = _write_config(tmp_path, log_level="DEBUG", log_file=str(log_file), json_logs="false")
    args = argparse.Namespace(config=config)
    try:
        cli._configure_logging(args)
        root = logging.getLogger("pmbot")
        assert root.level == logging.DEBUG
        handlers = [h for h in root.handlers if isinstance(h, logging.FileHandler)]
        assert handlers, "the CLI must write to the configured log file"
        assert Path(handlers[0].baseFilename) == log_file
    finally:
        cli.configure_logging(level="INFO")


def test_l8_cli_session_uses_the_configured_backoff(settings):
    from pmbot import cli

    settings.network.backoff_base_s = 1.5
    settings.network.backoff_max_s = 9.0
    settings.network.circuit_failure_threshold = 3
    settings.network.circuit_reset_s = 11.0
    session = cli._session(settings)
    assert session.backoff_base_s == 1.5
    assert session.backoff_max_s == 9.0
    assert session.breaker.failure_threshold == 3
    assert session.breaker.reset_timeout_s == 11.0


# ---------------------------------------------------------------------------
# L9 - settings that are documented must do something
# ---------------------------------------------------------------------------
def test_l9_data_host_is_gone():
    """The setting was never read by any client."""
    from pmbot.config import NetworkConfig, build_dataclass

    assert not hasattr(Settings().network, "data_host")
    with pytest.raises(ConfigError):
        build_dataclass(NetworkConfig, {"data_host": "https://data-api.polymarket.com"})


def test_l9_heartbeat_interval_is_applied(settings):
    from pmbot.app import TradingApp

    settings.monitoring.heartbeat_interval_s = 12.5
    app = TradingApp(settings)
    assert app._heartbeat_interval_s == 12.5


# ---------------------------------------------------------------------------
# L10 - the status must describe the run correctly
# ---------------------------------------------------------------------------
def test_l10_status_lists_the_tokens_of_the_run(settings):
    from pmbot.app import TradingApp

    settings.token_ids = ["TOK"]
    app = TradingApp(settings)
    assert app.status().tokens == ["TOK"]


def test_l10_status_counts_only_real_positions(settings):
    from pmbot.app import TradingApp

    app = TradingApp(settings)
    # ``Portfolio.position()`` leaves a zero-sized placeholder behind.
    app.portfolio.position("TOK")
    assert app.status().positions == 0
    app.portfolio.position("TOK").size = Decimal("10")
    assert app.status().positions == 1


# ---------------------------------------------------------------------------
# L11 - the history window must be usable
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("window", [0, 1, -1])
def test_l11_invalid_history_window_is_rejected(settings, window):
    settings.market_data.history_window = window
    with pytest.raises(ConfigError):
        settings.validate()


def test_l11_valid_history_window_is_accepted(settings):
    settings.market_data.history_window = 2
    settings.validate()


# ---------------------------------------------------------------------------
# L12 - a zero price is a price, not a missing value
# ---------------------------------------------------------------------------
def test_l12_book_command_reports_zero_mid_and_spread(tmp_path, monkeypatch, capsys):
    import pmbot.clients.clob as clob_module
    from pmbot import cli

    book = make_book(bid="0", ask="0", bid_size="1", ask_size="1")

    class _FakeClient:
        def __init__(self, host, session, *args, **kwargs):
            self.host = host

        def get_book(self, token_id):
            return book

    monkeypatch.setattr(clob_module, "PolymarketCLOBClient", _FakeClient)
    config = _write_config(tmp_path)
    exit_code = cli.main(["book", "--token", "TOK", "--config", config])
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mid"] == "0"
    assert payload["spread"] == "0"


# ---------------------------------------------------------------------------
# L13 - freshness is measured with the local clock
# ---------------------------------------------------------------------------
def test_l13_freshness_does_not_depend_on_the_exchange_clock(settings):
    from pmbot.marketdata.collector import MarketDataCollector

    old = make_book(timestamp=int((time.time() - 600) * 1000))
    collector = MarketDataCollector(lambda _tokens: {"TOK": old}, ["TOK"], settings)
    collector.poll_once()
    assert not collector.is_stale("TOK")
    assert collector.age_seconds("TOK") < 1.0


def test_l13_change_age_follows_the_content(settings):
    from pmbot.marketdata.collector import MarketDataCollector

    first = make_book(timestamp=int(time.time() * 1000))
    second = make_book(timestamp=int(time.time() * 1000) + 1000, ask_size="300")
    state = {"n": 0}

    def fetch(_tokens):
        state["n"] += 1
        return {"TOK": first if state["n"] == 1 else second}

    collector = MarketDataCollector(fetch, ["TOK"], settings)
    collector.poll_once()
    # The content did not change, so the change age grows.
    assert collector.change_age_seconds("TOK") is not None
    collector._changed_at["TOK"] -= 30.0
    assert collector.change_age_seconds("TOK") >= 30.0
    # A real change resets it.
    collector.poll_once()
    assert collector.change_age_seconds("TOK") < 1.0


def test_l13_seconds_timestamps_are_normalised_to_milliseconds():
    from pmbot.clients.clob import _normalise_timestamp

    assert _normalise_timestamp(1_700_000_000) == 1_700_000_000_000
    assert _normalise_timestamp(1_700_000_000_123) == 1_700_000_000_123
