# pmbot — automated trading system for Polymarket

`pmbot` is a modular, risk-first Python trading system for Polymarket's Central Limit
Order Book (CLOB). It collects live market data, turns it into signals, sizes and
filters every order through a two-layer risk system, and executes against either a
simulated venue (paper/simulation) or the real exchange (live).

The design goal is not maximum aggression — it is **fail-closed behaviour**: every
order that cannot be proven safe is rejected with a named rule instead of being
silently resized, and every rejection is logged and counted.

---

## What it does

| Requirement | Where it lives |
| --- | --- |
| CLOB / Gamma API integration, order books, liquidity, market info | `src/pmbot/clients/`, `src/pmbot/http.py` |
| Automated order placement, cancellation, execution monitoring | `src/pmbot/execution/` |
| API errors, network interruptions, execution failures | `src/pmbot/http.py` (retries + circuit breaker), `src/pmbot/execution/engine.py` |
| Python trading algorithms | `src/pmbot/strategy/` |
| Modular, documented codebase | package layout below; every module has a docstring |
| Reliable strategy ↔ execution communication | `Signal` → `ExecutionEngine.execute()` → `ExecutionResult` |
| Position sizing & capital allocation | `src/pmbot/risk/manager.py` (`size_order`) |
| Max exposure / loss limits | `src/pmbot/risk/manager.py` (`check_limits`, `evaluate`) |
| Duplicate-order & unintended-trade prevention | `src/pmbot/risk/guards.py` (kill switch, duplicate window, idempotency keys) |
| Safeguards for unexpected market conditions | stale-data check, spread/depth filters, stop-loss, circuit breaker, kill switch |
| Reproducible synthetic simulations | `src/pmbot/simulation/` |
| Independently verifiable test results | `tests/` (250 tests), `scripts/verify.py`, `artifacts/` |
| Installation & configuration guide | `docs/INSTALLATION.md`, `docs/CONFIGURATION.md` |
| Logging & error monitoring | `src/pmbot/logging_setup.py`, `src/pmbot/monitoring.py` |

---

## Quick start

```bash
python -m venv .venv
# Windows
.\.venv\Scripts\activate
# Linux/macOS
source .venv/bin/activate

pip install -r requirements.txt
pip install -e .            # installs the `pmbot` command
pip install "py-clob-client>=0.34"   # only needed for live trading

pmbot doctor --offline     # validate config, dependencies, credentials
pmbot simulate --scenario calm --seed 42 --steps 400
```

Full instructions, including how to point the bot at real markets, are in
[`docs/INSTALLATION.md`](docs/INSTALLATION.md).

---

## Package layout

```
src/pmbot/
├── app.py              # TradingApp: wires everything and runs the trading loop
├── cli.py              # `pmbot` command-line interface
├── config.py           # YAML + env configuration model, validated on load
├── errors.py           # exception hierarchy (PMBotError -> ApiError, RiskViolation, ...)
├── http.py             # ResilientSession: rate limit, retries, backoff, circuit breaker
├── logging_setup.py    # structured logging, context filter, JSON logs
├── models.py           # OrderBook, Order, Fill, Position, Portfolio (Decimal money)
├── monitoring.py       # ErrorMonitor: error rate windows, webhook alerts
├── clients/
│   ├── clob.py         # Polymarket CLOB client (markets, books, prices, orders)
│   ├── gamma.py        # Gamma metadata client
│   └── auth.py         # credentials from environment, L1/L2 client construction
├── marketdata/
│   ├── collector.py    # polling collector with staleness detection + history
│   └── recorder.py     # SQLite recorder for later backtesting
├── strategy/
│   ├── base.py         # Strategy protocol, Signal, Action
│   └── strategies.py   # order-book imbalance (reversion/momentum), position-aware, factory
├── risk/
│   ├── manager.py      # sizing, exposure, loss/drawdown limits, stop-loss
│   └── guards.py       # pre-trade order hygiene (kill switch, duplicates, ...)
├── execution/
│   ├── broker.py       # Broker protocol, OrderAck, OrderState
│   ├── engine.py       # the safety chain: signal -> sized order -> guarded -> sent
│   ├── paper.py        # simulated venue with limit-price-correct fills
│   └── live.py         # real exchange broker (py-clob-client)
└── simulation/
    ├── synthetic.py    # seeded synthetic market generator (4 scenarios)
    ├── backtest.py     # reuses strategy -> risk -> engine -> broker
    └── metrics.py      # return, drawdown, Sharpe, Sortino, win rate, ...
```

---

## How a trade happens

```
market data → Strategy.on_book() → Signal
                                   │
                                   ▼
                     ExecutionEngine.execute()
                        │  1. build order (size from risk manager, capped by
                        │     visible book depth)
                        │  2. pre-trade guards: kill switch, open orders,
                        │     duplicates, tick, price band, size bounds
                        │  3. portfolio limits: daily loss, drawdown, exposure
                        │     (a reduce-only closing order is exempt from every
                        │      limit — a stop-loss must never be blocked)
                        │  4. idempotency key + retry on transient errors only
                        ▼
                            Broker → fills → Portfolio (avg-cost accounting)
```

The **same chain** runs in simulation, backtest and live — the only difference is
which `Broker` implementation is used. That is what makes the simulation evidence
meaningful rather than decorative.

---

## Command reference

| Command | Purpose |
| --- | --- |
| `pmbot doctor [--offline]` | environment, config, dependency and credential check |
| `pmbot markets [--limit N]` | list CLOB markets and their tokens |
| `pmbot book --token <id>` | print one order book (mid, spread, imbalance, levels) |
| `pmbot simulate --scenario S --seed N --steps N` | reproducible simulation on synthetic data |
| `pmbot backtest --db <sqlite> [--token <id>]` | replay recorded market data |
| `pmbot paper --duration 300` | paper-trade against live market data |
| `pmbot live --yes --duration 3600` | live trading (real money) |

`pmbot live` refuses to run without `--yes`; it exits with code 3 and a warning.

Global options (`--config`, `--mode`, `--bankroll`) may be given either before
or after the subcommand — `pmbot --config config.local.yaml paper` and
`pmbot paper --config config.local.yaml` are equivalent.  `PMBOT_CONFIG` in the
environment is used when neither is given.

Helper script (not a `pmbot` subcommand):

```bash
python scripts/find_live_tokens.py --top 4 --yaml
```

Markets end and their token ids stop having an order book; the exchange then
answers with an empty list. The helper prints the tokens that still have a
tradable book and a paste-ready `token_ids` block for the configuration file.
The trading loop itself aborts after 5 consecutive empty polls and says which
file to edit.

---

## Testing and verification

```bash
python -m pytest -q            # 250 tests
python scripts/verify.py       # tests + simulations + determinism check
```

`scripts/verify.py` writes `artifacts/test_report.md` and `artifacts/test_results.json`.
Both are reproducible: the same seed always yields byte-identical output, and the
report records the SHA-256 prefix of the simulation output so a third party can
diff it.

See [`docs/TESTING.md`](docs/TESTING.md) for what each test file covers and how to
reproduce the published numbers.

---

## Documentation

| Document | Contents |
| --- | --- |
| [`docs/INSTALLATION.md`](docs/INSTALLATION.md) | install, configure, verify, run |
| [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) | every configuration key and env var |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | components, data flow, extension points |
| [`docs/RISK_CONTROLS.md`](docs/RISK_CONTROLS.md) | every limit, trigger and recovery rule |
| [`docs/OPERATIONS.md`](docs/OPERATIONS.md) | running paper/live, monitoring, kill switch |
| [`docs/TESTING.md`](docs/TESTING.md) | test suite, simulations, determinism, limits |

---

## Status and known limitations

- **The published results are offline.** The machine used to build this system had
  no outbound internet access to `clob.polymarket.com` / `gamma-api.polymarket.com`,
  so live API calls, live paper trading and live deployment could **not** be executed
  there. Every live code path is covered by mocked-transport unit tests, and the
  simulation results come from an in-process synthetic market. Before real money is
  involved, run `pmbot doctor`, `pmbot paper` and `pmbot simulate` on a host with
  connectivity and check the numbers yourself.
- **The bundled strategies are examples, not an edge.** Order-book imbalance is
  measurably predictive in the synthetic market (correlation ≈ −0.39 between imbalance
  and the next mid move), but synthetic data is generated by the same model the
  strategy trades, so the backtested returns are not a forecast of live performance.
  Treat them as plumbing tests, not as an alpha claim.
- **Live trading has never been exercised against the real exchange** from this
  codebase. Treat the first live run as a supervised one with a small bankroll.

## License

MIT
