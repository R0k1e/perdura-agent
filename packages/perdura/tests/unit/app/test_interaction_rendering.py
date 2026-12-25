from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.plugin.interaction import (
    ApprovalInteraction,
    ApprovalKind,
    FormFieldKind,
    FormInteraction,
    FormKind,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalRequest,
    ChoiceOption,
    ChooseManyRequest,
    ChooseOneRequest,
    CollectInputRequest,
    CollectSecretRequest,
    ConfirmationRequest,
    InputField,
    InteractionIntent,
    SecretField,
)
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.app.interaction_rendering import render_interaction_request
from perdura.primitive.identities import InstanceId
from pydantic import ValidationError


def test_approval_and_confirmation_project_to_closed_approval_rendering() -> None:
    approval = render_interaction_request(
        ApprovalRequest(
            goal_epoch=0,
            intent=InteractionIntent.APPROVAL,
            title="Approve access",
            permissions=(
                PermissionRequest(
                    requirements=(
                        PermissionRequirement(
                            object=FilesystemPermissionObject(
                                instance_id=InstanceId("presentation-instance"),
                                namespace=FilesystemNamespace.HOST,
                                owner_context_id=None,
                                path="/home/alice/project",
                            ),
                            level=PermissionLevel.READ,
                        ),
                    ),
                    reason="Read project files",
                ),
            ),
        )
    )
    confirmation = render_interaction_request(
        ConfirmationRequest(
            intent=InteractionIntent.CONFIRMATION,
            title="Confirm action",
            body="Continue?",
        )
    )

    assert isinstance(approval, ApprovalInteraction)
    assert approval.approval_kind is ApprovalKind.APPROVAL
    (permission,) = approval.permissions
    (requirement,) = permission.requirements
    assert requirement.level is PermissionLevel.READ
    assert isinstance(requirement.object, FilesystemPermissionObject)
    assert requirement.object.path == "/home/alice/project"
    assert permission.reason == "Read project files"
    assert isinstance(confirmation, ApprovalInteraction)
    assert confirmation.approval_kind is ApprovalKind.CONFIRMATION
    assert confirmation.permissions == ()
    assert confirmation.allow_always is False


def test_input_and_secret_requests_project_field_semantics() -> None:
    input_rendering = render_interaction_request(
        CollectInputRequest(
            intent=InteractionIntent.COLLECT_INPUT,
            title="Input",
            body="Provide a value",
            fields=(InputField(key="name", label="Name"),),
        )
    )
    secret_rendering = render_interaction_request(
        CollectSecretRequest(
            intent=InteractionIntent.COLLECT_SECRET,
            title="Secret",
            body="Provide a reference",
            fields=(SecretField(key="token", label="Token"),),
        )
    )

    assert isinstance(input_rendering, FormInteraction)
    assert input_rendering.form_kind is FormKind.INPUT
    assert input_rendering.fields[0].masked is False
    assert isinstance(secret_rendering, FormInteraction)
    assert secret_rendering.form_kind is FormKind.SECRET
    assert secret_rendering.fields[0].masked is True


def test_input_default_projects_to_provider_value_and_placeholder_is_rejected() -> None:
    rendering = render_interaction_request(
        CollectInputRequest(
            intent=InteractionIntent.COLLECT_INPUT,
            title="Input",
            body="Provide a value",
            fields=(
                InputField(key="timezone", label="Timezone", default="Asia/Shanghai"),
            ),
        )
    )

    assert isinstance(rendering, FormInteraction)
    assert rendering.fields[0].default == "Asia/Shanghai"
    with pytest.raises(ValidationError):
        InputField.model_validate(
            {
                "key": "timezone",
                "label": "Timezone",
                "placeholder": "Asia/Shanghai",
            }
        )


def test_choose_many_projects_multi_select_semantics() -> None:
    rendering = render_interaction_request(
        ChooseManyRequest(
            intent=InteractionIntent.CHOOSE_MANY,
            title="Choose",
            body="Select targets",
            question="Targets",
            options=(
                ChoiceOption(value="one", label="One"),
                ChoiceOption(value="two", label="Two"),
            ),
        )
    )

    assert isinstance(rendering, FormInteraction)
    assert rendering.form_kind is FormKind.CHOOSE_MANY
    assert rendering.fields[0].field_kind is FormFieldKind.MULTI_SELECT
    assert [option.value for option in rendering.fields[0].options] == [
        "one",
        "two",
    ]


@given(
    st.lists(
        st.text(min_size=1, max_size=20),
        min_size=2,
        max_size=6,
    )
)
def test_choose_one_projection_preserves_every_option_value(values: list[str]) -> None:
    request = ChooseOneRequest(
        intent=InteractionIntent.CHOOSE_ONE,
        title="Choose",
        body="Choose one",
        question="Option",
        options=tuple(
            ChoiceOption(value=value, label=f"Option {index}")
            for index, value in enumerate(values)
        ),
    )

    rendering = render_interaction_request(request)

    assert isinstance(rendering, FormInteraction)
    assert rendering.form_kind is FormKind.CHOOSE_ONE
    assert [option.value for option in rendering.options] == values


@pytest.mark.parametrize("label", [None, "Cancel", "Keep working"])
@pytest.mark.parametrize(
    ("body", "shown"),
    [("The wall turns blue.", "Paint it?\nThe wall turns blue."), ("", "Paint it?")],
)
def test_a_channel_confirmation_states_its_question_and_takes_yes_or_no(
    label: str | None, body: str, shown: str
) -> None:
    rendered = render_interaction_request(
        ConfirmationRequest(
            intent=InteractionIntent.CONFIRMATION,
            title="Paint it?",
            body=body,
            cancel_label=label,
        )
    )
    assert isinstance(rendered, ApprovalInteraction)
    assert rendered.body == shown
    assert (rendered.approve_label, rendered.deny_label) == ("Yes", "No")
