"""Concrete trading strategies.

Two complementary, well-understood rules are implemented:

``order_book_imbalance``
    Uses the depth imbalance of the CLOB book.  In *reversion* mode (default)
    a strongly one-sided book is treated as short-lived pressure that fades,
    so the strategy fades it.  In *momentum* mode the imbalance is treated as
    persistent and the strategy joins it.  Both modes require a tight spread
    and a minimum resting depth, otherwise the book is treated as unreliable
    and no signal is produced.

``momentum``
    Uses the short-term return of the mid price from the collected history.

Both strategies are intentionally simple and fully deterministic: given the
same inputs they always emit the same signal, which is what makes the
simulation reproducible.
"""
from __future__ import annotations

from decimal import Decimal

from ..logging_setup import get_logger
from ..models import OrderBook
from .base import Action, Signal, Strategy, StrategyContext

logger = get_logger("strategy")


class OrderBookImbalanceStrategy(Strategy):
    """Trade the order-book imbalance."""

    name = "order_book_imbalance"

    def __init__(
        self,
        levels: int = 5,
        threshold: float = 0.35,
        max_spread: float = 0.05,
        min_depth: float = 50.0,
        mode: str = "reversion",
        size_weight: float = 1.0,
        price_offset_ticks: int = 0,
        tick: float = 0.01,
        **_ignored: object,
    ) -> None:
        super().__init__(
            levels=levels,
            threshold=threshold,
            max_spread=max_spread,
            min_depth=min_depth,
            mode=mode,
            size_weight=size_weight,
            price_offset_ticks=price_offset_ticks,
            tick=tick,
        )
        self.levels = levels
        self.threshold = threshold
        self.max_spread = max_spread
        self.min_depth = min_depth
        self.mode = mode
        self.size_weight = size_weight
        self.price_offset_ticks = price_offset_ticks
        self.tick = tick

    def on_book(self, context: StrategyContext) -> Signal:
        book = context.book
        if book.is_empty:
            return self._hold(context, "empty book")

        spread = book.spread
        if spread is None or spread > Decimal(str(self.max_spread)):
            return self._hold(context, f"spread {spread} too wide")

        depth = min(book.bid_depth(self.levels), book.ask_depth(self.levels))
        if depth < Decimal(str(self.min_depth)):
            return self._hold(context, f"depth {depth} below minimum")

        imbalance = book.imbalance(self.levels)
        if abs(imbalance) < self.threshold:
            return self._hold(context, f"imbalance {imbalance:.3f} below threshold")

        confidence = min(1.0, (abs(imbalance) - self.threshold) / max(1e-9, 1 - self.threshold))
        strength = imbalance if self.mode == "momentum" else -imbalance

        if strength > 0:
            action = Action.BUY
            price = self._buy_price(book)
        else:
            action = Action.SELL
            price = self._sell_price(book)
        if price is None:
            return self._hold(context, "no executable price")

        reason = f"imbalance {imbalance:+.3f} ({self.mode}) spread {spread}"
        return Signal(
            action=action,
            token_id=book.token_id,
            price=price,
            market_id=context.portfolio.positions[book.token_id].market_id if book.token_id in context.portfolio.positions else "",
            confidence=confidence,
            size_weight=self.size_weight,
            reason=reason,
            strategy=self.name,
            metadata={"imbalance": imbalance, "spread": float(spread), "depth": float(depth)},
        )

    def _buy_price(self, book: OrderBook) -> Decimal | None:
        ask = book.best_ask
        if ask is None:
            return None
        return self._round(ask + Decimal(str(self.tick)) * self.price_offset_ticks)

    def _sell_price(self, book: OrderBook) -> Decimal | None:
        bid = book.best_bid
        if bid is None:
            return None
        return self._round(bid - Decimal(str(self.tick)) * self.price_offset_ticks)

    def _round(self, price: Decimal) -> Decimal:
        step = Decimal(str(self.tick))
        return (price / step).quantize(Decimal("1")) * step

    def _hold(self, context: StrategyContext, reason: str) -> Signal:
        return Signal(
            action=Action.HOLD,
            token_id=context.book.token_id,
            reason=reason,
            strategy=self.name,
        )


class MomentumStrategy(Strategy):
    """Trade the short-term return of the mid price."""

    name = "momentum"

    def __init__(
        self,
        lookback: int = 5,
        threshold: float = 0.02,
        size_weight: float = 1.0,
        max_spread: float = 0.05,
        **_ignored: object,
    ) -> None:
        super().__init__(
            lookback=lookback, threshold=threshold, size_weight=size_weight, max_spread=max_spread
        )
        self.lookback = lookback
        self.threshold = threshold
        self.size_weight = size_weight
        self.max_spread = max_spread

    def on_book(self, context: StrategyContext) -> Signal:
        book = context.book
        if book.is_empty:
            return self._hold(context, "empty book")
        spread = book.spread
        if spread is None or spread > Decimal(str(self.max_spread)):
            return self._hold(context, f"spread {spread} too wide")
        mids = [b.mid for b in context.history if b.mid is not None]
        if len(mids) < self.lookback + 1:
            return self._hold(context, "not enough history")
        mid_now = mids[-1]
        mid_then = mids[-1 - self.lookback]
        if mid_then <= 0:
            return self._hold(context, "invalid mid history")
        change = float((mid_now - mid_then) / mid_then)
        if abs(change) < self.threshold:
            return self._hold(context, f"change {change:+.4f} below threshold")

        confidence = min(1.0, abs(change) / max(1e-9, self.threshold * 2))
        if change > 0:
            action, price = Action.BUY, book.best_ask
        else:
            action, price = Action.SELL, book.best_bid
        if price is None:
            return self._hold(context, "no executable price")
        return Signal(
            action=action,
            token_id=book.token_id,
            price=price,
            confidence=confidence,
            size_weight=self.size_weight,
            reason=f"{self.lookback}-step return {change:+.4f}",
            strategy=self.name,
            metadata={"change": change},
        )

    def _hold(self, context: StrategyContext, reason: str) -> Signal:
        return Signal(
            action=Action.HOLD,
            token_id=context.book.token_id,
            reason=reason,
            strategy=self.name,
        )


STRATEGY_REGISTRY = {
    "order_book_imbalance": OrderBookImbalanceStrategy,
    "imbalance": OrderBookImbalanceStrategy,
    "momentum": MomentumStrategy,
}


def create_strategy(name: str, params: dict | None = None) -> Strategy:
    """Instantiate a strategy by name."""
    key = (name or "").strip().lower()
    if key not in STRATEGY_REGISTRY:
        raise ValueError(
            f"unknown strategy '{name}'; available: {sorted(set(STRATEGY_REGISTRY))}"
        )
    return STRATEGY_REGISTRY[key](**(params or {}))


__all__ = [
    "OrderBookImbalanceStrategy",
    "MomentumStrategy",
    "create_strategy",
    "STRATEGY_REGISTRY",
]
