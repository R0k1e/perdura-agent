"""Context closure is durable only after its own execution has settled."""

import pytest
from helpers.context_execution import bind_responsible, read_responsible
from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.conversation import InferenceInvocation
from perdura.kernel.context.inference_admission import (
    InferenceAdmitted,
    TerminateInference,
    inference_admission_message_definition,
    inference_termination_command_definition,
    inference_termination_message_definition,
    native_admission_fact,
)
from perdura.kernel.context.lifecycle_commands import (
    FinalizeContextClose,
    ReopenContext,
    RequestContextClose,
    lifecycle_command_definitions,
    lifecycle_message_definitions,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.open_lineage import (
    ContextLifecycleRefusalReason,
    ContextLifecycleRefused,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
)

OWNER = ContextId("research")


def _state() -> ContextState:
    return bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=OWNER,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Research",
                instructions="",
                opened_message_id=MessageId("opened"),
            ),
        )
    )


def _request(model, *, revision: int = 0, owner: ContextId = OWNER):
    lineage = (
        {"lineage": ContextLineage(nodes=(_state().record,))}
        if model is ReopenContext
        else {}
    )
    return model(
        context_id=owner,
        expected_revision=revision,
        message_id=MessageId(f"{model.__name__}-{revision}"),
        occurred_at=OccurredAt(10),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("test.lifecycle"),
        ),
        **lineage,
    )


def _apply(state: ContextState, request) -> ContextState:
    if isinstance(request, ReopenContext) and request.context_id == OWNER:
        # The reopen use case reads the target's own lineage under the hold.
        request = request.model_copy(
            update={"lineage": ContextLineage(nodes=(state.record,))}
        )
    definition = next(
        item
        for item in lifecycle_command_definitions()
        if item.input_model is type(request)
    )
    (fact,) = definition.decision(request, state)
    message = next(
        item for item in lifecycle_message_definitions() if item.name == fact.meta.name
    )
    updated = message.reducer(state, fact)
    assert isinstance(updated, ContextState)
    return updated


def test_close_request_commits_closing_and_preserves_history_and_declarations() -> None:
    state = _state()
    updated = _apply(state, _request(RequestContextClose))
    assert (updated.record.lifecycle, updated.record.revision) == (
        ContextLifecycle.CLOSING,
        1,
    )
    assert updated.communication == state.communication
    assert updated.record.declarations == state.record.declarations


def test_finalization_requires_closing_and_every_own_run_settled() -> None:
    state = _state()
    with pytest.raises(ContextCommandRefused):
        _apply(state, _request(FinalizeContextClose))
    lineage = ContextLineage(nodes=(state.record,))
    state = admit_run(
        state,
        RunInvocation(
            context_id=OWNER,
            run_id=RunId("one"),
            operation_id=OperationId("admit"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    closing = _apply(state, _request(RequestContextClose))
    with pytest.raises(ContextCommandRefused):
        _apply(closing, _request(FinalizeContextClose, revision=1))


def test_empty_context_finalizes_without_deleting_owned_history() -> None:
    closing = _apply(_state(), _request(RequestContextClose))
    closed = _apply(closing, _request(FinalizeContextClose, revision=1))
    assert (closed.record.lifecycle, closed.record.revision) == (
        ContextLifecycle.CLOSED,
        2,
    )
    assert closed.communication == closing.communication


@pytest.mark.parametrize(
    "model", (RequestContextClose, FinalizeContextClose, ReopenContext)
)
def test_foreign_owner_and_stale_revision_are_refused(model) -> None:
    state = _state()
    if model is FinalizeContextClose:
        state = _apply(state, _request(RequestContextClose))
    elif model is ReopenContext:
        state = _apply(
            _apply(state, _request(RequestContextClose)),
            _request(FinalizeContextClose, revision=1),
        )
    for request in (
        _request(model, owner=ContextId("foreign"), revision=state.record.revision),
        _request(model, revision=state.record.revision + 1),
    ):
        with pytest.raises(ContextCommandRefused):
            _apply(state, request)


def test_requesting_close_again_requires_the_original_command_receipt() -> None:
    closing = _apply(_state(), _request(RequestContextClose))
    with pytest.raises(ContextCommandRefused):
        _apply(closing, _request(RequestContextClose, revision=1))


@pytest.mark.parametrize("model,expected", ((ReopenContext, ContextLifecycle.OPEN),))
def test_closed_transition_preserves_recorded_owner_contents(model, expected) -> None:
    closing = _apply(_state(), _request(RequestContextClose))
    closed = _apply(closing, _request(FinalizeContextClose, revision=1))
    changed = _apply(closed, _request(model, revision=2))
    assert (changed.record.lifecycle, changed.record.revision) == (expected, 3)
    assert changed.communication == closed.communication
    assert changed.record.declarations == closed.record.declarations
    assert changed.runs == closed.runs
    assert tuple(head for item in changed.work.items for head in item.results) == tuple(
        head for item in closed.work.items for head in item.results
    )


@pytest.mark.parametrize(
    "lifecycle",
    (ContextLifecycle.OPEN, ContextLifecycle.CLOSING),
)
def test_reopen_accepts_only_closed_owners(lifecycle) -> None:
    original = _state()
    state = original.model_copy(
        update={"record": original.record.model_copy(update={"lifecycle": lifecycle})}
    )
    with pytest.raises(ContextCommandRefused):
        _apply(state, _request(ReopenContext))


def test_reopen_refuses_unsettled_run_state() -> None:
    initial = _state()
    lineage = ContextLineage(nodes=(initial.record,))
    admitted = admit_run(
        initial,
        RunInvocation(
            context_id=OWNER,
            run_id=RunId("pending"),
            operation_id=OperationId("pending-admission"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(initial),
        system_recovery_ceiling=3,
    )
    state = admitted.model_copy(
        update={
            "record": admitted.record.model_copy(
                update={"lifecycle": ContextLifecycle.CLOSED}
            )
        }
    )
    with pytest.raises(ContextCommandRefused):
        _apply(state, _request(ReopenContext))


def test_close_cannot_finalize_an_active_native_inference() -> None:
    initial = _state()
    endpoint = initial.record.responsible_endpoint_id
    assert endpoint is not None
    request = _request(RequestContextClose)
    invocation = InferenceInvocation(
        context_id=OWNER,
        operation_id=OperationId("pending-inference"),
        wake_message_id=initial.record.opened_message_id,
    )
    fact = native_admission_fact(
        initial,
        invocation=invocation,
        configuration=resolve_context(ContextLineage(nodes=(initial.record,))),
        model_id="fake-model",
        endpoint_id=endpoint,
        skills=(),
        message_id=MessageId("inference-admitted"),
        occurred_at=request.occurred_at,
        source=request.source,
    )
    assert isinstance(fact.data, InferenceAdmitted)
    active = inference_admission_message_definition().reducer(initial, fact)
    assert isinstance(active, ContextState)
    assert active.code_runs.active_inference() is not None
    assert not active.runs
    closing = _apply(active, request)
    close = _request(FinalizeContextClose, revision=1)
    with pytest.raises(ContextCommandRefused):
        _apply(closing, close)
    (terminal,) = inference_termination_command_definition().decision(
        TerminateInference(
            context_id=OWNER,
            inference_id=invocation.operation_id,
            phase=InferencePhase.CANCELLED,
            message_id=MessageId("cancelled-inference"),
            occurred_at=OccurredAt(11),
            source=request.source,
        ),
        closing,
    )
    settled = inference_termination_message_definition().reducer(closing, terminal)
    assert isinstance(settled, ContextState)
    closed = _apply(settled, close)
    assert closed.record.lifecycle is ContextLifecycle.CLOSED
    assert closed.code_runs.admissions == settled.code_runs.admissions


def test_lifecycle_has_no_archive_state_or_command() -> None:
    assert {phase.value for phase in ContextLifecycle} == {
        "open",
        "closing",
        "closed",
    }
    assert {item.name for item in lifecycle_command_definitions()} == {
        "context.request_close",
        "context.finalize_close",
        "context.reopen",
    }


def _child_under(parent: ContextLifecycle) -> tuple[ContextRecord, ContextState]:
    ancestor = ContextRecord(
        context_id=ContextId("parent"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Parent",
        instructions="",
        lifecycle=parent,
    )
    original = _state()
    closed = original.model_copy(
        update={
            "record": original.record.model_copy(
                update={
                    "parent_context_id": ancestor.context_id,
                    "lifecycle": ContextLifecycle.CLOSED,
                    "revision": 2,
                }
            )
        }
    )
    return ancestor, closed


@pytest.mark.parametrize("parent", (ContextLifecycle.CLOSING, ContextLifecycle.CLOSED))
def test_reopen_under_a_non_open_ancestor_is_refused_naming_it(parent) -> None:
    ancestor, closed = _child_under(parent)
    request = _request(ReopenContext, revision=2).model_copy(
        update={"lineage": ContextLineage(nodes=(ancestor, closed.record))}
    )
    definition = next(
        item
        for item in lifecycle_command_definitions()
        if item.input_model is ReopenContext
    )
    with pytest.raises(ContextLifecycleRefused) as refused:
        definition.decision(request, closed)
    assert refused.value.reason is ContextLifecycleRefusalReason.ANCESTOR_NOT_OPEN
    assert (refused.value.context_id, refused.value.lifecycle) == (
        ancestor.context_id,
        parent,
    )


def test_reopen_under_open_ancestors_reopens_only_its_own_context() -> None:
    ancestor, closed = _child_under(ContextLifecycle.OPEN)
    request = _request(ReopenContext, revision=2).model_copy(
        update={"lineage": ContextLineage(nodes=(ancestor, closed.record))}
    )
    definition = next(
        item
        for item in lifecycle_command_definitions()
        if item.input_model is ReopenContext
    )
    (fact,) = definition.decision(request, closed)
    assert fact.data.model_dump() == {"context_id": OWNER, "expected_revision": 2}
