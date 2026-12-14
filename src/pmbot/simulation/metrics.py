"""Performance metrics for simulations and backtests."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Sequence


@dataclass
class Trade:
    """A closed (or partially closed) round trip."""

    token_id: str
    side: str
    entry_price: float
    exit_price: float
    size: float
    pnl: float = 0.0
    fees: float = 0.0
    ts: int = 0


@dataclass
class Metrics:
    """Summary of a trading run."""

    start_equity: float = 0.0
    final_equity: float = 0.0
    total_return: float = 0.0
    max_drawdown: float = 0.0
    sharpe: float = 0.0
    sortino: float = 0.0
    win_rate: float = 0.0
    profit_factor: float = 0.0
    num_trades: int = 0
    num_wins: int = 0
    num_losses: int = 0
    avg_win: float = 0.0
    avg_loss: float = 0.0
    total_fees: float = 0.0
    # Fraction of steps in which the run actually held a position.
    time_in_market: float = 0.0
    # Average gross exposure (sum of |position value|) as a fraction of equity.
    avg_gross_exposure: float = 0.0
    turnover: float = 0.0
    orders_submitted: int = 0
    orders_blocked: int = 0
    risk_violations: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "start_equity": self.start_equity,
            "final_equity": self.final_equity,
            "total_return": self.total_return,
            "max_drawdown": self.max_drawdown,
            "sharpe": self.sharpe,
            "sortino": self.sortino,
            "win_rate": self.win_rate,
            "profit_factor": self.profit_factor,
            "num_trades": self.num_trades,
            "num_wins": self.num_wins,
            "num_losses": self.num_losses,
            "avg_win": self.avg_win,
            "avg_loss": self.avg_loss,
            "total_fees": self.total_fees,
            "time_in_market": self.time_in_market,
            "avg_gross_exposure": self.avg_gross_exposure,
            "turnover": self.turnover,
            "orders_submitted": self.orders_submitted,
            "orders_blocked": self.orders_blocked,
            "risk_violations": self.risk_violations,
            **self.extra,
        }


def max_drawdown(equity_curve: Sequence[float]) -> float:
    """Largest peak-to-trough decline as a positive fraction."""
    peak = None
    worst = 0.0
    for value in equity_curve:
        if peak is None or value > peak:
            peak = value
        if peak and peak > 0:
            decline = (peak - value) / peak
            if decline > worst:
                worst = decline
    return worst


def _returns(equity_curve: Sequence[float]) -> list[float]:
    returns: list[float] = []
    for prev, curr in zip(equity_curve, equity_curve[1:]):
        if prev > 0:
            returns.append((curr - prev) / prev)
        else:
            returns.append(0.0)
    return returns


def sharpe_ratio(equity_curve: Sequence[float], periods_per_year: float = 252.0) -> float:
    """Annualised Sharpe ratio of the equity curve."""
    returns = _returns(equity_curve)
    if len(returns) < 2:
        return 0.0
    mean = sum(returns) / len(returns)
    variance = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    std = math.sqrt(variance)
    if std == 0:
        return 0.0
    return (mean / std) * math.sqrt(periods_per_year)


def sortino_ratio(equity_curve: Sequence[float], periods_per_year: float = 252.0) -> float:
    """Annualised Sortino ratio (downside deviation only)."""
    returns = _returns(equity_curve)
    if len(returns) < 2:
        return 0.0
    mean = sum(returns) / len(returns)
    downside = [r for r in returns if r < 0]
    if not downside:
        return 0.0
    dd = math.sqrt(sum(r * r for r in downside) / len(returns))
    if dd == 0:
        return 0.0
    return (mean / dd) * math.sqrt(periods_per_year)


def compute_metrics(
    equity_curve: Sequence[float],
    trades: Sequence[Trade],
    *,
    periods_per_year: float = 252.0,
    time_in_market: float = 0.0,
    avg_gross_exposure: float = 0.0,
    orders_submitted: int = 0,
    orders_blocked: int = 0,
    risk_violations: int = 0,
    fees: float = 0.0,
) -> Metrics:
    """Compute the full metric set for a run."""
    metrics = Metrics()
    if not equity_curve:
        return metrics

    metrics.start_equity = equity_curve[0]
    metrics.final_equity = equity_curve[-1]
    if metrics.start_equity:
        metrics.total_return = (metrics.final_equity - metrics.start_equity) / metrics.start_equity
    metrics.max_drawdown = max_drawdown(equity_curve)
    metrics.sharpe = sharpe_ratio(equity_curve, periods_per_year)
    metrics.sortino = sortino_ratio(equity_curve, periods_per_year)
    metrics.time_in_market = time_in_market
    metrics.avg_gross_exposure = avg_gross_exposure
    metrics.orders_submitted = orders_submitted
    metrics.orders_blocked = orders_blocked
    metrics.risk_violations = risk_violations
    metrics.total_fees = fees

    wins = [t for t in trades if t.pnl > 0]
    losses = [t for t in trades if t.pnl < 0]
    metrics.num_trades = len(trades)
    metrics.num_wins = len(wins)
    metrics.num_losses = len(losses)
    metrics.win_rate = len(wins) / len(trades) if trades else 0.0
    gross_win = sum(t.pnl for t in wins)
    gross_loss = abs(sum(t.pnl for t in losses))
    metrics.profit_factor = (gross_win / gross_loss) if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0)
    metrics.avg_win = (gross_win / len(wins)) if wins else 0.0
    metrics.avg_loss = (gross_loss / len(losses)) if losses else 0.0
    metrics.turnover = sum(t.size for t in trades)
    return metrics


__all__ = ["Metrics", "Trade", "compute_metrics", "max_drawdown", "sharpe_ratio", "sortino_ratio"]
