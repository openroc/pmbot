"""Pre-trade guards."""
from __future__ import annotations

from decimal import Decimal

import pytest

from pmbot.errors import RiskViolation
from pmbot.models import Order, Side
from pmbot.risk.guards import GuardConfig, GuardSet


@pytest.fixture()
def guards() -> GuardSet:
    clock = {"t": 1000.0}
    guard_set = GuardSet(
        GuardConfig(
            tick_size=Decimal("0.01"),
            min_size=Decimal("5"),
            max_size=Decimal("500"),
            max_price_deviation=Decimal("0.05"),
            duplicate_window_s=60.0,
        ),
        clock=lambda: clock["t"],
    )
    guard_set.clock_state = clock  # type: ignore[attr-defined]
    return guard_set


def make_order(**kwargs) -> Order:
    defaults = dict(
        token_id="TOK",
        side=Side.BUY,
        price=Decimal("0.50"),
        size=Decimal("10"),
        client_order_id="cid-1",
    )
    defaults.update(kwargs)
    return Order(**defaults)


def test_kill_switch_blocks_orders(guards):
    guards.engage_kill_switch("test")
    with pytest.raises(RiskViolation) as excinfo:
        guards.validate(make_order())
    assert excinfo.value.rule == "kill_switch"


def test_released_kill_switch_allows_orders(guards):
    guards.engage_kill_switch("test")
    guards.release_kill_switch()
    guards.validate(make_order())


def test_duplicate_order_is_blocked(guards):
    order = make_order()
    guards.validate(order)
    guards.mark_sent(order)
    with pytest.raises(RiskViolation) as excinfo:
        guards.validate(make_order(client_order_id="cid-2"))
    assert excinfo.value.rule == "duplicate_order"


def test_duplicate_window_expires(guards):
    order = make_order()
    guards.mark_sent(order)
    guards.clock_state["t"] += 61  # type: ignore[attr-defined]
    guards.validate(make_order(client_order_id="cid-3"))


def test_price_band_blocks_deviating_order(guards):
    with pytest.raises(RiskViolation) as excinfo:
        guards.validate(make_order(price=Decimal("0.60")), reference_price=Decimal("0.50"))
    assert excinfo.value.rule == "max_price_deviation"


def test_price_out_of_range_is_blocked(guards):
    with pytest.raises(RiskViolation) as excinfo:
        guards.validate(make_order(price=Decimal("1.20")))
    assert excinfo.value.rule == "price_out_of_range"


def test_price_must_respect_tick_size(guards):
    guards.set_tick_size("TOK", Decimal("0.1"))
    with pytest.raises(RiskViolation) as excinfo:
        guards.validate(make_order(price=Decimal("0.53")))
    assert excinfo.value.rule == "price_tick"


def test_size_bounds(guards):
    with pytest.raises(RiskViolation) as excinfo:
        guards.validate(make_order(size=Decimal("1")))
    assert excinfo.value.rule == "min_order_size"
    with pytest.raises(RiskViolation) as excinfo:
        guards.validate(make_order(size=Decimal("9999")))
    assert excinfo.value.rule == "max_order_size"


def test_round_price_uses_token_tick(guards):
    guards.set_tick_size("TOK", Decimal("0.1"))
    assert guards.round_price(Decimal("0.53"), "TOK") == Decimal("0.5")
    assert guards.round_price(Decimal("0.53")) == Decimal("0.53")


def test_client_order_id_is_stable(guards):
    order = make_order(client_order_id="")
    first = guards.new_client_order_id(order)
    second = guards.new_client_order_id(order)
    assert first == second and first


def test_open_order_limit(guards):
    guards.config.max_open_orders = 2
    guards.register_open(make_order(client_order_id="a"))
    guards.register_open(make_order(client_order_id="b"))
    with pytest.raises(RiskViolation) as excinfo:
        guards.validate(make_order(client_order_id="c"))
    assert excinfo.value.rule == "max_open_orders"


# -- reduce-only closing orders -------------------------------------------
# A closing order is priced on the touch of the book.  On a cheap token the
# touch is far away from the mid in relative terms, so the deviation band
# would block every stop-loss and take-profit: the bot could open positions it
# was then forbidden to close.


def test_reduce_only_order_is_exempt_from_price_deviation(guards):
    guards.validate(
        make_order(price=Decimal("0.01"), reduce_only=True),
        reference_price=Decimal("0.035"),
    )


def test_entry_order_is_still_blocked_by_price_deviation(guards):
    with pytest.raises(RiskViolation) as excinfo:
        guards.validate(make_order(price=Decimal("0.01")), reference_price=Decimal("0.035"))
    assert excinfo.value.rule == "max_price_deviation"


def test_reduce_only_order_still_respects_price_out_of_range(guards):
    with pytest.raises(RiskViolation) as excinfo:
        guards.validate(
            make_order(price=Decimal("1.20"), reduce_only=True),
            reference_price=Decimal("0.50"),
        )
    assert excinfo.value.rule == "price_out_of_range"


def test_reduce_only_order_still_respects_tick_size(guards):
    guards.set_tick_size("TOK", Decimal("0.1"))
    with pytest.raises(RiskViolation) as excinfo:
        guards.validate(
            make_order(price=Decimal("0.53"), reduce_only=True),
            reference_price=Decimal("0.50"),
        )
    assert excinfo.value.rule == "price_tick"
