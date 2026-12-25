"""Create scripted Context work and retain its committed native evidence.

The real Public creation boundary drives the work; committed state shows
when it stopped. Canonical
Context snapshots retain every execution, Step and recorded prompt. On the
native path the Provider messages of every CodeRun are read while the Host
is live, since they are served rather than kept in the snapshot.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.json import JsonObject
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.kernel.context.code_run_state import CodeRunOrigin
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import ContextId, RunId, StepId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from returns.result import Success

from helpers.context_completion import (
    RunOutcome,
    context_family,
    wait_for_outcome,
)
from helpers.execution_path import NoNativeEquivalent
from helpers.host_state import host_server_state
from helpers.http_app import (
    read_test_context_state,
    read_test_context_step_context,
)
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    ScriptedTurn,
    scripted_inference,
)
from helpers.recorded_step import RecordedStepPrompt, step_decision_prompt
from helpers.tool_sandbox_lane_support import (
    patch_context_permission_rules,
    read_written_json_object,
)


@dataclass(frozen=True)
class RecordedRun:
    store_root: Path
    result: RunOutcome
    state: ContextState
    execution: tuple[ContextState, ...]
    inference: QueuedInferenceServer
    written_report: JsonObject | None = None
    # The prompt of every live CodeRun, by id.
    code_run_prompts: Mapping[StepId, RecordedStepPrompt] = field(default_factory=dict)

    @property
    def context_id(self) -> ContextId:
        return ContextId(self.result.context_id)

    @property
    def run_id(self) -> RunId:
        facts = inference_read_facts(self.state)
        if not facts:
            raise LookupError("The Context has no recorded Inference or historical Run")
        return RunId(str(facts[0].inference_id))

    def steps(self) -> tuple[StepProjection, ...]:
        """The Context's committed Steps in continuous sequence order."""

        if self.state.runs and self.state.runs[-1].step_ids:
            return self.state.steps
        raise NoNativeEquivalent(
            "A Step record",
            instead="read state.code_runs records and settlements",
        )

    def operations(self) -> tuple[OperationRecord, ...]:
        """Operations of the Context and every Context below it."""
        return tuple(
            operation
            for member in self.execution
            for operation in member.operations.operations
        )

    async def step_context(self, step_id: StepId) -> RecordedStepPrompt:
        if step_id in self.code_run_prompts:
            return self.code_run_prompts[step_id]
        return step_decision_prompt(self.state, step_id)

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
    consume_script: bool = False,
) -> RecordedRun:
    """Execute one Run against these scripted turns and record its native family.

    On a store root, with `monkeypatch`, the helper points a fresh Instance at
    its own scripted endpoint and owns that Instance's Host for the Run. On a
    worker lane Host, with the lane's server, it loads the turns there and
    reads the Host on the loop the Host runs on.

    `settings` are `perdura settings set` arguments applied to a fresh
    instance before its Host starts; a lane Host's settings are the lane's.

    `consume_script` reads the outcome only after every turn has been served. A
    script that kills its sandbox needs it: the Context is idle for a moment
    between the killed CodeRun settling and the inference its settlement wakes.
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
            consume_script=consume_script,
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
                consume_script=consume_script,
            )


async def _record(
    host: LaneHost,
    inference: QueuedInferenceServer,
    *,
    task: str,
    permissions: PermissionRulesDraft | None,
    capture_report: bool,
    consume_script: bool,
) -> RecordedRun:
    """Run on a live Host and read its committed facts before it is released."""

    runtime = host_server_state(host.app).services.runtime
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions=task,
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
    context_id = ContextId(created_context.context_id)
    if consume_script:
        await inference.await_script_consumed()
    result = await wait_for_outcome(
        lambda: host.read(read_test_context_state, context_id)
    )
    states = tuple(
        [
            await host.on_loop(runtime.snapshot, entry.intent.context_id)
            for entry in runtime.state.contexts.entries
            if entry.phase is ContextProvisioningPhase.READY
        ]
    )
    execution = context_family(states, context_id)
    state = execution[0]
    written_report = (
        await host.read(
            read_written_json_object,
            ContextId(result.context_id),
            context="recorded Run report",
        )
        if capture_report
        else None
    )
    code_run_prompts: dict[StepId, RecordedStepPrompt] = {}
    for code_run in state.code_runs.records:
        if code_run.origin is not CodeRunOrigin.INFERENCE:
            continue
        code_run_id = StepId(str(code_run.code_run_id))
        code_run_prompts[code_run_id] = await host.read(
            read_test_context_step_context, context_id, code_run_id
        )
    return RecordedRun(
        store_root=host.store_root,
        result=result,
        state=state,
        execution=execution,
        inference=inference,
        written_report=written_report,
        code_run_prompts=code_run_prompts,
    )


__all__ = ["RecordedRun", "run_and_record"]
