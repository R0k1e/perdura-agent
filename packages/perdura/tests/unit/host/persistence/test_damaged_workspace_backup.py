"""Retained backup evidence stays readable without admitting its source stores."""

import json
import stat
import tarfile
from pathlib import Path

import pytest
from perdura.infra.persistence.context.deletion_backup import (
    backup_damaged_workspace,
    damaged_workspace_backup_root,
    decode_damaged_workspace_backup_manifest,
    decode_damaged_workspace_backup_selection,
    selected_damaged_workspace_backup,
    validate_damaged_workspace_backup,
)
from perdura.infra.persistence.context.layout import context_store_root
from perdura.primitive.identities import ContextId

_FIXTURE_ROOT = (
    Path(__file__).resolve().parents[3]
    / "fixtures/persisted/damaged_workspace_backup_1"
)
_OWNER = ContextId("retained-backup-fixture")
_SOURCE_BYTES = b"Synthetic damaged database evidence.\n"


def write_fixture_source_context(instance_root: Path) -> None:
    """Reproduce synthetic source input for the real backup producer."""
    root = context_store_root(instance_root, _OWNER)
    root.mkdir(parents=True, mode=0o700)
    root.chmod(0o700)
    source = root / "domain.db"
    source.write_bytes(_SOURCE_BYTES)
    source.chmod(0o600)
    directory = root / "empty-directory"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    (root / "inert-link").symlink_to("domain.db")


def _require_storage() -> None:
    """The fixture's disposable source directory remains under test ownership."""


def _fixture_attempt() -> Path:
    return selected_damaged_workspace_backup(_FIXTURE_ROOT, (_OWNER,), _require_storage)


def _retained_bytes(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def test_backup_producer_preserves_regular_bytes_and_inert_metadata(
    tmp_path: Path,
) -> None:
    write_fixture_source_context(tmp_path)
    backup_damaged_workspace(tmp_path, (_OWNER,), _require_storage)
    completed = selected_damaged_workspace_backup(tmp_path, (_OWNER,), _require_storage)

    validate_damaged_workspace_backup(tmp_path, completed, (_OWNER,), _require_storage)
    document = decode_damaged_workspace_backup_manifest(
        (completed / "manifest.json").read_bytes()
    )
    entries = {entry.path: entry for entry in document.members[str(_OWNER)]}
    assert stat.S_ISDIR(entries["empty-directory"].mode)
    assert entries["inert-link"].link_target == "domain.db"
    with tarfile.open(completed / "contents.tar.gz", "r:gz") as archive:
        (stored,) = archive.getmembers()
        assert stored.isfile()
        content = archive.extractfile(stored)
        assert content is not None
        with content:
            assert content.read() == _SOURCE_BYTES


def test_frozen_backup_is_verified_without_source_stores(tmp_path: Path) -> None:
    before = _retained_bytes(_FIXTURE_ROOT)
    completed = _fixture_attempt()
    validate_damaged_workspace_backup(tmp_path, completed, (_OWNER,), _require_storage)
    with tarfile.open(completed / "contents.tar.gz", "r:gz") as archive:
        (stored,) = archive.getmembers()
        content = archive.extractfile(stored)
        assert content is not None
        with content:
            assert content.read() == _SOURCE_BYTES
    assert _retained_bytes(_FIXTURE_ROOT) == before


@pytest.mark.parametrize("revision", (0, 2, True, "1", None))
def test_unsupported_backup_revision_is_refused_unchanged(revision: object) -> None:
    source = json.loads((_fixture_attempt() / "manifest.json").read_bytes())
    source["format_revision"] = revision
    encoded = json.dumps(source).encode()
    with pytest.raises(ValueError):
        decode_damaged_workspace_backup_manifest(encoded)
    assert json.loads(encoded)["format_revision"] == revision


@pytest.mark.parametrize("missing", ("format_id", "format_revision"))
def test_unversioned_backup_is_refused_unchanged(missing: str) -> None:
    source = json.loads((_fixture_attempt() / "manifest.json").read_bytes())
    del source[missing]
    encoded = json.dumps(source).encode()
    with pytest.raises(ValueError):
        decode_damaged_workspace_backup_manifest(encoded)
    assert json.loads(encoded) == source


def test_backup_requires_the_recorded_complete_subtree(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="complete subtree"):
        validate_damaged_workspace_backup(
            tmp_path,
            _fixture_attempt(),
            (_OWNER, ContextId("missing-child")),
            _require_storage,
        )


@pytest.mark.parametrize("damage", ("missing", "changed"))
def test_archive_disagreement_is_refused_without_repair(
    tmp_path: Path, damage: str
) -> None:
    manifest = (_fixture_attempt() / "manifest.json").read_bytes()
    (tmp_path / "manifest.json").write_bytes(manifest)
    archive = tmp_path / "contents.tar.gz"
    if damage == "changed":
        archive.write_bytes(b"This is not the retained archive.")
    before = archive.read_bytes() if archive.exists() else None
    with pytest.raises((ValueError, OSError)):
        validate_damaged_workspace_backup(
            tmp_path, tmp_path, (_OWNER,), _require_storage
        )
    assert (archive.read_bytes() if archive.exists() else None) == before
    assert (tmp_path / "manifest.json").read_bytes() == manifest


def test_fresh_selection_ignores_history_and_selected_damage_never_falls_back(
    tmp_path: Path,
) -> None:
    write_fixture_source_context(tmp_path)
    backup_damaged_workspace(tmp_path, (_OWNER,), _require_storage)
    first = selected_damaged_workspace_backup(tmp_path, (_OWNER,), _require_storage)
    before_first = _retained_bytes(first)
    parent = first.parent
    historical = parent / "complete-unsupported-history"
    historical.mkdir()
    historical_bytes = b"An inert historical manifest is not the selected backup."
    (historical / "manifest.json").write_bytes(historical_bytes)
    source = context_store_root(tmp_path, _OWNER) / "domain.db"
    source.write_bytes(b"New source bytes for the same member identity.")

    backup_damaged_workspace(tmp_path, (_OWNER,), _require_storage)
    selected = selected_damaged_workspace_backup(tmp_path, (_OWNER,), _require_storage)
    assert selected != first
    assert _retained_bytes(first) == before_first
    assert (historical / "manifest.json").read_bytes() == historical_bytes
    (selected / "contents.tar.gz").write_bytes(b"Selected evidence was damaged.")
    before = _retained_bytes(parent)
    with pytest.raises(ValueError):
        selected_damaged_workspace_backup(tmp_path, (_OWNER,), _require_storage)
    assert _retained_bytes(parent) == before
    damaged_before = _retained_bytes(selected)
    backup_damaged_workspace(tmp_path, (_OWNER,), _require_storage)
    replacement = selected_damaged_workspace_backup(
        tmp_path, (_OWNER,), _require_storage
    )
    assert replacement != selected
    assert _retained_bytes(selected) == damaged_before


@pytest.mark.parametrize("damage", ("future", "malformed", "missing", "digest"))
def test_selected_evidence_refuses_damage_without_historical_fallback(
    tmp_path: Path, damage: str
) -> None:
    write_fixture_source_context(tmp_path)
    backup_damaged_workspace(tmp_path, (_OWNER,), _require_storage)
    selected = selected_damaged_workspace_backup(tmp_path, (_OWNER,), _require_storage)
    pointer = selected.parent / "selection.json"
    if damage == "missing":
        pointer.unlink()
    elif damage == "malformed":
        pointer.write_bytes(b"Not a selection document.")
    else:
        document = json.loads(pointer.read_bytes())
        document["format_revision" if damage == "future" else "manifest_sha256"] = (
            2 if damage == "future" else "0" * 64
        )
        pointer.write_text(json.dumps(document), encoding="utf-8")
    before = _retained_bytes(selected.parent)
    with pytest.raises((ValueError, OSError)):
        selected_damaged_workspace_backup(tmp_path, (_OWNER,), _require_storage)
    assert _retained_bytes(selected.parent) == before


@pytest.mark.parametrize("damage", ("future", "malformed"))
def test_backup_writer_refuses_unknown_selection_before_any_mutation(
    tmp_path: Path, damage: str
) -> None:
    write_fixture_source_context(tmp_path)
    backup_damaged_workspace(tmp_path, (_OWNER,), _require_storage)
    parent = damaged_workspace_backup_root(tmp_path, _OWNER)
    pointer = parent / "selection.json"
    if damage == "future":
        document = json.loads(pointer.read_bytes())
        document["format_revision"] = 2
        pointer.write_text(json.dumps(document), encoding="utf-8")
    else:
        pointer.write_bytes(b"Unsupported selection bytes.")
    before = _retained_bytes(tmp_path)
    directories_before = tuple(
        sorted(
            path.relative_to(tmp_path) for path in tmp_path.rglob("*") if path.is_dir()
        )
    )
    with pytest.raises(ValueError):
        backup_damaged_workspace(tmp_path, (_OWNER,), _require_storage)
    assert _retained_bytes(tmp_path) == before
    assert (
        tuple(
            sorted(
                path.relative_to(tmp_path)
                for path in tmp_path.rglob("*")
                if path.is_dir()
            )
        )
        == directories_before
    )


@pytest.mark.parametrize("revision", (0, 2, True, "1", None))
def test_frozen_selection_revision_is_strict_and_refused_unchanged(
    revision: object,
) -> None:
    pointer = damaged_workspace_backup_root(_FIXTURE_ROOT, _OWNER) / "selection.json"
    document = json.loads(pointer.read_bytes())
    document["format_revision"] = revision
    encoded = json.dumps(document).encode()
    with pytest.raises(ValueError):
        decode_damaged_workspace_backup_selection(encoded)
    assert json.loads(encoded) == document
