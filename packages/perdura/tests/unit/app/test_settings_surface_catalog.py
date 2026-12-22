from __future__ import annotations

from pathlib import Path

from helpers.config_service import build_test_config_service
from helpers.instance_state import build_empty_instance_settings
from helpers.runtime_registries import (
    build_test_provider_registry,
    probe_builtin_plugin_registry,
)
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.abi.tool.availability import AgentRole
from perdura.app.config.owner_scoped_secrets import ScopedSecretFieldState
from perdura.app.config.scoped_settings_document import (
    build_context_settings_document,
    build_instance_settings_document,
    build_instance_settings_surfaces,
)
from perdura.contracts.dashboard.scopes import ConfigValueSource
from perdura.contracts.dashboard.settings import ProviderOptionsCatalogView
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.instance.settings import instance_execution_settings_with_origin
from perdura.kernel.instance.settings_models import (
    InstanceSettingField,
    InstanceSettingsState,
)
from perdura.primitive.identities import ContextId, InferenceAddress


def _config(tmp_path: Path):
    registry = probe_builtin_plugin_registry(frozenset({PluginSurface.CONFIG}))
    registry.provider_registry = build_test_provider_registry()
    return build_test_config_service(tmp_path, plugin_registry=registry)


def _instance_document(tmp_path: Path):
    return build_instance_settings_document(
        config_service=_config(tmp_path),
        instance_settings=build_empty_instance_settings(),
        surfaces=build_instance_settings_surfaces(),
        secret_field_state=ScopedSecretFieldState(),
    )


def _context_document():
    root = ContextRecord(
        context_id=ContextId("root"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Root",
        instructions="",
        revision=3,
        declarations=ContextDeclarations(
            settings=ExecutionSettings(user_timezone="Asia/Tokyo")
        ),
    )
    child = ContextRecord(
        context_id=ContextId("child"),
        parent_context_id=root.context_id,
        layer=AgentRole.WORKSPACE,
        title="Child",
        instructions="",
        revision=7,
        declarations=ContextDeclarations(
            settings=ExecutionSettings(user_timezone="UTC")
        ),
    )
    resolved = resolve_context(ContextLineage(nodes=(root, child)))
    document = build_context_settings_document(
        configuration=resolved,
        context_id=child.context_id,
        inference_id=InferenceAddress("run"),
        read_only=False,
        provider_options_catalog=ProviderOptionsCatalogView(protocol_details=()),
        instance_model_ids=(),
        secret_field_state=ScopedSecretFieldState(),
    )
    return resolved, document


def _field_by_key(document, key: str):
    return next((field for field in document.fields if str(field.key) == key), None)


def test_instance_catalog_uses_the_shared_settings_control_registry(
    tmp_path: Path,
) -> None:
    document = _instance_document(tmp_path)

    assert document.scope is OwnerScopeKind.INSTANCE
    assert [
        (surface.id, [group.id for group in surface.groups])
        for surface in document.surfaces
    ] == [
        (
            "general",
            [
                "profile",
                "notification-preferences",
                "product-updates",
                "setup-entry",
            ],
        ),
        ("permissions", ["policy"]),
        ("connection", ["connections"]),
        ("execution", ["inference", "context", "subagents"]),
        ("models", ["default-model", "model-registry"]),
        ("secrets", ["add-secret", "stored-secrets"]),
        ("diagnostics", ["diagnostics-capture", "system-paths"]),
    ]
    popup = _field_by_key(document, "notifications.interaction_popup_enabled")
    assert popup is not None
    assert popup.effective_value is True
    assert popup.inherited_from is ConfigValueSource.BUILTIN


def test_moving_a_group_keeps_every_field_and_its_persisted_value(
    tmp_path: Path,
) -> None:
    settings = build_empty_instance_settings().model_copy(
        update={
            "trace_enabled": False,
            "retention_max_diagnostics": 800,
            "evaluation_preset": True,
        }
    )
    document = build_instance_settings_document(
        config_service=_config(tmp_path),
        instance_settings=settings,
        surfaces=build_instance_settings_surfaces(),
        secret_field_state=ScopedSecretFieldState(),
    )

    grouped = {
        key
        for surface in document.surfaces
        for group in surface.groups
        for key in group.field_keys
    }
    assert grouped >= {
        field.key
        for field in document.fields
        if field.section in {"profile", "notifications", "diagnostics"}
    }
    capture = next(
        group
        for surface in document.surfaces
        for group in surface.groups
        if group.id == "diagnostics-capture"
    )
    assert {
        str(key): _field_by_key(document, str(key)).effective_value
        for key in capture.field_keys
    } == {
        "diagnostics.trace_enabled": False,
        "diagnostics.retention_max_diagnostics": 800,
        "diagnostics.evaluation_preset": True,
    }


def test_context_catalog_projects_local_values_and_inherited_origins() -> None:
    resolved, document = _context_document()

    assert document.scope is OwnerScopeKind.CONTEXT
    assert document.context_id == ContextId("child")
    assert document.revision == 7
    assert document.lineage == resolved.lineage
    assert [surface.id for surface in document.surfaces] == [
        "general",
        "models",
        "secrets",
        "execution",
    ]
    execution = next(
        surface for surface in document.surfaces if surface.id == "execution"
    )
    assert [group.field_keys for group in execution.groups] == [
        ("execution.subagents_enabled",)
    ]

    timezone = _field_by_key(document, "profile.user_timezone")
    assert timezone is not None
    assert timezone.effective_value == "UTC"
    assert timezone.local_value == "UTC"
    assert timezone.origin == resolved.lineage[-1]
    assert _field_by_key(document, "profile.locale") is None


def test_context_catalog_projects_instance_defaults_from_resolver_provenance() -> None:
    context = ContextRecord(
        context_id=ContextId("root"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Root",
        instructions="",
        declarations=ContextDeclarations(),
    )
    instance = InstanceSettingsState(
        user_timezone="Asia/Tokyo",
        explicit_fields=(InstanceSettingField.USER_TIMEZONE,),
    )
    resolved = resolve_context(
        ContextLineage(nodes=(context,)),
        defaults=instance_execution_settings_with_origin(instance),
    )

    document = build_context_settings_document(
        configuration=resolved,
        context_id=context.context_id,
        inference_id=InferenceAddress("run"),
        read_only=False,
        provider_options_catalog=ProviderOptionsCatalogView(protocol_details=()),
        instance_model_ids=(),
        secret_field_state=ScopedSecretFieldState(),
    )

    timezone = _field_by_key(document, "profile.user_timezone")
    assert timezone is not None
    assert timezone.effective_value == "Asia/Tokyo"
    assert timezone.local_value is None
    assert timezone.inherited_from is ConfigValueSource.INSTANCE
    assert timezone.origin is None


def test_the_instance_permissions_page_reads_the_sandbox_pair(
    tmp_path: Path,
) -> None:
    settings = build_empty_instance_settings().model_copy(
        update={
            "sandbox": SandboxMode.READ_ONLY,
            "approval": ApprovalPolicy.NEVER,
            "explicit_fields": (
                InstanceSettingField.SANDBOX,
                InstanceSettingField.APPROVAL,
            ),
        }
    )
    document = build_instance_settings_document(
        config_service=_config(tmp_path),
        instance_settings=settings,
        surfaces=build_instance_settings_surfaces(),
        secret_field_state=ScopedSecretFieldState(),
    )

    sandbox = _field_by_key(document, "execution.sandbox")
    approval = _field_by_key(document, "execution.approval")
    assert sandbox is not None and approval is not None
    assert sandbox.effective_value == SandboxMode.READ_ONLY.value
    assert approval.effective_value == ApprovalPolicy.NEVER.value
    assert sandbox.local_value == SandboxMode.READ_ONLY.value
    assert OwnerScopeKind.CONTEXT not in sandbox.supported_scopes
    assert _field_by_key(document, "execution.sandbox_mode") is None
    assert _field_by_key(document, "execution.access_level") is None


def test_a_context_catalog_has_no_permission_controls() -> None:
    _, document = _context_document()

    assert _field_by_key(document, "execution.sandbox") is None
    assert _field_by_key(document, "execution.approval") is None
    assert _field_by_key(document, "execution.access_level") is None
