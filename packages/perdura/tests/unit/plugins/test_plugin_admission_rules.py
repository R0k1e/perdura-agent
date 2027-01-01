"""Unit proofs for Plugin layout, topology, surface, conflict and isolation rules."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.plugin_validation import admit_declarations, validate_plugin
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackage
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.app.plugin_host.tool_surfaces import ToolSurfaceRegistry
from perdura.app.plugin_host.validation import RuleId
from perdura.app.plugin_host.validation.topology import resolve_dependency_order
from perdura.infra.plugin.manager import load_plugins
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.plugin.package_archive import build_canonical_plugin_package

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


def _tool_module(
    *, tool: str = "ping", module: str = "demo", description: str = "demo tool"
) -> str:
    return (
        "from perdura.abi.notice.message import MessageAuthority\n"
        "from perdura.abi.tool.definition import Tool, tool_contract\n"
        "from perdura.abi.tool.specification import (\n"
        "    ToolCallKind,\n"
        "    ToolGist,\n"
        "    ToolReturnKind,\n"
        "    ToolTier,\n"
        ")\n"
        "from perdura.abi.plugin.declarations import PluginToolSurfaceDeclaration\n"
        "\n"
        "class _DemoTool(Tool):\n"
        "    contract = tool_contract(\n"
        f"        name={tool!r},\n"
        f"        description={description!r},\n"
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


def _base(**overrides: object) -> dict[str, object]:
    extension: dict[str, object] = {"entrypoint": "dev.perdura/plugin.py:register"}
    for field in tuple(overrides):
        if field in _PERDURA_EXTENSION_FIELDS:
            extension[field] = overrides.pop(field)
    manifest: dict[str, object] = {
        "$schema": _SCHEMA,
        "name": "x",
        "version": "1.0.0",
        "description": "d",
        "extensions": {"dev.perdura": extension},
    }
    manifest.update(overrides)
    return manifest


def _write_plugin(
    plugin_dir: Path,
    *,
    manifest: dict[str, object],
    module: str = "",
) -> Path:
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )
    entrypoint_dir = plugin_dir / "dev.perdura"
    entrypoint_dir.mkdir()
    (entrypoint_dir / "plugin.py").write_text(
        module or _tool_module(), encoding="utf-8"
    )
    return plugin_dir


def test_l2_manifest_not_at_convention_location_is_refused(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(ValueError, match=r"plugin\.json"):
        validate_plugin(empty_dir)


def test_d5_dependency_order_and_cycle_detection() -> None:
    ordered, cyclic = resolve_dependency_order(
        ("app", "mid", "base"),
        {"app": frozenset({"mid"}), "mid": frozenset({"base"})},
    )
    assert ordered == ("base", "mid", "app")
    assert cyclic == ()

    ordered_with_cycle, cyclic_names = resolve_dependency_order(
        ("leaf", "a", "b"),
        {"a": frozenset({"b"}), "b": frozenset({"a"})},
    )
    assert ordered_with_cycle == ("leaf",)
    assert cyclic_names == ("a", "b")


def test_s4_surface_outside_allowed_set_is_not_admitted(tmp_path: Path) -> None:
    target = _write_plugin(tmp_path / "p", manifest=_base(name="tool-only"))
    package = build_canonical_plugin_package(target)
    admitted = admit_declarations(target)
    assert admitted.declarations is not None
    runtime_package = PluginPackage(
        manifest=package.manifest,
        root=target,
        content=package.content,
        content_digest=package.content_digest,
        declarations=admitted.declarations,
    )
    registry = PluginRegistry()
    host_context = PluginContext(
        plugin_name="host",
        registry=registry,
        allowed_surfaces=frozenset({PluginSurface.IM}),
    )

    plugin_context = host_context.for_plugin(package.manifest.name)
    plugin_context.apply_document(
        admitted.declarations,
        package=runtime_package.module,
        resolve_reference=PLUGIN_MODULE_LOADER.resolve,
        load_module=PLUGIN_MODULE_LOADER.load_module,
    )

    assert plugin_context.installed_surfaces(admitted.declarations) == frozenset()
    assert registry.iter_tool_specs() == ()


def test_e1_tool_conflict_with_existing_plugin_is_refused(tmp_path: Path) -> None:
    first = _write_plugin(
        tmp_path / "p1",
        manifest=_base(name="first-plugin"),
        module=_tool_module(tool="ping", module="demo", description="first tool"),
    )
    second = _write_plugin(
        tmp_path / "p2",
        manifest=_base(name="second-plugin"),
        module=_tool_module(tool="ping", module="demo", description="conflicting tool"),
    )
    first_decl = admit_declarations(first).declarations
    second_decl = admit_declarations(second).declarations
    assert first_decl is not None and second_decl is not None

    surfaces = ToolSurfaceRegistry()
    surfaces.register_tool_surface(first_decl.tools[0], owner="first-plugin")

    with pytest.raises(ValueError, match=r"demo\.ping"):
        surfaces.register_tool_surface(second_decl.tools[0], owner="second-plugin")


def test_e4_unique_tool_names_register_without_conflict(tmp_path: Path) -> None:
    first = _write_plugin(
        tmp_path / "p1",
        manifest=_base(name="first-plugin"),
        module=_tool_module(tool="ping", module="demo"),
    )
    second = _write_plugin(
        tmp_path / "p2",
        manifest=_base(name="second-plugin"),
        module=_tool_module(tool="thing", module="other"),
    )
    first_decl = admit_declarations(first).declarations
    second_decl = admit_declarations(second).declarations
    assert first_decl is not None and second_decl is not None

    surfaces = ToolSurfaceRegistry()
    surfaces.register_tool_surface(first_decl.tools[0], owner="first-plugin")
    surfaces.register_tool_surface(second_decl.tools[0], owner="second-plugin")

    assert {spec.qualified_name for spec in surfaces.iter_tool_specs()} == {
        "demo.ping",
        "other.thing",
    }


def test_x1_multiple_dependency_problems_all_reported(tmp_path: Path) -> None:
    target = _write_plugin(
        tmp_path / "multi",
        manifest=_base(
            python_dependencies=[{"package": "nonexistent_pkg_zzz", "version": ">=1"}],
            plugin_dependencies=[{"name": "missing-dep", "version": "1.0.0"}],
        ),
    )

    rule_ids = {violation.rule_id for violation in validate_plugin(target)}

    assert {RuleId.DEPS_PYTHON_MISSING, RuleId.DEPS_PLUGIN_MISSING} <= rule_ids


def test_x2_one_broken_plugin_does_not_break_others(tmp_path: Path) -> None:
    broken_dir = _write_plugin(
        tmp_path / "broken",
        manifest=_base(
            name="broken-plugin",
            plugin_dependencies=[{"name": "absent-dep", "version": "1.0.0"}],
        ),
    )
    good_dir = _write_plugin(
        tmp_path / "good",
        manifest=_base(name="good-plugin"),
        module=_tool_module(tool="ok", module="good"),
    )
    broken_pkg = build_canonical_plugin_package(broken_dir)
    good_pkg = build_canonical_plugin_package(good_dir)
    good_decl = admit_declarations(good_dir).declarations
    assert good_decl is not None

    registry = PluginRegistry()
    statuses = load_plugins(
        PluginContext(plugin_name="host", registry=registry),
        (
            PluginPackage(
                manifest=broken_pkg.manifest,
                root=broken_dir,
                content=broken_pkg.content,
                content_digest=broken_pkg.content_digest,
                declarations=None,
            ),
            PluginPackage(
                manifest=good_pkg.manifest,
                root=good_dir,
                content=good_pkg.content,
                content_digest=good_pkg.content_digest,
                declarations=good_decl,
            ),
        ),
    )

    assert [status.status for status in statuses] == [
        PluginLoadStatus.FAILED,
        PluginLoadStatus.LOADED,
    ]
    assert {spec.qualified_name for spec in registry.iter_tool_specs()} == {"good.ok"}
