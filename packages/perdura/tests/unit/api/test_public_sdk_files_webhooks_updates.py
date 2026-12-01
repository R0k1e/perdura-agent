from __future__ import annotations

import httpx
import pytest
from perdura.sdk import (
    Client,
    ContextId,
    FileContent,
    FilesystemRoot,
    FileUploadRequest,
    IdempotencyKey,
    ResourceUploadResponse,
)
from returns.result import Success


@pytest.mark.asyncio
async def test_connected_file_capability_preserves_binary_content_and_routes() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/v1/filesystem/directories":
            return httpx.Response(
                200,
                json={
                    "current": "/srv/example",
                    "parent": "/home",
                    "directories": [
                        {"name": "code", "path": "/srv/example/code"},
                    ],
                },
            )
        if request.url.path == "/api/v1/files/upload":
            return httpx.Response(
                200,
                json={"resource_id": "resource-global", "filename": "raw.bin"},
            )
        if request.url.path.endswith("/upload"):
            return httpx.Response(
                200,
                json={"resource_id": "resource-context", "filename": "raw.bin"},
            )
        if request.url.path.endswith("/files/tree"):
            return httpx.Response(
                200,
                json={
                    "context_id": "ctx-1",
                    "cursor": "cursor-1",
                    "observed_at": 1.0,
                    "nodes": [
                        {
                            "name": "a.txt",
                            "path": "briefs/a.txt",
                            "kind": "file",
                            "size": 2,
                            "modified_at": None,
                        }
                    ],
                },
            )
        return httpx.Response(
            200,
            content=b"\x00\xff",
            headers={"content-type": "application/octet-stream"},
        )

    upload = FileUploadRequest(
        filename="raw.bin",
        content=b"\x00\xff",
        media_type="application/octet-stream",
    )
    async with Client.connect(
        "http://sdk.example", transport=httpx.MockTransport(handler)
    ) as client:
        context_id = ContextId("ctx-1")
        directory_level = await client.files.list_backend_directories("/srv/example")
        assert directory_level.unwrap().current.as_posix() == "/srv/example"
        assert [
            entry.path.as_posix() for entry in directory_level.unwrap().directories
        ] == ["/srv/example/code"]
        assert await client.files.upload(
            upload,
            idempotency_key=IdempotencyKey("global-upload"),
        ) == Success(
            ResourceUploadResponse(resource_id="resource-global", filename="raw.bin")
        )
        assert await client.files.upload_context(
            context_id,
            upload,
            idempotency_key=IdempotencyKey("context-upload"),
        ) == Success(
            ResourceUploadResponse(resource_id="resource-context", filename="raw.bin")
        )
        shared_level = await client.files.list_files(
            context_id, FilesystemRoot.AGENT, "briefs"
        )
        assert [node.path for node in shared_level.unwrap().nodes] == ["briefs/a.txt"]
        assert await client.files.read_file(
            context_id, FilesystemRoot.AGENT, "raw.bin"
        ) == Success(
            FileContent(content=b"\x00\xff", media_type="application/octet-stream")
        )
        assert await client.files.read_file(
            context_id, FilesystemRoot.WORKSPACE, "raw.bin"
        ) == Success(
            FileContent(content=b"\x00\xff", media_type="application/octet-stream")
        )
        assert await client.files.read_resource(
            context_id, "resource-context"
        ) == Success(
            FileContent(content=b"\x00\xff", media_type="application/octet-stream")
        )

    assert [request.url.path for request in requests] == [
        "/api/v1/filesystem/directories",
        "/api/v1/files/upload",
        "/api/v1/contexts/ctx-1/upload",
        "/api/v1/contexts/ctx-1/files/tree",
        "/api/v1/contexts/ctx-1/files/content",
        "/api/v1/contexts/ctx-1/files/content",
        "/api/v1/contexts/ctx-1/resources/resource-context",
    ]
    assert requests[0].url.params["path"] == "/srv/example"
    tree_request = requests[3]
    assert tree_request.url.params["path"] == "briefs"
