from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from perdura.infra.plugin.package_archive import (
    build_canonical_plugin_package,
    read_canonical_plugin_package,
    write_canonical_plugin_package,
)


def _write_source(root: Path, *, payload: bytes = b"value") -> None:
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps(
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
            }
        ),
        encoding="utf-8",
    )
    entrypoint_root = root / "dev.perdura"
    entrypoint_root.mkdir()
    (entrypoint_root / "plugin.py").write_text(
        "def register(ctx):\n    del ctx\n",
        encoding="utf-8",
    )
    assets = root / "assets"
    assets.mkdir()
    (assets / "payload.bin").write_bytes(payload)


@given(payload=st.binary(max_size=2_048))
@settings(suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_canonical_package_is_byte_stable_and_round_trips(
    tmp_path: Path,
    payload: bytes,
) -> None:
    source = tmp_path / "source"
    _write_source(source, payload=payload)

    first = build_canonical_plugin_package(source)
    second = build_canonical_plugin_package(source)
    output = write_canonical_plugin_package(first, package_root=tmp_path / "packages")
    loaded = read_canonical_plugin_package(output)

    assert first.content == second.content == loaded.content
    assert first.content_digest == second.content_digest == loaded.content_digest
    assert loaded.manifest.name == "weather"
    assert loaded.manifest.version == "1.0.0"


def test_canonical_package_rejects_source_symlink(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _write_source(source)
    (source / "escape").symlink_to(tmp_path / "outside")

    with pytest.raises(ValueError, match="rejects symlinks"):
        build_canonical_plugin_package(source)
