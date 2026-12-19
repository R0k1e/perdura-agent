"""Context memory indexes and recalls use native Context and Run identities."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.host_context_observation import wait_for_context_state, wait_for_run_phase
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_run_step_context,
    read_test_run_steps,
)
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.abi.context import ContextExecutionStatus
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.notice.agent_context import AgentDataPlaneSectionKind
from perdura.contracts.dashboard.steps import (
    DashboardStateSegmentForm,
    DashboardStepFullContextView,
)
from perdura.infra.persistence.context.layout import context_memory_root
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.primitive.identities import ContextId, RunId, StepId
from perdura.sdk import (
    ChannelId,
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    MessageRequest,
)
from perdura.sdk import (
    ContextId as SdkContextId,
)
from returns.result import Success

_WRITE_NOTES = execute_python_turn(
    "Recording what this Context has learned.",
    """deploy = await wiki.write(
    "conversation/deploy-window.md", "insight", "Deploy window rule",
    "# Deploy window rule\\n\\nReleases run Tuesday and Thursday 09:00-11:00 UTC only.",
    description="Use when scheduling any release or migration for this Context",
)
limit = await wiki.write(
    "conversation/api-rate-limit.md", "insight", "Vendor API rate limit",
    "The catalog API allows 40 requests per minute per key.",
    description="Use when calling the vendor catalog API in a loop", tags=["ops"],
)
northwind = await wiki.write(
    "northwind.md", "insight", "Northwind launch", "Launch date 2026-04-14.",
    description="Use when the Requester mentions Northwind",
)
plan = await wiki.write(
    "projects/perdura/notes/plan.md", "insight", "Perdura plan",
    "Ship the index change before the recall change.",
    description="Use when planning perdura work",
)
stale = await wiki.write(
    "notes/quorum-a-stale.md", "insight", "Quorum size old",
    "Quorum size is five nodes.",
    description="Use when sizing a quorum", stale_after="2020-01-01",
)
legacy = await wiki.write(
    "notes/quorum-b-deprecated.md", "insight", "Quorum size legacy",
    "Quorum size is three nodes.",
    description="Use when sizing a quorum", status="deprecated",
)
current = await wiki.write(
    "notes/quorum-c-plain.md", "insight", "Quorum size current",
    "Quorum members vote by majority.",
    description="Use when sizing a quorum",
)""",
)

_REWRITE_AND_SEARCH = execute_python_turn(
    "Rewriting one nested note and searching the notes.",
    """from pathlib import Path

plan_file = Path((me.workspace / 'memory')) / "projects/perdura/notes/plan.md"
plan_file.write_text(
    plan_file.read_text(encoding="utf-8").replace(
        "status: stable",
        "status: stable\\nstale_after: '2020-01-02'",
        1,
    ),
    encoding="utf-8",
)
found = await wiki.search("quorum size", context=me.context, limit=10)
search_paths = [hit["path"] for hit in found]""",
)

# The unique assertion is this Step's own recorded context: the first after a
# rewrite of a nested document, it states changes without the index.
_RETURN_SEARCH = execute_python_turn(
    "Returning the search results.",
    """return {"search_paths": search_paths}""",
)

_QUERY_ANSWERS = execute_python_turn(
    "Answering from the Context memory available to this Run.",
    """return {}""",
)

_INDEX_STEP = 1
_CHANGES_STEP = 2
_NOTE_PATHS = (
    "conversation/api-rate-limit.md",
    "conversation/deploy-window.md",
    "northwind.md",
    "notes/quorum-a-stale.md",
    "notes/quorum-b-deprecated.md",
    "notes/quorum-c-plain.md",
    "projects/perdura/notes/plan.md",
)
_QUORUM_PATHS = (
    "notes/quorum-a-stale.md",
    "notes/quorum-b-deprecated.md",
    "notes/quorum-c-plain.md",
)


@asynccontextmanager
async def _observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[JsonObject]:
    store_root = tmp_path / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    responses = (_WRITE_NOTES, _REWRITE_AND_SEARCH, _RETURN_SEARCH, _QUERY_ANSWERS)
    async with scripted_inference(store_root, monkeypatch, responses):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                result = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="keep notes about the deploy window",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                        ),
                    ),
                    idempotency_key=IdempotencyKey("run:memory-index-context"),
                )
                assert isinstance(result, Success), result
                parent = result.unwrap()
                completed = await wait_for_context_completion(
                    client, SdkContextId(parent.context_id)
                )
                assert isinstance(completed, Success), completed
                assert (
                    context_execution_status(completed.unwrap().state)
                    is ContextExecutionStatus.IDLE
                ), completed
                parent_report = _json_object(
                    completed.unwrap().output, context="memory index Context output"
                )
                context_id = ContextId(parent.context_id)
                parent_run_id = (
                    (await state.services.runtime.snapshot(context_id))
                    .runs[0]
                    .invocation.run_id
                )
                queried = await client.channels.send_message(
                    SdkContextId(context_id),
                    ChannelId(str(operator_channel_id(context_id))),
                    MessageRequest(message="quorum size"),
                    idempotency_key=IdempotencyKey("message:quorum-memory-query"),
                )
                assert isinstance(queried, Success), queried
                query_message_id = str(queried.unwrap().message_id)
                admitted = await wait_for_context_state(
                    state,
                    context_id=context_id,
                    predicate=lambda snapshot: any(
                        run.invocation.communication_origin is not None
                        and str(run.invocation.communication_origin.message_id)
                        == query_message_id
                        for run in snapshot.runs
                    ),
                    what="the quorum query's Conversation Run to be admitted",
                )
                (query_run,) = (
                    run
                    for run in admitted.runs
                    if run.invocation.communication_origin is not None
                    and str(run.invocation.communication_origin.message_id)
                    == query_message_id
                )
                query_run_id = query_run.invocation.run_id
                await wait_for_run_phase(
                    state,
                    context_id=context_id,
                    run_id=query_run_id,
                    phase=RunPhase.SUCCEEDED,
                )

            parent_steps = await read_test_run_steps(
                store_root, context_id, parent_run_id
            )
            query_steps = await read_test_run_steps(
                store_root, context_id, query_run_id
            )
            assert len(query_steps) == 1
            recall_step_ids = []
            for step in query_steps:
                recorded = await read_test_run_step_context(
                    store_root, context_id, query_run_id, step.step_id
                )
                if any(
                    str(item.message.meta.message_id) == query_message_id
                    for item in recorded.mailbox_items or ()
                ):
                    recall_step_ids.append(step.step_id)
            (recall_step_id,) = recall_step_ids
            report = dict(parent_report)
            report.update(
                {
                    "context_id": str(context_id),
                    "parent_run_id": str(parent_run_id),
                    "query_run_id": str(query_run_id),
                    "recall_step_id": str(recall_step_id),
                    "parent_step_ids": [str(step.step_id) for step in parent_steps],
                    "store_root": str(store_root),
                }
            )
            yield report


def _json_object(value: object, *, context: str) -> JsonObject:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise AssertionError(f"{context}: expected a JSON object; got {value!r}")
    return validate_json_object_projection(value, location=context)


async def _context(
    report: JsonObject, run_id: str, step_index: int
) -> DashboardStepFullContextView:
    step_ids = report["parent_step_ids"]
    assert isinstance(step_ids, list)
    step_id = StepId(str(step_ids[step_index]))
    return await read_test_run_step_context(
        Path(str(report["store_root"])),
        ContextId(str(report["context_id"])),
        RunId(run_id),
        step_id,
    )


def _memory_index_of(context: DashboardStepFullContextView) -> str:
    assert context.data_plane_sections is not None
    (section,) = (
        section
        for section in context.data_plane_sections
        if section.kind is AgentDataPlaneSectionKind.MEMORY_INDEX
    )
    return section.body


def _memory_root(report: JsonObject) -> Path:
    return context_memory_root(
        Path(str(report["store_root"])), ContextId(str(report["context_id"]))
    )


def _index_md(report: JsonObject) -> str:
    return (_memory_root(report) / "index.md").read_text(encoding="utf-8")


@pytest.mark.anyio
async def test_written_concepts_are_indexed_and_recalled_with_their_markers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One Run writes seven concepts; the next Step shows the root index as the
    file is, a later rewrite of a nested document does not restate it, and a
    query Run recalls the marked concepts ranked by score alone. What a
    refused write states and how the index and recall rows render are decided
    by the memory store and recall and held by their unit tests."""

    async with _observation(tmp_path, monkeypatch) as report:
        parent_run_id = str(report["parent_run_id"])
        full = await _context(report, parent_run_id, _INDEX_STEP)
        changes = await _context(report, parent_run_id, _CHANGES_STEP)
        recall = await read_test_run_step_context(
            Path(str(report["store_root"])),
            ContextId(str(report["context_id"])),
            RunId(str(report["query_run_id"])),
            StepId(str(report["recall_step_id"])),
        )

        memory_root = _memory_root(report)
        for name in _NOTE_PATHS:
            assert (memory_root / name).is_file(), f"concept {name} was written"

        section = _memory_index_of(full)
        for row in (
            "* [Northwind launch](northwind.md)",
            "* [conversation](conversation/)",
            "* [notes](notes/)",
            "* [projects](projects/)",
        ):
            assert row in section, f"the first Step after a write shows {row}"
        on_disk = _index_md(report)
        assert on_disk.startswith("---\nokf_version: '0.2'\n---\n\n")
        index_body = on_disk.split("---\n", 2)[2].strip()
        assert index_body in section, (
            "the section shows the index body without frontmatter"
        )

        assert full.state_form is DashboardStateSegmentForm.CHANGES
        assert changes.state_form is DashboardStateSegmentForm.CHANGES
        assert changes.data_plane_sections is not None
        assert all(
            section.kind is not AgentDataPlaneSectionKind.MEMORY_INDEX
            for section in changes.data_plane_sections
        ), "a pathlib rewrite of a nested document does not restate the index"
        assert changes.full_context[0] == full.full_context[0]

        assert recall.mailbox_items is not None
        recalled = [hit for item in recall.mailbox_items for hit in item.message.memory]
        hits = {hit.path: hit for hit in recalled}
        assert set(hits) == set(_QUORUM_PATHS)
        assert hits["notes/quorum-a-stale.md"].markers == (
            "stale since 2020-01-01T00:00:00Z",
        ), "a stale concept is recalled with its marker"
        assert hits["notes/quorum-b-deprecated.md"].markers == ("deprecated",)
        assert hits["notes/quorum-c-plain.md"].markers == ()
        assert [hit.path for hit in recalled if hit.path in _QUORUM_PATHS] == list(
            _QUORUM_PATHS
        ), "recall ranks the marked concepts by score alone"
        assert report["search_paths"] == list(_QUORUM_PATHS), (
            "search ranks the marked concepts by score alone"
        )


pytestmark = pytest.mark.contract_family("runtime.memory")
