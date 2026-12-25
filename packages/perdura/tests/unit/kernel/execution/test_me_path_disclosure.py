"""The filesystem of the Agent data plane names its roots by the Host's fields."""

from __future__ import annotations

import pytest
from perdura.abi.notice.agent_context import AgentDataPlaneFilesystem

pytestmark = pytest.mark.contract_family("runtime.execution")


def test_agent_data_plane_filesystem_keeps_host_field_names() -> None:
    filesystem = AgentDataPlaneFilesystem.model_validate(
        {"workdir": "/w", "shared": "/s"}
    )

    assert filesystem.workdir == "/w"
    assert filesystem.shared == "/s"
    filled = AgentDataPlaneFilesystem(
        user_root="/w",
        workdir="/w",
        shared="/s",
    )
    assert filled.user_root == "/w"
