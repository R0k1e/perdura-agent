"""Observable publication, cleanup and permission contracts."""

import os
import stat
from pathlib import Path

import pytest
from perdura.primitive.durable_io import (
    PublicationMode,
    ensure_directory,
    publish_staged,
    staged_file,
    write_bytes,
    write_new_file,
)


def test_replacement_publishes_complete_bytes_with_selected_permissions(
    tmp_path: Path,
) -> None:
    target = tmp_path / "value"
    target.write_bytes(b"old")

    write_bytes(
        target, b"complete new value", permissions=0o640, mode=PublicationMode.REPLACE
    )

    assert target.read_bytes() == b"complete new value"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert sorted(path.name for path in tmp_path.iterdir()) == ["value"]


def test_exclusive_publication_never_overwrites_existing_bytes(tmp_path: Path) -> None:
    target = tmp_path / "value"
    write_bytes(target, b"first", permissions=0o600, mode=PublicationMode.EXCLUSIVE)

    with pytest.raises(FileExistsError):
        write_bytes(
            target, b"second", permissions=0o600, mode=PublicationMode.EXCLUSIVE
        )

    assert target.read_bytes() == b"first"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["value"]


def test_interrupted_streaming_write_preserves_previous_value(tmp_path: Path) -> None:
    target = tmp_path / "value"
    target.write_bytes(b"old")

    with pytest.raises(RuntimeError, match="writer failed"):
        with staged_file(
            target, permissions=0o600, mode=PublicationMode.REPLACE
        ) as stream:
            stream.write(b"partial")
            raise RuntimeError("writer failed")

    assert target.read_bytes() == b"old"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["value"]


def test_file_sync_failure_leaves_the_previous_value_whole(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "value"
    target.write_bytes(b"old")

    def fail_sync(descriptor: int) -> None:
        del descriptor
        raise OSError("synchronization failed")

    monkeypatch.setattr(os, "fsync", fail_sync)
    with pytest.raises(OSError, match="synchronization failed"):
        write_bytes(target, b"new", permissions=0o600, mode=PublicationMode.REPLACE)

    assert target.read_bytes() == b"old"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["value"]


def test_finished_directory_can_move_between_owned_parents(tmp_path: Path) -> None:
    source = tmp_path / "source" / "staged"
    target = tmp_path / "target" / "published"
    ensure_directory(source)
    ensure_directory(target.parent)
    write_new_file(source / "value", b"complete", permissions=0o600)

    publish_staged(source, target, mode=PublicationMode.REPLACE)

    assert (target / "value").read_bytes() == b"complete"
    assert list((tmp_path / "source").iterdir()) == []


def test_new_file_is_exclusive_and_retains_existing_bytes(tmp_path: Path) -> None:
    target = tmp_path / "value"
    write_new_file(target, b"first", permissions=0o600)

    with pytest.raises(FileExistsError):
        write_new_file(target, b"second", permissions=0o600)

    assert target.read_bytes() == b"first"


@pytest.mark.parametrize("writer_fails", (False, True))
def test_replaced_owner_preserves_foreign_staging_and_the_original_failure(
    tmp_path: Path,
    writer_fails: bool,
) -> None:
    owner = tmp_path / "owner"
    owner.mkdir()
    target = owner / "value"
    target.write_bytes(b"old owned value")
    allowed = True
    original_failure = RuntimeError("writer failed")

    def require_owner() -> None:
        if not allowed:
            raise ValueError("Original owner unavailable")

    failure_type = RuntimeError if writer_fails else ValueError
    with pytest.raises(failure_type) as failure:
        with staged_file(
            target,
            permissions=0o600,
            mode=PublicationMode.REPLACE,
            before_mutation=require_owner,
        ) as stream:
            stream.write(b"unfinished owned bytes")
            staged = next(path for path in owner.iterdir() if path != target)
            owner.rename(tmp_path / "retained-original")
            owner.mkdir()
            foreign_staging = owner / staged.name
            foreign_staging.write_bytes(b"foreign staging")
            target.write_bytes(b"foreign published value")
            allowed = False
            if writer_fails:
                raise original_failure
    assert stream.closed
    assert foreign_staging.read_bytes() == b"foreign staging"
    assert target.read_bytes() == b"foreign published value"
    assert failure.value.__notes__
    if writer_fails:
        assert failure.value is original_failure


def test_a_denied_owner_creates_no_staging_or_published_file(tmp_path: Path) -> None:
    def refuse() -> None:
        raise ValueError("Original owner unavailable")

    with pytest.raises(ValueError):
        write_bytes(
            tmp_path / "value",
            b"bytes",
            permissions=0o600,
            mode=PublicationMode.EXCLUSIVE,
            before_mutation=refuse,
        )
    assert tuple(tmp_path.iterdir()) == ()
