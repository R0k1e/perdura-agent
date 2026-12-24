"""An Agent closes only a Context below its own, through the canonical close."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.context_directory import (
    acknowledge_context_ready,
    admit_context_intent,
    mark_contexts_deleted,
    mark_contexts_deleting,
)
from helpers.context_execution import bind_responsible, responsible_descriptor
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operations import ContextCaller, ContextHostOperation
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_agent_lifecycle import ContextAgentLifecycle
from perdura.app.context_execution_port import ContextExecutionAccess
from perdura.kernel.context.lifecycle_commands import (
    REQUEST_CONTEXT_CLOSE,
    RequestContextClose,
)
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import (
    ContextDeletedError,
    ContextDirectory,
    ContextProvisioningIntent,
    deletion_subtree,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)

_CALLER = ContextCaller(
    context_id=ContextId("a"),
    run_id=RunId("run"),
    operation_id=OperationId("close-call"),
)


def _intent(context_id: str, parent: str | None) -> ContextProvisioningIntent:
    return ContextProvisioningIntent(
        initial_responsible=responsible_descriptor(ContextId(context_id)),
        initial_declarations=ContextDeclarations(),
        parent_endpoint=None
        if parent is None
        else responsible_descriptor(ContextId(parent)),
        context_id=ContextId(context_id),
        parent_context_id=None if parent is None else ContextId(parent),
        layer=AgentRole.PERSONAL
        if parent is None
        else AgentRole.WORKSPACE
        if parent == "personal"
        else AgentRole.CHILD,
        operation_id=OperationId(f"{context_id}-op"),
        title=context_id,
        instructions="",
    )


def _directory() -> ContextDirectory:
    """personal -> a -> b -> c, and personal -> s (a sibling of a)."""

    directory = ContextDirectory()
    for context_id, parent in (
        ("personal", None),
        ("a", "personal"),
        ("b", "a"),
        ("c", "b"),
        ("s", "personal"),
        ("gone", "personal"),
    ):
        directory = admit_context_intent(
            directory, _intent(context_id, parent), MessageId(f"{context_id}-intent")
        )
        directory = acknowledge_context_ready(
            directory,
            ContextId(context_id),
            MessageId(f"{context_id}-intent"),
            MessageId(f"{context_id}-opened"),
        )
    subtree = deletion_subtree(directory, ContextId("gone"))
    return mark_contexts_deleted(
        mark_contexts_deleting(directory, subtree), subtree, OccurredAt(1)
    )


def _state(context_id: str, lifecycle: ContextLifecycle) -> ContextState:
    return bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=ContextId(context_id),
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title=context_id,
                instructions="",
                opened_message_id=MessageId("opened"),
                lifecycle=lifecycle,
            ),
        )
    )


def _lifecycle(
    target: ContextState,
) -> tuple[ContextAgentLifecycle, MagicMock]:
    access = MagicMock(spec=ContextExecutionAccess)
    # The caller's state holds the one Run the call acts for.
    run = MagicMock()
    run.responsible_endpoint_id = _state(
        "a", ContextLifecycle.OPEN
    ).record.responsible_endpoint_id
    source = MagicMock()
    source.execution_index.return_value.runs.get.return_value = 0
    source.runs = (run,)
    access.validate_call = AsyncMock(return_value=source)
    access.target = AsyncMock(return_value=target)
    access.submit_target = AsyncMock()
    return (
        ContextAgentLifecycle(
            access=access,
            coordinator=ContextAdmissionCoordinator(),
            directory=_directory,
            clock=lambda: OccurredAt(5),
            subscribe=MagicMock(),
        ),
        access,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("target", ("personal", "s", "unrelated"))
async def test_close_refuses_an_ancestor_a_sibling_and_an_unrelated_context(
    target: str,
) -> None:
    lifecycle, access = _lifecycle(_state(target, ContextLifecycle.OPEN))
    with pytest.raises(ContextAccessDenied):
        await lifecycle.close(_CALLER, context_id=ContextId(target))
    access.target.assert_not_called()
    access.submit_target.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("own", ("personal", "a", "b"))
async def test_no_agent_closes_itself(own: str) -> None:
    lifecycle, access = _lifecycle(_state(own, ContextLifecycle.OPEN))
    caller = _CALLER.model_copy(update={"context_id": ContextId(own)})
    with pytest.raises(ContextAccessDenied):
        await lifecycle.close(caller, context_id=ContextId(own))
    access.submit_target.assert_not_called()


@pytest.mark.anyio
async def test_close_of_a_deleted_context_states_the_deleted_fact() -> None:
    lifecycle, access = _lifecycle(_state("gone", ContextLifecycle.CLOSED))
    with pytest.raises(ContextDeletedError):
        await lifecycle.close(_CALLER, context_id=ContextId("gone"))
    access.submit_target.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("descendant", ("b", "c"))
async def test_close_of_a_descendant_submits_the_canonical_close_under_the_grant(
    descendant: str,
) -> None:
    lifecycle, access = _lifecycle(_state(descendant, ContextLifecycle.OPEN))
    reading = await lifecycle.close(_CALLER, context_id=ContextId(descendant))
    assert reading["context_id"] == descendant
    access.validate_call.assert_awaited_once_with(
        _CALLER, ContextHostOperation.CLOSE, {"context_id": descendant}
    )
    access.target.assert_any_await(
        _CALLER, ContextId(descendant), FileAccess.READ_WRITE
    )
    ((caller, target, command), _) = access.submit_target.await_args
    assert (caller, target, command.name) == (
        _CALLER,
        ContextId(descendant),
        REQUEST_CONTEXT_CLOSE,
    )
    assert isinstance(command.data, RequestContextClose)
    assert command.data.context_id == descendant


@pytest.mark.anyio
@pytest.mark.parametrize(
    "lifecycle_state", (ContextLifecycle.CLOSING, ContextLifecycle.CLOSED)
)
async def test_close_of_a_descendant_past_open_reads_its_lifecycle_and_commits_nothing(
    lifecycle_state: ContextLifecycle,
) -> None:
    lifecycle, access = _lifecycle(_state("b", lifecycle_state))
    reading = await lifecycle.close(_CALLER, context_id=ContextId("b"))
    assert reading["lifecycle"] == lifecycle_state.value
    access.submit_target.assert_not_called()
