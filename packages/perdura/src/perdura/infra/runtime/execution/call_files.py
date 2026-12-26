"""The files one call attaches, publishes and shows."""

from dataclasses import dataclass
from hashlib import sha256
from typing import Protocol

from perdura.abi.plugin.file_shown import FileShowDetection, FileShownFact
from perdura.abi.plugin.observation_shown import ObservationShownFact
from perdura.abi.plugin.resource import MediaType
from perdura.abi.resource_attachment import ResourceAttachment, SubmittedResource
from perdura.app.context_agent_messages import ContextChannelSender
from perdura.app.work_result_files import AgentSubmissionFiles, SubmissionFile
from perdura.infra.runtime.execution.recorded_call import RecordedCall
from perdura.kernel.context.work.publications import PublicationFile
from perdura.kernel.execution.file_shown_messages import (
    SHOW_FILE_SHOWN,
    PublishFileShown,
)
from perdura.kernel.execution.observation_shown_messages import (
    SHOW_OBSERVATION,
    PublishObservationShown,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    MessageId,
    OccurredAt,
    ResourceId,
)


class ResourceRegistrarPort(Protocol):
    async def register(
        self,
        *,
        idempotency_key: IdempotencyKey,
        data: bytes,
        media_type: MediaType,
        occurred_at: OccurredAt,
    ) -> ResourceId: ...
    async def materialize_path(self, resource_id: ResourceId) -> str: ...


@dataclass(frozen=True)
class CallFiles:
    call: RecordedCall
    resources: ResourceRegistrarPort
    submission_files: AgentSubmissionFiles
    messages: ContextChannelSender

    async def stage_attachments(
        self, files: tuple[str, ...]
    ) -> tuple[ResourceAttachment, ...]:
        if not files:
            return ()
        async with self.call.coordinator.held():
            staged = await self._read_attachment_sources_held(files)
        attachments = []
        for index, item in enumerate(staged):
            if isinstance(item, ResourceAttachment):
                attachments.append(item)
                continue
            resource_id = await self.resources.register(
                idempotency_key=IdempotencyKey(
                    f"{self.call.operation_id}:attachment:{index}"
                ),
                data=item.content,
                media_type=item.media_type,
                occurred_at=self.call.clock(),
            )
            attachments.append(
                ResourceAttachment(resource_id=resource_id, name=item.name)
            )
        async with self.call.coordinator.held():
            await self.call.live_held()
        return tuple(attachments)

    async def _read_attachment_sources_held(
        self, files: tuple[str, ...]
    ) -> tuple[ResourceAttachment | SubmissionFile, ...]:
        await self.call.live_held()
        staged: dict[str, ResourceAttachment | SubmissionFile] = {}
        for path in dict.fromkeys(files):
            if path.startswith("result:"):
                staged[path] = await self.messages.result_attachment(
                    self.call.caller, MessageId(path.removeprefix("result:"))
                )
            else:
                item = await self.submission_files.read_held(self.call.caller, path)
                staged.setdefault(item.canonical_path or path, item)
        return tuple(staged.values())

    async def work_result_files(
        self, files: tuple[str, ...], command_id: CommandId
    ) -> tuple[PublicationFile, ...]:
        if files and self.call.sources is not None:
            # Registering the files is already an effect.
            await self.call.sources.confirm_held()
        async with self.call.coordinator.held():
            await self.call.live_held()
            staged = tuple(
                [
                    await self.submission_files.read_held(self.call.caller, path)
                    for path in files
                ]
            )
        canonical = {}
        for path, content in zip(files, staged, strict=True):
            canonical.setdefault(content.canonical_path or path, content)
        attachments = []
        for index, (path, content) in enumerate(canonical.items()):
            resource_id = await self.resources.register(
                idempotency_key=IdempotencyKey(f"{command_id}:result:{index}"),
                data=content.content,
                media_type=content.media_type,
                occurred_at=self.call.clock(),
            )
            attachments.append(
                PublicationFile(
                    path=path,
                    resource=SubmittedResource(
                        resource_id=resource_id,
                        name=content.name,
                        location=content.location,
                    ),
                )
            )
        return tuple(attachments)

    async def publish_file_shown(self, fact: FileShowDetection, content: bytes) -> None:
        async with self.call.coordinator.hold():
            await self.call.live_held()
        if sha256(content).hexdigest() != fact.sha256:
            raise ValueError("Shown content does not match its immutable digest")
        resource_id = await self.resources.register(
            idempotency_key=IdempotencyKey(
                f"file.show:{self.call.context_id}:{self.call.operation_id}:{fact.sha256}:{fact.page}"
            ),
            data=content,
            media_type=MediaType(fact.media_type),
            occurred_at=self.call.clock(),
        )
        stamped = FileShownFact(
            **fact.model_dump(),
            operation_id=self.call.operation_id,
            source_path=fact.path,
            resource_id=resource_id,
            resource_path=await self.resources.materialize_path(resource_id),
        )
        async with self.call.coordinator.hold():
            await self.call.live_held()
            command_id = self.call.command_id("file.shown")
            await self.call.submit(
                Command(
                    command_id=command_id,
                    name=SHOW_FILE_SHOWN,
                    data=PublishFileShown(
                        fact=stamped,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=self.call.clock(),
                    ),
                )
            )

    async def publish_observation_shown(self, fact: ObservationShownFact) -> None:
        async with self.call.coordinator.hold():
            await self.call.live_held()
            command_id = self.call.command_id("observation.shown")
            await self.call.submit(
                Command(
                    command_id=command_id,
                    name=SHOW_OBSERVATION,
                    data=PublishObservationShown(
                        fact=fact.model_copy(
                            update={"operation_id": self.call.operation_id}
                        ),
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=self.call.clock(),
                    ),
                )
            )
