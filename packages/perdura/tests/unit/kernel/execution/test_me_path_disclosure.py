"""ME-PATHS-001: [Me] filesystem roots are excerpts, not Host paths.

The Agent-visible [Me] section names each capability root as an excerpt
assignment. The sandbox still binds those same roots as Path values, so an
Agent that types the printed left-hand path still reaches the capability.
"""

from __future__ import annotations

import re

import pytest
from helpers.long_context_history import long_context
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.notice.agent_context import (
    AgentDataPlaneContext,
    AgentDataPlaneFilesystem,
    AgentDataPlaneNamespaceObservation,
)
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import OccurredAt

pytestmark = pytest.mark.contract_family("runtime.execution")

_HOST_WORKDIR = "/tmp/host-secret/job/workdir"
_HOST_SHARED = "/tmp/host-secret/job/shared"
_RUN_NAME = "Disclose excerpts"
_RUN_DESCRIPTION = "Name filesystem roots without Host paths."
_STARTED_AT = OccurredAt(100.0)

# Same left-hand grammar PATH-ROUNDTRIP-001 reads from `_render_me_section`.
_ME_PATH_LINE = re.compile(r"^(me(?:\.[A-Za-z_][A-Za-z0-9_]*)+) = ")


def _run() -> RunRecord:
    run = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.runs[-1]
    return run.model_copy(
        update={
            "invocation": run.invocation.model_copy(
                update={"name": _RUN_NAME, "instructions": _RUN_DESCRIPTION}
            ),
            "driver": LlmDriverSpec(
                model_id="provider/model", description=_RUN_DESCRIPTION
            ),
            "started_at": _STARTED_AT,
        }
    )


def _context_plane() -> AgentDataPlaneContext:
    record = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.record
    return AgentDataPlaneContext(
        context_id=record.context_id, instructions=record.instructions
    )


def _namespace() -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(),
        variable_memory_total_bytes=0,
    )


def _extract_printed_me_paths(me_section: str) -> set[str]:
    return {
        match.group(1)
        for line in me_section.splitlines()
        if (match := _ME_PATH_LINE.match(line)) is not None
    }


def _resolves(binding: object, path: str) -> bool:
    value: object = binding
    for attribute in path.split(".")[1:]:
        try:
            value = getattr(value, attribute)
        except AttributeError:
            return False
    return True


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
