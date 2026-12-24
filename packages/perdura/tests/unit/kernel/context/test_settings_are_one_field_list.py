"""One list declares the settings; every surface that lists them projects it."""

from __future__ import annotations

import pytest
from perdura.abi.context import ContextRevision
from perdura.abi.execution.context import (
    ExecutionContextSettingsPatch,
    ExecutionSettingField,
    ExecutionSettings,
)
from perdura.abi.execution.scope_write import ScopeWriter
from perdura.abi.execution.settings_fields import (
    SETTINGS_FIELDS,
    settings_schema_fields,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.settings_reading import read_context_settings
from perdura.kernel.instance.settings import instance_execution_settings_with_origin
from perdura.kernel.instance.settings_models import (
    InstanceModelRecord,
    InstanceSettingField,
    InstanceSettingsState,
)
from perdura.primitive.identities import ContextId
from pydantic import ValidationError

_DECLARED = {field.name for field in SETTINGS_FIELDS}


def _context(*, timezone: str | None = None) -> ContextRecord:
    return ContextRecord(
        context_id=ContextId("root"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Settings",
        instructions="",
        declarations=ContextDeclarations(
            settings=ExecutionSettings(user_timezone=timezone)
        ),
    )


def _read(
    instance: InstanceSettingsState, *nodes: ContextRecord
) -> dict[str, tuple[object, OwnerScopeKind | None]]:
    configuration = resolve_context(
        ContextLineage(nodes=nodes or (_context(),)),
        defaults=instance_execution_settings_with_origin(instance),
    )
    readings = read_context_settings(instance=instance, configuration=configuration)
    return {name: (reading.value, reading.scope) for name, reading in readings.items()}


def test_the_schema_the_read_and_the_patch_list_one_set_of_fields() -> None:
    schema_names = {str(row["name"]) for row in settings_schema_fields(())}
    read_names = set(_read(InstanceSettingsState()))
    patch_names = set(ExecutionContextSettingsPatch.model_fields) - {"reset_fields"}

    assert schema_names == read_names == _DECLARED
    writable = {field.name for field in SETTINGS_FIELDS if field.agent_writable}
    assert patch_names == writable
    assert {field.value for field in ExecutionSettingField} == writable


def test_the_field_list_names_no_field_nothing_reads() -> None:
    read_from_state = set(ExecutionSettings.model_fields) | {
        field.value for field in InstanceSettingField
    }
    assert _DECLARED == read_from_state


@pytest.mark.parametrize("field", SETTINGS_FIELDS, ids=lambda field: field.name)
def test_an_agent_writes_a_field_at_the_scopes_its_identity_reaches(field) -> None:
    [row] = [row for row in settings_schema_fields(()) if row["name"] == field.name]

    if field.agent_writable:
        assert row["agent_write"] == {"context": ScopeWriter.CONTEXT.value}
    else:
        assert row["agent_write"] == {}


def test_a_field_reads_with_the_exact_nearest_context_revision() -> None:
    instance = InstanceSettingsState(
        user_timezone="Asia/Shanghai",
        explicit_fields=(InstanceSettingField.USER_TIMEZONE,),
    )
    root = _context(timezone="Europe/Paris")
    child = ContextRecord(
        context_id=ContextId("child"),
        parent_context_id=root.context_id,
        layer=AgentRole.WORKSPACE,
        title="Child",
        instructions="",
        revision=3,
        declarations=ContextDeclarations(
            settings=ExecutionSettings(user_timezone="Asia/Tokyo")
        ),
    )
    configuration = resolve_context(ContextLineage(nodes=(root, child)))
    reading = read_context_settings(instance=instance, configuration=configuration)[
        "user_timezone"
    ]
    assert (reading.value, reading.scope, reading.origin) == (
        "Asia/Tokyo",
        OwnerScopeKind.CONTEXT,
        ContextRevision(context_id=child.context_id, revision=3),
    )
    released = child.model_copy(update={"declarations": ContextDeclarations()})
    assert _read(instance, root, released)["user_timezone"] == (
        "Europe/Paris",
        OwnerScopeKind.CONTEXT,
    )
    assert _read(instance)["user_timezone"] == (
        "Asia/Shanghai",
        OwnerScopeKind.INSTANCE,
    )


def test_subagents_enabled_follows_the_nearest_statement() -> None:
    assert _read(InstanceSettingsState())["subagents_enabled"] == (True, None)
    hidden = InstanceSettingsState(
        subagents_enabled=False,
        explicit_fields=(InstanceSettingField.SUBAGENTS_ENABLED,),
    )
    assert _read(hidden)["subagents_enabled"] == (False, OwnerScopeKind.INSTANCE)
    root = ContextRecord(
        context_id=ContextId("root"),
        parent_context_id=None,
        layer=AgentRole.WORKSPACE,
        title="Root",
        instructions="",
        revision=2,
        declarations=ContextDeclarations(
            settings=ExecutionSettings(subagents_enabled=True)
        ),
    )
    child = ContextRecord(
        context_id=ContextId("child"),
        parent_context_id=root.context_id,
        layer=AgentRole.CHILD,
        title="Child",
        instructions="",
        revision=4,
        declarations=ContextDeclarations(
            settings=ExecutionSettings(subagents_enabled=False)
        ),
    )
    assert _read(hidden, root)["subagents_enabled"] == (True, OwnerScopeKind.CONTEXT)
    assert _read(hidden, root, child)["subagents_enabled"] == (
        False,
        OwnerScopeKind.CONTEXT,
    )
    released = child.model_copy(update={"declarations": ContextDeclarations()})
    assert _read(hidden, root, released)["subagents_enabled"] == (
        True,
        OwnerScopeKind.CONTEXT,
    )
    with pytest.raises(ValidationError):
        ExecutionContextSettingsPatch.model_validate({"subagents_enabled": True})


def test_a_field_no_context_or_instance_statement_keeps_its_default_scope() -> None:
    instance = InstanceSettingsState()
    read = _read(instance)
    configuration = resolve_context(
        ContextLineage(nodes=(_context(),)),
        defaults=instance_execution_settings_with_origin(instance),
    )
    for name, value in configuration.settings.model_dump(mode="json").items():
        assert read[name] == (value, None)


def test_the_models_are_read_as_ids_and_nothing_else() -> None:
    model = InstanceModelRecord.model_validate(
        {
            "definition_message_id": "model-demo-defined",
            "model_id": "demo",
            "model_name": "demo-name",
            "protocol": "openai",
            "api_base": "https://models.example/v1",
            "api_key_ref": "DEMO_MODEL_KEY",  # pragma: allowlist secret
        }
    )
    instance = InstanceSettingsState(
        models=(model,), explicit_fields=(InstanceSettingField.MODELS,)
    )

    read = _read(instance)
    [choices] = [
        row["choices"]
        for row in settings_schema_fields(("demo",))
        if row["name"] == "default_model_id"
    ]

    assert read["models"] == (["demo"], OwnerScopeKind.INSTANCE)
    assert choices == ["demo"]
    assert model.api_base is not None
    everything_read = repr(sorted(read.items()))
    for withheld in (model.api_base, str(model.api_key_ref), model.model_name):
        assert withheld not in everything_read
