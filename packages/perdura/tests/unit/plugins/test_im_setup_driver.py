"""The IM setup driver, through its public kernel-op and job-scope protocols.

Scenarios:
``a-cancelled-or-refused-start-leaves-no-session``,
``a-released-job-and-an-ended-task-stop-their-sessions``,
``cancel-stops-the-session-and-settles-the-handle``,
``a-round-bound-that-expires-times-out-and-cancels-the-session``,
``expired-failed-and-cancelled-sessions-are-values`` and
``the-handle-path-records-only-the-identity``.

The real Task boundary is exercised by
``tests/integration/runtime/test_an_im_setup_is_an_asynchronous_handle.py``.
What this file adds is the driver's own contract against a real
``GatewaySetupCoordinator`` and ``GatewaySetupSessionRegistry`` with a scripted
provider, so every outcome is observed as the completion it commits.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers.gateway_identity import NoGatewaySpecReads
from helpers.run_owned_operations import UnexpectedRunOwnedOperations
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.run_owned_operations import IMSetupLifecycleSubmission
from perdura.abi.execution.scope_write import (
    ContextPrincipal,
    ScopeWriter,
    ScopeWriteRefusalCode,
    ScopeWriteRefused,
)
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    StepOperationOrigin,
    SyscallError,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import (
    IMAccountPermissionIdentity,
    IMConnectivityLevel,
    IMConnectivityProof,
    IMInteractiveLoginEvent,
    IMInteractiveLoginEventKind,
    IMProviderSpec,
    IMSetupSessionStartRequest,
    IMSetupSessionState,
    IMSetupSessionStatus,
)
from perdura.abi.plugin.gateway_setup_rounds import (
    SetupRoundKind,
    round_is_complete,
    settlement_round_timeout_seconds,
)
from perdura.abi.plugin.host_ports import (
    PluginKernelOpContextScope,
    PluginKernelOpRunScope,
)
from perdura.abi.plugin.im_operation import IMOperation
from perdura.abi.plugin.im_profile import IMProfileUpsertRequest
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import PermissionDeniedError, PermissionRequirement
from perdura.abi.tool.handle_ready import (
    HandleCompletion,
    HandleCompletionWithError,
    HandleCompletionWithResult,
    HandleOperationSubmission,
    IMSetupIdentity,
)
from perdura.app.messaging_credential_admission import VerifiedMessagingProfile
from perdura.infra.runtime.gateway.im_operation_port import CoordinatedIMOperationPort
from perdura.infra.setup.gateway_sessions import (
    GatewaySetupCoordinator,
    GatewaySetupSessionRegistry,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.plugins.builtin.email.provider import (
    build_provider_declaration as email_declaration,
)
from perdura.plugins.builtin.email.setup_tools import EmailSetupBeginTool
from perdura.plugins.builtin.feishu.provider import (
    build_provider_declaration as feishu_declaration,
)
from perdura.plugins.builtin.feishu.setup_tools import FeishuSetupBeginTool
from perdura.plugins.builtin.im.setup_driver import (
    IMSetupDriver,
    SetupCancellationOwnerUnavailable,
)
from perdura.plugins.builtin.telegram.provider import (
    build_provider_declaration as telegram_declaration,
)
from perdura.plugins.builtin.telegram.setup_tools import TelegramSetupBeginTool
from perdura.plugins.builtin.weixin.provider import (
    build_provider_declaration as weixin_declaration,
)
from perdura.plugins.builtin.weixin.setup_tools import WeixinSetupBeginTool
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)
from returns.result import Success

_CONTEXT_ID = ContextId("context-im-setup-1")
_RUN_ID = RunId("run-im-setup-1")
_PLATFORM = "fakeim"
_SECRET_FIELD_VALUE = "plaintext-app-secret"  # pragma: allowlist secret


class _RecordingHandleOperations(UnexpectedRunOwnedOperations):
    """A Run-owned operation port that records setup lifecycles and Handles."""

    def __init__(self, *, run_id: RunId | None = _RUN_ID) -> None:
        self._run_id = run_id
        self.submissions: dict[OperationId, HandleOperationSubmission] = {}
        self.lifecycle_submissions: dict[OperationId, IMSetupLifecycleSubmission] = {}
        self.lifecycle_outcomes: dict[
            OperationId, tuple[OperationOutcome, SyscallError | None]
        ] = {}
        self.completions: list[HandleCompletion] = []
        self.refuse: Exception | None = None

    async def submit_im_setup_lifecycle(
        self, submission: IMSetupLifecycleSubmission
    ) -> None:
        if self.refuse is not None:
            raise self.refuse
        self.lifecycle_submissions[submission.operation_id] = submission

    async def im_setup_outlives_release(self) -> bool:
        return False

    async def settle_im_setup_lifecycle(
        self,
        operation_id: OperationId,
        *,
        outcome: OperationOutcome,
        error: SyscallError,
    ) -> bool:
        previous = self.lifecycle_outcomes.get(operation_id)
        if previous is not None:
            if previous[0] is OperationOutcome.SUCCEEDED:
                return False
            if previous == (outcome, error):
                return False
            raise AssertionError("lifecycle received conflicting terminal outcomes")
        self.lifecycle_outcomes[operation_id] = (outcome, error)
        return True

    def commit_lifecycle(self, operation_id: OperationId) -> None:
        assert operation_id in self.lifecycle_submissions
        self.lifecycle_outcomes[operation_id] = (OperationOutcome.SUCCEEDED, None)

    async def submit_handle_operation(
        self, submission: HandleOperationSubmission
    ) -> None:
        if self.refuse is not None:
            raise self.refuse
        self.submissions[submission.operation_id] = submission

    async def complete_handle_operation(self, completion: HandleCompletion) -> None:
        self.completions.append(completion)

    def handle_operation_record(
        self, operation_id: OperationId
    ) -> OperationRecord | None:
        origin = (
            CodeRunOperationOrigin(claim_message_id=MessageId("claim-im-setup-1"))
            if self._run_id is None
            else StepOperationOrigin(step_id=StepId("step-im-setup-1"))
        )
        lifecycle = self.lifecycle_submissions.get(operation_id)
        if lifecycle is not None:
            record = OperationRecord(
                operation_id=operation_id,
                context_id=_CONTEXT_ID,
                run_id=self._run_id,
                origin=origin,
                request=SyscallRequest(
                    name=SyscallName("im.setup.lifecycle"),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={
                        "kind": "im_setup_lifecycle",
                        "session_id": lifecycle.session_id,
                    },
                ),
                request_message_id=MessageId("request-im-setup-lifecycle-1"),
                deadline_at=None,
                requested_at=OccurredAt(1.0),
                phase=OperationPhase.EXECUTING,
            )
            terminal = self.lifecycle_outcomes.get(operation_id)
            if terminal is None:
                return record
            outcome, error = terminal
            settled: dict[str, object] = {
                "outcome": outcome,
                "terminal_message_id": MessageId("terminal-im-setup-lifecycle-1"),
                "terminal_at": OccurredAt(2.0),
                "phase": OperationPhase.SETTLED,
            }
            if error is not None:
                settled["error"] = error
            return record.model_copy(update=settled)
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
        record = OperationRecord(
            operation_id=operation_id,
            context_id=_CONTEXT_ID,
            run_id=self._run_id,
            origin=origin,
            request=SyscallRequest(
                name=SyscallName(submission.operation),
                result_authority=MessageAuthority.RUNTIME,
                arguments={"identity": submission.identity.model_dump(mode="json")},
            ),
            request_message_id=MessageId("request-im-setup-1"),
            deadline_at=OccurredAt(600.0),
            requested_at=OccurredAt(1.0),
            phase=OperationPhase.EXECUTING,
        )
        if terminal is None:
            return record
        settled: dict[str, object] = {
            "outcome": terminal.status,
            "terminal_message_id": MessageId("terminal-im-setup-1"),
            "terminal_at": OccurredAt(2.0),
            "phase": OperationPhase.SETTLED,
        }
        if isinstance(terminal, HandleCompletionWithResult):
            settled["result"] = terminal.result
        else:
            settled["error"] = terminal.error
        return record.model_copy(update=settled)

    def outcome_of(self, operation_id: OperationId) -> OperationOutcome | None:
        for completion in self.completions:
            if completion.operation_id == operation_id:
                return completion.status
        return None


class _Provider:
    """The scripted provider one setup session runs against."""

    def __init__(self) -> None:
        self.challenge = asyncio.Event()
        self.settle = asyncio.Event()
        self.login_running = False
        self.upserts: list[str] = []
        self.ending = IMInteractiveLoginEventKind.CREDENTIALS_READY

    async def run_setup_session(
        self,
        name: str,
        args: dict[str, object],
        instance_dir: str,
    ) -> AsyncIterator[IMInteractiveLoginEvent]:
        del name, args, instance_dir
        self.login_running = True
        try:
            await self.challenge.wait()
            yield IMInteractiveLoginEvent(
                kind=IMInteractiveLoginEventKind.WAITING_FOR_SCAN,
                qr_content="https://example.invalid/qr",
                message="Scan this code.",
            )
            await self.settle.wait()
            if self.ending is IMInteractiveLoginEventKind.CREDENTIALS_READY:
                yield IMInteractiveLoginEvent(
                    kind=IMInteractiveLoginEventKind.CREDENTIALS_READY,
                    fields={"token": "provider-token"},
                    message="Login confirmed.",
                )
                return
            yield IMInteractiveLoginEvent(
                kind=self.ending,
                recovery_code="qr_expired",
                message="The code expired.",
            )
        finally:
            self.login_running = False

    async def verify_connectivity(self, fields: dict[str, object]):
        del fields
        return Success(
            IMConnectivityProof(
                authenticated_credential_fields=("token",),
                level=IMConnectivityLevel.CREDENTIAL_VALID,
                account_identity=IMAccountPermissionIdentity(
                    principal="fake-authenticated-bot",
                    service="https://fake.example.test",
                ),
                summary="fake provider verified.",
            )
        )

    def spec(self) -> IMProviderSpec:
        return IMProviderSpec(
            platform=_PLATFORM,
            connect_tool_name=f"comms.{_PLATFORM}.connect",
            connect_description="A scripted provider.",
            connect_signature=f"await comms.{_PLATFORM}.connect(name: str)",
            delivery_policy=DeliveryPolicy(
                timeout_seconds=5.0, max_attempts=2, backoff_seconds=(0.1,)
            ),
            supported_owner_scopes=frozenset(
                {OwnerScopeKind.CONTEXT, OwnerScopeKind.INSTANCE}
            ),
            run_setup_session=self.run_setup_session,
            verify_connectivity=self.verify_connectivity,
        )


class _Configuration:
    def __init__(
        self,
        instance_dir: Path,
        provider: _Provider,
        *,
        lifecycle_committed: Callable[[OperationId], None],
    ) -> None:
        self._instance_dir = instance_dir
        self._provider = provider
        self._lifecycle_committed = lifecycle_committed

    @property
    def instance_dir(self) -> Path:
        return self._instance_dir

    async def upsert_im_profile(
        self,
        request: IMProfileUpsertRequest,
        *,
        lifecycle_operation_id: OperationId,
        session_id: str,
        continuation_deadline_at: float,
        authenticated_profile: VerifiedMessagingProfile | None,
    ):
        assert authenticated_profile is not None
        assert authenticated_profile.owner == request.owner
        assert authenticated_profile.profile_name == request.name
        assert dict(authenticated_profile.verified_fields) == request.fields
        assert authenticated_profile.authenticated_credential_fields == ("token",)
        assert session_id
        assert continuation_deadline_at > 0
        self._provider.upserts.append(f"{request.platform}:{request.name}")
        self._lifecycle_committed(lifecycle_operation_id)
        return SimpleNamespace(secret_refs={})

    async def im_profile_snapshot(
        self, platform: str, name: str, *, owner: IMProfileOwner
    ):
        del platform, name, owner
        return None

    def read_secret_values(self) -> dict[str, str]:
        return {}

    def resolve_secret_value(self, name: str | None) -> str | None:
        del name
        return None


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
    def require_interaction_supported(self, **_: object) -> None:
        raise NotImplementedError

    async def connect(self, profile: object) -> None:
        raise NotImplementedError

    async def disconnect(self, *, platform: str, name: str) -> dict[str, object]:
        raise NotImplementedError


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def _allow_permissions(
    requirements: tuple[PermissionRequirement, ...],
    *,
    reason: str,
    ownership: tuple[PermissionRequirement, ...] = (),
) -> None:
    assert requirements == ownership


async def _setup(
    driver: IMSetupDriver,
    operation: IMOperation,
    arguments: dict[str, object],
    ctx: StepKernelCtx,
) -> JsonObject:
    registration = next(item for item in driver.ops() if item.name == operation.value)
    assert registration.prepare is not None
    effect = await registration.prepare(
        validate_json_object_projection(arguments, location="setup test"), ctx
    )
    await ctx.require_permissions(
        effect.requirements, reason="setup test", ownership=effect.ownership
    )
    result = await effect.invoke(ctx)
    assert isinstance(result, dict)
    return result


class _Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.provider = _Provider()
        self.registry = GatewaySetupSessionRegistry()
        self.recorded = _RecordingHandleOperations()
        self.coordinator = GatewaySetupCoordinator(
            _Configuration(
                tmp_path,
                self.provider,
                lifecycle_committed=self.recorded.commit_lifecycle,
            ),
            plugin_registry=_Specs(self.provider.spec()),
            session_registry=self.registry,
        )
        self.operations = CoordinatedIMOperationPort(
            gateway_specs=NoGatewaySpecReads(),
            setup=self.coordinator,
            transport=_Transport(),
        )
        self.driver = IMSetupDriver()
        self.ctx = SimpleNamespace(
            instance_id=InstanceId("test-instance"),
            require_permissions=_allow_permissions,
            run_id=str(_RUN_ID),
            context_id=str(_CONTEXT_ID),
            private_root=tmp_path,
            gateway_sessions=SimpleNamespace(),
            im_operations=self.operations,
            run_owned_operations=self.recorded,
        )

    async def begin(self, **fields: object) -> JsonObject:
        return await _setup(
            self.driver,
            IMOperation.SETUP_BEGIN,
            {
                "platform": _PLATFORM,
                "name": "main",
                "scope": "context",
                "force_new_login": False,
                "fields": dict(fields),
            },
            self.ctx,
        )

    def status(self, session_id: str) -> IMSetupSessionStatus:
        return self.coordinator.get_gateway_session(session_id)

    def registry_states(self) -> list[IMSetupSessionState]:
        """Every session this registry holds, however it was addressed.

        A start that never returned a Handle names no session id to its
        caller, so the only way to say what became of it is to read the
        registry it was put in.
        """

        return [
            self.coordinator.get_gateway_session(session_id).state
            for session_id in self.registry.session_ids()
        ]


class _OwnerResolvingOperations(_RecordingHandleOperations):
    """Resolve cancellation to one already-built driver, or to no owner."""

    def __init__(
        self, recorded: _RecordingHandleOperations, owner: IMSetupDriver | None
    ) -> None:
        super().__init__(run_id=None)
        self.submissions = recorded.submissions
        self.lifecycle_submissions = recorded.lifecycle_submissions
        self.lifecycle_outcomes = recorded.lifecycle_outcomes
        self.completions = recorded.completions
        self.refuse = recorded.refuse
        self._owner = owner

    def acquired_execution_registrars(
        self, operation_name: str
    ) -> tuple[IMSetupDriver, ...]:
        if self._owner is None or operation_name != IMOperation.SETUP_CANCEL.value:
            return ()
        return (self._owner,)


def _other_driver(
    harness: _Harness, owner: IMSetupDriver | None
) -> tuple[IMSetupDriver, SimpleNamespace]:
    ctx = SimpleNamespace(
        instance_id=harness.ctx.instance_id,
        require_permissions=_allow_permissions,
        run_id=harness.ctx.run_id,
        context_id=harness.ctx.context_id,
        private_root=harness.ctx.private_root,
        gateway_sessions=harness.ctx.gateway_sessions,
        im_operations=harness.ctx.im_operations,
        run_owned_operations=_OwnerResolvingOperations(harness.recorded, owner),
    )
    return IMSetupDriver(), ctx


@pytest.fixture
def harness(tmp_path: Path) -> _Harness:
    return _Harness(tmp_path)


async def _until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not predicate():
            await asyncio.sleep(0)


def test_the_driver_owns_setup_ops_and_the_context_lifetime() -> None:
    driver = IMSetupDriver()

    assert {registration.name for registration in driver.ops()} == {
        IMOperation.SETUP_BEGIN.value,
        IMOperation.SETUP_REFRESH.value,
        IMOperation.SETUP_SETTLE.value,
        IMOperation.SETUP_CANCEL.value,
    }
    assert isinstance(driver, PluginKernelOpContextScope)
    execution_scoped = isinstance(driver, PluginKernelOpRunScope)
    assert execution_scoped is False


def test_every_setup_operation_prepares_an_object_authority() -> None:
    registrations = IMSetupDriver().ops()

    assert all(registration.prepare is not None for registration in registrations)


def test_a_setup_op_that_returns_a_handle_has_no_wall_clock_ceiling() -> None:
    """Begin, refresh and settle commit runtime state and return a Handle.

    Cancel waits for the provider worker to stop, so it has the time of
    an outside service.
    """

    ceilings = {
        registration.name: registration.ceiling
        for registration in IMSetupDriver().ops()
    }
    assert ceilings == {
        IMOperation.SETUP_BEGIN.value: SyscallCeiling.LOCAL,
        IMOperation.SETUP_REFRESH.value: SyscallCeiling.LOCAL,
        IMOperation.SETUP_SETTLE.value: SyscallCeiling.LOCAL,
        IMOperation.SETUP_CANCEL.value: SyscallCeiling.EXTERNAL,
    }


def test_a_challenge_round_ends_on_a_state_that_needs_someone_or_an_ending() -> None:
    """A refresh restarts its session at ``starting``; no round completes there."""

    challenge_completing = {
        state
        for state in IMSetupSessionState
        if round_is_complete(SetupRoundKind.CHALLENGE, state)
    }
    settlement_completing = {
        state
        for state in IMSetupSessionState
        if round_is_complete(SetupRoundKind.SETTLEMENT, state)
    }

    assert settlement_completing == {
        IMSetupSessionState.COMPLETED,
        IMSetupSessionState.EXPIRED,
        IMSetupSessionState.FAILED,
        IMSetupSessionState.CANCELLED,
    }
    assert challenge_completing == settlement_completing | {
        IMSetupSessionState.WAITING_FOR_SCAN,
        IMSetupSessionState.WAITING_FOR_USER_INPUT,
        IMSetupSessionState.WAITING_FOR_EXTERNAL_VERIFICATION,
    }


def test_a_provider_expiry_bounds_the_settlement_round_with_a_grace() -> None:
    fallback = settlement_round_timeout_seconds(None, now=1_000.0)
    stated = settlement_round_timeout_seconds(1_200_000, now=1_000.0)
    already_past = settlement_round_timeout_seconds(900_000, now=1_000.0)

    assert fallback == 600.0
    assert stated == pytest.approx(260.0)
    assert already_past == 60.0


@pytest.mark.anyio
async def test_begin_returns_its_handle_address_while_the_provider_is_open(
    harness: _Harness,
) -> None:
    result = await harness.begin()

    assert set(result) == {"operation_id", "session_id", "platform", "name"}
    assert result["platform"] == _PLATFORM
    assert result["name"] == "main"
    assert harness.status(str(result["session_id"])).state is (
        IMSetupSessionState.STARTING
    )
    assert harness.recorded.outcome_of(OperationId(str(result["operation_id"]))) is None
    assert len(harness.recorded.lifecycle_submissions) == 1
    lifecycle_id = next(iter(harness.recorded.lifecycle_submissions))
    assert (
        harness.recorded.lifecycle_submissions[lifecycle_id].session_id
        == result["session_id"]
    )
    assert harness.provider.upserts == []

    await harness.driver.release_context(_CONTEXT_ID)


@pytest.mark.anyio
async def test_the_recorded_request_arguments_equal_the_identity(
    harness: _Harness,
) -> None:
    """SECRET-001 as a relation: the recorded arguments are the identity itself."""

    result = await harness.begin(app_secret=_SECRET_FIELD_VALUE)
    operation_id = OperationId(str(result["operation_id"]))
    submission = harness.recorded.submissions[operation_id]

    assert submission.identity == IMSetupIdentity(
        session_id=str(result["session_id"]),
        platform=_PLATFORM,
        name="main",
    )
    record = harness.recorded.handle_operation_record(operation_id)
    assert record is not None
    assert record.request.arguments == {
        "identity": submission.identity.model_dump(mode="json")
    }

    await harness.driver.release_context(_CONTEXT_ID)


@pytest.mark.anyio
async def test_the_challenge_round_completes_with_the_state_carrying_the_qr(
    harness: _Harness,
) -> None:
    result = await harness.begin()
    operation_id = OperationId(str(result["operation_id"]))

    harness.provider.challenge.set()
    await _until(lambda: harness.recorded.completions != [])

    completion = harness.recorded.completions[0]
    assert isinstance(completion, HandleCompletionWithResult)
    assert completion.operation_id == operation_id
    assert completion.status is OperationOutcome.SUCCEEDED
    value = completion.result.value
    assert isinstance(value, dict)
    assert value["status"] == IMSetupSessionState.WAITING_FOR_SCAN.value
    assert value["artifacts"] == {"qr_content": "https://example.invalid/qr"}

    await harness.driver.release_context(_CONTEXT_ID)


@pytest.mark.anyio
async def test_a_settlement_round_completes_once_with_the_final_state(
    harness: _Harness,
) -> None:
    begun = await harness.begin()
    harness.provider.challenge.set()
    await _until(lambda: harness.recorded.completions != [])

    settled = await _setup(
        harness.driver,
        IMOperation.SETUP_SETTLE,
        {"session_id": begun["session_id"]},
        harness.ctx,
    )
    settlement_id = OperationId(str(settled["operation_id"]))
    harness.provider.settle.set()
    await _until(lambda: harness.recorded.outcome_of(settlement_id) is not None)

    completions = [
        completion
        for completion in harness.recorded.completions
        if completion.operation_id == settlement_id
    ]
    assert len(completions) == 1
    completion = completions[0]
    assert isinstance(completion, HandleCompletionWithResult)
    assert completion.status is OperationOutcome.SUCCEEDED
    value = completion.result.value
    assert isinstance(value, dict)
    assert value["status"] == IMSetupSessionState.COMPLETED.value
    assert harness.provider.upserts == [f"{_PLATFORM}:main"]


@pytest.mark.anyio
async def test_settlement_observes_completion_during_handle_submission(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    begun = await harness.begin()
    session_id = str(begun["session_id"])
    harness.provider.challenge.set()
    await _until(lambda: harness.recorded.completions != [])

    submitted = asyncio.Event()
    resume = asyncio.Event()
    submit = harness.recorded.submit_handle_operation

    async def hold_after_submit(submission: HandleOperationSubmission) -> None:
        await submit(submission)
        submitted.set()
        await resume.wait()

    monkeypatch.setattr(harness.recorded, "submit_handle_operation", hold_after_submit)
    settlement = asyncio.create_task(
        _setup(
            harness.driver,
            IMOperation.SETUP_SETTLE,
            {"session_id": session_id},
            harness.ctx,
        )
    )
    try:
        await submitted.wait()
        harness.provider.settle.set()
        await _until(
            lambda: harness.status(session_id).state is IMSetupSessionState.COMPLETED
        )
    finally:
        resume.set()
    result = await settlement
    operation_id = OperationId(str(result["operation_id"]))
    await _until(lambda: harness.recorded.outcome_of(operation_id) is not None)
    (completed,) = (
        item
        for item in harness.recorded.completions
        if item.operation_id == operation_id
    )
    assert isinstance(completed, HandleCompletionWithResult)
    assert completed.result.value["status"] == IMSetupSessionState.COMPLETED.value


@pytest.mark.anyio
async def test_settle_on_a_session_that_already_ended_returns_its_final_state(
    harness: _Harness,
) -> None:
    begun = await harness.begin()
    harness.provider.challenge.set()
    harness.provider.settle.set()
    await _until(
        lambda: harness.status(str(begun["session_id"])).state
        is IMSetupSessionState.COMPLETED
    )

    settled = await _setup(
        harness.driver,
        IMOperation.SETUP_SETTLE,
        {"session_id": begun["session_id"]},
        harness.ctx,
    )
    settlement_id = OperationId(str(settled["operation_id"]))
    await _until(lambda: harness.recorded.outcome_of(settlement_id) is not None)

    completions = [
        completion
        for completion in harness.recorded.completions
        if completion.operation_id == settlement_id
    ]
    assert len(completions) == 1
    completion = completions[0]
    assert isinstance(completion, HandleCompletionWithResult)
    assert completion.status is OperationOutcome.SUCCEEDED
    value = completion.result.value
    assert isinstance(value, dict)
    assert value["status"] == IMSetupSessionState.COMPLETED.value


@pytest.mark.anyio
async def test_a_refused_submission_leaves_no_session_and_no_live_login(
    harness: _Harness,
) -> None:
    harness.recorded.refuse = RuntimeError("submission refused")

    with pytest.raises(RuntimeError, match="submission refused"):
        await harness.begin()

    await _until(lambda: not harness.provider.login_running)
    # Releasing the provider is what a login left running would consume: the
    # session it would have finished is already cancelled, so nothing is
    # persisted and no round is owed an outcome.
    harness.provider.challenge.set()
    harness.provider.settle.set()
    await asyncio.sleep(0)
    assert harness.recorded.completions == []
    assert harness.provider.upserts == []
    assert harness.registry_states() == [IMSetupSessionState.CANCELLED]


@pytest.mark.anyio
async def test_cancel_stops_the_session_and_settles_its_pending_round(
    harness: _Harness,
) -> None:
    begun = await harness.begin()
    operation_id = OperationId(str(begun["operation_id"]))
    harness.provider.challenge.set()
    await _until(lambda: harness.recorded.completions != [])
    settled = await _setup(
        harness.driver,
        IMOperation.SETUP_SETTLE,
        {"session_id": begun["session_id"]},
        harness.ctx,
    )
    settlement_id = OperationId(str(settled["operation_id"]))

    answer = await _setup(
        harness.driver,
        IMOperation.SETUP_CANCEL,
        {
            "operation_id": str(settlement_id),
            "session_id": begun["session_id"],
        },
        harness.ctx,
    )

    assert answer == {
        "ok": True,
        "cancelled": True,
        "session_id": begun["session_id"],
    }
    await _until(lambda: harness.recorded.outcome_of(settlement_id) is not None)
    assert harness.recorded.outcome_of(settlement_id) is OperationOutcome.CANCELLED
    assert harness.recorded.outcome_of(operation_id) is OperationOutcome.SUCCEEDED
    assert harness.status(str(begun["session_id"])).state is (
        IMSetupSessionState.CANCELLED
    )
    await _until(lambda: not harness.provider.login_running)


@pytest.mark.anyio
async def test_a_second_cancel_answers_already_ended_and_commits_nothing(
    harness: _Harness,
) -> None:
    begun = await harness.begin()
    harness.provider.challenge.set()
    await _until(lambda: harness.recorded.completions != [])
    settled = await _setup(
        harness.driver,
        IMOperation.SETUP_SETTLE,
        {"session_id": begun["session_id"]},
        harness.ctx,
    )
    arguments = {
        "operation_id": settled["operation_id"],
        "session_id": begun["session_id"],
    }
    await _setup(harness.driver, IMOperation.SETUP_CANCEL, arguments, harness.ctx)
    settlement_id = OperationId(str(settled["operation_id"]))
    await _until(lambda: harness.recorded.outcome_of(settlement_id) is not None)
    committed = len(harness.recorded.completions)

    again = await _setup(
        harness.driver, IMOperation.SETUP_CANCEL, arguments, harness.ctx
    )

    assert again["cancelled"] is False
    assert len(harness.recorded.completions) == committed


@pytest.mark.anyio
async def test_cancel_on_another_driver_stops_the_owning_session(
    harness: _Harness,
) -> None:
    begun = await harness.begin()
    harness.provider.challenge.set()
    await _until(lambda: harness.recorded.completions != [])
    settled = await _setup(
        harness.driver,
        IMOperation.SETUP_SETTLE,
        {"session_id": begun["session_id"]},
        harness.ctx,
    )
    settlement_id = OperationId(str(settled["operation_id"]))
    other, ctx = _other_driver(harness, harness.driver)
    arguments = {
        "operation_id": settled["operation_id"],
        "session_id": begun["session_id"],
    }

    answer = await _setup(other, IMOperation.SETUP_CANCEL, arguments, ctx)

    assert answer == {
        "ok": True,
        "cancelled": True,
        "session_id": begun["session_id"],
    }
    await _until(lambda: harness.recorded.outcome_of(settlement_id) is not None)
    assert harness.recorded.outcome_of(settlement_id) is OperationOutcome.CANCELLED
    assert harness.status(str(begun["session_id"])).state is (
        IMSetupSessionState.CANCELLED
    )
    committed = len(harness.recorded.completions)

    again = await _setup(other, IMOperation.SETUP_CANCEL, arguments, ctx)

    assert again["cancelled"] is False
    assert len(harness.recorded.completions) == committed
    await _until(lambda: not harness.provider.login_running)


@pytest.mark.anyio
async def test_pending_cancel_without_an_acquired_owner_stays_pending(
    harness: _Harness,
) -> None:
    begun = await harness.begin()
    harness.provider.challenge.set()
    await _until(lambda: harness.recorded.completions != [])
    settled = await _setup(
        harness.driver,
        IMOperation.SETUP_SETTLE,
        {"session_id": begun["session_id"]},
        harness.ctx,
    )
    settlement_id = OperationId(str(settled["operation_id"]))
    arguments = {
        "operation_id": settled["operation_id"],
        "session_id": begun["session_id"],
    }
    try:
        for owner in (None, IMSetupDriver()):
            other, ctx = _other_driver(harness, owner)
            with pytest.raises(SetupCancellationOwnerUnavailable):
                await _setup(other, IMOperation.SETUP_CANCEL, arguments, ctx)
            record = ctx.run_owned_operations.handle_operation_record(settlement_id)
            assert record is not None
            assert record.phase is OperationPhase.EXECUTING
            assert record.outcome is None
        assert harness.recorded.outcome_of(settlement_id) is None
        assert harness.provider.login_running
        assert harness.status(str(begun["session_id"])).state is not (
            IMSetupSessionState.CANCELLED
        )
    finally:
        await harness.driver.release_context(_CONTEXT_ID)


@pytest.mark.anyio
async def test_another_context_cannot_settle_a_known_session(harness: _Harness) -> None:
    begun = await harness.begin()
    foreign_context = SimpleNamespace(
        run_id="foreign-run",
        context_id="foreign-context",
        private_root=harness.ctx.private_root,
        gateway_sessions=harness.ctx.gateway_sessions,
        im_operations=harness.ctx.im_operations,
        run_owned_operations=harness.recorded,
    )
    operations_before = len(harness.recorded.submissions)

    with pytest.raises(PermissionError):
        await _setup(
            harness.driver,
            IMOperation.SETUP_SETTLE,
            {"session_id": begun["session_id"]},
            foreign_context,
        )

    assert len(harness.recorded.submissions) == operations_before
    assert (
        harness.status(str(begun["session_id"])).state is IMSetupSessionState.STARTING
    )


@pytest.mark.anyio
async def test_another_contexts_cancel_is_refused(harness: _Harness) -> None:
    begun = await harness.begin()
    other_task_ctx = SimpleNamespace(
        run_id="run-im-setup-2",
        context_id="foreign-context",
        private_root=harness.ctx.private_root,
        gateway_sessions=harness.ctx.gateway_sessions,
        im_operations=harness.ctx.im_operations,
        run_owned_operations=harness.recorded,
    )

    before = (
        len(harness.recorded.submissions),
        len(harness.recorded.completions),
        len(harness.recorded.lifecycle_submissions),
    )
    with pytest.raises(RuntimeError, match="operation access denied"):
        await _setup(
            harness.driver,
            IMOperation.SETUP_CANCEL,
            {
                "operation_id": begun["operation_id"],
                "session_id": begun["session_id"],
            },
            other_task_ctx,
        )

    assert (
        len(harness.recorded.submissions),
        len(harness.recorded.completions),
        len(harness.recorded.lifecycle_submissions),
    ) == before
    assert harness.status(str(begun["session_id"])).state is (
        IMSetupSessionState.STARTING
    )
    await harness.driver.release_context(_CONTEXT_ID)


@pytest.mark.anyio
async def test_releasing_the_job_stops_the_login_and_commits_nothing(
    harness: _Harness,
) -> None:
    begun = await harness.begin()
    await harness.driver.open_context(_CONTEXT_ID)
    await _until(lambda: harness.provider.login_running)

    await harness.driver.release_context(_CONTEXT_ID)

    await _until(lambda: not harness.provider.login_running)
    assert harness.recorded.completions == []
    assert harness.status(str(begun["session_id"])).state is (
        IMSetupSessionState.CANCELLED
    )
    assert harness.provider.upserts == []


@pytest.mark.anyio
async def test_a_release_after_the_challenge_round_still_stops_the_login(
    harness: _Harness,
) -> None:
    """A session outlives the round that started it, and stays owned.

    Between the challenge round completing and a settlement round being
    submitted, the login is open and the Agent has not called anything. A
    release in that window must still stop it.
    """

    begun = await harness.begin()
    await harness.driver.open_context(_CONTEXT_ID)
    harness.provider.challenge.set()
    await _until(lambda: harness.recorded.completions != [])

    await harness.driver.release_context(_CONTEXT_ID)

    await _until(lambda: not harness.provider.login_running)
    assert harness.status(str(begun["session_id"])).state is (
        IMSetupSessionState.CANCELLED
    )
    harness.provider.settle.set()
    await asyncio.sleep(0)
    assert harness.provider.upserts == []


@pytest.mark.anyio
async def test_a_dashboard_cancel_reaches_the_task_as_a_value(
    harness: _Harness,
) -> None:
    """A session another route cancelled is a SUCCEEDED round, status cancelled."""

    begun = await harness.begin()
    operation_id = OperationId(str(begun["operation_id"]))
    harness.provider.challenge.set()
    await _until(lambda: harness.recorded.completions != [])
    settled = await _setup(
        harness.driver,
        IMOperation.SETUP_SETTLE,
        {"session_id": begun["session_id"]},
        harness.ctx,
    )
    settlement_id = OperationId(str(settled["operation_id"]))

    harness.coordinator.cancel_gateway_session(str(begun["session_id"]))
    await _until(lambda: harness.recorded.outcome_of(settlement_id) is not None)

    completion = next(
        item
        for item in harness.recorded.completions
        if item.operation_id == settlement_id
    )
    assert isinstance(completion, HandleCompletionWithResult)
    assert completion.status is OperationOutcome.SUCCEEDED
    value = completion.result.value
    assert isinstance(value, dict)
    assert value["status"] == IMSetupSessionState.CANCELLED.value
    assert harness.recorded.outcome_of(operation_id) is OperationOutcome.SUCCEEDED


@pytest.mark.anyio
async def test_an_expiring_round_bound_times_out_and_cancels_the_session(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "perdura.plugins.builtin.im.setup_driver.CHALLENGE_ROUND_TIMEOUT_SECONDS",
        0.05,
    )
    begun = await harness.begin()
    operation_id = OperationId(str(begun["operation_id"]))

    await _until(lambda: harness.recorded.outcome_of(operation_id) is not None)
    await _until(
        lambda: harness.status(str(begun["session_id"])).state
        is IMSetupSessionState.CANCELLED
    )

    completion = harness.recorded.completions[0]
    assert isinstance(completion, HandleCompletionWithError)
    assert completion.status is OperationOutcome.TIMED_OUT
    await _until(lambda: not harness.provider.login_running)


@pytest.mark.anyio
async def test_setup_permission_refusal_precedes_reservation_and_provider_work(
    harness: _Harness,
) -> None:
    async def refuse(
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
    ) -> None:
        assert requirements == ownership
        raise PermissionDeniedError(requirements)

    harness.ctx.require_permissions = refuse
    with pytest.raises(PermissionDeniedError):
        await harness.begin()
    assert harness.registry.session_ids() == ()
    assert harness.recorded.lifecycle_submissions == {}
    assert not harness.provider.login_running


@pytest.mark.anyio
async def test_only_own_context_scope_can_begin_an_agent_setup_session(
    harness: _Harness,
) -> None:
    result = await _setup(
        harness.driver,
        IMOperation.SETUP_BEGIN,
        {
            "platform": _PLATFORM,
            "name": "main-context",
            "scope": "context",
            "fields": {},
        },
        harness.ctx,
    )
    request = harness.registry.get_request(str(result["session_id"]))
    assert isinstance(request, IMSetupSessionStartRequest)
    assert request.owner == IMProfileOwner.context(_CONTEXT_ID)
    sessions_before = harness.registry.session_ids()
    lifecycles_before = dict(harness.recorded.lifecycle_submissions)
    submissions_before = dict(harness.recorded.submissions)
    completions_before = tuple(harness.recorded.completions)
    upserts_before = tuple(harness.provider.upserts)
    login_running_before = harness.provider.login_running

    with pytest.raises(ScopeWriteRefused) as refused:
        await _setup(
            harness.driver,
            IMOperation.SETUP_BEGIN,
            {
                "platform": _PLATFORM,
                "name": "main-instance",
                "scope": "instance",
                "fields": {},
            },
            harness.ctx,
        )

    refusal = refused.value
    assert refusal.code is ScopeWriteRefusalCode.BEYOND_IDENTITY
    assert refusal.operation == "comms.setup.begin"
    assert refusal.scope is OwnerScopeKind.INSTANCE
    assert refusal.caller == ContextPrincipal(context_id=_CONTEXT_ID)
    assert refusal.writable_by == (ScopeWriter.OPERATOR,)
    assert refusal.statement is None
    assert refusal.agent_sentence == (
        "comms.setup.begin at instance scope is written by the operator."
    )
    assert str(refusal) == (
        "scope_write_beyond_identity: operation='comms.setup.begin' "
        f"scope='instance' context_id={_CONTEXT_ID!r} statement=None"
    )
    assert harness.registry.session_ids() == sessions_before
    assert len(sessions_before) == 1
    assert dict(harness.recorded.lifecycle_submissions) == lifecycles_before
    assert dict(harness.recorded.submissions) == submissions_before
    assert tuple(harness.recorded.completions) == completions_before
    assert tuple(harness.provider.upserts) == upserts_before
    assert harness.provider.login_running is login_running_before
    kept = harness.registry.get_request(str(result["session_id"]))
    assert isinstance(kept, IMSetupSessionStartRequest)
    assert kept == request

    await harness.driver.release_context(_CONTEXT_ID)


@pytest.mark.anyio
async def test_a_context_can_settle_its_setup_from_a_fresh_execution(
    harness: _Harness,
) -> None:
    begun = await harness.begin()
    await harness.driver.open_context(_CONTEXT_ID)
    harness.provider.challenge.set()
    await _until(lambda: bool(harness.recorded.completions))
    harness.ctx.run_id = RunId("im-setup-successor")
    settlement = await _setup(
        harness.driver,
        IMOperation.SETUP_SETTLE,
        {"session_id": begun["session_id"]},
        harness.ctx,
    )
    operation_id = OperationId(str(settlement["operation_id"]))
    harness.provider.settle.set()
    await _until(lambda: harness.recorded.outcome_of(operation_id) is not None)
    assert harness.recorded.outcome_of(operation_id) is OperationOutcome.SUCCEEDED
    await harness.driver.release_context(_CONTEXT_ID)


def _record_host_owner(
    harness: _Harness, session_id: str, owner: IMProfileOwner
) -> IMSetupSessionStartRequest:
    """Plant one canonical request. The registry, not the driver, holds it."""

    request = IMSetupSessionStartRequest(
        platform=_PLATFORM,
        name="main",
        owner=owner,
    )
    harness.registry.put(
        IMSetupSessionStatus(
            session_id=session_id,
            platform=_PLATFORM,
            name="main",
            state=IMSetupSessionState.EXPIRED,
            message="expired",
        )
    )
    harness.registry.put_request(session_id, request)
    return request


def _caller(harness: _Harness, context_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        instance_id=LOCAL_INSTANCE_ID,
        require_permissions=harness.ctx.require_permissions,
        run_id=harness.ctx.run_id,
        context_id=context_id,
        private_root=harness.ctx.private_root,
        gateway_sessions=harness.ctx.gateway_sessions,
        im_operations=harness.operations,
        run_owned_operations=harness.recorded,
    )


async def _prepare_refresh(
    driver: IMSetupDriver, session_id: str, ctx: StepKernelCtx
) -> None:
    registration = next(
        item for item in driver.ops() if item.name == IMOperation.SETUP_REFRESH.value
    )
    assert registration.prepare is not None
    await registration.prepare(
        validate_json_object_projection(
            {"session_id": session_id}, location="setup owner test"
        ),
        ctx,
    )


@pytest.mark.anyio
async def test_a_new_driver_refreshes_from_the_recorded_request_owner(
    harness: _Harness,
) -> None:
    """A later view has no local owner map. The host request still admits it."""

    reserved = await harness.coordinator.reserve_setup_session(
        IMSetupSessionStartRequest(
            platform=_PLATFORM,
            name="main",
            owner=IMProfileOwner.context(harness.ctx.context_id),
        ),
        owner_private_root=harness.ctx.private_root,
    )
    stored = harness.registry.get_request(reserved.session_id)
    assert stored is not None
    assert harness.operations.get_setup_session_owner(reserved.session_id) is (
        stored.owner
    )
    harness.registry.put(
        reserved.model_copy(
            update={"state": IMSetupSessionState.EXPIRED, "message": "expired"}
        )
    )
    fresh = IMSetupDriver()

    refreshed = await _setup(
        fresh,
        IMOperation.SETUP_REFRESH,
        {"session_id": reserved.session_id, "platform": _PLATFORM},
        harness.ctx,
    )

    assert refreshed["session_id"] == reserved.session_id
    kept = harness.registry.get_request(reserved.session_id)
    assert kept is not None
    assert kept.owner == stored.owner
    assert kept.force_new_login is True
    await _until(lambda: harness.provider.login_running)
    await fresh.release_context(_CONTEXT_ID)
    await _until(lambda: not harness.provider.login_running)


@pytest.mark.anyio
async def test_an_unknown_session_is_not_treated_as_this_context(
    harness: _Harness,
) -> None:
    with pytest.raises(PermissionError, match="not held by this Context"):
        await _prepare_refresh(harness.driver, "weixin:main:missing", harness.ctx)

    assert harness.registry.get_request("weixin:main:missing") is None
    assert harness.registry.session_ids() == ()


@pytest.mark.anyio
async def test_a_caller_cannot_retarget_the_recorded_owner(harness: _Harness) -> None:
    session_id = "weixin:main:recorded"
    stored = _record_host_owner(
        harness, session_id, IMProfileOwner.context(_CONTEXT_ID)
    )
    foreign = _caller(harness, "foreign-context")

    with pytest.raises(PermissionError, match="not held by this Context"):
        await _prepare_refresh(harness.driver, session_id, foreign)

    assert harness.registry.get_request(session_id) is stored
    assert stored.owner == IMProfileOwner.context(_CONTEXT_ID)


@pytest.mark.anyio
async def test_independent_hosts_do_not_cross_delete_one_local_session(
    tmp_path: Path,
) -> None:
    """Same local alias and session id, distinct owner scopes, two registries."""

    session_id = "weixin:main:shared-local-session"
    context_owner = IMProfileOwner.context(ContextId("context-host-a"))
    instance_owner = IMProfileOwner.instance()
    host_a = _Harness(tmp_path / "host-a")
    host_b = _Harness(tmp_path / "host-b")
    stored_a = _record_host_owner(host_a, session_id, context_owner)
    stored_b = _record_host_owner(host_b, session_id, instance_owner)
    caller_a = _caller(host_a, "context-host-a")
    caller_b = _caller(host_b, "context-host-b")
    assert caller_a.instance_id == caller_b.instance_id == LOCAL_INSTANCE_ID

    await _prepare_refresh(host_a.driver, session_id, caller_a)
    with pytest.raises(PermissionError, match="not held by this Context"):
        await _prepare_refresh(host_b.driver, session_id, caller_b)
    with pytest.raises(PermissionError, match="not held by this Context"):
        await _prepare_refresh(host_a.driver, session_id, caller_b)

    await host_a.driver.release_context(ContextId("context-host-a"))
    await host_b.driver.release_context(ContextId("context-host-b"))

    assert host_a.operations.get_setup_session_owner(session_id) is stored_a.owner
    assert host_b.operations.get_setup_session_owner(session_id) is stored_b.owner
    assert stored_a.owner.scope is OwnerScopeKind.CONTEXT
    assert stored_b.owner.scope is OwnerScopeKind.INSTANCE
    assert host_a.registry.get_request(session_id) is stored_a
    assert host_b.registry.get_request(session_id) is stored_b


@pytest.mark.parametrize(
    ("declaration", "begin_tool"),
    [
        (telegram_declaration, TelegramSetupBeginTool),
        (feishu_declaration, FeishuSetupBeginTool),
        (weixin_declaration, WeixinSetupBeginTool),
        (email_declaration, EmailSetupBeginTool),
    ],
    ids=["telegram", "feishu", "weixin", "email"],
)
def test_a_begin_tool_declares_every_secret_field_of_its_provider(
    declaration: Callable[[], IMProviderSpec], begin_tool: type
) -> None:
    secret_fields = {item.key for item in declaration().setup_fields if item.secret}

    assert secret_fields <= {
        item.path.removeprefix("fields.") for item in begin_tool.contract.secret_inputs
    }
