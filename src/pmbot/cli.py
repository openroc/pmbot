"""Command-line interface.

Commands
--------
``doctor``     check the environment, credentials and connectivity
``markets``    list markets from the CLOB (or Gamma)
``book``       print the order book of a token
``simulate``   run a reproducible simulation over synthetic market data
``backtest``   replay recorded market data from the recorder database
``paper``      paper-trade against live market data
``live``       live trade (requires credentials and an explicit confirmation)
"""
from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Sequence

from .config import Settings
from .errors import PMBotError
from .logging_setup import configure_logging, get_logger
from .simulation.backtest import BacktestEngine
from .simulation.synthetic import SCENARIOS, SyntheticConfig, SyntheticMarketGenerator, scenario_config
from .strategy.strategies import create_strategy

logger = get_logger("cli")


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, default=str))


def _settings(args: argparse.Namespace) -> Settings:
    settings = Settings.load(getattr(args, "config", None))
    if getattr(args, "mode", None):
        settings.mode = args.mode
    if getattr(args, "bankroll", None):
        settings.risk.bankroll = float(args.bankroll)
    return settings.validate()


def _bankroll(args: argparse.Namespace, settings: Settings) -> float:
    """Starting equity for a simulation.

    ``--bankroll`` is a global option, so it is optional on the namespace.
    """
    return getattr(args, "bankroll", None) or settings.risk.bankroll


def _session(settings: Settings) -> "ResilientSession":
    """Build an HTTP session that honours the configured transport settings.

    The backoff and circuit-breaker parameters used to be silently dropped
    here, so ``pmbot markets`` / ``pmbot book`` retried with the library
    defaults instead of the ones the operator configured.
    """
    from .http import ResilientSession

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


def _configure_logging(args: argparse.Namespace) -> None:
    """Apply the configured log level, file and format to the CLI.

    The CLI used to hard-code ``INFO`` without a log file, which made the
    ``monitoring.log_level`` / ``log_file`` / ``json_logs`` settings apply to
    the bot only and not to the command-line tools.
    """
    try:
        settings = Settings.load(getattr(args, "config", None))
    except PMBotError as exc:
        # The command itself reports the broken configuration; logging must
        # still work so that the failure is visible.
        configure_logging(level="INFO")
        logger.warning("logging configuration not applied: %s", exc)
        return
    monitoring = settings.monitoring
    configure_logging(
        level=monitoring.log_level,
        log_file=monitoring.log_file,
        json_logs=monitoring.json_logs,
    )


# -- commands ---------------------------------------------------------------
def cmd_doctor(args: argparse.Namespace) -> int:
    from .app import doctor

    settings = _settings(args)
    report = doctor(settings, check_network=not args.offline)
    _print_json(report)
    # --offline only skips the connectivity check; a failed check still has
    # to produce a non-zero exit code.
    return 0 if report["ok"] else 1


def cmd_markets(args: argparse.Namespace) -> int:
    from .clients.clob import PolymarketCLOBClient

    settings = _settings(args)
    session = _session(settings)
    client = PolymarketCLOBClient(settings.network.clob_host, session)
    markets, _cursor = client.list_markets(limit=args.limit)
    payload = [
        {
            "market_id": m.market_id,
            "question": m.question,
            "slug": m.slug,
            "active": m.active,
            "closed": m.closed,
            "tokens": [{"token_id": t.token_id, "outcome": t.outcome} for t in m.tokens],
        }
        for m in markets
    ]
    _print_json(payload)
    return 0


def cmd_book(args: argparse.Namespace) -> int:
    from .clients.clob import PolymarketCLOBClient

    settings = _settings(args)
    session = _session(settings)
    client = PolymarketCLOBClient(settings.network.clob_host, session)
    book = client.get_book(args.token)
    _print_json(
        {
            "token_id": book.token_id,
            "mid": str(book.mid) if book.mid is not None else None,
            "spread": str(book.spread) if book.spread is not None else None,
            "imbalance": book.imbalance(),
            "bids": [{"price": str(l.price), "size": str(l.size)} for l in book.bids[:10]],
            "asks": [{"price": str(l.price), "size": str(l.size)} for l in book.asks[:10]],
        }
    )
    return 0


def cmd_simulate(args: argparse.Namespace) -> int:
    settings = _settings(args)
    if args.scenario in SCENARIOS:
        config = scenario_config(args.scenario, seed=args.seed, steps=args.steps)
    else:
        config = SyntheticConfig(seed=args.seed, steps=args.steps)
    market = SyntheticMarketGenerator(config).generate()
    strategy = create_strategy(args.strategy, json.loads(args.params) if args.params else {})
    engine = BacktestEngine(
        settings,
        strategy,
        seed=args.seed,
        rejection_rate=args.rejection_rate,
        fill_ratio=args.fill_ratio,
        start_equity=_bankroll(args, settings),
    )
    result = engine.run(market.books)
    summary = result.summary()
    summary["scenario"] = args.scenario
    summary["events"] = len(market.events)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
        print(f"wrote {args.out}")
    _print_json(summary)
    return 0


def cmd_backtest(args: argparse.Namespace) -> int:
    from .marketdata.recorder import MarketDataRecorder

    settings = _settings(args)
    recorder = MarketDataRecorder(args.db)
    books = list(recorder.iter_snapshots(args.token))
    if not books:
        print("no recorded snapshots found", file=sys.stderr)
        return 2
    strategy = create_strategy(args.strategy, json.loads(args.params) if args.params else {})
    engine = BacktestEngine(settings, strategy, seed=args.seed, start_equity=_bankroll(args, settings))
    result = engine.run(books)
    _print_json(result.summary())
    return 0


def cmd_paper(args: argparse.Namespace) -> int:
    from .app import build_app

    settings = _settings(args)
    settings.mode = "paper"
    app = build_app(settings)
    status = app.run(duration_s=args.duration, max_iterations=args.iterations)
    _print_json(status.__dict__)
    return 0


def cmd_live(args: argparse.Namespace) -> int:
    from .app import build_app

    settings = _settings(args)
    settings.mode = "live"
    if not args.yes:
        print(
            "Live trading moves real money. Re-run with --yes to confirm, after a successful "
            "paper-trading run. See docs/OPERATIONS.md.",
            file=sys.stderr,
        )
        return 3
    app = build_app(settings)
    status = app.run(duration_s=args.duration, max_iterations=args.iterations)
    _print_json(status.__dict__)
    return 0


def _global_options() -> argparse.ArgumentParser:
    """Parser holding the options that apply to every command.

    The same options are attached to the top-level parser and to every
    subcommand, so ``pmbot --config x paper`` and ``pmbot paper --config x``
    both work.  The defaults are ``SUPPRESS`` so that a value given before the
    subcommand is not overwritten by the subcommand parser, and so that an
    option that was never given is simply absent from the namespace.
    """
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="path to the YAML configuration file",
    )
    common.add_argument(
        "--mode",
        default=argparse.SUPPRESS,
        choices=["paper", "live", "simulation", "backtest"],
    )
    common.add_argument("--bankroll", type=float, default=argparse.SUPPRESS)
    return common


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pmbot", description="Polymarket automated trading system")
    parser.add_argument("--config", default=argparse.SUPPRESS, help="path to the YAML configuration file")
    parser.add_argument(
        "--mode",
        default=argparse.SUPPRESS,
        choices=["paper", "live", "simulation", "backtest"],
    )
    parser.add_argument("--bankroll", type=float, default=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)

    p_doctor = sub.add_parser("doctor", parents=[_global_options()], help="check environment and connectivity")
    p_doctor.add_argument("--offline", action="store_true", help="skip the network check")
    p_doctor.set_defaults(func=cmd_doctor)

    p_markets = sub.add_parser("markets", parents=[_global_options()], help="list markets")
    p_markets.add_argument("--limit", type=int, default=20)
    p_markets.set_defaults(func=cmd_markets)

    p_book = sub.add_parser("book", parents=[_global_options()], help="print an order book")
    p_book.add_argument("--token", required=True)
    p_book.set_defaults(func=cmd_book)

    p_sim = sub.add_parser("simulate", parents=[_global_options()], help="run a simulation over synthetic data")
    p_sim.add_argument("--scenario", default="calm", choices=sorted(SCENARIOS) + ["custom"])
    p_sim.add_argument("--seed", type=int, default=42)
    p_sim.add_argument("--steps", type=int, default=500)
    p_sim.add_argument("--strategy", default="order_book_imbalance")
    p_sim.add_argument("--params", default="", help="JSON object of strategy parameters")
    p_sim.add_argument("--rejection-rate", type=float, default=0.0)
    p_sim.add_argument("--fill-ratio", type=float, default=1.0)
    p_sim.add_argument("--out", help="write the summary as JSON to this path")
    p_sim.set_defaults(func=cmd_simulate)

    p_bt = sub.add_parser("backtest", parents=[_global_options()], help="replay recorded market data")
    p_bt.add_argument("--db", required=True)
    p_bt.add_argument("--token")
    p_bt.add_argument("--seed", type=int, default=7)
    p_bt.add_argument("--strategy", default="order_book_imbalance")
    p_bt.add_argument("--params", default="")
    p_bt.set_defaults(func=cmd_backtest)

    p_paper = sub.add_parser("paper", parents=[_global_options()], help="paper trade against live market data")
    p_paper.add_argument("--duration", type=float, default=300.0)
    p_paper.add_argument("--iterations", type=int)
    p_paper.set_defaults(func=cmd_paper)

    p_live = sub.add_parser("live", parents=[_global_options()], help="live trade (real money)")
    p_live.add_argument("--duration", type=float, default=3600.0)
    p_live.add_argument("--iterations", type=int)
    p_live.add_argument("--yes", action="store_true", help="confirm live trading")
    p_live.set_defaults(func=cmd_live)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args)
    try:
        return int(args.func(args))
    except PMBotError as exc:
        logger.error("%s", exc)
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - report, do not dump a traceback
        logger.exception("unexpected failure in %s", getattr(args, "command", "?"))
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
