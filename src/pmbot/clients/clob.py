"""Polymarket CLOB client.

Public market data (markets, order books, prices, spreads) is fetched with
pmbot's own :class:`~pmbot.http.ResilientSession` so that retries, rate
limiting and the circuit breaker apply to every read.

Authenticated order operations (place / cancel / query) are delegated to the
official ``py-clob-client`` package, which owns EIP-712 signing and the L2
credential headers.  The execution engine wraps those calls with its own
idempotency and retry logic, so the official client's single-shot behaviour is
never the last line of defence.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Iterable

from ..errors import ApiError, AuthError, OrderNotFoundError
from ..http import ResilientSession
from ..logging_setup import get_logger
from ..models import BookLevel, Market, Order, OrderBook, Token

logger = get_logger("clob")


def _decimal(value: Any, default: str = "0") -> Decimal:
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal(default)


def parse_book(payload: dict[str, Any], token_id: str = "") -> OrderBook:
    """Normalise a raw CLOB book payload.

    The API has changed the ordering of ``bids``/``asks`` between revisions, so
    both sides are re-sorted here: bids descending, asks ascending.
    """
    book = OrderBook(token_id=str(payload.get("asset_id") or token_id))
    bids = [
        BookLevel(price=_decimal(level.get("price")), size=_decimal(level.get("size")))
        for level in payload.get("bids") or []
        if level.get("price") is not None
    ]
    asks = [
        BookLevel(price=_decimal(level.get("price")), size=_decimal(level.get("size")))
        for level in payload.get("asks") or []
        if level.get("price") is not None
    ]
    book.bids = sorted(bids, key=lambda lvl: lvl.price, reverse=True)
    book.asks = sorted(asks, key=lambda lvl: lvl.price)
    ts = payload.get("timestamp")
    if ts is not None:
        try:
            book.timestamp = _normalise_timestamp(int(ts))
        except (TypeError, ValueError):
            pass
    return book


#: Timestamps below this value are seconds, not milliseconds (a millisecond
#: timestamp of "now" is around 1.7e12, a second timestamp around 1.7e9).
_TIMESTAMP_SECONDS_CUTOFF = 100_000_000_000


def _normalise_timestamp(ts: int) -> int:
    """Normalise an exchange timestamp to milliseconds.

    The API is documented in milliseconds, but a payload in seconds would
    otherwise be read as "some time in 1970" and every book would look
    decades old.
    """
    if 0 < ts < _TIMESTAMP_SECONDS_CUTOFF:
        return ts * 1000
    return ts


def parse_market(payload: dict[str, Any]) -> Market:
    """Normalise a raw CLOB/Gamma market payload into :class:`Market`."""
    tokens = tuple(
        Token(token_id=str(t.get("token_id", "")), outcome=str(t.get("outcome", "")))
        for t in payload.get("tokens") or []
        if t.get("token_id")
    )
    return Market(
        market_id=str(payload.get("condition_id") or payload.get("id") or ""),
        question=str(payload.get("question", "")),
        condition_id=str(payload.get("condition_id", "")),
        slug=str(payload.get("market_slug") or payload.get("slug") or ""),
        active=bool(payload.get("active", True)),
        closed=bool(payload.get("closed", False)),
        accepting_orders=bool(payload.get("accepting_orders", payload.get("accept_orders", True))),
        end_date=str(payload.get("end_date_iso") or payload.get("end_date") or ""),
        liquidity=float(payload.get("liquidity") or payload.get("liquidityNum") or 0.0),
        volume=float(payload.get("volume") or payload.get("volumeNum") or 0.0),
        tokens=tokens,
        raw=payload,
    )


class PolymarketCLOBClient:
    """Read/write client for the Polymarket Central Limit Order Book."""

    def __init__(self, host: str, session: ResilientSession, *, trading_client: Any | None = None) -> None:
        self.host = host.rstrip("/")
        self.session = session
        # ``trading_client`` is an instance of py_clob_client.client.ClobClient
        # (or any object with the same post_order/cancel_order interface).
        self._trading = trading_client

    # -- markets -----------------------------------------------------------
    def list_markets(self, limit: int = 100, next_cursor: str | None = None) -> tuple[list[Market], str | None]:
        """Fetch markets page by page. Returns ``(markets, next_cursor)``."""
        params: dict[str, Any] = {"limit": limit}
        if next_cursor:
            params["next_cursor"] = next_cursor
        response = self.session.get(f"{self.host}/markets", params=params)
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else payload
        markets = [parse_market(item) for item in (data or [])]
        cursor = payload.get("next_cursor") if isinstance(payload, dict) else None
        return markets, cursor

    def iter_markets(self, limit: int = 100, max_pages: int = 20) -> Iterable[Market]:
        """Iterate over markets, following pagination cursors."""
        cursor: str | None = None
        for _ in range(max_pages):
            markets, cursor = self.list_markets(limit=limit, next_cursor=cursor)
            yield from markets
            if not cursor:
                break

    def get_market(self, condition_id: str) -> Market:
        """Fetch a single market by condition id."""
        response = self.session.get(f"{self.host}/markets/{condition_id}")
        payload = response.json()
        if not isinstance(payload, dict) or not payload:
            raise ApiError(f"market {condition_id} not found", status_code=404)
        return parse_market(payload)

    def get_market_by_slug(self, slug: str) -> Market | None:
        """Resolve a market by its slug (``/markets`` supports a slug filter)."""
        response = self.session.get(f"{self.host}/markets", params={"slug": slug})
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else payload
        for item in data or []:
            if str(item.get("market_slug") or item.get("slug")) == slug:
                return parse_market(item)
        return None

    # -- order books / prices ---------------------------------------------
    def get_book(self, token_id: str) -> OrderBook:
        """Fetch the live order book for one token."""
        response = self.session.get(f"{self.host}/book", params={"token_id": token_id})
        return parse_book(response.json(), token_id)

    def get_books(self, token_ids: list[str]) -> dict[str, OrderBook]:
        """Fetch several books at once (POST /books)."""
        if not token_ids:
            return {}
        response = self.session.post(f"{self.host}/books", json=[{"token_id": tid} for tid in token_ids])
        payload = response.json()
        books: dict[str, OrderBook] = {}
        for item in payload if isinstance(payload, list) else []:
            book = parse_book(item, str(item.get("asset_id", "")))
            if book.token_id:
                books[book.token_id] = book
        return books

    def get_midpoint(self, token_id: str) -> Decimal | None:
        response = self.session.get(f"{self.host}/midpoint", params={"token_id": token_id})
        payload = response.json()
        value = payload.get("mid") if isinstance(payload, dict) else None
        return _decimal(value) if value is not None else None

    def get_spread(self, token_id: str) -> Decimal | None:
        response = self.session.get(f"{self.host}/spread", params={"token_id": token_id})
        payload = response.json()
        value = payload.get("spread") if isinstance(payload, dict) else None
        return _decimal(value) if value is not None else None

    def get_price(self, token_id: str, side: str = "buy") -> Decimal | None:
        """Best price for ``side`` (``buy`` -> best ask, ``sell`` -> best bid)."""
        response = self.session.get(f"{self.host}/price", params={"token_id": token_id, "side": side})
        payload = response.json()
        value = payload.get("price") if isinstance(payload, dict) else None
        return _decimal(value) if value is not None else None

    def get_tick_size(self, token_id: str) -> Decimal:
        response = self.session.get(f"{self.host}/tick-size", params={"token_id": token_id})
        payload = response.json()
        value = payload.get("minimum_tick_size") if isinstance(payload, dict) else None
        return _decimal(value, "0.01")

    # -- orders (authenticated) -------------------------------------------
    def _require_trading(self) -> Any:
        if self._trading is None:
            raise AuthError(
                "no authenticated trading client configured; "
                "set POLYMARKET_PRIVATE_KEY (and API creds) or run in paper mode"
            )
        return self._trading

    def place_order(self, order: Order) -> dict[str, Any]:
        """Sign and submit an order. Returns the exchange acknowledgement."""
        trading = self._require_trading()
        signed = signing_build_order(trading, order)
        try:
            from py_clob_client.clob_types import OrderType  # type: ignore

            order_type = getattr(OrderType, order.order_type.value, OrderType.GTC)
        except Exception:  # pragma: no cover - dependency missing
            order_type = order.order_type.value
        response = trading.post_order(signed, order_type)
        return _as_dict(response)

    def cancel_order(self, order_id: str) -> dict[str, Any]:
        """Cancel a single open order by exchange id.

        The CLOB answers a cancel for an unknown order with HTTP 200 and a
        ``not_canceled`` payload, so the response has to be inspected: a
        silent "not canceled" would make the bot believe the order is gone.
        """
        trading = self._require_trading()
        response = trading.cancel(order_id)
        payload = _as_dict(response)
        not_canceled = payload.get("not_canceled")
        if not_canceled:
            raise OrderNotFoundError(
                f"order {order_id} was not cancelled by the exchange: {not_canceled}"
            )
        return payload

    def cancel_orders(self, order_ids: list[str]) -> dict[str, Any]:
        """Cancel several orders in one call."""
        trading = self._require_trading()
        response = trading.cancel_orders(order_ids)
        return _as_dict(response)

    def get_orders(self, open_only: bool = True) -> list[dict[str, Any]]:
        """Fetch account orders (all pages are not followed; newest page first)."""
        trading = self._require_trading()
        response = trading.get_orders()
        payload = _as_dict(response)
        data = payload.get("data") if isinstance(payload, dict) else response
        orders = list(data or [])
        if open_only:
            orders = [
                item
                for item in orders
                if str(item.get("status", "")).upper() in {"LIVE", "OPEN", "PENDING"}
            ]
        return orders

    def get_trades(self, market: str | None = None) -> list[dict[str, Any]]:
        trading = self._require_trading()
        try:
            from py_clob_client.clob_types import TradeParams  # type: ignore

            response = trading.get_trades(TradeParams(market=market) if market else None)
        except Exception:  # pragma: no cover - dependency missing
            response = trading.get_trades()
        payload = _as_dict(response)
        data = payload.get("data") if isinstance(payload, dict) else response
        return list(data or [])

    def cancel_all(self) -> dict[str, Any]:
        """Cancel every open order (used by the kill switch)."""
        orders = self.get_orders(open_only=True)
        ids = []
        for item in orders:
            oid = item.get("orderID") or item.get("id")
            if oid:
                ids.append(str(oid))
        if not ids:
            return {"canceled": []}
        return self.cancel_orders(ids)


def signing_build_order(trading: Any, order: Order) -> Any:
    """Build a signed order using ``py-clob-client``'s order builder.

    ``ClobClient.create_order`` resolves the market tick size and fee rate and
    signs the EIP-712 payload, so the resulting object can be posted directly.
    """
    try:
        from py_clob_client.clob_types import OrderArgs  # type: ignore
    except Exception as exc:  # pragma: no cover - dependency missing
        raise AuthError(
            "py-clob-client is required for live order placement "
            "(pip install 'py-clob-client>=0.34')"
        ) from exc

    args = OrderArgs(
        token_id=order.token_id,
        price=float(order.price),
        size=float(order.size),
        side=order.side.value,
        fee_rate_bps=0,
    )
    try:
        return trading.create_order(args)
    except Exception as exc:
        raise AuthError(f"failed to sign order: {exc}") from exc


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if hasattr(value, "__dict__"):
        return {k: v for k, v in vars(value).items() if not k.startswith("_")}
    try:
        return json.loads(json.dumps(value, default=str))
    except Exception:
        return {"raw": str(value)}


__all__ = ["PolymarketCLOBClient", "parse_book", "parse_market", "signing_build_order"]
