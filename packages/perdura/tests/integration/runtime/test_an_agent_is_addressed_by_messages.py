"""Context goal results and text replies through a temporary public Host."""

import json
from dataclasses import dataclass
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.builtin_plugins import builtin_registry
from helpers.context_completion import wait_for_context_result
from helpers.conversation_runs import (
    converse,
    permitted_personal_context,
    permitted_workspace_context,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.execution.context_creation import ContextCreationIMProfile
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.json import JsonObject
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryProblem,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
    UnavailableBoundaryError,
)
from perdura.app.context_actor_access import (
    ContextLogAdvanceSubscription,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_provisioning import context_provisioning_command_id
from perdura.app.secret_operations import SecretOperationState
from perdura.app.workspace_reclaim import WorkspaceReclaim
from perdura.contracts.public.context_creation import (
    ContextCreateRequest,
    ContextCreateSpec,
)
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.context_external_bootstrap import ExternalContextBootstrap
from perdura.infra.runtime.context_files import LocalContextFileRuntime
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.execution.models import StepTerminalKind
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId, LogPosition, PrincipalId, RequestId
from perdura.sdk import ChannelId as RemoteChannelId
from perdura.sdk import (
    Client,
    PublicContextControlRequest,
    RemoteProblemEnvelope,
    RemoteProblemKind,
)
from perdura.sdk import ContextId as RemoteContextId
from perdura.sdk import IdempotencyKey as RemoteIdempotencyKey
from perdura.sdk import MessageRequest as RemoteMessageRequest
from returns.result import Failure

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The generated script writes a temporary report, submits it and settles Work; opaque pieces are fixed reporting fragments.",
)
@pytest.mark.anyio
@pytest.mark.parametrize("ending", ("return", "return None"))
async def test_dashboard_work_completes_its_untyped_goal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    root = tmp_path / "dashboard-goal"
    turns = (
        execute_python_turn(
            "Delivering the work and completing its goal.",
            'report_item = await work.create("Report", refs=[me.context], done_when="The report is published.")\n'
            "await report_item.start()\n"
            '(me.agentdir / "report.md").write_text("The work is done.")\n'
            'await report_item.complete(title="Finished report", files=[str(me.agentdir / "report.md")])\n'
            ""
            'await me.dashboard.send("Delivered")\n' + ending,
        ),
        execute_python_turn("Answering a follow-up.", "return"),
    )
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            await permitted_personal_context(host)
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={"name": "Untyped work", "goal": "Deliver a report."},
                headers=headers("dashboard-goal", "dashboard-goal"),
            )
            assert created.status_code == 200, created.text
            context_id = created.json()["context_id"]
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: snapshot.record.goal_outcome is not None,
                what="the opening run to complete the untyped goal",
            )
            result = await host.http.get(f"/ui-api/v1/contexts/{context_id}/result")
            assert result.status_code == 200, result.text
            assert result.json()["status"] == "returned", result.json()
            assert result.json()["output"] is None
            assert result.json()["error"] is None
            state = host_server_state(host.app).services.runtime.resident_state(
                ContextId(context_id)
            )
            outcome = state.record.goal_outcome
            await converse(host, context_id, "Thank you")
            followed = host_server_state(host.app).services.runtime.resident_state(
                ContextId(context_id)
            )
            assert followed.record.goal_outcome is not None
            assert followed.record.goal_outcome != outcome
        async with open_lane_host(root) as restarted:
            retained = await wait_for_context_result(
                restarted.sdk, RemoteContextId(context_id)
            )
            assert retained.unwrap().status.value == "returned"
            assert retained.unwrap().output is None
            public = await restarted.http.get(f"/api/v1/contexts/{context_id}/result")
            assert public.json()["status"] == "returned"


@pytest.mark.anyio
async def test_public_creation_is_a_context_with_one_json_goal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "public-context"
    turns = (
        execute_python_turn(
            "Observing the Context arguments.",
            'assert me.context.args == {"source": "public"}\n'
            'value = {"paths": ["a.md", "b.md"]}\nprint(value)',
        ),
        execute_python_turn("Returning the JSON goal value.", "return value"),
    )
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            body = {
                "goal": "Return two paths.",
                "args": {"source": "public"},
                "spec": {"model_id": "fake-model", "mcp_servers": []},
            }
            created = await host.http.post(
                "/api/v1/contexts",
                json=body,
                headers=headers("public-create", "public-create"),
            )
            assert created.status_code == 200, created.text
            receipt = created.json()
            assert set(receipt) == {"context_id", "channel_id", "message_cursor"}
            context_id = receipt["context_id"]
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: (
                    len(state.steps) >= 2
                    or any(run.error is not None for run in state.runs)
                )
                and state.steps[-1].terminal is not None,
                what="the Public Context to return its JSON goal",
            )
            assert settled.record.goal_outcome is not None, settled
            result = await wait_for_context_result(
                host.sdk, RemoteContextId(context_id)
            )
            assert result.unwrap().output == {"paths": ["a.md", "b.md"]}
            retried = await host.http.post(
                "/api/v1/contexts",
                json=body,
                headers=headers("public-create-retry", "public-create"),
            )
            assert retried.status_code == 200, retried.text
            assert retried.json() == receipt
            conflicted = await host.http.post(
                "/api/v1/contexts",
                json={**body, "goal": "Another goal"},
                headers=headers("public-create-conflict", "public-create"),
            )
            assert conflicted.status_code == 409, conflicted.text
        async with open_lane_host(root) as restarted:
            retained = await restarted.sdk.contexts.result(RemoteContextId(context_id))
            assert retained.unwrap().output == {"paths": ["a.md", "b.md"]}
            replayed = await restarted.http.post(
                "/api/v1/contexts",
                json=body,
                headers=headers("public-create-recovered", "public-create"),
            )
            assert replayed.status_code == 200, replayed.text
            assert replayed.json() == receipt


@pytest.mark.anyio
async def test_public_creation_recovers_preparation_before_its_first_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "creation-preparation-recovery"
    turns = (
        execute_python_turn("Observing the result.", "answer = 4\nprint(answer)"),
        execute_python_turn("Returning the result.", "return answer"),
    )

    async def unavailable_preparation(self, call, request, context_id, *, im_profile):
        return Failure(
            UnavailableBoundaryError(
                problem=BoundaryProblem(
                    message="Preparation interrupted before activation."
                )
            )
        )

    async with scripted_inference(root, monkeypatch, turns) as inference:
        with monkeypatch.context() as preparing:
            preparing.setattr(
                ExternalContextBootstrap, "prepare", unavailable_preparation
            )
            async with open_lane_host(root) as host:
                response = await host.http.post(
                    "/api/v1/contexts",
                    json={
                        "goal": "Return four.",
                        "spec": {"model_id": "fake-model", "mcp_servers": []},
                    },
                    headers=headers("interrupted-creation", "interrupted-creation"),
                )
                assert response.status_code == 503, response.text
                directory = host_server_state(host.app).services.runtime.state.contexts
                (child,) = [
                    entry
                    for entry in directory.entries
                    if entry.intent.creation_preparation is not None
                ]
                child_id = child.intent.context_id
                pending = host_server_state(host.app).services.runtime.resident_state(
                    child_id
                )
                assert pending.record.creation_message_id is None
                assert pending.runs == ()
                assert inference.received_payloads == []
        async with open_lane_host(root) as recovered:
            outcome = await wait_for_context_result(
                recovered.sdk, RemoteContextId(child_id)
            )
            assert outcome.unwrap().output == 4
            completed = host_server_state(
                recovered.app
            ).services.runtime.resident_state(child_id)
            assert completed.record.creation_message_id is not None
            assert len(completed.runs) == 1


def _agent_directory(host: LaneHost) -> list[JsonObject]:
    return [
        {
            "context_id": entry.intent.context_id,
            "parent_context_id": entry.intent.parent_context_id,
        }
        for entry in host_server_state(host.app).services.runtime.state.contexts.entries
    ]


async def _typed_child(host: LaneHost) -> tuple[str, str]:
    parent_id = await permitted_workspace_context(host)
    await post_directed_message(host, parent_id, "Ask a child for paths")
    parent = await wait_for_context_state(
        host_server_state(host.app),
        context_id=parent_id,
        predicate=lambda state: bool(state.steps)
        and state.steps[0].terminal is not None,
        what="the parent to create its typed child",
    )
    assert parent.steps[0].terminal is not None
    assert parent.steps[0].terminal.kind is StepTerminalKind.COMPLETED
    directory = _agent_directory(host)
    children = [
        row["context_id"] for row in directory if row["parent_context_id"] == parent_id
    ]
    (child_id,) = children
    child = await wait_for_context_state(
        host_server_state(host.app),
        context_id=child_id,
        predicate=lambda state: bool(state.steps)
        and state.steps[0].terminal is not None,
        what="the child to suspend before returning its goal value",
    )
    assert child.steps[0].terminal is not None
    assert child.steps[0].terminal.kind is StepTerminalKind.COMPLETED
    first_execution = child.steps[0].run_id
    await post_directed_message(host, child_id, "Return the paths now")
    completed = await wait_for_context_state(
        host_server_state(host.app),
        context_id=child_id,
        predicate=lambda state: len(state.steps) >= 3
        and state.steps[2].terminal is not None,
        what="the child goal to return after a fresh execution",
    )
    assert completed.steps[1].run_id != first_execution
    assert completed.steps[2].terminal is not None
    assert completed.steps[2].terminal.kind is StepTerminalKind.COMPLETED
    parent = await wait_for_context_state(
        host_server_state(host.app),
        context_id=parent_id,
        predicate=lambda state: len(state.steps) >= 2
        and state.steps[1].terminal is not None,
        what="the parent to read child.result() and reply",
    )
    assert parent.steps[1].terminal is not None
    assert parent.steps[1].terminal.kind is StepTerminalKind.COMPLETED
    return parent_id, child_id


def _typed_child_turns() -> tuple[ExecutePythonTurn, ...]:
    return (
        execute_python_turn(
            "Creating a typed child and waiting for its goal result.",
            'child = await agents.create("Return two paths after a follow-up.", '
            'args={"source": "test"}, returns=list[str])\nawait suspend()',
        ),
        execute_python_turn(
            "Waiting for a follow-up.",
            'assert me.context.args == {"source": "test"}\nassert me.context.returns is not None\nawait suspend()',
        ),
        execute_python_turn(
            "Preparing paths.", 'paths = ["a.md", "b.md"]\nprint(paths)'
        ),
        execute_python_turn("Returning the observed paths.", "return paths"),
        execute_python_turn(
            "Reading the typed Context result.",
            "paths = await child.result()\n"
            "assert isinstance(paths, list)\n"
            "assert await child.result() == paths\n"
            'await me.mailbox[0][0].reply(",".join(paths))\nreturn',
        ),
    )


@pytest.mark.anyio
async def test_a_parent_awaits_a_typed_context_goal_across_executions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "typed-child"
    async with scripted_inference(root, monkeypatch, _typed_child_turns()) as inference:
        async with open_lane_host(root) as host:
            parent_id, child_id = await _typed_child(host)
            result = await host.sdk.contexts.result(RemoteContextId(child_id))
            assert result.unwrap().output == ["a.md", "b.md"]
            dashboard = await host.http.get(f"/ui-api/v1/contexts/{child_id}/result")
            assert dashboard.status_code == 200, dashboard.text
            assert dashboard.json() == result.unwrap().model_dump(mode="json")
            parent_first, child_first, child_next, child_return, parent_result = (
                inference.received_payloads
            )
            assert len(child_first["messages"]) == len(parent_first["messages"])
            child_prefix = child_first["messages"]
            assert child_next["messages"][: len(child_prefix)] == child_prefix
            assert child_return["messages"][: len(child_prefix)] == child_prefix
            parent_prefix = parent_first["messages"]
            assert parent_result["messages"][: len(parent_prefix)] == parent_prefix
            channel = operator_channel_id(ContextId(parent_id))
            messages = await host.http.get(
                f"/api/v1/contexts/{parent_id}/channels/{channel}/messages"
            )
            assert messages.status_code == 200, messages.text
            assert [
                row["data"]
                for row in messages.json()["messages"]
                if not row["meta"]["sender_is_user"]
            ] == [{"kind": "text", "text": "a.md,b.md"}]
        async with open_lane_host(root) as restarted:
            retained = await restarted.http.get(f"/api/v1/contexts/{child_id}/result")
            assert retained.status_code == 200, retained.text
            assert retained.json()["output"] == ["a.md", "b.md"]


@pytest.mark.anyio
async def test_a_returned_context_replies_and_a_revised_goal_reopens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "returned-child"
    follow_up = execute_python_turn(
        "Answering a message after the typed goal returned.",
        'await me.mailbox[me.step][0].reply("still available")\nawait suspend()',
    )
    after_revision = execute_python_turn(
        "Observing the reopened goal.",
        "await suspend()",
    )
    async with scripted_inference(
        root, monkeypatch, (*_typed_child_turns(), follow_up, after_revision)
    ):
        async with open_lane_host(root) as host:
            _, child_id = await _typed_child(host)
            before = await host.http.get(f"/api/v1/contexts/{child_id}/result")
            request_id = await post_directed_message(
                host, child_id, "Are you available?"
            )
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=child_id,
                predicate=lambda state: len(state.steps) >= 4
                and state.steps[3].terminal is not None,
                what="the returned child to answer a follow-up",
            )
            assert settled.steps[3].terminal is not None
            assert settled.steps[3].terminal.kind is StepTerminalKind.COMPLETED
            after_reply = await host.http.get(f"/api/v1/contexts/{child_id}/result")
            assert after_reply.json()["status"] == "pending"
            assert after_reply.json()["output"] is None
            assert (
                after_reply.json()["usage"]["total_tokens"]
                >= before.json()["usage"]["total_tokens"]
            )
            current = await host.http.get(f"/ui-api/v1/contexts/{child_id}")
            assert current.status_code == 200, current.text
            replaced = await host.http.patch(
                f"/api/v1/contexts/{child_id}",
                json={
                    "expected_revision": current.json()["revision"],
                    "goal": "A second goal",
                },
                headers=headers("replace-goal", "replace-goal"),
            )
            assert replaced.status_code == 200, replaced.text
            assert replaced.json()["goal"] == "A second goal"
            pending = await host.http.get(f"/api/v1/contexts/{child_id}/result")
            assert pending.status_code == 200, pending.text
            assert pending.json()["status"] == "pending"
            assert pending.json()["output"] is None
            reopened = await wait_for_context_state(
                host_server_state(host.app),
                context_id=child_id,
                predicate=lambda state: len(state.steps) >= 5
                and state.steps[4].terminal is not None,
                what="the reopened child to end the revised goal",
            )
            assert reopened.record.goal == "A second goal"
            channel = operator_channel_id(ContextId(child_id))
            messages = await host.http.get(
                f"/api/v1/contexts/{child_id}/channels/{channel}/messages"
            )
            assert messages.status_code == 200, messages.text
            assert [
                row["data"]
                for row in messages.json()["messages"]
                if row["meta"]["reply_parent"] is not None
                and row["meta"]["reply_parent"]["message_id"] == request_id
            ] == [{"kind": "text", "text": "still available"}]


@pytest.mark.anyio
async def test_a_personal_agent_replies_then_returns_in_one_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "reply-return"
    turn = execute_python_turn(
        "Answering the message and ending current work.",
        'await me.mailbox[me.step][0].reply("answered")\nreturn',
    )
    async with scripted_inference(root, monkeypatch, (turn,)):
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            request_id = await post_directed_message(host, context_id, "Answer once")
            snapshot = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: bool(state.steps)
                and state.steps[0].terminal is not None,
                what="the reply and return Step to settle",
            )
            terminal = snapshot.steps[0].terminal
            assert terminal is not None
            assert terminal.kind is StepTerminalKind.COMPLETED, terminal
            channel = operator_channel_id(ContextId(context_id))
            messages = await host.http.get(
                f"/api/v1/contexts/{context_id}/channels/{channel}/messages"
            )
            assert messages.status_code == 200, messages.text
            replies = [
                message
                for message in messages.json()["messages"]
                if message["meta"]["reply_parent"] is not None
                and message["meta"]["reply_parent"]["message_id"] == request_id
            ]
            assert [message["data"] for message in replies] == [
                {"kind": "text", "text": "answered"}
            ]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The output parameter selects the fixed print/show observations of this scenario before replying to a mailbox item.",
)
@pytest.mark.anyio
@pytest.mark.parametrize("output", ['print("unread")', 'await show("unread")'])
async def test_unread_local_output_still_holds_a_valueless_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str
) -> None:
    root = tmp_path / "unread-output"
    turn = execute_python_turn(
        "Replying while leaving local output unread.",
        f'{output}\nawait me.mailbox[me.step][0].reply("answered")\nreturn',
    )
    finish = execute_python_turn("Ending after observing local output.", "return")
    async with scripted_inference(root, monkeypatch, (turn, finish)):
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            await post_directed_message(host, context_id, "Answer once")
            snapshot = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: len(state.steps) >= 2
                and state.steps[1].terminal is not None,
                what="the return after reading local output",
            )
            assert [
                step.terminal.kind for step in snapshot.steps[:2] if step.terminal
            ] == [StepTerminalKind.FAILED, StepTerminalKind.COMPLETED]


@pytest.mark.anyio
async def test_sdk_context_controls_queue_a_message_until_the_agent_completes_the_goal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sdk-context"
    turn = execute_python_turn(
        "Answering the queued SDK message.",
        'await me.mailbox[me.step][0].reply("SDK reply")\nreturn',
    )
    async with scripted_inference(root, monkeypatch, (turn,)):
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            owner = RemoteContextId(context_id)
            initial = (await host.sdk.contexts.state(owner)).unwrap()
            paused = (
                await host.sdk.contexts.pause(
                    owner,
                    PublicContextControlRequest(
                        expected_revision=initial.control_revision
                    ),
                    idempotency_key=RemoteIdempotencyKey("sdk-pause"),
                )
            ).unwrap()
            assert paused.status.value == "paused"
            channel = RemoteChannelId(str(operator_channel_id(ContextId(context_id))))
            message = (
                await host.sdk.channels.send_message(
                    owner,
                    channel,
                    RemoteMessageRequest(message="Answer through the SDK"),
                    idempotency_key=RemoteIdempotencyKey("sdk-message"),
                )
            ).unwrap()
            queued = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: any(
                    str(item.message_id) == str(message.message_id)
                    for item in state.conversation_inputs
                ),
                what="the paused Context to commit the SDK message",
            )
            assert queued.record.paused
            assert queued.runs == ()
            resumed = await host.sdk.contexts.resume(
                owner,
                PublicContextControlRequest(expected_revision=paused.control_revision),
                idempotency_key=RemoteIdempotencyKey("sdk-resume"),
            )
            assert resumed.unwrap().control_revision > paused.control_revision
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: bool(state.steps)
                and state.steps[0].terminal is not None,
                what="the resumed Context to answer the SDK message",
            )
            assert settled.steps[0].terminal is not None
            assert settled.steps[0].terminal.kind is StepTerminalKind.COMPLETED
            result = (await host.sdk.contexts.result(owner)).unwrap()
            # Personal ended its turn; its goal never settles.
            assert result.status.value == "pending"
            assert result.output is None
            assert result.error is None
            stale = await host.sdk.contexts.cancel(
                owner,
                PublicContextControlRequest(expected_revision=initial.control_revision),
                idempotency_key=RemoteIdempotencyKey("sdk-stale-control"),
            )
            assert isinstance(stale, Failure)


@pytest.mark.anyio
async def test_agent_controls_current_child_without_reading_a_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "agent-controls"
    turns = (
        execute_python_turn(
            "Create a child and retain its reference.",
            'child = await agents.create("Wait for further work")\nawait suspend()',
        ),
        execute_python_turn("Wait for further work.", "await suspend()"),
        execute_python_turn(
            "Control the child directly and request closure.",
            'paused = await child.pause()\nassert paused["paused"] is True\n'
            'cancelled = await child.cancel()\nassert cancelled["paused"] is True\n'
            'resumed = await child.resume()\nassert resumed["paused"] is False\n'
            "closing = await child.close()\n"
            'assert closing["lifecycle"] in {"closing", "closed"}\nawait suspend()',
        ),
    )
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            parent_id = await permitted_workspace_context(host)
            await post_directed_message(host, parent_id, "Create the controlled child")
            parent = await wait_for_context_state(
                host_server_state(host.app),
                context_id=parent_id,
                predicate=lambda state: bool(state.steps)
                and state.steps[0].terminal is not None,
                what="the parent to retain the child reference",
            )
            assert parent.steps[0].terminal is not None
            assert parent.steps[0].terminal.kind is StepTerminalKind.COMPLETED
            (child_id,) = (
                row["context_id"]
                for row in _agent_directory(host)
                if row["parent_context_id"] == parent_id
            )
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=child_id,
                predicate=lambda state: bool(state.steps)
                and state.steps[0].terminal is not None,
                what="the child to suspend",
            )
            await converse(host, parent_id, "Pause, cancel, resume and close the child")
            controlled = host_server_state(host.app).services.runtime.resident_state(
                ContextId(parent_id)
            )
            assert controlled.steps[-1].terminal is not None
            assert controlled.steps[-1].terminal.kind is StepTerminalKind.COMPLETED
            child = await wait_for_context_state(
                host_server_state(host.app),
                context_id=child_id,
                predicate=lambda state: state.record.lifecycle.value == "closed",
                what="the child close request to settle",
            )
            assert child.record.control_revision == 3
            assert child.record.paused is False


@pytest.mark.anyio
async def test_no_calling_surface_creates_or_returns_an_execution(
    tmp_path: Path,
) -> None:
    snapshot = builtin_registry().build_tool_docs_snapshot()
    execution_handle_types = {
        handle.handle_type
        for handle in snapshot.handle_specs
        if handle.handle_type in {"RunHandle", "ExecutionHandle"}
    }
    assert execution_handle_types == set()
    app = create_test_http_app(tmp_path / "inventory")
    schema = app.openapi()
    execution_operations = {
        operation["operationId"]
        for path, methods in schema["paths"].items()
        for operation in methods.values()
        if "/runs" in path or "/executions" in path
    }
    assert execution_operations == set()
    async with Client.connect(
        "http://perdura.test",
        transport=httpx.MockTransport(lambda _: httpx.Response(404)),
    ) as client:
        execution_capabilities = {
            name for name in ("runs", "executions") if hasattr(client, name)
        }
        assert execution_capabilities == set()


@pytest.mark.anyio
async def test_paused_inputs_queue_through_restart_until_context_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "paused-input"
    turn = execute_python_turn(
        "Answering queued input after resume.",
        'await me.mailbox[me.step][0].reply("resumed")\nreturn',
    )
    async with scripted_inference(root, monkeypatch, (turn,)):
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            state = await host.http.get(f"/api/v1/contexts/{context_id}/state")
            assert state.status_code == 200, state.text
            initial_revision = state.json()["control_revision"]
            paused = await host.http.post(
                f"/api/v1/contexts/{context_id}:pause",
                json={"expected_revision": initial_revision},
                headers=headers("pause-context", "pause-context"),
            )
            assert paused.status_code == 200, paused.text
            assert paused.json()["status"] == "paused"
            await post_directed_message(host, context_id, "Queue this until resume")
            queued = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: bool(snapshot.conversation_inputs),
                what="the paused Context to retain its input",
            )
            assert queued.record.paused
            assert queued.runs == ()
        async with open_lane_host(root) as host:
            state = await host.http.get(f"/ui-api/v1/contexts/{context_id}/state")
            assert state.status_code == 200, state.text
            assert state.json()["status"] == "paused"
            revision = state.json()["control_revision"]
            resumed = await host.http.post(
                f"/ui-api/v1/contexts/{context_id}:resume",
                json={"expected_revision": revision},
                headers=headers("resume-context", "resume-context"),
            )
            assert resumed.status_code == 200, resumed.text
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: bool(snapshot.steps)
                and snapshot.steps[0].terminal is not None,
                what="the resumed Context to answer queued input",
            )
            assert settled.steps[0].terminal is not None
            assert settled.steps[0].terminal.kind is StepTerminalKind.COMPLETED, (
                settled.steps[0].terminal
            )
            assert settled.runs[0].settled_at is not None
            stale = await host.http.post(
                f"/api/v1/contexts/{context_id}:cancel",
                json={"expected_revision": initial_revision},
                headers=headers("stale-control", "stale-control"),
            )
            assert stale.status_code in {400, 409}, stale.text


@pytest.mark.anyio
async def test_a_failed_goal_raises_from_child_result_after_execution_rebind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "failed-child"
    turns = (
        execute_python_turn(
            "Creating a child that cannot produce a value.",
            'child = await agents.create("Find unavailable data", returns=list[str])\nawait suspend()',
        ),
        execute_python_turn(
            "The data is unavailable.", 'raise RunFailed("data unavailable")'
        ),
        execute_python_turn(
            "Reading the recorded goal failure twice.",
            "failures = []\n"
            "for attempt in range(2):\n"
            "    try:\n"
            "        await child.result()\n"
            "    except Exception as error:\n"
            "        failures.append((type(error).__name__, str(error)))\n"
            "assert len(failures) == 2\nassert failures[0] == failures[1]\n"
            'await me.mailbox[0][0].reply("failure retained")\nreturn',
        ),
    )
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            parent_id = await permitted_workspace_context(host)
            await post_directed_message(host, parent_id, "Read a failed goal")
            parent = await wait_for_context_state(
                host_server_state(host.app),
                context_id=parent_id,
                predicate=lambda state: len(state.steps) >= 2
                and state.steps[1].terminal is not None,
                what="the parent to read the same failed goal twice",
            )
            assert parent.steps[1].terminal is not None
            assert parent.steps[1].terminal.kind is StepTerminalKind.COMPLETED, (
                parent.steps[1].terminal
            )
            children = _agent_directory(host)
            (child_id,) = (
                row["context_id"]
                for row in children
                if row["parent_context_id"] == parent_id
            )
            failed = await host.http.get(f"/api/v1/contexts/{child_id}/result")
            assert failed.status_code == 200, failed.text
            assert failed.json()["status"] == "failed"
            assert failed.json()["error"]["code"] == "run_failure"
            outcome = {key: failed.json()[key] for key in ("status", "output", "error")}
        async with open_lane_host(root) as restarted:
            retained = await restarted.http.get(f"/api/v1/contexts/{child_id}/result")
            assert retained.status_code == 200, retained.text
            assert {key: retained.json()[key] for key in outcome} == outcome


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The returns parameter is a fixed goal-return schema inserted into agents.create; it is not executable package or process input.",
)
@pytest.mark.anyio
@pytest.mark.parametrize(
    ("returns", "completion", "expected_status", "expected_output"),
    (
        (
            "int",
            (
                execute_python_turn(
                    "Observe the requested number.", "number = 42\nprint(number)"
                ),
                execute_python_turn("Return the observed number.", "return number"),
            ),
            "returned",
            42,
        ),
        (
            "None",
            (execute_python_turn("Complete without a value.", "return"),),
            "returned",
            None,
        ),
        (
            "int",
            (
                execute_python_turn(
                    "Fail the goal.", 'raise RunFailed("No usable value")'
                ),
            ),
            "failed",
            None,
        ),
    ),
    ids=("integer", "untyped", "failure"),
)
async def test_sdk_waits_for_the_context_goal_after_an_execution_stops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    returns: str,
    completion: tuple[ExecutePythonTurn, ...],
    expected_status: str,
    expected_output: int | None,
) -> None:
    root = tmp_path / "wait-goal"
    turns = (
        execute_python_turn(
            "Create a child with a pending goal.",
            f'child = await agents.create("Return a value later", returns={returns})\n'
            "await suspend()",
        ),
        execute_python_turn("Wait for another message.", "await suspend()"),
        *completion,
        execute_python_turn(
            "Read the completed child and stop the creator.",
            "assert await child.result() is None\nreturn"
            if returns == "None"
            else "return",
        ),
    )
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            parent_id = await permitted_workspace_context(host)
            await post_directed_message(host, parent_id, "Create the waiting child")
            parent = await wait_for_context_state(
                host_server_state(host.app),
                context_id=parent_id,
                predicate=lambda state: bool(state.steps)
                and state.steps[0].terminal is not None,
                what="the child creation to commit",
            )
            directory = _agent_directory(host)
            (child_id,) = (
                row["context_id"]
                for row in directory
                if row["parent_context_id"] == parent_id
            )
            stopped = await wait_for_context_state(
                host_server_state(host.app),
                context_id=child_id,
                predicate=lambda state: bool(state.steps)
                and state.steps[0].terminal is not None,
                what="the child to stop with its goal still pending",
            )
            assert stopped.record.goal_outcome is None
            assert parent.record.context_id == parent_id
            waiting = anyio.Event()
            closed = anyio.Event()
            original_subscribe = LocalContextFileRuntime.subscribe

            def observed_subscribe(
                runtime: LocalContextFileRuntime, context_id: ContextId
            ) -> ContextLogAdvanceSubscription:
                subscription = original_subscribe(runtime, context_id)
                return _ObservedResultSubscription(subscription, waiting, closed)

            monkeypatch.setattr(
                LocalContextFileRuntime, "subscribe", observed_subscribe
            )

            async def await_goal() -> None:
                result = await wait_for_context_result(
                    host.sdk, RemoteContextId(child_id)
                )
                observed = result.unwrap()
                assert observed.output == expected_output
                assert observed.status.value == expected_status
                if expected_status == "failed":
                    assert observed.error is not None
                    assert observed.error.code.value == "run_failure"
                else:
                    assert observed.error is None

            async with anyio.create_task_group() as group:
                group.start_soon(await_goal)
                await waiting.wait()
                assert not closed.is_set()
                await post_directed_message(host, child_id, "Return the number now")
            assert closed.is_set()
            creator = await wait_for_context_state(
                host_server_state(host.app),
                context_id=parent_id,
                predicate=lambda state: len(state.steps) >= 2
                and state.steps[1].terminal is not None,
                what="the creator to read its child's outcome and finish",
            )
            assert creator.steps[1].terminal is not None
            assert creator.steps[1].terminal.kind is StepTerminalKind.COMPLETED


@dataclass(frozen=True)
class _ObservedResultSubscription:
    delegate: ContextLogAdvanceSubscription
    waiting: anyio.Event
    closed: anyio.Event

    async def receive(self) -> LogPosition:
        self.waiting.set()
        return await self.delegate.receive()

    async def aclose(self) -> None:
        await self.delegate.aclose()
        self.closed.set()


@pytest.mark.anyio
async def test_cancelling_a_public_goal_wait_releases_its_subscription(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cancel-goal-wait"
    async with scripted_inference(root, monkeypatch, ()):
        async with open_lane_host(root) as host:
            owner = await personal_context_id(host)
            waiting = anyio.Event()
            closed = anyio.Event()
            original_subscribe = LocalContextFileRuntime.subscribe

            def observed_subscribe(
                runtime: LocalContextFileRuntime, context_id: ContextId
            ) -> ContextLogAdvanceSubscription:
                return _ObservedResultSubscription(
                    original_subscribe(runtime, context_id), waiting, closed
                )

            monkeypatch.setattr(
                LocalContextFileRuntime, "subscribe", observed_subscribe
            )
            with anyio.CancelScope() as scope:
                async with anyio.create_task_group() as group:
                    group.start_soon(
                        lambda: host.http.get(
                            f"/api/v1/contexts/{owner}/result?wait_for_result=true"
                        )
                    )
                    await waiting.wait()
                    scope.cancel()
            assert closed.is_set()
            observation = await host.sdk.contexts.result(RemoteContextId(owner))
            assert observation.unwrap().status.value == "pending"


@pytest.mark.anyio
async def test_a_public_goal_wait_uses_the_host_operation_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "goal-wait-deadline"
    async with scripted_inference(root, monkeypatch, ()):
        async with open_lane_host(root) as host:
            owner = await personal_context_id(host)
            monkeypatch.setattr(
                LocalContextFileRuntime, "new_deadline", lambda self: LocalDeadline(0)
            )
            expired = await host.http.get(
                f"/api/v1/contexts/{owner}/result?wait_for_result=true"
            )
            assert expired.status_code == 504, expired.text
            failure = RemoteProblemEnvelope.model_validate_json(expired.content)
            assert failure.detail.code is RemoteProblemKind.TIMEOUT
            observation = await host.sdk.contexts.result(RemoteContextId(owner))
            assert observation.unwrap().status.value == "pending"


@pytest.mark.anyio
async def test_local_creation_recovers_its_secret_preparation_from_the_instance_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "local-creation-secret-recovery"
    backends: list[SecretOperationBackend] = []

    def interrupt_finalize(self, command_id):
        backends.append(self)
        raise ContextRuntimeUnavailableError(ContextId("interrupted-profile"))

    async with open_lane_host(root) as host:
        call = MutationCallContext(
            call=BoundaryCallContext(
                request_id=RequestId("local-profile"),
                principal_id=PrincipalId("operator"),
                capabilities=frozenset(),
                source_plane=BoundarySourcePlane.LOCAL_CLI,
                trace_context=BoundaryTraceContext(),
            ),
            idempotency_key=IdempotencyKey("local-profile"),
        )
        with monkeypatch.context() as interruption:
            interruption.setattr(
                SecretOperationBackend, "mark_committed", interrupt_finalize
            )
            refused = await host_server_state(
                host.app
            ).services.context_creation.create(
                call,
                ContextCreateRequest(
                    goal="Initialize messaging.",
                    spec=ContextCreateSpec(model_id="model", mcp_servers=()),
                ),
                im_profile=ContextCreationIMProfile(
                    platform="telegram", fields={"token": "local-bootstrap-credential"}
                ),
            )
        assert isinstance(refused, Failure)
        directory = host_server_state(host.app).services.runtime.state.contexts
        (entry,) = [
            row
            for row in directory.entries
            if row.intent.creation_preparation is not None
        ]
        command_id = context_provisioning_command_id(entry.intent)
        (backend,) = backends
        prepared = backend.receipt(command_id)
        assert prepared is not None
        assert prepared.state is SecretOperationState.PREPARED
        child_id = entry.intent.context_id
    async with open_lane_host(root) as recovered:
        finalized = backend.receipt(command_id)
        assert finalized is not None
        assert finalized.state is SecretOperationState.FINALIZED
        state = host_server_state(recovered.app).services.runtime.resident_state(
            child_id
        )
        assert state.record.creation_message_id is not None
        assert len(state.record.declarations.secret_bindings) == 1


@pytest.mark.anyio
async def test_a_parent_reads_child_setup_and_refreshes_frozen_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "child-observation"
    turns = (
        execute_python_turn(
            "Creating continuing work.",
            'child = await workspace.open("Keep the field log")\nawait suspend()',
        ),
        execute_python_turn(
            "Setting up the child and submitting its first result.",
            """timer = await events.subscribe(
    source=events.source.timer.every(86400.0, max_fires=3),
    action=events.action.msg(text="Review the field log"),
)
ended = await events.subscribe(
    source=events.source.timer.every(172800.0, max_fires=3),
    action=events.action.msg(text="Obsolete reminder"),
)
await events.unsubscribe(ended.subscription_id)
result_item = await work.create("Publish field log", refs=[me.context], done_when="The field log is available for review.")
await result_item.start()
(me.agentdir / "setup.md").write_text("Field log ready")
(me.agentdir / "other.md").write_text("A separate result")
first = await result_item.complete(title="Initial setup", files=[str(me.agentdir / "setup.md")])
other_item = await work.create("Publish another result", done_when="The other result exists.")
await other_item.start()
other = await other_item.complete(title="Other result", files=[str(me.agentdir / "other.md")])
await suspend()""",
        ),
        execute_python_turn(
            "Reading the child's canonical setup.",
            """import json
frozen = await child.state()
assert frozen["goal"] == "Keep the field log"
assert frozen["lifecycle"] == "open"
assert frozen["status"] == "pending"
agent_subscriptions = tuple(row for row in frozen["active_subscriptions"] if row["origin"] == "agent")
assert len(agent_subscriptions) == 1
active = agent_subscriptions[0]
assert active["action"]["text"] == "Review the field log"
assert active["next_fire_at"] is not None
assert frozen["latest_result"]["title"] == "Other result"
assert [row["name"] for row in frozen["latest_result"]["resources"]] == ["other.md"]
await me.dashboard.send(json.dumps({
    "context_id": child.context_id,
    "subscription_id": active["subscription_id"],
    "next_fire_at": active["next_fire_at"],
    "latest_title": frozen["latest_result"]["title"],
}))
return""",
        ),
        execute_python_turn(
            "Replacing an earlier result and ending its timer.",
            """await events.unsubscribe(timer.subscription_id)
assert result_item.result["version"] == 1
await result_item.start()
(me.agentdir / "revised.md").write_text("Field log revised")
replacement = await result_item.complete(
    title="Updated setup", files=[str(me.agentdir / "revised.md")],
)
await suspend()""",
        ),
        execute_python_turn(
            "Refreshing the child while preserving the earlier observation.",
            """fresh = await child.state()
assert len(tuple(row for row in frozen["active_subscriptions"] if row["origin"] == "agent")) == 1
assert frozen["latest_result"]["title"] == "Other result"
assert tuple(row for row in fresh["active_subscriptions"] if row["origin"] == "agent") == ()
assert fresh["latest_result"]["title"] == "Updated setup"
assert [row["name"] for row in fresh["latest_result"]["resources"]] == ["revised.md"]
assert fresh["latest_result"]["ref"]["context_id"] == child.context_id
listed = await workspace.list()
assert listed[0].context_id == child.context_id
assert (await listed[0].state())["latest_result"] == fresh["latest_result"]
await me.dashboard.send("Updated setup observed")
return""",
        ),
    )
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            parent_id = await permitted_personal_context(host)
            await post_directed_message(host, parent_id, "Open the field log")
            parent = await wait_for_context_state(
                host_server_state(host.app),
                context_id=parent_id,
                predicate=lambda state: bool(state.steps)
                and state.steps[0].terminal is not None,
                what="the parent to create the field log",
            )
            assert parent.steps[0].terminal.kind is StepTerminalKind.COMPLETED, (
                parent.steps[0].terminal.model_dump_json()
            )
            directory = _agent_directory(host)
            (child_id,) = [
                row["context_id"]
                for row in directory
                if row["parent_context_id"] == parent_id
            ]
            child = await wait_for_context_state(
                host_server_state(host.app),
                context_id=child_id,
                predicate=lambda state: bool(state.steps)
                and state.steps[0].terminal is not None,
                what="the child to register its timer and submit setup",
            )
            assert child.steps[0].terminal.kind is StepTerminalKind.COMPLETED
            setup_events = (
                await host.http.get(f"/ui-api/v1/contexts/{child_id}/events")
            ).json()
            (active_event,) = [
                row
                for row in setup_events
                if row["origin"] == "agent" and row["status"] == "active"
            ]
            # A result the child delivers is told to the parent, and that notice
            # wakes the parent; a message posted beside it would wake a second
            # parent execution, which the script does not answer.
            for target, text, count in (
                (parent_id, None, 2),
                (child_id, "Revise the setup", 2),
                (parent_id, None, 3),
            ):
                if text is not None:
                    await post_directed_message(host, target, text)
                state = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=target,
                    predicate=lambda state, count=count: len(state.steps) >= count
                    and state.steps[count - 1].terminal is not None,
                    what=f"step {count} of {target}",
                )
                assert (
                    state.steps[count - 1].terminal.kind is StepTerminalKind.COMPLETED
                )
            messages = (
                await host.http.get(
                    f"/api/v1/contexts/{parent_id}/channels/{operator_channel_id(ContextId(parent_id))}/messages"
                )
            ).json()["messages"]
            (setup_reply, updated_reply) = [
                row["data"]["text"]
                for row in reversed(messages)
                if not row["meta"]["sender_is_user"]
            ]
            assert json.loads(setup_reply) == {
                "context_id": child_id,
                "subscription_id": active_event["event_id"],
                "next_fire_at": active_event["next_fire_at"],
                "latest_title": "Other result",
            }
            assert updated_reply == "Updated setup observed"
            events = (
                await host.http.get(f"/ui-api/v1/contexts/{child_id}/events")
            ).json()
            assert all(
                row["status"] == "cancelled"
                for row in events
                if row["origin"] == "agent"
            )


@pytest.mark.anyio
async def test_roles_share_catalog_admission_and_the_workspace_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "role-boundaries"
    turns = (
        execute_python_turn(
            "Opening work from Personal.",
            """catalog = await me.context.capabilities()
names = {row['module'] + '.' + row['name'] for row in catalog['tools']['tool_specs']}
assert {'workspace.open', 'workspace.list'} <= names
masked = {'agents.create', 'browser.create', 'shell.new_session'}
assert not {name for name in names if name.startswith('events.')}
assert names.isdisjoint(masked)
assert hasattr(workspace.settings, 'configure')
assert hasattr(workspace.secrets, 'store')
child = await workspace.open('Coordinate shared-file work')
assert not hasattr(child, 'settings')
assert not hasattr(child, 'submit')
await suspend()""",
        ),
        execute_python_turn(
            "Creating a worker in the workspace.",
            """from pathlib import Path
catalog = await me.context.capabilities()
names = {row['module'] + '.' + row['name'] for row in catalog['tools']['tool_specs']}
assert {'agents.create', 'events.subscribe', 'events.source.file.watch', 'shell.new_session'} <= names
assert names.isdisjoint({'workspace.open', 'workspace.list'})
assert hasattr(workspace.settings, 'configure')
assert hasattr(workspace.plugins, 'enable')
secret = await workspace.secrets.store('workspace_token', 'example-test-value')
Path('shared.txt').write_text('workspace')
child = await agents.create('Check the shared workspace', args={'workspace': str(me.workspace)}, returns=str)
assert not hasattr(child, 'configure')
assert not hasattr(child, 'store_secret')
await suspend()""",
        ),
        execute_python_turn(
            "Using inherited reads in the child.",
            """from pathlib import Path
assert str(me.workspace) == me.context.args['workspace']
assert Path('shared.txt').read_text() == 'workspace'
Path('child.txt').write_text('child')
assert not hasattr(me.context, 'configure')
assert not hasattr(me.context, 'enable_plugin')
assert not hasattr(me.context, 'configure_plugin')
assert not hasattr(me.context, 'disable_plugin')
assert not hasattr(me.context, 'store_secret')
settings = await workspace.settings.read()
secrets = await workspace.secrets.list()
assert any(row['name'] == 'workspace_token' and row['reference'] is not None for row in secrets)
result_item = await work.create('Check shared files', refs=[me.context], done_when='The shared files have been checked.')
await result_item.start()
(me.agentdir / 'check.md').write_text('The child read and updated the workspace file.')
submission = await result_item.complete(title='Shared-file check', files=[str(me.agentdir / 'check.md')])
value = 'checked'
print(value)""",
        ),
        execute_python_turn("Returning the checked value.", "return value"),
        execute_python_turn(
            "Checking the shared child result.",
            """assert await child.result() == 'checked'
assert Path('child.txt').read_text() == 'child'
result_item = await work.create('Check workspace', refs=[me.context], done_when='The workspace checks are recorded.')
await result_item.start()
(me.agentdir / 'workspace-check.md').write_text('Shared directory and role boundaries checked')
await result_item.complete(title='Workspace check', files=[str(me.agentdir / 'workspace-check.md')])
return""",
        ),
        execute_python_turn(
            "Finishing Personal coordination.",
            """assert await child.result() is None
assert (await child.state())['latest_result']['title'] == 'Workspace check'
return""",
        ),
    )
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            personal = await permitted_personal_context(host)
            await post_directed_message(host, personal, "Check role boundaries")
            final = await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal,
                predicate=lambda state: len(state.steps) >= 2
                and state.steps[-1].terminal is not None,
                what="Personal to observe completed workspace work",
            )
            assert final.steps[-1].terminal.kind is StepTerminalKind.COMPLETED, (
                final.steps[-1].terminal.model_dump_json()
            )
            directory = _agent_directory(host)
            (workspace_row,) = [
                row for row in directory if row["parent_context_id"] == personal
            ]
            (worker_row,) = [
                row
                for row in directory
                if row["parent_context_id"] == workspace_row["context_id"]
            ]
            runtime = host_server_state(host.app).services.runtime
            for row in (workspace_row, worker_row):
                state = runtime.resident_state(ContextId(row["context_id"]))
                assert all(
                    step.terminal.kind is StepTerminalKind.COMPLETED
                    for step in state.steps
                ), state.steps


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The ending parameter selects only the scenario return variants used to settle an invocation before another message arrives.",
)
@pytest.mark.anyio
@pytest.mark.parametrize("ending", ("return", "raise RunFailed('No usable result')"))
async def test_actionable_input_reopens_settled_goals_while_paused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ending: str,
) -> None:
    root = tmp_path / "reopening"
    turns = (
        execute_python_turn("Settling current work.", ending),
        execute_python_turn("Waiting on the follow-up.", "await suspend()"),
    )
    # Perdura closes a returned workspace as soon as it is settled and quiet, so
    # on a busy machine that close can land before the pause below. The test
    # observes a paused, settled workspace: hold the reclaim off until the
    # pause is committed, after which a paused workspace is never quiet.
    pause_committed = False
    reclaim = WorkspaceReclaim.__call__

    async def reclaim_after_pause(
        self: WorkspaceReclaim, context_id: ContextId
    ) -> bool:
        if not pause_committed:
            return False
        return await reclaim(self, context_id)

    monkeypatch.setattr(WorkspaceReclaim, "__call__", reclaim_after_pause)
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            context_id = await permitted_workspace_context(host)
            await converse(host, context_id, "Finish this work")
            runtime = host_server_state(host.app).services.runtime
            first = runtime.resident_state(ContextId(context_id))
            outcome = first.record.goal_outcome
            assert outcome is not None
            owner = RemoteContextId(context_id)
            paused = await host.sdk.contexts.pause(
                owner,
                PublicContextControlRequest(
                    expected_revision=first.record.control_revision
                ),
                idempotency_key=RemoteIdempotencyKey("pause-settled"),
            )
            assert paused.unwrap().status.value == "paused"
            pause_committed = True
            await post_directed_message(
                host, context_id, "Continue with this new information"
            )
            queued = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: len(state.conversation_inputs)
                > len(first.conversation_inputs),
                what="the follow-up to queue while paused",
            )
            assert queued.record.paused
            assert len(queued.steps) == len(first.steps)
            assert queued.steps == first.steps
            public = await host.http.get(f"/api/v1/contexts/{context_id}/result")
            assert queued.record.goal_outcome == outcome
            assert public.json()["status"] == outcome.kind.value
            resumed = await host.sdk.contexts.resume(
                owner,
                PublicContextControlRequest(
                    expected_revision=queued.record.control_revision
                ),
                idempotency_key=RemoteIdempotencyKey("resume-reopened"),
            )
            assert resumed.unwrap().status.value != "paused"
            continued = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: len(state.steps) == 2
                and state.steps[-1].terminal is not None,
                what="the reopened goal to process its follow-up",
            )
            assert continued.record.goal_outcome is None
            assert continued.steps[0] == first.steps[0]
            assert continued.steps[-1].terminal.kind is StepTerminalKind.COMPLETED
