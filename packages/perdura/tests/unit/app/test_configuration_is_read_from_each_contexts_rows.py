"""What a Context runs under is read from its own rows and its ancestors'."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from helpers.context_store import CONTEXT
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextLineageNotOpen
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.infra.persistence.message_log.context_row_reads import read_context_rows
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import context_of
from perdura.primitive.identities import ContextId, InferenceAddress

CHILD = ContextId("child")


@dataclass
class _Contexts:
    """The questions of the supervisor, over stores that stay open."""

    held: dict[ContextId, LivedContext]

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self.held[context_id].store.read(question)

    async def now(self, context_id: ContextId) -> ContextNow:
        return await self.read(context_id, context_now)

    def now_at_once(self, context_id: ContextId) -> ContextNow:
        path = self.held[context_id].store.log.path
        return read_context_rows(path, context_id, context_now)


@asynccontextmanager
async def _family(
    root: Path,
) -> AsyncIterator[tuple[LivedContext, LivedContext, ContextRuntimeQueries]]:
    parent = await open_lived_context(root / "parent.db")
    child = await open_lived_context(
        root / "child.db", context_id=CHILD, parent=CONTEXT, layer=AgentRole.WORKSPACE
    )
    await parent.store.step(lambda tx: tx.put(ExecutionSettings(user_timezone="UTC")))
    queries = ContextRuntimeQueries(
        _Contexts({CONTEXT: parent, CHILD: child}),
        coordinator=ContextAdmissionCoordinator(),
        defaults=ExecutionSettings(),
        materializer=AsyncMock(),
    )
    try:
        yield parent, child, queries
    finally:
        await parent.close()
        await child.close()


async def test_a_child_takes_what_its_parent_declares(tmp_path) -> None:
    async with _family(tmp_path) as (_parent, _child, queries):
        lineage = await queries.lineage(CHILD)
        assert [node.context_id for node in lineage.nodes] == [CONTEXT, CHILD]
        read = await queries.plugin_configuration(CHILD, None)
        assert read.settings.user_timezone == "UTC"
        assert queries.resident_configuration(CHILD) == read


async def test_an_inference_keeps_the_configuration_it_was_admitted_with(
    tmp_path,
) -> None:
    async with _family(tmp_path) as (parent, _child, queries):
        admission = await parent.answers(await parent.hears("Hello"))
        identity = admission.origin.operation_id
        before = await queries.inference_execution(CONTEXT, identity)

        await parent.store.step(
            lambda tx: tx.put(ExecutionSettings(user_timezone="Asia/Shanghai"))
        )

        assert await queries.inference_execution(CONTEXT, identity) == before
        address = InferenceAddress(str(identity))
        kept = await queries.plugin_configuration(CONTEXT, address)
        assert kept == before.configuration
        current = await queries.plugin_configuration(CONTEXT, None)
        assert current.settings.user_timezone == "Asia/Shanghai"
        with pytest.raises(LookupError):
            await queries.plugin_configuration(CHILD, address)


async def test_authority_changes_with_the_commit_of_any_ancestor(tmp_path) -> None:
    async with _family(tmp_path) as (parent, child, queries):
        before = queries.permission_revision(CHILD)
        await child.store.step(lambda tx: None)
        assert queries.permission_revision(CHILD) == before

        held = await child.store.read(context_now)
        await parent.is_told("Something else.")
        assert queries.permission_revision(CHILD) != before
        # What the child itself declares is unchanged, so its answer still holds.
        assert await queries.runtime_file_policy(held)

        await child.store.step(
            lambda tx: tx.put(ExecutionSettings(user_timezone="UTC"))
        )
        with pytest.raises(ContextCommandRefused):
            await queries.runtime_file_policy(held)


async def test_a_child_of_a_closed_context_gives_no_access(tmp_path) -> None:
    async with _family(tmp_path) as (parent, _child, queries):
        await queries.require_context_access(CHILD)
        await parent.closes()
        assert (await parent.store.read(context_of)).lifecycle.value != "open"
        with pytest.raises(ContextLineageNotOpen):
            await queries.require_context_access(CHILD)
