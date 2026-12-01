"""Context attachment materialization into the workdir (behavior tests).

Self-contained: builds a real content-addressed store and a minimal ContextState
on a tmp path; no spec file, loader, or runtime is required.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.communication_state import (
    channel_with_members,
    merge_communication_states,
)
from helpers.context_execution import responsible_descriptor
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.resource import MediaType
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.context.layout import context_resources_root
from perdura.infra.plugin.artifact_materializer import materialize_confined_file
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.execution.attachment_materialization import (
    materialize_context_attachments,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.reducer import CommunicationState, EndpointProjection
from perdura.kernel.context.goal import ContextGoalSignature
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.resource.models import (
    ResourceRecord,
    ResourceScope,
    ResourceState,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    ResourceId,
)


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


def _channel(channel_id: str, context_id: str) -> CommunicationState:
    """A Channel the Task is in, which is what makes it the Task's."""

    return channel_with_members(
        ChannelId(channel_id),
        "ui",
        (
            EndpointProjection(
                endpoint=CommunicationEndpoint(
                    endpoint_id=context_endpoint_id(context_id),
                    descriptor=responsible_descriptor(ContextId(context_id)),
                ),
                registered_at=OccurredAt(1),
            ),
        ),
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


def _state(
    *,
    channels: tuple[CommunicationState, ...],
    messages: tuple[PostedCommunicationMessage, ...],
    records: tuple[ResourceRecord, ...],
) -> ContextState:
    merged = merge_communication_states(*channels)
    return ContextState(
        record=ContextRecord(
            context_id=ContextId("task-1"),
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Attachments",
            goal="",
        ),
        communication=merged.model_copy(update={"messages": messages}),
        resources=ResourceState(scope=ResourceScope.CONTEXT, records=records),
    )


def _workdir(instance_root: Path, context_id: str) -> Path:
    workdir = instance_root / context_id / "workdir"
    workdir.mkdir(parents=True, exist_ok=True)
    return workdir


def test_materializes_committed_attachment_into_workdir(tmp_path: Path) -> None:
    record = _register(tmp_path, "rid-1", b"report body")
    state = _state(
        channels=(_channel("channel-1", "task-1"),),
        messages=(
            _message(
                "m1",
                "channel-1",
                (
                    ResourceAttachment(
                        resource_id=ResourceId("rid-1"), name="report.txt"
                    ),
                ),
            ),
        ),
        records=(record,),
    )
    workdir = _workdir(tmp_path, "task-1")

    materialize_context_attachments(
        state=state,
        instance_root=tmp_path,
        context_id=ContextId("task-1"),
        private_root=workdir / ".perdura",
    )

    target = workdir / ".perdura" / "attachments" / "rid-1" / "report.txt"
    assert target.read_bytes() == b"report body"


def test_multiple_and_repeated_materialization_is_idempotent(tmp_path: Path) -> None:
    record_a = _register(tmp_path, "rid-a", b"aaa")
    record_b = _register(tmp_path, "rid-b", b"bbb")
    state = _state(
        channels=(_channel("channel-1", "task-1"),),
        messages=(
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
        ),
        records=(record_a, record_b),
    )
    workdir = _workdir(tmp_path, "task-1")
    args = dict(
        state=state,
        instance_root=tmp_path,
        context_id=ContextId("task-1"),
        private_root=workdir / ".perdura",
    )

    materialize_context_attachments(**args)
    first = (workdir / ".perdura/attachments/rid-a/a.txt").stat().st_mtime_ns
    materialize_context_attachments(**args)

    assert (workdir / ".perdura/attachments/rid-a/a.txt").read_bytes() == b"aaa"
    assert (workdir / ".perdura/attachments/rid-b/b.txt").read_bytes() == b"bbb"
    # Idempotent: an unchanged file is skipped, so it is not rewritten.
    assert (workdir / ".perdura/attachments/rid-a/a.txt").stat().st_mtime_ns == first


def test_attachment_on_another_task_channel_is_not_materialized(tmp_path: Path) -> None:
    record = _register(tmp_path, "rid-1", b"other task")
    state = _state(
        channels=(_channel("channel-2", "task-2"),),
        messages=(
            _message(
                "m1",
                "channel-2",
                (ResourceAttachment(resource_id=ResourceId("rid-1"), name="x.txt"),),
            ),
        ),
        records=(record,),
    )
    workdir = _workdir(tmp_path, "task-1")

    materialize_context_attachments(
        state=state,
        instance_root=tmp_path,
        context_id=ContextId("task-1"),
        private_root=workdir / ".perdura",
    )

    assert not (workdir / ".perdura" / "attachments").exists()


def test_unregistered_resource_is_skipped(tmp_path: Path) -> None:
    state = _state(
        channels=(_channel("channel-1", "task-1"),),
        messages=(
            _message(
                "m1",
                "channel-1",
                (ResourceAttachment(resource_id=ResourceId("ghost"), name="g.txt"),),
            ),
        ),
        records=(),
    )
    workdir = _workdir(tmp_path, "task-1")

    materialize_context_attachments(
        state=state,
        instance_root=tmp_path,
        context_id=ContextId("task-1"),
        private_root=workdir / ".perdura",
    )

    assert not (workdir / ".perdura" / "attachments" / "ghost").exists()


def test_traversal_filename_is_basenamed_and_confined(tmp_path: Path) -> None:
    record = _register(tmp_path, "rid-1", b"safe")
    state = _state(
        channels=(_channel("channel-1", "task-1"),),
        messages=(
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
        ),
        records=(record,),
    )
    workdir = _workdir(tmp_path, "task-1")

    materialize_context_attachments(
        state=state,
        instance_root=tmp_path,
        context_id=ContextId("task-1"),
        private_root=workdir / ".perdura",
    )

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


@pytest.mark.parametrize("replacement", [None, b"changed projection"])
def test_declared_inputs_restore_from_resources_without_communication_channels(
    tmp_path: Path, replacement: bytes | None
) -> None:
    record = _register(tmp_path, "input-1", b"declared bytes")
    state = _state(channels=(), messages=(), records=(record,))
    state = state.model_copy(
        update={
            "record": state.record.model_copy(
                update={
                    "goal_signature": ContextGoalSignature(inputs=(record.resource_id,))
                }
            )
        }
    )
    private = tmp_path / "private"
    materialize_context_attachments(
        state=state,
        instance_root=tmp_path,
        context_id=ContextId("task-1"),
        private_root=private,
    )
    target = private / "attachments" / str(record.resource_id) / "content"
    assert target.read_bytes() == b"declared bytes"
    if replacement is None:
        target.unlink()
    else:
        target.write_bytes(replacement)
    materialize_context_attachments(
        state=state,
        instance_root=tmp_path,
        context_id=ContextId("task-1"),
        private_root=private,
    )
    assert target.read_bytes() == _store(tmp_path).read(record)
