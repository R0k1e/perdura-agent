"""The trajectory of native work holds each model request and each CodeRun.

A native Host runs the work with a scripted provider; the real export command
then reads its store, and the archive is compared with the requests the
provider received and with what the Dashboard shows.
"""

from __future__ import annotations

import functools
import json
import shutil
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from threading import Event
from zipfile import ZipFile

import anyio
import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.instance_settings import set_instance_settings
from helpers.limited_operations import limit_operations
from helpers.queued_inference import (
    SCRIPTED_PROVIDER_API_KEY,
    ExecutePythonTurn,
    ProviderRefusal,
    code_tool_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.app.secret_operations import SecretBindingKey
from perdura.cli.composition.trajectory import run_trajectory_export
from perdura.infra.config.paths import build_instance_paths
from perdura.infra.persistence.context.layout import (
    context_store_root,
    context_workspace_root,
)
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.execution import code_inference
from perdura.infra.runtime.python_value_repository import python_value_id
from perdura.kernel.context.inference_prompt_record import prompt_revision
from perdura.kernel.execution.python_value import (
    PYTHON_VALUE_FORMAT_ID,
    PYTHON_VALUE_FORMAT_REVISION,
    PythonValueChecksum,
    PythonValueEncoding,
    PythonValueManifest,
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueSlot,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    OccurredAt,
    SecretRevision,
)
from pydantic import JsonValue, TypeAdapter

pytestmark = pytest.mark.anyio

_STEP_MEMBERS = {
    "canonical/steps.jsonl",
    "canonical/completions.jsonl",
    "canonical/prompts.jsonl",
    "canonical/step_prompts.jsonl",
    "canonical/prompt_definitions.jsonl",
}
_STEP_HISTORY = (
    Path(__file__).resolve().parents[4]
    / "packages/perdura/tests/fixtures/persisted/released_step_work_1/delegated"
)
# The code and text of the two Steps Personal ran under the released v0.1.4.
_OLD_STEPS = (
    (
        "ws = await workspace.open('Build the tiny tracker app.')\nreturn",
        "Hand the app to a workspace.",
    ),
    ("outcome = await ws.result()\nreturn", "The workspace returned; read it."),
)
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
    root = tmp_path / "instance"
    code = (
        "settings = await workspace.settings.read()\n"
        "await wiki.write('rate.md', type='insight', title='Rate', content='The rate is 7.', "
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
    ], [row["request"] for row in called if _request_name(row) == "file.read"]
    usage = _object(files, "canonical/usage.json")
    # The calls spend no model request; each request is counted once.
    assert usage["request_count"] == received == 2
    assert usage["code_run_count"] == usage["inference_count"] == 1
    assert (usage["input_tokens"], usage["output_tokens"]) == shown


def _hold_the_secret_store(monkeypatch: pytest.MonkeyPatch, release: Event) -> None:
    original = SecretOperationBackend.set

    def held(
        self: SecretOperationBackend,
        command_id: CommandId,
        binding: SecretBindingKey,
        plaintext: str,
    ) -> SecretRevision:
        if binding.name == "held_key":
            release.wait()
        return original(self, command_id, binding, plaintext)

    monkeypatch.setattr(SecretOperationBackend, "set", held)


async def test_a_call_stopped_at_its_limit_is_exported_as_the_code_saw_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    release = Event()
    limit_operations(monkeypatch, {"workspace.secrets.store"})
    _hold_the_secret_store(monkeypatch, release)
    code = (
        "try:\n"
        "    await workspace.secrets.store('held_key', 'value')\n"
        "    raised = None\n"
        "except Exception as failure:\n"
        "    raised = type(failure).__name__\n"
        "raised"
    )
    script = (code_tool_turn("Store it.", code), "Stored.")
    try:
        async with scripted_inference(root, monkeypatch, script):
            async with open_lane_host(root) as host:
                context_id = await personal_context_id(host)
                await converse(host, context_id, "Store the key")
    finally:
        release.set()
    files = await _export(root, context_id, tmp_path / "trajectory.zip")

    (code_run,) = _rows(files, "code_runs.jsonl")
    settlement = code_run["settlement"]
    assert isinstance(settlement, dict)
    assert settlement["value_excerpt"] == "'OperationOutcomeUnknown'"
    (stored,) = (
        row
        for row in _rows(files, "operations.jsonl")
        if _request_name(row) == "workspace.secrets.store"
    )
    assert stored["outcome"] == "outcome_unknown"
    error = stored["error"]
    assert isinstance(error, dict)
    assert (error["category"], error["code"]) == ("timeout", "syscall_ceiling_expired")


async def test_a_code_run_still_running_leaves_the_trajectory_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
                predicate=lambda state: bool(state.running_code),
                what="the background CodeRun to start",
            )
            files = await _export(root, context_id, tmp_path / "trajectory.zip")
            # Reading the Instance leaves the code its live Host runs alone.
            state = await view_context(
                host_server_state(host.app).services.runtime, ContextId(context_id)
            )
            assert state.running_code
            assert not state.code_run_ends

    (code_run,) = _rows(files, "code_runs.jsonl")
    assert code_run["outcome"] is None
    assert code_run["settlement"] is None
    assert code_run["started_at"] is not None
    assert _object(files, "manifest.json")["complete"] is False


async def test_an_inference_that_ran_full_is_named_by_the_one_that_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
                predicate=lambda state: len(state.turns) == 4,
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
    """The Host stops before any answer and asks again after it starts."""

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
            await view_context(
                host_server_state(host.app).services.runtime, ContextId(context_id)
            )
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: bool(state.inferences)
                and state.active_inference is None,
                what="the request asked again to be answered",
            )
    files = await _export(root, context_id, tmp_path / "trajectory.zip")

    stopped, answered = _rows(files, "inferences.jsonl")
    unanswered, again = [
        prompt for prompt in _prompts(files).values() if prompt["purpose"] == "reply"
    ]
    assert unanswered["inference_id"] == again["inference_id"]
    assert stopped["prompt_message_id"] == unanswered["message_id"]
    assert answered["prompt_message_id"] == again["message_id"]
    # The call the stop cut is one nobody measured, and no answer.
    assert (stopped["outcome"], answered["outcome"]) == ("interrupted", "ended")
    assert stopped["calls"] == [{"code": "interrupted", "usage": None}]
    assert [_said(unanswered), _said(again)] == [
        _said(payload) for payload in inference.received_payloads
    ]
    assert "in kroner" in json.dumps(unanswered["messages"])
    # The sent start keeps the old rule; the new one follows it once.
    assert json.dumps(again["messages"]).count("in kroner") == 1
    assert json.dumps(again["messages"]).count("in yen") == 1
    assert "in yen" in json.dumps(again["messages"]).partition("in kroner")[2]


async def test_a_request_recorded_without_its_prompt_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Native work from before Perdura recorded prompts still exports."""

    async def unrecorded(*_args: object, **_request: object) -> None:
        return None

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


def _copy_step_history(root: Path) -> str:
    """A copy of the store v0.1.4 wrote, and its Personal Context."""

    identities = json.loads((_STEP_HISTORY / "identities.json").read_text())
    personal_id = str(identities["personal_id"])
    shutil.copytree(_STEP_HISTORY / "instance", root)
    # The fixture's empty owned directories have no tracked files.
    for owner in (personal_id, *map(str, identities["workspace_ids"])):
        directory = context_store_root(root, ContextId(owner))
        for name in ("workspace", "shared", "resources"):
            (directory / name).mkdir(exist_ok=True)
    return personal_id


def _print_long_output(directory: Path, text: str) -> str:
    """Make the first Step print `text` as v0.1.4 kept it: short, and whole aside."""

    with closing(sqlite3.connect(directory / "domain.db")) as store, store:
        key, payload = store.execute(
            "SELECT record_key, payload_json FROM actor_state_record "
            "WHERE partition = 'context.step' ORDER BY ordinal LIMIT 1"
        ).fetchone()
        step = json.loads(payload)
        producer = PythonValueProducer(
            kind=PythonValueProducerKind.STEP,
            producer_id=PythonValueProducerId(step["step_id"]),
        )
        whole = python_value_id(producer, PythonValueSlot.STEP_TEXT_OUTPUT)
        step["execution"]["text_output"] = {
            "display": f"{text[:1000]}\n{text[-1000:]}",
            "total_characters": len(text),
            "body_ref": {"python_value_id": whole},
        }
        written = json.dumps(step)
        store.execute(
            "UPDATE actor_state_record SET payload_json = ?, payload_sha256 = ? "
            "WHERE partition = 'context.step' AND record_key = ?",
            (written, sha256(written.encode()).hexdigest(), key),
        )
    value = directory / "python-values" / whole
    value.mkdir(parents=True)
    (value / "value-graph.cloudpickle").write_bytes(text.encode())
    manifest = PythonValueManifest(
        format_id=PYTHON_VALUE_FORMAT_ID,
        format_revision=PYTHON_VALUE_FORMAT_REVISION,
        python_value_id=whole,
        encoding=PythonValueEncoding.UTF8_TEXT,
        byte_size=len(text.encode()),
        checksum=PythonValueChecksum(sha256(text.encode()).hexdigest()),
        producer=producer,
        slot=PythonValueSlot.STEP_TEXT_OUTPUT,
        created_at=OccurredAt(1),
    )
    (value / "manifest.json").write_text(manifest.model_dump_json())
    return str(step["step_id"])


@pytest.mark.parametrize("opened", [True, False])
async def test_the_whole_text_an_old_step_printed_is_exported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, opened: bool
) -> None:
    """Also when the Host that upgraded the Instance stopped before the Context."""

    root = tmp_path / "instance"
    personal_id = _copy_step_history(root)
    directory = context_store_root(root, ContextId(personal_id))
    printed = "first line\n" + "retained evidence\n" * 1_700 + "last line\n"
    step_id = _print_long_output(directory, printed)
    released = shutil.copytree(directory, tmp_path / "released")
    async with scripted_inference(root, monkeypatch, ()):
        async with open_lane_host(root) as host:
            await host_server_state(host.app).services.runtime.now(
                ContextId(personal_id)
            )
    if not opened:
        shutil.rmtree(directory)
        shutil.copytree(released, directory)
    before = (directory / "domain.db").read_bytes()
    files = await _export(root, personal_id, tmp_path / "trajectory.zip")

    assert (directory / "domain.db").read_bytes() == before
    long, short = (row["archived"] for row in _rows(files, "code_runs.jsonl"))
    assert isinstance(long, dict)
    assert isinstance(short, dict)
    assert long["code_run_id"] == step_id
    assert len(long["stdout"]) + long["stdout_omitted"] == len(printed)
    bodies = {
        row["python_value_id"]: row["text"]
        for row in _rows(files, "python_value_bodies.jsonl")
    }
    assert bodies[long["stdout_python_value_id"]] == printed
    assert short["stdout_python_value_id"] is None


async def test_old_steps_and_native_work_are_both_exported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Native work on a Personal Context whose old Steps the released v0.1.4 ran."""

    root = tmp_path / "instance"
    personal_id = _copy_step_history(root)
    script = (code_tool_turn("Add again.", "total = 4\ntotal"), "Four.")
    async with scripted_inference(root, monkeypatch, script) as inference:
        async with open_lane_host(root) as host:
            assert await personal_context_id(host) == personal_id
            await converse(host, personal_id, "Add one more")
            shown = await _dashboard_tokens(host, personal_id)
        received = len(inference.received_payloads)
    files = await _export(root, personal_id, tmp_path / "trajectory.zip")

    # The upgrade made each old Step a CodeRun of the Inference its Run
    # became; no Step member is left.
    assert not _STEP_MEMBERS & set(files)
    inferences = _rows(files, "inferences.jsonl")
    code_runs = _rows(files, "code_runs.jsonl")
    old_runs = [row for row in code_runs if row["archived"] is not None]
    assert [row["code"] for row in old_runs] == [code for code, _text in _OLD_STEPS]
    old_turns = [row for row in inferences if row["run_id"] is not None]
    assert [row["code_run_id"] for row in old_turns] == [
        row["code_run_id"] for row in old_runs
    ]
    assert [row["inference_id"] for row in old_turns] == [
        row["inference_id"] for row in old_runs
    ]
    assert {row["outcome"] for row in old_turns} == {"code"}
    assert "workspace.open" in {
        _request_name(row) for row in _rows(files, "operations.jsonl")
    }

    # The native work is one Inference with its CodeRun, beside the old ones.
    coded, ended = (row for row in inferences if row["run_id"] is None)
    assert [row["outcome"] for row in (coded, ended)] == ["code", "ended"]
    assert coded["inference_id"] == ended["inference_id"]
    (code_run,) = (row for row in code_runs if row["archived"] is None)
    assert code_run["code"] == "total = 4\ntotal"
    assert code_run["code_run_id"] == coded["code_run_id"]
    assert code_run["inference_id"] == coded["inference_id"]
    prompts = _prompts(files)
    assert [
        prompts[row["prompt_message_id"]]["inference_id"] for row in (coded, ended)
    ] == [coded["inference_id"]] * 2
    # A naming request of an old Run names no Inference.
    assert all(
        (row["inference_id"], row["names_inference_id"]) == (None, None)
        for row in prompts.values()
        if row["purpose"] == "naming"
    )

    usage = _object(files, "canonical/usage.json")
    assert received == 2
    # The native requests and the two the old Host recorded are counted once.
    assert usage["request_count"] == received + len(_OLD_STEPS)
    assert usage["step_count"] == 0
    assert usage["code_run_count"] == 1 + len(_OLD_STEPS)
    assert usage["inference_count"] == 1 + len(old_turns)
    assert (usage["input_tokens"], usage["output_tokens"]) == shown
