"""Credential handling and construction of the authenticated trading client.

Credentials are read from the environment only.  Secrets are never written to
logs, never included in error messages, and never persisted to disk by this
module.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from ..errors import AuthError
from ..logging_setup import get_logger

logger = get_logger("auth")

ENV_PRIVATE_KEY = "POLYMARKET_PRIVATE_KEY"
ENV_API_KEY = "POLYMARKET_API_KEY"
ENV_API_SECRET = "POLYMARKET_API_SECRET"
ENV_API_PASSPHRASE = "POLYMARKET_API_PASSPHRASE"


@dataclass
class Credentials:
    """L1/L2 credential material for Polymarket."""

    private_key: str | None = None
    api_key: str | None = None
    api_secret: str | None = None
    api_passphrase: str | None = None
    chain_id: int = 137  # Polygon

    @property
    def has_l1(self) -> bool:
        return bool(self.private_key)

    @property
    def has_l2(self) -> bool:
        return bool(self.api_key and self.api_secret and self.api_passphrase)

    @classmethod
    def from_env(cls) -> "Credentials":
        return cls(
            private_key=os.environ.get(ENV_PRIVATE_KEY) or None,
            api_key=os.environ.get(ENV_API_KEY) or None,
            api_secret=os.environ.get(ENV_API_SECRET) or None,
            api_passphrase=os.environ.get(ENV_API_PASSPHRASE) or None,
        )

    def masked(self) -> dict[str, Any]:
        """Redacted view, safe for logs and status output.

        Only a short *prefix* is shown and never a suffix: a secret that is
        13 characters long used to leak 8 of them (61%), and the output
        ends up in CI logs.  Short values are masked completely.
        """

        def mask(value: str | None) -> str | None:
            if not value:
                return None
            if len(value) < 16:
                return "***"
            return f"{value[:4]}... ({len(value)} chars)"

        return {
            "private_key": mask(self.private_key),
            "api_key": mask(self.api_key),
            "api_secret": mask(self.api_secret),
            "api_passphrase": mask(self.api_passphrase),
        }


def build_trading_client(host: str, credentials: Credentials) -> Any:
    """Build a ``py_clob_client`` client with L2 credentials.

    If API credentials are missing but a private key is present, credentials
    are created/derived from the key through the exchange
    (``create_or_derive_api_creds``), which needs network access.
    """
    try:
        from py_clob_client.clob_types import ApiCreds  # type: ignore
        from py_clob_client.client import ClobClient  # type: ignore
    except Exception as exc:  # pragma: no cover - dependency missing
        raise AuthError(
            "py-clob-client is required for live trading (pip install 'py-clob-client>=0.34')"
        ) from exc

    if not credentials.has_l1 and not credentials.has_l2:
        raise AuthError(
            "no credentials found: set POLYMARKET_PRIVATE_KEY "
            "(and optionally POLYMARKET_API_KEY/SECRET/PASSPHRASE)"
        )

    if credentials.has_l2 and not credentials.has_l1:
        # L2-only access: signing is impossible, but read/trade endpoints work.
        client = ClobClient(host, chain_id=credentials.chain_id)
        client.set_api_creds(
            ApiCreds(
                api_key=credentials.api_key,
                api_secret=credentials.api_secret,
                api_passphrase=credentials.api_passphrase,
            )
        )
        logger.info("using L2 API credentials from the environment")
        return client

    client = ClobClient(host, key=credentials.private_key, chain_id=credentials.chain_id)

    if credentials.has_l2:
        client.set_api_creds(
            ApiCreds(
                api_key=credentials.api_key,
                api_secret=credentials.api_secret,
                api_passphrase=credentials.api_passphrase,
            )
        )
        logger.info("using L1 key + L2 API credentials from the environment")
        return client

    try:
        client.create_or_derive_api_creds()
        logger.info("created/derived L2 API credentials from the private key")
    except Exception as exc:
        raise AuthError(f"failed to create/derive API credentials: {exc}") from exc
    return client


def check_credentials(credentials: Credentials) -> list[str]:
    """Return a list of human-readable credential problems (empty = ok)."""
    problems: list[str] = []
    if not credentials.has_l1 and not credentials.has_l2:
        problems.append(
            f"neither {ENV_PRIVATE_KEY} nor the full API credential trio is set"
        )
    if credentials.has_l2 and not (credentials.api_key and credentials.api_secret and credentials.api_passphrase):
        problems.append("incomplete API credential set (key/secret/passphrase)")
    return problems


__all__ = [
    "Credentials",
    "build_trading_client",
    "check_credentials",
    "ENV_PRIVATE_KEY",
    "ENV_API_KEY",
    "ENV_API_SECRET",
    "ENV_API_PASSPHRASE",
]
