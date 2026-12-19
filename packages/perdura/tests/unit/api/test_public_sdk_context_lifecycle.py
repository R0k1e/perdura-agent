"""Context lifecycle transport."""

from __future__ import annotations

import json

import httpx
from perdura.sdk import (
    Client,
    ClientCallOptions,
    ContextAPI,
    ContextId,
    ContextLifecycle,
    ContextMetadataPatchRequest,
    ContextMetadataView,
    IdempotencyKey,
    PublicWorkspaceArchiveRequest,
    PublicWorkspaceLifecycleView,
    PublicWorkspaceRestoreRequest,
    RequestId,
    WorkspaceAPI,
)
from returns.result import Success


async def test_context_lifecycle_client_preserves_typed_wire_contracts() -> None:
    requests: list[httpx.Request] = []
    lifecycle = PublicWorkspaceLifecycleView(
        workspace_id="ctx-1",
        revision=4,
        lifecycle=ContextLifecycle.CLOSED,
        cursor="cursor-4",
    )
    metadata = ContextMetadataView(
        context_id="ctx-1", revision=5, title="Changed", instructions="Keep goal"
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json=(metadata if request.method == "PATCH" else lifecycle).model_dump(
                mode="json"
            ),
        )

    async with Client.connect(
        "http://sdk.example", transport=httpx.MockTransport(handler)
    ) as connected:
        client = connected.with_call_options(
            ClientCallOptions(request_id=RequestId("context-request"))
        )
        owner = ContextId("ctx-1")
        contexts: ContextAPI = client.contexts
        workspaces: WorkspaceAPI = client.workspaces
        assert await workspaces.lifecycle(owner, wait_for_archived=True) == Success(
            lifecycle
        )
        assert await client.workspaces.archive(
            owner,
            PublicWorkspaceArchiveRequest(expected_revision=4),
            wait_for_archived=True,
            idempotency_key=IdempotencyKey("archive"),
        ) == Success(lifecycle)
        assert await client.workspaces.restore(
            owner,
            PublicWorkspaceRestoreRequest(expected_revision=4),
            idempotency_key=IdempotencyKey("restore"),
        ) == Success(lifecycle)
        assert await contexts.patch_metadata(
            owner,
            ContextMetadataPatchRequest(expected_revision=4, title="Changed"),
            idempotency_key=IdempotencyKey("metadata"),
        ) == Success(metadata)

    assert [(request.method, request.url.path) for request in requests] == [
        ("GET", "/api/v1/workspaces/ctx-1/lifecycle"),
        ("POST", "/api/v1/workspaces/ctx-1:archive"),
        ("POST", "/api/v1/workspaces/ctx-1:restore"),
        ("PATCH", "/api/v1/contexts/ctx-1"),
    ]
    assert [dict(request.url.params) for request in requests[:2]] == [
        {"wait_for_archived": "true"},
        {"wait_for_archived": "true"},
    ]
    assert [request.headers["X-Request-ID"] for request in requests] == [
        "context-request"
    ] * 4
    assert [request.headers["Idempotency-Key"] for request in requests[1:]] == [
        "archive",
        "restore",
        "metadata",
    ]
    assert [json.loads(request.content) for request in requests[1:]] == [
        {"expected_revision": 4},
        {"expected_revision": 4},
        {"expected_revision": 4, "title": "Changed"},
    ]
