# Testing and verification

Everything in this document can be re-run by a third party. The published
numbers were produced by `python scripts/verify.py` on Windows 10 / CPython
3.12; the results are written to `artifacts/test_report.md` and
`artifacts/test_results.json`.

---

## 1. Running the tests

```bash
python -m pytest -q                 # the whole suite
python -m pytest tests/test_risk.py -v
python -m pytest --cov=pmbot --cov-report=term-missing
```

The suite is offline: no test touches the network. Every HTTP interaction is
mocked at the transport level, and the live-exchange code path is exercised
through a stubbed `py-clob-client`.

**Current status: 250 tests, 250 passed, 0 failed, 0 errors, 0 skipped.**

---

## 2. What each file covers

| File | Tests | Coverage |
| --- | --- | --- |
| `tests/test_config.py` | 9 | YAML loading, env overrides, type coercion, rejection of unknown keys, every validation rule |
| `tests/test_http.py` | 9 | retry on 429/5xx, `Retry-After` handling, token-bucket rate limiting, circuit breaker open/half-open/closed, error mapping (`TransportError` / `RateLimitError` / `ApiError`) |
| `tests/test_clob_client.py` | 6 | market/book/price parsing, tick-size lookup, order placement and cancellation through a stubbed trading client |
| `tests/test_risk.py` | 13 | fixed-fractional sizing, per-market headroom (long **and** short), closing trades always allowed, liquidity-aware sizing, cash reserve, daily loss, drawdown, exposure, order-rate limits, stop-loss signals, avg-cost P&L accounting |
| `tests/test_guards.py` | 15 | kill switch, open-order cap, duplicate suppression, price range, tick multiple, price band, size bounds, idempotency key stability, the reduce-only exemption from the price band |
| `tests/test_strategy.py` | 11 | imbalance computation, spread filter, depth filter, threshold, reversion vs momentum direction, momentum strategy, HOLD signals, position awareness (no second order into an open position, opposite signal closes it), take-profit exit, edge gate (profit target out of reach / market not measured yet) |
| `tests/test_paper_broker.py` | 8 | limit-price correctness (a limit is never violated), partial fills, VWAP of the filled part, resting remainder, sweep pricing for larger orders, cancellation |
| `tests/test_engine.py` | 10 | the full safety chain, every rejection rule, retry behaviour, auth errors failing fast, kill switch after consecutive failures, fill collection |
| `tests/test_simulation.py` | 11 | deterministic generation, tick-grid alignment, scenario differences, backtest accounting, metrics maths, drawdown, Sharpe/Sortino |
| `tests/test_marketdata.py` | 7 | polling, freshness measured from the **local receive time**, stale-feed detection, history window, recorder round-trip |
| `tests/test_monitoring.py` | 4 | error counters, sliding window, alert threshold, webhook delivery |
| `tests/test_live_path.py` | 6 | the live broker against a stubbed exchange: order building, signing call, ack parsing, empty `associate_trades` payloads, cancellation |
| `tests/test_app.py` | 6 | trading loop wiring, stop-loss execution, shutdown cancelling open orders, `doctor` report, dust positions reported once instead of retried every poll |
| `tests/test_cli.py` | 4 | `simulate`, `doctor`, argument parsing, exit codes (including the `live` refusal without `--yes`) |
| `tests/test_low_regressions.py` | 30 | one test per Low defect reported in `CODE_REVIEW.md` (L1–L13): not-filled vs. partially-filled attribution, unique paper order ids, backtest metric names and true exposure semantics, reversal position tracking, secret masking, unknown strategy parameters rejected, HTTP failure counters and their exposure in `status()`, CLI log/backoff configuration, removal of the unimplemented `data_host` knob, `history_window` validation, zero-priced book output, and freshness measured from the local receive time |
| `tests/test_resting_orders.py` | 13 | the resting-order defect found in the 2026-12-14 paper run (`CODE_REVIEW.md` 9.7): a partially filled order must not keep its guard slot forever, the sweeper that pulls stale resting orders, the reduce-only exemption from the open-order limit, and the paper venue not hoarding slots |
| `tests/test_reduce_only_limits.py` | 15 | the portfolio limits that blocked closing orders (`CODE_REVIEW.md` 9.9): the daily-loss, drawdown, total-exposure, order-rate and daily-order limits must not block a reduce-only order, a short cover must not be trapped by the cash reserve, entries are still blocked by the same limits, and a stop-loss has to reach the broker while the portfolio is over its limits |
| `tests/test_regressions.py` | 73 | one test per defect reported in `CODE_REVIEW.md` (H1–H3, M1–M8, R1–R9, P1–P7, F1–F5): order-id correlation, close pricing, gross exposure, sizing rules, config errors, alert storms, backtest equity, metric names, doctor tri-state, CLI option position, config source in errors, empty order books, loop heartbeat, live-token helper, position-aware strategy, entry-relative stop-loss, limit-reachable depth, size-rejection attribution, always-closable positions, profit-target edge gate, partial-exit accounting, quiet market vs. broken feed, feed failure abort, heartbeat fresh/quiet counters, error counters in the status summary, persistent-failure reports, recorded paper fills |

---

## 3. The verification runner

```bash
python scripts/verify.py
```

It does four things and writes two artifacts:

1. **Runs the full test suite** in-process with a per-test collector.
2. **Runs four simulations** through the CLI (`calm`, `volatile`, `illiquid`,
   `stressed`) with fixed seeds.
3. **Checks determinism**: the same seeded simulation is executed twice and the
   stdout is compared byte-for-byte.
4. **Writes** `artifacts/test_report.md` (human-readable) and
   `artifacts/test_results.json` (machine-readable, includes every test node id
   and its outcome).

Exit code 0 means: all tests passed, all simulations exited 0, and the
determinism check matched.

### Reproducing the published numbers

```bash
python scripts/verify.py
```

The simulation part is fully determined by the seeds recorded in
`scripts/verify.py` and by the code in `src/pmbot/simulation/synthetic.py`.
All randomness is seeded through `zlib.crc32` of the token id, so the market is
identical across machines and Python builds (no salted `hash()` anywhere).

The determinism check records the SHA-256 prefix of the simulation output in
the report; if your run produces a different prefix, something in the
simulation path changed.

---

## 4. Simulation results (recorded)

From `artifacts/test_report.md`, generated with the code in this repository:

| scenario | seed | steps | reject rate | fill ratio | trades | return | max DD | Sharpe | risk blocks |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| calm | 42 | 400 | 0.0 | 1.0 | 27 | +1.75% | 1.30% | 0.877 | 80 |
| volatile | 13 | 400 | 0.0 | 1.0 | 9 | −1.56% | 3.72% | −0.252 | 2 |
| illiquid | 7 | 400 | 0.0 | 1.0 | 0 | 0.00% | 0.00% | 0.000 | 0 |
| stressed | 99 | 400 | 0.25 | 0.6 | 0 | 0.00% | 0.00% | 0.000 | 0 |

**How to read this table:**

* `trades` counts **round trips**: a position that is closed in several pieces
  (the limit order only reaches the liquidity resting at the touch price) is
  booked as one trade with the volume-weighted exit price.
* `risk blocks` counts actions the risk manager rejected. The calm scenario
  shows 80 rejections for 27 executed trades — the portfolio limits are
  binding, which is the intended behaviour, not a defect.
* A large share of those blocks is `max_orders_per_minute`: a 400-step
  simulation completes in a fraction of a second, so all of its orders fall
  inside the same wall-clock minute and the rate limit binds. The limit is
  measured in real time on purpose — it must also hold in a backtest, where a
  mis-seeded loop could otherwise place thousands of orders in a minute.
* `illiquid` and `stressed` execute **no** trades and produce **no** risk
  blocks: the market filters fired on every step (spread wider than
  `strategy.max_spread`, or depth below `strategy.min_depth`). A bot that
  refuses to trade a thin book is behaving correctly.
* `volatile` shows a −1.56% return with a 3.72% drawdown: the defensive
  stop-loss and the edge gate bounded the loss, but the scenario is harsher
  than the strategy's edge. This is the honest result and is reported as-is.
* The returns are **not** an alpha claim. The synthetic market is generated by
  a model with a persistent order-flow pressure state, and the imbalance
  strategy trades that same structure, so the backtest measures plumbing, not
  live performance.

### Scenario definitions

| Scenario | volatility | jump prob. | base spread | depth | liquidity shock | mean reversion | pressure→price gain |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `calm` | 0.005 | 0.00 | 0.01 | 1000 | 0.00 | 0.08 | 0.012 |
| `volatile` | 0.04 | 0.03 | 0.03 | 600 | 0.05 | 0.05 | 0.020 |
| `illiquid` | 0.02 | 0.01 | 0.06 | 60 | 0.15 (×0.1) | 0.04 | 0.020 |
| `stressed` | 0.06 | 0.05 | 0.08 | 200 | 0.20 (×0.05) | 0.02 | 0.030 |

### Injecting failures

The CLI can simulate exchange-side problems:

```bash
pmbot simulate --scenario stressed --seed 99 --steps 400 \
    --rejection-rate 0.25 --fill-ratio 0.6
```

* `--rejection-rate` — the fraction of orders the venue rejects.
* `--fill-ratio` — the fraction of an order that actually fills.

These are how the "execution failure" requirement is exercised: the strategy
keeps signalling, the engine keeps retrying and counting, the portfolio stays
consistent, and the metrics show the cost of the failures.

---

## 5. Signal-property check

The imbalance is measurably predictive in the synthetic market (the pressure
state pushes the next mid move in the opposite direction of the imbalance):

| `pressure_price_gain` | corr(imbalance, next mid move) | mean move after a bid-heavy book |
| --- | --- | --- |
| 0.012 (`calm`) | −0.385 | −0.0062 |
| 0.030 (`stressed`) | −0.683 | −0.0151 |

This is a property of the *generator*, measured on the synthetic data. It is
reported here so the simulation's behaviour is explainable rather than
mysterious.

---

## 6. Determinism

```bash
pmbot simulate --scenario volatile --seed 2024 --steps 200 > a.json
pmbot simulate --scenario volatile --seed 2024 --steps 200 > b.json
diff a.json b.json        # no output
```

`scripts/verify.py` performs exactly this check and records the result in
`artifacts/test_report.md` under "Determinism check".

---

## 7. What is *not* verified here

This is the most important section of this document.

* **No live API call was ever executed from the build machine.** The host used
  to develop this system has no outbound network access to
  `clob.polymarket.com`, `gamma-api.polymarket.com` or `polymarket.com`
  (all connections time out; only the Aliyun PyPI mirror is reachable). The
  published results therefore come from an in-process synthetic market.
* **Live paper trading was not demonstrated** against the real exchange for the
  same reason.
* **Live trading has never been exercised end-to-end** against the real CLOB.
  The live code path is covered by unit tests with a mocked exchange
  (`tests/test_live_path.py`), which verify order construction, ack parsing,
  fill extraction, cancellation and error handling — but a mock cannot prove
  that the real venue accepts the orders.
* **The strategies are not validated as profitable.** See the README.

### What you must do yourself before live trading

```bash
pmbot doctor                                     # real connectivity
pmbot markets --limit 5                          # real market data
pmbot book --token <token_id>                    # real order book
pmbot paper --duration 900                       # real data, simulated venue
python scripts/verify.py                         # reproduce the report
pmbot live --yes --duration 600                  # supervised first live run
```

If the numbers on your host differ from `artifacts/test_report.md`, trust your
host and regenerate the artifacts.

---

## 8. Coverage of the original requirements

| Requirement | Verified by |
| --- | --- |
| CLOB integration, books, liquidity, market info | `test_clob_client.py`, `test_marketdata.py` |
| Automated placement / cancellation / monitoring | `test_engine.py`, `test_live_path.py`, `test_paper_broker.py` |
| API errors, network interruptions, execution failures | `test_http.py` (retries, breaker, 429/5xx), `test_engine.py` (retry + kill switch), `test_simulation.py` (rejection/fill-ratio injection) |
| Python algorithms, modular and documented | `test_strategy.py`, module docstrings, `docs/ARCHITECTURE.md` |
| Strategy ↔ execution communication | `test_app.py`, `test_engine.py` |
| Position sizing and capital allocation | `test_risk.py` |
| Maximum exposure and loss limits | `test_risk.py` |
| Duplicate-order / unintended-trade prevention | `test_guards.py`, `test_engine.py` |
| Safeguards for unexpected conditions | `test_strategy.py` (filters), `test_marketdata.py` (staleness), `test_risk.py` (stop-loss), `test_http.py` (breaker) |
| Reproducible simulations | `test_simulation.py`, determinism check in `scripts/verify.py` |
| Verification of signals, execution, portfolio maths, risk rules | `test_strategy.py`, `test_paper_broker.py`, `test_simulation.py`, `test_risk.py` |
| Independently verifiable results | `scripts/verify.py` → `artifacts/test_report.md` + `artifacts/test_results.json` |
| Installation / configuration guide | `docs/INSTALLATION.md`, `docs/CONFIGURATION.md` |
| Logging and error monitoring | `test_monitoring.py`, `docs/OPERATIONS.md` |
| Simulation and paper trading before live | `docs/OPERATIONS.md` checklist (steps 1–4); live mode refuses to start without `--yes` |
