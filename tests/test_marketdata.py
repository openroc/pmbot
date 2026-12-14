"""Market-data collection, staleness detection and recording."""
from __future__ import annotations

import time

import pytest

from pmbot.errors import StaleDataError
from pmbot.marketdata.collector import MarketDataCollector
from pmbot.marketdata.recorder import MarketDataRecorder
from pmbot.models import OrderBook

from .conftest import make_book


def collector_for(settings, books=None, **kwargs):
    counter = {"n": 0}

    def fetch(token_ids):
        counter["n"] += 1
        if books is None:
            return {tid: make_book(tid, timestamp=int(time.time() * 1000)) for tid in token_ids}
        return books(token_ids, counter["n"])

    return MarketDataCollector(fetch, ["TOK"], settings, **kwargs), counter


def test_poll_updates_the_cache(settings):
    collector, _counter = collector_for(settings)
    received = collector.poll_once()
    assert "TOK" in received
    assert collector.latest("TOK") is not None
    assert collector.poll_count == 1


def test_require_fresh_raises_for_unknown_token(settings):
    collector, _ = collector_for(settings)
    with pytest.raises(StaleDataError):
        collector.require_fresh("NOPE")


def test_freshness_is_measured_from_the_local_receive_time(settings):
    """A book we just received is fresh - whatever the exchange timestamp says.

    The CLOB stamps a book with the moment it last *changed*, so an old
    timestamp means "the market is quiet", not "our data is broken".  Judging
    freshness with the exchange clock made the bot refuse to trade (and made
    the protection depend on a clock we do not control).
    """
    old = make_book(timestamp=int((time.time() - 60) * 1000))
    collector, _ = collector_for(settings, books=lambda _t, _n: {"TOK": old})
    collector.poll_once()
    assert not collector.is_stale("TOK")
    assert collector.require_fresh("TOK").token_id == "TOK"
    assert collector.age_seconds("TOK") < 1.0


def test_book_becomes_stale_when_the_feed_stops(settings):
    """Once polling stops, our data ages - with the local clock."""
    collector, _ = collector_for(settings)
    collector.poll_once()
    assert not collector.is_stale("TOK")

    # Pretend the snapshot was received a long time ago.
    collector._received_at["TOK"] -= settings.market_data.max_staleness_s + 1.0

    assert collector.is_stale("TOK")
    with pytest.raises(StaleDataError):
        collector.require_fresh("TOK")


def test_out_of_order_snapshots_are_ignored(settings):
    newest = make_book(timestamp=int(time.time() * 1000))
    older = make_book(timestamp=int((time.time() - 10) * 1000))
    state = {"n": 0}

    def fetch(token_ids):
        state["n"] += 1
        return {"TOK": newest if state["n"] == 1 else older}

    collector = MarketDataCollector(fetch, ["TOK"], settings)
    collector.poll_once()
    first = collector.latest("TOK")
    collector.poll_once()
    assert collector.latest("TOK") is first


def test_history_is_bounded(settings):
    settings.market_data.history_window = 3
    collector, _ = collector_for(settings)
    for _ in range(6):
        collector.poll_once()
    assert len(collector.history("TOK")) == 3


def test_recorder_roundtrip(tmp_path, settings):
    recorder = MarketDataRecorder(tmp_path / "md.sqlite")
    book = make_book(timestamp=1234)
    recorder.record_snapshot(book)
    recorder.record_snapshot(make_book(timestamp=1235))
    books = list(recorder.iter_snapshots("TOK"))
    assert len(books) == 2
    assert books[0].timestamp == 1234
    assert books[0].best_bid == book.best_bid
    assert recorder.count("snapshots") == 2
    recorder.close()
