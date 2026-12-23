"""Public channel and filesystem SDK behavior is owned by durable Contexts."""

from __future__ import annotations

import io
import os
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import (
    wait_for_store_completion,
)
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    return_expression,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.persistence.context.layout import (
    context_shared_root,
    context_workspace_root,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.sdk import (
    ChannelEventKind,
    ChannelId,
    ChannelTextMessageData,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    FilesystemRoot,
    IdempotencyKey,
    MessageLogCursor,
    MessageRequest,
    PublicContextControlRequest,
)
from returns.result import Failure, Success

_OPEN_RUN = execute_python_turn(
    "Open a Run for the public Context capabilities.",
    return_expression('{"opened": True}'),
)


@pytest.mark.asyncio(loop_scope="session")
async def test_context_channel_messages_replay_from_a_cursor_and_keep_receipts(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load((_OPEN_RUN,))
    run_result = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="open the native Context channel",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey("run:context-channel"),
    )
    assert isinstance(run_result, Success), run_result
    created = run_result.unwrap()
    context_id = ContextId(created.context_id)
    settled = await wait_for_store_completion(host.store_root, context_id)
    assert isinstance(settled, Success), settled
    channel_id = ChannelId(str(operator_channel_id(RuntimeContextId(context_id.root))))
    # A paused Context queues the messages below instead of waking an
    # inference the script does not answer.
    state = await host.sdk.contexts.state(context_id)
    assert isinstance(state, Success), state
    paused = await host.sdk.contexts.pause(
        context_id,
        PublicContextControlRequest(expected_revision=state.unwrap().control_revision),
        idempotency_key=IdempotencyKey("pause:context-channel"),
    )
    assert isinstance(paused, Success), paused

    first = await host.sdk.channels.send_message(
        context_id,
        channel_id,
        MessageRequest(message="stable Context delivery"),
        idempotency_key=IdempotencyKey("message:context-stable"),
    )
    retry = await host.sdk.channels.send_message(
        context_id,
        channel_id,
        MessageRequest(message="stable Context delivery"),
        idempotency_key=IdempotencyKey("message:context-stable"),
    )
    assert isinstance(first, Success), first
    assert isinstance(retry, Success), retry
    assert first.unwrap().message_id == retry.unwrap().message_id

    history = await host.sdk.channels.list_messages(context_id, channel_id)
    assert isinstance(history, Success), history
    page = history.unwrap()
    stable_deliveries = [
        message
        for message in page.messages
        if getattr(message.data, "text", None) == "stable Context delivery"
    ]
    assert [message.message_id for message in stable_deliveries] == [
        first.unwrap().message_id
    ]
    assert isinstance(stable_deliveries[0].data, ChannelTextMessageData)
    assert page.stream_cursor is not None

    stream_result = await host.sdk.channels.open_stream(
        context_id,
        channel_id,
        after_cursor=MessageLogCursor(page.stream_cursor),
    )
    assert isinstance(stream_result, Success), stream_result
    stream = stream_result.unwrap()
    next_message = await host.sdk.channels.send_message(
        context_id,
        channel_id,
        MessageRequest(message="wake the Context stream"),
        idempotency_key=IdempotencyKey("message:context-stream-wake"),
    )
    assert isinstance(next_message, Success), next_message
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            event = await anext(stream)
            if event.kind is ChannelEventKind.KEEPALIVE:
                assert event.data is None
                continue
            assert event.data is not None
            if (
                event.kind is ChannelEventKind.MESSAGE
                and event.data.message_id == next_message.unwrap().message_id
            ):
                break
    await stream.aclose()

    assert event.kind is ChannelEventKind.MESSAGE
    assert event.data is not None
    assert event.data.message_id == next_message.unwrap().message_id


@pytest.mark.asyncio(loop_scope="session")
async def test_public_files_read_from_the_context_roots(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = host.store_root
    lane_inference.load((_OPEN_RUN,))
    run_result = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="open the native Run filesystem",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey("run:context-files"),
    )
    assert isinstance(run_result, Success), run_result
    created = run_result.unwrap()
    context_id = ContextId(created.context_id)
    settled = await wait_for_store_completion(host.store_root, context_id)
    assert isinstance(settled, Success), settled

    workspace = context_workspace_root(store_root, RuntimeContextId(context_id.root))
    workspace_file = workspace / "inbox" / "work.txt"
    workspace_file.parent.mkdir(parents=True, exist_ok=True)
    workspace_file.write_text("Run-private work", encoding="utf-8")
    shared = context_shared_root(store_root, RuntimeContextId(context_id.root))
    shared_file = shared / "briefs" / "handoff.txt"
    shared_file.parent.mkdir(parents=True, exist_ok=True)
    shared_file.write_text("Context-shared handoff", encoding="utf-8")

    roots_result = await host.sdk.files.roots(context_id)
    assert isinstance(roots_result, Success), roots_result
    roots = roots_result.unwrap()
    assert roots.context_id == context_id.root
    assert {item.root for item in roots.roots} >= {
        FilesystemRoot.WORKSPACE,
        FilesystemRoot.AGENT,
        FilesystemRoot.USER,
    }

    workspace_tree = await host.sdk.files.list_files(
        context_id,
        FilesystemRoot.WORKSPACE,
        "inbox",
    )
    assert isinstance(workspace_tree, Success), workspace_tree
    assert [node.path for node in workspace_tree.unwrap().nodes] == ["inbox/work.txt"]
    workspace_content = await host.sdk.files.read_file(
        context_id,
        FilesystemRoot.WORKSPACE,
        "inbox/work.txt",
    )
    assert isinstance(workspace_content, Success), workspace_content
    assert workspace_content.unwrap().content == b"Run-private work"

    shared_content = await host.sdk.files.read_file(
        context_id,
        FilesystemRoot.AGENT,
        "briefs/handoff.txt",
    )
    assert isinstance(shared_content, Success), shared_content
    assert shared_content.unwrap().content == b"Context-shared handoff"
    html = "<html><body><button onclick=\"this.textContent='Opened'\">Open</button></body></html>"
    (shared / "report.html").write_text(html, encoding="utf-8")
    rendered = await host.http.get(
        f"/ui-api/v1/contexts/{context_id.root}/files/content",
        params={"root": "agent", "path": "report.html"},
    )
    assert rendered.status_code == 200, rendered.text
    assert rendered.text == html
    assert rendered.headers["content-type"].startswith("text/html")
    assert rendered.headers["content-security-policy"] == "sandbox allow-scripts"
    assert rendered.headers["x-content-type-options"] == "nosniff"
    escaped = await host.sdk.files.read_file(
        context_id,
        FilesystemRoot.WORKSPACE,
        "../briefs/handoff.txt",
    )

    assert isinstance(escaped, Failure)

    raced_directory = workspace / "raced"
    raced_directory.mkdir()
    (raced_directory / "canary.txt").write_bytes(b"authorized")
    outside = host.store_root / "outside-files"
    outside.mkdir()
    (outside / "canary.txt").write_bytes(b"outside-private")
    original_io_open = io.open
    original_os_open = os.open
    swapped = False

    def swap_before_leaf_open(file: object) -> None:
        nonlocal swapped
        if (
            not swapped
            and isinstance(file, (str, os.PathLike))
            and str(file).endswith("canary.txt")
        ):
            raced_directory.rename(workspace / "held-directory")
            raced_directory.symlink_to(outside, target_is_directory=True)
            swapped = True

    def open_stream(file, *args, **kwargs):
        swap_before_leaf_open(file)
        return original_io_open(file, *args, **kwargs)

    def open_descriptor(file, flags, mode=0o777, *, dir_fd=None):
        swap_before_leaf_open(file)
        return original_os_open(file, flags, mode, dir_fd=dir_fd)

    with monkeypatch.context() as opening:
        opening.setattr(io, "open", open_stream)
        opening.setattr(os, "open", open_descriptor)
        raced = await host.sdk.files.read_file(
            context_id, FilesystemRoot.WORKSPACE, "raced/canary.txt"
        )
    raced_directory.unlink()
    (workspace / "held-directory").rename(raced_directory)
    assert swapped
    assert isinstance(raced, Failure) or raced.unwrap().content == b"authorized"

    listed_directory = workspace / "listed"
    listed_directory.mkdir()
    (listed_directory / "inside.md").write_bytes(b"inside")
    listed_inode = listed_directory.stat().st_ino
    original_scandir = os.scandir
    listing_swapped = False

    def swap_before_listing(directory):
        nonlocal listing_swapped
        selected = (
            os.fstat(directory).st_ino == listed_inode
            if isinstance(directory, int)
            else Path(directory) == listed_directory
        )
        if not listing_swapped and selected:
            listed_directory.rename(workspace / "held-listing")
            listed_directory.symlink_to(outside, target_is_directory=True)
            listing_swapped = True
        return original_scandir(directory)

    with monkeypatch.context() as listing:
        listing.setattr(os, "scandir", swap_before_listing)
        nodes = await host.sdk.files.list_files(
            context_id, FilesystemRoot.WORKSPACE, "listed"
        )
    listed_directory.unlink()
    (workspace / "held-listing").rename(listed_directory)
    assert listing_swapped
    assert isinstance(nodes, Failure) or [
        node.name for node in nodes.unwrap().nodes
    ] == ["inside.md"]


pytestmark = pytest.mark.contract_family("public.api")
