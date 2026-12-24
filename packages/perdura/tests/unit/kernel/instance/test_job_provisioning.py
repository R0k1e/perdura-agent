"""Native Context provisioning replaces the retired fixed Job index."""

from __future__ import annotations

import pytest
from helpers.context_execution import responsible_descriptor
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningIntent,
    acknowledge_context_ready,
    admit_context_intent,
)
from perdura.kernel.instance.context_provisioning_definitions import (
    CONTEXT_PROVISIONING,
    PROVISION_CONTEXT,
    ProvisionContext,
)
from perdura.kernel.instance.definition_core import core_command_definitions
from perdura.kernel.instance.definitions import instance_message_definitions
from perdura.kernel.instance.settings_models import InstanceSettingsState
from perdura.kernel.instance.transitions import apply_instance_fact
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
)
from pydantic import ValidationError


def _root_intent(
    *,
    context_id: ContextId | None = None,
    operation_id: OperationId | None = None,
    goal: str = "Coordinate work",
) -> ContextProvisioningIntent:
    context_id = context_id or ContextId("personal")
    return ContextProvisioningIntent(
        context_id=context_id,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        operation_id=operation_id or OperationId("root-op"),
        title="Personal",
        instructions=goal,
        initial_responsible=responsible_descriptor(context_id),
        initial_declarations=ContextDeclarations(),
        parent_endpoint=None,
    )


def _definitions():
    return {str(item.name): item for item in core_command_definitions()}


def test_provisioning_commits_one_context_intent_before_store_readiness() -> None:
    state = InstanceState(settings=InstanceSettingsState())
    intent = _root_intent()
    command = ProvisionContext(
        intent=intent,
        message_id=MessageId("root-intent"),
        occurred_at=OccurredAt(1.0),
    )
    definition = _definitions()[str(PROVISION_CONTEXT)]

    assert definition.input_model is ProvisionContext
    assert definition.emitted_message_names == (CONTEXT_PROVISIONING,)
    (fact,) = definition.decision(command, state)

    assert fact.meta.id == command.message_id
    assert fact.meta.name == CONTEXT_PROVISIONING
    assert fact.meta.at == command.occurred_at
    assert fact.data == intent
    {str(item.name): item for item in instance_message_definitions()}
    provisioned = apply_instance_fact(state, fact)
    assert provisioned.contexts.personal_context_id == intent.context_id
    entry = provisioned.contexts.entries[0]
    assert entry.intent == intent
    assert entry.phase.value == "intent"
    assert entry.opened_message_id is None


def test_context_goal_is_required_but_may_be_empty() -> None:
    intent = _root_intent(goal="")

    directory = admit_context_intent(
        ContextDirectory(), intent, MessageId("empty-goal-intent")
    )

    assert directory.entries[0].intent.instructions == ""
    with pytest.raises(ValidationError):
        ContextProvisioningIntent.model_validate(
            intent.model_dump(exclude={"instructions"})
        )


@given(st.lists(st.integers(min_value=0, max_value=5), max_size=12))
def test_no_provisioning_sequence_records_a_second_personal_root(
    context_numbers: list[int],
) -> None:
    directory = ContextDirectory()
    first_root: ContextId | None = None
    for index, number in enumerate(context_numbers):
        intent = _root_intent(
            context_id=ContextId(f"context-{number}"),
            operation_id=OperationId(f"root-op-{index}"),
        )
        try:
            directory = admit_context_intent(
                directory, intent, MessageId(f"root-intent-{index}")
            )
        except ValueError:
            pass
        if first_root is None:
            first_root = directory.personal_context_id

    assert directory.personal_context_id == first_root
    assert (
        sum(entry.intent.parent_context_id is None for entry in directory.entries) <= 1
    )


def test_a_context_identity_cannot_be_reused_by_another_operation() -> None:
    root = _root_intent()
    directory = admit_context_intent(ContextDirectory(), root, MessageId("root-intent"))
    directory = acknowledge_context_ready(
        directory,
        root.context_id,
        MessageId("root-intent"),
        MessageId("root-opened"),
    )
    child_id = ContextId("child")
    child = ContextProvisioningIntent(
        context_id=child_id,
        parent_context_id=root.context_id,
        layer=AgentRole.WORKSPACE,
        operation_id=OperationId("child-op"),
        title="Child",
        instructions="Research",
        initial_responsible=responsible_descriptor(child_id),
        initial_declarations=ContextDeclarations(),
        parent_endpoint=responsible_descriptor(root.context_id),
    )
    directory = admit_context_intent(directory, child, MessageId("child-intent"))
    conflicting = child.model_copy(
        update={"operation_id": OperationId("another-child-op")}
    )

    with pytest.raises(ValueError, match="identity already belongs"):
        admit_context_intent(directory, conflicting, MessageId("another-child-intent"))


def test_provisioning_refuses_a_whitespace_goal() -> None:
    intent = _root_intent(goal=" ")
    with pytest.raises(ValueError, match="instructions"):
        _definitions()[str(PROVISION_CONTEXT)].decision(
            ProvisionContext(
                intent=intent,
                message_id=MessageId("blank-goal"),
                occurred_at=OccurredAt(1),
            ),
            InstanceState(settings=InstanceSettingsState()),
        )
