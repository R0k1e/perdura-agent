"""A stored gateway connection is complete, and only a finished setup stores one.

Standalone: a real `SetupService` runs over an in-memory plugin-config store and
a real local secret backend (`build_gateway_onboarding_harness`), plus a stub
provider that yields the real interactive-login event sequence. No network and no
real device flow is involved.

Two facts are stated together because neither holds alone. A setup session owns
its own in-flight state, so a login that is abandoned, expired or rejected by the
provider leaves nothing behind; and the profile writer refuses a connection that
has not supplied every required field. Together they say that reading a stored
profile never yields a half-configured record. The other writer of the same
store, a `workspace.plugins.configure` submission, is covered where that surface is tested.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import anyio
import pytest
from helpers.gateway_plugins import (
    await_gateway_terminal_state,
    build_gateway_onboarding_harness,
    register_builtin_gateway_plugins_for_tests,
)
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import (
    IMAccountPermissionIdentity,
    IMConnectivityLevel,
    IMConnectivityProof,
    IMInteractiveLoginEvent,
    IMInteractiveLoginEventKind,
    IMProviderSpec,
    IMSetupField,
    IMSetupMode,
    IMSetupSessionStartRequest,
    IMSetupSessionState,
    UnsupportedIMOwnerScopeError,
)
from perdura.abi.plugin.im_profile import IMProfileUpsertRequest
from perdura.abi.plugin.ownership import (
    ALL_IM_OWNER_SCOPES,
    IMProfileOwner,
    OwnerScopeKind,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.primitive.identities import ContextId
from returns.result import Failure, Result, Success

_STUB = "stubqr"
_TELEGRAM = "telegram"
_ACQUIRED_TOKEN = "acquired-by-the-scan"  # pragma: allowlist secret


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def _stub_setup_session(
    name: str,
    args: dict[str, object],
    checkpoint_dir: str,
) -> AsyncIterator[IMInteractiveLoginEvent]:
    """The real event sequence a QR provider emits: scan, then credentials."""
    del name, args, checkpoint_dir
    yield IMInteractiveLoginEvent(
        kind=IMInteractiveLoginEventKind.WAITING_FOR_SCAN,
        fields={},
        qr_content="qr://stub",
        recovery_code="scan_qr_with_stub",
        message="Scan this code.",
    )
    yield IMInteractiveLoginEvent(
        kind=IMInteractiveLoginEventKind.CREDENTIALS_READY,
        fields={"token": _ACQUIRED_TOKEN},
        recovery_code="verify_connectivity",
        message="Credentials acquired; validating.",
    )


async def _waiting_stub_setup_session(
    name: str,
    args: dict[str, object],
    checkpoint_dir: str,
) -> AsyncIterator[IMInteractiveLoginEvent]:
    del name, args, checkpoint_dir
    yield IMInteractiveLoginEvent(
        kind=IMInteractiveLoginEventKind.WAITING_FOR_SCAN,
        fields={},
        qr_content="qr://stub",
        recovery_code="scan_qr_with_stub",
        message="Scan this code.",
    )
    await anyio.sleep(0.2)
    yield IMInteractiveLoginEvent(
        kind=IMInteractiveLoginEventKind.CREDENTIALS_READY,
        fields={"token": _ACQUIRED_TOKEN},
        recovery_code="verify_connectivity",
        message="Credentials acquired; validating.",
    )


async def _accept_connectivity(
    fields: dict[str, object],
) -> Result[IMConnectivityProof, str]:
    del fields
    return Success(
        IMConnectivityProof(
            authenticated_credential_fields=("token",),
            level=IMConnectivityLevel.CREDENTIAL_VALID,
            account_identity=IMAccountPermissionIdentity(
                principal="fake-authenticated-bot", service="https://fake.example.test"
            ),
            summary="Stub credentials validated.",
        )
    )


async def _reject_connectivity(
    fields: dict[str, object],
) -> Result[IMConnectivityProof, str]:
    del fields
    return Failure("Stub provider rejected the acquired credentials.")


def _stub_spec(
    *,
    accepts: bool,
    completes: bool = True,
    supported_owner_scopes: frozenset[OwnerScopeKind] = ALL_IM_OWNER_SCOPES,
) -> IMProviderSpec:
    return IMProviderSpec(
        supported_owner_scopes=supported_owner_scopes,
        platform=_STUB,
        connect_tool_name="connect",
        connect_description="Connect a configured stub profile.",
        connect_signature="connect(name: str)",
        # product-budget: the delivery policy the stub profile declares to the product
        delivery_policy=DeliveryPolicy(
            timeout_seconds=10.0, max_attempts=1, backoff_seconds=()
        ),
        setup_mode=IMSetupMode.QR,
        setup_fields=(
            IMSetupField(
                key="token",
                label="Token",
                required=True,
                secret=True,
            ),
        ),
        needs_interactive_login=lambda args: not str(args.get("token") or ""),
        run_setup_session=(
            _stub_setup_session if completes else _waiting_stub_setup_session
        ),
        verify_connectivity=_accept_connectivity if accepts else _reject_connectivity,
    )


def _registry_with_stub(*, accepts: bool, completes: bool = True) -> PluginRegistry:
    registry = register_builtin_gateway_plugins_for_tests()
    registry.register_gateway(
        _stub_spec(accepts=accepts, completes=completes),
        declared_by="stub-gateway",
    )
    return registry


def _registry_with_instance_only_stub() -> PluginRegistry:
    registry = register_builtin_gateway_plugins_for_tests()
    registry.register_gateway(
        _stub_spec(
            accepts=True,
            supported_owner_scopes=frozenset({OwnerScopeKind.INSTANCE}),
        ),
        declared_by="stub-gateway",
    )
    return registry


@pytest.mark.anyio
async def test_unsupported_scope_fails_before_configuration_mutation(
    tmp_path: Path,
) -> None:
    harness = build_gateway_onboarding_harness(
        tmp_path,
        registry=_registry_with_instance_only_stub(),
    )

    with pytest.raises(UnsupportedIMOwnerScopeError) as failure:
        await harness.service.start_gateway_session(
            IMSetupSessionStartRequest(
                platform=_STUB,
                name="main",
                owner=IMProfileOwner.context(ContextId("context-1")),
            )
        )

    assert failure.value.owner_scope is OwnerScopeKind.CONTEXT
    assert (
        harness.plugin_configs.read(
            _STUB, owner=IMProfileOwner.context(ContextId("context-1"))
        )
        == {}
    )


@pytest.mark.anyio
async def test_a_rejected_interactive_login_stores_no_connection(
    tmp_path: Path,
) -> None:
    """Credentials the provider refuses to validate never become a profile."""

    harness = build_gateway_onboarding_harness(
        tmp_path, registry=_registry_with_stub(accepts=False)
    )

    started = await harness.service.start_gateway_session(
        IMSetupSessionStartRequest(
            platform=_STUB, name="main", owner=IMProfileOwner.instance()
        )
    )
    assert started.state is IMSetupSessionState.WAITING_FOR_SCAN
    final = await await_gateway_terminal_state(harness.service, started.session_id)

    assert final.state is IMSetupSessionState.FAILED
    assert (
        await harness.service.im_profile_snapshot(
            _STUB, "main", owner=IMProfileOwner.instance()
        )
        is None
    )
    assert harness.service.im_profiles() == ()
    assert harness.plugin_configs.read(_STUB, owner=IMProfileOwner.instance()) == {}


@pytest.mark.anyio
async def test_a_cancelled_interactive_login_stores_no_connection(
    tmp_path: Path,
) -> None:
    """Abandoning the scan leaves the configuration exactly as it was."""

    harness = build_gateway_onboarding_harness(
        tmp_path, registry=_registry_with_stub(accepts=True, completes=False)
    )

    started = await harness.service.start_gateway_session(
        IMSetupSessionStartRequest(
            platform=_STUB, name="main", owner=IMProfileOwner.instance()
        )
    )
    assert started.state is IMSetupSessionState.WAITING_FOR_SCAN
    cancelled = harness.service.cancel_gateway_session(started.session_id)

    assert cancelled.state is IMSetupSessionState.CANCELLED
    assert (
        await harness.service.im_profile_snapshot(
            _STUB, "main", owner=IMProfileOwner.instance()
        )
        is None
    )
    assert harness.plugin_configs.read(_STUB, owner=IMProfileOwner.instance()) == {}


@pytest.mark.anyio
async def test_a_finished_interactive_login_stores_one_complete_connection(
    tmp_path: Path,
) -> None:
    """The same flow that stores nothing when rejected stores a whole profile."""

    harness = build_gateway_onboarding_harness(
        tmp_path, registry=_registry_with_stub(accepts=True)
    )

    started = await harness.service.start_gateway_session(
        IMSetupSessionStartRequest(
            platform=_STUB, name="main", owner=IMProfileOwner.instance()
        )
    )
    final = await await_gateway_terminal_state(harness.service, started.session_id)

    assert final.state is IMSetupSessionState.COMPLETED
    snapshot = await harness.service.im_profile_snapshot(
        _STUB, "main", owner=IMProfileOwner.instance()
    )
    assert snapshot is not None
    assert snapshot.configured
    assert snapshot.fields["token"] == _ACQUIRED_TOKEN


@pytest.mark.anyio
async def test_a_credential_setup_missing_a_required_field_stores_nothing(
    tmp_path: Path,
) -> None:
    """A manual submission short of a required field fails without a record."""

    harness = build_gateway_onboarding_harness(tmp_path)

    status = await harness.service.start_gateway_session(
        IMSetupSessionStartRequest(
            platform=_TELEGRAM,
            name="ops",
            owner=IMProfileOwner.instance(),
            fields={"poll_timeout": "30"},
        )
    )

    assert status.state is IMSetupSessionState.FAILED
    assert (
        await harness.service.im_profile_snapshot(
            _TELEGRAM, "ops", owner=IMProfileOwner.instance()
        )
        is None
    )
    assert harness.plugin_configs.read(_TELEGRAM, owner=IMProfileOwner.instance()) == {}


@pytest.mark.anyio
async def test_the_profile_writer_refuses_an_incomplete_connection(
    tmp_path: Path,
) -> None:
    """The persistence funnel names what is missing and writes nothing at all."""

    harness = build_gateway_onboarding_harness(tmp_path)

    with pytest.raises(ValueError) as failure:
        await harness.service.upsert_im_profile(
            IMProfileUpsertRequest(
                platform=_TELEGRAM,
                name="ops",
                owner=IMProfileOwner.instance(),
                fields={"poll_timeout": "30"},
            )
        )

    message = str(failure.value)
    assert "missing=['token']" in message
    assert "platform='telegram'" in message
    assert "name='ops'" in message
    assert (
        await harness.service.im_profile_snapshot(
            _TELEGRAM, "ops", owner=IMProfileOwner.instance()
        )
        is None
    )
    assert harness.plugin_configs.read(_TELEGRAM, owner=IMProfileOwner.instance()) == {}
    # A rejected write leaves no credential binding behind either.
    assert harness.service.read_secret_values() == {}


pytestmark = pytest.mark.contract_family("runtime.gateway")
