# Configuration reference

The configuration has three layers, applied in this order:

1. **Defaults** baked into the dataclasses in `src/pmbot/config.py`.
2. **YAML file** — `config/config.yaml` by default, or `$PMBOT_CONFIG`.
3. **Environment variables** — always win over the file.

Loading happens in `Settings.load()`; the result is validated immediately, so a
broken configuration fails at start-up rather than in the middle of a trade.
**Unknown keys are rejected** — a typo raises `ConfigError` instead of being
silently ignored.

```python
from pmbot.config import Settings

settings = Settings.load("config/config.yaml")   # load + validate
```

---

## Top level

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `mode` | `paper` \| `live` \| `backtest` \| `simulation` | `paper` | operating mode. `live` is the only mode that can move real money, and it still requires the CLI `--yes` flag |
| `market_ids` | list[str] | `[]` | CLOB condition ids; the Yes/No token ids are resolved at start-up |
| `token_ids` | list[str] | `[]` | token ids to trade directly. Takes precedence over `market_ids` |

At least one of the two must be non-empty, otherwise `TradingApp.run()` raises
"no tokens to trade". The error names the configuration file the settings were
loaded from, e.g. `no tokens to trade: set token_ids or market_ids in the
configuration (loaded from config\config.yaml)` — the repository template
`config/config.yaml` intentionally ships with an empty `token_ids` list, so
this usually means the wrong file was loaded rather than a missing setting.

Token ids expire with their market. The exchange then answers a book request
for them with an empty list, and the bot aborts with
`no order book for any of the configured token(s) after 5 consecutive polls`.
Use the helper script to find tokens that still have a book:

```bash
python scripts/find_live_tokens.py --top 4 --yaml
```

It prints a paste-ready `token_ids` block for the most active open markets.

---

## `network` — HTTP transport

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `clob_host` | str | `https://clob.polymarket.com` | CLOB API base URL |
| `gamma_host` | str | `https://gamma-api.polymarket.com` | Gamma metadata base URL |
| `request_timeout_s` | float | `10.0` | per-request timeout. Must be > 0 |
| `max_retries` | int | `3` | retries after the first attempt. Must be ≥ 0 |
| `backoff_base_s` | float | `0.5` | exponential backoff base (`base * 2**attempt`) |
| `backoff_max_s` | float | `8.0` | backoff ceiling |
| `rate_limit_per_s` | float | `8.0` | token-bucket refill rate (requests/second) |
| `circuit_failure_threshold` | int | `5` | consecutive failures that open the circuit breaker. Must be > 0 |
| `circuit_reset_s` | float | `30.0` | how long the breaker stays open before probing again |
| `proxy` | str \| null | `null` | proxy for all HTTP calls, e.g. `http://127.0.0.1:7890` |
| `user_agent` | str | `pmbot/1.0` | HTTP User-Agent header |

Retryable statuses are `408, 425, 429, 500, 502, 503, 504`; a `Retry-After`
header is honoured (capped at `backoff_max_s`). `429` raises `RateLimitError`,
`5xx` raises `TransportError`, other `4xx` raise `ApiError` immediately without
retrying.

---

## `market_data` — collection

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `poll_interval_s` | float | `2.0` | seconds between polls. Must be > 0 |
| `max_staleness_s` | float | `15.0` | *soft* threshold: a book that did not change for this long is reported as a **quiet market** (the CLOB stamps a book with its last change). It is **not** rejected — quiet books may still be traded on, but they may not trigger a stop-loss. Must exceed `poll_interval_s` |
| `max_book_age_s` | float | `3600.0` | *hard* threshold: a book older than this is treated as broken (the market probably ended) and is not traded on at all. Must exceed `max_staleness_s` |
| `max_poll_failures` | int | `5` | how many **consecutive failed polls** are tolerated before the market-data feed is declared broken and the run is aborted. This - not the book age - is what identifies a failing feed. Must be >= 1 |
| `record` | bool | `true` | write every snapshot and every fill to the recorder database |
| `db_path` | str | `data/marketdata.sqlite` | SQLite path for recorded books and fills |
| `history_window` | int | `200` | how many past books are kept per token in memory. Must be ≥ 2 (0 would silently drop every sample, 1 would crash the history buffer) |

> **Why two age thresholds?** The CLOB answers a batch request with the
> current book, stamped with the moment that book last *changed*. A book that
> is 15 s old therefore usually means "nobody traded", not "the data is
> broken". Treating that as broken data made the bot refuse to trade, spam
> `stale_data` errors and hide the real problem. The feed is now judged by
> **failed polls**, the book age only by **freshness for marks and stops**
> (`max_staleness_s`) and by a **hard reject** (`max_book_age_s`).

---

## `strategy`

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `name` | str | `order_book_imbalance` | strategy factory key. Available: `order_book_imbalance`, `momentum` |
| `params` | dict | `{}` | strategy parameters, see below |

### `order_book_imbalance` parameters

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `levels` | int | `5` | book levels used for the imbalance calculation |
| `threshold` | float | `0.35` | imbalance above which a signal is produced |
| `max_spread` | float | `0.05` | no signal when the spread is wider than this |
| `min_depth` | float | `50.0` | no signal when the visible depth is below this |
| `mode` | `reversion` \| `momentum` | `reversion` | direction of the trade implied by the imbalance |
| `size_weight` | float | `1.0` | scales the risk budget of the resulting order |
| `price_offset_ticks` | int | `0` | shift the working price by this many ticks (negative = more aggressive) |
| `tick` | float | `0.01` | tick used to round the strategy's own price |
| `take_profit_spreads` | float | `3.0` | close an open position when the mid moved this many spreads in its favour |
| `edge_multiple` | float | `1.0` | an entry needs a recent mid range of at least this many spreads |
| `edge_history` | int | `20` | number of recent snapshots the edge gate looks at |

The imbalance is `(bid_size - ask_size) / (bid_size + ask_size)` over the top
`levels`. In `reversion` mode a bid-heavy book is treated as an overreaction and
traded in the opposite direction; in `momentum` mode it is treated as genuine
pressure and traded with it.

The strategy is **position aware**: it never sends a second order into a
position it already holds. A signal in the direction of the open position is
ignored, a signal against it closes the position (instead of flipping it), and
an open position is closed with a profit once the mid has moved
`take_profit_spreads` spreads in its favour.

**The edge gate.** Before an entry is produced, the recent range of the mid
(the highest minus the lowest mid of the last `edge_history` snapshots) has to
cover the distance to the take-profit target. The required range is

```
required = spread * max(edge_multiple, take_profit_spreads)
```

so the gate is never weaker than the strategy's own profit target: a market
that cannot reach the target can only be closed by the stop, and every round
trip in it loses money by construction. No entry is produced before
`edge_history` snapshots have been collected — an unmeasured market cannot be
shown to pay for a trade. Set `edge_multiple` to `0` to switch the gate off.

### `momentum` parameters

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `lookback` | int | `5` | number of history steps used for the return |
| `threshold` | float | `0.02` | minimum absolute return to produce a signal |
| `max_spread` | float | `0.05` | no signal when the spread is wider than this |
| `size_weight` | float | `1.0` | scales the risk budget of the resulting order |

The alias `imbalance` also resolves to `order_book_imbalance`.

---

## `risk` — hard limits

All of these are validated on load; a value outside the allowed range raises
`ConfigError`.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `bankroll` | float | `1000.0` | starting equity in USDC. Must be > 0 |
| `risk_per_trade` | float | `0.02` | fraction of equity risked per trade (fixed-fractional sizing). In (0, 1] |
| `max_position_per_market` | float | `0.25` | maximum position value per market as a fraction of equity. In (0, 1] and ≤ `max_total_exposure`. A **reduce-only** order (a stop-loss) is exempt |
| `max_total_exposure` | float | `0.60` | maximum total position value as a fraction of equity. In (0, 1]. A **reduce-only** order (a stop-loss) is exempt: a bot that is not allowed to close would hold a losing position |
| `max_daily_loss` | float | `0.10` | daily loss circuit breaker. In (0, 1]. A **reduce-only** order (a stop-loss) is exempt |
| `max_drawdown` | float | `0.25` | peak-to-trough circuit breaker. In (0, 1]. A **reduce-only** order (a stop-loss) is exempt |
| `min_cash_reserve` | float | `0.10` | fraction of cash that may never be spent. In [0, 1). A **reduce-only** order that covers a short is exempt — a short that cannot be covered keeps losing |
| `max_orders_per_minute` | int | `10` | order-rate limit. Must be > 0. A **reduce-only** order (a stop-loss) is exempt |
| `max_orders_per_day` | int | `2000` | daily order-count limit. A **reduce-only** order (a stop-loss) is exempt |
| `max_open_orders` | int | `8` | maximum simultaneously resting orders. A **reduce-only** order (a stop-loss) is exempt: a bot that is not allowed to close would hold a losing position |
| `max_price_deviation` | float | `0.05` | maximum distance between the order price and the reference price; also the stop distance used by the sizing model. In (0, 1]. A **reduce-only** order (a stop-loss, a take-profit) is exempt: it is priced on the touch of the book, and on a cheap token the touch is far from the mid in relative terms — the band would block every exit |
| `min_order_size` | float | `5.0` | minimum order size in shares. Must be > 0 |
| `max_order_size` | float | `500.0` | maximum order size in shares. Must be ≥ `min_order_size` |
| `stop_loss_pct` | float | `0.03` | flatten a position when the price moved this fraction **against the entry price**. In (0, 1] |
| `max_book_participation` | float | `0.25` | an order may never take more than this fraction of the depth that is reachable at its limit price. In (0, 1] |

See [`RISK_CONTROLS.md`](RISK_CONTROLS.md) for the exact behaviour of every limit.

---

## `execution` — order lifecycle

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `order_timeout_s` | float | `30.0` | how long the engine waits for fills before giving up; also the maximum lifetime of a still-resting order before the sweeper pulls it |
| `cancel_on_timeout` | bool | `true` | cancel a still-resting order when the timeout expires. With `false` the order keeps its slot in `max_open_orders` on purpose - the bot then blocks itself once the cap is reached |
| `max_attempts` | int | `3` | submission attempts per order. Must be > 0 |
| `retry_backoff_s` | float | `1.0` | base delay between attempts (`base * attempt`) |
| `duplicate_window_s` | float | `60.0` | window in which an identical order is suppressed |
| `price_tick` | float | `0.01` | default tick size; per-token tick sizes are fetched from the exchange and take precedence |
| `slippage_bps` | float | `20.0` | slippage model used by the simulated venue |
| `latency_ms_mean` | float | `120.0` | mean simulated round-trip latency |
| `latency_ms_std` | float | `40.0` | latency standard deviation |
| `partial_fill_ratio` | float | `0.35` | fraction of an order that fills partially before resting |
| `paper_fill_ratio` | float | `1.0` | fraction of an order that fills in paper mode |

---

## `monitoring` — logging and alerting

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `log_level` | str | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |
| `log_file` | str | `logs/pmbot.log` | log file path |
| `json_logs` | bool | `false` | write one JSON object per log line (for log shippers) |
| `error_threshold` | int | `5` | number of errors in the window that triggers an alert |
| `error_window_s` | float | `300.0` | length of the error-rate window in seconds |
| `alert_webhook` | str \| null | `null` | webhook URL for alerts |
| `heartbeat_interval_s` | float | `30.0` | heartbeat period: how often the run reports "still alive" and how often the quiet-market note is repeated. Must be > 0 |

> **Removed keys.** `network.data_host` was removed after v1.0.0: no client ever
> read it (there is no data-API client in the codebase), so it was a setting
> that looked meaningful but did nothing. Delete it from your local override
> file - unknown keys are rejected on load. `monitoring.heartbeat_interval_s`
> is now actually applied to the heartbeat and quiet-market logging instead of
> being ignored.

---

## Environment variables

Environment variables override the file. Only the ones below are supported —
there is no generic `PMBOT_<SECTION>_<KEY>` mechanism, so that a typo cannot
silently change a risk limit.

| Variable | Overrides |
| --- | --- |
| `PMBOT_CONFIG` | path to the YAML file (default `config/config.yaml`) |
| `PMBOT_MODE` | `mode` |
| `PMBOT_BANKROLL` | `risk.bankroll` |
| `PMBOT_LOG_LEVEL` | `monitoring.log_level` |
| `PMBOT_LOG_FILE` | `monitoring.log_file` |
| `PMBOT_DB_PATH` | `market_data.db_path` |
| `PMBOT_ALERT_WEBHOOK` | `monitoring.alert_webhook` |
| `POLYMARKET_PROXY` | `network.proxy` |
| `POLYMARKET_PRIVATE_KEY` | L1 signing key (credential, not configuration) |
| `POLYMARKET_API_KEY` / `POLYMARKET_API_SECRET` / `POLYMARKET_API_PASSPHRASE` | L2 credentials |

**Important:** a risk limit cannot be changed through the environment. Changing
`risk.*` requires editing the YAML file, which keeps it reviewable in version
control.

---

## CLI overrides

Two things can be overridden per invocation, both explicit and visible in the
command line:

```bash
pmbot --mode paper --bankroll 500 paper --duration 60
```

* `--mode` — `paper` or `live` (the `live` command additionally forces `live`).
* `--bankroll` — starting equity for the run.

Everything else comes from the configuration file.
