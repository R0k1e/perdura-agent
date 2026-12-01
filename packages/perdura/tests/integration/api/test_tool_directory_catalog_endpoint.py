"""The Dashboard exposes the registered Tool catalog as a stable navigable tree."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers.http_app import create_test_http_app, http_app_token
from helpers.tool_sandbox_lane_support import observed_once
from perdura.abi.json import JsonObject

# Every test reads one Host's two reads of the Tool directory.
pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("public.api"),
    pytest.mark.xdist_group("tool-directory-reads"),
]


def _index_by_id(nodes: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    found: dict[str, dict[str, object]] = {}
    for node in nodes:
        node_id = node["node_id"]
        assert isinstance(node_id, str)
        found[node_id] = node
        children = node["children"]
        assert isinstance(children, list)
        found.update(_index_by_id(children))
    return found


async def _read_tool_directory_twice(root: Path) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    app = create_test_http_app(root / "instance")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            base_url="http://perdura.test",
            transport=transport,
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as client:
            first = await client.get("/ui-api/v1/plugins/tools")
            second = await client.get("/ui-api/v1/plugins/tools")
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    return {"forest": first.json(), "byte_identical": first.content == second.content}


async def _directory(module_temp_root: Path) -> JsonObject:
    return await observed_once(
        module_temp_root,
        "tool-directory-reads",
        lambda attempt_root: _read_tool_directory_twice(attempt_root),
    )


async def _fetch_tool_directory(module_temp_root: Path) -> list[dict[str, object]]:
    body = (await _directory(module_temp_root))["forest"]
    assert isinstance(body, list)
    forest: list[dict[str, object]] = []
    for node in body:
        assert isinstance(node, dict)
        forest.append({str(key): value for key, value in node.items()})
    return forest


async def test_the_real_builtin_registry_produces_a_non_trivial_tree(
    module_temp_root: Path,
) -> None:
    forest = await _fetch_tool_directory(module_temp_root)

    by_id = _index_by_id(forest)

    # Single-level: a bare top-level Tool is its own root and a leaf.
    man_node = by_id["man"]
    assert man_node["is_leaf"] is True
    assert man_node["tool"] is not None
    assert man_node["tool"]["name"] == "man"

    # Deep nesting: events.source.timer.after is four levels deep, and every
    # ancestor exists as a pure directory node (no tool of its own).
    assert "events" in by_id
    assert by_id["events"]["is_leaf"] is False
    assert by_id["events"]["tool"] is None
    assert "events.source" in by_id
    assert "events.source.timer" in by_id
    after_node = by_id["events.source.timer.after"]
    assert after_node["is_leaf"] is True
    assert after_node["tool"]["name"] == "after"
    assert after_node["tool"]["module"] == "events.source.timer"

    # Same-leaf-name-under-different-parents: every builtin IM platform
    # registers its own "begin" under a distinct setup module.
    email_begin = by_id["comms.email.setup.begin"]
    feishu_begin = by_id["comms.feishu.setup.begin"]
    assert email_begin["node_id"] != feishu_begin["node_id"]
    assert email_begin["display_name"] == feishu_begin["display_name"] == "begin"
    assert email_begin["tool"]["module"] == "comms.email.setup"
    assert feishu_begin["tool"]["module"] == "comms.feishu.setup"


async def test_repeated_reads_are_byte_identical(module_temp_root: Path) -> None:
    assert (await _directory(module_temp_root))["byte_identical"] is True
