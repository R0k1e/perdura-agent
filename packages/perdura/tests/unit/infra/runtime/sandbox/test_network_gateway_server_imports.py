"""The transparent gateway subprocess imports only what it runs.

Every Linux Shell session launches ``perdura.infra.runtime.sandbox.network_gateway_server``.
Pulling Host policy, kernel Instance rows, settings, plugins or ``httpx`` into
that process multiplies startup cost for every session without serving any
gateway responsibility.
"""

from __future__ import annotations

import json
import subprocess
import sys

from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment

_FORBIDDEN_MODULE_PREFIXES = (
    "perdura.kernel",
    "perdura.kernel.instance.rows",
    "perdura.kernel.instance.settings_models",
    "perdura.abi.plugin.runtime_settings",
    "perdura.plugins",
    "perdura.app",
    "perdura.contracts",
    "httpx",
    "httpcore",
)

_IMPORT_PROBE = (
    "import json, sys; "
    "import perdura.infra.runtime.sandbox.network_gateway_server; "
    "print(json.dumps(sorted(sys.modules)))"
)


def _matches_prefix(module_name: str, prefix: str) -> bool:
    return module_name == prefix or module_name.startswith(f"{prefix}.")


def test_network_gateway_server_imports_no_kernel_settings_plugins_or_httpx() -> None:
    """Importing the gateway server module leaves Host-only modules unloaded."""

    completed = subprocess.run(
        [sys.executable, "-c", _IMPORT_PROBE],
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
        f"network_gateway_server imported forbidden Host-only modules: {forbidden!r}"
    )
