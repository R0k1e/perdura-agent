"""Context Runs, their outcomes and text replies through a temporary public Host."""

import json
from pathlib import Path

import httpx
import pytest
from helpers.builtin_plugins import builtin_registry
from helpers.context_completion import (
    RunOutcomeStatus,
    run_outcome,
    wait_for_store_completion,
)
from helpers.conversation_runs import (
    converse,
    permitted_personal_context,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.execution.context_creation import ContextCreationIMProfile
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
    ContextRuntimeUnavailableError,
)
from perdura.app.context_provisioning import context_provisioning_command_id
from perdura.app.secret_operations import SecretOperationState
from perdura.contracts.public.context_creation import (
    ContextCreateRequest,
    ContextCreateSpec,
)
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.context_external_bootstrap import ExternalContextBootstrap
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.execution.models import StepTerminalKind
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId, PrincipalId, RequestId
from perdura.sdk import ChannelId as RemoteChannelId
from perdura.sdk import (
    Client,
    PublicContextControlRequest,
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
async def test_dashboard_work_returns_and_answers_a_follow_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    root = tmp_path / "dashboard-work"
    turns = (
        execute_python_turn(
            "Delivering the work and ending the Run.",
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
                json={"name": "Untyped work", "instructions": "Deliver a report."},
                headers=headers("dashboard-work", "dashboard-work"),
            )
            assert created.status_code == 200, created.text
            context_id = created.json()["context_id"]
            opened = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: run_outcome(snapshot).status
                is not RunOutcomeStatus.PENDING,
                what="the opening Run to return",
            )
            outcome = run_outcome(opened)
            assert outcome.status is RunOutcomeStatus.RETURNED, outcome
            assert outcome.output is None
            assert outcome.error is None
            follow_up = await converse(host, context_id, "Thank you")
            followed = host_server_state(host.app).services.runtime.resident_state(
                ContextId(context_id)
            )
            assert len(followed.runs) == 2
            assert str(followed.runs[-1].invocation.run_id) == follow_up
            assert run_outcome(followed).status is RunOutcomeStatus.RETURNED
        async with open_lane_host(root) as restarted:
            retained = await wait_for_store_completion(
                restarted.store_root, RemoteContextId(context_id)
            )
            assert retained.unwrap().status is RunOutcomeStatus.RETURNED
            assert retained.unwrap().output is None


@pytest.mark.anyio
async def test_public_creation_is_an_idempotent_context_with_its_instructions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "public-context"
    turns = (
        execute_python_turn(
            "Observing the Context instructions.",
            'assert me.instructions == "Return two paths."\n'
            'value = {"paths": ["a.md", "b.md"]}\nprint(value)',
        ),
        execute_python_turn("Returning the JSON value.", "return value"),
    )
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            body = {
                "instructions": "Return two paths.",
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
                what="the Public Context to return its JSON value",
            )
            assert run_outcome(settled).status is not RunOutcomeStatus.PENDING, settled
            result = await wait_for_store_completion(
                host.store_root, RemoteContextId(context_id)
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
                json={**body, "instructions": "Other instructions."},
                headers=headers("public-create-conflict", "public-create"),
            )
            assert conflicted.status_code == 409, conflicted.text
        async with open_lane_host(root) as restarted:
            retained = await wait_for_store_completion(
                restarted.store_root, RemoteContextId(context_id)
            )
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
                        "instructions": "Return four.",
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
            outcome = await wait_for_store_completion(
                recovered.store_root, RemoteContextId(child_id)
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
async def test_sdk_context_controls_queue_a_message_until_the_context_resumes(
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
            stale = await host.sdk.contexts.cancel(
                owner,
                PublicContextControlRequest(expected_revision=initial.control_revision),
                idempotency_key=RemoteIdempotencyKey("sdk-stale-control"),
            )
            assert isinstance(stale, Failure)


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
        if "/inferences" in path or "/code-runs" in path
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
                    instructions="Initialize messaging.",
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
)
ended = await events.subscribe(
    source=events.source.timer.every(172800.0, max_fires=3),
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
assert frozen["instructions"] == "Keep the field log"
assert frozen["lifecycle"] == "open"
agent_subscriptions = tuple(row for row in frozen["active_subscriptions"] if row["origin"] == "agent")
assert len(agent_subscriptions) == 1
active = agent_subscriptions[0]
assert active["action"] is None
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
            """catalog = await me.capabilities()
names = {row['module'] + '.' + row['name'] for row in catalog['tools']['tool_specs']}
assert {'workspace.open', 'workspace.list'} <= names
masked = {'agents.create', 'browser.create', 'shell.new_session'}
assert not {name for name in names if name.startswith(('events.source.timer.', 'events.source.file.', 'events.webhook.'))}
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
catalog = await me.capabilities()
names = {row['module'] + '.' + row['name'] for row in catalog['tools']['tool_specs']}
expected = {'agents.create', 'events.subscribe', 'events.source.file.watch', 'shell.new_session'}
assert expected <= names, sorted(expected - names)
assert names.isdisjoint({'workspace.open', 'workspace.list'})
assert hasattr(workspace.settings, 'configure')
assert hasattr(workspace.plugins, 'enable')
secret = await workspace.secrets.store('workspace_token', 'example-test-value')
Path('shared.txt').write_text('workspace')
child = await agents.create(f'Check the shared workspace {me.workspace}')
assert not hasattr(child, 'configure')
assert not hasattr(child, 'store_secret')
await suspend()""",
        ),
        execute_python_turn(
            "Using inherited reads in the child.",
            """from pathlib import Path
assert me.instructions == f'Check the shared workspace {me.workspace}'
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
return 'checked'""",
        ),
        execute_python_turn(
            "Checking the shared child result.",
            """assert Path('child.txt').read_text() == 'child'
result_item = await work.create('Check workspace', refs=[me.context], done_when='The workspace checks are recorded.')
await result_item.start()
(me.agentdir / 'workspace-check.md').write_text('Shared directory and role boundaries checked')
await result_item.complete(title='Workspace check', files=[str(me.agentdir / 'workspace-check.md')])
return""",
        ),
        execute_python_turn(
            "Finishing Personal coordination.",
            """assert (await child.state())['latest_result']['title'] == 'Workspace check'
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
