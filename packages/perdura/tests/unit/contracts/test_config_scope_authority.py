from __future__ import annotations

import importlib
import inspect
import pkgutil
from enum import StrEnum

import perdura.contracts
import pytest
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import PermissionRuleLifetime
from perdura.contracts.config.sections.secrets import SecretLocatorView
from perdura.contracts.dashboard.scopes import (
    ConfigValueSource,
    DashboardScopedSettingsDocumentView,
    DashboardScopedSettingsFieldView,
    DashboardSettingsFieldKey,
    DashboardSettingsGroupId,
    DashboardSettingsGroupKind,
    DashboardSettingsGroupView,
    DashboardSettingsSurfaceId,
    DashboardSettingsSurfaceView,
)
from perdura.kernel.messaging.command import ActorScope
from perdura.primitive.identities import ContextId
from pydantic import ValidationError

_RETIRED_SCOPE_NAMES = frozenset({"job", "task"})


def _wire_scope_enums() -> dict[str, frozenset[str]]:
    """Wire enums that still expose a removed fixed Job or Task scope."""

    found: dict[str, frozenset[str]] = {}
    for module_info in pkgutil.walk_packages(
        perdura.contracts.__path__, "perdura.contracts."
    ):
        module = importlib.import_module(module_info.name)
        for name, member in vars(module).items():
            if not inspect.isclass(member) or not issubclass(member, StrEnum):
                continue
            # An object rule's task duration is not a configuration owner scope.
            if member is PermissionRuleLifetime:
                continue
            values = frozenset(item.value for item in member)
            if values & _RETIRED_SCOPE_NAMES:
                found[f"{member.__module__}.{name}"] = values
    return found


def test_no_wire_scope_enum_exposes_a_removed_job_or_task_scope() -> None:
    assert _wire_scope_enums() == {}


def test_actor_scope_names_the_instance_and_context() -> None:
    assert {scope.value for scope in ActorScope} == {"instance", "context"}


def test_settings_scope_and_source_enums_have_stable_wire_values() -> None:
    assert {scope.value for scope in OwnerScopeKind} == {"instance", "context"}
    assert [source.value for source in ConfigValueSource] == [
        "builtin",
        "instance",
        "context",
    ]


def test_settings_group_kind_has_closed_renderer_wire_values() -> None:
    assert [kind.value for kind in DashboardSettingsGroupKind] == [
        "scoped-fields",
        "connections",
        "product-updates",
        "system-paths",
        "setup-entry",
        "default-model",
        "model-registry",
        "add-secret",
        "stored-secrets",
    ]


def test_settings_document_serializes_scope_and_inherited_source() -> None:
    field = DashboardScopedSettingsFieldView(
        key=DashboardSettingsFieldKey("profile.user_timezone"),
        section="profile",
        control_kind="timezone",
        editable=True,
        secret=False,
        supported_scopes=(OwnerScopeKind.INSTANCE, OwnerScopeKind.CONTEXT),
        inherited_from=ConfigValueSource.INSTANCE,
    )
    document = DashboardScopedSettingsDocumentView(
        scope=OwnerScopeKind.CONTEXT,
        context_id=ContextId("context-1"),
        surfaces=(
            DashboardSettingsSurfaceView(
                id=DashboardSettingsSurfaceId.GENERAL,
                groups=(
                    DashboardSettingsGroupView(
                        id=DashboardSettingsGroupId.PROFILE,
                        kind=DashboardSettingsGroupKind.SCOPED_FIELDS,
                        field_keys=(
                            DashboardSettingsFieldKey("profile.user_timezone"),
                        ),
                    ),
                ),
            ),
        ),
        fields=(field,),
    )

    payload = document.model_dump(mode="json")
    assert payload["scope"] == "context"
    assert payload["context_id"] == "context-1"
    assert payload["fields"][0]["supported_scopes"] == ["instance", "context"]
    assert payload["fields"][0]["inherited_from"] == "instance"
    assert payload["surfaces"][0]["groups"][0]["kind"] == "scoped-fields"


def test_secret_locator_reuses_the_settings_value_source_authority() -> None:
    locator = SecretLocatorView(
        key="OPENAI_API_KEY",
        configured=True,
        source=ConfigValueSource.CONTEXT,
    )

    assert SecretLocatorView.model_fields["source"].annotation is ConfigValueSource
    assert locator.model_dump(mode="json")["source"] == "context"


def test_settings_scope_rejects_unknown_wire_value() -> None:
    with pytest.raises(ValidationError, match="Input should be"):
        DashboardScopedSettingsDocumentView.model_validate(
            {
                "scope": "global",
                "surfaces": (),
                "fields": (),
            }
        )
