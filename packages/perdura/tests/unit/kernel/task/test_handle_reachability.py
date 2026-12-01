"""First-reachable Handle facts and teaching derive from exact native Runs."""

from __future__ import annotations

from helpers.compound_context_facts import observations
from helpers.context_definitions import context_commands
from helpers.long_context_history import long_context
from helpers.python_values import python_value_ref
from helpers.runtime_context import runtime_context
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.tool.documentation_snapshot import (
    ModuleNodeSnapshot,
    ToolDocsSnapshot,
)
from perdura.abi.tool.handle_status import ReferenceState, SessionState
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.specification import (
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleMethodExecutorKind,
    HandleMethodSpec,
    HandleSpec,
    ModuleTier,
    ToolCallKind,
    ToolEffect,
    ToolGist,
    ToolReturnKind,
    ToolSpec,
    ToolTier,
)
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import WorkState
from perdura.kernel.execution.handle_reachability import (
    first_reachable_handle_types,
    handle_type_contract_guides,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.namespace_observation import (
    StepNamespaceHandleObservation,
    StepNamespaceHandleState,
    StepNamespaceObservation,
)
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.execution.step_report import (
    STEP_REPORT,
    StepReport,
    StepReportOutcome,
)
from perdura.kernel.execution.step_report_transform import step_report_guide
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.commands import RecordStepExit, RunContinue
from perdura.kernel.run.messages import STEP_EXIT_RECORDED, StepExitRecorded
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    StepSeq,
)

_CONTEXT_ID = ContextId("long-context")
_RUN_ID = RunId("run-0")


def _message(name, message_id: str, data, at: float) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id="actor:job:task",
            ),
            at=OccurredAt(at),
        ),
        data=data,
    )


def _handle_observation(
    public_path: str, handle_type: str
) -> StepNamespaceHandleObservation:
    return StepNamespaceHandleObservation(
        public_path=public_path,
        handle_type=handle_type,
        lifecycle_kind=HandleLifecycleKind.RESOURCE,
        state=StepNamespaceHandleState(
            kind=handle_type.lower(),
            identity={},
            reference=ReferenceState.PRESENT,
            session=SessionState.OPEN,
            summary="ready",
            details={},
        ),
    )


def _execution_record(
    *,
    step_index: int,
    handle_types: tuple[str, ...],
    execution_result: StepOutput | None = None,
) -> StepExecutionRecord:
    return StepExecutionRecord(
        execution_ms=0.0,
        runtime_context=runtime_context(
            step_index=step_index,
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            step_id=StepId("step-1"),
        ),
        canonical_code="pass\n",
        execution_result=execution_result,
        text_output="",
        namespace_observation=StepNamespaceObservation(
            functions=(),
            handles=tuple(
                _handle_observation(f"handle_{index}", handle_type)
                for index, handle_type in enumerate(handle_types)
            ),
            variables=(),
            variable_memory_total_bytes=0,
        ),
    )


def _active_started_state() -> ContextState:
    base = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    step = base.steps[0].model_copy(
        update={
            "step_id": StepId("step-1"),
            "inbox_message_ids": (),
            "wake_message_ids": (),
        }
    )
    run = base.runs[0].model_copy(update={"step_ids": (step.step_id,)})
    return base.model_copy(
        update={
            "steps": (step,),
            "runs": (run,),
            "operations": OperationState(),
            "step_prompts": StepPromptState(),
            "work": WorkState(),
        }
    )


def _reduce(state: ContextState, message: Message) -> ContextState:
    definition = next(
        item for item in context_message_definitions() if item.name == message.meta.name
    )
    result = definition.reducer(state, message)
    assert isinstance(result, ContextState)
    return result


def _decide(command: RecordStepExit, state: ContextState) -> tuple[Message, ...]:
    definition = next(
        item
        for item in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if str(item.name) == "run.record_step_exit"
    )
    return definition.decision(command, state)


def _exit_batch(
    state: ContextState,
    *,
    step_id: StepId,
    step_message_id: str,
    handle_types: tuple[str, ...],
) -> tuple[Message, ...]:
    output = StepOutput(value=python_value_ref("step-output"))
    execution = _execution_record(
        step_index=0, handle_types=handle_types, execution_result=output
    )
    return _decide(
        RecordStepExit(
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            step_id=step_id,
            attempt=AttemptOrdinal(1),
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED, output=output, error=None
            ),
            transition=RunContinue(),
            execution=execution,
            message_id=MessageId(step_message_id),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id="test:reachability",
            ),
            occurred_at=OccurredAt(4.0),
        ),
        state,
    )


def _exit_facts(batch: tuple[Message, ...]) -> tuple[Message, ...]:
    """The canonical native Run facts used to advance first-reach state."""
    return tuple(message for message in batch if message.meta.name != STEP_REPORT)


def _exit_payload(batch: tuple[Message, ...]) -> StepExitRecorded:
    payload = next(fact.data for fact in batch if fact.meta.name == STEP_EXIT_RECORDED)
    assert isinstance(payload, StepExitRecorded)
    return payload


def test_a_new_handle_type_mints_one_fact_and_grows_the_run_set() -> None:
    state = _active_started_state()

    messages = _exit_batch(
        state,
        step_id=StepId("step-1"),
        step_message_id="step-1-exit",
        handle_types=("ShellInvocationHandle",),
    )

    payload = _exit_payload(messages)
    assert payload.first_reachable == ("ShellInvocationHandle",)
    assert payload.run_id == _RUN_ID
    assert payload.step_id == StepId("step-1")

    reduced = state
    for message in _exit_facts(messages):
        reduced = _reduce(reduced, message)
    assert reduced.run(_RUN_ID).observed_handle_types == ("ShellInvocationHandle",)


def test_a_handle_type_already_observed_mints_nothing_again() -> None:
    state = _active_started_state()
    first_batch = _exit_batch(
        state,
        step_id=StepId("step-1"),
        step_message_id="step-1-exit",
        handle_types=("ShellInvocationHandle",),
    )
    for message in _exit_facts(first_batch):
        state = _reduce(state, message)

    messages = first_reachable_handle_types(
        RecordStepExit(
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            step_id=StepId("step-1"),
            attempt=AttemptOrdinal(1),
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
                error=None,
            ),
            transition=RunContinue(),
            execution=_execution_record(
                step_index=0, handle_types=("ShellInvocationHandle",)
            ),
            message_id=MessageId("step-2-exit"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id="test:reachability",
            ),
            occurred_at=OccurredAt(5.0),
        ),
        state,
    )

    assert messages == ()


def test_two_new_handle_types_in_one_step_each_mint_their_own_fact() -> None:
    state = _active_started_state()

    messages = _exit_batch(
        state,
        step_id=StepId("step-1"),
        step_message_id="step-1-exit",
        handle_types=("ShellInvocationHandle", "MCPCallHandle"),
    )

    assert _exit_payload(messages).first_reachable == (
        "ShellInvocationHandle",
        "MCPCallHandle",
    )


def test_no_execution_record_mints_nothing() -> None:
    state = _active_started_state()

    messages = first_reachable_handle_types(
        RecordStepExit(
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            step_id=StepId("step-1"),
            attempt=AttemptOrdinal(1),
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
                error=None,
            ),
            transition=RunContinue(),
            execution=None,
            message_id=MessageId("step-1-exit"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id="test:reachability",
            ),
            occurred_at=OccurredAt(4.0),
        ),
        state,
    )

    assert messages == ()


def test_a_type_only_ever_nested_still_mints_first_reach() -> None:
    """`namespace_handle_types` (the full recursive scan) mints a first-reach
    fact for a Handle type that never had a bare top-level binding at all; a
    namespace Handle binding is found at any depth."""

    state = _active_started_state()

    messages = first_reachable_handle_types(
        RecordStepExit(
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            step_id=StepId("step-1"),
            attempt=AttemptOrdinal(1),
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
                error=None,
            ),
            transition=RunContinue(),
            execution=_execution_record(step_index=0, handle_types=()),
            namespace_handle_types=("WebDownloadHandle",),
            message_id=MessageId("step-1-exit"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id="test:reachability",
            ),
            occurred_at=OccurredAt(4.0),
        ),
        state,
    )

    assert messages == ("WebDownloadHandle",)


def test_fresh_per_step_bare_observation_still_fires_with_empty_new_field() -> None:
    """`FRESH_PER_STEP` residency may never populate
    `namespace_handle_types` (no generation is ever published), so the union
    falls back to the existing one-level `observation.handles` -- a bare
    Handle in that observation must still trigger first-reach."""

    state = _active_started_state()

    messages = first_reachable_handle_types(
        RecordStepExit(
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            step_id=StepId("step-1"),
            attempt=AttemptOrdinal(1),
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
                error=None,
            ),
            transition=RunContinue(),
            execution=_execution_record(
                step_index=0, handle_types=("ShellInvocationHandle",)
            ),
            namespace_handle_types=(),
            message_id=MessageId("step-1-exit"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id="test:reachability",
            ),
            occurred_at=OccurredAt(4.0),
        ),
        state,
    )

    assert messages == ("ShellInvocationHandle",)


def _handle_spec(*, tier: HandleDisclosureTier) -> HandleSpec:
    return HandleSpec(
        handle_type="ShellInvocationHandle",
        description="A running shell invocation.",
        resource_type="shell_invocation",
        identity_fields=("invocation_id",),
        tier=tier,
        custom_methods=(
            HandleMethodSpec(
                name="get",
                signature="async def get() -> ShellResult",
                description="Await the invocation's committed result.",
                executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                result_authority=MessageAuthority.RUNTIME,
            ),
        ),
        visible_prefix="shell",
    )


def test_guide_is_silent_for_an_unregistered_handle_type() -> None:
    snapshot = ToolDocsSnapshot(handle_specs=())

    guide = handle_type_contract_guides(
        "SomeUnregisteredHandle",
        AgentViewContext(tool_docs_snapshot=snapshot),
    )

    assert guide == ()


def _method(name: str, signature: str) -> HandleMethodSpec:
    return HandleMethodSpec(
        name=name,
        description=f"Call {name}.",
        signature=signature,
        executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )


def _fixture_handle(
    handle_type: str,
    methods: tuple[tuple[str, str], ...],
    *,
    tier: HandleDisclosureTier = HandleDisclosureTier.RESIDENT,
) -> HandleSpec:
    return HandleSpec(
        handle_type=handle_type,
        description=f"A fixture {handle_type}.",
        resource_type="fixture",
        identity_fields=("fixture_id",),
        tier=tier,
        custom_methods=tuple(_method(name, signature) for name, signature in methods),
        visible_prefix="fixture.handle",
    )


def _catalog_snapshot(*handles: HandleSpec) -> ToolDocsSnapshot:
    """A fixture catalog: the static catalog names every method of its Handles.

    A fixture uses that fact; it does not snapshot the production prompt.
    """

    return ToolDocsSnapshot(
        module_nodes={
            "work": ModuleNodeSnapshot(full_name="work", tier=ModuleTier.STANDARD)
        },
        module_docs={"work": ModuleDocs(prompt_summary="Work items.")},
        tool_specs=(
            ToolSpec(
                name="create",
                module="work",
                description="Create one WorkItem.",
                tier=ToolTier.SIGNED,
                signature="await work.create() -> WorkItemHandle",
                call_kind=ToolCallKind.LOCAL,
                return_kind=ToolReturnKind.HANDLE,
                gist=ToolGist.VALUE,
                handle_type="WorkItemHandle",
                effect=ToolEffect.OBSERVE,
                result_authority=MessageAuthority.RUNTIME,
            ),
        ),
        handle_specs=handles,
    )


_WORK_METHODS = (
    ("start", "async def start() -> WorkItemHandleStateDict"),
    ("wait", "async def wait() -> WorkItemHandleStateDict"),
    ("complete", "async def complete() -> WorkItemHandleStateDict"),
)
_REVISE = ("revise", "async def revise() -> WorkItemHandleStateDict")
_WIDGET_METHODS = (
    ("open", "async def open() -> WidgetState"),
    ("close", "async def close() -> WidgetState"),
)


def _guide_for(snapshot: ToolDocsSnapshot, *handle_types: str) -> tuple[str, ...]:
    report = StepReport(
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        step_id=StepId("step-1"),
        index=StepSeq(0),
        mode=StepMode.NORMAL,
        outcome=StepReportOutcome.COMPLETED,
        handles_now_reachable=handle_types,
    )
    message = _message(STEP_REPORT, "step-report-arrival", report, 4.0)
    return step_report_guide(message, AgentViewContext(tool_docs_snapshot=snapshot))


def test_a_type_whose_every_method_is_signed_in_the_catalog_gets_no_guide() -> None:
    handle = _fixture_handle("WorkItemHandle", _WORK_METHODS)
    snapshot = _catalog_snapshot(handle)

    assert (
        handle_type_contract_guides(
            "WorkItemHandle",
            AgentViewContext(tool_docs_snapshot=snapshot),
        )
        == ()
    )


def test_one_unsigned_method_still_arrives_with_every_signature() -> None:
    """WorkItemHandle's custom methods are in the static catalog.

    An extra method on that handle is rendered with the others, so the arrival
    guide stays empty. A type the catalog does not enumerate still arrives.
    """

    handle = _fixture_handle("WorkItemHandle", (*_WORK_METHODS, _REVISE))
    snapshot = _catalog_snapshot(handle)

    assert (
        handle_type_contract_guides(
            "WorkItemHandle",
            AgentViewContext(tool_docs_snapshot=snapshot),
        )
        == ()
    )


def test_a_type_that_arrives_later_is_not_taught_again() -> None:
    state = _active_started_state()
    first = _exit_batch(
        state,
        step_id=StepId("step-1"),
        step_message_id="step-1-exit",
        handle_types=("WidgetHandle",),
    )
    first_report = next(
        message for message in observations(first) if message.meta.name == STEP_REPORT
    )
    assert first_report.data.handles_now_reachable == ("WidgetHandle",)
    for message in _exit_facts(first):
        state = _reduce(state, message)

    second = first_reachable_handle_types(
        RecordStepExit(
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            step_id=StepId("step-1"),
            attempt=AttemptOrdinal(1),
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
                error=None,
            ),
            transition=RunContinue(),
            execution=_execution_record(step_index=1, handle_types=("WidgetHandle",)),
            message_id=MessageId("step-2-exit"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id="test:reachability",
            ),
            occurred_at=OccurredAt(5.0),
        ),
        state,
    )

    assert second == ()


def test_signed_available_contracts_are_not_repeated_on_arrival() -> None:
    for tier in HandleDisclosureTier:
        handle = _handle_spec(tier=tier)
        snapshot = ToolDocsSnapshot(handle_specs=(handle,))
        assert (
            handle_type_contract_guides(
                handle.handle_type, AgentViewContext(tool_docs_snapshot=snapshot)
            )
            == ()
        )


def test_several_available_receivers_do_not_push_duplicate_contracts() -> None:
    widget = _fixture_handle("WidgetHandle", _WIDGET_METHODS)
    other = _fixture_handle(
        "OtherHandle",
        (("ping", "async def ping() -> str"),),
        tier=HandleDisclosureTier.CHAIN,
    )
    assert (
        _guide_for(_catalog_snapshot(widget, other), "WidgetHandle", "OtherHandle")
        == ()
    )
