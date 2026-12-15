# Operations

How to run, observe and stop the bot.

---

## 1. Modes

| Mode | Command | Market data | Venue | Real money |
| --- | --- | --- | --- | --- |
| Simulation | `pmbot simulate` | synthetic | simulated | no |
| Backtest | `pmbot backtest` | recorded SQLite | simulated | no |
| Paper | `pmbot paper` | live | simulated | no |
| Live | `pmbot live --yes` | live | Polymarket CLOB | **yes** |

The progression is deliberate: simulate → backtest → paper → live. Each stage
exercises the same strategy/risk/execution chain.

---

## 2. Running it

```bash
# paper, 15 minutes, against live data
pmbot paper --duration 900

# paper, bounded number of iterations (useful in a smoke test)
pmbot paper --iterations 20

# live, with explicit confirmation
pmbot live --yes --duration 3600
```

`pmbot live` without `--yes` prints a warning and exits with code **3**. There is
no configuration flag that bypasses it.

> **`pmbot paper` stops after five minutes.** `--duration` defaults to `300`
> seconds, so a bare `pmbot paper` runs one 300-second session and then exits
> **normally** — exit code 0, a final JSON status on stdout, and no "shutdown"
> line in the log, because nothing crashed. That is the most common reason a
> paper session "dies" on its own. For a session that keeps running, pass an
> explicit duration (`pmbot paper --duration 86400`) or bound it with
> `--iterations`.

Stop a running bot with **Ctrl+C**. The shutdown path cancels resting orders,
closes the recorder and closes the HTTP session.

---

## 3. Pre-flight checklist (live)

1. `pmbot doctor` — all checks green (credentials, dependency, API reachability).
2. `pmbot simulate --scenario volatile --seed 13 --steps 400` — runs and exits 0.
3. `python scripts/verify.py` — full suite green, determinism check `identical`.
4. `pmbot paper --duration 900` — a full paper session with no unexplained
   `risk block` entries.
5. Review `risk.*` in `config/config.yaml` against
   [`RISK_CONTROLS.md`](RISK_CONTROLS.md). Use a small `bankroll`.
6. Confirm `POLYMARKET_PRIVATE_KEY` (and/or the API credential trio) is set in
   the environment of the process that will run the bot — not just your shell.
7. Start with `pmbot live --yes --duration 600` and watch the first ten minutes.

---

## 4. Logging

Logs go to **stderr** and, when `monitoring.log_file` is set, to a rotating file
(5 MB × 3 backups).

```yaml
monitoring:
  log_level: "INFO"
  log_file: "logs/pmbot.log"
  json_logs: false
```

Set `json_logs: true` for one JSON object per line (for a log shipper). Every
record carries the trading context (`mode`, number of tokens).

Useful lines:

| Pattern | Meaning |
| --- | --- |
| `executed: BUY` | an order was filled |
| `not executed (<rule>): <reason>` | an order was blocked — `<rule>` is the limit that stopped it |
| `risk block [<rule>] <reason>` | the portfolio-level risk manager rejected an action |
| `order blocked by guard [<rule>]` | a pre-trade guard rejected the order |
| `ALERT error_rate: ...` | the error monitor raised an alert (carries the cumulative count and the duration of the problem) |
| `KILL SWITCH engaged: ...` | trading has been halted automatically |
| `stop-loss executed for <token>` | a defensive stop flattened a position |
| `heartbeat: N iteration(s), books X/Y (fresh F, quiet Q, quiet polls P), …` | progress line, printed at least every `monitoring.heartbeat_interval_s` (default 30 s). It carries `open orders` — the number of orders that are still resting at the venue |
| `cancelled the stale resting order <id> after Ns` | an order that was not filled completely was pulled after `execution.order_timeout_s`; its slot in `max_open_orders` is free again |
| `market quiet: N of M book(s) unchanged for more than Xs` | the feed is alive but the market did not move — informational, not an error |
| `still failing: N '<kind>' error(s) in total over Xs` | a failure that already raised an alert is still going on (reported every 50 suppressed errors) |
| `no order book for token …` | this token's market has ended (logged once per token) |
| `no order book for any of the … token(s)` | no configured token has a book — the run aborts |
| `market data poll failed (N in a row): …` | the market-data request failed (retrying; the run aborts after `market_data.max_poll_failures` in a row) |
| `the market-data feed failed N consecutive polls …` | the feed is broken — the run stops instead of trading on a frozen picture |

`monitoring.log_level: DEBUG` adds HTTP retry lines, tick-size lookup
failures and detailed risk decisions.

---

## 5. Error monitoring and alerting

`ErrorMonitor` keeps a rolling window of errors
(`monitoring.error_window_s`, default 300 s). When more than
`monitoring.error_threshold` (default 5) errors occur in that window, it logs

```
ALERT error_rate: 5 errors in the last 300s (threshold 5); 5 'poll_failed' error(s) in total over 42s {...}
```

The alert carries the **cumulative** number of errors of that kind
(`total_errors`) and how long the problem has been going on (`duration_s`),
not just how many fired inside the window. While the window stays above the
threshold the monitor does not raise a second alert, but it keeps reporting
the failure every 50 suppressed errors:

```
still failing: 120 'poll_failed' error(s) in total over 63s (55 in the last 300s) - latest: ...
```

and — if `monitoring.alert_webhook` is set — POSTs a JSON body
(`kind`, `message`, `context`, `ts`) to that URL. Webhook delivery is
best-effort: a failing webhook is logged and never interrupts trading.

Error categories include `poll_failed` (a failed market-data request),
`market_data` (a missing book), `stale_book` (a book beyond
`market_data.max_book_age_s`), `trading_loop`, `order_submission`,
`order_submission_retry`, `order_rejected`. A **quiet market is not an
error**: an unchanged book is reported in the heartbeat and in the
`market quiet` line, never as `stale_data`.

`app.status()` (and the JSON summary printed by `pmbot paper` / `pmbot live`)
contains the error counters: `errors` (total), `error_kinds` (per category),
`poll_failures` and `quiet_polls`, plus the transport counters
`http_requests` and `http_failures` (a request that ended without a usable
response: timeout, 429, 5xx, non-retryable 4xx).

The command-line tools use the same logging configuration as the bot:
`monitoring.log_level`, `monitoring.log_file` and `monitoring.json_logs` apply
to `pmbot doctor`, `markets`, `book`, `simulate` and `backtest` as well, and
`PMBOT_LOG_LEVEL` / `PMBOT_LOG_FILE` override them.

A live snapshot is available via `app.monitor.snapshot()`.

---

## 6. The kill switch

Automatic:

* after `network.circuit_failure_threshold` (default 5) **consecutive** order
  submission failures the switch engages and every new order is rejected with
  the rule `kill_switch`;
* resting orders are cancelled by `ExecutionEngine.cancel_all_open()`.

Manual:

```python
app.guards.engage_kill_switch("operator stop")
...
app.guards.release_kill_switch()      # explicit, logged at WARNING
```

While engaged the bot keeps running, keeps collecting data and keeps logging —
it simply refuses to send orders.

---

## 7. Health checks

```bash
pmbot doctor                 # with network
pmbot doctor --offline       # without network
```

The report contains one entry per check: `config`, `risk-limits`, `credentials`
(masked), `py-clob-client`, `clob-api`. Exit code is 0 when everything passed
(offline mode always returns 0).

For a running bot, watch the `AppStatus` JSON printed at the end of a session:

```json
{
  "mode": "paper",
  "tokens": ["..."],
  "equity": 1002.31,
  "cash": 412.10,
  "positions": 3,
  "orders_submitted": 42,
  "orders_blocked": 7,
  "risk_blocks": 5,
  "open_orders": 0,
  "uptime_s": 901.4,
  "last_error": ""
}
```

`orders_blocked` much larger than `orders_submitted` means a limit is binding —
usually `max_total_exposure` or `max_position_per_market`. `last_error` should
stay empty in a healthy run.

`open_orders` counts the orders that are still resting at the venue. It should
stay at 0 in a paper session: the paper venue fills synchronously and the
remainder of a partially filled order is pulled at once. In a live session a
value of 1–2 is normal while a limit order waits; a value that sits at
`risk.max_open_orders` means the bot has no free slot left — the orders are
pulled automatically after `execution.order_timeout_s`, and the log then shows
`cancelled the stale resting order …`.

---

## 8. Data files

| Path | Content | Can be deleted? |
| --- | --- | --- |
| `logs/pmbot.log` | rotating text log (5 MB × 3) | yes |
| `data/marketdata.sqlite` | recorded order books | yes, but it removes the ability to backtest that period |
| `artifacts/test_report.md`, `artifacts/test_results.json` | verification output | yes, regenerated by `scripts/verify.py` |

---

## 9. Recovery procedures

**The process disappears after a few minutes (no traceback, no shutdown line)**

This is almost never a crash. `pmbot paper` has a `--duration` default of
**300 seconds**; when the budget is used up the loop ends, the shutdown path
runs (nothing is logged when there is no resting order to cancel) and the
process exits with code **0**. The proof is the final JSON status on stdout,
which carries `uptime_s` ≈ 300.

1. Check stdout for that JSON block. If `uptime_s` is just under the duration
   you expected, the run simply finished.
2. Restart with an explicit budget: `pmbot paper --duration 86400`.
3. If the process dies *before* the budget, look for a watchdog: a launcher
   that restarts the bot should log `pmbot exited code=… after …s` and the
   reason should be in `logs/pmbot_stderr.log`.

**The bot looks frozen (no log output after the start-up line)**

A long paper session that prints nothing after
`starting paper trading: N token(s) …` is not hanging — the loop is polling
order books that do not exist any more. Markets end, and the exchange answers
a batch book request for a finished market with `200 []`: a *successful* empty
result, so nothing used to be logged.

What the bot does now:

* every poll reports what it received, and a heartbeat prints the progress
  (iterations, books, orders, positions, equity) at least every 60 s;
* a token without a book is logged once as
  `no order book for token … - the market may have ended`;
* if **no** configured token has a book for 5 consecutive polls, the run aborts
  with `no order book for any of the configured token(s) … refresh the token
  ids in the configuration (loaded from …)` instead of idling forever.

Recovery:

1. Pick tokens that still have a book:
   ```bash
   python scripts/find_live_tokens.py --top 4 --yaml
   ```
   It lists the most active open markets, fetches their books and prints only
   the tokens that exist and are tradable (spread within `max_spread`, enough
   depth), together with a paste-ready `token_ids` block.
2. Replace `token_ids` in the configuration file with that block.
3. Restart the bot. The heartbeat will show progress again.

**The bot behaves oddly / trades look wrong**
1. Stop it (Ctrl+C).
2. `pmbot doctor` — check the API and credentials.
3. Read the last 200 lines of the log; look for `risk block` and
   `not executed (...)` entries.
4. Re-run `pmbot simulate` with the same seed to confirm the strategy and risk
   code still behave as expected.

**The kill switch is engaged**
1. Find the cause in the log (`KILL SWITCH engaged: N consecutive order failures`).
2. Fix the connectivity or credential problem.
3. `app.guards.release_kill_switch()` (or restart the bot — the switch is
   in-memory and is not persisted, so a restart clears it).

**The circuit breaker keeps opening**
* Raise `network.circuit_reset_s`, lower `network.rate_limit_per_s`, or check
  whether the exchange is rate-limiting you (`RateLimitError`).

**A position is stuck**
* Check `positions` in the status output. A stuck position means the exit order
  was rejected — look for the rule name in the log. Note that every portfolio
  limit (`max_daily_loss`, `max_drawdown`, `max_total_exposure`,
  `max_position_per_market`, `min_cash_reserve`, `max_orders_per_minute`,
  `max_orders_per_day`) as well as `max_open_orders` and `max_price_deviation`
  never block a *closing* trade (a reduce-only order is exempt from all of
  them), so a stuck position is more likely an exchange rejection or a
  size-below-`min_order_size` issue.
* If the log names `nothing_to_close`, the position was already flat when the
  exit signal was built — the exit was stale, not blocked.
* A residual below `risk.min_order_size` cannot be closed at all — the venue
  rejects such an order. The bot says so once per token
  (`position on token … is too small to close …`) and then leaves the dust
  alone instead of retrying every poll.

**Everything is blocked by `duplicate_order`**
* The duplicate window (`execution.duplicate_window_s`, 60 s) suppresses
  identical orders. If the strategy legitimately wants to re-enter the same
  price and size within a minute, lower the window or vary the size.

**Everything is blocked by `max_open_orders`**
* The cap counts the orders that are still resting at the venue. Check
  `open_orders` in the heartbeat: the orders are pulled automatically after
  `execution.order_timeout_s` (the log shows `cancelled the stale resting
  order …`). If `open_orders` stays at the cap, the cancel was not confirmed
  by the exchange — check the log for `released the stale resting order … (the
  cancel was not confirmed by the venue)` and the connectivity to the CLOB.
* A **stop-loss** is never blocked by this cap (a reduce-only order is exempt);
  a blocked stop-loss is therefore a bug report, not a configuration issue.

**The stop-loss is blocked by `max_price_deviation`**

* This used to happen and was a bug, not a configuration issue: a closing
  order is priced on the **touch** of the book (a bid of 0.010 against a mid
  of 0.035 is a 71 % deviation), while the band was compared against the
  **mid**. On a cheap token every stop-loss and every take-profit was blocked,
  so the bot could open positions it was then forbidden to close.
* A reduce-only order is exempt from `max_price_deviation` now. If you still
  see `stop-loss not executed (max_price_deviation)`, the running binary is
  older than the fix — restart it.

---

## 10. Deployment notes

* Run as an unprivileged user; the bot needs no special privileges.
* Keep the credentials in the process environment or a secret manager, not in
  the YAML file. `.env` is git-ignored.
* The bot has no built-in scheduler; use cron, systemd or Task Scheduler.
* Consider `pmbot paper` as a permanent canary process next to the live bot.
* Before any upgrade, back up `config/` and `data/`, then re-run
  `python -m pytest -q` and `python scripts/verify.py`.
