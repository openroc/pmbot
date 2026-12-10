"""Live broker - routes orders to the Polymarket CLOB.

The CLOB never sees pmbot's internal ``client_order_id`` (the signed
``OrderArgs`` have no client-order-id field), so the exchange order id returned
in the acknowledgement is the *only* handle the bot has on a live order.  The
broker therefore keeps a registry that maps the internal id to the exchange id
and uses it for every cancel / status query.  Without that mapping a cancel
would be sent for an id the exchange does not know, the exchange would answer
"not found" with HTTP 200, and the bot would believe the order was cancelled.
"""
from __future__ import annotations

from decimal import Decimal

from ..clients.clob import PolymarketCLOBClient
from ..logging_setup import get_logger
from ..models import Fill, Order, OrderStatus, Side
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


def _trade_fills(payload: dict, client_order_id: str, side: Side, token_id: str) -> list[Fill]:
    """Build fills from the trades the exchange associated with an order."""
    fills: list[Fill] = []
    for trade in payload.get("associate_trades") or []:
        if not isinstance(trade, dict):
            continue
        raw_price = trade.get("price")
        raw_size = trade.get("size")
        if raw_price is None or raw_size is None:
            continue
        try:
            price = Decimal(str(raw_price))
            size = Decimal(str(raw_size))
        except Exception:  # pragma: no cover - defensive
            continue
        if size <= 0:
            continue
        fills.append(
            Fill(
                order_client_id=client_order_id,
                token_id=token_id,
                side=side,
                price=price,
                size=size,
                venue="live",
            )
        )
    return fills


class LiveBroker(Broker):
    """Executes orders on the real CLOB."""

    name = "live"

    def __init__(self, client: PolymarketCLOBClient) -> None:
        self.client = client
        # internal client order id -> exchange order id
        self._exchange_ids: dict[str, str] = {}
        # internal client order id -> (side, token id), needed to interpret trades
        self._order_meta: dict[str, tuple[Side, str]] = {}

    # -- helpers ------------------------------------------------------------
    def _remember(self, order: Order, exchange_id: str) -> None:
        if not exchange_id:
            return
        self._exchange_ids[order.client_order_id] = exchange_id
        self._order_meta[order.client_order_id] = (order.side, order.token_id)

    def _exchange_id_for(self, client_order_id: str) -> str:
        """Resolve an internal order id into the exchange order id."""
        known = self._exchange_ids.get(client_order_id)
        if known:
            return known
        try:
            orders = self.client.get_orders(open_only=False)
        except Exception as exc:  # noqa: BLE001 - broker must not raise
            logger.warning("could not list orders for %s: %s", client_order_id, exc)
            return ""
        for item in orders:
            item_id = str(item.get("orderID") or item.get("id") or "")
            if str(item.get("clientOrderID") or "") == client_order_id:
                return item_id
            if item_id == client_order_id:
                # The caller passed an exchange id directly.
                return item_id
        return ""

    # -- Broker API ---------------------------------------------------------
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
        if success:
            self._remember(order, exchange_id)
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
        """Cancel a live order.

        The exchange id is resolved from the internal id; the cancel is only
        reported as successful when the exchange confirmed it.
        """
        exchange_id = self._exchange_id_for(client_order_id)
        if not exchange_id:
            logger.warning("no exchange order known for %s - nothing to cancel", client_order_id)
            return False
        try:
            self.client.cancel_order(exchange_id)
        except Exception as exc:  # noqa: BLE001 - broker must not raise on cancel
            logger.warning(
                "cancel failed for %s (exchange id %s): %s", client_order_id, exchange_id, exc
            )
            return False
        self._exchange_ids.pop(client_order_id, None)
        self._order_meta.pop(client_order_id, None)
        return True

    def get_state(self, client_order_id: str) -> OrderState | None:
        exchange_id = self._exchange_ids.get(client_order_id, "")
        side, token_id = self._order_meta.get(client_order_id, (Side.BUY, ""))
        try:
            orders = self.client.get_orders(open_only=False)
        except Exception as exc:  # noqa: BLE001 - broker must not raise
            logger.warning("could not read the state of %s: %s", client_order_id, exc)
            return None
        for item in orders:
            item_id = str(item.get("orderID") or item.get("id") or "")
            if exchange_id:
                if item_id != exchange_id:
                    continue
            elif str(item.get("clientOrderID") or "") != client_order_id and item_id != client_order_id:
                continue
            status = _status_from(str(item.get("status")))
            size = Decimal(str(item.get("size_matched") or 0))
            price = _first_trade_price(item)
            fills = _trade_fills(
                item, client_order_id, side, str(item.get("asset_id") or token_id)
            )
            return OrderState(
                client_order_id=client_order_id,
                status=status,
                filled_size=size,
                avg_price=price,
                fills=fills,
            )
        return None

    def open_orders(self) -> list[OrderState]:
        states = []
        by_exchange_id = {v: k for k, v in self._exchange_ids.items()}
        for item in self.client.get_orders(open_only=True):
            item_id = str(item.get("orderID") or item.get("id") or "")
            client_id = by_exchange_id.get(item_id) or str(item.get("clientOrderID") or "")
            side, token_id = self._order_meta.get(client_id, (Side.BUY, str(item.get("asset_id") or "")))
            states.append(
                OrderState(
                    client_order_id=client_id,
                    status=_status_from(str(item.get("status"))),
                    filled_size=Decimal(str(item.get("size_matched") or 0)),
                    avg_price=_first_trade_price(item),
                    fills=_trade_fills(item, client_id, side, token_id),
                )
            )
        return states


__all__ = ["LiveBroker"]
