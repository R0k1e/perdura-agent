"""Context attachment materialization into the workdir (behavior tests).

Self-contained: builds a real content-addressed store and the rows of one stored
Context on a tmp path; no spec file, loader, or runtime is required.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.context_store import open_context_store
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.resource import MediaType
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.infra.persistence.context.layout import context_resources_root
from perdura.infra.plugin.artifact_materializer import materialize_confined_file
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.execution.attachment_materialization import (
    context_attachments,
    materialize_attachments,
)
from perdura.kernel.communication.channel_records import (
    ChannelMembership,
    ChannelProjection,
    EndpointProjection,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    CommunicationEndpoint,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    ResourceId,
)
from pydantic import BaseModel


def _store(instance_root: Path) -> ContentAddressedResourceStore:
    return ContentAddressedResourceStore(
        context_resources_root(instance_root, ContextId("task-1"))
    )


def _register(instance_root: Path, resource_id: str, data: bytes) -> ResourceRecord:
    written = _store(instance_root).put(data)
    return ResourceRecord(
        resource_id=ResourceId(resource_id),
        digest=written.digest,
        size=written.size,
        media_type=MediaType("text/plain"),
        locator=written.locator,
    )


def _channel(channel_id: str, context_id: str) -> tuple[BaseModel, ...]:
    """A Channel the Task is in, which is what makes it the Task's."""

    endpoint_id = context_endpoint_id(context_id)
    return (
        EndpointProjection(
            endpoint=CommunicationEndpoint(
                endpoint_id=endpoint_id,
                descriptor=responsible_descriptor(ContextId(context_id)),
            ),
            registered_at=OccurredAt(1),
        ),
        ChannelProjection(
            definition=ChannelDefinition(
                channel_id=ChannelId(channel_id), name=ChannelName("ui")
            ),
            created_at=OccurredAt(1),
        ),
        ChannelMembership(channel_id=ChannelId(channel_id), endpoint_id=endpoint_id),
    )


def _message(
    message_id: str,
    channel_id: str,
    attachments: tuple[ResourceAttachment, ...],
) -> PostedCommunicationMessage:
    sender = context_endpoint_id("uploader")
    return PostedCommunicationMessage(
        origin=None,
        message_id=MessageId(message_id),
        channel_id=ChannelId(channel_id),
        sender_endpoint_id=sender,
        content=TextMessageContent(kind=MessageContentKind.TEXT, text="[FILE UPLOAD]"),
        attachments=attachments,
        reply_to=None,
        occurred_at=OccurredAt(2.0),
    )


async def _materialize(
    instance_root: Path,
    workdir: Path,
    *rows: BaseModel,
) -> None:
    """Store these rows as one Task and write the attachments it holds."""

    store = await open_context_store(
        instance_root / "domain.db", *rows, context_id=ContextId("task-1")
    )
    held = await store.read(context_attachments)
    materialize_attachments(
        held,
        instance_root=instance_root,
        context_id=ContextId("task-1"),
        private_root=workdir / ".perdura",
    )


def _workdir(instance_root: Path, context_id: str) -> Path:
    workdir = instance_root / context_id / "workdir"
    workdir.mkdir(parents=True, exist_ok=True)
    return workdir


@pytest.mark.anyio
async def test_materializes_committed_attachment_into_workdir(tmp_path: Path) -> None:
    record = _register(tmp_path, "rid-1", b"report body")
    rows = (
        *_channel("channel-1", "task-1"),
        _message(
            "m1",
            "channel-1",
            (ResourceAttachment(resource_id=ResourceId("rid-1"), name="report.txt"),),
        ),
        record,
    )
    workdir = _workdir(tmp_path, "task-1")

    await _materialize(tmp_path, workdir, *rows)

    target = workdir / ".perdura" / "attachments" / "rid-1" / "report.txt"
    assert target.read_bytes() == b"report body"


@pytest.mark.anyio
async def test_multiple_and_repeated_materialization_is_idempotent(
    tmp_path: Path,
) -> None:
    record_a = _register(tmp_path, "rid-a", b"aaa")
    record_b = _register(tmp_path, "rid-b", b"bbb")
    rows = (
        *_channel("channel-1", "task-1"),
        _message(
            "m1",
            "channel-1",
            (ResourceAttachment(resource_id=ResourceId("rid-a"), name="a.txt"),),
        ),
        _message(
            "m2",
            "channel-1",
            (ResourceAttachment(resource_id=ResourceId("rid-b"), name="b.txt"),),
        ),
        record_a,
        record_b,
    )
    workdir = _workdir(tmp_path, "task-1")
    store = await open_context_store(
        tmp_path / "domain.db", *rows, context_id=ContextId("task-1")
    )
    args = dict(
        instance_root=tmp_path,
        context_id=ContextId("task-1"),
        private_root=workdir / ".perdura",
    )

    materialize_attachments(await store.read(context_attachments), **args)
    first = (workdir / ".perdura/attachments/rid-a/a.txt").stat().st_mtime_ns
    materialize_attachments(await store.read(context_attachments), **args)

    assert (workdir / ".perdura/attachments/rid-a/a.txt").read_bytes() == b"aaa"
    assert (workdir / ".perdura/attachments/rid-b/b.txt").read_bytes() == b"bbb"
    # Idempotent: an unchanged file is skipped, so it is not rewritten.
    assert (workdir / ".perdura/attachments/rid-a/a.txt").stat().st_mtime_ns == first


@pytest.mark.anyio
async def test_attachment_on_another_task_channel_is_not_materialized(
    tmp_path: Path,
) -> None:
    record = _register(tmp_path, "rid-1", b"other task")
    rows = (
        *_channel("channel-2", "task-2"),
        _message(
            "m1",
            "channel-2",
            (ResourceAttachment(resource_id=ResourceId("rid-1"), name="x.txt"),),
        ),
        record,
    )
    workdir = _workdir(tmp_path, "task-1")

    await _materialize(tmp_path, workdir, *rows)

    assert not (workdir / ".perdura" / "attachments").exists()


@pytest.mark.anyio
async def test_unregistered_resource_is_skipped(tmp_path: Path) -> None:
    rows = (
        *_channel("channel-1", "task-1"),
        _message(
            "m1",
            "channel-1",
            (ResourceAttachment(resource_id=ResourceId("ghost"), name="g.txt"),),
        ),
    )
    workdir = _workdir(tmp_path, "task-1")

    await _materialize(tmp_path, workdir, *rows)

    assert not (workdir / ".perdura" / "attachments" / "ghost").exists()


@pytest.mark.anyio
async def test_traversal_filename_is_basenamed_and_confined(tmp_path: Path) -> None:
    record = _register(tmp_path, "rid-1", b"safe")
    rows = (
        *_channel("channel-1", "task-1"),
        _message(
            "m1",
            "channel-1",
            (
                ResourceAttachment(
                    resource_id=ResourceId("rid-1"),
                    name="../../escape.txt",
                ),
            ),
        ),
        record,
    )
    workdir = _workdir(tmp_path, "task-1")

    await _materialize(tmp_path, workdir, *rows)

    assert (workdir / ".perdura/attachments/rid-1/escape.txt").read_bytes() == b"safe"
    assert not (tmp_path / "escape.txt").exists()


def test_materialize_confined_file_skips_equal_and_rejects_escape(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = root / "sub" / "file.bin"

    assert materialize_confined_file(root=root, target=target, content=b"one") is True
    assert materialize_confined_file(root=root, target=target, content=b"one") is False
    assert materialize_confined_file(root=root, target=target, content=b"two") is True
    assert target.read_bytes() == b"two"

    with pytest.raises(ValueError, match="escapes root"):
        materialize_confined_file(
            root=root,
            target=tmp_path / "outside.bin",
            content=b"x",
        )
