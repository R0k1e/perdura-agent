"""One unavailable owner cannot prevent another canonical Email transport restoring."""

from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.email_delivery import email_delivery_account, email_delivery_credentials
from helpers.instance_rows import instance_rows
from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.email import (
    EmailConnection,
    EmailDeliveryRoute,
    EmailExecutionOwner,
    EmailOperationContext,
    MaterializedEmailTransport,
    PreparedEmailTransport,
    email_connection_identity,
)
from perdura.abi.plugin.email_credentials import (
    prepare_email_credentials,
    resolve_email_credentials,
)
from perdura.abi.plugin.messaging_identity import (
    EmailServiceIdentity,
    email_account_from_profile,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.email_connection_restore import restore_email_connections
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.infra.runtime.gateway.email_operation_port import (
    CreatedEmailAdapter,
    EmailAdapterPort,
    StandardEmailOperationPort,
)
from perdura.kernel.instance.gateways import InstanceGatewayState
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings_models import InstanceSettingsState
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import ContextId, OccurredAt, OperationId, RunId

_EMAIL_EXECUTION_OWNER = EmailExecutionOwner(
    context_id=ContextId("context"), run_id=RunId("run")
)


class _Adapter(EmailAdapterPort):
    def __init__(self) -> None:
        self.connected = False
        self.disconnected = False

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnected = True

    async def list_folders(self) -> list[str]:
        assert self.connected and not self.disconnected
        return ["INBOX"]


class _Factory:
    def __init__(self) -> None:
        self.adapters: list[_Adapter] = []

    def create(self, *, transport: MaterializedEmailTransport) -> CreatedEmailAdapter:
        credentials = resolve_email_credentials(
            transport.selection.credentials, transport.resolver
        )
        assert transport.selection.account.profile_name == "mail"
        adapter = _Adapter()
        self.adapters.append(adapter)
        return CreatedEmailAdapter(adapter, credentials.mask)


@dataclass(frozen=True)
class _Runtime:
    state: object


def _source_facts() -> SimpleNamespace:
    """A Context writer that records the source facts it is asked to commit."""

    return SimpleNamespace(
        submit=AsyncMock(),
        command_time=lambda: OccurredAt(1.0),
        new_deadline=lambda: create_local_deadline(5.0),
    )


def _connection(owner: IMProfileOwner, address: str) -> EmailConnection:
    return EmailConnection(
        execution=_EMAIL_EXECUTION_OWNER,
        connection_id=email_connection_identity(
            owner,
            "mail",
            _EMAIL_EXECUTION_OWNER,
            acquisition_id=OperationId("email-acquire"),
        ),
        owner=owner,
        name="mail",
        email_address=address,
        credential_selection=email_delivery_credentials(
            email_delivery_account(address, owner=owner).model_copy(
                update={"profile_name": "mail"}
            )
        ),
        acquisition_id=OperationId("email-acquire"),
    )


def _profile(address):
    return {
        "email_address": address,
        "smtp_host": "smtp.example.test",
        "smtp_port": "587",
        "smtp_security": "starttls",
        "imap_host": "imap.example.test",
        "imap_port": "993",
        "imap_security": "tls",
        "username": "email-user",
        "password": "email-password",
    }


def _materializer(config):
    async def retained(connection):
        profile = config.read_plugin_config_payload("email")["profiles"][0]["fields"]
        account = email_account_from_profile(
            instance_id=LOCAL_INSTANCE_ID,
            owner=connection.owner,
            name="mail",
            profile=profile,
        )
        if account != connection.credential_selection.account:
            raise PermissionError(
                "Current configuration differs from the acquired account"
            )
        bindings = {
            str(item.name): item for item in connection.credential_selection.bindings
        }
        values = {"email-user": "test-user", "email-password": "test-passphrase"}
        return MaterializedEmailTransport(
            PreparedEmailTransport(
                account=account,
                email_address=account.account_identity,
                service=EmailServiceIdentity.model_validate_json(
                    account.service_identity
                ),
                credentials=prepare_email_credentials(profile, bindings),
            ),
            SecretResolver(values.get, binding_metadata=bindings.get),
        )

    return retained


def _config(address: str) -> ProjectedRuntimeConfigService:
    return ProjectedRuntimeConfigService(
        payload={
            "profiles": [{"name": "mail", "enabled": True, "fields": _profile(address)}]
        },
        secret_value_reader=lambda: {},
    )


@pytest.mark.asyncio
async def test_owner_configuration_failure_retains_rows_and_restores_another_connection():
    closed = IMProfileOwner.context(ContextId("closed"))
    healthy = IMProfileOwner.context(ContextId("healthy"))
    connections = (
        _connection(closed, "closed@example.test"),
        _connection(healthy, "healthy@example.test"),
    )
    runtime = _Runtime(
        instance_rows(
            settings=InstanceSettingsState(),
            gateways=InstanceGatewayState(email_connections=connections),
        )
    )
    factory = _Factory()
    config = _config("healthy@example.test")
    port = StandardEmailOperationPort(factory, retained_transport=_materializer(config))

    async def configuration(route: EmailDeliveryRoute) -> EmailOperationContext:
        owner = route.owner
        if owner == closed:
            raise ValueError("Owning Context is closed")
        assert owner == healthy
        return EmailOperationContext(
            config=config, owner=route.owner, execution=route.execution
        )

    restoring = SimpleNamespace(
        state=SimpleNamespace(
            gateways=runtime.state.gateways,
            contexts=SimpleNamespace(entry=lambda context_id: object()),
        )
    )
    await restore_email_connections(
        runtime=restoring,
        email=port,
        configuration=configuration,
        contexts=SimpleNamespace(
            snapshot=AsyncMock(
                return_value=SimpleNamespace(
                    record=SimpleNamespace(lifecycle=ContextLifecycle.OPEN)
                )
            )
        ),
        connections=SimpleNamespace(remove=AsyncMock()),
        prepare_lease=AsyncMock(return_value=MagicMock()),
        source_failures=_source_facts(),
    )
    assert runtime.state.gateways.email_connections == connections
    assert len(factory.adapters) == 1
    assert factory.adapters[0].connected
    assert await port.invoke(
        "email.list_folders",
        {"name": "mail"},
        EmailOperationContext(
            execution=_EMAIL_EXECUTION_OWNER, config=config, owner=healthy
        ),
        connection=connections[1],
    ) == ["INBOX"]
    await port.aclose()


@pytest.mark.asyncio
async def test_mismatched_restore_revokes_adapter_and_remains_unavailable():
    owner = IMProfileOwner.context(ContextId("owner"))
    connection = _connection(owner, "retained@example.test")
    runtime = _Runtime(
        instance_rows(
            settings=InstanceSettingsState(),
            gateways=InstanceGatewayState(email_connections=(connection,)),
        )
    )
    factory = _Factory()
    config = _config("changed@example.test")
    port = StandardEmailOperationPort(factory, retained_transport=_materializer(config))

    async def configuration(route: EmailDeliveryRoute) -> EmailOperationContext:
        actual = route.owner
        assert actual == owner
        return EmailOperationContext(
            config=config, owner=route.owner, execution=route.execution
        )

    restoring = SimpleNamespace(
        state=SimpleNamespace(
            gateways=runtime.state.gateways,
            contexts=SimpleNamespace(entry=lambda context_id: object()),
        )
    )
    await restore_email_connections(
        runtime=restoring,
        email=port,
        configuration=configuration,
        contexts=SimpleNamespace(
            snapshot=AsyncMock(
                return_value=SimpleNamespace(
                    record=SimpleNamespace(lifecycle=ContextLifecycle.OPEN)
                )
            )
        ),
        connections=SimpleNamespace(remove=AsyncMock()),
        prepare_lease=AsyncMock(return_value=MagicMock()),
        source_failures=_source_facts(),
    )
    assert factory.adapters == []
    assert runtime.state.gateways.email_connections == (connection,)
    with pytest.raises(PermissionError, match="differs from the acquired account"):
        await port.invoke(
            "email.list_folders",
            {"name": "mail"},
            EmailOperationContext(
                execution=_EMAIL_EXECUTION_OWNER, config=config, owner=owner
            ),
            connection=connection,
        )
    assert factory.adapters == []
    await port.aclose()
