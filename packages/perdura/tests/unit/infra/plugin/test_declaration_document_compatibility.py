"""Stored declaration documents preserve their revisioned public contract."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from perdura.abi.plugin.declaration_document import (
    PLUGIN_DECLARATION_FORMAT_REVISION,
    decode_plugin_declaration_document,
)
from perdura.abi.plugin.hooks import HookPhase
from perdura.infra.plugin.package_archive import build_canonical_plugin_package

_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "fixtures/persisted/plugin_declarations_1/declarations.json"
)

_FIXTURE_SOURCE = """from perdura.abi.plugin.declaration_document import PluginHookDocument, PluginHookSurfaceDocument
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.hooks import HookPhase, HookResult
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.tool_result import build_plugin_tool_result_definition, build_plugin_tool_result_presentation_registration

NAME = plugin_name("declaration-fixture")
DEFINITION = build_plugin_tool_result_definition(NAME, scope=MessageScope.CONTEXT)
PRESENTATION = build_plugin_tool_result_presentation_registration(NAME)

def message_definitions(*, scope):
    return (DEFINITION.model_copy(update={"scope": scope}),)

def message_presentations():
    return (PRESENTATION,)

class RecordUse:
    name = "record_use"

    async def run(self, value):
        return HookResult()

def make_hook(context):
    return RecordUse()

def register(context):
    context.declare_hook_surface(PluginHookSurfaceDocument(hooks=(PluginHookDocument(
        name="record_use", phase=HookPhase.TOOL_PRE_USE,
        factory=PluginCallableReference(module="dev.perdura/plugin.py", attribute="make_hook"),
        tool_names=frozenset({"example.use"}),
    ),)))
"""


def write_fixture_source_package(root: Path) -> None:
    """Reproducible admission input for the current persisted-format fixture.

    The fixture is copied byte-for-byte from PluginDeclarationStore after
    validate_plugin_declarations admits this canonical package. Provenance
    names the commit containing that producer and hashes its stored bytes.
    """
    extension = root / "dev.perdura"
    extension.mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "declaration-fixture",
                "version": "1.0.0",
                "description": "Persisted declaration fixture",
                "extensions": {
                    "dev.perdura": {
                        "entrypoint": "dev.perdura/plugin.py:register",
                        "definitions": [
                            {
                                "name": "plugin.declaration-fixture.tool_result",
                                "schema_version": 1,
                            }
                        ],
                    }
                },
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    (extension / "plugin.py").write_text(_FIXTURE_SOURCE, encoding="utf-8")


def test_current_declaration_fixture_is_read_without_loading_runtime_code(
    tmp_path: Path,
) -> None:
    source = _FIXTURE.read_bytes()
    write_fixture_source_package(tmp_path / "package")
    package = build_canonical_plugin_package(tmp_path / "package")

    document = decode_plugin_declaration_document(source)

    assert document.content_digest == package.content_digest
    assert document.hooks[0].hooks[0].name == "record_use"
    assert document.hooks[0].hooks[0].phase is HookPhase.TOOL_PRE_USE
    assert document.message_presentations[0].tool_result_plugin == "declaration-fixture"
    assert _FIXTURE.read_bytes() == source


@pytest.mark.parametrize(
    "revision",
    (
        PLUGIN_DECLARATION_FORMAT_REVISION + 1,
        True,
        str(PLUGIN_DECLARATION_FORMAT_REVISION),
        None,
    ),
)
def test_unknown_or_malformed_revision_does_not_change_source(revision: object) -> None:
    original = json.loads(_FIXTURE.read_text())
    original["format_revision"] = revision
    source = json.dumps(original).encode()

    with pytest.raises(ValueError):
        decode_plugin_declaration_document(source)

    assert json.loads(source)["format_revision"] == revision


def test_a_stored_presentation_cannot_omit_its_tool_result_ownership_fact() -> None:
    document = json.loads(_FIXTURE.read_text())
    del document["message_presentations"][0]["tool_result_plugin"]
    source = json.dumps(document).encode()

    with pytest.raises(ValueError, match="tool_result_plugin"):
        decode_plugin_declaration_document(source)

    assert "tool_result_plugin" not in json.loads(source)["message_presentations"][0]
