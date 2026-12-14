"""Regression tests for the defects found in ``CODE_REVIEW.md``.

Every test in this file reproduces one reported defect (H1-H3, M1-M8) and
fails on the pre-fix code.  The comments above each test name the defect and
describe the broken behaviour that is now prevented.
"""
from __future__ import annotations

import json
import sqlite3
import time
from decimal import Decimal

import pytest

from pmbot.app import TradingApp, doctor
from pmbot.cli import build_parser, main
from pmbot.clients.clob import PolymarketCLOBClient
from pmbot.config import RiskConfig, Settings
from pmbot.errors import ConfigError, PMBotError, RiskViolation
from pmbot.execution.broker import Broker, OrderAck, OrderState
from pmbot.execution.engine import ExecutionEngine
from pmbot.execution.live import LiveBroker
from pmbot.models import BookLevel, Fill, Order, OrderBook, OrderStatus, Portfolio, Side
from pmbot.marketdata.recorder import MarketDataRecorder
from pmbot.monitoring import ErrorMonitor
from pmbot.risk.guards import GuardConfig, GuardSet
from pmbot.risk.manager import RiskManager
from pmbot.simulation.backtest import BacktestEngine, _TradeTracker
from pmbot.strategy.base import Action, Signal, Strategy, StrategyContext
from pmbot.strategy.strategies import OrderBookImbalanceStrategy

from .conftest import make_book
from .test_app import FakeClient


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
class _NoHttp:
    """HTTP double that must never be called in these tests."""

    def get(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("unexpected HTTP call")

    def post(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("unexpected HTTP call")


class ExchangeDouble:
    """Mimics ``py_clob_client.ClobClient`` with *foreign* exchange ids.

    The exchange generates its own ``clientOrderID`` (a signature hash) that
    pmbot can never know - this is what the real CLOB does.
    """

    def __init__(self, order_id: str = "0xEXCHANGE1"):
        self.order_id = order_id
        self.cancelled: list[str] = []
        self.posted: list[object] = []
        self.orders: list[dict] = [
            {
                "orderID": order_id,
                "clientOrderID": "0xsignaturehash",
                "status": "LIVE",
                "size_matched": "0",
                "associate_trades": [],
            }
        ]

    def create_order(self, args):
        return args

    def post_order(self, signed_order, order_type="GTC"):
        self.posted.append(signed_order)
        return {
            "success": True,
            "orderID": self.order_id,
            "status": "LIVE",
            "statuses": ["LIVE"],
            "size_matched": "0",
        }

    def cancel(self, order_id):
        self.cancelled.append(order_id)
        return {"canceled": [order_id]}

    def cancel_orders(self, order_ids):
        self.cancelled.extend(order_ids)
        return {"canceled": list(order_ids)}

    def get_orders(self, params=None, next_cursor="MA=="):
        return list(self.orders)

    def get_trades(self, params=None, next_cursor="MA=="):
        return []


class CaptureBroker(Broker):
    """Broker that records the orders it receives and fills them completely."""

    name = "capture"

    def __init__(self) -> None:
        self.orders: list[Order] = []

    def place_order(self, order: Order) -> OrderAck:
        self.orders.append(order)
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


def build_engine(broker: Broker, settings: Settings) -> ExecutionEngine:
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
    engine = ExecutionEngine(broker, risk, guards, ErrorMonitor(), settings, sleep=lambda _s: None)
    return engine


# ---------------------------------------------------------------------------
# H1 - live orders cannot be tracked, observed or cancelled
# ---------------------------------------------------------------------------
def test_h1_cancel_uses_the_exchange_order_id():
    """Before the fix the internal uuid was sent to the exchange as order id."""
    trading = ExchangeDouble()
    client = PolymarketCLOBClient("https://clob.test", _NoHttp(), trading_client=trading)
    broker = LiveBroker(client)
    order = Order(
        token_id="TOK",
        side=Side.BUY,
        price=Decimal("0.51"),
        size=Decimal("10"),
        client_order_id="internal-uuid-1234",
    )
    ack = broker.place_order(order)
    assert ack.exchange_order_id == "0xEXCHANGE1"

    assert broker.cancel_order("internal-uuid-1234") is True
    assert trading.cancelled == ["0xEXCHANGE1"]
    assert "internal-uuid-1234" not in trading.cancelled


def test_h1_state_is_found_through_the_exchange_order_id():
    """Before the fix ``get_state`` always returned ``None``."""
    trading = ExchangeDouble()
    client = PolymarketCLOBClient("https://clob.test", _NoHttp(), trading_client=trading)
    broker = LiveBroker(client)
    order = Order(
        token_id="TOK",
        side=Side.BUY,
        price=Decimal("0.51"),
        size=Decimal("10"),
        client_order_id="internal-uuid-1234",
    )
    broker.place_order(order)
    state = broker.get_state("internal-uuid-1234")
    assert state is not None
    assert state.status is OrderStatus.LIVE


def test_h1_unknown_order_is_not_reported_as_cancelled():
    """Before the fix an unknown id was cancelled anyway and reported as success."""
    trading = ExchangeDouble()
    client = PolymarketCLOBClient("https://clob.test", _NoHttp(), trading_client=trading)
    broker = LiveBroker(client)
    assert broker.cancel_order("never-placed") is False
    assert trading.cancelled == []


# ---------------------------------------------------------------------------
# H2 - the defensive stop is priced at the mid and never fills
# ---------------------------------------------------------------------------
def test_h2_close_order_is_priced_at_the_bid(settings):
    """Before the fix the close was priced at the mid (0.40) and rested."""
    broker = CaptureBroker()
    engine = build_engine(broker, settings)
    position = engine.risk.portfolio.position("TOK")
    position.size = Decimal("500")
    position.avg_price = Decimal("0.55")

    book = make_book("TOK", bid="0.39", ask="0.40", bid_size="500", ask_size="500")
    signal = Signal(action=Action.CLOSE, token_id="TOK", price=Decimal("0.395"))
    result = engine.execute(signal, book=book)

    assert result.ok
    order = broker.orders[-1]
    assert order.side is Side.SELL
    # A long is closed by hitting the bid, never by resting inside the spread.
    assert order.price == Decimal("0.39")


def test_h2_short_is_closed_by_lifting_the_ask(settings):
    """Before the fix a short was closed at the mid instead of the ask."""
    settings.risk.max_daily_loss = 0.9
    settings.risk.max_drawdown = 0.9
    broker = CaptureBroker()
    engine = build_engine(broker, settings)
    position = engine.risk.portfolio.position("TOK")
    position.size = Decimal("-500")
    position.avg_price = Decimal("0.45")

    book = make_book("TOK", bid="0.38", ask="0.40", bid_size="500", ask_size="500")
    signal = Signal(action=Action.CLOSE, token_id="TOK", price=Decimal("0.39"))
    result = engine.execute(signal, book=book)

    assert result.ok
    order = broker.orders[-1]
    assert order.side is Side.BUY
    # A short is closed by lifting the ask, never by resting inside the spread.
    assert order.price == Decimal("0.40")


# ---------------------------------------------------------------------------
# H3 - the market-data recorder is never enabled
# ---------------------------------------------------------------------------
def test_h3_recorder_is_created_and_filled(tmp_path, settings):
    """Before the fix no recorder was constructed and no database was written."""
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    settings.market_data.record = True
    settings.market_data.db_path = str(tmp_path / "marketdata.sqlite")

    app = TradingApp(settings, client=FakeClient([make_book("TOK")]))
    assert app.recorder is not None

    app.run(duration_s=0.2, max_iterations=2)
    assert (tmp_path / "marketdata.sqlite").exists()
    with sqlite3.connect(tmp_path / "marketdata.sqlite") as conn:
        rows = conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    assert rows >= 1


# ---------------------------------------------------------------------------
# M1 - a BUY that flips a short keeps the old cost basis
# ---------------------------------------------------------------------------
def test_m1_buy_flip_resets_the_average_price():
    """Before the fix the flipped long kept the short's average price (0.50)."""
    manager = RiskManager(RiskConfig(bankroll=1000.0), Portfolio(cash=Decimal("1000")))
    manager.apply_fill(
        Fill(order_client_id="1", token_id="TOK", side=Side.SELL, price=Decimal("0.50"), size=Decimal("10"))
    )
    manager.apply_fill(
        Fill(order_client_id="2", token_id="TOK", side=Side.BUY, price=Decimal("0.40"), size=Decimal("15"))
    )
    position = manager.portfolio.positions["TOK"]
    assert position.size == Decimal("5")
    assert position.avg_price == Decimal("0.40")
    position.last_mark = Decimal("0.40")
    assert position.unrealized_pnl == Decimal("0")


# ---------------------------------------------------------------------------
# M2 - the total exposure limit is blind to short positions
# ---------------------------------------------------------------------------
def _short_manager() -> RiskManager:
    portfolio = Portfolio(cash=Decimal("1000"))
    manager = RiskManager(RiskConfig(bankroll=1000.0, max_total_exposure=0.60), portfolio)
    manager.apply_fill(
        Fill(order_client_id="1", token_id="TOK", side=Side.SELL, price=Decimal("0.50"), size=Decimal("1000"))
    )
    portfolio.position("TOK").last_mark = Decimal("0.50")
    return manager


def test_m2_total_exposure_is_absolute_for_shorts():
    """Before the fix a net short produced a *negative* exposure."""
    manager = _short_manager()
    assert manager.portfolio.market_value == Decimal("-500.00")
    assert manager.total_exposure == pytest.approx(0.5)
    assert manager.total_exposure > 0


def test_m2_total_exposure_limit_blocks_a_new_long_next_to_a_short():
    """Before the fix the signed value let the short slip past the limit."""
    manager = _short_manager()
    # A new position in another market must not hide behind the negative
    # market value of the short.
    decision = manager.evaluate(
        side=Side.BUY, price=Decimal("0.50"), token_id="TOK2", size=Decimal("300")
    )
    assert not decision.approved
    assert decision.rule == "max_total_exposure"


# ---------------------------------------------------------------------------
# M3 - a dust position can never be closed
# ---------------------------------------------------------------------------
def test_m3_dust_position_can_be_closed(settings):
    """Before the fix the close was rejected by the min_order_size guard."""
    broker = CaptureBroker()
    engine = build_engine(broker, settings)
    position = engine.risk.portfolio.position("TOK")
    position.size = Decimal("3.5")
    position.avg_price = Decimal("0.50")

    book = make_book("TOK", bid="0.49", ask="0.51")
    signal = Signal(action=Action.CLOSE, token_id="TOK", price=Decimal("0.50"))
    result = engine.execute(signal, book=book)

    assert result.ok
    assert broker.orders[-1].size == Decimal("3.50")


def test_m3_minimum_size_still_applies_to_regular_orders(settings):
    """The exemption only applies to reduce-only orders."""
    broker = CaptureBroker()
    engine = build_engine(broker, settings)
    order = Order(
        token_id="TOK", side=Side.BUY, price=Decimal("0.51"), size=Decimal("1"),
        client_order_id="tiny",
    )
    with pytest.raises(RiskViolation) as excinfo:
        engine.guards.validate(order)
    assert excinfo.value.rule == "min_order_size"
    assert broker.orders == []


# ---------------------------------------------------------------------------
# M4 - stale market data drives the stop-loss
# ---------------------------------------------------------------------------
def test_m4_stale_book_does_not_trigger_a_stop_loss(settings):
    """Before the fix a 60 second old book still produced a CLOSE order."""
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    settings.market_data.record = False
    settings.market_data.max_staleness_s = 5.0

    old_ts = int(time.time() * 1000) - 60_000
    book = make_book("TOK", bid="0.39", ask="0.40", timestamp=old_ts)
    app = TradingApp(settings, client=FakeClient([book]))

    position = app.portfolio.position("TOK")
    position.size = Decimal("500")
    position.avg_price = Decimal("0.55")

    collector = app.setup_collector(["TOK"])
    collector.poll_once()

    results = app.step()
    assert results == []
    assert app.engine.stats["submitted"] == 0
    # The position is not marked with the stale mid price either.
    assert position.last_mark is None


# ---------------------------------------------------------------------------
# M5 - any unexpected exception kills the trading loop
# ---------------------------------------------------------------------------
def test_m5_unexpected_exception_does_not_kill_the_loop(settings, monkeypatch):
    """Before the fix the exception escaped ``run()`` and the bot died."""
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    settings.market_data.record = False
    settings.market_data.poll_interval_s = 0.0

    app = TradingApp(settings, client=FakeClient([make_book("TOK")]))
    calls = {"n": 0}

    def boom():
        calls["n"] += 1
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(app, "step", boom)
    app.run(duration_s=5, max_iterations=3)

    assert calls["n"] == 3
    assert app.monitor.snapshot()["counters"]["trading_loop"] == 3


# ---------------------------------------------------------------------------
# M6 - `doctor --offline` always exits with 0
# ---------------------------------------------------------------------------
def test_m6_doctor_offline_exit_code_is_nonzero_on_failure(monkeypatch, capsys):
    """Before the fix the exit code was 0 even though the report said ok=false."""
    for var in (
        "POLYMARKET_PRIVATE_KEY",
        "POLYMARKET_API_KEY",
        "POLYMARKET_API_SECRET",
        "POLYMARKET_API_PASSPHRASE",
    ):
        monkeypatch.delenv(var, raising=False)

    exit_code = main(["--config", "config/config.yaml", "doctor", "--offline"])
    payload = json.loads(capsys.readouterr().out)

    assert payload["ok"] is False
    assert exit_code == 1
    skipped = [c for c in payload["checks"] if c["name"] == "clob-api"]
    assert skipped and skipped[0].get("skipped") is True


# ---------------------------------------------------------------------------
# M7 - a missing configuration file silently falls back to the defaults
# ---------------------------------------------------------------------------
def test_m7_missing_config_from_the_environment_is_an_error(monkeypatch):
    """Before the fix the missing file produced the built-in defaults."""
    monkeypatch.setenv("PMBOT_CONFIG", "no/such/config.yaml")
    with pytest.raises(ConfigError):
        Settings.load()


def test_m7_missing_default_config_is_an_error(monkeypatch, tmp_path):
    monkeypatch.delenv("PMBOT_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigError):
        Settings.load()


# ---------------------------------------------------------------------------
# M8 - every error above the threshold raises a new alert
# ---------------------------------------------------------------------------
def test_m8_alert_is_raised_once_per_threshold_crossing():
    """Before the fix four errors produced four alerts and four webhooks."""
    alerts = []
    monitor = ErrorMonitor(threshold=2, window_s=60, on_alert=alerts.append)
    for i in range(5):
        monitor.record_error("api", str(i))
    assert len(alerts) == 1
    assert monitor.suppressed_alerts == 3


def test_m8_alert_is_rearmed_after_the_window_drains():
    alerts = []
    monitor = ErrorMonitor(threshold=2, window_s=60, on_alert=alerts.append)
    monitor.record_error("api", "1")
    monitor.record_error("api", "2")
    monitor.record_success()
    monitor.record_error("api", "3")
    monitor.record_error("api", "4")
    assert len(alerts) == 2


# ---------------------------------------------------------------------------
# Reporting regressions found while running a real paper session
# ---------------------------------------------------------------------------
def _skewed_books(count: int = 3, token_id: str = "TOK") -> list:
    """Books with a strong bid-side skew, so the strategy signals immediately."""
    return [
        make_book(
            token_id,
            bid="0.49",
            ask="0.51",
            bid_size="400",
            ask_size="100",
            timestamp=1_700_000_001 + index,
        )
        for index in range(count)
    ]


def _imbalance_strategy() -> OrderBookImbalanceStrategy:
    """The imbalance strategy with the edge gate switched off.

    The tests below are about the *reporting* of a run, not about the entry
    rules of the strategy, so they must not depend on how much history the
    strategy has collected (``edge_multiple=0`` disables the gate).
    """
    return OrderBookImbalanceStrategy(
        threshold=0.35, min_depth=50.0, max_spread=0.05, edge_multiple=0.0
    )


def test_backtest_start_equity_is_the_configured_capital(settings):
    """The equity curve used to start *after* the first fill.

    That hid the entry spread: a run that bought on its very first book
    reported ``start_equity`` as the already-marked equity instead of the
    capital the operator configured.
    """
    result = BacktestEngine(settings, _imbalance_strategy(), seed=1).run(_skewed_books())

    assert result.signals_actionable >= 1
    assert result.orders_executed >= 1
    assert result.metrics.start_equity == pytest.approx(settings.risk.bankroll)
    assert result.equity_curve[0] == pytest.approx(settings.risk.bankroll)


def test_signals_actionable_counts_signals_not_executions(settings):
    """``signals_actionable`` used to count filled orders instead of signals.

    With every order blocked it reported 0 even though the strategy produced
    an actionable signal on every book.
    """
    settings.risk.min_order_size = 1_000_000.0
    result = BacktestEngine(settings, _imbalance_strategy(), seed=1).run(_skewed_books(4))

    assert len(result.orders) == 4
    assert result.signals_actionable == 4
    assert result.orders_executed == 0
    summary = result.summary()
    assert summary["signals_actionable"] == 4
    assert summary["orders_executed"] == 0


def test_saturated_market_limit_is_reported_as_such(settings):
    """A full per-market allowance used to be blamed on ``min_order_size``.

    The signal was sized to 0.00 because no headroom was left, then rejected
    with "size 0.00 below 5.0" - a message that points at the wrong rule.
    """
    broker = CaptureBroker()
    engine = build_engine(broker, settings)
    book = make_book("TOK", bid="0.49", ask="0.51")
    position = engine.risk.portfolio.position("TOK")
    position.size = Decimal("5000")
    position.avg_price = Decimal("0.55")

    result = engine.execute(
        Signal(action=Action.BUY, token_id="TOK", price=Decimal("0.51")), book=book
    )
    assert result.ok is False
    assert result.rule == "max_position_per_market"
    assert "headroom" in result.reason


def test_close_without_a_position_is_rejected(settings):
    """A CLOSE with nothing to close used to be submitted as a 0-size order."""
    broker = CaptureBroker()
    engine = build_engine(broker, settings)
    book = make_book("TOK", bid="0.49", ask="0.51")

    result = engine.execute(
        Signal(action=Action.CLOSE, token_id="TOK", price=Decimal("0.49")), book=book
    )

    assert result.ok is False
    assert result.rule == "nothing_to_close"
    assert broker.orders == []


# ---------------------------------------------------------------------------
# doctor - a broken import chain is not the same as "not installed"
# ---------------------------------------------------------------------------
def _doctor_with_import_error(monkeypatch, settings, error: BaseException) -> dict:
    """Run ``doctor`` while ``import py_clob_client`` raises ``error``."""
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "py_clob_client":
            raise error
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    return doctor(settings, check_network=False)


def _py_clob_client_check(report: dict) -> dict:
    return next(check for check in report["checks"] if check["name"] == "py-clob-client")


def test_doctor_reports_a_broken_install_instead_of_a_missing_package(settings, monkeypatch):
    """An ABI mismatch used to be reported as "not installed".

    That is exactly what happened after a venv was re-created with a different
    Python version: pip listed py-clob-client as satisfied while
    ``pydantic_core`` could not be imported.
    """
    error = ImportError(
        "cannot import name 'ArgsKwargs' from 'pydantic_core._pydantic_core' (unknown location)"
    )
    entry = _py_clob_client_check(_doctor_with_import_error(monkeypatch, settings, error))

    assert entry["ok"] is False
    assert "not importable" in entry["detail"]
    assert "ArgsKwargs" in entry["detail"]
    assert "not installed" not in entry["detail"]


def test_doctor_names_a_missing_dependency(settings, monkeypatch):
    """A missing transitive dependency is reported with its own name."""
    error = ModuleNotFoundError("No module named 'pydantic_core'", name="pydantic_core")
    entry = _py_clob_client_check(_doctor_with_import_error(monkeypatch, settings, error))

    assert entry["ok"] is False
    assert "dependency 'pydantic_core' is missing" in entry["detail"]


def test_doctor_still_reports_a_package_that_is_really_missing(settings, monkeypatch):
    """The genuine "not installed" case keeps its original wording."""
    error = ModuleNotFoundError("No module named 'py_clob_client'", name="py_clob_client")
    entry = _py_clob_client_check(_doctor_with_import_error(monkeypatch, settings, error))

    assert entry["ok"] is False
    assert entry["detail"].startswith("not installed")


# ---------------------------------------------------------------------------
# CLI: global options must work on either side of the subcommand
# ---------------------------------------------------------------------------
def test_config_can_be_given_after_the_subcommand():
    """``pmbot paper --config x.yaml`` used to fail with "unrecognized arguments".

    ``--config`` was only defined on the top-level parser, so users had to put
    it before the subcommand; the natural order produced a hard argparse
    error instead of a hint.
    """
    args = build_parser().parse_args(["paper", "--config", "config.local.yaml", "--duration", "60"])

    assert args.command == "paper"
    assert args.config == "config.local.yaml"
    assert args.duration == 60


def test_config_before_the_subcommand_still_works():
    args = build_parser().parse_args(["--config", "config.local.yaml", "paper"])

    assert args.command == "paper"
    assert args.config == "config.local.yaml"


def test_global_option_before_the_subcommand_is_not_overwritten():
    """A value given before the subcommand must survive the subparser."""
    args = build_parser().parse_args(["--config", "before.yaml", "--bankroll", "1234", "paper"])

    assert args.config == "before.yaml"
    assert args.bankroll == 1234


def test_absent_global_options_are_simply_missing():
    """Options that were never given must not shadow the configuration file."""
    args = build_parser().parse_args(["paper"])

    assert not hasattr(args, "config")
    assert not hasattr(args, "mode")
    assert not hasattr(args, "bankroll")


@pytest.mark.parametrize(
    "argv",
    [
        ["doctor"],
        ["markets"],
        ["simulate"],
        ["backtest", "--db", "data/marketdata.sqlite"],
        ["paper"],
        ["live"],
    ],
)
def test_every_subcommand_accepts_the_global_options(argv):
    parser = build_parser()
    args = parser.parse_args([*argv, "--config", "x.yaml", "--bankroll", "10"])

    assert args.config == "x.yaml"
    assert args.bankroll == 10


# ---------------------------------------------------------------------------
# CLI: the "no tokens" error must name the configuration file it came from
# ---------------------------------------------------------------------------
def test_no_tokens_error_names_the_configuration_file(tmp_path):
    """The operator must be told *which* file was loaded.

    The repository template ships with an empty ``token_ids`` list, so the
    symptom looks like "a setting is missing" instead of "the wrong file was
    loaded" — the operator then edits the file they are not using.
    """
    cfg = tmp_path / "config.local.yaml"
    cfg.write_text("mode: paper\ntoken_ids: []\nmarket_ids: []\n", encoding="utf-8")
    settings = Settings.load(cfg)
    app = TradingApp(settings, client=FakeClient([]))

    with pytest.raises(PMBotError) as excinfo:
        app.run(duration_s=1)

    message = str(excinfo.value)
    assert "no tokens to trade" in message
    assert str(cfg) in message


def test_no_tokens_error_falls_back_to_a_generic_source(settings):
    """Settings built in memory have no file to point at."""
    settings.token_ids = []
    settings.market_ids = []
    app = TradingApp(settings, client=FakeClient([]))

    with pytest.raises(PMBotError) as excinfo:
        app.run(duration_s=1)

    message = str(excinfo.value)
    assert "no tokens to trade" in message
    assert "built in memory" in message


# ---------------------------------------------------------------------------
# R7: a market without an order book must abort the run, not idle forever
# ---------------------------------------------------------------------------
class _BooklessClient:
    """CLOB double whose batch request never returns a book."""

    def __init__(self, books_for: dict[str, object] | None = None):
        self.books_for = books_for or {}
        self.polls = 0
        self.tick_calls = 0

    def get_books(self, token_ids):
        self.polls += 1
        return {tid: self.books_for[tid] for tid in token_ids if tid in self.books_for}

    def get_tick_size(self, token_id):
        self.tick_calls += 1
        return Decimal("0.01")

    def get_market(self, condition_id):  # pragma: no cover - unused here
        raise NotImplementedError


def _capture(app_logger_name: str = "pmbot.app"):
    """Collect the log records of one logger (propagation may be disabled)."""
    import logging

    records: list[logging.LogRecord] = []

    class _Collector(logging.Handler):
        def emit(self, record):  # noqa: ANN001
            records.append(record)

    logger = logging.getLogger(app_logger_name)
    handler = _Collector()
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    return records, handler, logger, previous_level


def test_run_aborts_when_no_token_has_an_order_book(settings):
    """An ended market answers with an empty book list - that must be fatal.

    Before the fix the bot kept polling those token ids forever: the log
    stayed silent and the process looked frozen.
    """
    from pmbot.app import EMPTY_POLL_LIMIT

    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    settings.market_data.poll_interval_s = 0.0
    client = _BooklessClient()
    app = TradingApp(settings, client=client)

    with pytest.raises(PMBotError) as excinfo:
        app.run(duration_s=5, max_iterations=100)

    message = str(excinfo.value)
    assert "no order book" in message
    assert "refresh the token ids" in message
    # the run must stop after the limit, not spin through the whole budget
    assert client.polls == EMPTY_POLL_LIMIT


def test_empty_book_error_names_the_configuration_file(tmp_path):
    """The abort message must point at the file the operator has to edit."""
    cfg = tmp_path / "config.local.yaml"
    cfg.write_text(
        "mode: paper\ntoken_ids:\n  - \"1234567890\"\nmarket_ids: []\n", encoding="utf-8"
    )
    settings = Settings.load(cfg)
    settings.market_data.poll_interval_s = 0.0
    app = TradingApp(settings, client=_BooklessClient())

    with pytest.raises(PMBotError) as excinfo:
        app.run(duration_s=5, max_iterations=100)

    assert str(cfg) in str(excinfo.value)


def test_partial_missing_book_warns_once_per_token(settings, caplog):
    """One dead token must be reported, but not on every single poll."""
    settings.mode = "paper"
    settings.token_ids = ["TOK", "DEAD"]
    settings.market_data.poll_interval_s = 0.0
    client = _BooklessClient({"TOK": make_book("TOK")})
    app = TradingApp(settings, client=client)

    records, handler, logger, previous_level = _capture()
    try:
        # the wall-clock budget must not be the stop condition here: on a loaded
        # machine a single iteration can already overrun a tiny deadline and the
        # "the loop keeps going" assertion below would fail for no real reason.
        app.run(duration_s=30.0, max_iterations=10)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)

    warnings = [r for r in records if "no order book for token DEAD" in r.getMessage()]
    assert len(warnings) == 1
    # the token that still has a book keeps the loop alive
    assert client.polls >= 2


def test_run_does_not_abort_while_books_are_available(settings):
    """The abort must not fire while the market is alive."""
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    settings.market_data.poll_interval_s = 0.0
    app = TradingApp(settings, client=_BooklessClient({"TOK": make_book("TOK")}))

    status = app.run(duration_s=0.2, max_iterations=5)

    assert status.last_error == ""


# ---------------------------------------------------------------------------
# R8: the loop must say what it is doing
# ---------------------------------------------------------------------------
def test_heartbeat_is_logged_while_the_loop_runs(settings, monkeypatch):
    """A long paper session must not look like a frozen process."""
    import pmbot.app as app_module

    monkeypatch.setattr(app_module, "HEARTBEAT_INTERVAL_S", 0.0)
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    settings.market_data.poll_interval_s = 0.0
    app = TradingApp(settings, client=_BooklessClient({"TOK": make_book("TOK")}))

    records, handler, logger, previous_level = _capture()
    try:
        app.run(duration_s=0.2, max_iterations=5)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)

    heartbeats = [r for r in records if "heartbeat:" in r.getMessage()]
    assert heartbeats, "the loop did not report a heartbeat"
    message = heartbeats[0].getMessage()
    assert "iteration" in message
    assert "equity" in message


def test_heartbeat_is_throttled_by_the_interval(settings, monkeypatch):
    """The heartbeat must not flood the log on every iteration."""
    import pmbot.app as app_module

    monkeypatch.setattr(app_module, "HEARTBEAT_INTERVAL_S", 3600.0)
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    settings.market_data.poll_interval_s = 0.0
    app = TradingApp(settings, client=_BooklessClient({"TOK": make_book("TOK")}))

    records, handler, logger, previous_level = _capture()
    try:
        app.run(duration_s=0.2, max_iterations=10)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)

    heartbeats = [r for r in records if "heartbeat:" in r.getMessage()]
    assert len(heartbeats) <= 1


# ---------------------------------------------------------------------------
# R9: the helper that finds tokens with a live order book
# ---------------------------------------------------------------------------
def _load_find_live_tokens():
    import importlib.util
    import sys
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "scripts" / "find_live_tokens.py"
    spec = importlib.util.spec_from_file_location("find_live_tokens", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # the module has to be registered before it runs: dataclasses with
    # postponed annotations look their own module up in ``sys.modules``
    sys.modules["find_live_tokens"] = module
    spec.loader.exec_module(module)
    return module


def test_find_live_tokens_reads_the_gamma_payload():
    """Gamma returns the token ids as JSON strings, not as a ``tokens`` list."""
    from pmbot.models import Market

    module = _load_find_live_tokens()
    market = Market(
        market_id="m1",
        question="Will it rain?",
        raw={
            "clobTokenIds": '["111", "222"]',
            "outcomes": '["Yes", "No"]',
        },
    )

    pairs = module.extract_tokens(market)

    assert pairs == [("111", "Yes"), ("222", "No")]


def test_find_live_tokens_keeps_only_tradable_books():
    """A token without a book, or with a too-wide spread, is not tradable."""
    from pmbot.models import Market

    module = _load_find_live_tokens()
    market = Market(
        market_id="m1",
        question="Will it rain?",
        raw={"clobTokenIds": '["live", "dead", "wide"]', "outcomes": '["Yes", "No", "No"]'},
    )
    books = {
        "live": make_book("live", bid="0.49", ask="0.50", bid_size="500", ask_size="500"),
        "wide": make_book("wide", bid="0.10", ask="0.90", bid_size="500", ask_size="500"),
    }

    result = module.scan(markets=[market], books=books, max_spread=0.05, min_depth=50.0)

    assert [c.token_id for c in result.candidates] == ["live"]
    reasons = {r.token_id: r.reason for r in result.rejected}
    assert "dead" in reasons
    assert "spread" in reasons["wide"]


def test_find_live_tokens_renders_a_paste_ready_block():
    """The operator must be able to copy the result into the configuration."""
    from pmbot.models import Market

    module = _load_find_live_tokens()
    market = Market(
        market_id="m1",
        question="Will it rain?",
        raw={"clobTokenIds": '["1234567890"]', "outcomes": '["Yes"]'},
    )
    books = {"1234567890": make_book("1234567890", bid_size="500", ask_size="500")}
    result = module.scan(markets=[market], books=books, max_spread=0.05, min_depth=50.0)

    block = module.render_yaml(result.candidates)

    assert block.startswith("token_ids:")
    assert '"1234567890"' in block


# ---------------------------------------------------------------------------
# P1-P5: the root causes of the paper-trading losses
# ---------------------------------------------------------------------------
def _skewed_book(
    token_id: str = "TOK",
    *,
    bid: str = "0.49",
    ask: str = "0.51",
    bid_size: str = "100",
    ask_size: str = "500",
    levels: int = 5,
) -> OrderBook:
    """Book with a clearly deeper ask side (negative imbalance).

    In *reversion* mode (the default) that produces a BUY signal.
    """
    book = OrderBook(token_id=token_id)
    bid_price = Decimal(bid)
    ask_price = Decimal(ask)
    for _ in range(levels):
        book.bids.append(BookLevel(price=bid_price, size=Decimal(bid_size)))
        book.asks.append(BookLevel(price=ask_price, size=Decimal(ask_size)))
        bid_price -= Decimal("0.01")
        ask_price += Decimal("0.01")
    return book


def _context(book: OrderBook, portfolio: Portfolio | None = None, history=None) -> StrategyContext:
    return StrategyContext(
        book=book,
        portfolio=portfolio if portfolio is not None else Portfolio(cash=Decimal("1000")),
        history=list(history or []),
        now_ms=book.timestamp,
    )


# -- P1: the strategy must know what it already holds ------------------------
def test_p1_a_signal_in_the_direction_of_the_position_is_not_traded():
    """Before the fix the strategy opened a second position on the same signal."""
    strategy = OrderBookImbalanceStrategy()
    book = _skewed_book()  # reversion -> BUY
    portfolio = Portfolio(cash=Decimal("900"))
    position = portfolio.position("TOK")
    position.size = Decimal("100")
    position.avg_price = Decimal("0.50")

    signal = strategy.on_book(_context(book, portfolio))

    assert signal.action is Action.HOLD


def test_p1_an_opposing_signal_closes_the_position_instead_of_flipping_it():
    """Before the fix the opposite signal opened a second, opposite position."""
    strategy = OrderBookImbalanceStrategy()
    book = _skewed_book(bid_size="500", ask_size="100")  # reversion -> SELL
    portfolio = Portfolio(cash=Decimal("900"))
    position = portfolio.position("TOK")
    position.size = Decimal("100")
    position.avg_price = Decimal("0.50")

    signal = strategy.on_book(_context(book, portfolio))

    assert signal.action is Action.CLOSE
    assert "thesis invalidated" in signal.reason


def test_p1_an_open_position_is_taken_profit_after_enough_spreads():
    """A position that reverted far enough has to be closed with a profit."""
    strategy = OrderBookImbalanceStrategy(take_profit_spreads=3.0)
    book = make_book("TOK", bid="0.60", ask="0.62", bid_size="200", ask_size="200")
    portfolio = Portfolio(cash=Decimal("900"))
    position = portfolio.position("TOK")
    position.size = Decimal("100")
    position.avg_price = Decimal("0.50")

    signal = strategy.on_book(_context(book, portfolio))

    assert signal.action is Action.CLOSE
    assert "take profit" in signal.reason


def test_p1_an_entry_is_blocked_when_the_market_cannot_pay_the_spread():
    """A market that does not move loses the spread on every round trip."""
    strategy = OrderBookImbalanceStrategy(edge_multiple=1.0, edge_history=20)
    book = _skewed_book()
    flat = [make_book("TOK", bid="0.49", ask="0.51") for _ in range(20)]

    signal = strategy.on_book(_context(book, history=flat))

    assert signal.action is Action.HOLD
    assert "no edge" in signal.reason


def test_p1_an_entry_is_allowed_when_the_market_moves():
    """The edge gate must not turn the bot into one that never trades."""
    strategy = OrderBookImbalanceStrategy(edge_multiple=1.0, edge_history=20)
    book = _skewed_book()
    # The market moved over three spreads - far enough to reach the
    # take-profit target, so the entry is allowed.
    moving = [
        make_book(
            "TOK",
            bid=str(Decimal("0.30") + Decimal("0.01") * i),
            ask=str(Decimal("0.32") + Decimal("0.01") * i),
        )
        for i in range(20)
    ]

    signal = strategy.on_book(_context(book, history=moving))

    assert signal.action is Action.BUY


# -- P6: the market has to be able to reach the profit target ----------------
def test_p6_an_entry_is_blocked_when_the_profit_target_is_out_of_reach():
    """A market that moves one spread cannot reach a three-spread target.

    Such a position can only be closed by the stop, so every round trip
    loses money by construction - the bot must not take it.
    """
    strategy = OrderBookImbalanceStrategy(take_profit_spreads=3.0, edge_multiple=1.0, edge_history=20)
    book = _skewed_book()  # spread 0.02
    # The market moved two spreads - more than the spread it has to cross,
    # but less than the take-profit target.
    moving = [
        make_book(
            "TOK",
            bid=str(Decimal("0.45") + Decimal("0.002") * i),
            ask=str(Decimal("0.47") + Decimal("0.002") * i),
        )
        for i in range(20)
    ]

    signal = strategy.on_book(_context(book, history=moving))

    assert signal.action is Action.HOLD
    assert "no edge" in signal.reason
    assert "take-profit" in signal.reason


def test_p6_the_gate_is_never_weaker_than_the_profit_target():
    """A generous ``edge_multiple`` must not weaken the profit-target rule."""
    loose = OrderBookImbalanceStrategy(take_profit_spreads=3.0, edge_multiple=1.0, edge_history=20)
    strict = OrderBookImbalanceStrategy(take_profit_spreads=3.0, edge_multiple=5.0, edge_history=20)
    book = _skewed_book()
    moving = [
        make_book(
            "TOK",
            bid=str(Decimal("0.45") + Decimal("0.002") * i),
            ask=str(Decimal("0.47") + Decimal("0.002") * i),
        )
        for i in range(20)
    ]

    assert loose.on_book(_context(book, history=moving)).action is Action.HOLD
    # Five spreads are even further out of reach than three.
    assert strict.on_book(_context(book, history=moving)).action is Action.HOLD


# -- P7: a partially closed position is one trade ----------------------------
def test_p7_partial_exits_are_booked_as_one_round_trip():
    """Before the fix every closing fill was booked as its own trade."""
    tracker = _TradeTracker()
    tracker.on_fill("TOK", Side.BUY, 0.50, 500.0, 1)
    tracker.on_fill("TOK", Side.SELL, 0.49, 140.0, 2)
    tracker.on_fill("TOK", Side.SELL, 0.48, 360.0, 3)

    assert len(tracker.trades) == 1
    trade = tracker.trades[0]
    assert trade.side == "BUY"
    assert trade.entry_price == pytest.approx(0.50)
    assert trade.size == pytest.approx(500.0)
    # Volume weighted exit price of the two closing fills.
    assert trade.exit_price == pytest.approx((0.49 * 140.0 + 0.48 * 360.0) / 500.0)
    assert trade.pnl == pytest.approx(0.49 * 140.0 + 0.48 * 360.0 - 0.50 * 500.0)


# -- P2: the stop has to scale with the position it protects -----------------
def test_p2_the_stop_is_relative_to_the_entry_price():
    """Before the fix 2% of the equity never triggered on a small position."""
    manager = RiskManager(RiskConfig(), Portfolio(cash=Decimal("1000")))
    position = manager.portfolio.position("TOK")
    position.size = Decimal("500")
    position.avg_price = Decimal("0.50")
    position.last_mark = Decimal("0.50")

    # 2% against the entry price: the old rule needed 20 USD of loss, which
    # this position only reaches after an 8.6% move.
    signals = manager.stop_loss_signals({"TOK": Decimal("0.48")})

    assert len(signals) == 1
    assert signals[0].action is Action.CLOSE
    assert signals[0].strategy == "risk_stop"


def test_p2_a_small_relative_move_does_not_stop_a_large_position_out():
    """The old equity-based rule stopped large positions out far too early."""
    manager = RiskManager(RiskConfig(), Portfolio(cash=Decimal("0")))
    position = manager.portfolio.position("TOK")
    position.size = Decimal("2000")
    position.avg_price = Decimal("0.50")
    position.last_mark = Decimal("0.49")

    # 1% against the entry price - far below the 3% stop distance.
    assert manager.stop_loss_signals({"TOK": Decimal("0.49")}) == []


def test_p2_the_stop_distance_scales_with_the_entry_price():
    """A stop on a cheap token must not be a fraction of a cent."""
    manager = RiskManager(RiskConfig(), Portfolio(cash=Decimal("1000")))
    position = manager.portfolio.position("TOK")
    position.size = Decimal("1000")
    position.avg_price = Decimal("0.10")
    position.last_mark = Decimal("0.10")

    signals = manager.stop_loss_signals({"TOK": Decimal("0.09")})

    assert len(signals) == 1
    assert signals[0].metadata["stop_distance"] == pytest.approx(0.003, abs=1e-9)


def test_p2_a_short_is_stopped_when_the_price_rises():
    """The stop has to work in both directions."""
    manager = RiskManager(RiskConfig(), Portfolio(cash=Decimal("1000")))
    position = manager.portfolio.position("TOK")
    position.size = Decimal("-500")
    position.avg_price = Decimal("0.50")
    position.last_mark = Decimal("0.50")

    signals = manager.stop_loss_signals({"TOK": Decimal("0.52")})

    assert len(signals) == 1
    assert signals[0].action is Action.CLOSE


# -- P3: the order may not be bigger than the liquidity it can reach --------
def test_p3_a_buy_is_capped_by_the_depth_reachable_at_its_limit(settings):
    """Before the fix the size was taken from the top of the book."""
    broker = CaptureBroker()
    engine = build_engine(broker, settings)
    book = make_book("TOK", bid="0.49", ask="0.51", bid_size="100", ask_size="100")

    result = engine.execute(
        Signal(action=Action.BUY, token_id="TOK", price=Decimal("0.51")), book=book
    )

    assert result.ok
    # Only the touch level can fill a limit order at 0.51: 100 * 25%.
    assert broker.orders[-1].size == Decimal("25.00")


def test_p3_a_sell_is_capped_by_the_depth_reachable_at_its_limit(settings):
    broker = CaptureBroker()
    engine = build_engine(broker, settings)
    book = make_book("TOK", bid="0.49", ask="0.51", bid_size="100", ask_size="100")

    result = engine.execute(
        Signal(action=Action.SELL, token_id="TOK", price=Decimal("0.49")), book=book
    )

    assert result.ok
    assert broker.orders[-1].size == Decimal("25.00")


# -- P4: a rejection has to name the limit that actually bit -----------------
def test_p4_an_exhausted_position_limit_is_reported_as_such(settings):
    """Before the fix the operator saw "size 0.53 below 5.0"."""
    broker = CaptureBroker()
    engine = build_engine(broker, settings)
    position = engine.risk.portfolio.position("TOK")
    position.size = Decimal("648")
    position.avg_price = Decimal("0.50")
    position.last_mark = Decimal("0.50")
    book = make_book("TOK", bid="0.49", ask="0.51", bid_size="1000", ask_size="1000")

    result = engine.execute(
        Signal(action=Action.BUY, token_id="TOK", price=Decimal("0.51")), book=book
    )

    assert not result.ok
    assert result.rule == "insufficient_headroom"
    assert "headroom" in result.reason


def test_p4_a_thin_book_is_reported_as_such(settings):
    broker = CaptureBroker()
    engine = build_engine(broker, settings)
    book = make_book("TOK", bid="0.49", ask="0.51", bid_size="4", ask_size="4")

    result = engine.execute(
        Signal(action=Action.BUY, token_id="TOK", price=Decimal("0.51")), book=book
    )

    assert not result.ok
    assert result.rule == "insufficient_depth"


# -- P5: a position must always be closable ---------------------------------
def test_p5_a_close_above_the_max_order_size_is_still_allowed(settings):
    """Before the fix a position larger than max_order_size could not be closed."""
    broker = CaptureBroker()
    engine = build_engine(broker, settings)
    position = engine.risk.portfolio.position("TOK")
    position.size = Decimal("800")
    position.avg_price = Decimal("0.50")
    book = make_book("TOK", bid="0.49", ask="0.51", bid_size="5000", ask_size="5000")

    result = engine.execute(
        Signal(action=Action.CLOSE, token_id="TOK", price=Decimal("0.49")), book=book
    )

    assert result.ok
    assert broker.orders[-1].size == Decimal("800")


# ---------------------------------------------------------------------------
# F1-F5: the findings of the paper-session log review
#
# The CLOB stamps a book with the moment it last *changed*.  A book that is
# therefore old usually means "the market did not move" - it is not broken
# data.  The old code treated it as broken data, refused to trade on it and
# reported thousands of "stale_data" errors that buried the real problem.
# ---------------------------------------------------------------------------
class _RecordingStrategy(Strategy):
    """Strategy that only remembers which books it was asked about."""

    name = "recording"

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[OrderBook] = []

    def on_book(self, context: StrategyContext) -> Signal:
        self.seen.append(context.book)
        return Signal(action=Action.HOLD, token_id=context.book.token_id)


class _AlwaysBuyStrategy(Strategy):
    """Strategy that always buys at the touch - used to produce a fill."""

    name = "always_buy"

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[OrderBook] = []

    def on_book(self, context: StrategyContext) -> Signal:
        self.seen.append(context.book)
        return Signal(
            action=Action.BUY,
            token_id=context.book.token_id,
            price=context.book.best_ask,
            confidence=1.0,
        )


class _FailingClient:
    """CLOB double whose batch request fails a number of times."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.polls = 0

    def get_books(self, token_ids):
        self.polls += 1
        if self.polls <= self.failures:
            raise PMBotError("connection reset by peer")
        return {tid: make_book(tid) for tid in token_ids}

    def get_tick_size(self, token_id):
        return Decimal("0.01")

    def get_market(self, condition_id):  # pragma: no cover - unused here
        raise NotImplementedError


# -- F1: a quiet market is not a broken feed --------------------------------
def test_f1_a_quiet_market_does_not_block_trading(settings):
    """Before the fix a 60 s old book was refused as "stale data"."""
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    settings.market_data.record = False
    settings.market_data.max_staleness_s = 5.0
    settings.market_data.max_book_age_s = 3600.0

    old_ts = int(time.time() * 1000) - 60_000
    book = make_book("TOK", timestamp=old_ts)
    strategy = _RecordingStrategy()
    app = TradingApp(settings, strategy=strategy, client=FakeClient([book]))

    collector = app.setup_collector(["TOK"])
    collector.poll_once()
    app.step()

    # The strategy was asked about the book: a quiet market is tradable.
    assert [b.token_id for b in strategy.seen] == ["TOK"]
    assert app._quiet_book_count == 1
    assert app._quiet_polls == 1
    # ... and it is not reported as an error any more.
    assert "stale_data" not in app.monitor.counters


def test_f1_a_book_beyond_the_hard_limit_is_not_traded(settings):
    """A book that is hours old is broken, not quiet - it must not be traded."""
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    settings.market_data.record = False
    settings.market_data.max_staleness_s = 5.0
    settings.market_data.max_book_age_s = 3600.0

    old_ts = int(time.time() * 1000) - 7_200_000
    book = make_book("TOK", timestamp=old_ts)
    strategy = _RecordingStrategy()
    app = TradingApp(settings, strategy=strategy, client=FakeClient([book]))

    collector = app.setup_collector(["TOK"])
    collector.poll_once()
    app.step()

    assert strategy.seen == []
    assert app.monitor.counters["stale_book"] == 1


def test_f1_a_quiet_book_does_not_trigger_a_stop_loss(settings):
    """The age of a book may stop a stop-loss, but it must not trigger one."""
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    settings.market_data.record = False
    settings.market_data.max_staleness_s = 5.0

    old_ts = int(time.time() * 1000) - 60_000
    book = make_book("TOK", bid="0.39", ask="0.40", timestamp=old_ts)
    app = TradingApp(settings, strategy=_RecordingStrategy(), client=FakeClient([book]))

    position = app.portfolio.position("TOK")
    position.size = Decimal("500")
    position.avg_price = Decimal("0.55")

    collector = app.setup_collector(["TOK"])
    collector.poll_once()
    results = app.step()

    assert results == []


# -- F2: a broken feed is detected by consecutive failed polls ---------------
def test_f2_consecutive_poll_failures_stop_the_run(settings):
    """Before the fix a broken feed only produced an endless warning stream."""
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    settings.market_data.record = False
    settings.market_data.poll_interval_s = 0.0
    settings.market_data.max_poll_failures = 3

    client = _FailingClient(failures=99)
    app = TradingApp(settings, client=client)

    with pytest.raises(PMBotError) as excinfo:
        app.run(duration_s=5, max_iterations=50)

    message = str(excinfo.value)
    assert "feed failed" in message
    assert "3 consecutive polls" in message
    assert client.polls == 3
    assert app.monitor.counters["poll_failed"] == 3


def test_f2_a_single_failed_poll_does_not_stop_the_run(settings):
    """One hiccup must not kill the bot - the feed recovered."""
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    settings.market_data.record = False
    settings.market_data.poll_interval_s = 0.0
    settings.market_data.max_poll_failures = 5

    client = _FailingClient(failures=2)
    app = TradingApp(settings, client=client)

    status = app.run(duration_s=5, max_iterations=10)

    assert status.poll_failures == 2
    assert client.polls >= 3
    assert status.errors >= 2
    assert status.error_kinds.get("poll_failed") == 2


# -- F3: the heartbeat has to show what the loop is doing --------------------
def test_f3_the_heartbeat_reports_fresh_and_quiet_books(settings):
    """A run that idles must not look like a run that works."""
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    settings.market_data.record = False
    settings.market_data.max_staleness_s = 5.0

    book = make_book("TOK", timestamp=int(time.time() * 1000))
    app = TradingApp(settings, client=FakeClient([book]))
    collector = app.setup_collector(["TOK"])
    collector.poll_once()
    app.step()

    records, handler, logger, previous_level = _capture()
    try:
        app._log_heartbeat(1, 1, 1)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)

    beats = [r.getMessage() for r in records if "heartbeat" in r.getMessage()]
    assert beats
    assert "fresh 1" in beats[-1]
    assert "quiet 0" in beats[-1]
    assert "errors 0" in beats[-1]


# -- F4: errors have to be counted and reported with their duration ---------
def test_f4_the_status_counts_the_errors(settings):
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    settings.market_data.record = False
    app = TradingApp(settings, client=FakeClient([make_book("TOK")]))

    app.monitor.record_error("poll_failed", "boom")
    app.monitor.record_error("market_data", "boom")

    status = app.status()
    assert status.errors == 2
    assert status.error_kinds == {"poll_failed": 1, "market_data": 1}


def test_f4_the_alert_reports_the_total_count_and_the_duration():
    alerts = []
    monitor = ErrorMonitor(threshold=2, window_s=60, on_alert=alerts.append)
    monitor.record_error("poll_failed", "1")
    monitor.record_error("poll_failed", "2")

    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.context["total_errors"] == 2
    assert alert.context["kind"] == "poll_failed"
    assert alert.context["duration_s"] >= 0.0
    assert "2 'poll_failed' error(s) in total" in alert.message


def test_f4_a_persistent_failure_is_reported_again(caplog):
    """After the edge alert the failure must not go silent for thousands of errors."""
    import logging

    monitor = ErrorMonitor(threshold=2, window_s=60, report_every=5)
    with caplog.at_level(logging.WARNING, logger="monitoring"):
        for index in range(12):
            monitor.record_error("poll_failed", f"boom {index}")

    messages = [r.getMessage() for r in caplog.records]
    assert any("still failing" in message for message in messages)
    assert monitor.suppressed_alerts >= 10


# -- F5: the recorded fills must contain the paper trades --------------------
def test_f5_paper_fills_are_recorded(settings, tmp_path):
    """Before the fix ``record_fill`` had no call site: the table stayed empty."""
    settings.mode = "paper"
    settings.token_ids = ["TOK"]
    settings.market_data.record = True
    settings.market_data.db_path = str(tmp_path / "paper.sqlite")
    settings.market_data.max_staleness_s = 5.0

    book = make_book("TOK", bid="0.39", ask="0.40", bid_size="400", ask_size="400")
    app = TradingApp(settings, strategy=_AlwaysBuyStrategy(), client=FakeClient([book]))
    app.run(duration_s=1.0, max_iterations=1)

    recorder = MarketDataRecorder(str(tmp_path / "paper.sqlite"))
    try:
        fills = list(recorder.iter_fills())
        assert len(fills) >= 1
        assert fills[0].token_id == "TOK"
        assert fills[0].side is Side.BUY
        assert fills[0].venue == "paper"
        assert fills[0].size > 0
        assert recorder.count("snapshots") >= 1
    finally:
        recorder.close()
