"""One-command shell use, memory upsert and showing a named file need no setup."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.queued_inference import execute_python_turn, written_report_return
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    read_written_json_object,
    scripted_agent_host,
)

pytestmark = pytest.mark.contract_family("runtime.namespace")


@pytest.mark.asyncio(loop_scope="session")
async def test_default_session_memory_upsert_and_named_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (
        execute_python_turn(
            "Start two first commands at once, then move the session.",
            """one = shell.spawn(["bash", "-c", "printf one"])
two = shell.spawn(["bash", "-c", "printf two"])
first = [(await one)["stdout"], (await two)["stdout"]]
(me.agentdir / "sub").mkdir()
await shell.spawn(["cd", str(me.agentdir / "sub")])
moved = (await shell.spawn(["pwd"]))["stdout"].strip().rsplit("/", 1)[-1]
None""",
        ),
        execute_python_turn(
            "Run a later command, write memory twice and show a file.",
            """later = (await shell.spawn(["printf", "later"]))["stdout"]
(me.agentdir / "note.txt").write_text("named file text")
shown = await show(str(me.agentdir / "note.txt"))
literal = await show("no-such-file.txt")
await wiki.write("rate.md", "# Vendor rate\\n\\nThe API allows 40 calls a minute.")
before = await wiki.read("rate.md", context=me.get(me.context_id))
await wiki.write("rate.md", "The API allows 50 calls a minute.", title="Rate")
after = await wiki.read("rate.md", context=me.get(me.context_id))
report = {
    "first": first,
    "moved": moved,
    "later": later,
    "shown": [shown["type"], shown["text"]],
    "literal": [literal["type"], literal["text"]],
    "before": [before["type"], before["title"], before["description"]],
    "after": [after["title"], after["description"], after["content"].strip()],
}
"""
            + written_report_return("report"),
        ),
        "Done.",
    )
    async with scripted_agent_host(
        store_root=tmp_path / "instance", monkeypatch=monkeypatch, responses=turns
    ) as (client, _inference):
        result = await execute_agent_program(client, "Use the tools.")
        report = await read_written_json_object(
            tmp_path / "instance", result.context_id, context="tool setup report"
        )

    assert report["first"] == ["one", "two"]
    assert report["moved"] == "sub"
    assert report["later"] == "later"
    assert report["shown"] == ["text", "named file text"]
    assert report["literal"] == ["value", "no-such-file.txt"]
    assert report["before"] == [
        "insight",
        "Vendor rate",
        "The API allows 40 calls a minute.",
    ]
    assert report["after"] == [
        "Rate",
        "The API allows 50 calls a minute.",
        "The API allows 50 calls a minute.",
    ]
