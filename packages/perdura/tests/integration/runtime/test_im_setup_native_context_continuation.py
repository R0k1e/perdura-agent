"""Native Context IM setup commits verified credentials through admission."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import replace
from multiprocessing.connection import Connection
from pathlib import Path

import httpx
import pytest
from helpers.builtin_plugins import builtin_plugin_module
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.host_context_observation import (
    describe_context_progress,
    wait_for_context_state,
)
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import observed_once, read_written_json_object
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    StepOperationOrigin,
    SyscallName,
)
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.plugin.gateway import IMConnectivityLevel, IMConnectivityProof
from perdura.abi.plugin.im_setup_permission import im_setup_permission
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.api.http.deps import HostServerState
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_plugin_use_cases import ContextPluginUseCases
from perdura.app.messaging_credential_admission import VerifiedMessagingProfile
from perdura.app.plugin_host.setup_config_binding import SetupPluginConfigs
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.contracts.dashboard.context_permissions import (
    DashboardContextPermissionsView,
)
from perdura.contracts.dashboard.context_plugins import (
    ContextPluginBindingDecision,
    ContextPluginBindingRequest,
    DashboardContextPluginListView,
)
from perdura.contracts.dashboard.contexts import DashboardContextDetailView
from perdura.infra.config.paths import (
    instance_config_path,
    instance_secrets_dir,
    instance_secrets_operations_path,
)
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    ScopedIMRuntimeSupervisor,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.sandbox_errors import SANDBOX_DEATH_STEP_ERROR_LOCATION
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.plugins.builtin.weixin.adapter import (
    DEFAULT_WEIXIN_BASE_URL,
    DEFAULT_WEIXIN_CDN_BASE_URL,
    WeixinQRChallenge,
    WeixinQRCredentials,
)
from perdura.plugins.builtin.weixin.permission_identity import (
    weixin_permission_identity,
)
from perdura.primitive.identities import ContextId, OperationId, RunId, StepId
from perdura.sdk import (
    ChannelId,
    Client,
    ContextCreated,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    InteractionIntent,
    MessageRequest,
    PublicWorkspaceArchiveRequest,
)
from perdura.sdk import (
    ContextId as PublicContextId,
)
from perdura.sdk._generated.models import (
    AddressableChannelInteractionRequestData,
    ChannelMessageDataKind,
)
from perdura.sdk.errors import RemoteProblem, RemoteProblemKind
from returns.result import Failure, Success

pytestmark = pytest.mark.contract_family("runtime.gateway")

_IM_SETUP_CONTINUATION_WRITER = Callable[
    [
        ContextId,
        OperationId,
        str,
        str,
        JsonObject,
        float | None,
        VerifiedMessagingProfile | None,
    ],
    Awaitable[None],
]
_IM_SETUP_CONTINUATION_ARGUMENTS = tuple[
    ContextId,
    OperationId,
    str,
    str,
    JsonObject,
    float | None,
    VerifiedMessagingProfile | None,
]

_QR_SCAN_URL = "https://weixin.example.test/native-context-qr"
_SETUP_SECRET_NAME = "plugin.weixin.context.main.token"  # pragma: allowlist secret

_BEGIN_SETUP = execute_python_turn(
    "Start Weixin onboarding in this Context and wait for confirmation.",
    """setup_handle = comms.weixin.setup.begin(name="main", scope="context")
challenge = await setup_handle
setup_report = {
    "handle_type": type(await setup_handle.handle()).__name__,
    "session_id": setup_handle.session_id,
    "challenge_status": challenge["status"],
    "challenge_session_id": challenge["session_id"],
}
import json
from pathlib import Path
(Path(me.agentdir) / "step-report-latest.json").write_text(json.dumps(setup_report), encoding="utf-8")
"""
    + return_expression(),
)

_BEGIN_SETUP_THEN_REBIND_PYTHON_RESIDENCY = execute_python_turn(
    "Start setup, record this Python residency, then end the sandbox process.",
    """import json
import signal
from pathlib import Path

setup_handle = comms.weixin.setup.begin(name="main", scope="context")
await setup_handle
residency_report = {"session_id": setup_handle.session_id}
(Path(me.agentdir) / f"step-report-{me.step}.json").write_text(
    json.dumps(residency_report), encoding="utf-8"
)
signal.raise_signal(signal.SIGABRT)""",
)

_REBOUND_RESIDENCY_SUSPEND = execute_python_turn(
    "Confirm the replacement Python residency and leave setup pending.",
    """import json
from pathlib import Path

residency_report = {"step": me.step}
(Path(me.agentdir) / f"step-report-{me.step}.json").write_text(
    json.dumps(residency_report), encoding="utf-8"
)
await suspend()""",
)

_REFRESH_SETUP = execute_python_turn(
    "Refresh the expired Weixin setup using its Context-owned setup resource.",
    """refresh_handle = comms.weixin.setup.refresh(
    session_id=setup_handle.session_id
)
refresh_challenge = await refresh_handle
refresh_settlement = refresh_handle.settle()
"""
    + return_expression(),
)

_REFUSE_INSTANCE_SETUP = execute_python_turn(
    "Try to create an IM profile owned by the Instance.",
    """try:
    await comms.weixin.setup.begin(name="main", scope="instance")
except OperationFailed as failure:
    setup_refusal_report = {
        "category": failure.error.category.value,
        "code": str(failure.error.code),
        "summary": failure.error.developer.summary,
    }
else:
    raise AssertionError("Agent IM setup must refuse Instance-owned profiles")
"""
    + written_report_return("setup_refusal_report"),
)

_HOLD_FOREIGN_CONTEXT = execute_python_turn(
    "Keep a separate Context open for the cross-Context authority check.",
    return_expression(),
)


class _LoginSignals:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.start_count = 0
        self.waiting_for_confirmation = asyncio.Event()
        self.credentials_ready = asyncio.Event()
        self.provider_expired = asyncio.Event()
        self.expires_after_seconds = 600.0
        self.credentials: WeixinQRCredentials | None = None
        self.qr_artifact: Path | None = None


class _ControlledQRLoginClient:
    def __init__(self, signals: _LoginSignals) -> None:
        self._signals = signals

    async def start(self) -> WeixinQRChallenge:
        self._signals.start_count += 1
        self._signals.started.set()
        assert self._signals.qr_artifact is not None
        return WeixinQRChallenge(
            qrcode="native-context-token",
            scan_url=_QR_SCAN_URL,
            qr_artifact=str(self._signals.qr_artifact),
            expires_at=int((time.time() + self._signals.expires_after_seconds) * 1000),
        )

    async def wait_confirmed(
        self, challenge: WeixinQRChallenge
    ) -> WeixinQRCredentials | None:
        assert challenge.scan_url == _QR_SCAN_URL
        self._signals.waiting_for_confirmation.set()
        await self._signals.credentials_ready.wait()
        if self._signals.credentials is None:
            self._signals.provider_expired.set()
        return self._signals.credentials


@pytest.fixture
def controlled_qr_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> _LoginSignals:
    signals = _LoginSignals()
    artifact = tmp_path / "weixin-native-context-qr.txt"
    artifact.write_text("controlled QR artifact", encoding="utf-8")
    signals.qr_artifact = artifact
    monkeypatch.setattr(
        builtin_plugin_module("weixin", "adapter"),
        "build_weixin_qr_login_client",
        lambda **_kwargs: _ControlledQRLoginClient(signals),
    )

    async def verified_connectivity(**_kwargs: object) -> Success[IMConnectivityProof]:
        return Success(
            IMConnectivityProof(
                authenticated_credential_fields=("token",),
                level=IMConnectivityLevel.CREDENTIAL_VALID,
                account_identity=weixin_permission_identity(
                    str(_kwargs["account_id"]),
                    str(_kwargs.get("base_url") or DEFAULT_WEIXIN_BASE_URL),
                    DEFAULT_WEIXIN_CDN_BASE_URL,
                ),
                summary="controlled Weixin credential verification",
            )
        )

    monkeypatch.setattr(
        builtin_plugin_module("weixin", "adapter"),
        "verify_weixin_connectivity",
        verified_connectivity,
    )
    return signals


def _lifecycle_operation(snapshot: ContextState) -> OperationRecord:
    matches = _lifecycle_operations(snapshot)
    if len(matches) != 1:
        raise AssertionError(
            f"expected one admitted IM setup lifecycle Operation, got {matches!r}"
        )
    return matches[0]


def _lifecycle_operations(snapshot: ContextState) -> tuple[OperationRecord, ...]:
    return tuple(
        operation
        for operation in snapshot.operations.operations
        if operation.request.name == SyscallName("im.setup.lifecycle")
        and operation.request.arguments.get("kind") == "im_setup_lifecycle"
    )


def _lifecycle_operation_or_none(snapshot: ContextState) -> OperationRecord | None:
    matches = _lifecycle_operations(snapshot)
    if len(matches) > 1:
        raise AssertionError(
            f"expected at most one lifecycle Operation, got {matches!r}"
        )
    return matches[0] if matches else None


def _source_step_has_ended(snapshot: ContextState, lifecycle: OperationRecord) -> bool:
    source_id = lifecycle.request.arguments.get("source_operation_id")
    if not isinstance(source_id, str):
        return False
    source = snapshot.operations.get(OperationId(source_id))
    if source is None or source.request.name != SyscallName("im.setup.begin"):
        return False
    if not isinstance(source.origin, CodeRunOperationOrigin):
        return False
    return any(
        item.claim.claim_id == source.origin.claim_message_id
        for item in snapshot.code_runs.settled
    )


def _context_secret_binding(snapshot: ContextState, name: str):
    return next(
        (
            binding
            for binding in snapshot.record.declarations.secret_bindings
            if str(binding.name) == name
        ),
        None,
    )


async def _create_native_setup_context(
    client: Client, *, task: str, idempotency_key: str
) -> ContextCreated:
    result = await client.contexts.create(
        ContextCreateRequest(
            instructions=task,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
                sandbox=SandboxMode.WORKSPACE_WRITE,
            ),
        ),
        idempotency_key=IdempotencyKey(idempotency_key),
    )
    assert isinstance(result, Success), result
    return result.unwrap()


async def _wait_for_initial_execution(
    state: HostServerState, created: ContextCreated
) -> RunId | None:
    """Wait for the first inference; a native inference records no Run."""

    await wait_for_context_state(
        state,
        context_id=created.context_id,
        predicate=lambda current: bool(current.code_runs.admissions),
        what="the initial inference admitted for Context creation",
    )
    return None


async def _wait_for_setup_source_step_end(state, started):
    run_id = await _wait_for_initial_execution(state, started)
    return await wait_for_context_state(
        state,
        context_id=started.context_id,
        predicate=lambda observed: (
            observed.code_runs.active_inference() is None
            and (lifecycle := _lifecycle_operation_or_none(observed)) is not None
            and _source_step_has_ended(observed, lifecycle)
        ),
        what="the setup source code to end while its lifecycle waits",
        run_id=run_id,
    )


async def _await_setup_test_stage[T](
    stage: str,
    awaitable: Awaitable[T],
) -> T:
    try:
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            return await awaitable
    except TimeoutError as error:
        raise AssertionError(
            f"IM setup test stage {stage!r} exceeded "
            f"{RUNTIME_OBSERVATION_BUDGET_SECONDS:g}s"
        ) from error


@asynccontextmanager
async def _bounded_setup_test_context[T](
    stage: str, manager: AbstractAsyncContextManager[T]
) -> AsyncIterator[T]:
    value = await _await_setup_test_stage(f"{stage}:enter", manager.__aenter__())
    try:
        yield value
    except BaseException as error:
        suppressed = await _await_setup_test_stage(
            f"{stage}:exit",
            manager.__aexit__(type(error), error, error.__traceback__),
        )
        if not suppressed:
            raise
    else:
        await _await_setup_test_stage(
            f"{stage}:exit",
            manager.__aexit__(None, None, None),
        )


async def _start_pending_native_setup(
    client: Client,
    state: HostServerState,
    signals: _LoginSignals,
    *,
    task: str,
    idempotency_key: str,
) -> tuple[ContextCreated, ContextState]:
    started = await _create_native_setup_context(
        client, task=task, idempotency_key=idempotency_key
    )
    try:
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await signals.waiting_for_confirmation.wait()
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            snapshot = await _wait_for_setup_source_step_end(state, started)
    except TimeoutError as error:
        snapshot = state.services.runtime.resident_state(ContextId(started.context_id))
        raise AssertionError(
            "native setup did not reach its waiting source-code state within "
            f"{RUNTIME_OBSERVATION_BUDGET_SECONDS}s; "
            f"{describe_context_progress(snapshot)}"
        ) from error
    return started, snapshot


def _leave_native_setup_pending_in_host_process(
    root: Path, connection: Connection, cut: str
) -> None:
    """Hold the real Host only after its pending setup is acknowledged."""
    del cut

    async def run() -> None:
        signals = _LoginSignals()
        qr_artifact = root.parent / "pending-setup-host.qr.txt"
        qr_artifact.write_text("controlled QR artifact", encoding="utf-8")
        signals.qr_artifact = qr_artifact
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(
            builtin_plugin_module("weixin", "adapter"),
            "build_weixin_qr_login_client",
            lambda **_kwargs: _ControlledQRLoginClient(signals),
        )

        async def verified_connectivity(
            **_kwargs: object,
        ) -> Success[IMConnectivityProof]:
            return Success(
                IMConnectivityProof(
                    authenticated_credential_fields=("token",),
                    level=IMConnectivityLevel.CREDENTIAL_VALID,
                    account_identity=weixin_permission_identity(
                        str(_kwargs["account_id"]),
                        str(_kwargs.get("base_url") or DEFAULT_WEIXIN_BASE_URL),
                        DEFAULT_WEIXIN_CDN_BASE_URL,
                    ),
                    summary="controlled Weixin credential verification",
                )
            )

        monkeypatch.setattr(
            builtin_plugin_module("weixin", "adapter"),
            "verify_weixin_connectivity",
            verified_connectivity,
        )
        app = create_test_http_app(root)
        try:
            async with app.router.lifespan_context(app):
                state = host_server_state(app)
                transport = httpx.ASGITransport(app=app)
                async with Client.connect(
                    "http://perdura.test",
                    transport=transport,
                    token=http_app_token(app),
                ) as client:
                    started = await _create_native_setup_context(
                        client,
                        task="Set up my Weixin account across a Host crash.",
                        idempotency_key="run:crash-native-context-im-setup",
                    )
                    await _wait_for_initial_execution(state, started)
                    await asyncio.wait_for(
                        signals.waiting_for_confirmation.wait(),
                        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    )
                    snapshot = await _wait_for_setup_source_step_end(state, started)
                    lifecycle = _lifecycle_operation(snapshot)
                    assert lifecycle.phase is OperationPhase.EXECUTING
                    assert _source_step_has_ended(snapshot, lifecycle)
                    hold_host_at_cut(
                        connection,
                        f"{started.context_id}\n".encode(),
                    )
        finally:
            monkeypatch.undo()

    asyncio.run(run())


async def _read_context_plugin_listing(
    dashboard: httpx.AsyncClient, context_id: str
) -> DashboardContextPluginListView:
    response = await dashboard.get(f"/ui-api/v1/contexts/{context_id}/plugins")
    assert response.status_code == 200, response.text
    return DashboardContextPluginListView.model_validate(response.json())


async def _read_context_permissions(
    dashboard: httpx.AsyncClient, context_id: str
) -> DashboardContextPermissionsView:
    response = await dashboard.get(f"/ui-api/v1/contexts/{context_id}/permissions")
    assert response.status_code == 200, response.text
    return DashboardContextPermissionsView.model_validate(response.json())


async def _assert_context_profile_was_not_saved(
    dashboard: httpx.AsyncClient, context_id: str, snapshot: ContextState
) -> None:
    config_response = await dashboard.get(
        f"/ui-api/v1/contexts/{context_id}/plugins/weixin/config"
    )
    assert config_response.status_code == 200, config_response.text
    profiles = config_response.json()["config"]["local_values"].get("profiles", [])
    assert profiles == []
    assert _context_secret_binding(snapshot, _SETUP_SECRET_NAME) is None


@pytest.mark.anyio
async def test_native_context_setup_commits_after_its_source_step_ends_without_settle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, controlled_qr_login: _LoginSignals
) -> None:
    store_root = tmp_path / "native-context-im-setup-instance"
    continuations: list[
        tuple[_IM_SETUP_CONTINUATION_WRITER, _IM_SETUP_CONTINUATION_ARGUMENTS]
    ] = []
    original_write = SetupPluginConfigs.write

    async def capture_write(
        plugin_configs,
        plugin_name,
        values,
        idempotency_key,
        *,
        owner,
        lifecycle_operation_id=None,
        session_id=None,
        continuation_deadline_at=None,
        authenticated_profile=None,
        operator_admission=None,
    ):
        if lifecycle_operation_id is not None:
            writer = plugin_configs.context_continuation
            assert writer is not None
            assert session_id is not None
            replay_args = (
                ContextId(owner.owner_id),
                lifecycle_operation_id,
                session_id,
                plugin_name,
                validate_json_object_projection(
                    values, location="IM setup continuation replay arguments"
                ),
                continuation_deadline_at,
                authenticated_profile,
            )
            continuations.append((writer, replay_args))
        await original_write(
            plugin_configs,
            plugin_name,
            values,
            idempotency_key,
            owner=owner,
            lifecycle_operation_id=lifecycle_operation_id,
            session_id=session_id,
            continuation_deadline_at=continuation_deadline_at,
            authenticated_profile=authenticated_profile,
            operator_admission=operator_admission,
        )

    monkeypatch.setattr(SetupPluginConfigs, "write", capture_write)
    async with scripted_inference(store_root, monkeypatch, (_BEGIN_SETUP,)):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                started_result = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="Set up my Weixin account.",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                            sandbox=SandboxMode.WORKSPACE_WRITE,
                        ),
                    ),
                    idempotency_key=IdempotencyKey("run:im-setup-native-context"),
                )
                assert isinstance(started_result, Success), started_result
                started = started_result.unwrap()
                initial_execution_id = await _wait_for_initial_execution(state, started)
                context_id = ContextId(started.context_id)
                try:
                    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await controlled_qr_login.waiting_for_confirmation.wait()
                except TimeoutError as error:
                    snapshot = state.services.runtime.resident_state(
                        ContextId(started.context_id)
                    )
                    raise AssertionError(
                        "controlled QR provider did not reach its confirmation wait "
                        f"within {RUNTIME_OBSERVATION_BUDGET_SECONDS}s; "
                        f"{describe_context_progress(snapshot)}"
                    ) from error

                try:
                    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        snapshot = await wait_for_context_state(
                            state,
                            context_id=started.context_id,
                            predicate=lambda observed: (
                                observed.run(initial_execution_id).phase
                                is RunPhase.WAITING
                                and (
                                    lifecycle := _lifecycle_operation_or_none(observed)
                                )
                                is not None
                                and _source_step_has_ended(observed, lifecycle)
                            ),
                            what="the admitted setup source Step to end while its Run waits",
                            run_id=initial_execution_id,
                        )
                except TimeoutError as error:
                    snapshot = state.services.runtime.resident_state(
                        ContextId(started.context_id)
                    )
                    raise AssertionError(
                        "setup source Step did not end with the Run waiting within "
                        f"{RUNTIME_OBSERVATION_BUDGET_SECONDS}s; "
                        f"{describe_context_progress(snapshot)}"
                    ) from error
                lifecycle = _lifecycle_operation(snapshot)
                assert lifecycle.phase is OperationPhase.EXECUTING
                assert lifecycle.run_id == initial_execution_id
                assert lifecycle.context_id == context_id
                assert lifecycle.request.arguments["session_id"]
                raw_source_id = lifecycle.request.arguments["source_operation_id"]
                assert isinstance(raw_source_id, str)
                source_id = OperationId(raw_source_id)
                source = snapshot.operations.require(source_id)
                assert source.request.name == SyscallName("im.setup.begin")
                assert source.context_id == context_id
                assert source.run_id == initial_execution_id
                assert isinstance(source.origin, StepOperationOrigin)
                source_step = next(
                    step
                    for step in snapshot.steps
                    if step.step_id == source.origin.step_id
                )
                assert source_step.context_id == context_id
                assert source_step.run_id == initial_execution_id
                assert source_step.attempt == snapshot.run(initial_execution_id).attempt
                assert source_step.terminal is not None

                report = await read_written_json_object(
                    store_root, context_id, context="native Context IM setup challenge"
                )
                assert report["handle_type"] == "IMSetupHandle"
                assert report["challenge_status"] == "waiting_for_scan"
                assert report["session_id"] == report["challenge_session_id"]

                assert _context_secret_binding(snapshot, _SETUP_SECRET_NAME) is None

                controlled_qr_login.credentials = WeixinQRCredentials(
                    account_id="weixin-account-42",
                    token="controlled-weixin-secret",
                    base_url="https://weixin.example.test/api",
                    user_id="weixin-user-42",
                )
                controlled_qr_login.credentials_ready.set()

                try:
                    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        committed = await wait_for_context_state(
                            state,
                            context_id=started.context_id,
                            predicate=lambda observed: _lifecycle_operation(
                                observed
                            ).phase
                            is OperationPhase.SETTLED,
                            what="the IM setup lifecycle to commit its profile continuation",
                            run_id=initial_execution_id,
                        )
                except TimeoutError as error:
                    snapshot = state.services.runtime.resident_state(
                        ContextId(started.context_id)
                    )
                    raise AssertionError(
                        "IM setup lifecycle did not settle after credentials were "
                        f"released within {RUNTIME_OBSERVATION_BUDGET_SECONDS}s; "
                        f"{describe_context_progress(snapshot)}"
                    ) from error
                final_lifecycle = _lifecycle_operation(committed)
                assert final_lifecycle.outcome.value == "succeeded", (
                    f"lifecycle_error={final_lifecycle.error!r}"
                )

                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    config_response = await dashboard.get(
                        f"/ui-api/v1/contexts/{started.context_id}/plugins/weixin/config"
                    )
                assert config_response.status_code == 200, config_response.text
                config = config_response.json()["config"]
                profiles = config["local_values"]["profiles"]
                assert len(profiles) == 1
                profile = profiles[0]
                assert profile["enabled"] is True
                assert profile["name"] == "main"
                assert profile["fields"]["account_id"] == "weixin-account-42"
                assert profile["account_identity"]["principal"] == "weixin-account-42"
                assert (
                    profile["setup_principal"]
                    != profile["account_identity"]["principal"]
                )
                assert profile["secret_refs"]["token"]["name"] == _SETUP_SECRET_NAME
                binding = _context_secret_binding(committed, _SETUP_SECRET_NAME)
                assert binding is not None
                native_config = next(
                    item
                    for item in committed.record.declarations.plugin_configurations
                    if item.name == "weixin"
                )
                admission = native_config.credential_admissions[0]
                assert admission.account.owner == IMProfileOwner.context(context_id)
                assert admission.account.account_identity == "weixin-account-42"
                assert admission.authenticated_credential_fields == ("token",)
                assert (
                    admission.credentials[0].binding.binding_identity
                    == binding.binding_identity
                )
                assert admission.verified_revisions is not None
                assert admission.verified_revisions[0].revision == binding.revision
                secret_backend = SecretOperationBackend(
                    instance_secrets_operations_path(store_root),
                    LocalSecretBackend(
                        instance_secrets_dir(store_root) / "secrets.json"
                    ),
                )
                assert (
                    secret_backend.resolve(
                        SecretBindingKey(
                            owner_kind=SecretBindingOwnerKind.CONTEXT,
                            owner_id=str(context_id),
                            name=_SETUP_SECRET_NAME,
                        ),
                        binding.revision,
                    )
                    == "controlled-weixin-secret"
                )
                assert controlled_qr_login.started.is_set()
                assert final_lifecycle.request.arguments["permission_requirement"] == (
                    im_setup_permission(
                        LOCAL_INSTANCE_ID, context_id, platform="weixin", name="main"
                    ).model_dump(mode="json")
                )
                assert len(continuations) == 1
                writer, replay_args = continuations[0]
                assert isinstance(
                    getattr(writer, "__self__", None), ContextPluginUseCases
                )
                before_replay = state.services.runtime.resident_state(context_id)
                await writer(*replay_args)
                after_replay = state.services.runtime.resident_state(context_id)
                replayed = _lifecycle_operation(after_replay)
                assert after_replay.log_position == before_replay.log_position
                assert after_replay.record.revision == before_replay.record.revision
                assert (
                    after_replay.record.declarations.secret_bindings
                    == before_replay.record.declarations.secret_bindings
                )
                assert (
                    replayed.terminal_message_id == final_lifecycle.terminal_message_id
                )
                original_proof = replay_args[6]
                assert original_proof is not None
                with pytest.raises(PermissionError):
                    await writer(*replay_args[:6], None)
                with pytest.raises(PermissionError):
                    await writer(
                        *replay_args[:6],
                        replace(
                            original_proof, account_identity="different-public-account"
                        ),
                    )
                refused_replay = state.services.runtime.resident_state(context_id)
                assert refused_replay.log_position == before_replay.log_position
                assert refused_replay.record == before_replay.record


@pytest.mark.anyio
async def test_unrelated_settings_and_fresh_execution_preserve_pending_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, controlled_qr_login: _LoginSignals
) -> None:
    store_root = tmp_path / "settings-and-residency-native-context-im-setup"
    store_root.mkdir(parents=True)
    instance_config_path(store_root).write_text(
        "runtime:\n  execution:\n    max_system_recovery_restarts: 0\n",
        encoding="utf-8",
    )
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            _BEGIN_SETUP_THEN_REBIND_PYTHON_RESIDENCY,
            _REBOUND_RESIDENCY_SUSPEND,
            _REBOUND_RESIDENCY_SUSPEND,
        ),
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                started, pending = await _start_pending_native_setup(
                    client,
                    state,
                    controlled_qr_login,
                    task=(
                        "Keep setup admitted while its idle Python residency is "
                        "replaced and unrelated settings change."
                    ),
                    idempotency_key="run:settings-residency-native-im-setup",
                )
                initial_execution_id = await _wait_for_initial_execution(state, started)
                run_id = initial_execution_id
                lifecycle = _lifecycle_operation(pending)
                assert lifecycle.phase is OperationPhase.EXECUTING
                source = pending.operations.require(
                    OperationId(lifecycle.request.arguments["source_operation_id"])
                )
                assert isinstance(source.origin, StepOperationOrigin)
                source_step = pending.step(source.origin.step_id)
                assert source_step.terminal is not None
                assert source_step.attempt == pending.run(run_id).attempt == 1

                before_residency = await read_written_json_object(
                    store_root,
                    ContextId(started.context_id),
                    context="Python residency before sandbox loss",
                    step_index=0,
                )
                frozen_execution = pending.run(run_id)
                assert frozen_execution.phase is RunPhase.WAITING
                assert len(pending.steps) == 2
                wake = await client.channels.send_message(
                    PublicContextId(started.context_id),
                    ChannelId(started.channel_id),
                    MessageRequest(
                        message="Continue setup under fresh execution authority."
                    ),
                    idempotency_key=IdempotencyKey("message:setup-after-sandbox-loss"),
                )
                assert isinstance(wake, Success), wake
                replacement = await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda current: len(current.steps) == 3
                    and current.runs[-1].phase is RunPhase.WAITING,
                    what="the fresh execution parking after sandbox loss",
                )
                assert replacement.run(run_id) == frozen_execution
                assert replacement.runs[-1].invocation.run_id != run_id
                after_residency = await read_written_json_object(
                    store_root,
                    ContextId(started.context_id),
                    context="Python residency after sandbox replacement",
                    step_index=1,
                )
                assert source_step.terminal.error is not None
                assert (
                    source_step.terminal.error.location
                    == SANDBOX_DEATH_STEP_ERROR_LOCATION
                )
                assert after_residency["step"] == int(source_step.seq) + 1
                fresh_residency = await read_written_json_object(
                    store_root,
                    ContextId(started.context_id),
                    context="Python residency in the fresh execution",
                    step_index=2,
                )
                assert fresh_residency["step"] == int(source_step.seq) + 2
                assert (
                    before_residency["session_id"]
                    == lifecycle.request.arguments["session_id"]
                )

                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    settings_path = f"/ui-api/v1/contexts/{started.context_id}/settings"
                    settings_response = await dashboard.get(settings_path)
                    assert settings_response.status_code == 200, settings_response.text
                    settings = settings_response.json()
                    settings_patch = await dashboard.patch(
                        settings_path,
                        headers={
                            "Idempotency-Key": "settings:unrelated-im-setup-timezone"
                        },
                        json={
                            "expected_revision": settings["revision"],
                            "patch": {"profile": {"user_timezone": "Asia/Shanghai"}},
                        },
                    )
                    assert settings_patch.status_code == 200, settings_patch.text

                    controlled_qr_login.credentials = WeixinQRCredentials(
                        account_id="weixin-account-residency",
                        token="residency-weixin-secret",
                        base_url="https://weixin.example.test/api",
                        user_id="weixin-user-residency",
                    )
                    controlled_qr_login.credentials_ready.set()
                    committed = await wait_for_context_state(
                        state,
                        context_id=started.context_id,
                        predicate=lambda observed: _lifecycle_operation(observed).phase
                        is OperationPhase.SETTLED,
                        what=(
                            "the pending setup to commit after unrelated settings "
                            "and fresh execution after Python residency loss"
                        ),
                        run_id=run_id,
                    )
                    session_status_response = await dashboard.get(
                        "/ui-api/v1/plugins/weixin/im/sessions/"
                        f"{lifecycle.request.arguments['session_id']}"
                    )
                    assert session_status_response.status_code == 200, (
                        session_status_response.text
                    )
                    session_status = session_status_response.json()

                final_lifecycle = _lifecycle_operation(committed)
                assert final_lifecycle.outcome is OperationOutcome.SUCCEEDED, (
                    session_status["message"]
                )
                assert final_lifecycle.run_id == run_id
                assert _source_step_has_ended(committed, final_lifecycle)
                assert committed.run(run_id).attempt == source_step.attempt == 1
                assert controlled_qr_login.start_count == 1


@pytest.mark.anyio
async def test_native_setup_begin_uses_its_owned_setup_resource(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, controlled_qr_login: _LoginSignals
) -> None:
    activation_started = asyncio.Event()
    replay_started = asyncio.Event()
    activation_count = 0
    activation_finished = 0
    activations_finished = asyncio.Event()
    connected_adapters: list[object] = []
    original_activate = ScopedIMRuntimeSupervisor.activate
    initialize = ScopedIMRuntimeSupervisor.__init__
    adapter_type = builtin_plugin_module("weixin", "adapter").WeixinAdapter
    original_connect = adapter_type.connect

    async def observe_activation(supervisor, profile, **arguments):
        nonlocal activation_count, activation_finished
        activation_count += 1
        if activation_count == 1:
            activation_started.set()
        else:
            replay_started.set()
        await original_activate(supervisor, profile, **arguments)
        activation_finished += 1
        if activation_finished == 2:
            activations_finished.set()

    def initialize_supervisor(supervisor, *, config_factory, **arguments):
        async def hold_first_configuration(owner):
            if activation_count == 1:
                await replay_started.wait()
            return await config_factory(owner)

        initialize(supervisor, config_factory=hold_first_configuration, **arguments)

    async def observe_connect(adapter):
        connected_adapters.append(adapter)
        await original_connect(adapter)

    monkeypatch.setattr(ScopedIMRuntimeSupervisor, "activate", observe_activation)
    monkeypatch.setattr(ScopedIMRuntimeSupervisor, "__init__", initialize_supervisor)
    monkeypatch.setattr(adapter_type, "connect", observe_connect)
    _hold_weixin_poll(monkeypatch)
    store_root = tmp_path / "approval-free-native-context-im-setup"
    async with _bounded_setup_test_context(
        "inference_server", scripted_inference(store_root, monkeypatch, (_BEGIN_SETUP,))
    ):
        app = create_test_http_app(store_root)
        async with _bounded_setup_test_context(
            "host_lifespan", app.router.lifespan_context(app)
        ):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with _bounded_setup_test_context(
                "sdk_client",
                Client.connect(
                    "http://perdura.test",
                    transport=transport,
                    token=http_app_token(app),
                ),
            ) as client:
                started = await _await_setup_test_stage(
                    "start_run",
                    _create_native_setup_context(
                        client,
                        task="Set up Weixin using its Context-owned setup resource.",
                        idempotency_key="run:approval-free-native-context-im-setup",
                    ),
                )
                initial_execution_id = await _wait_for_initial_execution(state, started)
                assert controlled_qr_login.start_count == 0
                await _await_setup_test_stage(
                    "provider_waiting_for_confirmation",
                    controlled_qr_login.waiting_for_confirmation.wait(),
                )
                source_ended = await _await_setup_test_stage(
                    "source_step_end", _wait_for_setup_source_step_end(state, started)
                )
                lifecycle = _lifecycle_operation(source_ended)
                assert lifecycle.phase is OperationPhase.EXECUTING
                assert _source_step_has_ended(source_ended, lifecycle)
                controlled_qr_login.credentials = WeixinQRCredentials(
                    account_id="weixin-account-approval-free",
                    token="approval-free-weixin-secret",
                    base_url="https://weixin.example.test/api",
                    user_id="weixin-user-approval-free",
                )
                controlled_qr_login.credentials_ready.set()
                committed = await _await_setup_test_stage(
                    "lifecycle_commit",
                    wait_for_context_state(
                        state,
                        context_id=started.context_id,
                        predicate=lambda observed: (
                            (candidate := _lifecycle_operation_or_none(observed))
                            is not None
                            and candidate.phase is OperationPhase.SETTLED
                        ),
                        what="the approval-free setup effect to commit after its Step ended",
                        run_id=initial_execution_id,
                    ),
                )
                lifecycle = _lifecycle_operation(committed)
                assert lifecycle.outcome is OperationOutcome.SUCCEEDED
                assert len(_lifecycle_operations(committed)) == 1
                assert controlled_qr_login.start_count == 1
                step_views = await _await_setup_test_stage(
                    "read_run_steps",
                    read_test_context_steps(store_root, ContextId(started.context_id)),
                )
                lifecycle_ready_notices = []
                for step_view in step_views:
                    step_context = await _await_setup_test_stage(
                        "read_step_context",
                        read_test_context_step_context(
                            store_root,
                            ContextId(started.context_id),
                            StepId(step_view.step_id),
                        ),
                    )
                    assert step_context.mailbox_items is not None
                    lifecycle_ready_notices.extend(
                        item
                        for item in step_context.mailbox_items
                        if str(item.message.meta.name) == "handle.ready"
                        and isinstance(item.message.data, dict)
                        and item.message.data.get("operation_id")
                        == str(lifecycle.operation_id)
                    )
                assert lifecycle_ready_notices == []
                approval_messages = await _await_setup_test_stage(
                    "list_approval_messages",
                    client.channels.list_messages(
                        PublicContextId(started.context_id),
                        ChannelId(started.channel_id),
                        kind=ChannelMessageDataKind.INTERACTION_REQUEST.value,
                    ),
                )
                assert isinstance(approval_messages, Success), approval_messages
                assert [
                    message.message_id
                    for message in approval_messages.unwrap().messages
                    if isinstance(
                        message.data, AddressableChannelInteractionRequestData
                    )
                    and message.data.request.intent is InteractionIntent.APPROVAL
                ] == []
                async with _bounded_setup_test_context(
                    "dashboard_client",
                    httpx.AsyncClient(
                        transport=transport,
                        base_url="http://perdura.test",
                        headers={"Authorization": f"Bearer {http_app_token(app)}"},
                    ),
                ) as dashboard:
                    profile = await _await_setup_test_stage(
                        "read_committed_profile",
                        dashboard.get(
                            f"/ui-api/v1/contexts/{started.context_id}/plugins/weixin/config"
                        ),
                    )
                assert profile.status_code == 200, profile.text
                profiles = profile.json()["config"]["local_values"]["profiles"]
                assert {item["name"] for item in profiles} == {"main"}
                await _await_setup_test_stage(
                    "activation_started", activation_started.wait()
                )
                await _await_setup_test_stage("replay_started", replay_started.wait())
                await _await_setup_test_stage(
                    "activations_finished", activations_finished.wait()
                )
                assert len(connected_adapters) == 1
                try:
                    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        closed = await client.workspaces.archive(
                            PublicContextId(started.context_id),
                            PublicWorkspaceArchiveRequest(
                                expected_revision=committed.record.revision
                            ),
                            wait_for_archived=True,
                            idempotency_key=IdempotencyKey(
                                "context:close-approval-free-native-context-im-setup"
                            ),
                        )
                except TimeoutError as error:
                    closing_state = state.services.runtime.resident_state(
                        ContextId(started.context_id)
                    )
                    raise AssertionError(
                        "Context close did not finish after the approval-free setup "
                        "lifecycle settled; "
                        f"{describe_context_progress(closing_state)} "
                        f"context_lifecycle={closing_state.record.lifecycle.value}"
                    ) from error
                assert isinstance(closed, Success), closed


@pytest.mark.anyio
async def test_refresh_admits_new_lifecycle_preserves_peers_and_replays_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, controlled_qr_login: _LoginSignals
) -> None:
    store_root = tmp_path / "refresh-peer-receipt-native-context-im-setup"
    continuations: list[
        tuple[_IM_SETUP_CONTINUATION_WRITER, _IM_SETUP_CONTINUATION_ARGUMENTS]
    ] = []
    original_write = SetupPluginConfigs.write

    _hold_weixin_poll(monkeypatch)

    async def capture_write(
        plugin_configs,
        plugin_name,
        values,
        idempotency_key,
        *,
        owner,
        lifecycle_operation_id=None,
        session_id=None,
        continuation_deadline_at=None,
        authenticated_profile=None,
        operator_admission=None,
    ):
        if lifecycle_operation_id is not None:
            writer = plugin_configs.context_continuation
            assert writer is not None
            assert session_id is not None
            replay_args = (
                ContextId(owner.owner_id),
                lifecycle_operation_id,
                session_id,
                plugin_name,
                validate_json_object_projection(
                    values, location="IM setup continuation replay arguments"
                ),
                continuation_deadline_at,
                authenticated_profile,
            )
            continuations.append((writer, replay_args))
        await original_write(
            plugin_configs,
            plugin_name,
            values,
            idempotency_key,
            owner=owner,
            lifecycle_operation_id=lifecycle_operation_id,
            session_id=session_id,
            continuation_deadline_at=continuation_deadline_at,
            authenticated_profile=authenticated_profile,
            operator_admission=operator_admission,
        )

    monkeypatch.setattr(SetupPluginConfigs, "write", capture_write)
    async with scripted_inference(
        store_root, monkeypatch, (_BEGIN_SETUP,)
    ) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                started, pending = await _start_pending_native_setup(
                    client,
                    state,
                    controlled_qr_login,
                    task="Refresh an expired Weixin setup and preserve another profile.",
                    idempotency_key="run:refresh-peer-receipt-native-context-im-setup",
                )
                initial_execution_id = await _wait_for_initial_execution(state, started)
                run_id = initial_execution_id
                first_lifecycle = _lifecycle_operation(pending)
                session_id = str(first_lifecycle.request.arguments["session_id"])
                config_path = (
                    f"/ui-api/v1/contexts/{started.context_id}/plugins/weixin/config"
                )

                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    config_response = await dashboard.get(config_path)
                    assert config_response.status_code == 200, config_response.text
                    peer_patch = await dashboard.patch(
                        config_path,
                        headers={
                            "Idempotency-Key": "config:add-weixin-peer-for-refresh"
                        },
                        json={
                            "expected_revision": config_response.json()["revision"],
                            "values": {
                                "profiles": [
                                    {
                                        "enabled": True,
                                        "name": "peer",
                                        "fields": {
                                            "account_id": "weixin-peer-account",
                                            "token": "weixin-peer-secret",
                                            "base_url": "https://weixin.example.test/api",
                                        },
                                    }
                                ]
                            },
                        },
                    )
                    assert peer_patch.status_code == 200, peer_patch.text

                    controlled_qr_login.credentials_ready.set()
                    await asyncio.wait_for(
                        controlled_qr_login.provider_expired.wait(),
                        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    )
                    expired = await wait_for_context_state(
                        state,
                        context_id=started.context_id,
                        predicate=lambda observed: (
                            len(_lifecycle_operations(observed)) == 1
                            and _lifecycle_operations(observed)[0].phase
                            is OperationPhase.SETTLED
                        ),
                        what="the first IM setup lifecycle to expire",
                        run_id=run_id,
                    )
                    first_lifecycle = _lifecycle_operations(expired)[0]
                    assert first_lifecycle.outcome is OperationOutcome.TIMED_OUT

                    controlled_qr_login.credentials_ready.clear()
                    controlled_qr_login.started.clear()
                    inference.enqueue_response(_REFRESH_SETUP)
                    wake = await client.channels.send_message(
                        PublicContextId(started.context_id),
                        ChannelId(started.channel_id),
                        MessageRequest(message="Refresh the expired setup session."),
                        idempotency_key=IdempotencyKey(
                            "message:refresh-expired-native-im-setup"
                        ),
                    )
                    assert isinstance(wake, Success), wake
                    await asyncio.wait_for(
                        controlled_qr_login.started.wait(),
                        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    )
                    refreshed = await wait_for_context_state(
                        state,
                        context_id=started.context_id,
                        predicate=lambda observed: (
                            len(_lifecycle_operations(observed)) == 2
                            and _lifecycle_operations(observed)[1].phase
                            is OperationPhase.EXECUTING
                            and len(observed.runs) >= 2
                            and observed.runs[-1].phase is RunPhase.WAITING
                        ),
                        what="a new lifecycle admitted from the refresh source Step",
                        run_id=run_id,
                    )
                    first_lifecycle, refresh_lifecycle = _lifecycle_operations(
                        refreshed
                    )
                    refresh_source = refreshed.operations.require(
                        OperationId(
                            refresh_lifecycle.request.arguments["source_operation_id"]
                        )
                    )
                    assert refresh_lifecycle.run_id != run_id
                    assert refresh_source.request.name == SyscallName(
                        "im.setup.refresh"
                    )
                    assert (
                        refresh_lifecycle.request.arguments["session_id"] == session_id
                    )
                    assert (
                        refresh_lifecycle.operation_id != first_lifecycle.operation_id
                    )
                    assert first_lifecycle.outcome is OperationOutcome.TIMED_OUT
                    assert refreshed.run(run_id).attempt == 1
                    assert controlled_qr_login.start_count == 2
                    refresh_approval_messages = await client.channels.list_messages(
                        PublicContextId(started.context_id),
                        ChannelId(started.channel_id),
                        kind=ChannelMessageDataKind.INTERACTION_REQUEST.value,
                    )
                    assert isinstance(refresh_approval_messages, Success), (
                        refresh_approval_messages
                    )
                    assert [
                        message.message_id
                        for message in refresh_approval_messages.unwrap().messages
                        if isinstance(
                            message.data, AddressableChannelInteractionRequestData
                        )
                        and message.data.request.intent is InteractionIntent.APPROVAL
                    ] == []

                    inference.enqueue_response(
                        execute_python_turn(
                            "Read the refreshed setup session's final state.",
                            "refresh_final = await refresh_settlement\n"
                            "refresh_report = {'status': refresh_final['status']}\n"
                            + written_report_return("refresh_report"),
                        )
                    )
                    controlled_qr_login.credentials = WeixinQRCredentials(
                        account_id="weixin-account-refreshed",
                        token="refreshed-weixin-secret",
                        base_url="https://weixin.example.test/api",
                        user_id="weixin-user-refreshed",
                    )
                    controlled_qr_login.credentials_ready.set()
                    committed = await wait_for_context_state(
                        state,
                        context_id=started.context_id,
                        predicate=lambda observed: (
                            len(_lifecycle_operations(observed)) == 2
                            and _lifecycle_operations(observed)[1].phase
                            is OperationPhase.SETTLED
                        ),
                        what="the refreshed lifecycle to commit its profile",
                        run_id=run_id,
                    )
                    first_lifecycle, final_lifecycle = _lifecycle_operations(committed)
                    assert first_lifecycle.outcome is OperationOutcome.TIMED_OUT
                    assert final_lifecycle.outcome is OperationOutcome.SUCCEEDED
                    assert final_lifecycle.terminal_message_id is not None
                    await wait_for_context_state(
                        state,
                        context_id=started.context_id,
                        predicate=lambda observed: run_outcome(observed).status
                        is not RunOutcomeStatus.PENDING,
                        what="the refreshed settlement Handle to be read",
                    )
                    refresh_report = await read_written_json_object(
                        store_root,
                        ContextId(started.context_id),
                        context="refreshed setup settlement report",
                    )
                    assert refresh_report["status"] == "completed"
                    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        while True:
                            setup_status_response = await dashboard.get(
                                "/ui-api/v1/plugins/weixin/im/sessions/"
                                f"{final_lifecycle.request.arguments['session_id']}"
                            )
                            assert setup_status_response.status_code == 200, (
                                setup_status_response.text
                            )
                            setup_status = setup_status_response.json()
                            if setup_status["state"] in {
                                "completed",
                                "expired",
                                "failed",
                                "cancelled",
                            }:
                                break
                            await asyncio.sleep(0.05)
                    final_config = await dashboard.get(config_path)
                    assert final_config.status_code == 200, final_config.text
                    profiles = final_config.json()["config"]["local_values"]["profiles"]
                    assert setup_status["state"] == "completed", (
                        f"{setup_status['message']}; "
                        f"profile_names={[profile['name'] for profile in profiles]!r}; "
                        f"continuations={len(continuations)}"
                    )
                    assert len(continuations) == 1
                    profiles_by_name = {
                        profile["name"]: profile for profile in profiles
                    }
                    assert set(profiles_by_name) == {"main", "peer"}
                    assert profiles_by_name["peer"]["fields"]["account_id"] == (
                        "weixin-peer-account"
                    )
                    assert (
                        profiles_by_name["peer"]["secret_refs"]["token"]["name"]
                        == "plugin.weixin.context.peer.token"
                    )
                    assert profiles_by_name["main"]["fields"]["account_id"] == (
                        "weixin-account-refreshed"
                    )

                before = state.services.runtime.resident_state(
                    ContextId(started.context_id)
                )
                continuation_writer, replay_args = continuations[0]
                assert isinstance(
                    getattr(continuation_writer, "__self__", None),
                    ContextPluginUseCases,
                )
                await continuation_writer(*replay_args)
                after = state.services.runtime.resident_state(
                    ContextId(started.context_id)
                )
                replayed = next(
                    operation
                    for operation in _lifecycle_operations(after)
                    if operation.operation_id == refresh_lifecycle.operation_id
                )
                assert after.log_position == before.log_position
                assert after.record.revision == before.record.revision
                assert (
                    after.record.declarations.secret_bindings
                    == before.record.declarations.secret_bindings
                )
                assert (
                    replayed.terminal_message_id == final_lifecycle.terminal_message_id
                )
                assert len(_lifecycle_operations(after)) == 2
                stale_callback_args = (
                    replay_args[0],
                    first_lifecycle.operation_id,
                    session_id,
                    *replay_args[3:],
                )
                with pytest.raises(ContextAccessDenied) as stale_refusal:
                    await continuation_writer(*stale_callback_args)
                assert type(stale_refusal.value) is ContextAccessDenied
                after_stale_callback = state.services.runtime.resident_state(
                    ContextId(started.context_id)
                )
                assert after_stale_callback.log_position == after.log_position
                assert after_stale_callback.record.revision == after.record.revision
                assert (
                    after_stale_callback.record.declarations.secret_bindings
                    == after.record.declarations.secret_bindings
                )
                assert len(_lifecycle_operations(after_stale_callback)) == 2
                # A completed workspace can be reclaimed before the authority probe.
                inference.enqueue_response(_HOLD_FOREIGN_CONTEXT)
                foreign_context = await _create_native_setup_context(
                    client,
                    task="Wait in a separate Context used for authority verification.",
                    idempotency_key="run:foreign-context-for-im-setup-check",
                )
                foreign_execution_id = await _wait_for_initial_execution(
                    state, foreign_context
                )
                foreign_state = await wait_for_context_state(
                    state,
                    context_id=foreign_context.context_id,
                    predicate=lambda observed: (
                        observed.run(foreign_execution_id).phase is RunPhase.WAITING
                    ),
                    what="the separate Context to suspend without completing its goal",
                    run_id=foreign_execution_id,
                )
                await inference.await_script_consumed()
                assert ContextId(foreign_context.context_id) != ContextId(
                    started.context_id
                )
                assert foreign_state.record.context_id == ContextId(
                    foreign_context.context_id
                )
                assert foreign_state.record.lifecycle is ContextLifecycle.OPEN
                assert run_outcome(foreign_state).status is RunOutcomeStatus.PENDING
                foreign_context_args = (
                    ContextId(foreign_context.context_id),
                    *replay_args[1:],
                )
                with pytest.raises(ContextAccessDenied) as foreign_refusal:
                    await continuation_writer(*foreign_context_args)
                assert type(foreign_refusal.value) is ContextAccessDenied
                closed = await client.workspaces.archive(
                    PublicContextId(started.context_id),
                    PublicWorkspaceArchiveRequest(
                        expected_revision=after.record.revision
                    ),
                    wait_for_archived=True,
                    idempotency_key=IdempotencyKey(
                        "context:close-refresh-peer-receipt-native-im-setup"
                    ),
                )
                assert isinstance(closed, Success), closed
                assert closed.unwrap().lifecycle.value == "closed"


@pytest.mark.anyio
async def test_closed_native_context_setup_cannot_commit_after_provider_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, controlled_qr_login: _LoginSignals
) -> None:
    store_root = tmp_path / "cancelled-native-context-im-setup-instance"
    async with scripted_inference(store_root, monkeypatch, (_BEGIN_SETUP,)):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                started_result = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="Set up my Weixin account, then cancel this Run.",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                            sandbox=SandboxMode.WORKSPACE_WRITE,
                        ),
                    ),
                    idempotency_key=IdempotencyKey(
                        "run:cancel-native-context-im-setup"
                    ),
                )
                assert isinstance(started_result, Success), started_result
                started = started_result.unwrap()
                initial_execution_id = await _wait_for_initial_execution(state, started)
                context_id = ContextId(started.context_id)
                run_id = initial_execution_id
                try:
                    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await controlled_qr_login.waiting_for_confirmation.wait()
                except TimeoutError as error:
                    snapshot = state.services.runtime.resident_state(context_id)
                    raise AssertionError(
                        "controlled QR provider did not reach its confirmation wait "
                        f"within {RUNTIME_OBSERVATION_BUDGET_SECONDS}s; "
                        f"{describe_context_progress(snapshot)}"
                    ) from error

                try:
                    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        snapshot = await wait_for_context_state(
                            state,
                            context_id=str(context_id),
                            predicate=lambda observed: (
                                observed.run(run_id).phase is RunPhase.WAITING
                                and (
                                    lifecycle := _lifecycle_operation_or_none(observed)
                                )
                                is not None
                                and _source_step_has_ended(observed, lifecycle)
                            ),
                            what=(
                                "the setup source Step to end while its Run waits "
                                "for provider confirmation"
                            ),
                            run_id=run_id,
                        )
                except TimeoutError as error:
                    snapshot = state.services.runtime.resident_state(context_id)
                    raise AssertionError(
                        "setup source Step did not end with the Run waiting within "
                        f"{RUNTIME_OBSERVATION_BUDGET_SECONDS}s; "
                        f"{describe_context_progress(snapshot)}"
                    ) from error

                lifecycle = _lifecycle_operation(snapshot)
                assert lifecycle.phase is OperationPhase.EXECUTING
                assert _context_secret_binding(snapshot, _SETUP_SECRET_NAME) is None
                assert not controlled_qr_login.credentials_ready.is_set()

                cancellation = await client.workspaces.archive(
                    PublicContextId(started.context_id),
                    PublicWorkspaceArchiveRequest(
                        expected_revision=state.services.runtime.resident_state(
                            ContextId(started.context_id)
                        ).record.revision
                    ),
                    wait_for_archived=True,
                    idempotency_key=IdempotencyKey("cancel:native-context-im-setup"),
                )
                assert isinstance(cancellation, Success), cancellation

                controlled_qr_login.credentials = WeixinQRCredentials(
                    account_id="weixin-account-cancelled",
                    token="cancelled-weixin-secret",
                    base_url="https://weixin.example.test/api",
                    user_id="weixin-user-cancelled",
                )
                controlled_qr_login.credentials_ready.set()

                try:
                    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        settled = await wait_for_context_state(
                            state,
                            context_id=str(context_id),
                            predicate=lambda observed: (
                                observed.record.lifecycle is ContextLifecycle.CLOSED
                                and (
                                    final_operation := _lifecycle_operation_or_none(
                                        observed
                                    )
                                )
                                is not None
                                and final_operation.phase is OperationPhase.SETTLED
                            ),
                            what=(
                                "the closed Context and its setup lifecycle to reach "
                                "terminal outcomes"
                            ),
                            run_id=run_id,
                        )
                except TimeoutError as error:
                    snapshot = state.services.runtime.resident_state(context_id)
                    raise AssertionError(
                        "closed Context or setup lifecycle did not settle within "
                        f"{RUNTIME_OBSERVATION_BUDGET_SECONDS}s; "
                        f"{describe_context_progress(snapshot)}"
                    ) from error

                final_lifecycle = _lifecycle_operation(settled)
                assert final_lifecycle.outcome in {
                    OperationOutcome.CANCELLED,
                    OperationOutcome.OUTCOME_UNKNOWN,
                }, f"lifecycle outcome={final_lifecycle.outcome!r}"
                assert controlled_qr_login.started.is_set()
                assert controlled_qr_login.credentials_ready.is_set()
                assert _context_secret_binding(settled, _SETUP_SECRET_NAME) is None
                stored_weixin_config = next(
                    (
                        item
                        for item in settled.record.declarations.plugin_configurations
                        if str(item.name) == "weixin"
                    ),
                    None,
                )
                assert (
                    stored_weixin_config is None
                    or stored_weixin_config.config.values.get("profiles", []) == []
                ), f"stored Weixin config={stored_weixin_config!r}"


@pytest.mark.anyio
async def test_native_context_setup_close_and_commit_race_is_serialized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, controlled_qr_login: _LoginSignals
) -> None:
    store_root = tmp_path / "raced-native-context-im-setup"
    async with scripted_inference(store_root, monkeypatch, (_BEGIN_SETUP,)):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                started, pending = await _start_pending_native_setup(
                    client,
                    state,
                    controlled_qr_login,
                    task="Race Context cancellation against provider completion.",
                    idempotency_key="run:race-native-context-im-setup",
                )
                initial_execution_id = await _wait_for_initial_execution(state, started)
                run_id = initial_execution_id
                assert _lifecycle_operation(pending).phase is OperationPhase.EXECUTING
                assert _context_secret_binding(pending, _SETUP_SECRET_NAME) is None

                release = asyncio.Event()

                async def close_context():
                    await release.wait()
                    return await client.workspaces.archive(
                        PublicContextId(started.context_id),
                        PublicWorkspaceArchiveRequest(
                            expected_revision=state.services.runtime.resident_state(
                                ContextId(started.context_id)
                            ).record.revision
                        ),
                        wait_for_archived=True,
                        idempotency_key=IdempotencyKey(
                            "cancel:raced-native-context-im-setup"
                        ),
                    )

                async def return_credentials() -> None:
                    await release.wait()
                    controlled_qr_login.credentials = WeixinQRCredentials(
                        account_id="weixin-account-raced",
                        token="raced-weixin-secret",
                        base_url="https://weixin.example.test/api",
                        user_id="weixin-user-raced",
                    )
                    controlled_qr_login.credentials_ready.set()

                cancellation = asyncio.create_task(close_context())
                provider = asyncio.create_task(return_credentials())
                release.set()
                response, _ = await asyncio.gather(cancellation, provider)
                close_was_stale = isinstance(response, Failure)
                if close_was_stale:
                    error = response.failure()
                    assert isinstance(error, RemoteProblem), error
                    assert error.code is RemoteProblemKind.CONFLICT, error
                else:
                    assert isinstance(response, Success), response

                terminal = await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda observed: (
                        (lifecycle := _lifecycle_operation_or_none(observed))
                        is not None
                        and lifecycle.phase is OperationPhase.SETTLED
                    ),
                    what="the cancellation and provider completion race to settle",
                    run_id=run_id,
                )
                lifecycle = _lifecycle_operation(terminal)
                if close_was_stale:
                    assert terminal.record.lifecycle is ContextLifecycle.OPEN
                    assert lifecycle.outcome is OperationOutcome.SUCCEEDED
                else:
                    assert terminal.record.lifecycle is ContextLifecycle.CLOSED
                assert lifecycle.outcome in {
                    OperationOutcome.SUCCEEDED,
                    OperationOutcome.CANCELLED,
                    OperationOutcome.OUTCOME_UNKNOWN,
                }, f"unexpected raced lifecycle outcome={lifecycle.outcome!r}"
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    config_response = await dashboard.get(
                        f"/ui-api/v1/contexts/{started.context_id}/plugins/weixin/config"
                    )
                assert config_response.status_code == 200, config_response.text
                profiles = config_response.json()["config"]["local_values"].get(
                    "profiles", []
                )
                secret_binding = _context_secret_binding(terminal, _SETUP_SECRET_NAME)
                if lifecycle.outcome is OperationOutcome.SUCCEEDED:
                    assert len(profiles) == 1
                    assert profiles[0]["name"] == "main"
                    assert secret_binding is not None
                else:
                    assert profiles == []
                    assert secret_binding is None


@pytest.mark.anyio
async def test_native_context_setup_refuses_instance_scope_before_provider_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, controlled_qr_login: _LoginSignals
) -> None:
    store_root = tmp_path / "refused-instance-im-setup-instance"
    async with scripted_inference(
        store_root, monkeypatch, (_REFUSE_INSTANCE_SETUP,)
    ) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                started_result = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="Try to set up an Instance-owned Weixin profile.",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                            sandbox=SandboxMode.WORKSPACE_WRITE,
                        ),
                    ),
                    idempotency_key=IdempotencyKey(
                        "run:im-setup-refuse-instance-scope"
                    ),
                )
                assert isinstance(started_result, Success), started_result
                started = started_result.unwrap()
                initial_execution_id = await _wait_for_initial_execution(state, started)
                snapshot = await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda observed: observed.run(initial_execution_id).phase
                    in SETTLED_RUN_PHASES,
                    what="the Run to report refusal of Instance-owned IM setup",
                    run_id=initial_execution_id,
                )
                await inference.await_script_consumed()

                report = await read_written_json_object(
                    store_root,
                    ContextId(started.context_id),
                    context="refused Instance IM setup",
                )
                assert report["category"] == "policy"
                assert report["code"] == "scope_write_beyond_identity"
                assert report["summary"].startswith(
                    "scope_write_beyond_identity: operation='comms.setup.begin' "
                    "scope='instance'"
                )
                assert not controlled_qr_login.started.is_set()
                assert _lifecycle_operation_or_none(snapshot) is None

                assert _context_secret_binding(snapshot, _SETUP_SECRET_NAME) is None


@pytest.mark.anyio
async def test_context_close_releases_pending_setup_before_late_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, controlled_qr_login: _LoginSignals
) -> None:
    store_root = tmp_path / "closed-context-native-im-setup"
    async with scripted_inference(store_root, monkeypatch, (_BEGIN_SETUP,)):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                started, snapshot = await _start_pending_native_setup(
                    client,
                    state,
                    controlled_qr_login,
                    task="Set up my Weixin account, then close this Context.",
                    idempotency_key="run:close-context-native-im-setup",
                )
                initial_execution_id = await _wait_for_initial_execution(state, started)
                run_id = initial_execution_id
                assert _lifecycle_operation(snapshot).phase is OperationPhase.EXECUTING

                closed = await client.workspaces.archive(
                    PublicContextId(started.context_id),
                    PublicWorkspaceArchiveRequest(
                        expected_revision=snapshot.record.revision
                    ),
                    wait_for_archived=True,
                    idempotency_key=IdempotencyKey("context:close-native-im-setup"),
                )
                assert isinstance(closed, Success), closed
                assert closed.unwrap().lifecycle.value == "closed"

                controlled_qr_login.credentials = WeixinQRCredentials(
                    account_id="weixin-account-closed",
                    token="closed-weixin-secret",
                    base_url="https://weixin.example.test/api",
                    user_id="weixin-user-closed",
                )
                controlled_qr_login.credentials_ready.set()
                settled = await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda observed: (
                        observed.record.lifecycle is ContextLifecycle.CLOSED
                        and observed.record.lifecycle is ContextLifecycle.CLOSED
                        and (lifecycle := _lifecycle_operation_or_none(observed))
                        is not None
                        and lifecycle.phase is OperationPhase.SETTLED
                    ),
                    what="Context release to settle the setup lifecycle",
                    run_id=run_id,
                )
                assert _lifecycle_operation(settled).outcome in {
                    OperationOutcome.CANCELLED,
                    OperationOutcome.OUTCOME_UNKNOWN,
                }
                assert controlled_qr_login.started.is_set()
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    await _assert_context_profile_was_not_saved(
                        dashboard, started.context_id, settled
                    )


@pytest.mark.anyio
async def test_provider_expiry_settles_native_context_setup_as_timed_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, controlled_qr_login: _LoginSignals
) -> None:
    store_root = tmp_path / "expired-native-context-im-setup"
    async with scripted_inference(store_root, monkeypatch, (_BEGIN_SETUP,)):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                started, snapshot = await _start_pending_native_setup(
                    client,
                    state,
                    controlled_qr_login,
                    task="Set up my Weixin account after its QR expires.",
                    idempotency_key="run:expire-native-context-im-setup",
                )
                initial_execution_id = await _wait_for_initial_execution(state, started)
                run_id = initial_execution_id
                assert _lifecycle_operation(snapshot).phase is OperationPhase.EXECUTING

                # A provider expiry is a terminal session state, while expiry of
                # Perdura's round bound would cancel the session instead.
                controlled_qr_login.credentials_ready.set()
                assert controlled_qr_login.credentials is None
                try:
                    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await controlled_qr_login.provider_expired.wait()
                        settled = await wait_for_context_state(
                            state,
                            context_id=started.context_id,
                            predicate=lambda observed: (
                                (lifecycle := _lifecycle_operation_or_none(observed))
                                is not None
                                and lifecycle.phase is OperationPhase.SETTLED
                            ),
                            what="provider QR expiry to settle the setup lifecycle",
                            run_id=run_id,
                        )
                except TimeoutError as error:
                    current = state.services.runtime.resident_state(
                        ContextId(started.context_id)
                    )
                    raise AssertionError(
                        "provider expiry did not settle the setup lifecycle within "
                        f"{RUNTIME_OBSERVATION_BUDGET_SECONDS}s; "
                        f"{describe_context_progress(current)}"
                    ) from error

                lifecycle = _lifecycle_operation(settled)
                assert lifecycle.outcome is OperationOutcome.TIMED_OUT
                assert lifecycle.error is not None
                assert str(lifecycle.error.code) == "im_setup_lifecycle_timed_out"
                assert controlled_qr_login.started.is_set()
                assert controlled_qr_login.provider_expired.is_set()
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    await _assert_context_profile_was_not_saved(
                        dashboard, started.context_id, settled
                    )


@pytest.mark.anyio
async def test_restart_ends_a_pending_native_context_setup_with_its_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "restarted-native-context-im-setup"
    async with scripted_inference(store_root, monkeypatch, (_BEGIN_SETUP,)):
        evidence = await kill_host_at_cut(
            _leave_native_setup_pending_in_host_process, store_root, "pending-setup"
        )
        (context_id_text,) = evidence.decode().splitlines()

        restarted_app = create_test_http_app(store_root)
        async with restarted_app.router.lifespan_context(restarted_app):
            restarted_state = host_server_state(restarted_app)
            restarted_transport = httpx.ASGITransport(app=restarted_app)
            run_id = None
            async with httpx.AsyncClient(
                transport=restarted_transport,
                base_url="http://perdura.test",
                headers={"Authorization": f"Bearer {http_app_token(restarted_app)}"},
            ) as dashboard:
                response = await dashboard.get(f"/ui-api/v1/contexts/{context_id_text}")
                assert response.status_code == 200, response.text
                imported = DashboardContextDetailView.model_validate_json(
                    response.content
                )
                assert str(imported.context_id) == context_id_text
            try:
                async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    recovered = await wait_for_context_state(
                        restarted_state,
                        context_id=context_id_text,
                        predicate=lambda observed: (
                            (lifecycle := _lifecycle_operation_or_none(observed))
                            is not None
                            and lifecycle.phase is OperationPhase.SETTLED
                        ),
                        what="startup recovery to settle the pending setup lifecycle",
                        run_id=run_id,
                    )
            except TimeoutError as error:
                current = restarted_state.services.runtime.resident_state(
                    ContextId(context_id_text)
                )
                raise AssertionError(
                    "Host restart did not settle the pending setup lifecycle within "
                    f"{RUNTIME_OBSERVATION_BUDGET_SECONDS}s; "
                    f"{describe_context_progress(current)}"
                ) from error

            lifecycle = _lifecycle_operation(recovered)
            # The account was never saved, so the next start ends the setup
            # with the restart as its cause, to be set up again.
            assert lifecycle.outcome is OperationOutcome.FAILED, lifecycle.error
            assert lifecycle.error is not None
            assert str(lifecycle.error.code) == "im_setup_host_restarted"
            assert lifecycle.phase is OperationPhase.SETTLED
            async with httpx.AsyncClient(
                transport=restarted_transport,
                base_url="http://perdura.test",
                headers={"Authorization": f"Bearer {http_app_token(restarted_app)}"},
            ) as dashboard:
                await _assert_context_profile_was_not_saved(
                    dashboard, context_id_text, recovered
                )


async def _rebind_provider(dashboard: httpx.AsyncClient, context_id: str) -> JsonObject:
    initial = await _read_context_plugin_listing(dashboard, context_id)
    initial_binding = next(
        item.binding
        for item in initial.bindings
        if str(item.name) == "weixin" and item.binding is not None
    )
    disabled_response = await dashboard.patch(
        f"/ui-api/v1/contexts/{context_id}/plugins/weixin/binding",
        headers={"Idempotency-Key": "context:disable-weixin-setup"},
        json=ContextPluginBindingRequest(
            expected_revision=initial.revision,
            decision=ContextPluginBindingDecision.DISABLE,
        ).model_dump(mode="json"),
    )
    assert disabled_response.status_code == 200, disabled_response.text
    disabled = DashboardContextPluginListView.model_validate(disabled_response.json())
    rebound_response = await dashboard.patch(
        f"/ui-api/v1/contexts/{context_id}/plugins/weixin/binding",
        headers={"Idempotency-Key": "context:rebind-weixin-setup"},
        json=ContextPluginBindingRequest(
            expected_revision=disabled.revision,
            decision=ContextPluginBindingDecision.BIND,
            version=initial_binding.version,
        ).model_dump(mode="json"),
    )
    assert rebound_response.status_code == 200, rebound_response.text
    rebound = DashboardContextPluginListView.model_validate(rebound_response.json())
    rebound_binding = next(
        item.binding
        for item in rebound.bindings
        if str(item.name) == "weixin" and item.binding is not None
    )
    return {
        "same_version": rebound_binding.version == initial_binding.version,
        "same_digest": rebound_binding.content_digest == initial_binding.content_digest,
        "new_binding_message": rebound_binding.binding_message_id
        != initial_binding.binding_message_id,
    }


async def _replace_setup_resource_level(
    dashboard: httpx.AsyncClient, context_id: str, level: PermissionLevel
) -> JsonObject:
    current = await _read_context_permissions(dashboard, context_id)
    selected = im_setup_permission(
        LOCAL_INSTANCE_ID, ContextId(context_id), platform="weixin", name="main"
    )
    rules = [
        rule.model_dump(mode="json", include={"object", "level", "lifetime"})
        for rule in current.local_permissions.rules
        if rule.object != selected.object
    ]
    rules.append(
        {
            "object": selected.object.model_dump(mode="json"),
            "level": level.value,
            "lifetime": PermissionRuleLifetime.CONTINUING.value,
        }
    )
    changed = PermissionRulesDraft.model_validate({"rules": rules})
    response = await dashboard.patch(
        f"/ui-api/v1/contexts/{context_id}/permissions",
        headers={"Idempotency-Key": f"context:setup-resource-{level.value}"},
        json={
            "expected_revision": current.revision,
            "permissions": changed.model_dump(mode="json"),
        },
    )
    assert response.status_code == 200, response.text
    return {}


async def _change_permission_basis(
    dashboard: httpx.AsyncClient, context_id: str
) -> JsonObject:
    return await _replace_setup_resource_level(
        dashboard, context_id, PermissionLevel.READ
    )


async def _deny_pending_setup_resource(
    dashboard: httpx.AsyncClient, context_id: str
) -> JsonObject:
    return await _replace_setup_resource_level(
        dashboard, context_id, PermissionLevel.NONE
    )


async def _remove_provider_binding(
    dashboard: httpx.AsyncClient, context_id: str
) -> JsonObject:
    current = await _read_context_plugin_listing(dashboard, context_id)
    disabled_response = await dashboard.patch(
        f"/ui-api/v1/contexts/{context_id}/plugins/weixin/binding",
        headers={"Idempotency-Key": "context:disable-pending-weixin-setup"},
        json=ContextPluginBindingRequest(
            expected_revision=current.revision,
            decision=ContextPluginBindingDecision.DISABLE,
        ).model_dump(mode="json"),
    )
    assert disabled_response.status_code == 200, disabled_response.text
    disabled = DashboardContextPluginListView.model_validate(disabled_response.json())
    binding = next(
        item.binding for item in disabled.bindings if str(item.name) == "weixin"
    )
    return {"binding_removed": binding is None}


# Each revocation changes its own Context while that Context's setup is
# pending; the four Contexts share one Host and run one after another. The
# removed-provider binding runs last.
_REVOCATIONS: dict[str, Callable[[httpx.AsyncClient, str], Awaitable[JsonObject]]] = {
    "rebind": _rebind_provider,
    "permission-basis": _change_permission_basis,
    "resource-none": _deny_pending_setup_resource,
    "removed-binding": _remove_provider_binding,
}


async def _revocations_observation(
    root: Path, monkeypatch: pytest.MonkeyPatch, signals: _LoginSignals
) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    observation: JsonObject = {}
    async with scripted_inference(
        store_root, monkeypatch, (_BEGIN_SETUP,) * len(_REVOCATIONS)
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with (
                Client.connect(
                    "http://perdura.test",
                    transport=transport,
                    token=http_app_token(app),
                ) as client,
                httpx.AsyncClient(
                    transport=transport,
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard,
            ):
                for scenario, revoke in _REVOCATIONS.items():
                    signals.started.clear()
                    signals.waiting_for_confirmation.clear()
                    signals.credentials_ready.clear()
                    signals.credentials = None
                    started, _pending = await _start_pending_native_setup(
                        client,
                        state,
                        signals,
                        task=f"Set up my Weixin account while its {scenario} changes.",
                        idempotency_key=f"run:{scenario}-native-im-setup",
                    )
                    initial_execution_id = await _wait_for_initial_execution(
                        state, started
                    )
                    run_id = initial_execution_id
                    revoked = await revoke(dashboard, started.context_id)
                    signals.credentials = WeixinQRCredentials(
                        account_id=f"weixin-account-{scenario}",
                        token=f"{scenario}-weixin-secret",
                        base_url="https://weixin.example.test/api",
                        user_id=f"weixin-user-{scenario}",
                    )
                    signals.credentials_ready.set()
                    settled = await wait_for_context_state(
                        state,
                        context_id=started.context_id,
                        predicate=lambda observed: (
                            (lifecycle := _lifecycle_operation_or_none(observed))
                            is not None
                            and lifecycle.phase is OperationPhase.SETTLED
                        ),
                        what=f"the {scenario} revocation to settle the setup lifecycle",
                        run_id=run_id,
                    )
                    lifecycle = _lifecycle_operation(settled)
                    stored_weixin_config = next(
                        (
                            item
                            for item in settled.record.declarations.plugin_configurations
                            if str(item.name) == "weixin"
                        ),
                        None,
                    )
                    facets: JsonObject = {
                        **revoked,
                        "outcome": lifecycle.outcome.value,
                        "error_code": (
                            None
                            if lifecycle.error is None
                            else str(lifecycle.error.code)
                        ),
                        "provider_started": signals.started.is_set(),
                        "credentials_released": signals.credentials_ready.is_set(),
                        "secret_bound": _context_secret_binding(
                            settled, _SETUP_SECRET_NAME
                        )
                        is not None,
                        "stored_profiles": (
                            []
                            if stored_weixin_config is None
                            else stored_weixin_config.config.values.get("profiles", [])
                        ),
                    }
                    if scenario != "removed-binding":
                        config_response = await dashboard.get(
                            f"/ui-api/v1/contexts/{started.context_id}/plugins/weixin/config"
                        )
                        assert config_response.status_code == 200, config_response.text
                        facets["profiles"] = config_response.json()["config"][
                            "local_values"
                        ].get("profiles", [])
                    observation[scenario] = facets
    return observation


async def _revocation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    signals: _LoginSignals,
    scenario: str,
) -> JsonObject:
    observation = await observed_once(
        module_temp_root,
        "pending-setup-revocations",
        lambda attempt_root: _revocations_observation(
            attempt_root, monkeypatch, signals
        ),
    )
    facets = observation[scenario]
    assert isinstance(facets, dict)
    return facets


def _assert_not_committed(facets: JsonObject) -> None:
    assert facets["outcome"] in {
        OperationOutcome.FAILED.value,
        OperationOutcome.CANCELLED.value,
    }
    assert facets["secret_bound"] is False


@pytest.mark.anyio
@pytest.mark.xdist_group("pending-setup-revocations")
async def test_same_bytes_provider_rebind_revokes_pending_setup_authority(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_qr_login: _LoginSignals,
) -> None:
    facets = await _revocation(
        module_temp_root, monkeypatch, controlled_qr_login, "rebind"
    )
    assert facets["same_version"] is True
    assert facets["same_digest"] is True
    assert facets["new_binding_message"] is True
    _assert_not_committed(facets)
    assert facets["profiles"] == []


@pytest.mark.anyio
@pytest.mark.xdist_group("pending-setup-revocations")
async def test_changed_permission_basis_prevents_pending_setup_commit(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_qr_login: _LoginSignals,
) -> None:
    facets = await _revocation(
        module_temp_root, monkeypatch, controlled_qr_login, "permission-basis"
    )
    _assert_not_committed(facets)
    assert facets["profiles"] == []


@pytest.mark.anyio
@pytest.mark.xdist_group("pending-setup-revocations")
async def test_current_setup_resource_none_prevents_pending_setup_commit(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_qr_login: _LoginSignals,
) -> None:
    facets = await _revocation(
        module_temp_root, monkeypatch, controlled_qr_login, "resource-none"
    )
    assert facets["outcome"] == OperationOutcome.FAILED.value
    assert facets["error_code"] == "im_setup_lifecycle_failed"
    assert facets["provider_started"] is True
    assert facets["credentials_released"] is True
    assert facets["secret_bound"] is False
    assert facets["profiles"] == []


@pytest.mark.anyio
@pytest.mark.xdist_group("pending-setup-revocations")
async def test_removed_provider_binding_prevents_pending_setup_commit(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_qr_login: _LoginSignals,
) -> None:
    facets = await _revocation(
        module_temp_root, monkeypatch, controlled_qr_login, "removed-binding"
    )
    assert facets["binding_removed"] is True
    _assert_not_committed(facets)
    assert facets["provider_started"] is True
    assert facets["stored_profiles"] == []


@pytest.mark.anyio
async def test_pending_setup_lifecycle_expires_without_a_settlement_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, controlled_qr_login: _LoginSignals
) -> None:
    timeout_calls: list[int | None] = []

    def short_timeout(expire_at: int | None, *, now: float) -> float:
        timeout_calls.append(expire_at)
        return 1.0

    monkeypatch.setattr(
        builtin_plugin_module("im", "setup_driver"),
        "settlement_round_timeout_seconds",
        short_timeout,
    )
    store_root = tmp_path / "deadline-native-im-setup"
    async with scripted_inference(store_root, monkeypatch, (_BEGIN_SETUP,)):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                started, pending = await _start_pending_native_setup(
                    client,
                    state,
                    controlled_qr_login,
                    task="Leave an IM setup pending without requesting settlement.",
                    idempotency_key="run:deadline-native-im-setup",
                )
                initial_execution_id = await _wait_for_initial_execution(state, started)
                run_id = initial_execution_id
                pending_lifecycle = _lifecycle_operation(pending)
                assert pending_lifecycle.phase in {
                    OperationPhase.EXECUTING,
                    OperationPhase.SETTLED,
                }
                assert not controlled_qr_login.credentials_ready.is_set()
                # Wait for the watcher's own call; the bound is the shared
                # observation backstop, not a latency budget.
                loop = asyncio.get_running_loop()
                backstop_at = loop.time() + RUNTIME_OBSERVATION_BUDGET_SECONDS
                while not timeout_calls and loop.time() < backstop_at:
                    await asyncio.sleep(0.01)
                assert timeout_calls, (
                    "the lifecycle watcher must establish its deadline after the "
                    "source Step returns, even without a settle Handle"
                )

                try:
                    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        expired = await wait_for_context_state(
                            state,
                            context_id=started.context_id,
                            predicate=lambda observed: (
                                (lifecycle := _lifecycle_operation_or_none(observed))
                                is not None
                                and lifecycle.phase is OperationPhase.SETTLED
                            ),
                            what="the provider-expiry-based setup lifecycle deadline",
                            run_id=run_id,
                        )
                except TimeoutError as error:
                    current = state.services.runtime.resident_state(
                        ContextId(started.context_id)
                    )
                    raise AssertionError(
                        "pending setup lifecycle ignored its provider deadline; "
                        f"{describe_context_progress(current)}"
                    ) from error

                lifecycle = _lifecycle_operation(expired)
                assert lifecycle.outcome is OperationOutcome.TIMED_OUT
                assert controlled_qr_login.started.is_set()
                assert not controlled_qr_login.credentials_ready.is_set()
                assert not any(
                    operation.request.name == SyscallName("im.setup.settle")
                    for operation in expired.operations.operations
                )
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    await _assert_context_profile_was_not_saved(
                        dashboard, started.context_id, expired
                    )


def _hold_weixin_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    post = httpx.AsyncClient.post

    async def held(client, url, *args, **kwargs):
        if str(url).endswith("/ilink/bot/getupdates"):
            await asyncio.Event().wait()
        return await post(client, url, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", held)
