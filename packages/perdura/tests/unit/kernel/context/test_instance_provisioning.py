"""Instance provisioning records identity without copying mutable Context state."""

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
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
    acknowledge_context_ready,
    admit_context_intent,
    deletion_subtree,
    mark_contexts_deleted,
    mark_contexts_deleting,
)
from perdura.kernel.instance.context_provisioning_definitions import (
    ACKNOWLEDGE_CONTEXT,
    CONTEXT_READY,
    AcknowledgeContext,
    ContextReadyAcknowledged,
    ProvisionContext,
)
from perdura.kernel.instance.definition_core import core_command_definitions
from perdura.kernel.instance.definitions import instance_message_definitions
from perdura.kernel.instance.settings_models import InstanceSettingsState
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.primitive.hash import sha256_hex
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
)
from perdura.primitive.object_identity import (
    ObjectKind,
    is_short_object_id,
    short_id_from_digest,
)
from pydantic import ValidationError

_SAFE_IDENTITY = st.from_regex(r"[A-Za-z0-9][A-Za-z0-9._-]{0,30}", fullmatch=True)


def root_intent() -> ContextProvisioningIntent:
    return ContextProvisioningIntent(
        initial_responsible=responsible_descriptor(ContextId("personal")),
        initial_declarations=ContextDeclarations(),
        parent_endpoint=None,
        context_id=ContextId("personal"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        operation_id=OperationId("provision-root"),
        title="Personal",
        instructions="Coordinate work",
    )


def test_root_is_an_ordinary_context_identity_and_not_implicitly_ready() -> None:
    directory = admit_context_intent(
        ContextDirectory(), root_intent(), MessageId("root-intent")
    )
    assert directory.personal_context_id == ContextId("personal")
    assert directory.entries[0].phase is ContextProvisioningPhase.INTENT
    ready = acknowledge_context_ready(
        directory,
        ContextId("personal"),
        MessageId("root-intent"),
        MessageId("root-opened"),
    )
    assert ready.entries[0].phase is ContextProvisioningPhase.READY
    assert ready.entries[0].opened_message_id == MessageId("root-opened")
    assert (
        acknowledge_context_ready(
            ready,
            ContextId("personal"),
            MessageId("root-intent"),
            MessageId("root-opened"),
        )
        == ready
    )
    with pytest.raises(ValueError, match="another opened Message"):
        acknowledge_context_ready(
            ready,
            ContextId("personal"),
            MessageId("root-intent"),
            MessageId("another-opened"),
        )


def test_provision_retry_keeps_identity_but_changed_input_conflicts() -> None:
    intent = root_intent()
    directory = admit_context_intent(
        ContextDirectory(), intent, MessageId("root-intent")
    )
    assert (
        admit_context_intent(directory, intent, MessageId("retry-envelope"))
        == directory
    )
    with pytest.raises(ValueError):
        admit_context_intent(
            directory,
            intent.model_copy(update={"instructions": "Changed"}),
            MessageId("another"),
        )


def test_child_requires_an_acknowledged_parent_and_never_name_merges() -> None:
    root = root_intent()
    directory = admit_context_intent(ContextDirectory(), root, MessageId("root-intent"))
    child = ContextProvisioningIntent(
        initial_responsible=responsible_descriptor(ContextId("child")),
        initial_declarations=ContextDeclarations(),
        parent_endpoint=responsible_descriptor(root.context_id),
        context_id=ContextId("child"),
        parent_context_id=root.context_id,
        layer=AgentRole.WORKSPACE,
        operation_id=OperationId("child-op"),
        title="Same name",
        instructions="First",
    )
    with pytest.raises(ValueError):
        admit_context_intent(directory, child, MessageId("child-intent"))
    directory = acknowledge_context_ready(
        directory, root.context_id, MessageId("root-intent"), MessageId("root-opened")
    )
    directory = admit_context_intent(directory, child, MessageId("child-intent"))
    second = child.model_copy(
        update={
            "context_id": ContextId("second"),
            "initial_responsible": responsible_descriptor(ContextId("second")),
            "operation_id": OperationId("second-op"),
        }
    )
    directory = admit_context_intent(directory, second, MessageId("second-intent"))
    assert tuple(entry.intent.context_id for entry in directory.entries) == (
        root.context_id,
        child.context_id,
        second.context_id,
    )


def test_only_a_workspace_of_personal_records_an_existing_folder() -> None:
    root = root_intent()
    directory = acknowledge_context_ready(
        admit_context_intent(ContextDirectory(), root, MessageId("root-intent")),
        root.context_id,
        MessageId("root-intent"),
        MessageId("root-opened"),
    )
    folder = "/projects/site"
    workspace = ContextProvisioningIntent(
        initial_responsible=responsible_descriptor(ContextId("workspace")),
        initial_declarations=ContextDeclarations(),
        parent_endpoint=responsible_descriptor(root.context_id),
        context_id=ContextId("workspace"),
        parent_context_id=root.context_id,
        layer=AgentRole.WORKSPACE,
        operation_id=OperationId("workspace-op"),
        instructions="Work in place",
        workspace_folder=folder,
    )
    directory = acknowledge_context_ready(
        admit_context_intent(directory, workspace, MessageId("workspace-intent")),
        workspace.context_id,
        MessageId("workspace-intent"),
        MessageId("workspace-opened"),
    )
    recorded = directory.entry(workspace.context_id)
    assert recorded is not None
    assert recorded.intent.workspace_folder == folder
    nested = workspace.model_copy(
        update={
            "context_id": ContextId("nested"),
            "initial_responsible": responsible_descriptor(ContextId("nested")),
            "parent_endpoint": responsible_descriptor(workspace.context_id),
            "parent_context_id": workspace.context_id,
            "operation_id": OperationId("nested-op"),
        }
    )
    with pytest.raises(ValueError):
        admit_context_intent(directory, nested, MessageId("nested-intent"))
    with pytest.raises(ValidationError):
        ContextProvisioningIntent.model_validate(
            {**root_intent().model_dump(), "workspace_folder": folder}
        )
    with pytest.raises(ValidationError):
        ContextProvisioningIntent.model_validate(
            {**workspace.model_dump(), "workspace_folder": "relative"}
        )


def test_store_acknowledgement_cannot_name_another_intent() -> None:
    directory = admit_context_intent(
        ContextDirectory(), root_intent(), MessageId("root-intent")
    )
    with pytest.raises(ValueError):
        acknowledge_context_ready(
            directory, ContextId("personal"), MessageId("foreign"), MessageId("opened")
        )
    with pytest.raises(LookupError):
        acknowledge_context_ready(
            directory,
            ContextId("missing"),
            MessageId("root-intent"),
            MessageId("opened"),
        )


def test_a_second_parentless_context_cannot_replace_the_personal_root() -> None:
    directory = admit_context_intent(
        ContextDirectory(), root_intent(), MessageId("root-intent")
    )
    another = root_intent().model_copy(
        update={
            "context_id": ContextId("another"),
            "operation_id": OperationId("another-op"),
        }
    )
    with pytest.raises(ValueError):
        admit_context_intent(directory, another, MessageId("another-intent"))


def test_instance_registry_commits_intent_and_readiness_through_one_catalog() -> None:
    state = InstanceState(settings=InstanceSettingsState())
    definitions = {
        str(definition.name): definition for definition in core_command_definitions()
    }
    messages = {
        str(definition.name): definition
        for definition in instance_message_definitions()
    }
    command = ProvisionContext(
        intent=root_intent(), message_id=MessageId("intent"), occurred_at=OccurredAt(1)
    )
    (fact,) = definitions["instance.provision_context"].decision(command, state)
    state = messages[str(fact.meta.name)].reducer(state, fact)
    assert isinstance(state, InstanceState)
    assert state.contexts.entries[0].provisioning_message_id == fact.meta.id
    ack = AcknowledgeContext(
        context_id=root_intent().context_id,
        provisioning_message_id=fact.meta.id,
        opened_message_id=MessageId("opened"),
        message_id=MessageId("ack"),
        occurred_at=OccurredAt(2),
    )
    (acknowledged,) = definitions["instance.acknowledge_context"].decision(ack, state)
    assert acknowledged.meta.id == ack.message_id
    assert acknowledged.meta.at == ack.occurred_at
    assert acknowledged.meta.name == CONTEXT_READY
    assert acknowledged.meta.caused_by is None
    assert acknowledged.meta.reply_to is None
    assert acknowledged.data == ContextReadyAcknowledged(
        context_id=ack.context_id,
        provisioning_message_id=ack.provisioning_message_id,
        opened_message_id=ack.opened_message_id,
    )
    state = messages[str(acknowledged.meta.name)].reducer(state, acknowledged)
    assert isinstance(state, InstanceState)
    assert state.contexts.entries[0].phase is ContextProvisioningPhase.READY
    with pytest.raises(ValueError, match="committed acknowledgement"):
        definitions[str(ACKNOWLEDGE_CONTEXT)].decision(ack, state)
    with pytest.raises(ValueError, match="expected exact model type"):
        messages[str(CONTEXT_READY)].reducer(state, fact)


@pytest.mark.parametrize(
    "field", ("context_id", "provisioning_message_id", "opened_message_id")
)
def test_acknowledgement_fingerprint_retains_each_identity_and_ignores_envelope(
    field: str,
) -> None:
    registry = CommandDefinitionRegistry()
    for definition in core_command_definitions():
        registry.register(definition)
    registry.close()
    acknowledgement = AcknowledgeContext(
        context_id=ContextId("personal"),
        provisioning_message_id=MessageId("intent"),
        opened_message_id=MessageId("opened"),
        message_id=MessageId("acknowledgement"),
        occurred_at=OccurredAt(2),
    )
    command = Command(
        command_id=CommandId("acknowledge"),
        name=ACKNOWLEDGE_CONTEXT,
        data=acknowledgement,
    )
    changed = AcknowledgeContext.model_validate(
        {**acknowledgement.model_dump(mode="python"), field: "different"}
    )
    assert registry.fingerprint(command) != registry.fingerprint(
        command.model_copy(update={"data": changed})
    )
    retry = acknowledgement.model_copy(
        update={"message_id": MessageId("retry"), "occurred_at": OccurredAt(99)}
    )
    assert registry.fingerprint(command) == registry.fingerprint(
        command.model_copy(update={"data": retry})
    )


@pytest.mark.parametrize("field", ("context_id", "provisioning_message_id"))
def test_readiness_decision_refuses_unknown_or_foreign_intent_without_mutation(
    field: str,
) -> None:
    directory = admit_context_intent(
        ContextDirectory(), root_intent(), MessageId("intent")
    )
    state = InstanceState(settings=InstanceSettingsState(), contexts=directory)
    command = AcknowledgeContext.model_validate(
        {
            "context_id": "personal",
            "provisioning_message_id": "intent",
            "opened_message_id": "opened",
            "message_id": "acknowledgement",
            "occurred_at": 2,
            field: "unknown",
        }
    )
    definition = next(
        item for item in core_command_definitions() if item.name == ACKNOWLEDGE_CONTEXT
    )
    expected_error = LookupError if field == "context_id" else ValueError
    with pytest.raises(expected_error):
        definition.decision(command, state)
    assert state.contexts == directory
    assert state.contexts.entries[0].phase is ContextProvisioningPhase.INTENT


@pytest.mark.parametrize(
    "missing", ("provisioning_message_id", "opened_message_id", "message_id")
)
def test_readiness_requires_each_receipt_identity(missing: str) -> None:
    supplied = {
        "context_id": "personal",
        "provisioning_message_id": "intent",
        "opened_message_id": "opened",
        "message_id": "acknowledgement",
        "occurred_at": 2,
    }
    supplied.pop(missing)
    with pytest.raises(ValidationError):
        AcknowledgeContext.model_validate(supplied)


def test_readiness_command_is_closed_and_frozen() -> None:
    command = AcknowledgeContext(
        context_id=ContextId("personal"),
        provisioning_message_id=MessageId("intent"),
        opened_message_id=MessageId("opened"),
        message_id=MessageId("acknowledgement"),
        occurred_at=OccurredAt(2),
    )
    with pytest.raises(ValidationError):
        AcknowledgeContext.model_validate(
            {**command.model_dump(mode="python"), "unexpected": "value"}
        )
    with pytest.raises(ValidationError):
        command.__setattr__("context_id", ContextId("another"))


@given(context_identity=_SAFE_IDENTITY, opened_identity=_SAFE_IDENTITY)
def test_acknowledgement_preserves_every_entry_and_changes_only_readiness_evidence(
    context_identity: str,
    opened_identity: str,
) -> None:
    root = root_intent()
    directory = admit_context_intent(ContextDirectory(), root, MessageId("root"))
    directory = acknowledge_context_ready(
        directory, root.context_id, MessageId("root"), MessageId("root-opened")
    )
    context_id = ContextId(f"child:{context_identity}")
    for owner in (context_id, ContextId("sibling")):
        child = ContextProvisioningIntent(
            context_id=owner,
            parent_context_id=root.context_id,
            layer=AgentRole.WORKSPACE,
            operation_id=OperationId(f"provision:{owner}"),
            title="Work",
            instructions="Retain metadata",
            initial_responsible=responsible_descriptor(owner),
            initial_declarations=ContextDeclarations(),
            parent_endpoint=root.initial_responsible,
        )
        directory = admit_context_intent(directory, child, MessageId(f"intent:{owner}"))
    opened_id = MessageId(f"opened:{opened_identity}")
    acknowledged = acknowledge_context_ready(
        directory, context_id, MessageId(f"intent:{context_id}"), opened_id
    )
    assert acknowledged.personal_context_id == directory.personal_context_id
    assert tuple(entry.intent for entry in acknowledged.entries) == tuple(
        entry.intent for entry in directory.entries
    )
    assert len(acknowledged.entries) == len(directory.entries)
    for before, after in zip(directory.entries, acknowledged.entries, strict=True):
        if before.intent.context_id == context_id:
            assert after == before.model_copy(
                update={
                    "phase": ContextProvisioningPhase.READY,
                    "opened_message_id": opened_id,
                }
            )
        else:
            assert after == before


def test_recovered_directory_refuses_cycles_without_a_path_to_its_root() -> None:
    root = admit_context_intent(ContextDirectory(), root_intent(), MessageId("root"))

    def entry(owner: str, parent: str) -> ContextDirectoryEntry:
        return ContextDirectoryEntry(
            intent=ContextProvisioningIntent(
                initial_responsible=responsible_descriptor(ContextId(owner)),
                initial_declarations=ContextDeclarations(),
                parent_endpoint=responsible_descriptor(ContextId(parent)),
                context_id=ContextId(owner),
                parent_context_id=ContextId(parent),
                layer=AgentRole.WORKSPACE,
                operation_id=OperationId(owner),
                title=owner,
                instructions="",
            ),
            provisioning_message_id=MessageId(owner),
        )

    with pytest.raises(ValueError, match="parent"):
        ContextDirectory(
            personal_context_id=root.personal_context_id,
            entries=(*root.entries, entry("a", "b"), entry("b", "a")),
        )


def _child(
    context_id: str, parent: ContextId, layer: AgentRole = AgentRole.WORKSPACE
) -> ContextProvisioningIntent:
    return ContextProvisioningIntent(
        initial_responsible=responsible_descriptor(ContextId(context_id)),
        initial_declarations=ContextDeclarations(),
        parent_endpoint=responsible_descriptor(parent),
        context_id=ContextId(context_id),
        parent_context_id=parent,
        layer=layer,
        operation_id=OperationId(f"{context_id}-op"),
        title=f"Child {context_id}",
        instructions=f"Goal of {context_id}",
    )


def _ready_tree() -> ContextDirectory:
    """personal -> a -> (b, c), and a sibling s of a; every store ready."""

    directory = ContextDirectory()
    root = root_intent()
    for intent in (
        root,
        _child("a", root.context_id),
        _child("b", ContextId("a"), AgentRole.CHILD),
        _child("c", ContextId("a"), AgentRole.CHILD),
        _child("s", root.context_id),
    ):
        directory = admit_context_intent(
            directory, intent, MessageId(f"{intent.context_id}-intent")
        )
        directory = acknowledge_context_ready(
            directory,
            intent.context_id,
            MessageId(f"{intent.context_id}-intent"),
            MessageId(f"{intent.context_id}-opened"),
        )
    return directory


def test_a_subtree_is_marked_deleting_then_kept_only_as_identity_tombstones() -> None:
    directory = _ready_tree()
    subtree = deletion_subtree(directory, ContextId("a"))
    assert subtree == (ContextId("a"), ContextId("b"), ContextId("c"))
    deleting = mark_contexts_deleting(directory, subtree)
    assert {entry.intent.context_id: entry.phase for entry in deleting.entries} == {
        ContextId("personal"): ContextProvisioningPhase.READY,
        ContextId("a"): ContextProvisioningPhase.DELETING,
        ContextId("b"): ContextProvisioningPhase.DELETING,
        ContextId("c"): ContextProvisioningPhase.DELETING,
        ContextId("s"): ContextProvisioningPhase.READY,
    }
    assert mark_contexts_deleting(deleting, subtree) is deleting
    deleted = mark_contexts_deleted(deleting, subtree, OccurredAt(42))
    assert tuple(entry.intent.context_id for entry in deleted.entries) == (
        ContextId("personal"),
        ContextId("s"),
    )
    tombstone = deleted.tombstone(ContextId("b"))
    assert tombstone is not None
    assert tombstone.model_dump() == {
        "phase": ContextProvisioningPhase.DELETED,
        "context_id": ContextId("b"),
        "provisioning_message_id": MessageId("b-intent"),
        "source_context_id": None,
        "source_run_id": None,
        "operation_id": OperationId("b-op"),
        "deleted_at": OccurredAt(42),
    }
    assert deleted.descendant_context_ids(ContextId("personal")) == (ContextId("s"),)


@pytest.mark.parametrize(
    "named",
    (
        (ContextId("personal"),),
        (ContextId("a"), ContextId("b")),
        (ContextId("b"), ContextId("a"), ContextId("c")),
    ),
)
def test_a_deletion_names_one_whole_subtree_and_never_the_personal_root(
    named: tuple[ContextId, ...],
) -> None:
    directory = _ready_tree()
    with pytest.raises(ValueError):
        mark_contexts_deleting(directory, named)


def test_only_a_deleting_subtree_becomes_tombstones() -> None:
    directory = _ready_tree()
    subtree = deletion_subtree(directory, ContextId("a"))
    with pytest.raises(ValueError):
        mark_contexts_deleted(directory, subtree, OccurredAt(1))


def test_a_deleted_context_is_never_provisioned_again() -> None:
    directory = _ready_tree()
    subtree = deletion_subtree(directory, ContextId("a"))
    deleted = mark_contexts_deleted(
        mark_contexts_deleting(directory, subtree), subtree, OccurredAt(1)
    )
    with pytest.raises(ValueError):
        admit_context_intent(
            deleted, _child("a", ContextId("personal")), MessageId("a-again")
        )
    retried = _child("fresh", ContextId("personal")).model_copy(
        update={"operation_id": OperationId("b-op")}
    )
    with pytest.raises(ValueError):
        admit_context_intent(deleted, retried, MessageId("retried-intent"))


def _personal_directory() -> ContextDirectory:
    return admit_context_intent(
        ContextDirectory(), root_intent(), MessageId("root-intent")
    )


def _workspace_intent(
    context_id: ContextId, operation_id: OperationId
) -> ContextProvisioningIntent:
    return ContextProvisioningIntent(
        initial_responsible=responsible_descriptor(context_id),
        initial_declarations=ContextDeclarations(),
        parent_endpoint=responsible_descriptor(ContextId("personal")),
        context_id=context_id,
        parent_context_id=ContextId("personal"),
        layer=AgentRole.WORKSPACE,
        operation_id=operation_id,
        title="Workspace",
        instructions="Work",
    )


def _ready_personal_directory() -> ContextDirectory:
    return acknowledge_context_ready(
        _personal_directory(),
        ContextId("personal"),
        MessageId("root-intent"),
        MessageId("root-opened"),
    )


def test_new_contexts_take_the_short_form_and_a_retry_returns_the_same_one() -> None:
    digest = sha256_hex("create workspace one")
    source = (None, None, OperationId(digest))
    directory = _ready_personal_directory()

    minted = directory.mint_context_id(digest, source)
    assert is_short_object_id(minted, ObjectKind.AGENT)
    directory = admit_context_intent(
        directory,
        _workspace_intent(minted, OperationId(digest)),
        MessageId("workspace-intent"),
    )

    assert directory.mint_context_id(digest, source) == minted
    assert directory.context_for_source(source) == minted


def test_a_prefix_collision_with_another_operation_extends_deterministically() -> None:
    first_digest = sha256_hex("first operation")
    second_digest = sha256_hex("second operation")
    taken = ContextId(short_id_from_digest(ObjectKind.AGENT, second_digest))
    directory = admit_context_intent(
        _ready_personal_directory(),
        _workspace_intent(taken, OperationId(first_digest)),
        MessageId("workspace-intent"),
    )

    minted = directory.mint_context_id(
        second_digest, (None, None, OperationId(second_digest))
    )

    assert minted != taken
    assert minted == short_id_from_digest(ObjectKind.AGENT, second_digest, 13)
    assert directory.entry(taken) is not None
    admit_context_intent(
        directory,
        _workspace_intent(minted, OperationId(second_digest)),
        MessageId("second-intent"),
    )


def test_a_context_stored_with_a_long_identity_is_returned_not_duplicated() -> None:
    digest = sha256_hex("created before the upgrade")
    long_identity = ContextId(digest)
    directory = admit_context_intent(
        _ready_personal_directory(),
        _workspace_intent(long_identity, OperationId(digest)),
        MessageId("workspace-intent"),
    )

    minted = directory.mint_context_id(digest, (None, None, OperationId(digest)))

    assert minted == long_identity
    assert len(directory.entries) == 2
