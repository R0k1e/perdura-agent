"""Behavior coverage for the Instance-cached marketplace manifest records."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from perdura.infra.plugin.external_catalog.manifest_cache import (
    MarketplaceManifestCache,
)
from perdura.primitive.durable_io import hold_directories

_CONFIGURED = "https://raw.githubusercontent.com/example/one/main/marketplace.json"
_OTHER_CONFIGURED = (
    "https://raw.githubusercontent.com/example/two/main/marketplace.json"
)
_LIMIT = 1024


def _cache(directory: Path, *urls: str) -> MarketplaceManifestCache:
    return MarketplaceManifestCache(
        directory,
        configured_urls=frozenset(urls or (_CONFIGURED, _OTHER_CONFIGURED)),
        body_limit=_LIMIT,
        storage_guard=lambda: None,
    )


def test_a_stored_record_is_read_back_by_a_new_reader(tmp_path: Path) -> None:
    _cache(tmp_path).store(
        _CONFIGURED, etag='"e1"', last_modified="Mon", content=b'{"plugins":[]}'
    )

    record = _cache(tmp_path).load(_CONFIGURED)

    assert record is not None
    assert (record.etag, record.last_modified, record.content()) == (
        '"e1"',
        "Mon",
        b'{"plugins":[]}',
    )


def test_a_record_whose_body_does_not_match_its_digest_is_a_miss(
    tmp_path: Path,
) -> None:
    cache = _cache(tmp_path)
    cache.store(_CONFIGURED, etag='"e1"', last_modified=None, content=b"{}")
    (record_path,) = tmp_path.iterdir()
    stored = json.loads(record_path.read_text())
    record_path.write_text(json.dumps({**stored, "body": '{"tampered":true}'}))

    assert cache.load(_CONFIGURED) is None


def test_an_unreadable_record_is_a_miss(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    cache.store(_CONFIGURED, etag=None, last_modified=None, content=b"{}")
    (record_path,) = tmp_path.iterdir()
    record_path.write_bytes(b"not json")

    assert cache.load(_CONFIGURED) is None


def test_writing_removes_records_for_unconfigured_manifests(tmp_path: Path) -> None:
    _cache(tmp_path, _CONFIGURED, _OTHER_CONFIGURED).store(
        _OTHER_CONFIGURED, etag=None, last_modified=None, content=b"{}"
    )
    narrowed = _cache(tmp_path, _CONFIGURED)

    narrowed.store(_CONFIGURED, etag=None, last_modified=None, content=b"{}")

    assert len(list(tmp_path.iterdir())) == 1
    assert narrowed.load(_CONFIGURED) is not None
    assert _cache(tmp_path).load(_OTHER_CONFIGURED) is None


def test_a_body_beyond_the_limit_or_an_unconfigured_url_is_never_stored(
    tmp_path: Path,
) -> None:
    cache = _cache(tmp_path)

    with pytest.raises(ValueError):
        cache.store(
            _CONFIGURED, etag=None, last_modified=None, content=b"0" * (_LIMIT + 1)
        )
    with pytest.raises(ValueError):
        cache.store(
            "https://raw.githubusercontent.com/example/unlisted/marketplace.json",
            etag=None,
            last_modified=None,
            content=b"{}",
        )
    assert list(tmp_path.iterdir()) == []


def test_a_record_written_as_the_instance_is_lost_does_not_bring_it_back(
    tmp_path: Path,
) -> None:
    root = tmp_path / "instance"
    entry = root / "cache" / "manifests"
    entry.mkdir(parents=True)

    def found_and_then_lost() -> None:
        root.rename(tmp_path / "lost")

    cache = MarketplaceManifestCache(
        entry,
        configured_urls=frozenset({_CONFIGURED}),
        body_limit=_LIMIT,
        storage_guard=found_and_then_lost,
    )
    with hold_directories((root,)), pytest.raises(FileNotFoundError):
        cache.store(_CONFIGURED, etag=None, last_modified=None, content=b"{}")

    assert not root.exists()
