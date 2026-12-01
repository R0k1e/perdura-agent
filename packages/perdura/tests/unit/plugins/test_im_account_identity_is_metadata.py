"""Account authorization targets come from public Host-held profile metadata."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from perdura.abi.context import ContextRevision
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.gateway import IMAccountPermissionIdentity
from perdura.abi.plugin.im_profile import IMPluginConfig, IMPluginProfileConfig
from perdura.abi.plugin.messaging_identity import resolve_im_account
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.primitive.identities import ContextId, InstanceId


@pytest.mark.anyio
@pytest.mark.parametrize("has_identity", [False, True])
async def test_account_identity_does_not_read_credential_values(
    has_identity: bool,
) -> None:
    def plaintext_reader() -> dict[str, str]:
        raise AssertionError("Account metadata attempted a plaintext backend read")

    identity = IMAccountPermissionIdentity(
        principal="authenticated-bot", service="https://provider.example.test"
    )
    config = IMPluginConfig(
        profiles=(
            IMPluginProfileConfig(
                name="selected",
                enabled=True,
                account_identity=identity if has_identity else None,
            ),
        )
    )
    service = ProjectedRuntimeConfigService(
        payload=config.model_dump(mode="json"),
        secret_value_reader=plaintext_reader,
        value_sources=(
            PluginConfigValueSource(
                field_name="profiles",
                entry_key="selected",
                owner_kind=OwnerScopeKind.CONTEXT,
                context_origin=ContextRevision(
                    context_id=ContextId("declaring-parent"), revision=7
                ),
            ),
        ),
    )
    ctx = MagicMock(spec=StepKernelCtx)
    ctx.instance_id = InstanceId("isolated-instance")
    ctx.resolve_runtime_config = AsyncMock(return_value=service)
    if not has_identity:
        with pytest.raises(PermissionError):
            await resolve_im_account(ctx, platform="telegram", name="selected")
        return
    account = await resolve_im_account(ctx, platform="telegram", name="selected")
    assert account.owner == IMProfileOwner.context(ContextId("declaring-parent"))
    assert account.account_identity == identity.principal
    assert account.service_identity == identity.service
