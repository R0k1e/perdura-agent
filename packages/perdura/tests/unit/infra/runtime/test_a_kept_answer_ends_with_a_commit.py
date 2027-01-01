"""What a Context was asked is answered again only while it still holds.

Each order below is forced by an event inside the question or the commit, never
by load: the question itself says when it read, and waits to be let go.
"""

from __future__ import annotations

import gc
import sqlite3
import threading
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from anyio import to_thread
from helpers.context_directory import acknowledge_context_ready, admit_context_intent
from helpers.context_execution import responsible_descriptor
from helpers.context_owner import bare_context_artifacts
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextControlAction
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.observability import ContextOwnerFailure
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.actor.ref import ActorFaultedError
from perdura.kernel.context.control import CONTROL_CONTEXT, ControlContext
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.now import context_now
from perdura.kernel.context.reads import ContextRows, StandingQuestion
from perdura.kernel.context.rows import SUBSCRIPTION, WORKSPACE_GRANTS
from perdura.kernel.context.workspace_grants import (
    GRANT_WORKSPACE,
    REVOKE_WORKSPACE_GRANT,
    GrantWorkspace,
    RevokeWorkspaceGrant,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningIntent,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.command_registry import CommandFingerprint
from perdura.kernel.messaging.row_commands import CommittedCommand
from perdura.kernel.messaging.rows import RowStore, Transaction
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
)

pytestmark = pytest.mark.anyio

_AGENT = ContextId("personal")
_GRANT = AlwaysAllowEntry(kind=EscalationKind.NETWORK, target="example.com")
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("person"),
)


class _Agent:
    """One open Context and what a person changes about it."""

    def __init__(self, contexts: ContextSupervisor, root: Path) -> None:
        self.contexts = contexts
        self.store = context_store_path(root, _AGENT)
        self._changes = 0

    async def _change(self, command: Callable[[str], Command]) -> None:
        self._changes += 1
        await self.contexts.submit(
            _AGENT,
            command(f"change-{self._changes}"),
            deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
        )

    async def grant(self) -> None:
        epoch = (await self.contexts.now(_AGENT)).record.permission_goal_epoch
        await self._change(
            lambda name: Command(
                command_id=CommandId(name),
                name=GRANT_WORKSPACE,
                data=GrantWorkspace(
                    context_id=_AGENT,
                    goal_epoch=epoch,
                    entries=(_GRANT,),
                    request_message_id=MessageId(f"{name}-request"),
                    message_id=MessageId(name),
                    occurred_at=OccurredAt(2),
                    source=_SOURCE,
                ),
            )
        )

    async def revoke(self) -> None:
        await self._change(
            lambda name: Command(
                command_id=CommandId(name),
                name=REVOKE_WORKSPACE_GRANT,
                data=RevokeWorkspaceGrant(
                    context_id=_AGENT,
                    entry=_GRANT,
                    message_id=MessageId(name),
                    occurred_at=OccurredAt(3),
                    source=_SOURCE,
                ),
            )
        )

    async def pause(self, *, revision: int) -> None:
        await self._change(
            lambda name: Command(
                command_id=CommandId(name),
                name=CONTROL_CONTEXT,
                data=ControlContext(
                    context_id=_AGENT,
                    expected_revision=revision,
                    action=ContextControlAction.PAUSE,
                    message_id=MessageId(name),
                    occurred_at=OccurredAt(4),
                    source=_SOURCE,
                ),
            )
        )

    async def grants(self) -> tuple[AlwaysAllowEntry, ...]:
        """What the loop and another thread are told, which must be the same."""

        told = (await self.contexts.now(_AGENT)).workspace_grants
        at_once = await to_thread.run_sync(self.contexts.now_at_once, _AGENT)
        assert at_once.workspace_grants == told
        return told


@asynccontextmanager
async def _agent(root: Path) -> AsyncIterator[_Agent]:
    directory = admit_context_intent(
        ContextDirectory(),
        ContextProvisioningIntent(
            context_id=_AGENT,
            parent_context_id=None,
            parent_endpoint=None,
            layer=AgentRole.PERSONAL,
            operation_id=OperationId("create"),
            title="Agent",
            instructions="Work",
            initial_responsible=responsible_descriptor(_AGENT),
            initial_declarations=ContextDeclarations(),
        ),
        MessageId("provisioned"),
    )
    supervisor = ContextSupervisor(
        diagnostics=BindableRuntimeDiagnosticSink(),
        activity=LogAdvanceHub(location="kept answers"),
        instance_root=root,
        directory=lambda: directory,
        artifacts=bare_context_artifacts(root),
        clock=lambda: OccurredAt(1),
        mailbox_capacity=4,
        command_timeout_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        shutdown_timeout_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )
    async with supervisor.running() as contexts:
        opened = await contexts.ensure_context(directory.entries[0])
        directory = acknowledge_context_ready(
            directory, _AGENT, MessageId("provisioned"), opened
        )
        yield _Agent(contexts, root)


class _Overtaken:
    """A question that reads, and answers only once it is let go."""

    def __init__(self) -> None:
        self.has_read = threading.Event()
        self.let_go = threading.Event()
        self.question = StandingQuestion(self)

    def __call__(self, rows: ContextRows) -> tuple[AlwaysAllowEntry, ...]:
        grants = context_now(rows).workspace_grants
        self.has_read.set()
        assert self.let_go.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        return grants

    @asynccontextmanager
    async def reading(
        self, agent: _Agent
    ) -> AsyncIterator[list[tuple[AlwaysAllowEntry, ...]]]:
        """Something happens between what it reads and its answer."""

        told: list[tuple[AlwaysAllowEntry, ...]] = []

        async def ask() -> None:
            told.append(await agent.contexts.read(_AGENT, self.question))

        async with anyio.create_task_group() as checks:
            checks.start_soon(ask)
            try:
                assert await to_thread.run_sync(
                    self.has_read.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
                yield told
            finally:
                self.let_go.set()


@pytest.mark.parametrize("at_rest", (False, True))
@pytest.mark.parametrize("taken_back", (False, True))
async def test_a_reader_that_a_commit_overtook_leaves_no_answer_behind(
    tmp_path: Path, taken_back: bool, at_rest: bool
) -> None:
    before, after = ((_GRANT,), ()) if taken_back else ((), (_GRANT,))
    async with _agent(tmp_path) as agent:
        if taken_back:
            await agent.grant()
        if at_rest:
            # The change opens the owner again while the reader has the store.
            assert await agent.contexts.release(_AGENT)
        slow = _Overtaken()
        async with slow.reading(agent) as told:
            await (agent.revoke() if taken_back else agent.grant())
            # Whoever asks after the receipt is told of the change at once.
            assert await agent.grants() == after
        # The check that began first is told what held when it read.
        assert told == [before]
        assert await agent.contexts.read(_AGENT, slow.question) == after
        assert await agent.grants() == after


async def test_an_answer_holds_until_a_kind_of_row_it_read_is_written(
    tmp_path: Path,
) -> None:
    asked: list[str] = []

    def note[AnswerT](
        name: str, ask: Callable[[ContextRows], AnswerT]
    ) -> StandingQuestion[AnswerT]:
        def noted(rows: ContextRows) -> AnswerT:
            asked.append(name)
            return ask(rows)

        return StandingQuestion(noted)

    grants = note("grants", lambda rows: rows.get(WORKSPACE_GRANTS, "singleton"))
    # No row of the kind is there: that nothing was found is an answer too.
    subscriptions = note("subscriptions", lambda rows: rows.all(SUBSCRIPTION))
    position = note("position", lambda rows: rows.position)

    async with _agent(tmp_path) as agent:

        async def ask_all() -> list[str]:
            asked.clear()
            for question in (grants, subscriptions, position):
                await agent.contexts.read(_AGENT, question)
            return list(asked)

        assert await ask_all() == ["grants", "subscriptions", "position"]
        assert await ask_all() == []
        await agent.grant()
        assert await ask_all() == ["grants", "position"]
        # An ordinary question is asked every time.
        ordinary: list[int] = []
        for _ in range(2):
            await agent.contexts.read(_AGENT, lambda rows: ordinary.append(1))
        assert ordinary == [1, 1]


async def test_an_answer_at_rest_stands_until_an_owner_opens(tmp_path: Path) -> None:
    asked: list[int] = []

    def ask(rows: ContextRows) -> tuple[AlwaysAllowEntry, ...]:
        asked.append(1)
        return context_now(rows).workspace_grants

    question = StandingQuestion(ask)
    async with _agent(tmp_path) as agent:
        assert await agent.contexts.release(_AGENT)
        # What was kept beside the owner may stand as well.
        await agent.contexts.read(_AGENT, question)
        asked.clear()
        for _ in range(3):
            assert await agent.contexts.read(_AGENT, question) == ()
        assert asked == []
        # The store may be written from here on, whatever by.
        await agent.grant()
        assert await agent.contexts.read(_AGENT, question) == (_GRANT,)
        assert asked == [1]
        assert await agent.contexts.release(_AGENT)
        assert await agent.contexts.read(_AGENT, question) == (_GRANT,)
        assert asked == [1]


@pytest.mark.parametrize("at_rest", (False, True))
async def test_nothing_stands_of_a_context_that_is_deleted(
    tmp_path: Path, at_rest: bool
) -> None:
    class Told:
        """An answer that something else can wait to see gone."""

    question = StandingQuestion(lambda _rows: Told())
    async with _agent(tmp_path) as agent:
        if at_rest:
            assert await agent.contexts.release(_AGENT)
        told = weakref.ref(await agent.contexts.read(_AGENT, question))
        assert told() is not None
        assert told() is await agent.contexts.read(_AGENT, question)
        await agent.contexts.quiesce(_AGENT)
        with pytest.raises(ContextRuntimeUnavailableError):
            await agent.contexts.read(_AGENT, question)
        gc.collect()
        assert told() is None


async def test_what_a_commit_did_not_change_is_told_at_its_position(
    tmp_path: Path,
) -> None:
    """The declarations outlive a commit; the position they are told at does not."""

    async with _agent(tmp_path) as agent:
        await agent.grant()
        before = await agent.contexts.now(_AGENT)
        await agent.pause(revision=before.record.revision)
        after = await agent.contexts.now(_AGENT)
        assert after.position > before.position
        assert after.position == await agent.contexts.read(
            _AGENT, lambda rows: rows.position
        )
        assert after.record.control_revision > before.record.control_revision
        assert after.workspace_grants == (_GRANT,)


async def test_a_refused_command_leaves_the_stored_answer(tmp_path: Path) -> None:
    async with _agent(tmp_path) as agent:
        await agent.grant()
        assert await agent.grants() == (_GRANT,)
        with pytest.raises(Exception, match="revision"):
            await agent.pause(revision=99)
        assert await agent.grants() == (_GRANT,)
        await agent.revoke()
        assert await agent.grants() == ()


@pytest.mark.parametrize("stored", (True, False))
async def test_a_commit_of_unknown_outcome_leaves_no_kept_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored: bool
) -> None:
    """The writer never learns whether the store took the change; readers do."""

    execute = SQLiteMessageLog.execute
    async with _agent(tmp_path) as agent:
        await agent.grant()
        assert await agent.grants() == (_GRANT,)
        left = () if stored else (_GRANT,)
        seen_meanwhile: list[tuple[AlwaysAllowEntry, ...]] = []

        async def lost[TransactionT: Transaction](
            log: SQLiteMessageLog,
            command: Command,
            fingerprint: CommandFingerprint,
            run: Callable[[RowStore, LogPosition], TransactionT],
        ) -> CommittedCommand[TransactionT]:
            if stored:
                await execute(log, command, fingerprint, run)
            # The store is done with it, and its writer does not know yet.
            seen_meanwhile.append(await agent.grants())
            raise RuntimeError("The answer of the store was lost")

        monkeypatch.setattr(SQLiteMessageLog, "execute", lost)
        with pytest.raises(ActorFaultedError):
            await agent.revoke()
        assert seen_meanwhile == [left]
        assert await agent.grants() == left


async def test_damage_that_a_read_meets_is_not_hidden_by_a_kept_answer(
    tmp_path: Path,
) -> None:
    async with _agent(tmp_path) as agent:
        await agent.grant()
        assert await agent.grants() == (_GRANT,)
        with sqlite3.connect(agent.store) as connection:
            connection.execute(
                "UPDATE object SET body = '{}' WHERE kind = ?", (WORKSPACE_GRANTS.name,)
            )
        connection.close()

        async def failure(ask: Awaitable[object]) -> ContextOwnerFailure | None:
            with pytest.raises(ContextRuntimeUnavailableError) as refused:
                await ask
            return refused.value.failure

        met = agent.contexts.read(
            _AGENT, lambda rows: rows.get(WORKSPACE_GRANTS, "singleton")
        )
        assert await failure(met) is ContextOwnerFailure.RECORDS_INVALID
        now = agent.contexts.now(_AGENT)
        assert await failure(now) is ContextOwnerFailure.RECORDS_INVALID


async def test_an_owner_that_opens_again_answers_from_the_store(tmp_path: Path) -> None:
    async with _agent(tmp_path) as agent:
        await agent.grant()
        assert await agent.grants() == (_GRANT,)
        assert await agent.contexts.release(_AGENT)
        # The last connection to the store is gone, those that only read too.
        assert not agent.store.with_name(f"{agent.store.name}-wal").exists()
        assert await agent.grants() == (_GRANT,)
        await agent.revoke()
        assert await agent.grants() == ()


async def test_a_question_that_outlives_its_owner_is_still_answered(
    tmp_path: Path,
) -> None:
    async with _agent(tmp_path) as agent:
        slow = _Overtaken()
        async with slow.reading(agent) as told:
            assert await agent.contexts.release(_AGENT)
        assert told == [()]
        await agent.grant()
        assert await agent.contexts.read(_AGENT, slow.question) == (_GRANT,)
