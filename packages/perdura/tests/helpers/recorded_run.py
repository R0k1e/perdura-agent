"""Create scripted Context work and retain its committed native evidence.

The real Public creation and completion boundaries drive the work. Canonical
Context snapshots retain every execution and Step; recorded prompts are read
through Dashboard evidence before the owning Host closes.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest
from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.json import JsonObject
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.app.context_completion import goal_family
from perdura.contracts.dashboard.steps import DashboardStepFullContextView
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import ContextId, RunId, StepId
from perdura.sdk import (
    ContextCompletionReport,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk import (
    ContextId as SdkContextId,
)
from returns.result import Success

from helpers.context_completion import wait_for_context_completion
from helpers.host_state import host_server_state
from helpers.http_app import read_test_run_step_context
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    ScriptedTurn,
    scripted_inference,
)
from helpers.tool_sandbox_lane_support import (
    patch_context_permission_rules,
    read_written_json_object,
)


@dataclass(frozen=True)
class RecordedRun:
    store_root: Path
    result: ContextCompletionReport
    state: ContextState
    execution: tuple[ContextState, ...]
    inference: QueuedInferenceServer
    step_contexts: tuple[DashboardStepFullContextView, ...]
    written_report: JsonObject | None = None

    @property
    def context_id(self) -> ContextId:
        return ContextId(self.result.context_id)

    @property
    def run_id(self) -> RunId:
        return self.state.runs[0].invocation.run_id

    def steps(self) -> tuple[StepProjection, ...]:
        """The Context's committed Steps in continuous sequence order."""

        return self.state.steps

    def operations(self) -> tuple[OperationRecord, ...]:
        """Operations of Contexts in the canonical goal-creator family."""
        return tuple(
            operation
            for member in self.execution
            for operation in member.operations.operations
        )

    async def step_context(self, step_id: StepId) -> DashboardStepFullContextView:
        step = self.state.step(step_id)
        if step.context_id != self.context_id:
            raise ValueError("Recorded prompt belongs to another Context or Run")
        for context in self.step_contexts:
            if context.step_id == step_id:
                return context
        raise ValueError(f"No recorded prompt for Step {step_id}")

    async def call_results(self, step_id: StepId) -> tuple[str, ...]:
        """The exact recorded Provider call results of one opaque Step identity."""

        context = await self.step_context(step_id)
        return tuple(
            message.content
            for message in context.full_context
            if message.role.value == "tool" and isinstance(message.content, str)
        )


async def run_and_record(
    host: Path | LaneHost,
    script: pytest.MonkeyPatch | QueuedInferenceServer,
    responses: Sequence[ScriptedTurn],
    *,
    task: str,
    settings: tuple[str, ...] = (),
    permissions: PermissionRulesDraft | None = None,
    capture_report: bool = False,
) -> RecordedRun:
    """Execute one Run against these scripted turns and record its native family.

    On a store root, with `monkeypatch`, the helper points a fresh Instance at
    its own scripted endpoint and owns that Instance's Host for the Run. On a
    worker lane Host, with the lane's server, it loads the turns there and
    reads the Host on the loop the Host runs on.

    `settings` are `perdura settings set` arguments applied to a fresh
    instance before its Host starts; a lane Host's settings are the lane's.
    """

    if isinstance(host, LaneHost):
        if not isinstance(script, QueuedInferenceServer) or settings:
            raise TypeError(
                "helpers.recorded_run.run_and_record: a lane Host takes the "
                "lane's scripted server and no Instance settings; "
                f"script_type={type(script).__name__!r} settings={settings!r}"
            )
        return await _record(
            host,
            script.load(responses),
            task=task,
            permissions=permissions,
            capture_report=capture_report,
        )
    if not isinstance(script, pytest.MonkeyPatch):
        raise TypeError(
            "helpers.recorded_run.run_and_record: a store root takes the "
            f"test's monkeypatch; script_type={type(script).__name__!r}"
        )
    async with scripted_inference(host, script, responses) as inference:
        if settings:
            await set_instance_settings(host, settings)
        async with open_lane_host(host) as opened:
            return await _record(
                opened,
                inference,
                task=task,
                permissions=permissions,
                capture_report=capture_report,
            )


async def _record(
    host: LaneHost,
    inference: QueuedInferenceServer,
    *,
    task: str,
    permissions: PermissionRulesDraft | None,
    capture_report: bool,
) -> RecordedRun:
    """Run on a live Host and read its committed facts before it is released."""

    runtime = host_server_state(host.app).services.runtime
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal=task,
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(created, Success), created
    created_context = created.unwrap()
    # An empty draft is omitted. A stored rule does not grant or deny.
    if permissions is not None and permissions.rules:
        await patch_context_permission_rules(
            host.http,
            created_context.context_id,
            permissions,
            idempotency_key=f"permissions:{task}",
        )
    completed = await wait_for_context_completion(
        host.sdk, SdkContextId(created_context.context_id)
    )
    assert isinstance(completed, Success), completed
    result = completed.unwrap()
    states = tuple(
        [
            await host.on_loop(runtime.snapshot, entry.intent.context_id)
            for entry in runtime.state.contexts.entries
            if entry.phase is ContextProvisioningPhase.READY
        ]
    )
    execution = goal_family(states, ContextId(result.context_id))
    state = execution[0]
    step_contexts = tuple(
        [
            await host.read(
                read_test_run_step_context,
                state.record.context_id,
                step.run_id,
                step.step_id,
            )
            for step in state.steps
        ]
    )
    written_report = (
        await host.read(
            read_written_json_object,
            ContextId(result.context_id),
            context="recorded Run report",
        )
        if capture_report
        else None
    )
    return RecordedRun(
        store_root=host.store_root,
        result=result,
        state=state,
        execution=execution,
        inference=inference,
        step_contexts=step_contexts,
        written_report=written_report,
    )


__all__ = ["RecordedRun", "run_and_record"]
