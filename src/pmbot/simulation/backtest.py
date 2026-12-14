"""Backtest / simulation engine.

Runs a strategy over a stream of order books (synthetic or recorded) with the
*same* strategy -> risk -> execution chain that live trading uses, but
against the paper broker instead of the exchange.  Because the whole chain is
shared, a backtest exercises the risk controls and the execution logic, not
just the signal generation.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Iterable, Sequence

from ..config import Settings
from ..execution.broker import OrderState
from ..execution.engine import ExecutionEngine, ExecutionResult
from ..execution.paper import PaperBroker
from ..logging_setup import get_logger
from ..models import OrderBook, Portfolio, Side
from ..monitoring import ErrorMonitor
from ..risk.guards import GuardConfig, GuardSet
from ..risk.manager import RiskManager
from ..strategy.base import Action, Signal, Strategy, StrategyContext
from .metrics import Metrics, Trade, compute_metrics

logger = get_logger("backtest")

EPOCH_START = 1_700_000_000


@dataclass
class BacktestResult:
    """Everything a simulation run produced."""

    metrics: Metrics
    equity_curve: list[float] = field(default_factory=list)
    trades: list[Trade] = field(default_factory=list)
    orders: list[ExecutionResult] = field(default_factory=list)
    risk_blocks: list[dict[str, Any]] = field(default_factory=list)
    books_processed: int = 0
    signals_generated: int = 0
    signals_actionable: int = 0
    orders_executed: int = 0
    config: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        return {
            "metrics": self.metrics.as_dict(),
            "books_processed": self.books_processed,
            "signals_generated": self.signals_generated,
            "signals_actionable": self.signals_actionable,
            "orders": len(self.orders),
            "orders_executed": self.orders_executed,
            "risk_blocks": len(self.risk_blocks),
            "config": self.config,
        }


class _TradeTracker:
    """Turns fills into round-trip trades for reporting.

    A position is usually closed in *several* pieces: the limit order only
    reaches the liquidity that is resting at the touch price, the remainder
    is closed by the next order, and so on.  Every one of those fills used to
    be booked as a separate trade, which inflated the trade count and split
    one round trip into four "losing trades" - a report that no longer
    described what actually happened.

    The tracker therefore keeps the entry open until it is fully closed and
    only then books *one* trade, with the volume-weighted exit price and the
    summed P&L of all the closing fills.
    """

    def __init__(self) -> None:
        self.trades: list[Trade] = []
        # token -> (side, entry price, open size)
        self._entry: dict[str, tuple[str, float, float]] = {}
        # token -> (closed size, exit notional, realised pnl)
        self._exit: dict[str, tuple[float, float, float]] = {}

    def on_fill(self, token_id: str, side: Side, price: float, size: float, ts: int) -> None:
        entry = self._entry.get(token_id)
        if entry is None:
            self._entry[token_id] = (side.value, price, size)
            return
        entry_side, entry_price, entry_size = entry
        if side.value == entry_side:
            # Same direction: average the entry.
            total = entry_price * entry_size + price * size
            self._entry[token_id] = (entry_side, total / (entry_size + size), entry_size + size)
            return
        closed = min(entry_size, size)
        pnl = (price - entry_price) * closed if entry_side == "BUY" else (entry_price - price) * closed
        exit_size, exit_notional, exit_pnl = self._exit.get(token_id, (0.0, 0.0, 0.0))
        self._exit[token_id] = (exit_size + closed, exit_notional + price * closed, exit_pnl + pnl)

        remaining_entry = entry_size - closed
        if remaining_entry > 1e-9:
            # The position is only partially closed - keep it open and wait
            # for the rest of the exit.
            self._entry[token_id] = (entry_side, entry_price, remaining_entry)
            return

        self._entry.pop(token_id, None)
        exit_size, exit_notional, exit_pnl = self._exit.pop(token_id, (0.0, 0.0, 0.0))
        self.trades.append(
            Trade(
                token_id=token_id,
                side=entry_side,
                entry_price=entry_price,
                exit_price=(exit_notional / exit_size) if exit_size else price,
                size=exit_size,
                pnl=exit_pnl,
                ts=ts,
            )
        )

        excess = size - closed
        if excess > 1e-9:
            # The fill was larger than the open position: it closed the
            # position *and* opened a new one in the opposite direction.
            # That new position has to be tracked as its own entry, otherwise
            # the remainder of the fill is lost and the following exit is
            # booked against the wrong entry price.
            self._entry[token_id] = (side.value, price, excess)


class BacktestEngine:
    """Replays a book stream through the full trading chain."""

    def __init__(
        self,
        settings: Settings,
        strategy: Strategy,
        *,
        seed: int = 7,
        rejection_rate: float = 0.0,
        fill_ratio: float = 1.0,
        start_equity: float | None = None,
        periods_per_year: float = 252.0,
    ) -> None:
        self.settings = settings
        self.strategy = strategy
        self.seed = seed
        self.rejection_rate = rejection_rate
        self.fill_ratio = fill_ratio
        self.start_equity = float(start_equity if start_equity is not None else settings.risk.bankroll)
        self.periods_per_year = periods_per_year

    def run(self, books: Iterable[OrderBook]) -> BacktestResult:
        """Run the simulation and return the result."""
        portfolio = Portfolio(cash=Decimal(str(self.start_equity)))
        clock_state = {"t": float(EPOCH_START)}

        def clock() -> float:
            return clock_state["t"]

        risk = RiskManager(self.settings.risk, portfolio, clock=clock)
        guards = GuardSet(
            GuardConfig(
                tick_size=Decimal(str(self.settings.execution.price_tick)),
                min_size=Decimal(str(self.settings.risk.min_order_size)),
                max_size=Decimal(str(self.settings.risk.max_order_size)),
                max_price_deviation=Decimal(str(self.settings.risk.max_price_deviation)),
                duplicate_window_s=self.settings.execution.duplicate_window_s,
                max_open_orders=self.settings.risk.max_open_orders,
            ),
            clock=clock,
        )
        monitor = ErrorMonitor()
        last_book: dict[str, OrderBook] = {}

        broker = PaperBroker(
            book_provider=lambda token_id: last_book.get(token_id),
            fill_ratio=self.fill_ratio,
            rejection_rate=self.rejection_rate,
            latency_ms_mean=self.settings.execution.latency_ms_mean,
            latency_ms_std=self.settings.execution.latency_ms_std,
            partial_fill_ratio=self.settings.execution.partial_fill_ratio,
            seed=self.seed,
            rng=random.Random(self.seed),
        )
        engine = ExecutionEngine(
            broker, risk, guards, monitor, self.settings, sleep=lambda _s: None, wait_for_fills=False
        )

        equity_curve: list[float] = [self.start_equity]
        orders: list[ExecutionResult] = []
        tracker = _TradeTracker()
        history: dict[str, list[OrderBook]] = {}
        exposure_steps = 0
        gross_exposure_sum = 0.0
        steps = 0
        actionable = 0

        for book in books:
            steps += 1
            clock_state["t"] = EPOCH_START + steps
            last_book[book.token_id] = book
            history.setdefault(book.token_id, []).append(book)
            if len(history[book.token_id]) > self.settings.market_data.history_window:
                history[book.token_id] = history[book.token_id][-self.settings.market_data.history_window:]

            context = StrategyContext(
                book=book,
                portfolio=portfolio,
                history=list(history[book.token_id]),
                now_ms=book.timestamp,
            )
            signal: Signal = self.strategy.on_book(context)
            traded_tokens: set[str] = set()
            if signal is not None and signal.is_actionable:
                actionable += 1
                result = engine.execute(signal, book=book)
                orders.append(result)
                traded_tokens.add(signal.token_id)
                for fill in result.fills:
                    tracker.on_fill(
                        fill.token_id, fill.side, float(fill.price), float(fill.size), fill.timestamp
                    )

            # Defensive stops: flatten positions whose loss exceeds the limit.
            marks = {
                token_id: b.mid for token_id, b in last_book.items() if b.mid is not None
            }
            for stop_signal in risk.stop_loss_signals(marks):
                if stop_signal.token_id in traded_tokens:
                    continue
                result = engine.execute(stop_signal, book=last_book.get(stop_signal.token_id))
                orders.append(result)
                traded_tokens.add(stop_signal.token_id)
                for fill in result.fills:
                    tracker.on_fill(
                        fill.token_id, fill.side, float(fill.price), float(fill.size), fill.timestamp
                    )

            # Mark positions to the mid price.
            for token_id, position in portfolio.positions.items():
                mark = last_book.get(token_id)
                if mark is not None and mark.mid is not None:
                    position.last_mark = mark.mid

            equity = float(portfolio.equity)
            equity_curve.append(equity)

            # Exposure is measured from the positions that are actually open,
            # not from "the equity moved" (which was the old - and wrong -
            # definition of ``exposure_ratio``).
            open_positions = [p for p in portfolio.positions.values() if p.size != 0]
            if open_positions:
                exposure_steps += 1
                gross = sum(
                    abs(float(p.size)) * (float(p.last_mark) if p.last_mark is not None else 0.0)
                    for p in open_positions
                )
                if equity > 0:
                    gross_exposure_sum += gross / equity

        time_in_market = exposure_steps / steps if steps else 0.0
        avg_gross_exposure = gross_exposure_sum / steps if steps else 0.0
        metrics = compute_metrics(
            equity_curve,
            tracker.trades,
            periods_per_year=self.periods_per_year,
            time_in_market=time_in_market,
            avg_gross_exposure=avg_gross_exposure,
            orders_submitted=engine.stats["submitted"],
            orders_blocked=engine.stats["blocked"],
            risk_violations=len(risk.blocks),
            fees=float(portfolio.fees_paid),
        )
        return BacktestResult(
            metrics=metrics,
            equity_curve=equity_curve,
            trades=tracker.trades,
            orders=orders,
            risk_blocks=list(risk.blocks),
            books_processed=steps,
            signals_generated=steps,
            signals_actionable=actionable,
            orders_executed=sum(1 for o in orders if o.ok),
            config={
                "seed": self.seed,
                "start_equity": self.start_equity,
                "rejection_rate": self.rejection_rate,
                "fill_ratio": self.fill_ratio,
                "strategy": self.strategy.describe(),
                "risk": self.settings.risk.__dict__,
            },
        )


def run_scenario(
    settings: Settings,
    strategy: Strategy,
    books: Iterable[OrderBook],
    *,
    seed: int = 7,
    rejection_rate: float = 0.0,
    fill_ratio: float = 1.0,
) -> BacktestResult:
    """Convenience wrapper around :class:`BacktestEngine`."""
    engine = BacktestEngine(
        settings,
        strategy,
        seed=seed,
        rejection_rate=rejection_rate,
        fill_ratio=fill_ratio,
    )
    return engine.run(books)


__all__ = ["BacktestEngine", "BacktestResult", "run_scenario"]
