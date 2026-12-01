from __future__ import annotations

from collections.abc import AsyncIterator
from hashlib import sha256
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from perdura.abi.plugin.gateway import (
    IMSetupContract,
    IMSetupSessionStartRequest,
    IMSetupSessionState,
    IMSetupSessionStatus,
)
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
    NotFoundBoundaryError,
    ValidationBoundaryError,
)
from perdura.app.config.service import ConfigService
from perdura.app.plugin.activation import PluginRuntimeLifecycle
from perdura.app.plugin.package import PluginDependencyValidator, PluginPackageArchive
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_asset_access import PluginAssetGrantAuthority
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.setup_dashboard_service import (
    IMProfileSnapshot,
    IMProfileUpsertRequest,
    SetupDashboardPort,
)
from perdura.contracts.dashboard.plugins import IMSetupRequest, IMTestResponse
from perdura.contracts.dashboard.setup import (
    DashboardSetupStatusView,
    ProviderTestRequest,
    ProviderTestResponse,
    SetupCompletionRequest,
    SetupCompletionView,
    SetupConfigPatch,
    SetupConfigView,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import OperationId, PluginContentDigest, RequestId
from returns.result import Failure


class _RecordingSetup:
    def __init__(self, status: IMSetupSessionStatus) -> None:
        self.session_status = status
        self.start_calls = 0
        self.refresh_calls = 0
        self.get_calls = 0
        self.watch_calls = 0
        self.test_calls = 0

    def status(self) -> DashboardSetupStatusView:
        raise AssertionError("unexpected setup status read")

    def read_config(self) -> SetupConfigView:
        raise AssertionError("unexpected setup config read")

    def im_profiles(self) -> tuple[IMProfileSnapshot, ...]:
        return ()

    def im_contracts(self) -> tuple[IMSetupContract, ...]:
        return ()

    async def upsert_im_profile(
        self,
        request: IMProfileUpsertRequest,
        *,
        lifecycle_operation_id: OperationId | None = None,
        session_id: str | None = None,
        continuation_deadline_at: float | None = None,
    ) -> IMProfileSnapshot:
        raise AssertionError(
            "unexpected IM profile upsert: "
            f"{request!r} {lifecycle_operation_id!r} {session_id!r} "
            f"{continuation_deadline_at!r}"
        )

    async def start_gateway_session(
        self,
        request: IMSetupSessionStartRequest,
    ) -> IMSetupSessionStatus:
        del request
        self.start_calls += 1
        return self.session_status

    async def refresh_gateway_session(
        self,
        session_id: str,
    ) -> IMSetupSessionStatus:
        del session_id
        self.refresh_calls += 1
        return self.session_status

    def get_gateway_session(self, session_id: str) -> IMSetupSessionStatus:
        del session_id
        self.get_calls += 1
        return self.session_status

    def cancel_gateway_session(self, session_id: str) -> IMSetupSessionStatus:
        raise AssertionError(f"unexpected setup session cancellation: {session_id}")

    async def watch_gateway_session(
        self,
        session_id: str,
    ) -> AsyncIterator[IMSetupSessionStatus]:
        del session_id
        self.watch_calls += 1
        yield self.session_status

    async def apply_config(self, patch: SetupConfigPatch) -> SetupConfigView:
        raise AssertionError(f"unexpected setup config mutation: {patch!r}")

    async def complete(self, request: SetupCompletionRequest) -> SetupCompletionView:
        raise AssertionError("unexpected setup completion")

    async def test_im(self, request: IMSetupRequest) -> IMTestResponse:
        self.test_calls += 1
        return IMTestResponse(
            ok=True,
            platform=request.platform,
            name=request.name,
            message="ok",
        )

    async def test_provider(
        self,
        request: ProviderTestRequest,
    ) -> ProviderTestResponse:
        raise AssertionError(f"unexpected provider test: {request!r}")


def _query_context() -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId("plugin-gateway-owner-test"),
        principal_id=None,
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.DASHBOARD,
        trace_context=BoundaryTraceContext(),
    )


def _mutation_context(key: str) -> MutationCallContext:
    return MutationCallContext(
        call=_query_context(),
        idempotency_key=IdempotencyKey(key),
    )


def _use_cases(tmp_path: Path, setup: _RecordingSetup) -> PluginUseCases:
    registry = PluginRegistry()
    content = b"telegram-test-package"
    registry.record_plugin_package(
        PluginPackageRegistration(
            manifest=PluginManifest.model_validate(
                {
                    "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                    "name": "telegram",
                    "version": "1.0.0",
                    "description": "Telegram gateway",
                    "extensions": {
                        "dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}
                    },
                }
            ),
            root=tmp_path / "telegram",
            content=content,
            content_digest=PluginContentDigest(sha256(content).hexdigest()),
            provided_surfaces=frozenset(),
        )
    )
    setup_port: SetupDashboardPort = setup
    return PluginUseCases(
        registry,
        MagicMock(spec=ConfigService),
        MagicMock(spec=SettingsUseCases),
        setup_port,
        MagicMock(spec=PluginRuntimeLifecycle),
        MagicMock(spec=PluginPackageArchive),
        MagicMock(spec=PluginAssetGrantAuthority),
        MagicMock(spec=PluginDependencyValidator),
    )


def _foreign_status() -> IMSetupSessionStatus:
    return IMSetupSessionStatus(
        session_id="session-1",
        platform="feishu",
        name="main",
        state=IMSetupSessionState.WAITING_FOR_SCAN,
    )


@pytest.mark.anyio
async def test_im_start_rejects_cross_plugin_request_before_start(
    tmp_path: Path,
) -> None:
    setup = _RecordingSetup(_foreign_status())

    result = await _use_cases(tmp_path, setup).dashboard_start_im_session(
        _mutation_context("gateway-start"),
        "telegram",
        IMSetupSessionStartRequest(platform="feishu", owner=IMProfileOwner.instance()),
    )

    assert isinstance(result, Failure)
    assert isinstance(result.failure(), ValidationBoundaryError)
    assert setup.start_calls == 0


@pytest.mark.anyio
async def test_im_test_rejects_cross_plugin_request_before_test(
    tmp_path: Path,
) -> None:
    setup = _RecordingSetup(_foreign_status())

    result = await _use_cases(tmp_path, setup).dashboard_test_im(
        _mutation_context("gateway-test"),
        "telegram",
        IMSetupRequest(platform="feishu"),
    )

    assert isinstance(result, Failure)
    assert isinstance(result.failure(), ValidationBoundaryError)
    assert setup.test_calls == 0


@pytest.mark.anyio
async def test_im_status_rejects_cross_plugin_session(
    tmp_path: Path,
) -> None:
    setup = _RecordingSetup(_foreign_status())

    result = await _use_cases(tmp_path, setup).dashboard_im_session(
        _query_context(),
        "telegram",
        "session-1",
    )

    assert isinstance(result, Failure)
    assert isinstance(result.failure(), NotFoundBoundaryError)
    assert setup.get_calls == 1


@pytest.mark.anyio
async def test_im_watch_rejects_cross_plugin_session_before_subscription(
    tmp_path: Path,
) -> None:
    setup = _RecordingSetup(_foreign_status())

    result = await _use_cases(tmp_path, setup).dashboard_watch_im_session(
        _query_context(),
        "telegram",
        "session-1",
    )

    assert isinstance(result, Failure)
    assert isinstance(result.failure(), NotFoundBoundaryError)
    assert setup.get_calls == 1
    assert setup.watch_calls == 0


@pytest.mark.anyio
async def test_im_refresh_rejects_cross_plugin_session_without_mutation(
    tmp_path: Path,
) -> None:
    setup = _RecordingSetup(_foreign_status())

    result = await _use_cases(tmp_path, setup).dashboard_refresh_im_session(
        _mutation_context("gateway-refresh"),
        "telegram",
        "session-1",
    )

    assert isinstance(result, Failure)
    assert isinstance(result.failure(), NotFoundBoundaryError)
    assert setup.get_calls == 1
    assert setup.refresh_calls == 0
