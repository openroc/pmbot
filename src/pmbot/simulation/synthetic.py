"""Synthetic market generator.

Produces a reproducible sequence of order books for one or more tokens.  The
generator models the market features the trading system has to survive:

* a mean-reverting probability path with stochastic volatility and occasional
  jumps,
* a spread that widens with volatility and during liquidity stress,
* resting depth that shrinks during liquidity shocks,
* an autocorrelated *order-flow pressure* state that makes the two sides of the
  book asymmetric - this is what gives the depth-imbalance strategy something
  to trade,
* prices snapped to the exchange tick grid (Polymarket rejects off-grid
  prices),
* execution failures (injected as rejections in the paper broker).

Everything is driven by seeded :class:`random.Random` instances, so a given
seed always yields exactly the same books - the basis of reproducible
simulations and of the regression tests.
"""
from __future__ import annotations

import math
import random
import zlib
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterator

from ..models import BookLevel, OrderBook


@dataclass
class SyntheticConfig:
    """Parameters of the synthetic market."""

    token_ids: tuple[str, ...] = ("SIM-YES",)
    initial_price: float = 0.5
    anchor: float = 0.5
    mean_reversion: float = 0.05
    volatility: float = 0.02
    jump_probability: float = 0.01
    jump_size: float = 0.08
    steps: int = 500
    interval_ms: int = 1000
    base_spread: float = 0.02
    max_spread: float = 0.20
    depth: float = 500.0
    levels: int = 5
    tick: float = 0.01
    liquidity_shock_probability: float = 0.03
    liquidity_shock_factor: float = 0.25
    recovery_rate: float = 0.15
    pressure_persistence: float = 0.85
    pressure_noise: float = 0.35
    pressure_depth_gain: float = 0.9
    pressure_price_gain: float = 0.015
    seed: int = 42


@dataclass
class SyntheticMarket:
    """A generated market: books plus the metadata describing the run."""

    books: list[OrderBook] = field(default_factory=list)
    config: SyntheticConfig = field(default_factory=SyntheticConfig)
    events: list[dict] = field(default_factory=list)

    def by_token(self, token_id: str) -> list[OrderBook]:
        return [b for b in self.books if b.token_id == token_id]


class SyntheticMarketGenerator:
    """Generates a reproducible sequence of order books."""

    def __init__(self, config: SyntheticConfig | None = None) -> None:
        self.config = config or SyntheticConfig()

    def generate(self) -> SyntheticMarket:
        cfg = self.config
        rng = random.Random(cfg.seed)
        market = SyntheticMarket(config=cfg)
        prices: dict[str, float] = {}
        liquidity: dict[str, float] = {tid: 1.0 for tid in cfg.token_ids}
        vol_state = {tid: cfg.volatility for tid in cfg.token_ids}
        # Persistent one-sided order-flow pressure in [-1, 1]: positive means
        # more resting bids than asks.  Autocorrelated so imbalances cluster
        # and then unwind, like real order flow.
        pressure: dict[str, float] = {tid: 0.0 for tid in cfg.token_ids}
        timestamp = 1_700_000_000_000

        for step in range(cfg.steps):
            timestamp += cfg.interval_ms
            for token_id in cfg.token_ids:
                # Deterministic per-token seed (hash() is salted per process).
                token_seed = cfg.seed * 7919 + zlib.crc32(token_id.encode("utf-8")) % 100_000 + step
                token_rng = random.Random(token_seed)
                price = prices.get(token_id, cfg.initial_price)

                # Update the order-flow pressure state (AR(1) around zero) and
                # remember the previous value: resting depth on one side
                # absorbs the incoming flow and pushes the price *against* the
                # pressure, which is what makes the imbalance readable.
                previous_pressure = pressure[token_id]
                pressure[token_id] = max(
                    -1.0,
                    min(
                        1.0,
                        cfg.pressure_persistence * previous_pressure
                        + cfg.pressure_noise * token_rng.gauss(0.0, 1.0),
                    ),
                )

                # Mean reversion towards the anchor + stochastic shock.
                reversion = cfg.mean_reversion * (cfg.anchor - price)
                shock = token_rng.gauss(0.0, vol_state[token_id])
                jump = 0.0
                if token_rng.random() < cfg.jump_probability:
                    jump = token_rng.choice([-1.0, 1.0]) * cfg.jump_size
                    market.events.append(
                        {"step": step, "token_id": token_id, "type": "price_jump", "size": jump}
                    )
                price = price + reversion + shock + jump - cfg.pressure_price_gain * previous_pressure
                price = min(0.97, max(0.03, price))
                prices[token_id] = price

                # Volatility clustering: a shock raises volatility, which decays.
                vol_state[token_id] = min(
                    cfg.volatility * 3, vol_state[token_id] * 0.97 + abs(shock) * 0.05
                )

                # Liquidity shocks.
                if token_rng.random() < cfg.liquidity_shock_probability:
                    liquidity[token_id] = max(
                        cfg.liquidity_shock_factor, liquidity[token_id] * cfg.liquidity_shock_factor
                    )
                    market.events.append(
                        {"step": step, "token_id": token_id, "type": "liquidity_shock"}
                    )
                else:
                    liquidity[token_id] = min(
                        1.0, liquidity[token_id] + cfg.recovery_rate * (1.0 - liquidity[token_id])
                    )

                spread = min(
                    cfg.max_spread,
                    max(
                        cfg.tick,
                        cfg.base_spread + abs(shock) * 0.5 + (1.0 - liquidity[token_id]) * 0.05,
                    ),
                )

                market.books.append(
                    _build_book(
                        token_id=token_id,
                        price=price,
                        spread=spread,
                        depth=cfg.depth * liquidity[token_id],
                        levels=cfg.levels,
                        tick=cfg.tick,
                        timestamp=timestamp,
                        rng=token_rng,
                        pressure=pressure[token_id],
                        pressure_gain=cfg.pressure_depth_gain,
                    )
                )
        return market

    def iter_books(self) -> Iterator[OrderBook]:
        """Stream the generated books one by one (memory friendly)."""
        for book in self.generate().books:
            yield book


def _build_book(
    *,
    token_id: str,
    price: float,
    spread: float,
    depth: float,
    levels: int,
    tick: float,
    timestamp: int,
    rng: random.Random,
    pressure: float = 0.0,
    pressure_gain: float = 0.9,
) -> OrderBook:
    """Assemble an order book around a reference price.

    ``pressure`` (>0 = bid heavy) tilts the resting size of the two sides, so
    the book is asymmetric the way a real book is.  All prices are snapped to
    the tick grid.
    """
    book = OrderBook(token_id=token_id, timestamp=timestamp)
    step = Decimal(str(tick))
    half = Decimal(str(max(tick / 2, spread / 2)))
    price_d = Decimal(str(price))
    # Prices must stay inside the tradable range (0, 1).
    bid_top = _clamp(_to_tick(price_d - half, step), step)
    ask_top = _clamp(_to_tick(price_d + half, step), step)
    if ask_top <= bid_top:
        ask_top = min(bid_top + step, Decimal("1") - step)
        bid_top = max(ask_top - step, step)

    bid_price = bid_top
    ask_price = ask_top
    per_level = max(depth, 0.0) / max(levels, 1)
    for _level in range(levels):
        bid_size = max(1.0, per_level * rng.uniform(0.5, 1.5) * (1.0 + pressure_gain * pressure))
        ask_size = max(1.0, per_level * rng.uniform(0.5, 1.5) * (1.0 - pressure_gain * pressure))
        book.bids.append(
            BookLevel(price=_clamp(bid_price, step), size=Decimal(str(round(bid_size, 2))))
        )
        book.asks.append(
            BookLevel(price=_clamp(ask_price, step), size=Decimal(str(round(ask_size, 2))))
        )
        bid_price -= step
        ask_price += step

    book.bids.sort(key=lambda lvl: lvl.price, reverse=True)
    book.asks.sort(key=lambda lvl: lvl.price)
    return book


def _to_tick(price: Decimal, step: Decimal) -> Decimal:
    """Snap a price onto the tick grid (the exchange rejects off-grid prices)."""
    if step <= 0:
        return price
    return (price / step).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * step


def _clamp(price: Decimal, step: Decimal) -> Decimal:
    """Keep a price inside (0, 1)."""
    low = step
    high = Decimal("1") - step
    if price < low:
        return low
    if price > high:
        return high
    return price


__all__ = ["SyntheticConfig", "SyntheticMarket", "SyntheticMarketGenerator", "SCENARIOS", "scenario_config"]


# Named market conditions used by the simulation CLI and the test-suite.
SCENARIOS: dict[str, dict] = {
    "calm": {
        "volatility": 0.005,
        "jump_probability": 0.0,
        "base_spread": 0.01,
        "depth": 1000.0,
        "liquidity_shock_probability": 0.0,
        "mean_reversion": 0.08,
        "pressure_price_gain": 0.012,
    },
    "volatile": {
        "volatility": 0.04,
        "jump_probability": 0.03,
        "base_spread": 0.03,
        "depth": 600.0,
        "liquidity_shock_probability": 0.05,
        "mean_reversion": 0.05,
        "pressure_price_gain": 0.02,
    },
    "illiquid": {
        "volatility": 0.02,
        "jump_probability": 0.01,
        "base_spread": 0.06,
        "depth": 60.0,
        "liquidity_shock_probability": 0.15,
        "liquidity_shock_factor": 0.1,
        "mean_reversion": 0.04,
        "pressure_price_gain": 0.02,
    },
    "stressed": {
        "volatility": 0.06,
        "jump_probability": 0.05,
        "base_spread": 0.08,
        "depth": 200.0,
        "liquidity_shock_probability": 0.2,
        "liquidity_shock_factor": 0.05,
        "mean_reversion": 0.02,
        "pressure_price_gain": 0.03,
    },
}


def scenario_config(name: str, *, seed: int = 42, steps: int = 500, token_ids: tuple[str, ...] = ("SIM-YES",)) -> SyntheticConfig:
    """Build a :class:`SyntheticConfig` for a named scenario."""
    key = (name or "").strip().lower()
    if key not in SCENARIOS:
        raise ValueError(f"unknown scenario '{name}'; available: {sorted(SCENARIOS)}")
    overrides = dict(SCENARIOS[key])
    overrides.update(seed=seed, steps=steps, token_ids=token_ids)
    return SyntheticConfig(**overrides)
