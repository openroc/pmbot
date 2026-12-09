"""Error monitoring: counters, sliding error window and optional alerting.

The monitor is intentionally dependency-free: it counts failures by category,
raises an alert when a rolling window exceeds a threshold, and can forward the
alert to a webhook (best effort, never raises).
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Callable

from .logging_setup import get_logger

logger = get_logger("monitoring")


@dataclass
class Alert:
    """A monitoring alert."""

    kind: str
    message: str
    context: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)


@dataclass
class ErrorMonitor:
    """Tracks errors and raised alerts.

    Args:
        threshold: number of errors inside ``window_s`` that triggers an alert.
        window_s: sliding window length in seconds.
        webhook: optional URL that receives a JSON POST on alert.
        on_alert: optional callback invoked for every alert.
    """

    threshold: int = 5
    window_s: float = 300.0
    webhook: str | None = None
    on_alert: Callable[[Alert], None] | None = None

    counters: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    _events: deque[tuple[float, str]] = field(default_factory=deque, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _alerts: list[Alert] = field(default_factory=list, repr=False)

    def record_error(self, kind: str, detail: str = "", **context: Any) -> int:
        """Record one error; returns the number of errors in the current window."""
        now = time.time()
        with self._lock:
            self.counters[kind] += 1
            self._events.append((now, kind))
            self._prune(now)
            window_count = len(self._events)
        if window_count >= self.threshold:
            self.raise_alert(
                "error_rate",
                f"{window_count} errors in the last {self.window_s:.0f}s (threshold {self.threshold})",
                {"errors_in_window": window_count, "latest": detail, **context},
            )
        return window_count

    def record_success(self) -> None:
        """Reset the rolling window after a successful operation."""
        with self._lock:
            self._events.clear()

    def raise_alert(self, kind: str, message: str, context: dict[str, Any] | None = None) -> Alert:
        """Emit an alert (counter + callback + webhook)."""
        alert = Alert(kind=kind, message=message, context=context or {})
        with self._lock:
            self.counters[f"alert:{kind}"] += 1
            self._alerts.append(alert)
        logger.error("ALERT %s: %s %s", kind, message, alert.context)
        if self.on_alert:
            try:
                self.on_alert(alert)
            except Exception:  # pragma: no cover - callbacks must not break the bot
                logger.exception("alert callback failed")
        if self.webhook:
            self._send_webhook(alert)
        return alert

    def _send_webhook(self, alert: Alert) -> None:
        payload = json.dumps(
            {"kind": alert.kind, "message": alert.message, "context": alert.context, "ts": alert.timestamp},
            default=str,
        ).encode("utf-8")
        request = urllib.request.Request(
            self.webhook, data=payload, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310 - user-configured URL
                logger.debug("alert delivered to webhook: %s", response.status)
        except (urllib.error.URLError, OSError) as exc:
            logger.warning("failed to deliver alert to webhook: %s", exc)

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_s
        while self._events and self._events[0][0] < cutoff:
            self._events.popleft()

    def snapshot(self) -> dict[str, Any]:
        """Current counters, window size and recent alerts."""
        with self._lock:
            self._prune(time.time())
            return {
                "counters": dict(self.counters),
                "errors_in_window": len(self._events),
                "alerts": [a.__dict__ for a in self._alerts[-20:]],
            }


__all__ = ["ErrorMonitor", "Alert"]
