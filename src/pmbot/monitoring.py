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
        report_every: how many suppressed errors may pass before a progress
            report is logged.  An alert is raised on the *edge* of the
            threshold; without a periodic report a long-running failure
            would be silent after that single alert.
    """

    threshold: int = 5
    window_s: float = 300.0
    webhook: str | None = None
    on_alert: Callable[[Alert], None] | None = None
    max_alerts: int = 200
    report_every: int = 50

    counters: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    _events: deque[tuple[float, str]] = field(default_factory=deque, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _alerts: list[Alert] = field(default_factory=list, repr=False)
    # True while the window is above the threshold: the alert is raised once
    # per crossing instead of once per error.
    _alerted: bool = field(default=False, repr=False)
    suppressed_alerts: int = field(default=0, repr=False)
    # First time each kind of error was seen - used to report how long a
    # problem has been going on, not just how often it fired.
    _first_seen: dict[str, float] = field(default_factory=dict, repr=False)

    def record_error(self, kind: str, detail: str = "", **context: Any) -> int:
        """Record one error; returns the number of errors in the current window.

        The alert carries the *cumulative* number of errors of this kind and
        how long the problem has been going on.  While the window stays above
        the threshold a progress report is logged every
        :attr:`report_every` suppressed errors, so a failure that lasts
        thousands of iterations does not go silent after one alert.
        """
        now = time.time()
        with self._lock:
            self.counters[kind] += 1
            self._events.append((now, kind))
            self._prune(now)
            window_count = len(self._events)
            first_seen = self._first_seen.setdefault(kind, now)
            total = self.counters[kind]
            duration_s = now - first_seen
            alert_now = False
            report_now = False
            if window_count >= self.threshold:
                if self._alerted:
                    # The threshold was already reported - do not repeat it
                    # for every further error in the window.
                    self.suppressed_alerts += 1
                    if self.report_every > 0 and self.suppressed_alerts % self.report_every == 0:
                        report_now = True
                else:
                    self._alerted = True
                    alert_now = True
            else:
                # The window drained below the threshold: re-arm the alert.
                self._alerted = False
        if alert_now:
            self.raise_alert(
                "error_rate",
                f"{window_count} errors in the last {self.window_s:.0f}s (threshold {self.threshold}); "
                f"{total} '{kind}' error(s) in total over {duration_s:.0f}s",
                {
                    "errors_in_window": window_count,
                    "total_errors": total,
                    "kind": kind,
                    "duration_s": round(duration_s, 1),
                    "latest": detail,
                    **context,
                },
            )
        elif report_now:
            logger.warning(
                "still failing: %d '%s' error(s) in total over %.0fs (%d in the last %.0fs) - latest: %s",
                total,
                kind,
                duration_s,
                window_count,
                self.window_s,
                detail,
            )
        return window_count

    def record_success(self) -> None:
        """Reset the rolling window after a successful operation."""
        with self._lock:
            self._events.clear()
            self._alerted = False

    def raise_alert(self, kind: str, message: str, context: dict[str, Any] | None = None) -> Alert:
        """Emit an alert (counter + callback + webhook)."""
        alert = Alert(kind=kind, message=message, context=context or {})
        with self._lock:
            self.counters[f"alert:{kind}"] += 1
            self._alerts.append(alert)
            if len(self._alerts) > self.max_alerts:
                # Keep the list bounded - the alerts are a diagnostic aid,
                # not an audit log.
                del self._alerts[: len(self._alerts) - self.max_alerts]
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

    def kind_stats(self) -> dict[str, dict[str, Any]]:
        """Per-kind totals and how long each kind of error has been seen."""
        now = time.time()
        with self._lock:
            stats: dict[str, dict[str, Any]] = {}
            for kind, total in self.counters.items():
                if kind.startswith("alert:"):
                    continue
                first_seen = self._first_seen.get(kind, now)
                stats[kind] = {
                    "total": int(total),
                    "first_seen": first_seen,
                    "duration_s": round(now - first_seen, 1),
                }
            return stats

    def snapshot(self) -> dict[str, Any]:
        """Current counters, window size and recent alerts."""
        with self._lock:
            self._prune(time.time())
            return {
                "counters": dict(self.counters),
                "errors_in_window": len(self._events),
                "suppressed_alerts": self.suppressed_alerts,
                "alerts": [a.__dict__ for a in self._alerts[-20:]],
            }


__all__ = ["ErrorMonitor", "Alert"]
