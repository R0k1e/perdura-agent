"""Unique live Agent-run pins that no retained tool traversal already makes.

File write/edit/show returns, a failed show and its correction with the
namespace and effects it keeps, the WorkItem dependency graph, and the
wiki write/search/read/delete vocabulary are Agent-program contracts. Invalid
model output opens the next Step, a completion postamble stays hidden, and a
provider failure terminalizes without a correction turn.

Show mailbox-row cases duplicated ``test_tool_file_lifecycle.py`` (show
success/failure and rendered prompt) without asserting a unique row count.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import RunOutcome, wait_for_context_completion
from helpers.http_app import (
    open_test_http_client,
    read_test_context_state,
    read_test_context_step_context,
    read_test_context_step_detail,
    read_test_context_steps,
)
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.recorded_step import RecordedStep
from helpers.tool_sandbox_lane_support import (
    observed_once,
    read_written_json_object,
)
from perdura.abi.context import ContextExecutionStatus
from perdura.abi.json import JsonObject, JsonValue
from perdura.infra.persistence.context.layout import context_namespace_root
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.kernel.run.failure import RunFailureClaimOrigin
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

_FILE_SUCCESS_CODE = execute_python_turn(
    "Executing the requested step.",
    """from pathlib import Path

tool_file = Path(me.workspace) / "tool-file.txt"
with open(tool_file, "w", encoding="utf-8") as stream:
    written = stream.write("alpha beta\\n")
text = tool_file.read_text(encoding="utf-8")
with open(tool_file, "w", encoding="utf-8") as stream:
    stream.write(text.replace("beta", "gamma"))
# A text source makes show() raise, so a successful show needs a real media
# source: raw bytes with an explicit mime override.
show_result = await show(
    b'\\x89PNG\\r\\n\\x1a\\n\\x00\\x00\\x00\\rIHDR\\x00\\x00\\x00\\x02\\x00\\x00\\x00\\x02\\x08\\x02\\x00\\x00\\x00\\xfd\\xd4\\x9as\\x00\\x00\\x00\\x10IDATx\\x9cc8!\\'\\x07D\\x0c\\x10\\n\\x00\\x1f&\\x04\\x11\\xa2\\x8f"\\xaf\\x00\\x00\\x00\\x00IEND\\xaeB`\\x82',
    mime="image/png",
)
with open(tool_file, "r", encoding="utf-8") as stream:
    final_text = stream.read()
file_report = {
    "written": written,
    "shown_type": show_result["type"],
    "shown_media_type": show_result["media_type"],
    "final_text": final_text,
}
""",
)

_PARTIAL_FAILURE_CODE = execute_python_turn(
    "Executing the requested step.",
    """from pathlib import Path

partial_marker = "retained"
partial_file = Path(me.workspace) / "partial-effect.txt"
missing_file = Path(me.workspace) / "missing-after-effect.txt"
with open(partial_file, "w", encoding="utf-8") as stream:
    stream.write("alpha")
# The sandbox interception layer records this ordinary Python write as a
# completed Operation too, so mutating the file here is a real completed sub-operation
# whose effect the later failure below must not roll back -- the natural
# replacement for what the deleted narrow-edit tool used to prove. That tool
# is not named here: this block is scanned for callable references, and naming
# a deleted one reads as a live reference to it.
with open(partial_file, "w", encoding="utf-8") as stream:
    stream.write("beta")
# A text source makes show() raise, so the succeeding show of this pair
# uses raw media; the failing one stays the missing path this Step is about.
show_result = await show(
    b'\\x89PNG\\r\\n\\x1a\\n\\x00\\x00\\x00\\rIHDR\\x00\\x00\\x00\\x02\\x00\\x00\\x00\\x02\\x08\\x02\\x00\\x00\\x00\\xfd\\xd4\\x9as\\x00\\x00\\x00\\x10IDATx\\x9cc8!\\'\\x07D\\x0c\\x10\\n\\x00\\x1f&\\x04\\x11\\xa2\\x8f"\\xaf\\x00\\x00\\x00\\x00IEND\\xaeB`\\x82',
    mime="image/png",
)
await show(path=str(missing_file))""",
)

_PARTIAL_FAILURE_CORRECTION_CODE = execute_python_turn(
    "Executing the requested step.",
    """with open(partial_file, "r", encoding="utf-8") as stream:
    partial_text = stream.read()
report = {
    "file": file_report,
    "partial": {
        "marker": partial_marker,
        "shown_type": show_result["type"],
        "partial_text": partial_text,
    },
}
"""
    + written_report_return(),
)

# One Run: the file Step shows, so it binds its report and the Run goes on;
# the partial-failure Step fails after its effects, and the correction Step
# that follows reads both and is the one that returns. No Step opens a
# WorkItem or registers a wait, so no prelude precedes them.
_FILE_TOOL_PROGRAMS = (
    _FILE_SUCCESS_CODE,
    _PARTIAL_FAILURE_CODE,
    _PARTIAL_FAILURE_CORRECTION_CODE,
)

# The scripted fixture emits a native execute_python call from
# execute_python_turn(summary, code), so this program carries an intent
# line like every other scripted response in this file.
_INVALID_OUTPUT_CORRECTION_CODE = execute_python_turn(
    "Correcting the previous invalid output.",
    """{"corrected_after_invalid_output": True}  # perdura-test: report returned""",
)

_INVALID_OUTPUT_CODE = execute_python_turn(
    "Invalid Python body.",
    """this is not valid Python""",
)


_MEMORY_LIFECYCLE_CODE = execute_python_turn(
    "Executing the requested step.",
    """from pathlib import Path

memory_root = Path((me.workspace / 'memory')).resolve()
lineage = (await me.capabilities())["lineage"]
own_context = me.get(me.context_id)
foreign_context = type(own_context)(context_id=lineage[-2]["context_id"])

def store_file(name):
    return memory_root / name

entry = await wiki.write(
    "memory/event-runtime-memory.md",
    "insight",
    "Event runtime memory",
    "alpha body",
    description="Use when checking the event runtime memory lifecycle.",
    tags=["runtime", "event"],
)
entry_file = store_file(entry)
initial = await wiki.read("memory/event-runtime-memory.md", context=own_context)
path_read = await wiki.read("memory/event-runtime-memory.md", context=own_context)
diary = await wiki.write(
    "memory/diary/event-runtime.md",
    "diary",
    "Event runtime diary",
    "recorded from the executable Agent lifecycle",
    description="Use when reading the event runtime diary.",
    sources=[{"resource": "memory/event-runtime-memory.md"}],
)
diary_file = store_file(diary)
diary_matches = await wiki.search("Event runtime diary", context=own_context, limit=5)
diary_contents = []
hit_paths = []
for diary_match in diary_matches:
    diary_record = await wiki.read(diary_match)
    diary_contents.append(diary_record["content"])
    hit_paths.append(
        diary_record["path"] == diary_match["path"]
        and diary_record == await wiki.read(diary_match["path"], context=own_context)
    )
diary_hit = {**diary_matches[0], "path": diary_matches[0]["path"]}
original_hit = dict(diary_matches[0])
original_hit_record = await wiki.read(diary_matches[0])
# Owner admission or filesystem policy may refuse before a record is returned.
try:
    await wiki.read(diary_matches[0], context=foreign_context)
    hit_under_the_other_store = {"decision": "returned"}
except OperationFailure:
    hit_under_the_other_store = {
        "decision": "refused",
        "original_record_readable": (
            await wiki.read(diary_matches[0]) == original_hit_record
        ),
        "hit_unchanged": diary_matches[0] == original_hit,
    }
rewritten = entry_file.read_text(encoding="utf-8").replace("alpha body", "beta body", 1)
rewritten = rewritten.replace("- event", "- replayed", 1)
entry_file.write_text(rewritten, encoding="utf-8")
replaced = await wiki.read("memory/event-runtime-memory.md", context=own_context)
matches = await wiki.search("Event runtime memory", context=own_context, type="insight", limit=5)
match_count = len(matches)
doomed = await wiki.write(
    "memory/doomed-target.md",
    "insight",
    "Doomed target",
    "delete through ordinary file I/O on the returned Path",
    description="Use when a concept is deleted through its file.",
)
store_file(doomed).unlink()
try:
    await wiki.read("memory/doomed-target.md", context=own_context)
    read_after_delete = {"decision": "no_failure_raised"}
except OperationOutcomeUnknown as exc:
    read_after_delete = {
        "decision": "verify_before_retry",
        "message": str(exc)[:400],
    }
except OperationFailure as exc:
    read_after_delete = {
        "decision": "safe_to_retry",
        "category": exc.error.category.value,
        "code": exc.error.code,
        "message": str(exc)[:400],
    }
remaining = await wiki.search("Doomed target", context=own_context, limit=5)
search_absent = doomed not in [hit["path"] for hit in remaining]
foreign = memory_root / "memory" / "foreign-window.md"
foreign.write_text(
    "---\\n"
    "type: insight\\n"
    "title: Foreign window\\n"
    "usage_window:\\n"
    "  from: 2026-01-01\\n"
    "  to: 2026-06-30\\n"
    "---\\n"
    "Counted elsewhere.\\n",
    encoding="utf-8",
)
foreign_record = await wiki.read("memory/foreign-window.md", context=own_context)
foreign.unlink()
paging = {}
for label, arguments in (
    ("limit_zero", {"limit": 0}),
    ("offset_negative", {"offset": -1}),
):
    try:
        paging[label] = {
            "decision": "returned",
            "hits": len(await wiki.search("Event runtime", context=own_context, **arguments)),
        }
    except OperationFailure as exc:
        paging[label] = {
            "decision": "refused",
            "category": exc.error.category.value,
            "code": exc.error.code,
        }
unmatched = [str(hit["path"]) for hit in await wiki.search("zygomorphic", context=own_context, limit=5)]
under_the_diary_directory = [
    [hit["path"], hit["excerpt"]]
    for hit in await wiki.search(
        "executable lifecycle", path_prefix="memory/diary/", context=own_context
    )
]
rewritten_diary = await wiki.write(
    diary_file,
    "diary",
    "Event runtime diary",
    "rewritten through the Path a write returned",
    description="Use when reading the event runtime diary.",
)
written_through_its_path = {
    "same_file": rewritten_diary == diary,
    "content": (await wiki.read(diary_file))["content"],
}
files_before_refused_write = sorted(
    path.relative_to(memory_root).as_posix() for path in memory_root.rglob("*.md")
)
try:
    await wiki.write(
        Path(me.agentdir) / "not-a-store" / "note.md",
        "insight",
        "Outside",
        "never written",
        description="Use never.",
    )
    write_outside_a_store = {"decision": "returned"}
except OperationFailure as exc:
    write_outside_a_store = {
        "decision": "refused",
        "category": exc.error.category.value,
        "code": exc.error.code,
        "store_unchanged": files_before_refused_write == sorted(
            path.relative_to(memory_root).as_posix() for path in memory_root.rglob("*.md")
        ),
        "nothing_created": not (Path(me.agentdir) / "not-a-store").exists(),
    }
entry_file.unlink()
report = {
    "initial": initial["content"],
    "path_read": path_read["content"],
    "replaced": replaced["content"],
    "tags": list(replaced["tags"]),
    "match_count": match_count,
    "diary_contents": diary_contents,
    "hit_paths": hit_paths,
    "diary_hit": diary_hit,
    "hit_under_the_other_store": hit_under_the_other_store,
    "read_after_delete": read_after_delete,
    "search_absent": search_absent,
    "usage_window": foreign_record["usage_window"],
    "paging": paging,
    "unmatched": unmatched,
    "under_the_diary_directory": under_the_diary_directory,
    "written_through_its_path": written_through_its_path,
    "write_outside_a_store": write_outside_a_store,
}
"""
    + written_report_return(),
)


async def _run(client: Client, task: str) -> RunOutcome:
    result = await client.contexts.create(
        ContextCreateRequest(
            instructions=task,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(result, Success), result
    result = await wait_for_context_completion(
        client, SdkContextId(result.unwrap().context_id)
    )
    assert isinstance(result, Success)
    return result.unwrap()


def _tool_outcomes(steps: list[RecordedStep]) -> set[tuple[str, str]]:
    """Project the (tool name, status) pairs one Task's Steps recorded."""
    return {(tool.name, tool.outcome) for step in steps for tool in step.tool_calls}


async def _file_tools_observation(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    async with scripted_inference(
        store_root, monkeypatch, _FILE_TOOL_PROGRAMS
    ) as inference:
        async with open_test_http_client(store_root) as client:
            result = await _run(client, "exercise file tools and a partial failure")
            context_id = ContextId(result.context_id)
            report = await read_written_json_object(
                store_root, context_id, context="file tools"
            )
            recorded_request_count = inference.request_count
            steps = await read_test_context_steps(store_root, context_id)
            tool_outcomes: list[JsonValue] = [
                [name, status] for name, status in sorted(_tool_outcomes(steps))
            ]
            observation: JsonObject = {
                "outcome": context_execution_status(result.state).value,
                "error": None if result.error is None else result.error,
                "report": report,
                "tool_outcomes": tool_outcomes,
                "statuses": [step.status for step in steps],
                "requests_before_read": recorded_request_count,
                "requests_after_read": inference.request_count,
            }
    # A succeeded Run's newest generation is its Context's namespace head.
    observation["namespace_heads"] = len(
        [
            path
            for path in context_namespace_root(store_root, context_id).iterdir()
            if not path.name.startswith(".")
        ]
    )
    return observation


async def _file_tools(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    observation = await observed_once(
        module_temp_root,
        "file-tool-outcomes",
        lambda attempt_root: _file_tools_observation(attempt_root, monkeypatch),
    )
    assert observation["outcome"] == ContextExecutionStatus.IDLE.value, observation[
        "error"
    ]
    return observation


@pytest.mark.anyio
@pytest.mark.xdist_group("file-tool-outcomes")
async def test_public_run_records_successful_file_tool_outcomes(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation = await _file_tools(module_temp_root, monkeypatch)
    report = observation["report"]
    assert isinstance(report, dict)
    assert report["file"] == {
        "written": 11,
        "shown_type": "media",
        "shown_media_type": "image/png",
        "final_text": "alpha gamma\n",
    }
    tool_outcomes = observation["tool_outcomes"]
    assert isinstance(tool_outcomes, list)
    assert ["show", "succeeded"] in tool_outcomes
    # Reading what a Run recorded is a read: it drives no further turn.
    assert observation["requests_after_read"] == observation["requests_before_read"]


@pytest.mark.anyio
@pytest.mark.xdist_group("file-tool-outcomes")
async def test_public_run_preserves_namespace_and_effects_after_partial_failure(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation = await _file_tools(module_temp_root, monkeypatch)
    report = observation["report"]
    assert isinstance(report, dict)
    assert report["partial"] == {
        "marker": "retained",
        "shown_type": "media",
        "partial_text": "beta",
    }
    assert observation["namespace_heads"] == 1
    # The file Step completes, the failed show fails its Step, and the
    # correction Step after it completes the Run.
    assert observation["statuses"] == ["succeeded", "failed", "succeeded"]
    tool_outcomes = observation["tool_outcomes"]
    assert isinstance(tool_outcomes, list)
    assert ["show", "succeeded"] in tool_outcomes
    assert ["show", "failed"] in tool_outcomes


@pytest.mark.anyio
async def test_public_run_exercises_the_durable_memory_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, (_MEMORY_LIFECYCLE_CODE,)):
        async with open_test_http_client(store_root) as client:
            memory_success = await _run(client, "exercise durable memory lifecycle")
            context_id = ContextId(memory_success.context_id)

            assert (
                context_execution_status(memory_success.state)
                is ContextExecutionStatus.IDLE
            ), memory_success.error
            memory_state = await read_test_context_state(store_root, context_id)
            memory_runs = [
                memory_state.code_runs.settlement(record.code_run_id)
                for record in memory_state.code_runs.records
            ]
            assert all(
                item is not None and item.outcome is CodeRunOutcome.SUCCEEDED
                for item in memory_runs
            ), [
                None
                if item is None
                else (item.outcome, item.detail, item.exception_type, item.traceback)
                for item in memory_runs
            ]
            memory_output = dict(
                await read_written_json_object(
                    store_root,
                    context_id,
                    context="durable memory lifecycle",
                )
            )
            read_after_delete = memory_output.pop("read_after_delete")
            assert memory_output == {
                "initial": "alpha body",
                "path_read": "alpha body",
                "replaced": "beta body",
                "tags": ["runtime", "replayed"],
                "match_count": 1,
                # Two, ranked. Searching "Event runtime diary" matches the diary
                # on all three terms and the "Event runtime memory" entry on two
                # of them plus its `runtime`/`event` tags, so the second entry is
                # a real if weaker hit. The single-result expectation recorded the
                # matcher that only accepted the whole query as one substring.
                "diary_contents": [
                    "recorded from the executable Agent lifecycle",
                    "alpha body",
                ],
                # Each hit was read as the search returned it, with no Context selector,
                # and is the concept its file holds; the same hit read under
                # another Context is refused rather than looked up.
                "hit_paths": [True, True],
                # The strongest hit states its file, its store and its title.
                # The query matched the title and no body line, so the excerpt
                # is empty rather than a line that does not hold the match.
                "diary_hit": {
                    "path": "memory/diary/event-runtime.md",
                    "context_id": str(context_id),
                    "title": "Event runtime diary",
                    "excerpt": "",
                },
                "hit_under_the_other_store": {
                    "decision": "refused",
                    "original_record_readable": True,
                    "hit_unchanged": True,
                },
                "search_absent": True,
                # The file states calendar dates; a read states the instants.
                "usage_window": {
                    "from": "2026-01-01T00:00:00Z",
                    "to": "2026-06-30T00:00:00Z",
                },
                # Invalid paging is a refused call, so the empty list below can
                # only mean that a valid query matched nothing.
                "paging": {
                    "limit_zero": {
                        "decision": "refused",
                        "category": "external",
                        "code": "kernel_operation_refused",
                    },
                    "offset_negative": {
                        "decision": "refused",
                        "category": "external",
                        "code": "kernel_operation_refused",
                    },
                },
                "unmatched": [],
                # The same Path addresses its concept for a write and, as a
                # directory, bounds a search; a Path in no store writes nothing.
                "under_the_diary_directory": [
                    [
                        "memory/diary/event-runtime.md",
                        "recorded from the executable Agent lifecycle",
                    ]
                ],
                "written_through_its_path": {
                    "same_file": True,
                    "content": "rewritten through the Path a write returned",
                },
                "write_outside_a_store": {
                    "decision": "refused",
                    "category": "external",
                    "code": "kernel_operation_refused",
                    "store_unchanged": True,
                    "nothing_created": True,
                },
            }
            # Reading a deleted concept fails in the Agent's own vocabulary: it
            # is told the path holds nothing, not which file the store looked
            # for. The failure crosses the
            # sandbox boundary as a type the Agent can branch on: a recorded
            # failure proves the effect did not apply, so the Agent takes the
            # retry-safe branch rather than the branch that would have to
            # verify an effect that may already have landed.
            assert isinstance(read_after_delete, dict)
            assert read_after_delete["decision"] == "safe_to_retry"
            assert read_after_delete["category"] == "external"
            assert read_after_delete["code"] == "kernel_operation_refused"
            message = str(read_after_delete["message"])
            assert "memory/doomed-target.md" in message
            assert "wiki.search" in message
            assert ".py" not in message
            assert str(store_root) not in message


@pytest.mark.anyio
async def test_invalid_model_output_opens_next_step_and_infers_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    responses = (
        _INVALID_OUTPUT_CODE,
        _INVALID_OUTPUT_CORRECTION_CODE,
    )
    async with scripted_inference(store_root, monkeypatch, responses) as inference:
        async with open_test_http_client(store_root) as client:
            result = await _run(client, "correct an invalid first model output")
            context_id = ContextId(result.context_id)

            assert (
                context_execution_status(result.state) is ContextExecutionStatus.IDLE
            ), result.error
            assert result.output == {"corrected_after_invalid_output": True}
            assert inference.request_count == 2
            steps = await read_test_context_steps(store_root, context_id)
            assert len(steps) == 2
            assert steps[0].status == "failed"
            assert steps[1].status == "succeeded"
            failed_detail = await read_test_context_step_detail(
                store_root, context_id, steps[0].step_id
            )
            failed_context = await read_test_context_step_context(
                store_root, context_id, steps[0].step_id
            )
            correction_context = await read_test_context_step_context(
                store_root, context_id, steps[1].step_id
            )
            assert failed_detail.code_run.status == "failed"
            # Inference succeeded with an invalid completion; Step Detail exposes the
            # typed parser failure exactly once, through the persisted terminal_error
            # (the query layer no longer recomputes a second, duplicate error string).
            assert failed_detail.code_run.title is None
            assert failed_detail.code is None
            assert failed_detail.error is not None
            assert failed_detail.error.category == "input_validation"
            assert failed_detail.error.location == (
                "LiveAgentStepExecution.run.parse_completion"
            )
            assert failed_context.full_context[-1].role == "user"
            assert correction_context.full_context[-3].role == "assistant"
            assert correction_context.full_context[-3].content == "Invalid Python body."
            assert correction_context.full_context[-2].role == "tool"
            assert correction_context.full_context[-1].role == "user"
            assert correction_context.mailbox_items is not None
            # The correction Step reads what the failed Step did as the replayed
            # call's tool result, not as a Mailbox item.
            assert [
                item.message.meta.name for item in correction_context.mailbox_items
            ] == []
            result_text = correction_context.full_context[-2].content
            assert isinstance(result_text, str)
            assert "outcome: failed" in result_text


@pytest.mark.anyio
async def test_completion_postamble_is_hidden_at_the_public_agent_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    response = execute_python_turn(
        "Greeting sent.",
        """{'greeted': True}  # perdura-test: report returned""",
    )
    async with scripted_inference(store_root, monkeypatch, (response,)) as inference:
        async with open_test_http_client(store_root) as client:
            result = await _run(
                client, "hide completion output after the stop boundary"
            )
            context_id = ContextId(result.context_id)

            assert (
                context_execution_status(result.state) is ContextExecutionStatus.IDLE
            ), result.error
            assert result.output == {"greeted": True}
            assert inference.request_count == 1

            steps = await read_test_context_steps(store_root, context_id)
            detail = await read_test_context_step_detail(
                store_root, context_id, steps[0].step_id
            )
            assert detail.code_run.title == "Greeting sent."
            assert detail.code == "{'greeted': True}  # perdura-test: report returned"


@pytest.mark.anyio
async def test_provider_failure_terminalizes_without_agent_correction_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    responses = (401, _INVALID_OUTPUT_CORRECTION_CODE)
    async with scripted_inference(store_root, monkeypatch, responses) as inference:
        async with open_test_http_client(store_root) as client:
            result = await _run(client, "recover after a provider outage")
            context_id = ContextId(result.context_id)

            assert result.error is not None
            assert result.failure_origin is RunFailureClaimOrigin.SYSTEM_TERMINAL
            assert inference.request_count == 1
            steps = await read_test_context_steps(store_root, context_id)
            assert tuple(step.status for step in steps) == ("failed",)
            failed_detail = await read_test_context_step_detail(
                store_root, context_id, steps[0].step_id
            )
            assert failed_detail.code_run.status == "failed"
            # The provider request itself failed, so no completion was recorded.
            assert failed_detail.code_run.title is None
            assert failed_detail.code is None
            assert failed_detail.error is not None
            assert failed_detail.error.summary == result.error


pytestmark = pytest.mark.contract_family("runtime.events")
