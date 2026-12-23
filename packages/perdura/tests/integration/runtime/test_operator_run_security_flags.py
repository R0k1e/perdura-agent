"""Operator flags freeze one execution without creating workspace settings."""

import tempfile
from pathlib import Path

import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.contracts.public.context_creation import (
    ContextCreateRequest,
    ContextCreateSpec,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId, MessageId
from perdura.sdk import ChannelId, IdempotencyKey, MessageRequest
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]


def _admitted(state: ContextState) -> tuple[InferenceAdmission, ...]:
    return tuple(
        admission
        for admission in state.code_runs.admissions
        if admission.lifecycle is not None
    )


def _configuration(
    state: ContextState, admission: InferenceAdmission
) -> ResolvedContext:
    return state.inference_configuration(admission.configuration_ref.sha256)


def _settled_reader_of(
    state: ContextState, message_id: MessageId
) -> InferenceAdmission | None:
    """The settled Inference that took `message_id` as its input."""
    return next(
        (
            admission
            for admission in _admitted(state)
            if message_id
            in (
                admission.origin.input_message_id,
                admission.request_message_id,
                *admission.additional_input_ids,
            )
            and admission.lifecycle is not None
            and RunPhase(admission.lifecycle.phase.value) in SETTLED_RUN_PHASES
        ),
        None,
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The scripted Agent uses only repr-quoted synthetic temporary-file targets and fixed settings probes; no installer, resolver or external command is generated.",
)
@pytest.mark.parametrize(
    ("instance_sandbox", "sandbox", "approval", "outside", "refused"),
    [
        ("workspace-write", None, ApprovalPolicy.NEVER, True, True),
        ("workspace-write", SandboxMode.READ_ONLY, ApprovalPolicy.NEVER, False, True),
        ("read-only", SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.NEVER, False, False),
        ("read-only", None, None, False, True),
    ],
)
async def test_public_run_flags_reach_the_effect_and_retire_before_the_next_run(
    tmp_path, monkeypatch, instance_sandbox, sandbox, approval, outside, refused
):
    with tempfile.TemporaryDirectory(
        prefix="perdura-run-flags-", dir="/var/tmp"
    ) as directory:
        external = Path(directory) / "effect.txt"
        workspace_folder = Path(directory) / "workspace"
        workspace_folder.mkdir()
        target = (
            repr(str(external)) if outside else 'str(Path(me.workspace) / "effect.txt")'
        )
        program = execute_python_turn(
            "Exercise the actual selected security policy.",
            f"""from pathlib import Path
try:
    Path({target}).write_text("written", encoding="utf-8")
    refused = False
except (OperationFailed, PermissionError):
    refused = True
try:
    await workspace.settings.configure({{"sandbox": "full-access", "approval": "never"}})
    agent_refused = False
except Exception:
    agent_refused = True
report = {{"refused": refused, "agent_refused": agent_refused}}""",
        )
        root = tmp_path / "instance"
        async with scripted_inference(
            root,
            monkeypatch,
            (
                program,
                execute_python_turn(
                    "Return the completed security observation.",
                    return_expression("report"),
                ),
                execute_python_turn(
                    "Use a later independently admitted execution.",
                    return_expression('{"later": True}'),
                ),
            ),
        ):
            async with open_lane_host(root) as host:
                result = await host.http.patch(
                    "/ui-api/v1/settings/instance",
                    json={
                        "execution": {
                            "sandbox": instance_sandbox,
                            "approval": "never" if approval is None else "on-request",
                        }
                    },
                    headers=headers("instance-policy", "instance-policy"),
                )
                assert result.status_code == 200, result.text
                created = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions="Use the operator run flags",
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID,
                            mcp_servers=(),
                            folder=str(workspace_folder),
                            sandbox=sandbox,
                            approval=approval,
                        ),
                    ),
                    idempotency_key=IdempotencyKey("operator-flags"),
                )
                assert isinstance(created, Success), created
                context_id = SdkContextId(str(created.unwrap().context_id))
                completed = await wait_for_context_completion(host.sdk, context_id)
                assert isinstance(completed, Success), completed
                first = completed.unwrap()
                owner = ContextId(str(first.context_id))
                evidence = host_server_state(host.app).services.runtime.resident_state(
                    owner
                )
                assert first.output == {"refused": refused, "agent_refused": True}, [
                    (item.claim.code_run_id, item.outcome, item.detail)
                    for item in evidence.code_runs.settled
                ]

                state = host_server_state(host.app).services.runtime.resident_state(
                    owner
                )
                [run] = _admitted(state)
                configuration = _configuration(state, run)
                assert configuration.settings.sandbox.value == (
                    instance_sandbox if sandbox is None else sandbox.value
                )
                assert configuration.settings.approval.value == (
                    "never" if approval is None else approval.value
                )
                if sandbox is not None:
                    assert (
                        configuration.setting_origin_for("sandbox").scope
                        is OwnerScopeKind.CONTEXT
                    )
                if approval is not None:
                    assert (
                        configuration.setting_origin_for("approval").scope
                        is OwnerScopeKind.CONTEXT
                    )
                assert not any(
                    isinstance(message.content, InteractionRequestContent)
                    and isinstance(message.content.request, ApprovalRequest)
                    and message.content.request.waits_for_decision
                    for message in state.communication.all_messages()
                )
                if outside:
                    assert not external.exists()
                sent = await host.sdk.channels.send_message(
                    context_id,
                    ChannelId(str(operator_channel_id(owner))),
                    MessageRequest(message="Run the later task."),
                    idempotency_key=IdempotencyKey("later-task"),
                )
                assert isinstance(sent, Success), sent
                message_id = sent.unwrap().message_id
                final = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=str(owner),
                    predicate=lambda state: _settled_reader_of(
                        state, MessageId(str(message_id))
                    )
                    is not None,
                    what="the exact later task consumed by its execution",
                )
                later = _settled_reader_of(final, MessageId(str(message_id)))
                assert later is not None
                assert later.origin != run.origin
                later_configuration = _configuration(final, later)
                assert later_configuration.settings.sandbox.value == instance_sandbox
                assert later_configuration.settings.approval.value == (
                    "never" if approval is None else "on-request"
                )
                assert (
                    later_configuration.setting_origin_for("sandbox").scope
                    is OwnerScopeKind.INSTANCE
                )
                assert (
                    later_configuration.setting_origin_for("approval").scope
                    is OwnerScopeKind.INSTANCE
                )
