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
from helpers.context_view import view_context
from helpers.conversation_runs import (
    converse,
    permitted_personal_context,
    personal_context_id,
    post_directed_message,
)
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.person_at_the_host import Person
from helpers.queued_inference import (
    ExecutePythonTurn,
    QueuedInferenceServer,
    ScriptedTurn,
    code_tool_turn,
    configure_local_provider,
    scripted_inference,
)
from helpers.scripted_chat_vendors import TelegramPhone
from helpers.scripted_vendors import ScriptedVendors
from helpers.waiting_secret_store import WaitingReads, reached, restart_while_waiting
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
from perdura.contracts.public.context_creation import (
    ContextCreateRequest,
    ContextCreateSpec,
)
from perdura.infra.runtime.context_external_bootstrap import ExternalContextBootstrap
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.delegation import DELEGATION_SETTLED
from perdura.kernel.context.result_delivered import CONTEXT_RESULT_DELIVERED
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


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Insert a committed opening Message id and the fixed optional None expression into a CodeRun that publishes a report.",
)
def _deliver_report(opening_id: str, ending: str) -> ExecutePythonTurn:
    return code_tool_turn(
        "Delivering the work and ending the inference.",
        f"""report_item = await work.create("Report", refs=[{opening_id!r}], done_when="The report is published.")
(me.agentdir / "report.md").write_text("The work is done.")
await report_item.complete(title="Finished report", files=[str(me.agentdir / "report.md")])
sent = await me.dashboard.send("Delivered")
{ending}""",
    )


class _OpeningReportServer(QueuedInferenceServer):
    """Hold only the initial prompt until the fixture can cite its actual opening."""

    def __init__(self, ending: str) -> None:
        super().__init__(("Opening pending.", "The report is delivered.", "Thank you."))
        self.opening_id: str | None = None
        self.ending = ending
        self.hold_first_response()

    def _select_response(self) -> ScriptedTurn:
        turn = super()._select_response()
        if turn != "Opening pending.":
            return turn
        assert self.opening_id is not None
        return _deliver_report(self.opening_id, self.ending)


@pytest.mark.anyio
@pytest.mark.parametrize("ending", ("", "None"), ids=("no-value", "none-expression"))
async def test_dashboard_work_returns_and_answers_a_follow_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    root = tmp_path / "dashboard-work"
    with _OpeningReportServer(ending) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            await permitted_personal_context(host)
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={"name": "Untyped work", "instructions": "Deliver a report."},
                headers=headers("dashboard-work", "dashboard-work"),
            )
            assert created.status_code == 200, created.text
            context_id = created.json()["context_id"]
            server = host_server_state(host.app)
            opening = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: state.record.opened_message_id is not None,
                what="the committed report opening Message",
            )
            inference.opening_id = str(opening.record.opened_message_id)
            inference.release_first_response()
            opened = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda snapshot: run_outcome(snapshot).status
                is not RunOutcomeStatus.PENDING,
                what="the report completion and opening inference to settle",
            )
            (code,) = opened.code_run_ends
            assert code.outcome is CodeRunOutcome.SUCCEEDED, code.traceback
            (report,) = opened.work_items
            assert report.phase.value == "completed"
            assert [str(ref.message_id) for ref in report.refs] == [
                inference.opening_id
            ]
            outcome = run_outcome(opened)
            assert outcome.status is RunOutcomeStatus.RETURNED, outcome
            assert outcome.output is None
            assert outcome.error is None
            follow_up = await converse(host, context_id, "Thank you")
            followed = await view_context(
                server.services.runtime, ContextId(context_id)
            )
            inferences = followed.inference_facts
            assert len(inferences) == 2
            assert str(inferences[-1].inference_id) == follow_up
            assert run_outcome(followed).status is RunOutcomeStatus.RETURNED
            assert len(followed.code_run_ends) == 1
        async with open_lane_host(root) as restarted:
            retained = await wait_for_store_completion(
                restarted.store_root, RemoteContextId(context_id)
            )
            assert retained.unwrap().status is RunOutcomeStatus.RETURNED
            assert retained.unwrap().output is None
            assert inference.request_count == 3


@pytest.mark.anyio
async def test_public_creation_is_an_idempotent_context_with_its_instructions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "public-context"
    turns = (
        code_tool_turn(
            "Observing the Context instructions.",
            'assert me.instructions == "Return two paths."\n'
            'value = {"paths": ["a.md", "b.md"]}\nprint(value)',
        ),
        code_tool_turn("Reading the JSON value.", "value"),
        "The value is recorded.",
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
                predicate=lambda state: len(state.code_run_ends) == 2
                and run_outcome(state).status is not RunOutcomeStatus.PENDING,
                what="the Public Context's JSON value and inference to settle",
            )
            assert all(
                code.outcome is CodeRunOutcome.SUCCEEDED
                for code in settled.code_run_ends
            ), settled.code_run_ends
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
        code_tool_turn("Observing the result.", "answer = 4\nprint(answer)"),
        code_tool_turn("Reading the result.", "answer"),
        "The result is recorded.",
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
                pending = await view_context(
                    host_server_state(host.app).services.runtime, child_id
                )
                assert pending.record.creation_message_id is None
                assert not pending.inference_facts
                assert inference.received_payloads == []
        async with open_lane_host(root) as recovered:
            outcome = await wait_for_store_completion(
                recovered.store_root, RemoteContextId(child_id)
            )
            assert outcome.unwrap().output == 4
            completed = await view_context(
                host_server_state(recovered.app).services.runtime, child_id
            )
            assert completed.record.creation_message_id is not None
            assert len(completed.inference_facts) == 1


def _agent_directory(host: LaneHost) -> list[JsonObject]:
    return [
        {
            "context_id": entry.intent.context_id,
            "parent_context_id": entry.intent.parent_context_id,
        }
        for entry in host_server_state(host.app).services.runtime.state.contexts.entries
    ]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only fixed fixture message strings are inserted into a canonical channel reply program.",
)
def _reply_code(incoming: str, reply: str) -> str:
    return f"""page = await me.dashboard.messages()
request = next(row for row in page["messages"] if row["data"].get("text") == {incoming!r})
await me.get(request["message_id"]).reply({reply!r})"""


@pytest.mark.anyio
async def test_a_personal_agent_replies_then_returns_in_one_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "reply-return"
    turn = code_tool_turn(
        "Answering the message and ending current work.",
        _reply_code("Answer once", "answered"),
    )
    async with scripted_inference(root, monkeypatch, (turn, "Answered.")):
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            request_id = await post_directed_message(host, context_id, "Answer once")
            snapshot = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: bool(state.code_run_ends)
                and run_outcome(state).status is not RunOutcomeStatus.PENDING,
                what="the reply CodeRun and its inference to settle",
            )
            (code,) = snapshot.code_run_ends
            assert code.outcome is CodeRunOutcome.SUCCEEDED, code.traceback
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
    turn = code_tool_turn(
        "Replying and observing local output.",
        f"{output}\n" + _reply_code("Answer once", "answered"),
    )
    async with scripted_inference(
        root, monkeypatch, (turn, "Answered after observing it.")
    ) as inference:
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            await post_directed_message(host, context_id, "Answer once")
            snapshot = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: bool(state.code_run_ends)
                and run_outcome(state).status is not RunOutcomeStatus.PENDING,
                what="the model to read local output and end its inference",
            )
            (code,) = snapshot.code_run_ends
            assert code.outcome is CodeRunOutcome.SUCCEEDED, code.traceback
            assert inference.request_count == 2
            payload = inference.received_payloads[-1]
            assert isinstance(payload, dict)
            results = [
                message["content"]
                for message in payload["messages"]
                if message["role"] == "tool"
            ]
            assert any("unread" in str(result) for result in results), results


@pytest.mark.anyio
async def test_sdk_context_controls_queue_a_message_until_the_context_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sdk-context"
    turn = code_tool_turn(
        "Answering the queued SDK message.",
        _reply_code("Answer through the SDK", "SDK reply"),
    )
    async with scripted_inference(root, monkeypatch, (turn, "Answered.")):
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
                    for item in state.inputs
                ),
                what="the paused Context to commit the SDK message",
            )
            assert queued.record.paused
            assert not queued.inference_facts
            resumed = await host.sdk.contexts.resume(
                owner,
                PublicContextControlRequest(expected_revision=paused.control_revision),
                idempotency_key=RemoteIdempotencyKey("sdk-resume"),
            )
            assert resumed.unwrap().control_revision > paused.control_revision
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: bool(state.code_run_ends)
                and run_outcome(state).status is not RunOutcomeStatus.PENDING,
                what="the resumed Context to answer the SDK message",
            )
            (code,) = settled.code_run_ends
            assert code.outcome is CodeRunOutcome.SUCCEEDED, code.traceback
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
    turn = code_tool_turn(
        "Answering queued input after resume.",
        _reply_code("Queue this until resume", "resumed"),
    )
    async with scripted_inference(root, monkeypatch, (turn, "Answered.")):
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
                predicate=lambda snapshot: bool(snapshot.inputs),
                what="the paused Context to retain its input",
            )
            assert queued.record.paused
            assert not queued.inference_facts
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
                predicate=lambda snapshot: bool(snapshot.code_run_ends)
                and run_outcome(snapshot).status is not RunOutcomeStatus.PENDING,
                what="the resumed Context to answer queued input",
            )
            (code,) = settled.code_run_ends
            assert code.outcome is CodeRunOutcome.SUCCEEDED, code.traceback
            assert settled.inference_facts[0].settled_at is not None
            stale = await host.http.post(
                f"/api/v1/contexts/{context_id}:cancel",
                json={"expected_revision": initial_revision},
                headers=headers("stale-control", "stale-control"),
            )
            assert stale.status_code in {400, 409}, stale.text


async def _asked_for_updates(vendors: ScriptedVendors) -> bool | None:
    return any(item.path.endswith("/getUpdates") for item in vendors.requests) or None


async def _interrupt_creation(
    root: Path, monkeypatch: pytest.MonkeyPatch, phone: TelegramPhone
) -> ContextId:
    async def interrupt(self, call, request, context_id, *, im_profile=None):
        del self, call, request, im_profile
        raise ContextRuntimeUnavailableError(context_id)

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
            interruption.setattr(ExternalContextBootstrap, "prepare", interrupt)
            refused = await host_server_state(
                host.app
            ).services.context_creation.create(
                call,
                ContextCreateRequest(
                    instructions="Initialize messaging.",
                    spec=ContextCreateSpec(model_id="model", mcp_servers=()),
                ),
                im_profile=ContextCreationIMProfile(
                    platform="telegram", fields={"token": phone.token}
                ),
            )
        assert isinstance(refused, Failure)
        directory = host_server_state(host.app).services.runtime.state.contexts
        (entry,) = [
            row
            for row in directory.entries
            if row.intent.creation_preparation is not None
        ]
        return entry.intent.context_id


@pytest.mark.anyio
async def test_a_restarted_host_finishes_a_creation_from_its_stored_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "local-creation-secret-recovery"
    phone = TelegramPhone()
    child_id = await _interrupt_creation(root, monkeypatch, phone)
    # The finished creation connects its account.
    with ScriptedVendors(tmp_path / "vendors", {phone.host: phone.answer}) as vendors:
        vendors.route(monkeypatch)
        async with open_lane_host(root) as recovered:
            state = await view_context(
                host_server_state(recovered.app).services.runtime, child_id
            )
            assert state.record.creation_message_id is not None
            assert len(state.record.declarations.secret_bindings) == 1
            await Person(recovered).until(
                lambda: _asked_for_updates(vendors), "the account to connect"
            )
        assert vendors.refused == []


@pytest.mark.anyio
@pytest.mark.parametrize("stop", [False, True])
async def test_a_waiting_profile_delays_only_its_own_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: bool
) -> None:
    root = tmp_path / "waiting-profile"
    phone = TelegramPhone()
    child_id = await _interrupt_creation(root, monkeypatch, phone)
    with ScriptedVendors(tmp_path / "vendors", {phone.host: phone.answer}) as vendors:
        vendors.route(monkeypatch)
        store = WaitingReads(monkeypatch, phone.token)
        async with restart_while_waiting(root, store) as recovered:
            server = host_server_state(recovered.app)
            other = await recovered.http.post(
                "/api/v1/contexts",
                json={
                    "instructions": "Work independently.",
                    "spec": {"model_id": "model", "mcp_servers": []},
                },
                headers=headers("other-workspace", "other-workspace"),
            )
            assert other.status_code == 200, other.text
            pending = await view_context(server.services.runtime, child_id)
            assert pending.record.creation_message_id is None
            assert not pending.inference_facts
            assert not vendors.requests
            assert not store.given.is_set()
            if not stop:
                store.released.set()
                state = await wait_for_context_state(
                    server,
                    context_id=str(child_id),
                    predicate=lambda state: state.record.creation_message_id
                    is not None,
                    what="the interrupted workspace to activate",
                )
                assert len(state.record.declarations.secret_bindings) == 1
                await Person(recovered).until(
                    lambda: _asked_for_updates(vendors), "the account to connect"
                )
        await reached(store.given)
        if stop:
            assert not vendors.requests
        assert vendors.refused == []


@pytest.mark.anyio
async def test_a_parent_reads_child_setup_and_refreshes_frozen_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "child-observation"
    child_route = "Keep the field log"
    with GoalRoutedInferenceServer(
        (
            code_tool_turn(
                "Create the continuing workspace.",
                'child = await workspace.open("Keep the field log")',
            ),
            "The field log workspace exists.",
            code_tool_turn(
                "Delegate the first setup.",
                'setup = await child.delegate("Initialize field log", done_when="Two files are available for review.")',
            ),
            "Setup has been delegated.",
            code_tool_turn(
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
}))""",
            ),
            "The setup is recorded.",
        )
    ) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        inference.answer_opening(child_route, "Ready for assigned work.")
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            parent_id = await permitted_personal_context(host)
            await converse(host, parent_id, "Open the field log")
            opened = await view_context(server.services.runtime, ContextId(parent_id))
            assert opened.code_run_ends[0].outcome is CodeRunOutcome.SUCCEEDED, (
                opened.code_run_ends[0].traceback
            )
            (child_id,) = [
                row["context_id"]
                for row in _agent_directory(host)
                if row["parent_context_id"] == parent_id
            ]
            opening = await wait_for_context_state(
                server,
                context_id=child_id,
                predicate=lambda state: bool(state.inference_facts)
                and run_outcome(state).status is not RunOutcomeStatus.PENDING,
                what="the child's opening observation to settle before assigning work",
            )
            assert not opening.work_items
            assert not opening.code_runs
            inference.enqueue_for(
                child_route,
                code_tool_turn(
                    "Set up the child and submit the first self-work and delegated results.",
                    """setup_entry = next(row for row in me.context.state if row["kind"] == "work_item" and "Initialize field log" in row["text"])
setup = me.get(setup_entry["sources"][0])
timer = await events.subscribe(source=events.source.timer.every(86400.0, max_fires=3))
ended = await events.subscribe(source=events.source.timer.every(172800.0, max_fires=3))
await ended.unsubscribe()
request = next(row for row in (await me.parent.messages())["messages"] if row["data"].get("text") == "Initialize field log")
result_item = await work.create("Publish field log", refs=[request["message_id"]], done_when="The field log is available for review.")
(me.agentdir / "setup.md").write_text("Field log ready")
(me.agentdir / "other.md").write_text("A separate result")
first = await result_item.complete(title="Initial setup", files=[str(me.agentdir / "setup.md")])
await setup.complete(title="Other result", files=[str(me.agentdir / "other.md")])""",
                ),
            )
            inference.enqueue_for(child_route, "The setup files are complete.")
            await post_directed_message(host, parent_id, "Initialize the field log")
            child = await wait_for_context_state(
                server,
                context_id=child_id,
                predicate=lambda state: len(state.inference_facts) == 2
                and run_outcome(state).status is not RunOutcomeStatus.PENDING,
                what="the child to register its timer and submit setup",
            )
            assert len(child.code_run_ends) == 1
            assert child.code_run_ends[0].outcome is CodeRunOutcome.SUCCEEDED, (
                child.code_run_ends[0].traceback
            )
            assert len(child.results) == 2
            parent = await wait_for_context_state(
                server,
                context_id=parent_id,
                predicate=lambda state: len(state.inference_facts) == 3
                and run_outcome(state).status is not RunOutcomeStatus.PENDING,
                what="the parent to delegate and read precisely one setup result notification",
            )
            assert len(parent.code_run_ends) == 3
            for code in parent.code_run_ends:
                assert code.outcome is CodeRunOutcome.SUCCEEDED, (
                    code.traceback or code.detail
                )
            assert len(parent.inputs_named(DELEGATION_SETTLED)) == 1
            assert not parent.inputs_named(CONTEXT_RESULT_DELIVERED)
            setup_events = (
                await host.http.get(f"/ui-api/v1/contexts/{child_id}/events")
            ).json()
            (active_event,) = [
                row
                for row in setup_events
                if row["origin"] == "agent" and row["status"] == "active"
            ]
            inference.enqueue_response(
                code_tool_turn(
                    "Delegate a revision of the field log.",
                    'revision = await child.delegate("Revise field log", done_when="The earlier result and timer are updated.")',
                )
            )
            inference.enqueue_response("The revision is delegated.")
            inference.enqueue_for(
                child_route,
                code_tool_turn(
                    "Replace the earlier result and end its timer.",
                    """revision_entry = next(row for row in me.context.state if row["kind"] == "work_item" and "Revise field log" in row["text"])
revision = me.get(revision_entry["sources"][0])
await timer.unsubscribe()
assert result_item.result["version"] == 1
await result_item.reopen()
(me.agentdir / "revised.md").write_text("Field log revised")
replacement = await result_item.complete(title="Updated setup", files=[str(me.agentdir / "revised.md")])
await revision.complete(result="revised")""",
                ),
            )
            inference.enqueue_for(child_route, "The revision is complete.")
            inference.enqueue_response(
                code_tool_turn(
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
await me.dashboard.send("Updated setup observed")""",
                )
            )
            inference.enqueue_response("The revised setup is recorded.")
            await post_directed_message(host, parent_id, "Revise the setup")
            observed = await wait_for_context_state(
                server,
                context_id=parent_id,
                predicate=lambda state: len(state.inference_facts) == 5
                and run_outcome(state).status is not RunOutcomeStatus.PENDING,
                what="exactly two delegation result notifications among the parent's five inferences",
            )
            assert len(observed.code_run_ends) == 5
            assert all(
                code.outcome is CodeRunOutcome.SUCCEEDED
                for code in observed.code_run_ends
            ), observed.code_run_ends
            assert len(observed.inputs_named(DELEGATION_SETTLED)) == 2
            assert not observed.inputs_named(CONTEXT_RESULT_DELIVERED)
            revised = await wait_for_context_state(
                server,
                context_id=child_id,
                predicate=lambda state: len(state.inference_facts) == 3
                and run_outcome(state).status is not RunOutcomeStatus.PENDING,
                what="the child to finish both delegated tasks",
            )
            assert len(revised.code_run_ends) == 2
            assert all(
                code.outcome is CodeRunOutcome.SUCCEEDED
                for code in revised.code_run_ends
            ), revised.code_run_ends
            assert len(revised.results) == 3
            messages = (
                await host.http.get(
                    f"/api/v1/contexts/{parent_id}/channels/{operator_channel_id(ContextId(parent_id))}/messages"
                )
            ).json()["messages"]
            agent_texts = [
                row["data"]["text"]
                for row in messages
                if not row["meta"]["sender_is_user"]
            ]
            (setup_reply,) = [
                text for text in agent_texts if text.startswith('{"context_id":')
            ]
            assert json.loads(setup_reply) == {
                "context_id": child_id,
                "subscription_id": active_event["event_id"],
                "next_fire_at": active_event["next_fire_at"],
                "latest_title": "Other result",
            }
            assert agent_texts.count("Updated setup observed") == 1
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
    workspace_route = "Coordinate shared-file work"
    worker_route = "Check the shared workspace "
    with GoalRoutedInferenceServer(
        (
            code_tool_turn(
                "Opening the Workspace from Personal.",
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
assert not hasattr(child, 'submit')""",
            ),
            "The Workspace exists.",
            code_tool_turn(
                "Delegate the workspace task.",
                "coordination = await child.delegate('Coordinate the checks', done_when='The shared directory and role boundaries are verified.')",
            ),
            "The workspace check is delegated.",
            code_tool_turn(
                "Observe the delivered Workspace result.",
                "assert (await child.state())['latest_result']['title'] == 'Workspace check'",
            ),
            "The workspace role boundaries are verified.",
        )
    ) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        inference.enqueue_for(
            workspace_route,
            code_tool_turn(
                "Create a worker in the workspace.",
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
assert not hasattr(child, 'store_secret')""",
            ),
        )
        inference.enqueue_for(workspace_route, "The worker exists.")
        inference.enqueue_for(
            workspace_route,
            code_tool_turn(
                "Delegate the worker's part of the assignment.",
                """entry = next(row for row in me.context.state if row['kind'] == 'work_item' and 'Coordinate the checks' in row['text'])
coordination = me.get(entry['sources'][0])
checks = await child.delegate('Check shared files', done_when='The shared files have been checked.', parent=coordination)""",
            ),
        )
        inference.enqueue_for(workspace_route, "The worker has its check.")
        # The Workspace idles while its worker checks, still owning the
        # coordination WorkItem; it answers the one reminder by waiting on.
        inference.answer_when("work.idle_reminded", "Waiting for the worker's check.")
        inference.enqueue_for(
            workspace_route,
            code_tool_turn(
                "Check the worker result and deliver the workspace result.",
                """assert Path('child.txt').read_text() == 'child'
assert await checks == 'checked'
(me.agentdir / 'workspace-check.md').write_text('Shared directory and role boundaries checked')
await coordination.complete(title='Workspace check', files=[str(me.agentdir / 'workspace-check.md')])""",
            ),
        )
        inference.enqueue_for(workspace_route, "Workspace result delivered.")
        inference.answer_opening(worker_route, "Ready for assigned work.")
        inference.enqueue_for(
            worker_route,
            code_tool_turn(
                "Use inherited reads and deliver the delegated check.",
                """from pathlib import Path
entry = next(row for row in me.context.state if row['kind'] == 'work_item' and 'Check shared files' in row['text'])
checks = me.get(entry['sources'][0])
assert me.instructions == f'Check the shared workspace {me.workspace}'
assert Path('shared.txt').read_text() == 'workspace'
Path('child.txt').write_text('child')
self_agent = me.get(me.context_id)
assert not hasattr(self_agent, 'configure')
assert not hasattr(self_agent, 'enable_plugin')
assert not hasattr(self_agent, 'configure_plugin')
assert not hasattr(self_agent, 'disable_plugin')
assert not hasattr(self_agent, 'store_secret')
settings = await workspace.settings.read()
secrets = await workspace.secrets.list()
assert any(row['name'] == 'workspace_token' and row['reference'] is not None for row in secrets)
(me.agentdir / 'check.md').write_text('The child read and updated the workspace file.')
await checks.complete(result='checked', title='Shared-file check', files=[str(me.agentdir / 'check.md')])""",
            ),
        )
        inference.enqueue_for(worker_route, "The shared-file check is delivered.")
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            personal = await permitted_personal_context(host)
            await converse(host, personal, "Open the Workspace to coordinate checks")
            runtime = server.services.runtime
            (workspace_id,) = [
                entry.intent.context_id
                for entry in runtime.state.contexts.entries
                if entry.intent.parent_context_id == ContextId(personal)
            ]
            workspace_opening = await wait_for_context_state(
                server,
                context_id=str(workspace_id),
                predicate=lambda state: bool(state.inference_facts)
                and run_outcome(state).status is not RunOutcomeStatus.PENDING,
                what="the Workspace's opening observation to create its worker",
            )
            assert not workspace_opening.work_items
            (worker_id,) = runtime.state.contexts.descendant_context_ids(workspace_id)
            worker_opening = await wait_for_context_state(
                server,
                context_id=str(worker_id),
                predicate=lambda state: bool(state.inference_facts)
                and run_outcome(state).status is not RunOutcomeStatus.PENDING,
                what="the worker's opening observation to settle before assignment",
            )
            assert not worker_opening.work_items
            assert not worker_opening.code_runs
            await post_directed_message(host, personal, "Check role boundaries")
            final = await wait_for_context_state(
                server,
                context_id=personal,
                predicate=lambda state: len(state.inference_facts) == 3
                and run_outcome(state).status is not RunOutcomeStatus.PENDING,
                what="Personal to observe precisely one delegated workspace result notification",
            )
            assert len(final.code_run_ends) == 3
            assert all(
                code.outcome is CodeRunOutcome.SUCCEEDED for code in final.code_run_ends
            ), final.code_run_ends
            assert len(final.inputs_named(DELEGATION_SETTLED)) == 1
            assert not final.inputs_named(CONTEXT_RESULT_DELIVERED)
            directory = _agent_directory(host)
            (workspace_row,) = [
                row for row in directory if row["parent_context_id"] == personal
            ]
            (worker_row,) = [
                row
                for row in directory
                if row["parent_context_id"] == workspace_row["context_id"]
            ]
            workspace_state = await wait_for_context_state(
                server,
                context_id=str(workspace_row["context_id"]),
                # Opening, the delegated task, the idle reminder and the result.
                predicate=lambda state: len(state.inference_facts) == 4
                and run_outcome(state).status is not RunOutcomeStatus.PENDING,
                what="Workspace to observe precisely one delegated worker result notification",
            )
            worker = await wait_for_context_state(
                server,
                context_id=str(worker_row["context_id"]),
                predicate=lambda state: len(state.inference_facts) == 2
                and run_outcome(state).status is not RunOutcomeStatus.PENDING,
                what="worker to deliver its delegated check",
            )
            assert len(workspace_state.inputs_named(DELEGATION_SETTLED)) == 1
            assert not workspace_state.inputs_named(CONTEXT_RESULT_DELIVERED)
            for state, count in ((workspace_state, 3), (worker, 1)):
                assert len(state.code_run_ends) == count
                assert all(
                    code.outcome is CodeRunOutcome.SUCCEEDED
                    for code in state.code_run_ends
                ), state.code_run_ends
            assert inference.request_count == 16
