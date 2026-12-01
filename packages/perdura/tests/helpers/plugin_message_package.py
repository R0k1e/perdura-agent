"""Canonical source fixture for exact package-owned Context Message definitions."""

import json
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.declaration_document import PluginDeclarationDocument
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.infra.plugin.message_declarations import capture_message_declarations
from perdura.infra.plugin.message_definition_package import (
    PluginDefinitionPackageError,
    VerifiedPluginPackage,
)
from perdura.infra.plugin.package_archive import build_canonical_source_package
from perdura.primitive.identities import PluginContentDigest, PluginName

from helpers.process_scratch import process_scratch_for_tests

WEATHER_ENTRYPOINT = b'from pydantic import BaseModel, ConfigDict\nfrom perdura.abi.notice.message_name import parse_message_name\nfrom perdura.abi.notice.message_transform import AgentVisibleMessageMeta, AgentVisibleMessageProjection, MessagePresentation, MessagePresentationRegistration\nfrom perdura.abi.notice.message_definition import MessageDefinition, MessageScope\nfrom perdura.abi.notice.message_visibility import ContextBroadcastAudience, MessageVisibility, WakeAlways\nfrom perdura.primitive.identities import SchemaVersion\n\nclass ForecastReady(BaseModel):\n    model_config = ConfigDict(frozen=True, extra="forbid")\n    summary: str\n\nclass ForecastPresentation:\n    def __call__(self, message, context):\n        return AgentVisibleMessageProjection(data=message.data)\n\ndef reduce_forecast(state, message):\n    return state\n\ndef register(ctx):\n    ctx.register_tool_surface("weather")\n\ndef message_definitions(*, scope):\n    return (MessageDefinition(name=parse_message_name("plugin.weather.forecast_ready"), scope=scope, payload=ForecastReady, schema_version=SchemaVersion(1), reducer=reduce_forecast),)\n\nPRESENTER = ForecastPresentation()\n\ndef message_presentations():\n    presenter = PRESENTER\n    return (MessagePresentationRegistration(target=parse_message_name("plugin.weather.forecast_ready"), presentation=MessagePresentation(projector=presenter), visibility=MessageVisibility(audience=ContextBroadcastAudience(), wake=WakeAlways())),)\n'


def weather_message_package() -> tuple[bytes, bytes]:
    manifest = json.dumps(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "weather",
            "version": "1.0.0",
            "description": "Weather messages",
            "extensions": {
                "dev.perdura": {
                    "abi": 1,
                    "entrypoint": "dev.perdura/plugin.py:register",
                    "definitions": [
                        {"name": "plugin.weather.forecast_ready", "schema_version": 1}
                    ],
                }
            },
        }
    ).encode()
    return manifest, canonical_message_package(manifest, WEATHER_ENTRYPOINT)


def canonical_message_package(manifest: bytes, entrypoint: bytes) -> bytes:
    root = process_scratch_for_tests().directory("message-package-")
    (root / "plugin.json").write_bytes(manifest)
    (root / "dev.perdura").mkdir()
    (root / "dev.perdura" / "plugin.py").write_bytes(entrypoint)
    return build_canonical_source_package(root).content


def stored_message_declarations(
    package: VerifiedPluginPackage,
) -> tuple[PluginDeclarationDocument, PluginModulePackage]:
    """Model the completed admission result for exact package reader tests."""
    root = process_scratch_for_tests().directory("message-declarations-")
    root.mkdir(parents=True, exist_ok=True)
    try:
        with ZipFile(BytesIO(package.content)) as archive:
            names = archive.namelist()
            if len(names) != len(set(names)) or any(
                Path(name).is_absolute() or ".." in Path(name).parts for name in names
            ):
                raise ValueError("Invalid package members")
            if "dev.perdura/plugin.py" not in names:
                raise ValueError("missing fixed entries")
            archive.extractall(root)
            manifest = json.loads(archive.read("plugin.json"))
        module_package = PluginModulePackage(
            name=PluginName(manifest["name"]),
            content_digest=PluginContentDigest(package.content_digest),
            root=root,
        )
        definitions, presentations = capture_message_declarations(
            module_package, module="dev.perdura/plugin.py", scope=MessageScope.CONTEXT
        )
        return PluginDeclarationDocument(
            content_digest=module_package.content_digest,
            message_definitions=definitions,
            message_presentations=presentations,
        ), module_package
    except Exception as error:
        raise PluginDefinitionPackageError(str(error)) from error
