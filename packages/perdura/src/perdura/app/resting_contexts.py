"""Which open Contexts have nothing left to do, and which of them are over.

One question on the rows decides both. A Context at rest needs no owner and
stays open. A child Agent whose work is over for its parent and for the person
closes: no Agent closes itself, a workspace stays until the person archives
it, and no timer is involved. That close is told apart from a person's archive
by its Command identity, so a message reopens the child.

Two things can still be owed after everything in a Context has ended, and only
the other Context knows whether it has them: a Message posted in a Channel they
share, and the later end of a task that was taken up again.
"""

from __future__ import annotations

from collections.abc import Callable
from enum import Enum, auto, unique
from typing import NamedTuple, Protocol

from loguru import logger
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_close_completion import ContextCloseCommandPort
from perdura.app.reclaimed_workspace_reopening import (
    WORKSPACE_RECLAIM_COMPONENT,
    reclaim_close_command_id,
)
from perdura.kernel.communication.shared_channels import (
    SharedChannel,
    owed_messages,
    shared_channels,
)
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.idle_rows import person_waits, work_at_hand
from perdura.kernel.context.lifecycle_commands import (
    REQUEST_CONTEXT_CLOSE,
    RequestContextClose,
)
from perdura.kernel.context.maintenance_rows import idle_maintenance
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.reads import ContextReads, ContextRows
from perdura.kernel.context.rows import (
    DELEGATION,
    WORK_ITEM,
    context_of,
    last_inference,
)
from perdura.kernel.context.work.records import WorkItemRecord
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.instance.gateways import InstanceGatewayState
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import ContextId, OccurredAt, PluginName


@unique
class ContextRest(Enum):
    BUSY = auto()
    """It has something to do, or nobody can tell."""

    RESTS = auto()
    """It stays open and needs no owner."""

    CLOSES = auto()
    """Its close was just requested."""


class InputWakes(Protocol):
    def __call__(
        self, rows: RowReader, entry: InboxEntry | StoredRowInvalid, /
    ) -> bool:
        """Whether an input nobody claimed wakes the Agent, also a damaged one."""
        ...


class OwnedApplications(Protocol):
    async def owned_held(self, state: ContextNow) -> tuple[PluginName, ...]:
        """The apps the Context itself owns, read under the admission hold."""
        ...


class _Idle(NamedTuple):
    """A Context in which nothing runs, waits or can wake the Agent."""

    now: ContextNow
    # What another Context may still have to get from this one.
    channels: tuple[SharedChannel, ...]
    ends: tuple[WorkItemRecord, ...]
    maintenance: bool
    person_waits: bool
    ran: bool
    ended_well: bool


def binds_inbound(gateways: InstanceGatewayState, context_id: str) -> bool:
    """An IM connection, a mailbox or a first contact that waits on its account."""

    return (
        any(
            profile.owner.scope is OwnerScopeKind.CONTEXT
            and profile.owner.owner_id == context_id
            and not profile.retired
            for profile in gateways.profiles
        )
        or any(
            binding.owner_context_id == context_id
            for binding in gateways.email_bindings
        )
        or any(
            str(connection.execution.context_id) == context_id
            for connection in gateways.email_connections
        )
        # It may outlive its connection: the packet waits for the person.
        or any(
            waiting.header.account.owner.scope is OwnerScopeKind.CONTEXT
            and waiting.header.account.owner.owner_id == context_id
            for waiting in gateways.im_discoveries
        )
    )


class RestingContexts:
    def __init__(
        self,
        *,
        contexts: ContextReads,
        instance: Callable[[], InstanceRows],
        wakes: InputWakes,
        execution: ExecutionConfig,
        applications: OwnedApplications,
        commands: ContextCloseCommandPort,
        coordinator: ContextAdmissionCoordinator,
        deadline: Callable[[], LocalDeadline],
        clock: Callable[[], OccurredAt],
    ) -> None:
        self._contexts = contexts
        self._instance = instance
        self._wakes = wakes
        self._execution = execution
        self._applications = applications
        self._commands = commands
        self._coordinator = coordinator
        self._deadline = deadline
        self._clock = clock

    async def __call__(self, context_id: ContextId) -> ContextRest:
        """Judge one open Context, and close it when it is over."""

        idle = await self._idle(context_id)
        if idle is None:
            return ContextRest.BUSY
        if await self._all_over(context_id, idle) is not None:
            async with self._coordinator.hold():
                # Asked again: something may have reached it before the hold.
                idle = await self._idle(context_id)
                if idle is None:
                    return ContextRest.BUSY
                members = await self._all_over(context_id, idle)
                if members is not None and not await self._own_applications(members):
                    await self._close(idle.now.record)
                    return ContextRest.CLOSES
        return ContextRest.BUSY if idle.maintenance else ContextRest.RESTS

    async def _idle(self, context_id: ContextId) -> _Idle | None:
        instance = self._instance()
        entry = instance.contexts.entry(context_id)
        if (
            entry is None
            or entry.phase is not ContextProvisioningPhase.READY
            or entry.intent.layer is AgentRole.PERSONAL
            or binds_inbound(instance.gateways, str(context_id))
        ):
            return None
        try:
            idle = await self._contexts.read(context_id, self._ask)
            if idle is None or not await self._all_received(context_id, idle):
                return None
        except ContextRuntimeUnavailableError:
            # Nobody can tell what an unreadable one has or has got.
            return None
        return idle

    def _ask(self, rows: ContextRows) -> _Idle | None:
        if work_at_hand(rows, lambda entry: self._wakes(rows, entry)) is not None:
            return None
        last = last_inference(rows)
        return _Idle(
            now=context_now(rows),
            channels=shared_channels(rows),
            ends=rows.where(WORK_ITEM, "ended_again", "1"),
            maintenance=idle_maintenance(
                rows,
                idle_seconds=self._execution.maintenance_idle_seconds,
                min_tail_chars=self._execution.maintenance_idle_min_tail_chars,
            )
            is not None,
            person_waits=person_waits(rows),
            ran=last is not None,
            ended_well=last is not None
            and last.lifecycle is not None
            and last.lifecycle.phase is InferencePhase.SUCCEEDED,
        )

    async def _all_received(self, context_id: ContextId, idle: _Idle) -> bool:
        for shared in idle.channels:
            for receiver_id in shared.receivers:
                if self._instance().contexts.entry(
                    receiver_id
                ) is not None and await owed_messages(
                    self._contexts,
                    context_id,
                    shared.channel.definition.channel_id,
                    receiver_id,
                ):
                    return False
        for item in idle.ends:
            if not await self._was_told(item):
                return False
        return True

    async def _was_told(self, item: WorkItemRecord) -> bool:
        delegation = item.delegation
        if delegation is None or delegation.delegator_context_id is None:
            return True

        def told(rows: ContextRows) -> bool:
            if context_of(rows).lifecycle is not ContextLifecycle.OPEN:
                return True
            record = rows.get(DELEGATION, str(delegation.delegation_id))
            return record is None or (
                record.outcome is not None
                and record.outcome.terminal_message_id == item.terminal_message_id
            )

        delegator_id = delegation.delegator_context_id
        return self._instance().contexts.entry(
            delegator_id
        ) is None or await self._contexts.read(delegator_id, told)

    async def _all_over(
        self, context_id: ContextId, idle: _Idle
    ) -> tuple[_Idle, ...] | None:
        """A child and those below it, when nobody waits for any of them."""

        contexts = self._instance().contexts
        entry = contexts.entry(context_id)
        if entry is None or entry.intent.layer is not AgentRole.CHILD:
            return None
        below: list[_Idle] = []
        for member_id in contexts.descendant_context_ids(context_id):
            member = await self._idle(member_id)
            if member is None:
                return None
            below.append(member)
        # One without instructions holds a worker run from outside; it is over
        # once every Agent in it is.
        holds_agents = not idle.ran and not idle.now.record.instructions
        if (
            not (
                below and all(member.ended_well for member in below)
                if holds_agents
                else idle.ended_well
            )
            or any(member.person_waits for member in (idle, *below))
            or await self._awaited(context_id, entry.intent.parent_context_id)
        ):
            return None
        return (idle, *below)

    async def _awaited(
        self, context_id: ContextId, parent_id: ContextId | None
    ) -> bool:
        """Whether its parent delegated work it has not yet received the end of."""

        try:
            return parent_id is not None and await self._contexts.read(
                parent_id,
                lambda rows: any(
                    # A damaged one may be for this Agent, which then stays.
                    isinstance(delegation, StoredRowInvalid)
                    or delegation.receiver_context_id == context_id
                    for _number, delegation in rows.readable(
                        DELEGATION, RowPage(lookup=DELEGATION.unfinished)
                    )
                ),
            )
        except ContextRuntimeUnavailableError:
            return True

    async def _own_applications(self, members: tuple[_Idle, ...]) -> bool:
        for member in members:
            if (
                member.now.record.lifecycle is ContextLifecycle.OPEN
                and await self._applications.owned_held(member.now)
            ):
                return True
        return False

    async def _close(self, record: ContextRecord) -> None:
        command_id = reclaim_close_command_id(record.context_id, record.revision)
        logger.info(
            "RestingContexts: closing a finished child Agent; "
            "its drivers release their sessions; context_id={} revision={}",
            record.context_id,
            record.revision,
        )
        await self._commands.submit_held(
            record.context_id,
            Command(
                command_id=command_id,
                name=REQUEST_CONTEXT_CLOSE,
                data=RequestContextClose(
                    context_id=record.context_id,
                    expected_revision=record.revision,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self._clock(),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=WORKSPACE_RECLAIM_COMPONENT,
                    ),
                ),
            ),
            deadline=self._deadline(),
        )


__all__ = ["ContextRest", "InputWakes", "RestingContexts"]
