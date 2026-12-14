"""Concrete trading strategies.

Two complementary, well-understood rules are implemented:

``order_book_imbalance``
    Uses the depth imbalance of the CLOB book.  In *reversion* mode (default)
    a strongly one-sided book is treated as short-lived pressure that fades,
    so the strategy fades it.  In *momentum* mode the imbalance is treated as
    persistent and the strategy joins it.  Both modes require a tight spread
    and a minimum resting depth, otherwise the book is treated as unreliable
    and no signal is produced.

    The strategy is *position aware*.  It knows what it already holds on a
    token and it never sends a second order into a position it already has:

    * a signal that agrees with the open position produces no order at all
      (no duplicate adds, no re-entry right after an exit),
    * a signal that contradicts the open position *closes* it instead of
      flipping it - an order that reverses a position crosses the spread
      twice and leaves a residual position behind,
    * an open position is taken profit at when the mid has recovered by
      ``take_profit_spreads`` spreads.

    Entries additionally have to pass an *edge gate*: the recent movement of
    the mid must be large enough to reach the take-profit target, otherwise
    the trade cannot pay for the spread it has to cross.

``momentum``
    Uses the short-term return of the mid price from the collected history.

Both strategies are intentionally simple and fully deterministic: given the
same inputs they always emit the same signal, which is what makes the
simulation reproducible.
"""
from __future__ import annotations

import inspect
from decimal import Decimal

from ..errors import ConfigError
from ..logging_setup import get_logger
from ..models import OrderBook, Position
from .base import Action, Signal, Strategy, StrategyContext

logger = get_logger("strategy")


class OrderBookImbalanceStrategy(Strategy):
    """Trade the order-book imbalance.

    The strategy is position aware: it manages the lifecycle of the position
    it holds instead of firing a new order on every poll.
    """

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
        take_profit_spreads: float = 3.0,
        edge_multiple: float = 1.0,
        edge_history: int = 20,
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
            take_profit_spreads=take_profit_spreads,
            edge_multiple=edge_multiple,
            edge_history=edge_history,
        )
        self.levels = levels
        self.threshold = threshold
        self.max_spread = max_spread
        self.min_depth = min_depth
        self.mode = mode
        self.size_weight = size_weight
        self.price_offset_ticks = price_offset_ticks
        self.tick = tick
        # How far the mid has to travel (in spreads) before an open position
        # is closed with a profit.  A round trip crosses the spread twice, so
        # the target has to be several spreads away to leave a margin.
        self.take_profit_spreads = take_profit_spreads
        # Entry gate: the recent movement of the mid must be at least this
        # many spreads wide, otherwise the trade cannot pay for the spread.
        # The effective requirement is never weaker than the take-profit
        # distance - a market that cannot reach the target can only stop
        # the position out.
        self.edge_multiple = edge_multiple
        self.edge_history = edge_history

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

        position = context.portfolio.positions.get(book.token_id)
        if position is not None and position.size != 0:
            return self._manage_position(context, book, position, spread)

        imbalance = book.imbalance(self.levels)
        if abs(imbalance) < self.threshold:
            return self._hold(context, f"imbalance {imbalance:.3f} below threshold")

        blocked = self._edge_block(context, spread)
        if blocked:
            return self._hold(context, blocked)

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

    # -- position management ------------------------------------------------
    def _manage_position(
        self,
        context: StrategyContext,
        book: OrderBook,
        position: Position,
        spread: Decimal,
    ) -> Signal:
        """Decide what to do with a position the bot already holds.

        Three cases, in order of priority:

        1. the price reverted far enough -> take the profit,
        2. the imbalance points the other way -> the thesis is dead, close it,
        3. otherwise keep the position and wait for the reversion.
        """
        entry = position.avg_price
        long = position.size > 0
        mid = book.mid

        if mid is not None and entry > 0:
            move = (mid - entry) if long else (entry - mid)
            target = spread * Decimal(str(self.take_profit_spreads))
            if move >= target > 0:
                return Signal(
                    action=Action.CLOSE,
                    token_id=book.token_id,
                    price=mid,
                    market_id=position.market_id,
                    reason=(
                        f"take profit: mid moved {move:.4f} in favour "
                        f"(target {target:.4f} = {self.take_profit_spreads} spread(s))"
                    ),
                    strategy=self.name,
                    metadata={"entry_price": float(entry), "mid": float(mid), "move": float(move)},
                )

        imbalance = book.imbalance(self.levels)
        if abs(imbalance) >= self.threshold:
            want_long = (imbalance if self.mode == "momentum" else -imbalance) > 0
            if want_long != long:
                return Signal(
                    action=Action.CLOSE,
                    token_id=book.token_id,
                    price=mid,
                    market_id=position.market_id,
                    reason=(
                        f"thesis invalidated: imbalance {imbalance:+.3f} now points "
                        f"{'long' if want_long else 'short'}"
                    ),
                    strategy=self.name,
                    metadata={"imbalance": float(imbalance), "entry_price": float(entry)},
                )

        return self._hold(
            context,
            f"holding {position.size} @ {entry}: waiting for the reversion "
            f"(imbalance {imbalance:+.3f})",
        )

    # -- edge gate ----------------------------------------------------------
    def _edge_block(self, context: StrategyContext, spread: Decimal) -> str:
        """Refuse to trade when the market cannot reach the profit target.

        The recent range of the mid is used as a cheap proxy for "how far can
        this market still go".  A trade is only worth taking when the price
        can travel far enough to pay for itself:

        * the range has to cover the **take-profit distance**
          (``take_profit_spreads`` spreads).  If the market has not moved
          that far recently, the target is out of reach, the position can
          only be closed by the stop, and every round trip loses money by
          construction,
        * and the range has to cover at least ``edge_multiple`` spreads, the
          cost the trade has to cross.

        The required range is the larger of the two, so the gate can never be
        weaker than the strategy's own profit target.
        """
        if self.edge_multiple <= 0 or self.edge_history <= 1:
            return ""
        history = context.history
        if len(history) < self.edge_history:
            # Not enough data to judge.  The gate is a *cost* gate: a market
            # that has not been observed cannot be shown to pay for a trade,
            # and the entries of a still unmeasured market are exactly the
            # ones that lose.  The strategy also cannot fade a reversion it
            # has not seen yet, so waiting is the honest answer.
            return (
                f"warming up: {len(history)} of {self.edge_history} snapshots "
                f"collected, the market is not measured yet"
            )
        mids = [b.mid for b in history[-self.edge_history:] if b.mid is not None]
        if len(mids) < 2:
            return ""
        moved = max(mids) - min(mids)
        required_spreads = max(self.edge_multiple, self.take_profit_spreads)
        needed = spread * Decimal(str(required_spreads))
        if moved < needed:
            return (
                f"no edge: recent mid range {moved:.4f} is below "
                f"{required_spreads}x spread {needed:.4f} "
                f"(the take-profit target is {self.take_profit_spreads} spread(s) away)"
            )
        return ""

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
    """Instantiate a strategy by name.

    Unknown parameters are rejected with :class:`ConfigError` instead of being
    silently dropped: a typo in the config file must not leave the strategy
    running with a default the operator did not ask for.
    """
    key = (name or "").strip().lower()
    if key not in STRATEGY_REGISTRY:
        raise ValueError(
            f"unknown strategy '{name}'; available: {sorted(set(STRATEGY_REGISTRY))}"
        )
    strategy_cls = STRATEGY_REGISTRY[key]
    values = dict(params or {})
    unknown = sorted(set(values) - _accepted_params(strategy_cls))
    if unknown:
        raise ConfigError(
            f"unknown parameter(s) for strategy '{key}': {', '.join(unknown)}; "
            f"accepted: {', '.join(sorted(_accepted_params(strategy_cls)))}"
        )
    return strategy_cls(**values)


def _accepted_params(strategy_cls: type[Strategy]) -> set[str]:
    """Return the keyword arguments accepted by ``strategy_cls.__init__``."""
    signature = inspect.signature(strategy_cls.__init__)
    return {
        name
        for name, parameter in signature.parameters.items()
        if name != "self" and parameter.kind in (parameter.POSITIONAL_OR_KEYWORD, parameter.KEYWORD_ONLY)
    }


__all__ = [
    "OrderBookImbalanceStrategy",
    "MomentumStrategy",
    "create_strategy",
    "STRATEGY_REGISTRY",
]
