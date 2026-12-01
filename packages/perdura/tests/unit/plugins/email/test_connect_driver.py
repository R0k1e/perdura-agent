"""The email connect driver, through its public kernel-op and job-scope protocols.

Scenarios: a-refused-profile-fails-in-the-submitting-step,
two-connects-of-one-name-make-one-attempt,
a-released-job-stops-its-connect-and-commits-nothing,
a-failed-registration-rolls-the-acquisition-back and
a-failed-attempt-never-closes-a-connection-that-already-existed. The real Task boundary
and the real mail servers are exercised elsewhere; what this file adds is the driver's
own contract with a recording Task-owned operation port, so every outcome is
observed as the completion it commits.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace

import anyio
import pytest
from helpers.run_owned_operations import UnexpectedRunOwnedOperations
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextRevision
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    StepOperationOrigin,
    SyscallErrorCategory,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.email import (
    EmailConnection,
    EmailConnectResult,
    EmailExecutionOwner,
    EmailOperationContext,
    MaterializedEmailTransport,
    email_connection_identity,
)
from perdura.abi.plugin.email_credentials import (
    EmailReferencedCredential,
    resolve_email_credentials,
)
from perdura.abi.plugin.host_ports import (
    ContextReleaseIntent,
    PluginKernelOpContextScope,
    bind_context_release_intent,
)
from perdura.abi.plugin.messaging_identity import EmailServiceIdentity
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    PermissionLevel,
)
from perdura.abi.plugin.secret_materialization import (
    MaterializedSecretBinding,
    MaterializedSecretBindings,
    SecretMaterializationRequest,
)
from perdura.abi.plugin.security import SecretBindingMetadata, SecretResolverPort
from perdura.abi.tool.handle_ready import (
    EmailConnectIdentity,
    HandleCompletion,
    HandleCompletionWithError,
    HandleCompletionWithResult,
    HandleOperationSubmission,
)
from perdura.app.secret_materialization import materialized_secret_resolver
from perdura.plugins.builtin.email.connect_driver import EmailConnectDriver
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SecretBindingId,
    SecretName,
    StepId,
)

_EMAIL_EXECUTION_OWNER = EmailExecutionOwner(
    context_id=ContextId("job-email-connect-1"), run_id=RunId("task-email-connect-1")
)

_CONTEXT_ID = ContextId("job-email-connect-1")
_RUN_ID = RunId("task-email-connect-1")
_PASSWORD = "scripted-server-accepts-anything"  # pragma: allowlist secret


class _Config:
    def __init__(self, profile: dict[str, object] | None = None) -> None:
        fields = {
            "username": "agent",
            "password": _PASSWORD,
            "email_address": "ops@example.com",
            "smtp_host": "smtp.example.test",
            "smtp_port": "587",
            "smtp_security": "starttls",
            "imap_host": "imap.example.test",
            "imap_port": "993",
            "imap_security": "tls",
        }
        self._profile = {"name": "main", **(profile or {})}
        supplied = self._profile.get("fields", {})
        if not isinstance(supplied, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in supplied.items()
        ):
            raise TypeError("The isolated Email profile requires string fields")
        fields.update(
            {
                key: value
                for key, value in supplied.items()
                if isinstance(key, str) and isinstance(value, str)
            }
        )
        self._profile["fields"] = fields

    def read_plugin_config_payload(self, name: str) -> dict[str, object]:
        assert name == "email"
        return {"profiles": [self._profile]}

    def read_secret_values(self) -> dict[str, str]:
        raise AssertionError("Email preparation read plaintext configuration")

    def read_plugin_config_value_sources(self) -> tuple[PluginConfigValueSource, ...]:
        return (
            PluginConfigValueSource(
                field_name="profiles",
                entry_key=str(self._profile["name"]),
                owner_kind=OwnerScopeKind.CONTEXT,
                context_origin=ContextRevision(context_id=_CONTEXT_ID, revision=0),
            ),
        )


class _RecordingHandleOperations(UnexpectedRunOwnedOperations):
    """A Task-owned operation port that records every handle operation."""

    def __init__(self, *, run_id: RunId = _RUN_ID) -> None:
        self._run_id = run_id
        self.submissions: dict[OperationId, HandleOperationSubmission] = {}
        self.completions: list[HandleCompletion] = []
        self.completed = asyncio.Event()
        self.bindings: dict[str, SecretBindingMetadata] = {}
        self.values: dict[str, str] = {}
        self.metadata_accounts: list[MessagingAccountPermissionObject] = []
        self.materializations: list[SecretMaterializationRequest] = []
        self.materialization_failure: Exception | None = None

    async def read_messaging_secret_bindings(
        self, account: MessagingAccountPermissionObject
    ) -> dict[str, SecretBindingMetadata]:
        self.metadata_accounts.append(account)
        return dict(self.bindings)

    async def materialize_secrets(
        self, request: SecretMaterializationRequest
    ) -> SecretResolverPort:
        self.materializations.append(request)
        if self.materialization_failure is not None:
            raise self.materialization_failure
        return materialized_secret_resolver(
            MaterializedSecretBindings(
                tuple(
                    MaterializedSecretBinding(
                        binding=binding, value=self.values[str(binding.name)]
                    )
                    for binding in request.bindings
                )
            )
        )

    async def submit_handle_operation(
        self, submission: HandleOperationSubmission
    ) -> None:
        self.submissions[submission.operation_id] = submission

    async def complete_handle_operation(self, completion: HandleCompletion) -> None:
        self.completions.append(completion)
        self.completed.set()

    def handle_operation_record(
        self, operation_id: OperationId
    ) -> OperationRecord | None:
        submission = self.submissions.get(operation_id)
        if submission is None:
            return None
        terminal = next(
            (
                completion
                for completion in self.completions
                if completion.operation_id == operation_id
            ),
            None,
        )
        return OperationRecord(
            operation_id=operation_id,
            context_id=_CONTEXT_ID,
            run_id=self._run_id,
            origin=StepOperationOrigin(step_id=StepId("step-email-connect-1")),
            request=SyscallRequest(
                name=SyscallName(submission.operation),
                result_authority=MessageAuthority.RUNTIME,
                arguments={"identity": submission.identity.model_dump(mode="json")},
            ),
            request_message_id=MessageId("request-email-connect-1"),
            deadline_at=OccurredAt(600.0),
            requested_at=OccurredAt(1.0),
            phase=OperationPhase.EXECUTING,
        ).model_copy(
            update=(
                {}
                if terminal is None
                else _settled_fields(terminal) | {"phase": OperationPhase.SETTLED}
            )
        )


def _settled_fields(completion: HandleCompletion) -> dict[str, object]:
    fields: dict[str, object] = {
        "outcome": completion.status,
        "terminal_message_id": MessageId("terminal-email-connect-1"),
        "terminal_at": OccurredAt(2.0),
    }
    if isinstance(completion, HandleCompletionWithResult):
        fields["result"] = completion.result
    else:
        fields["error"] = completion.error
    return fields


class _Port:
    """The scripted mail transport one connect attempt runs against."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.allow_connection = asyncio.Event()
        self.connects: list[str] = []
        self.transports: list[MaterializedEmailTransport] = []
        self.disconnects: list[str] = []
        self.failure: BaseException | None = None
        self.cancelled = False
        self.acquired = True
        self.release_failure: BaseException | None = None
        self.release_calls = 0
        self.release_started = asyncio.Event()
        self.release_block: asyncio.Event | None = None
        self.hold_through_one_cancel = False

    async def connect(
        self,
        name: str,
        context: EmailOperationContext,
        *,
        acquisition_id,
        retained=None,
        transport: MaterializedEmailTransport | None = None,
    ) -> EmailConnectResult:
        if transport is None:
            raise AssertionError("The active driver must supply materialized transport")
        self.transports.append(transport)
        self.connects.append(name)
        self.started.set()
        try:
            await self.allow_connection.wait()
        except asyncio.CancelledError:
            if not self.hold_through_one_cancel:
                self.cancelled = True
                raise
            self.hold_through_one_cancel = False
            await self.allow_connection.wait()
        if self.failure is not None:
            raise self.failure
        return EmailConnectResult(
            connection=_connection(
                name,
                selection=None
                if transport is None
                else transport.selection.secret_selection,
            ),
            acquired=self.acquired,
            output={
                "name": name,
                "email_address": "ops@example.com",
                "status": "connected",
            },
        )

    async def release(self, connection: EmailConnection) -> None:
        self.release_calls += 1
        block = self.release_block
        self.release_block = None
        self.release_started.set()
        if block is not None:
            await block.wait()
        if self.release_failure is not None:
            raise self.release_failure
        self.disconnects.append(connection.name)

    async def disconnect(
        self, connection: EmailConnection, context: EmailOperationContext
    ) -> JsonObject:
        del context
        self.disconnects.append(connection.name)
        return {"name": connection.name, "status": "disconnected"}


class _Connections:
    """The canonical-connection registry, with a registration a test can break."""

    def __init__(self, *, registered: tuple[str, ...] = ()) -> None:
        self.registered: list[str] = list(registered)
        self.register_failure: BaseException | None = None
        self.register_never_returns = False
        self.register_started = asyncio.Event()
        self.remove_failure: BaseException | None = None
        self.remove_calls = 0
        self.remove_started = asyncio.Event()
        self.remove_block: asyncio.Event | None = None

    def connections(
        self, *, name: str | None = None, owner: IMProfileOwner | None = None
    ) -> tuple[EmailConnection, ...]:
        return tuple(
            _connection(item)
            for item in self.registered
            if (name is None or item == name)
            and (owner is None or owner == IMProfileOwner.context(_CONTEXT_ID))
        )

    async def remove(self, connection_id, *, operation_id: OperationId) -> None:
        del operation_id
        self.remove_calls += 1
        block = self.remove_block
        self.remove_block = None
        self.remove_started.set()
        if block is not None:
            await block.wait()
        if self.remove_failure is not None:
            raise self.remove_failure
        self.registered = [
            name
            for name in self.registered
            if _connection(name).connection_id != connection_id
        ]

    async def register(
        self, connection: EmailConnection, *, operation_id: OperationId
    ) -> None:
        del operation_id
        self.register_started.set()
        if self.register_never_returns:
            await asyncio.Event().wait()
        if self.register_failure is not None:
            raise self.register_failure
        self.registered.append(connection.name)


def _connection(
    name: str, selection: SecretMaterializationRequest | None = None
) -> EmailConnection:
    if selection is None:
        selection = SecretMaterializationRequest(
            bindings=(),
            account=MessagingAccountPermissionObject(
                instance_id=InstanceId("local"),
                owner=IMProfileOwner.context(_CONTEXT_ID),
                platform="email",
                profile_name=name,
                account_identity="ops@example.com",
                service_identity=EmailServiceIdentity(
                    smtp_host="smtp.example.test",
                    smtp_port=587,
                    smtp_security="starttls",
                    imap_host="imap.example.test",
                    imap_port=993,
                    imap_security="tls",
                ).model_dump_json(),
            ),
        )
    return EmailConnection(
        execution=_EMAIL_EXECUTION_OWNER,
        credential_selection=selection,
        connection_id=email_connection_identity(
            IMProfileOwner.context(_CONTEXT_ID),
            name,
            _EMAIL_EXECUTION_OWNER,
            acquisition_id=OperationId("email-acquire"),
        ),
        owner=IMProfileOwner.context(_CONTEXT_ID),
        name=name,
        email_address="ops@example.com",
        acquisition_id=OperationId("email-acquire"),
    )


def _ctx(
    port: _Port,
    connections: _Connections,
    operations: _RecordingHandleOperations,
    *,
    config: _Config | None = None,
    run_id: RunId = _RUN_ID,
) -> SimpleNamespace:
    resolved = config or _Config()

    async def resolve_runtime_config(plugin_name: str) -> _Config:
        assert plugin_name == "email"
        return resolved

    async def require_permissions(requirements, **kwargs):
        return None

    return SimpleNamespace(
        instance_id=InstanceId("local"),
        require_permissions=require_permissions,
        run_id=str(run_id),
        context_id=str(_CONTEXT_ID),
        step_id="step-email-connect-1",
        email_operations=port,
        email_connections=connections,
        resolve_runtime_config=resolve_runtime_config,
        run_owned_operations=operations,
    )


async def _until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not predicate():
            await asyncio.sleep(0)


def test_the_driver_owns_the_connect_and_cancel_ops_and_a_context_scope() -> None:
    driver = EmailConnectDriver()

    registrations = {registration.name: registration for registration in driver.ops()}
    assert set(registrations) == {
        "email.connect",
        "email.connect_cancel",
    }
    assert registrations["email.connect"].prepare is not None
    assert registrations["email.connect_cancel"].prepare is not None
    assert isinstance(driver, PluginKernelOpContextScope)


async def _connect(driver, arguments, context):
    prepared = await driver.prepare_connect(arguments, context)
    await context.require_permissions(prepared.requirements)
    return await prepared.invoke(context)


async def _cancel(driver, arguments, context):
    prepared = await driver.prepare_cancel(arguments, context)
    await context.require_permissions(
        prepared.requirements, ownership=prepared.ownership
    )
    return await prepared.invoke(context)


@pytest.mark.asyncio
async def test_a_submission_returns_its_handle_before_the_server_answers() -> None:
    driver = EmailConnectDriver()
    port = _Port()
    connections = _Connections()
    operations = _RecordingHandleOperations()

    metadata = await _connect(
        driver, {"name": "main"}, _ctx(port, connections, operations)
    )

    assert not port.allow_connection.is_set()
    assert operations.completions == []
    (submission,) = operations.submissions.values()
    identity = EmailConnectIdentity(connect_id=str(metadata["connect_id"]), name="main")
    # The record holds the identity and the one deadline a connect owns, and
    # carries no credential to be read back out of the ledger.
    assert submission == HandleOperationSubmission(
        operation_id=OperationId(str(metadata["operation_id"])),
        identity=identity,
        operation="email.connect",
        timeout_seconds=30.0,
    )
    assert metadata == {
        "operation_id": str(submission.operation_id),
        "connect_id": identity.connect_id,
        "name": "main",
    }

    port.allow_connection.set()
    await operations.completed.wait()
    (completion,) = operations.completions
    assert isinstance(completion, HandleCompletionWithResult)
    assert completion.status is OperationOutcome.SUCCEEDED
    assert completion.result.value == {
        "connection_id": str(_connection("main").connection_id),
        "name": "main",
        "email_address": "ops@example.com",
        "status": "connected",
    }
    assert connections.registered == ["main"]
    await driver.release_context(_CONTEXT_ID)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("profile", "message"),
    [
        (
            {"name": "other", "fields": {"username": "agent", "password": _PASSWORD}},
            "main",
        ),
        (
            {
                "name": "main",
                "fields": {"password": _PASSWORD},
                "secret_refs": {"username": {"name": "missing-ref"}},
            },
            "missing-ref",
        ),
    ],
    ids=("unknown-profile", "unresolvable-secret"),
)
async def test_a_refused_profile_fails_in_the_submitting_step(
    profile: dict[str, object], message: str
) -> None:
    driver = EmailConnectDriver()
    port = _Port()
    connections = _Connections()
    operations = _RecordingHandleOperations()

    with pytest.raises(ValueError):
        await _connect(
            driver,
            {"name": "main"},
            _ctx(port, connections, operations, config=_Config(profile)),
        )

    assert operations.submissions == {}
    assert port.connects == []


@pytest.mark.asyncio
async def test_an_inline_configuration_field_is_refused_in_the_submitting_step() -> (
    None
):
    driver = EmailConnectDriver()
    operations = _RecordingHandleOperations()

    with pytest.raises(ValueError):
        await _connect(
            driver,
            {"name": "main", "smtp_host": "smtp.example.com"},
            _ctx(_Port(), _Connections(), operations),
        )

    assert operations.submissions == {}


@pytest.mark.asyncio
async def test_two_connects_of_one_name_make_one_attempt() -> None:
    driver = EmailConnectDriver()
    port = _Port()
    connections = _Connections()
    operations = _RecordingHandleOperations()
    context = _ctx(port, connections, operations)

    first = await _connect(driver, {"name": "main"}, context)
    second = await _connect(driver, {"name": "main"}, context)
    await port.started.wait()

    assert port.connects == ["main"]
    port.allow_connection.set()
    await _until(lambda: len(operations.completions) == 2)
    assert {str(completion.operation_id) for completion in operations.completions} == {
        str(first["operation_id"]),
        str(second["operation_id"]),
    }
    assert all(
        completion.status is OperationOutcome.SUCCEEDED
        for completion in operations.completions
    )
    await driver.release_context(_CONTEXT_ID)


@pytest.mark.asyncio
async def test_one_caller_cancelling_leaves_the_attempt_for_the_others() -> None:
    driver = EmailConnectDriver()
    port = _Port()
    connections = _Connections()
    operations = _RecordingHandleOperations()
    context = _ctx(port, connections, operations)

    leaving = await _connect(driver, {"name": "main"}, context)
    staying = await _connect(driver, {"name": "main"}, context)
    await port.started.wait()

    status = await _cancel(
        driver,
        {
            "operation_id": leaving["operation_id"],
            "connect_id": leaving["connect_id"],
            "name": "main",
        },
        context,
    )

    assert status["cancelled"] is True
    assert not port.cancelled
    port.allow_connection.set()
    await _until(lambda: len(operations.completions) == 2)
    outcomes = {
        str(completion.operation_id): completion.status
        for completion in operations.completions
    }
    assert outcomes[str(leaving["operation_id"])] is OperationOutcome.CANCELLED
    assert outcomes[str(staying["operation_id"])] is OperationOutcome.SUCCEEDED
    # A second cancel changes nothing.
    again = await _cancel(
        driver,
        {
            "operation_id": leaving["operation_id"],
            "connect_id": leaving["connect_id"],
            "name": "main",
        },
        context,
    )
    assert again["cancelled"] is False
    await driver.release_context(_CONTEXT_ID)


@pytest.mark.asyncio
async def test_the_last_caller_leaving_stops_the_attempt() -> None:
    driver = EmailConnectDriver()
    port = _Port()
    connections = _Connections()
    operations = _RecordingHandleOperations()
    context = _ctx(port, connections, operations)

    started = await _connect(driver, {"name": "main"}, context)
    await port.started.wait()

    await _cancel(
        driver,
        {
            "operation_id": started["operation_id"],
            "connect_id": started["connect_id"],
            "name": "main",
        },
        context,
    )

    assert port.cancelled
    assert connections.registered == []
    await _until(lambda: len(operations.completions) == 1)
    (completion,) = operations.completions
    assert completion.status is OperationOutcome.CANCELLED


@pytest.mark.asyncio
async def test_a_released_context_stops_its_connect_and_commits_nothing() -> None:
    driver = EmailConnectDriver()
    port = _Port()
    connections = _Connections()
    operations = _RecordingHandleOperations()

    await driver.open_context(_CONTEXT_ID)
    await _connect(driver, {"name": "main"}, _ctx(port, connections, operations))
    await port.started.wait()

    await driver.release_context(_CONTEXT_ID)

    assert port.cancelled
    port.allow_connection.set()
    await asyncio.sleep(0)
    assert operations.completions == []
    assert connections.registered == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("break_registration", "expected"),
    [
        ("raises", OperationOutcome.FAILED),
        ("never_returns", OperationOutcome.CANCELLED),
    ],
)
async def test_a_failed_registration_rolls_the_acquisition_back(
    break_registration: str, expected: OperationOutcome
) -> None:
    driver = EmailConnectDriver()
    port = _Port()
    connections = _Connections()
    operations = _RecordingHandleOperations()
    context = _ctx(port, connections, operations)
    if break_registration == "raises":
        connections.register_failure = RuntimeError("the instance log refused")
    else:
        connections.register_never_returns = True

    started = await _connect(driver, {"name": "main"}, context)
    port.allow_connection.set()
    await connections.register_started.wait()
    if break_registration == "never_returns":
        await _cancel(
            driver,
            {
                "operation_id": started["operation_id"],
                "connect_id": started["connect_id"],
                "name": "main",
            },
            context,
        )

    await _until(lambda: len(operations.completions) == 1)
    (completion,) = operations.completions
    assert completion.status is expected
    # Whatever the attempt created is gone: the adapter it cached and the
    # consumer it started are released through the port's own disconnect.
    assert port.disconnects == ["main"]
    assert connections.registered == []


@pytest.mark.asyncio
async def test_a_failed_attempt_never_closes_a_connection_that_already_existed() -> (
    None
):
    driver = EmailConnectDriver()
    port = _Port()
    connections = _Connections(registered=("main",))
    port.acquired = False
    operations = _RecordingHandleOperations()
    connections.register_failure = RuntimeError("the instance log refused")

    await _connect(driver, {"name": "main"}, _ctx(port, connections, operations))
    port.allow_connection.set()

    await _until(lambda: len(operations.completions) == 1)
    (completion,) = operations.completions
    assert completion.status is OperationOutcome.FAILED
    assert port.disconnects == []
    assert connections.registered == ["main"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "outcome", "category"),
    [
        (TimeoutError(), OperationOutcome.TIMED_OUT, SyscallErrorCategory.TIMEOUT),
        (
            RuntimeError("[AUTHENTICATIONFAILED] refused"),
            OperationOutcome.FAILED,
            SyscallErrorCategory.EXTERNAL,
        ),
    ],
    ids=("timed-out", "refused-login"),
)
async def test_an_attempt_that_did_not_connect_is_a_settled_completion(
    failure: BaseException,
    outcome: OperationOutcome,
    category: SyscallErrorCategory,
) -> None:
    driver = EmailConnectDriver()
    port = _Port()
    port.failure = failure
    connections = _Connections()
    operations = _RecordingHandleOperations()

    await _connect(driver, {"name": "main"}, _ctx(port, connections, operations))
    port.allow_connection.set()

    await _until(lambda: len(operations.completions) == 1)
    (completion,) = operations.completions
    assert isinstance(completion, HandleCompletionWithError)
    assert completion.status is outcome
    assert completion.error.category is category
    assert _PASSWORD not in completion.error.developer.summary
    assert connections.registered == []


@pytest.mark.asyncio
async def test_host_exit_closes_the_socket_and_keeps_the_registered_connection() -> (
    None
):
    driver = EmailConnectDriver()
    port = _Port()
    connections = _Connections(registered=("main",))
    driver.adopt(_connection("main"), SimpleNamespace(), port, connections)

    with bind_context_release_intent(ContextReleaseIntent.HOST_EXIT):
        await driver.release_context(_CONTEXT_ID)

    assert connections.registered == ["main"]
    assert port.disconnects == []
    await driver.shutdown()
    assert connections.registered == ["main"]
    assert port.disconnects == ["main"]


@pytest.mark.asyncio
async def test_departure_removes_the_registered_connection_before_shutdown() -> None:
    driver = EmailConnectDriver()
    port = _Port()
    connections = _Connections(registered=("main",))
    driver.adopt(_connection("main"), SimpleNamespace(), port, connections)

    await driver.release_context(_CONTEXT_ID)
    await driver.shutdown()

    assert connections.registered == []
    assert port.disconnects == ["main"]


@pytest.mark.asyncio
async def test_a_failed_departure_keeps_the_lease_until_both_halves_settle() -> None:
    driver = EmailConnectDriver()
    port = _Port()
    connections = _Connections(registered=("main",))
    connections.remove_failure = RuntimeError("the instance log refused")
    port.release_failure = ConnectionError("socket reset")
    driver.adopt(_connection("main"), SimpleNamespace(), port, connections)

    with pytest.raises(RuntimeError, match="instance log refused"):
        await driver.release_context(_CONTEXT_ID)

    assert connections.remove_calls == 1
    assert port.release_calls == 1
    assert connections.registered == ["main"]
    assert port.disconnects == []
    connections.remove_failure = None
    port.release_failure = None
    await driver.release_context(_CONTEXT_ID)

    assert connections.remove_calls == 2
    assert connections.registered == []
    assert port.disconnects == ["main"]
    await driver.shutdown()
    assert port.disconnects == ["main"]
    assert connections.registered == []


@pytest.mark.asyncio
async def test_a_finished_removal_retries_only_the_socket() -> None:
    driver = EmailConnectDriver()
    port = _Port()
    connections = _Connections(registered=("main",))
    port.release_failure = ConnectionError("socket reset")
    driver.adopt(_connection("main"), SimpleNamespace(), port, connections)

    with pytest.raises(ConnectionError, match="socket reset"):
        await driver.release_context(_CONTEXT_ID)

    assert connections.registered == []
    assert port.disconnects == []
    port.release_failure = None
    await driver.release_context(_CONTEXT_ID)

    assert connections.remove_calls == 1
    assert port.release_calls == 2
    assert port.disconnects == ["main"]


@pytest.mark.asyncio
async def test_cancelling_a_departure_keeps_the_lease_for_the_retry() -> None:
    driver = EmailConnectDriver()
    port = _Port()
    connections = _Connections(registered=("main",))
    connections.remove_block = asyncio.Event()
    driver.adopt(_connection("main"), SimpleNamespace(), port, connections)
    release = asyncio.create_task(driver.release_context(_CONTEXT_ID))
    await connections.remove_started.wait()
    release.cancel()
    with pytest.raises(asyncio.CancelledError):
        await release

    assert connections.registered == ["main"]
    assert port.disconnects == []
    await driver.release_context(_CONTEXT_ID)
    assert connections.registered == []
    assert port.disconnects == ["main"]


@pytest.mark.asyncio
async def test_host_exit_after_a_failed_departure_keeps_the_durable_debt() -> None:
    driver = EmailConnectDriver()
    port = _Port()
    connections = _Connections(registered=("main",))
    connections.remove_failure = RuntimeError("the instance log refused")
    driver.adopt(_connection("main"), SimpleNamespace(), port, connections)
    with pytest.raises(RuntimeError, match="instance log refused"):
        await driver.release_context(_CONTEXT_ID)
    connections.remove_failure = None

    with bind_context_release_intent(ContextReleaseIntent.HOST_EXIT):
        await driver.release_context(_CONTEXT_ID)
    await driver.shutdown()

    assert port.disconnects == ["main"]
    assert connections.registered == ["main"]
    await driver.release_context(_CONTEXT_ID)
    assert connections.registered == []
    assert port.release_calls == 1


@pytest.mark.asyncio
async def test_cancelling_shutdown_during_socket_release_keeps_the_lease() -> None:
    driver = EmailConnectDriver()
    port = _Port()
    connections = _Connections(registered=("main",))
    port.release_block = asyncio.Event()
    driver.adopt(_connection("main"), SimpleNamespace(), port, connections)
    stopping = asyncio.create_task(driver.shutdown())
    await port.release_started.wait()
    stopping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping

    assert connections.registered == ["main"]
    assert port.disconnects == []
    await driver.shutdown()
    assert port.disconnects == ["main"]
    assert connections.registered == ["main"]
    assert port.release_calls == 2


@pytest.mark.asyncio
async def test_a_cancelled_shutdown_keeps_the_running_attempt() -> None:
    driver = EmailConnectDriver()
    port = _Port()
    port.hold_through_one_cancel = True
    connections = _Connections(registered=("held",))
    operations = _RecordingHandleOperations()
    context = _ctx(port, connections, operations)
    driver.adopt(_connection("held"), SimpleNamespace(), port, connections)
    await _connect(driver, {"name": "main"}, context)
    await port.started.wait()
    stopping = asyncio.create_task(driver.shutdown())
    await anyio.sleep(0)
    stopping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping

    await _connect(driver, {"name": "main"}, context)
    await anyio.sleep(0)
    assert port.connects == ["main"]
    assert port.disconnects == []
    port.allow_connection.set()
    await _until(lambda: len(operations.completions) == 2)
    await driver.shutdown()
    assert "held" in port.disconnects
    assert "held" in connections.registered


pytestmark = pytest.mark.contract_family("runtime.execution")


@pytest.mark.asyncio
async def test_an_instance_profile_keeps_its_typed_owner_in_account_authority() -> None:
    class InstanceConfig(_Config):
        def read_plugin_config_value_sources(self):
            return (
                PluginConfigValueSource(
                    field_name="profiles",
                    entry_key="main",
                    owner_kind=OwnerScopeKind.INSTANCE,
                ),
            )

    context = _ctx(
        _Port(), _Connections(), _RecordingHandleOperations(), config=InstanceConfig()
    )
    prepared = await EmailConnectDriver().prepare_connect({"name": "main"}, context)
    assert prepared.requirements[0].object.owner == IMProfileOwner.instance()
    assert prepared.requirements[0].level is PermissionLevel.READ_WRITE


@pytest.mark.asyncio
async def test_connect_freezes_metadata_and_materializes_before_admitting_handle() -> (
    None
):
    operations = _RecordingHandleOperations()
    binding = SecretBindingMetadata(
        name=SecretName("email-password"),
        owner=IMProfileOwner.instance(),
        binding_identity=SecretBindingId("isolated-created-password-binding"),
    )
    operations.bindings = {str(binding.name): binding}
    operations.values = {str(binding.name): "isolated-materialized-password"}
    config = _Config({"fields": {"password": str(binding.name)}})
    port = _Port()
    port.allow_connection.set()
    context = _ctx(port, _Connections(), operations, config=config)
    driver = EmailConnectDriver()
    await driver.open_context(_CONTEXT_ID)
    try:
        prepared = await driver.prepare_connect({"name": "main"}, context)
        assert len(operations.metadata_accounts) == 1
        assert operations.materializations == []
        assert operations.submissions == {}
        config._profile["fields"] = {
            "password": "changed-config",
            "smtp_host": "changed.example.test",
        }
        await prepared.invoke(context)
        await asyncio.wait_for(
            operations.completed.wait(), RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert operations.materializations[0].bindings == (binding,)
        actual = port.transports[0]
        assert actual.selection.service.smtp_host == "smtp.example.test"
        assert isinstance(
            actual.selection.credentials.password, EmailReferencedCredential
        )
        assert actual.selection.credentials.password.binding == binding
        used = resolve_email_credentials(actual.selection.credentials, actual.resolver)
        assert used.password == "isolated-materialized-password"
    finally:
        await driver.release_context(_CONTEXT_ID)


@pytest.mark.asyncio
async def test_materializer_refusal_precedes_handle_and_transport() -> None:
    operations = _RecordingHandleOperations()
    operations.materialization_failure = PermissionError(
        "Isolated materializer refused"
    )
    port = _Port()
    with pytest.raises(PermissionError):
        await _connect(
            EmailConnectDriver(),
            {"name": "main"},
            _ctx(port, _Connections(), operations),
        )
    assert operations.submissions == {}
    assert port.connects == []
    assert len(operations.materializations) == 1
