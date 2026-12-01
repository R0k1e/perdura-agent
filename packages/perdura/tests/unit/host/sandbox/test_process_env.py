from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest
from helpers.host_environment import real_host_execution_snapshot
from helpers.runtime_registries import build_test_provider_registry
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.process_environment import (
    SANDBOX_TEMPORARY_DIRECTORY,
    HostExecutionPolicy,
    capture_host_execution_snapshot,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.ownership import INSTANCE_CONFIGURATION_CHAIN
from perdura.abi.plugin.sandbox_bindings import BuiltinModuleSpec, CallableBindingSpec
from perdura.infra.runtime.sandbox.patches import SandboxComputeCeilings
from perdura.infra.runtime.sandbox.process_env import (
    build_patch_config,
    build_sandbox_env,
    build_task_process_environment,
    write_patch_config_file,
)
from perdura.kernel.config import SecurityConfig
from perdura.primitive.identities import (
    ContextId,
    PluginContentDigest,
    PluginName,
    RunId,
)
from perdura.primitive.logging import LogLevel
from perdura.primitive.sdk_environment import (
    LOCAL_MODEL_COST_MAP_ENV,
    LOCAL_MODEL_COST_MAP_VALUE,
)

_PROVIDER_ENV_MUTATORS = build_test_provider_registry().sandbox_env_mutators(
    chain=INSTANCE_CONFIGURATION_CHAIN
)


def test_full_access_forwards_outer_proxy_values() -> None:
    """full-access releases isolation. The old released modes collapsed into it."""

    released_mode = SandboxMode.FULL_ACCESS
    snapshot = capture_host_execution_snapshot(
        {
            "PATH": "/usr/bin",
            "HTTP_PROXY": "http://outer-http",
            "HTTPS_PROXY": "http://outer-https",
            "NO_PROXY": "localhost",
        }
    )

    build_task_process_environment(
        host_environment=snapshot,
        host_execution=HostExecutionPolicy(),
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
        workdir=None,
        runtime={},
    )
    dangerous = build_task_process_environment(
        host_environment=snapshot,
        host_execution=HostExecutionPolicy(),
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
        workdir=None,
        runtime={},
        isolation_released=released_mode.releases_isolation,
    )

    assert dangerous["HTTP_PROXY"] == "http://outer-http"
    assert dangerous["HTTPS_PROXY"] == "http://outer-https"
    assert dangerous["NO_PROXY"] == "localhost"


def test_sandbox_env_forces_local_litellm_cost_map() -> None:
    sandbox_env = build_sandbox_env(
        host_environment=real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(),
        cmd_addr="ipc://cmd",
        evt_addr="ipc://evt",
        patch_config_path=Path("/tmp/patch-config.json"),
        runtime_identity="run-1",
        blob_namespace="abcdefghijklmnopqrstuv",
        provider_env_mutators=_PROVIDER_ENV_MUTATORS,
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
    )

    assert sandbox_env[LOCAL_MODEL_COST_MAP_ENV] == LOCAL_MODEL_COST_MAP_VALUE


def test_sandbox_env_forwards_the_resolved_log_level(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERDURA_LOG_LEVEL", "DEBUG")

    sandbox_env = build_sandbox_env(
        host_environment=real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(),
        cmd_addr="ipc://cmd",
        evt_addr="ipc://evt",
        patch_config_path=Path("/tmp/patch-config.json"),
        runtime_identity="run-1",
        blob_namespace="abcdefghijklmnopqrstuv",
        provider_env_mutators=_PROVIDER_ENV_MUTATORS,
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
    )

    assert sandbox_env["PERDURA_LOG_LEVEL"] == LogLevel.DEBUG


def test_sandbox_env_normalizes_an_invalid_log_level(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERDURA_LOG_LEVEL", "not-a-level")

    sandbox_env = build_sandbox_env(
        host_environment=real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(),
        cmd_addr="ipc://cmd",
        evt_addr="ipc://evt",
        patch_config_path=Path("/tmp/patch-config.json"),
        runtime_identity="run-1",
        blob_namespace="abcdefghijklmnopqrstuv",
        provider_env_mutators=_PROVIDER_ENV_MUTATORS,
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
    )

    assert sandbox_env["PERDURA_LOG_LEVEL"] == LogLevel.INFO


def test_sandbox_env_uses_the_platform_tmp_surface_without_workdir_side_effect(
    tmp_path: Path,
) -> None:
    """`/tmp` on Linux; on macOS the Host user's own directory of `/tmp`.

    The macOS developer tools treat `TMPDIR=/tmp` as unset.
    """
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    sandbox_env = build_sandbox_env(
        host_environment=real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(),
        cmd_addr="ipc://cmd",
        evt_addr="ipc://evt",
        patch_config_path=Path("/tmp/patch-config.json"),
        runtime_identity="run-1",
        blob_namespace="abcdefghijklmnopqrstuv",
        provider_env_mutators=_PROVIDER_ENV_MUTATORS,
        workdir=workdir,
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
    )

    expected = (
        str(Path(SANDBOX_TEMPORARY_DIRECTORY).resolve() / f"perdura-{os.getuid()}")
        if sys.platform == "darwin"
        else SANDBOX_TEMPORARY_DIRECTORY
    )
    assert SANDBOX_TEMPORARY_DIRECTORY == "/tmp"
    assert (sandbox_env["TMPDIR"], sandbox_env["TEMP"], sandbox_env["TMP"]) == (
        expected,
        expected,
        expected,
    )
    status = os.lstat(expected)
    assert stat.S_ISDIR(status.st_mode)
    if sys.platform == "darwin":
        assert status.st_uid == os.getuid()
        assert stat.S_IMODE(status.st_mode) == 0o700
    assert not (workdir / ".tmp").exists()
    if sys.platform == "darwin":
        assert sandbox_env["XDG_CACHE_HOME"] == str(Path(expected) / "cache")
    else:
        assert sandbox_env["XDG_CACHE_HOME"] == SANDBOX_TEMPORARY_DIRECTORY


def test_sandbox_env_overrides_tz_from_patch_config() -> None:
    sandbox_env = build_sandbox_env(
        host_environment=real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(),
        cmd_addr="ipc://cmd",
        evt_addr="ipc://evt",
        patch_config_path=Path("/tmp/patch-config.json"),
        runtime_identity="run-1",
        blob_namespace="abcdefghijklmnopqrstuv",
        provider_env_mutators=_PROVIDER_ENV_MUTATORS,
        timezone_name="Asia/Shanghai",
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
    )

    assert sandbox_env["TZ"] == "Asia/Shanghai"


def test_sandbox_env_exports_patch_config_path_only() -> None:
    sandbox_env = build_sandbox_env(
        host_environment=real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(),
        cmd_addr="ipc://cmd",
        evt_addr="ipc://evt",
        patch_config_path=Path("/tmp/patch-config.json"),
        runtime_identity="run-1",
        blob_namespace="abcdefghijklmnopqrstuv",
        provider_env_mutators=_PROVIDER_ENV_MUTATORS,
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
    )

    # Resolved, not as written: the child is handed an address it can use under
    # a deny-default profile, where reading a symlink to learn where it points
    # is itself refused. `/tmp` is one on macOS, so asserting the literal tested
    # the platform rather than the contract.
    assert sandbox_env["PERDURA_PATCH_CONFIG_PATH"] == str(
        Path("/tmp/patch-config.json").resolve()
    )


def test_write_patch_config_file_writes_utf8_json(tmp_path) -> None:
    patch_config_path = write_patch_config_file(
        tmp_path / "bootstrap" / "run-1.json",
        patch_config={"timezone_name": "Asia/Shanghai", "message": "中文"},
    )

    assert patch_config_path.exists()
    assert patch_config_path.read_text(encoding="utf-8") == (
        '{"timezone_name": "Asia/Shanghai", "message": "中文"}'
    )


def test_patch_config_contains_only_retained_process_resource_limits(
    tmp_path: Path,
) -> None:
    security_config = SecurityConfig(
        max_var_value_len=211,
        variable_memory_hard_limit_bytes=202,
        variable_memory_top_n=9,
        variable_memory_estimate_max_depth=4,
        variable_memory_estimate_max_nodes=303,
        variable_memory_full_recompute_interval_steps=7,
        step_timeout=41.0,
        # Deliberately different from compute_ceilings below: patch_config's
        # two ceiling keys come from the resolved compute_ceilings, not from
        # security_config directly.
        rlimit_as_mb=2048.0,
        rlimit_cpu_seconds=17,
    )
    compute_ceilings = SandboxComputeCeilings(rlimit_as_mb=99.0, rlimit_cpu_seconds=7)
    patch_config = build_patch_config(
        workdir=tmp_path,
        private_root=tmp_path / ".perdura",
        runtime_artifacts_root=tmp_path / "runtime",
        environment_root=tmp_path / "runtime" / "environment",
        media_inputs_root=tmp_path / "runtime" / "media-inputs",
        security_config=security_config,
        compute_ceilings=compute_ceilings,
        high_water_mark=1000,
        builtin_module_specs=(
            BuiltinModuleSpec(
                module_name="probe",
                module_handle_factory=CallableBindingSpec(
                    module="runtime",
                    callable="build",
                    package=PluginModulePackage(
                        name=PluginName("package-transport"),
                        content_digest=PluginContentDigest("b" * 64),
                        root=tmp_path,
                        lease_lock=tmp_path / "entry.lock",
                    ),
                ),
            ),
        ),
        top_level_tool_specs=(),
        sandbox_ctx_setter_spec=None,
        context_id=ContextId("sandbox-context"),
        run_id=RunId("run-1"),
        timezone_name=None,
        tool_docs_snapshot=None,
        sandbox_profile=None,
        process_boundary_guarantees=(),
    )

    assert patch_config["rlimit_fsize_mb"] == security_config.rlimit_fsize_mb
    assert patch_config["rlimit_nofile"] == security_config.rlimit_nofile
    assert patch_config["rlimit_as_mb"] == 99.0
    assert patch_config["rlimit_cpu_seconds"] == 7
    assert patch_config["max_var_value_len"] == 211
    assert patch_config["variable_memory_hard_limit_bytes"] == 202
    assert patch_config["variable_memory_top_n"] == 9
    assert patch_config["variable_memory_estimate_max_depth"] == 4
    assert patch_config["variable_memory_estimate_max_nodes"] == 303
    assert patch_config["variable_memory_full_recompute_interval_steps"] == 7
    assert patch_config["step_timeout"] == 41.0

    # The subprocess reads this config as JSON written by write_patch_config_file,
    # so every declared limit has to survive that encoding unchanged.
    round_tripped = json.loads(json.dumps(patch_config))
    assert round_tripped["rlimit_as_mb"] == 99.0
    assert round_tripped["rlimit_cpu_seconds"] == 7
    assert round_tripped["builtin_module_specs"][0]["module_handle_factory"]["package"][
        "root"
    ] == str(tmp_path)


def test_a_sandbox_exports_no_import_path_to_the_processes_an_agent_starts() -> None:
    sandbox_env = build_sandbox_env(
        host_environment=real_host_execution_snapshot(PYTHONPATH="/host/sources"),
        host_execution=HostExecutionPolicy(),
        cmd_addr="ipc://cmd",
        evt_addr="ipc://evt",
        patch_config_path=Path("/tmp/patch-config.json"),
        runtime_identity="run-1",
        blob_namespace="abcdefghijklmnopqrstuv",
        provider_env_mutators=_PROVIDER_ENV_MUTATORS,
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
    )

    assert "PYTHONPATH" not in sandbox_env
