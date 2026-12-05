"""Store a pyhellofresh AuthToken in a config entry and read it back."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from pyhellofresh import AuthToken

_LOGGER = logging.getLogger(__name__)


def token_to_dict(token: AuthToken) -> dict[str, str]:
    """Return the token as JSON-safe values (dates as ISO 8601 strings)."""
    return {
        "access_token": token.access_token,
        "refresh_token": token.refresh_token,
        "token_type": token.token_type,
        "expires_at": token.expires_at.isoformat(),
        "refresh_expires_at": token.refresh_expires_at.isoformat(),
        "customer_id": token.customer_id,
    }


def token_from_dict(data: Any) -> AuthToken | None:
    """Rebuild a token saved by token_to_dict.

    Returns None for missing, partial or malformed data (e.g. entries created
    before tokens were stored), so the client simply logs in again.
    """
    if not isinstance(data, dict):
        return None
    try:
        expires_at = datetime.fromisoformat(data["expires_at"])
        refresh_expires_at = datetime.fromisoformat(data["refresh_expires_at"])
        if expires_at.tzinfo is None or refresh_expires_at.tzinfo is None:
            raise ValueError("naive datetime")
        return AuthToken(
            access_token=str(data["access_token"]),
            refresh_token=str(data["refresh_token"]),
            token_type=str(data["token_type"]),
            expires_at=expires_at,
            refresh_expires_at=refresh_expires_at,
            customer_id=str(data["customer_id"]),
        )
    except (KeyError, TypeError, ValueError):
        # Never log the data itself: it contains the tokens.
        _LOGGER.debug("Ignoring stored HelloFresh token: unreadable")
        return None
