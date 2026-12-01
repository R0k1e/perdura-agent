from __future__ import annotations

import json
from pathlib import Path

import pytest
from perdura.infra.plugin.draft import checkout_plugin_package_draft
from perdura.primitive.identities import PluginName, PluginVersion


def _entries() -> tuple[tuple[str, bytes], ...]:
    manifest = json.dumps(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "weather",
            "version": "1.0.0",
            "description": "Weather package",
            "extensions": {
                "dev.perdura": {
                    "abi": 1,
                    "entrypoint": "dev.perdura/plugin.py:register",
                }
            },
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return (
        ("plugin.json", manifest),
        ("dev.perdura/plugin.py", b"def register(ctx):\n    del ctx\n"),
    )


def test_checkout_materializes_the_exact_package_under_task_private_root(
    tmp_path: Path,
) -> None:
    entries = _entries()
    result = checkout_plugin_package_draft(
        entries=entries,
        private_root=tmp_path / "task" / ".perdura",
        name=PluginName("weather"),
        version=PluginVersion("1.0.0"),
    )

    materialized = tmp_path / "task" / ".perdura" / "plugins" / "weather"
    assert result == {
        "name": "weather",
        "version": "1.0.0",
        "path": str(materialized.resolve()),
    }
    assert (materialized / "plugin.json").read_bytes() == entries[0][1]
    assert (materialized / "dev.perdura/plugin.py").read_bytes() == entries[1][1]


def test_checkout_refuses_existing_destination_without_deleting_local_edits(
    tmp_path: Path,
) -> None:
    workdir = tmp_path / "task"
    destination = workdir / ".perdura" / "plugins" / "weather"
    destination.mkdir(parents=True)
    local_edit = destination / "notes.txt"
    local_edit.write_text("keep this edit", encoding="utf-8")

    with pytest.raises(ValueError, match="refusing to overwrite local edits"):
        checkout_plugin_package_draft(
            entries=_entries(),
            private_root=workdir / ".perdura",
            name=PluginName("weather"),
            version=PluginVersion("1.0.0"),
        )

    assert local_edit.read_text(encoding="utf-8") == "keep this edit"
