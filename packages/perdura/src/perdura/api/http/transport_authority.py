from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

SERVER_STATE_KEY = "perdura_host_server_state"


class HttpOperatorCredential(Protocol):
    def verify(self, candidate: str, *, dashboard_session: bool = False) -> bool: ...

    def issue_dashboard_code(self) -> str: ...

    def exchange_dashboard_code(self, code: str) -> str | None: ...

    def rotate(self) -> str: ...

    def read(self) -> str: ...


class HttpTransportAuthorityState(Protocol):
    @property
    def remote_url(self) -> str | None: ...


class _LiveHttpTransportReader(Protocol):
    @property
    def local_url(self) -> str: ...

    def state(self) -> HttpTransportAuthorityState: ...


@runtime_checkable
class HttpTransportAuthorityReader(Protocol):
    @property
    def local_url(self) -> str: ...

    @property
    def public_base_url(self) -> str: ...

    def state(self) -> HttpTransportAuthorityState: ...


@dataclass(frozen=True)
class BoundHttpTransportAuthority:
    """Host wrap that adds the instance public address to a live reader."""

    inner: _LiveHttpTransportReader
    public_base_url: str = ""

    @property
    def local_url(self) -> str:
        return self.inner.local_url

    def state(self) -> HttpTransportAuthorityState:
        return self.inner.state()


__all__ = (
    "SERVER_STATE_KEY",
    "BoundHttpTransportAuthority",
    "HttpOperatorCredential",
    "HttpTransportAuthorityReader",
    "HttpTransportAuthorityState",
)
