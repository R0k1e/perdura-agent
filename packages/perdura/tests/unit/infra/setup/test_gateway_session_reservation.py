from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote

import anyio
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import (
    IMConnectivityLevel,
    IMConnectivityProof,
    IMEvent,
    IMInteractiveLoginEvent,
    IMInteractiveLoginEventKind,
    IMProviderSpec,
    IMSetupField,
    IMSetupSessionStartRequest,
    IMSetupSessionState,
)
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.contracts.dashboard.plugins import IMSetupRequest
from perdura.infra.setup.gateway_sessions import (
    GatewaySetupCoordinator,
    GatewaySetupSessionRegistry,
)
from perdura.primitive.identities import ContextId, OperationId
from returns.result import Failure, Success


class _Provider:
    def __init__(self) -> None:
        self.started: asyncio.Queue[bool] = asyncio.Queue()
        self.stopped: asyncio.Queue[bool] = asyncio.Queue()

    def spec(self) -> IMProviderSpec:
        return IMProviderSpec(
            platform="test_im",
            connect_tool_name="connect",
            connect_description="Connect the test IM provider.",
            connect_signature="()",
            delivery_policy=DeliveryPolicy(
                timeout_seconds=1,
                max_attempts=1,
                backoff_seconds=(),
            ),
            supported_owner_scopes=frozenset({OwnerScopeKind.INSTANCE}),
            run_setup_session=self.run_setup_session,
        )

    async def run_setup_session(
        self,
        name: str,
        fields: dict[str, object],
        instance_dir: str,
    ) -> AsyncIterator[IMInteractiveLoginEvent]:
        del name, instance_dir
        force_new_login = bool(fields.get("force_new_login", False))
        self.started.put_nowait(force_new_login)
        try:
            yield IMInteractiveLoginEvent(
                kind=IMInteractiveLoginEventKind.WAITING_FOR_SCAN,
                qr_content="https://example.test/scan",
            )
            await asyncio.Event().wait()
        finally:
            self.stopped.put_nowait(force_new_login)


class _Specs:
    def __init__(self, spec: IMProviderSpec) -> None:
        self._spec = spec

    def require_gateway_spec(self, platform: str) -> IMProviderSpec:
        if platform != self._spec.platform:
            raise ValueError(f"unknown platform={platform!r}")
        return self._spec

    def list_gateway_specs(self) -> tuple[IMProviderSpec, ...]:
        return (self._spec,)


class _Configuration:
    def __init__(self, instance_dir: Path) -> None:
        self.instance_dir = instance_dir


def _request() -> IMSetupSessionStartRequest:
    return IMSetupSessionStartRequest(
        platform="test_im",
        name="main",
        owner=IMProfileOwner.instance(),
    )


def _coordinator(
    tmp_path: Path,
) -> tuple[GatewaySetupCoordinator, GatewaySetupSessionRegistry, _Provider]:
    provider = _Provider()
    registry = GatewaySetupSessionRegistry()
    coordinator = GatewaySetupCoordinator(
        _Configuration(tmp_path),
        plugin_registry=_Specs(provider.spec()),
        session_registry=registry,
    )
    return coordinator, registry, provider


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_reserving_a_session_allocates_identity_without_provider_work(
    tmp_path: Path,
) -> None:
    coordinator, registry, provider = _coordinator(tmp_path)

    status = await coordinator.reserve_setup_session(_request())

    assert status.state is IMSetupSessionState.STARTING
    assert status.session_id
    assert not registry.setup_task_started(status.session_id)
    assert registry.get_lifecycle_operation_id(status.session_id) is None
    assert provider.started.empty()


@pytest.mark.anyio
async def test_explicit_start_binds_the_lifecycle_operation_before_provider_work(
    tmp_path: Path,
) -> None:
    coordinator, registry, provider = _coordinator(tmp_path)
    reserved = await coordinator.reserve_setup_session(_request())
    lifecycle_operation_id = OperationId("im-setup-lifecycle-1")

    status = await coordinator.start_setup_session(
        reserved.session_id,
        lifecycle_operation_id,
    )

    assert status == reserved
    assert await provider.started.get() is False
    assert registry.get_lifecycle_operation_id(reserved.session_id) == (
        lifecycle_operation_id
    )
    coordinator.cancel_gateway_session(reserved.session_id)
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        assert await provider.stopped.get() is False


@pytest.mark.anyio
async def test_refresh_cancels_old_worker_before_new_start_and_can_remain_reserved(
    tmp_path: Path,
) -> None:
    coordinator, registry, provider = _coordinator(tmp_path)
    reserved = await coordinator.reserve_setup_session(_request())
    await coordinator.start_setup_session(
        reserved.session_id,
        OperationId("im-setup-lifecycle-old"),
    )
    assert await provider.started.get() is False
    registry.put(
        reserved.model_copy(
            update={"state": IMSetupSessionState.EXPIRED, "message": "expired"}
        )
    )

    refreshed = await coordinator.reserve_setup_refresh(
        reserved.session_id, _request().owner
    )

    assert refreshed.state is IMSetupSessionState.STARTING
    assert await provider.stopped.get() is False
    assert not registry.setup_task_started(reserved.session_id)
    assert registry.get_lifecycle_operation_id(reserved.session_id) is None
    # A refused lifecycle admission leaves this reservation without starting a
    # replacement provider worker. The caller starts it only after admission.
    assert provider.started.empty()


@pytest.mark.anyio
async def test_refresh_rejects_a_different_owner_before_stopping_the_worker(
    tmp_path: Path,
) -> None:
    coordinator, registry, provider = _coordinator(tmp_path)
    reserved = await coordinator.reserve_setup_session(_request())
    await coordinator.start_setup_session(
        reserved.session_id,
        OperationId("im-setup-lifecycle-old"),
    )
    assert await provider.started.get() is False
    registry.put(
        reserved.model_copy(
            update={"state": IMSetupSessionState.EXPIRED, "message": "expired"}
        )
    )

    with pytest.raises(PermissionError, match="owner does not match caller"):
        await coordinator.reserve_setup_refresh(
            reserved.session_id,
            IMProfileOwner.context(ContextId("different-context")),
        )

    assert registry.setup_task_started(reserved.session_id)
    assert provider.stopped.empty()


@pytest.mark.anyio
async def test_admitted_refresh_starts_only_after_the_new_operation_id_is_supplied(
    tmp_path: Path,
) -> None:
    coordinator, registry, provider = _coordinator(tmp_path)
    reserved = await coordinator.reserve_setup_session(_request())
    await coordinator.start_setup_session(
        reserved.session_id,
        OperationId("im-setup-lifecycle-old"),
    )
    assert await provider.started.get() is False
    registry.put(
        reserved.model_copy(
            update={"state": IMSetupSessionState.EXPIRED, "message": "expired"}
        )
    )
    refreshed = await coordinator.reserve_setup_refresh(
        reserved.session_id, _request().owner
    )
    assert await provider.stopped.get() is False

    lifecycle_operation_id = OperationId("im-setup-lifecycle-new")
    status = await coordinator.start_setup_refresh(
        refreshed.session_id,
        lifecycle_operation_id,
    )

    assert status == refreshed
    assert await provider.started.get() is True
    assert registry.get_lifecycle_operation_id(refreshed.session_id) == (
        lifecycle_operation_id
    )
    coordinator.cancel_gateway_session(refreshed.session_id)
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        assert await provider.stopped.get() is True


@pytest.mark.anyio
async def test_dashboard_operator_start_keeps_its_explicit_provider_path(
    tmp_path: Path,
) -> None:
    coordinator, registry, provider = _coordinator(tmp_path)

    status = await coordinator.start_gateway_session(_request())

    assert status.state is IMSetupSessionState.WAITING_FOR_SCAN
    assert await provider.started.get() is False
    assert registry.get_lifecycle_operation_id(status.session_id) is None
    coordinator.cancel_gateway_session(status.session_id)
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        assert await provider.stopped.get() is False


@pytest.mark.anyio
async def test_detached_setup_masks_only_its_actual_credential_messages(
    tmp_path: Path,
) -> None:
    credential = "isolated/setup+credential"

    async def fail_setup(name, fields, instance_dir):
        assert fields["token"] == credential
        yield IMInteractiveLoginEvent(
            kind=IMInteractiveLoginEventKind.WAITING_FOR_SCAN,
            qr_content="https://example.test/challenge",
            message=f"provider used {credential}",
        )
        raise RuntimeError(f"provider failed {credential} {quote(credential, safe='')}")

    spec = replace(
        _Provider().spec(),
        run_setup_session=fail_setup,
        setup_fields=(IMSetupField(key="token", label="Credential", secret=True),),
    )
    registry = GatewaySetupSessionRegistry()
    coordinator = GatewaySetupCoordinator(
        _Configuration(tmp_path),
        plugin_registry=_Specs(spec),
        session_registry=registry,
    )
    reserved = await coordinator.reserve_setup_session(
        IMSetupSessionStartRequest(
            platform=spec.platform,
            name="main",
            owner=IMProfileOwner.instance(),
            fields={"token": credential},
        )
    )
    lifecycle = OperationId("masked-setup-lifecycle")
    await coordinator.start_setup_session(reserved.session_id, lifecycle)
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        statuses = [
            status
            async for status in coordinator.watch_gateway_session(reserved.session_id)
        ]
    assert statuses[-1].state is IMSetupSessionState.FAILED
    assert "RuntimeError" in statuses[-1].message
    assert "provider failed" in statuses[-1].message
    assert registry.get_lifecycle_operation_id(reserved.session_id) == lifecycle
    assert all(status.session_id == reserved.session_id for status in statuses)
    assert any(
        status.qr_content == "https://example.test/challenge" for status in statuses
    )
    for status in statuses:
        assert credential not in status.message
        assert quote(credential, safe="") not in status.message
    assert "***" in statuses[-1].message


class _UnconnectedAdapter:
    async def connect(self):
        raise AssertionError("Smoke construction cannot connect")

    async def disconnect(self):
        raise AssertionError("Smoke construction cannot disconnect")

    def events(self) -> AsyncIterator[IMEvent]:
        raise AssertionError("Smoke construction cannot consume events")

    async def send(self, request):
        raise AssertionError("Smoke construction cannot send")


@pytest.mark.anyio
@pytest.mark.parametrize("raises", (False, True))
async def test_operator_smoke_masks_the_exact_resolved_value_without_rereading(
    tmp_path: Path, raises: bool
) -> None:
    credential = "isolated/smoke+credential"
    unused = "isolated-unused-catalog-value"
    calls = []

    class Configuration(_Configuration):
        def read_secret_values(self):
            calls.append("catalog")
            return {"used": credential, "unused": unused}

        def resolve_secret_value(self, name):
            calls.append(name)
            assert name == "used"
            return credential

    async def verify(fields):
        assert fields == {"token": credential}
        message = f"provider refused {credential} {quote(credential, safe='')} {unused}"
        if raises:
            raise RuntimeError(message)
        return Failure(message)

    def build_adapter(args, context):
        assert args["token"] == credential
        return _UnconnectedAdapter()

    spec = replace(
        _Provider().spec(),
        run_setup_session=None,
        build_startup_adapter=build_adapter,
        persist_runtime_config=lambda args: dict(args),
        verify_connectivity=verify,
        setup_fields=(
            IMSetupField(key="token", label="Credential", secret=True, required=True),
        ),
    )
    coordinator = GatewaySetupCoordinator(
        Configuration(tmp_path),
        plugin_registry=_Specs(spec),
        session_registry=GatewaySetupSessionRegistry(),
    )
    result = await coordinator.test_gateway(
        IMSetupRequest(
            platform=spec.platform,
            enabled=True,
            name="main",
            secret_refs={"token": "used"},
        )
    )
    assert not result.ok
    assert result.state is IMSetupSessionState.FAILED
    assert result.platform == spec.platform
    assert result.name == "main"
    assert result.session_id is not None
    assert credential not in result.message
    assert quote(credential, safe="") not in result.message
    assert unused in result.message
    assert "provider refused" in result.message
    assert "***" in result.message
    assert calls == ["catalog", "used"]


@pytest.mark.anyio
@pytest.mark.parametrize("has_check", (True, False))
async def test_testing_an_account_saves_and_starts_nothing(
    tmp_path: Path, has_check: bool
) -> None:
    checked = []

    class Configuration(_Configuration):
        def read_secret_values(self):
            return {}

        async def upsert_im_profile(self, request, **kwargs):
            raise AssertionError("A test cannot save the account")

    async def verify(fields):
        checked.append(fields)
        return Success(
            IMConnectivityProof(
                level=IMConnectivityLevel.CREDENTIAL_VALID, summary="The token works."
            )
        )

    spec = replace(
        _Provider().spec(),
        run_setup_session=None,
        build_startup_adapter=lambda args, context: _UnconnectedAdapter(),
        persist_runtime_config=lambda args: dict(args),
        verify_connectivity=verify if has_check else None,
        setup_fields=(IMSetupField(key="token", label="Credential", secret=True),),
    )
    coordinator = GatewaySetupCoordinator(
        Configuration(tmp_path),
        plugin_registry=_Specs(spec),
        session_registry=GatewaySetupSessionRegistry(),
    )
    result = await coordinator.test_gateway(
        IMSetupRequest(
            platform=spec.platform,
            enabled=True,
            name="main",
            fields={"token": "isolated-token"},
        )
    )
    assert result.ok
    assert result.state is IMSetupSessionState.COMPLETED
    assert checked == ([{"token": "isolated-token"}] if has_check else [])
    assert ("The token works." in result.message) is has_check


@pytest.mark.anyio
@pytest.mark.parametrize("failure_stage", ("verifier", "save"))
async def test_acquired_credentials_are_masked_before_verifier_or_save_failure(
    tmp_path: Path, failure_stage: str
) -> None:
    initial = "isolated/initial+credential"
    acquired = "isolated/acquired+credential"
    saved = []

    class Configuration(_Configuration):
        async def upsert_im_profile(self, request, **kwargs):
            assert request.fields == {"token": acquired}
            saved.append(request.name)
            raise RuntimeError(f"save refused {initial} {acquired}")

    async def login(name, fields, instance_dir):
        assert fields["token"] == initial
        yield IMInteractiveLoginEvent(
            kind=IMInteractiveLoginEventKind.CREDENTIALS_READY,
            fields={"token": acquired},
            authenticated_credential_fields=("token",),
            message=f"provider returned {initial} {acquired}",
        )

    async def verify(fields):
        assert fields == {"token": acquired}
        if failure_stage == "verifier":
            return Failure(f"verification refused {initial} {acquired}")
        return Success(
            IMConnectivityProof(
                level=IMConnectivityLevel.CREDENTIAL_VALID,
                summary=f"verified {initial} {acquired}",
            )
        )

    spec = replace(
        _Provider().spec(),
        run_setup_session=login,
        verify_connectivity=verify,
        setup_fields=(IMSetupField(key="token", label="Credential", secret=True),),
    )
    registry = GatewaySetupSessionRegistry()
    coordinator = GatewaySetupCoordinator(
        Configuration(tmp_path), plugin_registry=_Specs(spec), session_registry=registry
    )
    reserved = await coordinator.reserve_setup_session(
        IMSetupSessionStartRequest(
            platform=spec.platform,
            name="main",
            owner=IMProfileOwner.instance(),
            fields={"token": initial},
        )
    )
    await coordinator.start_setup_session(
        reserved.session_id, OperationId("acquired-credential-lifecycle")
    )
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        statuses = [
            status
            async for status in coordinator.watch_gateway_session(reserved.session_id)
        ]
    assert statuses[-1].state is IMSetupSessionState.FAILED
    assert (
        "verification refused" if failure_stage == "verifier" else "save refused"
    ) in statuses[-1].message
    assert saved == ([] if failure_stage == "verifier" else ["main"])
    for status in statuses:
        assert status.session_id == reserved.session_id
        assert initial not in status.message
        assert acquired not in status.message
    assert "***" in statuses[-1].message


@pytest.mark.anyio
async def test_operator_smoke_masks_values_resolved_before_a_later_reference_fails(
    tmp_path: Path,
) -> None:
    credential = "isolated/first+credential"
    unused = "isolated-unused-partial-value"
    calls = []

    class Configuration(_Configuration):
        def read_secret_values(self):
            calls.append("catalog")
            return {"used": credential, "unused": unused}

        def resolve_secret_value(self, name):
            calls.append(name)
            if name == "used":
                return credential
            assert name == "failing"
            raise RuntimeError(
                f"resolver failed after {credential} {quote(credential, safe='')} {unused}"
            )

    spec = replace(
        _Provider().spec(),
        run_setup_session=None,
        setup_fields=(
            IMSetupField(key="token", label="First", secret=True),
            IMSetupField(key="other", label="Second", secret=True),
        ),
    )
    coordinator = GatewaySetupCoordinator(
        Configuration(tmp_path),
        plugin_registry=_Specs(spec),
        session_registry=GatewaySetupSessionRegistry(),
    )
    result = await coordinator.test_gateway(
        IMSetupRequest(
            platform=spec.platform,
            enabled=True,
            name="main",
            secret_refs={"token": "used", "other": "failing"},
        )
    )
    assert not result.ok
    assert result.state is None
    assert result.platform == spec.platform
    assert result.name == "main"
    assert "resolver failed after" in result.message
    assert credential not in result.message
    assert quote(credential, safe="") not in result.message
    assert unused in result.message
    assert "***" in result.message
    assert calls == ["catalog", "used", "failing"]


class _FailingTeardownProvider(_Provider):
    async def run_setup_session(
        self,
        name: str,
        fields: dict[str, object],
        instance_dir: str,
    ) -> AsyncIterator[IMInteractiveLoginEvent]:
        del name, fields, instance_dir
        self.started.put_nowait(False)
        try:
            yield IMInteractiveLoginEvent(
                kind=IMInteractiveLoginEventKind.WAITING_FOR_SCAN,
                qr_content="https://example.test/scan",
            )
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError("provider teardown failed") from None


@pytest.mark.anyio
async def test_a_cancelled_session_stays_cancelled_when_its_worker_fails_unwinding(
    tmp_path: Path,
) -> None:
    provider = _FailingTeardownProvider()
    registry = GatewaySetupSessionRegistry()
    coordinator = GatewaySetupCoordinator(
        _Configuration(tmp_path),
        plugin_registry=_Specs(provider.spec()),
        session_registry=registry,
    )
    status = await coordinator.start_gateway_session(_request())
    assert status.state is IMSetupSessionState.WAITING_FOR_SCAN

    await coordinator.cancel_gateway_session_and_wait(status.session_id)

    final = coordinator.get_gateway_session(status.session_id)
    assert final.state is IMSetupSessionState.CANCELLED
