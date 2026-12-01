"""A Catalog package's Message payload shape reaches the detail response.

The extraction happens once when the package is recorded, and package
registration does not distinguish builtin from Catalog. A projection sourced
from anything narrower — the builtin snapshot loaded at boot, say — would answer
an empty field set for exactly the packages an operator installs, and it would
do so silently, because an empty tuple is a valid response.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from helpers.process_scratch import process_scratch_for_tests
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.declaration_document import PluginDeclarationDocument
from perdura.abi.plugin.manifest import (
    PluginManifest,
)
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.app.config.service import ConfigService
from perdura.app.plugin.activation import PluginRuntimeLifecycle
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.setup_dashboard_service import SetupDashboardPort
from perdura.infra.plugin.asset_grants import SignedPluginAssetGrantAuthority
from perdura.infra.plugin.manager import PluginManager, PluginPackage
from perdura.infra.plugin.message_definition_package import (
    capture_message_declarations,
    materialize_message_declarations,
)
from perdura.infra.plugin.package_archive import (
    CanonicalPluginArchiveAdapter,
    build_canonical_source_package,
)
from perdura.infra.plugin.validation_rules import EnvironmentPluginDependencyValidator
from perdura.infra.plugin.validator import validate_plugin_declaration_shape
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.primitive.identities import PluginName

_PLUGIN_NAME = "weather-catalog"
_MESSAGE_NAME = f"plugin.{_PLUGIN_NAME}.forecast_ready"

_ENTRYPOINT = """from pydantic import BaseModel, ConfigDict, Field
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentVisibleMessageMeta,
    AgentVisibleMessageProjection,
    MessagePresentation,
    MessagePresentationRegistration,
)
from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    MessageVisibility,
    WakeAlways,
)
from perdura.primitive.identities import SchemaVersion

MESSAGE_NAME = parse_message_name("{message_name}")


class Station(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    call_sign: str


class ForecastReady(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    summary: str = Field(description="What the forecast says.")
    station: Station
    revised: bool = False


class ForecastPresentation:
    def __call__(self, message, context):
        return AgentVisibleMessageProjection(
            meta=AgentVisibleMessageMeta(
                message_id=message.meta.id,
                name=message.meta.name,
                source=message.meta.source,
                at=message.meta.at,
            ),
            data=message.data,
        )


def reduce_forecast(state, message):
    return state


def register(ctx):
    return None


def message_definitions(*, scope):
    return (
        MessageDefinition(
            name=MESSAGE_NAME,
            scope=scope,
            payload=ForecastReady,
            schema_version=SchemaVersion(1),
            reducer=reduce_forecast,
        ),
    )


PRESENTER = ForecastPresentation()

def message_presentations():
    return (
        MessagePresentationRegistration(
            target=MESSAGE_NAME,
            presentation=MessagePresentation(projector=PRESENTER),
            visibility=MessageVisibility(
                audience=ContextBroadcastAudience(), wake=WakeAlways()
            ),
        ),
    )
""".replace("{message_name}", _MESSAGE_NAME)


def _manifest() -> PluginManifest:
    return PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": _PLUGIN_NAME,
            "version": "1.0.0",
            "description": "Catalog package declaring one Message",
            "extensions": {
                "dev.perdura": {
                    "entrypoint": "dev.perdura/plugin.py:register",
                    "definitions": [{"name": _MESSAGE_NAME, "schema_version": 1}],
                }
            },
        }
    )


def _write_package(tmp_path: Path, manifest: PluginManifest) -> Path:
    root = tmp_path / str(manifest.name)
    root.mkdir()
    (root / "plugin.json").write_text(
        json.dumps(manifest.model_dump(mode="json", by_alias=True, exclude_none=True)),
        encoding="utf-8",
    )
    entrypoint_root = root / "dev.perdura"
    entrypoint_root.mkdir()
    (entrypoint_root / "plugin.py").write_text(_ENTRYPOINT, encoding="utf-8")
    return root


def _admitted_package(root: Path, manifest: PluginManifest) -> PluginPackage:
    canonical = build_canonical_source_package(root)
    package = PluginModulePackage(
        name=PluginName(manifest.name),
        content_digest=canonical.content_digest,
        root=root,
    )
    definitions, presentations = (
        capture_message_declarations(
            package, module="dev.perdura/plugin.py", scope=MessageScope.CONTEXT
        )
        if manifest.definitions
        else ((), ())
    )
    document = PluginDeclarationDocument(
        content_digest=canonical.content_digest,
        message_definitions=definitions,
        message_presentations=presentations,
    )
    return PluginPackage(
        manifest=manifest,
        root=root,
        content=canonical.content,
        content_digest=canonical.content_digest,
        declarations=document,
    )


def _load(tmp_path: Path) -> PluginRegistry:
    manifest = _manifest()
    root = _write_package(tmp_path, manifest)
    registry = PluginRegistry()
    statuses = PluginManager(
        PluginContext(
            plugin_name="host",
            egress=host_configured_egress,
            registry=registry,
        ),
        package_loader=lambda: (_admitted_package(root, manifest),),
    ).load_plugins()

    assert statuses[0].status is PluginLoadStatus.LOADED, statuses[0].diagnostics
    return registry


@pytest.fixture(name="registry")
def _registry(tmp_path: Path) -> PluginRegistry:
    return _load(tmp_path)


def test_a_catalog_package_registration_carries_its_payload_shape(
    registry: PluginRegistry,
) -> None:
    registration = registry.plugin_package(_PLUGIN_NAME, "1.0.0")

    assert registration is not None
    assert len(registration.message_definitions) == 1

    definition = registration.message_definitions[0]
    assert str(definition.name) == _MESSAGE_NAME
    assert definition.scope is MessageScope.CONTEXT
    assert int(definition.schema_version) == 1

    fields = {field.name: field for field in definition.top_level_fields}
    assert set(fields) == {"summary", "station", "revised"}
    assert fields["summary"].type == "string"
    assert fields["summary"].required is True
    assert fields["summary"].description == "What the forecast says."
    assert fields["revised"].required is False
    assert fields["station"].type == "Station"


def test_a_catalog_package_nested_model_is_carried_once(
    registry: PluginRegistry,
) -> None:
    registration = registry.plugin_package(_PLUGIN_NAME, "1.0.0")

    assert registration is not None
    nested = registration.message_definitions[0].nested_models
    assert [model.name for model in nested] == ["Station"]
    assert [field.name for field in nested[0].fields] == ["call_sign"]


def test_the_detail_response_carries_the_catalog_payload_shape(
    registry: PluginRegistry,
) -> None:
    """The response an operator reads, not just the registration behind it."""

    use_cases = PluginUseCases(
        registry,
        MagicMock(spec=ConfigService),
        MagicMock(spec=SettingsUseCases),
        MagicMock(spec=SetupDashboardPort),
        MagicMock(spec=PluginRuntimeLifecycle),
        CanonicalPluginArchiveAdapter(
            process_scratch_for_tests(),
            validate_declarations=validate_plugin_declaration_shape,
        ),
        SignedPluginAssetGrantAuthority.create(),
        EnvironmentPluginDependencyValidator(),
    )

    detail = use_cases.plugin_detail(_PLUGIN_NAME, "1.0.0")

    assert len(detail.message_definitions) == 1
    published = detail.message_definitions[0].model_dump(mode="json")
    assert published["name"] == _MESSAGE_NAME
    assert published["scope"] == MessageScope.CONTEXT.value
    assert {field["name"] for field in published["top_level_fields"]} == {
        "summary",
        "station",
        "revised",
    }
    assert [model["name"] for model in published["nested_models"]] == ["Station"]


def test_exact_package_models_are_shared_across_definition_scopes(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    root = _write_package(tmp_path, manifest)
    canonical = build_canonical_source_package(root)
    package = PluginModulePackage(
        name=PluginName(manifest.name),
        content_digest=canonical.content_digest,
        root=root,
    )
    definitions, presentations = capture_message_declarations(
        package, module="dev.perdura/plugin.py", scope=MessageScope.CONTEXT
    )
    context = materialize_message_declarations(
        definitions, presentations, package=package, scope=MessageScope.CONTEXT
    )
    instance = materialize_message_declarations(
        definitions, presentations, package=package, scope=MessageScope.INSTANCE
    )
    assert context.definitions[0].scope is MessageScope.CONTEXT
    assert instance.definitions[0].scope is MessageScope.INSTANCE
    assert (
        context.definitions[0].payload_model()
        is instance.definitions[0].payload_model()
    )


def test_a_package_declaring_no_message_carries_no_schema(tmp_path: Path) -> None:
    """An absent concept is absent; it is not an empty description of something."""

    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "silent-catalog",
            "version": "1.0.0",
            "description": "Catalog package declaring no Message",
            "extensions": {
                "dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}
            },
        }
    )
    root = tmp_path / "silent-catalog"
    root.mkdir()
    (root / "plugin.json").write_text(
        json.dumps(manifest.model_dump(mode="json", by_alias=True, exclude_none=True)),
        encoding="utf-8",
    )
    entrypoint_root = root / "dev.perdura"
    entrypoint_root.mkdir()
    (entrypoint_root / "plugin.py").write_text(
        "def register(ctx):\n    return None\n", encoding="utf-8"
    )
    registry = PluginRegistry()
    PluginManager(
        PluginContext(
            plugin_name="host",
            egress=host_configured_egress,
            registry=registry,
        ),
        package_loader=lambda: (_admitted_package(root, manifest),),
    ).load_plugins()

    registration = registry.plugin_package("silent-catalog", "1.0.0")
    assert registration is not None
    assert registration.message_definitions == ()
