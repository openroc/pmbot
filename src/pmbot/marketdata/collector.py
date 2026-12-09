"""Market-data collection.

Polls the CLOB for order books of the subscribed tokens, keeps the latest
snapshot plus a short in-memory history per token, and enforces freshness so
that a strategy can never trade on stale data.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable, Iterable

from ..config import Settings
from ..errors import StaleDataError
from ..logging_setup import get_logger
from ..models import OrderBook

logger = get_logger("marketdata")

BookCallback = Callable[[OrderBook], None]


class MarketDataCollector:
    """Keeps a fresh view of the order books of a set of tokens."""

    def __init__(
        self,
        fetch_books: Callable[[list[str]], dict[str, OrderBook]],
        token_ids: Iterable[str],
        settings: Settings,
        *,
        recorder: object | None = None,
        on_book: BookCallback | None = None,
    ) -> None:
        self._fetch_books = fetch_books
        self.token_ids = list(token_ids)
        self.settings = settings
        self.recorder = recorder
        self.on_book = on_book
        self._books: dict[str, OrderBook] = {}
        self._history: dict[str, deque[OrderBook]] = {
            tid: deque(maxlen=settings.market_data.history_window) for tid in self.token_ids
        }
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self.poll_count = 0
        self.error_count = 0
        self.last_error: Exception | None = None

    # -- data access -------------------------------------------------------
    def latest(self, token_id: str) -> OrderBook | None:
        with self._lock:
            return self._books.get(token_id)

    def latest_all(self) -> dict[str, OrderBook]:
        with self._lock:
            return dict(self._books)

    def history(self, token_id: str) -> list[OrderBook]:
        with self._lock:
            return list(self._history.get(token_id, ()))

    def age_seconds(self, token_id: str) -> float | None:
        """Age of the newest snapshot for a token, or ``None`` if never seen."""
        book = self.latest(token_id)
        if book is None:
            return None
        return max(0.0, (time.time() * 1000 - book.timestamp) / 1000.0)

    def require_fresh(self, token_id: str, max_age_s: float | None = None) -> OrderBook:
        """Return a fresh book or raise :class:`StaleDataError`."""
        book = self.latest(token_id)
        limit = max_age_s if max_age_s is not None else self.settings.market_data.max_staleness_s
        if book is None:
            raise StaleDataError(f"no market data for token {token_id}", age_seconds=None)
        age = self.age_seconds(token_id) or 0.0
        if age > limit:
            raise StaleDataError(
                f"market data for token {token_id} is {age:.1f}s old (limit {limit:.1f}s)",
                age_seconds=age,
            )
        return book

    def is_stale(self, token_id: str, max_age_s: float | None = None) -> bool:
        try:
            self.require_fresh(token_id, max_age_s)
            return False
        except StaleDataError:
            return True

    # -- polling -----------------------------------------------------------
    def poll_once(self) -> dict[str, OrderBook]:
        """Fetch all books once and update the cache. Raises on transport errors."""
        books = self._fetch_books(list(self.token_ids))
        received = {tid: book for tid, book in books.items() if book is not None}
        now_ms = int(time.time() * 1000)
        with self._lock:
            for token_id, book in received.items():
                # Guard against out-of-order snapshots from the API.
                previous = self._books.get(token_id)
                if previous is not None and book.timestamp < previous.timestamp:
                    continue
                if previous is None or book.timestamp >= previous.timestamp:
                    book.timestamp = book.timestamp or now_ms
                self._books[token_id] = book
                history = self._history.setdefault(
                    token_id, deque(maxlen=self.settings.market_data.history_window)
                )
                history.append(book)
                self.poll_count += 1
                if self.recorder is not None:
                    self.recorder.record_snapshot(book)  # type: ignore[attr-defined]
        for book in received.values():
            if self.on_book is not None:
                try:
                    self.on_book(book)
                except Exception:  # pragma: no cover - callback isolation
                    logger.exception("on_book callback failed")
        return received

    def run(self, stop_event: threading.Event | None = None, max_iterations: int | None = None) -> None:
        """Poll in a loop until stopped."""
        stop = stop_event or self._stop
        iterations = 0
        while not stop.is_set():
            try:
                self.poll_once()
                self.error_count = 0
            except Exception as exc:  # network hiccups must not kill the loop
                self.error_count += 1
                self.last_error = exc
                logger.warning("market data poll failed (%d): %s", self.error_count, exc)
            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                break
            stop.wait(self.settings.market_data.poll_interval_s)
        logger.info("market data collector stopped after %d polls", iterations)

    def stop(self) -> None:
        self._stop.set()


__all__ = ["MarketDataCollector"]
