"""Context lifecycle is checked before restored Email network acquisition."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.email_delivery import email_delivery_account, email_delivery_credentials
from helpers.source_notices import NotedContexts
from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.email import (
    EmailConnection,
    EmailConnectResult,
    EmailExecutionOwner,
    EmailOperationContext,
    EmailOperationPort,
    email_connection_identity,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.email_connection_restore import (
    restore_email_connections,
    retry_email_restores,
)
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.kernel.context.events.source_failure import SourceHandling
from perdura.primitive.identities import ContextId, OperationId, RunId

_EXECUTION = EmailExecutionOwner(context_id=ContextId("context"), run_id=RunId("run"))


def _connection(address: str = "agent@example.test") -> EmailConnection:
    owner = IMProfileOwner.instance()
    return EmailConnection(
        connection_id=email_connection_identity(
            owner, "main", _EXECUTION, acquisition_id=OperationId("email-acquire")
        ),
        execution=_EXECUTION,
        owner=owner,
        name="main",
        email_address=address,
        credential_selection=email_delivery_credentials(
            email_delivery_account(address, owner=owner)
        ),
        acquisition_id=OperationId("email-acquire"),
    )


@pytest.mark.anyio
@pytest.mark.parametrize("lifecycle", tuple(ContextLifecycle))
async def test_restart_reconciles_context_lifecycle_before_network(
    lifecycle: ContextLifecycle,
) -> None:
    connection = _connection()
    runtime = SimpleNamespace(
        state=SimpleNamespace(
            contexts=SimpleNamespace(entry=lambda context_id: object()),
            gateways=SimpleNamespace(email_connections=(connection,)),
        )
    )
    contexts = SimpleNamespace(
        now=AsyncMock(
            return_value=SimpleNamespace(record=SimpleNamespace(lifecycle=lifecycle))
        )
    )
    email = MagicMock(spec=EmailOperationPort)
    email.connect = AsyncMock(
        return_value=EmailConnectResult(connection=connection, acquired=True, output={})
    )
    config = ProjectedRuntimeConfigService(payload={}, secret_value_reader=lambda: {})
    context = EmailOperationContext(
        config=config, owner=connection.owner, execution=_EXECUTION
    )
    configuration = AsyncMock(return_value=context)
    connections = SimpleNamespace(
        connections=lambda: (connection,),
        remove=AsyncMock(),
    )
    adopted = MagicMock()
    prepare_lease = AsyncMock(return_value=adopted)
    await restore_email_connections(
        runtime=runtime,
        email=email,
        configuration=configuration,
        contexts=contexts,
        connections=connections,
        prepare_lease=prepare_lease,
        source_failures=NotedContexts(),
    )
    eligible = lifecycle is ContextLifecycle.OPEN
    assert email.connect.await_count == int(eligible)
    assert prepare_lease.await_count == int(eligible)
    assert adopted.call_count == int(eligible)
    assert connections.remove.await_count == int(not eligible)
    assert email.release.await_count == int(not eligible)


@pytest.mark.anyio
async def test_unavailable_owner_retains_lease_without_reconnecting() -> None:
    connection = _connection()
    runtime = SimpleNamespace(
        state=SimpleNamespace(
            contexts=SimpleNamespace(entry=lambda context_id: object()),
            gateways=SimpleNamespace(email_connections=(connection,)),
        )
    )
    email = MagicMock(spec=EmailOperationPort)
    connections = SimpleNamespace(remove=AsyncMock())
    facts = NotedContexts()
    unrestored = await restore_email_connections(
        runtime=runtime,
        email=email,
        configuration=AsyncMock(),
        contexts=SimpleNamespace(
            now=AsyncMock(side_effect=RuntimeError("owner unavailable"))
        ),
        connections=connections,
        prepare_lease=AsyncMock(return_value=MagicMock()),
        source_failures=facts,
    )
    assert email.connect.await_count == 0
    assert connections.remove.await_count == 0
    assert [failed.connection for failed in unrestored] == [connection]
    assert facts.heard(connection.execution.context_id) == [SourceHandling.UNAVAILABLE]


@pytest.mark.anyio
@pytest.mark.parametrize("failure_stage", ["scope", "adoption"])
async def test_failed_scope_never_connects_and_failed_adoption_releases_connection(
    failure_stage: str,
) -> None:
    connection = _connection()
    runtime = SimpleNamespace(
        state=SimpleNamespace(
            contexts=SimpleNamespace(entry=lambda context_id: object()),
            gateways=SimpleNamespace(email_connections=(connection,)),
        )
    )
    contexts = SimpleNamespace(
        now=AsyncMock(
            return_value=SimpleNamespace(
                record=SimpleNamespace(lifecycle=ContextLifecycle.OPEN)
            )
        )
    )
    email = MagicMock(spec=EmailOperationPort)
    email.connect = AsyncMock(
        return_value=EmailConnectResult(connection=connection, acquired=True, output={})
    )
    context = EmailOperationContext(
        config=ProjectedRuntimeConfigService(
            payload={}, secret_value_reader=lambda: {}
        ),
        owner=connection.owner,
        execution=connection.execution,
    )
    adopted = MagicMock(side_effect=RuntimeError("driver unavailable"))
    prepare_lease = AsyncMock(
        side_effect=RuntimeError("scope unavailable")
        if failure_stage == "scope"
        else None,
        return_value=adopted,
    )
    await restore_email_connections(
        runtime=runtime,
        email=email,
        configuration=AsyncMock(return_value=context),
        contexts=contexts,
        connections=SimpleNamespace(remove=AsyncMock()),
        prepare_lease=prepare_lease,
        source_failures=NotedContexts(),
    )
    acquired = failure_stage == "adoption"
    assert email.connect.await_count == int(acquired)
    assert adopted.call_count == int(acquired)
    assert email.release.await_count == int(acquired)
    if acquired:
        assert email.release.await_args.args == (connection,)


@pytest.mark.anyio
@pytest.mark.parametrize("deaf_attempts", [0, 1])
async def test_unrestored_connection_is_retried_until_restored(
    monkeypatch: pytest.MonkeyPatch, deaf_attempts: int
) -> None:
    """A restore that failed at start is retried in the background and told once."""

    monkeypatch.setattr(
        "perdura.app.email_connection_restore.SOURCE_RETRY_BACKOFF",
        SimpleNamespace(delay=lambda _failures: 0.0),
    )
    connection = _connection()
    runtime = SimpleNamespace(
        state=SimpleNamespace(
            contexts=SimpleNamespace(entry=lambda context_id: object()),
            gateways=SimpleNamespace(email_connections=(connection,)),
        )
    )
    open_context = SimpleNamespace(
        record=SimpleNamespace(lifecycle=ContextLifecycle.OPEN)
    )
    contexts = SimpleNamespace(
        now=AsyncMock(
            side_effect=[
                *[RuntimeError("owner unavailable")] * 3,
                open_context,
            ]
        )
    )
    email = MagicMock(spec=EmailOperationPort)
    email.connect = AsyncMock(
        return_value=EmailConnectResult(connection=connection, acquired=True, output={})
    )
    config = ProjectedRuntimeConfigService(payload={}, secret_value_reader=lambda: {})
    configuration = AsyncMock(
        return_value=EmailOperationContext(
            config=config, owner=connection.owner, execution=_EXECUTION
        )
    )
    arguments = {
        "runtime": runtime,
        "email": email,
        "configuration": configuration,
        "contexts": contexts,
        "connections": SimpleNamespace(remove=AsyncMock()),
        "prepare_lease": AsyncMock(return_value=MagicMock()),
    }
    facts = NotedContexts()
    facts.unreadable = {_EXECUTION.context_id} if deaf_attempts else set()

    unrestored = await restore_email_connections(**arguments, source_failures=facts)
    assert len(facts.commands) == 1 - deaf_attempts
    facts.unreadable.clear()
    await retry_email_restores(unrestored, **arguments, source_failures=facts)

    assert email.connect.await_count == 1
    # The connection that works again tells the end itself.
    assert facts.handlings() == [SourceHandling.UNAVAILABLE]
