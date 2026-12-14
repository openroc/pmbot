"""Resilient HTTP transport.

Wraps :class:`requests.Session` with the guarantees the trading system needs:

* token-bucket rate limiting,
* exponential backoff with jitter on 429/5xx and network errors,
* a circuit breaker that stops hammering a failing endpoint,
* request/response logging and error mapping onto the pmbot exception tree.
"""
from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass
from typing import Any, Mapping

import requests

from .errors import ApiError, CircuitOpenError, RateLimitError, TransportError
from .logging_setup import get_logger

logger = get_logger("http")

RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}


class RateLimiter:
    """Simple token bucket.

    ``rate`` is the sustained requests-per-second; ``burst`` is the bucket size.
    """

    def __init__(self, rate: float, burst: float | None = None) -> None:
        self.rate = max(rate, 0.01)
        self.capacity = float(burst if burst is not None else max(rate, 1.0))
        self._tokens = self.capacity
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                self._tokens = min(self.capacity, self._tokens + (now - self._last) * self.rate)
                self._last = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                deficit = (1.0 - self._tokens) / self.rate
            time.sleep(min(max(deficit, 0.001), 1.0))


class CircuitBreaker:
    """Circuit breaker: CLOSED -> OPEN -> HALF_OPEN -> CLOSED."""

    def __init__(self, failure_threshold: int = 5, reset_timeout_s: float = 30.0) -> None:
        self.failure_threshold = failure_threshold
        self.reset_timeout_s = reset_timeout_s
        self._failures = 0
        self._opened_at = 0.0
        self._state = "closed"
        self._lock = threading.Lock()

    @property
    def state(self) -> str:
        with self._lock:
            if self._state == "open" and time.monotonic() - self._opened_at >= self.reset_timeout_s:
                self._state = "half_open"
            return self._state

    def allow(self) -> None:
        if self.state == "open":
            raise CircuitOpenError(
                f"circuit breaker open for {self.reset_timeout_s:.0f}s after {self.failure_threshold} failures"
            )

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._state = "closed"

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._state == "half_open" or self._failures >= self.failure_threshold:
                self._state = "open"
                self._opened_at = time.monotonic()

    @property
    def failures(self) -> int:
        return self._failures


@dataclass
class Response:
    """Lightweight response wrapper (keeps the raw payload)."""

    status_code: int
    url: str
    text: str
    headers: Mapping[str, str]
    elapsed_s: float

    def json(self) -> Any:
        import json

        try:
            return json.loads(self.text)
        except ValueError as exc:
            raise ApiError(f"invalid JSON from {self.url}: {exc}") from exc


class ResilientSession:
    """HTTP client with retries, rate limiting and a circuit breaker."""

    def __init__(
        self,
        *,
        timeout_s: float = 10.0,
        max_retries: int = 3,
        backoff_base_s: float = 0.5,
        backoff_max_s: float = 8.0,
        rate_limit_per_s: float = 8.0,
        circuit_failure_threshold: int = 5,
        circuit_reset_s: float = 30.0,
        proxy: str | None = None,
        user_agent: str = "pmbot/1.0",
        session: requests.Session | None = None,
        sleep=time.sleep,
    ) -> None:
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.backoff_base_s = backoff_base_s
        self.backoff_max_s = backoff_max_s
        self.limiter = RateLimiter(rate_limit_per_s)
        self.breaker = CircuitBreaker(circuit_failure_threshold, circuit_reset_s)
        self.proxy = proxy
        self.user_agent = user_agent
        self._sleep = sleep
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": user_agent, "Accept": "application/json"})
        if proxy:
            self.session.proxies.update({"http": proxy, "https": proxy})
        # "requests" counts every response received, "retries" every extra attempt,
        # "failures" every request that ended without a usable response (transport
        # errors, exhausted retries, 429, 5xx and non-retryable 4xx alike).
        self.stats = {"requests": 0, "retries": 0, "failures": 0}

    # -- public API --------------------------------------------------------
    def get(self, url: str, params: Mapping[str, Any] | None = None, **kwargs: Any) -> Response:
        return self.request("GET", url, params=params, **kwargs)

    def post(self, url: str, json: Any = None, **kwargs: Any) -> Response:
        return self.request("POST", url, json=json, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> Response:
        return self.request("DELETE", url, **kwargs)

    def request(self, method: str, url: str, *, params=None, json=None, headers=None, **kwargs: Any) -> Response:
        """Perform an HTTP request with retries; raises on unrecoverable errors."""
        self.breaker.allow()
        last_error: Exception | None = None

        for attempt in range(self.max_retries + 1):
            self.limiter.acquire()
            started = time.monotonic()
            try:
                raw = self.session.request(
                    method,
                    url,
                    params=params,
                    json=json,
                    headers=headers,
                    timeout=self.timeout_s,
                    **kwargs,
                )
            except requests.exceptions.Timeout as exc:
                last_error = TransportError(f"timeout after {self.timeout_s}s calling {method} {url}: {exc}")
                logger.warning("HTTP timeout (attempt %d/%d) %s %s", attempt + 1, self.max_retries + 1, method, url)
            except requests.exceptions.RequestException as exc:
                last_error = TransportError(f"network error calling {method} {url}: {exc}")
                logger.warning("HTTP network error (attempt %d/%d) %s %s: %s", attempt + 1, self.max_retries + 1, method, url, exc)
            else:
                elapsed = time.monotonic() - started
                response = Response(
                    status_code=raw.status_code,
                    url=url,
                    text=raw.text,
                    headers=dict(raw.headers),
                    elapsed_s=elapsed,
                )
                self.stats["requests"] += 1
                if raw.status_code < 400:
                    self.breaker.record_success()
                    return response
                if raw.status_code in RETRYABLE_STATUS and attempt < self.max_retries:
                    self.stats["retries"] += 1
                    delay = self._backoff(attempt, raw.headers.get("Retry-After"))
                    logger.warning(
                        "HTTP %s from %s %s - retrying in %.2fs (attempt %d/%d)",
                        raw.status_code, method, url, delay, attempt + 1, self.max_retries,
                    )
                    self._sleep(delay)
                    continue
                # Non-retryable or retries exhausted -> decide how to surface it.
                if raw.status_code == 429:
                    self.stats["failures"] += 1
                    self.breaker.record_failure()
                    raise RateLimitError(f"rate limited by {url} (HTTP 429) after {attempt + 1} attempt(s)")
                if raw.status_code >= 500:
                    self.stats["failures"] += 1
                    self.breaker.record_failure()
                    raise TransportError(f"server error {raw.status_code} from {url}")
                self.breaker.record_success()
                self.stats["failures"] += 1
                raise ApiError(
                    f"API error {raw.status_code} from {method} {url}: {raw.text[:400]}",
                    status_code=raw.status_code,
                    payload=raw.text,
                )

            if attempt < self.max_retries:
                self.stats["retries"] += 1
                self._sleep(self._backoff(attempt))

        self.stats["failures"] += 1
        self.breaker.record_failure()
        raise last_error or TransportError(f"request failed: {method} {url}")

    # -- helpers -----------------------------------------------------------
    def _backoff(self, attempt: int, retry_after: str | None = None) -> float:
        if retry_after:
            try:
                return min(float(retry_after), self.backoff_max_s)
            except ValueError:
                pass
        delay = min(self.backoff_base_s * (2**attempt), self.backoff_max_s)
        return delay * (0.5 + random.random() / 2)  # full-ish jitter

    def close(self) -> None:
        self.session.close()


__all__ = ["ResilientSession", "Response", "RateLimiter", "CircuitBreaker", "RETRYABLE_STATUS"]
