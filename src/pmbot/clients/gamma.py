"""Polymarket Gamma API client - market metadata and discovery.

Gamma serves market/question metadata (questions, outcomes, resolution
dates, liquidity) that the CLOB does not expose in one place.  It is optional:
the system can run entirely on CLOB endpoints.
"""
from __future__ import annotations

from typing import Any

from ..http import ResilientSession
from ..logging_setup import get_logger
from ..models import Market
from .clob import parse_market

logger = get_logger("gamma")


class GammaClient:
    """Read-only client for the Gamma metadata API."""

    def __init__(self, host: str, session: ResilientSession) -> None:
        self.host = host.rstrip("/")
        self.session = session

    def list_markets(self, limit: int = 100, offset: int = 0, closed: bool = False, **filters: Any) -> list[Market]:
        """List markets; ``filters`` are forwarded as query parameters."""
        params: dict[str, Any] = {"limit": limit, "offset": offset, "closed": closed, "active": True}
        params.update({k: v for k, v in filters.items() if v is not None})
        response = self.session.get(f"{self.host}/markets", params=params)
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else payload
        return [parse_market(item) for item in (data or [])]

    def get_market(self, market_id: str | int) -> Market | None:
        """Fetch a single market by numeric id."""
        response = self.session.get(f"{self.host}/markets/{market_id}")
        payload = response.json()
        if isinstance(payload, list):
            payload = payload[0] if payload else None
        if not payload:
            return None
        return parse_market(payload)

    def search(self, query: str, limit: int = 20) -> list[Market]:
        """Search markets by free-text query."""
        response = self.session.get(f"{self.host}/markets", params={"limit": limit, "search": query})
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else payload
        return [parse_market(item) for item in (data or [])]


__all__ = ["GammaClient"]
