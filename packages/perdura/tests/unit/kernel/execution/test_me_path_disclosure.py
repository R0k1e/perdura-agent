"""ME-PATHS-001: [Me] filesystem roots are excerpts, not Host paths.

The Agent-visible [Me] section names each capability root as an excerpt
assignment. The sandbox still binds those same roots as Path values, so an
Agent that types the printed left-hand path still reaches the capability.
"""

from __future__ import annotations

import pytest
from helpers.long_context_history import long_context
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
)
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import OccurredAt

pytestmark = pytest.mark.contract_family("runtime.execution")

_RUN_NAME = "Disclose excerpts"
_RUN_DESCRIPTION = "Name filesystem roots without Host paths."
_STARTED_AT = OccurredAt(100.0)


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


def _namespace() -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(),
        variable_memory_total_bytes=0,
    )
