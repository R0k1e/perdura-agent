"""A Run's first Step holds one opening message and nothing else about its start.

Driven through the public Run boundary and the recorded Dashboard mailbox.
The message lists the workspace once, the mounts once, and the Skills and MCP
servers that are effective for the Run. How each statement renders, bounds and
orders what it lists is decided where the brief is minted and held by the
opening-brief unit tests.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest
from helpers.context_completion import (
    RunOutcome,
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from perdura.abi.json import JsonObject
from perdura.contracts.dashboard.steps import (
    DashboardStepFullContextView,
)
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SDKContextIdentity
from perdura.sdk._generated.models import (
    MCPServerConfig,
    MCPTextValue,
    McpTransport,
    OpaqueSecretRef,
)
from perdura.sdk.errors import RemoteProblemKind
from returns.result import Failure, Success

_MINIMAL_PDF = b"%PDF-1.4\n%%EOF\n"

# Every opening statement that can name a file or count one. A mount may put
# its files in the workspace statement or the mount statement and in no other.
_STATEMENTS_THAT_NAME_FILES = frozenset({"declared-inputs", "workdir", "mounts"})

_REPORT_SKILL_MD = """---
name: report-writer
description: Write the weekly report from the notes in the workspace.
metadata:
  version: 1.0.0
---

# Report Writer

Write the report.
"""

_LISTS_AND_CITES_PROGRAM = execute_python_turn(
    "Listing what the runtime says is effective and citing the opening message.",
    """listed_skills = await skill.list()
listed_servers = await mcp.list()
opening = next(
    item
    for item in me.mailbox[me.step]
    if item.meta["name"] == "run.opening_brief"
)
cited = await work.create(
    "Inspect the workspace listed in the opening message.",
    refs=[opening],
    done_when=["the workspace listed in the opening message was inspected"],
)
await cited.start()
await cited.cancel()
report = {
    "skills": sorted(item["name"] for item in listed_skills),
    "servers": {item["connect_id"]: item["status"] for item in listed_servers},
    "cited": True,
}
"""
    + written_report_return(),
)


async def _execute(
    client: Client,
    store_root: Path,
    task: str,
    *,
    plugins: Sequence[Path] = (),
    mcp_servers: Sequence[MCPServerConfig] = (),
    skill_eager_activation: Sequence[str] = (),
) -> RunOutcome:
    spec = ContextCreateSpec(
        model_id=SCRIPTED_MODEL_ID,
        mcp_servers=tuple(mcp_servers),
        plugins=tuple(plugins),
        skill_eager_activation=tuple(skill_eager_activation),
    )
    result_created = await client.contexts.create(
        ContextCreateRequest(instructions=task, spec=spec),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(result_created, Success), result_created
    result = await wait_for_store_completion(
        store_root, SDKContextIdentity(result_created.unwrap().context_id)
    )
    assert isinstance(result, Success), result
    run = result.unwrap()
    if run.status is not RunOutcomeStatus.RETURNED:
        raise AssertionError(
            f"location=a-task-opens-with-one-message task={task!r} "
            f"status={run.status.value!r} error={run.error!r}"
        )
    return run


async def _first_step(
    store_root: Path, run: RunOutcome
) -> DashboardStepFullContextView:
    steps = await read_test_context_steps(store_root, ContextId(run.context_id))
    return await read_test_context_step_context(
        store_root, ContextId(run.context_id), steps[0].step_id
    )


def _mailbox_names(context: DashboardStepFullContextView) -> list[str]:
    assert context.mailbox_items is not None
    return [str(item.message.meta.name) for item in context.mailbox_items]


def _opening_statements(
    context: DashboardStepFullContextView,
) -> dict[str, JsonObject]:
    assert context.mailbox_items is not None
    items = [
        item
        for item in context.mailbox_items
        if str(item.message.meta.name) == "run.opening_brief"
    ]
    by_contributor: dict[str, JsonObject] = {}
    for item in items:
        statements = item.message.data["statements"]
        assert isinstance(statements, list)
        (statement,) = statements
        assert isinstance(statement, dict)
        contributor_id = str(statement["contributor_id"])
        assert contributor_id not in by_contributor, _mailbox_names(context)
        by_contributor[contributor_id] = statement
    return by_contributor


def _subjects(statement: JsonObject) -> list[str]:
    subjects = statement["subjects"]
    assert isinstance(subjects, list)
    return [str(subject) for subject in subjects]


_HTTP_URL = "https://mcp.example.test/mcp"


def _bearer_server(name: str) -> MCPServerConfig:
    return MCPServerConfig(
        name=name,
        transport=McpTransport.STREAMABLE_HTTP,
        url=_HTTP_URL,
        description="A remote server with a bearer header.",
        headers={"Authorization": MCPTextValue(value="Bearer token-1")},
    )


def _bare_server(name: str) -> MCPServerConfig:
    return MCPServerConfig(
        name=name,
        transport=McpTransport.STREAMABLE_HTTP,
        url=_HTTP_URL,
        description="A remote server with no header.",
    )


def _secret_server(name: str, secret: str) -> MCPServerConfig:
    return MCPServerConfig(
        name=name,
        transport=McpTransport.STREAMABLE_HTTP,
        url=_HTTP_URL,
        description="A remote server whose header comes from a secret.",
        headers={"Authorization": OpaqueSecretRef(name=secret)},
    )


@pytest.mark.anyio
async def test_a_server_whose_secret_is_unbound_is_refused_before_run_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unresolved Context credential cannot enter an admitted MCP binding."""
    store_root = tmp_path / "instance"
    store_root.mkdir()
    async with scripted_inference(store_root, monkeypatch, ()) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                result_created = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="refuse an unbound secret",
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID,
                            mcp_servers=(_secret_server("vault", "UNBOUND_TOKEN"),),
                        ),
                    ),
                    idempotency_key=IdempotencyKey("run:unbound-mcp-secret"),
                )
                result = result_created
                assert isinstance(result, Failure), result
                assert result.failure().code is RemoteProblemKind.VALIDATION
                assert "UNBOUND_TOKEN" in result.failure().message
                assert inference.request_count == 0
            async with httpx.AsyncClient(
                base_url="http://perdura.test",
                transport=transport,
                headers={"Authorization": f"Bearer {http_app_token(app)}"},
            ) as dashboard:
                directory = await dashboard.get("/ui-api/v1/workspaces")
                assert directory.status_code == 200, directory.text
                for item in directory.json()["items"]:
                    runs = await dashboard.get(
                        f"/ui-api/v1/contexts/{item['context_id']}/runs"
                    )
                    assert runs.status_code == 200, runs.text
                    assert runs.json()["items"] == []


_SERVERS = (
    MCPServerConfig(
        name="notes",
        transport=McpTransport.STDIO,
        command="notes-server",
        description="A local notes server.",
    ),
    _bearer_server("crm"),
    _bare_server("billing"),
    _bearer_server("vault-ready"),
    MCPServerConfig(
        name="vault-bare",
        transport=McpTransport.STREAMABLE_HTTP,
        url=_HTTP_URL,
        headers={"Authorization": MCPTextValue(value="secret-2")},
    ),
)


pytestmark = pytest.mark.contract_family("runtime.messaging")
