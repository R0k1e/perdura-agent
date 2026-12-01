"""The setup-session owner is the request the host registry already stored."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import (
    IMProviderSpec,
    IMSetupSessionStartRequest,
    IMSetupSessionState,
    IMSetupSessionStatus,
)
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    EffectiveIMOperationPort,
)
from perdura.infra.runtime.gateway.im_operation_port import CoordinatedIMOperationPort
from perdura.infra.setup.gateway_sessions import (
    GatewaySetupCoordinator,
    GatewaySetupSessionRegistry,
)
from perdura.primitive.identities import ContextId


class _Configuration:
    def __init__(self, instance_dir: Path) -> None:
        self.instance_dir = instance_dir


class _Specs:
    def __init__(self, spec: IMProviderSpec) -> None:
        self._spec = spec

    def require_gateway_spec(self, platform: str) -> IMProviderSpec:
        if platform != self._spec.platform:
            raise ValueError(f"unknown platform={platform!r}")
        return self._spec

    def list_gateway_specs(self) -> tuple[IMProviderSpec, ...]:
        return (self._spec,)


class _Transport:
    async def disconnect(self, *, platform: str, name: str) -> dict[str, object]:
        return {"platform": platform, "name": name}


def _spec() -> IMProviderSpec:
    return IMProviderSpec(
        platform="test_im",
        connect_tool_name="connect",
        connect_description="Connect the test IM provider.",
        connect_signature="()",
        delivery_policy=DeliveryPolicy(
            timeout_seconds=1,
            max_attempts=1,
            backoff_seconds=(),
        ),
        supported_owner_scopes=frozenset(
            {OwnerScopeKind.CONTEXT, OwnerScopeKind.INSTANCE}
        ),
    )


def _coordinator(
    tmp_path: Path,
) -> tuple[GatewaySetupCoordinator, GatewaySetupSessionRegistry]:
    registry = GatewaySetupSessionRegistry()
    coordinator = GatewaySetupCoordinator(
        _Configuration(tmp_path),
        plugin_registry=_Specs(_spec()),
        session_registry=registry,
    )
    return coordinator, registry


def _request(owner: IMProfileOwner) -> IMSetupSessionStartRequest:
    return IMSetupSessionStartRequest(
        platform="test_im",
        name="main",
        owner=owner,
    )


@pytest.mark.anyio
async def test_reserve_stores_the_owner_the_getter_returns(tmp_path: Path) -> None:
    coordinator, registry = _coordinator(tmp_path)
    owner = IMProfileOwner.context(ContextId("context-owner"))

    reserved = await coordinator.reserve_setup_session(_request(owner))

    stored = registry.get_request(reserved.session_id)
    assert stored is not None
    assert coordinator.get_setup_session_owner(reserved.session_id) is stored.owner
    assert stored.owner == owner


def test_a_missing_request_is_not_replaced_with_an_owner(tmp_path: Path) -> None:
    coordinator, registry = _coordinator(tmp_path)

    with pytest.raises(ValueError, match="original request not found"):
        coordinator.get_setup_session_owner("weixin:main:missing")

    assert registry.get_request("weixin:main:missing") is None


def test_two_registries_keep_distinct_owners_for_one_session_id(
    tmp_path: Path,
) -> None:
    session_id = "weixin:main:same-session"
    left, left_registry = _coordinator(tmp_path / "left")
    right, right_registry = _coordinator(tmp_path / "right")
    context_owner = IMProfileOwner.context(ContextId("context-host-a"))
    instance_owner = IMProfileOwner.instance()
    left_request = _request(context_owner)
    right_request = _request(instance_owner)
    for registry, request in (
        (left_registry, left_request),
        (right_registry, right_request),
    ):
        registry.put(
            IMSetupSessionStatus(
                session_id=session_id,
                platform="test_im",
                name="main",
                state=IMSetupSessionState.EXPIRED,
            )
        )
        registry.put_request(session_id, request)

    assert left.get_setup_session_owner(session_id) is left_request.owner
    assert right.get_setup_session_owner(session_id) is right_request.owner
    assert left_request.owner.scope is OwnerScopeKind.CONTEXT
    assert right_request.owner.scope is OwnerScopeKind.INSTANCE
    assert left_registry.get_request(session_id) is left_request
    assert right_registry.get_request(session_id) is right_request


def test_ports_forward_the_recorded_owner_and_not_their_context(
    tmp_path: Path,
) -> None:
    coordinator, registry = _coordinator(tmp_path)
    session_id = "weixin:main:forwarded"
    owner = IMProfileOwner.instance()
    request = _request(owner)
    registry.put_request(session_id, request)
    operation_port = CoordinatedIMOperationPort(
        gateway_specs=_Specs(_spec()),
        setup=coordinator,
        transport=_Transport(),
    )
    requester = ContextId("requester-context")
    scoped = EffectiveIMOperationPort(
        supervisor=None,
        setup_operations=operation_port,
        context_id=requester,
        run_id=None,
        selection=(),
    )

    assert operation_port.get_setup_session_owner(session_id) is request.owner
    assert scoped.get_setup_session_owner(session_id) is request.owner
    assert scoped.get_setup_session_owner(session_id) != IMProfileOwner.context(
        requester
    )


@pytest.mark.anyio
async def test_effective_port_cancel_waits_until_the_provider_worker_leaves(
    tmp_path: Path,
) -> None:
    coordinator, registry = _coordinator(tmp_path)
    session_id = "weixin:main:cancel-wait"
    registry.put(
        IMSetupSessionStatus(
            session_id=session_id,
            platform="test_im",
            name="main",
            state=IMSetupSessionState.WAITING_FOR_EXTERNAL_VERIFICATION,
        )
    )
    started = asyncio.Event()
    finished = asyncio.Event()

    async def worker() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    task = asyncio.create_task(worker())
    registry.register_setup_task(session_id, task)
    operation_port = CoordinatedIMOperationPort(
        gateway_specs=_Specs(_spec()),
        setup=coordinator,
        transport=_Transport(),
    )
    scoped = EffectiveIMOperationPort(
        supervisor=None,
        setup_operations=operation_port,
        context_id=ContextId("requester-context"),
        run_id=None,
        selection=(),
    )
    await started.wait()
    try:
        status = await scoped.cancel_setup_session_and_wait(session_id)
        assert task.done()
        assert finished.is_set()
        assert status.state is IMSetupSessionState.CANCELLED
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
