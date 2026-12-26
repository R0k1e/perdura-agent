"""An open connection lasts as long as its own destination stays allowed."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import cast

import anyio
import httpx
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.network import (
    NetworkDestinationRequirement,
    NetworkEgressPort,
    NetworkHttpExchange,
    NetworkHttpResponseHead,
)
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.permission import (
    NetworkNamespace,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.runtime.open_connections import OpenConnections
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import (
    HostApprovalGrants,
    bind_approval_grants,
    note_allow_once,
)
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.plugins.network_httpx import EgressAsyncTransport
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_OWNER = ContextId("owner")
_FILES = NetworkDestinationRequirement(host="files.example.test", port=443)
_NEWS = NetworkDestinationRequirement(host="news.example.test", port=443)


def _entry(destination: NetworkDestinationRequirement) -> AlwaysAllowEntry:
    return AlwaysAllowEntry(
        kind=EscalationKind.NETWORK, target=f"{destination.host}:{destination.port}"
    )


def _allowing(*destinations: NetworkDestinationRequirement) -> CurrentFilePolicy:
    """The policy of a Context without network, but for these destinations."""

    record = ContextRecord(
        context_id=_OWNER,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Owner",
        instructions="",
    )
    return CurrentFilePolicy(
        instance_id=LOCAL_INSTANCE_ID,
        context_id=_OWNER,
        goal_epoch=0,
        lineage=ContextLineage(
            nodes=(record,),
            network=False,
            workspace_grants=tuple(map(_entry, destinations)),
        ),
    )


def _requirement(destination: NetworkDestinationRequirement) -> PermissionRequirement:
    return network_endpoint_requirement(
        destination,
        instance_id=LOCAL_INSTANCE_ID,
        namespace=NetworkNamespace.TASK,
        level=PermissionLevel.READ_WRITE,
    )


async def _admitted() -> None:
    return None


class _Held:
    """One connection that stays open until it is closed for its reader."""

    def __init__(self) -> None:
        self.open = anyio.Event()
        self.closed = anyio.Event()
        self.denied: NetworkEgressDenied | None = None

    async def hold(
        self,
        connections: OpenConnections,
        destination: NetworkDestinationRequirement,
        authorize=_admitted,
    ) -> None:
        try:
            async with connections.admitted(
                _OWNER,
                destination,
                _requirement(destination),
                authorize,
            ):
                self.open.set()
                await anyio.sleep_forever()
        except NetworkEgressDenied as denied:
            self.denied = denied
        finally:
            self.closed.set()


class _Policy:
    """What the Context's stored authority says when it is read."""

    def __init__(self, *allowed: NetworkDestinationRequirement) -> None:
        self.current = _allowing(*allowed)
        self.unreadable: Exception | None = None

    async def read(self, context_id: ContextId) -> CurrentFilePolicy:
        assert context_id == _OWNER
        if self.unreadable is not None:
            raise self.unreadable
        return self.current


async def test_only_the_connection_whose_destination_was_taken_back_closes() -> None:
    policy = _Policy(_FILES, _NEWS)
    connections = OpenConnections(policy.read)
    files, news = _Held(), _Held()
    async with anyio.create_task_group() as group:
        group.start_soon(files.hold, connections, _FILES)
        group.start_soon(news.hold, connections, _NEWS)
        await files.open.wait()
        await news.open.wait()

        await connections.authority_changed(_OWNER)
        await anyio.wait_all_tasks_blocked()
        assert not files.closed.is_set()

        policy.current = _allowing(_NEWS)
        await connections.authority_changed(_OWNER)
        await files.closed.wait()
        assert files.denied is not None
        assert files.denied.destination == _FILES
        await anyio.wait_all_tasks_blocked()
        assert not news.closed.is_set()
        group.cancel_scope.cancel()


async def test_a_connection_allowed_once_outlasts_other_changes() -> None:
    connections = OpenConnections(_Policy().read)
    held = _Held()

    async def allowed_once() -> None:
        note_allow_once((_entry(_FILES),))
        # Its own card is a change of the Context too.
        await connections.authority_changed(_OWNER)

    async def call() -> None:
        with bind_approval_grants(HostApprovalGrants(), str(_OWNER), 0):
            await held.hold(connections, _FILES, allowed_once)

    async with anyio.create_task_group() as group:
        group.start_soon(call)
        await held.open.wait()
        await connections.authority_changed(_OWNER)
        await anyio.wait_all_tasks_blocked()
        assert not held.closed.is_set()
        group.cancel_scope.cancel()


async def test_an_admission_is_asked_once_however_often_the_context_changes() -> None:
    connections = OpenConnections(_Policy(_FILES).read)
    held = _Held()
    asked = 0

    async def authorize() -> None:
        nonlocal asked
        asked += 1
        await connections.authority_changed(_OWNER)

    async with anyio.create_task_group() as group:
        group.start_soon(held.hold, connections, _FILES, authorize)
        await held.open.wait()
        group.cancel_scope.cancel()
    assert asked == 1


async def test_a_permission_taken_back_during_the_admission_opens_nothing() -> None:
    policy = _Policy(_FILES)
    connections = OpenConnections(policy.read)
    held = _Held()

    async def authorize() -> None:
        # Taken back after this admission read its authority.
        policy.current = _allowing()
        await connections.authority_changed(_OWNER)

    await held.hold(connections, _FILES, authorize)
    assert not held.open.is_set()
    assert held.denied is not None


async def test_a_permission_taken_back_while_judged_after_the_admission_closes() -> (
    None
):
    """The judgement read its policy just before the revocation."""

    policy = _Policy(_FILES)
    held = _Held()
    reads = 0

    async def read(context_id: ContextId) -> CurrentFilePolicy:
        nonlocal reads
        reads += 1
        answer = await policy.read(context_id)
        if reads == 1:
            policy.current = _allowing()
            await connections.authority_changed(_OWNER)
        return answer

    connections = OpenConnections(read)

    async def authorize() -> None:
        await connections.authority_changed(_OWNER)

    await held.hold(connections, _FILES, authorize)
    assert held.denied is not None


async def test_an_earlier_judgement_that_ends_last_hides_no_revocation() -> None:
    policy = _Policy(_FILES)
    earlier_read, later_judged = anyio.Event(), anyio.Event()
    reads = 0

    async def read(context_id: ContextId) -> CurrentFilePolicy:
        nonlocal reads
        reads += 1
        answer = await policy.read(context_id)
        if reads == 1:
            earlier_read.set()
            await later_judged.wait()
        else:
            # The earlier judgement ends while this one still reads.
            later_judged.set()
            await anyio.wait_all_tasks_blocked()
        return answer

    connections = OpenConnections(read)
    held = _Held()
    async with anyio.create_task_group() as group:
        group.start_soon(held.hold, connections, _FILES)
        await held.open.wait()
        group.start_soon(connections.authority_changed, _OWNER)
        await earlier_read.wait()
        policy.current = _allowing()
        await connections.authority_changed(_OWNER)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await held.closed.wait()


@pytest.mark.parametrize(
    "unreadable",
    [
        PermissionError("the lineage is closed"),
        ContextRuntimeUnavailableError(_OWNER),
        ContextCommandRefused("the Context is closing"),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_a_connection_that_cannot_be_judged_closes(unreadable: Exception) -> None:
    policy = _Policy(_FILES)
    connections = OpenConnections(policy.read)
    held = _Held()
    async with anyio.create_task_group() as group:
        group.start_soon(held.hold, connections, _FILES)
        await held.open.wait()
        policy.unreadable = unreadable
        await connections.authority_changed(_OWNER)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await held.closed.wait()
    assert held.denied is not None


@pytest.mark.parametrize("ended", [True, False], ids=["ended", "cut"])
async def test_only_work_the_revocation_cut_is_refused(ended: bool) -> None:
    policy = _Policy(_FILES)
    connections = OpenConnections(policy.read)
    received: list[str] = []

    async def request() -> None:
        async with connections.admitted(
            _OWNER, _FILES, _requirement(_FILES), _admitted
        ):
            policy.current = _allowing()
            await connections.authority_changed(_OWNER)
            if not ended:
                await anyio.sleep_forever()
            received.append("the whole answer")

    if ended:
        await request()
        assert received == ["the whole answer"]
    else:
        with pytest.raises(NetworkEgressDenied, match="taken back"):
            await request()
        assert received == []


class _HeldExchange:
    """An egress whose one answer stays open, as long as its connection does."""

    def __init__(self, connections: OpenConnections) -> None:
        self._connections = connections

    @asynccontextmanager
    async def open_http(self, head, body):
        del head, body

        async def blocks() -> AsyncIterator[bytes]:
            yield b"first"
            await anyio.sleep_forever()

        async with self._connections.admitted(
            _OWNER, _FILES, _requirement(_FILES), _admitted
        ):
            yield NetworkHttpExchange(
                head=NetworkHttpResponseHead(
                    status_code=200, headers=(), url="https://files.example.test"
                ),
                body=blocks(),
            )


@pytest.mark.parametrize("waits_for", ["the next block", "something else"])
async def test_a_client_reads_why_its_answer_was_cut(waits_for: str) -> None:
    """Wherever the reader of an open answer waits, it learns of the refusal."""

    policy = _Policy(_FILES)
    connections = OpenConnections(policy.read)
    reading = anyio.Event()
    read: list[str] = []

    async def take_back() -> None:
        await reading.wait()
        policy.current = _allowing()
        await connections.authority_changed(_OWNER)

    async with (
        anyio.create_task_group() as group,
        httpx.AsyncClient(
            transport=EgressAsyncTransport(
                cast("NetworkEgressPort", _HeldExchange(connections))
            )
        ) as client,
    ):
        group.start_soon(take_back)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            try:
                async with client.stream("GET", "https://files.example.test") as answer:
                    async for block in answer.aiter_raw():
                        assert block == b"first"
                        reading.set()
                        if waits_for == "something else":
                            await anyio.sleep_forever()
            except NetworkEgressDenied as denied:
                read.append(str(denied))
    # Asked out here, because the group would take a bare cancellation as its own.
    assert len(read) == 1
    assert "taken back" in read[0]


async def test_a_reader_that_is_stopped_itself_reads_no_refusal() -> None:
    connections = OpenConnections(_Policy(_FILES).read)
    async with httpx.AsyncClient(
        transport=EgressAsyncTransport(
            cast("NetworkEgressPort", _HeldExchange(connections))
        )
    ) as client:
        with anyio.CancelScope() as reader:
            async with client.stream("GET", "https://files.example.test") as answer:
                async for _block in answer.aiter_raw():
                    reader.cancel()
    assert reader.cancelled_caught
