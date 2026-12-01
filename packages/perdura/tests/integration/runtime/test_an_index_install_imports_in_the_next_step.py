"""An Agent installs from the real package index and imports in the next Step.

This needs the network and performs real package installation, so it runs
only in the hosted installation selection and release acceptance.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.queued_inference import execute_python_turn
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    scripted_agent_host,
)

# pandas depends on numpy, so one install brings both. The Run parks on the
# install and reads its result in the Step that wakes.
_INSTALL_PANDAS_AND_NUMPY = execute_python_turn(
    "Install pandas, with numpy, from the index.",
    """installing = await me.packages.install("pandas")
await suspend()""",
)

_USE_THEM = execute_python_turn(
    "Import both and build a frame.",
    """installed = await installing.get()
import numpy
import pandas
frame = pandas.DataFrame({"a": numpy.arange(3)})
values = frame["a"].tolist()""",
)

# Every native library numpy installed in this Context, and how many names its
# inode has: one name more than the venv's own is the uv cache's.
_READ_NATIVE_LINKS = execute_python_turn(
    "Count the links of numpy's native libraries.",
    """installed = await installing.get()
import importlib.util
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
            execute_python_turn("Report the values.", "return values"),
            _INSTALL_PANDAS_AND_NUMPY,
            _READ_NATIVE_LINKS,
            execute_python_turn("Report the link counts.", "return link_counts"),
        ),
    ) as (client, inference):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS * 4):
            first = await execute_agent_program(client, "install from the index")
            second = await execute_agent_program(client, "install again")
        assert inference.request_count == 6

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
                """installing = await me.packages.install("six")
await suspend()""",
            ),
            execute_python_turn(
                "Import six.",
                """installed = await installing.get()
import six
version = six.__version__""",
            ),
            execute_python_turn("Report the version.", "return version"),
        ),
    ) as (client, inference):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS * 2):
            report = await execute_agent_program(client, "install six")
        assert inference.request_count == 3

    assert report.interaction is None
    assert isinstance(report.output, str)
    assert report.output
