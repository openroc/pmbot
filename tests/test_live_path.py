"""Live path: order signing and submission through the CLOB adapter.

``py-clob-client`` is exercised through a double that mimics its interface
(``create_order`` / ``post_order`` / ``cancel`` / ``get_orders``), so the
live code path is verified without touching the network.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from pmbot.clients.clob import PolymarketCLOBClient
from pmbot.execution.live import LiveBroker
from pmbot.models import Order, OrderStatus, Side


class FakeSignedOrder:
    def __init__(self, args):
        self.args = args


class FakeTradingClient:
    """Mimics the parts of ``py_clob_client.ClobClient`` that pmbot uses."""

    def __init__(self, *, success: bool = True):
        self.success = success
        self.created: list[object] = []
        self.posted: list[tuple[object, object]] = []
        self.cancelled: list[str] = []
        self.orders: list[dict] = [
            {
                "orderID": "0xorder1",
                "clientOrderID": "cid-1",
                "status": "LIVE",
                "size_matched": "0",
                "associate_trades": [],
            }
        ]

    def create_order(self, args):
        self.created.append(args)
        return FakeSignedOrder(args)

    def post_order(self, signed_order, order_type="GTC"):
        self.posted.append((signed_order, order_type))
        if not self.success:
            return {"success": False, "errorMsg": "insufficient balance or allowance"}
        return {
            "success": True,
            "orderID": "0xorder1",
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


@pytest.fixture()
def order() -> Order:
    return Order(
        token_id="TOK",
        side=Side.BUY,
        price=Decimal("0.51"),
        size=Decimal("10"),
        client_order_id="cid-1",
    )


def test_order_is_signed_with_the_correct_arguments(order):
    trading = FakeTradingClient()
    client = PolymarketCLOBClient("https://clob.test", _NoHttp(), trading_client=trading)
    client.place_order(order)
    args = trading.created[0]
    assert args.token_id == "TOK"
    assert args.price == pytest.approx(0.51)
    assert args.size == pytest.approx(10)
    assert args.side == "BUY"
    assert trading.posted  # the signed order was posted


def test_rejected_order_is_reported(order):
    trading = FakeTradingClient(success=False)
    client = PolymarketCLOBClient("https://clob.test", _NoHttp(), trading_client=trading)
    payload = client.place_order(order)
    assert payload["success"] is False
    assert "insufficient" in payload["errorMsg"]


def test_live_broker_maps_the_acknowledgement(order):
    trading = FakeTradingClient()
    client = PolymarketCLOBClient("https://clob.test", _NoHttp(), trading_client=trading)
    broker = LiveBroker(client)
    ack = broker.place_order(order)
    assert ack.accepted
    assert ack.exchange_order_id == "0xorder1"
    assert ack.status is OrderStatus.LIVE


def test_live_broker_reports_rejections(order):
    trading = FakeTradingClient(success=False)
    client = PolymarketCLOBClient("https://clob.test", _NoHttp(), trading_client=trading)
    broker = LiveBroker(client)
    ack = broker.place_order(order)
    assert not ack.accepted
    assert ack.status is OrderStatus.REJECTED
    assert "insufficient" in ack.error


def test_live_broker_cancels_by_client_order_id(order):
    trading = FakeTradingClient()
    client = PolymarketCLOBClient("https://clob.test", _NoHttp(), trading_client=trading)
    broker = LiveBroker(client)
    assert broker.cancel_order("cid-1") is True
    assert trading.cancelled == ["0xorder1"]


def test_open_orders_are_listed():
    trading = FakeTradingClient()
    client = PolymarketCLOBClient("https://clob.test", _NoHttp(), trading_client=trading)
    broker = LiveBroker(client)
    states = broker.open_orders()
    assert len(states) == 1
    assert states[0].client_order_id == "cid-1"


class _NoHttp:
    """HTTP double that must never be called in these tests."""

    def get(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("unexpected HTTP call")

    def post(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("unexpected HTTP call")
