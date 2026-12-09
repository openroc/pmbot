"""CLOB client: payload parsing and endpoint behaviour."""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from pmbot.clients.clob import PolymarketCLOBClient, parse_book, parse_market
from pmbot.errors import AuthError
from pmbot.http import ResilientSession


class FakeHTTP:
    """Minimal stand-in for ResilientSession."""

    def __init__(self, responses):
        self.responses = responses
        self.calls: list[tuple[str, str, object]] = []

    def get(self, url, params=None, **kwargs):
        self.calls.append(("GET", url, params))
        return _Resp(self.responses[url])

    def post(self, url, json=None, **kwargs):
        self.calls.append(("POST", url, json))
        return _Resp(self.responses[url])


class _Resp:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200
        self.text = json.dumps(payload)
        self.headers: dict[str, str] = {}
        self.elapsed_s = 0.01

    def json(self):
        return self._payload


def test_parse_book_sorts_sides_deterministically():
    payload = {
        "asset_id": "TOK",
        "bids": [{"price": "0.40", "size": "10"}, {"price": "0.49", "size": "20"}],
        "asks": [{"price": "0.55", "size": "5"}, {"price": "0.51", "size": "7"}],
    }
    book = parse_book(payload)
    assert book.best_bid == Decimal("0.49")
    assert book.best_ask == Decimal("0.51")
    assert book.mid == Decimal("0.50")
    assert book.spread == Decimal("0.02")
    assert book.bid_depth() == Decimal("30")


def test_parse_market_extracts_tokens():
    payload = {
        "condition_id": "0xabc",
        "question": "Will it rain?",
        "market_slug": "will-it-rain",
        "tokens": [{"token_id": "YES", "outcome": "Yes"}, {"token_id": "NO", "outcome": "No"}],
        "closed": False,
        "active": True,
    }
    market = parse_market(payload)
    assert market.market_id == "0xabc"
    assert market.yes is not None and market.yes.token_id == "YES"
    assert market.no is not None and market.no.token_id == "NO"


def test_get_book_calls_the_right_endpoint():
    http = FakeHTTP({"https://clob.test/book": {"asset_id": "TOK", "bids": [], "asks": []}})
    client = PolymarketCLOBClient("https://clob.test", http)
    book = client.get_book("TOK")
    assert book.token_id == "TOK"
    assert http.calls[0][0] == "GET"
    assert http.calls[0][2] == {"token_id": "TOK"}


def test_get_books_posts_batch_request():
    http = FakeHTTP(
        {
            "https://clob.test/books": [
                {"asset_id": "A", "bids": [{"price": "0.4", "size": "1"}], "asks": []},
                {"asset_id": "B", "bids": [], "asks": [{"price": "0.6", "size": "1"}]},
            ]
        }
    )
    client = PolymarketCLOBClient("https://clob.test", http)
    books = client.get_books(["A", "B"])
    assert set(books) == {"A", "B"}
    assert http.calls[0][0] == "POST"


def test_list_markets_returns_markets_and_cursor():
    http = FakeHTTP(
        {
            "https://clob.test/markets": {
                "data": [{"condition_id": "c1", "question": "q", "tokens": []}],
                "next_cursor": "cursor2",
            }
        }
    )
    client = PolymarketCLOBClient("https://clob.test", http)
    markets, cursor = client.list_markets(limit=1)
    assert len(markets) == 1
    assert cursor == "cursor2"


def test_live_operations_require_credentials():
    http = FakeHTTP({})
    client = PolymarketCLOBClient("https://clob.test", http)
    with pytest.raises(AuthError):
        client.place_order(object())  # type: ignore[arg-type]
    with pytest.raises(AuthError):
        client.get_orders()
