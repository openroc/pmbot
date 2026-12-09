"""Live broker - routes orders to the Polymarket CLOB."""
from __future__ import annotations

from decimal import Decimal

from ..clients.clob import PolymarketCLOBClient
from ..logging_setup import get_logger
from ..models import Order, OrderStatus
from .broker import Broker, OrderAck, OrderState

logger = get_logger("live")


def _status_from(value: str | None) -> OrderStatus:
    if not value:
        return OrderStatus.UNKNOWN
    upper = value.upper()
    if "LIVE" in upper:
        return OrderStatus.LIVE
    if "MATCH" in upper:
        return OrderStatus.MATCHED
    if "CANCEL" in upper:
        return OrderStatus.CANCELED
    if "REJECT" in upper:
        return OrderStatus.REJECTED
    return OrderStatus.UNKNOWN


def _first_trade_price(payload: dict) -> Decimal:
    """Price of the first associated trade of an order payload (0 if none)."""
    trades = payload.get("associate_trades") or []
    if not trades:
        return Decimal(0)
    first = trades[0] if isinstance(trades[0], dict) else {}
    try:
        return Decimal(str(first.get("price", 0) or 0))
    except Exception:  # pragma: no cover - defensive
        return Decimal(0)


class LiveBroker(Broker):
    """Executes orders on the real CLOB."""

    name = "live"

    def __init__(self, client: PolymarketCLOBClient) -> None:
        self.client = client

    def place_order(self, order: Order) -> OrderAck:
        payload = self.client.place_order(order)
        success = bool(payload.get("success", True))
        statuses = payload.get("statuses") or []
        status_text = payload.get("status") or (statuses[0] if statuses else None)
        exchange_id = str(payload.get("orderID") or payload.get("order_id") or "")
        error = str(payload.get("errorMsg") or payload.get("error") or "") if not success else ""
        size_matched = Decimal(str(payload.get("size_matched", 0) or 0))
        price = _first_trade_price(payload)
        if not success and not error:
            error = "order rejected by the exchange"
        return OrderAck(
            client_order_id=order.client_order_id,
            exchange_order_id=exchange_id,
            status=_status_from(str(status_text)) if success else OrderStatus.REJECTED,
            filled_size=size_matched,
            avg_price=price,
            accepted=success,
            error=error,
            raw=payload,
        )

    def cancel_order(self, client_order_id: str) -> bool:
        orders = self.client.get_orders(open_only=True)
        for item in orders:
            if str(item.get("clientOrderID") or "") == client_order_id:
                self.client.cancel_order(str(item.get("orderID") or item.get("id") or ""))
                return True
        # Fall back to cancelling by exchange id (the caller may pass one).
        try:
            self.client.cancel_order(client_order_id)
            return True
        except Exception as exc:  # noqa: BLE001 - broker must not raise on cancel
            logger.warning("cancel failed for %s: %s", client_order_id, exc)
            return False

    def get_state(self, client_order_id: str) -> OrderState | None:
        orders = self.client.get_orders(open_only=False)
        for item in orders:
            if str(item.get("clientOrderID") or "") == client_order_id:
                status = _status_from(str(item.get("status")))
                size = Decimal(str(item.get("size_matched") or 0))
                price = _first_trade_price(item)
                return OrderState(
                    client_order_id=client_order_id,
                    status=status,
                    filled_size=size,
                    avg_price=price,
                )
        return None

    def open_orders(self) -> list[OrderState]:
        states = []
        for item in self.client.get_orders(open_only=True):
            client_id = str(item.get("clientOrderID") or "")
            states.append(
                OrderState(
                    client_order_id=client_id,
                    status=_status_from(str(item.get("status"))),
                    filled_size=Decimal(str(item.get("size_matched") or 0)),
                    avg_price=_first_trade_price(item),
                )
            )
        return states


__all__ = ["LiveBroker"]
