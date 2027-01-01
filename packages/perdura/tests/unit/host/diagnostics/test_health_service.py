from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from helpers.instance_state import build_empty_instance_state
from helpers.runtime_registries import build_test_provider_registry
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryDegradation,
    ProcessBoundaryDegradationCode,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.plugin.ownership import INSTANCE_CONFIGURATION_CHAIN
from perdura.abi.plugin.provider import ProviderCredentialMode, ProviderErrorCode
from perdura.app.health import HealthItem, HealthReport
from perdura.contracts.config.models import (
    ModelEntryView,
    ModelSettingsView,
    RuntimeCheckResult,
    RuntimeCheckStatus,
)
from perdura.contracts.dashboard.setup import ProviderTestRequest, ProviderTestResponse
from perdura.infra.config.paths import build_instance_paths, instance_health_report_path
from perdura.infra.config.store import ConfigStore
from perdura.infra.diagnostics.service import (
    HealthService,
)
from perdura.primitive.health import HealthProfile, HealthStatus


class _PluginRegistryStub:
    def __init__(self) -> None:
        self._provider_registry = build_test_provider_registry()

    def resolve_provider_capability(self, provider_name: str):
        return self._provider_registry.resolve_capability(
            provider_name,
            chain=INSTANCE_CONFIGURATION_CHAIN,
        )


def _model_settings(
    model_id: str,
    *,
    provider: str,
    args: dict[str, object] | None = None,
    api_key_ref: str = "",
    stream: bool = True,
) -> ModelSettingsView:
    """One registered model, as the instance MessageLog would project it."""

    return ModelSettingsView(
        default_model_id=model_id,
        models=(
            ModelEntryView(
                model_id=model_id,
                model_name=model_id,
                protocol=provider,
                api_key_ref=api_key_ref,
                stream=stream,
                args=args or {},
            ),
        ),
    )


class _SetupServiceStub:
    def __init__(
        self,
        *,
        model_settings: ModelSettingsView | None = None,
        test_response: ProviderTestResponse | None = None,
        secret_values: dict[str, str] | None = None,
    ) -> None:
        self.plugin_registry = _PluginRegistryStub()
        self._model_settings = model_settings or ModelSettingsView()
        self._test_response = test_response
        self._secret_values = secret_values or {}
        self.last_test_request: ProviderTestRequest | None = None

    def read_model_settings(self) -> ModelSettingsView:
        return self._model_settings

    def resolve_secret_value(self, name: str | None) -> str | None:
        return self._secret_values.get(name or "")

    def secret_configured(self, name: str) -> bool:
        return name in self._secret_values

    async def test_provider(self, request: ProviderTestRequest) -> ProviderTestResponse:
        self.last_test_request = request
        if self._test_response is None:
            raise AssertionError("this profile was not expected to run a live test")
        return self._test_response


def test_health_quick_model_config_uses_provider_capability_not_api_key_enum(
    tmp_path: Path,
) -> None:
    auth_file = tmp_path / "codex-auth.json"
    auth_file.write_text(
        '{"tokens": {"access_token": "codex-access-token"}}',
        encoding="utf-8",
    )
    instance_dir = tmp_path / ".perdura"
    storage = ConfigStore(
        build_instance_paths(repo_root=tmp_path, instance_dir=instance_dir)
    )
    model_settings = _model_settings(
        "codex-model",
        provider="openai-codex",
        args={"auth_file": str(auth_file)},
    )
    service = HealthService(
        unavailable_contexts=tuple,
        storage=storage,
        dashboard_assets_dir=tmp_path / "dashboard",
        setup_service=_SetupServiceStub(model_settings=model_settings),
    )

    report = asyncio.run(service.check(profile=HealthProfile.QUICK))
    item_by_id = {item.id: item for item in report.items}

    assert item_by_id["model.config"].status.value == "ok"


def test_health_model_test_passes_the_complete_configured_model_and_resolved_key(
    tmp_path: Path,
) -> None:
    setup_service = _SetupServiceStub(
        model_settings=ModelSettingsView(
            default_model_id="openai-model",
            models=(
                ModelEntryView(
                    model_id="openai-model",
                    model_name="gpt-test",
                    protocol="openai",
                    api_key_ref="OPENAI_TEST_CREDENTIAL",  # pragma: allowlist secret
                    stream=False,
                    context_window=64_000,
                    args={"reasoning_effort": "high", "custom": "kept"},
                ),
            ),
        ),
        test_response=ProviderTestResponse(
            ok=True,
            protocol="openai",
            model="gpt-test",
            message="Inference smoke test succeeded.",
        ),
        secret_values={"OPENAI_TEST_CREDENTIAL": "test-only-value"},
    )
    service = HealthService(
        unavailable_contexts=tuple,
        storage=ConfigStore(
            build_instance_paths(
                repo_root=tmp_path,
                instance_dir=tmp_path / ".perdura",
            )
        ),
        dashboard_assets_dir=tmp_path / "dashboard",
        setup_service=setup_service,
    )

    report = asyncio.run(service.check(profile=HealthProfile.MODEL))
    item_by_id = {item.id: item for item in report.items}

    assert item_by_id["model.connectivity"].status.value == "ok"
    assert setup_service.last_test_request is not None
    assert setup_service.last_test_request.model_entry.model_id == "openai-model"
    assert setup_service.last_test_request.model_entry.model_name == "gpt-test"
    assert setup_service.last_test_request.model_entry.stream is False
    assert setup_service.last_test_request.model_entry.context_window == 64_000
    assert setup_service.last_test_request.model_entry.args == {
        "reasoning_effort": "high",
        "custom": "kept",
    }
    assert setup_service.last_test_request.model_entry.api_key == (
        "test-only-value"  # pragma: allowlist secret
    )


def test_health_quick_model_config_fails_for_missing_codex_auth_artifact(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    instance_dir = tmp_path / ".perdura"
    storage = ConfigStore(
        build_instance_paths(repo_root=tmp_path, instance_dir=instance_dir)
    )
    model_settings = _model_settings("codex-model", provider="openai-codex")
    service = HealthService(
        unavailable_contexts=tuple,
        storage=storage,
        dashboard_assets_dir=tmp_path / "dashboard",
        setup_service=_SetupServiceStub(model_settings=model_settings),
    )

    report = asyncio.run(service.check(profile=HealthProfile.QUICK))
    item_by_id = {item.id: item for item in report.items}

    assert item_by_id["model.config"].status.value == "failed"
    assert item_by_id["model.config"].code == "SECRET_MISSING"


def test_health_quick_model_config_accepts_codex_env_auth_token(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "codex-access-token")
    instance_dir = tmp_path / ".perdura"
    storage = ConfigStore(
        build_instance_paths(repo_root=tmp_path, instance_dir=instance_dir)
    )
    model_settings = _model_settings("codex-model", provider="openai-codex")
    service = HealthService(
        unavailable_contexts=tuple,
        storage=storage,
        dashboard_assets_dir=tmp_path / "dashboard",
        setup_service=_SetupServiceStub(model_settings=model_settings),
    )

    report = asyncio.run(service.check(profile=HealthProfile.QUICK))
    item_by_id = {item.id: item for item in report.items}

    assert item_by_id["model.config"].status.value == "ok"


def test_health_quick_model_config_marks_missing_claude_auth_artifact_as_failed(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "")
    instance_dir = tmp_path / ".perdura"
    storage = ConfigStore(
        build_instance_paths(repo_root=tmp_path, instance_dir=instance_dir)
    )
    model_settings = _model_settings(
        "claude-model",
        provider="claude-code",
        args={"auth_file": str(tmp_path / "missing-claude-token")},
    )
    service = HealthService(
        unavailable_contexts=tuple,
        storage=storage,
        dashboard_assets_dir=tmp_path / "dashboard",
        setup_service=_SetupServiceStub(model_settings=model_settings),
    )

    report = asyncio.run(service.check(profile=HealthProfile.QUICK))
    item_by_id = {item.id: item for item in report.items}

    assert item_by_id["model.config"].status.value == "failed"
    assert item_by_id["model.config"].code == "SECRET_MISSING"
    assert "missing-claude-token" in item_by_id["model.config"].message


def _model_profile_report(
    tmp_path: Path,
    monkeypatch,
    test_response: ProviderTestResponse,
):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "")
    auth_file = tmp_path / "claude-token"
    auth_file.write_text("fixture-token", encoding="utf-8")
    instance_dir = tmp_path / ".perdura"
    storage = ConfigStore(
        build_instance_paths(repo_root=tmp_path, instance_dir=instance_dir)
    )
    service = HealthService(
        unavailable_contexts=tuple,
        storage=storage,
        dashboard_assets_dir=tmp_path / "dashboard",
        setup_service=_SetupServiceStub(
            model_settings=_model_settings(
                "claude-model",
                provider="claude-code",
                args={"auth_file": str(auth_file)},
            ),
            test_response=test_response,
        ),
    )
    report = asyncio.run(service.check(profile=HealthProfile.MODEL))
    return {item.id: item for item in report.items}["model.connectivity"]


def test_health_model_profile_reports_a_rejected_subscription_login(
    tmp_path: Path,
    monkeypatch,
) -> None:
    item = _model_profile_report(
        tmp_path,
        monkeypatch,
        ProviderTestResponse(
            ok=False,
            protocol="claude-code",
            model="claude-model",
            message="Inference smoke test failed: code=authentication_failed",
            error_code=ProviderErrorCode.AUTHENTICATION_FAILED,
            credential_mode=ProviderCredentialMode.LOCAL_SUBSCRIPTION,
        ),
    )

    assert item.status.value == "failed"
    assert item.code == "MODEL_AUTH_FAILED"


def test_health_model_profile_derives_the_code_from_the_structured_error_code(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Rewording a failure message must not change the diagnostic code."""
    item = _model_profile_report(
        tmp_path,
        monkeypatch,
        ProviderTestResponse(
            ok=False,
            protocol="claude-code",
            model="claude-model",
            message="the provider said no",
            error_code=ProviderErrorCode.AUTHENTICATION_FAILED,
        ),
    )

    assert item.code == "MODEL_AUTH_FAILED"


def test_health_model_profile_ignores_auth_words_in_a_non_auth_failure(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """A message mentioning auth must not be classified as an auth failure."""
    item = _model_profile_report(
        tmp_path,
        monkeypatch,
        ProviderTestResponse(
            ok=False,
            protocol="claude-code",
            model="claude-model",
            message="unauthorized api key words appear but the code says otherwise",
            error_code=ProviderErrorCode.TRANSPORT_FAILED,
        ),
    )

    assert item.code == "MODEL_NETWORK_FAILED"


def test_health_model_profile_reports_context_overflow_as_a_model_test_failure(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """CONTEXT_OVERFLOW has its own explicit diagnostics-table entry (PROVIDER-OVERFLOW-003)."""
    item = _model_profile_report(
        tmp_path,
        monkeypatch,
        ProviderTestResponse(
            ok=False,
            protocol="claude-code",
            model="claude-model",
            message="Inference smoke test failed: code=context_overflow",
            error_code=ProviderErrorCode.CONTEXT_OVERFLOW,
        ),
    )

    assert item.code == "MODEL_TEST_FAILED"


@pytest.mark.parametrize("error_code", list(ProviderErrorCode))
def test_health_model_profile_handles_every_provider_error_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_code: ProviderErrorCode
) -> None:
    item = _model_profile_report(
        tmp_path,
        monkeypatch,
        ProviderTestResponse(
            ok=False,
            protocol="claude-code",
            model="claude-model",
            message="injected refusal",
            error_code=error_code,
        ),
    )
    assert item.status is HealthStatus.FAILED
    assert item.code is not None


def test_health_startup_profile_requires_resident_runtime_state(
    tmp_path: Path,
) -> None:
    instance_dir = tmp_path / ".perdura"
    storage = ConfigStore(
        build_instance_paths(repo_root=tmp_path, instance_dir=instance_dir)
    )
    service = HealthService(
        unavailable_contexts=tuple,
        storage=storage,
        dashboard_assets_dir=tmp_path / "dashboard",
        setup_service=_SetupServiceStub(),
    )

    report = asyncio.run(service.check(profile=HealthProfile.STARTUP))
    item_by_id = {item.id: item for item in report.items}

    assert report.status.value == "failed"
    assert item_by_id["runtime.phase"].status.value == "failed"

    resident_service = HealthService(
        unavailable_contexts=tuple,
        storage=storage,
        dashboard_assets_dir=tmp_path / "dashboard",
        setup_service=_SetupServiceStub(),
        runtime_state=build_empty_instance_state,
    )
    resident_report = asyncio.run(resident_service.check(profile=HealthProfile.STARTUP))
    resident_item_by_id = {item.id: item for item in resident_report.items}

    assert resident_item_by_id["runtime.phase"].status.value == "ok"


def test_health_startup_profile_reports_a_faulted_control_plane(
    tmp_path: Path,
) -> None:
    """`runtime_fault` must be consulted, not a plain `InstanceActor.state` read.

    `runtime_state` alone cannot tell a faulted control plane apart from a
    healthy one with no committed state yet: both are ordinary
    ``InstanceRows`` values. This proves the health item actually reads a
    distinct fault-observing source, and that a fault there overrides an
    otherwise-successful ``runtime_state()`` read rather than being ignored.
    """

    instance_dir = tmp_path / ".perdura"
    storage = ConfigStore(
        build_instance_paths(repo_root=tmp_path, instance_dir=instance_dir)
    )
    cause = RuntimeError("InstanceActor faulted: injected commit_batch failure")
    faulted_service = HealthService(
        unavailable_contexts=tuple,
        storage=storage,
        dashboard_assets_dir=tmp_path / "dashboard",
        setup_service=_SetupServiceStub(),
        runtime_state=build_empty_instance_state,
        runtime_fault=lambda: cause,
    )

    report = asyncio.run(faulted_service.check(profile=HealthProfile.STARTUP))
    item_by_id = {item.id: item for item in report.items}

    assert item_by_id["runtime.phase"].status.value == "failed"
    assert "RuntimeError" in item_by_id["runtime.phase"].message

    healthy_service = HealthService(
        unavailable_contexts=tuple,
        storage=storage,
        dashboard_assets_dir=tmp_path / "dashboard",
        setup_service=_SetupServiceStub(),
        runtime_state=build_empty_instance_state,
        runtime_fault=lambda: None,
    )
    healthy_report = asyncio.run(healthy_service.check(profile=HealthProfile.STARTUP))
    healthy_item_by_id = {item.id: item for item in healthy_report.items}

    assert healthy_item_by_id["runtime.phase"].status.value == "ok"


def test_health_consumes_direct_dashboard_assets_directory(tmp_path: Path) -> None:
    dashboard_assets_dir = tmp_path / "dashboard-assets"
    compiled_assets_dir = dashboard_assets_dir / "assets"
    compiled_assets_dir.mkdir(parents=True)
    (dashboard_assets_dir / "index.html").write_text("dashboard", encoding="utf-8")
    (compiled_assets_dir / "app.js").write_text("export {};", encoding="utf-8")
    (compiled_assets_dir / "app.css").write_text(":root {}", encoding="utf-8")
    storage = ConfigStore(
        build_instance_paths(
            repo_root=tmp_path,
            instance_dir=tmp_path / "instance",
        )
    )
    service = HealthService(
        unavailable_contexts=tuple,
        storage=storage,
        dashboard_assets_dir=dashboard_assets_dir,
        setup_service=_SetupServiceStub(),
    )

    report = asyncio.run(service.check(profile=HealthProfile.QUICK))
    dashboard_item = next(
        item for item in report.items if item.id == "dashboard.static"
    )

    assert dashboard_item.status.value == "ok"
    assert dashboard_item.details["path"] == str(dashboard_assets_dir)


def _config_item(service: HealthService):
    report = asyncio.run(service.check(profile=HealthProfile.QUICK))
    return next(item for item in report.items if item.id == "config.readable")


def _health_service(tmp_path: Path) -> tuple[HealthService, Path]:
    paths = build_instance_paths(repo_root=tmp_path, instance_dir=tmp_path / "instance")
    service = HealthService(
        unavailable_contexts=tuple,
        storage=ConfigStore(paths),
        dashboard_assets_dir=tmp_path / "dashboard",
        setup_service=_SetupServiceStub(),
    )
    return service, paths.config_path


def test_health_accepts_a_legal_overlay(tmp_path: Path) -> None:
    service, config_path = _health_service(tmp_path)
    config_path.write_text(
        "runtime:\n"
        "  execution:\n"
        "    runtime_operation_timeout_seconds: 30\n"
        "  security:\n"
        "    max_var_value_len: 45\n",
        encoding="utf-8",
    )

    assert _config_item(service).status.value == "ok"


def test_health_fails_for_an_overlay_startup_would_reject(tmp_path: Path) -> None:
    """The documented-but-illegal `models:` block must not report healthy."""

    service, config_path = _health_service(tmp_path)
    config_path.write_text(
        'models:\n  my-model:\n    model_name: "provider/model-name"\n',
        encoding="utf-8",
    )

    item = _config_item(service)

    assert item.status.value == "failed"
    assert item.code == "CONFIG_INVALID"
    assert "models.my-model.model_name" in item.message


@pytest.mark.parametrize("stale_report", [False, True])
def test_latest_health_shows_the_in_force_sandbox_before_recheck(
    tmp_path: Path,
    stale_report: bool,
) -> None:
    storage = ConfigStore(
        build_instance_paths(repo_root=tmp_path, instance_dir=tmp_path / "instance")
    )
    if stale_report:
        path = instance_health_report_path(storage.paths.instance_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            HealthReport(
                profile=HealthProfile.RUNTIME,
                status=HealthStatus.OK,
                items=(
                    HealthItem(
                        id="runtime.sandbox",
                        title="Sandbox",
                        status=HealthStatus.OK,
                        message="Old Host sandbox",
                    ),
                ),
                started_at=0.0,
                finished_at=0.0,
            ).model_dump_json(),
            encoding="utf-8",
        )
    service = HealthService(
        unavailable_contexts=tuple,
        storage=storage,
        dashboard_assets_dir=tmp_path / "dashboard",
        setup_service=_SetupServiceStub(),
        process_boundary=ResolvedProcessBoundary(
            kind=ProcessBoundaryKind.MANAGED_PROCESS,
            guarantees=(),
            isolation_released=True,
            degradation=ProcessBoundaryDegradation(
                code=ProcessBoundaryDegradationCode.BWRAP_NOT_FOUND,
                detail="bwrap is unavailable",
            ),
        ),
    )
    sandbox = next(
        item for item in service.latest().items if item.id == "runtime.sandbox"
    )
    assert sandbox.status is HealthStatus.FAILED
    assert sandbox.code is ProcessBoundaryDegradationCode.BWRAP_NOT_FOUND
    assert sandbox.requires_sudo


def test_current_host_recheck_remains_the_latest_sandbox_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = HealthService(
        unavailable_contexts=tuple,
        storage=ConfigStore(
            build_instance_paths(repo_root=tmp_path, instance_dir=tmp_path / "instance")
        ),
        dashboard_assets_dir=tmp_path / "dashboard",
        setup_service=_SetupServiceStub(),
        process_boundary=ResolvedProcessBoundary(
            kind=ProcessBoundaryKind.MANAGED_PROCESS,
            guarantees=(),
            isolation_released=True,
        ),
    )
    monkeypatch.setattr(
        "perdura.infra.diagnostics.service.run_runtime_checks",
        lambda *args, **kwargs: [
            RuntimeCheckResult(
                name="sandbox",
                status=RuntimeCheckStatus.FAILED,
                code=ProcessBoundaryDegradationCode.RESTART_REQUIRED,
            )
        ],
    )
    checked = asyncio.run(service.check(HealthProfile.RUNTIME))
    assert service.latest() == checked
