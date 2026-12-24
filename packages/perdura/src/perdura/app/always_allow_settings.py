"""The Always allow entries of Settings, saved before the answer that adds them.

An answer that allows for good grants only through its entry in Settings. The
entry is therefore written first: a Host that ends between the two writes
leaves the permission and an open card, never an answer without a permission.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from typing import Protocol

import anyio
from loguru import logger
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.settings_models import (
    CHANGE_INSTANCE_SETTINGS_NAME,
    ChangeInstanceSettings,
    InstanceSettingsPatch,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import OccurredAt


class AlwaysAllowRuntime(Protocol):
    @property
    def state(self) -> InstanceState: ...

    def command_time(self) -> OccurredAt: ...

    async def submit_instance(self, command: Command) -> AppendReceipt: ...


@dataclass(frozen=True)
class AlwaysAllowSettings:
    """Adds and removes single Always allow entries of the instance."""

    runtime: AlwaysAllowRuntime

    async def save(
        self, entries: tuple[AlwaysAllowEntry, ...], *, seed: str
    ) -> tuple[AlwaysAllowEntry, ...]:
        """Store the union; return the entries that were not there before."""

        current = self.runtime.state.settings.always_allow
        added = tuple(entry for entry in dict.fromkeys(entries) if entry not in current)
        if added:
            await self._write((*current, *added), seed=seed)
        return added

    async def take_back(
        self, entries: tuple[AlwaysAllowEntry, ...], *, seed: str
    ) -> None:
        current = self.runtime.state.settings.always_allow
        kept = tuple(entry for entry in current if entry not in entries)
        if kept != current:
            await self._write(kept, seed=seed)

    async def _write(self, entries: tuple[AlwaysAllowEntry, ...], *, seed: str) -> None:
        # The entries decide whether anything is written. The time keeps a
        # later write of an entry removed since from being read as a repeat.
        occurred_at = self.runtime.command_time()
        key = IdempotencyKey(
            sha256(f"always-allow:{seed}:{occurred_at}".encode()).hexdigest()
        )
        command_id = derive_ingress_command_id(key, CHANGE_INSTANCE_SETTINGS_NAME)
        await self.runtime.submit_instance(
            Command(
                command_id=command_id,
                name=CHANGE_INSTANCE_SETTINGS_NAME,
                data=ChangeInstanceSettings(
                    patch=InstanceSettingsPatch(always_allow=entries),
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=occurred_at,
                    caused_by=None,
                ),
            )
        )


@asynccontextmanager
async def saved_before_the_answer(
    settings: AlwaysAllowSettings,
    entries: tuple[AlwaysAllowEntry, ...],
    *,
    seed: str,
    recorded: Callable[[], Awaitable[bool]],
) -> AsyncIterator[None]:
    """Hold ``entries`` in Settings while the body records their answer.

    The caller holds admission, so a waiting call reads Settings only after
    both writes or neither. A body that ends without a recorded answer takes
    back what this answer added; an entry that was there before stays.
    """

    added = await settings.save(entries, seed=seed)
    try:
        yield
    except BaseException:
        if added:
            with anyio.CancelScope(shield=True):
                try:
                    if not await recorded():
                        await settings.take_back(added, seed=seed)
                except Exception as error:
                    # Whether the answer was recorded is unknown, so the
                    # permission the person asked for stays.
                    logger.warning(
                        "Always allow entries stay after a failed answer; "
                        "error_type={!r} error={!r}",
                        type(error).__name__,
                        str(error),
                    )
        raise


__all__ = ["AlwaysAllowSettings", "saved_before_the_answer"]
