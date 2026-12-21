"""Real Host and browser regressions for setup and Message location lifecycles."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import anyio
import pytest
from helpers.host_context_observation import (
    describe_context_progress,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.served_http_app import serve_http_app, served_app_client
from helpers.subprocess_environment import node_executable, subprocess_environment
from perdura.abi.execution.run_phase import RunPhase
from perdura.api.http.deps import HostServerState
from perdura.infra.setup.constants import SETUP_PROVIDER_TEST_INSTRUCTIONS
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import WorkPhase
from perdura.sdk import (
    ChannelId,
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
    MessageRequest,
)
from pydantic import BaseModel, ConfigDict
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_MESSAGE_TEXT = "Locate this exact durable Message from the Work Item reference."
_AGENT_REPLY_TEXT = "Acknowledged the operator Message on the same channel."
_WORK_ITEM_GOAL = "Inspect the exact referenced Message."
_OBSERVE_THEN_SUSPEND = execute_python_turn(
    "Observing one input, then parking for the operator.",
    """from pathlib import Path

prelude_input = Path(me.agentdir) / "prelude-input.txt"
prelude_input.write_text("one observed input\\n", encoding="utf-8")
await show(path=str(prelude_input))
await suspend()""",
)
_WAIT_FOR_MESSAGE = execute_python_turn(
    "Waiting for one operator Message.",
    """await suspend()""",
)
# `OBSERVE_INPUT_PROGRAM` runs one Step ahead of `_WAIT_FOR_MESSAGE`, so its
# `plugin.tool-file.shown` item is the whole mailbox of the Step that
# suspends. The Step below is the one the operator Message woke, and its own
# mailbox therefore holds only that Message -- the shown file is cited from
# the previous Step's canonical snapshot instead, which `MailboxTimeline`
# serves for every prior Step of the same Context.
_OBSERVED_INPUT_REF = "me.mailbox[0][0]"

# The operator Message stays the Work Item's first ref: it is the reference the
# browser follows to the exact durable Message. The shown file is cited beside
# it.
_EXPECTED_WORK_REF_COUNT = 2

# The reply puts an agent-side bubble in the same thread, so the browser
# observation covers both alignments the thread viewport has to leave room for.
_CREATE_REFERENCED_WORK = execute_python_turn(
    "Creating one Work Item from the admitted Message.",
    f"""source_message = me.mailbox[me.step][0]
observed_input = {_OBSERVED_INPUT_REF}
await source_message.handle.reply({_AGENT_REPLY_TEXT!r})
referenced_work = await work.create(
    goal={_WORK_ITEM_GOAL!r},
    refs=[source_message, observed_input],
    done_when=["the referenced work is complete"],
)
await referenced_work.start()
await referenced_work.complete()
await suspend()""",
)

# Own directed posts do not wake the sender; the Context stays waiting after the
# create-and-reply Step.
_PARK_AFTER_OWN_RECEIPT = execute_python_turn(
    "Nothing to do but note my own reply came back.",
    """await suspend()""",
)


# `_OBSERVE_THEN_SUSPEND` and the `_WAIT_FOR_MESSAGE` Step its shown file wakes.
_STEPS_BEFORE_OPERATOR_MESSAGE = 2


def _parked_after_steps(snapshot: ContextState) -> int | None:
    """Finished Context Steps, or None while its latest execution is active."""
    if not snapshot.runs or snapshot.runs[-1].phase is not RunPhase.WAITING:
        return None
    return sum(1 for step in snapshot.steps if step.terminal is not None)


class _SetupObservation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    wordmark_visible: bool
    dismiss_control_count: int
    requested_paths: tuple[str, ...]
    url: str


class _HomeObservation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    error_texts: tuple[str, ...]
    home_present: bool
    home_visible: bool
    home_workspace_titles: tuple[str, ...]
    personal_entry_visible: bool
    requested_paths: tuple[str, ...]
    url: str


class _FirstRunObservation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    console_errors: tuple[str, ...]
    refused_responses: tuple[str, ...]
    requested_paths: tuple[str, ...]
    url: str


class _MessageLocationObservation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    conversation_showing_before_click: bool
    chat_toggle_visible_before_click: bool
    chat_closed_by_toggle: bool
    error_texts: tuple[str, ...]
    full_message_id_visible: str | None
    target_visible: bool
    highlighted: bool
    jump_target_ring_spread_px: float | None
    message_box_count: int
    message_min_left_room_px: float | None
    message_min_right_room_px: float | None
    requested_paths: tuple[str, ...]
    reserved_ring_gutter_px: float
    target_class: str
    url: str


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Run the checked-in setupAndMessageLocationFlow.mjs browser observation with prepared Node, Playwright and Chromium against the scratch test server; the runner and authentication helper issue browser/API operations, not package installation.",
)
async def _browser_observation(
    observation_type: type[_SetupObservation]
    | type[_MessageLocationObservation]
    | type[_HomeObservation]
    | type[_FirstRunObservation],
    *arguments: str,
    token: str,
) -> (
    _SetupObservation
    | _MessageLocationObservation
    | _HomeObservation
    | _FirstRunObservation
):
    completed = await anyio.run_process(
        [
            node_executable(),
            "apps/dashboard-web/tests/integration/setupAndMessageLocationFlow.mjs",
            *arguments,
        ],
        env={
            **subprocess_environment(also_forwarding=("PERDURA_BROWSER_CAPTURE_DIR",)),
            "PERDURA_TEST_API_TOKEN": token,
        },
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            "test_dashboard_setup_and_message_location._browser_observation: "
            f"reason=browser runner exited with {completed.returncode}; "
            f"context=stderr={completed.stderr.decode('utf-8')[-4000:]!r}"
        )
    return observation_type.model_validate_json(completed.stdout)


async def _wait_for_referenced_work(
    state: HostServerState,
    *,
    context_id: str,
    message_id: str,
) -> str:
    def referenced(snapshot: ContextState) -> tuple[str, ...]:
        failed_steps = tuple(
            (str(step.step_id), step.terminal.error.developer.summary)
            for step in snapshot.steps
            if step.terminal is not None and step.terminal.error is not None
        )
        if failed_steps:
            raise AssertionError(
                f"Scripted Message-reference Steps failed: {failed_steps!r}"
            )
        return tuple(
            str(item.work_item_id)
            for item in snapshot.work.items
            if item.goal == _WORK_ITEM_GOAL
            and item.phase is WorkPhase.COMPLETED
            and item.created_by_run_id is not None
            and snapshot.run(item.created_by_run_id).phase is RunPhase.WAITING
            # Stated relative to the grounding observation the create now also
            # cites, rather than as a looser membership test: the sent Message
            # is still exactly the first ref, and the ref list is still exactly
            # as long as this scenario's program makes it.
            and [str(ref.message_id) for ref in item.refs][:1] == [message_id]
            and len(item.refs) == _EXPECTED_WORK_REF_COUNT
        )

    observed = await wait_for_context_state(
        state,
        context_id=context_id,
        predicate=lambda snapshot: len(referenced(snapshot)) == 1,
        what="one completed WorkItem with exact ordered Message references after its receiving execution stops",
    )
    matches = referenced(observed)
    if len(matches) == 1:
        return matches[0]

    raise AssertionError(
        "location=test_dashboard_setup_and_message_location."
        "_wait_for_referenced_work "
        "cause=no single completed WorkItem referenced the sent Message within "
        f"{RUNTIME_OBSERVATION_BUDGET_SECONDS}s context=context_id={context_id!r} "
        f"message_id={message_id!r} matched={matches!r} "
        f"{describe_context_progress(observed)} "
        "expected=exactly one completed WorkItem carrying that reference"
    )


async def test_fresh_instance_opens_mandatory_model_setup(
    tmp_path: Path,
) -> None:
    """A fresh instance has one setup surface, which cannot be dismissed."""

    app = create_test_http_app(tmp_path / "fresh-instance")
    async with app.router.lifespan_context(app):
        async with serve_http_app(app) as base_url:
            async with served_app_client(base_url, token=http_app_token(app)) as client:
                status = await client.get("/ui-api/v1/setup/status")
                config = await client.get("/ui-api/v1/setup/config")
            observation = await _browser_observation(
                _SetupObservation,
                "setup",
                base_url,
                token=http_app_token(app),
            )

    assert status.json() == {"phase": "not_started"}
    assert config.json() == {"models": None}
    assert isinstance(observation, _SetupObservation)
    assert observation.wordmark_visible
    assert observation.dismiss_control_count == 0


async def _sign_in_link(base_url: str, token: str) -> str:
    """The link `perdura start` prints: the Dashboard with a fresh sign-in code."""

    async with served_app_client(base_url, token=token) as client:
        issued = await client.post(
            "/ui-api/v1/auth/sign-in-codes",
            headers={"Idempotency-Key": "first-run-sign-in-link"},
        )
    assert issued.status_code == 200, issued.text
    return f"{base_url}/dashboard/ui#code={issued.json()['code']}"


def _setup_check_requests(inference: QueuedInferenceServer) -> int:
    """How many requests the provider received that were a model connection test."""

    return sum(
        1
        for payload in inference.received_payloads
        if isinstance(payload, dict)
        and isinstance(messages := payload.get("messages"), list)
        and messages
        and isinstance(messages[0], dict)
        and messages[0].get("content") == SETUP_PROVIDER_TEST_INSTRUCTIONS
    )


async def test_the_sign_in_link_opens_a_fresh_instance_without_a_refused_request(
    tmp_path: Path,
) -> None:
    app = create_test_http_app(tmp_path / "fresh-instance")
    async with app.router.lifespan_context(app):
        async with serve_http_app(app) as base_url:
            link = await _sign_in_link(base_url, http_app_token(app))
            observation = await _browser_observation(
                _FirstRunObservation,
                "sign-in-link",
                base_url,
                link,
                token=http_app_token(app),
            )

    assert isinstance(observation, _FirstRunObservation)
    assert observation.refused_responses == ()
    assert observation.console_errors == ()
    # The page signed in and read its setup state before it was observed.
    assert "200 /ui-api/v1/setup/status" in observation.requested_paths


async def test_one_connect_sends_the_provider_one_connection_test(
    tmp_path: Path,
) -> None:
    # A second connection test, were one sent, is answered too, so the count
    # below states it rather than a refused request leaving setup open.
    with QueuedInferenceServer(
        ["Setup verification succeeded.", "Setup verification succeeded."]
    ) as inference:
        app = create_test_http_app(tmp_path / "fresh-instance")
        async with app.router.lifespan_context(app):
            async with serve_http_app(app) as base_url:
                link = await _sign_in_link(base_url, http_app_token(app))
                observation = await _browser_observation(
                    _FirstRunObservation,
                    "connect",
                    base_url,
                    link,
                    f"http://127.0.0.1:{inference.port}/v1",
                    "local-test-key",  # pragma: allowlist secret
                    "scripted-model",
                    token=http_app_token(app),
                )
                async with served_app_client(
                    base_url, token=http_app_token(app)
                ) as client:
                    status = await client.get("/ui-api/v1/setup/status")
                    config = await client.get("/ui-api/v1/setup/config")

    assert isinstance(observation, _FirstRunObservation)
    assert _setup_check_requests(inference) == 1
    assert status.json() == {"phase": "complete"}
    saved = config.json()["models"]
    assert [model["model_name"] for model in saved["models"]] == ["scripted-model"]
    assert saved["default_model_id"] == saved["models"][0]["model_id"]
    assert observation.refused_responses == ()


async def test_entry_url_with_existing_contexts_remains_on_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real existing execution must not auto-select a Context on entry."""
    workspace_title = "Existing workspace"
    store_root = tmp_path / "home-reachability-instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        ("Setup verification succeeded.", _WAIT_FOR_MESSAGE),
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
                        headers={
                            "Idempotency-Key": "dashboard-home-reachability-setup"
                        },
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
                            "Idempotency-Key": "dashboard-home-reachability-complete"
                        },
                    )
                    setup_completion.raise_for_status()
                    assert setup_completion.json()["completed"] is True
                    # Keep an actual existing execution while checking that Home
                    # does not auto-select its Context.
                    started_result = await sdk.contexts.create(
                        ContextCreateRequest(
                            instructions="Wait so at least one Context exists when the dashboard opens.",
                            spec=ContextCreateSpec(
                                name=workspace_title,
                                model_id="fake-model",
                                mcp_servers=[],
                            ),
                        ),
                        idempotency_key=IdempotencyKey(
                            "dashboard-home-reachability-run"
                        ),
                    )
                    assert isinstance(started_result, Success), started_result
                    started = started_result.unwrap()
                    await wait_for_context_state(
                        state,
                        context_id=started.context_id,
                        predicate=lambda snapshot: bool(snapshot.runs)
                        and snapshot.runs[-1].phase is RunPhase.WAITING,
                        what="the existing Context waiting for a Message",
                    )

                observation = await _browser_observation(
                    _HomeObservation, "home", base_url, token=http_app_token(app)
                )

    assert isinstance(observation, _HomeObservation)
    query = parse_qs(urlsplit(observation.url).query)
    assert query.get("context") is None
    assert query.get("inference") is None
    assert observation.home_present is True
    assert observation.home_visible is True
    assert workspace_title in observation.home_workspace_titles
    assert observation.personal_entry_visible is True
    assert observation.error_texts == ()
    assert any(
        path.startswith("200 /ui-api/v1/attention")
        for path in observation.requested_paths
    ), observation.requested_paths


async def test_plan_step_and_incoming_link_locate_exact_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "message-location-instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        # The observation Step leads: `_CREATE_REFERENCED_WORK` cites it beside
        # the operator Message, and a create citing only the Requester's own
        # USER-authority Message is refused. Nothing else about the scenario
        # moves -- the Context still waits and receives the operator Message,
        # and still ends on its own reply receipt.
        (
            "Setup verification succeeded.",
            _OBSERVE_THEN_SUSPEND,
            _WAIT_FOR_MESSAGE,
            _CREATE_REFERENCED_WORK,
            _PARK_AFTER_OWN_RECEIPT,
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
                        headers={"Idempotency-Key": "dashboard-message-location-setup"},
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
                            "Idempotency-Key": "dashboard-message-location-complete"
                        },
                    )
                    setup_completion.raise_for_status()
                    assert setup_completion.json()["completed"] is True
                    setup_status = await raw.get("/ui-api/v1/setup/status")
                    assert setup_status.json() == {"phase": "complete"}
                    started_result = await sdk.contexts.create(
                        ContextCreateRequest(
                            instructions="Create one Message-backed Work Item for browser location.",
                            spec=ContextCreateSpec(
                                model_id="fake-model",
                                mcp_servers=[],
                            ),
                        ),
                        idempotency_key=IdempotencyKey(
                            "dashboard-message-location-run"
                        ),
                    )
                    assert isinstance(started_result, Success), started_result
                    started = started_result.unwrap()
                    # The observation Step's own shown file wakes the Context into
                    # `_WAIT_FOR_MESSAGE` with no operator input. Sending only
                    # once both Steps have parked keeps the create Step's mailbox
                    # exactly the operator Message, however fast that wake runs.
                    before_message = await wait_for_context_state(
                        state,
                        context_id=started.context_id,
                        predicate=lambda snapshot: (
                            _parked_after_steps(snapshot)
                            == _STEPS_BEFORE_OPERATOR_MESSAGE
                        ),
                        what=(
                            "the Context waiting after "
                            f"{_STEPS_BEFORE_OPERATOR_MESSAGE} finished Steps"
                        ),
                    )
                    sent_result = await sdk.channels.send_message(
                        ContextId(started.context_id),
                        ChannelId(started.channel_id),
                        MessageRequest(message=_MESSAGE_TEXT),
                        idempotency_key=IdempotencyKey(
                            "dashboard-message-location-send"
                        ),
                    )
                    assert isinstance(sent_result, Success), sent_result
                    message_id = str(sent_result.unwrap().message_id)
                    work_item_id = await _wait_for_referenced_work(
                        state,
                        context_id=started.context_id,
                        message_id=message_id,
                    )
                    page_result = await sdk.channels.list_messages(
                        ContextId(started.context_id),
                        ChannelId(started.channel_id),
                    )
                    assert isinstance(page_result, Success), page_result
                    message_page = page_result.unwrap()
                    assert message_id in {
                        str(message.message_id) for message in message_page.messages
                    }

                async with served_app_client(
                    base_url, token=http_app_token(app)
                ) as raw:
                    channel = await raw.get(
                        f"/api/v1/contexts/{started.context_id}/channels/{started.channel_id}/messages"
                    )
                    channel.raise_for_status()
                    channel_texts = {
                        message["data"]["text"]
                        for message in channel.json()["messages"]
                        if message["data"]["kind"] == "text"
                    }
                    assert _MESSAGE_TEXT in channel_texts, channel_texts
                    assert _AGENT_REPLY_TEXT in channel_texts, channel_texts
                    process = await raw.get(
                        f"/ui-api/v1/contexts/{started.context_id}/progress"
                    )
                    process.raise_for_status()
                    work_items = process.json()["work_items"]
                    referenced = [
                        item
                        for item in work_items
                        if item["work_item_id"] == work_item_id
                    ]
                    assert len(referenced) == 1
                    # Same restatement as `_wait_for_referenced_work`: the
                    # located Message is still the first ref the dashboard
                    # process view publishes, now beside the observation that
                    # grounds the create.
                    assert len(referenced[0]["refs"]) == _EXPECTED_WORK_REF_COUNT
                    assert referenced[0]["refs"][0]["message_id"] == message_id
                    receiving_channel = await raw.get(
                        f"/ui-api/v1/contexts/{started.context_id}/channels/{started.channel_id}/messages"
                    )
                    receiving_channel.raise_for_status()
                    received_message = next(
                        message
                        for message in receiving_channel.json()["messages"]
                        if message["message_id"] == message_id
                    )
                    deliveries = received_message["inference_inbox_deliveries"]
                    assert len(deliveries) == 1
                    receiving = deliveries[0]
                    assert receiving["phase"] == "consumed"
                    assert receiving["inference_id"] not in {
                        str(run.invocation.run_id) for run in before_message.runs
                    }
                    work_detail = await raw.get(
                        f"/ui-api/v1/contexts/{started.context_id}/work-items/{work_item_id}"
                    )
                    work_detail.raise_for_status()
                    assert (
                        work_detail.json()["created_by_inference_id"]
                        == receiving["inference_id"]
                    )
                    assert (
                        work_detail.json()["created_from"]["inference_id"]
                        == receiving["inference_id"]
                    )

                observation = await _browser_observation(
                    _MessageLocationObservation,
                    "message",
                    base_url,
                    started.context_id,
                    started.channel_id,
                    work_item_id,
                    _WORK_ITEM_GOAL,
                    message_id,
                    token=http_app_token(app),
                )

    assert isinstance(observation, _MessageLocationObservation)
    # The workspace starts with the chat column open and its one toggle closes
    # it. An incoming Message link shows the workspace's conversation at its
    # exact Message.
    assert observation.conversation_showing_before_click is True
    assert observation.chat_closed_by_toggle is True
    assert observation.chat_toggle_visible_before_click is True
    assert observation.full_message_id_visible == message_id
    assert observation.highlighted is True
    assert observation.target_visible is True
    assert observation.jump_target_ring_spread_px is not None
    assert observation.jump_target_ring_spread_px > 0.0
    assert observation.message_box_count >= 2, (
        "test_work_item_reference_waits_for_channel_query_and_locates_exact_message: "
        f"reason=thread rendered {observation.message_box_count} message boxes; "
        "context=both the operator and the agent reply must render so the "
        "measurement covers the left- and right-aligned edge"
    )
    assert observation.reserved_ring_gutter_px >= (
        observation.jump_target_ring_spread_px
    ), (
        "test_work_item_reference_waits_for_channel_query_and_locates_exact_message: "
        f"reason=--ring-spread-max {observation.reserved_ring_gutter_px}px is smaller "
        f"than the {observation.jump_target_ring_spread_px}px ring the located Message "
        "actually draws; context=the token must cover the widest outward ring in chat"
    )
    # The located Message flashes an outward ring. The thread viewport clips and
    # box-shadow never contributes scrollable overflow, so any message box flush
    # against the clip edge loses that side of the ring with no way to scroll to it.
    assert observation.message_min_left_room_px is not None
    assert observation.message_min_left_room_px >= (
        observation.reserved_ring_gutter_px
    ), (
        "test_work_item_reference_waits_for_channel_query_and_locates_exact_message: "
        f"reason=nearest message box sits {observation.message_min_left_room_px}px from "
        f"the thread viewport's left clip edge, under the reserved "
        f"{observation.reserved_ring_gutter_px}px; context=the left side of its "
        f"highlight ring is clipped away across {observation.message_box_count} boxes"
    )
    assert observation.message_min_right_room_px is not None
    assert observation.message_min_right_room_px >= (
        observation.reserved_ring_gutter_px
    ), (
        "test_work_item_reference_waits_for_channel_query_and_locates_exact_message: "
        f"reason=nearest message box sits {observation.message_min_right_room_px}px from "
        f"the thread viewport's right clip edge, under the reserved "
        f"{observation.reserved_ring_gutter_px}px; context=the right side of its "
        f"highlight ring is clipped away across {observation.message_box_count} boxes"
    )
    assert not any(
        "WorkbenchAgentChannel: message location failed" in text
        for text in observation.error_texts
    )
    channel_path = f"/ui-api/v1/contexts/{started.context_id}/channels/{started.channel_id}/messages"
    assert any(channel_path in path for path in observation.requested_paths)


pytestmark = [pytestmark, pytest.mark.contract_family("public.api")]
