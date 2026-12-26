from __future__ import annotations

import inspect

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.plugin.interaction_intent import INTERACTION_REQUEST_HANDLE_TYPES
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ChoiceOption,
    ChooseManyRequest,
    ChooseManyResponse,
    ChooseOneRequest,
    ChooseOneResponse,
    CollectInputRequest,
    CollectInputResponse,
    CollectSecretRequest,
    CollectSecretResponse,
    ConfirmationRequest,
    ConfirmationResponse,
    InputAnswer,
    InputField,
    InteractionIntent,
    InteractionRequest,
    InteractionResponse,
    SecretField,
    SecretReferenceAnswer,
    interaction_answer,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.abi.tool.specification import InteractionEndpointProtocol
from perdura.abi.tool.visible_handles import (
    ChannelHandle,
)
from perdura.primitive.identities import InstanceId
from pydantic import TypeAdapter, ValidationError


@pytest.mark.parametrize("malformation", ("missing_epoch", "null_epoch"))
def test_the_public_approval_codec_requires_its_current_shape(
    malformation: str,
) -> None:
    request = ApprovalRequest(
        intent=InteractionIntent.APPROVAL,
        title="Mount reports",
        permissions=(
            PermissionRequest(
                requirements=(
                    PermissionRequirement(
                        object=FilesystemPermissionObject(
                            instance_id=InstanceId("presentation-instance"),
                            namespace=FilesystemNamespace.HOST,
                            owner_context_id=None,
                            path="/home/alice/reports",
                        ),
                        level=PermissionLevel.READ,
                    ),
                ),
                reason="Read the release report",
            ),
        ),
        goal_epoch=0,
    )
    payload = request.model_dump(mode="json")
    if malformation == "missing_epoch":
        payload.pop("goal_epoch")
    else:
        payload["goal_epoch"] = None

    with pytest.raises(ValidationError) as failure:
        TypeAdapter(InteractionRequest).validate_python(payload)

    assert failure.value.errors()[0]["loc"] == (
        InteractionIntent.APPROVAL.value,
        "goal_epoch",
    )


def test_approval_request_has_a_non_empty_typed_permission_tuple() -> None:
    request = ApprovalRequest(
        goal_epoch=0,
        intent=InteractionIntent.APPROVAL,
        title="Mount reports",
        permissions=(
            PermissionRequest(
                requirements=(
                    PermissionRequirement(
                        object=FilesystemPermissionObject(
                            instance_id=InstanceId("presentation-instance"),
                            namespace=FilesystemNamespace.HOST,
                            owner_context_id=None,
                            path="/home/alice/reports",
                        ),
                        level=PermissionLevel.READ,
                    ),
                ),
                reason="Read the release report",
            ),
        ),
    )

    assert len(request.permissions) == 1
    with pytest.raises(ValidationError):
        ApprovalRequest(
            goal_epoch=0,
            intent=InteractionIntent.APPROVAL,
            title="Nothing to approve",
            permissions=(),
        )


def test_request_and_response_variants_are_closed_discriminated_unions() -> None:
    requests: tuple[InteractionRequest, ...] = (
        ApprovalRequest(
            goal_epoch=0,
            intent=InteractionIntent.APPROVAL,
            title="Approve",
            permissions=(
                PermissionRequest(
                    requirements=(
                        PermissionRequirement(
                            object=FilesystemPermissionObject(
                                instance_id=InstanceId("presentation-instance"),
                                namespace=FilesystemNamespace.HOST,
                                owner_context_id=None,
                                path="/home/alice/reports",
                            ),
                            level=PermissionLevel.READ,
                        ),
                    ),
                    reason="Run it?",
                ),
            ),
        ),
        ConfirmationRequest(
            intent=InteractionIntent.CONFIRMATION,
            title="Confirm",
            body="Continue?",
        ),
        CollectInputRequest(
            intent=InteractionIntent.COLLECT_INPUT,
            title="Input",
            body="Provide values",
            fields=(InputField(key="name", label="Name"),),
        ),
        CollectSecretRequest(
            intent=InteractionIntent.COLLECT_SECRET,
            title="Secret",
            body="Provide credentials",
            fields=(SecretField(key="token", label="Token"),),
        ),
        ChooseOneRequest(
            intent=InteractionIntent.CHOOSE_ONE,
            title="One",
            body="Choose one option",
            question="Pick one",
            options=(
                ChoiceOption(value="a", label="A"),
                ChoiceOption(value="b", label="B"),
            ),
        ),
        ChooseManyRequest(
            intent=InteractionIntent.CHOOSE_MANY,
            title="Many",
            body="Choose multiple options",
            question="Pick several",
            options=(
                ChoiceOption(value="a", label="A"),
                ChoiceOption(value="b", label="B"),
            ),
        ),
    )
    responses: tuple[InteractionResponse, ...] = (
        ApprovalResponse(
            intent=InteractionIntent.APPROVAL,
            decision=ApprovalDecision.APPROVE,
        ),
        ConfirmationResponse(
            intent=InteractionIntent.CONFIRMATION,
            confirmed=True,
        ),
        CollectInputResponse(
            intent=InteractionIntent.COLLECT_INPUT,
            answers=(InputAnswer(field_key="name", value="Ada"),),
        ),
        CollectSecretResponse(
            intent=InteractionIntent.COLLECT_SECRET,
            scope=OwnerScopeKind.CONTEXT,
            answers=(
                SecretReferenceAnswer(
                    field_key="token",
                    secret_name="provider.token",  # pragma: allowlist secret
                    secret_revision="revision-1",  # pragma: allowlist secret
                ),
            ),
        ),
        ChooseOneResponse(
            intent=InteractionIntent.CHOOSE_ONE,
            selected_value="a",
        ),
        ChooseManyResponse(
            intent=InteractionIntent.CHOOSE_MANY,
            selected_values=("a", "b"),
        ),
    )

    request_adapter = TypeAdapter(InteractionRequest)
    response_adapter = TypeAdapter(InteractionResponse)
    assert tuple(
        request_adapter.validate_python(item.model_dump(mode="json")).intent
        for item in requests
    ) == tuple(InteractionIntent)
    assert tuple(
        response_adapter.validate_python(item.model_dump(mode="json")).intent
        for item in responses
    ) == tuple(InteractionIntent)
    for item in requests:
        with pytest.raises(ValidationError):
            request_adapter.validate_python(
                {**item.model_dump(mode="json"), "unexpected": True}
            )
    for item in responses:
        with pytest.raises(ValidationError):
            response_adapter.validate_python(
                {**item.model_dump(mode="json"), "unexpected": True}
            )


def test_each_agent_visible_interaction_method_returns_its_intents_handle() -> None:
    contracts = InteractionEndpointProtocol(receiver="dashboard").methods()

    assert tuple(contract.name for contract in contracts) == (
        "request_approval",
        "request_confirmation",
        "request_input",
        "request_secret",
        "request_choice",
        "request_choices",
    )
    assert [contract.return_handle_type for contract in contracts] == [
        INTERACTION_REQUEST_HANDLE_TYPES[intent] for intent in InteractionIntent
    ]


_CHOICE_ARGUMENTS = ("question", "options", "body")
# The stored request keeps its title beside the question the card asks.
_CHOICE_REQUEST_FIELDS = ("title", "body", "question", "options")
_TEXT = st.text(max_size=12)
_SELECTION = st.text(min_size=1, max_size=6)


def test_a_choice_takes_its_question_and_options_and_nothing_else() -> None:
    for handle in (ChannelHandle,):
        for method in (handle.request_choice, handle.request_choices):
            parameters = inspect.signature(method.__call__).parameters
            assert tuple(parameters) == ("self", *_CHOICE_ARGUMENTS)
    for request_model in (ChooseOneRequest, ChooseManyRequest):
        assert set(request_model.model_fields) == {"intent", *_CHOICE_REQUEST_FIELDS}


@given(st.one_of(st.none(), _SELECTION), _TEXT)
def test_a_choose_one_answer_is_a_selection_or_text(
    selected: str | None, text: str
) -> None:
    payload = {"intent": "choose_one", "selected_value": selected, "custom_text": text}
    answered = selected is not None or text.strip() != ""
    if not answered:
        with pytest.raises(ValidationError):
            ChooseOneResponse.model_validate(payload)
        return
    response = ChooseOneResponse.model_validate(payload)
    assert response.selected_value == selected
    assert response.custom_text == text.strip()
    assert interaction_answer(response_message_id="reply", response=response) == {
        "status": "answered",
        "message_id": "reply",
        "value": selected,
        "other_text": text.strip(),
    }


@given(st.lists(_SELECTION, max_size=4, unique=True), _TEXT)
def test_a_choose_many_answer_is_a_selection_or_text(
    selected: list[str], text: str
) -> None:
    payload = {
        "intent": "choose_many",
        "selected_values": selected,
        "custom_text": text,
    }
    answered = bool(selected) or text.strip() != ""
    if not answered:
        with pytest.raises(ValidationError):
            ChooseManyResponse.model_validate(payload)
        return
    response = ChooseManyResponse.model_validate(payload)
    assert interaction_answer(response_message_id="reply", response=response) == {
        "status": "answered",
        "message_id": "reply",
        "values": selected,
        "other_text": text.strip(),
    }


def test_an_empty_string_is_not_a_way_to_select_nothing() -> None:
    with pytest.raises(ValidationError):
        ChooseOneResponse.model_validate(
            {"intent": "choose_one", "selected_value": "", "custom_text": "Oat milk"}
        )
    with pytest.raises(ValidationError):
        ChooseManyResponse.model_validate(
            {
                "intent": "choose_many",
                "selected_values": ["tea", "tea"],
                "custom_text": "Oat milk",
            }
        )


def test_an_answer_recorded_with_a_selection_and_no_text_field_still_decodes() -> None:
    one = ChooseOneResponse.model_validate(
        {"intent": "choose_one", "selected_value": "tea"}
    )
    many = ChooseManyResponse.model_validate(
        {"intent": "choose_many", "selected_values": ["tea", "coffee"]}
    )

    assert (one.selected_value, one.custom_text) == ("tea", "")
    assert (many.selected_values, many.custom_text) == (("tea", "coffee"), "")


def test_omitted_confirmation_label_is_canonical_null() -> None:
    request = ConfirmationRequest(
        intent=InteractionIntent.CONFIRMATION, title="Confirm", body="Continue?"
    )
    assert request.cancel_label is None
    assert request.model_dump(mode="json")["cancel_label"] is None


@pytest.mark.parametrize("label", [None, "Cancel", "", "Keep working", "  Cancel  "])
def test_current_confirmation_reader_preserves_cancel_label(label: str | None) -> None:
    request = ConfirmationRequest(
        intent=InteractionIntent.CONFIRMATION,
        title="Confirm",
        body="Continue?",
        cancel_label=label,
    )
    decoded = TypeAdapter(InteractionRequest).validate_json(request.model_dump_json())
    assert isinstance(decoded, ConfirmationRequest)
    assert decoded.cancel_label == label


@pytest.mark.parametrize("label", [False, 1, [], {}])
def test_confirmation_reader_rejects_non_string_cancel_label(label: object) -> None:
    with pytest.raises(ValidationError):
        ConfirmationRequest.model_validate(
            {
                "intent": "confirmation",
                "title": "Confirm",
                "body": "Continue?",
                "cancel_label": label,
            }
        )


def test_confirmation_tool_keeps_its_existing_parameters() -> None:
    for handle in (ChannelHandle,):
        parameters = inspect.signature(handle.request_confirmation.__call__).parameters
        assert tuple(parameters) == ("self", "question", "body", "comment_placeholder")
        assert parameters["comment_placeholder"].default == ""
