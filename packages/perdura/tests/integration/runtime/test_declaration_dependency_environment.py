"""Declaration regeneration and new admission use their own dependency facts."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.abi.json import JsonObject
from perdura.abi.plugin.manifest import PluginManifest
from perdura.app.plugin_host.validation.model import RuleId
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
from perdura.abi.notice.message_definition_schema import stored_message_definition_schema
from perdura.app.plugin_host.validation.model import RuleSeverity
from perdura.infra.plugin.declaration_store import PLUGIN_DECLARATIONS_AREA, declaration_key
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter, build_canonical_source_package
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.plugin import validation_rules
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.infra.runtime.process_scratch import open_process_scratch
from perdura.primitive.identities import PluginName, PluginVersion, SchemaVersion
def main():
    mode, source, cache_path = sys.argv[1:]
    package = build_canonical_source_package(Path(source))
    with InstanceCache.open(Path(cache_path), keep={PLUGIN_DECLARATIONS_AREA: (declaration_key(package.content_digest),)}) as cache:
        roots = PluginPackageRootStore(cache)
        if mode == "recover":
            document = roots.open(package, holds=None).declarations
            (definition,) = document.message_definitions
            print(json.dumps({"definitions": [str(definition.name)], "fields": [field.name for field in stored_message_definition_schema(definition).top_level_fields]}))
        else:
            available = frozenset({(PluginName("foundation"), PluginVersion("1.0.0"))}) if mode != "readmit" else frozenset()
            if mode == "readmit-python":
                validation_rules.distribution_version = lambda package: "0"
            with open_process_scratch(cache) as scratch:
                archive = CanonicalPluginArchiveAdapter(scratch, validate_declarations=roots.declarations.validate_declarations)
                violations = archive.validate_source(package, available_plugins=available)
            print(json.dumps({"errors": [item.rule_id.value for item in violations if item.severity is RuleSeverity.ERROR], "persisted": (roots.declarations.root / declaration_key(package.content_digest) / "declarations.json").is_file()}))
if __name__ == "__main__":
    main()
"""


@dataclass(frozen=True)
class _Scenario:
    script: Path
    source: Path
    admitted_cache: Path

    def run(self, mode: str, cache: Path) -> JsonObject:
        result = subprocess.run(
            [
                sys.executable,
                str(self.script),
                mode,
                str(self.source),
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
    script = tmp_path / "declaration_boundary.py"
    script.write_text(_DRIVER)
    scenario = _Scenario(script, root, tmp_path / "admitted-cache")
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
