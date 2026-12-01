from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import pytest
from helpers.process_scratch import process_scratch_for_tests
from loguru import logger
from perdura.abi.execution.process_boundary import (
    FileEnforcementStrength,
    ProcessBoundaryDegradationCode,
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
    SandboxMode,
    resolve_run_file_enforcement_strength,
)
from perdura.abi.execution.sandbox import ProcessMode, SandboxProfile
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.process_scratch import ProcessScratch
from perdura.infra.runtime.sandbox import process_boundary_resolver
from perdura.infra.runtime.sandbox.isolation import (
    IsolationRequest,
    ProcessIsolationUnavailable,
    SeatbeltIsolation,
    select_isolation_backend,
)
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    ProcessBoundaryResolutionState,
    ProcessBoundaryResolver,
    SandboxCapabilityProbeResult,
    record_task_network_environment,
    resolve_boundary_for_mode,
)
from perdura.infra.runtime.sandbox.subprocess_launcher import (
    SandboxSubprocessKind,
    build_isolated_subprocess_cmd,
)


@pytest.fixture(autouse=True)
def _isolated_host_facts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Give each scenario its own public kernel identity for capability caching."""
    kernel = os.uname()
    monkeypatch.setattr(
        os,
        "uname",
        lambda: os.uname_result(
            (
                kernel.sysname,
                kernel.nodename,
                str(tmp_path),
                kernel.version,
                kernel.machine,
            )
        ),
    )
    monkeypatch.setattr(
        process_boundary_resolver,
        "prepared_constructor_problem",
        lambda: None,
    )


async def test_linux_without_bwrap_continues_without_a_system_sandbox(
    monkeypatch: pytest.MonkeyPatch, process_registry: ProcessRegistry
) -> None:
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_boundary_resolver.platform.system",
        lambda: "Linux",
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_boundary_resolver.shutil.which",
        lambda _: None,
    )

    resolver = ProcessBoundaryResolver(
        process_registry, scratch=process_scratch_for_tests()
    )
    boundary = await resolver.resolve()

    assert boundary.kind is ProcessBoundaryKind.MANAGED_PROCESS
    assert boundary.degradation is not None
    assert boundary.degradation.code is ProcessBoundaryDegradationCode.BWRAP_NOT_FOUND
    assert not boundary.isolation_released
    assert "No system sandbox" in boundary.degradation.detail
    assert "./scripts/install.sh --prepare-system" in boundary.degradation.detail
    assert ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION not in boundary.guarantees
    assert ProcessBoundaryGuarantee.PYTHON_CONFINEMENT in boundary.guarantees
    assert resolver.state is ProcessBoundaryResolutionState.RESOLVED_MANAGED

    task_boundary = resolve_boundary_for_mode(boundary, SandboxMode.WORKSPACE_WRITE)
    assert task_boundary.mode is SandboxMode.WORKSPACE_WRITE
    assert not task_boundary.isolation_released
    profile = SandboxProfile(profile_id="shell", process_mode=ProcessMode.ALLOW)
    assert build_isolated_subprocess_cmd(
        kind=SandboxSubprocessKind.SHELL,
        base_cmd=("/bin/sh",),
        workdir=Path("/tmp"),
        runtime_identity="unprepared-linux",
        process_boundary=task_boundary,
        sandbox_profile=profile,
    ) == ["/bin/sh"]


@pytest.mark.parametrize("home_ready,gateway_ready", [(False, True), (True, False)])
async def test_linux_partial_boundary_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    process_registry: ProcessRegistry,
    home_ready: bool,
    gateway_ready: bool,
) -> None:
    monkeypatch.setattr(process_boundary_resolver.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        process_boundary_resolver.shutil, "which", lambda _: "/usr/bin/bwrap"
    )

    async def complete(*args, **kwargs) -> SandboxCapabilityProbeResult:
        return SandboxCapabilityProbeResult(returncode=0, stderr="")

    async def home(*args, **kwargs) -> bool:
        return home_ready

    async def gateway(*args, **kwargs) -> bool:
        return gateway_ready

    monkeypatch.setattr(
        process_boundary_resolver, "probe_os_sandbox_capabilities", complete
    )
    monkeypatch.setattr(process_boundary_resolver, "probe_copy_on_write_home", home)
    monkeypatch.setattr(
        process_boundary_resolver, "probe_task_network_gateway", gateway
    )
    boundary = await ProcessBoundaryResolver(
        process_registry, scratch=process_scratch_for_tests()
    ).resolve()
    assert boundary.kind is ProcessBoundaryKind.MANAGED_PROCESS
    assert boundary.degradation is not None
    assert boundary.degradation.code.value == (
        "home_probe_failed" if not home_ready else "gateway_probe_failed"
    )
    selected = resolve_boundary_for_mode(boundary, SandboxMode.WORKSPACE_WRITE)
    assert selected.mode is SandboxMode.WORKSPACE_WRITE
    assert not selected.isolation_released
    assert "No system sandbox" in (boundary.degradation.detail or "")


async def test_bwrap_probe_failure_reports_unavailable(
    monkeypatch: pytest.MonkeyPatch, process_registry: ProcessRegistry
) -> None:
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_boundary_resolver.platform.system",
        lambda: "Linux",
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_boundary_resolver.shutil.which",
        lambda _: "/usr/bin/bwrap",
    )

    async def _probe(*_args, **_kwargs) -> SandboxCapabilityProbeResult:
        return SandboxCapabilityProbeResult(
            returncode=1, stderr="user namespace denied"
        )

    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_boundary_resolver.probe_os_sandbox_capabilities",
        _probe,
    )
    resolver = ProcessBoundaryResolver(
        process_registry, scratch=process_scratch_for_tests()
    )
    boundary = await resolver.resolve()

    assert boundary.kind is ProcessBoundaryKind.MANAGED_PROCESS
    assert boundary.degradation is not None
    assert boundary.degradation.code is ProcessBoundaryDegradationCode.PROBE_FAILED
    assert "user namespace denied" in boundary.degradation.detail
    assert resolver.state is ProcessBoundaryResolutionState.RESOLVED_MANAGED


async def test_complete_bwrap_profile_is_probed_once_and_selected(
    monkeypatch: pytest.MonkeyPatch, process_registry: ProcessRegistry
) -> None:
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_boundary_resolver.platform.system",
        lambda: "Linux",
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_boundary_resolver.shutil.which",
        lambda _: "/usr/bin/bwrap",
    )

    async def _probe(
        kind: ProcessBoundaryKind,
        path: str,
        *,
        process_registry: ProcessRegistry,
        scratch: ProcessScratch,
    ) -> SandboxCapabilityProbeResult:
        del process_registry, scratch
        return SandboxCapabilityProbeResult(returncode=0, stderr="")

    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_boundary_resolver.probe_os_sandbox_capabilities",
        _probe,
    )

    async def task_probe(*args, **kwargs) -> bool:
        return True

    monkeypatch.setattr(
        process_boundary_resolver, "probe_copy_on_write_home", task_probe
    )
    monkeypatch.setattr(
        process_boundary_resolver, "probe_task_network_gateway", task_probe
    )
    resolver = ProcessBoundaryResolver(
        process_registry, scratch=process_scratch_for_tests()
    )
    resolved = await asyncio.gather(*(resolver.resolve() for _ in range(4)))
    boundary = resolved[0]

    assert boundary.kind is ProcessBoundaryKind.BWRAP
    assert all(candidate is boundary for candidate in resolved)
    assert ProcessBoundaryGuarantee.NETWORK_ISOLATION in boundary.guarantees
    assert resolver.state is ProcessBoundaryResolutionState.RESOLVED_OS


async def test_complete_seatbelt_profile_is_probed_and_selected(
    monkeypatch: pytest.MonkeyPatch, process_registry: ProcessRegistry
) -> None:
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_boundary_resolver.platform.system",
        lambda: "Darwin",
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_boundary_resolver.shutil.which",
        lambda _: "/usr/bin/sandbox-exec",
    )

    async def _probe(
        kind: ProcessBoundaryKind,
        path: str,
        *,
        process_registry: ProcessRegistry,
        scratch: ProcessScratch,
    ) -> SandboxCapabilityProbeResult:
        del process_registry, scratch
        return SandboxCapabilityProbeResult(returncode=0, stderr="")

    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_boundary_resolver.probe_os_sandbox_capabilities",
        _probe,
    )
    resolver = ProcessBoundaryResolver(
        process_registry, scratch=process_scratch_for_tests()
    )

    boundary = await resolver.resolve()

    assert boundary.kind is ProcessBoundaryKind.SEATBELT
    assert ProcessBoundaryGuarantee.NETWORK_ISOLATION in boundary.guarantees
    assert resolver.state is ProcessBoundaryResolutionState.RESOLVED_OS


async def test_seatbelt_probe_failure_selects_truthful_managed_degradation(
    monkeypatch: pytest.MonkeyPatch,
    process_registry: ProcessRegistry,
) -> None:
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_boundary_resolver.platform.system",
        lambda: "Darwin",
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_boundary_resolver.shutil.which",
        lambda _: "/usr/bin/sandbox-exec",
    )

    async def _probe(*_args, **_kwargs) -> SandboxCapabilityProbeResult:
        return SandboxCapabilityProbeResult(
            returncode=1,
            stderr="network-outbound unix-socket denied",
            command_summary=(
                "/usr/bin/sandbox-exec",
                "-p",
                "<inline-profile>",
                "/venv/bin/python",
            ),
            rendered_profile="(version 1)\n(deny default)\n",
        )

    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_boundary_resolver.probe_os_sandbox_capabilities",
        _probe,
    )
    resolver = ProcessBoundaryResolver(
        process_registry, scratch=process_scratch_for_tests()
    )

    boundary = await resolver.resolve()

    assert boundary.kind is ProcessBoundaryKind.MANAGED_PROCESS
    assert boundary.degradation is not None
    assert (
        boundary.degradation.code
        is ProcessBoundaryDegradationCode.SEATBELT_PROBE_FAILED
    )
    assert "network-outbound unix-socket denied" in boundary.degradation.detail
    assert "<inline-profile>" in boundary.degradation.detail
    assert "(deny default)" in boundary.degradation.detail
    assert not resolve_boundary_for_mode(
        boundary, SandboxMode.WORKSPACE_WRITE
    ).isolation_released
    assert ProcessBoundaryGuarantee.NETWORK_ISOLATION not in boundary.guarantees


def test_managed_renderer_allows_bootstrap_without_network_guarantee(
    tmp_path: Path,
) -> None:
    boundary = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.MANAGED_PROCESS,
        guarantees=(ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,),
    )
    request = IsolationRequest(
        base_cmd=("/venv/bin/python", "-m", "perdura.infra.runtime.sandbox.bootstrap"),
        workdir=tmp_path,
        runtime_identity="task-1",
        sandbox_profile=SandboxProfile(profile_id="default"),
    )

    assert select_isolation_backend(boundary).isolate(request) == request.base_cmd


def test_bwrap_renderer_rejects_denied_without_resolved_network_guarantee(
    tmp_path: Path,
) -> None:
    boundary = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.BWRAP,
        executable=Path("/usr/bin/bwrap"),
        guarantees=(
            ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
            ProcessBoundaryGuarantee.PRIVATE_TMP,
            ProcessBoundaryGuarantee.USER_NAMESPACE,
            ProcessBoundaryGuarantee.PID_NAMESPACE,
            ProcessBoundaryGuarantee.IPC_NAMESPACE,
            ProcessBoundaryGuarantee.NO_NEW_PRIVILEGES,
            ProcessBoundaryGuarantee.CAPABILITY_DROP,
            ProcessBoundaryGuarantee.NATIVE_SECCOMP,
        ),
    )
    request = IsolationRequest(
        base_cmd=("/bin/true",),
        workdir=tmp_path,
        runtime_identity="task-1",
        sandbox_profile=SandboxProfile(profile_id="default"),
    )

    with pytest.raises(ProcessIsolationUnavailable):
        select_isolation_backend(boundary).isolate(request)


def test_managed_renderer_rejects_explicit_missing_guarantee_before_spawn(
    tmp_path: Path,
) -> None:
    boundary = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.MANAGED_PROCESS,
        guarantees=(ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,),
    )
    request = IsolationRequest(
        base_cmd=("/bin/true",),
        workdir=tmp_path,
        runtime_identity="task-denied",
        required_guarantees=(ProcessBoundaryGuarantee.NETWORK_ISOLATION,),
    )

    with pytest.raises(
        ProcessIsolationUnavailable,
        match=r"missing=.*network_isolation",
    ):
        select_isolation_backend(boundary).isolate(request)


def test_a_managed_boundary_runs_the_shell_without_an_os_wrapper(
    tmp_path: Path,
) -> None:
    """An unavailable OS sandbox does not refuse the launch.

    The old test required ``filesystem_isolation`` and refused the shell.
    That refusal is removed: the managed lane continues, and Perdura's own
    write-scope checks remain.
    """

    boundary = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.MANAGED_PROCESS,
        guarantees=(ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,),
    )
    profile = SandboxProfile(profile_id="shell", process_mode=ProcessMode.ALLOW)

    assert build_isolated_subprocess_cmd(
        kind=SandboxSubprocessKind.SHELL,
        base_cmd=("/bin/sh",),
        workdir=tmp_path,
        runtime_identity="task-shell",
        process_boundary=boundary,
        sandbox_profile=profile,
    ) == ["/bin/sh"]


def _startup_records(boundary: ResolvedProcessBoundary) -> list[str]:
    """Every startup line this Host writes about the Task network environment."""

    written: list[str] = []
    sink = logger.add(written.append, format="{message}", level="INFO")
    try:
        record_task_network_environment(boundary)
    finally:
        logger.remove(sink)
    return written


def test_a_platform_that_isolates_the_task_network_records_that_it_does() -> None:
    boundary = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.BWRAP,
        executable=Path("/usr/bin/bwrap"),
        guarantees=(
            ProcessBoundaryGuarantee.NETWORK_ISOLATION,
            ProcessBoundaryGuarantee.ISOLATED_TASK_NETWORK,
        ),
    )

    [record] = _startup_records(boundary)

    assert boundary.isolates_the_task_network
    assert "isolated_task_network=true" in record
    assert "bwrap" in record


async def test_linux_without_bwrap_does_not_advertise_landlock(
    monkeypatch: pytest.MonkeyPatch, process_registry: ProcessRegistry
) -> None:
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_boundary_resolver.platform.system",
        lambda: "Linux",
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_boundary_resolver.shutil.which",
        lambda _: None,
    )

    resolver = ProcessBoundaryResolver(
        process_registry, scratch=process_scratch_for_tests()
    )
    boundary = await resolver.resolve()

    assert boundary.kind is ProcessBoundaryKind.MANAGED_PROCESS
    assert not boundary.isolation_released
    assert boundary.degradation is not None
    assert (
        resolve_run_file_enforcement_strength(boundary.guarantees)
        is FileEnforcementStrength.DEGRADED_PYTHON_ONLY
    )
    assert ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION not in boundary.guarantees


def test_a_managed_capability_stays_managed_for_a_confined_mode() -> None:
    capability = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.MANAGED_PROCESS,
        guarantees=(
            ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
            ProcessBoundaryGuarantee.PYTHON_CONFINEMENT,
        ),
        degradation=None,
    )

    boundary = resolve_boundary_for_mode(capability, SandboxMode.READ_ONLY)

    assert boundary.kind is ProcessBoundaryKind.MANAGED_PROCESS
    assert boundary.mode is SandboxMode.READ_ONLY
    assert not boundary.isolation_released
    assert (
        resolve_run_file_enforcement_strength(boundary.guarantees)
        is FileEnforcementStrength.DEGRADED_PYTHON_ONLY
    )


def test_full_access_releases_the_os_sandbox_without_a_host_probe() -> None:
    capability = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.BWRAP,
        executable=Path("/usr/bin/bwrap"),
        guarantees=(ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,),
    )

    from_capability = resolve_boundary_for_mode(capability, SandboxMode.FULL_ACCESS)
    without_probe = resolve_boundary_for_mode(None, SandboxMode.FULL_ACCESS)

    for boundary in (from_capability, without_probe):
        assert boundary.kind is ProcessBoundaryKind.MANAGED_PROCESS
        assert boundary.mode is SandboxMode.FULL_ACCESS
        assert boundary.isolation_released
        assert ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION not in boundary.guarantees
        assert ProcessBoundaryGuarantee.PYTHON_CONFINEMENT not in boundary.guarantees
        assert boundary.degradation is not None
        assert boundary.degradation.code is ProcessBoundaryDegradationCode.UNSANDBOXED
        assert boundary.degradation.detail == "full-access runs with no OS sandbox"


def test_a_platform_without_it_records_the_absence_and_never_calls_it_isolation() -> (
    None
):
    """The residual exposure is an operator's decision, so it is theirs to read.

    `NETWORK_ISOLATION` is proven here and states only that no external route
    exists. The startup record therefore has to name what stays reachable
    rather than repeat a guarantee that answers a different question.
    """

    boundary = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.SEATBELT,
        executable=Path("/usr/bin/sandbox-exec"),
        guarantees=(ProcessBoundaryGuarantee.NETWORK_ISOLATION,),
    )

    [record] = _startup_records(boundary)
    levels: list[str] = []
    sink = logger.add(lambda m: levels.append(m.record["level"].name), level="DEBUG")
    try:
        record_task_network_environment(boundary)
    finally:
        logger.remove(sink)

    assert levels == ["INFO"]
    assert not boundary.isolates_the_task_network
    assert "[process-boundary]" in record
    assert boundary.kind.value in record
    assert "loopback" in record
    assert len(record.strip().splitlines()) == 1


@dataclass
class _SeatbeltProbes:
    """What each Seatbelt probe child answers, in turn, and which ran."""

    answers: list[SandboxCapabilityProbeResult] = field(default_factory=list)
    launched: list[SandboxCapabilityProbeResult] = field(default_factory=list)


@pytest.fixture
def seatbelt_probes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _SeatbeltProbes:
    sandbox_exec = tmp_path / "sandbox-exec"
    sandbox_exec.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_boundary_resolver.platform.system",
        lambda: "Darwin",
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_boundary_resolver.shutil.which",
        lambda _: str(sandbox_exec),
    )
    probes = _SeatbeltProbes()

    async def _probe(*_args: object, **_kwargs: object) -> SandboxCapabilityProbeResult:
        answer = probes.answers.pop(0)
        probes.launched.append(answer)
        return answer

    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.process_boundary_resolver.probe_os_sandbox_capabilities",
        _probe,
    )
    return probes


async def _start_host(process_registry: ProcessRegistry) -> ResolvedProcessBoundary:
    return await ProcessBoundaryResolver(
        process_registry, scratch=process_scratch_for_tests()
    ).resolve()


_PROVEN = SandboxCapabilityProbeResult(returncode=0, stderr="")
_REFUSED = SandboxCapabilityProbeResult(returncode=1, stderr="denied")


@pytest.mark.parametrize("succeeds", [True, False])
async def test_concurrent_hosts_join_one_seatbelt_probe(
    seatbelt_probes: _SeatbeltProbes,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
    succeeds: bool,
) -> None:
    entered = anyio.Event()
    release = anyio.Event()
    attempts: list[ProcessBoundaryKind] = []

    async def probe(kind: ProcessBoundaryKind, *args: object, **kwargs: object):
        attempts.append(kind)
        entered.set()
        await release.wait()
        return _PROVEN if succeeds else _REFUSED

    monkeypatch.setattr(
        process_boundary_resolver, "probe_os_sandbox_capabilities", probe
    )
    first = asyncio.create_task(_start_host(process_registry))
    await entered.wait()
    second = asyncio.create_task(_start_host(process_registry))
    await anyio.wait_all_tasks_blocked()
    release.set()
    boundaries = await asyncio.gather(first, second)
    assert attempts == [ProcessBoundaryKind.SEATBELT]
    assert boundaries[0] == boundaries[1]
    later = await _start_host(process_registry)
    assert later == boundaries[0]
    assert len(attempts) == (1 if succeeds else 2)


async def test_a_second_host_of_the_process_reuses_the_proven_seatbelt_probe(
    seatbelt_probes: _SeatbeltProbes,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seatbelt_probes.answers.extend((_PROVEN, _PROVEN))

    first = await _start_host(process_registry)
    second = await _start_host(process_registry)
    probes_for_two_hosts = len(seatbelt_probes.launched)

    render = SeatbeltIsolation.isolate

    def render_with_one_more_rule(
        backend: SeatbeltIsolation,
        request: IsolationRequest,
    ) -> tuple[str, ...]:
        command = render(backend, request)
        return (*command[:2], f"{command[2]}\n(allow file-read-metadata)", *command[3:])

    monkeypatch.setattr(SeatbeltIsolation, "isolate", render_with_one_more_rule)
    third = await _start_host(process_registry)

    assert first.kind is ProcessBoundaryKind.SEATBELT
    assert second.guarantees == first.guarantees
    assert probes_for_two_hosts == 1
    assert third.guarantees == first.guarantees
    assert seatbelt_probes.launched == [_PROVEN, _PROVEN]


async def test_a_failed_seatbelt_probe_is_probed_again_by_the_next_host(
    seatbelt_probes: _SeatbeltProbes,
    process_registry: ProcessRegistry,
) -> None:
    seatbelt_probes.answers.extend((_REFUSED, _PROVEN))

    degraded = await _start_host(process_registry)
    proven = await _start_host(process_registry)

    assert degraded.kind is ProcessBoundaryKind.MANAGED_PROCESS
    assert proven.kind is ProcessBoundaryKind.SEATBELT
    assert seatbelt_probes.launched == [_REFUSED, _PROVEN]


async def test_linux_refuses_an_unprepared_constructor_before_probing(
    monkeypatch: pytest.MonkeyPatch, process_registry: ProcessRegistry
) -> None:
    monkeypatch.setattr(process_boundary_resolver.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        process_boundary_resolver.shutil, "which", lambda _: "/usr/bin/bwrap"
    )
    monkeypatch.setattr(
        process_boundary_resolver,
        "prepared_constructor_problem",
        lambda: (
            ProcessBoundaryDegradationCode.CONSTRUCTOR_NOT_PREPARED,
            "installed source differs",
        ),
    )
    boundary = await ProcessBoundaryResolver(
        process_registry, scratch=process_scratch_for_tests()
    ).resolve()
    assert not boundary.isolation_released
    assert boundary.degradation is not None
    assert (
        boundary.degradation.code
        is ProcessBoundaryDegradationCode.CONSTRUCTOR_NOT_PREPARED
    )
    assert "No system sandbox" in boundary.degradation.detail
    assert "./scripts/install.sh --prepare-system" in boundary.degradation.detail
