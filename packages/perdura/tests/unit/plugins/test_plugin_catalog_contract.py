"""Canonical Catalog and Context binding facts reject the removed origin field."""

import pytest
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import PluginBinding
from perdura.kernel.context.plugin_commands import ContextPluginBound
from perdura.kernel.instance.plugin_catalog import PluginCatalogPackage
from perdura.kernel.instance.plugin_messages import InstancePluginAdmitted
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    ResourceId,
)
from pydantic import ValidationError


def _manifest() -> PluginManifest:
    return PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "weather",
            "version": "1.0.0",
            "description": "Weather tools.",
            "extensions": {
                "dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}
            },
        }
    )


def _admission():
    return InstancePluginAdmitted(
        name=PluginName("weather"),
        version=PluginVersion("1.0.0"),
        content_digest=PluginContentDigest("b" * 64),
        package_id=ResourceId("package-weather"),
        manifest=_manifest().model_dump(mode="json", by_alias=True),
        admitted_for=None,
    )


def test_catalog_rejects_the_removed_persisted_origin_field() -> None:
    valid = PluginCatalogPackage(
        **_admission().model_dump(by_alias=True),
        admission_message_id=MessageId("install-weather"),
    )
    assert PluginCatalogPackage.model_validate(valid.model_dump(by_alias=True)) == valid
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        PluginCatalogPackage.model_validate(
            {**valid.model_dump(by_alias=True), "origin": "external"}
        )


@pytest.mark.parametrize("payload_type", [InstancePluginAdmitted, ContextPluginBound])
def test_persisted_plugin_messages_reject_the_removed_origin_field(
    payload_type,
) -> None:
    valid = (
        _admission()
        if payload_type is InstancePluginAdmitted
        else ContextPluginBound(
            context_id=ContextId("weather-context"),
            expected_revision=0,
            binding=PluginBinding(
                name=PluginName("weather"),
                version=PluginVersion("1.0.0"),
                content_digest=PluginContentDigest("b" * 64),
                binding_message_id=MessageId("bound"),
            ),
        )
    )
    assert payload_type.model_validate(valid.model_dump(by_alias=True)) == valid
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        payload_type.model_validate(
            {**valid.model_dump(by_alias=True), "origin": "external"}
        )
