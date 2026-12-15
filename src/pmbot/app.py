"""Application wiring.

:class:`TradingApp` assembles the full system - transport, market data,
strategy, risk, execution - and runs the trading loop.  The same class powers
paper trading (with live market data) and live trading; the only difference
is which broker is used.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable

from .clients.auth import Credentials, build_trading_client, check_credentials
from .clients.clob import PolymarketCLOBClient
from .clients.gamma import GammaClient
from .config import Settings
from .errors import PMBotError
from .execution.broker import Broker
from .execution.engine import ExecutionEngine
from .execution.live import LiveBroker
from .execution.paper import PaperBroker
from .http import ResilientSession
from .logging_setup import configure_logging, context_filter, get_logger
from .marketdata.collector import MarketDataCollector
from .marketdata.recorder import MarketDataRecorder
from .models import Fill, OrderBook, Portfolio
from .monitoring import ErrorMonitor
from .risk.guards import GuardConfig, GuardSet
from .risk.manager import RiskManager
from .strategy.base import Action, Strategy, StrategyContext
from .strategy.strategies import create_strategy

logger = get_logger("app")

#: How often (in seconds) the trading loop reports what it is doing.
HEARTBEAT_INTERVAL_S = 60.0

#: How many consecutive polls may return no order book at all before the run
#: is aborted.  A token whose market has ended answers with an empty book
#: list, and polling such a token forever hides the problem completely.
EMPTY_POLL_LIMIT = 5


@dataclass
class AppStatus:
    """Snapshot of the running system."""

    mode: str
    tokens: list[str]
    equity: float
    cash: float
    positions: int
    orders_submitted: int
    orders_blocked: int
    risk_blocks: int
    open_orders: int
    uptime_s: float
    last_error: str = ""
    #: Total number of errors recorded since the start of the run.
    errors: int = 0
    #: Errors per category (``poll_failed``, ``market_data``, ...).
    error_kinds: dict[str, int] = field(default_factory=dict)
    #: Number of failed market-data polls since the start of the run.
    poll_failures: int = 0
    #: Number of iterations in which at least one book was older than
    #: ``market_data.max_staleness_s`` (a quiet market, not a broken feed).
    quiet_polls: int = 0
    #: HTTP requests issued by the transport since the start of the run.
    http_requests: int = 0
    #: HTTP requests that failed (any reason: timeout, 4xx, 5xx, ...).
    http_failures: int = 0


class TradingApp:
    """The trading system."""

    def __init__(
        self,
        settings: Settings,
        *,
        strategy: Strategy | None = None,
        broker: Broker | None = None,
        client: PolymarketCLOBClient | None = None,
        recorder: MarketDataRecorder | None = None,
        monitor: ErrorMonitor | None = None,
    ) -> None:
        self.settings = settings
        self.monitor = monitor or ErrorMonitor(
            threshold=settings.monitoring.error_threshold,
            window_s=settings.monitoring.error_window_s,
            webhook=settings.monitoring.alert_webhook,
        )
        self.strategy = strategy or create_strategy(settings.strategy.name, settings.strategy.params)
        self.recorder = recorder
        if self.recorder is None and settings.market_data.record:
            self.recorder = self._build_recorder(settings.market_data.db_path)
        self.session = ResilientSession(
            timeout_s=settings.network.request_timeout_s,
            max_retries=settings.network.max_retries,
            backoff_base_s=settings.network.backoff_base_s,
            backoff_max_s=settings.network.backoff_max_s,
            rate_limit_per_s=settings.network.rate_limit_per_s,
            circuit_failure_threshold=settings.network.circuit_failure_threshold,
            circuit_reset_s=settings.network.circuit_reset_s,
            proxy=settings.network.proxy,
            user_agent=settings.network.user_agent,
        )
        self.client = client or PolymarketCLOBClient(settings.network.clob_host, self.session)
        self.gamma = GammaClient(settings.network.gamma_host, self.session)

        self.portfolio = Portfolio(cash=Decimal(str(settings.risk.bankroll)))
        self.risk = RiskManager(settings.risk, self.portfolio)
        self.guards = GuardSet(
            GuardConfig(
                tick_size=Decimal(str(settings.execution.price_tick)),
                min_size=Decimal(str(settings.risk.min_order_size)),
                max_size=Decimal(str(settings.risk.max_order_size)),
                max_price_deviation=Decimal(str(settings.risk.max_price_deviation)),
                duplicate_window_s=settings.execution.duplicate_window_s,
                max_open_orders=settings.risk.max_open_orders,
            )
        )
        self.broker = broker or self._build_broker()
        self.engine = ExecutionEngine(
            self.broker,
            self.risk,
            self.guards,
            self.monitor,
            settings,
            # The paper venue fills synchronously at submit time - there is no
            # queue to wait for, so a resting remainder is pulled right away
            # instead of blocking the trading loop.  The live venue fills in
            # the background, so the engine waits for the fills.
            wait_for_fills=self.settings.is_live,
            on_fill=self._record_fill,
        )
        self.collector: MarketDataCollector | None = None
        self._started_at = time.time()
        self._stop = threading.Event()
        self._last_error = ""
        self._last_heartbeat = 0.0
        # The tokens the bot actually trades (resolved from token_ids or
        # market_ids) - ``settings.token_ids`` is empty when the operator
        # configured markets instead.
        self._token_ids: list[str] = []
        # How often the loop reports what it is doing.  Configurable, because
        # a quiet market needs a different rhythm than a busy one.
        self._heartbeat_interval_s = float(settings.monitoring.heartbeat_interval_s) or HEARTBEAT_INTERVAL_S
        self._warned_missing_books: set[str] = set()
        # Tokens whose residual is too small to be closed at the venue.  The
        # note is written once per token, not once per poll.
        self._warned_uncloseable: set[str] = set()
        # Feed health: a failing *poll* is a broken feed, an old book is a
        # quiet market.  The two are counted separately.
        self._poll_failures = 0
        self._poll_failure_streak = 0
        self._quiet_polls = 0
        self._quiet_book_count = 0
        self._fresh_book_count = 0
        self._last_quiet_log = 0.0
        self._reported_stale_books: set[str] = set()
        # Books of the last successful poll - the feed answered, so they may
        # be traded on even when their timestamps are old (quiet market).
        self._last_received: dict[str, OrderBook] | None = None

    # -- construction -------------------------------------------------------
    @staticmethod
    def _build_recorder(db_path: str) -> MarketDataRecorder | None:
        """Open the market-data recorder (best effort - recording is not critical)."""
        try:
            return MarketDataRecorder(db_path)
        except Exception as exc:  # noqa: BLE001 - never prevent trading
            logger.error("could not open the market-data recorder at %s: %s", db_path, exc)
            return None

    def _build_broker(self) -> Broker:
        if self.settings.is_live:
            credentials = Credentials.from_env()
            problems = check_credentials(credentials)
            if problems:
                raise PMBotError("missing credentials: " + "; ".join(problems))
            trading_client = build_trading_client(self.settings.network.clob_host, credentials)
            self.client._trading = trading_client  # noqa: SLF001 - intentional wiring
            return LiveBroker(self.client)
        return PaperBroker(
            book_provider=lambda token_id: self.collector.latest(token_id) if self.collector else None,
            fill_ratio=self.settings.execution.paper_fill_ratio,
            latency_ms_mean=self.settings.execution.latency_ms_mean,
            latency_ms_std=self.settings.execution.latency_ms_std,
            partial_fill_ratio=self.settings.execution.partial_fill_ratio,
        )

    # -- market resolution --------------------------------------------------
    def resolve_tokens(self) -> list[str]:
        """Resolve the tokens to trade from the configuration."""
        if self.settings.token_ids:
            return list(self.settings.token_ids)
        tokens: list[str] = []
        for market_id in self.settings.market_ids:
            market = self.client.get_market(market_id)
            for token in market.tokens:
                tokens.append(token.token_id)
        return tokens

    def setup_collector(self, token_ids: list[str]) -> MarketDataCollector:
        self._load_tick_sizes(token_ids)
        self.collector = MarketDataCollector(
            fetch_books=self.client.get_books,
            token_ids=token_ids,
            settings=self.settings,
            recorder=self.recorder if self.settings.market_data.record else None,
        )
        return self.collector

    def _load_tick_sizes(self, token_ids: list[str]) -> None:
        """Remember the exchange tick size per token (best effort)."""
        for token_id in token_ids:
            try:
                tick = self.client.get_tick_size(token_id)
            except Exception as exc:  # noqa: BLE001 - keep the configured default
                logger.warning("could not fetch tick size for %s: %s", token_id[:12], exc)
                continue
            self.guards.set_tick_size(token_id, tick)

    # -- trading loop -------------------------------------------------------
    def _record_fill(self, fill: Fill) -> None:
        """Persist a fill so the recorded data can be replayed later.

        Without this the ``fills`` table of the recorder stayed empty and no
        paper trade could be reconstructed from the database.
        """
        if self.recorder is None:
            return
        try:
            self.recorder.record_fill(fill)
        except Exception:  # noqa: BLE001 - recording must not break trading
            logger.exception("could not record fill %s", fill.order_client_id)

    def _classify_books(
        self, books: dict[str, OrderBook]
    ) -> tuple[dict[str, OrderBook], dict[str, OrderBook]]:
        """Split the books into *fresh* and *tradable* ones.

        A book that does not change for a long time is a *quiet market*, not
        a broken feed - the two are handled differently:

        *fresh*
            the book changed within ``market_data.max_staleness_s``.  Only
            these are used to mark positions and to trigger stop-losses: a
            stop must never be triggered by a price the market has not
            confirmed for a long time.
        *tradable*
            fresh books plus *quiet* ones.  A quiet book is still the
            exchange's answer to a successful poll, so it may be traded on -
            only a failing poll means the feed is broken.

        The age is measured with the **local** clock (the collector tracks
        when the content of a book last changed), so a drifting exchange
        clock cannot turn a healthy feed into a broken one.

        A book that has not changed for ``market_data.max_book_age_s`` is
        treated as broken (the market probably ended) and is not used at all.
        """
        settings = self.settings.market_data
        fresh: dict[str, OrderBook] = {}
        quiet: dict[str, OrderBook] = {}
        for token_id, book in books.items():
            age = self.collector.change_age_seconds(token_id) if self.collector else None
            if age is None:
                age = 0.0
            if age > settings.max_book_age_s:
                if token_id not in self._reported_stale_books:
                    self._reported_stale_books.add(token_id)
                    logger.warning(
                        "book for token %s... is %.0fs old (hard limit %.0fs) - treating it "
                        "as broken and not trading it",
                        token_id[:12],
                        age,
                        settings.max_book_age_s,
                    )
                    self.monitor.record_error(
                        "stale_book",
                        f"book for token {token_id[:12]} is {age:.0f}s old "
                        f"(hard limit {settings.max_book_age_s:.0f}s)",
                        token_id=token_id,
                    )
                continue
            if age > settings.max_staleness_s:
                quiet[token_id] = book
            else:
                fresh[token_id] = book
        self._fresh_book_count = len(fresh)
        self._quiet_book_count = len(quiet)
        if quiet:
            self._quiet_polls += 1
            self._log_quiet_market(quiet)
        return fresh, {**fresh, **quiet}

    def _log_quiet_market(self, quiet: dict[str, OrderBook]) -> None:
        """Report that the market is quiet - information, not a failure."""
        now = time.time()
        if now - self._last_quiet_log < self._heartbeat_interval_s:
            return
        self._last_quiet_log = now
        ages = []
        for token_id in quiet:
            age = self.collector.change_age_seconds(token_id) if self.collector else None
            if age is not None:
                ages.append(age)
        oldest = max(ages) if ages else 0.0
        logger.info(
            "market quiet: %d of %d book(s) unchanged for more than %.0fs (oldest %.0fs) - "
            "the feed is alive, the market simply did not move",
            len(quiet),
            self._fresh_book_count + len(quiet),
            self.settings.market_data.max_staleness_s,
            oldest,
        )

    def step(self) -> list[Any]:
        """Run one trading iteration over the books of the last successful poll.

        The books come from the last poll that the exchange answered, so the
        feed is alive; the age of their timestamps only says how long the
        market has been quiet.
        """
        results = []
        # Pull the orders that are still resting.  A partially filled order
        # stays open at the venue; without this sweep it would keep its guard
        # slot forever and block the stop-loss order.
        self.engine.sweep_resting_orders()
        if self.collector is None:
            return results
        if self._last_received is not None:
            books = dict(self._last_received)
        else:
            books = self.collector.latest_all()
        fresh, tradable = self._classify_books(books)

        traded: set[str] = set()
        for token_id, book in tradable.items():
            context = StrategyContext(
                book=book,
                portfolio=self.portfolio,
                history=self.collector.history(token_id),
                now_ms=book.timestamp,
            )
            signal = self.strategy.on_book(context)
            if signal is None or not signal.is_actionable:
                continue
            if signal.action is Action.CLOSE and not self._is_closeable(signal.token_id):
                self._note_uncloseable(signal.token_id)
                continue
            result = self.engine.execute(signal, book=book)
            results.append(result)
            traded.add(signal.token_id)
            if result.ok:
                logger.info("executed: %s", result.order.side.value if result.order else "?")
            elif result.rule:
                logger.info("not executed (%s): %s", result.rule, result.reason)

        # Defensive stops: flatten positions whose loss exceeds the limit.
        # Only a *fresh* book may trigger a stop - an unchanged book is not a
        # reason to close a position.
        marks = {
            token_id: book.mid
            for token_id, book in fresh.items()
            if book.mid is not None
        }
        for stop_signal in self.risk.stop_loss_signals(marks):
            if stop_signal.token_id in traded:
                continue
            if not self._is_closeable(stop_signal.token_id):
                self._note_uncloseable(stop_signal.token_id)
                continue
            book = fresh.get(stop_signal.token_id)
            if book is None:
                continue
            result = self.engine.execute(stop_signal, book=book)
            results.append(result)
            if result.ok:
                logger.warning("stop-loss executed for %s", stop_signal.token_id[:12])
            else:
                logger.warning("stop-loss not executed (%s): %s", result.rule, result.reason)

        self._mark_positions(fresh)
        return results

    def _mark_positions(self, books: dict[str, OrderBook] | None = None) -> None:
        """Mark open positions with the latest known mid price."""
        if self.collector is None:
            return
        if books is None:
            books = self.collector.latest_all()
        for token_id, position in self.portfolio.positions.items():
            book = books.get(token_id)
            if book is not None and book.mid is not None:
                position.last_mark = book.mid

    def _config_source(self) -> str:
        """Describe where the settings came from, for error messages.

        The operator has to know *which* configuration file was loaded: the
        repository template ships with an empty ``token_ids`` list, so the
        symptom reads as "a setting is missing" instead of "the wrong file
        was loaded".
        """
        path = (self.settings.config_path or "").strip()
        return f"loaded from {path}" if path else "settings were built in memory"

    def run(self, duration_s: float | None = None, max_iterations: int | None = None) -> AppStatus:
        """Run the trading loop until the duration/iteration budget is used up."""
        token_ids = self.resolve_tokens()
        if not token_ids:
            raise PMBotError(
                "no tokens to trade: set token_ids or market_ids in the configuration"
                f" ({self._config_source()})"
            )
        self._token_ids = list(token_ids)
        collector = self.setup_collector(token_ids)
        context_filter.set_context(mode=self.settings.mode, tokens=len(token_ids))
        logger.info(
            "starting %s trading: %d token(s), strategy=%s, bankroll=%.2f",
            self.settings.mode, len(token_ids), self.strategy.describe(), self.settings.risk.bankroll,
        )
        deadline = time.time() + duration_s if duration_s else None
        iterations = 0
        empty_polls = 0
        try:
            while not self._stop.is_set():
                if deadline is not None and time.time() >= deadline:
                    break
                if max_iterations is not None and iterations >= max_iterations:
                    break
                try:
                    received = collector.poll_once()
                except PMBotError as exc:
                    self._poll_failures += 1
                    self._poll_failure_streak += 1
                    self._last_error = str(exc)
                    self._last_received = {}
                    self.monitor.record_error("poll_failed", str(exc))
                    logger.warning(
                        "market data poll failed (%d in a row): %s", self._poll_failure_streak, exc
                    )
                    self._check_feed(streak=self._poll_failure_streak, error=exc)
                    self._stop.wait(self.settings.market_data.poll_interval_s)
                    iterations += 1
                    continue
                except Exception as exc:  # noqa: BLE001 - a hiccup must not kill the bot
                    self._poll_failures += 1
                    self._poll_failure_streak += 1
                    self._last_error = str(exc)
                    self._last_received = {}
                    self.monitor.record_error("poll_failed", str(exc))
                    logger.exception("market data poll failed")
                    self._check_feed(streak=self._poll_failure_streak, error=exc)
                    self._stop.wait(self.settings.market_data.poll_interval_s)
                    iterations += 1
                    continue
                # The feed answered - it is alive again.
                self._poll_failure_streak = 0
                self._last_received = received
                empty_polls = self._check_market_data(received, token_ids, empty_polls)
                if empty_polls >= EMPTY_POLL_LIMIT:
                    raise PMBotError(
                        "no order book for any of the configured token(s) after "
                        f"{empty_polls} consecutive polls - the market has probably ended; "
                        "refresh the token ids in the configuration "
                        f"({self._config_source()})"
                    )
                try:
                    self.step()
                except Exception as exc:  # noqa: BLE001 - keep trading after a failure
                    self._last_error = str(exc)
                    self.monitor.record_error("trading_loop", str(exc))
                    logger.exception("trading iteration failed")
                    self._stop.wait(self.settings.market_data.poll_interval_s)
                    iterations += 1
                    continue
                iterations += 1
                self._log_heartbeat(iterations, len(received), len(token_ids))
                self._stop.wait(self.settings.market_data.poll_interval_s)
        except KeyboardInterrupt:
            logger.warning("interrupted - shutting down")
        finally:
            self.shutdown()
        return self.status()

    # -- loop diagnostics ---------------------------------------------------
    def _is_closeable(self, token_id: str) -> bool:
        """Can the position on this token be closed at the venue?

        A residual below the venue's minimum order size can never be traded
        away.  Without this check the bot would retry the close every poll
        and fill the log with ``nothing_to_close`` for a position worth a
        fraction of a cent - a partial fill can leave such a dust position
        behind.
        """
        position = self.risk.portfolio.positions.get(token_id)
        if position is None:
            return False
        minimum = Decimal(str(self.settings.risk.min_order_size))
        return abs(position.size) >= minimum

    def _note_uncloseable(self, token_id: str) -> None:
        """Report an uncloseable position once, not once per poll."""
        if token_id in self._warned_uncloseable:
            return
        self._warned_uncloseable.add(token_id)
        position = self.risk.portfolio.positions.get(token_id)
        size = abs(position.size) if position is not None else Decimal(0)
        logger.warning(
            "position on token %s... is too small to close (%.4f shares, the venue "
            "needs %s) - it is left alone instead of retrying an order that would "
            "be rejected",
            token_id[:16],
            size,
            self.settings.risk.min_order_size,
        )

    def _check_feed(self, *, streak: int, error: Exception) -> None:
        """Abort the run when the market-data feed keeps failing.

        A broken feed is the one market-data failure that must stop the bot:
        without fresh books every decision would be taken on a frozen
        picture.  An *old* book is a quiet market and does not stop anything.
        """
        limit = self.settings.market_data.max_poll_failures
        if streak < limit:
            return
        raise PMBotError(
            f"the market-data feed failed {streak} consecutive polls (limit {limit}) - "
            f"stopping instead of trading on a frozen picture; last error: {error}"
        )

    def _check_market_data(
        self,
        received: dict[str, OrderBook],
        token_ids: list[str],
        empty_polls: int,
    ) -> int:
        """Report missing order books instead of idling silently.

        The CLOB answers a batch request with an empty list when the tokens
        belong to markets that are over.  That is not an error, so nothing used
        to be logged and the bot happily polled empty books for hours.
        """
        missing = [tid for tid in token_ids if tid not in received]
        if not received:
            empty_polls += 1
            if empty_polls == 1:
                logger.warning(
                    "no order book for any of the %d configured token(s) - the exchange "
                    "returned an empty book list; the market may have ended",
                    len(token_ids),
                )
            self.monitor.record_error("market_data", "no order book for any configured token")
            return empty_polls

        for token_id in missing:
            if token_id not in self._warned_missing_books:
                self._warned_missing_books.add(token_id)
                logger.warning(
                    "no order book for token %s... - the market may have ended",
                    token_id[:16],
                )
                self.monitor.record_error("market_data", f"no order book for token {token_id[:16]}")
        return 0

    def _log_heartbeat(self, iterations: int, books: int, tokens: int) -> None:
        """Print what the loop is doing at least every :data:`HEARTBEAT_INTERVAL_S`.

        Without it a long paper session looks exactly like a frozen process.
        The heartbeat also carries the fresh/quiet split of the books and the
        error counters, so a run that does nothing but idle is visible.
        """
        now = time.time()
        if now - self._last_heartbeat < self._heartbeat_interval_s:
            return
        self._last_heartbeat = now
        status = self.status()
        logger.info(
            "heartbeat: %d iteration(s), books %d/%d (fresh %d, quiet %d, quiet polls %d), "
            "poll failures %d, errors %d, orders submitted %d, blocked %d, "
            "open orders %d, positions %d, equity %.2f, uptime %.0fs",
            iterations,
            books,
            tokens,
            self._fresh_book_count,
            self._quiet_book_count,
            status.quiet_polls,
            status.poll_failures,
            status.errors,
            status.orders_submitted,
            status.orders_blocked,
            status.open_orders,
            status.positions,
            status.equity,
            status.uptime_s,
        )

    def shutdown(self) -> None:
        """Cancel open orders and release resources."""
        try:
            cancelled = self.engine.cancel_all_open()
            if cancelled:
                logger.info("cancelled %d open order(s) on shutdown", cancelled)
        except Exception:  # noqa: BLE001 - shutdown must not raise
            logger.exception("error while cancelling open orders")
        if self.recorder is not None:
            self.recorder.close()
        self.session.close()

    def stop(self) -> None:
        self._stop.set()

    # -- status -------------------------------------------------------------
    def status(self) -> AppStatus:
        kinds = self.monitor.kind_stats()
        # Only tokens that are actually traded - the configuration may name
        # markets instead of tokens, in which case the tokens are resolved at
        # runtime and ``settings.token_ids`` is empty.
        tokens = list(self._token_ids) or list(self.settings.token_ids)
        # ``Portfolio.position()`` inserts a zero-sized placeholder for every
        # token that was ever touched, so only real positions are counted.
        positions = sum(1 for p in self.portfolio.positions.values() if p.size != 0)
        return AppStatus(
            mode=self.settings.mode,
            tokens=tokens,
            equity=float(self.portfolio.equity),
            cash=float(self.portfolio.cash),
            positions=positions,
            orders_submitted=self.engine.stats["submitted"],
            orders_blocked=self.engine.stats["blocked"],
            risk_blocks=len(self.risk.blocks),
            open_orders=len(self.guards.open_orders),
            uptime_s=time.time() - self._started_at,
            last_error=self._last_error,
            errors=sum(int(v["total"]) for v in kinds.values()),
            error_kinds={kind: int(v["total"]) for kind, v in kinds.items()},
            poll_failures=self._poll_failures,
            quiet_polls=self._quiet_polls,
            http_requests=int(self.session.stats.get("requests", 0)),
            http_failures=int(self.session.stats.get("failures", 0)),
        )


def build_app(settings: Settings, **kwargs: Any) -> TradingApp:
    """Create and configure a :class:`TradingApp`."""
    configure_logging(
        level=settings.monitoring.log_level,
        log_file=settings.monitoring.log_file,
        json_logs=settings.monitoring.json_logs,
    )
    return TradingApp(settings, **kwargs)


def doctor(settings: Settings, *, check_network: bool = True) -> dict[str, Any]:
    """Check the environment and report problems (used by ``pmbot doctor``)."""
    from .clients.auth import Credentials

    report: dict[str, Any] = {"checks": [], "ok": True}

    def add(name: str, ok: bool, detail: str, *, skipped: bool = False) -> None:
        entry: dict[str, Any] = {"name": name, "ok": ok, "detail": detail}
        if skipped:
            entry["skipped"] = True
        report["checks"].append(entry)
        if not ok:
            report["ok"] = False

    source = settings.config_path or "built-in defaults"
    add("config", True, f"mode={settings.mode}, bankroll={settings.risk.bankroll}, source={source}")
    add(
        "risk-limits",
        settings.risk.validate() is None,
        f"max_exposure={settings.risk.max_total_exposure}, max_daily_loss={settings.risk.max_daily_loss}",
    )

    credentials = Credentials.from_env()
    problems = check_credentials(credentials)
    add("credentials", not problems, "; ".join(problems) if problems else credentials.masked())

    try:
        import py_clob_client  # noqa: F401
    except ModuleNotFoundError as exc:
        if (exc.name or "").split(".")[0] == "py_clob_client":
            add("py-clob-client", False, "not installed - live order placement is unavailable")
        else:
            # The package is installed but one of its dependencies is not:
            # telling the operator to "install py-clob-client" would send them
            # down the wrong path.
            add(
                "py-clob-client",
                False,
                f"installed but dependency {exc.name!r} is missing - live order placement is unavailable",
            )
    except ImportError as exc:
        # Installed but not importable (compiled extensions built for another
        # Python version, ABI mismatch, half-removed package).  This is not the
        # same as "not installed", and the fix is different.
        add(
            "py-clob-client",
            False,
            f"installed but not importable ({exc}) - live order placement is unavailable",
        )
    else:
        add("py-clob-client", True, "installed")

    if check_network:
        try:
            client = PolymarketCLOBClient(settings.network.clob_host, ResilientSession(
                timeout_s=settings.network.request_timeout_s,
                max_retries=1,
                backoff_base_s=settings.network.backoff_base_s,
                backoff_max_s=settings.network.backoff_max_s,
                rate_limit_per_s=settings.network.rate_limit_per_s,
                circuit_failure_threshold=settings.network.circuit_failure_threshold,
                circuit_reset_s=settings.network.circuit_reset_s,
                proxy=settings.network.proxy,
            ))
            found, _cursor = client.list_markets(limit=1)
            add("clob-api", True, f"reachable, {len(found)} market(s) returned")
        except Exception as exc:  # noqa: BLE001 - doctor reports, never raises
            add("clob-api", False, f"unreachable: {exc}")
    else:
        # --offline only skips this one check; it does not change the exit
        # semantics of the remaining checks.
        add("clob-api", True, "skipped (--offline)", skipped=True)
    return report


__all__ = ["TradingApp", "AppStatus", "build_app", "doctor"]
