"""Immutable lane-based filesystem adapter for committed namespace generations."""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Callable
from hashlib import file_digest, sha256
from pathlib import Path

from loguru import logger
from perdura.abi.notice.data_plane_observation import AgentDataPlaneNamespaceObservation
from perdura.infra.persistence.context.layout import (
    context_namespace_root,
    context_runtime_root,
)
from perdura.infra.persistence.message_log.released_upgrade.namespace_owner import (
    generations_named_by_backup,
)
from perdura.infra.runtime.retained_directory import reconcile_retained_children
from perdura.kernel.execution.namespace_generation import (
    NAMESPACE_GENERATION_FORMAT_ID,
    NAMESPACE_GENERATION_FORMAT_REVISION,
    AvailableNamespaceValueGraph,
    HeldNamespaceBuffer,
    NamespaceBufferDescriptor,
    NamespaceCodeRunOwner,
    NamespaceGenerationAvailability,
    NamespaceGenerationBaseUnavailable,
    NamespaceGenerationCorrupt,
    NamespaceGenerationDiskManifest,
    NamespaceGenerationManifest,
    NamespaceGenerationOwner,
    NamespaceGenerationPayload,
    NamespaceGenerationRead,
    NamespaceGenerationRef,
    NamespaceGenerationUnreadable,
    NamespaceGenerationWriteError,
    NamespaceGraphBuffer,
    NamespaceHandleBinding,
    NamespaceHandleRecord,
    NamespaceLaneDescriptor,
    NamespaceLineageEntry,
    NamespaceManifestChecksum,
    NamespaceObservationRecord,
    NamespacePayloadChecksum,
    NamespaceValueGraphUnavailableReason,
    UnavailableNamespaceValueGraph,
)
from perdura.kernel.execution.namespace_transport import encode_generation
from perdura.kernel.messaging.json_codec import parse_json_object
from perdura.kernel.run.generation_recovery import NamespaceCheckpoint
from perdura.primitive.durable_io import (
    PublicationMode,
    ensure_directory,
    publish_staged,
    read_present,
    sync_directory,
    sync_file,
    sync_published_directory,
    write_new_file,
)
from perdura.primitive.identities import ContextId, MessageId
from perdura.primitive.json import canonical_json
from pydantic import BaseModel, ValidationError

_MANIFEST_FILENAME = "manifest.json"
_HANDLES_FILENAME = "handles.jsonl"
_OBSERVATION_FILENAME = "observation.json"
_VALUE_GRAPH_FILENAME = "value-graph.cloudpickle"
_BUFFERS_DIRNAME = "buffers"


def _identity_segment(identity: str) -> str:
    if not identity:
        raise ValueError("Namespace identity cannot be empty")
    return sha256(identity.encode("utf-8")).hexdigest()


def context_namespace_generations_root(
    instance_root: Path, context_id: ContextId
) -> Path:
    """Where a Context's retained generations wait once they stop being the head."""
    return context_runtime_root(instance_root, context_id) / "namespace-generations"


def namespace_generation_dir(
    instance_root: Path,
    context_id: ContextId,
    step_terminal_message_id: str,
) -> Path:
    """Where a generation is published: the Context's namespace head place."""
    return context_namespace_root(instance_root, context_id) / _identity_segment(
        step_terminal_message_id
    )


def demoted_namespace_generation_dir(
    instance_root: Path,
    context_id: ContextId,
    step_terminal_message_id: str,
) -> Path:
    return context_namespace_generations_root(
        instance_root, context_id
    ) / _identity_segment(step_terminal_message_id)


class FilesystemNamespaceGenerationStore:
    """Publish immutable generations and read only current-state references."""

    def __init__(self, instance_root: Path) -> None:
        self._instance_root = instance_root.resolve()

    def write_generation(
        self,
        context_id: ContextId,
        owner: NamespaceGenerationOwner,
        manifest: NamespaceGenerationManifest,
        *,
        base: NamespaceGenerationRef | None = None,
    ) -> NamespaceGenerationRef:
        """Publish one immutable generation directory, complete or not at all.

        A held buffer is a hard link to the file of the same digest in
        ``base``, so its bytes are not written again and the directory still
        holds every buffer it names. Raises
        ``NamespaceGenerationBaseUnavailable`` when ``base`` holds no such
        file.
        """

        terminal_identity = manifest.step_terminal_message_id
        target = namespace_generation_dir(
            self._instance_root, context_id, terminal_identity
        )
        parent = target.parent
        ensure_directory(parent)
        staging = Path(
            tempfile.mkdtemp(
                prefix=f".{_identity_segment(terminal_identity)}.staging-",
                dir=parent,
            )
        )
        try:
            reference = self._write_staging(
                staging,
                context_id=context_id,
                owner=owner,
                manifest=manifest,
                base=base,
            )
            self._publish(staging, target)
            return reference
        except Exception as error:
            shutil.rmtree(staging, ignore_errors=True)
            if isinstance(
                error,
                (NamespaceGenerationCorrupt, NamespaceGenerationWriteError),
            ):
                raise
            raise NamespaceGenerationWriteError(
                "FilesystemNamespaceGenerationStore.write_generation: immutable "
                f"generation publish failed; owner={owner!r} "
                f"step_terminal_message_id={manifest.step_terminal_message_id!r} "
                f"target={str(target)!r} reason={type(error).__name__}: {error}"
            ) from error

    def read(
        self,
        context_id: ContextId,
        owner: NamespaceGenerationOwner,
        candidates: tuple[NamespaceGenerationRef, ...],
    ) -> NamespaceGenerationRead | None:
        return self._read(context_id, owner, candidates, self._read_generation_lanes)

    def read_observation(
        self,
        context_id: ContextId,
        owner: NamespaceGenerationOwner,
        candidates: tuple[NamespaceGenerationRef, ...],
    ) -> NamespaceCheckpoint | None:
        """Read the observation and the manifest's availability without opening values."""
        return self._read(context_id, owner, candidates, self._read_checkpoint)

    def _read[T](
        self,
        context_id: ContextId,
        owner: NamespaceGenerationOwner,
        candidates: tuple[NamespaceGenerationRef, ...],
        reader: Callable[
            [Path, NamespaceGenerationDiskManifest, NamespaceGenerationRef], T
        ],
    ) -> T | None:
        """The first candidate that is neither absent nor damaged.

        Raises ``NamespaceGenerationUnreadable`` when one that is there cannot
        be read: it is not lost, so no older one takes its place.
        """

        seen: set[MessageId] = set()
        for candidate in candidates:
            if candidate.step_terminal_message_id in seen:
                raise ValueError(
                    "FilesystemNamespaceGenerationStore.read: duplicate candidate "
                    f"reference; owner={owner!r} "
                    f"step_terminal_message_id={candidate.step_terminal_message_id!r}"
                )
            seen.add(candidate.step_terminal_message_id)
            for directory in (
                namespace_generation_dir(
                    self._instance_root,
                    context_id,
                    candidate.step_terminal_message_id,
                ),
                demoted_namespace_generation_dir(
                    self._instance_root,
                    context_id,
                    candidate.step_terminal_message_id,
                ),
            ):
                try:
                    manifest = self._read_candidate(
                        context_id=context_id,
                        owner=owner,
                        directory=directory,
                        reference=candidate,
                    )
                    if manifest is not None:
                        return reader(directory, manifest, candidate)
                except OSError as error:
                    raise NamespaceGenerationUnreadable(
                        "The saved namespace could not be read "
                        f"({error.strerror or type(error).__name__}). It is kept; "
                        "run the code again to start from it"
                    ) from error
        return None

    def remove_orphans(
        self,
        context_id: ContextId,
        references: tuple[NamespaceGenerationRef, ...],
    ) -> None:
        """Keep only `references` among the Context's demoted generations."""
        generations_root = context_namespace_generations_root(
            self._instance_root, context_id
        )
        retained = frozenset(
            _identity_segment(reference.step_terminal_message_id)
            for reference in references
        )
        reconcile_retained_children(generations_root, retained)

    def retain_lineage(
        self,
        context_id: ContextId,
        lineage: tuple[NamespaceLineageEntry, ...],
    ) -> None:
        """Keep the head in place, demote the rest of `lineage`, drop the others.

        Only a caller that knows no Step of the Context is between writing a
        generation and committing it may call this: an uncommitted generation
        is in no lineage and is removed. A released generation that the backup
        of an upgrade names stays in place until the backup goes.
        """
        root = context_namespace_root(self._instance_root, context_id)
        head = lineage[0] if lineage else None
        for entry in lineage[1:]:
            terminal_identity = entry.generation.step_terminal_message_id
            published = namespace_generation_dir(
                self._instance_root, context_id, terminal_identity
            )
            if not published.is_dir():
                continue
            demoted = demoted_namespace_generation_dir(
                self._instance_root, context_id, terminal_identity
            )
            ensure_directory(demoted.parent)
            if demoted.exists():
                shutil.rmtree(published)
                continue
            publish_staged(published, demoted, mode=PublicationMode.REPLACE)
        kept = generations_named_by_backup(self._instance_root, context_id)
        if head is not None:
            kept |= {head.generation.step_terminal_message_id}
        reconcile_retained_children(
            root,
            frozenset(_identity_segment(identity) for identity in kept),
            keep_root_when_empty=True,
        )

    def _write_staging(
        self,
        staging: Path,
        *,
        context_id: ContextId,
        owner: NamespaceGenerationOwner,
        manifest: NamespaceGenerationManifest,
        base: NamespaceGenerationRef | None,
    ) -> NamespaceGenerationRef:
        handles_bytes = b"".join(
            (
                self._canonical_json(
                    NamespaceHandleRecord(
                        binding=binding,
                    )
                )
                + b"\n"
            )
            for binding in manifest.handle_bindings
        )
        write_new_file(staging / _HANDLES_FILENAME, handles_bytes, permissions=0o666)

        observation_bytes = self._canonical_json(
            NamespaceObservationRecord(
                observation=manifest.observation,
            )
        )
        observation_descriptor = self._lane_descriptor(
            filename=_OBSERVATION_FILENAME,
            payload=observation_bytes,
        )
        write_new_file(
            staging / _OBSERVATION_FILENAME, observation_bytes, permissions=0o666
        )

        value_graph_descriptor = None
        buffer_descriptors: tuple[NamespaceBufferDescriptor, ...] = ()
        unavailable = None
        if isinstance(manifest.value_graph, AvailableNamespaceValueGraph):
            value_graph_bytes = manifest.value_graph.payload
            value_graph_descriptor = self._lane_descriptor(
                filename=_VALUE_GRAPH_FILENAME,
                payload=value_graph_bytes,
            )
            write_new_file(
                staging / _VALUE_GRAPH_FILENAME, value_graph_bytes, permissions=0o666
            )
            buffer_descriptors = self._write_buffers(
                staging,
                manifest.value_graph.buffers,
                held=self._held_buffer_files(context_id, base),
            )
        elif isinstance(manifest.value_graph, UnavailableNamespaceValueGraph):
            unavailable = manifest.value_graph

        disk_manifest = NamespaceGenerationDiskManifest(
            format_id=NAMESPACE_GENERATION_FORMAT_ID,
            format_revision=NAMESPACE_GENERATION_FORMAT_REVISION,
            context_id=context_id,
            run_id=None if isinstance(owner, NamespaceCodeRunOwner) else owner,
            code_run_claim_id=(
                owner.claim_id if isinstance(owner, NamespaceCodeRunOwner) else None
            ),
            step_terminal_message_id=manifest.step_terminal_message_id,
            committed_command_id=manifest.committed_command_id,
            handles_filename=_HANDLES_FILENAME,
            observation=observation_descriptor,
            value_graph=value_graph_descriptor,
            value_graph_buffers=buffer_descriptors,
            value_graph_unavailable=unavailable,
        )
        manifest_bytes = self._canonical_json(disk_manifest)
        write_new_file(staging / _MANIFEST_FILENAME, manifest_bytes, permissions=0o666)
        sync_directory(staging)
        return NamespaceGenerationRef(
            step_terminal_message_id=manifest.step_terminal_message_id,
            manifest_sha256=NamespaceManifestChecksum(
                sha256(manifest_bytes).hexdigest()
            ),
        )

    def _publish(
        self,
        staging: Path,
        target: Path,
    ) -> None:
        if target.exists():
            self._accept_existing_generation(staging, target)
            return
        try:
            publish_staged(staging, target, mode=PublicationMode.REPLACE)
        except FileExistsError:
            self._accept_existing_generation(staging, target)

    @staticmethod
    def _accept_existing_generation(staging: Path, target: Path) -> None:
        expected_members = tuple(
            sorted(
                path.relative_to(staging)
                for path in staging.rglob("*")
                if path.is_file()
            )
        )
        actual_members = tuple(
            sorted(
                path.relative_to(target) for path in target.rglob("*") if path.is_file()
            )
        )
        if expected_members != actual_members:
            raise NamespaceGenerationCorrupt(
                "FilesystemNamespaceGenerationStore._publish: terminal generation "
                f"identity already exists with different content; path={str(target)!r}"
            )
        for relative in expected_members:
            with (staging / relative).open("rb") as expected:
                expected_digest = file_digest(expected, "sha256").digest()
            with (target / relative).open("rb") as actual:
                if file_digest(actual, "sha256").digest() != expected_digest:
                    raise NamespaceGenerationCorrupt(
                        "FilesystemNamespaceGenerationStore._publish: terminal generation "
                        "identity already exists with different content; "
                        f"path={str(target)!r} member={str(relative)!r}"
                    )
                sync_file(actual)
        shutil.rmtree(staging)
        for directory in sorted(
            (path for path in target.rglob("*") if path.is_dir()),
            key=lambda path: len(path.parts),
            reverse=True,
        ):
            sync_directory(directory)
        sync_published_directory(target)

    def _read_candidate(
        self,
        *,
        context_id: ContextId,
        owner: NamespaceGenerationOwner,
        directory: Path,
        reference: NamespaceGenerationRef,
    ) -> NamespaceGenerationDiskManifest | None:
        manifest_bytes = self._read_manifest_bytes(directory, reference)
        if manifest_bytes is None:
            return None
        try:
            disk_manifest = NamespaceGenerationDiskManifest.model_validate(
                parse_json_object(manifest_bytes.decode("utf-8"))
            )
        except (UnicodeError, ValueError, ValidationError):
            return None
        if (
            disk_manifest.format_id != NAMESPACE_GENERATION_FORMAT_ID
            or disk_manifest.format_revision != NAMESPACE_GENERATION_FORMAT_REVISION
            or disk_manifest.context_id != context_id
            or disk_manifest.owner != owner
            or disk_manifest.step_terminal_message_id
            != reference.step_terminal_message_id
        ):
            return None

        return disk_manifest

    @staticmethod
    def _read_manifest_bytes(
        directory: Path, reference: NamespaceGenerationRef
    ) -> bytes | None:
        manifest_bytes = read_present(directory / _MANIFEST_FILENAME)
        if manifest_bytes is None:
            return None
        if sha256(manifest_bytes).hexdigest() != reference.manifest_sha256:
            return None
        return manifest_bytes

    def _read_checkpoint(
        self,
        directory: Path,
        disk_manifest: NamespaceGenerationDiskManifest,
        reference: NamespaceGenerationRef,
    ) -> NamespaceCheckpoint:
        observation = self._read_observation(directory, disk_manifest.observation)
        return NamespaceCheckpoint(
            reference,
            observation if observation is not None else self._empty_observation(),
            disk_manifest.value_graph_unavailable,
        )

    def _read_generation_lanes(
        self,
        directory: Path,
        disk_manifest: NamespaceGenerationDiskManifest,
        reference: NamespaceGenerationRef,
    ) -> NamespaceGenerationRead:
        handle_bindings = self._read_handles(directory / disk_manifest.handles_filename)
        checkpoint = self._read_checkpoint(directory, disk_manifest, reference)
        value_graph = self._read_lane(directory, disk_manifest.value_graph)
        buffers = self._read_buffers(directory, disk_manifest.value_graph_buffers)
        unavailable = checkpoint.unavailable
        if handle_bindings is None:
            handle_bindings = ()
        if disk_manifest.value_graph is not None and (
            value_graph is None or buffers is None
        ):
            unavailable = UnavailableNamespaceValueGraph(
                reason=NamespaceValueGraphUnavailableReason.CORRUPT,
                summary="namespace value-graph lane or one of its buffers is unavailable",
            )
        if unavailable is None and value_graph is not None and buffers is not None:
            payload = NamespaceGenerationPayload(
                availability="available",
                value_graph=value_graph,
                value_graph_buffers=buffers,
                handle_bindings=handle_bindings,
                observation=checkpoint.observation,
            )
        else:
            payload = NamespaceGenerationPayload(
                availability="unavailable",
                unavailable=unavailable
                or UnavailableNamespaceValueGraph(
                    reason=NamespaceValueGraphUnavailableReason.MISSING,
                    summary="value graph unavailable",
                ),
                handle_bindings=handle_bindings,
                observation=checkpoint.observation,
            )
        return NamespaceGenerationRead(
            reference=reference,
            payload=encode_generation(payload),
            buffer_digests=tuple(
                descriptor.sha256 for descriptor in disk_manifest.value_graph_buffers
            )
            if payload.availability is NamespaceGenerationAvailability.AVAILABLE
            else (),
        )

    def _read_handles(self, path: Path) -> tuple[NamespaceHandleBinding, ...] | None:
        """Return this generation's Handle bindings, or `None` if lost.

        Empty is a real answer: a generation with no Handles writes an empty
        file, and this method returns `()` for it. An absent or damaged file is
        a different answer, as in the lane reads beside this one.
        """

        try:
            payload = read_present(path)
            if payload is None:
                raise FileNotFoundError("the Handle lane is absent")
            lines = payload.decode("utf-8").splitlines()
        except (FileNotFoundError, UnicodeError) as error:
            logger.warning(
                "namespace generation Handle lane unreadable | path={} reason={}",
                str(path),
                str(error),
            )
            return None
        bindings: list[NamespaceHandleBinding] = []
        public_paths: set[str] = set()
        for line_number, line in enumerate(lines, start=1):
            if line.strip() == "":
                continue
            try:
                record = NamespaceHandleRecord.model_validate(parse_json_object(line))
            except (ValueError, ValidationError) as error:
                logger.warning(
                    "namespace generation Handle record dropped | path={} line={} "
                    "reason={}",
                    str(path),
                    line_number,
                    str(error),
                )
                continue
            if record.binding.public_path in public_paths:
                continue
            public_paths.add(record.binding.public_path)
            bindings.append(record.binding)
        return tuple(bindings)

    def _read_observation(
        self,
        directory: Path,
        descriptor: NamespaceLaneDescriptor,
    ) -> AgentDataPlaneNamespaceObservation | None:
        payload = self._read_lane(directory, descriptor)
        if payload is None:
            return None
        try:
            record = NamespaceObservationRecord.model_validate(
                parse_json_object(payload.decode("utf-8"))
            )
        except (UnicodeError, ValueError, ValidationError):
            return None
        return record.observation

    @staticmethod
    def _read_lane(
        directory: Path,
        descriptor: NamespaceLaneDescriptor | None,
    ) -> bytes | None:
        if descriptor is None:
            return None
        path = directory / descriptor.filename
        if path.parent != directory:
            return None
        payload = read_present(path)
        if payload is None:
            return None
        if (
            len(payload) != descriptor.payload_size
            or sha256(payload).hexdigest() != descriptor.sha256
        ):
            return None
        return payload

    def _write_buffers(
        self,
        staging: Path,
        buffers: tuple[NamespaceGraphBuffer, ...],
        *,
        held: dict[str, tuple[Path, ...]],
    ) -> tuple[NamespaceBufferDescriptor, ...]:
        if not buffers:
            return ()
        root = staging / _BUFFERS_DIRNAME
        ensure_directory(root)
        descriptors: list[NamespaceBufferDescriptor] = []
        for ordinal, buffer in enumerate(buffers):
            target = root / _buffer_filename(ordinal)
            if isinstance(buffer, HeldNamespaceBuffer):
                self._take_over(target, buffer, held.get(buffer.sha256, ()))
                descriptors.append(
                    NamespaceBufferDescriptor(
                        ordinal=ordinal,
                        payload_size=buffer.payload_size,
                        sha256=buffer.sha256,
                    )
                )
                continue
            write_new_file(target, buffer, permissions=0o666)
            descriptors.append(
                NamespaceBufferDescriptor(
                    ordinal=ordinal,
                    payload_size=len(buffer),
                    sha256=NamespacePayloadChecksum(sha256(buffer).hexdigest()),
                )
            )
        sync_directory(root)
        return tuple(descriptors)

    @staticmethod
    def _take_over(
        target: Path, buffer: HeldNamespaceBuffer, sources: tuple[Path, ...]
    ) -> None:
        """Link the held file of ``buffer``'s digest; its bytes are already durable.

        A source is the head's file first and its demoted place second, so a
        base demoted while it is read is still found.
        """

        for source in sources:
            try:
                os.link(source, target)
            except FileNotFoundError:
                continue
            except OSError as error:
                raise NamespaceGenerationBaseUnavailable(
                    "FilesystemNamespaceGenerationStore._take_over: a held buffer "
                    f"could not be linked; source={str(source)!r} "
                    f"reason={type(error).__name__}: {error}"
                ) from error
            if target.stat().st_size == buffer.payload_size:
                return
            target.unlink()
        raise NamespaceGenerationBaseUnavailable(
            "FilesystemNamespaceGenerationStore._take_over: the generation this "
            f"one continues holds no buffer of digest {buffer.sha256!r}"
        )

    def _held_buffer_files(
        self, context_id: ContextId, base: NamespaceGenerationRef | None
    ) -> dict[str, tuple[Path, ...]]:
        """Each buffer file of ``base``, by digest, in every place it may be."""

        if base is None:
            return {}
        held: dict[str, list[Path]] = {}
        for directory in (
            namespace_generation_dir(
                self._instance_root, context_id, base.step_terminal_message_id
            ),
            demoted_namespace_generation_dir(
                self._instance_root, context_id, base.step_terminal_message_id
            ),
        ):
            try:
                manifest_bytes = self._read_manifest_bytes(directory, base)
            except OSError as error:
                raise NamespaceGenerationBaseUnavailable(
                    "FilesystemNamespaceGenerationStore._held_buffer_files: the "
                    f"generation this one continues could not be read; {error}"
                ) from error
            if manifest_bytes is None:
                continue
            try:
                disk_manifest = NamespaceGenerationDiskManifest.model_validate(
                    parse_json_object(manifest_bytes.decode("utf-8"))
                )
            except (UnicodeError, ValueError, ValidationError):
                continue
            if disk_manifest.context_id != context_id:
                continue
            for descriptor in disk_manifest.value_graph_buffers:
                held.setdefault(descriptor.sha256, []).append(
                    directory / _BUFFERS_DIRNAME / _buffer_filename(descriptor.ordinal)
                )
        return {digest: tuple(paths) for digest, paths in held.items()}

    @staticmethod
    def _read_buffers(
        directory: Path,
        descriptors: tuple[NamespaceBufferDescriptor, ...],
    ) -> tuple[bytes, ...] | None:
        """Every buffer as its descriptor states it, or `None` if one is not."""

        buffers: list[bytes] = []
        for descriptor in descriptors:
            path = directory / _BUFFERS_DIRNAME / _buffer_filename(descriptor.ordinal)
            payload = read_present(path)
            if payload is None:
                return None
            if (
                len(payload) != descriptor.payload_size
                or sha256(payload).hexdigest() != descriptor.sha256
            ):
                return None
            buffers.append(payload)
        return tuple(buffers)

    @staticmethod
    def _empty_observation() -> AgentDataPlaneNamespaceObservation:
        return AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(),
            variables=(),
            variable_memory_total_bytes=0,
        )

    @staticmethod
    def _lane_descriptor(
        *,
        filename: str,
        payload: bytes,
    ) -> NamespaceLaneDescriptor:
        return NamespaceLaneDescriptor(
            filename=filename,
            payload_size=len(payload),
            sha256=NamespacePayloadChecksum(sha256(payload).hexdigest()),
        )

    @staticmethod
    def _canonical_json(model: BaseModel) -> bytes:
        return canonical_json(model.model_dump(mode="json"), allow_nan=True).encode(
            "utf-8"
        )


def _buffer_filename(ordinal: int) -> str:
    return f"{ordinal}.bin"


__all__ = [
    "FilesystemNamespaceGenerationStore",
    "context_namespace_generations_root",
    "demoted_namespace_generation_dir",
    "namespace_generation_dir",
]
