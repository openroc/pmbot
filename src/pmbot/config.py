"""Configuration model.

Settings come from a YAML file (``config/config.yaml`` by default), are
overridden by environment variables, and are validated on load so that a
broken configuration fails fast at start-up rather than mid-trade.

Environment overrides
---------------------
``PMBOT_MODE``              ``paper`` | ``live``
``PMBOT_CONFIG``            path to the YAML config
``PMBOT_BANKROLL``          starting bankroll in USDC
``PMBOT_LOG_LEVEL``         DEBUG | INFO | WARNING | ERROR
``PMBOT_LOG_FILE``          log file path
``PMBOT_DB_PATH``           market-data recorder database
``POLYMARKET_PRIVATE_KEY``  L1/L2 signing key (never logged)
``POLYMARKET_API_KEY``      derived API key
``POLYMARKET_API_SECRET``   derived API secret
``POLYMARKET_API_PASSPHRASE`` derived API passphrase
``POLYMARKET_PROXY``        proxy for all HTTP calls, e.g. ``http://127.0.0.1:7890``
``PMBOT_ALERT_WEBHOOK``     optional webhook for error-monitoring alerts
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any, Mapping

from .errors import ConfigError

DEFAULT_CONFIG_PATH = Path("config/config.yaml")


# Explicit field types.  The module uses ``from __future__ import annotations``,
# so runtime annotations are strings; an explicit map keeps coercion simple and
# avoids evaluating annotations.
FIELD_TYPES: dict[str, dict[str, Any]] = {
    "NetworkConfig": {
        "clob_host": str, "gamma_host": str,
        "request_timeout_s": float, "max_retries": int, "backoff_base_s": float,
        "backoff_max_s": float, "rate_limit_per_s": float,
        "circuit_failure_threshold": int, "circuit_reset_s": float,
        "proxy": str, "user_agent": str,
    },
    "MarketDataConfig": {
        "poll_interval_s": float, "max_staleness_s": float, "record": bool,
        "db_path": str, "history_window": int,
        "max_poll_failures": int, "max_book_age_s": float,
    },
    "StrategyConfig": {"name": str, "params": dict},
    "RiskConfig": {
        "bankroll": float, "risk_per_trade": float, "max_position_per_market": float,
        "max_total_exposure": float, "max_daily_loss": float, "max_drawdown": float,
        "min_cash_reserve": float, "max_orders_per_minute": int, "max_orders_per_day": int,
        "max_open_orders": int, "max_price_deviation": float,
        "min_order_size": float, "max_order_size": float, "stop_loss_pct": float,
        "max_book_participation": float,
    },
    "ExecutionConfig": {
        "order_timeout_s": float, "cancel_on_timeout": bool, "max_attempts": int,
        "retry_backoff_s": float, "duplicate_window_s": float, "price_tick": float,
        "slippage_bps": float, "latency_ms_mean": float, "latency_ms_std": float,
        "partial_fill_ratio": float, "paper_fill_ratio": float,
    },
    "MonitoringConfig": {
        "log_level": str, "log_file": str, "json_logs": bool, "error_threshold": int,
        "error_window_s": float, "alert_webhook": str, "heartbeat_interval_s": float,
    },
}


def _coerce(value: Any, target_type: Any) -> Any:
    """Best-effort conversion of a YAML/env value into the annotated type."""
    if value is None:
        return None
    if target_type is bool:
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)
    if target_type is int:
        return int(value)
    if target_type is float:
        return float(value)
    if target_type is str:
        return str(value)
    if target_type in (dict, list):
        if not isinstance(value, target_type):
            raise ConfigError(f"expected {target_type.__name__}, got {type(value).__name__}")
        return value
    return value


def build_dataclass(cls: type, data: Mapping[str, Any]) -> Any:
    """Instantiate a dataclass from a mapping, rejecting unknown keys."""
    known = {f.name for f in fields(cls)}
    types = FIELD_TYPES.get(cls.__name__, {})
    kwargs: dict[str, Any] = {}
    for key, value in (data or {}).items():
        if key not in known:
            raise ConfigError(f"unknown configuration key '{key}' for {cls.__name__}")
        kwargs[key] = _coerce(value, types.get(key, str))
    return cls(**kwargs)


@dataclass
class NetworkConfig:
    """HTTP transport tuning."""

    clob_host: str = "https://clob.polymarket.com"
    gamma_host: str = "https://gamma-api.polymarket.com"
    request_timeout_s: float = 10.0
    max_retries: int = 3
    backoff_base_s: float = 0.5
    backoff_max_s: float = 8.0
    rate_limit_per_s: float = 8.0
    circuit_failure_threshold: int = 5
    circuit_reset_s: float = 30.0
    proxy: str | None = None
    user_agent: str = "pmbot/1.0"


@dataclass
class MarketDataConfig:
    """Market-data collection settings.

    Two very different things used to be measured by one number:

    ``max_staleness_s``
        *Soft* threshold.  The CLOB stamps a book with the moment it last
        **changed**, so a book that is older than this limit usually means
        "the market did not move", not "the data is broken".  It is reported
        (heartbeat, quiet-market log) but it never blocks trading.

    ``max_book_age_s``
        *Hard* limit.  A book that is older than this is treated as broken
        (the market probably ended long ago) and is not traded on.

    ``max_poll_failures``
        How many consecutive failed polls are tolerated before the
        market-data feed is declared broken and the run is aborted.  This -
        and not the book age - is what identifies a failing feed.
    """

    poll_interval_s: float = 2.0
    max_staleness_s: float = 15.0
    record: bool = True
    db_path: str = "data/marketdata.sqlite"
    history_window: int = 200
    max_poll_failures: int = 5
    max_book_age_s: float = 3600.0


@dataclass
class StrategyConfig:
    """Strategy selection and parameters."""

    name: str = "order_book_imbalance"
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class RiskConfig:
    """Hard risk limits. Every value is validated in :meth:`RiskConfig.validate`."""

    bankroll: float = 1000.0
    risk_per_trade: float = 0.02
    max_position_per_market: float = 0.25
    max_total_exposure: float = 0.60
    max_daily_loss: float = 0.10
    max_drawdown: float = 0.25
    min_cash_reserve: float = 0.10
    max_orders_per_minute: int = 10
    max_orders_per_day: int = 2000
    max_open_orders: int = 8
    max_price_deviation: float = 0.05
    min_order_size: float = 5.0
    max_order_size: float = 500.0
    # Stop distance as a fraction of the *entry price* of a position, not of
    # the portfolio equity: a stop has to scale with the position it
    # protects.  This is the distance of the *defensive* stop; the sizing
    # model keeps using ``max_price_deviation`` as its planned stop distance
    # (see ``RiskManager.size_order_explained``), so keep this value at or
    # below ``max_price_deviation``.
    stop_loss_pct: float = 0.03
    max_book_participation: float = 0.25

    def validate(self) -> None:
        if self.bankroll <= 0:
            raise ConfigError("risk.bankroll must be > 0")
        if not 0 < self.risk_per_trade <= 1:
            raise ConfigError("risk.risk_per_trade must be in (0, 1]")
        if not 0 < self.max_position_per_market <= 1:
            raise ConfigError("risk.max_position_per_market must be in (0, 1]")
        if not 0 < self.max_total_exposure <= 1:
            raise ConfigError("risk.max_total_exposure must be in (0, 1]")
        if not 0 < self.max_daily_loss <= 1:
            raise ConfigError("risk.max_daily_loss must be in (0, 1]")
        if not 0 < self.max_drawdown <= 1:
            raise ConfigError("risk.max_drawdown must be in (0, 1]")
        if not 0 <= self.min_cash_reserve < 1:
            raise ConfigError("risk.min_cash_reserve must be in [0, 1)")
        if self.max_position_per_market > self.max_total_exposure:
            raise ConfigError("risk.max_position_per_market must not exceed max_total_exposure")
        if self.max_orders_per_minute <= 0:
            raise ConfigError("risk.max_orders_per_minute must be > 0")
        if self.min_order_size <= 0:
            raise ConfigError("risk.min_order_size must be > 0")
        if self.max_order_size < self.min_order_size:
            raise ConfigError("risk.max_order_size must be >= min_order_size")
        if not 0 < self.max_price_deviation <= 1:
            raise ConfigError("risk.max_price_deviation must be in (0, 1]")
        if not 0 < self.stop_loss_pct <= 1:
            raise ConfigError("risk.stop_loss_pct must be in (0, 1]")
        if not 0 < self.max_book_participation <= 1:
            raise ConfigError("risk.max_book_participation must be in (0, 1]")


@dataclass
class ExecutionConfig:
    """Order lifecycle settings."""

    order_timeout_s: float = 30.0
    cancel_on_timeout: bool = True
    max_attempts: int = 3
    retry_backoff_s: float = 1.0
    duplicate_window_s: float = 60.0
    price_tick: float = 0.01
    slippage_bps: float = 20.0
    latency_ms_mean: float = 120.0
    latency_ms_std: float = 40.0
    partial_fill_ratio: float = 0.35
    paper_fill_ratio: float = 1.0


@dataclass
class MonitoringConfig:
    """Logging and error monitoring."""

    log_level: str = "INFO"
    log_file: str = "logs/pmbot.log"
    json_logs: bool = False
    error_threshold: int = 5
    error_window_s: float = 300.0
    alert_webhook: str | None = None
    heartbeat_interval_s: float = 30.0


@dataclass
class Settings:
    """Top-level configuration."""

    mode: str = "paper"
    market_ids: list[str] = field(default_factory=list)
    token_ids: list[str] = field(default_factory=list)
    network: NetworkConfig = field(default_factory=NetworkConfig)
    market_data: MarketDataConfig = field(default_factory=MarketDataConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    monitoring: MonitoringConfig = field(default_factory=MonitoringConfig)
    # Path of the configuration file the settings were loaded from (empty
    # when the settings were built in memory).
    config_path: str = field(default="", init=False)

    # -- validation --------------------------------------------------------
    def validate(self) -> "Settings":
        if self.mode not in {"paper", "live", "backtest", "simulation"}:
            raise ConfigError("mode must be one of: paper, live, backtest, simulation")
        self.risk.validate()
        if self.network.max_retries < 0:
            raise ConfigError("network.max_retries must be >= 0")
        if self.network.request_timeout_s <= 0:
            raise ConfigError("network.request_timeout_s must be > 0")
        if self.network.circuit_failure_threshold <= 0:
            raise ConfigError("network.circuit_failure_threshold must be > 0")
        if self.market_data.poll_interval_s <= 0:
            raise ConfigError("market_data.poll_interval_s must be > 0")
        if self.market_data.max_staleness_s <= self.market_data.poll_interval_s:
            raise ConfigError("market_data.max_staleness_s must exceed poll_interval_s")
        if self.market_data.max_book_age_s <= self.market_data.max_staleness_s:
            raise ConfigError("market_data.max_book_age_s must exceed max_staleness_s")
        if self.market_data.max_poll_failures < 1:
            raise ConfigError("market_data.max_poll_failures must be >= 1")
        if self.market_data.history_window < 2:
            # A window of 0 silently drops every sample, a window of 1 makes
            # ``deque(maxlen=...)`` raise; both are configuration mistakes.
            raise ConfigError("market_data.history_window must be >= 2")
        if self.monitoring.heartbeat_interval_s <= 0:
            raise ConfigError("monitoring.heartbeat_interval_s must be > 0")
        if self.execution.max_attempts <= 0:
            raise ConfigError("execution.max_attempts must be > 0")
        if self.execution.price_tick <= 0:
            raise ConfigError("execution.price_tick must be > 0")
        return self

    @property
    def is_live(self) -> bool:
        return self.mode == "live"

    # -- loading -----------------------------------------------------------
    @classmethod
    def load(cls, path: str | Path | None = None) -> "Settings":
        """Load settings from YAML plus environment overrides.

        A missing configuration file is always an error - whether the path
        was passed explicitly, came from ``PMBOT_CONFIG`` or is the default.
        Silently falling back to the built-in defaults would start the bot
        with limits and a bankroll the operator never asked for.
        """
        cfg_path = Path(path or os.environ.get("PMBOT_CONFIG", DEFAULT_CONFIG_PATH))
        if not cfg_path.exists():
            raise ConfigError(f"configuration file not found: {cfg_path}")
        raw = _read_yaml(cfg_path)

        settings = _merge_env(raw)
        settings.config_path = str(cfg_path)
        return cls.validate(settings)  # type: ignore[arg-type]


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover
        raise ConfigError("PyYAML is required to read configuration files") from exc
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        raise ConfigError(f"failed to parse YAML config {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"configuration root must be a mapping, got {type(data).__name__}")
    return data


def _merge_env(raw: dict[str, Any]) -> Settings:
    data = dict(raw)
    sections = {
        "network": NetworkConfig,
        "market_data": MarketDataConfig,
        "strategy": StrategyConfig,
        "risk": RiskConfig,
        "execution": ExecutionConfig,
        "monitoring": MonitoringConfig,
    }
    kwargs: dict[str, Any] = {}
    top_fields = {f.name for f in fields(Settings) if f.init}
    for key, value in data.items():
        if key in sections:
            kwargs[key] = build_dataclass(sections[key], value)
        elif key in top_fields:
            kwargs[key] = _coerce(value, {"market_ids": list, "token_ids": list}.get(key, str))
        else:
            raise ConfigError(f"unknown configuration section/key '{key}'")

    env = os.environ
    if "PMBOT_MODE" in env:
        kwargs["mode"] = env["PMBOT_MODE"]
    if "PMBOT_BANKROLL" in env:
        kwargs.setdefault("risk", RiskConfig())
        kwargs["risk"].bankroll = float(env["PMBOT_BANKROLL"])
    if "PMBOT_LOG_LEVEL" in env:
        kwargs.setdefault("monitoring", MonitoringConfig())
        kwargs["monitoring"].log_level = env["PMBOT_LOG_LEVEL"]
    if "PMBOT_LOG_FILE" in env:
        kwargs.setdefault("monitoring", MonitoringConfig())
        kwargs["monitoring"].log_file = env["PMBOT_LOG_FILE"]
    if "PMBOT_DB_PATH" in env:
        kwargs.setdefault("market_data", MarketDataConfig())
        kwargs["market_data"].db_path = env["PMBOT_DB_PATH"]
    if "POLYMARKET_PROXY" in env:
        kwargs.setdefault("network", NetworkConfig())
        kwargs["network"].proxy = env["POLYMARKET_PROXY"]
    if "PMBOT_ALERT_WEBHOOK" in env:
        kwargs.setdefault("monitoring", MonitoringConfig())
        kwargs["monitoring"].alert_webhook = env["PMBOT_ALERT_WEBHOOK"]
    return Settings(**kwargs)  # type: ignore[arg-type]


__all__ = [
    "Settings",
    "NetworkConfig",
    "MarketDataConfig",
    "StrategyConfig",
    "RiskConfig",
    "ExecutionConfig",
    "MonitoringConfig",
    "DEFAULT_CONFIG_PATH",
]
