"""Public Context creation, scheduling state, metadata and channels agree over HTTP and SDK."""

from __future__ import annotations

from pathlib import Path

import anyio
import httpx
import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot
from helpers.context_completion import (
    wait_for_store_completion,
)
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.tool_sandbox_lane_support import observed_once
from perdura.abi.json import JsonObject, JsonValue
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.primitive.identities import ContextId as KernelContextId
from perdura.sdk import (
    ChannelId,
    ClientCallOptions,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    FileUploadRequest,
    IdempotencyKey,
    MessageRequest,
    PublicContextControlRequest,
    RemoteProblem,
    RemoteProblemKind,
    RequestId,
    ResourceAttachment,
)
from pydantic import BaseModel
from returns.result import Result, Success

pytestmark = [
    pytest.mark.contract_family("public.api"),
    pytest.mark.xdist_group("http-sdk-jobs-and-tasks"),
]

_OBSERVATION_KEY = "http-sdk-jobs-and-tasks"

_OPEN_RUN = execute_python_turn(
    "Open a Context for the public capabilities.",
    return_expression('{"opened": True}'),
)

# Two Contexts prove replay parity; one proves the empty MCP declaration.
_TURNS = (_OPEN_RUN, _OPEN_RUN, _OPEN_RUN)


def _context_request(goal: str = "  preserve this goal text  ") -> ContextCreateRequest:
    return ContextCreateRequest(
        instructions=goal,
        spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=()),
    )


def _http(response: httpx.Response) -> JsonObject:
    """Keep what a reader asserts of one raw HTTP response."""
    return {
        "status": response.status_code,
        "request_id": response.headers.get("x-request-id"),
        "text": response.text,
        "json": response.json() if response.content else None,
    }


def _sdk(result: Result[BaseModel, object]) -> JsonObject:
    """Keep what a reader asserts of one SDK result."""
    if isinstance(result, Success):
        return {"ok": True, "value": result.unwrap().model_dump(mode="json")}
    failure = result.failure()
    if isinstance(failure, RemoteProblem):
        return {"ok": False, "problem": failure.model_dump(mode="json")}
    return {"ok": False, "problem": None, "repr": repr(failure)}


async def _run_parity(
    host: LaneHost, inference: QueuedInferenceServer
) -> tuple[JsonObject, str]:
    request = _context_request()
    body = request.model_dump(mode="json")
    # The first Context is paused while its Run holds its first turn, so its
    # Run returns in a paused workspace. Perdura reclaims a returned
    # workspace that nothing uses, but never a paused one, so every later facet
    # that reads or controls this Context finds it open.
    inference.hold_first_response()
    try:
        raw_first = await host.http.post(
            "/api/v1/contexts",
            json=body,
            headers=headers("run-http-first", "run-shared-key"),
        )
        raw_first.raise_for_status()
        first_id = ContextId(raw_first.json()["context_id"])
        # The Run is mid-Step, holding its first turn, before it is paused.
        assert await anyio.to_thread.run_sync(
            inference.first_response_requested.wait, 60
        ), "the first Run never asked for its turn"
        first_state = await host.sdk.contexts.state(first_id)
        assert isinstance(first_state, Success), first_state
        first_pause = await host.sdk.contexts.pause(
            first_id,
            PublicContextControlRequest(
                expected_revision=first_state.unwrap().control_revision
            ),
            idempotency_key=IdempotencyKey("parity-pause-while-running"),
        )
        assert isinstance(first_pause, Success), first_pause
    finally:
        inference.release_first_response()
    raw_replay = await host.http.post(
        "/api/v1/contexts",
        json=body,
        headers=headers("run-http-replay", "run-shared-key"),
    )
    sdk_replay = await host.sdk.with_call_options(
        ClientCallOptions(request_id=RequestId("run-sdk-replay"))
    ).contexts.create(request, idempotency_key=IdempotencyKey("run-shared-key"))
    sdk_distinct = await host.sdk.with_call_options(
        ClientCallOptions(request_id=RequestId("run-sdk-distinct"))
    ).contexts.create(request, idempotency_key=IdempotencyKey("run-distinct-key"))
    sdk_conflict = await host.sdk.with_call_options(
        ClientCallOptions(request_id=RequestId("run-conflict"))
    ).contexts.create(
        request.model_copy(update={"instructions": "A different goal."}),
        idempotency_key=IdempotencyKey("run-shared-key"),
    )
    # The first Context is paused, so its scheduling state holds still.
    raw_state = await host.http.get(
        f"/api/v1/contexts/{raw_first.json()['context_id']}/state",
        headers=headers("context-state-http"),
    )
    raw_state.raise_for_status()
    sdk_state = await host.sdk.contexts.state(ContextId(raw_first.json()["context_id"]))
    assert isinstance(sdk_distinct, Success), sdk_distinct
    distinct_result = await wait_for_store_completion(
        host.store_root, ContextId(sdk_distinct.unwrap().context_id)
    )
    assert isinstance(distinct_result, Success), distinct_result
    assert distinct_result.unwrap().output == {"opened": True}
    reads: JsonObject = {
        "raw_state": _http(raw_state),
        "sdk_state": _sdk(sdk_state),
        "raw_first": _http(raw_first),
        "raw_replay": _http(raw_replay),
        "sdk_replay": _sdk(sdk_replay),
        "sdk_distinct": _sdk(sdk_distinct),
        "sdk_conflict": _sdk(sdk_conflict),
    }
    return reads, str(raw_first.json()["context_id"])


async def _context_metadata(host: LaneHost, context_id: ContextId) -> JsonObject:
    initial = await host.sdk.workspaces.lifecycle(context_id)
    assert isinstance(initial, Success), initial
    original = await host.http.get(f"/ui-api/v1/contexts/{context_id.root}")
    original.raise_for_status()
    changed = await host.http.patch(
        f"/api/v1/contexts/{context_id.root}",
        json={
            "expected_revision": initial.unwrap().revision,
            "title": "  Updated Context  ",
        },
        headers=headers("context-metadata-patch", "context-metadata-key"),
    )
    assert changed.status_code == 200, changed.text
    current = await host.sdk.contexts.state(context_id)
    assert isinstance(current, Success), current
    paused = await host.sdk.contexts.pause(
        context_id,
        PublicContextControlRequest(
            expected_revision=current.unwrap().control_revision
        ),
        idempotency_key=IdempotencyKey("metadata-pause-before-goal"),
    )
    assert isinstance(paused, Success), paused
    revised_goal = await host.http.patch(
        f"/api/v1/contexts/{context_id.root}",
        json={
            "expected_revision": changed.json()["revision"],
            "instructions": "A replacement goal",
        },
        headers=headers("context-replacement-goal", "context-replacement-goal"),
    )
    detail = await host.http.get(
        f"/ui-api/v1/contexts/{context_id.root}",
        headers=headers("context-metadata-read"),
    )
    return {
        "context_id": context_id.root,
        "initial_revision": initial.unwrap().revision,
        "initial_lifecycle": initial.unwrap().lifecycle.value,
        "original_goal": original.json()["instructions"],
        "revised_goal": _http(revised_goal),
        "changed": _http(changed),
        "detail": _http(detail),
    }


async def _channel_messages(host: LaneHost, context_id: ContextId) -> JsonObject:
    current = await host.sdk.contexts.state(context_id)
    assert isinstance(current, Success), current
    paused = await host.sdk.contexts.pause(
        context_id,
        PublicContextControlRequest(
            expected_revision=current.unwrap().control_revision
        ),
        idempotency_key=IdempotencyKey("channel-observation-pause"),
    )
    assert isinstance(paused, Success), paused
    channel_id = ChannelId(str(operator_channel_id(KernelContextId(context_id.root))))
    messages_path = f"/api/v1/contexts/{context_id.root}/channels/{channel_id}/messages"
    raw_root = await host.http.post(
        messages_path,
        json={"message": "root message"},
        headers=headers("channel-root", "channel-root-key"),
    )
    assert raw_root.status_code == 200, raw_root.text
    root_message_id = raw_root.json()["message_id"]
    text_request = MessageRequest(
        message="text reply", reply_to_message_id=root_message_id
    )
    first_reply = await host.sdk.with_call_options(
        ClientCallOptions(request_id=RequestId("channel-reply-first"))
    ).channels.send_message(
        context_id,
        channel_id,
        text_request,
        idempotency_key=IdempotencyKey("channel-reply-key"),
    )
    replayed_reply = await host.sdk.with_call_options(
        ClientCallOptions(request_id=RequestId("channel-reply-replay"))
    ).channels.send_message(
        context_id,
        channel_id,
        text_request,
        idempotency_key=IdempotencyKey("channel-reply-key"),
    )
    conflicting_reply = await host.sdk.channels.send_message(
        context_id,
        channel_id,
        MessageRequest(message="changed reply", reply_to_message_id=root_message_id),
        idempotency_key=IdempotencyKey("channel-reply-key"),
    )
    uploaded = await host.sdk.files.upload_context(
        context_id,
        FileUploadRequest(
            filename="reply.txt",
            content=b"Context resource attachment",
            media_type="text/plain",
        ),
        idempotency_key=IdempotencyKey("channel-upload-key"),
    )
    assert isinstance(uploaded, Success), uploaded
    attachment_reply = await host.sdk.channels.send_message(
        context_id,
        channel_id,
        MessageRequest(
            message="attachment reply",
            reply_to_message_id=root_message_id,
            attachments=(
                ResourceAttachment(
                    name="reply.txt",
                    resource_id=uploaded.unwrap().resource_id,
                ),
            ),
        ),
        idempotency_key=IdempotencyKey("channel-attachment-reply-key"),
    )
    history_before_rejection = await host.http.get(
        messages_path, headers=headers("channel-history-before-rejection")
    )
    missing_key = await host.http.post(
        messages_path,
        json={"message": "mutation without an idempotency identity"},
        headers=headers("channel-missing-key"),
    )
    invalid_message = await host.http.post(
        messages_path,
        json={"message": ""},
        headers=headers("channel-invalid-message", "channel-invalid-key"),
    )
    raw_history = await host.http.get(
        messages_path, headers=headers("channel-history-http")
    )
    sdk_history = await host.sdk.channels.list_messages(context_id, channel_id)
    raw_thread = await host.http.get(
        f"/api/v1/contexts/{context_id.root}/channels/{channel_id}/reply-thread",
        params={"anchor": root_message_id},
        headers=headers("channel-thread-http"),
    )
    sdk_thread = await host.sdk.channels.get_reply_thread(
        context_id, channel_id, anchor=root_message_id
    )
    resource = await host.sdk.files.read_resource(
        context_id, uploaded.unwrap().resource_id
    )
    assert isinstance(resource, Success), resource
    return {
        "root_message_id": root_message_id,
        "first_reply": _sdk(first_reply),
        "replayed_reply": _sdk(replayed_reply),
        "conflicting_reply": _sdk(conflicting_reply),
        "uploaded_resource_id": str(uploaded.unwrap().resource_id),
        "attachment_reply": _sdk(attachment_reply),
        "history_before_rejection": _http(history_before_rejection),
        "missing_key": _http(missing_key),
        "invalid_message": _http(invalid_message),
        "raw_history": _http(raw_history),
        "sdk_history": _sdk(sdk_history),
        "raw_thread": _http(raw_thread),
        "sdk_thread": _sdk(sdk_thread),
        "resource_content": resource.unwrap().content.decode(),
    }


async def _rejected_requests(host: LaneHost) -> JsonObject:
    before = await host.http.get(
        "/ui-api/v1/workspaces", headers=headers("contexts-before-invalid-run")
    )
    invalid_run = await host.http.post(
        "/api/v1/contexts",
        json={
            **_context_request().model_dump(mode="json"),
            "legacy_task_id": "removed-task-id",
        },
        headers=headers("run-invalid-input", "run-invalid-input-key"),
    )
    after = await host.http.get(
        "/ui-api/v1/workspaces", headers=headers("contexts-after-invalid-run")
    )
    not_found_http = await host.http.get(
        "/api/v1/contexts/absent-context/state",
        headers=headers("context-state-not-found"),
    )
    not_found_sdk = await host.sdk.with_call_options(
        ClientCallOptions(request_id=RequestId("context-state-sdk-not-found"))
    ).contexts.state(ContextId("absent-context"))
    return {
        "before": _http(before),
        "invalid_run": _http(invalid_run),
        "after": _http(after),
        "not_found_http": _http(not_found_http),
        "not_found_sdk": _sdk(not_found_sdk),
    }


async def _empty_mcp_servers(host: LaneHost) -> JsonObject:
    mcp_package = next(
        package
        for package in builtin_plugin_package_snapshot()
        if str(package.manifest.name) == "tool-mcp"
    )
    request = ContextCreateRequest(
        instructions="Work with an empty MCP server declaration.",
        spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=()),
    )
    personal = await host.http.get("/ui-api/v1/personal-context")
    assert personal.status_code == 200, personal.text
    context_id = personal.json()["context_id"]
    context_plugins = await host.http.get(f"/ui-api/v1/contexts/{context_id}/plugins")
    assert context_plugins.status_code == 200, context_plugins.text
    binding = await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}/plugins/tool-mcp/binding",
        json={
            "expected_revision": context_plugins.json()["revision"],
            "decision": "bind",
            "version": str(mcp_package.manifest.version),
        },
        headers=headers("run-empty-mcp-bind", "run-empty-mcp-bind"),
    )
    assert binding.status_code == 200, binding.text
    response = await host.http.post(
        "/api/v1/contexts",
        json=request.model_dump(mode="json"),
        headers=headers("run-empty-mcp-http", "run-empty-mcp"),
    )
    sdk_replay = await host.sdk.contexts.create(
        request, idempotency_key=IdempotencyKey("run-empty-mcp")
    )
    response.raise_for_status()
    settled = await wait_for_store_completion(
        host.store_root, ContextId(response.json()["context_id"])
    )
    assert isinstance(settled, Success), settled
    assert settled.unwrap().output == {"opened": True}
    return {"response": _http(response), "sdk_replay": _sdk(sdk_replay)}


async def _public_surface(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    """One Host serves Context creation, returned Runs and channel observations."""
    root.mkdir(parents=True, exist_ok=True)
    observation: JsonObject = {}
    async with scripted_inference(root / "instance", monkeypatch, _TURNS) as inference:
        async with open_lane_host(root / "instance") as host:
            parity, context_id = await _run_parity(host, inference)
            parity["requests"] = inference.request_count
            observation["parity"] = parity
            observation["metadata"] = await _context_metadata(
                host, ContextId(context_id)
            )
            observation["rejected"] = await _rejected_requests(host)
            before_mcp = inference.request_count
            mcp = await _empty_mcp_servers(host)
            mcp["requests"] = inference.request_count - before_mcp
            observation["empty_mcp"] = mcp
            observation["channel"] = await _channel_messages(
                host, ContextId(context_id)
            )
            observation["exhausted_requests"] = inference.exhausted_requests
    return observation


async def _facet(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, facet: str
) -> JsonObject:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _public_surface(attempt_root, monkeypatch),
    )
    assert observation["exhausted_requests"] == 0, (
        "the shared Host asked for more scripted turns than its Runs need"
    )
    value = observation[facet]
    assert isinstance(value, dict), facet
    return value


def _dict(value: JsonValue, *, context: str) -> JsonObject:
    assert isinstance(value, dict), f"{context}: expected an object, got {value!r}"
    return value


def _list(value: JsonValue, *, context: str) -> list[JsonValue]:
    assert isinstance(value, list), f"{context}: expected a list, got {value!r}"
    return value


def _ok(outcome: JsonValue, *, context: str) -> JsonObject:
    read = _dict(outcome, context=context)
    assert read["ok"] is True, f"{context}: {read!r}"
    return _dict(read["value"], context=context)


def _problem(outcome: JsonValue, *, context: str) -> JsonObject:
    read = _dict(outcome, context=context)
    assert read["ok"] is False, f"{context}: {read!r}"
    return _dict(read["problem"], context=context)


def _body(response: JsonValue, status: int, *, context: str) -> JsonValue:
    read = _dict(response, context=context)
    assert read["status"] == status, f"{context}: {read['text']}"
    return read["json"]


@pytest.mark.anyio
async def test_context_creation_and_state_replay_across_http_and_sdk(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parity = await _facet(module_temp_root, monkeypatch, "parity")

    first = _dict(_body(parity["raw_first"], 200, context="raw_first"), context="first")
    replay = _dict(
        _body(parity["raw_replay"], 200, context="raw_replay"), context="replay"
    )
    assert _dict(parity["raw_first"], context="raw_first")["request_id"] == (
        "run-http-first"
    )
    assert _dict(parity["raw_replay"], context="raw_replay")["request_id"] == (
        "run-http-replay"
    )
    sdk_replay = _ok(parity["sdk_replay"], context="sdk_replay")
    assert first["context_id"] == replay["context_id"]
    assert first["channel_id"] == replay["channel_id"]
    assert first["message_cursor"] == replay["message_cursor"]
    assert sdk_replay == first
    sdk_distinct = _ok(parity["sdk_distinct"], context="sdk_distinct")
    assert sdk_distinct["context_id"] != first["context_id"]
    assert sdk_distinct["channel_id"] != first["channel_id"]
    raw_state = _body(parity["raw_state"], 200, context="raw state")
    assert _ok(parity["sdk_state"], context="sdk state") == raw_state
    assert _dict(raw_state, context="raw state")["status"] == "paused"
    conflict = _problem(parity["sdk_conflict"], context="sdk_conflict")
    assert conflict["code"] == RemoteProblemKind.IDEMPOTENCY_CONFLICT.value
    # The distinct Context asks for its code turn and the reply that ends it;
    # the first one is paused after its code turn and asks for nothing more.
    assert parity["requests"] == 3


@pytest.mark.anyio
async def test_public_context_with_empty_mcp_servers_uses_the_mcp_config_provider(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mcp = await _facet(module_temp_root, monkeypatch, "empty_mcp")

    response = _body(mcp["response"], 200, context="empty-mcp run")
    assert _ok(mcp["sdk_replay"], context="empty-mcp sdk replay") == response
    assert mcp["requests"] == 2


@pytest.mark.anyio
async def test_context_metadata_patch_is_trimmed_and_visible(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metadata = await _facet(module_temp_root, monkeypatch, "metadata")

    view = _dict(_body(metadata["changed"], 200, context="patch"), context="patch")
    revised = _dict(
        _body(metadata["revised_goal"], 200, context="revised-goal"),
        context="revised-goal",
    )
    detail = _dict(_body(metadata["detail"], 200, context="detail"), context="detail")
    initial_revision = metadata["initial_revision"]
    assert isinstance(initial_revision, int)
    assert view["context_id"] == metadata["context_id"]
    assert view["title"] == "Updated Context"
    assert (
        view["instructions"]
        == metadata["original_goal"]
        == "  preserve this goal text  "
    )
    # The Run has already returned, so Perdura may reclaim the workspace while
    # the rename is read and sent. A reclaim advances the revision twice (close
    # request, then closed); the rename restores the workspace (one more) and
    # then commits (one more). What the first read saw fixes how many of those
    # writes were still ahead of it. An open workspace may be reclaimed at any
    # point after the read, so it is renamed with or without its reclaim.
    initial_lifecycle = metadata["initial_lifecycle"]
    assert initial_lifecycle in {"open", "closing", "closed"}
    expected_advance = {
        "open": {1, 4},
        "closing": {3},
        "closed": {2},
    }[initial_lifecycle]
    assert view["revision"] - initial_revision in expected_advance
    assert revised["instructions"] == "A replacement goal"
    assert revised["title"] == view["title"]
    assert revised["revision"] == view["revision"] + 1
    assert detail["title"] == revised["title"]
    assert detail["instructions"] == revised["instructions"]
    assert detail["revision"] == revised["revision"]


def _text(message: JsonObject) -> JsonValue:
    data = message["data"]
    return data.get("text") if isinstance(data, dict) else None


@pytest.mark.anyio
async def test_context_channel_messages_keep_replies_attachments_and_retry_rules(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = await _facet(module_temp_root, monkeypatch, "channel")
    root_message_id = channel["root_message_id"]

    first_reply = _ok(channel["first_reply"], context="first reply")
    replayed_reply = _ok(channel["replayed_reply"], context="replayed reply")
    assert first_reply["message_id"] == replayed_reply["message_id"]
    conflict = _problem(channel["conflicting_reply"], context="conflicting reply")
    assert conflict["code"] == RemoteProblemKind.IDEMPOTENCY_CONFLICT.value
    attachment_reply = _ok(channel["attachment_reply"], context="attachment reply")
    missing_key = _dict(
        _body(channel["missing_key"], 400, context="missing key"), context="missing"
    )
    assert _dict(missing_key["detail"], context="missing key")["code"] == "validation"
    _body(channel["invalid_message"], 400, context="invalid message")
    raw_history = _dict(
        _body(channel["raw_history"], 200, context="raw history"), context="history"
    )
    page = _ok(channel["sdk_history"], context="sdk history")

    # Observation positions can advance while the canonical content stays equal.
    def canonical_content(history: JsonObject) -> JsonObject:
        history_messages = history["messages"]
        assert isinstance(history_messages, list)
        return {
            **{key: value for key, value in history.items() if key != "stream_cursor"},
            "messages": [
                {
                    key: value
                    for key, value in _dict(message, context="channel message").items()
                    if key != "observation_position"
                }
                for message in history_messages
            ],
        }

    assert canonical_content(raw_history) == canonical_content(page)
    assert set(raw_history) == {
        "has_more",
        "messages",
        "next_cursor",
        "stream_cursor",
    }
    before_rejection = _dict(
        _body(channel["history_before_rejection"], 200, context="history before"),
        context="history before",
    )
    messages = [
        _dict(item, context="message")
        for item in _list(page["messages"], context="messages")
    ]
    assert [
        _dict(item, context="message")["message_id"]
        for item in _list(before_rejection["messages"], context="messages before")
    ] == [item["message_id"] for item in messages]
    root = next(item for item in messages if item["message_id"] == root_message_id)
    text_message = next(
        item for item in messages if item["message_id"] == first_reply["message_id"]
    )
    attachment_message = next(
        item
        for item in messages
        if item["message_id"] == attachment_reply["message_id"]
    )
    assert [_text(item) for item in (root, text_message, attachment_message)] == [
        "root message",
        "text reply",
        "attachment reply",
    ]
    assert all(_text(item) != "changed reply" for item in messages)
    root_meta = _dict(root["meta"], context="root meta")
    assert root_meta["name"] == "communication.message_posted"
    assert root_meta["sender_is_user"] is True
    assert (
        _dict(root_meta["sender_identity"], context="sender identity")["endpoint_id"]
        == root_meta["sender_endpoint_id"]
    )
    text_parent = _dict(
        _dict(text_message["meta"], context="text meta")["reply_parent"],
        context="text reply parent",
    )
    assert text_parent["message_id"] == root_message_id
    assert text_parent["preview"] != ""
    reply_summary = _dict(root_meta["reply_summary"], context="reply summary")
    assert reply_summary["reply_count"] == 2
    attachment_parent = _dict(
        _dict(attachment_message["meta"], context="attachment meta")["reply_parent"],
        context="attachment reply parent",
    )
    assert attachment_parent["message_id"] == root_message_id
    attachment = _dict(
        _list(attachment_message["attachments"], context="attachments")[0],
        context="attachment",
    )
    assert attachment["name"] == "reply.txt"
    assert attachment["resource_id"] == channel["uploaded_resource_id"]
    thread = _ok(channel["sdk_thread"], context="sdk thread")
    raw_thread = _body(channel["raw_thread"], 200, context="raw thread")
    assert raw_thread == thread
    assert _dict(thread["root"], context="thread root")["message_id"] == (
        root_message_id
    )
    assert [
        _text(_dict(reply, context="thread reply"))
        for reply in _list(thread["replies"], context="thread replies")
    ] == ["text reply", "attachment reply"]
    assert channel["resource_content"] == "Context resource attachment"


@pytest.mark.anyio
async def test_rejected_context_requests_are_typed_and_leave_no_mutation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rejected = await _facet(module_temp_root, monkeypatch, "rejected")

    before = _dict(_body(rejected["before"], 200, context="before"), context="before")
    after = _dict(_body(rejected["after"], 200, context="after"), context="after")
    _body(rejected["invalid_run"], 400, context="invalid run")
    assert [
        _dict(item, context="context")["context_id"]
        for item in _list(before["items"], context="before items")
    ] == [
        _dict(item, context="context")["context_id"]
        for item in _list(after["items"], context="after items")
    ]
    sdk_problem = _problem(rejected["not_found_sdk"], context="not found sdk")
    envelope = _dict(
        _body(rejected["not_found_http"], 404, context="not found http"),
        context="not found http",
    )
    problem = _dict(envelope["detail"], context="not found problem")
    assert set(problem) == {"code", "message", "detail", "request_id"}
    assert problem["code"] == sdk_problem["code"] == "not_found"
    assert problem["request_id"] == "context-state-not-found"
    assert sdk_problem["request_id"] == "context-state-sdk-not-found"
    assert _dict(problem["detail"], context="http detail")["context_id"] == (
        "absent-context"
    )
    assert _dict(sdk_problem["detail"], context="sdk detail")["context_id"] == (
        "absent-context"
    )
