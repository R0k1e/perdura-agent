"""The System Capabilities block lists modules, Handles and primitives, and no Skill or MCP server.

Skills and MCP servers are named once, in the Task's opening message, and again
by `skill.list()` and `mcp.list()`. Driven through the public Context boundary and
the prompt the Dashboard records for each Context's first native Inference.

One Host serves the file's three Contexts, each with its own configuration: no Skill or
MCP server, then both, then an admitted Skill on its owned path and a read of the
Instance catalog.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

import pytest
from helpers.context_completion import RunOutcome, wait_for_context_completion
from helpers.http_app import read_test_context_step_context
from helpers.mcp_fixture import running_mcp_fixture
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    return_expression,
)
from helpers.tool_sandbox_lane_support import (
    json_object,
    observed_once,
    scripted_agent_host,
)
from mcp.server.fastmcp import FastMCP
from perdura.abi.context import ContextExecutionStatus
from perdura.abi.json import JsonObject
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.primitive.identities import StepId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk import (
    ContextId as SDKContextId,
)
from perdura.sdk._generated.models import MCPServerConfig, McpTransport
from returns.result import Success

pytestmark = [
    pytest.mark.contract_family("runtime.plugins"),
    pytest.mark.xdist_group("skills-and-mcp-capability-catalog"),
]

_OBSERVATION_KEY = "skills-and-mcp-capability-catalog"

_SKILL_MD = """---
name: report-writer
description: Write the weekly report from the notes in the workspace.
metadata:
  version: 1.0.0
---

# Report Writer

Write the report.
"""

_RETURN_PROGRAM = execute_python_turn(
    "Returning at once.",
    return_expression('{"done": True}'),
)

_OWNED_PROGRAM = execute_python_turn(
    "Use the admitted skill and local catalog.",
    """before = await skill.list()
activated = await skill.activate("report-writer")
deactivated = await skill.deactivate("report-writer")
unavailable_refused = False
try:
    await skill.activate("not-an-admitted-skill")
except Exception:
    unavailable_refused = True
catalog = await workspace.plugins.list()
report = {
    "skill_available": any(row["name"] == "report-writer" for row in before),
    "activated": activated["state"],
    "deactivated": deactivated["state"],
    "unavailable_refused": unavailable_refused,
    "catalog_available": bool(catalog["packages"]),
}
"""
    + return_expression("report"),
)


def _notes_server() -> FastMCP:
    server = FastMCP("notes", stateless_http=True)

    @server.tool()
    def read_note() -> str:
        return "A local note."

    return server


def _skill_source(root: Path, name: str) -> Path:
    source = root / name
    source.mkdir()
    (source / "SKILL.md").write_text(_SKILL_MD, encoding="utf-8")
    return source


async def _execute(
    client: Client,
    task: str,
    *,
    plugins: Sequence[Path],
    servers: Sequence[MCPServerConfig],
) -> RunOutcome:
    result = await client.contexts.create(
        ContextCreateRequest(
            instructions=task,
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=tuple(servers),
                mcp_eager_activation=False,
                plugins=tuple(plugins),
            ),
        ),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(result, Success), result
    completed = await wait_for_context_completion(
        client, SDKContextId(result.unwrap().context_id)
    )
    assert isinstance(completed, Success), completed
    run = completed.unwrap()
    assert context_execution_status(run.state) is ContextExecutionStatus.IDLE, run.error
    return run


async def _first_inference_context(store_root: Path, run: RunOutcome) -> JsonObject:
    """The system text of the Context's first native Inference, as recorded.

    The Dashboard serves the Provider messages the Inference sent before its
    first CodeRun. A top-level `[Capabilities]` row opens with its kind.
    """

    facts = inference_read_facts(run.state)
    assert facts, run.context_id
    code_runs = run.state.code_runs.records_of(facts[0].inference_id)
    assert code_runs, facts[0]
    context = await read_test_context_step_context(
        store_root,
        run.context_id,
        StepId(str(code_runs[0].code_run_id)),
    )
    system = "\n".join(
        message.content
        for message in context.full_context
        if message.role == "system" and isinstance(message.content, str)
    )
    return json_object(
        {
            "system": system,
            "capability_kinds": sorted(
                set(re.findall(r"^(\w+) \S", _capabilities_block(system), re.M))
            ),
        },
        context="first Inference capabilities",
    )


async def _three_runs(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    store_root.mkdir()
    async with (
        running_mcp_fixture(_notes_server()) as notes_url,
        scripted_agent_host(
            store_root=store_root,
            monkeypatch=monkeypatch,
            responses=(_RETURN_PROGRAM, _RETURN_PROGRAM, _OWNED_PROGRAM),
        ) as (client, _inference),
    ):
        without = await _execute(client, "without", plugins=(), servers=())
        observation: JsonObject = {
            "without": await _first_inference_context(store_root, without)
        }
        with_both = await _execute(
            client,
            "with",
            plugins=(_skill_source(root, "with-report-writer"),),
            servers=(
                MCPServerConfig(
                    name="notes",
                    transport=McpTransport.STREAMABLE_HTTP,
                    url=notes_url,
                    description="A local notes server.",
                ),
            ),
        )
        observation["with"] = await _first_inference_context(store_root, with_both)
        owned = await _execute(
            client,
            "owned skill and catalog calls",
            plugins=(_skill_source(root, "owned-report-writer"),),
            servers=(),
        )
        observation["owned_output"] = owned.output
    return observation


async def _observation(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    return await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _three_runs(attempt_root, monkeypatch),
    )


def _first_inference(observation: JsonObject, run: str) -> tuple[str, JsonObject]:
    read = observation[run]
    assert isinstance(read, dict), run
    system = read["system"]
    assert isinstance(system, str), run
    return system, read


def _capabilities_block(system: str) -> str:
    match = re.search(r"\[Capabilities\]\n(.*?)(?:\n\[[A-Za-z ]+\]\n|\Z)", system, re.S)
    assert match is not None, system[:400]
    return match.group(1)


@pytest.mark.anyio
async def test_the_capabilities_block_holds_no_skill_or_mcp_row(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, context = _first_inference(
        await _observation(module_temp_root, monkeypatch), "with"
    )
    block = _capabilities_block(system)

    skill_or_mcp_rows = re.findall(r"^(?:skill|mcp) \S+.*$", block, re.M)
    assert skill_or_mcp_rows == []
    assert re.search(r"^module \S+", block, re.M) is not None

    kinds = context["capability_kinds"]
    assert isinstance(kinds, list)
    assert not {"skill", "mcp"} & set(kinds)


@pytest.mark.anyio
async def test_a_skill_or_mcp_server_does_not_change_the_capabilities_block(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation = await _observation(module_temp_root, monkeypatch)
    with_both, _ = _first_inference(observation, "with")
    without, _ = _first_inference(observation, "without")

    assert _capabilities_block(with_both) == _capabilities_block(without)


@pytest.mark.anyio
async def test_admitted_skill_and_local_catalog_calls_use_the_owned_permission_path(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observation = await _observation(module_temp_root, monkeypatch)

    assert observation["owned_output"] == {
        "skill_available": True,
        "activated": "active",
        "deactivated": "inactive",
        "unavailable_refused": True,
        "catalog_available": True,
    }
