"""Network on admits an addressable endpoint; network off refuses before connect."""

from contextlib import asynccontextmanager

import pytest
from helpers.code_call_operations import open_code_call_context
from helpers.context_store import SOURCE
from helpers.streaming_origin import EchoOrigin
from perdura.abi.execution.network import (
    DEFAULT_NETWORK_STREAM_POLICY,
    NetworkDestinationRequirement,
    TaskEgressUpstreamProxy,
    TaskSessionControlledEgressRoute,
    TaskSessionNetworkRoutes,
)
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.host_egress import NetworkEgressDenied, http_destination
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.infra.runtime.sandbox import network_egress
from perdura.infra.runtime.sandbox.network_egress import (
    HostConfiguredEgress,
    TaskEgressAuthority,
    TaskSessionEgressRouter,
    bind_host_configured_egress,
)
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.context.rows import MESSAGE, context_record
from perdura.kernel.context.security_commands import (
    CHANGE_CONTEXT_PERMISSIONS,
    ChangeContextPermissions,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.identities import MessageId, OccurredAt

_API = NetworkDestinationRequirement(host="api.example.test", port=443)
_MAIL = NetworkDestinationRequirement(host="mail.example.test", port=993)


def _requirement(
    destination,
    *,
    level=PermissionLevel.READ_WRITE,
    namespace=NetworkNamespace.TASK,
):
    return network_endpoint_requirement(
        destination,
        instance_id=LOCAL_INSTANCE_ID,
        namespace=namespace,
        level=level,
    )


async def _rules(
    context, *requirements, refused=(), lifetime=PermissionRuleLifetime.CONTINUING
):
    held = await context.rows(context_record)
    rules = tuple(
        ObjectPermissionRule(
            id=f"endpoint-{index}",
            object=requirement.object,
            level=level,
            lifetime=lifetime,
            owner_context_id=context.context_id,
            goal_epoch=held.permission_goal_epoch
            if lifetime is PermissionRuleLifetime.TASK
            else None,
            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        )
        for index, (requirement, level) in enumerate(
            (
                *((item, item.level) for item in requirements),
                *((item, PermissionLevel.NONE) for item in refused),
            )
        )
    )
    edit = f"rules-{len(context.commands)}-{held.revision}"
    await context.held.happens(
        CHANGE_CONTEXT_PERMISSIONS,
        ChangeContextPermissions(
            context_id=context.context_id,
            expected_revision=held.revision,
            permissions=PermissionConfiguration(rules=rules),
            edit_intent_digest=derive_intent_digest(edit),
            message_id=MessageId(edit),
            occurred_at=OccurredAt(context.held.time),
            source=SOURCE,
        ),
    )


@pytest.fixture
async def opened(tmp_path):
    """A Context whose code runs, and its call that carries the traffic."""

    context = await open_code_call_context(tmp_path)
    call = await context.records_call(
        "network.transport", phase=OperationPhase.EXECUTING
    )
    try:
        yield context, TaskEgressAuthority(admission=context.executor(call))
    finally:
        await context.held.close()


async def _messages(context):
    return await context.rows(lambda rows: rows.all(MESSAGE))


def _set_policy(context, *, network: bool, approval: ApprovalPolicy) -> None:
    context.network, context.approval = network, approval


def _controlled_route(port=41234):
    return TaskSessionControlledEgressRoute(
        task_destination=NetworkDestinationRequirement(
            host="bottles.perdura.test", port=port
        ),
        host_source=NetworkDestinationRequirement(host="127.0.0.1", port=port),
    )


def test_task_session_egress_router_rejects_duplicate_destinations():
    route = _controlled_route()
    with pytest.raises(ValueError, match="duplicate Task destination"):
        TaskSessionEgressRouter(
            task_egress=TaskEgressAuthority(),
            routes=TaskSessionNetworkRoutes(controlled=(route, route)),
        )


async def test_network_off_refuses_the_task_endpoint_before_the_host_route_is_used(
    opened,
    monkeypatch: pytest.MonkeyPatch,
):
    contacts = []
    actual_connect = network_egress.connect_tcp

    @asynccontextmanager
    async def recording_connect(addresses, port, *, policy, proxy=None):
        contacts.append((addresses, port))
        async with actual_connect(
            addresses, port, policy=policy, proxy=proxy
        ) as stream:
            yield stream

    monkeypatch.setattr(network_egress, "connect_tcp", recording_connect)
    with EchoOrigin() as echo:
        route = _controlled_route(echo.port)
        context, authority = opened
        router = TaskSessionEgressRouter(
            task_egress=authority, routes=TaskSessionNetworkRoutes(controlled=(route,))
        )
        # A stored Host rule does not admit the Task endpoint while network is off.
        await _rules(
            context, _requirement(route.host_source, namespace=NetworkNamespace.HOST)
        )
        _set_policy(context, network=False, approval=ApprovalPolicy.NEVER)
        before = await _messages(context)
        with pytest.raises(NetworkEgressDenied) as captured:
            async with router.open_tcp(route.task_destination):
                pytest.fail("Network off reached the Host route")
        assert captured.value.refusal is not None
        assert captured.value.refusal.kind.value == "denied"
        assert captured.value.refusal.requirements == (
            _requirement(route.task_destination),
        )
        assert contacts == []
        [explanation] = [
            item for item in await _messages(context) if item not in before
        ]
        assert not explanation.content.request.waits_for_decision
        assert (
            explanation.content.request.permissions[0].requirements
            == captured.value.refusal.requirements
        )
        _set_policy(context, network=True, approval=ApprovalPolicy.ON_REQUEST)
        async with router.open_tcp(route.task_destination) as stream:
            await stream.send(b"controlled-route")
            await stream.send_eof()
            assert await stream.receive() == b"controlled-route"
        assert contacts == [(("127.0.0.1",), echo.port)]
        _set_policy(context, network=False, approval=ApprovalPolicy.NEVER)
        before = await _messages(context)
        with pytest.raises(NetworkEgressDenied) as denied:
            async with router.open_tcp(route.task_destination):
                pytest.fail("Network off contacted the route")
        assert denied.value.refusal is not None
        assert denied.value.refusal.kind.value == "denied"
        assert denied.value.refusal.requirements == (
            _requirement(route.task_destination),
        )
        assert await _messages(context) == before
        assert contacts == [(("127.0.0.1",), echo.port)]


async def test_network_on_admits_every_addressable_endpoint_and_off_refuses_each(
    opened,
):
    """A stored rule for one endpoint neither admits it nor excludes another."""

    context, authority = opened
    await _rules(context, _requirement(_API), lifetime=PermissionRuleLifetime.TASK)
    assert await authority.authorize(_API) is None
    assert await authority.authorize(_MAIL) is None
    _set_policy(context, network=False, approval=ApprovalPolicy.NEVER)
    with pytest.raises(NetworkEgressDenied) as captured:
        await authority.authorize(_API)
    assert captured.value.refusal is not None
    assert captured.value.refusal.kind.value == "denied"
    assert captured.value.refusal.requirements == (_requirement(_API),)
    with pytest.raises(NetworkEgressDenied) as other:
        await authority.authorize(_MAIL)
    assert other.value.refusal is not None
    assert other.value.refusal.requirements == (_requirement(_MAIL),)


@pytest.mark.parametrize(
    "namespace,level",
    (
        (NetworkNamespace.HOST, PermissionLevel.READ_WRITE),
        (NetworkNamespace.TASK, PermissionLevel.READ),
    ),
)
async def test_a_stored_namespace_or_level_does_not_decide_network(
    opened, namespace, level
):
    """Network on admits the write effect; network off refuses it. The rule does not."""

    context, authority = opened
    await _rules(context, _requirement(_API, namespace=namespace, level=level))
    assert await authority.authorize(_API, level=PermissionLevel.READ_WRITE) is None
    _set_policy(context, network=False, approval=ApprovalPolicy.NEVER)
    with pytest.raises(NetworkEgressDenied) as denied:
        await authority.authorize(_API, level=PermissionLevel.READ_WRITE)
    assert denied.value.refusal is not None
    assert denied.value.refusal.kind.value == "denied"


async def test_network_on_admits_read_and_write_and_network_off_refuses_both(
    opened,
):
    """Read and write are not separate network authorities. The switch is."""

    context, authority = opened
    await _rules(context, _requirement(_API, level=PermissionLevel.READ))
    assert (
        await authority.authorize(
            http_destination("https://api.example.test/data"),
            level=PermissionLevel.READ,
        )
        is None
    )
    assert await authority.authorize(_API, level=PermissionLevel.READ_WRITE) is None
    _set_policy(context, network=False, approval=ApprovalPolicy.NEVER)
    with pytest.raises(NetworkEgressDenied) as read_denied:
        await authority.authorize(_API, level=PermissionLevel.READ)
    with pytest.raises(NetworkEgressDenied) as write_denied:
        await authority.authorize(_API, level=PermissionLevel.READ_WRITE)
    assert read_denied.value.refusal is not None
    assert write_denied.value.refusal is not None
    assert read_denied.value.refusal.kind.value == "denied"
    assert write_denied.value.refusal.kind.value == "denied"


async def test_live_authority_reads_the_current_network_policy(opened):
    """A later rule, another goal, and a stored NONE do not change the switch."""

    context, authority = opened
    _set_policy(context, network=False, approval=ApprovalPolicy.NEVER)
    with pytest.raises(NetworkEgressDenied) as closed:
        await authority.authorize(_API)
    assert closed.value.refusal is not None
    assert closed.value.refusal.kind.value == "denied"
    _set_policy(context, network=True, approval=ApprovalPolicy.ON_REQUEST)
    await _rules(context, _requirement(_API), lifetime=PermissionRuleLifetime.TASK)
    assert await authority.authorize(_API) is None
    held = await context.rows(context_record)
    await context.held.happens(
        CHANGE_CONTEXT_METADATA,
        ChangeContextMetadata(
            context_id=context.context_id,
            expected_revision=held.revision,
            instructions="Another goal",
            message_id=MessageId("new-goal"),
            occurred_at=OccurredAt(context.held.time),
            source=SOURCE,
        ),
    )
    assert await authority.authorize(_API) is None
    await _rules(context, _requirement(_API), refused=(_requirement(_API),))
    before = await _messages(context)
    assert await authority.authorize(_API) is None
    assert await _messages(context) == before
    _set_policy(context, network=False, approval=ApprovalPolicy.NEVER)
    before = await _messages(context)
    # The first refusal already explained itself on a card, which is still open.
    with pytest.raises(NetworkEgressDenied) as denied:
        await authority.authorize(_API)
    assert denied.value.refusal is not None
    assert denied.value.refusal.kind.value == "denied"
    assert await _messages(context) == before


@pytest.mark.parametrize("host", ("169.254.169.254", "fe80::1", "169.254.0.1"))
async def test_a_link_local_endpoint_is_denied_before_permission_or_connect(
    opened, host: str
):
    destination = NetworkDestinationRequirement(host=host, port=80)
    with pytest.raises(NetworkEgressDenied) as unoffered:
        _requirement(destination)
    assert unoffered.value.refusal is None
    context, authority = opened
    # A stored rule naming the address still grants nothing.
    await _rules(
        context,
        PermissionRequirement(
            object=NetworkEndpointPermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                namespace=NetworkNamespace.TASK,
                host=destination.host,
                port=80,
            ),
            level=PermissionLevel.READ_WRITE,
        ),
    )
    before = await _messages(context)
    with pytest.raises(NetworkEgressDenied, match="cannot be reached") as denied:
        async with authority.open_tcp(destination):
            pytest.fail("A forbidden address reached connect")
    assert denied.value.refusal is None
    assert await _messages(context) == before


@pytest.mark.parametrize("host", ("0.0.0.0", "::"))
async def test_the_unspecified_address_does_not_borrow_task_local_ownership(
    opened, host: str
):
    """Task-local ownership does not admit an endpoint network off refuses."""

    context, authority = opened
    local = NetworkDestinationRequirement(host="localhost", port=8080)
    unspecified = NetworkDestinationRequirement(host=host, port=8080)
    assert local.names_task_network_environment
    assert not unspecified.names_task_network_environment
    assert await authority.authorize(local) is None
    assert await authority.authorize(unspecified) is None
    _set_policy(context, network=False, approval=ApprovalPolicy.NEVER)
    with pytest.raises(NetworkEgressDenied):
        await authority.authorize(local)
    with pytest.raises(NetworkEgressDenied):
        await authority.authorize(unspecified)
    await _rules(context, _requirement(unspecified))
    with pytest.raises(NetworkEgressDenied) as denied:
        await authority.authorize(unspecified)
    assert denied.value.refusal is not None
    assert denied.value.refusal.kind.value == "denied"


def test_a_non_http_url_is_refused_without_proposing_a_permission():
    with pytest.raises(NetworkEgressDenied, match=r"HTTP\(S\)") as denial:
        http_destination("ftp://api.example.test/file")
    assert denial.value.refusal is None


def test_an_http_url_resolves_the_concrete_port_its_connection_will_use():
    assert http_destination("https://api.example.test/v1") == _API
    assert http_destination("http://api.example.test/v1").port == 80
    assert http_destination("https://api.example.test:8443/v1").port == 8443


_CONFIGURED_MAILBOX = NetworkDestinationRequirement(
    host="mail.example.test",
    port=1143,
)


def test_a_configured_egress_carries_the_endpoint_configuration_closed_for_it() -> None:
    """A Task selects a name; the destination is already fixed when it does."""

    egress = HostConfiguredEgress(endpoint=_CONFIGURED_MAILBOX)

    assert egress.endpoint == _CONFIGURED_MAILBOX


@pytest.mark.anyio
async def test_host_configured_egress_uses_the_resolved_proxy_except_on_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proxy = TaskEgressUpstreamProxy(endpoint="http://127.0.0.1:7890")
    remote = NetworkDestinationRequirement(host="api.anthropic.com", port=443)
    loopback = NetworkDestinationRequirement(host="127.0.0.1", port=8765)
    selected = []
    connection = object()

    @asynccontextmanager
    async def connect(addresses, port, *, policy, proxy):
        selected.append((addresses, port, proxy))
        yield connection

    monkeypatch.setattr(network_egress, "connect_tcp", connect)
    for egress, endpoint in [
        (HostConfiguredEgress(endpoint=remote, proxy=proxy), remote),
        (HostConfiguredEgress(endpoint=loopback, proxy=proxy), loopback),
        (bind_host_configured_egress(proxy)(remote), remote),
    ]:
        async with egress.open_tcp(endpoint) as stream:
            assert stream is connection
    assert selected == [
        ((remote.host,), remote.port, proxy),
        ((loopback.host,), loopback.port, None),
        ((remote.host,), remote.port, proxy),
    ]


def test_a_configured_egress_frames_its_streams_by_the_one_shared_policy() -> None:
    assert (
        HostConfiguredEgress(endpoint=_CONFIGURED_MAILBOX).policy
        is DEFAULT_NETWORK_STREAM_POLICY
    )


def test_a_configured_endpoint_without_a_port_fails_where_it_is_written() -> None:
    """An all-ports authority is not an endpoint a connection can be opened to.

    Configuration parse is where this must fail, not the first connect: an
    operator learns about a missing port when they write one, not when a
    mailbox is first polled.
    """

    with pytest.raises(ValueError, match="concrete port") as failure:
        HostConfiguredEgress(
            endpoint=NetworkDestinationRequirement(
                host="mail.example.test",
            )
        )

    assert "mail.example.test:*" in str(failure.value)


def test_a_malformed_configured_host_fails_where_it_is_written() -> None:
    with pytest.raises(ValueError, match=r"mail\.\.example\.test"):
        HostConfiguredEgress(
            endpoint=NetworkDestinationRequirement(
                host="mail..example.test",
                port=1143,
            )
        )


@pytest.mark.anyio
async def test_a_configured_egress_evaluates_no_network_permission() -> None:
    """An authority with no live admission cannot reach an endpoint.

    Both objects are handed the same endpoint. The Task authority has no
    admission source, so the endpoint is unavailable. The operator-configured
    owner has no permission input at all, so the same endpoint is the one it
    carries.
    """

    with pytest.raises(NetworkEgressDenied) as denied:
        await TaskEgressAuthority().authorize(_CONFIGURED_MAILBOX)
    assert denied.value.refusal is not None
    assert denied.value.refusal.kind.value == "unavailable"

    assert HostConfiguredEgress(endpoint=_CONFIGURED_MAILBOX).endpoint == (
        _CONFIGURED_MAILBOX
    )


_LOOPBACK_MAILBOX = NetworkDestinationRequirement(
    host="127.0.0.1",
    port=1143,
)


def test_a_configured_loopback_endpoint_keeps_the_literal_it_was_written_as() -> None:
    """The fold is the Task's reading, so an operator's mailbox is untouched.

    Once `localhost` means the Task's own network environment, an endpoint that
    stored `localhost` instead of `127.0.0.1` would be dialled into the Task.
    """

    egress = HostConfiguredEgress(endpoint=_LOOPBACK_MAILBOX)

    assert egress.endpoint.host == "127.0.0.1"
    assert _LOOPBACK_MAILBOX.host == "127.0.0.1"


def test_one_loopback_endpoint_reads_as_the_task_and_stays_the_literal() -> None:
    """One value, two readings, chosen by who is asking.

    The Task authority sees the Task's own network environment and folds every
    loopback spelling into one candidate; the operator-configured owner sees the
    literal it will dial, and the two never agree by accident.
    """

    other_literal = NetworkDestinationRequirement(
        host="::1",
        port=1143,
    )

    assert other_literal.matcher_candidate == _LOOPBACK_MAILBOX.matcher_candidate
    assert _LOOPBACK_MAILBOX.names_task_network_environment
    assert other_literal != _LOOPBACK_MAILBOX
    assert HostConfiguredEgress(endpoint=other_literal).endpoint.host == "::1"
