"""A call of code asks, waits and expires on the proof of its own CodeRun.

The same executor serves a Step's call; the kernel refuses a card that no
live origin proves.
"""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from helpers.live_code_run import (
    CODE_RUN,
    code_executor,
    with_operation,
)
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationAuthorizationState,
    OperationOutcome,
    OperationPhase,
)
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionUnavailableError,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.infra.runtime.execution.run_owned_operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.kernel.communication.interaction_commands import (
    ADMIT_PERMISSION_APPROVAL,
    AdmitPermissionApproval,
    approval_still_applies,
    decide_admit_permission_approval,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.interrupted_step_recovery import settle_interrupted_operation
from perdura.kernel.syscall.commands import RECORD_SYSCALL_CANCELLED
from perdura.primitive.identities import InstanceId, OccurredAt, OperationId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("permission.admission")]

_CALL = OperationId("call")
_TOOL = "communication.channel.send"
_FOLDER = PermissionRequirement(
    object=FilesystemPermissionObject(
        instance_id=InstanceId("local"),
        namespace=FilesystemNamespace.HOST,
        owner_context_id=None,
        path="/srv/outside",
    ),
    level=PermissionLevel.READ_WRITE,
)


async def _ask(
    boundary: NativeRunOperationBoundary, executor: RunOwnedOperationExecutor
) -> PostedCommunicationMessage:
    async with boundary.coordinator.hold():
        with pytest.raises(PermissionRequiredError) as missing:
            await executor.require_permissions((_FOLDER,), reason="Write there")
    (card_id,) = missing.value.request_message_ids
    return boundary.state.communication.posted_message(card_id)


def _settled(state: ContextState, outcome: OperationOutcome) -> ContextState:
    return with_operation(
        state,
        state.operations.require(_CALL).model_copy(
            update={
                "phase": OperationPhase.SETTLED,
                "outcome": outcome,
                "terminal_at": OccurredAt(11),
            }
        ),
    )


async def test_the_card_names_the_code_and_the_call_waits_on_it(
    tmp_path: Path,
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    card = await _ask(boundary, code_executor(boundary, _TOOL, operation_id=_CALL))
    assert isinstance(card.content, InteractionRequestContent)
    assert card.content.run_id is None
    assert card.origin is None
    assert card.code_run_id == str(CODE_RUN)
    authorization = boundary.state.operations.require(_CALL).authorization
    assert authorization is not None
    assert authorization.state is OperationAuthorizationState.AWAITING
    assert authorization.request_message_ids == (card.message_id,)


async def test_code_that_ended_cannot_ask(tmp_path: Path) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    executor = code_executor(boundary, _TOOL, operation_id=_CALL)
    boundary.state = boundary.state.model_copy(
        update={
            "code_runs": boundary.state.code_runs.model_copy(update={"running": ()})
        }
    )
    before = boundary.state.communication
    async with boundary.coordinator.hold():
        with pytest.raises(PermissionUnavailableError):
            await executor.require_permissions((_FOLDER,), reason="Write there")
    assert boundary.state.communication == before


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda command: {"operation_id": None}, id="no-call"),
        pytest.param(
            lambda command: {"operation_id": OperationId("another")}, id="another-call"
        ),
        pytest.param(
            lambda command: {
                "post": command.post.model_copy(update={"code_run_id": "another"})
            },
            id="another-code",
        ),
        pytest.param(
            lambda command: {
                "post": command.post.model_copy(update={"code_run_id": None})
            },
            id="no-code",
        ),
    ],
)
async def test_a_card_without_a_run_needs_the_call_that_asks(
    tmp_path: Path, change: Callable[[AdmitPermissionApproval], dict[str, object]]
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    executor = code_executor(boundary, _TOOL, operation_id=_CALL)
    before = boundary.state
    await _ask(boundary, executor)
    (command,) = (
        item.data
        for item in boundary.commands
        if item.name == ADMIT_PERMISSION_APPROVAL
    )
    assert isinstance(command, AdmitPermissionApproval)
    assert decide_admit_permission_approval(command, before)
    with pytest.raises(ContextCommandRefused):
        decide_admit_permission_approval(
            command.model_copy(update=change(command)), before
        )


async def test_code_does_not_wait_on_the_card_of_a_run(tmp_path: Path) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    step = boundary.executor(_TOOL, {}, operation_id=OperationId("step-call"))
    asked_by_run = await _ask(boundary, step)
    code = code_executor(boundary, _TOOL, operation_id=_CALL)
    asked_by_code = await _ask(boundary, code)
    assert asked_by_code.message_id != asked_by_run.message_id
    other = code_executor(boundary, _TOOL, operation_id=OperationId("second"))
    assert (await _ask(boundary, other)).message_id == asked_by_code.message_id


@pytest.mark.parametrize(
    "outcome", [OperationOutcome.CANCELLED, OperationOutcome.FAILED]
)
async def test_a_card_expires_with_the_last_call_that_waits_on_it(
    tmp_path: Path, outcome: OperationOutcome
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    card = await _ask(boundary, code_executor(boundary, _TOOL, operation_id=_CALL))
    content = card.content
    assert isinstance(content, InteractionRequestContent)
    assert approval_still_applies(boundary.state, content, card.message_id)
    ended = _settled(boundary.state, outcome)
    assert not approval_still_applies(ended, content, card.message_id)


@pytest.mark.parametrize("from_code", [True, False])
async def test_a_stopped_host_ends_the_wait_of_code_only(
    tmp_path: Path, from_code: bool
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    executor = (
        code_executor(boundary, _TOOL, operation_id=_CALL)
        if from_code
        else boundary.executor(_TOOL, {}, operation_id=_CALL)
    )
    boundary.state = with_operation(
        boundary.state,
        boundary.state.operations.require(_CALL).model_copy(
            update={"phase": OperationPhase.REQUEST_COMMITTED}
        ),
    )
    await _ask(boundary, executor)
    decision = settle_interrupted_operation(
        boundary.state.operations.require(_CALL), occurred_at=OccurredAt(12)
    )
    if from_code:
        assert decision.command is not None
        assert decision.command.name == RECORD_SYSCALL_CANCELLED
    else:
        assert decision.command is None


async def test_a_call_of_code_has_no_run_to_borrow(tmp_path: Path) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    executor = code_executor(boundary, _TOOL, operation_id=_CALL)
    with pytest.raises(ContextAccessDenied):
        _ = executor.caller
    assert isinstance(executor.operation_origin, CodeRunOperationOrigin)
    with pytest.raises(ValueError, match="origin"):
        replace(executor, origin_run_id=boundary.template.origin_run_id)
