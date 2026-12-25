"""What installing a Plugin package finds, and how a finding says to fix it."""

from __future__ import annotations

import json
import multiprocessing
from collections.abc import Iterable
from pathlib import Path

import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot
from helpers.plugin_validation import admit_declarations, validate_plugin
from perdura.app.plugin_host.validation import (
    RuleId,
    RuleSeverity,
    Violation,
)
from perdura.infra.plugin.package_archive import build_canonical_plugin_package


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


def test_ui_bridge_must_explicitly_reference_every_host_bridge_port(
    tmp_path: Path,
) -> None:
    target = _write_plugin(
        tmp_path / "p",
        manifest=_base(
            ui={
                "path": "dashboard/index.html",
                "requires_host_bridge": "perdura.dashboard.bridge.v1",
            }
        ),
        module=_bridge_port_module(),
    )

    violation = _by_rule(
        admit_declarations(target).violations, RuleId.CONTRACT_UI_PORTS
    )

    assert violation.severity is RuleSeverity.ERROR
    assert "calculator.compute" in violation.remediation.problem
    assert "ui.ports" in violation.remediation.fix
    assert (
        violation.remediation.location == "plugin.json:extensions.dev.perdura.ui.ports"
    )


def test_ui_bridge_rejects_unknown_port_reference(tmp_path: Path) -> None:
    target = _write_plugin(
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

    violation = _by_rule(
        admit_declarations(target).violations, RuleId.CONTRACT_UI_PORTS
    )

    assert "calculator.unknown" in violation.remediation.problem
    assert "calculator.compute" in violation.remediation.problem


@pytest.mark.parametrize(
    ("overrides", "named"),
    [
        (
            {
                "schema_url": "https://agent-plugins.org/schemas/0.9.0/plugin.schema.json"
            },
            "schema",
        ),
        ({"description": ""}, "description"),
        ({"entrypoint": "plugin_register"}, "entrypoint"),
        ({"entrypoint": "dev.perdura/plugin.py:"}, "entrypoint"),
        (
            {
                "config": {
                    "required": [{"name": "API_KEY"}],
                    "optional": [{"name": "API_KEY"}],
                }
            },
            "API_KEY",
        ),
        ({"npm_dependencies": ["react"]}, "npm_dependencies"),
    ],
    ids=["schema", "empty", "no-function", "empty-function", "overlap", "frontend"],
)
def test_an_invalid_manifest_is_refused_and_names_its_field(
    tmp_path: Path, overrides: dict[str, object], named: str
) -> None:
    source = _write_plugin(tmp_path / "p", manifest=_base(**overrides))
    with pytest.raises(ValueError, match=named):
        validate_plugin(source)


def test_an_unknown_perdura_field_is_refused(tmp_path: Path) -> None:
    manifest = _base()
    manifest["extensions"]["dev.perdura"]["typo"] = True
    source = _write_plugin(tmp_path / "p", manifest=manifest)
    with pytest.raises(ValueError, match="typo"):
        validate_plugin(source)


def test_a_package_that_cannot_be_read_is_refused(tmp_path: Path) -> None:
    unparsable = _write_plugin(tmp_path / "text", manifest_text="x: [1, 2")
    with pytest.raises(ValueError, match="manifest"):
        validate_plugin(unparsable)
    without_module = _write_plugin(tmp_path / "module", manifest=_base(), module=None)
    with pytest.raises(ValueError, match="requires its module file"):
        validate_plugin(without_module)


# ── Group 3: DEPS ──────────────────────────────────────────────────────────


def test_d1_required_python_dependency_missing(tmp_path: Path) -> None:
    target = _write_plugin(
        tmp_path / "p",
        manifest=_base(
            python_dependencies=[{"package": "nonexistent_pkg_zzz", "version": ">=1"}]
        ),
    )
    violation = _by_rule(validate_plugin(target), RuleId.DEPS_PYTHON_MISSING)
    assert violation.severity is RuleSeverity.ERROR
    assert "nonexistent_pkg_zzz" in violation.remediation.problem


def test_d2_optional_python_dependency_missing_is_warning(tmp_path: Path) -> None:
    target = _write_plugin(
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
    violations = validate_plugin(target)
    violation = _by_rule(violations, RuleId.DEPS_PYTHON_OPTIONAL_MISSING)
    assert violation.severity is RuleSeverity.WARNING
    assert all(v.severity is RuleSeverity.WARNING for v in violations)


def test_d3_required_plugin_dependency_absent(tmp_path: Path) -> None:
    target = _write_plugin(
        tmp_path / "p",
        manifest=_base(plugin_dependencies=[{"name": "im", "version": "1.0.0"}]),
    )
    violation = _by_rule(validate_plugin(target), RuleId.DEPS_PLUGIN_MISSING)
    assert "im" in violation.remediation.problem
    assert "im" in violation.remediation.fix


def test_d4_optional_plugin_dependency_absent_is_warning(tmp_path: Path) -> None:
    target = _write_plugin(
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
    )
    violations = validate_plugin(target)
    violation = _by_rule(violations, RuleId.DEPS_PLUGIN_OPTIONAL_MISSING)
    assert violation.severity is RuleSeverity.WARNING


# ── Group 4: SURFACES ──────────────────────────────────────────────────────


def test_s1_entrypoint_not_callable(tmp_path: Path) -> None:
    target = _write_plugin(tmp_path / "p", manifest=_base(), module="register = 123\n")
    violation = _by_rule(
        validate_plugin(target), RuleId.SURFACE_ENTRYPOINT_NOT_CALLABLE
    )
    assert "register" in violation.remediation.fix


def test_s2_register_raises_is_captured(tmp_path: Path) -> None:
    target = _write_plugin(
        tmp_path / "p",
        manifest=_base(),
        module="def register(ctx):\n    raise KeyError('tool_owner')\n",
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
    target = _write_plugin(tmp_path / "p", manifest=_base(), module=module)
    _by_rule(validate_plugin(target), RuleId.SURFACE_DECLARATION_INVALID)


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
    target = _write_plugin(tmp_path / "p", manifest=_base(), module=module)
    violation = _by_rule(validate_plugin(target), RuleId.CONTRACT_DANGLING_REF)
    assert "ShellSessionHandle" in violation.remediation.problem


# ── Group 6: ENABLEMENT (can it actually be turned on) ─────────────────────


def test_e2_empty_register_is_no_surface_warning(tmp_path: Path) -> None:
    target = _write_plugin(tmp_path / "p", manifest=_base(), module=EMPTY_MODULE)
    violation = _by_rule(validate_plugin(target), RuleId.ENABLE_NO_SURFACE)
    assert violation.severity is RuleSeverity.WARNING


def test_e3_passive_manifest_suppresses_no_surface(tmp_path: Path) -> None:
    target = _write_plugin(
        tmp_path / "p",
        manifest=_base(config={"required": [{"name": "API_KEY"}]}),
        module=EMPTY_MODULE,
    )
    assert RuleId.ENABLE_NO_SURFACE not in _rule_ids(validate_plugin(target))


# ── Happy path ─────────────────────────────────────────────────────────────


def test_h1_well_formed_plugin_has_no_violations(tmp_path: Path) -> None:
    target = _write_plugin(tmp_path / "p", manifest=_base())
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

    assert validate_plugin(plugin_dir) == ()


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
        package.root,
        available_plugins=frozenset(
            (item.manifest.name, item.manifest.version)
            for item in builtin_plugin_package_snapshot()
        ),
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
    target = _write_plugin(tmp_path / "p", manifest=_base(), module=module)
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
    target = _write_plugin(root, manifest=_base(), module=module)
    digest = build_canonical_plugin_package(root).content_digest
    result = admit_declarations(target)
    assert result.violations == ()
    assert result.declarations is not None
    assert result.declarations.content_digest == digest
    assert result.declarations.tools[0].module == "demo"
    assert result.declarations.tools[0].tools[0].contract.name == "ping"
    assert marker.read_text() == "1"


def test_h2_legal_plugin_with_only_optional_gaps(tmp_path: Path) -> None:
    target = _write_plugin(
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
    violations = validate_plugin(target)
    assert violations
    assert all(v.severity is RuleSeverity.WARNING for v in violations)


def test_unknown_manifest_field_warns_with_its_name(tmp_path: Path) -> None:
    manifest = _base()
    manifest["bogus_field"] = 1
    target = _write_plugin(tmp_path / "p", manifest=manifest)

    violations = validate_plugin(target)
    unknown = [v for v in violations if v.rule_id is RuleId.MANIFEST_UNKNOWN_FIELD]
    assert len(unknown) == 1
    assert unknown[0].severity is RuleSeverity.WARNING
    assert "bogus_field" in unknown[0].remediation.problem
    assert unknown[0].remediation.location == "plugin.json:bogus_field"
    assert not any(v.severity is RuleSeverity.ERROR for v in violations)

    clean = _write_plugin(tmp_path / "clean", manifest=_base())
    assert not any(
        v.rule_id is RuleId.MANIFEST_UNKNOWN_FIELD for v in validate_plugin(clean)
    )


# ── Cross-cutting invariants ───────────────────────────────────────────────


def test_x3_a_module_that_raises_on_import_is_a_finding(tmp_path: Path) -> None:
    crash_on_import = _write_plugin(
        tmp_path / "crash",
        manifest=_base(),
        module="raise RuntimeError('boom on import')\n",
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
    target = _write_plugin(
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

    violations = validate_plugin(target)

    assert any(v.rule_id is RuleId.SURFACE_REGISTER_RAISED for v in violations)
    survivors = [
        child for child in multiprocessing.active_children() if child.pid not in before
    ]
    assert survivors == [], (
        "the validator left a child alive; interpreter exit will join it without "
        f"a timeout. survivors={[(c.pid, c.name) for c in survivors]}"
    )
