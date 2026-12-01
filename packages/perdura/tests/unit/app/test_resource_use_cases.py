from __future__ import annotations

from pathlib import Path
from typing import cast
from unittest.mock import MagicMock

import pytest
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.resource import MediaType
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.file_use_cases import FileRuntime, FileUseCases
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.contracts.public.filesystem.commands import (
    FileUploadRequest,
    ResourceUploadResponse,
)
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.resource.commands import (
    REGISTER_INSTANCE_RESOURCE,
    RegisterResource,
    register_resource_command_name,
)
from perdura.kernel.resource.errors import ResourceAccessDenied
from perdura.kernel.resource.messages import (
    ResourceRegistered,
    reduce_resource_message,
    resource_registered_name,
)
from perdura.kernel.resource.models import (
    ResourceScope,
    ResourceState,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    LogPosition,
    OccurredAt,
    PrincipalId,
    RequestId,
    ResourceId,
    RuntimeComponentId,
)


def _call_context(idempotency_key: IdempotencyKey) -> MutationCallContext:
    return MutationCallContext(
        call=BoundaryCallContext(
            request_id=RequestId("resource-upload-request"),
            principal_id=PrincipalId("operator"),
            capabilities=frozenset(),
            source_plane=BoundarySourcePlane.PUBLIC,
            trace_context=BoundaryTraceContext(),
        ),
        idempotency_key=idempotency_key,
    )


class _Access:
    def __init__(self, scope: ResourceScope) -> None:
        self.state = ResourceState(scope=scope)
        self.commands: list[Command] = []

    def snapshot(self) -> ResourceState:
        return self.state

    def writable(self) -> bool:
        return True

    async def submit(self, command: Command) -> AppendReceipt:
        self.commands.append(command)
        if command.name != register_resource_command_name(self.state.scope):
            raise AssertionError(f"unexpected command name {command.name!r}")
        payload = RegisterResource.model_validate(command.data)
        message = Message(
            meta=MessageMeta(
                id=payload.message_id,
                name=resource_registered_name(self.state.scope),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("test:resource"),
                ),
                at=payload.occurred_at,
            ),
            data=ResourceRegistered.model_validate(
                payload.record.model_dump(mode="python")
            ),
        )

        self.state = reduce_resource_message(self.state, message)
        return AppendReceipt(
            first_position=LogPosition(len(self.commands)),
            last_position=LogPosition(len(self.commands)),
            message_ids=(payload.message_id,),
        )


class _ReadOnlyAccess(_Access):
    def writable(self) -> bool:
        return False


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("scope", "command_name"),
    (
        (ResourceScope.INSTANCE, REGISTER_INSTANCE_RESOURCE),
        (ResourceScope.CONTEXT, register_resource_command_name(ResourceScope.CONTEXT)),
    ),
)
async def test_register_commits_one_scope_owned_resource_before_reading(
    tmp_path: Path,
    scope: ResourceScope,
    command_name: str,
) -> None:
    access = _Access(scope)
    service = ResourceApplicationService(
        scope=scope,
        store=ContentAddressedResourceStore(tmp_path / scope.value),
        access=access,
    )

    resource_id = await service.register(
        idempotency_key=IdempotencyKey("upload-1"),
        data=b"canonical bytes",
        media_type=MediaType("application/octet-stream"),
        occurred_at=OccurredAt(10.0),
    )

    assert access.commands[0].name == command_name
    command_data = access.commands[0].data
    assert isinstance(command_data, RegisterResource | RegisterResource)
    assert command_data.record.resource_id == resource_id
    assert str(resource_id) not in {
        str(command_data.record.digest),
        str(command_data.record.locator),
    }
    assert service.read(resource_id) == b"canonical bytes"
    assert service.resolve_record(resource_id) == command_data.record


def test_read_rejects_content_not_registered_in_the_owning_state(
    tmp_path: Path,
) -> None:
    service = ResourceApplicationService(
        scope=ResourceScope.CONTEXT,
        store=ContentAddressedResourceStore(tmp_path / "context"),
        access=_Access(ResourceScope.CONTEXT),
    )

    with pytest.raises(ValueError, match="not registered"):
        service.read(ResourceId("foreign"))


@pytest.mark.anyio
async def test_read_only_resource_service_rejects_before_writing_bytes(
    tmp_path: Path,
) -> None:
    root = tmp_path / "archive-resources"
    service = ResourceApplicationService(
        scope=ResourceScope.CONTEXT,
        store=ContentAddressedResourceStore(root),
        access=_ReadOnlyAccess(ResourceScope.CONTEXT),
    )

    with pytest.raises(ResourceAccessDenied, match="read-only"):
        await service.register(
            idempotency_key=IdempotencyKey("archived-upload"),
            data=b"must-not-be-written",
            media_type=MediaType("application/octet-stream"),
            occurred_at=OccurredAt(11.0),
        )

    assert not root.exists()


class _FileRuntime:
    def __init__(
        self,
        *,
        instance_service: ResourceApplicationService,
    ) -> None:
        self._instance_service = instance_service

    def instance_resource_service(self) -> ResourceApplicationService:
        return self._instance_service


@pytest.mark.anyio
async def test_global_file_upload_returns_only_registered_resource_identity(
    tmp_path: Path,
) -> None:
    instance_service = ResourceApplicationService(
        scope=ResourceScope.INSTANCE,
        store=ContentAddressedResourceStore(tmp_path / "instance-resources"),
        access=_Access(ResourceScope.INSTANCE),
    )
    runtime = cast(
        FileRuntime,
        _FileRuntime(instance_service=instance_service),
    )
    use_cases = FileUseCases(
        runtime=runtime,
        clock=lambda: OccurredAt(20.0),
        backend_files=MagicMock(),
    )
    request = FileUploadRequest(
        filename="report.txt",
        content=b"report",
        media_type="text/plain",
    )

    instance_result = await use_cases.upload_instance(
        request,
        call_context=_call_context(IdempotencyKey("global-report")),
    )
    assert set(ResourceUploadResponse.model_fields) == {"resource_id", "filename"}
    assert instance_service.read(instance_result.unwrap().resource_id) == b"report"
