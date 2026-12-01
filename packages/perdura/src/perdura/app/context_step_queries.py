"""Authorized Step inspection over exact Context, Run and recorded prompt facts."""

from bisect import bisect_right
from collections.abc import Mapping
from typing import Protocol

from anyio import to_thread
from anyio.lowlevel import checkpoint
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.notice.message import Message
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    boundary_result,
)
from perdura.app.file_diffs import step_file_changes
from perdura.app.handle_contract_port import HandleContractReadPort
from perdura.app.step_failure_view import dashboard_step_error
from perdura.app.step_projection import (
    _code_history_compacted_until,
    _code_history_entries_view,
    _handle_contract_views,
    _instructions_view,
    _mailbox_items_view,
    _model_completion,
    _replayed_call_view,
    _skills_view,
    _state_form_view,
    _step_namespace_diffs,
    _step_view,
    _variable_memory_view,
    _work_items_view,
    prompt_composition_view,
    step_result_status,
    variable_attribution,
)
from perdura.contracts.dashboard.steps import (
    DashboardContextStepPage,
    DashboardPromptRole,
    DashboardProviderMessageView,
    DashboardRunStepDetailView,
    DashboardRunStepPage,
    DashboardRunStepView,
    DashboardStepContextAvailability,
    DashboardStepContextUnavailableReason,
    DashboardStepFileChangesView,
    DashboardStepFullContextView,
    DashboardStepTextOutputView,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import (
    AgentPromptSnapshot,
    render_agent_provider_messages,
)
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.syscall.recorded_prompt import (
    assemble_recorded_prompt,
    state_assembles_prompt,
    state_prompt_namespace,
)
from perdura.primitive.identities import ContextId, MessageId, ModelId, RunId, StepId
from returns.result import Result


class ContextStepReadPort(Protocol):
    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState: ...
    async def message(
        self, call: BoundaryCallContext, context_id: ContextId, message_id: MessageId
    ) -> Message: ...
    async def messages(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        message_ids: tuple[MessageId, ...],
    ) -> Mapping[MessageId, PositionedMessage]: ...
    async def handle_contracts(
        self, call: BoundaryCallContext, run: RunRecord
    ) -> HandleContractReadPort: ...
    async def memory_root(
        self, call: BoundaryCallContext, run: RunRecord
    ) -> str | None: ...


class ContextStepApplicationService(Protocol):
    async def list_steps(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        run_id: RunId,
        *,
        after: StepId | None = None,
        limit: int = 100,
    ) -> Result[DashboardRunStepPage, BoundaryError]: ...
    async def list_context_steps(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        after_seq: int | None = None,
        limit: int = 100,
    ) -> Result[DashboardContextStepPage, BoundaryError]: ...
    async def summary(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        run_id: RunId,
        step_id: StepId,
    ) -> Result[DashboardRunStepView, BoundaryError]: ...
    async def detail(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        run_id: RunId,
        step_id: StepId,
    ) -> Result[DashboardRunStepDetailView, BoundaryError]: ...
    async def file_changes(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        run_id: RunId,
        step_id: StepId,
    ) -> Result[DashboardStepFileChangesView, BoundaryError]: ...
    async def full_context(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        run_id: RunId,
        step_id: StepId,
    ) -> Result[DashboardStepFullContextView, BoundaryError]: ...


def _step_page_items(
    state: ContextState,
    selected: tuple[StepProjection, ...],
    wake_log: Mapping[MessageId, PositionedMessage],
) -> tuple[DashboardRunStepView, ...]:
    return tuple(_step_view(state, step, wake_log) for step in selected)


class ContextStepQueries:
    def __init__(self, port: ContextStepReadPort) -> None:
        self._port = port

    async def list_steps(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        run_id: RunId,
        *,
        after: StepId | None = None,
        limit: int = 100,
    ) -> Result[DashboardRunStepPage, BoundaryError]:
        async def read() -> DashboardRunStepPage:
            if not 1 <= limit <= 500:
                raise ValueError("Step page limit must be between 1 and 500")
            state = await self._port.snapshot(call, context_id)
            run = self._requested_run(state, context_id, run_id)
            start = 0
            if after is not None:
                previous = state.find_step(after)
                if previous is None or previous.run_id != run_id:
                    raise LookupError(
                        f"Step cursor {after} is absent from Context {context_id}, Run {run_id}"
                    )
                start = bisect_right(
                    run.step_ids,
                    previous.seq,
                    key=lambda identity: state.step(identity).seq,
                )
            selected = run.step_ids[start : start + limit]
            steps = tuple(state.step(identity) for identity in selected)
            wake_log = await self._wake_log(call, state, steps)
            if any(
                (step.context_id, step.run_id) != (context_id, run_id) for step in steps
            ):
                raise ValueError("Recorded Step origin disagrees with its Run owner")
            items = await to_thread.run_sync(_step_page_items, state, steps, wake_log)
            return DashboardRunStepPage(
                context_id=context_id,
                run_id=run_id,
                items=items,
                next_after=selected[-1]
                if start + len(selected) < len(run.step_ids)
                else None,
            )

        return await boundary_result(read)

    async def list_context_steps(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        after_seq: int | None = None,
        limit: int = 100,
    ) -> Result[DashboardContextStepPage, BoundaryError]:
        async def read() -> DashboardContextStepPage:
            if not 1 <= limit <= 500:
                raise ValueError("Step page limit must be between 1 and 500")
            state = await self._port.snapshot(call, context_id)
            if state.record.context_id != context_id:
                raise LookupError(f"Context {context_id} is absent")
            # Canonical Step sequence equals its position in the Context.
            start = 0 if after_seq is None else max(0, after_seq + 1)
            selected = state.steps[start : start + limit]
            wake_log = await self._wake_log(call, state, selected)
            return DashboardContextStepPage(
                context_id=context_id,
                items=await to_thread.run_sync(
                    _step_page_items, state, selected, wake_log
                ),
                total=int(state.next_step_seq()),
                next_after_seq=int(selected[-1].seq)
                if start + len(selected) < len(state.steps)
                else None,
            )

        return await boundary_result(read)

    async def _wake_log(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        steps: tuple[StepProjection, ...],
    ) -> Mapping[MessageId, PositionedMessage]:
        wake_ids = tuple(
            dict.fromkeys(
                identity for step in steps for identity in step.wake_message_ids
            )
        )
        if not wake_ids:
            return {}
        wakes = await self._port.messages(call, state.record.context_id, wake_ids)
        cause_ids = tuple(
            dict.fromkeys(
                positioned[2].meta.caused_by
                for positioned in wakes.values()
                if positioned[2].meta.caused_by is not None
                and positioned[2].meta.caused_by not in wakes
            )
        )
        causes = (
            await self._port.messages(call, state.record.context_id, cause_ids)
            if cause_ids
            else {}
        )
        return {**wakes, **causes}

    @staticmethod
    def _requested_run(
        state: ContextState, context_id: ContextId, run_id: RunId
    ) -> RunRecord:
        if state.record.context_id != context_id:
            raise LookupError(
                f"Context {context_id} is absent for requested Run {run_id}"
            )
        try:
            return state.run(run_id)
        except ValueError as error:
            raise LookupError(
                f"Run {run_id} is absent from Context {context_id}"
            ) from error

    async def _owner(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        run_id: RunId,
        step_id: StepId,
    ) -> tuple[ContextState, StepProjection]:
        state = await self._port.snapshot(call, context_id)
        run = self._requested_run(state, context_id, run_id)
        if step_id not in run.step_ids:
            raise LookupError(
                f"Step {step_id} is absent from Context {context_id}, Run {run_id}"
            )
        step = state.step(step_id)
        if (step.context_id, step.run_id) != (context_id, run_id):
            raise ValueError("Recorded Step origin disagrees with its Run owner")
        return state, step

    async def summary(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        run_id: RunId,
        step_id: StepId,
    ) -> Result[DashboardRunStepView, BoundaryError]:
        async def read() -> DashboardRunStepView:
            state, step = await self._owner(call, context_id, run_id, step_id)
            wake_log = await self._wake_log(call, state, (step,))
            return _step_view(state, step, wake_log)

        return await boundary_result(read)

    async def detail(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        run_id: RunId,
        step_id: StepId,
    ) -> Result[DashboardRunStepDetailView, BoundaryError]:
        async def read() -> DashboardRunStepDetailView:
            state, step = await self._owner(call, context_id, run_id, step_id)
            operation = state.operations.decision_of(step_id)
            completion = _model_completion(state, step)
            error = None if step.terminal is None else step.terminal.error
            output = None if step.execution is None else step.execution.text_output
            return DashboardRunStepDetailView(
                decision_operation_id=None
                if operation is None
                else operation.operation_id,
                status=step_result_status(step),
                mode=step.mode,
                agent_summary=None
                if step.execution is None
                else step.execution.intent_summary,
                canonical_code=None
                if step.execution is None
                else step.execution.canonical_code,
                terminal_error=dashboard_step_error(error),
                text_output=None
                if output is None or not output.display
                else DashboardStepTextOutputView(
                    text=output.display,
                    total_characters=output.total_characters,
                    omitted_characters=output.omitted_characters,
                ),
                finish_reason=None if completion is None else completion.finish_reason,
            )

        return await boundary_result(read)

    async def file_changes(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        run_id: RunId,
        step_id: StepId,
    ) -> Result[DashboardStepFileChangesView, BoundaryError]:
        async def read() -> DashboardStepFileChangesView:
            state, step = await self._owner(call, context_id, run_id, step_id)
            changes = step_file_changes(state, step.step_id)
            return DashboardStepFileChangesView(
                context_id=context_id,
                run_id=run_id,
                step_id=step_id,
                changes=changes.changes,
            )

        return await boundary_result(read)

    async def _snapshot(
        self, call: BoundaryCallContext, state: ContextState, step: StepProjection
    ) -> AgentPromptSnapshot | None:
        operation = state.operations.decision_of(step.step_id)
        if operation is None:
            return None
        return assemble_recorded_prompt(step.step_id, state)

    async def full_context(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        run_id: RunId,
        step_id: StepId,
    ) -> Result[DashboardStepFullContextView, BoundaryError]:
        async def read() -> DashboardStepFullContextView:
            state, step = await self._owner(call, context_id, run_id, step_id)
            operation = state.operations.decision_of(step_id)
            if operation is None:
                return _unavailable(
                    step, DashboardStepContextUnavailableReason.DECISION_NOT_REQUESTED
                )
            arguments = operation.request.arguments
            if not isinstance(arguments, dict):
                raise ValueError("Recorded model decision arguments must be an object")
            driver = LlmDriverSpec.model_validate(arguments.get("driver"))
            parser = arguments.get("parser_version")
            if not isinstance(parser, str) or not parser.strip():
                raise ValueError(
                    "Recorded model decision requires its actual parser version"
                )
            snapshot = await self._snapshot(call, state, step)
            model_id = None if driver.model_id is None else ModelId(driver.model_id)
            if snapshot is None:
                return _unavailable(
                    step,
                    DashboardStepContextUnavailableReason.AGENT_PROMPT_SNAPSHOT_NOT_RECORDED,
                    operation=operation,
                    model_id=model_id,
                    parser_version=parser,
                )
            previous = None
            for prior in reversed(state.prior_history_steps(before_seq=step.seq)):
                previous = await self._snapshot(call, state, prior)
                if previous is not None:
                    break
            variable_diff, handle_diff, diff_reason = _step_namespace_diffs(
                step, snapshot
            )
            namespace = snapshot.namespace_observation
            handles = None if namespace is None else namespace.handles
            form, reason = _state_form_view(snapshot)
            run = state.run(run_id)
            contracts = await self._port.handle_contracts(call, run)
            observations = []
            for observed in (
                *state.prior_history_steps(before_seq=step.seq),
                step,
            ):
                await checkpoint()
                if state_assembles_prompt(observed.step_id, state):
                    observations.append(
                        (observed, state_prompt_namespace(observed.step_id, state))
                    )
                else:
                    recorded = await self._snapshot(call, state, observed)
                    if recorded is not None:
                        observations.append((observed, recorded.namespace_observation))
            view = DashboardStepFullContextView(
                context_id=context_id,
                run_id=run_id,
                step_id=step_id,
                step_seq=int(step.seq),
                availability=DashboardStepContextAvailability.AVAILABLE,
                unavailable_reason=None,
                operation_id=operation.operation_id,
                operation_phase=operation.phase,
                operation_outcome=operation.outcome,
                model_id=model_id,
                parser_version=parser,
                data_plane_sections=snapshot.data_plane_sections,
                capability_instruction=snapshot.capability_instruction,
                capabilities=snapshot.capabilities,
                memory_root=await self._port.memory_root(call, run),
                prompt_composition=prompt_composition_view(
                    state, snapshot, previous, operation=operation
                ),
                full_context=tuple(
                    DashboardProviderMessageView(
                        role=DashboardPromptRole(item.role),
                        content=item.content,
                        tool_calls=tuple(
                            _replayed_call_view(tool) for tool in item.tool_calls
                        ),
                        tool_call_id=item.tool_call_id,
                    )
                    for item in render_agent_provider_messages(snapshot)
                ),
                variables_diff=variable_diff,
                handles_diff=handle_diff,
                namespace_diff_unavailable_reason=diff_reason,
                mailbox_items=_mailbox_items_view(snapshot),
                live_functions=None if namespace is None else namespace.functions,
                live_handles=handles,
                handle_contracts=None
                if handles is None
                else _handle_contract_views(contracts, handles),
                live_variables=None if namespace is None else namespace.variables,
                variable_memory=_variable_memory_view(snapshot),
                variable_attribution=None
                if namespace is None
                else await to_thread.run_sync(variable_attribution, observations),
                work_items=_work_items_view(snapshot),
                skills=_skills_view(snapshot),
                instructions=_instructions_view(snapshot),
                code_history_entries=_code_history_entries_view(snapshot),
                code_history_compacted_until_step_seq=_code_history_compacted_until(
                    snapshot
                ),
                state_form=form,
                state_full_reason=reason,
            )
            if len(view.model_dump_json().encode("utf-8")) > 8 * 1024 * 1024:
                raise ValueError(
                    "Recorded Step prompt exceeds the response safety limit"
                )
            return view

        return await boundary_result(read)


def _unavailable(
    step: StepProjection,
    reason: DashboardStepContextUnavailableReason,
    *,
    operation: OperationRecord | None = None,
    model_id: ModelId | None = None,
    parser_version: str | None = None,
) -> DashboardStepFullContextView:
    return DashboardStepFullContextView(
        context_id=step.context_id,
        run_id=step.run_id,
        step_id=step.step_id,
        step_seq=int(step.seq),
        availability=DashboardStepContextAvailability.UNAVAILABLE,
        unavailable_reason=reason,
        operation_id=None if operation is None else operation.operation_id,
        operation_phase=None if operation is None else operation.phase,
        operation_outcome=None if operation is None else operation.outcome,
        model_id=model_id,
        parser_version=parser_version,
        data_plane_sections=None,
        memory_root=None,
        full_context=(),
    )
