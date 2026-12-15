# Risk controls

Every control below **fails closed**: when a limit is breached the order is
rejected with a named rule, and nothing is sent to the exchange. Rejections are
logged (`risk block [<rule>] <reason>`), counted in `AppStatus.risk_blocks` and
in the simulation metrics (`risk_violations`).

There are two layers:

* **Portfolio layer** (`risk/manager.py`) — capital allocation, position sizing,
  exposure, loss limits, drawdown, order-rate limits.
* **Order layer** (`risk/guards.py`) — hygiene of each individual order:
  kill switch, duplicates, price bounds, tick grid, size bounds, idempotency.

---

## 1. Position sizing

The base size comes from a fixed-fractional risk model
(`RiskManager.size_order`):

```
risk_amount = equity * risk_per_trade * signal.size_weight
stop_distance = max(risk.max_price_deviation * price, 0.01)
shares = risk_amount / stop_distance
```

With the defaults (equity 1000, `risk_per_trade` 0.02, `max_price_deviation`
0.05, price 0.50) this is `20 / 0.025 = 800` shares, which is then capped by
everything below. The result is floored to two decimals (`ROUND_DOWN`).

### Caps applied to the size

| # | Cap | Source |
| --- | --- | --- |
| 1 | per-market exposure headroom | `risk.max_position_per_market` |
| 2 | visible liquidity × participation | `risk.max_book_participation` |
| 3 | per-order size | `risk.max_order_size` |
| 4 | spendable cash (buys only) | `risk.min_cash_reserve` |

**Per-market headroom.** The limit is a market value (fraction of equity):
`cap_shares = equity * max_position_per_market / price`. The headroom is
`cap_shares - |current position|`. Long and short positions are treated
symmetrically — a short consumes the same budget as a long.

**Closing trades are always allowed.** A trade that *reduces* the position (sell
a long, buy to cover a short) may always close the whole position; on top of
that it may open a new position up to the same limit. A system must never be
prevented from flattening a risky position by an exposure rule.

**Liquidity-aware sizing.** The engine passes the visible depth of the *traded*
side (top 3 levels) into the sizing call, and the size is capped at
`max_book_participation` (25% by default) of it. An order that swallows the
book would pay far more than the touch price, so the size is reduced instead —
this is a size reduction inside the sizing model, not a rejection.

---

## 2. Portfolio-level limits (`RiskManager.check_limits`)

Evaluated in this order, before every order:

| Rule | Trigger | Effect |
| --- | --- | --- |
| `max_daily_loss` | `daily_loss_fraction > risk.max_daily_loss` | all new orders rejected until the next trading day (the day counter resets on a date change) |
| `max_drawdown` | `drawdown > risk.max_drawdown` (peak-to-trough from the day's peak equity) | all new orders rejected |
| `max_total_exposure` | `total_exposure > risk.max_total_exposure` | all new orders rejected |
| `max_orders_per_minute` | orders in the last 60 s ≥ `risk.max_orders_per_minute` | all new orders rejected |
| `max_orders_per_day` | orders today ≥ `risk.max_orders_per_day` | all new orders rejected |

The loss and drawdown breakers are portfolio-wide and do not reset when a
position is closed — they reset when the trading day rolls over (local date).

**A reduce-only order is exempt from every limit in this section** (and from
the per-order evaluation below). A closing order only ever shrinks the risk it
is measured against, so a stop-loss must not be refused by the very exposure it
is meant to remove. This was not theoretical: a paper run logged

```
stop-loss not executed (max_total_exposure): total exposure 62.56% exceeds limit 60.00%
```

and the bot kept holding the position it was trying to escape. Stopping
trading altogether stays the kill switch's job.

### Per-order evaluation (`RiskManager.evaluate`)

| Rule | Trigger |
| --- | --- |
| `non_positive_size` | computed size ≤ 0 |
| `nothing_to_close` | a reduce-only order that does not reduce anything (no opposite position) |
| `no_equity` | portfolio equity ≤ 0 |
| `min_cash_reserve` | buy cost > cash − reserve |
| `max_position_per_market` | size > per-market headroom (both directions) |
| `max_total_exposure` | projected exposure value > `equity * max_total_exposure` |

Two conditions survive the reduce-only exemption, because they are about the
order itself and not about the risk it adds: the size must be positive
(`non_positive_size`), and there must actually be a position to reduce
(`nothing_to_close`). A stale close signal that reduces nothing must not be
waved through on the strength of the exemption.

---

## 3. Pre-trade guards (`GuardSet.validate`)

| Rule | Trigger |
| --- | --- |
| `kill_switch` | the kill switch is engaged — no new orders at all |
| `max_open_orders` | already `risk.max_open_orders` resting orders |
| `duplicate_order` | an identical order (token, side, price, size — SHA-256 fingerprint) was sent within `execution.duplicate_window_s` |
| `price_out_of_range` | price ≤ 0 or ≥ 1 |
| `price_tick` | price is not a multiple of the token's tick size |
| `max_price_deviation` | the price deviates from the reference (book mid) by more than `risk.max_price_deviation`. A reduce-only closing order is exempt — it is priced on the touch, and on a cheap token the touch is far from the mid in relative terms |
| `min_order_size` | size < `risk.min_order_size` |
| `max_order_size` | size > `risk.max_order_size` |

The tick size is per token: it is fetched from the exchange at start-up
(`/tick-size`, values 0.1 / 0.01 / 0.001 / 0.0001) and falls back to
`execution.price_tick` if the lookup fails.

---

## 4. Defensive stop-loss

The fixed-fractional sizing model assumes the position is closed at the planned
stop distance. **Nothing on a CLOB enforces that.** The risk manager therefore
checks every open position on every update and asks the execution engine to
flatten it when the price moved against the position by `risk.stop_loss_pct`
**of its entry price**:

```
stop_distance = entry_price * risk.stop_loss_pct
move = (mark - entry_price) for a long, (entry_price - mark) for a short
if move <= -stop_distance  →  Action.CLOSE signal
```

The stop is deliberately relative to the entry price and not to the portfolio
equity. An equity-based stop does not scale with the position it protects: 2% of
a 1 000 USD equity is 20 USD, which a 230 USD position only reaches after an
8.6% price move — the stop never fires while the position bleeds. Relative to
the entry price the stop means the same thing for a 5 USD position and for a
5 000 USD one.

> **Note the two different distances.** The *sizing* model still uses
> `risk.max_price_deviation` as its planned stop distance (that is how the
> number of shares is computed), while the *defensive stop* uses
> `risk.stop_loss_pct`. Keep `stop_loss_pct` at or below `max_price_deviation`
> so the protective stop is not wider than the risk the position was sized for.

This is wired into both the backtest loop and the live/paper application loop.
The stop is emitted as a normal signal, so it passes through the same guards and
risk evaluation as any other order — including the guarantee that closing a
position is always permitted.

---

## 5. Duplicate orders and unintended trades

Four independent mechanisms:

1. **Idempotency key.** Every order gets a `client_order_id` before it is sent
   and the *same* key is reused for every retry attempt, so a retry can never
   create a second order.
2. **Duplicate window.** The fingerprint of every sent order is remembered for
   `execution.duplicate_window_s` (60 s). An identical order inside that window
   is rejected with `duplicate_order`.
3. **Kill switch.** Engaged automatically after
   `network.circuit_failure_threshold` consecutive submission failures, and
   manually by an operator. While engaged, no new order is sent. It is only
   released by an explicit operator action.
4. **One action per token per iteration.** The trading loop skips a token that
   was already traded in the same iteration, so a stop-loss cannot fire on a
   token the strategy just opened.

---

## 6. Unexpected market conditions

| Condition | Protection |
| --- | --- |
| stale market data | `market_data.max_staleness_s` — a book older than that is skipped (`stale_data`), the strategy never sees it |
| wide spread | `strategy.max_spread` — no signal is produced |
| thin book | `strategy.min_depth` — no signal is produced |
| sudden liquidity loss | `risk.max_book_participation` caps the size; the minimum order size keeps dust orders out |
| price gaps | `risk.max_price_deviation` rejects entry orders far from the reference price (a closing order is exempt) |
| the portfolio is over its own limits | the loss, drawdown and exposure breakers stop **new** positions; a closing order is exempt, so the bot can always flatten |
| API outage / 5xx storm | circuit breaker in `ResilientSession` stops hammering the endpoint; the breaker resets after `network.circuit_reset_s` |
| rate limiting (429) | token-bucket limiter + `Retry-After` backoff; `RateLimitError` after the retries are exhausted |
| exchange rejects the order | recorded as `order_rejected`, counted, and reported; the order is not silently retried as a new order |
| partial fills | the remainder rests; the fill price is the VWAP of the filled portion and the portfolio is updated with the actual size |
| network interruption during submission | retried on transient errors with the same idempotency key; auth errors fail fast |

---

## 7. Kill switch — how to use it

Automatic engagement:

```python
app.guards.engage_kill_switch("manual stop")
```

While the switch is engaged, `guards.validate()` rejects every order with the
rule `kill_switch`. Resting orders are cancelled by
`ExecutionEngine.cancel_all_open()` (called automatically on shutdown).

Releasing it is an explicit operator action:

```python
app.guards.release_kill_switch()
```

---

## 8. Recommended starting values

| Setting | Conservative start |
| --- | --- |
| `risk.bankroll` | the amount you are willing to lose, not your full balance |
| `risk.risk_per_trade` | 0.01 – 0.02 |
| `risk.max_position_per_market` | 0.10 – 0.25 |
| `risk.max_total_exposure` | 0.30 – 0.60 |
| `risk.max_daily_loss` | 0.03 – 0.05 for a first live run |
| `risk.max_drawdown` | 0.10 – 0.15 |
| `risk.stop_loss_pct` | 0.02 – 0.03 (fraction of the **entry price**, not of the equity) |
| `risk.max_book_participation` | 0.10 – 0.25 |

The defaults in `config/config.yaml` are deliberately conservative but were
chosen for the *simulation* environment; for a first live run, lower the daily
loss and drawdown limits.

---

## 9. What the risk system does not do

* It does not guarantee profit, and the backtested numbers are not a forecast.
* It does not protect against exchange outages beyond the circuit breaker, and it
  does not protect against a venue that matches orders differently from the
  simulated model.
* It does not hedge; all positions are directional per token.
* It does not detect a manipulated or stale feed beyond the staleness window and
  the spread/depth filters.
