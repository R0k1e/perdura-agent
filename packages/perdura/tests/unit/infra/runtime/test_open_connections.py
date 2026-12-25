"""An open connection lasts as long as its own destination stays allowed."""

import anyio
import pytest
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.permission import NetworkNamespace, PermissionLevel
from perdura.abi.tool.availability import AgentRole
from perdura.infra.runtime.open_connections import OpenConnections
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import (
    HostApprovalGrants,
    bind_approval_grants,
    note_allow_once,
)
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("permission.admission")]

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
                network_endpoint_requirement(
                    destination,
                    instance_id=LOCAL_INSTANCE_ID,
                    namespace=NetworkNamespace.TASK,
                    level=PermissionLevel.READ_WRITE,
                ),
                authorize,
            ):
                self.open.set()
                await anyio.sleep_forever()
        except NetworkEgressDenied as denied:
            self.denied = denied
        finally:
            self.closed.set()


async def test_only_the_connection_whose_destination_was_taken_back_closes() -> None:
    connections = OpenConnections()
    files, news = _Held(), _Held()
    async with anyio.create_task_group() as group:
        group.start_soon(files.hold, connections, _FILES)
        group.start_soon(news.hold, connections, _NEWS)
        await files.open.wait()
        await news.open.wait()

        assert connections.authority_changed(_OWNER)
        connections.end_refused(_OWNER, _allowing(_FILES, _NEWS))
        await anyio.wait_all_tasks_blocked()
        assert not files.closed.is_set()

        assert connections.authority_changed(_OWNER)
        connections.end_refused(_OWNER, _allowing(_NEWS))
        await files.closed.wait()
        assert files.denied is not None
        assert files.denied.destination == _FILES
        await anyio.wait_all_tasks_blocked()
        assert not news.closed.is_set()
        group.cancel_scope.cancel()
    assert not connections.authority_changed(_OWNER)


async def test_a_connection_allowed_once_outlasts_other_changes() -> None:
    connections = OpenConnections()
    held = _Held()

    async def allowed_once() -> None:
        note_allow_once((_entry(_FILES),))

    async def call() -> None:
        with bind_approval_grants(HostApprovalGrants(), str(_OWNER), 0):
            await held.hold(connections, _FILES, allowed_once)

    async with anyio.create_task_group() as group:
        group.start_soon(call)
        await held.open.wait()
        assert connections.authority_changed(_OWNER)
        connections.end_refused(_OWNER, _allowing())
        await anyio.wait_all_tasks_blocked()
        assert not held.closed.is_set()
        group.cancel_scope.cancel()


async def test_a_change_during_the_admission_asks_for_it_again() -> None:
    connections = OpenConnections()
    held = _Held()
    asked = 0

    async def authorize() -> None:
        nonlocal asked
        asked += 1
        if asked == 1:
            # Taken back after this admission read its authority.
            connections.authority_changed(_OWNER)
            connections.end_refused(_OWNER, _allowing())
            return
        raise NetworkEgressDenied("no longer allowed", destination=_FILES)

    await held.hold(connections, _FILES, authorize)
    assert asked == 2
    assert not held.open.is_set()
    assert held.denied is not None
