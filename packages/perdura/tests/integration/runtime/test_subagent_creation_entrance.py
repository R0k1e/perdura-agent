"""The operator preference hides the creation entrance and keeps child handles."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from helpers.conversation_runs import converse, personal_context_id
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    STEP_REPORT_FILE_PREFIX,
    configure_local_provider,
    execute_python_turn,
    written_report_return,
    written_report_turn,
)
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.abi.execution.run_phase import RunPhase
from perdura.infra.config.paths import instance_config_path
from perdura.kernel.ablation import AblationLevel
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SDKContextId
from returns.result import Success

pytestmark = pytest.mark.contract_family("public.api")

_RUNTIME_MODE = {"surface_kind": "web-browser"}
_MANAGEMENT = {
    "AgentHandle.send",
    "AgentHandle.result",
    "AgentHandle.cancel",
    "AgentHandle.pause",
    "AgentHandle.resume",
    "AgentHandle.close",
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

catalog = await me.context.capabilities()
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
_CHILD_GOAL = "Return the ready token."
# The rendered binding, as it appears inside a JSON inference payload. The
# parent's own code does not contain this line, so the child's turn stays on
# the child.
_CHILD_MARKER = json.dumps(f'me.goal = "{_CHILD_GOAL}"')[1:-1]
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
# man() writes the page as this Step's output, so the report file belongs to
# the following Step. A returned goal lets Perdura close the workspace, and a
# settings patch requires it to stay open, so the runs we still patch park.
_PARK = execute_python_turn(
    "Recording the report and parking.",
    "import json\n"
    "from pathlib import Path\n"
    f'(Path(me.agentdir) / f"{STEP_REPORT_FILE_PREFIX}{{me.step}}.json")'
    '.write_text(json.dumps(report), encoding="utf-8")\n'
    "await suspend()\n",
)
# The child needs its own sandbox and a model turn, so how long it takes is the
# machine's, not the Step's. Wait for it the documented way: register the wait
# and park, then read the settled result in the Run its readiness wakes. That
# wake is the one admission the turns below reserve for it.
_START = execute_python_turn(
    "Starting one child and waiting for its result.",
    f"""
child = await agents.create({_CHILD_GOAL!r}, returns=str)
child_id = str(child.context_id)
item = await work.create("Read the child result", done_when="the child result was read")
await item.start()
await item.wait(child)
await suspend()
""",
)
_BEFORE = execute_python_turn(
    "Reading the settled child and recording the creation entrance.",
    """
entrance = None
outcome = await child.result()
await item.cancel()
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
outcome = await child.result()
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
_CHILD = execute_python_turn("Returning the requested value.", 'return "ready"')
# Personal declares no return shape, so its report Step ends with a bare return.
_PERSONAL_REPORT = execute_python_turn(
    "Recording the report and returning.",
    written_report_return("report", return_value=None),
)
_PARENT_TURNS = (
    _START,
    _BEFORE,
    _PARK,
    _HIDDEN,
    _PARK,
    _RESTORED,
    written_report_turn(),
    _PERSONAL,
    _PERSONAL_REPORT,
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


def _catalog_body(payload: object) -> str:
    sections = [text for text in _strings(payload) if "[Capabilities]\n" in text]
    assert sections, payload
    # Later turns keep one catalog and then quote earlier code. Read the
    # catalog only, so a hidden entrance is not counted from that quotation.
    body = sections[-1].partition("[Capabilities]\n")[2]
    return re.split(r"\n\[", body, maxsplit=1)[0]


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


def _configure(root: Path, level: AblationLevel) -> None:
    root.mkdir(parents=True, exist_ok=True)
    instance_config_path(root).write_text(
        yaml.safe_dump({"runtime": {"ablation": {"level": level.value}}}),
        encoding="utf-8",
    )


@pytest.mark.anyio
@pytest.mark.parametrize("level", [AblationLevel.FULL, AblationLevel.MINUS_PI], ids=str)
async def test_hiding_the_creation_entrance_keeps_existing_child_management(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: AblationLevel
) -> None:
    store_root = tmp_path / "instance"
    isolated_home = tmp_path / "home"
    isolated_home.mkdir()
    monkeypatch.setenv("HOME", str(isolated_home))
    _configure(store_root, level)
    with GoalRoutedInferenceServer(_PARENT_TURNS) as inference:
        inference.enqueue_for(_CHILD_MARKER, _CHILD)
        await configure_local_provider(store_root, inference.port, monkeypatch)
        async with open_lane_host(store_root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal="Inspect the creation entrance.",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("subagents-entrance-worker"),
            )
            assert isinstance(created, Success), created
            parent_id = str(created.unwrap().context_id)
            # The first Run parks waiting for the child. Its readiness wakes the
            # second Run, which records the report and parks again.
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=parent_id,
                predicate=lambda snapshot: len(snapshot.runs) >= 2
                and snapshot.runs[-1].phase is RunPhase.WAITING,
                what="the Run the child's result wakes to park",
            )
            before = await host.read(
                read_written_json_object,
                ContextId(parent_id),
                context="creation entrance before",
            )
            child_id = str(before["child_id"])
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=child_id,
                predicate=lambda snapshot: snapshot.record.goal_outcome is not None,
                what="the child's goal",
            )
            child = await host.sdk.contexts.completion(SDKContextId(child_id))
            assert isinstance(child, Success), child
            assert child.unwrap().status is ContextGoalStatus.RETURNED
            assert child.unwrap().output == "ready"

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
    assert hidden["outcome"] == "ready"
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
    assert _calls(shown_again) == shown_calls
    personal_calls = _calls(personal_prompt)
    assert "open" in _unsigned_module_tools(personal_prompt, "workspace")
    assert "agents.create" not in personal_calls
    assert "agents.create" in _calls(child_prompt)
