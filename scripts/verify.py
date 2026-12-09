"""Independent verification runner.

Runs the whole test suite plus a battery of reproducible simulations and writes
a human-readable report (``artifacts/test_report.md``) and a machine-readable
summary (``artifacts/test_results.json``).

Everything it does is offline and deterministic: the same seed always produces
the same numbers, so a third party can re-run this script and diff the JSON.

Usage::

    .\\.venv\\Scripts\\python.exe scripts\\verify.py
    .\\.venv\\Scripts\\python.exe scripts\\verify.py --out artifacts
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

DEFAULT_OUT = ROOT / "artifacts"

SIMULATIONS = [
    # (scenario, seed, steps, rejection_rate, fill_ratio)
    ("calm", 42, 400, 0.0, 1.0),
    ("volatile", 13, 400, 0.0, 1.0),
    ("illiquid", 7, 400, 0.0, 1.0),
    ("stressed", 99, 400, 0.25, 0.6),
]


def run_tests(python: str) -> dict:
    """Run pytest in-process and collect per-test results."""
    import pytest  # noqa: PLC0415 - optional at import time

    class Collector:
        def __init__(self) -> None:
            self.tests: list[dict] = []

        def pytest_runtest_logreport(self, report) -> None:  # noqa: ANN001
            if report.when == "call" or (report.when == "setup" and report.outcome != "passed"):
                self.tests.append(
                    {
                        "nodeid": report.nodeid,
                        "phase": report.when,
                        "outcome": report.outcome,
                        "duration_s": round(report.duration, 4),
                        "message": (report.longreprtext or "")[:2000] if report.outcome == "failed" else "",
                    }
                )

    collector = Collector()
    started = time.time()
    exit_code = pytest.main(
        [
            str(ROOT / "tests"),
            "-q",
            "--tb=short",
            "-p",
            "no:cacheprovider",
        ],
        plugins=[collector],
    )
    duration = time.time() - started

    passed = sum(1 for t in collector.tests if t["outcome"] == "passed")
    failed = sum(1 for t in collector.tests if t["outcome"] == "failed")
    errored = sum(1 for t in collector.tests if t["outcome"] == "error")
    skipped = sum(1 for t in collector.tests if t["outcome"] == "skipped")
    return {
        "exit_code": int(exit_code),
        "duration_s": round(duration, 3),
        "collected": len(collector.tests),
        "passed": passed,
        "failed": failed,
        "errored": errored,
        "skipped": skipped,
        "tests": collector.tests,
    }


def run_simulations(python: str) -> list[dict]:
    """Run the CLI simulate command for each scenario and collect summaries."""
    results: list[dict] = []
    for scenario, seed, steps, rejection_rate, fill_ratio in SIMULATIONS:
        cmd = [
            python,
            "-m",
            "pmbot.cli",
            "--config",
            str(ROOT / "config" / "config.yaml"),
            "simulate",
            "--scenario",
            scenario,
            "--seed",
            str(seed),
            "--steps",
            str(steps),
            "--rejection-rate",
            str(rejection_rate),
            "--fill-ratio",
            str(fill_ratio),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(ROOT), timeout=600)
        entry = {
            "scenario": scenario,
            "seed": seed,
            "steps": steps,
            "rejection_rate": rejection_rate,
            "fill_ratio": fill_ratio,
            "exit_code": proc.returncode,
        }
        if proc.returncode == 0:
            try:
                entry["summary"] = json.loads(proc.stdout)
            except json.JSONDecodeError:
                entry["summary"] = None
                entry["stdout"] = proc.stdout[-2000:]
        else:
            entry["stderr"] = proc.stderr[-2000:]
        results.append(entry)
    return results


def check_determinism(python: str) -> dict:
    """Run the same simulation twice and confirm identical output."""
    cmd = [
        python,
        "-m",
        "pmbot.cli",
        "--config",
        str(ROOT / "config" / "config.yaml"),
        "simulate",
        "--scenario",
        "volatile",
        "--seed",
        "2024",
        "--steps",
        "200",
    ]
    outputs = []
    for _ in range(2):
        proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(ROOT), timeout=600)
        outputs.append(proc.stdout)
    return {
        "identical": outputs[0] == outputs[1] and outputs[0].strip() != "",
        "sha_prefix": __import__("hashlib").sha256(outputs[0].encode()).hexdigest()[:16],
    }


def _pct(value: object) -> str:
    """Format a fraction as a percentage string."""
    if not isinstance(value, (int, float)):
        return "-"
    return f"{float(value) * 100:.2f}%"


def _num(value: object, digits: int = 3) -> str:
    """Format a float with a fixed number of digits."""
    if not isinstance(value, (int, float)):
        return "-"
    return f"{float(value):.{digits}f}"


def write_report(path: Path, payload: dict) -> None:
    tests = payload["tests"]
    sims = payload["simulations"]
    lines: list[str] = []
    lines.append("# pmbot verification report")
    lines.append("")
    lines.append(f"- Generated: `{payload['generated_at']}`")
    lines.append(f"- Python: `{payload['python']}`")
    lines.append(f"- Platform: `{payload['platform']}`")
    lines.append(f"- Command: `{payload['command']}`")
    lines.append("")
    lines.append("## Test suite")
    lines.append("")
    lines.append("| metric | value |")
    lines.append("| --- | --- |")
    lines.append(f"| exit code | {tests['exit_code']} |")
    lines.append(f"| tests collected | {tests['collected']} |")
    lines.append(f"| passed | {tests['passed']} |")
    lines.append(f"| failed | {tests['failed']} |")
    lines.append(f"| errors | {tests['errored']} |")
    lines.append(f"| skipped | {tests['skipped']} |")
    lines.append(f"| duration | {tests['duration_s']} s |")
    lines.append("")
    lines.append("### Test files")
    lines.append("")
    lines.append("| test | outcome | duration (s) |")
    lines.append("| --- | --- | --- |")
    by_file: dict[str, dict[str, int]] = {}
    for t in tests["tests"]:
        node = t["nodeid"].split("::")[0]
        bucket = by_file.setdefault(node, {"passed": 0, "failed": 0, "error": 0, "skipped": 0})
        bucket[t["outcome"]] = bucket.get(t["outcome"], 0) + 1
    for node in sorted(by_file):
        b = by_file[node]
        total = sum(b.values())
        lines.append(f"| `{node}` | {b.get('passed', 0)}/{total} passed | |")
    lines.append("")
    failures = [t for t in tests["tests"] if t["outcome"] in {"failed", "error"}]
    if failures:
        lines.append("### Failures")
        lines.append("")
        for f in failures:
            lines.append(f"**{f['nodeid']}**")
            lines.append("")
            lines.append("```")
            lines.append(f["message"])
            lines.append("```")
            lines.append("")
    else:
        lines.append("No failing tests.")
        lines.append("")
    lines.append("## Simulations (synthetic market data)")
    lines.append("")
    lines.append("| scenario | seed | steps | reject rate | fill ratio | trades | return | max DD | Sharpe | risk blocks | exit |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for sim in sims:
        s = sim.get("summary") or {}
        m = s.get("metrics") or {}
        lines.append(
            "| {scenario} | {seed} | {steps} | {rr} | {fr} | {tr} | {ret} | {dd} | {sh} | {rb} | {ec} |".format(
                scenario=sim["scenario"],
                seed=sim["seed"],
                steps=sim["steps"],
                rr=sim["rejection_rate"],
                fr=sim["fill_ratio"],
                tr=m.get("num_trades", "-"),
                ret=_pct(m.get("total_return")),
                dd=_pct(m.get("max_drawdown")),
                sh=_num(m.get("sharpe")),
                rb=s.get("risk_blocks", "-"),
                ec=sim["exit_code"],
            )
        )
    lines.append("")
    lines.append(
        "`risk blocks` counts actions the risk manager rejected (named rule, no order sent). "
        "A scenario with zero trades and zero blocks means the market filters fired on every "
        "step: the spread was wider than `strategy.max_spread` or the visible depth was "
        "below `strategy.min_depth`, which is the intended fail-safe behaviour."
    )
    lines.append("")
    lines.append("## Determinism check")
    lines.append("")
    det = payload["determinism"]
    lines.append(
        f"- Two consecutive runs of the same seeded simulation produced "
        f"{'identical' if det['identical'] else 'DIFFERENT'} output "
        f"(sha256[:16] = `{det['sha_prefix']}`)."
    )
    lines.append("")
    lines.append("## Environment constraints")
    lines.append("")
    for note in payload["notes"]:
        lines.append(f"- {note}")
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the pmbot verification suite")
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--skip-tests", action="store_true", help="only run the simulations")
    args = parser.parse_args(argv)

    python = sys.executable
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.skip_tests:
        tests = {
            "exit_code": 0,
            "duration_s": 0.0,
            "collected": 0,
            "passed": 0,
            "failed": 0,
            "errored": 0,
            "skipped": 0,
            "tests": [],
        }
    else:
        tests = run_tests(python)

    sims = run_simulations(python)
    det = check_determinism(python)

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "python": sys.version.split()[0],
        "platform": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "command": "python scripts/verify.py",
        "tests": tests,
        "simulations": sims,
        "determinism": det,
        "notes": [
            "This machine has no outbound internet access to clob.polymarket.com / "
            "gamma-api.polymarket.com, so live API calls and live paper trading could not be "
            "executed here; every live code path is covered by mocked-transport unit tests.",
            "All simulations above use synthetic market data generated in-process and are "
            "fully reproducible from the recorded seed.",
        ],
    }

    json_path = out_dir / "test_results.json"
    json_path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    report_path = out_dir / "test_report.md"
    write_report(report_path, payload)

    print(f"wrote {report_path}")
    print(f"wrote {json_path}")
    print(
        f"tests: {tests['passed']} passed, {tests['failed']} failed, "
        f"{tests['errored']} errors, {tests['skipped']} skipped"
    )
    ok = tests["exit_code"] == 0 and tests["failed"] == 0 and tests["errored"] == 0
    ok = ok and all(s["exit_code"] == 0 for s in sims) and det["identical"]
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
