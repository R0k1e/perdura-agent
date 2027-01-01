from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Callable
from contextlib import closing
from functools import partial
from pathlib import Path
from zipfile import ZipFile

import anyio
import pytest
from helpers.context_store import CONTEXT
from helpers.conversation_rows import post
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    CollectInputRequest,
    InputField,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    ExecutionEnvironmentBoundary,
    ExecutionEnvironmentPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.cli.composition import trajectory
from perdura.cli.composition.trajectory_inferences import (
    NativeMessages,
    NativeWork,
    read_native_messages,
)
from perdura.infra.config.paths import build_instance_paths
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.infra.persistence.instance.store_layout import instance_cache_root
from perdura.infra.persistence.message_log.context_row_reads import read_context_rows
from perdura.infra.persistence.message_log.released_upgrade.stored_records import (
    released_owner,
    released_records,
    rewrite_record,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.runtime.context_artifacts import build_context_message_definitions
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.context.rows import CODE_RUN_RECORD
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.run_manifest import RunContextBounds, project_run_manifest
from perdura.kernel.messaging.log_owner import LogOwnerId
from perdura.primitive.identities import ContextId, MessageId, OccurredAt

_RELEASED = (
    Path(__file__).parents[4]
    / "packages/perdura/tests/fixtures/persisted/released_step_work_1"
)


async def _native_messages(store: Path, context_id: ContextId) -> NativeMessages:
    """The bodies of the model requests and CodeRuns the rows name."""

    log = await SQLiteMessageLog.open_read_only(
        store,
        definitions=build_context_message_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=LogOwnerId(str(context_id)),
        validate_history=False,
        owner_database=store,
    )
    try:
        work = read_context_rows(store, context_id, NativeWork.of)
        return await read_native_messages(log, work)
    finally:
        await log.close()


def _exported(
    instance: Path,
    *,
    context_id: ContextId = CONTEXT,
    run_manifests: tuple[trajectory.RecordedRunManifest, ...] = (),
) -> tuple[dict[str, bytes], dict[str, object]]:
    """What the export writes of one Context of this Instance."""

    store = context_store_path(instance, context_id)
    native = anyio.run(_native_messages, store, context_id)
    return read_context_rows(
        store,
        context_id,
        partial(
            trajectory.build_trajectory_files,
            context_id=str(context_id),
            run_manifests=run_manifests,
            native=native,
        ),
    )


def _new_store(instance: Path) -> Path:
    store = context_store_path(instance, CONTEXT)
    store.parent.mkdir(parents=True)
    return store


async def _coded(path: Path, *names: str) -> None:
    """A Context whose code ran under these names."""

    context = await open_lived_context(path)
    try:
        for name in names:
            await context.ends(await context.runs(name))
    finally:
        await context.close()


async def _upgraded(
    tmp_path: Path,
    scenario: str,
    edit: Callable[[sqlite3.Connection], None],
) -> tuple[Path, ContextId]:
    """A store a v0.1.4 Host left, changed by `edit`, after its upgrade."""

    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / scenario / "instance", root)
    (store,) = root.glob("contexts/*/domain.db")
    with closing(sqlite3.connect(store)) as connection, connection:
        owner = released_owner(connection)
        assert owner is not None
        edit(connection)
    await run_message_log_generation_upgrades(
        root, (root / "_instance/db/domain.db", store)
    )
    return root, ContextId(owner.owner_id)


def _exported_released(instance: Path, context_id: ContextId) -> dict[str, bytes]:
    files, _manifest = _exported(instance, context_id=context_id)
    return files


def _rewrite_model_calls(
    connection: sqlite3.Connection, *changes: dict[str, object]
) -> None:
    """Change the recorded model calls, in the order they were made."""

    calls = [
        record
        for record in released_records(connection, "context.operation")
        if record.fields["request"]["name"] == "model.infer"
    ]
    assert len(calls) == len(changes)
    for record, change in zip(calls, changes, strict=True):
        rewrite_record(
            connection, "context.operation", record.key, {**record.fields, **change}
        )


def test_trajectory_export_writes_canonical_members_and_manifest(
    tmp_path: Path,
) -> None:
    store = _new_store(tmp_path)

    async def settled() -> None:
        context = await open_lived_context(store)
        try:
            inference = await context.answers(await context.hears("Summarize."))
            await context.concludes(inference)
        finally:
            await context.close()

    anyio.run(settled)
    output = tmp_path / "result" / "perdura-trajectory.zip"
    files, manifest = _exported(tmp_path)
    trajectory.write_zip_exclusive(output, files)
    with ZipFile(output) as archive:
        names = set(archive.namelist())
        manifest = json.loads(archive.read("manifest.json"))
    assert {
        "manifest.json",
        "canonical/operations.jsonl",
        "canonical/inferences.jsonl",
        "canonical/inference_prompts.jsonl",
        "canonical/context_full.jsonl",
        "canonical/code_runs.jsonl",
        "canonical/work_items.jsonl",
        "canonical/file_events.jsonl",
        "canonical/context_budget_crossings.jsonl",
        "canonical/context.json",
        "canonical/usage.json",
        "canonical/chat.jsonl",
        "canonical/python_value_bodies.jsonl",
    } == names
    assert manifest["context_id"] == str(CONTEXT)
    # The fixture's one Inference settled, so its trajectory is complete.
    assert manifest["complete"] is True
    assert manifest["schema_version"] == 3
    assert {row["path"] for row in manifest["files"]} == names - {"manifest.json"}
    assert files["canonical/python_value_bodies.jsonl"] == b""
    assert "Channel communication projection" in manifest["data_sources"]
    with ZipFile(output) as archive:
        chat_entries = [
            json.loads(line)
            for line in archive.read("canonical/chat.jsonl")
            .decode("utf-8")
            .splitlines()
        ]
    assert [entry["source"] for entry in chat_entries] == [
        "context",
        "channel",
        "assistant",
    ]
    instructions = read_context_rows(
        store, CONTEXT, lambda rows: rows.context.instructions
    )
    assert chat_entries[0]["instructions"] == instructions

    output.write_bytes(b"sentinel")
    with pytest.raises(FileExistsError):
        trajectory.write_zip_exclusive(output, files)
    assert output.read_bytes() == b"sentinel"


_CHAT_APPROVAL_REQUEST_ID = MessageId("chat-approval-request")
_CHAT_APPROVAL_RESPONSE_ID = MessageId("chat-approval-response")
_CHAT_FORM_REQUEST_ID = MessageId("chat-form-request")

_CHAT_APPROVAL = ApprovalRequest(
    intent=InteractionIntent.APPROVAL,
    title="Approve deploy",
    goal_epoch=0,
    permissions=(
        PermissionRequest(
            requirements=(
                PermissionRequirement(
                    object=ExecutionEnvironmentPermissionObject(
                        instance_id=LOCAL_INSTANCE_ID,
                        context_id=CONTEXT,
                        boundary=ExecutionEnvironmentBoundary.SANDBOX,
                        principal_identity="trajectory-sandbox-principal",
                    ),
                    level=PermissionLevel.READ_WRITE,
                ),
            ),
            reason="release window is open",
        ),
    ),
)
_CHAT_FORM = CollectInputRequest(
    intent=InteractionIntent.COLLECT_INPUT,
    title="Release notes",
    body="Describe the release",
    fields=(InputField(key="summary", label="Summary"),),
)


async def _channel_history(path: Path) -> str:
    """A Context whose operator Channel has chat and answered/unanswered requests.

    Oldest to newest: a plain user text message, an assistant text reply, an
    earlier interaction request that is already answered, that request's
    response, and a later interaction request (a form) still awaiting a reply.
    """

    context: LivedContext = await open_lived_context(path)
    try:
        heard = await context.hears("Please summarize this.")
        claim = await context.runs("chat")

        async def says(name: str, content: object, **fields: object) -> None:
            await context.happens(
                POST_MESSAGE,
                post(
                    name,
                    at=context.time,
                    channel_id=operator_channel_id(CONTEXT),
                    content=content,
                    **fields,
                ),
            )

        async def asks(name: str, request: object) -> None:
            await says(
                name,
                InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=CONTEXT,
                    run_id=None,
                    request=request,
                ),
                sender=context_endpoint_id(CONTEXT),
                code_run_id=str(claim.code_run_id),
            )

        await says(
            "msg-assistant-reply",
            TextMessageContent(
                kind=MessageContentKind.TEXT, text="Here is the summary."
            ),
            sender=context_endpoint_id(CONTEXT),
            code_run_id=str(claim.code_run_id),
        )
        await asks(str(_CHAT_APPROVAL_REQUEST_ID), _CHAT_APPROVAL)
        await says(
            str(_CHAT_APPROVAL_RESPONSE_ID),
            InteractionResponseContent(
                kind=MessageContentKind.INTERACTION_RESPONSE,
                response=ApprovalResponse(
                    intent=InteractionIntent.APPROVAL,
                    decision=ApprovalDecision.APPROVE,
                ),
            ),
            reply_to=str(_CHAT_APPROVAL_REQUEST_ID),
        )
        await asks(str(_CHAT_FORM_REQUEST_ID), _CHAT_FORM)
    finally:
        await context.close()
    return str(heard)


def test_trajectory_export_chat_jsonl_covers_chat_and_interaction_in_order(
    tmp_path: Path,
) -> None:
    store = _new_store(tmp_path)
    heard = anyio.run(_channel_history, store)
    files, _manifest = _exported(tmp_path)
    lines = files["canonical/chat.jsonl"].decode("utf-8").splitlines()
    all_entries = [json.loads(line) for line in lines]

    assert len(all_entries) == 6
    assert all_entries[0]["source"] == "context"
    entries = all_entries[1:]
    assert len(entries) == 5
    assert all(entry["source"] == "channel" for entry in entries)
    assert [entry["message_id"] for entry in entries] == [
        heard,
        "msg-assistant-reply",
        str(_CHAT_APPROVAL_REQUEST_ID),
        str(_CHAT_APPROVAL_RESPONSE_ID),
        str(_CHAT_FORM_REQUEST_ID),
    ]
    # Oldest to newest.
    assert [entry["created_at"] for entry in entries] == sorted(
        entry["created_at"] for entry in entries
    )

    user_text, assistant_reply, answered_request, response, awaiting_request = entries
    assert user_text["data"]["kind"] == "text"
    assert user_text["data"]["text"] == "Please summarize this."
    assert user_text["meta"]["sender_is_user"] is True
    assert assistant_reply["data"]["kind"] == "text"
    assert assistant_reply["data"]["text"] == "Here is the summary."
    assert assistant_reply["meta"]["sender_is_user"] is False

    assert answered_request["data"]["kind"] == "interaction_request"
    assert answered_request["data"]["lifecycle"]["state"] == "answered"
    assert response["data"]["kind"] == "interaction_response"
    assert response["meta"]["reply_parent"]["message_id"] == str(
        _CHAT_APPROVAL_REQUEST_ID
    )

    assert awaiting_request["data"]["kind"] == "interaction_request"
    assert awaiting_request["data"]["lifecycle"]["state"] == "awaiting_response"


def test_a_trajectory_shows_where_its_context_could_not_be_compacted(
    tmp_path: Path,
) -> None:
    def crossed(connection: sqlite3.Connection) -> None:
        (lineage,) = released_records(connection, "context.conversation")
        crossing = {
            "step_index": 1,
            "projected_tokens": 9000,
            "context_window": 8000,
        }
        rewrite_record(
            connection,
            "context.conversation",
            lineage.key,
            {**lineage.fields, "context_budget_crossings": [crossing]},
        )

    files = _exported_released(*anyio.run(_upgraded, tmp_path, "three_steps", crossed))

    assert _jsonl_rows(files, "canonical/context_budget_crossings.jsonl") == [
        {"step_index": 1, "projected_tokens": 9000, "context_window": 8000}
    ]


def test_trajectory_export_chat_jsonl_merges_assistant_and_tool_call_when_channel_is_empty(
    tmp_path: Path,
) -> None:
    def unsaid(connection: sqlite3.Connection) -> None:
        connection.execute(
            "DELETE FROM actor_state_record "
            "WHERE partition = 'context.communication_message'"
        )
        connection.execute(
            "DELETE FROM actor_state_partition "
            "WHERE partition = 'context.communication_message'"
        )

    files = _exported_released(*anyio.run(_upgraded, tmp_path, "two_steps", unsaid))
    chat_entries = _jsonl_rows(files, "canonical/chat.jsonl")
    inference_entries = _jsonl_rows(files, "canonical/inferences.jsonl")
    operation_entries = _jsonl_rows(files, "canonical/operations.jsonl")

    assert len(inference_entries) == 2
    assert len(chat_entries) == 1 + len(inference_entries) + len(operation_entries)
    assert chat_entries[0]["source"] == "context"
    assert {entry["source"] for entry in chat_entries[1:]} == {
        "tool_call",
        "assistant",
    }
    assert not any(
        entry["source"] == "tool_call" and entry["request"]["name"] == "model.infer"
        for entry in chat_entries
    )

    assistants = [item for item in chat_entries if item["source"] == "assistant"]
    for assistant_entry, inference in zip(assistants, inference_entries, strict=True):
        assert assistant_entry["assistant_text"] == inference["assistant_text"]
        assert assistant_entry["finish_reason"] == inference["finish_reason"]
        assert assistant_entry["requested_at"] == inference["requested_at"]

    calls = {entry["operation_id"]: entry for entry in operation_entries}
    for entry in chat_entries:
        if entry["source"] == "tool_call":
            assert entry["request"] == calls[entry["operation_id"]]["request"]
            assert entry["result"] == calls[entry["operation_id"]]["result"]


def test_trajectory_export_names_the_execution_that_changed_the_workspace(
    tmp_path: Path,
) -> None:
    store = _new_store(tmp_path)

    async def worked() -> None:
        context = await open_lived_context(store)
        try:
            for index in range(5):
                claim = await context.runs(f"step-{index}")
                if index == 2:
                    call = await context.calls(
                        claim, "file.write", {"path": "workspace/changed.txt"}
                    )
                    await context.returns(call, {"ok": True})
                await context.ends(claim)
        finally:
            await context.close()

    anyio.run(worked)
    files, _manifest = _exported(tmp_path)

    assert {
        row["code_run_id"]: row["workspace_changed"]
        for row in _jsonl_rows(files, "canonical/code_runs.jsonl")
    } == {
        "step-0": False,
        "step-1": False,
        "step-2": True,
        "step-3": False,
        "step-4": False,
    }

    file_events = _jsonl_rows(files, "canonical/file_events.jsonl")
    assert len(file_events) == 1
    assert file_events[0]["code_run_id"] == "step-2"
    assert file_events[0]["path"] == "workspace/changed.txt"


def _jsonl_rows(files: dict[str, bytes], path: str) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in files[path].decode("utf-8").splitlines()
        if line.strip()
    ]


def test_trajectory_export_counts_every_provider_call_of_released_work(
    tmp_path: Path,
) -> None:
    billed = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
    failed = {
        "outcome": "failed",
        "result": None,
        "error": {
            "category": "external",
            "code": "empty_completion",
            "developer": {
                "summary": "Model inference failed after provider reliability processing"
            },
            "agent_sentence": "Model inference failed after provider reliability processing",
            "details": {},
            "usage": billed,
            "prior_attempts": [{"code": "empty_completion", "usage": billed}],
            "provider_called": True,
        },
    }

    def billed_calls(connection: sqlite3.Connection) -> None:
        _rewrite_model_calls(connection, {}, failed)

    files = _exported_released(
        *anyio.run(_upgraded, tmp_path, "two_steps", billed_calls)
    )

    usage = json.loads(files["canonical/usage.json"])
    assert usage["input_tokens"] == 30
    assert usage["output_tokens"] == 15
    assert usage["request_count"] == 3


def test_trajectory_export_context_usage_covers_every_context_inference(
    tmp_path: Path,
) -> None:
    """Every Inference of one Context contributes to the usage and CodeRuns."""

    # Two calls of 10 tokens in; the conversation's one reads 20 here.
    usage_of_conversation = {
        "input_tokens": 20,
        "output_tokens": 4,
        "total_tokens": 24,
    }

    def two_billed(connection: sqlite3.Connection) -> None:
        value = {
            "content": "conversation",
            "finish_reason": "stop",
            "usage": usage_of_conversation,
        }
        _rewrite_model_calls(connection, {"result": {"value": value}}, {})

    instance, context_id = anyio.run(
        _upgraded, tmp_path, "idle_maintenance", two_billed
    )
    files = _exported_released(instance, context_id)

    usage = json.loads(files["canonical/usage.json"])
    assert usage["input_tokens"] == 30
    assert usage["request_count"] == 2
    steps = read_context_rows(
        context_store_path(instance, context_id),
        context_id,
        lambda rows: [str(item.code_run_id) for item in rows.all(CODE_RUN_RECORD)],
    )
    assert len(steps) == 2
    assert [
        row["code_run_id"] for row in _jsonl_rows(files, "canonical/code_runs.jsonl")
    ] == steps


def _recorded_manifest(
    name: str, *, at: float, bounds: RunContextBounds
) -> trajectory.RecordedRunManifest:
    return trajectory.RecordedRunManifest(
        message_id=MessageId(name),
        recorded_at=OccurredAt(at),
        manifest=project_run_manifest(bounds),
    )


_BOUNDS = RunContextBounds(
    observation_window=3, observation_window_ceiling=9, context_window=128_000
)
_WIDER = RunContextBounds(
    observation_window=5, observation_window_ceiling=12, context_window=128_000
)


def test_the_manifest_names_every_set_of_bounds_the_context_ran_under(
    tmp_path: Path,
) -> None:
    store = _new_store(tmp_path)
    anyio.run(_coded, store, "first", "second", "third")
    starts = read_context_rows(
        store,
        CONTEXT,
        lambda rows: sorted(
            float(record.submitted_at) for record in rows.all(CODE_RUN_RECORD)
        ),
    )
    # The first CodeRun starts after the Context was made.
    assert len(starts) == 3
    superseded = _recorded_manifest("superseded", at=0.0, bounds=_BOUNDS)
    first = _recorded_manifest("first", at=starts[0] - 1.0, bounds=_BOUNDS)
    restarted = _recorded_manifest("restarted", at=starts[1] - 1.0, bounds=_WIDER)
    later = _recorded_manifest("later", at=starts[-1] + 1.0, bounds=_BOUNDS)

    _files, manifest = _exported(
        tmp_path, run_manifests=(later, restarted, superseded, first)
    )

    assert manifest["run_manifests"] == [
        {
            "recorded_at": starts[0] - 1.0,
            **project_run_manifest(_BOUNDS).model_dump(mode="json"),
        },
        {
            "recorded_at": starts[1] - 1.0,
            **project_run_manifest(_WIDER).model_dump(mode="json"),
        },
    ]
    assert [entry["observation_window"] for entry in manifest["run_manifests"]] == [
        3,
        5,
    ]


def test_a_context_with_no_recorded_manifest_names_no_configuration(
    tmp_path: Path,
) -> None:
    store = _new_store(tmp_path)
    anyio.run(_coded, store, "only")
    _files, manifest = _exported(tmp_path)

    assert manifest["run_manifests"] == []


def test_a_cache_failure_is_not_reported_as_an_existing_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    instance = tmp_path / "instance"
    store = context_store_path(instance, CONTEXT)
    store.parent.mkdir(parents=True)
    store.write_bytes(b"")
    cache_root = instance_cache_root(instance)
    cache_root.parent.mkdir(parents=True, exist_ok=True)
    cache_root.write_bytes(b"not a directory")
    output = tmp_path / "trajectory.zip"

    result = trajectory.run_trajectory_export(
        paths=build_instance_paths(repo_root=tmp_path, instance_dir=instance),
        context_id=str(CONTEXT),
        output=output,
    )

    assert result == 1
    assert not output.exists()
    error = json.loads(capsys.readouterr().err.splitlines()[-1])
    assert error["error_code"] == "trajectory_export_failed"
