"""What a command validates is what it created or replaced (COST-COMMIT-001).

Each case is stated as a relation between two verdicts: the delta validator's
and the whole-state oracle's over the same input. Where they agree, the
narrowing changed nothing; where they differ, the difference is the one the
specification names, and the case says so.
"""

from __future__ import annotations

import pytest
from helpers.conversation_state import (
    conversation_of,
    validated_conversation_state,
)
from helpers.long_context_history import long_context
from helpers.runtime_context import runtime_context
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
    revalidate_closed_frozen_model,
    revalidate_replaced_nodes,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.ownership import PluginBinding
from perdura.kernel.context.resolution import ResolvedPlugin
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import AttemptOrdinal, StepOutput
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.inbox_models import (
    RunInboxDelivery,
    RunInboxFrame,
    RunInboxState,
)
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
    StepId,
    StepSeq,
)


def _operation(index: int, *, state: ContextState) -> OperationRecord:
    step = state.steps[0]
    return OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(f"operation-{index}"),
        context_id=state.record.context_id,
        run_id=step.run_id,
        origin=StepOperationOrigin(step_id=step.step_id),
        request=SyscallRequest(
            name=SyscallName("entropy.bytes"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"count": index},
        ),
        request_message_id=MessageId(f"operation-{index}-requested"),
        requested_at=OccurredAt(float(index)),
        deadline_at=None,
        phase=OperationPhase.REQUEST_COMMITTED,
    )


def _installed_state() -> ContextState:
    state = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    operations = OperationState(
        operations=(
            _operation(0, state=state),
            _operation(1, state=state),
            *state.operations.operations,
        )
    )
    return validated_conversation_state(state, {"operations": operations})


def _delta_verdict(previous: ContextState, candidate: ContextState) -> str | None:
    try:
        revalidate_replaced_nodes(
            candidate,
            previous=previous,
            model_type=ContextState,
            location="test.delta",
        )
    except ValueError as error:
        return str(error)
    return None


def _oracle_verdict(candidate: ContextState) -> str | None:
    try:
        revalidate_closed_frozen_model(
            candidate,
            model_type=ContextState,
            location="test.oracle",
        )
    except ValueError as error:
        return str(error)
    return None


def test_a_replaced_node_built_by_model_copy_is_refused_like_the_oracle() -> None:
    previous = _installed_state()
    invalid_record = previous.record.model_copy(update={"title": ""})
    candidate = previous.model_copy(update={"record": invalid_record})

    delta = _delta_verdict(previous, candidate)
    oracle = _oracle_verdict(candidate)

    assert delta is not None
    assert oracle is not None
    assert "title" in delta
    assert "title" in oracle


def test_a_new_element_built_by_model_construct_is_refused_like_the_oracle() -> None:
    previous = _installed_state()
    appended = OperationRecord.model_construct(
        **{
            **_operation(2, state=previous).__dict__,
            "phase": "not-a-phase",
        }
    )
    candidate = previous.model_copy(
        update={
            "operations": OperationState.model_construct(
                operations=(*previous.operations.operations, appended)
            )
        }
    )

    delta = _delta_verdict(previous, candidate)
    oracle = _oracle_verdict(candidate)

    assert delta is not None
    assert oracle is not None
    assert "phase" in delta
    assert "phase" in oracle


def test_a_valid_replacement_is_accepted_and_keeps_every_untouched_node() -> None:
    previous = _installed_state()
    appended = _operation(2, state=previous)
    candidate = previous.model_copy(
        update={
            "operations": OperationState(
                operations=(*previous.operations.operations, appended)
            ),
            "log_position": LogPosition(2),
        }
    )

    installed = revalidate_replaced_nodes(
        candidate,
        previous=previous,
        model_type=ContextState,
        location="test.delta",
    )

    assert installed.record is previous.record
    assert all(
        kept is original
        for kept, original in zip(
            installed.operations.operations[:-1],
            previous.operations.operations,
            strict=True,
        )
    )
    # The appended record is the one node this command created, so it is the
    # one the validator rebuilt: it is equal to what the reducer produced and
    # is not the same object, which is exactly how the planner recognises it.
    assert installed.operations.operations[-1] == appended
    assert installed.operations.operations[-1] is not appended
    assert _oracle_verdict(installed) is None


def test_a_container_whose_contents_changed_reruns_its_own_validators() -> None:
    """`OperationState` decides uniqueness over the contents it was handed."""

    previous = _installed_state()
    duplicate = previous.operations.operations[0]
    candidate = previous.model_copy(
        update={
            "operations": OperationState.model_construct(
                operations=(*previous.operations.operations, duplicate)
            )
        }
    )

    delta = _delta_verdict(previous, candidate)
    oracle = _oracle_verdict(candidate)

    assert delta is not None
    assert oracle is not None
    assert "unique OperationIds" in delta
    assert "unique OperationIds" in oracle


def test_a_fault_in_an_untouched_node_is_the_recovery_boundary_s_to_find() -> None:
    """The one narrowing this change makes, stated as the difference it is.

    A `JsonValue` payload mutated in place after it was validated is the only
    way an installed node can become invalid without a reducer replacing it.
    The command no longer re-reads that node, so it does not refuse; the
    whole-state oracle recovery runs at load still does, which is why the
    live-state-equals-recovered contract is what guards the shortcut.
    """

    previous = _installed_state()
    untouched = previous.operations.operations[0]
    arguments = untouched.request.arguments
    assert isinstance(arguments, dict)
    arguments["count"] = object()
    candidate = previous.model_copy(update={"log_position": LogPosition(2)})

    delta = _delta_verdict(previous, candidate)
    oracle = _oracle_verdict(candidate)

    assert delta is None
    assert oracle is not None
    assert "count" in oracle


def _ownership_state(*, reserved: bool = False) -> ContextState:
    state = long_context(runs=2, steps_per_run=1, messages_per_run=0).state
    if not reserved:
        return state
    step = state.steps[0]
    message_id = MessageId("ownership-reserved-input")
    frame = RunInboxFrame(
        message_id=message_id,
        schema_version=SchemaVersion(1),
        meta=MessageMeta(
            id=message_id,
            name=parse_message_name("test.ownership_input"),
            at=OccurredAt(1),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:ownership"),
            ),
        ),
        payload={},
    )
    return validated_conversation_state(
        state,
        {
            "inbox": RunInboxState(
                frames=(frame,),
                deliveries=(
                    RunInboxDelivery(
                        run_id=step.run_id,
                        message_id=message_id,
                        position=LogPosition(1),
                        phase=RunInboxDeliveryPhase.RESERVED,
                        reserved_by_step_id=step.step_id,
                    ),
                ),
            ),
        },
    )


def _ownership_candidate(previous: ContextState, case: str) -> ContextState:
    """Change real immutable nodes; only the canonical validators judge them."""

    if case == "invalid-root-position":
        return previous.model_copy(update={"log_position": "not-a-position"})
    runs = previous.runs
    steps = previous.steps
    first, active = runs
    settled_step, active_step = steps
    operation = previous.operations.operations[0]
    if case in {"foreign-operation", "unknown-operation-run", "wrong-operation-step"}:
        changes: dict[str, dict[str, object]] = {
            "foreign-operation": {"context_id": ContextId("other-context")},
            "unknown-operation-run": {"run_id": RunId("unadmitted-run")},
            "wrong-operation-step": {"run_id": active.invocation.run_id},
        }
        changed = operation.model_copy(update=changes[case])
        return previous.model_copy(
            update={
                "operations": previous.operations.model_copy(
                    update={
                        "operations": (changed, *previous.operations.operations[1:])
                    }
                )
            }
        )
    if case == "duplicate-run":
        runs = (*runs, first)
    elif case == "duplicate-invocation":
        invocation = active.invocation.model_copy(
            update={"operation_id": first.invocation.operation_id}
        )
        runs = (first, active.model_copy(update={"invocation": invocation}))
    elif case == "duplicate-step":
        steps = (*steps, settled_step)
    elif case == "missing-step-reference":
        runs = (first.model_copy(update={"step_ids": ()}), active)
    elif case == "shared-step-reference":
        runs = (first, active.model_copy(update={"step_ids": first.step_ids}))
    elif case == "foreign-step":
        steps = (
            settled_step,
            active_step.model_copy(update={"context_id": ContextId("other-context")}),
        )
    elif case == "wrong-step-index":
        steps = (settled_step, active_step.model_copy(update={"seq": StepSeq(0)}))
    elif case == "removed-operation-parent":
        runs, steps = (active,), (active_step,)
    elif case == "removed-reserved-step":
        runs = (first.model_copy(update={"step_ids": ()}), active)
        steps = (active_step,)
    elif case == "foreign-reserved-step":
        delivery = previous.inbox.deliveries[0].model_copy(
            update={"run_id": active.invocation.run_id}
        )
        return previous.model_copy(
            update={
                "inbox": previous.inbox.model_copy(update={"deliveries": (delivery,)})
            }
        )
    elif case == "terminal-clock":
        steps = (settled_step.model_copy(update={"terminal_at": None}), active_step)
    elif case == "execution-origin":
        execution = settled_step.execution
        assert execution is not None
        changed = execution.model_copy(
            update={
                "runtime_context": runtime_context(
                    context_id=settled_step.context_id,
                    run_id=settled_step.run_id,
                    step_id=StepId("another-step"),
                    step_index=int(settled_step.seq),
                )
            }
        )
        steps = (settled_step.model_copy(update={"execution": changed}), active_step)
    elif case == "terminal-output":
        terminal = settled_step.terminal
        assert terminal is not None
        changed = terminal.model_copy(
            update={"output": StepOutput(value=None, value_excerpt="another output")}
        )
        steps = (settled_step.model_copy(update={"terminal": changed}), active_step)
    elif case == "multiple-mutating-runs":
        runs = (
            first.model_copy(
                update={
                    "phase": RunPhase.RUNNING,
                    "return_value": None,
                    "return_value_excerpt": None,
                    "return_public_projection": None,
                }
            ),
            active,
        )
    elif case == "active-attempt":
        runs = (first, active.model_copy(update={"attempt": AttemptOrdinal(2)}))
    elif case == "active-settled-run":
        runs = (first, active.model_copy(update={"phase": RunPhase.SUCCEEDED}))
    elif case == "multiple-active-steps":
        added = active_step.model_copy(
            update={"step_id": StepId("another-active-step"), "seq": StepSeq(2)}
        )
        runs = (
            first,
            active.model_copy(update={"step_ids": (*active.step_ids, added.step_id)}),
        )
        steps = (*steps, added)
        return previous.model_copy(
            update={
                "runs": runs,
                "steps": steps,
                "conversation": conversation_of(steps),
            }
        )
    elif case == "unretained-run-plugin":
        binding = PluginBinding(
            name=PluginName("ownership-contract"),
            version=PluginVersion("1.0.0"),
            content_digest=PluginContentDigest("b" * 64),
            binding_message_id=MessageId("ownership-plugin-bound"),
        )
        selected = ResolvedPlugin(
            name=binding.name,
            binding=binding,
            origin=active.configuration.lineage[-1],
        )
        configuration = active.configuration.model_copy(
            update={"plugins": (*active.configuration.plugins, selected)}
        )
        runs = (first, active.model_copy(update={"configuration": configuration}))
    else:
        raise AssertionError(f"Unknown ownership counterexample: {case}")
    return previous.model_copy(update={"runs": runs, "steps": steps})


@pytest.mark.parametrize(
    ("case", "refusal"),
    (
        ("invalid-root-position", "log_position"),
        # Operation ownership is checked against the unchanged Context graph.
        ("foreign-operation", "Operation belongs to another Context or absent Run"),
        ("unknown-operation-run", "Operation belongs to another Context or absent Run"),
        ("wrong-operation-step", "Step operation must name its exact Context Run"),
        # Run/Step identities, coverage, and reverse references stay exact.
        ("duplicate-run", "Context Run identities must be unique"),
        (
            "duplicate-invocation",
            "Context invocation operation identities must be unique",
        ),
        ("duplicate-step", "Context Step identities must be unique"),
        (
            "missing-step-reference",
            "Run Step references must cover each Context Step exactly once",
        ),
        (
            "shared-step-reference",
            "Run Step references must cover each Context Step exactly once",
        ),
        ("foreign-step", "Step ownership and order must match its Run"),
        ("wrong-step-index", "Context Steps must be numbered in conversation order"),
        (
            "removed-operation-parent",
            "Operation belongs to another Context or absent Run",
        ),
        (
            "removed-reserved-step",
            "Reserved inbox delivery must name its actual Run Step",
        ),
        (
            "foreign-reserved-step",
            "Reserved inbox delivery must name its actual Run Step",
        ),
        # Replaced Step nodes still pass their own evidence validators.
        (
            "terminal-clock",
            "Step terminal requires its committed identity and timestamp",
        ),
        (
            "execution-origin",
            "Recorded Step execution must retain all four exact origin identities",
        ),
        (
            "terminal-output",
            "Step terminal output must equal its recorded execution result",
        ),
        # The root owns phase/attempt and frozen binding relationships.
        ("multiple-mutating-runs", "Context admits at most one mutating Run"),
        ("active-attempt", "An active Step requires its exact running attempt"),
        ("active-settled-run", "An active Step requires its exact running attempt"),
        ("multiple-active-steps", "A Context admits at most one active Step"),
        (
            "unretained-run-plugin",
            "Context Plugin bindings require retained admitted definition pins",
        ),
    ),
    ids=lambda value: value,
)
def test_changed_ownership_graph_is_refused_like_the_full_oracle(
    case: str,
    refusal: str,
) -> None:
    previous = _ownership_state(
        reserved=case in {"removed-reserved-step", "foreign-reserved-step"}
    )
    candidate = _ownership_candidate(previous, case)

    # Establish that the complete existing authority refuses this exact input
    # before asking its local admission path for the same verdict.
    oracle = _oracle_verdict(candidate)
    assert oracle is not None
    assert refusal in oracle
    delta = _delta_verdict(previous, candidate)
    assert delta is not None
    assert refusal in delta


def test_a_valid_run_graph_extension_matches_the_oracle_and_keeps_untouched_nodes() -> (
    None
):
    previous = _ownership_state()
    owner = previous.runs[-1]
    added = RunRecord(
        permission_goal_epoch=0,
        invocation=RunInvocation(
            context_id=previous.record.context_id,
            run_id=RunId("queued-extension"),
            operation_id=OperationId("queued-extension-admission"),
        ),
        responsible_endpoint_id=owner.responsible_endpoint_id,
        driver=owner.driver,
        configuration=owner.configuration,
        system_recovery_ceiling=3,
    )
    candidate = previous.model_copy(update={"runs": (*previous.runs, added)})
    oracle = revalidate_closed_frozen_model(
        candidate, model_type=ContextState, location="test.ownership.oracle"
    )
    installed = revalidate_replaced_nodes(
        candidate,
        previous=previous,
        model_type=ContextState,
        location="test.ownership.delta",
    )

    assert installed == oracle
    assert installed.record is previous.record
    assert installed.operations is previous.operations
    assert all(
        kept is original
        for kept, original in zip(installed.steps, previous.steps, strict=True)
    )
    assert installed.inbox is previous.inbox
    assert all(
        kept is original
        for kept, original in zip(installed.runs[:-1], previous.runs, strict=True)
    )
    assert installed.runs[-1] == added
    assert installed.runs[-1] is not added


pytestmark = pytest.mark.contract_family("runtime.execution")
