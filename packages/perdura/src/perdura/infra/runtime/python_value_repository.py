"""Context-owned Python value graphs and long text in its content-addressed store.

A value's bytes are put in the Context's one content-addressed store under
`resources/sha256`, beside Resource bytes and result bodies. Its reference
keeps the producer-derived `python_value_id`, so a replayed write keeps its
identity, and carries the bytes' digest. The fact that first names the
reference indexes it in the Context value index in the same commit.

A Context written before values were content-addressed kept each value in its
own `python-values/<id>/` directory with a manifest. That layout is only read
here: once to adopt it when the Context first opens, and for a reference whose
Context has not been opened since.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.abi.plugin.resource import ResourceDigest
from perdura.infra.persistence.instance.store_layout import store_resources_root
from perdura.infra.persistence.message_log.result_blobs import (
    read_indexed_value_digest,
)
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.context.value_index import StoredValue, ValueKind
from perdura.kernel.execution.namespace_generation import dump_namespace
from perdura.kernel.execution.python_value import (
    PYTHON_VALUE_FORMAT_ID,
    PYTHON_VALUE_FORMAT_REVISION,
    PythonValueCorrupt,
    PythonValueEncoding,
    PythonValueGraph,
    PythonValueManifest,
    PythonValueNotTransferable,
    PythonValueProducer,
    PythonValueSlot,
    PythonValueUnavailable,
)
from perdura.kernel.resource.errors import ResourceCorrupt
from perdura.primitive.identities import OccurredAt
from pydantic import ValidationError

_LEGACY_ROOT = "python-values"
_MANIFEST_FILENAME = "manifest.json"
_PAYLOAD_FILENAME = "value-graph.cloudpickle"
_DATABASE_FILENAME = "domain.db"


def python_value_id(
    producer: PythonValueProducer,
    slot: PythonValueSlot,
) -> PythonValueId:
    """The identity a stored value has by who produced it and for what."""

    material = "\x00".join(
        (
            PYTHON_VALUE_FORMAT_ID,
            producer.kind.value,
            str(producer.producer_id),
            slot.value,
        )
    )
    return PythonValueId(sha256(material.encode("utf-8")).hexdigest())


class FilesystemPythonValueRepository:
    """Put value bytes in the Context store and read only explicit references."""

    def __init__(self, context_root: Path) -> None:
        self._context_root = context_root.resolve()
        self._store = ContentAddressedResourceStore(
            store_resources_root(self._context_root)
        )

    def write(
        self,
        value: object,
        *,
        producer: PythonValueProducer,
        slot: PythonValueSlot,
        created_at: OccurredAt,
    ) -> PythonValueRef:
        del created_at
        try:
            payload = (
                value.payload
                if isinstance(value, PythonValueGraph)
                else dump_namespace(value)
            )
        except Exception as error:
            raise PythonValueNotTransferable(
                "FilesystemPythonValueRepository.write: Python value graph "
                "serialization failed; "
                f"producer_kind={producer.kind.value!r} "
                f"producer_id={str(producer.producer_id)!r} slot={slot.value!r} "
                f"reason={type(error).__name__}: {error}"
            ) from error
        if len(payload) == 0:
            raise PythonValueNotTransferable(
                "FilesystemPythonValueRepository.write: Python value graph "
                "serialization produced no bytes; "
                f"producer_id={str(producer.producer_id)!r} slot={slot.value!r}"
            )
        return self._put(payload, producer=producer, slot=slot)

    def write_text(
        self,
        text: str,
        *,
        producer: PythonValueProducer,
        slot: PythonValueSlot,
        created_at: OccurredAt,
    ) -> PythonValueRef:
        """Put one durable text body in the same store as value graphs."""

        del created_at
        payload = text.encode("utf-8")
        if len(payload) == 0:
            raise PythonValueNotTransferable(
                "FilesystemPythonValueRepository.write_text: a durable text body "
                "must not be empty; "
                f"producer_id={str(producer.producer_id)!r} slot={slot.value!r}"
            )
        return self._put(payload, producer=producer, slot=slot)

    def _put(
        self,
        payload: bytes,
        *,
        producer: PythonValueProducer,
        slot: PythonValueSlot,
    ) -> PythonValueRef:
        written = self._store.put(payload)
        return PythonValueRef(
            python_value_id=python_value_id(producer, slot),
            digest=written.digest,
        )

    def read(self, reference: PythonValueRef) -> PythonValueGraph:
        return PythonValueGraph(payload=self._read_bytes(reference))

    def read_text(self, reference: PythonValueRef) -> str:
        payload = self._read_bytes(reference)
        try:
            return payload.decode("utf-8")
        except UnicodeDecodeError as error:
            raise PythonValueCorrupt(
                "FilesystemPythonValueRepository.read_text: text body is not "
                "valid UTF-8; "
                f"python_value_id={str(reference.python_value_id)!r} "
                f"reason={type(error).__name__}: {error}",
                python_value_id=reference.python_value_id,
            ) from error

    def fingerprint(self, reference: PythonValueRef) -> str:
        """Read admitted content identity without loading the value graph."""

        digest = self._digest(reference)
        if digest is not None:
            return str(digest)
        manifest, _payload = read_legacy_value(
            self._context_root, reference.python_value_id
        )
        return str(manifest.checksum)

    def _digest(self, reference: PythonValueRef) -> ResourceDigest | None:
        if reference.digest is not None:
            return ResourceDigest(reference.digest)
        return read_indexed_value_digest(
            self._context_root / _DATABASE_FILENAME, reference.python_value_id
        )

    def _read_bytes(self, reference: PythonValueRef) -> bytes:
        digest = self._digest(reference)
        if digest is None:
            # Not adopted yet: the Context has not opened since values moved.
            return read_legacy_value(self._context_root, reference.python_value_id)[1]
        try:
            payload = self._store.read_content(digest)
        except ResourceCorrupt as error:
            raise PythonValueCorrupt(
                "FilesystemPythonValueRepository._read_bytes: stored value "
                "fails its digest; "
                f"python_value_id={str(reference.python_value_id)!r} "
                f"digest={str(digest)!r} reason={error}",
                python_value_id=reference.python_value_id,
            ) from error
        if payload is None:
            raise PythonValueUnavailable(
                "FilesystemPythonValueRepository._read_bytes: referenced Python "
                "value is unavailable; "
                f"python_value_id={str(reference.python_value_id)!r} "
                f"digest={str(digest)!r}",
                python_value_id=reference.python_value_id,
            )
        return payload


@dataclass(frozen=True, slots=True)
class LegacyValue:
    """One value of a retired `python-values/<id>/` directory."""

    entry: StoredValue
    payload: bytes


def legacy_values_root(context_root: Path) -> Path:
    return context_root.resolve() / _LEGACY_ROOT


def legacy_values(
    context_root: Path,
) -> tuple[LegacyValue | PythonValueCorrupt, ...]:
    """Every value of a Context's retired directory layout, or why it does not read.

    A staging directory an interrupted write left, or a member without a
    manifest or payload, was never published and is skipped.
    """

    root = legacy_values_root(context_root)
    if root.is_symlink() or not root.is_dir():
        return ()
    found: list[LegacyValue | PythonValueCorrupt] = []
    for candidate in sorted(root.iterdir(), key=lambda item: item.name):
        if candidate.is_symlink() or not candidate.is_dir():
            continue
        try:
            identity = PythonValueRef(
                python_value_id=PythonValueId(candidate.name)
            ).python_value_id
            manifest, payload = read_legacy_value(context_root, identity)
        except (ValidationError, PythonValueUnavailable):
            continue
        except PythonValueCorrupt as damage:
            found.append(damage)
            continue
        kind = (
            ValueKind.LONG_TEXT
            if manifest.encoding is PythonValueEncoding.UTF8_TEXT
            else ValueKind.PYTHON_VALUE
        )
        found.append(
            LegacyValue(
                entry=StoredValue(
                    kind=kind,
                    python_value_id=identity,
                    digest=ResourceDigest(str(manifest.checksum)),
                ),
                payload=payload,
            )
        )
    return tuple(found)


def remove_legacy_values(context_root: Path) -> None:
    root = legacy_values_root(context_root)
    if root.is_symlink():
        root.unlink()
    elif root.exists():
        shutil.rmtree(root)


def read_legacy_value(
    context_root: Path, python_value_id: PythonValueId
) -> tuple[PythonValueManifest, bytes]:
    """Read and verify one value of the retired directory layout."""

    directory = legacy_values_root(context_root) / str(python_value_id)
    manifest_path = directory / _MANIFEST_FILENAME
    payload_path = directory / _PAYLOAD_FILENAME
    try:
        stored = manifest_path.read_bytes()
        payload = payload_path.read_bytes()
    except (FileNotFoundError, NotADirectoryError) as error:
        raise PythonValueUnavailable(
            "read_legacy_value: referenced Python value is unavailable; "
            f"python_value_id={str(python_value_id)!r} "
            f"directory={str(directory)!r}",
            python_value_id=python_value_id,
        ) from error
    except OSError as error:
        raise PythonValueCorrupt(
            "read_legacy_value: stored value cannot be read; "
            f"python_value_id={str(python_value_id)!r} reason={error}",
            python_value_id=python_value_id,
        ) from error
    try:
        manifest = PythonValueManifest.model_validate(json.loads(stored))
    except ValueError as error:
        raise PythonValueCorrupt(
            "read_legacy_value: manifest validation failed; "
            f"python_value_id={str(python_value_id)!r} "
            f"manifest={str(manifest_path)!r} "
            f"reason={type(error).__name__}: {error}",
            python_value_id=python_value_id,
        ) from error
    if (
        manifest.python_value_id != python_value_id
        or manifest.format_id != PYTHON_VALUE_FORMAT_ID
        or manifest.format_revision != PYTHON_VALUE_FORMAT_REVISION
    ):
        raise PythonValueCorrupt(
            "read_legacy_value: manifest does not describe this value; "
            f"python_value_id={str(python_value_id)!r} "
            f"manifest_id={str(manifest.python_value_id)!r} "
            f"format_id={manifest.format_id!r} "
            f"format_revision={manifest.format_revision!r}",
            python_value_id=python_value_id,
        )
    if (
        len(payload) != manifest.byte_size
        or sha256(payload).hexdigest() != manifest.checksum
    ):
        raise PythonValueCorrupt(
            "read_legacy_value: payload does not match its manifest; "
            f"python_value_id={str(python_value_id)!r} "
            f"expected_size={manifest.byte_size!r} actual_size={len(payload)!r}",
            python_value_id=python_value_id,
        )
    return manifest, payload


__all__ = [
    "FilesystemPythonValueRepository",
    "LegacyValue",
    "legacy_values",
    "legacy_values_root",
    "python_value_id",
    "read_legacy_value",
    "remove_legacy_values",
]
