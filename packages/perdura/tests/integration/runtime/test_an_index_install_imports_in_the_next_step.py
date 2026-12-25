"""An Agent installs from the real package index and imports in its next code.

This needs the network and performs real package installation, so it runs
only in the hosted installation selection and release acceptance.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.queued_inference import execute_python_turn, return_expression
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    scripted_agent_host,
)
from perdura.kernel.communication.models import InteractionRequestContent

# pandas depends on numpy, so one install brings both.
_INSTALL_PANDAS_AND_NUMPY = execute_python_turn(
    "Install pandas, with numpy, from the index.",
    'installed = await me.packages.install("pandas")',
)

_USE_THEM = execute_python_turn(
    "Import both and build a frame.",
    """import numpy
import pandas
frame = pandas.DataFrame({"a": numpy.arange(3)})
values = frame["a"].tolist()""",
)

# Every native library numpy installed in this Context, and how many names its
# inode has: one name more than the venv's own is the uv cache's.
_READ_NATIVE_LINKS = execute_python_turn(
    "Count the links of numpy's native libraries.",
    """import importlib.util
import os
from pathlib import Path
numpy_root = Path(importlib.util.find_spec("numpy").origin).parent
link_counts = sorted(
    os.stat(path).st_nlink for path in numpy_root.rglob("*.so")
)""",
)


@pytest.mark.network
@pytest.mark.environment_install
@pytest.mark.anyio
async def test_a_second_context_installs_from_the_instance_uv_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_agent_host(
        store_root=tmp_path / "instance",
        monkeypatch=monkeypatch,
        responses=(
            _INSTALL_PANDAS_AND_NUMPY,
            _USE_THEM,
            execute_python_turn("Report the values.", return_expression("values")),
            _INSTALL_PANDAS_AND_NUMPY,
            _READ_NATIVE_LINKS,
            execute_python_turn(
                "Report the link counts.", return_expression("link_counts")
            ),
        ),
    ) as (client, inference):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS * 4):
            first = await execute_agent_program(client, "install from the index")
            second = await execute_agent_program(client, "install again")
        # Three programs in each Context, and the answer after the last one.
        assert inference.request_count == 8

    assert first.output == [0, 1, 2]
    assert isinstance(second.output, list)
    assert second.output
    assert all(count >= 2 for count in second.output)


pytestmark = pytest.mark.contract_family("runtime.namespace")


@pytest.mark.network
@pytest.mark.environment_install
@pytest.mark.anyio
async def test_an_install_into_the_own_environment_asks_for_no_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Network is enabled by default, and the Context owns its environment,
    # so the install asks nothing and its module imports.
    async with scripted_agent_host(
        store_root=tmp_path / "instance",
        monkeypatch=monkeypatch,
        responses=(
            execute_python_turn(
                "Install six from the index.",
                'installed = await me.packages.install("six")',
            ),
            execute_python_turn("Import six.", "import six\nversion = six.__version__"),
            execute_python_turn("Report the version.", return_expression("version")),
        ),
    ) as (client, inference):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS * 2):
            report = await execute_agent_program(client, "install six")
        # Three programs, and the answer after the last one.
        assert inference.request_count == 4

    assert not [
        message
        for message in report.state.communication.all_messages()
        if isinstance(message.content, InteractionRequestContent)
    ]
    assert isinstance(report.output, str)
    assert report.output
