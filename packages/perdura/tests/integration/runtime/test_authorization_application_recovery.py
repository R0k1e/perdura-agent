"""A committed operator decision finishes its writer changes after Host loss."""

import tempfile
from pathlib import Path

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import (
    OperationAuthorizationState,
    OperationOutcome,
    OperationPhase,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalRuleChange,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    ChannelPermissionObject,
    PermissionLevel,
    PermissionRuleLifetime,
)
from perdura.bootstrap.application_host import ShutdownClock
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
    ResolveInteraction,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    TextMessageContent,
)
from perdura.kernel.communication.queries import (
    channel_dashboard_reader_endpoint,
    interaction_response_for,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ChannelId,
    ContextCreateRequest,
    ContextCreateSpec,
    MessageRequest,
)
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import IdempotencyKey as SdkIdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]
_MARKER = "one authorized channel effect after writer recovery"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent sends one synthetic dashboard message and returns, without launching commands.",
)
def turns():
    return (
        execute_python_turn(
            "Send the authorized message.",
            f"await me.dashboard.send({_MARKER!r})\nreturn",
        ),
        execute_python_turn("Finish after the recorded operation.", "return"),
    )


def sends(state: ContextState):
    return tuple(
        item
        for item in state.operations.operations
        if item.request.name == "communication.channel.send"
    )


def delivered(state: ContextState):
    return tuple(
        item
        for item in state.communication.messages
        if isinstance(item.content, TextMessageContent) and item.content.text == _MARKER
    )


async def test_a_committed_decision_resumes_without_a_second_operator_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = tmp_path / "instance"
    clock = ShutdownClock()
    async with scripted_inference(instance, monkeypatch, turns()):
        async with open_lane_host(
            instance, shutdown_clock=clock, shutdown_deadline=30
        ) as host:
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={"name": "Recover permission application"},
                headers=headers("recovery-create", "recovery-create"),
            )
            assert created.status_code == 200, created.text
            owner = ContextId(created.json()["context_id"])
            runtime = host_server_state(host.app).services.runtime
            initial = await runtime.snapshot(owner)
            parent = initial.record.parent_context_id
            assert parent is not None
            channel = operator_channel_id(owner)
            target = ChannelPermissionObject(
                instance_id=LOCAL_INSTANCE_ID, context_id=owner, channel_id=channel
            )
            permissions_path = f"/ui-api/v1/contexts/{parent}/permissions"
            permissions = await host.http.get(permissions_path)
            assert permissions.status_code == 200, permissions.text
            blocked = await host.http.patch(
                permissions_path,
                json={
                    "expected_revision": permissions.json()["revision"],
                    "permissions": {
                        "rules": [
                            {
                                "object": target.model_dump(mode="json"),
                                "level": "none",
                                "lifetime": "continuing",
                            }
                        ]
                    },
                },
                headers=headers("recovery-block", "recovery-block"),
            )
            assert blocked.status_code == 200, blocked.text
            settings_path = f"/ui-api/v1/contexts/{owner}/settings"
            settings = await host.http.get(settings_path)
            selected = await host.http.patch(
                settings_path,
                json={
                    "expected_revision": settings.json()["revision"],
                    "patch": {"models": {"default_model_id": SCRIPTED_MODEL_ID}},
                },
                headers=headers("recovery-model", "recovery-model"),
            )
            assert selected.status_code == 200, selected.text
            detail = await host.http.get(f"/ui-api/v1/contexts/{owner}")
            changed = await host.http.patch(
                f"/ui-api/v1/contexts/{owner}",
                json={
                    "expected_revision": detail.json()["revision"],
                    "instructions": "Send one message after authorization application recovers",
                },
                headers=headers("recovery-goal", "recovery-goal"),
            )
            assert changed.status_code == 200, changed.text
            started = await host.sdk.channels.send_message(
                SdkContextId(owner),
                ChannelId(str(channel)),
                MessageRequest(message="Start this recovery check."),
                idempotency_key=IdempotencyKey("recovery-start"),
            )
            assert isinstance(started, Success), started
            waiting = await wait_for_context_state(
                host_server_state(host.app),
                context_id=owner,
                predicate=lambda state: bool(sends(state))
                and (
                    sends(state)[0].phase is OperationPhase.SETTLED
                    or sends(state)[0].authorization is not None
                ),
                what="the channel send's pre-effect authorization wait",
            )
            [operation] = sends(waiting)
            assert operation.phase is OperationPhase.REQUEST_COMMITTED
            assert operation.authorization is not None
            assert operation.authorization.state is OperationAuthorizationState.AWAITING
            [card] = [
                item
                for item in waiting.communication.messages
                if isinstance(item.content, InteractionRequestContent)
                and isinstance(item.content.request, ApprovalRequest)
            ]
            [block] = card.content.request.blocks
            assert block.writer_context_id == parent
            assert delivered(waiting) == ()
            reader = channel_dashboard_reader_endpoint(waiting.communication, channel)
            assert reader is not None

            # Stop provider work first, then persist precisely the operator
            # answer the HTTP use case commits before touching an ancestor.
            # This is the public canonical command boundary, not a state edit.
            clock.mark()
            command_id = derive_ingress_command_id(
                IdempotencyKey("recovery-decision"), RESOLVE_INTERACTION
            )
            response_id = derive_message_id(command_id, 0)
            await runtime.submit(
                owner,
                Command(
                    command_id=command_id,
                    name=RESOLVE_INTERACTION,
                    data=ResolveInteraction(
                        context_id=owner,
                        run_id=card.content.run_id,
                        channel_id=channel,
                        sender_endpoint_id=reader,
                        request_message_id=card.message_id,
                        response_message_id=response_id,
                        response=ApprovalResponse(
                            intent=InteractionIntent.APPROVAL,
                            decision=ApprovalDecision.ALWAYS,
                            rule_changes=(
                                ApprovalRuleChange(
                                    rule_id=block.rule_id,
                                    writer_context_id=parent,
                                    expected_revision=block.writer_revision,
                                    level=PermissionLevel.READ_WRITE,
                                    lifetime=PermissionRuleLifetime.CONTINUING,
                                    acknowledged_broader=True,
                                ),
                            ),
                        ),
                        policy_message_ids=(derive_message_id(command_id, 1),),
                        secret_bindings=(),
                        occurred_at=runtime.command_time(),
                    ),
                ),
                deadline=runtime.new_deadline(),
            )
            stopped = await runtime.snapshot(owner)
            assert (
                interaction_response_for(
                    stopped.communication, card.message_id
                ).message_id
                == response_id
            )
            assert (
                stopped.operations.require(operation.operation_id).phase
                is OperationPhase.REQUEST_COMMITTED
            )
            before_parent = await runtime.snapshot(parent)
            [still_blocked] = [
                rule
                for rule in before_parent.record.declarations.permissions.rules
                if rule.id == block.rule_id
            ]
            assert still_blocked.level is PermissionLevel.NONE
            assert delivered(stopped) == ()

        async with open_lane_host(instance) as restarted:
            await host_server_state(restarted.app).services.runtime.snapshot(owner)
            completed = await wait_for_context_state(
                host_server_state(restarted.app),
                context_id=owner,
                predicate=lambda state: (
                    current := state.operations.get(operation.operation_id)
                )
                is not None
                and (
                    current.phase is OperationPhase.SETTLED
                    or sum(
                        isinstance(item.content, InteractionRequestContent)
                        and isinstance(item.content.request, ApprovalRequest)
                        for item in state.communication.messages
                    )
                    > 1
                ),
                what="the same channel operation to complete its recorded approval",
            )
            resumed = completed.operations.require(operation.operation_id)
            assert resumed.request == operation.request
            assert resumed.outcome is OperationOutcome.SUCCEEDED, (
                None if resumed.error is None else resumed.error.developer.summary
            )
            assert len(sends(completed)) == 1
            assert len(delivered(completed)) == 1
            assert (
                interaction_response_for(
                    completed.communication, card.message_id
                ).message_id
                == response_id
            )
            current_parent = await host_server_state(
                restarted.app
            ).services.runtime.snapshot(parent)
            [applied] = [
                rule
                for rule in current_parent.record.declarations.permissions.rules
                if rule.id == block.rule_id
            ]
            assert applied.level is PermissionLevel.READ_WRITE
            assert applied.lifetime is PermissionRuleLifetime.CONTINUING


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed program only attempts directory creation inside the temporary test parent and concludes after refusal.",
)
def never_turns(destination: Path):
    return (
        code_tool_turn(
            "Try the unapproved directory.",
            f"from pathlib import Path\ntry:\n    Path({str(destination)!r}).mkdir()\nexcept PermissionError:\n    pass\n",
        ),
        "The refused attempt ended.",
    )


async def test_never_explains_without_waiting_and_explicit_review_does_not_restart(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with tempfile.TemporaryDirectory(
        prefix="perdura-never-card-", dir="/var/tmp"
    ) as parent:
        destination = Path(parent).resolve() / "unapproved"
        instance = tmp_path / "instance"
        async with scripted_inference(instance, monkeypatch, never_turns(destination)):
            async with open_lane_host(instance) as host:
                created = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions="Attempt the directory under never approval.",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                            approval=ApprovalPolicy.NEVER,
                        ),
                    ),
                    idempotency_key=SdkIdempotencyKey("never-card-create"),
                )
                assert isinstance(created, Success), created
                owner = ContextId(created.unwrap().context_id)
                snapshot = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=owner,
                    predicate=lambda state: any(
                        op.request.name == "file.python_io"
                        and op.phase is OperationPhase.SETTLED
                        for op in state.operations.operations
                    )
                    and any(
                        note.text == "The refused attempt ended."
                        for note in state.code_runs.notes
                    ),
                    what="the refused operation and explanatory card",
                )
                cards = [
                    item
                    for item in snapshot.communication.messages
                    if isinstance(item.content, InteractionRequestContent)
                    and isinstance(item.content.request, ApprovalRequest)
                ]
                assert len(cards) == 1, (
                    tuple(
                        (
                            op.request.name,
                            op.outcome,
                            None if op.error is None else op.error.developer.summary,
                        )
                        for op in snapshot.operations.operations
                        if op.request.name == "file.python_io"
                    ),
                    snapshot.runs[-1].configuration.settings.sandbox,
                    snapshot.runs[-1].configuration.settings.approval,
                    destination.exists(),
                )
                [card] = cards
                [operation] = [
                    op
                    for op in snapshot.operations.operations
                    if op.request.name == "file.python_io"
                    and isinstance(op.request.arguments, dict)
                    and op.request.arguments.get("action") == "mkdir"
                ]
                assert not card.content.request.waits_for_decision
                assert operation.outcome is OperationOutcome.FAILED
                assert operation.authorization is None
                assert not destination.exists()
                permissions = await host.http.get(
                    f"/ui-api/v1/contexts/{owner}/permissions"
                )
                assert permissions.status_code == 200, permissions.text
                answer = await host.http.post(
                    f"/api/v1/contexts/{owner}/channels/messages/review-block",
                    json={
                        "channel_id": str(card.channel_id),
                        "request_message_id": str(card.message_id),
                        "grant": {
                            "object": card.content.request.permissions[0]
                            .requirements[0]
                            .object.model_dump(mode="json"),
                            "level": "read_write",
                            "lifetime": "continuing",
                            "expected_revision": permissions.json()["revision"],
                        },
                    },
                    headers=headers("never-explicit-review", "never-explicit-review"),
                )
                assert answer.status_code == 200, answer.text
                after = await host_server_state(host.app).services.runtime.snapshot(
                    owner
                )
                stopped = after.operations.require(operation.operation_id)
                assert stopped.phase is OperationPhase.SETTLED
                assert stopped.outcome is OperationOutcome.FAILED
                assert stopped.request == operation.request
                assert stopped.terminal_message_id == operation.terminal_message_id
                assert after.code_runs.settled == snapshot.code_runs.settled
                assert not after.code_runs.pending
                assert (
                    interaction_response_for(after.communication, card.message_id)
                    is None
                )
                assert not destination.exists()
                assert (
                    sum(
                        isinstance(item.content, InteractionRequestContent)
                        and isinstance(item.content.request, ApprovalRequest)
                        for item in after.communication.messages
                    )
                    == 1
                )
