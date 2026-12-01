"""Shared provider HTTP response metadata projection."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC
from email.utils import parsedate_to_datetime
from time import time

import httpx
from perdura.abi.plugin.provider import CREDENTIAL_REJECTED_STATUS_CODES
from perdura.abi.plugin.provider_search import ProviderSearchRow
from perdura.abi.plugin.security import SecretMask


def mask_search_rows(
    rows: tuple[ProviderSearchRow, ...], mask: SecretMask
) -> tuple[ProviderSearchRow, ...]:
    """Mask values carried on a resend that the original credential mask lacks."""
    return tuple(
        replace(
            row,
            title=mask.text(row.title),
            url=mask.text(row.url),
            snippet=None if row.snippet is None else mask.text(row.snippet),
        )
        for row in rows
    )


def read_replacement_credentials[Credentials](
    resolve: Callable[[], Credentials],
    rejected_token: str,
    *,
    access_token: Callable[[Credentials], str | None],
) -> Credentials | None:
    """Reread a borrowed sign-in, preserving the refusal if no replacement exists."""
    try:
        credentials = resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    token = access_token(credentials)
    return credentials if token and token != rejected_token else None


def get_with_reloaded_credentials[Credentials](
    send: Callable[[Credentials], httpx.Response],
    credentials: Credentials,
    replacement: Callable[[Credentials], Credentials | None],
) -> tuple[httpx.Response, Credentials]:
    """Resend a subscription GET once when the sign-in supplies a different token."""
    response = send(credentials)
    if response.status_code in CREDENTIAL_REJECTED_STATUS_CODES:
        renewed = replacement(credentials)
        if renewed is not None:
            return send(renewed), renewed
    return response, credentials


def retry_after_seconds(value: str | None, *, now: float | None = None) -> float | None:
    """Read Retry-After delta seconds or an HTTP date without inventing a delay."""
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
            seconds = max(0.0, date.timestamp() - (time() if now is None else now))
        except (ValueError, TypeError, OverflowError):
            return None
    if not math.isfinite(seconds) or seconds < 0.0:
        return None
    return seconds
