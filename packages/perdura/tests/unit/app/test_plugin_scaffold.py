from __future__ import annotations

import pytest
from perdura.abi.execution.plugin_operations import PluginAppTemplate
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ui import CommandAppView, CommandAppWidget
from perdura.app.command_app_assets import read_command_app_asset
from perdura.app.plugin_scaffold import (
    PluginScaffoldCapability,
    PluginScaffoldRequest,
    render_plugin_scaffold,
)
from perdura.primitive.identities import PluginName, PluginVersion
from pydantic import ValidationError


def test_plugin_scaffold_is_frozen_and_has_a_deterministic_command_binding() -> None:
    request = PluginScaffoldRequest(
        name=PluginName("calculator"),
        version=PluginVersion("1.0.0"),
        capabilities=(PluginScaffoldCapability.DASHBOARD,),
    )

    first = render_plugin_scaffold(request)
    second = render_plugin_scaffold(request)
    assert first == second

    files = {file.relative_path: file.content for file in first.files}
    manifest = PluginManifest.model_validate_json(files["plugin.json"])
    assert manifest.name == request.name
    assert manifest.version == request.version
    assert manifest.ui is not None
    assert manifest.ui.command_app is not None
    (command,) = manifest.ui.command_app.commands
    assert manifest.ui.command_app.widget is CommandAppWidget.FORM
    assert manifest.ui.ports == (command.name,)
    assert command.script in files

    with pytest.raises(ValidationError, match="frozen"):
        first.__setattr__("files", ())


def test_plugin_scaffold_omits_dashboard_without_dashboard_capability() -> None:
    scaffold = render_plugin_scaffold(
        PluginScaffoldRequest(
            name=PluginName("calculator"),
            version=PluginVersion("1.0.0"),
        )
    )
    manifest = PluginManifest.model_validate_json(
        next(
            file.content
            for file in scaffold.files
            if file.relative_path == "plugin.json"
        )
    )
    assert manifest.ui is None


def test_list_page_binds_labelled_controls_to_declared_ports() -> None:
    scaffold = render_plugin_scaffold(
        PluginScaffoldRequest(
            name=PluginName("feed"),
            version=PluginVersion("1.0.0"),
            template=PluginAppTemplate.LIST,
        )
    )
    manifest = PluginManifest.model_validate_json(scaffold.files[0].content)
    assert manifest.ui is not None
    view = manifest.ui.command_app
    assert view is not None
    assert view.widget is CommandAppWidget.LIST
    assert manifest.ui.ports == ("feed.status", "feed.refresh")

    payload = view.model_dump(mode="json")
    payload["list_page"] = {
        "status": "feed.refresh",
        "actions": [{"label": "<Refresh> & review", "command": "feed.status"}],
    }
    view = CommandAppView.model_validate(payload)
    page = read_command_app_asset(
        view,
        "dashboard/index.html",
        lambda filename: pytest.fail(f"Trusted widget read package file {filename}"),
    ).unwrap()
    assert page.command_app and not page.own_page
    html = page.content.decode()
    assert '<main class="app-page list-page" data-port="feed.refresh">' in html
    assert '<wa-button data-port="feed.status"' in html
    assert "&lt;Refresh&gt; &amp; review</wa-button>" in html

    for declaration in [
        {"status": "undeclared"},
        {
            "status": "feed.status",
            "actions": [{"label": "Refresh", "command": "undeclared"}],
        },
    ]:
        with pytest.raises(ValidationError, match="must name declared App commands"):
            CommandAppView.model_validate({**payload, "list_page": declaration})
