"""What the rows of the Plugin, Skill and runtime inventories say.

READ-SHOWS-001: an inventory is called to be looked at, so its row is the
inventory the call returned, however many rows it has.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from perdura.abi.tool.specification import ToolGist
from perdura.plugins.builtin.plugin.plugin_tools import (
    PluginListTool,
    PluginSearchTool,
)
from perdura.plugins.builtin.skill.tools import SkillListTool


def _context(reply: object) -> MagicMock:
    context = MagicMock()
    context.sys_call = AsyncMock(return_value=reply)
    return context


@pytest.mark.asyncio
async def test_a_plugin_catalog_row_is_the_catalog() -> None:
    catalog = {
        "packages": [
            {
                "name": f"plugin-{number}",
                "latest_version": "1.0.0",
                "versions": [
                    {
                        "version": "1.0.0",
                        "description": "A packaged capability.",
                        "artifact_location": "catalog",
                        "content_digest": "0" * 64,
                        "components": ["skills"],
                        "surfaces": ["tool"],
                        "removable": True,
                        "core": False,
                        "refusal": None,
                    }
                ],
            }
            for number in range(8)
        ],
    }
    tool = PluginListTool()
    tool.setup(_context(catalog))

    listed = await tool()

    assert tool.spec.gist is ToolGist.VALUE
    assert isinstance(listed, dict)
    packages = listed["packages"]
    assert isinstance(packages, list)
    for row, original in zip(packages, catalog["packages"], strict=True):
        assert row["latest_version"] == original["latest_version"]
        assert row["unavailable_reason"] is None
        assert row["versions"] == [
            {
                key: value
                for key, value in version.items()
                if key not in {"content_digest", "artifact_location"}
            }
            for version in original["versions"]
        ]
    assert set(listed) == {"packages"}
    assert isinstance(listed, dict)
    packages = listed["packages"]
    assert isinstance(packages, list)
    assert [package["name"] for package in packages] == [
        package["name"] for package in catalog["packages"]
    ]


@pytest.mark.asyncio
async def test_a_skill_list_row_is_every_skill() -> None:
    skills = [
        {
            "name": f"skill-{number}",
            "description": "A reusable procedure for one kind of work.",
            "when_to_use": "When the task matches.",
            "state": "effective",
            "locator": f"skills/skill-{number}/SKILL.md",
            "plugin_name": "skills",
            "plugin_version": "1.0.0",
        }
        for number in range(7)
    ]
    tool = SkillListTool()
    tool.setup(_context(skills))

    assert tool.spec.gist is ToolGist.VALUE
    assert await tool() == skills


@pytest.mark.asyncio
async def test_a_plugin_search_row_is_what_the_search_found() -> None:
    found = {"sources": [], "candidates": []}
    tool = PluginSearchTool()
    tool.setup(_context(found))

    assert tool.spec.gist is ToolGist.VALUE
    assert await tool(query="absent") == found
