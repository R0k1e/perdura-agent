"""A registered Provider is not an installed CLI, and neither implies the other.

Two authorities answer two different questions. The Provider registry answers
"can this instance run inference under this name", from registrations and
credentials. The effective `PATH` answers "does this executable exist", and only
the child process can answer it. Nothing bridges them: a Provider never puts a
binary on `PATH`, and a binary on `PATH` never becomes a Provider.

The consequence the agent sees is deliberately unremarkable. A missing CLI is
exit 127 with the shell's own message — an ordinary command failure, not an
infrastructure fault, not a denied boundary, and not a trigger for anything to be
installed on the agent's behalf.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.host_environment import real_host_execution_snapshot
from helpers.mock_provider import MockLLMService
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.runtime_registries import build_test_provider_registry
from perdura.abi.execution.process_environment import HostExecutionPolicy
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.plugin.ownership import (
    INSTANCE_CONFIGURATION_CHAIN,
    INSTANCE_CONTRIBUTION_OWNER,
)
from perdura.abi.plugin.provider import (
    ILLMService,
    ModelListSource,
    ProviderCapability,
    ProviderInferenceConfig,
    ProviderModelListRequest,
    ProviderModelListResult,
    ProviderModelOption,
    ProviderSpec,
    WireProtocol,
)
from perdura.abi.tool.results import ShellResult
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.config.provider_models import list_provider_models
from perdura.infra.runtime.sandbox.boundary_violation import detect_boundary_violation
from perdura.infra.runtime.sandbox.shell import PersistentShell

_ABSENT_EXECUTABLE = "definitely-not-installed-cli"
_PRESENT_EXECUTABLE = "env"
_COMMAND_TIMEOUT_SECONDS = 20
_MISSING_COMMAND_EXIT_CODE = 127


def _mock_service(config: ProviderInferenceConfig, model_name: str) -> ILLMService:
    return MockLLMService(config, model_name)


def _probe_provider_spec() -> ProviderSpec:
    """A Provider registered under a name that is definitely not on `PATH`."""

    return ProviderSpec(
        name="availability-probe-provider",
        provider_names=(_ABSENT_EXECUTABLE,),
        catalog_provider_names=(_ABSENT_EXECUTABLE,),
        capabilities=(
            ProviderCapability(
                provider_name=_ABSENT_EXECUTABLE,
                model_lister=lambda request: _probe_models(request),
                wire_protocol=WireProtocol.OPENAI_CHAT_COMPLETIONS,
            ),
        ),
        description="Availability probe provider.",
        factory=_mock_service,
    )


def _probe_models(request: ProviderModelListRequest) -> ProviderModelListResult:
    del request
    return ProviderModelListResult(
        models=(ProviderModelOption(model_name="probe-model"),),
        source=ModelListSource.DYNAMIC,
    )


def _registry_with_probe_provider() -> PluginRegistry:
    providers = build_test_provider_registry()
    providers.register(
        _probe_provider_spec(),
        owner="instance:instance:availability-probe:1.0.0",
        scope=INSTANCE_CONTRIBUTION_OWNER,
    )
    registry = PluginRegistry()
    registry.provider_registry = providers
    return registry


async def _run(shell: PersistentShell, command: tuple[str, ...]) -> ShellResult:
    return await shell.execute(command, _COMMAND_TIMEOUT_SECONDS)


async def test_a_registered_provider_name_is_still_a_missing_executable(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    registry = _registry_with_probe_provider()

    models = await list_provider_models(
        _ABSENT_EXECUTABLE,
        resolve_capability=registry.resolve_provider_capability,
    )
    assert models.source is ModelListSource.DYNAMIC
    assert [option.model_name for option in models.models] == ["probe-model"]

    shell = PersistentShell(
        host_environment=real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(),
        bwrap_cmd=None,
        registry=process_registry,
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
    )
    shell.start(str(tmp_path))
    try:
        resolved = (await _run(shell, ("command", "-v", _ABSENT_EXECUTABLE))).exit_code
        ran = (await _run(shell, (_ABSENT_EXECUTABLE, "--version"))).exit_code
    finally:
        await shell.stop()

    assert resolved != 0, (
        f"{_ABSENT_EXECUTABLE!r} must not exist on PATH for this test to mean anything"
    )
    assert ran == _MISSING_COMMAND_EXIT_CODE

    still_available = await list_provider_models(
        _ABSENT_EXECUTABLE,
        resolve_capability=registry.resolve_provider_capability,
    )
    assert still_available.source is ModelListSource.DYNAMIC


async def test_an_executable_on_path_is_not_a_provider(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    registry = _registry_with_probe_provider()

    shell = PersistentShell(
        host_environment=real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(),
        bwrap_cmd=None,
        registry=process_registry,
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
    )
    shell.start(str(tmp_path))
    try:
        resolved = (await _run(shell, ("command", "-v", _PRESENT_EXECUTABLE))).exit_code
    finally:
        await shell.stop()

    assert resolved == 0, f"{_PRESENT_EXECUTABLE!r} must exist on PATH"

    assert registry.resolve_provider_capability(_PRESENT_EXECUTABLE) is None
    assert (
        _PRESENT_EXECUTABLE
        not in registry.provider_registry.list_catalog_provider_names(
            chain=INSTANCE_CONFIGURATION_CHAIN
        )
    )
    models = await list_provider_models(
        _PRESENT_EXECUTABLE,
        resolve_capability=registry.resolve_provider_capability,
    )
    assert models.source is ModelListSource.UNAVAILABLE


async def test_a_missing_cli_is_an_ordinary_command_failure(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    shell = PersistentShell(
        host_environment=real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(),
        bwrap_cmd=None,
        registry=process_registry,
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
    )
    shell.start(str(tmp_path))
    try:
        path_before = shell.get_env()["PATH"]
        missing = await _run(shell, (_ABSENT_EXECUTABLE, "--help"))
        healthy = await _run(shell, ("printf", "still-alive"))
        still_absent = (
            await _run(shell, ("command", "-v", _ABSENT_EXECUTABLE))
        ).exit_code
        path_after = shell.get_env()["PATH"]
    finally:
        await shell.stop()

    assert missing.exit_code == _MISSING_COMMAND_EXIT_CODE
    assert missing.stdout == ""
    assert _ABSENT_EXECUTABLE in missing.stderr

    # The session survived the failure, so 127 is the child's status rather than a
    # shell that never started.
    assert healthy.exit_code == 0
    assert healthy.stdout == "still-alive"

    assert (
        detect_boundary_violation(
            exit_code=missing.exit_code,
            stderr=missing.stderr,
            writable_roots=(str(tmp_path),),
            cwd=str(tmp_path),
            process_boundary=SHARED_LOOPBACK_BOUNDARY,
        )
        is None
    ), "a missing executable is not a denied boundary and files no access request"

    # Nothing was installed on the agent's behalf, and nothing was added to PATH.
    assert still_absent != 0
    assert path_after == path_before


async def test_provider_registration_never_changes_the_shell_path(
    tmp_path: Path,
) -> None:
    registry = _registry_with_probe_provider()
    assert registry.resolve_provider_capability(_ABSENT_EXECUTABLE) is not None

    shell = PersistentShell(
        host_environment=real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(),
        bwrap_cmd=None,
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
    )
    shell.start(str(tmp_path))
    try:
        path_value = shell.get_env()["PATH"]
    finally:
        await shell.stop()

    provider_names = registry.provider_registry.list_catalog_provider_names(
        chain=INSTANCE_CONFIGURATION_CHAIN
    )
    directories = tuple(path_value.split(":"))
    assert all(
        not directory.rstrip("/").endswith(f"/{name}")
        for directory in directories
        for name in provider_names
    ), (
        "no Provider contributes a PATH entry: "
        f"path={path_value} providers={provider_names}"
    )


pytestmark = pytest.mark.contract_family("runtime.provider")
