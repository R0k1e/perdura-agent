"""A child Run speaks through its Context's canonical parent Channel.

The native ownership boundary is a child Context with its own operator
Channel, plus a parent Channel addressed by the child's ``me.parent``. The
child speaks through that Channel. Native child creation receives explicit
activation by its parent; both Messages keep their canonical Channel and
never appear in the child's operator Channel.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.context_view import ContextView, view_context
from helpers.execution_path import native_execution
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    execute_python_turn,
    input_text,
    request_text,
    return_expression,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    read_written_json_object,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.api.http.deps import HostServerState
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher
from perdura.kernel.communication.context_opening import parent_context_channel_id
from perdura.kernel.context.code_run_state import (
    CodeRunOrigin,
    InferencePhase,
    inference_public_id,
)
from perdura.primitive.identities import ContextId, MessageId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SDKContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_ACTIVATION = "Send the parent-channel greeting now."
_GREETING = "hello from the child Context"
_CHILD_INSTRUCTIONS = (
    "Send one message through me.parent and return its canonical identities."
)
_OPENING = r"{\"opening\": {\"message_id\""
_PARENT_CONTEXT = "me.context_id" if native_execution() else "me.context.context_id"

_PARENT_START = execute_python_turn(
    "Starting a child Run on its Context parent Channel.",
    f"child = await agents.create({_CHILD_INSTRUCTIONS!r})\n"
    + (
        f"activation = await child.send({_ACTIVATION!r})\n"
        if native_execution()
        else ""
    )
    + f"parent_channel_report = {{'parent_context_id': str({_PARENT_CONTEXT}), 'child_context_id': str(child.context_id)}}\n"
    + (
        "parent_channel_report['activation_id'] = activation.message_id\n"
        if native_execution()
        else ""
    )
    + written_report_return("parent_channel_report"),
)

_CHILD_SEND = execute_python_turn(
    "Sending on the canonical Context parent Channel.",
    """if me.parent is None:
    raise RuntimeError("The child Context must have its parent Channel.")

message_text = "hello from the child Context"
sent = await me.parent.send(message_text)
parent_page = await me.parent.messages()
operator_page = await me.dashboard.messages()
child_report = {
    "handle_type": type(me.parent).__name__,
    "channel_id": me.parent.channel_id,
    "owner_context_id": str(me.parent.owner_context_id),
    "message_id": sent.message_id,
    "parent_messages": [row["data"]["text"] for row in parent_page["messages"]],
    "operator_channel_id": me.dashboard.channel_id,
    "operator_messages": [row["data"]["text"] for row in operator_page["messages"]],
}
"""
    + return_expression("child_report"),
)


def _open_after_the_first_message(
    host: HostServerState,
    monkeypatch: pytest.MonkeyPatch,
    opens_late: Callable[[ContextView], bool],
) -> None:
    """Admit an opening only once a Message waits for the same Context.

    A busy machine reaches this order by itself: the first inference then
    answers the Message, and the opening asks for none of its own.
    """

    dispatch = ContextConversationDispatcher.dispatch_pending_context_conversation

    async def dispatch_after_the_message(
        self: ContextConversationDispatcher, context_id: ContextId
    ) -> None:
        state = await view_context(host.services.runtime.contexts, context_id)
        if (
            opens_late(state)
            and not state.inferences
            and not any(entry.channel_id is not None for entry in state.inputs)
        ):
            return
        await dispatch(self, context_id)

    monkeypatch.setattr(
        ContextConversationDispatcher,
        "dispatch_pending_context_conversation",
        dispatch_after_the_message,
    )


async def _run_to_completion(
    client: Client,
    store_root: Path,
    *,
    task: str,
    idempotency_key: str,
):
    started_result = await client.contexts.create(
        ContextCreateRequest(
            instructions=task,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(idempotency_key),
    )
    assert isinstance(started_result, Success), started_result
    started = started_result.unwrap()
    result = await wait_for_store_completion(
        store_root, SDKContextId(started.context_id)
    )
    assert isinstance(result, Success), result
    return result.unwrap()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "activation_waits", (False, True), ids=("as-it-comes", "activation-waits")
)
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent scripts create and activate a child, read the parent Channel and record its literal greeting and identities; they launch no process or dependency installation.",
)
async def test_child_run_speaks_on_its_parent_channel_without_operator_leak(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    activation_waits: bool,
) -> None:
    store_root = tmp_path / "parent-channel"
    # Native child creation may observe its opening privately. Its actual
    # activation is a separate Message. Legacy creation starts the child Run.
    responses = (
        _PARENT_START,
        _CHILD_SEND,
        execute_python_turn("Ending after the child message.", "return"),
    )
    async with scripted_inference(
        store_root, monkeypatch, () if native_execution() else responses
    ) as inference:
        if native_execution():
            # Match the input each inference works on: a Message that arrives
            # while another inference is prepared shows in its prompt too.
            said = r":\n"
            for marker, turn in (
                (said + _ACTIVATION, _CHILD_SEND),
                (said + _GREETING, "The child replied."),
                (_OPENING, _PARENT_START),
                (_OPENING, "Ready for my parent's Message."),
            ):
                inference.answer_when(marker, turn)
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            if activation_waits:
                _open_after_the_first_message(
                    host_server_state(app),
                    monkeypatch,
                    lambda state: state.record.instructions == _CHILD_INSTRUCTIONS,
                )
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                parent_run = await _run_to_completion(
                    client,
                    store_root,
                    task="send a child Run message on its canonical parent Channel",
                    idempotency_key="run:child-run-parent-channel",
                )
                assert parent_run.status is RunOutcomeStatus.RETURNED, parent_run.error
                parent_report = await read_written_json_object(
                    store_root,
                    ContextId(parent_run.context_id),
                    context="child parent-channel run output",
                )
                parent_context_id = ContextId(parent_report["parent_context_id"])
                child_context_id = ContextId(parent_report["child_context_id"])
                if native_execution():
                    # The child's opening may end before its activation
                    # arrives; its result is the activation's inference.
                    activation = MessageId(str(parent_report["activation_id"]))
                    await wait_for_context_state(
                        host_server_state(app),
                        context_id=str(child_context_id),
                        predicate=lambda state: any(
                            admission.request_message_id == activation
                            and admission.lifecycle is not None
                            and admission.lifecycle.phase is not InferencePhase.QUEUED
                            for admission in state.inferences
                        ),
                        what="the child's inference for its activation to end",
                    )
                child_result = await wait_for_store_completion(
                    store_root, SDKContextId(str(child_context_id))
                )
                assert isinstance(child_result, Success), child_result
                child = child_result.unwrap()
                if native_execution():
                    assert isinstance(child.output, dict)
                    reply = MessageId(str(child.output["message_id"]))
                    parent_state = await wait_for_context_state(
                        host_server_state(app),
                        context_id=str(parent_context_id),
                        predicate=lambda state: any(
                            (
                                admission.request_message_id == reply
                                or reply in admission.additional_input_ids
                            )
                            and admission.lifecycle is not None
                            and admission.lifecycle.phase is InferencePhase.SUCCEEDED
                            for admission in state.inferences
                        ),
                        what="the parent to observe the child's exact greeting",
                    )

    if native_execution():
        for text in (_ACTIVATION, _GREETING):
            asked = next(
                payload
                for payload in inference.received_payloads
                if rf":\n{text}" in input_text(payload)
            )
            assert request_text(asked).count(f":\n{text}") == 1
    assert child.status is RunOutcomeStatus.RETURNED, child.error
    assert isinstance(child.output, dict)
    assert child.output["handle_type"] == "ChannelHandle"
    assert child.output["channel_id"] == str(
        parent_context_channel_id(child_context_id, parent_context_id)
    )
    assert child.output["owner_context_id"] == str(child_context_id)
    reply_id = child.output["message_id"]
    assert isinstance(reply_id, str) and reply_id
    (posted,) = (
        message
        for message in child.state.messages
        if message.message_id == MessageId(reply_id)
    )
    assert str(posted.channel_id) == child.output["channel_id"]
    assert posted.sender_endpoint_id == context_endpoint_id(child_context_id)
    expected_parent_messages = [_GREETING]
    if native_execution():
        expected_parent_messages.append(_ACTIVATION)
        activation_id = parent_report["activation_id"]
        assert isinstance(activation_id, str)
        (executed,) = (
            record
            for record in child.state.code_runs
            if record.origin is CodeRunOrigin.INFERENCE
            and record.claim_id is not None
            and any(
                operation.request.name == "communication.channel.send"
                for operation in child.state.operations_of(record.claim_id)
            )
        )
        assert executed.inference_id is not None
        answering = child.state.find_inference(executed.inference_id)
        assert answering is not None
        assert answering.request_message_id == MessageId(activation_id)
        incoming = child.state.find_input(MessageId(activation_id))
        assert incoming is not None
        assert incoming.source_context_id == child_context_id
        assert incoming.source_message_id == MessageId(activation_id)
        assert str(incoming.channel_id) == child.output["channel_id"]
        activation = child.state.message(MessageId(activation_id))
        assert activation.sender_endpoint_id == context_endpoint_id(parent_context_id)
        assert str(activation.channel_id) == child.output["channel_id"]
        expected_messages = {MessageId(activation_id), MessageId(reply_id)}
        for state in (child.state, parent_state):
            assert {
                message.message_id
                for message in state.messages
                if message.channel_id == activation.channel_id
            } == expected_messages
            assert state.work_items == ()
        openings = tuple(
            admission for admission in child.state.inferences if admission != answering
        )
        # As it comes, the opening may have asked its model before the Message.
        assert len(openings) <= (0 if activation_waits else 1)
        for opening in openings:
            assert opening.lifecycle is not None
            assert opening.lifecycle.phase is InferencePhase.SUCCEEDED
            assert child.state.code_runs_of(inference_public_id(opening.origin)) == ()
    assert child.output["parent_messages"] == expected_parent_messages
    assert child.output["operator_channel_id"] != child.output["channel_id"]
    operator_messages = child.output["operator_messages"]
    assert isinstance(operator_messages, list)
    assert "hello from the child Context" not in operator_messages
