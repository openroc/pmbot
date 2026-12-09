"""Configuration loading and validation."""
from __future__ import annotations

import pytest

from pmbot.config import RiskConfig, Settings
from pmbot.errors import ConfigError


def write_config(tmp_path, text: str):
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_defaults_are_valid():
    settings = Settings()
    assert settings.validate() is settings
    assert settings.risk.bankroll > 0
    assert settings.mode == "paper"


def test_load_yaml_roundtrip(tmp_path):
    path = write_config(
        tmp_path,
        """
mode: simulation
risk:
  bankroll: 250.0
  max_total_exposure: 0.4
strategy:
  name: momentum
  params:
    lookback: 3
""",
    )
    settings = Settings.load(path)
    assert settings.mode == "simulation"
    assert settings.risk.bankroll == 250.0
    assert settings.risk.max_total_exposure == 0.4
    assert settings.strategy.name == "momentum"
    assert settings.strategy.params == {"lookback": 3}


def test_unknown_key_is_rejected(tmp_path):
    path = write_config(tmp_path, "risk:\n  not_a_real_limit: 1\n")
    with pytest.raises(ConfigError):
        Settings.load(path)


def test_invalid_exposure_is_rejected(tmp_path):
    path = write_config(tmp_path, "risk:\n  max_total_exposure: 1.5\n")
    with pytest.raises(ConfigError):
        Settings.load(path)


def test_position_limit_cannot_exceed_total_exposure():
    config = RiskConfig(max_position_per_market=0.9, max_total_exposure=0.5)
    with pytest.raises(ConfigError):
        config.validate()


def test_missing_file_raises(tmp_path):
    with pytest.raises(ConfigError):
        Settings.load(tmp_path / "nope.yaml")


def test_environment_overrides(monkeypatch, tmp_path):
    path = write_config(tmp_path, "mode: paper\nrisk:\n  bankroll: 100.0\n")
    monkeypatch.setenv("PMBOT_MODE", "simulation")
    monkeypatch.setenv("PMBOT_BANKROLL", "777.0")
    settings = Settings.load(path)
    assert settings.mode == "simulation"
    assert settings.risk.bankroll == 777.0


def test_proxy_environment_override(monkeypatch, tmp_path):
    path = write_config(tmp_path, "mode: paper\n")
    monkeypatch.setenv("POLYMARKET_PROXY", "http://127.0.0.1:7890")
    settings = Settings.load(path)
    assert settings.network.proxy == "http://127.0.0.1:7890"


def test_staleness_must_exceed_poll_interval(tmp_path):
    path = write_config(
        tmp_path,
        "market_data:\n  poll_interval_s: 10\n  max_staleness_s: 5\n",
    )
    with pytest.raises(ConfigError):
        Settings.load(path)
