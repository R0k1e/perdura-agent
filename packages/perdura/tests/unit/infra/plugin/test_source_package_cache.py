"""Canonical source packaging follows exact source bytes across cache reads."""

from __future__ import annotations

import json
from pathlib import Path

from perdura.infra.plugin.package_archive import build_canonical_source_package


def _write_source(root: Path, *, seed_body: bytes) -> None:
    root.mkdir(parents=True, exist_ok=True)
    manifest_payload = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": "cachefixture",
        "version": "1.0.0",
        "description": "source fingerprint cache fixture",
        "extensions": {
            "dev.perdura": {
                "abi": 1,
                "entrypoint": "dev.perdura/plugin.py:register",
                "filesystem": [
                    {
                        "scope": "context",
                        "package_relative_source": "seeds/job",
                        "plugin_relative_target": "cachefixture",
                    }
                ],
            }
        },
    }
    (root / "plugin.json").write_text(
        json.dumps(manifest_payload, sort_keys=True), encoding="utf-8"
    )
    entrypoint_root = root / "dev.perdura"
    entrypoint_root.mkdir()
    (entrypoint_root / "plugin.py").write_text(
        "def register(ctx):\n    return None\n", encoding="utf-8"
    )
    seed = root / "seeds" / "job" / "data.txt"
    seed.parent.mkdir(parents=True, exist_ok=True)
    seed.write_bytes(seed_body)


def test_unchanged_source_returns_the_same_canonical_package(tmp_path: Path) -> None:
    root = tmp_path / "pkg"
    _write_source(root, seed_body=b"v1")

    first = build_canonical_source_package(root)
    second = build_canonical_source_package(root)

    assert first == second


def test_changed_source_is_rebuilt_even_at_equal_size(tmp_path: Path) -> None:
    root = tmp_path / "pkg"
    _write_source(root, seed_body=b"v1")

    before = build_canonical_source_package(root)
    seed = root / "seeds" / "job" / "data.txt"
    seed.write_bytes(b"v2")
    after = build_canonical_source_package(root)

    assert before.content_digest != after.content_digest
