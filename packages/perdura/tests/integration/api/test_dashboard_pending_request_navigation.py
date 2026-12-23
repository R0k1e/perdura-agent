"""Real Host and browser regression for pending-request navigation from Settings."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

import anyio
import pytest
from helpers.context_completion import wait_for_store_completion
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.http_sdk_lane_app import open_served_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.served_http_app import serve_http_app, served_app_client
from helpers.subprocess_environment import node_executable, subprocess_environment
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject
from perdura.contracts.dashboard.contexts import DashboardAttentionView
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from pydantic import BaseModel, ConfigDict
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_REQUEST_TITLE = "Confirm release"
_REQUEST_BODY = "Release the prepared artifact?"
_CONTEXT_GOAL = "Keep one release confirmation pending for the operator."
_REQUEST_PROGRAM = execute_python_turn(
    "Preparing one pending release confirmation.",
    f"""pending_request = me.dashboard.request_confirmation(
    {_REQUEST_TITLE!r},
    {_REQUEST_BODY!r},
)
await suspend()""",
)
_PARK_PROGRAM = execute_python_turn(
    "Keep the release confirmation pending.",
    """request_state = await pending_request.state()
if request_state["state"] != "awaiting_response":
    raise RuntimeError(
        "release confirmation must remain awaiting a response; "
        f"actual={request_state!r}"
    )
await suspend()""",
)
# `_PARK_PROGRAM` calls `pending_request.state()` and then suspends, so its own
# tool result is retained for a fresh execution to read it and this bare
# suspend is the turn that parks it again with nothing unread.
_STAY_PARKED_PROGRAM = execute_python_turn(
    "Stay parked with the release confirmation pending.",
    """await suspend()""",
)


class _NavigationObservation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    center: str | None
    archive_controls_readable: bool
    context_id_matches: bool
    channel_id_matches: bool
    body_url_unchanged: bool
    body_home_visible: bool
    rail_visible: bool
    errors: tuple[str, ...]
    decision_card_count: int
    decision_visible: bool
    settings_to_attention_navigation_succeeded: bool
    conversation_visible: bool
    url: str
    no_label: str
    response_url: str | None
    response_payload: JsonObject | None
    response_status: int | None


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Run the checked-in request browser flow with prepared Node and headless Chromium against the temporary Host.",
)
async def _observe_home(
    *,
    base_url: str,
    token: str,
    context_id: str,
    channel_id: str,
    message_id: str,
    locale: str,
    action: str,
) -> bytes:
    completed = await anyio.run_process(
        [
            node_executable(),
            "apps/dashboard-web/tests/integration/pendingRequestFromSettingsFlow.mjs",
            base_url,
            context_id,
            channel_id,
            message_id,
            _REQUEST_TITLE,
            _REQUEST_BODY,
            locale,
            action,
        ],
        env={
            **subprocess_environment(also_forwarding=("PERDURA_BROWSER_CAPTURE_DIR",)),
            "PERDURA_TEST_API_TOKEN": token,
        },
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr.decode("utf-8"))
    return completed.stdout


@pytest.mark.parametrize(("locale", "respond"), [("en-US", False), ("zh-CN", True)])
async def test_inline_request_from_settings_responds_to_exact_context_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    locale: str,
    respond: bool,
) -> None:
    store_root = tmp_path / "pending-request-navigation-instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        ("Setup verification succeeded.", _REQUEST_PROGRAM)
        if respond
        else (
            "Setup verification succeeded.",
            _REQUEST_PROGRAM,
            _PARK_PROGRAM,
            _STAY_PARKED_PROGRAM,
        ),
    ) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            async with serve_http_app(app) as base_url:
                async with (
                    Client.connect(base_url, token=http_app_token(app)) as sdk,
                    served_app_client(base_url, token=http_app_token(app)) as raw,
                ):
                    setup_config = await raw.post(
                        "/ui-api/v1/setup/config",
                        headers={"Idempotency-Key": "pending-request-navigation-setup"},
                        json={
                            "models": {
                                "default_model_id": "fake-model",
                                "models": [
                                    {
                                        "model_id": "fake-model",
                                        "model_name": "fake-model",
                                        "protocol": "openai",
                                        "api_base": (
                                            f"http://127.0.0.1:{inference.port}/v1"
                                        ),
                                        "api_key": "local-test-key",  # pragma: allowlist secret
                                    }
                                ],
                            }
                        },
                    )
                    setup_config.raise_for_status()
                    setup_completion = await raw.post(
                        "/ui-api/v1/setup/complete",
                        headers={
                            "Idempotency-Key": "pending-request-navigation-complete"
                        },
                    )
                    setup_completion.raise_for_status()
                    assert setup_completion.json()["completed"] is True
                    started_result = await sdk.contexts.create(
                        ContextCreateRequest(
                            instructions=_CONTEXT_GOAL,
                            spec=ContextCreateSpec(
                                model_id="fake-model",
                                mcp_servers=[],
                            ),
                        ),
                        idempotency_key=IdempotencyKey(
                            "pending-request-navigation-run"
                        ),
                    )
                    assert isinstance(started_result, Success), started_result
                    started = started_result.unwrap()
                    parked = await wait_for_context_state(
                        state,
                        context_id=started.context_id,
                        predicate=lambda snapshot: bool(snapshot.runs)
                        and snapshot.runs[-1].phase is RunPhase.WAITING,
                        what="the Context waiting with a pending confirmation",
                    )
                    request_execution_id = str(parked.runs[0].invocation.run_id)

                    attention_response = await raw.get("/ui-api/v1/attention")
                    attention_response.raise_for_status()
                    attention = DashboardAttentionView.model_validate(
                        attention_response.json()
                    )
                    matching = tuple(
                        item
                        for item in attention.pending_requests
                        if item.context_id == started.context_id
                    )
                    assert len(matching) == 1, attention.model_dump(mode="json")
                    pending = matching[0]
                    assert pending.title == _REQUEST_TITLE
                    assert pending.description == _REQUEST_BODY
                    assert pending.channel_id == started.channel_id
                    message_id = str(pending.message_id)

                    channel_response = await raw.get(
                        f"/api/v1/contexts/{started.context_id}/channels/{started.channel_id}/messages"
                    )
                    channel_response.raise_for_status()
                    request_messages = tuple(
                        message
                        for message in channel_response.json()["messages"]
                        if message["data"].get("kind") == "interaction_request"
                        and message["message_id"] == message_id
                    )
                    if len(request_messages) != 1:
                        raise AssertionError(
                            "test_pending_request_badge_from_settings_reaches_exact_context_message: "
                            f"reason=expected one exact interaction request, found {len(request_messages)}; "
                            f"context=message_id={message_id!r}"
                        )
                    request_data = request_messages[0]["data"]["request"]
                    assert request_data["title"] == _REQUEST_TITLE
                    assert request_data["body"] == _REQUEST_BODY
                    assert request_data["cancel_label"] is None

                    dashboard_channel_response = await raw.get(
                        f"/ui-api/v1/contexts/{started.context_id}/channels/{started.channel_id}/messages"
                    )
                    dashboard_channel_response.raise_for_status()
                    dashboard_request = next(
                        message
                        for message in dashboard_channel_response.json()["messages"]
                        if message["message_id"] == message_id
                    )
                    assert dashboard_request["data"]["request"] == request_data
                    assert dashboard_request["data"]["context_id"] == started.context_id
                    assert (
                        dashboard_request["data"]["inference_id"]
                        == request_execution_id
                    )

                if respond:
                    await inference.await_script_consumed()
                    await wait_for_context_state(
                        state,
                        context_id=started.context_id,
                        predicate=lambda snapshot: snapshot.runs[-1].phase
                        is RunPhase.WAITING,
                        what="the Context waiting before the operator response",
                    )
                    inference.enqueue_response(
                        execute_python_turn(
                            "Return the operator's confirmation decision.",
                            "answer = await pending_request\n"
                            'if answer["confirmed"] is not False:\n'
                            '    raise RuntimeError(f"Expected cancellation: {answer!r}")',
                        )
                    )
                    inference.enqueue_response(
                        execute_python_turn(
                            "Finish with the recorded confirmation decision.",
                            'return answer["confirmed"]',
                        )
                    )

                observation = _NavigationObservation.model_validate_json(
                    await _observe_home(
                        token=http_app_token(app),
                        base_url=base_url,
                        context_id=started.context_id,
                        channel_id=started.channel_id,
                        message_id=message_id,
                        locale=locale,
                        action="respond" if respond else "pending",
                    )
                )
                if respond:
                    assert observation.response_url == (
                        f"/ui-api/v1/contexts/{started.context_id}/channels/messages/respond"
                    )
                    assert observation.response_status == 200
                    assert observation.response_payload is not None
                    assert observation.response_payload == {
                        "channel_id": started.channel_id,
                        "reply_to_message_id": message_id,
                        "response": {
                            "intent": "confirmation",
                            "confirmed": False,
                            "comment": "Keep this release draft until I decide.",
                        },
                    }
                    async with Client.connect(
                        base_url, token=http_app_token(app)
                    ) as sdk:
                        completion = await wait_for_store_completion(
                            store_root, ContextId(started.context_id)
                        )
                        assert isinstance(completion, Success), completion
                        assert completion.unwrap().status.value == "returned"
                        assert completion.unwrap().output is False
                    async with served_app_client(
                        base_url, token=http_app_token(app)
                    ) as raw:
                        answered = await raw.get(
                            f"/api/v1/contexts/{started.context_id}/channels/{started.channel_id}/messages"
                        )
                        answered.raise_for_status()
                        responses = [
                            message
                            for message in answered.json()["messages"]
                            if message["data"].get("kind") == "interaction_response"
                            and message["meta"]["reply_parent"]["message_id"]
                            == message_id
                        ]
                        assert len(responses) == 1
                        assert (
                            responses[0]["data"]["response"]
                            == observation.response_payload["response"]
                        )

    assert observation.archive_controls_readable is True
    assert observation.center is None
    assert observation.context_id_matches is True
    assert observation.channel_id_matches is True
    assert observation.body_url_unchanged is True
    assert observation.body_home_visible is True
    assert observation.rail_visible is True
    assert observation.settings_to_attention_navigation_succeeded is True
    assert observation.decision_card_count == 1
    assert observation.decision_visible is True
    assert observation.conversation_visible is True
    assert observation.errors == ()
    assert observation.no_label == ("否" if locale == "zh-CN" else "No")
    if not respond:
        assert observation.response_url is None
        assert observation.response_payload is None
        assert observation.response_status is None


async def test_approval_from_home_wakes_the_requesting_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ask = execute_python_turn(
        "Request permission to control an optional connection.",
        """approval = me.dashboard.request_approval(
    permissions=[{"requirements": [{"object": {
        "kind": "plugin_binding", "instance_id": "local",
        "context_id": me.context_id, "package_name": "email",
    }, "level": "read_write"}], "reason": "Control the optional connection"}])
"""
        + return_expression(),
    )
    with TemporaryDirectory(dir=tmp_path) as isolated:
        instance = Path(isolated) / "instance"
        async with (
            scripted_inference(
                instance, monkeypatch, ("Setup verification succeeded.", ask)
            ) as inference,
            open_served_lane_host(instance) as host,
        ):
            # The browser starts on a completed setup, as every other Dashboard
            # flow does; the setup check answers the first scripted turn.
            setup_completion = await host.http.post(
                "/ui-api/v1/setup/complete",
                headers={"Idempotency-Key": "home-approval-setup"},
            )
            setup_completion.raise_for_status()
            assert setup_completion.json()["completed"] is True
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={
                    "name": "Connection maintenance",
                    "instructions": "Request access for the optional connection.",
                },
                headers={"Idempotency-Key": "home-approval-workspace"},
            )
            created.raise_for_status()
            owner = str(created.json()["context_id"])
            await inference.await_script_consumed()
            parked = await wait_for_context_state(
                host_server_state(host.app),
                context_id=owner,
                predicate=lambda snapshot: bool(snapshot.code_runs.settled)
                and snapshot.code_runs.active_inference() is None,
                what="the approval request's inference to end",
            )
            response = await host.http.get("/ui-api/v1/attention")
            response.raise_for_status()
            (request,) = tuple(
                item
                for item in DashboardAttentionView.model_validate(
                    response.json()
                ).pending_requests
                if item.context_id == owner and item.permissions
            )
            inference.enqueue_response(
                execute_python_turn(
                    "Record that processing continued after the approval.",
                    "continued_after_approval = True\n"
                    + return_expression("continued_after_approval"),
                )
            )
            await _observe_home(
                base_url=host.base_url,
                token=http_app_token(host.app),
                context_id=owner,
                channel_id=request.channel_id,
                message_id=request.message_id,
                locale="en-US",
                action="approve",
            )
            continued = await wait_for_context_state(
                host_server_state(host.app),
                context_id=owner,
                predicate=lambda snapshot: len(snapshot.code_runs.settled)
                > len(parked.code_runs.settled)
                and snapshot.code_runs.active_inference() is None,
                what="the workspace to run code after the browser approval",
            )
            resumed = continued.code_runs.settled[len(parked.code_runs.settled)]
            assert resumed.outcome is CodeRunOutcome.SUCCEEDED, resumed
            assert len(inference_read_facts(continued)) > len(
                inference_read_facts(parked)
            )


pytestmark = [pytestmark, pytest.mark.contract_family("public.api")]
