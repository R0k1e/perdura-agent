"""Context memory indexes and recalls reach the native inference prompt."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.host_context_observation import wait_for_context_state, wait_for_run_phase
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    NATIVE_REPORT_RETURN_MARKER,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.context import ContextExecutionStatus
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.infra.persistence.context.layout import context_memory_root
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import (
    CodeRunOutcome,
    inference_public_id,
)
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.primitive.identities import ContextId, MessageId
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
    "conversation/deploy-window.md", type="insight", title="Deploy window rule",
    content="# Deploy window rule\\n\\nReleases run Tuesday and Thursday 09:00-11:00 UTC only.",
    description="Use when scheduling any release or migration for this Context",
)
limit = await wiki.write(
    "conversation/api-rate-limit.md", type="insight", title="Vendor API rate limit",
    content="The catalog API allows 40 requests per minute per key.",
    description="Use when calling the vendor catalog API in a loop", tags=["ops"],
)
northwind = await wiki.write(
    "northwind.md", type="insight", title="Northwind launch", content="Launch date 2026-04-14.",
    description="Use when the Requester mentions Northwind",
)
plan = await wiki.write(
    "projects/perdura/notes/plan.md", type="insight", title="Perdura plan",
    content="Ship the index change before the recall change.",
    description="Use when planning perdura work",
)
stale = await wiki.write(
    "notes/quorum-a-stale.md", type="insight", title="Quorum size old",
    content="Quorum size is five nodes.",
    description="Use when sizing a quorum", stale_after="2020-01-01",
)
legacy = await wiki.write(
    "notes/quorum-b-deprecated.md", type="insight", title="Quorum size legacy",
    content="Quorum size is three nodes.",
    description="Use when sizing a quorum", status="deprecated",
)
current = await wiki.write(
    "notes/quorum-c-plain.md", type="insight", title="Quorum size current",
    content="Quorum members vote by majority.",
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
found = await wiki.search("quorum size", limit=10)
search_paths = [hit["path"] for hit in found]""",
)

# The inference ends once the scripted model reads this marked result.
_RETURN_SEARCH = execute_python_turn(
    "Returning the search results.",
    f'{{"search_paths": search_paths}}  # {NATIVE_REPORT_RETURN_MARKER}',
)

_QUERY_ANSWERS = execute_python_turn(
    "Answering from the Context memory available to this inference.",
    f"{{}}  # {NATIVE_REPORT_RETURN_MARKER}",
)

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
    async with scripted_inference(store_root, monkeypatch, responses) as inference:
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
                failed = [
                    item.traceback or item.detail
                    for item in completed.unwrap().state.code_runs.settled
                    if item.outcome is not CodeRunOutcome.SUCCEEDED
                ]
                assert not failed, failed
                parent_report = _json_object(
                    completed.unwrap().output, context="memory index Context output"
                )
                context_id = ContextId(parent.context_id)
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
                    predicate=lambda snapshot: bool(
                        snapshot.code_runs.admissions_reading(
                            MessageId(query_message_id)
                        )
                    ),
                    what="the quorum query's inference to be admitted",
                )
                (query,) = admitted.code_runs.admissions_reading(
                    MessageId(query_message_id)
                )
                await wait_for_run_phase(
                    state,
                    context_id=context_id,
                    run_id=str(inference_public_id(query.origin)),
                    phase=RunPhase.SUCCEEDED,
                )

            # The query inference's first request is the first that names the
            # query Message as its input.
            (recall_prompt, *_) = (
                text
                for text in map(_prompt_text, inference.received_payloads)
                if query_message_id in text
            )
            report = dict(parent_report)
            report.update(
                {
                    "context_id": str(context_id),
                    "recall_prompt": recall_prompt,
                    "store_root": str(store_root),
                }
            )
            yield report


def _json_object(value: object, *, context: str) -> JsonObject:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise AssertionError(f"{context}: expected a JSON object; got {value!r}")
    return validate_json_object_projection(value, location=context)


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _prompt_text(payload: object) -> str:
    return "\n".join(_strings(payload))


def _memory_index_of(prompt: str) -> str:
    (_, header, body) = prompt.partition("[Memory Index]\n")
    assert header, "the prompt shows the memory index"
    return re.split(r"\n\[", body, maxsplit=1)[0]


def _recalled(prompt: str) -> list[tuple[str, tuple[str, ...]]]:
    """Each recalled concept's path and markers, in the order the prompt lists them."""

    (_, header, lines) = prompt.partition("\n# memory\n")
    assert header, "the query inference's input carries recalled memory"
    recalled: list[tuple[str, tuple[str, ...]]] = []
    for line in lines.splitlines():
        if not line.startswith("path="):
            break
        described = line.partition(" excerpt=")[0]
        recalled.append(
            (
                line.split(" ", 1)[0].removeprefix("path="),
                tuple(re.findall(r" \[([^\]]+)\]", described)),
            )
        )
    return recalled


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
    """One inference writes seven concepts; the next inference shows the root
    index as the file is, and that query inference recalls the marked concepts
    ranked by score alone. What a refused write states and how the index and
    recall rows render are decided by the memory store and recall and held by
    their unit tests."""

    async with _observation(tmp_path, monkeypatch) as report:
        prompt = str(report["recall_prompt"])

        memory_root = _memory_root(report)
        for name in _NOTE_PATHS:
            assert (memory_root / name).is_file(), f"concept {name} was written"

        section = _memory_index_of(prompt)
        for row in (
            "* [Northwind launch](northwind.md)",
            "* [conversation](conversation/)",
            "* [notes](notes/)",
            "* [projects](projects/)",
        ):
            assert row in section, f"the first inference after a write shows {row}"
        on_disk = _index_md(report)
        assert on_disk.startswith("---\nokf_version: '0.2'\n---\n\n")
        index_body = on_disk.split("---\n", 2)[2].strip()
        assert index_body in section, (
            "the section shows the index body without frontmatter"
        )

        recalled = _recalled(prompt)
        hits = dict(recalled)
        assert set(hits) == set(_QUORUM_PATHS)
        assert hits["notes/quorum-a-stale.md"] == (
            "stale since 2020-01-01T00:00:00Z",
        ), "a stale concept is recalled with its marker"
        assert hits["notes/quorum-b-deprecated.md"] == ("deprecated",)
        assert hits["notes/quorum-c-plain.md"] == ()
        assert [path for path, _ in recalled if path in _QUORUM_PATHS] == list(
            _QUORUM_PATHS
        ), "recall ranks the marked concepts by score alone"
        assert report["search_paths"] == list(_QUORUM_PATHS), (
            "search ranks the marked concepts by score alone"
        )


pytestmark = pytest.mark.contract_family("runtime.memory")
