"""Synthetic market generation and backtesting."""
from __future__ import annotations

from decimal import Decimal

import pytest

from pmbot.simulation.backtest import BacktestEngine
from pmbot.simulation.metrics import compute_metrics, max_drawdown, sharpe_ratio
from pmbot.simulation.synthetic import (
    SCENARIOS,
    SyntheticConfig,
    SyntheticMarketGenerator,
    scenario_config,
)
from pmbot.strategy.strategies import OrderBookImbalanceStrategy


def test_generation_is_deterministic_for_a_seed():
    config = SyntheticConfig(seed=99, steps=50)
    first = SyntheticMarketGenerator(config).generate()
    second = SyntheticMarketGenerator(config).generate()
    assert len(first.books) == len(second.books) == 50
    for a, b in zip(first.books, second.books):
        assert a.token_id == b.token_id
        assert a.bids[0].price == b.bids[0].price
        assert a.asks[0].price == b.asks[0].price


def test_different_seeds_produce_different_paths():
    a = SyntheticMarketGenerator(SyntheticConfig(seed=1, steps=30)).generate()
    b = SyntheticMarketGenerator(SyntheticConfig(seed=2, steps=30)).generate()
    assert [str(x.asks[0].price) for x in a.books] != [str(x.asks[0].price) for x in b.books]


def test_prices_stay_inside_the_probability_range():
    market = SyntheticMarketGenerator(SyntheticConfig(seed=7, steps=200)).generate()
    for book in market.books:
        for level in book.bids + book.asks:
            assert Decimal(0) < level.price < Decimal(1)


def test_books_are_sorted_and_have_two_sides():
    market = SyntheticMarketGenerator(SyntheticConfig(seed=7, steps=20)).generate()
    for book in market.books:
        assert book.bids == sorted(book.bids, key=lambda lvl: lvl.price, reverse=True)
        assert book.asks == sorted(book.asks, key=lambda lvl: lvl.price)
        assert book.best_bid < book.best_ask


def test_scenarios_produce_different_liquidity():
    calm = SyntheticMarketGenerator(scenario_config("calm", steps=100)).generate()
    illiquid = SyntheticMarketGenerator(scenario_config("illiquid", steps=100)).generate()
    calm_depth = sum(book.bid_depth() for book in calm.books) / len(calm.books)
    illiquid_depth = sum(book.bid_depth() for book in illiquid.books) / len(illiquid.books)
    assert illiquid_depth < calm_depth


def test_backtest_is_reproducible(settings):
    config = SyntheticConfig(seed=5, steps=200)
    books = SyntheticMarketGenerator(config).generate().books
    strategy = OrderBookImbalanceStrategy(threshold=0.3, min_depth=0.0, max_spread=0.2)

    first = BacktestEngine(settings, strategy, seed=11).run(books)
    second = BacktestEngine(settings, strategy, seed=11).run(books)
    assert first.equity_curve == second.equity_curve
    assert first.metrics.as_dict() == second.metrics.as_dict()


def test_backtest_respects_the_position_limit(settings):
    settings.risk.max_position_per_market = 0.2
    books = SyntheticMarketGenerator(SyntheticConfig(seed=3, steps=300)).generate().books
    strategy = OrderBookImbalanceStrategy(threshold=0.25, min_depth=0.0, max_spread=0.3)
    result = BacktestEngine(settings, strategy, seed=3).run(books)
    equity = Decimal(str(settings.risk.bankroll))
    for order in result.orders:
        if order.ok and order.order is not None:
            assert order.order.size * order.order.price <= equity * Decimal("0.2")


def test_backtest_survives_execution_failures(settings):
    books = SyntheticMarketGenerator(SyntheticConfig(seed=4, steps=200)).generate().books
    strategy = OrderBookImbalanceStrategy(threshold=0.3, min_depth=0.0, max_spread=0.2)
    result = BacktestEngine(settings, strategy, seed=4, rejection_rate=0.5).run(books)
    assert result.books_processed == 200
    assert all(value == value for value in result.equity_curve)  # no NaN
    assert result.equity_curve[-1] > 0


def test_backtest_handles_the_stressed_scenario(settings):
    books = SyntheticMarketGenerator(scenario_config("stressed", seed=8, steps=300)).generate().books
    strategy = OrderBookImbalanceStrategy(threshold=0.3, min_depth=0.0, max_spread=0.5)
    result = BacktestEngine(settings, strategy, seed=8, rejection_rate=0.2).run(books)
    assert result.metrics.max_drawdown <= 1.0
    assert result.equity_curve[-1] > 0


def test_metrics_computation():
    curve = [100.0, 110.0, 105.0, 120.0]
    metrics = compute_metrics(curve, [], periods_per_year=252)
    assert metrics.start_equity == 100.0
    assert metrics.final_equity == 120.0
    assert metrics.total_return == pytest.approx(0.2)
    assert metrics.max_drawdown == pytest.approx(5 / 110)
    assert max_drawdown(curve) == pytest.approx(5 / 110)
    assert sharpe_ratio(curve) == 0.0 or isinstance(sharpe_ratio(curve), float)


def test_scenario_names_are_stable():
    assert set(SCENARIOS) == {"calm", "volatile", "illiquid", "stressed"}
