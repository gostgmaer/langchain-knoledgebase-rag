"""
Headers of a custom tool usually carry a key, so their values are encrypted in `configuration.headers`
({"X-Api-Key": {"encrypted": "..."}}) and never returned by the API. A plain string is a value saved
before that; it still works and is encrypted at the next start of the API.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select

from packages.config.loader import settings
from packages.connectors.credentials import CredentialCipher
from packages.domain.models.tool import Tool
from packages.shared.logging import get_logger

logger = get_logger(__name__)

MASK = "********"
_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,100}$")


def _cipher() -> CredentialCipher:
    return CredentialCipher(settings.rag.connector_credential_keys)


def _encrypt(value: str) -> dict[str, str]:
    return {"encrypted": _cipher().encrypt({"value": value})}


def protect_headers(configuration: dict[str, Any], stored: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    The configuration to save. A masked value (what the API returns) keeps the stored one, as long as the
    tool still calls the same server. Raises ValueError with a message for the administrator.
    """
    headers = configuration.get("headers")
    if headers is None:
        return {key: value for key, value in configuration.items() if key != "headers"}
    if not isinstance(headers, dict):
        raise ValueError("configuration.headers must be a set of names and values.")

    stored = stored or {}
    known = stored.get("headers")
    known = known if isinstance(known, dict) else {}
    saved: dict[str, Any] = {}
    for name, value in headers.items():
        if not _NAME.match(name):
            raise ValueError(f"'{name}' is not a valid header name.")
        if not isinstance(value, str) or any(ord(c) < 32 for c in value):
            raise ValueError(f"The value of header '{name}' must be a single line of text.")
        if value != MASK:
            saved[name] = _encrypt(value)
            continue
        if name not in known:
            raise ValueError(f"Enter a value for header '{name}'.")
        if _server(configuration) != _server(stored):
            raise ValueError(f"The address changed to another server: enter the value of header '{name}' again.")
        saved[name] = known[name] if isinstance(known[name], dict) else _encrypt(known[name])
    return {**configuration, "headers": saved}


def _server(configuration: dict[str, Any]) -> tuple[str, str]:
    parts = urlsplit(str(configuration.get("url") or ""))
    return parts.scheme.lower(), parts.netloc.lower()


def reveal_headers(configuration: dict[str, Any]) -> dict[str, str]:
    """The real values, for the call itself. Raises when they cannot be decrypted."""
    headers = configuration.get("headers")
    if not isinstance(headers, dict):
        return {}
    return {
        name: _cipher().decrypt(value["encrypted"])["value"] if isinstance(value, dict) else str(value)
        for name, value in headers.items()
    }


def masked_configuration(configuration: dict[str, Any]) -> dict[str, Any]:
    headers = configuration.get("headers")
    if not isinstance(headers, dict):
        return configuration
    return {**configuration, "headers": dict.fromkeys(headers, MASK)}


async def encrypt_stored_headers(session_factory) -> int:
    """Encrypts values saved as plain text by earlier versions. Returns how many tools changed."""
    async with session_factory() as session:
        changed = 0
        for tool in await session.scalars(select(Tool)):
            headers = (tool.configuration or {}).get("headers")
            if not isinstance(headers, dict) or not any(isinstance(v, str) for v in headers.values()):
                continue
            tool.configuration = {
                **tool.configuration,
                "headers": {name: _encrypt(v) if isinstance(v, str) else v for name, v in headers.items()},
            }
            changed += 1
        await session.commit()
    return changed
