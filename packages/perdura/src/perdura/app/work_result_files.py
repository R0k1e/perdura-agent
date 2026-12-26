"""The files a call attaches: read, each one once, and registered."""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.plugin.resource import MediaType
from perdura.abi.resource_attachment import ResourceAttachment, ResourceLocation
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import MessageId, OccurredAt, ResourceId

_DELIVERED = "result:"


@dataclass(frozen=True)
class SubmissionFile:
    name: str
    content: bytes
    media_type: MediaType
    location: ResourceLocation | None = None
    canonical_path: str = ""


class AgentSubmissionFiles(Protocol):
    async def read_held(self, caller: ContextCaller, path: str) -> SubmissionFile: ...


class ResourceRegistrar(Protocol):
    async def register(
        self,
        *,
        idempotency_key: IdempotencyKey,
        data: bytes,
        media_type: MediaType,
        occurred_at: OccurredAt,
    ) -> ResourceId: ...


class HeldResources(Protocol):
    async def resolve_record(self, resource_id: ResourceId) -> ResourceRecord: ...

    def content(self, record: ResourceRecord) -> bytes: ...


@dataclass(frozen=True)
class NamedFile[File]:
    """One file of a call, under the first path that led to it."""

    path: str
    identity: str
    file: File


def delivered_version(path: str) -> MessageId | None:
    """The delivered file version a ``result:`` name stands for."""

    if not path.startswith(_DELIVERED):
        return None
    return MessageId(path.removeprefix(_DELIVERED))


async def delivered_file(
    held: HeldResources, attachment: ResourceAttachment
) -> SubmissionFile:
    """A delivered file as another Context's store takes it."""

    record = await held.resolve_record(attachment.resource_id)
    return SubmissionFile(
        name=attachment.name, content=held.content(record), media_type=record.media_type
    )


async def named_files[File: SubmissionFile | ResourceAttachment](
    paths: Sequence[str], read: Callable[[str], Awaitable[File]]
) -> tuple[NamedFile[File], ...]:
    """The files these paths lead to, each once: two paths may lead to one file."""

    found: dict[str, NamedFile[File]] = {}
    for path in dict.fromkeys(paths):
        file = await read(path)
        canonical = file.canonical_path if isinstance(file, SubmissionFile) else ""
        identity = canonical or path
        found.setdefault(identity, NamedFile(path, identity, file))
    return tuple(found.values())


async def staged_files[File: SubmissionFile | ResourceAttachment](
    files: Sequence[NamedFile[File]],
    target: ResourceRegistrar,
    key: Callable[[int, str], str],
    occurred_at: OccurredAt,
) -> tuple[ResourceAttachment, ...]:
    """Register these files with the store of the Context that receives them.

    ``key`` names a registration by the file's place and identity, so the same
    Command again registers nothing twice. A file the receiving Context
    already holds stays as it is.
    """

    attachments = []
    for place, named in enumerate(files):
        file = named.file
        if isinstance(file, ResourceAttachment):
            attachments.append(file)
            continue
        resource_id = await target.register(
            idempotency_key=IdempotencyKey(key(place, named.identity)),
            data=file.content,
            media_type=file.media_type,
            occurred_at=occurred_at,
        )
        attachments.append(ResourceAttachment(resource_id=resource_id, name=file.name))
    return tuple(attachments)
