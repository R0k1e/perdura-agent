"""The operator preference hides the creation entrance and keeps child handles."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.conversation_runs import converse, personal_context_id
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.host_context_observation import wait_for_context_state, wait_for_parked
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    NATIVE_REPORT_FILE_NAME,
    SCRIPTED_MODEL_ID,
    configure_local_provider,
    execute_python_turn,
)
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

_RUNTIME_MODE = {"surface_kind": "web-browser"}
_MANAGEMENT = {
    "AgentHandle.send",
    "AgentHandle.cancel",
    "AgentHandle.reopen",
    "AgentHandle.history",
}
_COLLECT = """
def _name(member):
    if isinstance(member, dict):
        return str(member["name"])
    return str(member.name)

def _items(value, key):
    if isinstance(value, dict):
        return value[key]
    return getattr(value, key)

catalog = await me.capabilities()
tools = catalog["tools"]
tool_names = sorted(
    (str(row["module"]) + "." + str(row["name"])) if row.get("module") else str(row["name"])
    for row in tools["tool_specs"]
)
handle_methods = sorted(
    str(spec["handle_type"]) + "." + str(method["name"])
    for spec in tools["handle_specs"]
    for method in spec["methods"]
    if method["name"] not in set(spec.get("omitted_methods") or [])
)
manual = await man()
manual_tools = sorted(_name(member) for member in _items(manual, "tools"))
agents_page = await man("agents")
agents_tools = sorted(_name(member) for member in _items(agents_page, "tools"))
agent_handle = next(
    item for item in _items(agents_page, "handles") if _name(item) == "AgentHandle"
)
agents_handle_methods = sorted(_name(method) for method in _items(agent_handle, "methods"))
modules = sorted(str(name) for name in tools["module_nodes"])
enabled = (await workspace.settings.read())["subagents_enabled"]
"""
_CHILD_INSTRUCTIONS = "Tell the parent the ready token."
# The child's instructions section, as it appears inside a JSON inference
# payload. The parent's own code does not contain this heading, so the child's
# turns stay on the child.
_CHILD_MARKER = json.dumps(f"instructions]\n{_CHILD_INSTRUCTIONS}")[1:-1]
_REPORT = """
report = {
    "tool_names": tool_names,
    "handle_methods": handle_methods,
    "manual_tools": manual_tools,
    "agents_tools": agents_tools,
    "agents_handle_methods": agents_handle_methods,
    "modules": modules,
    "enabled": enabled,
    "child_id": child_id,
    "entrance": entrance,
    "outcome": outcome,
}
"""
# man() writes the page as this CodeRun's output, so a following CodeRun of
# the same inference writes the report. The inference then ends with a reply
# that calls no tool, so the Context parks and stays open for the settings
# patches below.
_WRITE = execute_python_turn(
    "Recording the report.",
    "import json\n"
    "from pathlib import Path\n"
    f'(Path(me.agentdir) / "{NATIVE_REPORT_FILE_NAME}")'
    '.write_text(json.dumps(report), encoding="utf-8")\n',
)
_WRITTEN = "The report is written."
# The child needs its own sandbox and a model turn, so how long it takes is the
# machine's. The parent's code ends after creating it, and the test reads the
# child through a later inference once the child's own inference returned.
_START = execute_python_turn(
    "Starting one child.",
    f"""
child = await agents.create({_CHILD_INSTRUCTIONS!r})
child_id = str(child.context_id)
""",
)
_STARTED = "The child is starting."
_BEFORE = execute_python_turn(
    "Reading the settled child and recording the creation entrance.",
    """
entrance = None
outcome = (await child.state())["instructions"]
"""
    + _COLLECT
    + _REPORT,
)
_HIDDEN = execute_python_turn(
    "Reading the existing child after the entrance is hidden.",
    """
entrance = "bound"
try:
    await agents.create("unused")
except Exception as error:
    entrance = type(error).__name__
outcome = (await child.state())["instructions"]
child_id = None
"""
    + _COLLECT
    + _REPORT,
)
_RESTORED = execute_python_turn(
    "Recording the entrance after the context states it again.",
    """
child_id = None
entrance = None
outcome = None
"""
    + _COLLECT
    + _REPORT,
)
_PERSONAL = execute_python_turn(
    "Recording Personal entrances.",
    """
child_id = None
entrance = None
outcome = None
"""
    + _COLLECT
    + _REPORT,
)
_CHILD = execute_python_turn("Recording the ready token.", '"ready"')
_CHILD_DONE = "The ready token is recorded."
_PARENT_TURNS = (
    _START,
    _STARTED,
    _BEFORE,
    _WRITE,
    _WRITTEN,
    _HIDDEN,
    _WRITE,
    _WRITTEN,
    _RESTORED,
    _WRITE,
    _WRITTEN,
    _PERSONAL,
    _WRITE,
    _WRITTEN,
)


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _blocks(text: str) -> dict[str, str]:
    """The entries of a catalog text by name, each with all that stands inside it."""

    named = re.compile(r"(?m)^(?:module |primitive )?(\w[^:(\n]*\b).*(?:\n[ ].*)*")
    return {block[1]: block[0] for block in named.finditer(text)}


def _updates(payload: object) -> list[str]:
    """What the catalog updates of a request say, in reading order."""

    return [
        change
        for text in _strings(payload)
        for update in re.findall(r"(?ms)^\[e_\w+ update\]\n(.*?)(?=\n\n\[e_|\Z)", text)
        for change in update.split("\n\n")
        if change.startswith("[Capabilities]")
    ]


def _catalog(payload: object) -> dict[str, str]:
    """The catalog as the Agent reads it: what was sent first, then each update.

    An update replaces the earlier text of its name, and a withdrawal ends it.
    """

    sent = next(text for text in _strings(payload) if "[Capabilities]\n" in text)
    body = sent.partition("[Capabilities]\n")[2]
    catalog = _blocks(re.split(r"\n\[", body, maxsplit=1)[0])
    for change in _updates(payload):
        withdrawn = re.fullmatch(r"\[Capabilities\] (.+) withdrawn", change)
        if withdrawn:
            del catalog[withdrawn[1]]
        else:
            catalog |= _blocks(change.removeprefix("[Capabilities]\n"))
    return catalog


def _catalog_body(payload: object) -> str:
    return "\n".join(_catalog(payload).values())


def _calls(payload: object) -> set[str]:
    return set(
        re.findall(r"(?:await |async def )([A-Za-z_][\w.]*)\(", _catalog_body(payload))
    )


def _unsigned_module_tools(payload: object, module: str) -> set[str]:
    """Short names a module lists before any signed signature.

    A named tool is not a signature, so the call set does not contain it.
    """

    lines = _catalog_body(payload).splitlines()
    prefix = f"module {module}"
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped != prefix and not stripped.startswith(prefix + ":"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if index + 1 >= len(lines):
            return set()
        follower = lines[index + 1]
        if len(follower) - len(follower.lstrip(" ")) <= indent:
            return set()
        text = follower.strip()
        if text.startswith(("async def ", "await ")):
            return set()
        return {part.strip() for part in text.split(",") if part.strip()}
    return set()


def _payload_containing(payloads: list[object], needle: str) -> object:
    matches = [item for item in payloads if needle in json.dumps(item)]
    assert matches, needle
    return matches[0]


def _names(report: dict[str, object], key: str) -> set[str]:
    value = report[key]
    assert isinstance(value, list), report
    return {str(item) for item in value}


def _field(document: dict[str, object], key: str) -> dict[str, object]:
    fields = document["fields"]
    assert isinstance(fields, list), document
    found = next(
        item for item in fields if isinstance(item, dict) and item.get("key") == key
    )
    assert isinstance(found, dict)
    return found


@pytest.mark.anyio
async def test_hiding_the_creation_entrance_keeps_existing_child_management(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    isolated_home = tmp_path / "home"
    isolated_home.mkdir()
    monkeypatch.setenv("HOME", str(isolated_home))
    store_root.mkdir(parents=True, exist_ok=True)
    with GoalRoutedInferenceServer(_PARENT_TURNS) as inference:
        inference.enqueue_for(_CHILD_INSTRUCTIONS, _CHILD)
        inference.enqueue_for(_CHILD_INSTRUCTIONS, _CHILD_DONE)
        await configure_local_provider(store_root, inference.port, monkeypatch)
        async with open_lane_host(store_root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Inspect the creation entrance.",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("subagents-entrance-worker"),
            )
            assert isinstance(created, Success), created
            parent_id = str(created.unwrap().context_id)
            # The parent's opening inference creates the child and parks.
            await wait_for_parked(host_server_state(host.app), context_id=parent_id)
            (child_id,) = host_server_state(
                host.app
            ).services.runtime.state.contexts.descendant_context_ids(
                ContextId(parent_id)
            )
            child = await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(child_id),
                predicate=lambda snapshot: run_outcome(snapshot).status
                is not RunOutcomeStatus.PENDING,
                what="the child's inference",
            )
            assert run_outcome(child).status is RunOutcomeStatus.RETURNED
            assert run_outcome(child).output == "ready"
            await converse(host, parent_id, "Read the settled child.")
            before = await host.read(
                read_written_json_object,
                ContextId(parent_id),
                context="creation entrance before",
            )
            assert before["child_id"] == str(child_id)

            default_document = await host.http.get(
                "/ui-api/v1/settings/instance",
                params=_RUNTIME_MODE,
                headers=headers("subagents-instance-read"),
            )
            assert default_document.status_code == 200, default_document.text
            default_field = _field(
                default_document.json(), "execution.subagents_enabled"
            )
            assert default_field["effective_value"] is True
            assert default_field["inherited_from"] == "builtin"

            hidden_document = await host.http.patch(
                "/ui-api/v1/settings/instance",
                params=_RUNTIME_MODE,
                json={"execution": {"subagents_enabled": False}},
                headers=headers("subagents-instance-hide", "subagents-instance-hide"),
            )
            assert hidden_document.status_code == 200, hidden_document.text
            hidden_field = _field(hidden_document.json(), "execution.subagents_enabled")
            assert hidden_field["effective_value"] is False
            assert hidden_field["inherited_from"] == "instance"

            # A parked Run is settled, so this returns once the report is written
            # and the workspace is still open for the context declaration below.
            await converse(host, parent_id, "Read the existing child.")
            hidden = await host.read(
                read_written_json_object,
                ContextId(parent_id),
                context="creation entrance hidden",
            )

            context_document = await host.http.get(
                f"/ui-api/v1/contexts/{parent_id}/settings",
                params=_RUNTIME_MODE,
                headers=headers("subagents-context-read"),
            )
            assert context_document.status_code == 200, context_document.text
            context_body = context_document.json()
            assert (
                _field(context_body, "execution.subagents_enabled")["effective_value"]
                is False
            )
            restored_document = await host.http.patch(
                f"/ui-api/v1/contexts/{parent_id}/settings",
                params=_RUNTIME_MODE,
                json={
                    "expected_revision": context_body["revision"],
                    "patch": {"execution": {"subagents_enabled": True}},
                },
                headers=headers("subagents-context-show", "subagents-context-show"),
            )
            assert restored_document.status_code == 200, restored_document.text
            restored_field = _field(
                restored_document.json(), "execution.subagents_enabled"
            )
            assert restored_field["effective_value"] is True
            assert restored_field["local_value"] is True
            assert restored_field["inherited_from"] == "context"

            await converse(host, parent_id, "Record the restored entrance.")
            restored = await host.read(
                read_written_json_object,
                ContextId(parent_id),
                context="creation entrance restored",
            )

            personal_id = await personal_context_id(host)
            await converse(host, personal_id, "Record Personal entrances.")
            personal = await host.read(
                read_written_json_object,
                ContextId(personal_id),
                context="personal entrances",
            )
            payloads = list(inference.received_payloads)

    before_tools = _names(before, "tool_names")
    hidden_tools = _names(hidden, "tool_names")
    restored_tools = _names(restored, "tool_names")
    assert "agents.create" in before_tools
    assert hidden_tools == before_tools - {"agents.create"}
    assert restored_tools == before_tools
    assert _names(hidden, "handle_methods") == _names(before, "handle_methods")
    assert _MANAGEMENT <= _names(hidden, "handle_methods")
    assert _names(hidden, "manual_tools") == _names(before, "manual_tools") - {
        "agents.create"
    }
    assert _names(hidden, "agents_tools") == _names(before, "agents_tools") - {"create"}
    assert _names(hidden, "agents_handle_methods") == _names(
        before, "agents_handle_methods"
    )
    assert "agents" in _names(before, "modules")
    assert "agents" in _names(hidden, "modules")
    assert hidden["entrance"] in {"NameError", "AttributeError"}
    assert before["outcome"] == _CHILD_INSTRUCTIONS
    assert hidden["outcome"] == _CHILD_INSTRUCTIONS
    assert before["enabled"] is True
    assert hidden["enabled"] is False
    assert restored["enabled"] is True
    assert "workspace.open" in _names(personal, "tool_names")
    assert "agents.create" not in _names(personal, "tool_names")

    shown = _payload_containing(payloads, "Inspect the creation entrance.")
    concealed = _payload_containing(payloads, "Read the existing child.")
    shown_again = _payload_containing(payloads, "Record the restored entrance.")
    personal_prompt = _payload_containing(payloads, "Record Personal entrances.")
    child_prompt = _payload_containing(payloads, _CHILD_MARKER)
    shown_calls = _calls(shown)
    assert "agents.create" in shown_calls
    assert _calls(concealed) == shown_calls - {"agents.create"}
    assert _catalog(shown_again) == _catalog(shown)
    (hiding,) = _updates(concealed)
    (_, showing) = _updates(shown_again)
    assert list(_blocks(hiding.removeprefix("[Capabilities]\n"))) == ["agents"]
    assert "AgentHandle" in hiding
    assert showing == f"[Capabilities]\n{_catalog(shown)['agents']}"
    personal_calls = _calls(personal_prompt)
    assert "open" in _unsigned_module_tools(personal_prompt, "workspace")
    assert "agents.create" not in personal_calls
    assert "agents.create" in _calls(child_prompt)
