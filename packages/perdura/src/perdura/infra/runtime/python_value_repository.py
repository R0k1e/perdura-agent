"""Filesystem adapter for immutable Context-owned Python value graphs."""

from __future__ import annotations

import json
import tempfile
from hashlib import sha256
from pathlib import Path

from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.infra.runtime.retained_directory import reconcile_retained_children
from perdura.kernel.execution.namespace_generation import dump_namespace
from perdura.kernel.execution.python_value import (
    PYTHON_VALUE_FORMAT_ID,
    PYTHON_VALUE_FORMAT_REVISION,
    PythonValueChecksum,
    PythonValueCorrupt,
    PythonValueEncoding,
    PythonValueGraph,
    PythonValueIdentityConflict,
    PythonValueManifest,
    PythonValueNotTransferable,
    PythonValueProducer,
    PythonValueSlot,
    PythonValueUnavailable,
)
from perdura.primitive.durable_io import (
    PublicationMode,
    ensure_directory,
    publish_staged,
    sync_directory,
    sync_path,
    sync_published_directory,
    write_new_file,
)
from perdura.primitive.identities import OccurredAt
from perdura.primitive.json import canonical_json
from pydantic import ValidationError

_MANIFEST_FILENAME = "manifest.json"
_PAYLOAD_FILENAME = "value-graph.cloudpickle"


def _python_value_id(
    producer: PythonValueProducer,
    slot: PythonValueSlot,
) -> PythonValueId:
    material = "\x00".join(
        (
            PYTHON_VALUE_FORMAT_ID,
            producer.kind.value,
            str(producer.producer_id),
            slot.value,
        )
    )
    return PythonValueId(sha256(material.encode("utf-8")).hexdigest())


def context_python_values_root(context_root: Path) -> Path:
    """Host-private immutable values of one explicitly selected Context store."""
    return context_root.resolve() / "python-values"


def python_value_dir(context_root: Path, reference: PythonValueRef) -> Path:
    return context_python_values_root(context_root) / str(reference.python_value_id)


def python_value_payload_path(context_root: Path, reference: PythonValueRef) -> Path:
    return python_value_dir(context_root, reference) / _PAYLOAD_FILENAME


class FilesystemPythonValueRepository:
    """Publish immutable value graphs and load only explicit references."""

    def __init__(self, context_root: Path) -> None:
        self._context_root = context_root.resolve()

    def write(
        self,
        value: object,
        *,
        producer: PythonValueProducer,
        slot: PythonValueSlot,
        created_at: OccurredAt,
    ) -> PythonValueRef:
        reference = PythonValueRef(python_value_id=_python_value_id(producer, slot))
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
        return self._publish(
            payload,
            encoding=PythonValueEncoding.CLOUDPICKLE_VALUE_GRAPH,
            reference=reference,
            producer=producer,
            slot=slot,
            created_at=created_at,
        )

    def write_text(
        self,
        text: str,
        *,
        producer: PythonValueProducer,
        slot: PythonValueSlot,
        created_at: OccurredAt,
    ) -> PythonValueRef:
        """Publish one durable text body under the same immutable lifecycle.

        LARGE-VALUE-001/004 (a-large-durable-value-is-stored-once). A text body
        shares this store's root, manifest, identity derivation and prune, and
        differs only in its encoding, so it is published here rather than
        through a sibling store whose separate prune could silently disagree
        with this one.
        """

        reference = PythonValueRef(python_value_id=_python_value_id(producer, slot))
        payload = text.encode("utf-8")
        if len(payload) == 0:
            raise PythonValueNotTransferable(
                "FilesystemPythonValueRepository.write_text: a durable text body "
                "must not be empty; "
                f"producer_id={str(producer.producer_id)!r} slot={slot.value!r}"
            )
        return self._publish(
            payload,
            encoding=PythonValueEncoding.UTF8_TEXT,
            reference=reference,
            producer=producer,
            slot=slot,
            created_at=created_at,
        )

    def _publish(
        self,
        payload: bytes,
        *,
        encoding: PythonValueEncoding,
        reference: PythonValueRef,
        producer: PythonValueProducer,
        slot: PythonValueSlot,
        created_at: OccurredAt,
    ) -> PythonValueRef:
        checksum = PythonValueChecksum(sha256(payload).hexdigest())
        manifest = PythonValueManifest(
            format_id=PYTHON_VALUE_FORMAT_ID,
            format_revision=PYTHON_VALUE_FORMAT_REVISION,
            python_value_id=reference.python_value_id,
            encoding=encoding,
            byte_size=len(payload),
            checksum=checksum,
            producer=producer,
            slot=slot,
            created_at=created_at,
        )
        target = python_value_dir(self._context_root, reference)
        if target.exists():
            return self._accept_existing_value(reference, manifest, payload)

        parent = target.parent
        ensure_directory(parent)
        with tempfile.TemporaryDirectory(
            prefix=f".{reference.python_value_id}.staging-",
            dir=parent,
        ) as staging_text:
            staging = Path(staging_text)
            write_new_file(staging / _PAYLOAD_FILENAME, payload, permissions=0o666)
            manifest_json = canonical_json(
                manifest.model_dump(mode="json"), allow_nan=True
            )
            write_new_file(
                staging / _MANIFEST_FILENAME,
                manifest_json.encode("utf-8"),
                permissions=0o666,
            )
            sync_directory(staging)
            try:
                publish_staged(staging, target, mode=PublicationMode.REPLACE)
            except FileExistsError:
                return self._accept_existing_value(reference, manifest, payload)
        return reference

    def _accept_existing_value(
        self,
        reference: PythonValueRef,
        manifest: PythonValueManifest,
        payload: bytes,
    ) -> PythonValueRef:
        existing_manifest, existing_payload = self._read_bytes(reference)
        if not (
            existing_manifest.producer == manifest.producer
            and existing_manifest.slot is manifest.slot
            and existing_payload == payload
        ):
            raise PythonValueIdentityConflict(
                "FilesystemPythonValueRepository.write: immutable Python value "
                "identity already contains different bytes; "
                f"python_value_id={str(reference.python_value_id)!r} "
                f"producer_id={str(manifest.producer.producer_id)!r} slot={manifest.slot.value!r}"
            )
        self._sync_existing(python_value_dir(self._context_root, reference))
        return reference

    @staticmethod
    def _sync_existing(target: Path) -> None:
        sync_path(target / _MANIFEST_FILENAME)
        sync_path(target / _PAYLOAD_FILENAME)
        sync_published_directory(target)

    def copy_from(
        self,
        source: FilesystemPythonValueRepository,
        reference: PythonValueRef,
        *,
        producer: PythonValueProducer,
        slot: PythonValueSlot,
        created_at: OccurredAt,
    ) -> PythonValueRef:
        """Publish verified immutable bytes under the receiving invocation's identity."""
        manifest, payload = source._read_bytes(reference)
        return self._publish(
            payload,
            encoding=manifest.encoding,
            reference=self.reference_for(producer=producer, slot=slot),
            producer=producer,
            slot=slot,
            created_at=created_at,
        )

    def reference_for(
        self,
        *,
        producer: PythonValueProducer,
        slot: PythonValueSlot,
    ) -> PythonValueRef:
        return PythonValueRef(python_value_id=_python_value_id(producer, slot))

    def read_text(self, reference: PythonValueRef) -> str:
        manifest, payload = self._read_bytes(reference)
        if manifest.encoding is not PythonValueEncoding.UTF8_TEXT:
            raise PythonValueCorrupt(
                "FilesystemPythonValueRepository.read_text: referenced object is "
                "not a text body; "
                f"python_value_id={str(reference.python_value_id)!r} "
                f"encoding={manifest.encoding.value!r}",
                python_value_id=reference.python_value_id,
            )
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

    def read(self, reference: PythonValueRef) -> PythonValueGraph:
        manifest, payload = self._read_bytes(reference)
        if manifest.encoding is not PythonValueEncoding.CLOUDPICKLE_VALUE_GRAPH:
            raise PythonValueCorrupt(
                "FilesystemPythonValueRepository.read: referenced object is not a "
                "value graph; "
                f"python_value_id={str(reference.python_value_id)!r} "
                f"encoding={manifest.encoding.value!r}",
                python_value_id=reference.python_value_id,
            )
        return PythonValueGraph(payload=payload)

    def fingerprint(self, reference: PythonValueRef) -> str:
        """Read admitted content identity without loading the value graph."""
        return str(self._read_manifest(reference).checksum)

    def prune(
        self,
        retained: frozenset[PythonValueRef],
    ) -> tuple[PythonValueId, ...]:
        """Delete only repository objects absent from canonical retained refs."""

        root = context_python_values_root(self._context_root)
        retained_names = frozenset(
            str(reference.python_value_id) for reference in retained
        )
        removed = reconcile_retained_children(
            root,
            retained_names,
            keep_root_when_empty=True,
            is_staging_name=_is_staging_name,
            validate_root=_validate_repository_root,
            validate_candidate=_validate_repository_member,
        )
        return tuple(PythonValueId(name) for name in removed)

    def _read_manifest(
        self,
        reference: PythonValueRef,
    ) -> PythonValueManifest:
        directory = python_value_dir(self._context_root, reference)
        manifest_path = directory / _MANIFEST_FILENAME
        payload_path = directory / _PAYLOAD_FILENAME
        if not manifest_path.is_file() or not payload_path.is_file():
            raise PythonValueUnavailable(
                "FilesystemPythonValueRepository._read_manifest: referenced Python "
                "value is unavailable; "
                f"python_value_id={str(reference.python_value_id)!r} "
                f"directory={str(directory)!r}",
                python_value_id=reference.python_value_id,
            )
        try:
            raw_manifest = json.loads(
                manifest_path.read_text(encoding="utf-8"),
            )
            manifest = PythonValueManifest.model_validate(raw_manifest)
        except (OSError, json.JSONDecodeError, ValidationError) as error:
            raise PythonValueCorrupt(
                "FilesystemPythonValueRepository._read_manifest: manifest validation "
                "failed; "
                f"python_value_id={str(reference.python_value_id)!r} "
                f"manifest={str(manifest_path)!r} "
                f"reason={type(error).__name__}: {error}",
                python_value_id=reference.python_value_id,
            ) from error
        if manifest.python_value_id != reference.python_value_id:
            raise PythonValueCorrupt(
                "FilesystemPythonValueRepository._read_manifest: manifest identity "
                "mismatch; "
                f"expected={str(reference.python_value_id)!r} "
                f"actual={str(manifest.python_value_id)!r}",
                python_value_id=reference.python_value_id,
            )
        if (
            manifest.format_id != PYTHON_VALUE_FORMAT_ID
            or manifest.format_revision != PYTHON_VALUE_FORMAT_REVISION
        ):
            raise PythonValueCorrupt(
                "FilesystemPythonValueRepository._read_manifest: unsupported "
                "Python value format; "
                f"python_value_id={str(reference.python_value_id)!r} "
                f"format_id={manifest.format_id!r} "
                f"format_revision={manifest.format_revision!r}",
                python_value_id=reference.python_value_id,
            )
        return manifest

    def _read_bytes(
        self,
        reference: PythonValueRef,
    ) -> tuple[PythonValueManifest, bytes]:
        manifest = self._read_manifest(reference)
        payload_path = (
            python_value_dir(self._context_root, reference) / _PAYLOAD_FILENAME
        )
        payload = payload_path.read_bytes()
        if len(payload) != manifest.byte_size:
            raise PythonValueCorrupt(
                "FilesystemPythonValueRepository._read_bytes: payload size "
                "mismatch; "
                f"python_value_id={str(reference.python_value_id)!r} "
                f"expected={manifest.byte_size!r} actual={len(payload)!r}",
                python_value_id=reference.python_value_id,
            )
        actual_checksum = sha256(payload).hexdigest()
        if actual_checksum != manifest.checksum:
            raise PythonValueCorrupt(
                "FilesystemPythonValueRepository._read_bytes: payload checksum "
                "mismatch; "
                f"python_value_id={str(reference.python_value_id)!r} "
                f"expected={str(manifest.checksum)!r} actual={actual_checksum!r}",
                python_value_id=reference.python_value_id,
            )
        return manifest, payload


def _is_staging_name(name: str) -> bool:
    return name.startswith(".") and ".staging-" in name


def _validate_repository_root(root: Path) -> None:
    if root.is_symlink() or not root.is_dir():
        raise PythonValueCorrupt(
            "FilesystemPythonValueRepository.prune: Python value root must "
            "be a real directory; "
            f"root={str(root)!r}"
        )


def _validate_repository_member(candidate: Path) -> None:
    if candidate.is_symlink() or not candidate.is_dir():
        raise PythonValueCorrupt(
            "FilesystemPythonValueRepository.prune: repository member "
            "must be a real directory; "
            f"member={str(candidate)!r}"
        )
    try:
        PythonValueRef(python_value_id=PythonValueId(candidate.name))
    except ValidationError as error:
        raise PythonValueCorrupt(
            "FilesystemPythonValueRepository.prune: repository member "
            "has an invalid Python value identity; "
            f"member={str(candidate)!r} reason={error}"
        ) from error


__all__ = [
    "FilesystemPythonValueRepository",
    "python_value_dir",
    "python_value_payload_path",
]
