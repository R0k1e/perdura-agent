"""Give a released namespace generation to the CodeRun its Step became.

A released build published each namespace generation with a manifest that
names its Run as the owner. The current reader accepts a generation only from
the owner the lineage names, which after the upgrade is the CodeRun's claim.
The upgrade publishes one more manifest for the same generation, owned by that
claim, in a new generation directory whose files are hard links to the
released ones. No stored value is read, copied or rewritten: the cost is one
manifest and one link per file, whatever the size of the namespace.

The released directory is left as it is, so the store before the upgrade still
reads it. The new directory is complete before the upgraded store that names
it is published; a repeated upgrade finds it and accepts it unchanged. The
upgraded Host keeps the released directory as long as the backup of the
upgrade names it, so a return to the released build finds it; it goes with
the backup.
"""

from __future__ import annotations

import filecmp
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from perdura.abi.notice.data_plane_observation import (
    AgentDataPlaneNamespaceObservation,
)
from perdura.infra.persistence.context.layout import (
    context_namespace_root,
    context_store_path,
    context_store_root,
)
from perdura.infra.persistence.instance.store_layout import upgrade_snapshot_store
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationDiskManifest,
    NamespaceGenerationRef,
    NamespaceLineageEntry,
    NamespaceManifestChecksum,
    NamespaceObservationRecord,
)
from perdura.kernel.messaging.json_codec import parse_json_object
from perdura.primitive.durable_io import (
    PublicationMode,
    ensure_directory,
    publish_staged,
    read_present,
    sync_directory,
    sync_file,
    write_new_file,
)
from perdura.primitive.identities import ContextId, MessageId
from perdura.primitive.json import canonical_json

from ..retired_partitions import RetiredPartition
from ..schema import readonly_uri
from .retired import decode_retired

_MANIFEST_FILENAME = "manifest.json"


def store_directory(connection: sqlite3.Connection) -> Path | None:
    """The directory of the store file this connection upgrades."""

    for _seq, name, path in connection.execute("PRAGMA database_list").fetchall():
        if name == "main" and path:
            return Path(path).parent
    return None


def code_run_generation_identity(released: MessageId) -> MessageId:
    """The identity a released generation has once its CodeRun owns it."""

    return MessageId(f"{released}:code-run")


def give_generation_to_code_run(
    directory: Path | None,
    context_id: ContextId,
    released: NamespaceGenerationRef,
    claim_id: MessageId,
) -> NamespaceGenerationRef | None:
    """The generation, owned by the claim; None when it is not beside the store.

    A store upgraded away from its Instance, as a read-only copy is, has no
    generation beside it, and nor has one whose released generation is lost.
    A manifest that is there and cannot be read fails the upgrade instead: the
    store keeps its format, and the next start tries again.
    """

    instance_root = _instance_root(directory, context_id)
    if instance_root is None:
        return None
    source = context_namespace_root(instance_root, context_id) / _segment(
        released.step_terminal_message_id
    )
    released_bytes = read_present(source / _MANIFEST_FILENAME)
    if released_bytes is None:
        return None
    if sha256(released_bytes).hexdigest() != released.manifest_sha256:
        return None
    manifest = NamespaceGenerationDiskManifest.model_validate(
        parse_json_object(released_bytes.decode("utf-8"))
    )
    if manifest.context_id != context_id or manifest.run_id is None:
        raise ValueError("A released namespace generation names another owner")
    identity = code_run_generation_identity(released.step_terminal_message_id)
    owned = canonical_json(
        manifest.model_copy(
            update={
                "run_id": None,
                "code_run_claim_id": claim_id,
                "step_terminal_message_id": identity,
            }
        ).model_dump(mode="json"),
        allow_nan=True,
    ).encode("utf-8")
    reference = NamespaceGenerationRef(
        step_terminal_message_id=identity,
        manifest_sha256=NamespaceManifestChecksum(sha256(owned).hexdigest()),
    )
    _publish_linked(
        source,
        context_namespace_root(instance_root, context_id) / _segment(identity),
        owned,
    )
    return reference


def names_in_generation(
    directory: Path | None, context_id: ContextId, generation: NamespaceGenerationRef
) -> AgentDataPlaneNamespaceObservation | None:
    """What the released sandbox said of the names when it saved them.

    The saved values stay unread: this is the text the release kept beside
    them for its own prompt. None when that text is lost or damaged.
    """

    instance_root = _instance_root(directory, context_id)
    if instance_root is None:
        return None
    source = context_namespace_root(instance_root, context_id) / _segment(
        generation.step_terminal_message_id
    )
    stored = read_present(source / _MANIFEST_FILENAME)
    if stored is None:
        return None
    lane = NamespaceGenerationDiskManifest.model_validate(
        parse_json_object(stored.decode("utf-8"))
    ).observation
    said = read_present(source / lane.filename)
    if said is None or sha256(said).hexdigest() != lane.sha256:
        return None
    return NamespaceObservationRecord.model_validate(
        parse_json_object(said.decode("utf-8"))
    ).observation


def generations_named_by_backup(
    instance_root: Path, context_id: ContextId
) -> frozenset[MessageId]:
    """The released head generation the backup of an upgrade names, if any.

    The backup a version switch takes before an upgrade is the way back to the
    released build, which reads the namespace head the backed-up store names.
    That generation stays on disk as long as the backup does.
    """

    relative = context_store_path(instance_root, context_id).relative_to(instance_root)
    backed_up = upgrade_snapshot_store(instance_root, relative)
    if not backed_up.is_file():
        return frozenset()
    with closing(sqlite3.connect(readonly_uri(backed_up), uri=True)) as connection:
        released = connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE name = 'actor_state_record'"
        ).fetchone()
        if released is None:
            # The version before the switch wrote this format too.
            return frozenset()
        rows = connection.execute(
            "SELECT payload_json FROM actor_state_record WHERE partition = ?",
            (RetiredPartition.NAMESPACE_HEAD,),
        ).fetchall()
    return frozenset(
        decode_retired(
            NamespaceLineageEntry, stored
        ).generation.step_terminal_message_id
        for (stored,) in rows
    )


def _segment(identity: str) -> str:
    """The directory name `namespace_generation_dir` gives a generation."""

    return sha256(identity.encode("utf-8")).hexdigest()


def _publish_linked(source: Path, target: Path, manifest: bytes) -> None:
    """Publish `target`: `manifest` beside links to every other file of `source`."""

    members = _members(source)
    if target.exists():
        _require_same(target, source, members, manifest)
        return
    staging = Path(
        tempfile.mkdtemp(prefix=f".{target.name}.staging-", dir=target.parent)
    )
    try:
        for relative in members:
            linked = staging / relative
            if not linked.parent.is_dir():
                linked.parent.mkdir(parents=True)
            os.link(source / relative, linked)
        write_new_file(staging / _MANIFEST_FILENAME, manifest, permissions=0o666)
        with (staging / _MANIFEST_FILENAME).open("rb") as written:
            sync_file(written)
        for path in sorted(
            (path for path in staging.rglob("*") if path.is_dir()),
            key=lambda path: len(path.parts),
            reverse=True,
        ):
            sync_directory(path)
        sync_directory(staging)
        ensure_directory(target.parent)
        publish_staged(staging, target, mode=PublicationMode.REPLACE)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _instance_root(directory: Path | None, context_id: ContextId) -> Path | None:
    if directory is None:
        return None
    instance_root = directory.parent.parent
    if context_store_root(instance_root, context_id) != directory:
        return None
    return instance_root


def _members(source: Path) -> tuple[Path, ...]:
    return tuple(
        sorted(
            path.relative_to(source)
            for path in source.rglob("*")
            if path.is_file() and path.name != _MANIFEST_FILENAME
        )
    )


def _require_same(
    target: Path, source: Path, members: tuple[Path, ...], manifest: bytes
) -> None:
    """Accept a directory an earlier upgrade published.

    Its files are links to the released ones, so no value is read. A copy of
    the Instance has no links, and there the contents are compared.
    """

    published = tuple(
        sorted(
            path.relative_to(target)
            for path in target.rglob("*")
            if path.is_file() and path.name != _MANIFEST_FILENAME
        )
    )
    if (
        published != members
        or (target / _MANIFEST_FILENAME).read_bytes() != manifest
        or any(
            not os.path.samefile(target / relative, source / relative)
            and not filecmp.cmp(target / relative, source / relative, shallow=False)
            for relative in members
        )
    ):
        raise ValueError(
            "A namespace generation the upgrade publishes exists with other "
            f"content; path={str(target)!r}"
        )


__all__ = [
    "code_run_generation_identity",
    "generations_named_by_backup",
    "give_generation_to_code_run",
    "names_in_generation",
    "store_directory",
]
