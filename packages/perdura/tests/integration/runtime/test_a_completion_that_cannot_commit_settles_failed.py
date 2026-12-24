"""An end that cannot be recorded still ends the Operation, as unknown.

A real Task starts a Shell command and parks on its Handle. The commit of the
command's end is made to raise, which is what a refused result does. The
Operation must still reach a terminal state, so awaiting the Handle raises,
instead of the Handle staying pending for ever. One runner records the end of
every call, so one command proves it for every Handle.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.http_app import (
    read_test_context_state,
)
from helpers.queued_inference import (
    execute_python_turn,
    written_report_return,
)
from helpers.runtime_budgets import FILE_NOTIFICATION_BACKSTOP_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    owned_context_permissions,
    read_written_json_object,
    scripted_agent_host,
)
from perdura.abi.execution.syscall import OperationOutcome
from perdura.infra.runtime.effects.running import EffectRow
from perdura.kernel.syscall.commands import OperationEnd
from perdura.primitive.identities import ContextId, OperationId

pytestmark = [
    pytest.mark.xdist_group("completion-cannot-commit"),
    pytest.mark.contract_family("runtime.storage"),
]

_CAUSE = "the completion raised before it committed"
_UNSETTLED_RUN_SECONDS = FILE_NOTIFICATION_BACKSTOP_SECONDS

_SPAWN_PROGRAM = execute_python_turn(
    "Start a quick command and park on it.",
    """session = await shell.new_session()
quick_job = session.spawn(["bash", "-c", "printf done"])
None""",
)

_READ_PROGRAM = execute_python_turn(
    "The command settled; read how.",
    """try:
    await quick_job
    observation_report = {"raised": None}
except Exception as exc:
    observation_report = {
        "raised": type(exc).__name__,
        "code": str(exc.error.code),
        "category": str(exc.error.category.value),
        "details": exc.error.details,
        "summary": exc.error.developer.summary,
        "operation_id": str(quick_job.operation_id),
    }
await session.close()
"""
    + written_report_return("observation_report"),
)


@pytest.mark.anyio
async def test_an_end_that_cannot_be_recorded_leaves_the_outcome_unknown(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    injected = 0
    end = EffectRow.end

    async def raise_before_committing(self: EffectRow, ended: OperationEnd) -> None:
        nonlocal injected
        recorded = self.recorded()
        if (
            ended.outcome is OperationOutcome.SUCCEEDED
            and recorded is not None
            and str(recorded.request.name) == "shell.spawn"
        ):
            injected += 1
            raise RuntimeError(_CAUSE)
        await end(self, ended)

    monkeypatch.setattr(EffectRow, "end", raise_before_committing)
    store_root = module_temp_root / "completion-cannot-commit" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(_SPAWN_PROGRAM, _READ_PROGRAM),
    ) as (client, _inference):
        # An unsettled Operation leaves the Context waiting for its readiness.
        with anyio.fail_after(FILE_NOTIFICATION_BACKSTOP_SECONDS):
            run = await execute_agent_program(
                client,
                "park on a quick command",
                permissions=owned_context_permissions(),
            )
        report = await read_written_json_object(
            store_root, run.context_id, context="end that cannot be recorded"
        )
        state = await read_test_context_state(store_root, ContextId(run.context_id))

        assert injected == 1
        assert report["raised"] == "OperationOutcomeUnknown"
        assert report["code"] == "end_not_recorded"
        assert report["category"] == "internal"

        # The Operation reached its terminal state rather than staying pending.
        operation = state.operations.require(OperationId(str(report["operation_id"])))
        assert operation.outcome is OperationOutcome.OUTCOME_UNKNOWN, operation
