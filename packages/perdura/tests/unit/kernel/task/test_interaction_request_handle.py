from __future__ import annotations

import cloudpickle
import pytest
from perdura.abi.plugin.interaction_intent import INTERACTION_REQUEST_HANDLE_TYPES
from perdura.abi.plugin.interaction_protocol import InteractionIntent
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.abi.tool.async_result import InteractionDeliveryFailed
from perdura.abi.tool.visible_handles import (
    ApprovalRequestHandle,
    ChannelHandle,
    ChooseManyRequestHandle,
    ChooseOneRequestHandle,
    InputRequestHandle,
    interaction_request_handle_classes,
    interaction_result_shape_docs,
)
from perdura.primitive.identities import ContextId, RunId


class _SyscallContext:
    def __init__(self, results: list[object]) -> None:
        self.context_id = ContextId("context-1")
        self.run_id = RunId("run-1")
        self.results = results
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def sys_call(self, operation: str, arguments: dict[str, object]) -> object:
        self.calls.append((operation, arguments))
        return self.results.pop(0)


@pytest.mark.anyio
async def test_create_returns_message_identity_handle_after_one_syscall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _SyscallContext(
        [
            {
                "request_message_id": "message-request-1",
                "interaction_intent": "collect_input",
            }
        ]
    )
    monkeypatch.setattr(
        "perdura.abi.tool.visible_handles.get_sandbox_ctx", lambda: context
    )
    handle = ChannelHandle(
        person_present=True, channel_id="channel-1", owner_context_id=context.context_id
    )

    request = await handle.request_input(
        question="Profile",
        body="Provide values",
        fields=[{"key": "name", "label": "Name"}],
    ).handle()

    assert request == InputRequestHandle(
        message_id="message-request-1",
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("unconfirmed", "said"),
    [
        ({}, "provider delivery failed"),
        ({"possibly_delivered": True}, "may or may not have arrived"),
    ],
)
async def test_terminal_delivery_failure_does_not_remain_pending(
    monkeypatch: pytest.MonkeyPatch, unconfirmed: dict[str, bool], said: str
) -> None:
    context = _SyscallContext(
        [
            {
                "state": "delivery_failed",
                "request_message_id": "message-request-failed",
                "delivery_id": "delivery-1",
                "provider_message_id": "",
                "error": {
                    "category": "unsupported_capability",
                    "detail": "custom input unsupported",
                    **unconfirmed,
                },
            }
        ]
    )
    monkeypatch.setattr(
        "perdura.abi.tool.visible_handles.get_sandbox_ctx", lambda: context
    )
    request = ChooseOneRequestHandle(
        message_id="message-request-failed",
    )

    with pytest.raises(InteractionDeliveryFailed, match=f"{said}.*delivery-1"):
        await request


@pytest.mark.anyio
async def test_answered_await_and_state_are_read_only_message_queries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer = {
        "status": "answered",
        "message_id": "message-response-3",
        "decision": "approve",
        "comment": "reviewed",
    }
    context = _SyscallContext(
        [
            answer,
            answer,
            {
                "state": "answered",
                "request_message_id": "message-request-3",
            },
        ]
    )
    monkeypatch.setattr(
        "perdura.abi.tool.visible_handles.get_sandbox_ctx", lambda: context
    )
    request = ApprovalRequestHandle(
        message_id="message-request-3",
    )

    first = await request
    second = await request
    state = await request.state()

    assert first == answer
    with pytest.raises(AttributeError):
        _ = first.decision
    assert second == answer
    assert {key: value for key, value in state.items() if value is not None} == {
        "state": "answered",
        "message_id": "message-request-3",
        "delivery_id": "",
        "provider_message_id": "",
    }
    assert [operation for operation, _arguments in context.calls] == [
        "communication.interaction_get",
        "communication.interaction_get",
        "communication.interaction_state",
    ]


def test_interaction_handle_round_trips_as_a_typed_descriptor() -> None:
    request = ChooseManyRequestHandle(
        message_id="message-request-4",
    )

    restored_payload = cloudpickle.loads(cloudpickle.dumps(request.model_dump()))
    restored = ChooseManyRequestHandle.model_validate(restored_payload)

    assert restored == request
    assert not hasattr(restored, "channel_id")
    assert not hasattr(restored, "request_id")


_CREATE_METHOD_INTENTS = {
    "request_approval": InteractionIntent.APPROVAL,
    "request_confirmation": InteractionIntent.CONFIRMATION,
    "request_input": InteractionIntent.COLLECT_INPUT,
    "request_secret": InteractionIntent.COLLECT_SECRET,
    "request_choice": InteractionIntent.CHOOSE_ONE,
    "request_choices": InteractionIntent.CHOOSE_MANY,
}


def test_each_create_contract_returns_the_handle_type_of_its_intent() -> None:
    returned = {
        contract.name: contract.return_handle_type
        for contract in ChannelHandle.contract.methods
        if contract.name in _CREATE_METHOD_INTENTS
    }

    assert returned == {
        name: INTERACTION_REQUEST_HANDLE_TYPES[intent]
        for name, intent in _CREATE_METHOD_INTENTS.items()
    }


def test_each_request_handle_names_only_its_intents_result_shape() -> None:
    shape_by_intent = dict(
        zip(
            InteractionIntent,
            (shape.name for shape in interaction_result_shape_docs()),
            strict=True,
        )
    )
    named = {
        handle_class.interaction_intent: {
            shape
            for shape in shape_by_intent.values()
            if f"returns {shape} " in handle_class.contract.description
        }
        for handle_class in interaction_request_handle_classes()
    }

    assert named == {intent: {shape} for intent, shape in shape_by_intent.items()}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("intent", "terminal_result", "expected"),
    [
        (
            InteractionIntent.APPROVAL,
            {"status": "answered", "decision": "approve"},
            {"status": "answered", "decision": "approve"},
        ),
        (
            InteractionIntent.CONFIRMATION,
            {"status": "answered", "confirmed": True},
            {"status": "answered", "confirmed": True},
        ),
        (
            InteractionIntent.COLLECT_INPUT,
            {"status": "answered", "values": {"name": "Ada"}},
            {"status": "answered", "values": {"name": "Ada"}},
        ),
        (
            InteractionIntent.COLLECT_SECRET,
            {
                "status": "answered",
                "secret_refs": {
                    "token": {
                        "kind": "opaque_secret_ref",
                        "name": "token",
                    }
                },
            },
            {
                "status": "answered",
                "secret_refs": {"token": OpaqueSecretRef(name="token")},
            },
        ),
        (
            InteractionIntent.CHOOSE_ONE,
            {"status": "answered", "value": "a"},
            {"status": "answered", "value": "a"},
        ),
        (
            InteractionIntent.CHOOSE_MANY,
            {"status": "answered", "values": ["a", "b"]},
            {"status": "answered", "values": ["a", "b"]},
        ),
    ],
)
async def test_await_validates_the_exact_terminal_result_for_each_intent(
    monkeypatch: pytest.MonkeyPatch,
    intent: InteractionIntent,
    terminal_result: dict[str, object],
    expected: dict[str, object],
) -> None:
    context = _SyscallContext([terminal_result])
    monkeypatch.setattr(
        "perdura.abi.tool.visible_handles.get_sandbox_ctx", lambda: context
    )
    (request_class,) = (
        handle_class
        for handle_class in interaction_request_handle_classes()
        if handle_class.interaction_intent is intent
    )
    request = request_class(message_id="message-request")

    result = await request
    assert isinstance(result, dict)
    assert {
        key: value for key, value in result.items() if value is not None
    } == expected
