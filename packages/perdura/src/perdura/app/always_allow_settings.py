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
from perdura.app.config.scoped_settings_document import ScopedSettingsPatchRejected
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.settings_models import (
    CHANGE_ALWAYS_ALLOW_NAME,
    CHANGE_INSTANCE_SETTINGS_NAME,
    ChangeAlwaysAllow,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt, CommandIdReuseDetected
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import CommandId, OccurredAt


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
        """Add the entries; return those that were not there before.

        An entry that seems to be there is added too: a removal may already be
        on its way to the Instance.
        """

        if not entries:
            return ()
        before = self.runtime.state.settings.always_allow
        await self._change(add=entries, seed=seed)
        return tuple(entry for entry in entries if entry not in before)

    async def save_once(
        self, entries: tuple[AlwaysAllowEntry, ...], *, seed: str
    ) -> None:
        """Add the entries the first time only, whatever was removed since.

        The identity is the one version 0.1.4 stored such entries under. Its
        command held the whole list, so meeting it is refused as another
        command under the same identity: the entries were stored then.
        """

        key = IdempotencyKey(sha256(f"always-allow:{seed}".encode()).hexdigest())
        try:
            await _submit_change(
                self.runtime,
                derive_ingress_command_id(key, CHANGE_INSTANCE_SETTINGS_NAME),
                add=entries,
            )
        except CommandIdReuseDetected:
            return

    async def take_back(
        self, entries: tuple[AlwaysAllowEntry, ...], *, seed: str
    ) -> None:
        await self._change(remove=entries, seed=seed)

    async def _change(
        self,
        *,
        add: tuple[AlwaysAllowEntry, ...] = (),
        remove: tuple[AlwaysAllowEntry, ...] = (),
        seed: str,
    ) -> None:
        # The time keeps an entry that is saved again after its removal from
        # being read as a repeat of the first time.
        key = f"always-allow:{seed}:{self.runtime.command_time()}"
        await change_always_allow(
            self.runtime,
            IdempotencyKey(sha256(key.encode()).hexdigest()),
            add=add,
            remove=remove,
        )


async def change_always_allow(
    runtime: AlwaysAllowRuntime,
    idempotency_key: IdempotencyKey,
    *,
    add: tuple[AlwaysAllowEntry, ...] = (),
    remove: tuple[AlwaysAllowEntry, ...] = (),
) -> None:
    await _submit_change(
        runtime,
        derive_ingress_command_id(idempotency_key, CHANGE_ALWAYS_ALLOW_NAME),
        add=add,
        remove=remove,
    )


async def _submit_change(
    runtime: AlwaysAllowRuntime,
    command_id: CommandId,
    *,
    add: tuple[AlwaysAllowEntry, ...] = (),
    remove: tuple[AlwaysAllowEntry, ...] = (),
) -> None:
    await runtime.submit_instance(
        Command(
            command_id=command_id,
            name=CHANGE_ALWAYS_ALLOW_NAME,
            data=ChangeAlwaysAllow(
                add=add,
                remove=remove,
                message_id=derive_message_id(command_id, 0),
                occurred_at=runtime.command_time(),
                caused_by=None,
            ),
        )
    )


def complete_always_allow(
    named: tuple[AlwaysAllowEntry, ...], stored: tuple[AlwaysAllowEntry, ...]
) -> tuple[AlwaysAllowEntry, ...]:
    """The list a caller names, with what it leaves out of a stored entry.

    An entry may be named by kind and target alone. Its command and extent then
    come from Settings: their defaults would be another permission. Several
    stored entries can share a kind and target; a list that names only some of
    them that way does not say which ones stay, so it is refused.
    """

    whole = {"command", "extent"}
    stated_whole = [entry for entry in named if whole <= entry.model_fields_set]
    left = [entry for entry in stored if entry not in stated_whole]
    completed: list[AlwaysAllowEntry] = []
    for entry in named:
        if whole <= entry.model_fields_set:
            completed.append(entry)
            continue
        meant = _agreeing(entry, left)
        if len(meant) > sum(entry == other for other in named):
            raise ScopedSettingsPatchRejected(
                f"Several Always allow entries have kind {entry.kind.value!r} and "
                f"target {entry.target!r}; state the command and extent of each"
            )
        completed.extend(meant or (entry,))
    return tuple(dict.fromkeys(completed))


def _agreeing(
    entry: AlwaysAllowEntry, stored: list[AlwaysAllowEntry]
) -> list[AlwaysAllowEntry]:
    stated = entry.model_dump(include=set(entry.model_fields_set))
    return [item for item in stored if item.model_dump(include=set(stated)) == stated]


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


__all__ = [
    "AlwaysAllowSettings",
    "change_always_allow",
    "complete_always_allow",
    "saved_before_the_answer",
]
