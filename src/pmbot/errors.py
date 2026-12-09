"""Exception hierarchy for the Polymarket trading system.

Every error raised by the system derives from :class:`PMBotError` so that
callers can distinguish "expected, handled" failures from genuine bugs.
"""
from __future__ import annotations


class PMBotError(Exception):
    """Base class for all errors raised by pmbot."""


class ConfigError(PMBotError):
    """Configuration is missing, malformed, or internally inconsistent."""


class TransportError(PMBotError):
    """Network-level failure while talking to a Polymarket endpoint."""


class RateLimitError(TransportError):
    """HTTP 429 - the API asked us to slow down."""


class TimeoutError_(TransportError):
    """Request exceeded its deadline."""


class ApiError(PMBotError):
    """The API answered, but with an error payload."""

    def __init__(self, message: str, *, status_code: int | None = None, payload: object = None):
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


class CircuitOpenError(TransportError):
    """The circuit breaker is open; calls are rejected without hitting the network."""


class AuthError(PMBotError):
    """Missing/invalid credentials or an unauthenticated call to a private endpoint."""


class OrderRejectedError(PMBotError):
    """The exchange rejected an order."""


class OrderNotFoundError(PMBotError):
    """The referenced order does not exist (already filled/cancelled/unknown)."""


class RiskViolation(PMBotError):
    """A risk control blocked an action.

    Attributes:
        rule: identifier of the rule that fired, e.g. ``max_position_exposure``.
    """

    def __init__(self, rule: str, message: str, *, context: dict | None = None):
        super().__init__(f"[{rule}] {message}")
        self.rule = rule
        self.context = context or {}


class StaleDataError(RiskViolation):
    """Market data is too old to trade on."""

    def __init__(self, message: str, *, age_seconds: float | None = None):
        super().__init__("stale_market_data", message, context={"age_seconds": age_seconds})
        self.age_seconds = age_seconds


class ExecutionError(PMBotError):
    """Order submission failed in a way the engine could not recover from."""


__all__ = [
    "PMBotError",
    "ConfigError",
    "TransportError",
    "RateLimitError",
    "TimeoutError_",
    "ApiError",
    "CircuitOpenError",
    "AuthError",
    "OrderRejectedError",
    "OrderNotFoundError",
    "RiskViolation",
    "StaleDataError",
    "ExecutionError",
]
