"""SQLite recorder for market data.

Snapshots are stored as JSON blobs (compact, append-only).  The recorder is
optional - it is disabled by ``market_data.record: false`` - and is used to
replay real data through the simulator later.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Iterable, Iterator

from ..logging_setup import get_logger
from ..models import Fill, OrderBook

logger = get_logger("recorder")

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_id TEXT NOT NULL,
    ts INTEGER NOT NULL,
    bids TEXT NOT NULL,
    asks TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_snapshots_token_ts ON snapshots(token_id, ts);

CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_order_id TEXT NOT NULL,
    token_id TEXT NOT NULL,
    side TEXT NOT NULL,
    price TEXT NOT NULL,
    size TEXT NOT NULL,
    fee TEXT NOT NULL DEFAULT '0',
    ts INTEGER NOT NULL,
    venue TEXT NOT NULL DEFAULT 'paper'
);
CREATE INDEX IF NOT EXISTS idx_fills_ts ON fills(ts);
"""


class MarketDataRecorder:
    """Append-only market-data / trade recorder backed by SQLite."""

    def __init__(self, db_path: str | Path) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        # WAL + synchronous=NORMAL: commits do not fsync the whole database.
        # The default (FULL) cost ~190 ms per snapshot on this machine, which
        # is more than a tenth of the polling interval and slowed every paper
        # run down; NORMAL still protects the database against corruption and
        # only risks losing the very last transactions on a power loss.
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    # -- writes ------------------------------------------------------------
    def record_snapshot(self, book: OrderBook) -> None:
        bids = json.dumps([[str(lvl.price), str(lvl.size)] for lvl in book.bids])
        asks = json.dumps([[str(lvl.price), str(lvl.size)] for lvl in book.asks])
        with self._lock:
            self._conn.execute(
                "INSERT INTO snapshots (token_id, ts, bids, asks) VALUES (?, ?, ?, ?)",
                (book.token_id, book.timestamp, bids, asks),
            )
            self._conn.commit()

    def record_fill(self, fill: Fill) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO fills (client_order_id, token_id, side, price, size, fee, ts, venue)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    fill.order_client_id,
                    fill.token_id,
                    fill.side.value,
                    str(fill.price),
                    str(fill.size),
                    str(fill.fee),
                    fill.timestamp,
                    fill.venue,
                ),
            )
            self._conn.commit()

    # -- reads -------------------------------------------------------------
    def iter_snapshots(self, token_id: str | None = None) -> Iterator[OrderBook]:
        query = "SELECT token_id, ts, bids, asks FROM snapshots"
        params: tuple = ()
        if token_id:
            query += " WHERE token_id = ?"
            params = (token_id,)
        query += " ORDER BY ts ASC"
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        for tid, ts, bids, asks in rows:
            book = OrderBook(token_id=tid, timestamp=int(ts))
            book.bids = _levels(bids)
            book.asks = _levels(asks)
            yield book

    def iter_fills(self) -> Iterator[Fill]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT client_order_id, token_id, side, price, size, fee, ts, venue FROM fills ORDER BY ts ASC"
            ).fetchall()
        for cid, tid, side, price, size, fee, ts, venue in rows:
            yield Fill(
                order_client_id=cid,
                token_id=tid,
                side=_side(side),
                price=_dec(price),
                size=_dec(size),
                fee=_dec(fee),
                timestamp=int(ts),
                venue=venue,
            )

    def count(self, table: str = "snapshots") -> int:
        with self._lock:
            row = self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        return int(row[0]) if row else 0

    def prune(self, older_than_ts: int) -> int:
        with self._lock:
            cursor = self._conn.execute("DELETE FROM snapshots WHERE ts < ?", (older_than_ts,))
            self._conn.commit()
            return cursor.rowcount

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _levels(raw: str) -> list:
    from decimal import Decimal

    from ..models import BookLevel

    return [BookLevel(price=Decimal(p), size=Decimal(s)) for p, s in json.loads(raw)]


def _dec(value: str):
    from decimal import Decimal

    return Decimal(value)


def _side(value: str):
    from ..models import Side

    return Side.parse(value)


__all__ = ["MarketDataRecorder"]
