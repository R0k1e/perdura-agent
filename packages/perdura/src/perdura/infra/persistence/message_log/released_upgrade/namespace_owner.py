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
it is published; a repeated upgrade finds it and accepts it unchanged. Once
the upgraded Host keeps only the generations its lineage names, the released
directory goes; a return to the released build restores it the same way, from
the links and the manifest the released build wrote, which the upgrade's own
manifest gives back byte for byte.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.persistence.instance.store_layout import DOMAIN_DB_NAME
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    namespace_generation_dir,
)
from perdura.kernel.context.partitions.namespace import CONTEXT_NAMESPACE_HEAD
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationDiskManifest,
    NamespaceGenerationRef,
    NamespaceManifestChecksum,
)
from perdura.kernel.messaging.json_codec import parse_json_object
from perdura.primitive.durable_io import (
    PublicationMode,
    ensure_directory,
    publish_staged,
    sync_directory,
    sync_file,
    write_new_file,
)
from perdura.primitive.identities import ContextId, MessageId
from perdura.primitive.json import canonical_json

from ..record_payload import unpack_record_payload
from ..schema import readonly_uri
from .retired import stored_under

_MANIFEST_FILENAME = "manifest.json"
_NAMESPACE = "namespace"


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
    """

    instance_root = _instance_root(directory, context_id)
    if instance_root is None:
        return None
    source = namespace_generation_dir(
        instance_root, context_id, released.step_terminal_message_id
    )
    try:
        released_bytes = (source / _MANIFEST_FILENAME).read_bytes()
    except OSError:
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
        namespace_generation_dir(instance_root, context_id, identity),
        owned,
    )
    return reference


def give_generation_back_to_run(directory: Path) -> None:
    """Restore the released head generation of a store returned to the release.

    `directory` holds a Context store as the released build wrote it. When the
    upgraded Host has since dropped the generation that store names, the
    generation is published again from the one its CodeRun owned.
    """

    with closing(
        sqlite3.connect(readonly_uri(directory / DOMAIN_DB_NAME), uri=True)
    ) as connection:
        rows = connection.execute(
            "SELECT payload_json FROM actor_state_record WHERE partition = ?",
            (stored_under(CONTEXT_NAMESPACE_HEAD),),
        ).fetchall()
    for (stored,) in rows:
        head = CONTEXT_NAMESPACE_HEAD.decode_payload(unpack_record_payload(stored))
        if head.run_id is None:
            continue
        released = head.generation.step_terminal_message_id
        root = directory / _NAMESPACE
        target = root / _segment(released)
        source = root / _segment(code_run_generation_identity(released))
        if target.exists() or not source.is_dir():
            continue
        manifest = NamespaceGenerationDiskManifest.model_validate(
            parse_json_object((source / _MANIFEST_FILENAME).read_text("utf-8"))
        )
        given_back = canonical_json(
            manifest.model_copy(
                update={
                    "run_id": head.run_id,
                    "code_run_claim_id": None,
                    "step_terminal_message_id": released,
                }
            ).model_dump(mode="json"),
            allow_nan=True,
        ).encode("utf-8")
        if sha256(given_back).hexdigest() != head.generation.manifest_sha256:
            raise ValueError(
                "A released namespace generation cannot be restored from the "
                f"generation its CodeRun owned; path={str(source)!r}"
            )
        _publish_linked(source, target, given_back)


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
    """Accept a directory an earlier upgrade published, without reading values."""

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
            for relative in members
        )
    ):
        raise ValueError(
            "A namespace generation the upgrade publishes exists with other "
            f"content; path={str(target)!r}"
        )


__all__ = [
    "code_run_generation_identity",
    "give_generation_back_to_run",
    "give_generation_to_code_run",
    "store_directory",
]
