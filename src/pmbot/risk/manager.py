"""Risk management.

Two layers:

``RiskManager``
    Portfolio-level controls: position sizing, per-market and total exposure
    caps, daily-loss and drawdown circuit breakers, order-rate limits.

``GuardSet``
    Order-hygiene controls applied to every order before it is sent:
    kill switch, duplicate-order suppression, tick rounding, price band
    checks and minimum/maximum size checks.

Both layers fail *closed*: when a limit is breached the action is rejected
with a :class:`~pmbot.errors.RiskViolation` instead of being silently
resized.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from ..config import RiskConfig
from ..errors import RiskViolation
from ..logging_setup import get_logger
from ..models import Fill, Order, OrderBook, Portfolio, Side
from ..strategy.base import Action, Signal

logger = get_logger("risk")

ZERO = Decimal(0)


@dataclass
class RiskDecision:
    """Outcome of a risk evaluation."""

    approved: bool
    size: Decimal = ZERO
    reason: str = ""
    rule: str = ""
    context: dict[str, Any] = field(default_factory=dict)

    def reject(self, rule: str, reason: str, **context: Any) -> "RiskDecision":
        self.approved = False
        self.rule = rule
        self.reason = reason
        self.context.update(context)
        return self


class RiskManager:
    """Portfolio-level risk controls and position sizing."""

    def __init__(self, config: RiskConfig, portfolio: Portfolio, *, clock=time.time) -> None:
        self.config = config
        self.portfolio = portfolio
        self._clock = clock
        self._order_times: deque[float] = deque()
        self._day_start_equity: float | None = None
        self._peak_equity: float | None = None
        self._day_key: str | None = None
        self.violations: list[dict[str, Any]] = []
        self.blocks: list[dict[str, Any]] = []
        # Capture the opening equity of the trading day right away, so that a
        # loss that happens before the first check is still measured correctly.
        self._roll_day()

    # -- equity tracking ----------------------------------------------------
    def _roll_day(self) -> None:
        day = time.strftime("%Y-%m-%d", time.localtime(self._clock()))
        if day != self._day_key:
            self._day_key = day
            self._order_times.clear()
            self._day_start_equity = float(self.portfolio.equity)
            self._peak_equity = self._day_start_equity

    @property
    def peak_equity(self) -> float:
        self._roll_day()
        equity = float(self.portfolio.equity)
        if self._peak_equity is None:
            self._peak_equity = equity
        else:
            self._peak_equity = max(self._peak_equity, equity)
        return self._peak_equity

    @property
    def drawdown(self) -> float:
        """Current drawdown as a positive fraction of the peak equity."""
        peak = self.peak_equity
        if peak <= 0:
            return 0.0
        return max(0.0, (peak - float(self.portfolio.equity)) / peak)

    @property
    def daily_pnl(self) -> float:
        """Realised + unrealised P&L since the start of the trading day."""
        self._roll_day()
        start = self._day_start_equity or float(self.portfolio.equity)
        return float(self.portfolio.equity) - start

    @property
    def daily_loss_fraction(self) -> float:
        start = self._day_start_equity or float(self.portfolio.equity)
        if start <= 0:
            return 0.0
        return max(0.0, -self.daily_pnl / start)

    @property
    def total_exposure(self) -> float:
        """Total absolute market value of open positions, as a fraction of equity.

        Short positions occupy the same budget as long ones, so the value is
        summed with absolute values.
        """
        equity = float(self.portfolio.equity)
        if equity <= 0:
            return 1.0
        return float(self.gross_market_value) / equity

    @property
    def gross_market_value(self) -> Decimal:
        """Sum of the absolute market value of every open position."""
        return sum(
            (abs(position.market_value) for position in self.portfolio.positions.values()),
            ZERO,
        )

    def market_exposure(self, token_id: str) -> float:
        equity = float(self.portfolio.equity)
        if equity <= 0:
            return 1.0
        position = self.portfolio.positions.get(token_id)
        if position is None:
            return 0.0
        return abs(float(position.market_value)) / equity

    # -- order-rate limits --------------------------------------------------
    def register_order(self) -> None:
        self._roll_day()
        self._order_times.append(self._clock())

    @property
    def orders_last_minute(self) -> int:
        self._roll_day()
        cutoff = self._clock() - 60.0
        while self._order_times and self._order_times[0] < cutoff:
            self._order_times.popleft()
        return len(self._order_times)

    # -- portfolio updates --------------------------------------------------
    def apply_fill(self, fill: Fill) -> None:
        """Update cash and position state after a fill (avg-cost accounting)."""
        position = self.portfolio.position(fill.token_id)
        size = fill.size
        price = fill.price

        if fill.side is Side.BUY:
            if position.size >= 0:
                total_cost = position.avg_price * position.size + price * size
                position.size += size
                position.avg_price = (total_cost / position.size) if position.size else price
            else:
                cover = min(size, -position.size)
                realized = (position.avg_price - price) * cover
                position.realized_pnl += realized
                self.portfolio.realized_pnl += realized
                position.size += size
                if position.size > 0:
                    # The short was covered and the position flipped to long:
                    # the new long opens at this fill price (symmetric to the
                    # SELL branch below).
                    position.avg_price = price
                elif position.size < 0:
                    position.avg_price = price
                else:
                    position.avg_price = ZERO
            self.portfolio.cash -= size * price + fill.fee
        else:
            if position.size <= 0:
                total_cost = position.avg_price * abs(position.size) + price * size
                position.size -= size
                position.avg_price = (total_cost / abs(position.size)) if position.size else price
            else:
                close = min(size, position.size)
                realized = (price - position.avg_price) * close
                position.realized_pnl += realized
                self.portfolio.realized_pnl += realized
                position.size -= size
                if position.size == 0:
                    position.avg_price = ZERO
                elif position.size < 0:
                    position.avg_price = price
            self.portfolio.cash += size * price - fill.fee

        self.portfolio.fees_paid += fill.fee

    # -- sizing -------------------------------------------------------------
    def market_headroom(self, *, side: Side, price: Decimal, token_id: str) -> Decimal:
        """Largest position size (in shares) the per-market limit still allows.

        The limit is expressed as a *market value* (fraction of equity).  A
        trade that increases the position may only use the headroom that is
        left; a trade that reduces the position (closing a long or covering a
        short) may always close the whole position and may then open a new one
        up to the same limit.
        """
        equity = self.portfolio.equity
        if equity <= 0 or price <= 0:
            return ZERO
        cap_value = equity * Decimal(str(self.config.max_position_per_market))
        cap_shares = cap_value / price
        position = self.portfolio.positions.get(token_id)
        current = abs(position.size) if position is not None else ZERO
        reducing = position is not None and (
            (side is Side.BUY and position.size < 0) or (side is Side.SELL and position.size > 0)
        )
        if reducing:
            # Closing the position is always allowed; on top of that the trade
            # may open a new position up to the same limit.
            return current + cap_shares
        return max(ZERO, cap_shares - current)

    def size_order(
        self,
        *,
        side: Side,
        price: Decimal,
        token_id: str,
        weight: float = 1.0,
        depth: Decimal | None = None,
    ) -> Decimal:
        """Compute the number of shares for a trade."""
        size, _ = self.size_order_explained(
            side=side, price=price, token_id=token_id, weight=weight, depth=depth
        )
        return size

    def size_order_explained(
        self,
        *,
        side: Side,
        price: Decimal,
        token_id: str,
        weight: float = 1.0,
        depth: Decimal | None = None,
    ) -> tuple[Decimal, str]:
        """Compute the number of shares *and* the limit that produced it.

        The base size comes from a fixed-fractional risk model: the capital
        risked per trade is ``equity * risk_per_trade`` and the *planned* stop
        distance is ``max_price_deviation`` of the entry price.  The result is
        then capped by

        * the per-market exposure limit,
        * the reachable liquidity (``depth``) times ``max_book_participation`` -
          an order that swallows the book pays far more than the touch price,
        * the per-order size limit,
        * the available cash (buys only).

        The second element of the tuple names the constraint that bound the
        final size (``risk_model``, ``headroom``, ``depth``,
        ``max_order_size`` or ``cash``).  The execution engine reports it so
        that a rejection names the limit that actually bit instead of a
        generic "size below minimum".
        """
        equity = self.portfolio.equity
        if equity <= 0 or price <= 0:
            return ZERO, "risk_model"

        risk_amount = equity * Decimal(str(self.config.risk_per_trade)) * Decimal(str(max(0.0, weight)))
        stop_distance = max(Decimal(str(self.config.max_price_deviation)) * price, Decimal("0.01"))
        shares = risk_amount / stop_distance
        binding = "risk_model"

        # Cap by per-market exposure limit.
        headroom = self.market_headroom(side=side, price=price, token_id=token_id)
        if shares > headroom:
            shares = headroom
            binding = "headroom"

        # Cap by the reachable liquidity: never take more than
        # ``max_book_participation`` of the size we can actually fill.
        if depth is not None:
            reachable = depth * Decimal(str(self.config.max_book_participation))
            if shares > reachable:
                shares = reachable
                binding = "depth"

        # Cap by order size limits.
        max_order_size = Decimal(str(self.config.max_order_size))
        if shares > max_order_size:
            shares = max_order_size
            binding = "max_order_size"
        shares = max(ZERO, shares)

        if side is Side.BUY:
            reserve = self.portfolio.cash * Decimal(str(self.config.min_cash_reserve))
            spendable = max(ZERO, self.portfolio.cash - reserve)
            spendable_shares = spendable / price
            if shares > spendable_shares:
                shares = spendable_shares
                binding = "cash"

        return _quantize_size(shares), binding

    # -- limit checks -------------------------------------------------------
    def check_limits(self, *, reduce_only: bool = False) -> None:
        """Raise if a portfolio-level limit is breached.

        ``reduce_only`` orders only ever shrink the risk they are measured
        against, so every portfolio-level limit is skipped for them: a
        stop-loss must not be blocked by the very exposure it is meant to
        remove.  Stopping trading altogether remains the kill switch's job.
        """
        self._roll_day()
        if reduce_only:
            return
        if self.daily_loss_fraction > self.config.max_daily_loss:
            raise RiskViolation(
                "max_daily_loss",
                f"daily loss {self.daily_loss_fraction:.2%} exceeds limit {self.config.max_daily_loss:.2%}",
                context={"daily_pnl": self.daily_pnl},
            )
        if self.drawdown > self.config.max_drawdown:
            raise RiskViolation(
                "max_drawdown",
                f"drawdown {self.drawdown:.2%} exceeds limit {self.config.max_drawdown:.2%}",
                context={"drawdown": self.drawdown},
            )
        if self.total_exposure > self.config.max_total_exposure:
            raise RiskViolation(
                "max_total_exposure",
                f"total exposure {self.total_exposure:.2%} exceeds limit {self.config.max_total_exposure:.2%}",
                context={"exposure": self.total_exposure},
            )
        if self.orders_last_minute >= self.config.max_orders_per_minute:
            raise RiskViolation(
                "max_orders_per_minute",
                f"{self.orders_last_minute} orders in the last minute (limit {self.config.max_orders_per_minute})",
            )
        if len(self._order_times) >= self.config.max_orders_per_day:
            raise RiskViolation(
                "max_orders_per_day",
                f"{len(self._order_times)} orders today (limit {self.config.max_orders_per_day})",
            )

    def evaluate(
        self,
        *,
        side: Side,
        price: Decimal,
        token_id: str,
        size: Decimal,
        weight: float = 1.0,
        reduce_only: bool = False,
    ) -> RiskDecision:
        """Run every portfolio-level check for a proposed order.

        A *reduce-only* order only ever shrinks the risk it is measured
        against, so every limit that exists to keep **new** risk in check is
        skipped for it (see :meth:`check_limits`).  Without this exemption a
        stop-loss could be refused by the very exposure it is meant to
        remove, and the bot would be left holding the position it is trying
        to escape.  Stopping trading altogether remains the kill switch's
        job.
        """
        decision = RiskDecision(approved=True, size=size)
        try:
            self.check_limits(reduce_only=reduce_only)
        except RiskViolation as exc:
            decision.reject(exc.rule, str(exc), **exc.context)
            self._record_block(decision)
            return decision

        if size <= 0:
            decision.reject("non_positive_size", "order size must be positive")
            self._record_block(decision)
            return decision

        position = self.portfolio.positions.get(token_id)
        reducing = position is not None and (
            (side is Side.BUY and position.size < 0) or (side is Side.SELL and position.size > 0)
        )
        if reduce_only and not reducing:
            # A reduce-only order that does not reduce anything is either a
            # mistake or a stale signal.  It must not be waved through on the
            # strength of the exemption below.
            decision.reject(
                "nothing_to_close",
                f"no open position to close on token {token_id[:12]}",
            )
            self._record_block(decision)
            return decision

        equity = self.portfolio.equity
        if equity <= 0 and not reduce_only:
            decision.reject("no_equity", "portfolio equity is not positive")
            self._record_block(decision)
            return decision

        if side is Side.BUY and not reduce_only:
            reserve = self.portfolio.cash * Decimal(str(self.config.min_cash_reserve))
            spendable = self.portfolio.cash - reserve
            if size * price > spendable:
                decision.reject(
                    "min_cash_reserve",
                    f"order cost {size * price:.2f} exceeds spendable cash {spendable:.2f}",
                )
                self._record_block(decision)
                return decision

        # Per-market exposure limit, checked symmetrically for both sides: a
        # short position occupies the same budget as a long one.  A closing
        # order shrinks the position it is on, so the cap cannot be breached
        # by it.
        headroom = self.market_headroom(side=side, price=price, token_id=token_id)
        if size > headroom and not reduce_only:
            limit = equity * Decimal(str(self.config.max_position_per_market))
            decision.reject(
                "max_position_per_market",
                f"order size {size} exceeds the per-market headroom {headroom:.2f} "
                f"(limit {limit:.2f})",
                headroom=headroom,
                limit=limit,
            )
            self._record_block(decision)
            return decision

        # Total exposure limit, computed on the gross (absolute) exposure so
        # that short positions count against the limit just like long ones.
        gross_value = self.gross_market_value
        if reducing:
            # Closing a position reduces the gross exposure.
            projected_exposure_value = max(ZERO, gross_value - size * price)
        else:
            projected_exposure_value = gross_value + size * price
        exposure_limit = equity * Decimal(str(self.config.max_total_exposure))
        if projected_exposure_value > exposure_limit and not reduce_only:
            decision.reject(
                "max_total_exposure",
                f"exposure {projected_exposure_value:.2f} would exceed {exposure_limit:.2f}",
            )
            self._record_block(decision)
            return decision

        return decision

    def _record_block(self, decision: RiskDecision) -> None:
        record = {"rule": decision.rule, "reason": decision.reason, "ts": self._clock()}
        self.blocks.append(record)
        logger.warning("risk block [%s] %s", decision.rule, decision.reason)

    # -- defensive stops ----------------------------------------------------
    def stop_loss_signals(self, prices: dict[str, Decimal]) -> list[Signal]:
        """Close positions whose price moved against them by the stop distance.

        The stop distance is ``risk.stop_loss_pct`` of the **entry price**,
        not of the portfolio equity.  An equity-based stop does not scale with
        the position it protects: 2% of a 1 000 USD equity is 20 USD, which a
        230 USD position only reaches after an 8.6% price move, so the stop
        never fired while the position bled.  Relative to the entry price the
        stop means the same thing for a 5 USD position and for a 5 000 USD one.

        The mark is the mid price, exactly like the sizing model assumes.  The
        exit itself is sent at the touch price (see the execution engine), so
        the realised loss is about half a spread worse than the marked one.
        """
        signals: list[Signal] = []
        for token_id, position in self.portfolio.positions.items():
            if position.size == 0:
                continue
            entry = position.avg_price
            if entry <= 0:
                continue
            mark = prices.get(token_id) or position.last_mark
            if mark is None or mark <= 0:
                continue
            distance = entry * Decimal(str(self.config.stop_loss_pct))
            if distance <= 0:
                continue
            # ``move`` is positive when the price moved in favour of the
            # position: a long gains when the mark rises, a short when it falls.
            move = (mark - entry) if position.size > 0 else (entry - mark)
            if move <= -distance:
                pnl = (mark - entry) * position.size
                signals.append(
                    Signal(
                        action=Action.CLOSE,
                        token_id=token_id,
                        price=mark,
                        market_id=position.market_id,
                        reason=(
                            f"stop loss: the price moved {abs(move):.4f} against the "
                            f"entry {entry:.4f} (stop distance {distance:.4f} = "
                            f"{self.config.stop_loss_pct:.2%} of the entry price)"
                        ),
                        strategy="risk_stop",
                        metadata={
                            "unrealised_pnl": float(pnl),
                            "stop_distance": float(distance),
                            "entry_price": float(entry),
                        },
                    )
                )
        return signals


def _quantize_size(shares: Decimal) -> Decimal:
    """Round a share count to 2 decimals and floor it."""
    if shares <= 0:
        return ZERO
    return shares.quantize(Decimal("0.01"), rounding="ROUND_DOWN")


__all__ = ["RiskManager", "RiskDecision"]
