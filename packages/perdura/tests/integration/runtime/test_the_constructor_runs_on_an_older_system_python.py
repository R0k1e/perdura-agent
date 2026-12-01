"""The namespace constructor runs on the system interpreter, not Perdura's own."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.infra.runtime.sandbox import task_namespace_entry

# Ubuntu 22.04's /usr/bin/python3, the oldest system interpreter accepted.
OLDEST_SYSTEM_PYTHON = "3.10"


@pytest.mark.network
@pytest.mark.environment_install
def test_the_constructor_loads_on_the_oldest_system_python() -> None:
    uv = shutil.which("uv")
    assert uv is not None
    constructor = Path(task_namespace_entry.__file__)
    result = subprocess.run(
        (
            uv,
            "run",
            "--no-project",
            "--isolated",
            "--python",
            OLDEST_SYSTEM_PYTHON,
            "python",
            "-I",
            "-S",
            "-c",
            "import runpy, sys;"
            "module = runpy.run_path(sys.argv[1]);"
            "print(module['NamespaceCredential'].ORDINARY)",
            str(constructor),
        ),
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == task_namespace_entry.NamespaceCredential.ORDINARY


pytestmark = pytest.mark.contract_family("runtime.sandbox")
