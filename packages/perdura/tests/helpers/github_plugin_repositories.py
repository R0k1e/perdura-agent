"""A local stand-in for GitHub-hosted Plugin repositories behind a marketplace.

`github_marketplace_transport` answers the real `GithubMarketplaceCatalogSource`
requests for the official Claude Code marketplace manifest and for the GitHub
archive endpoints (`codeload.github.com`) of the repositories its entries
name, so no test performs a live network call. An archive is shaped like
GitHub's: one top directory named after the repository and commit, and the
commit in the tar's global pax header.
"""

from __future__ import annotations

import io
import json
import tarfile
from collections.abc import Mapping

import httpx

CLAUDE_MARKETPLACE_MANIFEST_URL = "https://raw.githubusercontent.com/anthropics/claude-code/main/.claude-plugin/marketplace.json"
CODEX_MARKETPLACE_MANIFEST_URL = "https://raw.githubusercontent.com/openai/plugins/main/.agents/plugins/marketplace.json"

DEFAULT_COMMIT = "0123456789abcdef" * 2 + "01234567"


def github_archive(
    repository: str,
    members: Mapping[str, bytes],
    *,
    commit: str = DEFAULT_COMMIT,
    commit_header: bool = True,
    symlinks: Mapping[str, str] | None = None,
) -> bytes:
    """A gzip tar of `members` as GitHub serves a repository at `commit`."""

    top = f"{repository.rsplit('/', 1)[-1]}-{commit}"
    buffer = io.BytesIO()
    with tarfile.open(
        fileobj=buffer,
        mode="w:gz",
        format=tarfile.PAX_FORMAT,
        pax_headers={"comment": commit} if commit_header else None,
    ) as archive:
        for relative_path, data in members.items():
            info = tarfile.TarInfo(name=f"{top}/{relative_path}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        for relative_path, target in (symlinks or {}).items():
            link = tarfile.TarInfo(name=f"{top}/{relative_path}")
            link.type = tarfile.SYMTYPE
            link.linkname = target
            archive.addfile(link)
    return buffer.getvalue()


def claude_plugin_members(
    *,
    name: str,
    version: str = "1.2.0",
    prefix: str = "",
    foreign_components: bool = False,
) -> dict[str, bytes]:
    """A Claude Code plugin: one Skill, one command and one MCP server.

    With `foreign_components` it also carries an agent and a hook, which the
    import drops.
    """

    manifest = {
        "name": name,
        "version": version,
        "description": f"The {name} plugin",
        "author": {"name": "Acme Tools"},
        "homepage": f"https://example.test/{name}",
    }
    members = {
        ".claude-plugin/plugin.json": json.dumps(manifest).encode(),
        "skills/lint/SKILL.md": b"---\nname: lint\ndescription: Lint the change\n---\nRun the linter.\n",
        "commands/review_changes.md": b"---\ndescription: Review the change\nallowed-tools: [Bash, Read]\n---\nReview it.\n",
        ".mcp.json": json.dumps(
            {
                "mcpServers": {
                    "docs": {
                        "type": "streamable-http",
                        "url": "https://example.test/mcp",
                    }
                }
            }
        ).encode(),
    }
    if foreign_components:
        members["agents/reviewer.md"] = b"---\nname: reviewer\n---\nReviewer.\n"
        members["hooks/hooks.json"] = b'{"hooks": {}}'
    return {f"{prefix}{path}": data for path, data in members.items()}


def github_marketplace_transport(
    entries: list[dict[str, object]],
    archives: Mapping[str, bytes],
    *,
    requested: list[str] | None = None,
    codex_entries: list[dict[str, object]] | None = None,
) -> httpx.MockTransport:
    """Serve the Claude Code manifest `entries` and the archives by URL.

    `archives` maps a full `https://codeload.github.com/...` URL to its bytes.
    Every requested URL is appended to `requested` when it is given.
    """

    claude_manifest = json.dumps({"plugins": entries}).encode()
    codex_manifest = json.dumps({"plugins": codex_entries or []}).encode()

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if requested is not None:
            requested.append(url)
        if url == CLAUDE_MARKETPLACE_MANIFEST_URL:
            return httpx.Response(200, content=claude_manifest)
        if url == CODEX_MARKETPLACE_MANIFEST_URL:
            return httpx.Response(200, content=codex_manifest)
        if url in archives:
            return httpx.Response(200, content=archives[url])
        return httpx.Response(404, content=b"not found")

    return httpx.MockTransport(handle)
