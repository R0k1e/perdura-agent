"""Plugin leaf dispatch preserves the Host-owned typed preparation boundary."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from perdura.abi.execution.plugin_operations import (
    PluginExactPackageRequest,
    PluginRemoteInstallRequest,
)
from perdura.abi.execution.run_owned_operations import PluginOperation
from perdura.abi.plugin.host_ports import PreparedEffect
from perdura.abi.plugin.permission import (
    PermissionLevel,
    PermissionRequirement,
    PluginCatalogPermissionObject,
)
from perdura.plugins.builtin.plugin.execution_provider import PluginExecutionProvider
from perdura.primitive.identities import InstanceId
from pydantic import ValidationError


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "arguments", "expected"),
    [
        (
            PluginOperation.REMOVE,
            {"name": "weather", "version": "1.0.0"},
            PluginExactPackageRequest,
        ),
        (
            PluginOperation.INSTALL_REMOTE,
            {
                "candidate_id": "codex:opaque",
                "name": "weather",
                "version": "1.0.0",
                "content_digest": "a" * 64,
            },
            PluginRemoteInstallRequest,
        ),
    ],
)
async def test_leaf_delegates_closed_request_to_same_host_preparation(
    operation, arguments, expected
):
    requirement = PermissionRequirement(
        object=PluginCatalogPermissionObject(
            instance_id=InstanceId("plugin-delegation"),
            catalog_identity="plugins",
        ),
        level=PermissionLevel.READ_WRITE,
    )

    async def execute(value, current):
        return None

    prepared = PreparedEffect(
        provider_input=expected.model_validate(arguments),
        _execute=execute,
        requirements=(requirement,),
    )
    host = SimpleNamespace(prepare_host_operation=AsyncMock(return_value=prepared))
    context = SimpleNamespace(run_owned_operations=host)
    registration = next(
        item for item in PluginExecutionProvider().ops() if item.name == operation.value
    )
    assert registration.prepare is not None
    result = await registration.prepare(arguments, context)
    assert result is prepared
    called_operation, request, called_context = (
        host.prepare_host_operation.await_args.args
    )
    assert called_operation is operation
    assert type(request) is expected
    assert called_context is context
    assert result.requirements == (requirement,)


@pytest.mark.asyncio
async def test_invalid_plugin_request_is_refused_before_host_preparation():
    host = SimpleNamespace(prepare_host_operation=AsyncMock())
    context = SimpleNamespace(run_owned_operations=host)
    registration = next(
        item
        for item in PluginExecutionProvider().ops()
        if item.name == PluginOperation.REMOVE.value
    )
    assert registration.prepare is not None
    with pytest.raises(ValidationError):
        await registration.prepare(
            {"name": "weather", "version": "1.0.0", "path": "/foreign"}, context
        )
    host.prepare_host_operation.assert_not_awaited()
