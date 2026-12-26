"""What a person needs to reach a live IM connection and see that it hears them.

A live adapter states the bot it connects as, and records what happened to
the inbound events it last received: when one arrived and why the last one
it, or the runtime consuming it, discarded went nowhere. These are volatile
facts of one live connection, read by the Dashboard; nothing is persisted.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Protocol, runtime_checkable

from perdura.abi.plugin.ownership import IMProfileOwner
from pydantic import BaseModel, ConfigDict, Field


class IMBotIdentity(BaseModel):
    """The provider account one live connection speaks as."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = ""
    avatar_url: str = ""
    app_id: str = ""
    # A provider link that opens a chat with this bot, when one exists.
    open_url: str = ""


class IMInboundActivity(BaseModel):
    """When the connection last heard an event, and why one last went nowhere."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    last_received_at: float | None = None
    last_drop_reason: str = ""
    last_dropped_at: float | None = None


class IMInboundActivityRecorder:
    """The one mutable record of a live connection's inbound activity."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._activity = IMInboundActivity()

    def received(self) -> None:
        self._activity = self._activity.model_copy(
            update={"last_received_at": self._clock()}
        )

    def dropped(self, reason: str) -> None:
        self._activity = self._activity.model_copy(
            update={"last_drop_reason": reason, "last_dropped_at": self._clock()}
        )

    def snapshot(self) -> IMInboundActivity:
        return self._activity


@runtime_checkable
class BotIdentityAdapter(Protocol):
    """An adapter that knows the bot account it connects as."""

    def bot_identity(self) -> IMBotIdentity | None: ...


@runtime_checkable
class InboundActivityAdapter(Protocol):
    """An adapter that records its own inbound receipts and discards."""

    def record_inbound_activity(self, recorder: IMInboundActivityRecorder) -> None: ...


class IMConnectionPresence(BaseModel):
    """One IM connection, live or refused, as the Dashboard shows it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    platform: str = Field(min_length=1)
    name: str = Field(min_length=1)
    owner: IMProfileOwner
    identity: IMBotIdentity | None
    awaiting_first_message: bool
    activity: IMInboundActivity
    # Why it may not connect until a person changes something.
    refusal: str = ""


__all__ = [
    "BotIdentityAdapter",
    "IMBotIdentity",
    "IMConnectionPresence",
    "IMInboundActivity",
    "IMInboundActivityRecorder",
    "InboundActivityAdapter",
]
