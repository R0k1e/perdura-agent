import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.resource import MediaType
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.resource.errors import ResourceCorrupt
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import ResourceId


def test_store_construction_has_no_filesystem_side_effect(tmp_path: Path) -> None:
    root = tmp_path / "resources"

    ContentAddressedResourceStore(root)

    assert not root.exists()


def test_store_writes_deduplicates_and_verifies_content(tmp_path: Path) -> None:
    store = ContentAddressedResourceStore(tmp_path / "resources")
    first = store.put(b"abc")
    second = store.put(b"abc")
    record = ResourceRecord(
        resource_id=ResourceId("resource"),
        digest=first.digest,
        size=first.size,
        media_type=MediaType("text/plain"),
        locator=first.locator,
    )

    assert first.created is True
    assert second.created is False
    assert first.locator == second.locator
    assert store.read(record) == b"abc"
    assert store.verify(record) is True


def test_concurrent_equal_writers_publish_one_content_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ContentAddressedResourceStore(tmp_path / "resources")
    barrier = Barrier(2)
    original_link = os.link

    def overlap_publications(source: Path, target: Path) -> None:
        barrier.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        original_link(source, target)

    monkeypatch.setattr(os, "link", overlap_publications)
    with ThreadPoolExecutor(max_workers=2) as executor:
        writers = tuple(executor.submit(store.put, b"one value") for _ in range(2))
        results = tuple(
            writer.result(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
            for writer in writers
        )

    assert sorted(result.created for result in results) == [False, True]
    assert results[0].locator == results[1].locator
    assert store.resolve_content_path(results[0].locator).read_bytes() == b"one value"


def test_store_detects_missing_and_corrupt_content(tmp_path: Path) -> None:
    store = ContentAddressedResourceStore(tmp_path / "resources")
    written = store.put(b"abc")
    record = ResourceRecord(
        resource_id=ResourceId("resource"),
        digest=written.digest,
        size=written.size,
        media_type=MediaType("text/plain"),
        locator=written.locator,
    )
    content_path = store.resolve_content_path(record.locator)
    content_path.write_bytes(b"tampered")

    with pytest.raises(ResourceCorrupt):
        store.read(record)
    content_path.unlink()
    with pytest.raises(ResourceCorrupt, match="missing"):
        store.read(record)


def test_store_rejects_symlink_escape(tmp_path: Path) -> None:
    root = tmp_path / "resources"
    outside = tmp_path / "outside"
    outside.mkdir()
    root.mkdir()
    (root / "sha256").symlink_to(outside, target_is_directory=True)

    with pytest.raises(PermissionError, match="confined"):
        ContentAddressedResourceStore(root).put(b"abc")
