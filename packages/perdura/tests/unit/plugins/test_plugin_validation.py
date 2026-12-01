"""Behavior tests for the plugin validator.

They assert the
public validate_plugin / validate_plugins behavior — rule_id, severity, and the
remediation quality (problem names actual-vs-expected, structural fixes carry the
concrete target value, locations resolve to file:field or file:line). They never
depend on the spec file or validator internals.
"""

from __future__ import annotations

import json
import multiprocessing
from collections.abc import Iterable
from pathlib import Path

import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot
from perdura.app.plugin_host.validation import (
    RuleId,
    RuleSeverity,
    ValidationTarget,
    Violation,
)
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.infra.plugin.validator import (
    validate_plugin,
    validate_plugin_declarations,
    validate_plugins,
)
from perdura.primitive.identities import PluginName, PluginVersion


def _tool_module(*, tool: str = "ping", module: str = "demo") -> str:
    """A minimal but real plugin module that registers one tool surface."""
    return (
        "from perdura.abi.notice.message import MessageAuthority\n"
        "from perdura.abi.tool.definition import Tool, tool_contract\n"
        "from perdura.abi.tool.specification import (\n"
        "    ToolCallKind,\n"
        "    ToolReturnKind,\n"
        "    ToolTier,\n"
        ")\n"
        "from perdura.abi.tool.specification import ToolGist\n"
        "from perdura.abi.plugin.declarations import "
        "PluginToolSurfaceDeclaration\n"
        "\n"
        "class _DemoTool(Tool):\n"
        "    contract = tool_contract(\n"
        f"        name={tool!r},\n"
        "        description='demo tool',\n"
        f"        signature='{module}.{tool}() -> dict',\n"
        "        tier=ToolTier.SIGNED,\n"
        "        call_kind=ToolCallKind.LOCAL,\n"
        "        return_kind=ToolReturnKind.VALUE,\n"
        "        gist=ToolGist.VALUE,\n"
        "        result_authority=MessageAuthority.RUNTIME,\n"
        "    )\n"
        "\n"
        "    def __call__(self):\n"
        "        return {}\n"
        "\n"
        "def register(ctx):\n"
        "    ctx.declare_tool_surface(\n"
        f"        PluginToolSurfaceDeclaration(module={module!r}, tools=(_DemoTool,))\n"
        "    )\n"
    )


def _bridge_port_module() -> str:
    return (
        "from pydantic import BaseModel\n"
        "from perdura.abi.plugin.context import PluginContext\n"
        "from perdura.abi.plugin.declaration_document import (\n"
        "    PluginPortSurfaceDocument, PluginPortProviderDocument,\n"
        ")\n"
        "from perdura.abi.plugin.module_reference import PluginCallableReference\n"
        "from perdura.abi.plugin.port import (\n"
        "    PluginPort, PluginPortAuth, PluginPortContext,\n"
        ")\n"
        "\n"
        "class _Result(BaseModel, frozen=True):\n"
        "    value: str = 'test'\n"
        "\n"
        "class _Provider:\n"
        "    async def invoke(self, context: PluginPortContext) -> BaseModel:\n"
        "        return _Result(value=str(context.request.get('value', 'test')))\n"
        "\n"
        "def _factory(context):\n"
        "    return _Provider()\n"
        "\n"
        "def register(ctx: PluginContext) -> None:\n"
        "    ctx.declare_port_surface(\n"
        "        PluginPortSurfaceDocument(\n"
        "            ports=(\n"
        "                PluginPort(\n"
        "                    name='calculator.compute',\n"
        "                    input_schema_ref='calculator.ComputeInput',\n"
        "                    output_schema_ref='calculator.ComputeOutput',\n"
        "                    auth_mode=PluginPortAuth.HOST_BRIDGE_TOKEN,\n"
        "                ),\n"
        "            ),\n"
        "            providers=(\n"
        "                PluginPortProviderDocument(\n"
        "                    port_name='calculator.compute',\n"
        "                    factory=PluginCallableReference(\n"
        "                        module='dev.perdura/plugin.py', attribute='_factory'),\n"
        "                    timeout_ms=1000,\n"
        "                ),\n"
        "            ),\n"
        "        )\n"
        "    )\n"
    )


# A legal plugin registers something; an empty register is itself a finding.
GOOD_MODULE = _tool_module()
EMPTY_MODULE = "def register(ctx):\n    return None\n"

_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
_PERDURA_EXTENSION_FIELDS = frozenset(
    {
        "abi",
        "config",
        "definitions",
        "entrypoint",
        "filesystem",
        "hooks",
        "plugin_dependencies",
        "python_dependencies",
        "skills",
        "ui",
        "npm_dependencies",
    }
)


def _write_plugin(
    plugin_dir: Path,
    *,
    manifest: dict | None = None,
    manifest_text: str | None = None,
    module: str | None = GOOD_MODULE,
) -> Path:
    plugin_dir.mkdir(parents=True, exist_ok=True)
    if manifest_text is None:
        manifest_text = json.dumps(manifest, indent=2)
    (plugin_dir / "plugin.json").write_text(manifest_text, encoding="utf-8")
    if module is not None:
        entrypoint_dir = plugin_dir / "dev.perdura"
        entrypoint_dir.mkdir()
        (entrypoint_dir / "plugin.py").write_text(module, encoding="utf-8")
    return plugin_dir


def _base(**overrides: object) -> dict:
    schema_url = overrides.pop("schema_url", _SCHEMA)
    extension = {
        "entrypoint": "dev.perdura/plugin.py:register",
    }
    for field in tuple(overrides):
        if field not in _PERDURA_EXTENSION_FIELDS:
            continue
        extension[field] = overrides.pop(field)
    manifest = {
        "$schema": schema_url,
        "name": "x",
        "version": "1.0.0",
        "description": "d",
        "extensions": {"dev.perdura": extension},
    }
    manifest.update(overrides)
    return manifest


def _rule_ids(violations: Iterable[Violation]) -> set[RuleId]:
    return {violation.rule_id for violation in violations}


def _by_rule(violations: Iterable[Violation], rule_id: RuleId) -> Violation:
    for violation in violations:
        if violation.rule_id is rule_id:
            return violation
    raise AssertionError(
        f"expected a violation with rule_id={rule_id}; "
        f"got {[v.rule_id for v in violations]}"
    )


# ── Group 1: MANIFEST ──────────────────────────────────────────────────────


def test_m1_wrong_schema_url(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(
            tmp_path / "p",
            manifest=_base(
                schema_url="https://agent-plugins.org/schemas/0.9.0/plugin.schema.json"
            ),
        )
    )
    violation = _by_rule(validate_plugin(target), RuleId.MANIFEST_SCHEMA)
    assert violation.severity is RuleSeverity.ERROR
    assert "0.9.0" in violation.remediation.problem
    assert _SCHEMA in violation.remediation.problem


def test_ui_bridge_must_explicitly_reference_every_host_bridge_port(
    tmp_path: Path,
) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(
            tmp_path / "p",
            manifest=_base(
                ui={
                    "path": "dashboard/index.html",
                    "requires_host_bridge": "perdura.dashboard.bridge.v1",
                }
            ),
            module=_bridge_port_module(),
        )
    )

    violation = _by_rule(validate_plugin(target), RuleId.CONTRACT_UI_PORTS)

    assert violation.severity is RuleSeverity.ERROR
    assert "calculator.compute" in violation.remediation.problem
    assert "ui.ports" in violation.remediation.fix
    assert (
        violation.remediation.location == "plugin.json:extensions.dev.perdura.ui.ports"
    )


def test_ui_bridge_rejects_unknown_port_reference(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(
            tmp_path / "p",
            manifest=_base(
                ui={
                    "path": "dashboard/index.html",
                    "requires_host_bridge": "perdura.dashboard.bridge.v1",
                    "ports": ["calculator.unknown"],
                }
            ),
            module=_bridge_port_module(),
        )
    )

    violation = _by_rule(validate_plugin(target), RuleId.CONTRACT_UI_PORTS)

    assert "calculator.unknown" in violation.remediation.problem
    assert "calculator.compute" in violation.remediation.problem


def test_m2_empty_required_field(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(tmp_path / "p", manifest=_base(description=""))
    )
    violation = _by_rule(validate_plugin(target), RuleId.MANIFEST_REQUIRED_FIELD)
    assert violation.severity is RuleSeverity.ERROR
    assert "description" in violation.remediation.problem
    assert "description" in violation.remediation.fix
    assert violation.remediation.location == "plugin.json:description"


def test_m3_entrypoint_missing_colon(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(
            tmp_path / "p", manifest=_base(entrypoint="plugin_register")
        )
    )
    violation = _by_rule(validate_plugin(target), RuleId.MANIFEST_ENTRYPOINT_SYNTAX)
    assert "plugin_register" in violation.remediation.problem
    assert "dev.perdura/plugin.py:function" in violation.remediation.fix
    assert violation.remediation.location == "plugin.json:entrypoint"


def test_m4_entrypoint_empty_half(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(tmp_path / "p", manifest=_base(entrypoint="mymodule:"))
    )
    violation = _by_rule(validate_plugin(target), RuleId.MANIFEST_ENTRYPOINT_SYNTAX)
    assert "dev.perdura/plugin.py:function" in violation.remediation.fix


def test_m5_config_overlap(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(
            tmp_path / "p",
            manifest=_base(
                config={
                    "required": [{"name": "API_KEY"}],
                    "optional": [{"name": "API_KEY"}],
                }
            ),
        )
    )
    violation = _by_rule(validate_plugin(target), RuleId.MANIFEST_CONFIG_OVERLAP)
    assert "API_KEY" in violation.remediation.problem


def test_m6_frontend_install_field(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(
            tmp_path / "p", manifest=_base(npm_dependencies=["react"])
        )
    )
    violation = _by_rule(validate_plugin(target), RuleId.MANIFEST_FRONTEND_FORBIDDEN)
    assert "npm_dependencies" in violation.remediation.problem
    assert "npm_dependencies" in violation.remediation.fix


def test_m7_unparsable_manifest_is_error_not_raise(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(tmp_path / "p", manifest_text="x: [1, 2")
    )
    violations = validate_plugin(target)
    assert isinstance(violations, tuple)
    violation = _by_rule(violations, RuleId.MANIFEST_UNPARSABLE)
    assert violation.remediation.location == "plugin.json"


def test_m8_unknown_manifest_field(tmp_path: Path) -> None:
    manifest = _base()
    manifest["entrypont"] = "typo"
    target = ValidationTarget(
        plugin_dir=_write_plugin(tmp_path / "p", manifest=manifest)
    )
    violation = _by_rule(validate_plugin(target), RuleId.MANIFEST_UNKNOWN_FIELD)
    assert "entrypont" in violation.remediation.problem
    assert violation.severity is RuleSeverity.WARNING


def test_m9_unknown_dev_perdura_field_is_a_blocking_error(tmp_path: Path) -> None:
    manifest = _base()
    extensions = manifest["extensions"]
    assert isinstance(extensions, dict)
    perdura_extension = extensions["dev.perdura"]
    assert isinstance(perdura_extension, dict)
    perdura_extension["typo"] = True
    target = ValidationTarget(
        plugin_dir=_write_plugin(tmp_path / "p", manifest=manifest)
    )

    violations = validate_plugin(target)

    assert any(
        violation.rule_id is RuleId.MANIFEST_UNPARSABLE
        and violation.severity is RuleSeverity.ERROR
        and "typo" in violation.remediation.problem
        for violation in violations
    )
    assert not any(
        violation.rule_id is RuleId.MANIFEST_UNKNOWN_FIELD for violation in violations
    )


# ── Group 2: LAYOUT ────────────────────────────────────────────────────────


def test_l1_entrypoint_module_not_locatable(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(tmp_path / "p", manifest=_base(), module=None)
    )
    violation = _by_rule(
        validate_plugin(target), RuleId.LAYOUT_ENTRYPOINT_MODULE_MISSING
    )
    assert "p" in violation.remediation.problem


def test_l2_manifest_not_at_convention_location(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    violation = _by_rule(
        validate_plugin(ValidationTarget(plugin_dir=empty_dir)),
        RuleId.LAYOUT_MANIFEST_LOCATION,
    )
    assert "plugin.json" in violation.remediation.fix


# ── Group 3: DEPS ──────────────────────────────────────────────────────────


def test_d1_required_python_dependency_missing(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(
            tmp_path / "p",
            manifest=_base(
                python_dependencies=[
                    {"package": "nonexistent_pkg_zzz", "version": ">=1"}
                ]
            ),
        )
    )
    violation = _by_rule(validate_plugin(target), RuleId.DEPS_PYTHON_MISSING)
    assert violation.severity is RuleSeverity.ERROR
    assert "nonexistent_pkg_zzz" in violation.remediation.problem


def test_d2_optional_python_dependency_missing_is_warning(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(
            tmp_path / "p",
            manifest=_base(
                python_dependencies=[
                    {
                        "package": "nonexistent_pkg_zzz",
                        "version": ">=1",
                        "optional": True,
                    }
                ]
            ),
        )
    )
    violations = validate_plugin(target)
    violation = _by_rule(violations, RuleId.DEPS_PYTHON_OPTIONAL_MISSING)
    assert violation.severity is RuleSeverity.WARNING
    assert all(v.severity is RuleSeverity.WARNING for v in violations)


def test_d3_required_plugin_dependency_absent(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(
            tmp_path / "p",
            manifest=_base(plugin_dependencies=[{"name": "im", "version": "1.0.0"}]),
        ),
        available_plugins=frozenset(),
    )
    violation = _by_rule(validate_plugin(target), RuleId.DEPS_PLUGIN_MISSING)
    assert "im" in violation.remediation.problem
    assert "im" in violation.remediation.fix


def test_d4_optional_plugin_dependency_absent_is_warning(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(
            tmp_path / "p",
            manifest=_base(
                plugin_dependencies=[
                    {
                        "name": "absent-optional-plugin",
                        "version": "1.0.0",
                        "optional": True,
                    }
                ]
            ),
        ),
        available_plugins=frozenset(),
    )
    violations = validate_plugin(target)
    violation = _by_rule(violations, RuleId.DEPS_PLUGIN_OPTIONAL_MISSING)
    assert violation.severity is RuleSeverity.WARNING


def test_d5_dependency_cycle(tmp_path: Path) -> None:
    plugin_a = _write_plugin(
        tmp_path / "a",
        manifest=_base(
            name="a",
            plugin_dependencies=[{"name": "b", "version": "1.0.0"}],
        ),
    )
    plugin_b = _write_plugin(
        tmp_path / "b",
        manifest=_base(
            name="b",
            plugin_dependencies=[{"name": "a", "version": "1.0.0"}],
        ),
    )
    available = frozenset(
        {
            (PluginName("a"), PluginVersion("1.0.0")),
            (PluginName("b"), PluginVersion("1.0.0")),
        }
    )
    results = validate_plugins(
        [
            ValidationTarget(plugin_dir=plugin_a, available_plugins=available),
            ValidationTarget(plugin_dir=plugin_b, available_plugins=available),
        ]
    )
    flat = [violation for result in results for violation in result]
    cycle = _by_rule(flat, RuleId.DEPS_CYCLE)
    assert "a" in cycle.remediation.problem
    assert "b" in cycle.remediation.problem


# ── Group 4: SURFACES ──────────────────────────────────────────────────────


def test_s1_entrypoint_not_callable(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(
            tmp_path / "p", manifest=_base(), module="register = 123\n"
        )
    )
    violation = _by_rule(
        validate_plugin(target), RuleId.SURFACE_ENTRYPOINT_NOT_CALLABLE
    )
    assert "register" in violation.remediation.fix


def test_s2_register_raises_is_captured(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(
            tmp_path / "p",
            manifest=_base(),
            module="def register(ctx):\n    raise KeyError('tool_owner')\n",
        )
    )
    violations = validate_plugin(target)
    assert isinstance(violations, tuple)
    violation = _by_rule(violations, RuleId.SURFACE_REGISTER_RAISED)
    assert "KeyError" in violation.remediation.problem
    assert "tool_owner" in violation.remediation.problem
    assert ":" in violation.remediation.location
    assert violation.remediation.location.endswith(":2")


def test_s3_invalid_declaration_schema(tmp_path: Path) -> None:
    module = (
        "def register(ctx):\n"
        "    from perdura.abi.plugin.declarations import "
        "PluginToolSurfaceDeclaration\n"
        "    PluginToolSurfaceDeclaration(tools=('not_a_type',))\n"
    )
    target = ValidationTarget(
        plugin_dir=_write_plugin(tmp_path / "p", manifest=_base(), module=module)
    )
    _by_rule(validate_plugin(target), RuleId.SURFACE_DECLARATION_INVALID)


def test_s4_surface_outside_allowed_set(tmp_path: Path) -> None:
    module = (
        "def register(ctx):\n"
        "    from perdura.abi.plugin.declarations import "
        "PluginToolSurfaceDeclaration\n"
        "    ctx.declare_tool_surface(PluginToolSurfaceDeclaration())\n"
    )
    target = ValidationTarget(
        plugin_dir=_write_plugin(tmp_path / "p", manifest=_base(), module=module),
        allowed_surfaces=frozenset({"im"}),
    )
    violation = _by_rule(validate_plugin(target), RuleId.SURFACE_NOT_ALLOWED)
    assert "tool" in violation.remediation.problem


# ── Group 5: CONTRACTS ─────────────────────────────────────────────────────


def test_c1_dangling_handle_reference(tmp_path: Path) -> None:
    module = (
        "def register(ctx):\n"
        "    from perdura.plugins.builtin.shell.driver import ShellNewSessionTool\n"
        "    from perdura.abi.plugin.declarations import "
        "PluginToolSurfaceDeclaration\n"
        "    ctx.declare_tool_surface(\n"
        "        PluginToolSurfaceDeclaration(tools=(ShellNewSessionTool,))\n"
        "    )\n"
    )
    target = ValidationTarget(
        plugin_dir=_write_plugin(tmp_path / "p", manifest=_base(), module=module)
    )
    violation = _by_rule(validate_plugin(target), RuleId.CONTRACT_DANGLING_REF)
    assert "ShellSessionHandle" in violation.remediation.problem


# ── Group 6: ENABLEMENT (can it actually be turned on) ─────────────────────


def test_e1_tool_conflict_with_existing_plugin(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(
            tmp_path / "p",
            manifest=_base(),
            module=_tool_module(tool="ping", module="demo"),
        ),
        existing_tools=frozenset({"demo.ping"}),
    )
    violation = _by_rule(validate_plugin(target), RuleId.ENABLE_TOOL_CONFLICT)
    assert "demo.ping" in violation.remediation.problem


def test_e2_empty_register_is_no_surface_warning(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(tmp_path / "p", manifest=_base(), module=EMPTY_MODULE)
    )
    violation = _by_rule(validate_plugin(target), RuleId.ENABLE_NO_SURFACE)
    assert violation.severity is RuleSeverity.WARNING


def test_e3_passive_manifest_suppresses_no_surface(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(
            tmp_path / "p",
            manifest=_base(config={"required": [{"name": "API_KEY"}]}),
            module=EMPTY_MODULE,
        )
    )
    assert RuleId.ENABLE_NO_SURFACE not in _rule_ids(validate_plugin(target))


def test_e4_unique_tool_name_has_no_conflict(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(
            tmp_path / "p",
            manifest=_base(),
            module=_tool_module(tool="ping", module="demo"),
        ),
        existing_tools=frozenset({"other.thing"}),
    )
    assert validate_plugin(target) == ()


# ── Happy path ─────────────────────────────────────────────────────────────


def test_h1_well_formed_plugin_has_no_violations(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(tmp_path / "p", manifest=_base())
    )
    assert validate_plugin(target) == ()


def test_h2_entrypoint_imports_its_package_module_relative_to_the_root(
    tmp_path: Path,
) -> None:
    plugin_dir = _write_plugin(
        tmp_path / "p",
        manifest=_base(),
        module="from .tools import register\n",
    )
    (plugin_dir / "tools.py").write_text(GOOD_MODULE, encoding="utf-8")

    assert validate_plugin(ValidationTarget(plugin_dir=plugin_dir)) == ()


@pytest.mark.parametrize(
    "package_name",
    tuple(str(package.manifest.name) for package in builtin_plugin_package_snapshot()),
)
def test_canonical_builtin_package_registers_in_the_real_sandbox(
    package_name: str,
) -> None:
    package = next(
        item
        for item in builtin_plugin_package_snapshot()
        if str(item.manifest.name) == package_name
    )

    findings = validate_plugin(
        ValidationTarget(
            plugin_dir=package.root,
            available_plugins=frozenset(
                (item.manifest.name, item.manifest.version)
                for item in builtin_plugin_package_snapshot()
            ),
        )
    )
    report = json.dumps([item.model_dump(mode="json") for item in findings], indent=2)
    print(report)
    assert not any(item.severity is RuleSeverity.ERROR for item in findings), report


@pytest.mark.parametrize(
    "attempt",
    (
        "ctx.egress(None)",
        "asyncio.run(ctx.shell_runtime.package_command(None, None, None, operation_id='validation'))",
        "asyncio.run(ctx.shell_runtime.open_shell_session(workdir=None, shared_dir=None, context_id=None, run_id=None, process_boundary=None, sandbox_profile=None, process_registry=None))",
    ),
    ids=("network", "package-command", "shell-session"),
)
def test_registration_receives_only_declaration_capabilities(
    tmp_path: Path,
    attempt: str,
) -> None:
    module = "import asyncio\n\ndef register(ctx):\n    " + attempt + "\n"
    target = ValidationTarget(
        plugin_dir=_write_plugin(tmp_path / "p", manifest=_base(), module=module)
    )
    finding = _by_rule(validate_plugin(target), RuleId.SURFACE_REGISTER_RAISED)
    assert finding.severity is RuleSeverity.ERROR
    assert "AttributeError" in finding.remediation.problem


def test_one_validation_returns_its_declarations_without_rerunning_registration(
    tmp_path: Path,
) -> None:
    root = tmp_path / "declarations"
    marker = tmp_path / "registered.txt"
    module = _tool_module() + (
        "\nfrom pathlib import Path\n"
        "original_register = register\n"
        "def register(ctx):\n"
        f"    marker = Path({str(marker)!r})\n"
        "    count = int(marker.read_text()) if marker.exists() else 0\n"
        "    marker.write_text(str(count + 1))\n"
        "    original_register(ctx)\n"
    )
    target = ValidationTarget(
        plugin_dir=_write_plugin(root, manifest=_base(), module=module)
    )
    digest = build_canonical_plugin_package(root).content_digest
    result = validate_plugin_declarations(target, content_digest=digest)
    assert result.violations == ()
    assert result.declarations is not None
    assert result.declarations.content_digest == digest
    assert result.declarations.tools[0].module == "demo"
    assert result.declarations.tools[0].tools[0].contract.name == "ping"
    assert marker.read_text() == "1"


def test_h2_legal_plugin_with_only_optional_gaps(tmp_path: Path) -> None:
    target = ValidationTarget(
        plugin_dir=_write_plugin(
            tmp_path / "p",
            manifest=_base(
                python_dependencies=[
                    {
                        "package": "nonexistent_pkg_zzz",
                        "version": ">=1",
                        "optional": True,
                    }
                ]
            ),
        )
    )
    violations = validate_plugin(target)
    assert violations
    assert all(v.severity is RuleSeverity.WARNING for v in violations)


# ── Cross-cutting invariants ───────────────────────────────────────────────


def test_x1_multiple_problems_all_reported(tmp_path: Path) -> None:
    manifest = _base(
        schema_url="https://agent-plugins.org/schemas/0.9.0/plugin.schema.json",
        entrypoint="nocolon",
    )
    manifest["bogus_field"] = 1
    target = ValidationTarget(
        plugin_dir=_write_plugin(tmp_path / "p", manifest=manifest)
    )
    rule_ids = _rule_ids(validate_plugin(target))
    assert {
        RuleId.MANIFEST_SCHEMA,
        RuleId.MANIFEST_ENTRYPOINT_SYNTAX,
        RuleId.MANIFEST_UNKNOWN_FIELD,
    } <= rule_ids


def test_x2_one_broken_plugin_does_not_break_others(tmp_path: Path) -> None:
    broken = _write_plugin(tmp_path / "bad", manifest_text="x: [1, 2")
    good = _write_plugin(tmp_path / "good", manifest=_base(name="good"))
    results = validate_plugins(
        [
            ValidationTarget(plugin_dir=broken),
            ValidationTarget(plugin_dir=good),
        ]
    )
    assert any(v.rule_id is RuleId.MANIFEST_UNPARSABLE for v in results[0])
    assert results[1] == ()


def test_x3_validator_never_raises(tmp_path: Path) -> None:
    missing = validate_plugin(ValidationTarget(plugin_dir=tmp_path / "nope"))
    assert isinstance(missing, tuple)

    crash_on_import = ValidationTarget(
        plugin_dir=_write_plugin(
            tmp_path / "crash",
            manifest=_base(),
            module="raise RuntimeError('boom on import')\n",
        )
    )
    crash_violations = validate_plugin(crash_on_import)
    assert isinstance(crash_violations, tuple)
    assert any(v.rule_id is RuleId.SURFACE_REGISTER_RAISED for v in crash_violations)


def test_a_child_that_ignores_sigterm_is_still_reaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No validated plugin may leave a live child behind, however it misbehaves.

    `multiprocessing.util._exit_function` joins everything still in
    `active_children()` and passes no timeout, so one surviving child stops the
    interpreter from exiting at all. Nothing reports that as a failure: under
    xdist the worker finishes its tests and never reports, the controller waits
    on it forever, and the run stops a few percent short with every worker idle.
    That is why this asserts on the child table rather than on a return value —
    no observable behaviour of the validator distinguishes the two cases.

    The plugin here blocks SIGTERM, so `terminate()` cannot collect it and only
    the SIGKILL escalation can.
    """
    before = {child.pid for child in multiprocessing.active_children()}
    target = ValidationTarget(
        plugin_dir=_write_plugin(
            tmp_path / "p",
            manifest=_base(),
            module=(
                "import signal\n"
                "import time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "def register(ctx):\n"
                "    time.sleep(3600)\n"
            ),
        )
    )

    violations = validate_plugin(target)

    assert any(v.rule_id is RuleId.SURFACE_REGISTER_RAISED for v in violations)
    survivors = [
        child for child in multiprocessing.active_children() if child.pid not in before
    ]
    assert survivors == [], (
        "the validator left a child alive; interpreter exit will join it without "
        f"a timeout. survivors={[(c.pid, c.name) for c in survivors]}"
    )
