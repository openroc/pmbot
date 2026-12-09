"""Resilient HTTP transport: retries, rate limiting and the circuit breaker."""
from __future__ import annotations

import pytest
import requests

from pmbot.errors import ApiError, CircuitOpenError, RateLimitError, TransportError
from pmbot.http import CircuitBreaker, RateLimiter, ResilientSession


class FakeResponse:
    def __init__(self, status_code: int, text: str = "ok", headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}

    def json(self):
        import json

        return json.loads(self.text)


class FakeSession:
    """Session double that returns a scripted sequence of responses."""

    def __init__(self, script):
        self.script = list(script)
        self.calls: list[tuple[str, str]] = []
        self.headers: dict[str, str] = {}
        self.proxies: dict[str, str] = {}

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        item = self.script.pop(0) if self.script else FakeResponse(200, "{}")
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        return None


def make_session(script, **kwargs):
    kwargs.setdefault("max_retries", 3)
    kwargs.setdefault("backoff_base_s", 0.0)
    kwargs.setdefault("rate_limit_per_s", 1000.0)
    return ResilientSession(session=FakeSession(script), sleep=lambda _s: None, **kwargs)


def test_retries_on_server_error_then_succeeds():
    session = make_session([FakeResponse(500, "boom"), FakeResponse(200, '{"ok":true}')])
    response = session.get("https://example.test/x")
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert session.stats["retries"] == 1


def test_retry_exhaustion_raises_transport_error():
    session = make_session([FakeResponse(503, "nope") for _ in range(5)])
    with pytest.raises(TransportError):
        session.get("https://example.test/x")


def test_rate_limit_error_is_reported():
    session = make_session([FakeResponse(429, "slow down") for _ in range(6)])
    with pytest.raises(RateLimitError):
        session.get("https://example.test/x")


def test_client_error_is_not_retried():
    session = make_session([FakeResponse(400, '{"error":"bad request"}')])
    with pytest.raises(ApiError) as excinfo:
        session.get("https://example.test/x")
    assert excinfo.value.status_code == 400
    assert len(session.session.calls) == 1


def test_network_error_is_retried():
    session = make_session(
        [requests.exceptions.ConnectionError("down"), FakeResponse(200, "{}")]
    )
    response = session.get("https://example.test/x")
    assert response.status_code == 200


def test_circuit_breaker_opens_and_blocks_calls():
    session = make_session([FakeResponse(500, "x") for _ in range(10)], circuit_failure_threshold=2)
    with pytest.raises(TransportError):
        session.get("https://example.test/x")
    with pytest.raises(TransportError):
        session.get("https://example.test/x")
    with pytest.raises(CircuitOpenError):
        session.get("https://example.test/x")


def test_circuit_breaker_resets_after_timeout():
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_s=0.01)
    breaker.record_failure()
    assert breaker.state == "open"
    import time

    time.sleep(0.02)
    assert breaker.state == "half_open"
    breaker.record_success()
    assert breaker.state == "closed"


def test_rate_limiter_enforces_minimum_interval():
    import time

    limiter = RateLimiter(rate=50.0, burst=1.0)
    limiter.acquire()
    started = time.monotonic()
    limiter.acquire()
    assert time.monotonic() - started >= 0.01


def test_proxy_is_applied():
    session = ResilientSession(proxy="http://127.0.0.1:7890", session=FakeSession([]))
    assert session.session.proxies["https"] == "http://127.0.0.1:7890"
