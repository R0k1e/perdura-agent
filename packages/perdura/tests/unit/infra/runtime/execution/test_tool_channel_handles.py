"""Agent-visible communication and interaction Handle behavior."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.builtin_plugins import builtin_registry
from helpers.context_execution import responsible_descriptor
from helpers.interaction_support import AcceptingInteractionSupport
from helpers.native_publication import NativePublication
from helpers.native_run_operation_boundary import (
    NativeProviderContext,
    NativeRunOperationBoundary,
)
from helpers.prepared_communication import prepared_channel
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.run_owned_operations import (
    WorkOperation,
    require_run_owned_operations,
)
from perdura.abi.execution.syscall import (
    RecordedSyscallOutcome,
    RecordedSyscallOutcomeUnknown,
    RecordedSyscallSuccess,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.execution.syscall_budget import SyscallBudget, SyscallCeiling
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.execution.tool_outcome import ToolOutcomeReport, ToolReturned
from perdura.abi.execution.work_operations import WorkRegisterWaitRequest
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.channel import ChannelOperation
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.abi.plugin.interaction_protocol import (
    CollectSecretRequest,
    CollectSecretResponse,
    InteractionIntent,
    SecretReferenceAnswer,
)
from perdura.abi.plugin.ownership import OwnerScopeKind, contribution_owner_chain
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.abi.tool.communication_message import (
    read_channel_messages,
    read_channel_reply_thread,
)
from perdura.abi.tool.effect import ToolEffect
from perdura.abi.tool.visible_handles import (
    UserChannelHandle,
    UserChannelReplyHandle,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.infra.runtime.execution.attachment_materialization import (
    materialize_context_attachments,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    BoundVfsSyscallExecutor,
)
from perdura.infra.runtime.sandbox.bootstrap_builtins import invoke_visible_tool_async
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.held_reply import require_held_user_reply
from perdura.kernel.communication.messages import (
    CHANNEL_CREATED,
    ENDPOINT_REGISTERED,
    MEMBER_ADDED,
    ChannelCreated,
    EndpointRegistered,
    MemberAdded,
    MessagePosted,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    CommunicationEndpoint,
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageAddressing,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.reducer import (
    CommunicationState,
    reduce_communication,
)
from perdura.kernel.execution.namespace_state import (
    RuntimeMailboxHandleType,
    StepRuntimeMailboxHandleBinding,
)
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceScope,
    ResourceState,
    canonical_resource_locator,
)
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.kernel.vfs.policy.syscall_guard import KernelOperationTimeoutError
from perdura.plugins.builtin.im.session_handle import (
    IMSessionHandle,
    build_dashboard_session_handle,
)
from perdura.plugins.builtin.primitives.execution_provider import (
    PrimitiveExecutionProvider,
)
from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from perdura.primitive.text import CELL_MARK

_CONTEXT_ID = ContextId("long-context")
_RUN_ID = RunId("run-0")
_OWNED_CHANNEL = operator_channel_id(_CONTEXT_ID)
_FOREIGN_CHANNEL = ChannelId("channel-foreign")


@pytest.fixture(autouse=True)
def _sandbox_dispatch() -> Iterator[None]:
    set_sandbox_ctx(None)
    set_tool_invoker(invoke_visible_tool_async)
    yield
    set_sandbox_ctx(None)
    set_tool_invoker(None)


def _fact(message_id: str, name: MessageName, data: object) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("channel-behavior-test"),
            ),
            at=OccurredAt(1.0),
        ),
        data=data,
    )


def _initial_communication() -> CommunicationState:
    task_endpoint = context_endpoint_id(_CONTEXT_ID)
    dashboard_endpoint = dashboard_endpoint_id(_CONTEXT_ID)
    facts = (
        _fact(
            "endpoint-dashboard",
            ENDPOINT_REGISTERED,
            EndpointRegistered(
                endpoint=CommunicationEndpoint(
                    endpoint_id=dashboard_endpoint,
                    descriptor=ImEndpointDescriptor(
                        kind=EndpointKind.IM,
                        platform="dashboard",
                        connection="default",
                        session=str(_CONTEXT_ID),
                        name="Dashboard",
                        owner_context_id=_CONTEXT_ID,
                        profile_id=None,
                        profile_owner=None,
                    ),
                )
            ),
        ),
        _fact(
            "endpoint-task",
            ENDPOINT_REGISTERED,
            EndpointRegistered(
                endpoint=CommunicationEndpoint(
                    endpoint_id=task_endpoint,
                    descriptor=responsible_descriptor(_CONTEXT_ID),
                )
            ),
        ),
        _fact(
            "channel-owned-created",
            CHANNEL_CREATED,
            ChannelCreated(
                channel=ChannelDefinition(
                    channel_id=_OWNED_CHANNEL,
                    name="Primary",
                )
            ),
        ),
        _fact(
            "channel-foreign-created",
            CHANNEL_CREATED,
            ChannelCreated(
                channel=ChannelDefinition(
                    channel_id=_FOREIGN_CHANNEL,
                    name="Foreign",
                )
            ),
        ),
        _fact(
            "member-owned-task",
            MEMBER_ADDED,
            MemberAdded(channel_id=_OWNED_CHANNEL, endpoint_id=task_endpoint),
        ),
        _fact(
            "member-owned-dashboard",
            MEMBER_ADDED,
            MemberAdded(channel_id=_OWNED_CHANNEL, endpoint_id=dashboard_endpoint),
        ),
        _fact(
            "member-foreign-dashboard",
            MEMBER_ADDED,
            MemberAdded(channel_id=_FOREIGN_CHANNEL, endpoint_id=dashboard_endpoint),
        ),
    )
    state = CommunicationState()
    for fact in facts:
        state = reduce_communication(state, fact)
    return state


class _Access(NativeRunOperationBoundary):
    def __init__(self, root: Path):
        super().__init__(root)
        self.state = self.state.model_copy(
            update={"communication": _initial_communication()}
        )
        self.frames = ()
        self.template = replace(
            self.template,
            services=replace(
                self.template.services,
                interaction_support=AcceptingInteractionSupport(),
                submission_files=NativePublication(self),
            ),
        )


class _ToolFrameRecorder:
    """Sandbox-side tool invocation frames required by handle-method dispatch."""

    def __init__(self) -> None:
        self.tool_outcome_reports: list[ToolOutcomeReport] = []

    @contextmanager
    def tool_scope(self, tool_name: str, effect: ToolEffect | None) -> Iterator[None]:
        del effect
        del tool_name
        yield None

    def append_tool_call(
        self,
        *,
        invocation: object,
        args: object,
        result: object,
        duration_ms: float,
        error: str | None,
    ) -> None:
        del invocation, args, result, duration_ms, error

    async def report_tool_outcome(self, report: ToolOutcomeReport) -> None:
        self.tool_outcome_reports.append(report)


def _kernel_dispatcher() -> VFSDispatcher:
    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_ops(
        tuple(PrimitiveExecutionProvider().ops()),
        owner=contribution_owner_chain(context_lineage=(_CONTEXT_ID,))[0],
    )
    return dispatcher


class _Sandbox(_ToolFrameRecorder):
    """Sandbox surface routing every Tool call through the real kernel dispatcher."""

    context_id = _CONTEXT_ID
    run_id = _RUN_ID

    def __init__(self, access: _Access, *, workdir: Path = Path(".")) -> None:
        super().__init__()
        self._access = access
        self._workdir = workdir
        self._dispatcher = _kernel_dispatcher()
        self.calls: list[tuple[str, JsonObject]] = []

    async def sys_call(self, name: str, arguments: JsonObject) -> JsonValue:
        self.calls.append((name, arguments))
        executor = self._access.executor(
            name, arguments, operation_id=OperationId(f"operation-{len(self.calls)}")
        )
        result = await self._dispatcher.dispatch(
            SyscallRequest(
                name=SyscallName(name),
                result_authority=MessageAuthority.RUNTIME,
                arguments=arguments,
            ),
            NativeProviderContext(executor),
        )
        return result.value


class _RecordingSandbox(_ToolFrameRecorder):
    context_id = _CONTEXT_ID
    run_id = _RUN_ID

    def __init__(self, result: JsonValue) -> None:
        super().__init__()
        self._result = result
        self.calls: list[tuple[str, JsonObject]] = []

    async def sys_call(self, name: str, arguments: JsonObject) -> JsonValue:
        self.calls.append((name, arguments))
        return self._result


async def _channel(access, operation, arguments, *, resources=None):
    executor = access.executor(
        operation, arguments, operation_id=OperationId("operation-1")
    )
    if resources is not None:
        executor = replace(
            executor, services=replace(executor.services, resources=resources)
        )
    return await prepared_channel(executor, operation, arguments)


class _RecordedProviderContext(NativeProviderContext):
    tool_docs_snapshot = builtin_registry().build_tool_docs_snapshot()

    @property
    def live_permissions(self):
        return self.run_owned_operations.services.live_permissions


def _recorded_context(access, request, operation_id):
    return _RecordedProviderContext(
        access.executor(str(request.name), request.arguments, operation_id=operation_id)
    )


def _bound_sandbox(access: _Access, *, workdir: Path = Path(".")) -> _Sandbox:
    sandbox = _Sandbox(access, workdir=workdir)
    set_sandbox_ctx(sandbox)
    return sandbox


@pytest.mark.anyio
async def test_delivery_uses_only_the_explicitly_selected_channel(
    tmp_path: Path,
) -> None:
    access = _Access(tmp_path)
    _bound_sandbox(access)
    handle = UserChannelHandle(
        channel_id=str(_OWNED_CHANNEL), owner_context_id=_CONTEXT_ID
    )

    await handle.send("only for the selected channel")

    owned = await read_channel_messages(str(_OWNED_CHANNEL), limit=10)
    owned_messages = owned["messages"]
    assert isinstance(owned_messages, list)
    assert [message["data"]["text"] for message in owned_messages] == [
        "only for the selected channel"
    ]
    assert "origin" not in owned_messages[0]["meta"]

    unselected = UserChannelHandle(
        channel_id=str(_FOREIGN_CHANNEL), owner_context_id=_CONTEXT_ID
    )
    with pytest.raises(PermissionError, match=r"not a [Cc]hannel member"):
        await unselected.send("must not be delivered")
    with pytest.raises(PermissionError, match=r"not a [Cc]hannel member"):
        await read_channel_messages(str(_FOREIGN_CHANNEL), limit=10)

    assert len(access.commands) == 1


@pytest.mark.anyio
async def test_channel_messages_pages_the_same_canonical_history_by_cursor(
    tmp_path: Path,
) -> None:
    access = _Access(tmp_path)
    _bound_sandbox(access)
    handle = UserChannelHandle(
        channel_id=str(_OWNED_CHANNEL), owner_context_id=_CONTEXT_ID
    )
    for body in ("first", "second", "third"):
        await handle.send(body)

    first_page = await handle.messages(limit=2)
    second_page = await handle.messages(
        limit=2,
        cursor=str(first_page["next_cursor"]),
    )

    assert [message["data"]["text"] for message in first_page["messages"]] == [
        "third",
        "second",
    ]
    assert first_page["has_more"] is True
    assert [message["data"]["text"] for message in second_page["messages"]] == ["first"]
    assert second_page["has_more"] is False
    assert second_page["next_cursor"] is None


@pytest.mark.anyio
async def test_a_messages_row_counts_the_page_and_shows_how_the_last_one_starts(
    tmp_path: Path,
) -> None:
    """GIST-FAMILIES: a channel read's row is a digest; the code holds the page."""

    access = _Access(tmp_path)
    sandbox = _bound_sandbox(access)
    handle = UserChannelHandle(
        channel_id=str(_OWNED_CHANNEL), owner_context_id=_CONTEXT_ID
    )
    bodies = [
        f"status update {number}: " + ", ".join(["all checks passed"] * 12)
        for number in range(3)
    ]
    for body in bodies:
        await handle.send(body)
    reports_before = len(sandbox.tool_outcome_reports)

    page = await handle.messages(limit=2)

    messages = page["messages"]
    assert [message["data"]["text"] for message in messages] == [bodies[2], bodies[1]]
    (report,) = sandbox.tool_outcome_reports[reports_before:]
    assert isinstance(report, ToolReturned)
    gist = report.value
    assert isinstance(gist, dict)
    assert set(gist) == {"items", "has_more", "last"}
    assert gist["items"] == len(messages)
    assert gist["has_more"] is page["has_more"] is True
    last_shown = gist["last"]
    assert isinstance(last_shown, dict)
    last_message = messages[-1]
    assert last_shown["sender_name"] == last_message["meta"]["sender_name"]
    shown_text = last_shown["text"]
    assert isinstance(shown_text, str)
    full_text = last_message["data"]["text"]
    assert isinstance(full_text, str)
    assert shown_text.endswith(CELL_MARK)
    assert full_text.startswith(shown_text[: -len(CELL_MARK)])
    assert len(shown_text) < len(full_text)


@pytest.mark.anyio
async def test_send_registers_run_local_qr_once_with_its_image_media_type(
    tmp_path: Path,
) -> None:
    qr_path = tmp_path / "feishu-login.svg"
    qr_bytes = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
    qr_path.write_bytes(qr_bytes)
    access = _Access(tmp_path)
    registrar = NativePublication(access)

    result = await _channel(
        access,
        ChannelOperation.SEND.value,
        {
            "channel_id": str(_OWNED_CHANNEL),
            "text": "Scan this QR code",
            "files": [str(qr_path), str(qr_path)],
        },
        resources=registrar,
    )

    posted = access.state.communication.posted_message(MessageId(result["message_id"]))
    (attachment,) = posted.attachments
    resource = access.state.resources.require(attachment.resource_id)
    assert access.state.results.current() == ()
    assert attachment.name == qr_path.name
    assert len(result["files"]) == 1
    assert resource.media_type == MediaType("image/svg+xml")
    assert registrar.store.read(resource) == qr_bytes


@pytest.mark.anyio
async def test_channel_reads_state_each_attachment_as_a_readable_absolute_path(
    tmp_path: Path,
) -> None:
    qr_path = tmp_path / "feishu-login.svg"
    qr_bytes = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
    qr_path.write_bytes(qr_bytes)
    access = _Access(tmp_path)
    sent = await _channel(
        access,
        ChannelOperation.SEND.value,
        {
            "channel_id": str(_OWNED_CHANNEL),
            "text": "Scan this QR code",
            "files": [str(qr_path)],
        },
        resources=NativePublication(access),
    )
    qr_path.write_bytes(b"<svg/>")
    _bound_sandbox(access, workdir=tmp_path)

    projection = access.template.services.filesystem_projection
    materialize_context_attachments(
        state=access.state,
        instance_root=access.template.instance_root,
        context_id=projection.context_id,
        private_root=projection.shared_root,
    )
    (expected_path,) = sent["files"]
    assert Path(expected_path).is_absolute()
    assert Path(expected_path).read_bytes() == qr_bytes
    messages = await read_channel_messages(str(_OWNED_CHANNEL), limit=10)
    message_list = messages["messages"]
    assert isinstance(message_list, list)
    first_message = message_list[0]
    assert isinstance(first_message, dict)
    attachments = first_message["attachments"]
    assert isinstance(attachments, list)

    assert [(attachment["name"], attachment["path"]) for attachment in attachments] == [
        ("feishu-login.svg", expected_path)
    ]

    thread = await read_channel_reply_thread(
        str(_OWNED_CHANNEL),
        reply_to_message_id=str(first_message["message_id"]),
        limit=10,
    )
    root = thread["root"]
    assert isinstance(root, dict)
    root_attachments = root["attachments"]
    assert isinstance(root_attachments, list)
    assert [
        (attachment["name"], attachment["path"]) for attachment in root_attachments
    ] == [("feishu-login.svg", expected_path)]


@pytest.mark.anyio
async def test_send_refuses_a_registered_resource_id_supplied_as_a_file(
    tmp_path: Path,
) -> None:
    """A string naming a registered Resource is a path that does not exist."""

    digest = ResourceDigest(hashlib.sha256(b"committed").hexdigest())
    registered = ResourceId("resource-committed")
    access = _Access(tmp_path)
    access.state = access.state.model_copy(
        update={
            "resources": ResourceState(
                scope=ResourceScope.CONTEXT,
                records=(
                    ResourceRecord(
                        resource_id=registered,
                        digest=digest,
                        size=ByteCount(9),
                        media_type=MediaType("application/octet-stream"),
                        locator=canonical_resource_locator(digest),
                    ),
                ),
            )
        }
    )

    with pytest.raises(FileNotFoundError):
        await _channel(
            access,
            ChannelOperation.SEND.value,
            {
                "channel_id": str(_OWNED_CHANNEL),
                "text": "an identifier is not a path",
                "files": [str(tmp_path / str(registered))],
            },
        )

    assert access.commands == []


@pytest.mark.anyio
async def test_send_rejects_attachment_outside_the_context_projection(
    tmp_path: Path,
) -> None:
    access = _Access(tmp_path)

    with pytest.raises(ValueError, match="outside"):
        await _channel(
            access,
            ChannelOperation.SEND.value,
            {
                "channel_id": str(_OWNED_CHANNEL),
                "text": "must not expose host files",
                "files": [str((tmp_path / ".." / "secret.txt").resolve())],
            },
        )

    assert access.commands == []


@pytest.mark.anyio
async def test_reply_preserves_the_selected_source_message_identity(
    tmp_path: Path,
) -> None:
    access = _Access(tmp_path)
    _bound_sandbox(access)
    origin = UserChannelHandle(
        channel_id=str(_OWNED_CHANNEL), owner_context_id=_CONTEXT_ID
    )
    first_message = await origin.send("source message")
    source_message_id = first_message.message_id

    replier = UserChannelHandle(
        channel_id=str(_OWNED_CHANNEL),
        owner_context_id=_CONTEXT_ID,
        reply_to_message_id=source_message_id,
    )
    reply_message = await replier.send("reply message")

    posted = access.state.communication.posted_message(
        MessageId(reply_message.message_id)
    )
    assert posted.reply_to == MessageId(source_message_id)
    assert posted.content.text == "reply message"


@pytest.mark.anyio
async def test_mailbox_reply_handle_has_only_anchored_reply_send_is_unavailable(
    tmp_path: Path,
) -> None:
    access = _Access(tmp_path)
    _bound_sandbox(access)
    origin = UserChannelHandle(
        channel_id=str(_OWNED_CHANNEL), owner_context_id=_CONTEXT_ID
    )
    first_message = await origin.send("source message")

    mailbox_reply = UserChannelReplyHandle(
        channel_id=str(_OWNED_CHANNEL),
        owner_context_id=_CONTEXT_ID,
        reply_to_message_id=first_message.message_id,
    )

    assert not hasattr(mailbox_reply, "send")
    reply_message = await mailbox_reply.reply("anchored reply")
    posted = access.state.communication.posted_message(
        MessageId(reply_message.message_id)
    )
    assert posted.reply_to == MessageId(first_message.message_id)

    with pytest.raises(TypeError, match="reply_to"):
        await mailbox_reply.reply("must stay anchored", reply_to=origin)


@pytest.mark.anyio
async def test_send_accepts_the_generic_message_handle_as_a_reply_anchor(
    tmp_path: Path,
) -> None:
    access = _Access(tmp_path)
    _bound_sandbox(access)
    channel = UserChannelHandle(
        channel_id=str(_OWNED_CHANNEL),
        owner_context_id=_CONTEXT_ID,
    )
    first = await channel.send("source message")

    reply = await channel.send("reply message", reply_to=first)

    posted = access.state.communication.posted_message(MessageId(reply.message_id))
    assert posted.reply_to == MessageId(first.message_id)


@pytest.mark.anyio
async def test_thread_reads_nested_history_from_explicit_or_trusted_anchor(
    tmp_path: Path,
) -> None:
    access = _Access(tmp_path)
    _bound_sandbox(access)
    channel = UserChannelHandle(
        channel_id=str(_OWNED_CHANNEL), owner_context_id=_CONTEXT_ID
    )
    root = await channel.send("root")
    reply = await channel.send("reply", reply_to=root)
    nested = await channel.send("nested", reply_to=reply)

    explicit = await channel.thread(reply_to=nested, limit=50)
    assert explicit["root"]["message_id"] == root.message_id
    with pytest.raises(AttributeError):
        _ = explicit.root
    assert [item["message_id"] for item in explicit["replies"]] == [
        reply.message_id,
        nested.message_id,
    ]

    trusted = UserChannelHandle(
        channel_id=str(_OWNED_CHANNEL),
        owner_context_id=_CONTEXT_ID,
        reply_to_message_id=reply.message_id,
    )
    implicit = await trusted.thread(limit=50)
    assert implicit["root"]["message_id"] == root.message_id

    with pytest.raises(ValueError, match="missing reply anchor"):
        await channel.thread(limit=50)

    page = await read_channel_reply_thread(
        str(_OWNED_CHANNEL),
        reply_to_message_id=root.message_id,
        limit=50,
    )
    assert page["root"]["message_id"] == root.message_id


@pytest.mark.anyio
async def test_send_rejects_untyped_reply_identity_values(tmp_path: Path) -> None:
    access = _Access(tmp_path)
    _bound_sandbox(access)
    channel = UserChannelHandle(
        channel_id=str(_OWNED_CHANNEL),
        owner_context_id=_CONTEXT_ID,
    )

    with pytest.raises(ValueError, match="Handle declaring ReplyAnchorProtocol"):
        await channel.send("reply", reply_to={"message_id": "untyped"})

    assert access.state.communication.messages == ()


@pytest.mark.anyio
async def test_input_request_commits_an_owner_visible_message(tmp_path: Path) -> None:
    access = _Access(tmp_path)
    _bound_sandbox(access)
    handle = UserChannelHandle(
        channel_id=str(_OWNED_CHANNEL), owner_context_id=_CONTEXT_ID
    )

    request = await handle.request_input(
        title="Profile",
        body="Provide values",
        fields=[{"key": "name", "label": "Name"}],
    )

    committed = access.state.communication.posted_message(MessageId(request.message_id))
    visible = await read_channel_messages(str(_OWNED_CHANNEL), limit=10)
    visible_messages = visible["messages"]
    assert isinstance(visible_messages, list)
    assert committed.content.kind is MessageContentKind.INTERACTION_REQUEST
    assert committed.content.request.intent is InteractionIntent.COLLECT_INPUT
    assert [str(message["message_id"]) for message in visible_messages] == [
        request.message_id
    ]


@pytest.mark.anyio
async def test_work_item_wait_preserves_the_response_correlation(
    tmp_path: Path,
) -> None:
    access = _Access(tmp_path)
    _bound_sandbox(access)
    channel = UserChannelHandle(
        channel_id=str(_OWNED_CHANNEL), owner_context_id=_CONTEXT_ID
    )
    request = await channel.request_input(
        title="Profile",
        body="Provide values",
        fields=[{"key": "name", "label": "Name"}],
    )

    work_item = WorkItemHandle(
        work_item_id="work-1",
        context_id=_CONTEXT_ID,
        goal="collect the profile",
    )
    recording = _RecordingSandbox(
        {
            "work_item_id": "work-1",
            "context_id": str(_CONTEXT_ID),
            "run_id": str(_RUN_ID),
            "goal": "collect the profile",
            "phase": "active",
            "availability": "waiting",
            "ref_records": [],
            "active_wait": {
                "wait": {
                    "kind": "message",
                    "matches": [{"reply_to": request.message_id}],
                }
            },
        }
    )
    set_sandbox_ctx(recording)
    await work_item.wait(request)

    assert work_item.active_wait == {
        "wait": {
            "kind": "message",
            "matches": [{"reply_to": request.message_id}],
        }
    }


def test_work_item_has_no_public_manual_resolve_method(tmp_path: Path) -> None:
    work_item = WorkItemHandle(
        work_item_id="work-1",
        context_id=_CONTEXT_ID,
        goal="collect the profile",
        phase="active",
    )
    assert not hasattr(work_item, "resolve")


@pytest.mark.anyio
async def test_wait_routing_is_available_only_inside_work_item_scope(
    tmp_path: Path,
) -> None:
    access = _Access(tmp_path)
    channel_methods = frozenset(
        method.name for method in UserChannelHandle.contract.methods
    )
    work_methods = frozenset(method.name for method in WorkItemHandle.contract.methods)

    with pytest.raises(ValueError, match="work_item_id"):
        arguments = {"wait": {"kind": "deadline", "due_at": 4102444800.0}}
        executor = access.executor(
            WorkOperation.REGISTER_WAIT.value,
            arguments,
            operation_id=OperationId("wait"),
        )
        await executor.prepare_work(
            WorkOperation.REGISTER_WAIT,
            WorkRegisterWaitRequest.model_validate(arguments),
            NativeProviderContext(executor),
        )

    assert not any(name.startswith("wait_") for name in channel_methods)
    assert {"wait", "withdraw"} <= work_methods


@pytest.mark.anyio
async def test_secret_answer_is_normalized_to_an_opaque_reference(
    tmp_path: Path,
) -> None:
    access = _Access(tmp_path)
    _bound_sandbox(access)
    channel = UserChannelHandle(
        channel_id=str(_OWNED_CHANNEL), owner_context_id=_CONTEXT_ID
    )
    request = await channel.request_secret(
        title="Credential",
        body="Provide token",
        fields=["api_token"],
        scope="context",
    )
    _post_secret_reference_response(access, request.message_id)

    answer = await request.get()

    assert answer["secret_refs"] == {"api_token": OpaqueSecretRef(name="task-secret")}


@pytest.mark.anyio
async def test_secret_plaintext_is_never_persisted_in_a_committed_message(
    tmp_path: Path,
) -> None:
    access = _Access(tmp_path)
    _bound_sandbox(access)
    channel = UserChannelHandle(
        channel_id=str(_OWNED_CHANNEL), owner_context_id=_CONTEXT_ID
    )
    request = await channel.request_secret(
        title="Credential",
        body="Provide token",
        fields=["api_token"],
        scope="context",
    )
    _post_secret_reference_response(access, request.message_id)

    committed = "".join(command.model_dump_json() for command in access.commands)
    persisted = "".join(
        message.model_dump_json() for message in access.state.communication.messages
    )

    with pytest.raises(ValueError):
        CollectSecretResponse.model_validate(
            {
                "intent": "collect_secret",
                "answers": [{"field_key": "api_token", "value": "plaintext-token"}],
            }
        )
    _value_to_redact_1 = "plaintext-token"
    assert _value_to_redact_1 not in committed
    _value_to_redact_2 = "plaintext-token"
    assert _value_to_redact_2 not in persisted


def _post_secret_reference_response(access: _Access, request_message_id: str) -> None:
    response = Message(
        meta=MessageMeta(
            id=MessageId("secret-response-1"),
            name=MESSAGE_POSTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("channel-behavior-test"),
            ),
            at=OccurredAt(20.0),
            reply_to=MessageId(request_message_id),
        ),
        data=MessagePosted(
            origin=None,
            channel_id=_OWNED_CHANNEL,
            sender_endpoint_id=dashboard_endpoint_id(_CONTEXT_ID),
            content=InteractionResponseContent(
                kind=MessageContentKind.INTERACTION_RESPONSE,
                response=CollectSecretResponse(
                    intent=InteractionIntent.COLLECT_SECRET,
                    scope=OwnerScopeKind.CONTEXT,
                    answers=(
                        SecretReferenceAnswer(
                            field_key="api_token",
                            secret_name="task-secret",  # pragma: allowlist secret
                            secret_revision="1",
                        ),
                    ),
                ),
            ),
            attachments=(),
        ),
    )
    access.state = access.state.model_copy(
        update={
            "communication": reduce_communication(access.state.communication, response)
        }
    )


@pytest.mark.anyio
async def test_unattached_im_session_fails_before_delivery(tmp_path: Path) -> None:
    access = _Access(tmp_path)
    _bound_sandbox(access)
    session = IMSessionHandle(
        owner_context_id=_CONTEXT_ID,
        platform="feishu",
        name="default",
        session_id="chat-1",
        status="discovered",
        channel_id="",
    )

    with pytest.raises(RuntimeError):
        await session.send("must not be delivered")

    assert access.commands == []


@pytest.mark.anyio
async def test_not_ready_im_session_fails_before_delivery(tmp_path: Path) -> None:
    access = _Access(tmp_path)
    _bound_sandbox(access)
    session = IMSessionHandle(
        owner_context_id=_CONTEXT_ID,
        platform="feishu",
        name="default",
        session_id="chat-1",
        status="connecting",
        channel_id=str(_OWNED_CHANNEL),
    )

    with pytest.raises(RuntimeError):
        await session.send("must not be delivered")

    assert access.commands == []


@pytest.mark.anyio
async def test_unattached_im_session_refuses_an_interaction_before_delivery(
    tmp_path: Path,
) -> None:
    access = _Access(tmp_path)
    _bound_sandbox(access)
    session = IMSessionHandle(
        owner_context_id=_CONTEXT_ID,
        platform="feishu",
        name="default",
        session_id="chat-1",
        status="discovered",
        channel_id="",
    )

    with pytest.raises(RuntimeError):
        await session.request_secret(
            title="Credential",
            body="Provide token",
            fields=["api_token"],
            scope="context",
        )

    assert access.commands == []


def _committed_secret_scope(access: _Access, request_message_id: str) -> OwnerScopeKind:
    committed = access.state.communication.posted_message(MessageId(request_message_id))
    if not isinstance(committed.content, InteractionRequestContent):
        raise AssertionError(
            f"committed message is not an interaction request: {committed.content!r}"
        )
    request = committed.content.request
    if not isinstance(request, CollectSecretRequest):
        raise AssertionError(f"committed request is not a secret request: {request!r}")
    return request.proposed_scope


@pytest.mark.anyio
async def test_mailbox_reply_handle_carries_the_proposed_secret_scope(
    tmp_path: Path,
) -> None:
    access = _Access(tmp_path)
    _bound_sandbox(access)
    channel = UserChannelHandle(
        channel_id=str(_OWNED_CHANNEL), owner_context_id=_CONTEXT_ID
    )

    context_scoped = await channel.request_secret(
        title="Credential",
        body="Provide token",
        fields=["api_token"],
        scope="context",
    )
    with pytest.raises(ValueError, match="operator-only"):
        await channel.request_secret(
            title="Credential",
            body="Provide token",
            fields=["api_token"],
            scope="instance",
        )

    assert _committed_secret_scope(access, context_scoped.message_id) is (
        OwnerScopeKind.CONTEXT
    )


@pytest.mark.anyio
async def test_attached_im_session_carries_the_proposed_secret_scope(
    tmp_path: Path,
) -> None:
    access = _Access(tmp_path)
    _bound_sandbox(access)
    session = IMSessionHandle(
        owner_context_id=_CONTEXT_ID,
        platform="feishu",
        name="default",
        session_id="chat-1",
        status="attached",
        channel_id=str(_OWNED_CHANNEL),
    )

    context_scoped = await session.request_secret(
        title="Credential",
        body="Provide token",
        fields=["api_token"],
        scope="context",
    )
    with pytest.raises(ValueError, match="operator-only"):
        await session.request_secret(
            title="Credential",
            body="Provide token",
            fields=["api_token"],
            scope="instance",
        )

    assert _committed_secret_scope(access, context_scoped.message_id) is (
        OwnerScopeKind.CONTEXT
    )


@pytest.mark.anyio
async def test_dashboard_session_carries_the_proposed_secret_scope(
    tmp_path: Path,
) -> None:
    access = _Access(tmp_path)
    _bound_sandbox(access)
    dashboard = build_dashboard_session_handle(
        session_id=str(_CONTEXT_ID),
        channel_id=str(_OWNED_CHANNEL),
        owner_context_id=str(_CONTEXT_ID),
    )

    context_scoped = await dashboard.request_secret(
        title="Credential",
        body="Provide token",
        fields=["api_token"],
        scope="context",
    )

    assert _committed_secret_scope(access, context_scoped.message_id) is (
        OwnerScopeKind.CONTEXT
    )


@pytest.mark.anyio
async def test_a_recorded_request_input_names_the_message_the_agent_received(
    tmp_path: Path,
) -> None:
    """The plan's penetrating case, end to end through the real classes: the
    Tool, the kernel dispatcher, the Run-owned executor that posts the Message,
    and the recorded-syscall boundary that builds the result a reader later
    joins to. The id the Agent holds, the id the result names and the id in the
    Message log are one id.
    """

    access = _Access(tmp_path)
    recorded = BoundVfsSyscallExecutor(
        dispatcher=_kernel_dispatcher(),
        context_factory=lambda request, operation_id, **_bindings: _recorded_context(
            access, request, operation_id
        ),
    )

    class _RecordedBoundarySandbox(_ToolFrameRecorder):
        context_id = _CONTEXT_ID
        run_id = _RUN_ID

        def __init__(self) -> None:
            super().__init__()
            self.outcomes: list[RecordedSyscallOutcome] = []

        async def sys_call(self, name: str, arguments: JsonObject) -> JsonValue:
            outcome = await recorded.execute(
                SyscallRequest(
                    name=SyscallName(name),
                    result_authority=MessageAuthority.RUNTIME,
                    tool_name="user_channel.request_input",
                    invocation_key="invocation-1",
                    arguments=arguments,
                ),
                operation_id=OperationId("operation-1"),
                origin=StepOperationOrigin(step_id=access.template.step_id),
                step_id=access.template.step_id,
                deadline=actor_test_deadline(),
            )
            self.outcomes.append(outcome)
            if not isinstance(outcome, RecordedSyscallSuccess):
                raise AssertionError(f"unexpected outcome={outcome!r}")
            return outcome.result.value

    sandbox = _RecordedBoundarySandbox()
    set_sandbox_ctx(sandbox)
    handle = UserChannelHandle(
        channel_id=str(_OWNED_CHANNEL), owner_context_id=_CONTEXT_ID
    )

    request = await handle.request_input(
        title="Profile",
        body="Provide values",
        fields=[{"key": "name", "label": "Name"}],
    )

    outcome = sandbox.outcomes[-1]
    assert isinstance(outcome, RecordedSyscallSuccess)
    assert outcome.result.committed_message_ids == (MessageId(request.message_id),)
    posted = access.state.communication.posted_message(MessageId(request.message_id))
    assert posted.content.kind is MessageContentKind.INTERACTION_REQUEST
    assert tuple(
        fact.meta.id for fact in access.batches[-1] if fact.meta.name == MESSAGE_POSTED
    ) == (MessageId(request.message_id),)


class _CeilingAfterDispatch:
    def __init__(self, inner: VFSDispatcher, *, post: bool) -> None:
        self._inner = inner
        self._post = post

    async def dispatch(self, request: SyscallRequest, context: object) -> object:
        if str(request.name) != ChannelOperation.SEND.value:
            return await self._inner.dispatch(request, context)
        if self._post:
            arguments = request.arguments
            if not isinstance(arguments, dict):
                raise AssertionError(f"unexpected arguments={arguments!r}")
            await prepared_channel(
                require_run_owned_operations(context),
                ChannelOperation.SEND.value,
                arguments,
            )
        raise KernelOperationTimeoutError(
            ChannelOperation.SEND.value,
            tool="reply",
            budget=SyscallBudget.of(context.deadline, SyscallCeiling.INLINE),
            entered=True,
        )


@pytest.mark.anyio
async def test_reply_succeeds_once_message_posted_without_waiting_on_delivery(
    tmp_path: Path,
) -> None:
    access = _Access(tmp_path)
    _bound_sandbox(access)
    origin = UserChannelHandle(
        channel_id=str(_OWNED_CHANNEL), owner_context_id=_CONTEXT_ID
    )
    inbound = await origin.send("inbound")
    handle = UserChannelReplyHandle(
        channel_id=str(_OWNED_CHANNEL),
        owner_context_id=_CONTEXT_ID,
        reply_to_message_id=inbound.message_id,
    )

    replied = await handle.reply("posted is enough")

    posted = access.state.communication.posted_message(MessageId(replied.message_id))
    assert posted.content.text == "posted is enough"
    assert posted.reply_to == MessageId(inbound.message_id)
    assert all(
        fact.meta.name != parse_message_name("communication.delivery_attempted")
        and fact.meta.name != parse_message_name("communication.delivery_succeeded")
        for _, _, fact in access.frames
    )


@pytest.mark.anyio
async def test_recorded_reply_is_success_when_inline_ceiling_fires_after_post(
    tmp_path: Path,
) -> None:
    access = _Access(tmp_path)
    dispatcher = _CeilingAfterDispatch(_kernel_dispatcher(), post=True)

    class _RecordedBoundarySandbox(_ToolFrameRecorder):
        context_id = _CONTEXT_ID
        run_id = _RUN_ID

        def __init__(self) -> None:
            super().__init__()
            self.outcomes: list[RecordedSyscallOutcome] = []
            self._calls = 0

        async def sys_call(self, name: str, arguments: JsonObject) -> JsonValue:
            self._calls += 1
            recorded = BoundVfsSyscallExecutor(
                dispatcher=dispatcher,
                context_factory=lambda request,
                operation_id,
                **_bindings: _recorded_context(access, request, operation_id),
            )
            outcome = await recorded.execute(
                SyscallRequest(
                    name=SyscallName(name),
                    result_authority=MessageAuthority.RUNTIME,
                    tool_name="reply",
                    invocation_key="invocation-reply",
                    arguments=arguments,
                ),
                operation_id=OperationId(f"operation-{self._calls}"),
                origin=StepOperationOrigin(step_id=access.template.step_id),
                step_id=access.template.step_id,
                deadline=actor_test_deadline(),
            )
            self.outcomes.append(outcome)
            if not isinstance(outcome, RecordedSyscallSuccess):
                raise AssertionError(f"unexpected outcome={outcome!r}")
            return outcome.result.value

    sandbox = _RecordedBoundarySandbox()
    set_sandbox_ctx(sandbox)
    origin = UserChannelHandle(
        channel_id=str(_OWNED_CHANNEL), owner_context_id=_CONTEXT_ID
    )
    inbound = await origin.send("inbound")
    handle = UserChannelReplyHandle(
        channel_id=str(_OWNED_CHANNEL),
        owner_context_id=_CONTEXT_ID,
        reply_to_message_id=inbound.message_id,
    )

    replied = await handle.reply("still accepted")

    outcome = sandbox.outcomes[-1]
    assert isinstance(outcome, RecordedSyscallSuccess)
    assert outcome.result.committed_message_ids == (MessageId(replied.message_id),)
    posted = access.state.communication.posted_message(MessageId(replied.message_id))
    assert posted.content.text == "still accepted"


@pytest.mark.anyio
async def test_recorded_send_stays_unknown_when_inline_ceiling_fires_before_post(
    tmp_path: Path,
) -> None:
    access = _Access(tmp_path)
    recorded = BoundVfsSyscallExecutor(
        dispatcher=_CeilingAfterDispatch(_kernel_dispatcher(), post=False),
        context_factory=lambda request, operation_id, **_bindings: _recorded_context(
            access, request, operation_id
        ),
    )

    outcome = await recorded.execute(
        SyscallRequest(
            name=SyscallName(ChannelOperation.SEND.value),
            result_authority=MessageAuthority.RUNTIME,
            tool_name="reply",
            arguments={
                "channel_id": str(_OWNED_CHANNEL),
                "text": "must not look posted",
                "reply_to_message_id": "",
                "files": [],
            },
        ),
        operation_id=OperationId("operation-1"),
        origin=StepOperationOrigin(step_id=access.template.step_id),
        step_id=access.template.step_id,
        deadline=actor_test_deadline(),
    )

    assert isinstance(outcome, RecordedSyscallOutcomeUnknown)
    assert access.commands == []


_CONTEXTS_ONLY_CHANNEL = ChannelId("channel-contexts-only")


def _with_a_channel_of_two_contexts(access: _Access) -> None:
    """Add a Channel with two Context endpoints and no user."""

    other_context = ContextId("other-context")
    other = context_endpoint_id(other_context)
    communication = access.state.communication
    for fact in (
        _fact(
            "endpoint-task-2",
            ENDPOINT_REGISTERED,
            EndpointRegistered(
                endpoint=CommunicationEndpoint(
                    endpoint_id=other,
                    descriptor=responsible_descriptor(other_context),
                )
            ),
        ),
        _fact(
            "channel-contexts-only-created",
            CHANNEL_CREATED,
            ChannelCreated(
                channel=ChannelDefinition(
                    channel_id=_CONTEXTS_ONLY_CHANNEL, name="Tasks only"
                )
            ),
        ),
        _fact(
            "member-tasks-only-task-1",
            MEMBER_ADDED,
            MemberAdded(
                channel_id=_CONTEXTS_ONLY_CHANNEL,
                endpoint_id=context_endpoint_id(_CONTEXT_ID),
            ),
        ),
        _fact(
            "member-tasks-only-task-2",
            MEMBER_ADDED,
            MemberAdded(channel_id=_CONTEXTS_ONLY_CHANNEL, endpoint_id=other),
        ),
    ):
        communication = reduce_communication(communication, fact)
    access.state = access.state.model_copy(update={"communication": communication})


@pytest.mark.anyio
async def test_an_interaction_is_refused_on_a_channel_no_user_is_in(
    tmp_path: Path,
) -> None:
    """Only a user answers a request or approves, so a Channel of Contexts alone
    takes none: the request is refused before anything is committed, while the
    same call on the Channel a user is in commits its request."""

    access = _Access(tmp_path)
    _bound_sandbox(access)
    _with_a_channel_of_two_contexts(access)
    among_tasks = UserChannelHandle(
        channel_id=str(_CONTEXTS_ONLY_CHANNEL), owner_context_id=_CONTEXT_ID
    )
    with_a_user = UserChannelHandle(
        channel_id=str(_OWNED_CHANNEL), owner_context_id=_CONTEXT_ID
    )

    with pytest.raises(PermissionError):
        await among_tasks.request_confirmation(title="Proceed?", body="Deploy now")
    with pytest.raises(PermissionError):
        await among_tasks.request_input(
            title="Profile",
            body="Provide values",
            fields=[{"key": "name", "label": "Name"}],
        )
    assert access.commands == []

    await with_a_user.request_input(
        title="Profile",
        body="Provide values",
        fields=[{"key": "name", "label": "Name"}],
    )
    assert len(access.commands) == 1


@pytest.mark.parametrize("mismatch", ["context", "run", "step", "text", "channel"])
async def test_accepted_send_requires_the_exact_recorded_owner_and_arguments(
    tmp_path: Path, mismatch: str
) -> None:
    access = _Access(tmp_path)
    arguments: JsonObject = {"channel_id": str(_OWNED_CHANNEL), "text": "accepted"}
    executor = access.executor(
        ChannelOperation.SEND.value, arguments, operation_id=OperationId("accepted")
    )
    result = await prepared_channel(executor, ChannelOperation.SEND.value, arguments)
    assert executor.accepted_channel_send_result(arguments) == result
    command_count = len(access.commands)
    if mismatch == "context":
        source = access.state.operations.require(executor.operation_id)
        access.state = access.state.model_copy(
            update={
                "operations": access.state.operations.model_copy(
                    update={
                        "operations": tuple(
                            item.model_copy(update={"context_id": ContextId("foreign")})
                            if item.operation_id == source.operation_id
                            else item
                            for item in access.state.operations.operations
                        )
                    }
                )
            }
        )
        foreign = executor
    elif mismatch == "run":
        foreign = replace(executor, run_id=RunId("foreign"))
    elif mismatch == "step":
        foreign = replace(executor, step_id=StepId("foreign"))
    else:
        foreign = executor
    changed: JsonObject = (
        {**arguments, "text": "changed"}
        if mismatch == "text"
        else {**arguments, "channel_id": str(_FOREIGN_CHANNEL)}
        if mismatch == "channel"
        else arguments
    )
    with pytest.raises(ContextAccessDenied):
        foreign.accepted_channel_send_result(changed)
    assert len(access.commands) == command_count


pytestmark = pytest.mark.contract_family("runtime.execution")


@pytest.mark.parametrize(
    "mismatch", ("none", "owner", "channel", "anchor", "sender", "ambient")
)
def test_basic_user_reply_requires_the_host_retained_binding_and_routable_anchor(
    mismatch: str,
) -> None:
    communication = _initial_communication()
    anchor = MessageId("inbound-user-anchor")
    sender = (
        dashboard_endpoint_id(_CONTEXT_ID)
        if mismatch != "sender"
        else context_endpoint_id(_CONTEXT_ID)
    )
    communication = reduce_communication(
        communication,
        _fact(
            str(anchor),
            MESSAGE_POSTED,
            MessagePosted(
                channel_id=_OWNED_CHANNEL,
                sender_endpoint_id=sender,
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT, text="user input"
                ),
                attachments=(),
                origin=None,
                addressing=MessageAddressing.AMBIENT
                if mismatch == "ambient"
                else MessageAddressing.DIRECTED,
            ),
        ),
    )
    binding = StepRuntimeMailboxHandleBinding(
        step=StepSeq(0),
        message_id=anchor,
        handle_type=RuntimeMailboxHandleType.USER_CHANNEL_REPLY,
        channel_id=_OWNED_CHANNEL,
        owner_context_id=_CONTEXT_ID,
        reply_to_message_id=anchor,
    )
    if mismatch == "owner":
        binding = binding.model_copy(
            update={"owner_context_id": ContextId("another-owner")}
        )
    arguments = {
        "channel_id": str(
            _FOREIGN_CHANNEL if mismatch == "channel" else _OWNED_CHANNEL
        ),
        "reply_to_message_id": "unknown-anchor"
        if mismatch == "anchor"
        else str(anchor),
        "text": "reply",
    }
    if mismatch == "none":
        assert require_held_user_reply(
            owner=_CONTEXT_ID,
            sender_endpoint_id=context_endpoint_id(_CONTEXT_ID),
            arguments=arguments,
            bindings=(binding,),
            communication=communication,
        )
    else:
        with pytest.raises(PermissionError):
            require_held_user_reply(
                owner=_CONTEXT_ID,
                sender_endpoint_id=context_endpoint_id(_CONTEXT_ID),
                arguments=arguments,
                bindings=(binding,),
                communication=communication,
            )


def test_a_manufactured_reply_handle_does_not_mint_a_host_binding() -> None:
    with pytest.raises(PermissionError, match="Host-held"):
        require_held_user_reply(
            owner=_CONTEXT_ID,
            sender_endpoint_id=context_endpoint_id(_CONTEXT_ID),
            arguments={
                "channel_id": str(_OWNED_CHANNEL),
                "reply_to_message_id": "forged",
                "text": "reply",
            },
            bindings=(),
            communication=_initial_communication(),
        )


@pytest.mark.anyio
@pytest.mark.parametrize("held", (True, False))
async def test_final_host_send_checks_the_recorded_reply_identity_and_binding(
    tmp_path: Path, held: bool
) -> None:
    access = _Access(tmp_path)
    anchor = MessageId("real-user-input")
    communication = reduce_communication(
        access.state.communication,
        _fact(
            str(anchor),
            MESSAGE_POSTED,
            MessagePosted(
                channel_id=_OWNED_CHANNEL,
                sender_endpoint_id=dashboard_endpoint_id(_CONTEXT_ID),
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT, text="user question"
                ),
                attachments=(),
                origin=None,
            ),
        ),
    )
    access.state = access.state.model_copy(update={"communication": communication})
    arguments = {
        "channel_id": str(_OWNED_CHANNEL),
        "reply_to_message_id": str(anchor),
        "text": "answer",
        "files": [],
    }
    operation_id = OperationId("held-reply-operation")
    executor = access.executor(
        ChannelOperation.SEND.value, arguments, operation_id=operation_id
    )
    original = access.state.operations.require(operation_id)
    recorded_reply = original.model_copy(
        update={
            "request": original.request.model_copy(
                update={"tool_name": "user_channel_reply.reply"}
            )
        }
    )
    access.state = access.state.model_copy(
        update={
            "operations": access.state.operations.model_copy(
                update={
                    "operations": tuple(
                        recorded_reply if item.operation_id == operation_id else item
                        for item in access.state.operations.operations
                    )
                }
            )
        }
    )
    binding = StepRuntimeMailboxHandleBinding(
        step=StepSeq(0),
        message_id=anchor,
        handle_type=RuntimeMailboxHandleType.USER_CHANNEL_REPLY,
        channel_id=_OWNED_CHANNEL,
        owner_context_id=_CONTEXT_ID,
        reply_to_message_id=anchor,
    )
    executor = replace(executor, mailbox_handle_bindings=(binding,) if held else ())
    if held:
        result = await prepared_channel(
            executor, ChannelOperation.SEND.value, arguments
        )
        assert isinstance(result, dict)
        posted = access.state.communication.posted_message(
            MessageId(result["message_id"])
        )
        assert posted.reply_to == anchor
        assert posted.content.text == "answer"
    else:
        with pytest.raises(PermissionError, match="Host-held"):
            await prepared_channel(executor, ChannelOperation.SEND.value, arguments)
        assert access.commands == []
