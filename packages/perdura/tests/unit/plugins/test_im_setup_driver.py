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
from helpers.handle_work import HandleWorkHost
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.handle_work import (
    EffectEntry,
    HandleWork,
    HandleWorkFailed,
)
from perdura.abi.execution.run_owned_operations import (
    IMSetupLifecycleSubmission,
    im_setup_lifecycle_id,
)
from perdura.abi.execution.scope_write import (
    ContextPrincipal,
    ScopeWriter,
    ScopeWriteRefusalCode,
    ScopeWriteRefused,
)
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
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
from perdura.app.messaging_credential_admission import VerifiedMessagingProfile
from perdura.infra.runtime.effects.running import EffectCall
from perdura.infra.runtime.gateway.im_operation_port import CoordinatedIMOperationPort
from perdura.infra.setup.gateway_sessions import (
    GatewaySetupCoordinator,
    GatewaySetupSessionRegistry,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.syscall.commands import OperationEnd
from perdura.kernel.vfs.dispatcher import finished_work
from perdura.plugins.builtin.email.provider import (
    build_provider_declaration as email_declaration,
)
from perdura.plugins.builtin.email.setup_tools import EmailSetupBeginTool
from perdura.plugins.builtin.feishu.provider import (
    build_provider_declaration as feishu_declaration,
)
from perdura.plugins.builtin.feishu.setup_tools import FeishuSetupBeginTool
from perdura.plugins.builtin.im.setup_driver import IMSetupDriver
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
)
from returns.result import Success

_CONTEXT_ID = ContextId("context-im-setup-1")
_RUN_ID = RunId("run-im-setup-1")
_PLATFORM = "fakeim"
_SECRET_FIELD_VALUE = "plaintext-app-secret"  # pragma: allowlist secret


class _SetupHost(HandleWorkHost):
    """The Host's operations port, with the Operation a setup session runs on."""

    def __init__(self) -> None:
        super().__init__()
        self.lifecycle_submissions: dict[OperationId, IMSetupLifecycleSubmission] = {}
        self.refuse: Exception | None = None
        self._opened_by = OperationId("")

    async def call(self, prepare, name, arguments, ctx, *, permit=None):
        async def opening(given, called_ctx):
            self._opened_by = called_ctx.operation_id
            return await prepare(given, called_ctx)

        return await super().call(opening, name, arguments, ctx, permit=permit)

    @property
    def im_setup(self) -> _SetupHost:
        return self

    async def run(
        self, submission: IMSetupLifecycleSubmission, work: HandleWork
    ) -> OperationId:
        if self.refuse is not None:
            raise self.refuse
        opened_by = self.records[self._opened_by]
        operation_id = im_setup_lifecycle_id(opened_by.operation_id)
        self.lifecycle_submissions[operation_id] = submission
        row = self._row(
            OperationRecord(
                operation_id=operation_id,
                context_id=opened_by.context_id,
                run_id=opened_by.run_id,
                origin=opened_by.origin,
                request=SyscallRequest(
                    name=SyscallName("im.setup.lifecycle"),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments=submission.model_dump(mode="json"),
                ),
                request_message_id=MessageId(f"{operation_id}:requested"),
                deadline_at=None,
                requested_at=OccurredAt(1.0),
                phase=OperationPhase.REQUEST_COMMITTED,
            )
        )

        async def body(entry: EffectEntry) -> OperationEnd:
            await entry.start(None)
            entry.hand_over(work)
            try:
                result = await finished_work(work, None, entry)
            except HandleWorkFailed as failed:
                return OperationEnd(outcome=failed.outcome, error=failed.error)
            return OperationEnd(outcome=OperationOutcome.SUCCEEDED, result=result)

        await self.running.run(EffectCall(row, body))
        return operation_id

    def commit_lifecycle(self, operation_id: OperationId) -> None:
        """The configuration that holds the account records this end itself."""

        self.records[operation_id] = self.records[operation_id].model_copy(
            update={
                "phase": OperationPhase.SETTLED,
                "outcome": OperationOutcome.SUCCEEDED,
                "terminal_message_id": MessageId("configured"),
                "terminal_at": OccurredAt(2.0),
            }
        )

    def outcome_of(self, operation_id: OperationId) -> OperationOutcome | None:
        return self.records[operation_id].outcome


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
    result = await ctx.run_owned_operations.call(
        registration.prepare,
        operation.value,
        validate_json_object_projection(arguments, location="setup test"),
        ctx,
        permit=lambda effect: ctx.require_permissions(
            effect.requirements, reason="setup test", ownership=effect.ownership
        ),
    )
    assert isinstance(result, dict)
    return result


class _Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.provider = _Provider()
        self.registry = GatewaySetupSessionRegistry()
        self.recorded = _SetupHost()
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

    async def settle(self, begun: JsonObject) -> JsonObject:
        return await _setup(
            self.driver,
            IMOperation.SETUP_SETTLE,
            {"session_id": begun["session_id"]},
            self.ctx,
        )

    async def cancel(
        self, handle: JsonObject, *, driver: IMSetupDriver | None = None
    ) -> JsonObject:
        return await _setup(
            driver or self.driver,
            IMOperation.SETUP_CANCEL,
            {
                "operation_id": handle["operation_id"],
                "session_id": handle["session_id"],
            },
            self.ctx,
        )

    async def ended(self, result: JsonObject) -> OperationRecord:
        """The row of a call that gave this Handle, once it has ended."""

        return await self.recorded.ended(result["operation_id"])

    async def value(self, result: JsonObject) -> JsonObject:
        """What awaiting this Handle returns."""

        record = await self.ended(result)
        assert record.outcome is OperationOutcome.SUCCEEDED
        assert record.result is not None
        assert isinstance(record.result.value, dict)
        return record.result.value

    async def release(self) -> None:
        """Close the Context, as its Host does."""

        await self.recorded.running.release_context(_CONTEXT_ID)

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


@pytest.fixture
def harness(tmp_path: Path) -> _Harness:
    return _Harness(tmp_path)


def _ended(harness: _Harness) -> tuple[OperationId, ...]:
    return tuple(
        record.operation_id
        for record in harness.recorded.handle_operation_records()
        if record.outcome is not None
    )


async def _until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not predicate():
            await asyncio.sleep(0)


def test_the_driver_owns_the_setup_ops_and_no_lifetime() -> None:
    driver = IMSetupDriver()

    assert {registration.name for registration in driver.ops()} == {
        IMOperation.SETUP_BEGIN.value,
        IMOperation.SETUP_REFRESH.value,
        IMOperation.SETUP_SETTLE.value,
        IMOperation.SETUP_CANCEL.value,
    }
    context_scoped = isinstance(driver, PluginKernelOpContextScope)
    execution_scoped = isinstance(driver, PluginKernelOpRunScope)
    assert not context_scoped
    assert not execution_scoped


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

    await harness.release()


@pytest.mark.anyio
async def test_neither_the_handle_nor_the_session_states_a_field_value(
    harness: _Harness,
) -> None:
    """SECRET-001: both name the session and its account, and nothing given to it."""

    result = await harness.begin(app_secret=_SECRET_FIELD_VALUE)
    (submission,) = harness.recorded.lifecycle_submissions.values()

    assert submission == IMSetupLifecycleSubmission(
        session_id=str(result["session_id"]), platform=_PLATFORM, name="main"
    )
    assert _SECRET_FIELD_VALUE not in str(result)

    await harness.release()


@pytest.mark.anyio
async def test_the_challenge_round_completes_with_the_state_carrying_the_qr(
    harness: _Harness,
) -> None:
    result = await harness.begin()

    harness.provider.challenge.set()
    value = await harness.value(result)

    assert value["status"] == IMSetupSessionState.WAITING_FOR_SCAN.value
    assert value["artifacts"] == {"qr_content": "https://example.invalid/qr"}

    await harness.release()


@pytest.mark.anyio
async def test_a_settlement_round_completes_with_the_final_state(
    harness: _Harness,
) -> None:
    begun = await harness.begin()
    harness.provider.challenge.set()
    await harness.ended(begun)

    settled = await harness.settle(begun)
    harness.provider.settle.set()

    value = await harness.value(settled)
    assert value["status"] == IMSetupSessionState.COMPLETED.value
    assert harness.provider.upserts == [f"{_PLATFORM}:main"]
    lifecycle = im_setup_lifecycle_id(OperationId(str(begun["operation_id"])))
    assert (await harness.recorded.ended(lifecycle)).outcome is (
        OperationOutcome.SUCCEEDED
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("ending", "outcome"),
    [
        (IMInteractiveLoginEventKind.EXPIRED, OperationOutcome.TIMED_OUT),
        (IMInteractiveLoginEventKind.FAILED, OperationOutcome.FAILED),
    ],
)
async def test_a_session_without_an_account_ends_its_own_operation(
    harness: _Harness,
    ending: IMInteractiveLoginEventKind,
    outcome: OperationOutcome,
) -> None:
    harness.provider.ending = ending
    begun = await harness.begin()
    harness.provider.challenge.set()
    await harness.ended(begun)
    harness.provider.settle.set()

    lifecycle = im_setup_lifecycle_id(OperationId(str(begun["operation_id"])))
    ended = await harness.recorded.ended(lifecycle)

    assert ended.outcome is outcome
    assert ended.error is not None
    assert ended.error.code == f"im_setup_lifecycle_{outcome.value}"
    assert harness.provider.upserts == []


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

    value = await harness.value(await harness.settle(begun))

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
    assert harness.recorded.lifecycle_submissions == {}
    assert harness.provider.upserts == []
    assert harness.registry_states() == [IMSetupSessionState.CANCELLED]


@pytest.mark.anyio
@pytest.mark.parametrize("from_a_new_view", [False, True])
async def test_cancel_stops_the_session_and_ends_its_pending_round_once(
    harness: _Harness, from_a_new_view: bool
) -> None:
    """No driver holds the session, so a later view of the Context stops it too."""

    begun = await harness.begin()
    harness.provider.challenge.set()
    await harness.ended(begun)
    settled = await harness.settle(begun)
    driver = IMSetupDriver() if from_a_new_view else harness.driver

    answer = await harness.cancel(settled, driver=driver)

    assert answer == {
        "ok": True,
        "cancelled": True,
        "session_id": begun["session_id"],
    }
    cancelled = await harness.ended(settled)
    assert cancelled.outcome is OperationOutcome.CANCELLED
    assert cancelled.error is not None
    assert cancelled.error.code == "im_setup_cancelled"
    assert (await harness.ended(begun)).outcome is OperationOutcome.SUCCEEDED
    assert harness.status(str(begun["session_id"])).state is (
        IMSetupSessionState.CANCELLED
    )
    lifecycle = im_setup_lifecycle_id(OperationId(str(begun["operation_id"])))
    assert (await harness.recorded.ended(lifecycle)).outcome is (
        OperationOutcome.CANCELLED
    )
    await _until(lambda: not harness.provider.login_running)

    again = await harness.cancel(settled, driver=driver)

    assert again["cancelled"] is False
    assert await harness.ended(settled) == cancelled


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
    ended_before = _ended(harness)

    with pytest.raises(PermissionError):
        await _setup(
            harness.driver,
            IMOperation.SETUP_SETTLE,
            {"session_id": begun["session_id"]},
            foreign_context,
        )

    assert _ended(harness) == ended_before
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

    ended_before = _ended(harness)
    with pytest.raises(PermissionError, match="operation access denied"):
        await _setup(
            harness.driver,
            IMOperation.SETUP_CANCEL,
            {
                "operation_id": begun["operation_id"],
                "session_id": begun["session_id"],
            },
            other_task_ctx,
        )

    assert _ended(harness) == ended_before
    assert harness.status(str(begun["session_id"])).state is (
        IMSetupSessionState.STARTING
    )
    await harness.release()


@pytest.mark.anyio
async def test_releasing_the_job_stops_the_login_and_commits_nothing(
    harness: _Harness,
) -> None:
    begun = await harness.begin()
    await _until(lambda: harness.provider.login_running)

    await harness.release()

    await _until(lambda: not harness.provider.login_running)
    assert _ended(harness) == ()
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
    harness.provider.challenge.set()
    await harness.ended(begun)

    await harness.release()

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
    harness.provider.challenge.set()
    await harness.ended(begun)
    settled = await harness.settle(begun)

    harness.coordinator.cancel_gateway_session(str(begun["session_id"]))

    value = await harness.value(settled)
    assert value["status"] == IMSetupSessionState.CANCELLED.value
    assert (await harness.ended(begun)).outcome is OperationOutcome.SUCCEEDED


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

    ended = await harness.ended(begun)

    assert ended.outcome is OperationOutcome.TIMED_OUT
    assert ended.error is not None
    assert ended.error.code == "im_setup_round_timed_out"
    assert harness.status(str(begun["session_id"])).state is (
        IMSetupSessionState.CANCELLED
    )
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
    ended_before = _ended(harness)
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
    assert _ended(harness) == ended_before
    assert tuple(harness.provider.upserts) == upserts_before
    assert harness.provider.login_running is login_running_before
    kept = harness.registry.get_request(str(result["session_id"]))
    assert isinstance(kept, IMSetupSessionStartRequest)
    assert kept == request

    await harness.release()


@pytest.mark.anyio
async def test_a_context_can_settle_its_setup_from_a_fresh_execution(
    harness: _Harness,
) -> None:
    begun = await harness.begin()
    harness.provider.challenge.set()
    await harness.ended(begun)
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
    await harness.release()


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
    await harness.release()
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
