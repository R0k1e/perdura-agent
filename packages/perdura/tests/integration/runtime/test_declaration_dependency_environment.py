"""Declaration regeneration and new admission use their own dependency facts."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.abi.json import JsonObject
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.app.plugin_host.validation.model import RuleId
from perdura.infra.plugin.package_archive import build_canonical_source_package
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextDefinitionPin,
    ContextRecord,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.plugin_catalog import PluginCatalogPackage
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.primitive.identities import ContextId, MessageId, ResourceId
from pydantic import TypeAdapter

pytestmark = pytest.mark.contract_family("runtime.plugins")

_SOURCE = """from pydantic import BaseModel, ConfigDict
from perdura.abi.notice.message_definition import MessageDefinition
from perdura.abi.notice.message_name import parse_message_name
from perdura.primitive.identities import SchemaVersion
class Ready(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    city: str
def reduce_ready(state, message):
    return state
def register(ctx):
    return None
def message_definitions(*, scope):
    return (MessageDefinition(name=parse_message_name("plugin.coldmetadata.ready"), scope=scope, payload=Ready, schema_version=SchemaVersion(1), reducer=reduce_ready),)
def message_presentations():
    return ()
"""

_DRIVER = """from pathlib import Path
import asyncio
import json
import sys
from perdura.abi.notice.message_definition_schema import message_definition_schema
from perdura.app.plugin_host.validation.model import RuleSeverity
from perdura.infra.plugin.declaration_store import PLUGIN_DECLARATIONS_AREA, declaration_key
from perdura.infra.plugin.message_definition_package import PinnedPluginMessageDefinitionPublicationLoader, StoredPluginMessageDeclarationReader, VerifiedPluginPackage
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter, build_canonical_source_package
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.plugin import validation_rules
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.infra.runtime.process_scratch import open_process_scratch
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.state import ContextState
from types import SimpleNamespace
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.primitive.identities import PluginName, PluginVersion, SchemaVersion
class Reader:
    def __init__(self, package):
        self.package = package
    def read_verified(self, resource_id, state):
        return VerifiedPluginPackage(resource_id=resource_id, content=self.package.content, content_digest=str(self.package.content_digest))
def main():
    mode, source, state_file, cache_path = sys.argv[1:]
    package = build_canonical_source_package(Path(source))
    stored = json.loads(Path(state_file).read_bytes())
    catalog = SimpleNamespace(plugins=InstancePluginState.model_validate(stored["plugins"]))
    context = ContextState.model_validate(stored["context"])
    with InstanceCache.open(Path(cache_path), keep={PLUGIN_DECLARATIONS_AREA: (declaration_key(package.content_digest),)}) as cache:
        roots = PluginPackageRootStore(cache)
        if mode in {"recover", "history"}:
            loader = PinnedPluginMessageDefinitionPublicationLoader(Reader(package), frozenset(), declarations=StoredPluginMessageDeclarationReader(roots), instance_catalog=lambda: catalog)
            artifacts = asyncio.run(loader.load_current(context))
            if mode == "history":
                unbound = context.model_copy(update={"record": context.record.model_copy(update={"declarations": ContextDeclarations()})})
                assert asyncio.run(loader.load_current(unbound)).definitions == ()
                roots.reclaim()
                decoded = artifacts.definitions[0].decode_payload({"city": "Oslo"}, from_version=SchemaVersion(1))
                source_root = roots.root / str(package.content_digest)
            else:
                print(json.dumps({"definitions": [str(item.name) for item in artifacts.definitions], "fields": [field.name for field in message_definition_schema(artifacts.definitions[0]).top_level_fields]}))
        else:
            available = frozenset({(PluginName("foundation"), PluginVersion("1.0.0"))}) if mode != "readmit" else frozenset()
            if mode == "readmit-python":
                validation_rules.distribution_version = lambda package: "0"
            with open_process_scratch(cache) as scratch:
                archive = CanonicalPluginArchiveAdapter(scratch, validate_declarations=roots.declarations.validate_declarations)
                violations = archive.validate_source(package, available_plugins=available)
            print(json.dumps({"errors": [item.rule_id.value for item in violations if item.severity is RuleSeverity.ERROR], "persisted": (roots.declarations.root / declaration_key(package.content_digest) / "declarations.json").is_file()}))
    if mode == "history":
        with InstanceCache.open(Path(cache_path)):
            print(json.dumps({"decoded": decoded.model_dump(), "retained_after_close": source_root.is_dir()}))
if __name__ == "__main__":
    main()
"""


@dataclass(frozen=True)
class _Scenario:
    script: Path
    source: Path
    state: Path
    admitted_cache: Path

    def run(self, mode: str, cache: Path) -> JsonObject:
        result = subprocess.run(
            [
                sys.executable,
                str(self.script),
                mode,
                str(self.source),
                str(self.state),
                str(cache),
            ],
            check=False,
            capture_output=True,
            text=True,
            env=subprocess_environment(),
            timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return TypeAdapter(JsonObject).validate_json(result.stdout)


@pytest.fixture
def admitted_package(tmp_path: Path) -> _Scenario:
    root = tmp_path / "source"
    (root / "dev.perdura").mkdir(parents=True)
    (root / "dev.perdura" / "plugin.py").write_text(_SOURCE)
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "coldmetadata",
            "version": "1.0.0",
            "description": "Cold declaration recovery",
            "extensions": {
                "dev.perdura": {
                    "abi": 1,
                    "entrypoint": "dev.perdura/plugin.py:register",
                    "plugin_dependencies": [{"name": "foundation", "version": "1.0.0"}],
                    "python_dependencies": [{"package": "pydantic", "version": ">=2"}],
                    "definitions": [
                        {"name": "plugin.coldmetadata.ready", "schema_version": 1}
                    ],
                }
            },
        }
    )
    (root / "plugin.json").write_text(manifest.model_dump_json(by_alias=True))
    package = build_canonical_source_package(root)
    binding = PluginBinding(
        name=package.manifest.name,
        version=package.manifest.version,
        content_digest=package.content_digest,
        binding_message_id=MessageId("binding"),
    )
    catalog = PluginCatalogPackage(
        name=package.manifest.name,
        version=package.manifest.version,
        content_digest=package.content_digest,
        package_id=ResourceId("package"),
        manifest=package.manifest,
        admission_message_id=MessageId("admission"),
        admitted_for=None,
    )
    context = ContextState(
        record=ContextRecord(
            context_id=ContextId("bound"),
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Bound",
            instructions="",
            declarations=ContextDeclarations(plugin_bindings=(binding,)),
        ),
        definition_pins=(ContextDefinitionPin.from_binding(binding),),
    )
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "plugins": InstancePluginState(packages=(catalog,)).model_dump(
                    mode="json", by_alias=True
                ),
                "context": context.model_dump(mode="json", by_alias=True),
            }
        )
    )
    script = tmp_path / "declaration_boundary.py"
    script.write_text(_DRIVER)
    scenario = _Scenario(script, root, state_path, tmp_path / "admitted-cache")
    result = scenario.run("admit", scenario.admitted_cache)
    assert result == {"errors": [], "persisted": True}
    return scenario


def test_pinned_metadata_regenerates_missing_document_without_catalog_dependencies(
    admitted_package: _Scenario,
    tmp_path: Path,
) -> None:
    recovered = admitted_package.run("recover", tmp_path / "cold-cache")
    assert recovered == {
        "definitions": ["plugin.coldmetadata.ready"],
        "fields": ["city"],
    }


def test_historical_message_first_decode_keeps_source_until_the_loader_owns_it(
    admitted_package: _Scenario,
    tmp_path: Path,
) -> None:
    recovered = admitted_package.run("history", tmp_path / "history-cache")
    assert recovered == {
        "decoded": {"city": "Oslo"},
        "retained_after_close": True,
    }


@pytest.mark.parametrize(
    "mode,missing",
    [
        ("readmit", RuleId.DEPS_PLUGIN_MISSING),
        ("readmit-python", RuleId.DEPS_PYTHON_MISSING),
    ],
)
def test_new_source_admission_checks_dependencies_again_with_cached_document(
    admitted_package: _Scenario,
    mode: str,
    missing: RuleId,
) -> None:
    refused = admitted_package.run(mode, admitted_package.admitted_cache)
    assert refused == {"errors": [missing.value], "persisted": True}
