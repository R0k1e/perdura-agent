"""A local stand-in for the configured official GitHub Plugin marketplaces.

`codex_marketplace_transport` answers the real `GithubMarketplaceCatalogSource`
requests for the configured Codex repository with one downloadable package
and one non-local entry, and the Claude Code repository with an empty
manifest, so no test performs a live network call.
"""

from __future__ import annotations

import io
import json
import tarfile
from dataclasses import dataclass

import httpx


@dataclass(frozen=True)
class Repository:
    """The upstream endpoints served by this local transport fixture."""

    manifest_url: str
    archive_url: str
    archive_root: str


def _codex_repository() -> Repository:
    return Repository(
        manifest_url="https://raw.githubusercontent.com/openai/plugins/main/.agents/plugins/marketplace.json",
        archive_url="https://codeload.github.com/openai/plugins/tar.gz/refs/heads/main",
        archive_root="plugins-main",
    )


def _claude_repository() -> Repository:
    return Repository(
        manifest_url="https://raw.githubusercontent.com/anthropics/claude-code/main/.claude-plugin/marketplace.json",
        archive_url="https://codeload.github.com/anthropics/claude-code/tar.gz/refs/heads/main",
        archive_root="claude-code-main",
    )


def _plugin_json_bytes(*, name: str, version: str, description: str) -> bytes:
    return json.dumps(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": name,
            "version": version,
            "description": description,
            "extensions": {
                "dev.perdura": {
                    "abi": 1,
                }
            },
        },
        sort_keys=True,
    ).encode("utf-8")


def _tar_gz(archive_root: str, members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for relative_path, data in members.items():
            info = tarfile.TarInfo(name=f"{archive_root}/{relative_path}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def codex_marketplace_transport(
    *,
    name: str = "sample-tool",
    version: str = "1.0.0",
    package_name: str | None = None,
    broken_package: bool = False,
    requested: list[str] | None = None,
) -> httpx.MockTransport:
    """Serve the marketplace; `package_name` lets the package differ from its entry.

    `broken_package` serves a `plugin.json` that does not parse, so the entry's
    package does not build.

    Every requested URL is appended to `requested` when it is given.
    """

    repository = _codex_repository()
    manifest = {
        "plugins": [
            {
                "name": name,
                "description": "A downloadable Codex marketplace package",
                "source": {"source": "local", "path": f"./plugins/{name}"},
                "category": "Productivity",
            },
            {
                "name": "remote-hosted-tool",
                "description": "Hosted outside the pinned repository",
                "source": {"source": "git", "url": "https://example.test/repo.git"},
            },
        ]
    }
    archive = _tar_gz(
        repository.archive_root,
        {
            f"plugins/{name}/plugin.json": (
                b"{not json"
                if broken_package
                else _plugin_json_bytes(
                    name=name if package_name is None else package_name,
                    version=version,
                    description="A downloadable Codex marketplace package",
                )
            ),
        },
    )
    empty_claude = {"plugins": []}

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if requested is not None:
            requested.append(url)
        if url == repository.manifest_url:
            return httpx.Response(200, content=json.dumps(manifest).encode())
        if url == repository.archive_url:
            return httpx.Response(200, content=archive)
        if url == _claude_repository().manifest_url:
            return httpx.Response(200, content=json.dumps(empty_claude).encode())
        return httpx.Response(404, content=b"not found")

    return httpx.MockTransport(handle)
