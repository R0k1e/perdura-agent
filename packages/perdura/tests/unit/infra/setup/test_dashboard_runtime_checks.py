from __future__ import annotations

from pathlib import Path

import pytest
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryDegradation,
    ProcessBoundaryDegradationCode,
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.contracts.config.models import RuntimeCheckResult, RuntimeCheckStatus
from perdura.infra.config.paths import build_instance_paths
from perdura.infra.setup.playwright_runtime_probe import (
    PlaywrightProbeResult,
    PlaywrightProbeStatus,
)
from perdura.infra.setup.runtime_checks import (
    run_runtime_checks,
    sandbox_check,
    sandbox_summary,
)


class _ReadyPlaywrightProbe:
    def probe(self) -> PlaywrightProbeResult:
        return PlaywrightProbeResult(
            status=PlaywrightProbeStatus.OK,
            package_version="1.58.0",
            executable_path="/runtime/chromium",
            reason=None,
        )


class _MissingPlaywrightProbe:
    def probe(self) -> PlaywrightProbeResult:
        return PlaywrightProbeResult(
            status=PlaywrightProbeStatus.FAILED,
            package_version="1.58.0",
            executable_path="",
            reason="matching Chromium executable is absent",
        )


def test_runtime_checks_consume_direct_dashboard_assets_directory(
    tmp_path: Path,
) -> None:
    dashboard_assets_dir = tmp_path / "dashboard-assets"
    compiled_assets_dir = dashboard_assets_dir / "assets"
    compiled_assets_dir.mkdir(parents=True)
    (dashboard_assets_dir / "index.html").write_text("dashboard", encoding="utf-8")
    (compiled_assets_dir / "app.js").write_text("export {};", encoding="utf-8")
    (compiled_assets_dir / "app.css").write_text(":root {}", encoding="utf-8")
    paths = build_instance_paths(
        repo_root=tmp_path,
        instance_dir=tmp_path / "instance",
    )

    checks = run_runtime_checks(
        paths,
        dashboard_assets_dir=dashboard_assets_dir,
        playwright_probe=_ReadyPlaywrightProbe(),
    )
    dashboard_check = next(check for check in checks if check.name == "dashboard-build")

    assert dashboard_check.status is RuntimeCheckStatus.OK
    assert dashboard_check.detail == str(dashboard_assets_dir)


def test_runtime_checks_require_launchable_matching_chromium(
    tmp_path: Path,
) -> None:
    dashboard_assets_dir = tmp_path / "dashboard-assets"
    compiled_assets_dir = dashboard_assets_dir / "assets"
    compiled_assets_dir.mkdir(parents=True)
    (dashboard_assets_dir / "index.html").write_text("dashboard", encoding="utf-8")
    (compiled_assets_dir / "app.js").write_text("export {};", encoding="utf-8")
    (compiled_assets_dir / "app.css").write_text(":root {}", encoding="utf-8")
    paths = build_instance_paths(
        repo_root=tmp_path,
        instance_dir=tmp_path / "instance",
    )

    checks = run_runtime_checks(
        paths,
        dashboard_assets_dir=dashboard_assets_dir,
        playwright_probe=_MissingPlaywrightProbe(),
    )
    playwright_check = next(check for check in checks if check.name == "playwright")

    assert playwright_check.status is RuntimeCheckStatus.OPTIONAL_UNAVAILABLE
    assert playwright_check.detail == "package_version=1.58.0"
    assert playwright_check.reason == "matching Chromium executable is absent"


def test_runtime_checks_project_the_resolved_boundary_without_claiming_isolation(
    tmp_path: Path,
) -> None:
    boundary = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.MANAGED_PROCESS,
        guarantees=(),
    )
    paths = build_instance_paths(repo_root=tmp_path, instance_dir=tmp_path / "instance")
    checks = run_runtime_checks(
        paths,
        dashboard_assets_dir=tmp_path / "assets",
        playwright_probe=_MissingPlaywrightProbe(),
        process_boundary=boundary,
    )
    sandbox = next(check for check in checks if check.name == "sandbox")
    assert sandbox.status is RuntimeCheckStatus.MISSING
    assert "managed_process" in (sandbox.detail or "")
    assert sandbox.fix == "./scripts/install.sh --prepare-system"


def test_unprepared_linux_reports_its_reason_without_a_system_sandbox(
    tmp_path: Path,
) -> None:
    boundary = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.MANAGED_PROCESS,
        guarantees=(),
        degradation=ProcessBoundaryDegradation(
            code=ProcessBoundaryDegradationCode.BWRAP_NOT_FOUND,
            detail="bwrap is not available on PATH",
        ),
    )
    checks = run_runtime_checks(
        build_instance_paths(repo_root=tmp_path, instance_dir=tmp_path / "instance"),
        dashboard_assets_dir=tmp_path / "assets",
        playwright_probe=_MissingPlaywrightProbe(),
        process_boundary=boundary,
    )
    sandbox = next(check for check in checks if check.name == "sandbox")
    assert sandbox.code is ProcessBoundaryDegradationCode.BWRAP_NOT_FOUND
    assert sandbox.status is RuntimeCheckStatus.MISSING
    assert "No system sandbox" in (
        sandbox_summary(boundary, sandbox)["statement"] or ""
    )
    assert sandbox.requires_sudo


def _unavailable_linux(
    code: ProcessBoundaryDegradationCode,
) -> ResolvedProcessBoundary:
    return ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.MANAGED_PROCESS,
        guarantees=(),
        degradation=ProcessBoundaryDegradation(code=code, detail="observed"),
    )


@pytest.mark.parametrize(
    "code",
    [
        ProcessBoundaryDegradationCode.BWRAP_NOT_FOUND,
        ProcessBoundaryDegradationCode.CONSTRUCTOR_NOT_PREPARED,
        ProcessBoundaryDegradationCode.USERNS_RESTRICTED_WITHOUT_PROFILE,
    ],
)
def test_what_preparation_installs_is_repaired_by_preparation(
    code: ProcessBoundaryDegradationCode,
) -> None:
    boundary = _unavailable_linux(code)
    check = sandbox_check(boundary)
    assert check.fix == "./scripts/install.sh --prepare-system"
    assert check.requires_sudo
    summary = sandbox_summary(boundary, check)
    assert summary["state"] == "degraded"
    assert "No system sandbox" in (summary["statement"] or "")
    assert summary["reason"] == code.value
    assert check.fix in (summary["next_action"] or "")


@pytest.mark.parametrize(
    "code",
    [
        ProcessBoundaryDegradationCode.PROBE_FAILED,
        ProcessBoundaryDegradationCode.PROBE_TIMEOUT,
        ProcessBoundaryDegradationCode.EXECUTION_DENIED,
        ProcessBoundaryDegradationCode.HOME_PROBE_FAILED,
        ProcessBoundaryDegradationCode.GATEWAY_PROBE_FAILED,
    ],
)
def test_a_refusal_after_preparation_does_not_offer_preparation_again(
    code: ProcessBoundaryDegradationCode,
) -> None:
    boundary = _unavailable_linux(code)
    check = sandbox_check(boundary)
    assert check.status is RuntimeCheckStatus.MISSING
    assert check.fix == ""
    assert not check.requires_sudo
    summary = sandbox_summary(boundary, check)
    assert summary["state"] == "degraded"
    assert "No system sandbox" in (summary["statement"] or "")
    assert summary["next_action"]
    assert summary["next_action"] in (check.reason or "")


def test_an_available_sandbox_has_no_next_action() -> None:
    boundary = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.SEATBELT,
        guarantees=(
            ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
            ProcessBoundaryGuarantee.NETWORK_ISOLATION,
        ),
    )
    summary = sandbox_summary(boundary, sandbox_check(boundary))
    assert summary["state"] == "available"
    assert summary["next_action"] is None


def test_newly_available_sandbox_needs_a_host_restart(tmp_path: Path) -> None:
    checks = run_runtime_checks(
        build_instance_paths(repo_root=tmp_path, instance_dir=tmp_path / "instance"),
        dashboard_assets_dir=tmp_path / "assets",
        playwright_probe=_MissingPlaywrightProbe(),
        process_boundary=ResolvedProcessBoundary(
            kind=ProcessBoundaryKind.SEATBELT,
            guarantees=(
                ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
                ProcessBoundaryGuarantee.NETWORK_ISOLATION,
            ),
        ),
        in_force_boundary=ResolvedProcessBoundary(
            kind=ProcessBoundaryKind.MANAGED_PROCESS,
            guarantees=(),
            isolation_released=True,
        ),
    )
    sandbox = next(check for check in checks if check.name == "sandbox")
    assert sandbox.status is RuntimeCheckStatus.MISSING
    assert sandbox.code is ProcessBoundaryDegradationCode.RESTART_REQUIRED


def test_core_outcome_does_not_claim_python_alone_is_a_complete_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "perdura.infra.setup.runtime_checks.shutil.which", lambda command: None
    )
    checks = run_runtime_checks(
        build_instance_paths(repo_root=tmp_path, instance_dir=tmp_path / "instance"),
        dashboard_assets_dir=tmp_path / "assets",
        playwright_probe=_MissingPlaywrightProbe(),
        process_boundary=ResolvedProcessBoundary(
            kind=ProcessBoundaryKind.MANAGED_PROCESS, guarantees=()
        ),
    )
    by_name = {check.name: check for check in checks}
    assert by_name["python"].status is RuntimeCheckStatus.OK
    assert by_name["core"].status is RuntimeCheckStatus.MISSING
    assert "uv" in (by_name["core"].reason or "")


def test_the_self_check_fails_for_an_instance_store_this_build_refuses(
    tmp_path: Path,
) -> None:
    instance = tmp_path / "instance"
    instance.mkdir()
    paths = build_instance_paths(repo_root=tmp_path, instance_dir=instance)

    def store_check() -> RuntimeCheckResult:
        checks = run_runtime_checks(
            paths,
            dashboard_assets_dir=tmp_path / "dashboard-assets",
            playwright_probe=_ReadyPlaywrightProbe(),
        )
        return next(check for check in checks if check.name == "instance-store")

    assert store_check().status is RuntimeCheckStatus.OK

    (instance / "runtime_state").mkdir()
    refused = store_check()
    assert refused.status is RuntimeCheckStatus.FAILED
    assert refused.reason is not None
    assert "runtime_state" in refused.reason
