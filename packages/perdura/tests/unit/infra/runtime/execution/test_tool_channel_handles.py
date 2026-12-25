"""Agent-visible communication and interaction Handle behavior."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.builtin_plugins import builtin_registry
from helpers.context_execution import responsible_descriptor
from helpers.context_view import ContextView
from helpers.native_im_run import NativeCallPorts, native_im_run
from helpers.native_publication import ProjectedSubmissionFiles
from helpers.prepared_communication import prepared_channel
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.run_owned_operations import (
    require_run_owned_operations,
)
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    RecordedSyscallOutcome,
    RecordedSyscallOutcomeUnknown,
    RecordedSyscallSuccess,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.execution.syscall_budget import SyscallBudget, SyscallCeiling
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.execution.tool_outcome import ToolOutcomeReport, ToolReturned
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.channel import ChannelOperation
from perdura.abi.plugin.endpoint import (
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
from perdura.abi.plugin.resource import MediaType
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.abi.tool.communication_message import (
    read_channel_messages,
    read_channel_reply_thread,
)
from perdura.abi.tool.effect import ToolEffect
from perdura.abi.tool.visible_handles import (
    ChannelHandle,
    SecretRequestHandle,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.infra.persistence.context.layout import context_resources_root
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.effects.driver_call import DriverCall
from perdura.infra.runtime.execution.attachment_materialization import (
    context_attachments,
    materialize_attachments,
)
from perdura.infra.runtime.sandbox.bootstrap_builtins import invoke_visible_tool_async
from perdura.kernel.communication.channel_commands import (
    ADD_MEMBER,
    CREATE_CHANNEL,
    AddChannelMember,
    CreateChannel,
)
from perdura.kernel.communication.endpoint_commands import (
    REGISTER_ENDPOINT,
    RegisterEndpoint,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    CommunicationEndpoint,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
)
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.resolution import resolve_context
from perdura.kernel.context.rows import RESOURCE
from perdura.kernel.messaging.command import Command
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
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
)
from perdura.primitive.text import CELL_MARK

_OWNED_CHANNEL = ChannelId("channel-owned")
_FOREIGN_CHANNEL = ChannelId("channel-foreign")


@pytest.fixture(autouse=True)
def _sandbox_dispatch() -> Iterator[None]:
    set_sandbox_ctx(None)
    set_tool_invoker(invoke_visible_tool_async)
    yield
    set_sandbox_ctx(None)
    set_tool_invoker(None)


class _Access:
    """A real Context with the Channels these cases use, and its code's calls."""

    def __init__(self, runtime, root: Path) -> None:
        self.runtime = runtime
        self.root = root
        self.context_id = runtime.context_id
        self.initial: set[MessageId] = set()
        self._calls = 0

    async def command(self, key: str, name, data) -> None:
        await self.runtime.submit(
            self.context_id,
            Command(command_id=CommandId(key), name=name, data=data),
            deadline=actor_test_deadline(),
        )

    async def channel(self, channel_id: ChannelId, name: str, *members) -> None:
        await self.command(
            f"{channel_id}-created",
            CREATE_CHANNEL,
            CreateChannel(
                channel=ChannelDefinition(channel_id=channel_id, name=name),
                message_id=MessageId(f"{channel_id}-created"),
                occurred_at=OccurredAt(1),
            ),
        )
        for index, endpoint_id in enumerate(members):
            key = f"{channel_id}-member-{index}"
            await self.command(
                key,
                ADD_MEMBER,
                AddChannelMember(
                    channel_id=channel_id,
                    endpoint_id=endpoint_id,
                    message_id=MessageId(key),
                    occurred_at=OccurredAt(1),
                ),
            )

    async def provider_context(self, executor) -> _ProviderContext:
        lineage = await self.runtime.opened.configurations.lineage(self.context_id)
        return _ProviderContext(executor, resolve_context(lineage))

    def projection(self) -> ContextFilesystemProjection:
        return ContextFilesystemProjection(
            context_id=self.context_id,
            run_id=None,
            workdir=self.root,
            workspace_access=FileAccess.READ_WRITE,
            shared_root=self.root / "shared",
            user_root=self.root,
            workspace_namespace=FilesystemNamespace.HOST,
            user_namespace=FilesystemNamespace.HOST,
        )

    async def executor(
        self,
        name: str,
        arguments: JsonObject,
        *,
        operation_id: str | None = None,
        request: SyscallRequest | None = None,
    ):
        """The product's executor of one call; a named call is recorded once."""

        self._calls += 1
        projection = self.projection()
        return await self.runtime.executor(
            str(name),
            arguments,
            operation_id or f"call-{self._calls}",
            request=request,
            filesystem_projection=projection,
            submission_files=ProjectedSubmissionFiles(projection),
            resources=self.runtime.context_resource_service(self.context_id),
        )

    async def view(self) -> ContextView:
        return await self.runtime.view()

    async def message(self, message_id: str):
        return (await self.view()).message(MessageId(message_id))

    async def new_messages(self):
        """The Messages posted since the Channels were set up."""

        view = await self.view()
        return tuple(
            item for item in view.messages if item.message_id not in self.initial
        )


@asynccontextmanager
async def _open_access(root: Path) -> AsyncIterator[_Access]:
    async with native_im_run(root) as runtime:
        access = _Access(runtime, root)
        task = context_endpoint_id(access.context_id)
        dashboard = dashboard_endpoint_id(access.context_id)
        await access.channel(_OWNED_CHANNEL, "Primary", task, dashboard)
        await access.channel(_FOREIGN_CHANNEL, "Foreign", dashboard)
        access.initial = {item.message_id for item in (await access.view()).messages}
        yield access


class _ProviderContext(NativeCallPorts):
    """What the dispatcher and a provider are handed for one call of code."""

    workdir = None
    shared_dir = None
    tool_docs_snapshot = builtin_registry().build_tool_docs_snapshot()

    def __init__(self, executor, configuration) -> None:
        super().__init__(executor)
        self.configuration = configuration

    @property
    def context_lineage(self):
        return tuple(item.context_id for item in self.configuration.lineage)

    @property
    def workspace_context_id(self):
        return self.configuration.workspace_id

    @property
    def settings(self):
        return self.configuration.settings

    @property
    def deadline(self):
        return self.run_owned_operations.deadline_factory()


class _ToolFrameRecorder:
    """Sandbox-side tool invocation frames required by handle-method dispatch."""

    def __init__(self) -> None:
        self.tool_outcome_reports: list[ToolOutcomeReport] = []

    @contextmanager
    def tool_scope(self, tool_name: str, effect: ToolEffect | None) -> Iterator[None]:
        del effect
        del tool_name
        yield None

    async def report_tool_outcome(self, report: ToolOutcomeReport) -> None:
        self.tool_outcome_reports.append(report)


def _kernel_dispatcher(context_id: ContextId) -> VFSDispatcher:
    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_ops(
        tuple(PrimitiveExecutionProvider().ops()),
        owner=contribution_owner_chain(context_lineage=(context_id,))[0],
    )
    return dispatcher


class _Sandbox(_ToolFrameRecorder):
    """Sandbox surface routing every Tool call through the real kernel dispatcher."""

    run_id = None

    def __init__(self, access: _Access) -> None:
        super().__init__()
        self.context_id = access.context_id
        self._access = access
        self._dispatcher = _kernel_dispatcher(access.context_id)
        self.calls: list[tuple[str, JsonObject]] = []

    async def sys_call(self, name: str, arguments: JsonObject) -> JsonValue:
        self.calls.append((name, arguments))
        executor = await self._access.executor(name, arguments)
        result = await self._dispatcher.dispatch(
            SyscallRequest(
                name=SyscallName(name),
                result_authority=MessageAuthority.RUNTIME,
                arguments=arguments,
            ),
            await self._access.provider_context(executor),
        )
        return result.value


async def _channel(access, operation, arguments):
    executor = await access.executor(operation, arguments)
    return await prepared_channel(
        executor,
        operation,
        arguments,
        context=await access.provider_context(executor),
    )


async def _recorded_call(access, dispatcher, request, operation_id):
    executor = await access.executor(
        str(request.name),
        request.arguments,
        operation_id=operation_id,
        request=request,
    )
    return await DriverCall(dispatcher, await access.provider_context(executor)).run(
        request, operation_id=executor.operation_id
    )


def _bound_sandbox(access: _Access) -> _Sandbox:
    sandbox = _Sandbox(access)
    set_sandbox_ctx(sandbox)
    return sandbox


@pytest.mark.anyio
async def test_delivery_uses_only_the_explicitly_selected_channel(
    tmp_path: Path,
) -> None:
    async with _open_access(tmp_path) as access:
        _bound_sandbox(access)
        handle = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
        )

        await handle.send("only for the selected channel")

        owned = await read_channel_messages(str(_OWNED_CHANNEL), limit=10)
        owned_messages = owned["messages"]
        assert isinstance(owned_messages, list)
        assert [message["data"]["text"] for message in owned_messages] == [
            "only for the selected channel"
        ]
        assert "origin" not in owned_messages[0]["meta"]

        unselected = ChannelHandle(
            person_present=True,
            channel_id=str(_FOREIGN_CHANNEL),
            owner_context_id=access.context_id,
        )
        with pytest.raises(PermissionError, match=r"not a member of its Channel"):
            await unselected.send("must not be delivered")
        with pytest.raises(PermissionError, match=r"not a member of this Channel"):
            await read_channel_messages(str(_FOREIGN_CHANNEL), limit=10)

        assert len(await access.new_messages()) == 1


@pytest.mark.anyio
async def test_channel_messages_pages_the_same_canonical_history_by_cursor(
    tmp_path: Path,
) -> None:
    async with _open_access(tmp_path) as access:
        _bound_sandbox(access)
        handle = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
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
        assert [message["data"]["text"] for message in second_page["messages"]] == [
            "first"
        ]
        assert second_page["has_more"] is False
        assert second_page["next_cursor"] is None


@pytest.mark.anyio
async def test_a_messages_row_counts_the_page_and_shows_how_the_last_one_starts(
    tmp_path: Path,
) -> None:
    """GIST-FAMILIES: a channel read's row is a digest; the code holds the page."""

    async with _open_access(tmp_path) as access:
        sandbox = _bound_sandbox(access)
        handle = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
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
        assert [message["data"]["text"] for message in messages] == [
            bodies[2],
            bodies[1],
        ]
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
    async with _open_access(tmp_path) as access:
        result = await _channel(
            access,
            ChannelOperation.SEND.value,
            {
                "channel_id": str(_OWNED_CHANNEL),
                "text": "Scan this QR code",
                "files": [str(qr_path), str(qr_path)],
            },
        )

        posted = await access.message(result["message_id"])
        (attachment,) = posted.attachments
        view = await access.view()
        resource = view.ask(
            lambda rows: rows.get(RESOURCE, str(attachment.resource_id))
        )
        assert view.results == ()
        assert attachment.name == qr_path.name
        assert len(result["files"]) == 1
        assert resource.media_type == MediaType("image/svg+xml")
        store = ContentAddressedResourceStore(
            context_resources_root(tmp_path, access.context_id)
        )
        assert store.read(resource) == qr_bytes


@pytest.mark.anyio
async def test_channel_reads_state_each_attachment_as_a_readable_absolute_path(
    tmp_path: Path,
) -> None:
    qr_path = tmp_path / "feishu-login.svg"
    qr_bytes = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
    qr_path.write_bytes(qr_bytes)
    async with _open_access(tmp_path) as access:
        sent = await _channel(
            access,
            ChannelOperation.SEND.value,
            {
                "channel_id": str(_OWNED_CHANNEL),
                "text": "Scan this QR code",
                "files": [str(qr_path)],
            },
        )
        qr_path.write_bytes(b"<svg/>")
        _bound_sandbox(access)

        materialize_attachments(
            await access.runtime.read(access.context_id, context_attachments),
            instance_root=tmp_path,
            context_id=access.context_id,
            private_root=access.projection().shared_root,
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

        assert [
            (attachment["name"], attachment["path"]) for attachment in attachments
        ] == [("feishu-login.svg", expected_path)]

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

    async with _open_access(tmp_path) as access:
        registered = await access.runtime.context_resource_service(
            access.context_id
        ).register(
            idempotency_key=IdempotencyKey("committed"),
            data=b"committed",
            media_type=MediaType("application/octet-stream"),
            occurred_at=OccurredAt(1),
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

        assert await access.new_messages() == ()


@pytest.mark.anyio
async def test_send_rejects_attachment_outside_the_context_projection(
    tmp_path: Path,
) -> None:
    async with _open_access(tmp_path) as access:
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

        assert await access.new_messages() == ()


@pytest.mark.anyio
async def test_reply_preserves_the_selected_source_message_identity(
    tmp_path: Path,
) -> None:
    async with _open_access(tmp_path) as access:
        _bound_sandbox(access)
        origin = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
        )
        first_message = await origin.send("source message")
        source_message_id = first_message.message_id

        replier = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
            reply_to_message_id=source_message_id,
        )
        reply_message = await replier.send("reply message")

        posted = await access.message(reply_message.message_id)
        assert posted.reply_to == MessageId(source_message_id)
        assert posted.content.text == "reply message"


@pytest.mark.anyio
async def test_reply_stays_on_the_anchor_the_handle_carries(
    tmp_path: Path,
) -> None:
    async with _open_access(tmp_path) as access:
        _bound_sandbox(access)
        origin = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
        )
        first_message = await origin.send("source message")

        mailbox_reply = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
            reply_to_message_id=first_message.message_id,
        )

        with pytest.raises(PermissionError, match="reply_to_message_id"):
            await origin.reply("no message to answer")
        reply_message = await mailbox_reply.reply("anchored reply")
        posted = await access.message(reply_message.message_id)
        assert posted.reply_to == MessageId(first_message.message_id)

        with pytest.raises(TypeError, match="reply_to"):
            await mailbox_reply.reply("must stay anchored", reply_to=origin)


@pytest.mark.anyio
async def test_send_accepts_the_generic_message_handle_as_a_reply_anchor(
    tmp_path: Path,
) -> None:
    async with _open_access(tmp_path) as access:
        _bound_sandbox(access)
        channel = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
        )
        first = await channel.send("source message")

        reply = await channel.send("reply message", reply_to=first)

        posted = await access.message(reply.message_id)
        assert posted.reply_to == MessageId(first.message_id)


@pytest.mark.anyio
async def test_thread_reads_nested_history_from_explicit_or_trusted_anchor(
    tmp_path: Path,
) -> None:
    async with _open_access(tmp_path) as access:
        _bound_sandbox(access)
        channel = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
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

        trusted = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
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
    async with _open_access(tmp_path) as access:
        _bound_sandbox(access)
        channel = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
        )

        with pytest.raises(ValueError, match="Handle declaring ReplyAnchorProtocol"):
            await channel.send("reply", reply_to={"message_id": "untyped"})

        assert await access.new_messages() == ()


@pytest.mark.anyio
async def test_input_request_commits_an_owner_visible_message(tmp_path: Path) -> None:
    async with _open_access(tmp_path) as access:
        _bound_sandbox(access)
        handle = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
        )

        request = await handle.request_input(
            question="Profile",
            body="Provide values",
            fields=[{"key": "name", "label": "Name"}],
        ).handle()

        committed = await access.message(request.message_id)
        visible = await read_channel_messages(str(_OWNED_CHANNEL), limit=10)
        visible_messages = visible["messages"]
        assert isinstance(visible_messages, list)
        assert committed.content.kind is MessageContentKind.INTERACTION_REQUEST
        assert committed.content.request.intent is InteractionIntent.COLLECT_INPUT
        assert [str(message["message_id"]) for message in visible_messages] == [
            request.message_id
        ]


def test_work_item_has_no_public_manual_resolve_method(tmp_path: Path) -> None:
    work_item = WorkItemHandle(
        work_item_id="work-1",
        context_id=ContextId("work"),
        goal="collect the profile",
        phase="active",
    )
    assert not hasattr(work_item, "resolve")


@pytest.mark.anyio
async def test_secret_answer_is_normalized_to_an_opaque_reference(
    tmp_path: Path,
) -> None:
    async with _open_access(tmp_path) as access:
        _bound_sandbox(access)
        channel = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
        )
        request = await channel.request_secret(
            question="Credential",
            body="Provide token",
            fields=["api_token"],
        ).handle()
        await _post_secret_reference_response(access, request.message_id)

        assert isinstance(request, SecretRequestHandle)
        answer = await request

        assert answer["secret_refs"] == {
            "api_token": OpaqueSecretRef(name="task-secret")
        }


@pytest.mark.anyio
async def test_secret_plaintext_is_never_persisted_in_a_committed_message(
    tmp_path: Path,
) -> None:
    async with _open_access(tmp_path) as access:
        _bound_sandbox(access)
        channel = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
        )
        request = await channel.request_secret(
            question="Credential",
            body="Provide token",
            fields=["api_token"],
        ).handle()
        await _post_secret_reference_response(access, request.message_id)

        view = await access.view()
        committed = "".join(item.model_dump_json() for item in view.operations)
        persisted = "".join(message.model_dump_json() for message in view.messages)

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


async def _post_secret_reference_response(
    access: _Access, request_message_id: str
) -> None:
    await access.command(
        "secret-response-1",
        POST_MESSAGE,
        PostCommunicationMessage(
            message_id=MessageId("secret-response-1"),
            occurred_at=OccurredAt(20.0),
            reply_to=MessageId(request_message_id),
            origin=None,
            channel_id=_OWNED_CHANNEL,
            sender_endpoint_id=dashboard_endpoint_id(access.context_id),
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


@pytest.mark.anyio
async def test_unattached_im_session_fails_before_delivery(tmp_path: Path) -> None:
    async with _open_access(tmp_path) as access:
        _bound_sandbox(access)
        session = IMSessionHandle(
            owner_context_id=access.context_id,
            platform="feishu",
            name="default",
            session_id="chat-1",
            status="discovered",
            channel_id="",
        )

        with pytest.raises(RuntimeError):
            await session.send("must not be delivered")

        assert await access.new_messages() == ()


@pytest.mark.anyio
async def test_not_ready_im_session_fails_before_delivery(tmp_path: Path) -> None:
    async with _open_access(tmp_path) as access:
        _bound_sandbox(access)
        session = IMSessionHandle(
            owner_context_id=access.context_id,
            platform="feishu",
            name="default",
            session_id="chat-1",
            status="connecting",
            channel_id=str(_OWNED_CHANNEL),
        )

        with pytest.raises(RuntimeError):
            await session.send("must not be delivered")

        assert await access.new_messages() == ()


@pytest.mark.anyio
async def test_unattached_im_session_refuses_an_interaction_before_delivery(
    tmp_path: Path,
) -> None:
    async with _open_access(tmp_path) as access:
        _bound_sandbox(access)
        session = IMSessionHandle(
            owner_context_id=access.context_id,
            platform="feishu",
            name="default",
            session_id="chat-1",
            status="discovered",
            channel_id="",
        )

        with pytest.raises(RuntimeError):
            await session.request_secret(
                question="Credential",
                body="Provide token",
                fields=["api_token"],
            ).handle()

        assert await access.new_messages() == ()


async def _committed_secret_scope(
    access: _Access, request_message_id: str
) -> OwnerScopeKind:
    committed = await access.message(request_message_id)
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
    async with _open_access(tmp_path) as access:
        _bound_sandbox(access)
        channel = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
        )

        context_scoped = await channel.request_secret(
            question="Credential",
            body="Provide token",
            fields=["api_token"],
        ).handle()
        with pytest.raises(TypeError, match="scope"):
            await channel.request_secret(
                question="Credential",
                body="Provide token",
                fields=["api_token"],
                scope="instance",
            ).handle()

        assert (await _committed_secret_scope(access, context_scoped.message_id)) is (
            OwnerScopeKind.CONTEXT
        )


@pytest.mark.anyio
async def test_attached_im_session_carries_the_proposed_secret_scope(
    tmp_path: Path,
) -> None:
    async with _open_access(tmp_path) as access:
        _bound_sandbox(access)
        session = IMSessionHandle(
            owner_context_id=access.context_id,
            platform="feishu",
            name="default",
            session_id="chat-1",
            status="attached",
            channel_id=str(_OWNED_CHANNEL),
        )

        context_scoped = await session.request_secret(
            question="Credential",
            body="Provide token",
            fields=["api_token"],
        ).handle()
        with pytest.raises(TypeError, match="scope"):
            await session.request_secret(
                question="Credential",
                body="Provide token",
                fields=["api_token"],
                scope="instance",
            ).handle()

        assert (await _committed_secret_scope(access, context_scoped.message_id)) is (
            OwnerScopeKind.CONTEXT
        )


@pytest.mark.anyio
async def test_dashboard_session_carries_the_proposed_secret_scope(
    tmp_path: Path,
) -> None:
    async with _open_access(tmp_path) as access:
        _bound_sandbox(access)
        dashboard = build_dashboard_session_handle(
            session_id=str(access.context_id),
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=str(access.context_id),
        )

        context_scoped = await dashboard.request_secret(
            question="Credential",
            body="Provide token",
            fields=["api_token"],
        ).handle()

        assert (await _committed_secret_scope(access, context_scoped.message_id)) is (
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

    async with _open_access(tmp_path) as access:
        dispatcher = _kernel_dispatcher(access.context_id)

        class _RecordedBoundarySandbox(_ToolFrameRecorder):
            run_id = None

            def __init__(self) -> None:
                super().__init__()
                self.context_id = access.context_id
                self.outcomes: list[RecordedSyscallOutcome] = []

            async def sys_call(self, name: str, arguments: JsonObject) -> JsonValue:
                outcome = await _recorded_call(
                    access,
                    dispatcher,
                    SyscallRequest(
                        name=SyscallName(name),
                        result_authority=MessageAuthority.RUNTIME,
                        tool_name="channel.request_input",
                        invocation_key="invocation-1",
                        arguments=arguments,
                    ),
                    "operation-1",
                )
                self.outcomes.append(outcome)
                if not isinstance(outcome, RecordedSyscallSuccess):
                    raise AssertionError(f"unexpected outcome={outcome!r}")
                return outcome.result.value

        sandbox = _RecordedBoundarySandbox()
        set_sandbox_ctx(sandbox)
        handle = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
        )

        request = await handle.request_input(
            question="Profile",
            body="Provide values",
            fields=[{"key": "name", "label": "Name"}],
        ).handle()

        outcome = sandbox.outcomes[-1]
        assert isinstance(outcome, RecordedSyscallSuccess)
        assert outcome.result.committed_message_ids == (MessageId(request.message_id),)
        posted = await access.message(request.message_id)
        assert posted.content.kind is MessageContentKind.INTERACTION_REQUEST
        assert tuple(item.message_id for item in await access.new_messages()) == (
            MessageId(request.message_id),
        )


class _CeilingAfterDispatch:
    def __init__(self, inner: VFSDispatcher, *, post: bool) -> None:
        self._inner = inner
        self._post = post

    async def dispatch(
        self, request: SyscallRequest, context: object, entry: object = None
    ) -> object:
        del entry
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
    async with _open_access(tmp_path) as access:
        _bound_sandbox(access)
        origin = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
        )
        inbound = await origin.send("inbound")
        handle = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
            reply_to_message_id=inbound.message_id,
        )

        replied = await handle.reply("posted is enough")

        posted = await access.message(replied.message_id)
        assert posted.content.text == "posted is enough"
        assert posted.reply_to == MessageId(inbound.message_id)
        assert (await access.view()).sends == ()


@pytest.mark.anyio
async def test_recorded_reply_is_success_when_inline_ceiling_fires_after_post(
    tmp_path: Path,
) -> None:
    async with _open_access(tmp_path) as access:
        dispatcher = _CeilingAfterDispatch(
            _kernel_dispatcher(access.context_id), post=True
        )

        class _RecordedBoundarySandbox(_ToolFrameRecorder):
            run_id = None

            def __init__(self) -> None:
                super().__init__()
                self.context_id = access.context_id
                self.outcomes: list[RecordedSyscallOutcome] = []
                self._calls = 0

            async def sys_call(self, name: str, arguments: JsonObject) -> JsonValue:
                self._calls += 1
                outcome = await _recorded_call(
                    access,
                    dispatcher,
                    SyscallRequest(
                        name=SyscallName(name),
                        result_authority=MessageAuthority.RUNTIME,
                        tool_name="reply",
                        invocation_key="invocation-reply",
                        arguments=arguments,
                    ),
                    f"operation-{self._calls}",
                )
                self.outcomes.append(outcome)
                if not isinstance(outcome, RecordedSyscallSuccess):
                    raise AssertionError(f"unexpected outcome={outcome!r}")
                return outcome.result.value

        sandbox = _RecordedBoundarySandbox()
        set_sandbox_ctx(sandbox)
        origin = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
        )
        inbound = await origin.send("inbound")
        handle = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
            reply_to_message_id=inbound.message_id,
        )

        replied = await handle.reply("still accepted")

        outcome = sandbox.outcomes[-1]
        assert isinstance(outcome, RecordedSyscallSuccess)
        assert outcome.result.committed_message_ids == (MessageId(replied.message_id),)
        posted = await access.message(replied.message_id)
        assert posted.content.text == "still accepted"


@pytest.mark.anyio
async def test_recorded_send_stays_unknown_when_inline_ceiling_fires_before_post(
    tmp_path: Path,
) -> None:
    async with _open_access(tmp_path) as access:
        outcome = await _recorded_call(
            access,
            _CeilingAfterDispatch(_kernel_dispatcher(access.context_id), post=False),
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
            "operation-1",
        )

        assert isinstance(outcome, RecordedSyscallOutcomeUnknown)
        assert await access.new_messages() == ()


_CONTEXTS_ONLY_CHANNEL = ChannelId("channel-contexts-only")


async def _with_a_channel_of_two_contexts(access: _Access) -> None:
    """Add a Channel with two Context endpoints and no user."""

    other_context = ContextId("other-context")
    other = context_endpoint_id(other_context)
    await access.command(
        "endpoint-task-2",
        REGISTER_ENDPOINT,
        RegisterEndpoint(
            endpoint=CommunicationEndpoint(
                endpoint_id=other,
                descriptor=responsible_descriptor(other_context),
            ),
            message_id=MessageId("endpoint-task-2"),
            occurred_at=OccurredAt(1),
        ),
    )
    await access.channel(
        _CONTEXTS_ONLY_CHANNEL,
        "Tasks only",
        context_endpoint_id(access.context_id),
        other,
    )


@pytest.mark.anyio
async def test_an_interaction_is_refused_on_a_channel_no_user_is_in(
    tmp_path: Path,
) -> None:
    """Only a user answers a request or approves, so a Channel of Contexts alone
    takes none: the request is refused before anything is committed, while the
    same call on the Channel a user is in commits its request."""

    async with _open_access(tmp_path) as access:
        _bound_sandbox(access)
        await _with_a_channel_of_two_contexts(access)
        among_tasks = ChannelHandle(
            person_present=True,
            channel_id=str(_CONTEXTS_ONLY_CHANNEL),
            owner_context_id=access.context_id,
        )
        with_a_user = ChannelHandle(
            person_present=True,
            channel_id=str(_OWNED_CHANNEL),
            owner_context_id=access.context_id,
        )

        with pytest.raises(PermissionError):
            await among_tasks.request_confirmation(
                question="Proceed?", body="Deploy now"
            ).handle()
        with pytest.raises(PermissionError):
            await among_tasks.request_input(
                question="Profile",
                body="Provide values",
                fields=[{"key": "name", "label": "Name"}],
            ).handle()
        assert await access.new_messages() == ()

        await with_a_user.request_input(
            question="Profile",
            body="Provide values",
            fields=[{"key": "name", "label": "Name"}],
        ).handle()
        assert len(await access.new_messages()) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("mismatch", ["context", "code", "text", "channel"])
async def test_accepted_send_requires_the_exact_recorded_owner_and_arguments(
    tmp_path: Path, mismatch: str
) -> None:
    async with _open_access(tmp_path) as access:
        arguments: JsonObject = {"channel_id": str(_OWNED_CHANNEL), "text": "accepted"}
        executor = await access.executor(ChannelOperation.SEND.value, arguments)
        result = await prepared_channel(
            executor,
            ChannelOperation.SEND.value,
            arguments,
            context=await access.provider_context(executor),
        )
        assert await executor.accepted_channel_send_result(arguments) == result
        posted = await access.new_messages()
        foreign = executor
        if mismatch == "context":
            record = (await access.view()).record
            foreign = replace(executor, context_id=record.parent_context_id)
        elif mismatch == "code":
            foreign = replace(
                executor,
                operation_origin=CodeRunOperationOrigin(
                    claim_message_id=MessageId("foreign")
                ),
            )
        changed: JsonObject = (
            {**arguments, "text": "changed"}
            if mismatch == "text"
            else {**arguments, "channel_id": str(_FOREIGN_CHANNEL)}
            if mismatch == "channel"
            else arguments
        )
        with pytest.raises(ContextAccessDenied):
            await foreign.accepted_channel_send_result(changed)
        assert await access.new_messages() == posted


pytestmark = pytest.mark.contract_family("runtime.execution")
