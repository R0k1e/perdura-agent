"""Native publication fixture with actual filesystem authorization and resource reduction."""

from mimetypes import guess_type
from pathlib import Path

from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.resource import MediaType
from perdura.app.work_result_files import SubmissionFile
from perdura.infra.persistence.context.layout import context_resources_root
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.context.definitions import reduce_context_message
from perdura.kernel.messaging.idempotency import derive_resource_id
from perdura.kernel.resource.commands import RegisterResource, decide_register_resource
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import MessageId


class NativePublication:
    """Isolate byte storage while retaining native path and resource reductions."""

    def __init__(self, boundary):
        self.boundary = boundary
        self.store = ContentAddressedResourceStore(
            context_resources_root(
                boundary.template.instance_root, boundary.template.context_id
            )
        )

    async def read_held(self, caller, path):
        resolved = self.boundary.template.services.filesystem_projection.resolve(
            Path(path), required_access=FileAccess.READ_ONLY
        ).source
        return SubmissionFile(
            name=resolved.name,
            content=resolved.read_bytes(),
            canonical_path=str(resolved.resolve()),
            media_type=MediaType(
                guess_type(resolved.name)[0] or "application/octet-stream"
            ),
        )

    async def register(self, *, idempotency_key, data, media_type, occurred_at):
        resource_id = derive_resource_id(idempotency_key)
        written = self.store.put(data)
        record = ResourceRecord(
            resource_id=resource_id,
            digest=written.digest,
            size=written.size,
            media_type=media_type,
            locator=written.locator,
        )
        facts = decide_register_resource(
            RegisterResource(
                record=record,
                message_id=MessageId(f"{resource_id}:registered"),
                occurred_at=occurred_at,
            ),
            self.boundary.state.resources,
            integrity_verified=True,
        )
        for fact in facts:
            self.boundary.state = reduce_context_message(self.boundary.state, fact)
        return resource_id

    async def materialize_path(self, resource_id):
        return f"/resource-store/{resource_id}"


class ProjectedSubmissionFiles:
    """The files a call of code names, read through its own filesystem view."""

    def __init__(self, filesystem_projection) -> None:
        self.projection = filesystem_projection

    async def read_held(self, caller, path):
        del caller
        resolved = self.projection.resolve(
            Path(path), required_access=FileAccess.READ_ONLY
        ).source
        return SubmissionFile(
            name=resolved.name,
            content=resolved.read_bytes(),
            canonical_path=str(resolved.resolve()),
            media_type=MediaType(
                guess_type(resolved.name)[0] or "application/octet-stream"
            ),
        )
