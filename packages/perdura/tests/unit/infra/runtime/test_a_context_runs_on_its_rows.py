"""One supervisor creates a Context, runs its Commands, and lets its owner go."""

import os
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import context_message_registry
from helpers.context_execution import responsible_descriptor
from helpers.context_faults import refuse_commits
from helpers.context_store import CONTEXT, SOURCE
from helpers.damaged_rows import damaged_store_rows
from perdura.abi.context import ContextControlAction
from perdura.abi.observability import ContextOwnerFailure
from perdura.abi.plugin.resource import MediaType
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.persistence.context.layout import (
    context_resources_root,
    context_store_path,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime import context_supervisor
from perdura.infra.runtime.context_supervisor import (
    ContextActorArtifacts,
    ContextSupervisor,
)
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.context import actor as context_actor
from perdura.kernel.context.command_table import context_commands
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.control import CONTROL_CONTEXT, ControlContext
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.rows import RESOURCE
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import (
    CommandId,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
)

STARTED = 1_000_000.0
DAY = 86_400.0
# A close this file makes slow outlasts a wait this short.
_SHORT = 0.3


def _any_packages(_rows: RowReader) -> None:
    return None


@dataclass
class _Host:
    """The Instance's directory of one Context, and a supervisor over it."""

    root: Path
    shutdown_timeout_seconds: float = 5
    entry: ContextDirectoryEntry = field(
        default_factory=lambda: ContextDirectoryEntry(
            intent=ContextProvisioningIntent(
                context_id=CONTEXT,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Garden",
                operation_id=OperationId("created"),
                instructions="Keep the garden.",
                initial_responsible=responsible_descriptor(CONTEXT),
                initial_declarations=ContextDeclarations(),
                parent_endpoint=None,
            ),
            provisioning_message_id=MessageId("provisioned"),
            phase=ContextProvisioningPhase.INTENT,
        )
    )

    @asynccontextmanager
    async def running(self) -> AsyncIterator[ContextSupervisor]:
        context_store_path(self.root, CONTEXT).parent.mkdir(parents=True, exist_ok=True)
        contexts = ContextSupervisor(
            instance_root=self.root,
            activity=LogAdvanceHub(location="test activity"),
            directory=lambda: ContextDirectory(
                personal_context_id=CONTEXT, entries=(self.entry,)
            ),
            artifacts=ContextActorArtifacts(
                commands=context_commands(
                    skill_is_effective=lambda *_asked: True,
                    bytes_match=lambda _context, _record: True,
                ),
                message_definitions=context_message_registry(),
                require_packages=_any_packages,
            ),
            clock=lambda: OccurredAt(STARTED),
            mailbox_capacity=8,
            command_timeout_seconds=5,
            shutdown_timeout_seconds=self.shutdown_timeout_seconds,
            diagnostics=BindableRuntimeDiagnosticSink(),
        )
        async with contexts.running():
            if self.entry.phase is ContextProvisioningPhase.INTENT:
                opened = await contexts.ensure_context(self.entry)
                self.entry = self.entry.model_copy(
                    update={
                        "phase": ContextProvisioningPhase.READY,
                        "opened_message_id": opened,
                    }
                )
            yield contexts


def _control(action: ContextControlAction, name: str) -> Command:
    return Command(
        command_id=CommandId(name),
        name=CONTROL_CONTEXT,
        data=ControlContext(
            context_id=CONTEXT,
            action=action,
            message_id=MessageId(f"{name}-said"),
            occurred_at=OccurredAt(STARTED),
            source=SOURCE,
        ),
    )


async def _send(contexts: ContextSupervisor, command: Command):
    return await contexts.submit(CONTEXT, command, deadline=actor_test_deadline())


async def test_a_new_context_opens_once_and_holds_what_was_declared(tmp_path) -> None:
    host = _Host(tmp_path)
    async with host.running() as contexts:
        now = await contexts.now(CONTEXT)
        assert (now.record.title, now.record.instructions) == (
            "Garden",
            "Keep the garden.",
        )
        assert now.record.opened_message_id == host.entry.opened_message_id
        again = await contexts.ensure_context(host.entry)
        assert again == host.entry.opened_message_id
        assert await contexts.now(CONTEXT) == now


async def test_a_released_context_answers_and_opens_for_the_next_command(
    tmp_path,
) -> None:
    host = _Host(tmp_path)
    async with host.running() as contexts:
        heard = contexts.subscribe(CONTEXT)
        paused = await _send(contexts, _control(ContextControlAction.PAUSE, "pause"))
        assert await heard.receive() == paused.last_position

        assert contexts.open_position(CONTEXT) == paused.last_position
        assert await contexts.release(CONTEXT)
        assert contexts.open_position(CONTEXT) is None
        assert (await contexts.now(CONTEXT)).record.paused
        assert contexts.open_position(CONTEXT) is None

        # The same Command again acts once, and answers as it did.
        assert (
            await _send(contexts, _control(ContextControlAction.PAUSE, "pause"))
            == paused
        )
        resumed = await _send(contexts, _control(ContextControlAction.RESUME, "resume"))
        assert contexts.open_position(CONTEXT) == resumed.last_position
        assert await heard.receive() == resumed.last_position
        assert not (await contexts.now(CONTEXT)).record.paused


async def test_commands_and_releases_that_meet_lose_no_command(tmp_path) -> None:
    host = _Host(tmp_path)
    async with host.running() as contexts:
        answered: list[str] = []

        async def controls(number: int) -> None:
            action = (ContextControlAction.PAUSE, ContextControlAction.CANCEL)[
                number % 2
            ]
            name = f"control-{number}"
            try:
                await _send(contexts, _control(action, name))
            except ContextCommandRefused:
                pass
            answered.append(name)

        async def releases() -> None:
            while len(answered) < 40:
                await contexts.release(CONTEXT)
                await anyio.sleep(0)

        async with anyio.create_task_group() as group:
            group.start_soon(releases)
            for number in range(40):
                group.start_soon(controls, number)
        assert len(set(answered)) == 40


async def test_a_refused_command_leaves_the_owner_serving(tmp_path) -> None:
    host = _Host(tmp_path)
    async with host.running() as contexts:
        before = await contexts.now(CONTEXT)
        with pytest.raises(ContextCommandRefused):
            await _send(contexts, _control(ContextControlAction.RESUME, "resume"))
        assert await contexts.now(CONTEXT) == before
        await _send(contexts, _control(ContextControlAction.PAUSE, "pause"))


async def test_a_context_whose_row_is_damaged_refuses_every_writer(tmp_path) -> None:
    host = _Host(tmp_path)
    async with host.running():
        pass
    connection = sqlite3.connect(context_store_path(tmp_path, CONTEXT))
    connection.execute("UPDATE object SET body = '{}' WHERE kind = 'context'")
    connection.commit()
    connection.close()

    async with host.running() as contexts:
        for _ in range(2):
            with pytest.raises(ContextRuntimeUnavailableError) as refused:
                await _send(contexts, _control(ContextControlAction.PAUSE, "pause"))
            assert refused.value.failure is ContextOwnerFailure.RECORDS_INVALID
            # Releasing what already failed does not make it serve again.
            assert await contexts.release(CONTEXT)


async def test_a_failed_owner_is_told_and_ends_its_listeners_while_its_rows_answer(
    tmp_path,
) -> None:
    host = _Host(tmp_path)
    async with host.running() as contexts:
        contexts.require_available(CONTEXT)
        listener = contexts.subscribe(CONTEXT)
        refuse_commits(tmp_path, CONTEXT)

        with pytest.raises(Exception, match="injected owner commit failure"):
            await _send(contexts, _control(ContextControlAction.PAUSE, "pause"))

        # Running code listens here, and ends when nobody can commit for it.
        with anyio.fail_after(5), pytest.raises(anyio.EndOfStream):
            while True:
                await listener.receive()
        assert not (await contexts.now(CONTEXT)).record.paused
        assert contexts.open_position(CONTEXT) is None
        with pytest.raises(ContextRuntimeUnavailableError) as refused:
            contexts.require_available(CONTEXT)
        assert refused.value.failure is ContextOwnerFailure.STORE_FAILED


async def test_opening_discards_only_what_an_earlier_host_abandoned(tmp_path) -> None:
    host = _Host(tmp_path)
    async with host.running():
        pass
    store = ContentAddressedResourceStore(context_resources_root(tmp_path, CONTEXT))
    abandoned, again, fresh = (
        store.put(body) for body in (b"abandoned", b"put again", b"fresh")
    )

    def age(name: str, at: float) -> None:
        path = context_resources_root(tmp_path, CONTEXT) / name
        os.utime(path, (at, at))

    for written in (abandoned, again):
        age(str(written.locator), STARTED - 2 * DAY)
    age(str(fresh.locator), STARTED)
    # A writer of this Host puts bytes before the owner that keeps them opens.
    store.put(b"put again")

    async with host.running() as contexts:
        await _send(contexts, _control(ContextControlAction.PAUSE, "pause"))

    assert store.read_content(abandoned.digest) is None
    assert store.read_content(again.digest) == b"put again"
    assert store.read_content(fresh.digest) == b"fresh"


async def test_no_body_is_discarded_while_a_row_that_may_name_it_is_damaged(
    tmp_path,
) -> None:
    host = _Host(tmp_path)
    store = ContentAddressedResourceStore(context_resources_root(tmp_path, CONTEXT))
    kept = store.put(b"a file of the person")
    host.entry = host.entry.model_copy(
        update={
            "intent": host.entry.intent.model_copy(
                update={
                    "initial_resources": (
                        ResourceRecord(
                            resource_id=ResourceId("file"),
                            digest=kept.digest,
                            size=kept.size,
                            media_type=MediaType("text/plain"),
                            locator=kept.locator,
                        ),
                    )
                }
            )
        }
    )
    async with host.running():
        pass
    abandoned = store.put(b"abandoned")
    for written in (kept, abandoned):
        path = context_resources_root(tmp_path, CONTEXT) / str(written.locator)
        os.utime(path, (STARTED - 2 * DAY, STARTED - 2 * DAY))

    with damaged_store_rows(context_store_path(tmp_path, CONTEXT), RESOURCE.name):
        async with host.running() as contexts:
            await _send(contexts, _control(ContextControlAction.PAUSE, "pause"))
        assert store.read_content(kept.digest) == b"a file of the person"

    async with host.running() as contexts:
        await _send(contexts, _control(ContextControlAction.RESUME, "resume"))
    assert store.read_content(kept.digest) == b"a file of the person"
    assert store.read_content(abandoned.digest) is None


async def test_a_command_whose_caller_gave_up_still_keeps_the_owner(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = _Host(tmp_path)
    started, finish = anyio.Event(), anyio.Event()
    execute = context_actor.execute_command

    async def slow(*asked):
        started.set()
        await finish.wait()
        return await execute(*asked)

    async with host.running() as contexts:
        await _send(contexts, _control(ContextControlAction.PAUSE, "pause"))
        monkeypatch.setattr(context_actor, "execute_command", slow)
        async with anyio.create_task_group() as group:

            async def asks() -> None:
                await _send(contexts, _control(ContextControlAction.RESUME, "resume"))

            group.start_soon(asks)
            await started.wait()
            group.cancel_scope.cancel()
            with anyio.CancelScope(shield=True):
                released = await _release_soon(contexts)
                finish.set()
        monkeypatch.setattr(context_actor, "execute_command", execute)
        assert released is False
        await _send(contexts, _control(ContextControlAction.PAUSE, "pause-again"))


async def _release_soon(contexts) -> bool | None:
    with anyio.move_on_after(1):
        return await contexts.release(CONTEXT)
    return None


@pytest.mark.parametrize("owner_waits_too", [False, True])
async def test_a_store_that_closes_slowly_opens_for_the_next_command(
    tmp_path, monkeypatch: pytest.MonkeyPatch, owner_waits_too: bool
) -> None:
    """The supervisor's wait may end before the owner's, or both may end."""

    host = _Host(tmp_path, _SHORT if owner_waits_too else 5)
    close = SQLiteMessageLog.close

    async def slow(self) -> None:
        with anyio.CancelScope(shield=True):
            await anyio.sleep(3 * _SHORT)
            await close(self)

    async with host.running() as contexts:
        assert await contexts.release(CONTEXT)
        await _send(contexts, _control(ContextControlAction.PAUSE, "pause"))
        monkeypatch.setattr(
            context_supervisor, "unwind_seconds", lambda _clock, _limit: _SHORT
        )
        monkeypatch.setattr(SQLiteMessageLog, "close", slow)
        with pytest.raises(ContextRuntimeUnavailableError):
            await contexts.release(CONTEXT)
        monkeypatch.setattr(SQLiteMessageLog, "close", close)
        await anyio.sleep(6 * _SHORT)
        await _send(contexts, _control(ContextControlAction.RESUME, "resume"))
        assert not (await contexts.now(CONTEXT)).record.paused
