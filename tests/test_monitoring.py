"""Error monitoring and alerting."""
from __future__ import annotations

from pmbot.monitoring import ErrorMonitor


def test_errors_are_counted_per_kind():
    monitor = ErrorMonitor(threshold=100)
    monitor.record_error("api", "boom")
    monitor.record_error("api", "boom again")
    monitor.record_error("network", "timeout")
    snapshot = monitor.snapshot()
    assert snapshot["counters"]["api"] == 2
    assert snapshot["counters"]["network"] == 1


def test_alert_is_raised_when_the_window_threshold_is_reached():
    alerts = []
    monitor = ErrorMonitor(threshold=3, window_s=60, on_alert=alerts.append)
    monitor.record_error("api", "1")
    monitor.record_error("api", "2")
    assert not alerts
    monitor.record_error("api", "3")
    assert len(alerts) == 1
    assert alerts[0].kind == "error_rate"


def test_old_errors_leave_the_window(monkeypatch):
    import pmbot.monitoring as monitoring_module

    clock = {"t": 1000.0}
    monkeypatch.setattr(monitoring_module.time, "time", lambda: clock["t"])
    monitor = ErrorMonitor(threshold=2, window_s=10)
    monitor.record_error("api", "1")
    clock["t"] += 100  # the first error is now outside the window
    monitor.record_error("api", "2")
    assert monitor.snapshot()["errors_in_window"] == 1


def test_success_resets_the_window():
    monitor = ErrorMonitor(threshold=2, window_s=60)
    monitor.record_error("api", "1")
    monitor.record_success()
    monitor.record_error("api", "2")
    assert monitor.snapshot()["errors_in_window"] == 1
