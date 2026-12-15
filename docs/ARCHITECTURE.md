# Architecture

## 1. Design principles

1. **One trading chain, many venues.** The strategy → risk → engine → broker chain
   is identical in simulation, backtest, paper and live mode. Only the `Broker`
   implementation changes. This is what makes the simulation evidence meaningful.
2. **Fail closed.** A limit breach rejects the order with a named rule. Nothing is
   silently resized, capped or dropped.
3. **Decimal money, float statistics.** Every price, size and cash balance is a
   `Decimal`. Floats appear only in metrics, where they are derived quantities.
4. **Deterministic by default.** All randomness (synthetic market, latency model,
   fill ratios) is seeded; the same seed produces byte-identical output.
5. **Secrets never travel through the config file.** Credentials come from the
   environment and are only ever printed in masked form.

## 2. Layers

```
┌──────────────────────────────────────────────────────────────────────┐
│ app.py / cli.py       orchestration, trading loop, commands          │
├──────────────────────────────────────────────────────────────────────┤
│ marketdata/           collector (poll, staleness, history) recorder   │
│ strategy/             Signal → order intent                           │
│ risk/                 manager (portfolio limits) + guards (hygiene)   │
│ execution/            engine (safety chain) + paper/live brokers      │
├──────────────────────────────────────────────────────────────────────┤
│ clients/              clob.py, gamma.py, auth.py                     │
│ http.py               ResilientSession (rate limit, retry, breaker)  │
├──────────────────────────────────────────────────────────────────────┤
│ config.py  logging_setup.py  monitoring.py  models.py  errors.py      │
└──────────────────────────────────────────────────────────────────────┘
```

Each layer only depends on the layers below it. `strategy/` never imports
`execution/`; `risk/` never imports `clients/`. The only component that may talk
to a broker is `execution/engine.py`.

## 3. Data flow

### Live / paper loop (`TradingApp.run`)

```
loop:
  collector.poll_once()          GET /books for all tokens
      ├─ on failure              record_error("poll_failed"); after
      │                          max_poll_failures in a row → abort the run
      └─ recorder.append()       optional SQLite persistence
  classify the books:
      fresh  = received locally within max_staleness_s → may be marked / stopped out
      quiet  = content unchanged for more than max_staleness_s → information only, still tradable
      broken = not received for more than max_book_age_s  → not traded on at all
  engine.sweep_resting_orders()  pull orders that rested longer than order_timeout_s
  for each token:
      signal = strategy.on_book(context)
      if signal.is_actionable:
          engine.execute(signal, book)         →  guards → risk → broker
      fills → recorder.record_fill()           optional SQLite persistence
  risk.stop_loss_signals(marks)  →  flatten positions that breached the stop
  portfolio mark-to-market
  sleep(poll_interval_s)
```

`market_data` failures do not kill the loop: the error is recorded by the
`ErrorMonitor`, and the loop continues after one poll interval. Only
**consecutive** failures (`market_data.max_poll_failures`) abort the run - a
single hiccup must not kill a paper session.

An **old book is not a broken feed**: the CLOB stamps a book with the moment
it last changed, so an unchanged book usually means a quiet market. Such a
book is reported (heartbeat, `market quiet` log line) and may still be traded
on; it may not, however, trigger a stop-loss.

### Order path (`ExecutionEngine.execute`)

```
Signal(action, token_id, price, size_weight)
  │
  ├─ 1. build order
  │      price  = signal price or book touch price, rounded to the tick
  │      size   = risk.size_order(... depth = visible top-3 depth)
  │      side   = BUY / SELL / CLOSE→ opposite of the position
  │      client_order_id = stable idempotency key
  │
  ├─ 2. guards.validate(order, reference=book.mid)
  │      kill_switch → max_open_orders → duplicate_order →
  │      price_out_of_range → price_tick → max_price_deviation →
  │      min_order_size → max_order_size
  │      (a reduce-only order is exempt from max_open_orders, from
  │       max_price_deviation and from the size bounds - a stop-loss
  │       must never be blocked)
  │
  ├─ 3. risk.evaluate(...)
  │      max_daily_loss → max_drawdown → max_total_exposure →
  │      max_orders_per_minute → max_orders_per_day → non_positive_size →
  │      nothing_to_close → no_equity → min_cash_reserve →
  │      max_position_per_market → max_total_exposure (projected)
  │      (a reduce-only order is exempt from every portfolio limit - a
  │       stop-loss must never be blocked by the very exposure it removes;
  │       only a positive size and an actual position to reduce survive)
  │
  ├─ 4. submit with retries (transient errors only, auth errors fail fast)
  │      failure → monitor.record_error + kill switch after N consecutive
  │
  ├─ 5. collect fills → risk.apply_fill (avg-cost accounting) → portfolio
  │      the guard slot is released as soon as the order is no longer
  │      resting (filled, cancelled, rejected)
  └─ 6. a partially filled order keeps its slot until the sweeper pulls it
         (execution.order_timeout_s) - the slot is never released silently
```

Every rejection returns an `ExecutionResult` with `ok=False` and the blocking
`rule`; the application logs it as `not executed (<rule>): <reason>`.

## 4. Modules

### `http.py` — ResilientSession

| Concern | Implementation |
| --- | --- |
| Rate limiting | token bucket, `network.rate_limit_per_s` |
| Retries | `408, 425, 429, 500, 502, 503, 504`, exponential backoff with jitter, honours `Retry-After` |
| Circuit breaker | CLOSED → OPEN (after N consecutive failures) → HALF_OPEN (after `circuit_reset_s`) → CLOSED |
| Errors | `TransportError` (timeout/network/5xx), `RateLimitError` (429), `ApiError` (other 4xx and invalid JSON) |

### `clients/clob.py` — PolymarketCLOBClient

Read endpoints use `ResilientSession`; write endpoints are delegated to
`py-clob-client` (`ClobClient`), which performs the EIP-712 signing and L2
header authentication. Public methods:

`list_markets`, `iter_markets`, `get_market`, `get_market_by_slug`, `get_book`,
`get_books`, `get_midpoint`, `get_spread`, `get_price`, `get_tick_size`,
`place_order`, `cancel_order`, `cancel_orders`, `get_orders`, `get_trades`,
`cancel_all`.

`get_tick_size` is used at start-up to learn the real tick size of every token
being traded, so guard checks use the exchange's grid rather than the default.

### `marketdata/collector.py`

Polls `/books` for all configured tokens, keeps a bounded history per token
(`history_window`), and hands the current books to the strategy.

**Two clocks, never mixed.** The exchange stamps a book with the moment it
last *changed*; that describes the *market*.  The local clock says how long
ago *we* received the snapshot; that describes *our data*.  Freshness is
judged locally (`age_seconds()`), because a clock we do not control must not
decide whether our data is usable - a clock that runs behind silently
disables the staleness protection, a clock that runs ahead stops the bot
from trading.  "The market did not move" is tracked separately
(`change_age_seconds()`) by comparing consecutive snapshots; the exchange
timestamp only seeds the first observation, corrected by an estimated clock
offset.

`require_fresh(token_id)` raises when the snapshot was received more than
`max_staleness_s` ago — the trading loop uses that to tell **fresh** books
(which may be marked and may trigger a stop-loss) from **quiet** ones (the
market did not move: still tradable, but no stop). A book we have not received
for more than `max_book_age_s` is broken and is not traded on at all. A
*failed poll* is the signal for a broken feed.

### `marketdata/recorder.py`

Append-only SQLite store for every snapshot **and every executed fill**. The
app passes the recorder's `record_fill` to the execution engine, so paper
trades end up in the `fills` table and can be replayed later.

### `strategy/`

`Strategy.on_book(context) → Signal`. A `Signal` carries the action
(`HOLD` / `BUY` / `SELL` / `CLOSE`), token id, price, confidence, size weight
and a human-readable reason. `is_actionable` is false for `HOLD`.

The context carries the book, the portfolio (so a strategy knows what it
already holds), the recent history of the token and the current time. The
`order_book_imbalance` strategy uses all three:

* it is **position aware** — a signal in the direction of an open position is
  ignored, a signal against it closes the position, and a position is closed
  with a profit after `take_profit_spreads` spreads,
* it applies an **edge gate** before every entry — the recent range of the mid
  has to cover the distance to the take-profit target, and the market has to be
  measured (`edge_history` snapshots) before it is traded at all.

Adding a strategy means implementing `on_book` and registering it in
`STRATEGY_REGISTRY` (`src/pmbot/strategy/strategies.py`); nothing else in the
system has to change.

### `risk/`

* `RiskManager` — sizing (`size_order`, `size_order_explained`), portfolio
  limits (`check_limits`, `evaluate`), exposure accounting (`market_headroom`),
  defensive stop (`stop_loss_signals` — the distance is
  `stop_loss_pct` of the **entry price**), equity tracking (day equity, peak
  equity, drawdown).
* `GuardSet` — per-order hygiene: kill switch, open-order cap, duplicate
  suppression window, price range, tick multiple, price band, size bounds, and
  the idempotency key. A reduce-only order is exempt from the size bounds *and*
  from the open-order cap, so a position can always be flattened — a bot that
  may not close would hold a losing position.

### `execution/`

* `broker.py` — the `Broker` protocol (`place_order`, `cancel_order`,
  `get_state`), `OrderAck`, `OrderState`.
* `paper.py` — simulated venue. Fills are produced by walking the real book:
  a buy only consumes levels priced at or below the limit, a sell only levels at
  or above it, the remainder rests, and the fill price is the VWAP of the filled
  part. A limit price is never violated.
* `live.py` — real exchange broker built on `py-clob-client`. It translates the
  internal `Order` into a signed order, submits it, polls the order state and
  maps the exchange payload back into `OrderAck`/`Fill`.
* `engine.py` — the safety chain described above. It is the only component that
  calls a broker. It also owns the life cycle of a *resting* order: a partially
  filled order stays open at the venue and keeps its guard slot until
  `sweep_resting_orders()` pulls it (after `execution.order_timeout_s`). The
  paper venue fills synchronously and is therefore driven with
  `wait_for_fills=False` — the remainder is pulled at once instead of blocking
  the trading loop.

### `simulation/`

* `synthetic.py` — a seeded generator producing realistic books: an AR(1)
  mid-price with mean reversion, a persistent order-flow pressure state that
  biases the book, independent bid/ask sizes, and prices snapped to the tick
  grid. Four scenarios: `calm`, `volatile`, `illiquid`, `stressed`.
* `backtest.py` — replays books through the *same* strategy → risk → engine →
  paper-broker chain, with `wait_for_fills=False` so the synchronous venue does
  not introduce artificial waits.
* `metrics.py` — return, max drawdown, Sharpe, Sortino, win rate, profit
  factor, turnover, fee total, and order/risk counters, plus two exposure
  measures that mean what they say: `time_in_market` (the share of steps in
  which a position was open) and `avg_gross_exposure` (the average gross
  position value as a fraction of equity).

### `monitoring.py` — ErrorMonitor

Keeps a rolling window of errors (`error_window_s`). When more than
`error_threshold` errors occur in that window it logs an alert and, if
`monitoring.alert_webhook` is set, POSTs a JSON alert to it.

## 5. Extension points

| I want to… | Do this |
| --- | --- |
| add a strategy | implement `on_book`, register in `STRATEGY_REGISTRY` |
| add a venue | implement the `Broker` protocol, pass it to `TradingApp(broker=...)` |
| change the risk policy | adjust `RiskConfig` / `RiskManager` — no other module needs to know |
| record more market data | extend `MarketDataRecorder`; the backtester reads it as-is |
| add a metric | extend `compute_metrics` in `simulation/metrics.py` |

## 6. Concurrency

The trading loop is single-threaded and deterministic by design; the HTTP
session, rate limiter and circuit breaker are thread-safe, so a background
recorder or a future websocket feeder can be added without touching the
strategy path. Each `TradingApp` owns one `ResilientSession`; `shutdown()`
cancels open orders, closes the recorder and closes the session.
