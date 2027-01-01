"""Local settings edits are versioned declarations whose reset releases inheritance."""

from pathlib import Path

import pytest
from helpers.context_store import ContextStore, open_context_store
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.context import (
    ExecutionContextSettingsPatch,
    ExecutionSettingField,
    ExecutionSettings,
)
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    ContextPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_agent_settings import agent_settings_patch
from perdura.app.context_permission_rules import materialize_permission_rules
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.declaration_commands import DECLARATION_COMMANDS
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.rows import context_of, context_record
from perdura.kernel.context.security_commands import (
    CHANGE_CONTEXT_PERMISSIONS,
    CHANGE_CONTEXT_SECRET,
    ChangeContextPermissions,
    ChangeContextSecret,
)
from perdura.kernel.context.settings_commands import (
    CHANGE_CONTEXT_SETTINGS,
    CONTEXT_SETTINGS_CHANGED,
    ChangeContextSettings,
    ContextSettingsChanged,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.idempotency import (
    derive_intent_digest,
    derive_secret_binding_id,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SecretName,
    SecretRevision,
)
from pydantic import ValidationError


async def _opened(tmp_path: Path, settings: ExecutionSettings) -> ContextStore:
    """A child Context of the root, holding these local settings."""

    store = await open_context_store(
        tmp_path / "domain.db", context_id=ContextId("child")
    )

    def child(tx) -> None:
        tx.put(
            context_of(tx).model_copy(
                update={
                    "parent_context_id": ContextId("root"),
                    "layer": AgentRole.WORKSPACE,
                    "title": "Child",
                    "instructions": "Work",
                }
            )
        )

    await store.step(child)
    if settings != ExecutionSettings():
        await _edit(store, settings)
    return store


def change(revision, settings):
    return ChangeContextSettings(
        context_id=ContextId("child"),
        expected_revision=revision,
        settings=settings,
        message_id=MessageId("changed"),
        occurred_at=OccurredAt(1),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("operator"),
        ),
    )


@pytest.mark.anyio
async def test_reset_removes_local_declaration_and_resolves_current_parent(
    tmp_path: Path,
):
    store = await _opened(tmp_path, ExecutionSettings(user_timezone="Europe/Paris"))
    revision = (await store.read(context_record)).revision
    _, _, updated = await _edit(store, ExecutionSettings())
    assert updated.revision == revision + 1
    parent = ContextRecord(
        context_id=ContextId("root"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Parent",
        instructions="",
        declarations=ContextDeclarations(
            settings=ExecutionSettings(user_timezone="Asia/Tokyo")
        ),
    )
    resolved = resolve_context(ContextLineage(nodes=(parent, updated)))
    assert resolved.settings.user_timezone == "Asia/Tokyo"
    assert resolved.origin_for("user_timezone").context_id == parent.context_id
    held = await store.everything()
    with pytest.raises(ContextCommandRefused):
        await store.run(
            dict(DECLARATION_COMMANDS),
            CHANGE_CONTEXT_SETTINGS,
            change(revision, ExecutionSettings(user_timezone="UTC")),
            command_id="stale",
        )
    assert await store.everything() == held


@pytest.mark.anyio
async def test_partial_settings_intent_releases_only_named_field(tmp_path: Path):
    store = await _opened(tmp_path, ExecutionSettings(user_timezone="Europe/Paris"))
    request, fact, _ = await _edit(
        store, ExecutionSettings(), fields=("user_timezone",)
    )
    assert fact.data.settings.user_timezone is None
    with pytest.raises(ValueError, match="Unknown"):
        request.model_validate({**request.model_dump(), "fields": ("fabricated",)})


# These matrices exercise the same canonical commands and lineage resolver as
# operator settings edits; the local helpers only assemble their typed inputs.
def _record(owner, settings, *, parent=None):
    return ContextRecord(
        context_id=ContextId(owner),
        parent_context_id=parent,
        layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
        title=owner,
        instructions="Work",
        opened_message_id=MessageId(f"opened-{owner}"),
        declarations=ContextDeclarations(settings=settings),
    )


def _resolve(parent, child=None, *, defaults=None):
    root = _record("root", parent)
    leaf = _record(
        "child", ExecutionSettings() if child is None else child, parent=root.context_id
    )
    return resolve_context(
        ContextLineage(nodes=(root, leaf)),
        defaults=ExecutionSettings() if defaults is None else defaults,
    ).settings


async def _edit(store: ContextStore, settings, *, fields=None):
    revision = (await store.read(context_record)).revision
    request = ChangeContextSettings(
        context_id=store.context_id,
        expected_revision=revision,
        settings=settings,
        fields=fields,
        message_id=MessageId(f"settings-{revision}"),
        occurred_at=OccurredAt(2),
        source=change(0, ExecutionSettings()).source,
    )
    committed = await store.run(
        dict(DECLARATION_COMMANDS),
        CHANGE_CONTEXT_SETTINGS,
        request,
        command_id=f"settings-{revision}",
    )
    (fact,) = committed.transaction.facts
    return request, fact, await store.read(context_record)


def test_settings_patch_requires_one_concrete_change() -> None:
    with pytest.raises(ValidationError, match="at least one concrete setting"):
        ExecutionContextSettingsPatch()
    with pytest.raises(ValidationError, match="at least one concrete setting"):
        ExecutionContextSettingsPatch(default_model_id="  ", user_timezone="  ")


def test_settings_patch_normalizes_text_at_the_boundary() -> None:
    assert ExecutionContextSettingsPatch(
        default_model_id="  model-primary  ", user_timezone="  Asia/Shanghai  "
    ) == ExecutionContextSettingsPatch(
        default_model_id="model-primary", user_timezone="Asia/Shanghai"
    )


@pytest.mark.anyio
async def test_change_commands_build_canonical_messages(tmp_path: Path) -> None:
    settings = ExecutionSettings(
        default_model_id="model-primary", user_timezone="Asia/Shanghai"
    )
    store = await _opened(tmp_path, ExecutionSettings())
    request, fact, updated = await _edit(store, settings)
    assert fact.meta.name == CONTEXT_SETTINGS_CHANGED
    assert fact.meta.id == request.message_id
    assert fact.meta.at == request.occurred_at
    assert fact.data == ContextSettingsChanged(
        context_id=request.context_id, expected_revision=0, settings=settings
    )
    assert updated.declarations.settings == settings


@pytest.mark.anyio
async def test_reducer_keeps_complete_context_state_across_partial_changes(
    tmp_path: Path,
) -> None:
    store = await _opened(tmp_path, ExecutionSettings())
    await _edit(
        store,
        ExecutionSettings(default_model_id="model-primary"),
        fields=("default_model_id",),
    )
    _, _, updated = await _edit(
        store,
        ExecutionSettings(user_timezone="Asia/Shanghai"),
        fields=("user_timezone",),
    )
    assert updated.declarations.settings == ExecutionSettings(
        default_model_id="model-primary", user_timezone="Asia/Shanghai"
    )
    assert updated.revision == 2


@pytest.mark.anyio
async def test_explicit_reset_releases_only_the_local_override(tmp_path: Path) -> None:
    store = await _opened(
        tmp_path,
        ExecutionSettings(default_model_id="local", user_timezone="Asia/Shanghai"),
    )
    settings, fields = agent_settings_patch(
        ExecutionContextSettingsPatch(
            reset_fields=(ExecutionSettingField.USER_TIMEZONE,)
        )
    )
    _, _, updated = await _edit(store, settings, fields=fields)
    assert updated.declarations.settings == ExecutionSettings(default_model_id="local")
    assert (
        _resolve(
            ExecutionSettings(user_timezone="UTC"),
            updated.declarations.settings,
            defaults=ExecutionSettings(user_timezone="Asia/Singapore"),
        ).user_timezone
        == "UTC"
    )


@pytest.mark.anyio
async def test_context_secret_binding_reducer_persists_only_opaque_revision(
    tmp_path: Path,
) -> None:
    store = await _opened(tmp_path, ExecutionSettings())
    binding = InstanceSecretBinding(
        binding_identity=derive_secret_binding_id(
            CommandId("snapshot-fixture:test_settings_commands.py"),
            SecretName("API_KEY"),
        ),
        name=SecretName("API_KEY"),
        revision=SecretRevision("revision-1"),
    )
    request = ChangeContextSecret(
        context_id=store.context_id,
        expected_revision=0,
        name=binding.name,
        decision=SecretLocalDecision.BIND,
        binding=binding,
        message_id=MessageId("bound"),
        occurred_at=OccurredAt(2),
        source=change(0, ExecutionSettings()).source,
    )
    await store.run(
        dict(DECLARATION_COMMANDS), CHANGE_CONTEXT_SECRET, request, command_id="bound"
    )
    bound = await store.read(context_record)
    assert bound.declarations.secret_bindings == (binding,)
    release = request.model_copy(
        update={
            "expected_revision": 1,
            "decision": SecretLocalDecision.INHERIT,
            "binding": None,
            "message_id": MessageId("released"),
        }
    )
    await store.run(
        dict(DECLARATION_COMMANDS), CHANGE_CONTEXT_SECRET, release, command_id="free"
    )
    removed = await store.read(context_record)
    assert removed.declarations.secret_bindings == ()


@pytest.mark.anyio
async def test_child_override_tracks_later_parent_changes(tmp_path: Path) -> None:
    """Model and timezone still inherit. Sandbox is not a context field."""

    stated = ExecutionSettings(default_model_id="model-primary", user_timezone="UTC")
    parent = await _opened(tmp_path, stated)
    child = ExecutionSettings(default_model_id="model-child")
    assert _resolve(stated, child) == ExecutionSettings(
        default_model_id="model-child",
        user_timezone="UTC",
    )
    _, _, changed = await _edit(
        parent,
        ExecutionSettings(user_timezone="Europe/London"),
        fields=("user_timezone",),
    )
    assert _resolve(changed.declarations.settings, child) == ExecutionSettings(
        default_model_id="model-child",
        user_timezone="Europe/London",
    )


def test_sandbox_approval_and_network_are_not_context_settings() -> None:
    """Sandbox is one global pair plus a run flag, not a context override.

    The child-overrides-parent controls for sandbox_mode and access_level are
    gone: resolution drops a context-stated sandbox, approval, and network.
    """

    assert {"sandbox", "approval", "network"}.isdisjoint(
        ExecutionContextSettingsPatch.model_fields
    )


@pytest.mark.anyio
async def test_a_settings_patch_cannot_disturb_the_policy_owned_settings(
    tmp_path: Path,
) -> None:
    """An agent model edit leaves the stored sandbox in place.

    access_level and sandbox_mode collapsed into sandbox. The agent patch
    names only default_model_id.
    """

    owned = ExecutionSettings(sandbox=SandboxMode.READ_ONLY)
    settings, fields = agent_settings_patch(
        ExecutionContextSettingsPatch(default_model_id="model-primary")
    )
    store = await _opened(tmp_path, owned)
    _, _, updated = await _edit(store, settings, fields=fields)
    patched = updated.declarations.settings
    assert patched.sandbox is owned.sandbox
    assert patched.default_model_id == "model-primary"


@given(
    job_model=st.one_of(st.none(), st.sampled_from(("model-a", "model-b"))),
    job_timezone=st.one_of(st.none(), st.sampled_from(("UTC", "Asia/Shanghai"))),
    task_model=st.one_of(st.none(), st.sampled_from(("model-c", "model-d"))),
    task_timezone=st.one_of(
        st.none(), st.sampled_from(("Europe/London", "America/New_York"))
    ),
)
def test_context_resolution_is_a_deterministic_fieldwise_override(
    job_model: str | None,
    job_timezone: str | None,
    task_model: str | None,
    task_timezone: str | None,
) -> None:
    """Model and timezone override fieldwise. Sandbox is not sampled: a context cannot state it."""

    resolved = _resolve(
        ExecutionSettings(
            default_model_id=job_model,
            user_timezone=job_timezone,
        ),
        ExecutionSettings(
            default_model_id=task_model,
            user_timezone=task_timezone,
        ),
    )
    assert resolved == ExecutionSettings(
        default_model_id=task_model if task_model is not None else job_model,
        user_timezone=task_timezone if task_timezone is not None else job_timezone,
    )


def test_a_context_stated_sandbox_does_not_override_the_host_default() -> None:
    """Sandbox is one global pair plus a run flag, not a context setting."""

    root = _record("root", ExecutionSettings(sandbox=SandboxMode.FULL_ACCESS))
    leaf = _record("child", ExecutionSettings(), parent=root.context_id)
    assert resolve_context(ContextLineage(nodes=(root, leaf))).settings.sandbox is None
    defaults = ExecutionSettings(sandbox=SandboxMode.READ_ONLY)
    assert (
        resolve_context(
            ContextLineage(nodes=(root, leaf)), defaults=defaults
        ).settings.sandbox
        is SandboxMode.READ_ONLY
    )


def test_explicit_host_mode_reaches_a_context_that_states_nothing() -> None:
    """A host sandbox reaches a context that states nothing.

    full-access does not select an approval policy.
    """

    defaults = ExecutionSettings(sandbox=SandboxMode.FULL_ACCESS)
    resolved = _resolve(ExecutionSettings(), defaults=defaults)
    assert resolved.sandbox is SandboxMode.FULL_ACCESS
    assert resolved.approval is None


_EVERY_FIELD_INHERITED = ExecutionSettings(
    default_model_id="host-model",
    user_timezone="UTC",
    operation_timeout=12.0,
    progress_reminder=300.0,
    # access_level and sandbox_mode collapsed into sandbox.
    sandbox=SandboxMode.READ_ONLY,
    approval=ApprovalPolicy.ON_REQUEST,
    network=True,
    code_program_timeout_seconds=47.0,
    interaction_mode=RunInteractionMode.INTERACTIVE,
    subagents_enabled=True,
)


def test_the_inherited_value_fixture_states_every_execution_setting() -> None:
    assert _EVERY_FIELD_INHERITED.model_fields_set == set(
        ExecutionSettings.model_fields
    )


def test_contexts_that_state_nothing_inherit_every_explicit_host_default() -> None:
    root = _record("root", ExecutionSettings())
    leaf = _record("child", ExecutionSettings(), parent=root.context_id)
    for nodes in ((root,), (root, leaf)):
        assert (
            resolve_context(
                ContextLineage(nodes=nodes), defaults=_EVERY_FIELD_INHERITED
            ).settings
            == _EVERY_FIELD_INHERITED
        )


def test_a_child_override_replaces_only_the_field_it_states() -> None:
    """A context states model and timezone. A stated sandbox is not a control."""

    assert _resolve(
        ExecutionSettings(user_timezone="Europe/Paris"),
        ExecutionSettings(
            default_model_id="child-model", sandbox=SandboxMode.FULL_ACCESS
        ),
        defaults=_EVERY_FIELD_INHERITED,
    ) == _EVERY_FIELD_INHERITED.model_copy(
        update={"user_timezone": "Europe/Paris", "default_model_id": "child-model"}
    )


@pytest.mark.anyio
async def test_clearing_a_stored_sandbox_does_not_restore_a_parent_sandbox(
    tmp_path: Path,
) -> None:
    """A context-stated sandbox is not resolved, so clearing it restores nothing.

    evidence change: sandbox_mode inheritance was a context override.
    """

    store = await _opened(tmp_path, ExecutionSettings(sandbox=SandboxMode.FULL_ACCESS))
    _, _, released = await _edit(store, ExecutionSettings(), fields=("sandbox",))
    assert released.declarations.settings.sandbox is None
    assert (
        _resolve(
            ExecutionSettings(sandbox=SandboxMode.READ_ONLY),
            released.declarations.settings,
        ).sandbox
        is None
    )


@pytest.mark.anyio
async def test_a_mode_edit_does_not_replace_operator_permission_rules(
    tmp_path: Path,
) -> None:
    """Editing sandbox stores that field and leaves permission declarations in place.

    A non-filesystem object is not a leaving, so the decision is not missing
    and not denied whether or not a stored grant exists.
    """

    store = await _opened(tmp_path, ExecutionSettings(sandbox=SandboxMode.FULL_ACCESS))
    initial = await store.read(context_record)
    permissions = materialize_permission_rules(
        PermissionRulesDraft(
            rules=(
                ObjectPermissionRuleDraft(
                    object=AllPermissionObjects(instance_id=LOCAL_INSTANCE_ID),
                    level=PermissionLevel.READ_WRITE,
                    lifetime=PermissionRuleLifetime.CONTINUING,
                ),
            )
        ),
        context_id=initial.context_id,
        goal_epoch=initial.permission_goal_epoch,
        command_id=CommandId("grant-all-before-mode-edit"),
    )
    await store.run(
        dict(DECLARATION_COMMANDS),
        CHANGE_CONTEXT_PERMISSIONS,
        ChangeContextPermissions(
            context_id=store.context_id,
            expected_revision=initial.revision,
            permissions=permissions,
            edit_intent_digest=derive_intent_digest("grant-all"),
            message_id=MessageId("permitted"),
            occurred_at=OccurredAt(2),
            source=change(0, ExecutionSettings()).source,
        ),
        command_id="permitted",
    )
    initial = await store.read(context_record)
    _, _, edited = await _edit(
        store,
        ExecutionSettings(sandbox=SandboxMode.WORKSPACE_WRITE),
        fields=("sandbox",),
    )
    requirement = PermissionRequirement(
        object=ContextPermissionObject(
            instance_id=LOCAL_INSTANCE_ID, context_id=ContextId("resource")
        ),
        level=PermissionLevel.READ,
    )
    parent = _record("parent", ExecutionSettings())
    for record in (initial, edited):
        lineage = ContextLineage(
            nodes=(
                parent,
                record.model_copy(update={"parent_context_id": parent.context_id}),
            )
        )
        decision = resolve_context_permissions(
            lineage, (requirement,), goal_epoch=record.permission_goal_epoch
        )
        assert not decision.denied and not decision.missing
    assert edited.declarations.permissions == permissions


def test_a_context_states_interaction_mode_and_an_unstated_value_is_interactive() -> (
    None
):
    retained = ExecutionSettings.model_validate({"default_model_id": "host-model"})
    assert retained.interaction_mode is None
    defaults = ExecutionSettings(interaction_mode=RunInteractionMode.INTERACTIVE)
    assert (
        _resolve(retained, defaults=defaults).interaction_mode
        is RunInteractionMode.INTERACTIVE
    )
    assert (
        _resolve(
            ExecutionSettings(interaction_mode=RunInteractionMode.NON_INTERACTIVE),
            defaults=defaults,
        ).interaction_mode
        is RunInteractionMode.NON_INTERACTIVE
    )
    assert (
        _resolve(ExecutionSettings(), defaults=defaults).interaction_mode
        is RunInteractionMode.INTERACTIVE
    )


@pytest.mark.anyio
async def test_a_settings_patch_keeps_the_interaction_mode_the_context_states(
    tmp_path: Path,
) -> None:
    store = await _opened(
        tmp_path, ExecutionSettings(interaction_mode=RunInteractionMode.NON_INTERACTIVE)
    )
    settings, fields = agent_settings_patch(
        ExecutionContextSettingsPatch(default_model_id="next-model")
    )
    _, _, updated = await _edit(store, settings, fields=fields)
    assert (
        updated.declarations.settings.interaction_mode
        is RunInteractionMode.NON_INTERACTIVE
    )
    assert updated.declarations.settings.default_model_id == "next-model"
