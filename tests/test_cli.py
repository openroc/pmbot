"""CLI behaviour."""
from __future__ import annotations

import json
from pathlib import Path

from pmbot.cli import main


def test_simulate_command_writes_json(tmp_path, capsys):
    out = tmp_path / "sim.json"
    exit_code = main(
        [
            "--config",
            "config/config.yaml",
            "simulate",
            "--scenario",
            "calm",
            "--seed",
            "7",
            "--steps",
            "50",
            "--out",
            str(out),
        ]
    )
    assert exit_code == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["metrics"]["final_equity"] > 0
    assert payload["books_processed"] == 50
    assert "metrics" in payload


def test_simulate_is_reproducible(tmp_path, capsys):
    results = []
    for _ in range(2):
        main(
            [
                "--config",
                "config/config.yaml",
                "simulate",
                "--scenario",
                "volatile",
                "--seed",
                "13",
                "--steps",
                "80",
            ]
        )
        results.append(json.loads(capsys.readouterr().out))
    assert results[0]["metrics"] == results[1]["metrics"]


def test_doctor_offline_runs(capsys):
    exit_code = main(["--config", "config/config.yaml", "doctor", "--offline"])
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload["checks"], list)
    assert exit_code in (0, 1)


def test_live_requires_confirmation(capsys):
    exit_code = main(["--config", "config/config.yaml", "live"])
    assert exit_code == 3
    assert "real money" in capsys.readouterr().err
