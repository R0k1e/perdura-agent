"""A tree a stopped process discarded is removed by the next Host's start."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from helpers.http_app import open_test_http_client
from perdura.infra.persistence.instance.store_layout import instance_cache_root
from perdura.infra.runtime.instance_cache import DISCARDED_AREA


@pytest.mark.anyio
async def test_the_next_start_removes_a_discarded_tree_and_nothing_it_points_at(
    tmp_path: Path,
) -> None:
    store_root = tmp_path / "instance"
    async with open_test_http_client(store_root):
        pass
    outside = tmp_path / "outside"
    (outside / "linked-directory").mkdir(parents=True)
    (outside / "linked-directory" / "kept.txt").write_text("kept", encoding="utf-8")
    (outside / "hard-linked.bin").write_bytes(b"kept")
    discarded = (
        instance_cache_root(store_root) / DISCARDED_AREA / uuid.uuid4().hex / "venv"
    )
    (discarded / "lib").mkdir(parents=True)
    (discarded / "lib" / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    (discarded / "lib" / "native.so").hardlink_to(outside / "hard-linked.bin")
    (discarded / "linked").symlink_to(outside / "linked-directory")

    async with open_test_http_client(store_root):
        left_at_ready = sorted(child.name for child in discarded.parents[1].iterdir())

    assert left_at_ready == []
    assert (outside / "linked-directory" / "kept.txt").read_text(
        encoding="utf-8"
    ) == "kept"
    assert (outside / "hard-linked.bin").read_bytes() == b"kept"


pytestmark = pytest.mark.contract_family("runtime.files")
