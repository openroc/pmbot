# Installation and configuration

This guide takes you from an empty machine to a running paper-trading bot, and
describes what has to change before you enable live trading.

---

## 1. Requirements

| Item | Version | Notes |
| --- | --- | --- |
| Python | ≥ 3.10 | developed and tested on CPython 3.12 (Windows 10 x64) |
| OS | Windows / Linux / macOS | no OS-specific code outside the activation snippet |
| Network | HTTPS to `clob.polymarket.com`, `gamma-api.polymarket.com` | only needed for live data / live trading |
| Disk | ~50 MB | virtualenv + dependencies |

---

## 2. Create the environment

```bash
git clone <your-fork-or-copy> pmbot
cd pmbot

python -m venv .venv
```

Activate it:

```bash
# Windows (PowerShell)
.\.venv\Scripts\Activate.ps1
# Windows (cmd)
.venv\Scripts\activate.bat
# Linux / macOS
source .venv/bin/activate
```

---

## 3. Install dependencies

```bash
pip install -r requirements.txt      # requests, PyYAML
pip install -e .                     # installs the `pmbot` entry point
pip install "py-clob-client>=0.34"   # only required for live trading
pip install pytest pytest-cov        # only required to run the test suite
```

`pip install -e .` needs `setuptools` and `wheel` available in the environment
(`pip install "setuptools>=68" wheel` if the venv does not have them).

If `pip` cannot reach PyPI directly, point it at a mirror:

```bash
pip install -i https://mirrors.aliyun.com/pypi/simple/ -r requirements.txt
```

Verify:

```bash
pmbot doctor --offline
```

Expected output (abbreviated):

```json
{
  "checks": [
    {"name": "config", "ok": true, "detail": "mode=paper, bankroll=1000.0"},
    {"name": "risk-limits", "ok": true, "detail": "max_exposure=0.6, max_daily_loss=0.1"},
    {"name": "credentials", "ok": false, "detail": "neither POLYMARKET_PRIVATE_KEY nor ..."},
    {"name": "py-clob-client", "ok": true, "detail": "installed"}
  ],
  "ok": false
}
```

The credential check fails in paper mode as well — that is expected and harmless.

---

## 4. Configure

The default configuration lives in `config/config.yaml`. Copy it if you want to keep
several profiles:

```bash
cp config/config.yaml config/paper.yaml
cp config/config.yaml config/live.yaml
```

Then edit:

```yaml
mode: paper

# What to trade. Token ids directly...
token_ids: []
# ...or condition ids, resolved to their Yes/No tokens at start-up.
market_ids: []
```

Finding token ids:

```bash
pmbot markets --limit 20          # prints market_id, question, slug and token ids
pmbot book --token <token_id>     # prints mid, spread, imbalance and the top levels
```

Every key is documented in [`CONFIGURATION.md`](CONFIGURATION.md).

---

## 5. Environment variables and secrets

Secrets are read **from the environment only** — they are never written to the YAML
file, never logged, and never included in error messages.

| Variable | Purpose |
| --- | --- |
| `POLYMARKET_PRIVATE_KEY` | L1 signing key (hex, no `0x` needed) |
| `POLYMARKET_API_KEY` | L2 API key |
| `POLYMARKET_API_SECRET` | L2 API secret |
| `POLYMARKET_API_PASSPHRASE` | L2 API passphrase |
| `POLYMARKET_PROXY` | optional HTTP(S) proxy, e.g. `http://127.0.0.1:7890` |
| `PMBOT_MODE` | `paper` or `live` |
| `PMBOT_BANKROLL` | starting bankroll in USDC |
| `PMBOT_LOG_LEVEL` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |
| `PMBOT_LOG_FILE` | log file path |
| `PMBOT_DB_PATH` | market-data recorder database |
| `PMBOT_ALERT_WEBHOOK` | webhook for error-monitoring alerts |

A template is provided in [`.env.example`](../.env.example). On Windows PowerShell:

```powershell
$env:POLYMARKET_PRIVATE_KEY = "0x...."
$env:PMBOT_LOG_LEVEL = "DEBUG"
```

On Linux/macOS:

```bash
export POLYMARKET_PRIVATE_KEY="0x...."
```

> If you have only a private key, the client derives L2 API credentials from it at
> start-up (`create_or_derive_api_creds`), which requires network access. If you
> already have an API key/secret/passphrase trio, set all three — L2-only access
> supports trading but not signing.

---

## 6. Run the offline checks first

```bash
python -m pytest -q                 # 110 tests
python scripts/verify.py            # tests + simulations + determinism report
```

`scripts/verify.py` regenerates `artifacts/test_report.md` and
`artifacts/test_results.json`. Both are reproducible from the recorded seeds.

---

## 7. Paper trade against live market data

```bash
pmbot paper --duration 900
```

Paper mode uses the **real** market data feed and the simulated venue, so it
exercises everything except the exchange's own order matching. Watch for:

* `not executed (<rule>): <reason>` lines — the rule name tells you which limit or
  filter blocked the trade (`max_position_per_market`, `max_total_exposure`,
  `duplicate_order`, `stale_data`, ...);
* `risk block [rule]` warnings from the risk manager;
* the `AppStatus` JSON printed at the end.

Paper mode also writes every book it sees to the recorder database
(`market_data.db_path`, default `data/marketdata.sqlite`), which can be replayed
later:

```bash
pmbot backtest --db data/marketdata.sqlite --token <token_id>
```

---

## 8. Live trading

Only after a paper run you trust:

1. Set the credentials from section 5.
2. Start with a small `risk.bankroll` (the account balance is not the limit — the
   limits in `risk:` are fractions of the bankroll you declare).
3. Review every limit in `docs/RISK_CONTROLS.md`.
4. Run it:

```bash
pmbot live --yes --duration 3600
```

Without `--yes` the command exits with code 3 and prints a "real money" warning;
this is intentional and cannot be bypassed by configuration.

See [`OPERATIONS.md`](OPERATIONS.md) for the operational checklist, monitoring and
the emergency stop procedure.

---

## 9. Upgrading

```bash
pip install -e . --upgrade
python -m pytest -q
```

If the environment is damaged, a clean rebuild is always safe:

```bash
rm -rf .venv          # Windows: Remove-Item -Recurse -Force .venv
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pip install -e .
```

The recorder database (`data/`) and the logs (`logs/`) live outside the environment
and survive a rebuild.

---

## Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| `ModuleNotFoundError: No module named 'pmbot'` | the package is not installed in the active environment — run `pip install -e .` |
| `error: pmbot` … `unknown configuration key` | the YAML contains a key the model does not know; unknown keys are rejected on purpose |
| `doctor` reports `clob-api unreachable` | no outbound access to the CLOB host, or a proxy is required (`network.proxy` / `POLYMARKET_PROXY`) |
| `doctor` reports `py-clob-client not installed` | live order placement is unavailable; install `py-clob-client>=0.34` |
| `live` exits with code 3 | the `--yes` confirmation is missing |
| `risk block [max_total_exposure]` repeatedly | the configured exposure budget is too small for the strategy's sizing — raise the bankroll or lower `risk_per_trade` |
| No trades in a simulation | normal: the scenario's spread exceeded `strategy.max_spread` or its depth was below `strategy.min_depth`; see the note in `artifacts/test_report.md` |
