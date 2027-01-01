"""Who is told that a log advanced, and how a sink that failed is named."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from perdura.abi.notice.message_name import MessageName
from perdura.primitive.identities import LogPosition
from pydantic import BaseModel, ConfigDict
from returns.result import Result


class ObserverPublishFailure(BaseModel):
    """A best-effort availability hint could not reach one observer."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    location: str
    reason: str
    through_position: LogPosition


class LogAdvanceObserver(Protocol):
    """A body-free process-local notification sink."""

    def publish(
        self,
        through_position: LogPosition,
    ) -> Result[None, ObserverPublishFailure]: ...


@runtime_checkable
class CommittedLogAdvanceObserver(LogAdvanceObserver, Protocol):
    """A sink that also takes the names of the Messages a commit appended.

    Names say which kinds of record advanced, never their content, so a reader
    can narrow what it re-reads. A sink without this method receives `publish`.
    """

    def publish_committed(
        self,
        through_position: LogPosition,
        message_names: frozenset[MessageName],
    ) -> Result[None, ObserverPublishFailure]: ...


__all__ = [
    "CommittedLogAdvanceObserver",
    "LogAdvanceObserver",
    "ObserverPublishFailure",
]
