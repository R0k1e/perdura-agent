"""Pure application authority for deterministic Plugin draft scaffolds."""

from __future__ import annotations

import json
from enum import StrEnum
from importlib.resources import files

from perdura.abi import __abi__ as ABI_VERSION
from perdura.abi.execution.plugin_operations import PluginAppTemplate
from perdura.abi.json import JsonObject, JsonValue
from perdura.primitive.identities import PluginName, PluginVersion
from pydantic import BaseModel, ConfigDict, Field


class PluginScaffoldCapability(StrEnum):
    DASHBOARD = "dashboard"


class PluginScaffoldRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    capabilities: tuple[PluginScaffoldCapability, ...] = ()
    template: PluginAppTemplate | None = None


class PluginScaffoldFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    relative_path: str = Field(min_length=1)
    content: str


class PluginScaffold(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    files: tuple[PluginScaffoldFile, ...] = Field(min_length=1)


def render_plugin_scaffold(request: PluginScaffoldRequest) -> PluginScaffold:
    name = str(request.name)
    template = request.template
    dashboard_enabled = (
        template is not None
        or PluginScaffoldCapability.DASHBOARD in request.capabilities
    )
    extension: JsonObject = {"abi": ABI_VERSION}
    rendered_files: tuple[PluginScaffoldFile, ...] = ()
    if dashboard_enabled:
        port = f"{name}.status"
        script = "commands/state.py"
        ports: list[JsonValue] = [port]
        commands: list[JsonValue] = [
            {
                "name": port,
                "spawn": {"command": ["python3"], "timeout": 5},
                "script": script,
            }
        ]
        view: JsonObject = {
            "title": {
                "glance": "Daily brief",
                "manage": "Training log",
                "tool": "Distance converter",
            }.get(str(template), name.replace("-", " ").title()),
            "commands": commands,
        }
        if template is PluginAppTemplate.OWN_PAGE:
            view["page_files"] = [
                "dashboard/index.html",
                "dashboard/app.js",
                "dashboard/style.css",
            ]
        else:
            view["widget"] = "form" if template is None else str(template)
        script_template = "state.py.txt"
        if template is PluginAppTemplate.LIST:
            refresh = f"{name}.refresh"
            ports.append(refresh)
            commands.append(
                {
                    "name": refresh,
                    "spawn": {
                        "command": ["python3"],
                        "timeout": 5,
                        "env": [["APP_ACTION", "refresh"]],
                    },
                    "script": script,
                }
            )
            view["list_page"] = {
                "status": port,
                "actions": [{"label": "Refresh", "command": refresh}],
            }
            script_template = "list_state.py.txt"
        extension["ui"] = {
            "path": "dashboard/index.html",
            "requires_host_bridge": "perdura.dashboard.bridge.v1",
            "ports": ports,
            "command_app": view,
        }
        if template is None:
            sample = "{}"
        elif template is PluginAppTemplate.OWN_PAGE:
            sample = '{"items": ["First item", "Second item"]}'
        else:
            sample = plugin_template_file(f"{template}.json").strip()
        if template is PluginAppTemplate.OWN_PAGE:
            rendered_files += (
                PluginScaffoldFile(
                    relative_path="dashboard/index.html",
                    content=plugin_template_file("own_page.html"),
                ),
                PluginScaffoldFile(
                    relative_path="dashboard/app.js",
                    content=plugin_template_file("own_page.js").replace(
                        "__PORT__", json.dumps(port)
                    ),
                ),
                PluginScaffoldFile(
                    relative_path="dashboard/style.css",
                    content=plugin_template_file("own_page.css"),
                ),
            )
        rendered_files += (
            PluginScaffoldFile(
                relative_path=script,
                content=plugin_template_file(script_template).replace(
                    "__SAMPLE__", repr(sample)
                ),
            ),
        )
    manifest: JsonObject = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": name,
        "version": str(request.version),
        "description": f"Workspace plugin draft for {name}",
        "extensions": {"dev.perdura": extension},
    }
    return PluginScaffold(
        name=request.name,
        version=request.version,
        files=(
            PluginScaffoldFile(
                relative_path="plugin.json",
                content=f"{json.dumps(manifest, ensure_ascii=False, indent=2)}\n",
            ),
            *rendered_files,
        ),
    )


def plugin_template_file(filename: str) -> str:
    return (
        files("perdura.app")
        .joinpath("plugin_templates", filename)
        .read_text(encoding="utf-8")
    )


__all__ = [
    "PluginScaffold",
    "PluginScaffoldCapability",
    "PluginScaffoldFile",
    "PluginScaffoldRequest",
    "render_plugin_scaffold",
]
