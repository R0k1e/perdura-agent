from __future__ import annotations

import pytest
from perdura.abi.json import is_string_object_dict
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ui import UiView
from pydantic import ValidationError

_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"


def _manifest_payload() -> dict[str, object]:
    return {
        "$schema": _SCHEMA,
        "name": "example",
        "version": "0.1.0",
        "description": "Example plugin",
        "author": {
            "name": "Example Author",
            "email": "author@example.com",
            "url": "https://example.com/author",
        },
        "homepage": "https://example.com",
        "repository": "https://github.com/example/plugin",
        "license": "MIT",
        "keywords": ["example", "portable"],
        "extensions": {
            "dev.perdura": {
                "abi": 1,
                "entrypoint": "dev.perdura/plugin.py:register",
                "config": {
                    "required": [
                        {
                            "name": "PERDURA_EXAMPLE_TOKEN",
                            "description": "Token used by the example plugin",
                        }
                    ]
                },
                "ui": {
                    "icon": "chart",
                    "path": "dashboard/index.html",
                },
            }
        },
    }


def _nested_mapping(payload: dict[str, object], key: str) -> dict[str, object]:
    value = payload.get(key)
    if not is_string_object_dict(value):
        raise ValueError(f"test manifest payload field {key!r} must be an object")
    return value


def test_plugin_manifest_accepts_agent_plugins_envelope() -> None:
    manifest = PluginManifest.model_validate(_manifest_payload())

    assert manifest.schema_url == _SCHEMA
    assert manifest.name == "example"
    assert manifest.version == "0.1.0"
    assert manifest.author is not None
    assert manifest.author.name == "Example Author"
    assert manifest.keywords == ("example", "portable")
    assert manifest.extensions is not None
    assert manifest.extensions.dev_perdura is not None
    assert (
        manifest.extensions.dev_perdura.entrypoint == "dev.perdura/plugin.py:register"
    )
    assert not hasattr(manifest, "skills")


def test_plugin_manifest_keeps_existing_downstream_domain_views() -> None:
    manifest = PluginManifest.model_validate(_manifest_payload())

    assert manifest.abi == 1
    assert manifest.entrypoint == "dev.perdura/plugin.py:register"
    assert manifest.config.required[0].name == "PERDURA_EXAMPLE_TOKEN"
    assert manifest.ui == UiView(
        icon="chart",
        path="dashboard/index.html",
    )


def test_plugin_manifest_serializes_private_fields_under_extension_namespace() -> None:
    manifest = PluginManifest.model_validate(_manifest_payload())

    serialized = manifest.model_dump(by_alias=True, exclude_none=True, mode="json")

    assert serialized["$schema"] == _SCHEMA
    assert serialized["extensions"]["dev.perdura"]["entrypoint"] == (
        "dev.perdura/plugin.py:register"
    )


def test_plugin_manifest_requires_explicit_version_for_native_packages() -> None:
    payload = _manifest_payload()
    del payload["version"]

    with pytest.raises(ValidationError, match="version"):
        PluginManifest.model_validate(payload)


def test_plugin_manifest_projection_ignores_unknown_portable_fields() -> None:
    payload = _manifest_payload()
    payload["registry"] = {"url": "https://registry.example.com"}

    assert PluginManifest.model_validate(payload).name == "example"


@pytest.mark.parametrize(
    ("field", "payload"),
    (
        (
            "schema_url",
            {
                "schema_url": _SCHEMA,
            },
        ),
        (
            "dev_perdura",
            {
                "extensions": {
                    "dev_perdura": {
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                }
            },
        ),
    ),
)
def test_plugin_manifest_rejects_python_field_names_in_wire_documents(
    field: str,
    payload: dict[str, object],
) -> None:
    document = _manifest_payload()
    if field == "schema_url":
        del document["$schema"]
    document.update(payload)

    with pytest.raises(ValidationError, match="wire key"):
        PluginManifest.model_validate(document)


def test_plugin_manifest_allows_python_field_names_only_during_internal_rehydration() -> (
    None
):
    document = _manifest_payload()
    del document["$schema"]
    document["schema_url"] = _SCHEMA

    manifest = PluginManifest.model_validate(
        document,
        context={"perdura_internal_revalidation": True},
    )

    assert manifest.schema_url == _SCHEMA


@pytest.mark.parametrize(
    "legacy_field",
    (
        "api_version",
        "abi",
        "entrypoint",
        "skills",
        "definitions",
        "filesystem",
        "config",
        "python_dependencies",
        "plugin_dependencies",
        "ui",
    ),
)
def test_plugin_manifest_rejects_legacy_top_level_private_fields(
    legacy_field: str,
) -> None:
    payload = _manifest_payload()
    payload[legacy_field] = {} if legacy_field != "entrypoint" else "plugin:register"

    with pytest.raises(ValidationError, match="forbidden top-level"):
        PluginManifest.model_validate(payload)


def test_plugin_manifest_rejects_perdura_extension_unknown_fields() -> None:
    payload = _manifest_payload()
    extension = _nested_mapping(payload, "extensions")
    perdura_extension = _nested_mapping(extension, "dev.perdura")
    perdura_extension["typo"] = True

    with pytest.raises(ValidationError, match="extra_forbidden"):
        PluginManifest.model_validate(payload)


def test_plugin_manifest_rejects_manifest_skill_declarations() -> None:
    payload = _manifest_payload()
    extension = _nested_mapping(payload, "extensions")
    perdura_extension = _nested_mapping(extension, "dev.perdura")
    perdura_extension["skills"] = [
        {
            "name": "review-code",
            "description": "Review code.",
            "entrypoint": "skills/review-code/SKILL.md",
        }
    ]

    with pytest.raises(ValidationError, match="extra_forbidden"):
        PluginManifest.model_validate(payload)


def test_plugin_manifest_rejects_non_dev_perdura_entrypoint_syntax() -> None:
    payload = _manifest_payload()
    extension = _nested_mapping(payload, "extensions")
    perdura_extension = _nested_mapping(extension, "dev.perdura")
    perdura_extension["entrypoint"] = "plugin:register"

    with pytest.raises(ValidationError, match=r"dev\.perdura/plugin\.py"):
        PluginManifest.model_validate(payload)


def test_plugin_manifest_rejects_frontend_install_fields() -> None:
    payload = _manifest_payload()
    extension = _nested_mapping(payload, "extensions")
    perdura_extension = _nested_mapping(extension, "dev.perdura")
    perdura_extension["npm_dependencies"] = ["react"]

    with pytest.raises(
        ValidationError,
        match="frontend install fields are forbidden",
    ):
        PluginManifest.model_validate(payload)


@pytest.mark.parametrize(
    ("case_value_1", "case_value_2", "case_value_3"),
    [
        pytest.param(
            "pnpm",
            "package_manager",
            "PluginPerduraExtension\\.ui frontend install fields are forbidden",
            id="plugin_manifest_rejects_ui_frontend_install_fields",
        ),
        pytest.param(
            "example",
            "id",
            "extra_forbidden",
            id="removed_ui_identity_fields_are_rejected",
        ),
    ],
)
def test_plugin_manifest_rejects_ui_frontend_install_fields(
    case_value_1: str, case_value_2: str, case_value_3: str
) -> None:
    payload = _manifest_payload()
    extension = _nested_mapping(payload, "extensions")
    perdura_extension = _nested_mapping(extension, "dev.perdura")
    ui = _nested_mapping(perdura_extension, "ui")
    ui[case_value_2] = case_value_1
    with pytest.raises(ValidationError, match=case_value_3):
        PluginManifest.model_validate(payload)


def test_message_definitions_use_the_fixed_package_entrypoint() -> None:
    payload = _manifest_payload()
    extension = _nested_mapping(payload, "extensions")
    perdura_extension = _nested_mapping(extension, "dev.perdura")
    perdura_extension["definitions"] = [
        {
            "name": "plugin.example.forecast_ready",
            "schema_version": 1,
        }
    ]

    manifest = PluginManifest.model_validate(payload)

    assert manifest.entrypoint == "dev.perdura/plugin.py:register"
    assert tuple(str(item.name) for item in manifest.definitions) == (
        "plugin.example.forecast_ready",
    )


def test_plugin_manifest_is_frozen_at_both_envelope_and_extension_boundaries() -> None:
    manifest = PluginManifest.model_validate(_manifest_payload())

    with pytest.raises(ValidationError):
        field_name = "name"
        setattr(manifest, field_name, "changed")
    with pytest.raises(ValidationError):
        assert manifest.extensions is not None
        assert manifest.extensions.dev_perdura is not None
        field_name = "abi"
        setattr(manifest.extensions.dev_perdura, field_name, 2)
