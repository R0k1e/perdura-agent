from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from collections.abc import Mapping, MutableMapping
from io import StringIO
from pathlib import Path
from typing import Any

from dotenv.main import with_warn_for_invalid_lines
from dotenv.parser import parse_stream
from dotenv.variables import parse_variables
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.process_environment import (
    PERDURA_BLOB_NAMESPACE_ENV,
    PERDURA_BOOT_REQUESTED_AT_NS_ENV,
    PERDURA_PATCH_CONFIG_PATH_ENV,
    PERDURA_RUNTIME_IDENTITY_ENV,
    PERDURA_ZMQ_CMD_ADDR_ENV,
    PERDURA_ZMQ_EVT_ADDR_ENV,
    PROXY_ENVIRONMENT_NAMES,
    SANDBOX_TEMPORARY_DIRECTORY,
    HostExecutionPolicy,
    HostExecutionSnapshot,
    compose_task_process_environment,
    select_inherited_environment,
)
from perdura.abi.execution.sandbox import (
    ProcessMode,
    SandboxProfile,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.plugin.provider import ProviderSandboxEnvMutator
from perdura.abi.plugin.sandbox_bindings import (
    BuiltinModuleSpec,
    CallableBindingSpec,
    ToolClassSpec,
)
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.infra.config.host_environment import (
    COVERAGE_FILE_ENV,
    COVERAGE_PROCESS_START_ENV,
)
from perdura.infra.runtime.sandbox.patches import SandboxComputeCeilings
from perdura.infra.runtime.sandbox.temp_root import ensure_user_temporary_directory
from perdura.kernel.config import SecurityConfig
from perdura.primitive.durable_io import make_directories
from perdura.primitive.identities import ContextId, RunId
from perdura.primitive.logging import PERDURA_LOG_LEVEL_ENV, normalize_log_level

# The interpreter of a Perdura-launched Python process is chosen by the runtime,
# not inherited: a Host import path or virtual environment reaching the child
# would let Host distributions shadow the Task environment the runtime just
# provisioned and validated.
_INTERPRETER_SELECTION_ENV_NAMES: tuple[str, ...] = (
    "PYTHONPATH",
    "PYTHONHOME",
    "VIRTUAL_ENV",
)


_XDG_CACHE_HOME_ENV = "XDG_CACHE_HOME"
_TASK_CACHE_DIRECTORY = "cache"


def _apply_provider_sandbox_env_mutations(
    env: MutableMapping[str, str],
    provider_env_mutators: tuple[ProviderSandboxEnvMutator, ...],
) -> None:
    for mutator in provider_env_mutators:
        mutator(env)


def _captured_dotenv_layer(
    text: str | None, inherited: Mapping[str, str]
) -> dict[str, str]:
    if text is None:
        return {}
    assignments = with_warn_for_invalid_lines(parse_stream(StringIO(text)))
    interpolation: dict[str, str | None] = dict(inherited)
    resolved: dict[str, str] = {}
    for assignment in assignments:
        name = assignment.key
        if name is None:
            continue
        value = assignment.value
        if value is None:
            interpolation[name] = None
            resolved.pop(name, None)
            continue
        expanded = "".join(
            atom.resolve(interpolation) for atom in parse_variables(value)
        )
        interpolation[name] = expanded
        resolved[name] = expanded
    return resolved


def build_task_process_environment(
    *,
    host_environment: HostExecutionSnapshot,
    host_execution: HostExecutionPolicy,
    task_dotenv: CapturedTaskDotenv,
    workdir: Path | str | None,
    runtime: Mapping[str, str | None],
    invocation: Mapping[str, str] | None = None,
    secrets: Mapping[str, str] | None = None,
    isolation_released: bool = False,
    guarantee_executables: bool = False,
) -> dict[str, str]:
    """Compose admitted text layers without reopening paths or live Host env."""
    inherited = select_inherited_environment(host_environment, host_execution)
    job = _captured_dotenv_layer(task_dotenv.job_text, inherited)
    task = _captured_dotenv_layer(task_dotenv.task_text, {**inherited, **job})
    effective_runtime: dict[str, str | None] = dict(
        _released_proxy_environment(host_environment, isolation_released)
    )
    effective_runtime.update(runtime)
    effective_runtime.update(_task_private_temporary_dir(workdir))
    return compose_task_process_environment(
        snapshot=host_environment,
        policy=host_execution,
        job_dotenv=job,
        task_dotenv=task,
        invocation=invocation,
        secrets=secrets,
        runtime=effective_runtime,
        guarantee_executables=guarantee_executables,
    )


def _released_proxy_environment(
    host_environment: HostExecutionSnapshot,
    isolation_released: bool,
) -> dict[str, str]:
    """Expose the outer proxy route only for a mode that releases isolation."""

    if not isolation_released:
        return {}
    host = host_environment.mapping()
    return {name: host[name] for name in PROXY_ENVIRONMENT_NAMES if name in host}


def build_patch_config(
    *,
    workdir: Path,
    private_root: Path,
    runtime_artifacts_root: Path,
    environment_root: Path,
    media_inputs_root: Path,
    security_config: SecurityConfig,
    compute_ceilings: SandboxComputeCeilings,
    high_water_mark: int,
    builtin_module_specs: tuple[BuiltinModuleSpec, ...],
    top_level_tool_specs: tuple[ToolClassSpec, ...],
    sandbox_ctx_setter_spec: CallableBindingSpec | None,
    context_id: ContextId,
    run_id: RunId | None,
    timezone_name: str | None,
    tool_docs_snapshot: ToolDocsSnapshot | None,
    sandbox_profile: SandboxProfile | None,
    process_boundary_guarantees: tuple[str, ...],
    sandbox_mode: SandboxMode = SandboxMode.WORKSPACE_WRITE,
    isolation_released: bool = False,
    shared_blob_journal_directory: Path | None = None,
) -> dict[str, Any]:
    return {
        "type": "patch_config",
        "workdir": str(workdir.resolve()),
        "private_root": str(private_root.resolve()),
        "runtime_artifacts_root": str(runtime_artifacts_root.resolve()),
        "environment_root": str(environment_root.resolve()),
        "media_inputs_root": str(media_inputs_root.resolve()),
        "process_boundary_guarantees": list(process_boundary_guarantees),
        "sandbox_mode": sandbox_mode.value,
        "isolation_released": isolation_released,
        # A read-only runtime path is readable at every boundary; this is the
        # in-process one's view of it.
        "file_grants": []
        if sandbox_profile is None
        else [item.model_dump(mode="json") for item in sandbox_profile.file_grants],
        "file_refusals": []
        if sandbox_profile is None
        else [item.model_dump(mode="json") for item in sandbox_profile.file_refusals],
        "file_protected_write_roots": []
        if sandbox_profile is None
        else list(sandbox_profile.file_protected_write_roots),
        "file_read_roots": (
            [*sandbox_profile.file_read_roots, *sandbox_profile.read_only_paths]
            if sandbox_profile is not None
            else []
        ),
        "runtime_ro_paths": (
            list(sandbox_profile.read_only_paths) if sandbox_profile is not None else []
        ),
        "file_write_roots": (
            list(sandbox_profile.file_write_roots)
            if sandbox_profile is not None
            else []
        ),
        "file_excluded_roots": (
            list(sandbox_profile.file_excluded_roots)
            if sandbox_profile is not None
            else []
        ),
        "file_scoped_roots": (
            list(sandbox_profile.file_scoped_roots)
            if sandbox_profile is not None
            else []
        ),
        "process_home": (
            None
            if sandbox_profile is None or sandbox_profile.process_home is None
            else sandbox_profile.process_home.model_dump(mode="json")
        ),
        "file_scoped_grants": (
            list(sandbox_profile.file_scoped_grants)
            if sandbox_profile is not None
            else []
        ),
        "process_mode": (
            ProcessMode.ALLOW if isolation_released else ProcessMode.DENY
        ).value,
        "shared_blob_journal_directory": (
            str(shared_blob_journal_directory.resolve())
            if shared_blob_journal_directory is not None
            else None
        ),
        "max_var_value_len": security_config.max_var_value_len,
        "high_water_mark": high_water_mark,
        "sandbox_silence_timeout": security_config.sandbox_silence_timeout,
        "rlimit_fsize_mb": security_config.rlimit_fsize_mb,
        "rlimit_nofile": security_config.rlimit_nofile,
        "rlimit_as_mb": compute_ceilings.rlimit_as_mb,
        "rlimit_cpu_seconds": compute_ceilings.rlimit_cpu_seconds,
        "entropy_pool_bytes": security_config.entropy_pool_bytes,
        "write_capture_threshold_bytes": security_config.write_capture_threshold_bytes,
        "builtin_module_specs": [
            spec.model_dump(mode="json") for spec in builtin_module_specs
        ],
        "top_level_tool_specs": [
            spec.model_dump(mode="json") for spec in top_level_tool_specs
        ],
        "sandbox_ctx_setter_spec": (
            sandbox_ctx_setter_spec.model_dump(mode="json")
            if sandbox_ctx_setter_spec is not None
            else None
        ),
        "step_timeout": security_config.step_timeout,
        "variable_memory_hard_limit_bytes": security_config.variable_memory_hard_limit_bytes,
        "variable_memory_top_n": security_config.variable_memory_top_n,
        "variable_memory_estimate_max_depth": security_config.variable_memory_estimate_max_depth,
        "variable_memory_estimate_max_nodes": security_config.variable_memory_estimate_max_nodes,
        "variable_memory_full_recompute_interval_steps": security_config.variable_memory_full_recompute_interval_steps,
        "context_id": str(context_id),
        "run_id": None if run_id is None else str(run_id),
        "timezone_name": timezone_name,
        "tool_docs_snapshot": (
            tool_docs_snapshot.model_dump(mode="python")
            if tool_docs_snapshot is not None
            else None
        ),
    }


def write_patch_config_file(
    patch_config_path: Path,
    *,
    patch_config: dict[str, Any],
) -> Path:
    """Write the Task's boot configuration, readable by the Host's own uid only.

    The bootstrap runs under the Host's uid on every platform: a Linux Task
    namespace keeps the Host's uid for it and bwrap only maps that uid to the
    ordinary uid inside the sandbox. ``mkstemp`` creates the file 0600 for that
    uid, so no other account reads the IPC capability it carries.
    """
    resolved_path = patch_config_path.parent.resolve() / patch_config_path.name
    make_directories(resolved_path.parent)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=resolved_path.parent, prefix=".patch-"
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(patch_config, stream, ensure_ascii=False)
        temporary_path.replace(resolved_path)
    finally:
        temporary_path.unlink(missing_ok=True)
    return resolved_path


def build_sandbox_env(
    *,
    host_environment: HostExecutionSnapshot,
    host_execution: HostExecutionPolicy,
    task_dotenv: CapturedTaskDotenv,
    cmd_addr: str,
    evt_addr: str,
    patch_config_path: Path,
    runtime_identity: str,
    blob_namespace: str,
    provider_env_mutators: tuple[ProviderSandboxEnvMutator, ...],
    workdir: Path | str | None = None,
    timezone_name: str | None = None,
    isolation_released: bool = False,
) -> dict[str, str]:
    """Compose the environment the sandboxed Python process is spawned with.

    No import path to the sealed runtime is exported. The interpreter runs
    isolated and its bootstrap puts the sealed runtime first on its own path,
    so a runtime module an Agent installed another version of still loads from
    the runtime; an exported path would only reach the processes the Agent
    starts, where a package manager could then see the shared runtime.
    """

    runtime: dict[str, str | None] = {}
    provider_values: dict[str, str] = {}
    _apply_provider_sandbox_env_mutations(provider_values, provider_env_mutators)
    runtime.update(provider_values)
    runtime.update(_coverage_forwarding(host_environment.mapping()))
    # The child receives the level the Host actually resolved, not whatever the
    # operator's shell exported, so --debug reaches it through one vocabulary.
    runtime[PERDURA_LOG_LEVEL_ENV] = normalize_log_level(
        host_environment.mapping().get(PERDURA_LOG_LEVEL_ENV)
    ).value
    runtime[PERDURA_ZMQ_CMD_ADDR_ENV] = cmd_addr
    runtime[PERDURA_ZMQ_EVT_ADDR_ENV] = evt_addr
    runtime[PERDURA_PATCH_CONFIG_PATH_ENV] = str(patch_config_path.resolve())
    runtime[PERDURA_RUNTIME_IDENTITY_ENV] = runtime_identity
    runtime[PERDURA_BLOB_NAMESPACE_ENV] = blob_namespace
    runtime[PERDURA_BOOT_REQUESTED_AT_NS_ENV] = str(time.time_ns())
    for name in _INTERPRETER_SELECTION_ENV_NAMES:
        runtime[name] = None
    if isinstance(timezone_name, str) and timezone_name.strip():
        runtime["TZ"] = timezone_name
    return build_task_process_environment(
        host_environment=host_environment,
        host_execution=host_execution,
        task_dotenv=task_dotenv,
        workdir=workdir,
        runtime=runtime,
        isolation_released=isolation_released,
    )


def _task_private_temporary_dir(workdir: Path | str | None) -> dict[str, str]:
    """Expose the platform scratch surface to every Task child.

    The sandbox boundary owns `/tmp`: bwrap supplies an ephemeral tmpfs there,
    while Seatbelt receives the matching write permission. Temporary bytes stay
    out of the Agent workdir.

    On macOS the developer tools treat `TMPDIR=/tmp` as unset and ask the
    operating system for the user's own temporary directory, which is no Task
    write root, so they warn on every run and cannot keep their cache. There
    the Task gets a directory of its user's own inside `/tmp` instead.

    The Host cache directories are not Task roots. On macOS a Task's XDG
    cache (where uv keeps its cache) is a directory of that temporary
    directory, because the developer tools treat ``/tmp`` as unset. On Linux
    the Task's XDG cache is ``/tmp`` itself, so a library does not probe
    ``~/.cache``.
    """

    del workdir
    if sys.platform != "darwin":
        return {
            "TMPDIR": SANDBOX_TEMPORARY_DIRECTORY,
            "TEMP": SANDBOX_TEMPORARY_DIRECTORY,
            "TMP": SANDBOX_TEMPORARY_DIRECTORY,
            _XDG_CACHE_HOME_ENV: SANDBOX_TEMPORARY_DIRECTORY,
        }
    temporary_directory = ensure_user_temporary_directory()
    return {
        "TMPDIR": temporary_directory,
        "TEMP": temporary_directory,
        "TMP": temporary_directory,
        _XDG_CACHE_HOME_ENV: str(Path(temporary_directory) / _TASK_CACHE_DIRECTORY),
    }


def _coverage_forwarding(host: Mapping[str, str]) -> dict[str, str]:
    if COVERAGE_PROCESS_START_ENV in host and COVERAGE_FILE_ENV not in host:
        return {
            COVERAGE_PROCESS_START_ENV: host[COVERAGE_PROCESS_START_ENV],
            COVERAGE_FILE_ENV: os.path.join(os.getcwd(), ".coverage"),
        }
    if COVERAGE_FILE_ENV in host:
        return {COVERAGE_FILE_ENV: host[COVERAGE_FILE_ENV]}
    return {}


# What a sandbox environment names of one launch alone. Everything else is the
# Host-wide part a spare interpreter is started with; see `spare_sandbox.py`.
# The bootstrap reads these only after a spare is bound, and the binding
# re-reads the time zone.
_LAUNCH_ENVIRONMENT_NAMES = frozenset(
    {
        PERDURA_PATCH_CONFIG_PATH_ENV,
        PERDURA_RUNTIME_IDENTITY_ENV,
        PERDURA_BLOB_NAMESPACE_ENV,
        PERDURA_BOOT_REQUESTED_AT_NS_ENV,
        "TZ",
    }
)


def without_launch_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """The environment without what names one launch alone."""
    return {
        name: value
        for name, value in environment.items()
        if name not in _LAUNCH_ENVIRONMENT_NAMES
    }
