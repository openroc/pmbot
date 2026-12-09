# pmbot verification report

- Generated: `2026-12-09T04:43:40+00:00`
- Python: `3.12.13`
- Platform: `Windows 10 (AMD64)`
- Command: `python scripts/verify.py`

## Test suite

| metric | value |
| --- | --- |
| exit code | 0 |
| tests collected | 110 |
| passed | 110 |
| failed | 0 |
| errors | 0 |
| skipped | 0 |
| duration | 6.947 s |

### Test files

| test | outcome | duration (s) |
| --- | --- | --- |
| `tests/test_app.py` | 4/4 passed | |
| `tests/test_cli.py` | 4/4 passed | |
| `tests/test_clob_client.py` | 6/6 passed | |
| `tests/test_config.py` | 9/9 passed | |
| `tests/test_engine.py` | 9/9 passed | |
| `tests/test_guards.py` | 11/11 passed | |
| `tests/test_http.py` | 9/9 passed | |
| `tests/test_live_path.py` | 6/6 passed | |
| `tests/test_marketdata.py` | 6/6 passed | |
| `tests/test_monitoring.py` | 4/4 passed | |
| `tests/test_paper_broker.py` | 8/8 passed | |
| `tests/test_risk.py` | 13/13 passed | |
| `tests/test_simulation.py` | 11/11 passed | |
| `tests/test_strategy.py` | 10/10 passed | |

No failing tests.

## Simulations (synthetic market data)

| scenario | seed | steps | reject rate | fill ratio | trades | return | max DD | Sharpe | risk blocks | exit |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| calm | 42 | 400 | 0.0 | 1.0 | 22 | 1.64% | 9.83% | 0.155 | 101 | 0 |
| volatile | 13 | 400 | 0.0 | 1.0 | 1 | -3.09% | 23.73% | 0.197 | 67 | 0 |
| illiquid | 7 | 400 | 0.0 | 1.0 | 0 | 0.00% | 0.00% | 0.000 | 0 | 0 |
| stressed | 99 | 400 | 0.25 | 0.6 | 0 | 0.00% | 0.00% | 0.000 | 0 | 0 |

`risk blocks` counts actions the risk manager rejected (named rule, no order sent). A scenario with zero trades and zero blocks means the market filters fired on every step: the spread was wider than `strategy.max_spread` or the visible depth was below `strategy.min_depth`, which is the intended fail-safe behaviour.

## Determinism check

- Two consecutive runs of the same seeded simulation produced identical output (sha256[:16] = `2ac490867fb946c8`).

## Environment constraints

- This machine has no outbound internet access to clob.polymarket.com / gamma-api.polymarket.com, so live API calls and live paper trading could not be executed here; every live code path is covered by mocked-transport unit tests.
- All simulations above use synthetic market data generated in-process and are fully reproducible from the recorded seed.
