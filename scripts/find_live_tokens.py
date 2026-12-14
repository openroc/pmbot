"""Find Polymarket tokens that still have a live order book.

Markets end and their order books disappear, but a configuration file keeps
pointing at the old token ids.  The bot then polls forever without ever
receiving a book - it looks like a frozen process, but nothing is wrong with
the code.

This script answers the question "which tokens may I trade right now?":

1. it asks Gamma for the most active open markets (24 h volume),
2. it fetches the CLOB books for their outcome tokens in one batch,
3. it keeps the tokens whose book actually exists and is tradable
   (spread within ``max_spread``, enough depth, both sides present),
4. it prints a ready-to-paste ``token_ids`` block.

The Gamma metadata is only a candidate list - the CLOB book is the only
authority on whether a market can still be traded.

Usage::

    .\\.venv\\Scripts\\python.exe scripts\\find_live_tokens.py
    .\\.venv\\Scripts\\python.exe scripts\\find_live_tokens.py --limit 40 --top 4
    .\\.venv\\Scripts\\python.exe scripts\\find_live_tokens.py --yaml

The proxy and other network settings are taken from the configuration file
(``--config``, default ``config/config.local.yaml``), so it uses the same
transport as the bot itself.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from pmbot.clients.clob import PolymarketCLOBClient  # noqa: E402
from pmbot.clients.gamma import GammaClient  # noqa: E402
from pmbot.config import Settings  # noqa: E402
from pmbot.http import ResilientSession  # noqa: E402
from pmbot.models import Market, OrderBook  # noqa: E402

DEFAULT_CONFIG_CANDIDATES = ("config/config.local.yaml", "config/config.yaml")


@dataclass
class Candidate:
    """A token whose order book exists and is tradable."""

    token_id: str
    outcome: str
    question: str
    market_id: str
    slug: str = ""
    volume24hr: float = 0.0
    liquidity: float = 0.0
    best_bid: Decimal | None = None
    best_ask: Decimal | None = None
    mid: Decimal | None = None
    spread: Decimal | None = None
    bid_depth: Decimal = Decimal(0)
    ask_depth: Decimal = Decimal(0)
    imbalance: float = 0.0

    @property
    def depth(self) -> Decimal:
        return min(self.bid_depth, self.ask_depth)

    def as_dict(self) -> dict[str, Any]:
        return {
            "token_id": self.token_id,
            "outcome": self.outcome,
            "question": self.question,
            "market_id": self.market_id,
            "slug": self.slug,
            "volume24hr": round(self.volume24hr, 2),
            "liquidity": round(self.liquidity, 2),
            "best_bid": str(self.best_bid) if self.best_bid is not None else None,
            "best_ask": str(self.best_ask) if self.best_ask is not None else None,
            "mid": str(self.mid) if self.mid is not None else None,
            "spread": str(self.spread) if self.spread is not None else None,
            "depth": str(self.depth),
            "imbalance": round(self.imbalance, 4),
        }


@dataclass
class Rejection:
    """Why a candidate token was dropped."""

    token_id: str
    outcome: str
    question: str
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "token_id": self.token_id,
            "outcome": self.outcome,
            "question": self.question,
            "reason": self.reason,
        }


@dataclass
class ScanResult:
    """Everything the scan found - accepted tokens and the rejections."""

    candidates: list[Candidate] = field(default_factory=list)
    rejected: list[Rejection] = field(default_factory=list)
    markets_scanned: int = 0
    tokens_seen: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "markets_scanned": self.markets_scanned,
            "tokens_seen": self.tokens_seen,
            "candidates": [c.as_dict() for c in self.candidates],
            "rejected": [r.as_dict() for r in self.rejected],
        }


# -- pure helpers (unit-testable without network) ----------------------------
def extract_tokens(market: Market) -> list[tuple[str, str]]:
    """Return ``(token_id, outcome)`` pairs for a market.

    The CLOB market payload carries ``tokens``; the Gamma payload carries
    ``clobTokenIds`` and ``outcomes`` as JSON encoded strings.  Both shapes are
    supported so the script works with either API.
    """
    pairs: list[tuple[str, str]] = []
    for token in market.tokens:
        if token.token_id:
            pairs.append((token.token_id, token.outcome))
    if pairs:
        return pairs

    raw = market.raw or {}
    token_ids = raw.get("clobTokenIds")
    outcomes = raw.get("outcomes")
    if isinstance(token_ids, str):
        try:
            token_ids = json.loads(token_ids)
        except json.JSONDecodeError:
            token_ids = []
    if isinstance(outcomes, str):
        try:
            outcomes = json.loads(outcomes)
        except json.JSONDecodeError:
            outcomes = []
    token_ids = list(token_ids or [])
    outcomes = list(outcomes or [])
    for index, token_id in enumerate(token_ids):
        if not token_id:
            continue
        outcome = str(outcomes[index]) if index < len(outcomes) else ""
        pairs.append((str(token_id), outcome))
    return pairs


def book_is_tradable(book: OrderBook) -> tuple[bool, str]:
    """Check that a book has both sides and something to trade."""
    if book.is_empty:
        return False, "empty book (no bid or no ask side)"
    if book.mid is None:
        return False, "no midpoint"
    return True, ""


def evaluate_token(
    market: Market,
    token_id: str,
    outcome: str,
    book: OrderBook,
    *,
    max_spread: float,
    min_depth: float,
    levels: int = 5,
) -> tuple[Candidate | None, str]:
    """Turn a market/token/book triple into a candidate (or a rejection)."""
    question = market.question
    if not book or book.is_empty:
        return None, "no order book (market probably ended)"
    spread = book.spread
    bid_depth = book.bid_depth(levels)
    ask_depth = book.ask_depth(levels)
    depth = min(bid_depth, ask_depth)
    if spread is None:
        return None, "no spread (missing bid or ask side)"
    if float(spread) > max_spread:
        return None, f"spread {spread} > max_spread {max_spread}"
    if float(depth) < min_depth:
        return None, f"depth {depth} < min_depth {min_depth}"
    candidate = Candidate(
        token_id=token_id,
        outcome=outcome,
        question=question,
        market_id=market.market_id,
        slug=market.slug,
        volume24hr=float((market.raw or {}).get("volume24hr") or market.volume or 0.0),
        liquidity=float(market.liquidity or 0.0),
        best_bid=book.best_bid,
        best_ask=book.best_ask,
        mid=book.mid,
        spread=spread,
        bid_depth=bid_depth,
        ask_depth=ask_depth,
        imbalance=book.imbalance(levels),
    )
    return candidate, ""


def scan(
    markets: Iterable[Market],
    books: dict[str, OrderBook],
    *,
    max_spread: float,
    min_depth: float,
) -> ScanResult:
    """Evaluate every token of every market against the tradability filters."""
    result = ScanResult()
    for market in markets:
        result.markets_scanned += 1
        for token_id, outcome in extract_tokens(market):
            result.tokens_seen += 1
            book = books.get(token_id)
            if book is None:
                result.rejected.append(
                    Rejection(token_id, outcome, market.question, "no order book (market probably ended)")
                )
                continue
            candidate, reason = evaluate_token(
                market, token_id, outcome, book, max_spread=max_spread, min_depth=min_depth
            )
            if candidate is None:
                result.rejected.append(Rejection(token_id, outcome, market.question, reason))
            else:
                result.candidates.append(candidate)
    result.candidates.sort(key=lambda c: (c.volume24hr, c.depth), reverse=True)
    return result


def render_yaml(candidates: list[Candidate]) -> str:
    """Render a paste-ready ``token_ids`` block."""
    lines = ["token_ids:"]
    for candidate in candidates:
        lines.append(f'  - "{candidate.token_id}"  # {candidate.outcome} - {candidate.question[:70]}')
    return "\n".join(lines)


def render_table(candidates: list[Candidate]) -> str:
    """Render a human-readable table."""
    if not candidates:
        return "no tradable token found"
    header = f"{'token (first 12)':<14} {'out':<5} {'bid':>6} {'ask':>6} {'spread':>7} {'depth':>10} {'imb':>6}  question"
    rows = [header, "-" * len(header)]
    for candidate in candidates:
        rows.append(
            f"{candidate.token_id[:12]:<14} "
            f"{candidate.outcome[:4]:<5} "
            f"{candidate.best_bid if candidate.best_bid is not None else '-':>6} "
            f"{candidate.best_ask if candidate.best_ask is not None else '-':>6} "
            f"{candidate.spread if candidate.spread is not None else '-':>7} "
            f"{candidate.depth:>10} "
            f"{candidate.imbalance:>6.2f}  "
            f"{candidate.question[:50]}"
        )
    return "\n".join(rows)


# -- CLI ---------------------------------------------------------------------
def _default_config() -> str | None:
    for candidate in DEFAULT_CONFIG_CANDIDATES:
        if (ROOT / candidate).exists():
            return str(ROOT / candidate)
    return None


def build_session(settings: Settings) -> ResilientSession:
    return ResilientSession(
        timeout_s=settings.network.request_timeout_s,
        max_retries=settings.network.max_retries,
        backoff_base_s=settings.network.backoff_base_s,
        backoff_max_s=settings.network.backoff_max_s,
        rate_limit_per_s=settings.network.rate_limit_per_s,
        circuit_failure_threshold=settings.network.circuit_failure_threshold,
        circuit_reset_s=settings.network.circuit_reset_s,
        proxy=settings.network.proxy,
        user_agent=settings.network.user_agent,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Find Polymarket tokens that still have a live order book",
    )
    parser.add_argument("--config", default=None, help="configuration file (default: config/config.local.yaml)")
    parser.add_argument("--limit", type=int, default=20, help="how many open markets to scan")
    parser.add_argument("--top", type=int, default=4, help="how many tokens to report")
    parser.add_argument("--min-volume", type=float, default=0.0, help="minimum 24h volume of a market")
    parser.add_argument("--max-spread", type=float, default=None, help="maximum spread (default: strategy.max_spread)")
    parser.add_argument("--min-depth", type=float, default=None, help="minimum depth (default: strategy.min_depth)")
    parser.add_argument("--levels", type=int, default=5, help="how many book levels to consider")
    parser.add_argument("--yaml", action="store_true", help="print a paste-ready token_ids block")
    parser.add_argument("--json", action="store_true", help="print the full result as JSON")
    args = parser.parse_args(argv)

    config_path = args.config or _default_config()
    if config_path is None:
        print("no configuration file found - create config/config.local.yaml first", file=sys.stderr)
        return 1
    settings = Settings.load(config_path)

    max_spread = args.max_spread
    if max_spread is None:
        max_spread = float(settings.strategy.params.get("max_spread", 0.05))
    min_depth = args.min_depth
    if min_depth is None:
        min_depth = float(settings.strategy.params.get("min_depth", 50.0))

    session = build_session(settings)
    gamma = GammaClient(settings.network.gamma_host, session)
    clob = PolymarketCLOBClient(settings.network.clob_host, session)
    try:
        markets = gamma.list_markets(
            limit=args.limit,
            closed=False,
            order="volume24hr",
            ascending="false",
        )
        markets = [
            m
            for m in markets
            if float((m.raw or {}).get("volume24hr") or m.volume or 0.0) >= args.min_volume
        ]
        token_pairs: list[tuple[str, str, Market]] = []
        token_ids: list[str] = []
        for market in markets:
            for token_id, outcome in extract_tokens(market):
                token_pairs.append((token_id, outcome, market))
                token_ids.append(token_id)
        books = clob.get_books(token_ids) if token_ids else {}
    finally:
        session.close()

    by_token = {tid: (outcome, market) for tid, outcome, market in token_pairs}
    result = scan(markets, books, max_spread=max_spread, min_depth=min_depth)
    # keep the outcome names in the rejections as well
    for rejection in result.rejected:
        if not rejection.outcome and rejection.token_id in by_token:
            rejection.outcome = by_token[rejection.token_id][0]

    if args.json:
        print(json.dumps(result.as_dict(), indent=2))
        return 0

    print(f"scanned {result.markets_scanned} market(s), {result.tokens_seen} token(s); "
          f"{len(result.candidates)} tradable, {len(result.rejected)} rejected")
    print()
    print(render_table(result.candidates[: args.top]))
    if args.yaml and result.candidates:
        print()
        print(render_yaml(result.candidates[: args.top]))
    if result.rejected:
        print()
        print("rejected (first 10):")
        for rejection in result.rejected[:10]:
            print(f"  {rejection.token_id[:12]}  {rejection.outcome[:4]:<5} {rejection.reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
