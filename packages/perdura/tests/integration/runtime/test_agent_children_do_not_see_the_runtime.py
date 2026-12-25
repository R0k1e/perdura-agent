"""A process an Agent starts does not see the sealed runtime, and cannot change it.

One real full-access Run, the mode with no OS sandbox, against a scripted
provider on a temporary instance. The Agent installs a package into its own
Context environment the normal way, imports it, and starts Python children by
`subprocess` and through the shell tool. Each child imports the Agent's package
and reports the import path it was handed. The Agent then tries to remove the
sealed runtime's own package and fails to.
"""

from __future__ import annotations

import os
from pathlib import Path

import anyio
import pydantic
import pytest
from helpers.queued_inference import execute_python_turn, return_expression
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    json_object,
    scripted_agent_host,
)
from perdura.abi.execution.process_boundary import SandboxMode

pytestmark = pytest.mark.contract_family("runtime.namespace")

_INSTALL_THE_AGENT_PACKAGE = execute_python_turn(
    "Install a package of my own into my environment.",
    """import zipfile
with zipfile.ZipFile("agent_probe-1.0-py3-none-any.whl", "w") as wheel:
    wheel.writestr("agent_probe/__init__.py", "VERSION = '1.0'\\n")
    wheel.writestr("agent_probe-1.0.dist-info/METADATA", "Metadata-Version: 2.1\\nName: agent-probe\\nVersion: 1.0\\n")
    wheel.writestr("agent_probe-1.0.dist-info/WHEEL", "Wheel-Version: 1.0\\nGenerator: probe\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n")
    wheel.writestr("agent_probe-1.0.dist-info/RECORD", "")
installed = await me.packages.install("agent_probe-1.0-py3-none-any.whl")""",
)

_OBSERVE_THE_CHILDREN = execute_python_turn(
    "Import it, start Python children and try to remove a runtime package.",
    """import os
import shutil
import subprocess
import sys
from pathlib import Path
import agent_probe
import pydantic

runtime_package = Path(pydantic.__file__).resolve().parent
probe = "import os, agent_probe; print(os.environ.get('PYTHONPATH', 'unset'), agent_probe.VERSION)"
child = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True)

Path("child_script.py").write_text(
    "import os, agent_probe\\nprint(os.environ.get('PYTHONPATH', 'unset'), agent_probe.VERSION)\\n"
)
session = await shell.new_session()
scripted = await (session.spawn([sys.executable, "child_script.py"]))

removal = await (session.spawn(["rm", "-rf", str(runtime_package)]))
refusals = {}
for name, attempt in (
    ("rmtree", lambda: shutil.rmtree(runtime_package)),
    ("unlink", lambda: (runtime_package / "__init__.py").unlink()),
    ("append", lambda: (runtime_package / "__init__.py").open("a").close()),
):
    try:
        attempt()
    except OSError as refusal:
        refusals[name] = type(refusal).__name__
    else:
        refusals[name] = "allowed"
report = {
    "agent_version": agent_probe.VERSION,
    "runtime_still_there": (runtime_package / "__init__.py").is_file(),
    "subprocess": [child.returncode, child.stdout.strip(), child.stderr[-300:]],
    "shell_script": [scripted["exit_code"], scripted["stdout"].strip()],
    "shell_rm_exit": removal["exit_code"],
    "refusals": refusals,
}""",
)


@pytest.mark.anyio
@pytest.mark.environment_install
@pytest.mark.skipif(os.geteuid() == 0, reason="permissions do not bind a superuser")
async def test_children_of_a_full_access_agent_run_without_the_runtime_and_cannot_change_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_agent_host(
        store_root=tmp_path / "instance",
        monkeypatch=monkeypatch,
        responses=(
            _INSTALL_THE_AGENT_PACKAGE,
            _OBSERVE_THE_CHILDREN,
            execute_python_turn("Return what I saw.", return_expression("report")),
        ),
        sandbox=SandboxMode.FULL_ACCESS,
    ) as (client, inference):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS * 2):
            run = await execute_agent_program(
                client, "install my package", sandbox=SandboxMode.FULL_ACCESS
            )
        # Three programs, and the answer after the last one.
        assert inference.request_count == 4

    report = json_object(run.output, context="children of a full-access run")
    # (a) The Agent's own install imports in the sandbox.
    assert report["agent_version"] == "1.0"
    # (b) and (c) A subprocess and a shell script import it and see no path.
    assert report["subprocess"][:2] == [0, "unset 1.0"], report["subprocess"]
    assert report["shell_script"] == [0, "unset 1.0"]
    # (d) The runtime's package survives every removal the Agent tries.
    assert report["runtime_still_there"] is True
    assert report["shell_rm_exit"] != 0
    assert report["refusals"] == {
        "rmtree": "PermissionError",
        "unlink": "PermissionError",
        "append": "PermissionError",
    }
    assert pydantic.VERSION
