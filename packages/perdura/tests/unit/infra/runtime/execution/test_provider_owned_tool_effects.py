"""Actual registered providers prove their held configuration and connections."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.email_delivery import email_delivery_account, email_delivery_credentials
from helpers.native_run_operation_boundary import (
    NativeProviderContext,
    NativeRunOperationBoundary,
)
from perdura.abi.context import ContextRevision
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.email import (
    EmailConnection,
    EmailExecutionOwner,
    email_connection_identity,
)
from perdura.abi.plugin.ownership import (
    IMProfileOwner,
    OwnerScopeKind,
    contribution_owner_chain,
)
from perdura.abi.plugin.permission import PermissionLevel, PermissionRequiredError
from perdura.abi.plugin.runtime_settings import ScopedToolRuntimeConfigServicePort
from perdura.infra.runtime.execution.provider_session_ownership import (
    RuntimeProviderSessionOwnership,
)
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.plugins.builtin.email.execution_provider import EmailExecutionProvider
from perdura.plugins.builtin.im.execution_provider import IMExecutionProvider
from perdura.primitive.identities import (
    ContextId,
    OperationId,
    RunId,
)

_EMAIL_EXECUTION_OWNER = EmailExecutionOwner(
    context_id=ContextId("context"), run_id=RunId("run")
)


def _held_context() -> MagicMock:
    ctx = MagicMock(spec=StepKernelCtx)
    ctx.context_id, ctx.run_id = ContextId("context"), RunId("run")
    config = MagicMock(spec=ScopedToolRuntimeConfigServicePort)
    config.read_plugin_config_payload.return_value = {"profiles": [{"name": "main"}]}
    config.read_plugin_config_value_sources.return_value = (
        PluginConfigValueSource(
            field_name="profiles",
            entry_key="main",
            owner_kind=OwnerScopeKind.CONTEXT,
            context_origin=ContextRevision(context_id=ctx.context_id, revision=0),
        ),
    )
    ctx.resolve_runtime_config = AsyncMock(return_value=config)
    owner = IMProfileOwner.context(ctx.context_id)
    connection = EmailConnection(
        execution=_EMAIL_EXECUTION_OWNER,
        connection_id=email_connection_identity(
            owner,
            "main",
            _EMAIL_EXECUTION_OWNER,
            acquisition_id=OperationId("email-acquire"),
        ),
        owner=owner,
        name="main",
        email_address="owner@example.com",
        credential_selection=email_delivery_credentials(
            email_delivery_account("owner@example.com", owner=owner)
        ),
        acquisition_id=OperationId("email-acquire"),
    )
    ctx.email_connections = MagicMock()
    ctx.email_connections.connections.side_effect = lambda *, name, owner: (
        (connection,) if (name, owner) == (connection.name, connection.owner) else ()
    )
    ctx.email_operations = MagicMock()
    ctx.email_operations.holds_connection.side_effect = lambda held, context: (
        held == connection and context.owner == connection.owner
    )
    return ctx


@pytest.mark.anyio
@pytest.mark.parametrize("available", [True, False])
@pytest.mark.parametrize(
    "identity,syscall_name",
    [
        ("comms.email.list", "email.list_messages"),
        ("comms.profile.sessions", "im.list_sessions"),
    ],
)
async def test_provider_effect_proof_uses_the_available_registered_provider(
    available: bool, identity: str, syscall_name: str
) -> None:
    ctx = _held_context()
    registry = RuntimeDriverRegistry(None, browser_driver=None)
    if available:
        provider = (
            EmailExecutionProvider()
            if identity == "comms.email.list"
            else IMExecutionProvider(MagicMock())
        )
        registry.install_execution_registrar(
            provider, owner="provider", scope=(OwnerScopeKind.CONTEXT, "context")
        )
    ctx.provider_session_ownership = RuntimeProviderSessionOwnership(
        index=registry,
        chain=contribution_owner_chain(context_lineage=(ctx.context_id,)),
    )
    decision = await ctx.provider_session_ownership.provider_effect_is_owned(
        identity,
        {
            "platform": "email",
            "name": "main",
            "connection_id": ctx.email_connections.connections(
                name="main", owner=IMProfileOwner.context(ctx.context_id)
            )[0].connection_id,
        },
        syscall_name=syscall_name,
        ctx=ctx,
    )
    # Legacy ownership callbacks are retired even for an installed provider.
    # The registered typed preparation below supplies canonical requirements.
    assert decision is False
    assert not await ctx.provider_session_ownership.provider_effect_is_owned(
        identity, {}, syscall_name="mcp.call", ctx=ctx
    )


@pytest.mark.anyio
async def test_registered_email_provider_refuses_an_unheld_connection() -> None:
    ctx = _held_context()
    ctx.email_connections.connections.return_value = ()
    ctx.email_connections.connections.side_effect = None
    ctx.request = MagicMock(name="request")
    ctx.request.name = "email.list_messages"
    provider = EmailExecutionProvider()
    registration = next(
        item for item in provider.ops() if item.name == "email.list_messages"
    )
    assert registration.prepare is not None
    with pytest.raises(ValueError, match="exactly one canonical connection"):
        await registration.prepare({"name": "main", "connection_id": "absent"}, ctx)
    ctx.email_operations.invoke.assert_not_called()


@pytest.mark.anyio
async def test_registered_email_preparation_requires_its_exact_account(tmp_path):
    boundary = NativeRunOperationBoundary(tmp_path)
    owner = IMProfileOwner.context(boundary.state.record.context_id)
    account = email_delivery_account("owner@example.com", owner=owner)
    execution = EmailExecutionOwner(
        context_id=boundary.template.context_id, run_id=boundary.template.run_id
    )
    connection_id = email_connection_identity(
        owner, "main", execution, acquisition_id=OperationId("email-acquire")
    )
    arguments = {"name": "main", "connection_id": str(connection_id)}
    context = NativeProviderContext(
        boundary.executor(
            "email.list_messages",
            arguments,
            operation_id=OperationId("inspect-account"),
        )
    )
    service = account.service_identity
    profile = {
        "email_address": account.account_identity,
        **{name: str(value) for name, value in json.loads(service).items()},
    }
    config = MagicMock(spec=ScopedToolRuntimeConfigServicePort)
    config.read_plugin_config_payload.return_value = {
        "profiles": [{"name": "main", "fields": profile}]
    }
    config.read_plugin_config_value_sources.return_value = (
        PluginConfigValueSource(
            field_name="profiles",
            entry_key="main",
            owner_kind=OwnerScopeKind.CONTEXT,
            context_origin=ContextRevision(context_id=context.context_id, revision=0),
        ),
    )
    context.resolve_runtime_config = AsyncMock(return_value=config)
    execution = EmailExecutionOwner(
        context_id=context.context_id, run_id=context.run_id
    )
    connection = EmailConnection(
        execution=execution,
        connection_id=connection_id,
        owner=owner,
        name="main",
        email_address=account.account_identity,
        credential_selection=email_delivery_credentials(account),
        acquisition_id=OperationId("email-acquire"),
    )
    context.email_connections = MagicMock()
    context.email_connections.connections.return_value = (connection,)
    context.email_operations = MagicMock()
    provider = EmailExecutionProvider()
    registration = next(
        item for item in provider.ops() if item.name == "email.list_messages"
    )
    assert registration.prepare is not None
    prepared = await registration.prepare(arguments, context)
    try:
        assert len(prepared.requirements) == 1
        assert prepared.requirements[0].object == account
        assert prepared.requirements[0].level is PermissionLevel.READ
        assert prepared.ownership == ()
        with pytest.raises(PermissionRequiredError) as refused:
            async with boundary.coordinator.hold():
                await context.require_permissions(
                    prepared.requirements, ownership=prepared.ownership
                )
        assert refused.value.requirements == prepared.requirements
        assert len(refused.value.request_message_ids) == 1
        context.email_operations.invoke.assert_not_called()
    finally:
        prepared.close()
