"""The trajectory of native work holds each model request and each CodeRun.

A native Host runs the work with a scripted provider; the real export command
then reads its store, and the archive is compared with the requests the
provider received and with what the Dashboard shows.
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
from time import time
from zipfile import ZipFile

import anyio
import pytest
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    personal_context_id,
    post_directed_message,
)
from helpers.conversation_state import conversation_of
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import (
    SCRIPTED_PROVIDER_API_KEY,
    ExecutePythonTurn,
    ProviderRefusal,
    code_tool_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.runtime_context import runtime_context
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.run_name import RunNameSource
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.provider import ModelCompletion
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.cli.composition.trajectory import run_trajectory_export
from perdura.infra.config.paths import build_instance_paths
from perdura.infra.persistence.context.layout import (
    context_store_path,
    context_store_root,
    context_workspace_root,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.runtime.execution import code_inference
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.kernel.communication.models import ContextEndpointDescriptor
from perdura.kernel.context.admission import admit_run, resolve_run_configuration
from perdura.kernel.context.current_state import plan_context_state_commit
from perdura.kernel.context.inference_prompt_record import (
    INFERENCE_PROMPT_RECORDED,
    InferencePromptPurpose,
    InferencePromptRecorded,
    prompt_revision,
)
from perdura.kernel.context.messages import RunAdmitted
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.python_value import (
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueSlot,
)
from perdura.kernel.execution.step_decision import PARSER_VERSION
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.definition_publication_names import RUN_ADMITTED
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.commands import RunReturn
from perdura.kernel.run.messages import (
    RUN_STARTED,
    STEP_EXIT_RECORDED,
    STEP_STARTED,
    RunStarted,
    StepExitRecorded,
    StepStarted,
)
from perdura.kernel.run.models import (
    SETTLED_RUN_PHASES,
    RunInvocation,
    RunNameEntry,
    RunNameRecord,
)
from perdura.kernel.run.naming_commands import RUN_NAMED, RunNamed
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.syscall.messages import (
    SYSCALL_REQUESTED,
    SYSCALL_SUCCEEDED,
    SyscallRequested,
    SyscallSucceeded,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from pydantic import BaseModel, JsonValue, TypeAdapter

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("cli.public")]

_NATIVE = "PERDURA_EXPERIMENTAL_ASYNC_RUNTIME"
_STEP_MEMBERS = {
    "canonical/steps.jsonl",
    "canonical/completions.jsonl",
    "canonical/prompts.jsonl",
    "canonical/step_prompts.jsonl",
    "canonical/prompt_definitions.jsonl",
}
_NO_PROMPT = (
    "the prompt of a model request whose prompt_message_id is null was not persisted"
)
type Row = dict[str, object]
_JSON_LIST: TypeAdapter[list[JsonValue]] = TypeAdapter(list[JsonValue])


async def _retry_at_once(root: Path) -> None:
    await set_instance_settings(
        root,
        (
            "--retry",
            json.dumps({"max_attempts": 2, "wait_min": 0.01, "wait_max": 0.01}),
        ),
    )


async def _export(root: Path, context_id: str, output: Path) -> dict[str, bytes]:
    # The export is a synchronous CLI composition that runs its own event loop.
    exit_code = await anyio.to_thread.run_sync(
        functools.partial(
            run_trajectory_export,
            paths=build_instance_paths(repo_root=root.parent, instance_dir=root),
            context_id=context_id,
            output=output,
        )
    )
    assert exit_code == 0
    with ZipFile(output) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _rows(files: dict[str, bytes], member: str) -> list[Row]:
    return [json.loads(line) for line in files[f"canonical/{member}"].splitlines()]


def _object(files: dict[str, bytes], member: str) -> Row:
    return json.loads(files[member])


async def _dashboard_tokens(host: LaneHost, context_id: str) -> tuple[int, int]:
    summary = await host.http.get(f"/ui-api/v1/contexts/{context_id}/summary")
    assert summary.status_code == 200, summary.text
    usage = summary.json()
    return usage["input_tokens"], usage["output_tokens"]


def _items(value: object) -> list[Row]:
    assert isinstance(value, list)
    return value


def _prompts(files: dict[str, bytes]) -> dict[object, Row]:
    """Each recorded prompt by its identity, with its whole conversation."""

    prompts: dict[object, Row] = {}
    for row in _rows(files, "inference_prompts.jsonl"):
        messages = _JSON_LIST.validate_python(row["messages"])
        if row["extends_message_id"] is not None:
            earlier = prompts[row["extends_message_id"]]["messages"]
            messages = [*_JSON_LIST.validate_python(earlier), *messages]
        tools = _JSON_LIST.validate_python(row["tools"])
        assert row["revision"] == prompt_revision(messages, tools)
        prompts[row["message_id"]] = {**row, "messages": messages}
    return prompts


def _said(request: object) -> list[tuple[object, str, object]]:
    """Who said what in one request, as sent to the provider or as recorded."""

    assert isinstance(request, dict)
    return [
        (
            message["role"],
            content
            if isinstance(content := message.get("content") or "", str)
            else "\n".join(str(block.get("text")) for block in content),
            message.get("tool_call_id"),
        )
        for message in request["messages"]
    ]


async def test_every_model_request_is_one_line_and_is_counted_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rejected answer, a retried request, a CodeRun and the final text."""

    monkeypatch.setenv(_NATIVE, "1")
    root = tmp_path / "instance"
    await _retry_at_once(root)
    script = (
        ExecutePythonTurn("Add.", "total = (1 + "),
        503,
        code_tool_turn("Add again.", "print('adding')\ntotal = 1 + 2\ntotal"),
        "Three.",
    )
    async with scripted_inference(root, monkeypatch, script) as inference:
        inference.measures_request_size = True
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            await converse(host, context_id, "Add one and two")
            shown = await _dashboard_tokens(host, context_id)
        received = len(inference.received_payloads)
        sent = sum(
            inference.input_tokens(payload)
            for index, payload in enumerate(inference.received_payloads)
            if index != 1
        )
    files = await _export(root, context_id, tmp_path / "trajectory.zip")

    rejected, coded, ended = _rows(files, "inferences.jsonl")
    assert [row["outcome"] for row in (rejected, coded, ended)] == [
        "rejected",
        "code",
        "ended",
    ]
    assert [row["turn"] for row in (rejected, coded, ended)] == [0, 1, 2]
    assert "SyntaxError" in str(rejected["problem"])
    assert "total = (1 +" in json.dumps(rejected["response"])
    assert [call["code"] for call in _items(coded["calls"])] == ["unavailable", None]
    assert ended["assistant_text"] == "Three."
    assert len({row["inference_id"] for row in (rejected, coded, ended)}) == 1
    assert (
        sum(len(_items(row["calls"])) for row in (rejected, coded, ended)) == received
    )

    (code_run,) = _rows(files, "code_runs.jsonl")
    assert code_run["code_run_id"] == coded["code_run_id"]
    assert code_run["inference_id"] == coded["inference_id"]
    assert code_run["turn"] == 1
    assert code_run["outcome"] == "succeeded"
    assert str(code_run["code"]).endswith("total = 1 + 2\ntotal")
    settlement = code_run["settlement"]
    assert isinstance(settlement, dict)
    assert settlement["value_excerpt"] == "3"
    assert settlement["stdout_tail"] == "adding\n"

    prompts = _prompts(files)
    asked = [prompts[row["prompt_message_id"]] for row in (rejected, coded, ended)]
    # The answered request was sent twice with one prompt.
    assert [_said(prompt) for prompt in asked] == [
        _said(inference.received_payloads[index]) for index in (0, 2, 3)
    ]
    assert "SyntaxError" not in json.dumps(asked[0]["messages"])
    assert "SyntaxError" in json.dumps(asked[1]["messages"])
    assert asked[0]["tools"]
    # A turn's line holds what it adds to the turn before it.
    lines = [
        row
        for row in _rows(files, "inference_prompts.jsonl")
        if row["purpose"] == "reply"
    ]
    assert [row["extends_message_id"] for row in lines] == [
        None,
        rejected["prompt_message_id"],
        coded["prompt_message_id"],
    ]
    assert [len(_items(row["messages"])) for row in lines[1:]] == [2, 2]

    usage = _object(files, "canonical/usage.json")
    assert usage["request_count"] == received
    assert (usage["input_tokens"], usage["output_tokens"]) == (sent, 15)
    assert (usage["input_tokens"], usage["output_tokens"]) == shown
    assert usage["step_count"] == 0
    assert usage["inference_count"] == 1
    assert usage["code_run_count"] == 1
    assert usage["deviation_counts"] == {"rejected_answer": 1, "unavailable": 1}

    manifest = _object(files, "manifest.json")
    assert manifest["schema_version"] == 3
    assert manifest["complete"] is True
    assert manifest["run_manifests"]
    assert _NO_PROMPT not in _items(manifest["known_missing"])
    assert not _STEP_MEMBERS & set(files)
    spoken = [row for row in _rows(files, "chat.jsonl") if row["source"] == "assistant"]
    assert [row["turn"] for row in spoken] == [0, 1, 2]


async def test_a_request_that_failed_names_its_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_NATIVE, "1")
    root = tmp_path / "instance"
    await _retry_at_once(root)
    async with scripted_inference(root, monkeypatch, (503, 503)):
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            await converse(host, context_id, "Add one and two")
    files = await _export(root, context_id, tmp_path / "trajectory.zip")

    (failed,) = _rows(files, "inferences.jsonl")
    assert failed["outcome"] == "failed"
    assert failed["failure"] == "unavailable"
    assert failed["response"] is None
    assert [call["code"] for call in _items(failed["calls"])] == ["unavailable"] * 2
    assert _rows(files, "code_runs.jsonl") == []
    assert _object(files, "canonical/usage.json")["request_count"] == 2


async def test_the_files_and_work_of_a_code_run_name_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_NATIVE, "1")
    root = tmp_path / "instance"
    code = (
        "item = await work.create('Write the note', done_when='it exists')\n"
        "await item.cancel(note='noted')\n"
        "with open('note.txt', 'w') as note:\n"
        "    note.write('kept')"
    )
    script = (code_tool_turn("Write it.", code), "Written.")
    async with scripted_inference(root, monkeypatch, script):
        async with open_lane_host(root) as host:
            context_id = await permitted_workspace_context(host)
            await converse(host, context_id, "Write the note")
    files = await _export(root, context_id, tmp_path / "trajectory.zip")

    (code_run,) = _rows(files, "code_runs.jsonl")
    settlement = code_run["settlement"]
    assert isinstance(settlement, dict)
    assert settlement["traceback"] is None
    assert code_run["outcome"] == "succeeded"
    identity = code_run["code_run_id"]
    written = [row for row in _rows(files, "file_events.jsonl") if row["op"] == "write"]
    assert [(Path(str(row["path"])).name, row["after_text"]) for row in written] == [
        ("note.txt", "kept")
    ]
    assert {row["code_run_id"] for row in written} == {identity}
    assert {row["step_id"] for row in written} == {None}
    assert code_run["workspace_changed"] is True
    owned = {
        row["operation_id"]
        for row in _rows(files, "operations.jsonl")
        if row["code_run_id"] == identity
    }
    assert owned == set(_items(code_run["operation_ids"]))
    assert {row["operation_id"] for row in written} <= owned
    (work_item,) = _rows(files, "work_items.jsonl")
    assert work_item["goal"] == "Write the note"
    assert code_run["work_item_ids"] == [work_item["work_item_id"]]


async def test_a_file_written_from_a_thread_of_code_names_its_code_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_NATIVE, "1")
    root = tmp_path / "instance"
    code = (
        "import asyncio, threading\n"
        "from concurrent.futures import ThreadPoolExecutor\n"
        "def write(name):\n"
        "    with open(name, 'w') as note:\n"
        "        note.write(name)\n"
        "thread = threading.Thread(target=write, args=('thread.txt',))\n"
        "thread.start()\n"
        "thread.join()\n"
        "await asyncio.get_running_loop().run_in_executor(None, write, 'loop.txt')\n"
        "with ThreadPoolExecutor(1) as pool:\n"
        "    pool.submit(write, 'pool.txt').result()"
    )
    script = (code_tool_turn("Write them.", code), "Written.")
    async with scripted_inference(root, monkeypatch, script):
        async with open_lane_host(root) as host:
            context_id = await permitted_workspace_context(host)
            await converse(host, context_id, "Write the notes")
    files = await _export(root, context_id, tmp_path / "trajectory.zip")

    (code_run,) = _rows(files, "code_runs.jsonl")
    assert code_run["outcome"] == "succeeded"
    written = {
        Path(str(row["path"])).name: row["code_run_id"]
        for row in _rows(files, "file_events.jsonl")
        if row["op"] == "write"
    }
    assert written == dict.fromkeys(
        ("thread.txt", "loop.txt", "pool.txt"), code_run["code_run_id"]
    )


def _request_name(row: Row) -> object:
    request = row["request"]
    assert isinstance(request, dict)
    return request["name"]


async def test_each_tool_call_of_a_code_run_is_exported_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_NATIVE, "1")
    root = tmp_path / "instance"
    code = (
        "settings = await workspace.settings.read()\n"
        "await wiki.write('rate.md', 'insight', 'Rate', 'The rate is 7.', "
        "description='The rate.')\n"
        "hits = await wiki.search('rate')\n"
        "len(hits)"
    )
    script = (code_tool_turn("Note it.", code), "Noted.")
    async with scripted_inference(root, monkeypatch, script) as inference:
        async with open_lane_host(root) as host:
            context_id = await permitted_workspace_context(host)
            await converse(host, context_id, "Note the rate")
            shown = await _dashboard_tokens(host, context_id)
        received = len(inference.received_payloads)
    files = await _export(root, context_id, tmp_path / "trajectory.zip")

    (code_run,) = _rows(files, "code_runs.jsonl")
    assert code_run["outcome"] == "succeeded"
    called = [
        row
        for row in _rows(files, "operations.jsonl")
        if row["code_run_id"] == code_run["code_run_id"]
    ]
    identities = [row["operation_id"] for row in called]
    assert len(identities) == len(set(identities))
    assert set(identities) == set(_items(code_run["operation_ids"]))
    # Each call, then the reading of its result.
    assert [_request_name(row) for row in called] == [
        "workspace.settings.read",
        "tool.result",
        "memory.write_entry",
        "tool.result",
        "memory.search_entries",
        "tool.result",
    ]
    usage = _object(files, "canonical/usage.json")
    # The calls spend no model request; each request is counted once.
    assert usage["request_count"] == received == 2
    assert usage["code_run_count"] == usage["inference_count"] == 1
    assert (usage["input_tokens"], usage["output_tokens"]) == shown


async def test_a_code_run_still_running_leaves_the_trajectory_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_NATIVE, "1")
    root = tmp_path / "instance"
    turn = ExecutePythonTurn(
        "Wait.",
        "",
        raw_arguments=json.dumps(
            {
                "code": "import asyncio\nawait asyncio.sleep(3600)",
                "background": True,
            }
        ),
    )
    async with scripted_inference(root, monkeypatch, (turn, "It runs on.")):
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            await converse(host, context_id, "Wait an hour")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: bool(state.code_runs.running),
                what="the background CodeRun to start",
            )
            files = await _export(root, context_id, tmp_path / "trajectory.zip")
            # Reading the Instance leaves the code its live Host runs alone.
            state = host_server_state(host.app).services.runtime.resident_state(
                ContextId(context_id)
            )
            assert state.code_runs.running
            assert not state.code_runs.settled

    (code_run,) = _rows(files, "code_runs.jsonl")
    assert code_run["outcome"] is None
    assert code_run["settlement"] is None
    assert code_run["started_at"] is not None
    assert _object(files, "manifest.json")["complete"] is False


async def test_an_inference_that_ran_full_is_named_by_the_one_that_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_NATIVE, "1")
    root = tmp_path / "instance"
    too_long = ProviderRefusal(
        status=400,
        body={
            "error": {
                "message": "This model's maximum context length is exceeded.",
                "type": "invalid_request_error",
                "code": "context_length_exceeded",
            }
        },
    )
    script = (
        code_tool_turn("Add.", "total = 3\ntotal"),
        too_long,
        "Nothing to tidy.",
        "Three.",
    )
    async with scripted_inference(root, monkeypatch, script) as inference:
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            await converse(host, context_id, "Add one and two")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: len(state.code_runs.turns) == 4,
                what="the work to go on after Maintenance",
            )
    files = await _export(root, context_id, tmp_path / "trajectory.zip")

    (full,) = _rows(files, "context_full.jsonl")
    lines = _rows(files, "inferences.jsonl")
    assert [row["outcome"] for row in lines] == ["code", "failed", "ended", "ended"]
    assert [row["maintenance"] for row in lines] == [False, False, True, False]
    assert full["inference_id"] == lines[1]["inference_id"]
    assert lines[3]["input_message_id"] == full["message_id"]
    prompts = _prompts(files)
    asked = [prompts[row["prompt_message_id"]] for row in lines]
    assert [_said(prompt) for prompt in asked] == [
        _said(payload) for payload in inference.received_payloads
    ]
    assert [prompt["purpose"] for prompt in asked] == [
        "reply",
        "reply",
        "maintenance",
        "reply",
    ]
    assert len({row["inference_id"] for row in asked}) == 3


async def test_a_request_asked_again_after_a_restart_names_its_own_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Host stops before any answer and sends the same turn again."""

    monkeypatch.setenv(_NATIVE, "1")
    root = tmp_path / "instance"
    script = ("Never read.", "In yen.")
    async with scripted_inference(root, monkeypatch, script) as inference:
        inference.hold_first_response()
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            rules = context_workspace_root(root, ContextId(context_id)) / "AGENTS.md"
            rules.parent.mkdir(parents=True, exist_ok=True)
            rules.write_text("Quote every price in kroner.\n", encoding="utf-8")
            await post_directed_message(host, context_id, "What does it cost?")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not inference.received_payloads:
                    await anyio.sleep(0.02)
        inference.release_first_response()
        rules.write_text("Quote every price in yen.\n", encoding="utf-8")
        async with open_lane_host(root) as host:
            await host_server_state(host.app).services.runtime.snapshot(
                ContextId(context_id)
            )
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: bool(state.runs)
                and all(run.phase in SETTLED_RUN_PHASES for run in state.runs),
                what="the request asked again to be answered",
            )
    files = await _export(root, context_id, tmp_path / "trajectory.zip")

    (answered,) = _rows(files, "inferences.jsonl")
    unanswered, again = [
        prompt for prompt in _prompts(files).values() if prompt["purpose"] == "reply"
    ]
    assert (unanswered["inference_id"], unanswered["turn"]) == (
        again["inference_id"],
        again["turn"],
    )
    assert answered["prompt_message_id"] == again["message_id"]
    assert [_said(unanswered), _said(again)] == [
        _said(payload) for payload in inference.received_payloads
    ]
    assert "in kroner" in json.dumps(unanswered["messages"])
    assert "in kroner" not in json.dumps(again["messages"])
    assert "in yen" in json.dumps(again["messages"])


async def test_a_request_recorded_without_its_prompt_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Native work from before Perdura recorded prompts still exports."""

    async def unrecorded(*_args: object, **_request: object) -> None:
        return None

    monkeypatch.setenv(_NATIVE, "1")
    monkeypatch.setattr(code_inference, "record_inference_prompt", unrecorded)
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ("Three.",)):
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            await converse(host, context_id, "Add one and two")
    files = await _export(root, context_id, tmp_path / "trajectory.zip")

    (ended,) = _rows(files, "inferences.jsonl")
    assert ended["prompt_message_id"] is None
    assert _NO_PROMPT in _items(_object(files, "manifest.json")["known_missing"])


async def test_a_secret_masked_in_the_prompt_record_stays_masked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_NATIVE, "1")
    root = tmp_path / "instance"
    script = (code_tool_turn("Add.", "1 + 2"), "Noted.")
    async with scripted_inference(root, monkeypatch, script) as inference:
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            await converse(
                host, context_id, f"The key is {SCRIPTED_PROVIDER_API_KEY} today"
            )
    assert SCRIPTED_PROVIDER_API_KEY in json.dumps(inference.received_payloads)
    files = await _export(root, context_id, tmp_path / "trajectory.zip")

    secret = SCRIPTED_PROVIDER_API_KEY.encode()
    assert secret not in files["canonical/inference_prompts.jsonl"]
    assert (
        b"The key is <secret:agent-input> today"
        in (files["canonical/inference_prompts.jsonl"])
    )
    # What the person wrote is kept once, as the message it was.
    assert {name for name, body in files.items() if secret in body} == {
        "canonical/chat.jsonl"
    }


async def _archived_step_base(
    host: LaneHost, context_id: str
) -> tuple[ContextState, EffectiveMessageDefinitionRegistry]:
    """Commit historical execution facts without running the retired dispatcher."""
    runtime = host_server_state(host.app).services.runtime
    owner_id = ContextId(context_id)
    initial = await runtime.context_snapshot(owner_id)
    assert not initial.runs
    definitions = runtime.contexts.artifacts_for(owner_id).message_definitions
    # The caller exits its Host before this offline append.
    return initial, definitions


async def _seed_archived_step(
    root: Path, initial: ContextState, definitions: EffectiveMessageDefinitionRegistry
) -> None:
    context_id = initial.record.context_id
    assert initial.record.responsible_endpoint_id is not None
    responsible = initial.communication.endpoint(
        initial.record.responsible_endpoint_id
    ).endpoint.descriptor
    assert isinstance(responsible, ContextEndpointDescriptor)
    lineage = ContextLineage(nodes=(initial.record,))
    run_id = RunId("archived-run")
    step_id = StepId("archived-step")
    operation_id = OperationId("archived-model-call")
    at = time()
    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("archived-trajectory-fixture"),
    )

    def fact(name: MessageName, data: BaseModel, key: str, offset: float) -> Message:
        return Message(
            meta=MessageMeta(
                id=MessageId(key), name=name, source=source, at=OccurredAt(at + offset)
            ),
            data=data,
        )

    admitted = admit_run(
        initial,
        RunInvocation(
            context_id=context_id,
            run_id=run_id,
            operation_id=OperationId("archived-admission"),
        ),
        lineage,
        configuration=resolve_run_configuration(
            initial, lineage, defaults=ExecutionSettings(default_model_id="fake-model")
        ),
        responsible=responsible,
        system_recovery_ceiling=3,
    )
    run = admitted.run(run_id)
    run = run.model_copy(
        update={
            "admitted_message_id": MessageId("archived-run-admitted"),
            "admitted_at": OccurredAt(at),
        }
    )
    started = StepProjection(
        context_id=context_id,
        run_id=run_id,
        step_id=step_id,
        seq=StepSeq(0),
        attempt=1,
        started_message_id=MessageId("archived-step-started"),
        started_at=OccurredAt(at + 0.002),
        inbox_message_ids=(),
    )
    returned = FilesystemPythonValueRepository(
        context_store_root(root, context_id)
    ).write(
        3,
        producer=PythonValueProducer(
            kind=PythonValueProducerKind.CONTEXT,
            producer_id=PythonValueProducerId(str(context_id)),
        ),
        slot=PythonValueSlot.CONTEXT_RETURN_VALUE,
        created_at=OccurredAt(at + 0.005),
    )
    output = StepOutput(value=returned)
    execution = StepExecutionRecord(
        canonical_code="return 3",
        runtime_context=runtime_context(
            context_id=context_id, run_id=run_id, step_id=step_id
        ),
        execution_result=output,
        text_output="",
        execution_ms=0,
    )
    terminal = StepTerminal(kind=StepTerminalKind.COMPLETED, output=output, error=None)
    step = started.model_copy(
        update={
            "execution": execution,
            "terminal": terminal,
            "terminal_message_id": MessageId("archived-step-exit"),
            "terminal_at": OccurredAt(at + 0.005),
        }
    )
    request = SyscallRequest(
        name=SyscallName("model.infer"),
        result_authority=MessageAuthority.RUNTIME,
        arguments={
            "driver": {
                "kind": "llm",
                "model_id": "fake-model",
                "description": "Addition",
            },
            "parser_version": PARSER_VERSION,
        },
    )
    result = SyscallResult(
        value=ModelCompletion(
            content="Addition",
            finish_reason="stop",
            usage=UsageMetrics(input_tokens=10, output_tokens=5, total_tokens=15),
        ).model_dump(mode="json")
    )
    operation = NativeOperationRecord(
        host_handle_source_operation_id=None,
        operation_id=operation_id,
        context_id=context_id,
        run_id=run_id,
        origin=StepOperationOrigin(step_id=step_id),
        request=request,
        request_message_id=MessageId("archived-requested"),
        requested_at=OccurredAt(at + 0.003),
        deadline_at=None,
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId("archived-succeeded"),
        terminal_at=OccurredAt(at + 0.004),
        result=result,
    )
    recorded_name = RunNameRecord(
        name="Addition",
        source=RunNameSource.AUTO,
        model_id="fake-model",
        usage=UsageMetrics(input_tokens=3, output_tokens=2, total_tokens=5),
    )
    messages = [{"role": "user", "content": "Name this recorded execution."}]
    prompt = InferencePromptRecorded(
        context_id=context_id,
        run_id=run_id,
        purpose=InferencePromptPurpose.NAMING,
        model_id="fake-model",
        requested_at=OccurredAt(at + 0.006),
        messages=messages,
        tools=[],
        revision=prompt_revision(messages, []),
    )
    facts = (
        fact(RUN_ADMITTED, RunAdmitted(run=run), "archived-run-admitted", 0),
        fact(RUN_STARTED, RunStarted(run_id=run_id), "archived-run-started", 0.001),
        fact(STEP_STARTED, StepStarted(step=started), "archived-step-started", 0.002),
        fact(
            SYSCALL_REQUESTED,
            SyscallRequested(
                operation_id=operation_id,
                context_id=context_id,
                run_id=run_id,
                origin=operation.origin,
                request=request,
                deadline_at=None,
                host_handle_source_operation_id=None,
            ),
            "archived-requested",
            0.003,
        ),
        fact(
            SYSCALL_SUCCEEDED,
            SyscallSucceeded(operation_id=operation_id, result=result),
            "archived-succeeded",
            0.004,
        ),
        fact(
            STEP_EXIT_RECORDED,
            StepExitRecorded(
                context_id=context_id,
                run_id=run_id,
                step_id=step_id,
                attempt=1,
                terminal=terminal,
                execution=execution,
                transition=RunReturn(value=returned),
                phase=RunPhase.SUCCEEDED,
            ),
            "archived-step-exit",
            0.005,
        ),
        fact(INFERENCE_PROMPT_RECORDED, prompt, "archived-naming-prompt", 0.006),
        fact(
            RUN_NAMED,
            RunNamed(context_id=context_id, run_id=run_id, record=recorded_name),
            "archived-named",
            0.007,
        ),
    )
    finished = run.model_copy(
        update={
            "phase": RunPhase.SUCCEEDED,
            "attempt": 1,
            "step_ids": (step_id,),
            "started_at": OccurredAt(at + 0.001),
            "settled_at": OccurredAt(at + 0.005),
            "transition_message_id": MessageId("archived-step-exit"),
            "transitioned_at": OccurredAt(at + 0.005),
        }
    )
    resulting = admitted.with_execution(finished).model_copy(
        update={
            "steps": (step,),
            "conversation": conversation_of((step,)),
            "operations": initial.operations.model_copy(
                update={"operations": (operation,)}
            ),
            "run_names": (RunNameEntry(run_id=run_id, record=recorded_name),),
        }
    )
    owner = ActorStateOwnerId(str(context_id))
    log = await SQLiteMessageLog.open(
        context_store_path(root, context_id),
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=owner,
        existing_only=True,
    )
    try:
        await log.commit_batch(
            command_id=CommandId("archived-trajectory-fixture"),
            command_name=CommandName("trajectory_fixture.archived"),
            command_fingerprint=CommandFingerprint("a" * 64),
            messages=facts,
            next_state=resulting,
            state_plan=plan_context_state_commit(
                initial,
                resulting,
                resulting_position=LogPosition(initial.log_position + len(facts)),
                owner_id=owner,
            ),
        )
    finally:
        await log.close()


async def test_old_steps_and_native_work_are_both_exported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    script = (code_tool_turn("Add again.", "total = 4\ntotal"), "Four.")
    async with scripted_inference(root, monkeypatch, script) as inference:
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            initial, definitions = await _archived_step_base(host, context_id)
        await _seed_archived_step(root, initial, definitions)
        async with open_lane_host(root) as host:
            await converse(host, context_id, "Add one more")
            shown = await _dashboard_tokens(host, context_id)
            state = await host_server_state(host.app).services.runtime.context_snapshot(
                ContextId(context_id)
            )
            assert len(state.steps) == 1
            assert len(state.code_runs.settled) == 1
            assert len(state.run_names) == 1
            archived_name = state.recorded_name(RunId("archived-run"))
            assert archived_name is not None and archived_name.name == "Addition"
        received = len(inference.received_payloads)
    files = await _export(root, context_id, tmp_path / "trajectory.zip")

    assert set(files) >= _STEP_MEMBERS
    (step,) = _rows(files, "steps.jsonl")
    (code_run,) = _rows(files, "code_runs.jsonl")
    assert step["generated_code"] == "return 3"
    assert code_run["code"] == "total = 4\ntotal"
    assert len(_rows(files, "completions.jsonl")) == 1
    inferences = _rows(files, "inferences.jsonl")
    assert len(inferences) == 2
    assert [
        prompt["names_inference_id"]
        for prompt in _prompts(files).values()
        if prompt["purpose"] == "naming"
    ] == [None]
    usage = _object(files, "canonical/usage.json")
    assert received == 2
    assert usage["request_count"] == received + 2
    assert usage["step_count"] == usage["code_run_count"] == 1
    assert (usage["input_tokens"], usage["output_tokens"]) == shown
