"""Market-data collection.

Polls the CLOB for order books of the subscribed tokens, keeps the latest
snapshot plus a short in-memory history per token, and tracks how fresh that
data is.

Two different clocks are involved and they must not be mixed up:

* the **exchange clock** stamps a book with the moment it last *changed*.  It
  describes the *market* ("nobody traded for ten minutes"), but it is written
  by a clock we do not control, and the machine's own clock may drift
  relative to it.  Judging our own data with it is what used to break the
  staleness protection: a clock that runs behind clamps every age to zero
  (the protection silently disappears), a clock that runs ahead marks every
  token as stale (the bot stops trading).
* the **local clock** says how long ago *we* received the snapshot.  It is
  the only sound basis for "is our data current?".

Freshness is therefore judged locally (:meth:`MarketDataCollector.age_seconds`),
while "the market has not moved" is tracked by comparing consecutive
snapshots (:meth:`MarketDataCollector.change_age_seconds`) and seeded from the
exchange timestamp when a token is seen for the first time.  The exchange
clock offset is estimated from observed changes, so even the seeded ages stay
correct when the clocks disagree.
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

#: How far the exchange clock may differ from the local one before an
#: offset sample is rejected (6 hours).  Anything outside that window is a
#: broken payload, not a clock drift.
MAX_CLOCK_OFFSET_MS = 6 * 3600 * 1000


def _fingerprint(book: OrderBook) -> tuple:
    """Content of a book, used to detect that it actually changed."""
    return (
        tuple((lvl.price, lvl.size) for lvl in book.bids),
        tuple((lvl.price, lvl.size) for lvl in book.asks),
    )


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
        # Local (monotonic) time at which a snapshot was received.
        self._received_at: dict[str, float] = {}
        # Local (monotonic) time at which the content of a book last changed.
        self._changed_at: dict[str, float] = {}
        # Content fingerprint of the last snapshot of a token.
        self._fingerprints: dict[str, tuple] = {}
        # Estimated offset of the exchange clock relative to the local one.
        self._clock_offset_ms: float | None = None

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
        """Seconds since the snapshot of a token was received *locally*.

        ``None`` if the token was never seen.  This is the age of *our data*
        and it is measured with the local clock only - the exchange clock
        cannot influence it.
        """
        with self._lock:
            arrived = self._received_at.get(token_id)
        if arrived is None:
            return None
        return max(0.0, time.monotonic() - arrived)

    def change_age_seconds(self, token_id: str) -> float | None:
        """Seconds since the *content* of a book last changed.

        A book whose content does not change is a market that is not moving.
        The age is tracked with the local clock (by comparing consecutive
        snapshots), so it stays correct even when the exchange clock drifts.
        """
        with self._lock:
            changed = self._changed_at.get(token_id)
        if changed is None:
            return None
        return max(0.0, time.monotonic() - changed)

    def exchange_age_seconds(self, token_id: str) -> float | None:
        """Seconds since the exchange says the book last changed.

        The exchange timestamp is corrected by the estimated clock offset, so
        the value is meaningful even when the two clocks disagree.
        """
        book = self.latest(token_id)
        if book is None:
            return None
        return self._exchange_age(book)

    def require_fresh(self, token_id: str, max_age_s: float | None = None) -> OrderBook:
        """Return a book or raise :class:`StaleDataError`.

        "Fresh" means *we* received the snapshot recently - not that the
        exchange says the book changed recently.  A market that nobody trades
        in still delivers perfectly current data.
        """
        book = self.latest(token_id)
        limit = max_age_s if max_age_s is not None else self.settings.market_data.max_staleness_s
        if book is None:
            raise StaleDataError(f"no market data for token {token_id}", age_seconds=None)
        age = self.age_seconds(token_id) or 0.0
        if age > limit:
            raise StaleDataError(
                f"market data for token {token_id} was received {age:.1f}s ago (limit {limit:.1f}s)",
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
        now_mono = time.monotonic()
        with self._lock:
            for token_id, book in received.items():
                # Guard against out-of-order snapshots from the API.
                previous = self._books.get(token_id)
                if previous is not None and book.timestamp < previous.timestamp:
                    continue
                if previous is None or book.timestamp >= previous.timestamp:
                    book.timestamp = book.timestamp or now_ms
                book.received_at_ms = now_ms

                fingerprint = _fingerprint(book)
                known = self._fingerprints.get(token_id)
                if known is None:
                    # First sighting: the exchange timestamp is the only hint
                    # about when the market last moved.  It is corrected by
                    # the clock offset once one could be estimated.
                    self._changed_at[token_id] = now_mono - self._exchange_age(book)
                elif fingerprint != known or book.timestamp > previous.timestamp:
                    # The book really changed - and we know exactly when,
                    # because we saw it change.
                    self._changed_at[token_id] = now_mono
                    self._learn_clock_offset(book.timestamp, now_ms)
                self._fingerprints[token_id] = fingerprint
                self._received_at[token_id] = now_mono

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

    # -- clock handling ----------------------------------------------------
    def _exchange_age(self, book: OrderBook) -> float:
        """Age of a book according to the exchange clock (offset corrected)."""
        offset = self._clock_offset_ms or 0.0
        now_ms = int(time.time() * 1000)
        return max(0.0, (now_ms + offset - book.timestamp) / 1000.0)

    def _learn_clock_offset(self, exchange_ts: int, now_ms: int) -> None:
        """Estimate ``exchange clock - local clock`` from an observed change.

        When a book changes, the exchange timestamp is (almost) the exchange's
        current time, so ``exchange_ts - now_ms`` is a sample of the clock
        offset.  The largest sample seen so far is kept, because the exchange
        timestamp is never in the future of the moment we observed it.
        """
        sample = float(exchange_ts - now_ms)
        if abs(sample) > MAX_CLOCK_OFFSET_MS:
            logger.warning(
                "ignoring an implausible exchange timestamp (offset %.0fs)", sample / 1000.0
            )
            return
        if self._clock_offset_ms is None or sample > self._clock_offset_ms:
            if self._clock_offset_ms is not None and sample != self._clock_offset_ms:
                logger.info(
                    "exchange clock offset changed from %.1fs to %.1fs",
                    self._clock_offset_ms / 1000.0,
                    sample / 1000.0,
                )
            self._clock_offset_ms = sample


__all__ = ["MarketDataCollector", "MAX_CLOCK_OFFSET_MS"]
