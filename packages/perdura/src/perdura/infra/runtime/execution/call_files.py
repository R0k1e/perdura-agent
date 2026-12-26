"""The files one call attaches, publishes and shows."""

from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from typing import Protocol

from perdura.abi.plugin.file_shown import FileShowDetection, FileShownFact
from perdura.abi.plugin.observation_shown import ObservationShownFact
from perdura.abi.plugin.resource import MediaType
from perdura.abi.resource_attachment import ResourceAttachment, SubmittedResource
from perdura.app.context_agent_messages import ContextChannelSender
from perdura.app.work_result_files import (
    AgentSubmissionFiles,
    ResourceRegistrar,
    SubmissionFile,
    delivered_version,
    named_files,
    staged_files,
)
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
    ResourceId,
)


class CallResources(ResourceRegistrar, Protocol):
    async def materialize_path(self, resource_id: ResourceId) -> str: ...


@dataclass(frozen=True)
class CallFiles:
    call: RecordedCall
    resources: CallResources
    submission_files: AgentSubmissionFiles
    messages: ContextChannelSender

    async def stage_attachments(
        self, files: tuple[str, ...]
    ) -> tuple[ResourceAttachment, ...]:
        if not files:
            return ()
        async with self.call.coordinator.held():
            await self.call.live_held()
            named = await named_files(files, self._attached_held)
        attachments = await staged_files(
            named,
            self.resources,
            lambda place, _identity: f"{self.call.operation_id}:attachment:{place}",
            self.call.clock(),
        )
        async with self.call.coordinator.held():
            await self.call.live_held()
        return attachments

    async def _attached_held(self, path: str) -> SubmissionFile | ResourceAttachment:
        version = delivered_version(path)
        if version is not None:
            return await self.messages.result_attachment(self.call.caller, version)
        return await self.submission_files.read_held(self.call.caller, path)

    async def work_result_files(
        self, files: tuple[str, ...], command_id: CommandId
    ) -> tuple[PublicationFile, ...]:
        if files and self.call.sources is not None:
            # Registering the files is already an effect.
            await self.call.sources.confirm_held()
        async with self.call.coordinator.held():
            await self.call.live_held()
            # A delivered result is not a file of this WorkItem: its name is
            # read as a path, and there is none.
            named = await named_files(
                files, partial(self.submission_files.read_held, self.call.caller)
            )
        attachments = await staged_files(
            named,
            self.resources,
            lambda place, _identity: f"{command_id}:result:{place}",
            self.call.clock(),
        )
        return tuple(
            PublicationFile(
                path=item.path,
                resource=SubmittedResource(
                    resource_id=attachment.resource_id,
                    name=attachment.name,
                    location=item.file.location,
                ),
            )
            for item, attachment in zip(named, attachments, strict=True)
        )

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
