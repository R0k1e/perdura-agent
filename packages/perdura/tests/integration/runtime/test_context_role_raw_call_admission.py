"""Raw Agent calls cannot cross the role boundary advertised by the catalog."""

from pathlib import Path

import pytest
from helpers.conversation_runs import (
    converse,
    permitted_personal_context,
    permitted_workspace_context,
)
from helpers.execution_path import native_execution
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    SyscallErrorCode,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import RunId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")


def _calls_of_request(
    state: ContextState, run_id: RunId, operation: str
) -> tuple[OperationRecord, ...]:
    if native_execution():
        records = tuple(
            call
            for code_run in state.code_runs.records_of(run_id)
            if code_run.claim_id is not None
            for call in state.operations.of_code_run(code_run.claim_id)
        )
    else:
        records = tuple(
            record for record in state.operations.operations if record.run_id == run_id
        )
    return tuple(record for record in records if str(record.request.name) == operation)


@pytest.mark.anyio
@pytest.mark.parametrize("entrypoint", ("raw", "wrapper"))
@pytest.mark.parametrize(
    "role,operation",
    (
        ("personal", ContextHostOperation.CREATE.value),
        ("workspace", ContextHostOperation.OPEN.value),
    ),
)
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only bounded role and operation names enter the fixed raw-call program.",
)
async def test_raw_context_creation_refuses_unavailable_role_without_provisioning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    operation: str,
    entrypoint: str,
):
    # Prefer the actual Agent namespace wrapper. If role filtering omitted
    # that callable, still exercise Host admission through the real raw channel.
    setup = (
        "from perdura.abi.execution.context_operations import ContextCreateOptions\n"
        "request = ContextCreateOptions(instructions='Must not provision')\n"
    )
    raw_call = f"await native.sys_call({operation!r}, request.model_dump(mode='json'))"
    if entrypoint == "raw":
        call = f"    {raw_call}\n"
    else:
        module, method = operation.rsplit(".", 1)
        setup += f"creation = getattr(globals().get({module!r}), {method!r}, None)\n"
        call = (
            "    if creation is None:\n"
            f"        {raw_call}\n"
            "    else:\n"
            "        await creation('Must not provision')\n"
        )
    program = (
        "from perdura.abi.execution.current_context import get_sandbox_ctx\n"
        "from perdura.abi.execution.syscall import OperationFailure\n"
        "native = get_sandbox_ctx()\n"
        + setup
        + "try:\n"
        + call
        + "except OperationFailure as failure:\n"
        + "    assert failure.error.code == 'kernel_operation_refused'\n"
        + return_expression()
    )
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (execute_python_turn("Attempt a raw call across the role boundary.", program),),
    ):
        async with open_lane_host(tmp_path) as host:
            context_id = (
                await permitted_personal_context(host)
                if role == "personal"
                else await permitted_workspace_context(host)
            )
            runtime = host_server_state(host.app).services.runtime
            before = tuple(
                entry.intent.context_id for entry in runtime.state.contexts.entries
            )
            run_id = await converse(
                host, context_id, "Try the raw role-restricted call"
            )
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: tuple(
                    entry.intent.context_id for entry in runtime.state.contexts.entries
                )
                != before
                or any(
                    record.phase is OperationPhase.SETTLED
                    for record in _calls_of_request(snapshot, RunId(run_id), operation)
                ),
                what="native creation effect or settlement of the role-restricted Operation",
                run_id=RunId(run_id),
            )
            assert (
                tuple(
                    entry.intent.context_id for entry in runtime.state.contexts.entries
                )
                == before
            )
            calls = _calls_of_request(state, RunId(run_id), operation)
            assert len(calls) == 1
            assert calls[0].outcome is OperationOutcome.FAILED
            assert calls[0].error is not None
            assert calls[0].error.code == SyscallErrorCode("kernel_operation_refused")
            assert calls[0].error.details["exception_type"] == "ContextAccessDenied"
            assert not any(
                isinstance(posted.content, InteractionRequestContent)
                and isinstance(posted.content.request, ApprovalRequest)
                for posted in state.communication.all_messages()
            )
