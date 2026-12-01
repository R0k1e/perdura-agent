"""Webhook ingress data models for gateway-level webhook entry."""

from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass, field
from time import monotonic

from perdura.infra.transport.gateway.webhook.constants import (
    _RATE_WINDOW_SECONDS,
)


class WebhookIngressError(Exception):
    """HTTP-shaped webhook validation failure."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass
class _EndpointWindow:
    accepted_at: deque[float] = field(default_factory=deque)


@dataclass
class _FailedAuthWindow:
    expires_at: float
    failures: int = 0


class WebhookIngressGuard:
    """Bounded authentication failure windows and admitted-request rate limits."""

    def __init__(self) -> None:
        self._rate_windows: dict[str, _EndpointWindow] = {}
        self._failed_auth: OrderedDict[tuple[str, str], _FailedAuthWindow] = (
            OrderedDict()
        )

    def _failure_window(
        self, key: tuple[str, str], now: float
    ) -> _FailedAuthWindow | None:
        # Fixed expiries preserve insertion order; reclaim at most one oldest
        # window and the requested window rather than scanning other peers.
        if self._failed_auth:
            oldest = next(iter(self._failed_auth.values()))
            if oldest.expires_at <= now:
                self._failed_auth.popitem(last=False)
        window = self._failed_auth.get(key)
        if window is not None and window.expires_at <= now:
            del self._failed_auth[key]
            return None
        return window

    def check_failed_auth(
        self, endpoint_id: str, peer: str, *, observed_at: float | None = None
    ) -> None:
        now = monotonic() if observed_at is None else observed_at
        window = self._failure_window((endpoint_id, peer), now)
        if (window is not None and window.failures >= 20) or (
            window is None and len(self._failed_auth) >= 4096
        ):
            raise WebhookIngressError(
                429, "Webhook authentication attempt limit exceeded"
            )

    def record_failed_auth(self, endpoint_id: str, peer: str) -> None:
        now = monotonic()
        key = (endpoint_id, peer)
        window = self._failure_window(key, now)
        if window is None:
            if len(self._failed_auth) >= 4096:
                return
            window = _FailedAuthWindow(expires_at=now + 60.0)
            self._failed_auth[key] = window
        window.failures = min(window.failures + 1, 20)

    def check_rate_limit(
        self,
        endpoint_id: str,
        *,
        limit: int,
        observed_at: float | None = None,
    ) -> None:
        if limit <= 0:
            return
        now = observed_at if observed_at is not None else monotonic()
        window = self._rate_windows.setdefault(endpoint_id, _EndpointWindow())
        while (
            window.accepted_at and now - window.accepted_at[0] >= _RATE_WINDOW_SECONDS
        ):
            window.accepted_at.popleft()
        if len(window.accepted_at) >= limit:
            raise WebhookIngressError(
                429,
                (
                    "Webhook rate limit exceeded: "
                    f"endpoint_id={endpoint_id!r}, limit={limit}, "
                    f"window_seconds={int(_RATE_WINDOW_SECONDS)}"
                ),
            )
        window.accepted_at.append(now)


__all__ = [
    "WebhookIngressError",
    "WebhookIngressGuard",
    "_EndpointWindow",
]
