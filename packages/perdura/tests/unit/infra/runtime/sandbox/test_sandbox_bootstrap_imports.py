"""The resident sandbox code process imports only what it executes.

Every active Context keeps a resident sandbox process (and macOS keeps a spare),
so pulling Host application code, persistence layout, kernel Context/Work/Run
rows, Host-only ABI contracts, ``anyio``, ``portalocker``, ``returns``, or
``packaging`` into ``isolated_bootstrap`` + ``bootstrap`` multiplies startup
CPU and resident memory across active Contexts.
"""

from __future__ import annotations

import json
import subprocess
import sys
import sysconfig
from pathlib import Path

from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.infra.runtime.sandbox import isolated_bootstrap

_FORBIDDEN_MODULE_PREFIXES = (
    "perdura.app",
    "perdura.contracts",
    "perdura.plugins",
    "perdura.infra.persistence",
    "perdura.infra.runtime.instance_cache",
    "perdura.infra.runtime.instance_root_lease",
    "perdura.infra.runtime.sandbox.isolation",
    "perdura.kernel.communication",
    "perdura.kernel.context.code_run_state",
    "perdura.kernel.context.work",
    "perdura.kernel.delivery",
    "perdura.kernel.messaging",
    "perdura.kernel.operation",
    "perdura.kernel.resource",
    "perdura.kernel.run",
    "perdura.abi.notice.agent_context",
    "perdura.abi.context_observation",
    "perdura.abi.observability",
    "perdura.abi.execution.context_operations",
    "perdura.abi.execution.run_owned_operations",
    "perdura.abi.execution.verified_route",
    "perdura.abi.execution.network",
    "perdura.abi.execution.done_when",
    "perdura.abi.plugin.provider",
    "perdura.abi.plugin.events",
    "perdura.abi.plugin.configuration",
    "perdura.abi.plugin.manifest",
    "perdura.abi.plugin.permission",
    "perdura.abi.plugin.interaction_protocol",
    "perdura.abi.tool.catalog",
    "perdura.abi.tool.agent_handle",
    "perdura.abi.tool.visible_handles",
    "perdura.abi.tool.handle_ready",
    "anyio",
    "portalocker",
    "returns",
    "packaging",
    "httpx",
    "httpcore",
)

_IMPORT_PROBE = (
    "import importlib.util, json, site, sys; "
    "spec = importlib.util.spec_from_file_location('isolated_bootstrap', sys.argv[1]); "
    "assert spec is not None and spec.loader is not None; "
    "mod = importlib.util.module_from_spec(spec); "
    "spec.loader.exec_module(mod); "
    "sys.path.insert(0, sys.argv[2]); "
    "site.addsitedir(sys.argv[2]); "
    "import perdura.infra.runtime.sandbox.bootstrap; "
    "print(json.dumps(sorted(sys.modules)))"
)


def _matches_prefix(module_name: str, prefix: str) -> bool:
    return module_name == prefix or module_name.startswith(f"{prefix}.")


def test_sandbox_bootstrap_imports_no_host_only_modules() -> None:
    """Starting isolated_bootstrap + bootstrap leaves Host-only modules unloaded."""

    bootstrap_path = str(Path(isolated_bootstrap.__file__).resolve())
    purelib = sysconfig.get_path("purelib")
    completed = subprocess.run(
        [sys.executable, "-I", "-S", "-c", _IMPORT_PROBE, bootstrap_path, purelib],
        check=False,
        capture_output=True,
        text=True,
        env=subprocess_environment(),
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )
    assert completed.returncode == 0, completed.stderr[-2048:]
    loaded = json.loads(completed.stdout)
    forbidden = sorted(
        module
        for module in loaded
        if any(_matches_prefix(module, prefix) for prefix in _FORBIDDEN_MODULE_PREFIXES)
    )
    assert forbidden == [], (
        f"sandbox bootstrap imported forbidden Host-only modules: {forbidden!r}"
    )
