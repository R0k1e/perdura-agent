from __future__ import annotations

import anyio
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.runtime_registries import probe_builtin_plugin_registry
from perdura.abi.plugin.gateway import (
    IMSetupSessionStartRequest,
    IMSetupSessionState,
    IMSetupSessionStatus,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.infra.setup.gateway_sessions import (
    GatewaySetupCoordinator,
    GatewaySetupSessionRegistry,
)


class _Configuration:
    @property
    def instance_dir(self):
        raise NotImplementedError

    async def upsert_im_profile(self, request):
        raise NotImplementedError

    async def im_profile_snapshot(
        self, platform: str, name: str, *, owner: IMProfileOwner
    ):
        raise NotImplementedError

    def read_secret_values(self):
        raise NotImplementedError

    def resolve_secret_value(self, name: str | None):
        raise NotImplementedError


def _status(state: IMSetupSessionState) -> IMSetupSessionStatus:
    return IMSetupSessionStatus(
        session_id="feishu:main:test",
        platform="feishu",
        name="main",
        state=state,
    )


@pytest.mark.anyio
async def test_im_session_stream_stops_after_terminal_state() -> None:
    registry = GatewaySetupSessionRegistry()
    registry.put(_status(IMSetupSessionState.WAITING_FOR_SCAN))
    coordinator = GatewaySetupCoordinator(
        _Configuration(),
        plugin_registry=probe_builtin_plugin_registry(frozenset({PluginSurface.IM})),
        session_registry=registry,
    )

    async with anyio.create_task_group() as task_group:
        received: list[IMSetupSessionState] = []
        completed = anyio.Event()

        async def consume() -> None:
            async for status in coordinator.watch_gateway_session("feishu:main:test"):
                received.append(status.state)
            completed.set()

        task_group.start_soon(consume)
        await anyio.sleep(0)
        registry.put(_status(IMSetupSessionState.COMPLETED))
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await completed.wait()

    assert received == [
        IMSetupSessionState.WAITING_FOR_SCAN,
        IMSetupSessionState.COMPLETED,
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "non_refreshable_state",
    (
        IMSetupSessionState.WAITING_FOR_SCAN,
        IMSetupSessionState.READY,
        IMSetupSessionState.COMPLETED,
    ),
)
async def test_non_refreshable_gateway_setup_rejects_refresh_before_mutation(
    non_refreshable_state: IMSetupSessionState,
) -> None:
    registry = GatewaySetupSessionRegistry()
    original = _status(non_refreshable_state)
    registry.put(original)
    registry.put_request(
        original.session_id,
        IMSetupSessionStartRequest(
            platform="feishu", name="main", owner=IMProfileOwner.instance()
        ),
    )
    coordinator = GatewaySetupCoordinator(
        _Configuration(),
        plugin_registry=probe_builtin_plugin_registry(frozenset({PluginSurface.IM})),
        session_registry=registry,
    )

    with pytest.raises(
        ValueError,
        match=f"current_state='{non_refreshable_state.value}'",
    ):
        await coordinator.refresh_gateway_session(original.session_id)

    assert coordinator.get_gateway_session(original.session_id) == original
