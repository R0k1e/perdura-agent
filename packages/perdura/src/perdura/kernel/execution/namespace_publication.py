"""Publish namespace generations from one resident Python interpreter."""

from functools import partial
from hashlib import sha256
from typing import Protocol

from anyio import to_thread
from perdura.kernel.execution.namespace_generation import (
    AvailableNamespaceValueGraph,
    HeldNamespaceBuffer,
    NamespaceGenerationBaseUnavailable,
    NamespaceGenerationManifest,
    NamespaceGenerationOwner,
    NamespaceGenerationRead,
    NamespaceGenerationRef,
    NamespaceGenerationStore,
    NamespacePayloadChecksum,
)
from perdura.kernel.execution.namespace_transport import (
    build_namespace_generation_manifest,
)
from perdura.primitive.identities import CommandId, ContextId, MessageId


class DumpNamespace(Protocol):
    async def __call__(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum]
    ) -> bytes | None: ...


class NamespacePublication:
    """Reuse unchanged buffers from the previous readable generation."""

    def __init__(self, store: NamespaceGenerationStore, context_id: ContextId) -> None:
        self._store = store
        self._context_id = context_id
        self._base: NamespaceGenerationRef | None = None
        self._held: frozenset[NamespacePayloadChecksum] = frozenset()

    def continue_from(self, generation: NamespaceGenerationRead) -> None:
        self._base = generation.reference
        self._held = frozenset(generation.buffer_digests)

    async def publish(
        self,
        dump: DumpNamespace,
        *,
        owner: NamespaceGenerationOwner,
        terminal_message_id: MessageId,
        command_id: CommandId,
    ) -> tuple[NamespaceGenerationRef, NamespaceGenerationManifest]:
        async def capture(
            held: frozenset[NamespacePayloadChecksum],
        ) -> NamespaceGenerationManifest:
            payload = await dump(held_buffers=held)
            if payload is None:
                raise RuntimeError("Namespace dump was unavailable")
            return build_namespace_generation_manifest(
                payload, terminal_message_id=terminal_message_id, command_id=command_id
            )

        async def write(
            manifest: NamespaceGenerationManifest,
            base: NamespaceGenerationRef | None,
        ) -> NamespaceGenerationRef:
            return await to_thread.run_sync(
                partial(
                    self._store.write_generation,
                    self._context_id,
                    owner,
                    manifest,
                    base=base,
                )
            )

        manifest = await capture(self._held)
        try:
            reference = await write(manifest, self._base)
        except NamespaceGenerationBaseUnavailable:
            manifest = await capture(frozenset())
            reference = await write(manifest, None)
        self._base = reference
        graph = manifest.value_graph
        self._held = (
            frozenset(
                buffer.sha256
                if isinstance(buffer, HeldNamespaceBuffer)
                else NamespacePayloadChecksum(sha256(buffer).hexdigest())
                for buffer in graph.buffers
            )
            if isinstance(graph, AvailableNamespaceValueGraph)
            else frozenset()
        )
        return reference, manifest
