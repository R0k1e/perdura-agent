"""Canonical Context trajectory archive export."""

from __future__ import annotations

import difflib
import functools
import hashlib
import json
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import anyio
from anyio import to_thread
from perdura.abi.context import ContextExecutionStatus
from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.channel import (
    ChannelMessageView,
)
from perdura.app.channel_use_cases import (
    addressable_channel_message_data,
    addressable_channel_message_meta,
    channel_message_view,
)
from perdura.app.config.host_environment_defaults import (
    discover_host_environment_defaults,
)
from perdura.cli.composition.trajectory_inferences import (
    NativeMessages,
    code_run_rows,
    context_full_rows,
    inference_rows,
    operation_code_runs,
    read_native_messages,
    request_deviations,
    work_item_rows,
)
from perdura.cli.protocol_stdout import protocol_stdout
from perdura.infra.config.paths import (
    PerduraPaths,
    current_instance_selection,
    ensure_instance_dir,
)
from perdura.infra.diagnostics.archive import write_zip_exclusive
from perdura.infra.persistence.context.layout import (
    context_store_path,
    context_store_root,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_cache_root,
    instance_message_log_path,
    instance_resources_root,
)
from perdura.infra.persistence.message_log.generation_materialization import (
    materialize_current_message_log,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.plugin.declaration_store import (
    PLUGIN_DECLARATIONS_AREA,
    retained_declaration_keys,
)
from perdura.infra.plugin.external_catalog.manifest_cache import (
    EXTERNAL_CATALOG_AREA,
    MANIFEST_CACHE_KEY,
)
from perdura.infra.plugin.message_definition_package import (
    ResourcePluginPackageReader,
    StoredPluginMessageDeclarationReader,
)
from perdura.infra.plugin.package_archive import CanonicalPluginPackage
from perdura.infra.plugin.package_root_store import (
    PLUGIN_PACKAGES_AREA,
    PluginPackageRootStore,
)
from perdura.infra.plugin.runtime_artifacts import instance_resource_state
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.actor_state_recovery import recover_instance_state
from perdura.infra.runtime.builtin_plugin_packages import (
    builtin_plugin_package_identities,
    canonical_builtin_plugin_packages,
    load_builtin_plugin_message_artifacts,
    open_builtin_plugin_package_snapshot,
    prepare_builtin_plugin_declarations,
)
from perdura.infra.runtime.context_artifacts import build_context_message_artifacts
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.infra.runtime.process_scratch import ProcessScratch, open_process_scratch
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.communication.queries import (
    context_operator_channel,
    messages_for_channel,
)
from perdura.kernel.context.code_run_state import CodeRunRecord
from perdura.kernel.context.current_state import assemble_context_state
from perdura.kernel.context.python_value_retention import text_value_refs
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.python_value import (
    PythonValueCorrupt,
    PythonValueUnavailable,
)
from perdura.kernel.execution.usage import (
    job_spend,
)
from perdura.kernel.instance.definitions import build_instance_message_definitions
from perdura.kernel.instance.run_manifest import (
    RUN_MANIFEST_RECORDED_NAME,
    RunManifestRecorded,
)
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.operation.file_paths import (
    recorded_file_operations,
)
from perdura.kernel.resource.models import ResourceScope
from perdura.kernel.vfs.policy.access_policy import FileOperationDirection
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
)
from pydantic import BaseModel, ConfigDict

TRAJECTORY_SCHEMA_VERSION = 3
_AGENT_PROMPT_SNAPSHOT_KEY = "agent_prompt_snapshot"
_PYTHON_VALUE_BODIES_MEMBER = "canonical/python_value_bodies.jsonl"
_RUN_MANIFEST_PAGE = 200


def _json_line(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n").encode(
        "utf-8"
    )


def _usage_payload(
    state: ContextState,
    request_deviation_counts: Mapping[str, int],
) -> dict[str, object]:
    spend = job_spend(state)
    return {
        **spend.usage.model_dump(mode="json"),
        "request_count": spend.model_calls,
        "unmeasured_request_count": spend.unmeasured_calls,
        "failed_requests": spend.failed.model_dump(mode="json"),
        "step_count": 0,
        "inference_count": len({turn.inference_id for turn in state.code_runs.turns}),
        "code_run_count": len(state.code_runs.records),
        "deviation_counts": dict(request_deviation_counts),
    }


def _jsonl(records: Sequence[object]) -> bytes:
    return b"".join(_json_line(record) for record in records)


def _model_dump(value: object) -> object:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    return value


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _string_object_map(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    mapping: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            return None
        mapping[key] = item
    return mapping


def _without_agent_prompt_snapshot(value: object) -> object:
    mapping = _string_object_map(value)
    if mapping is not None:
        return {
            key: _without_agent_prompt_snapshot(item)
            for key, item in mapping.items()
            if key != _AGENT_PROMPT_SNAPSHOT_KEY
        }
    if isinstance(value, list | tuple):
        return [_without_agent_prompt_snapshot(item) for item in value]
    return value


def _exported_json_object(value: object) -> dict[str, object]:
    mapping = _string_object_map(_without_agent_prompt_snapshot(_model_dump(value)))
    if mapping is None:
        raise ValueError(
            "trajectory export expected a JSON object after removing "
            "agent_prompt_snapshot"
        )
    return mapping


def _code_run_id(record: CodeRunRecord | None) -> str | None:
    return None if record is None else str(record.code_run_id)


def _operation_error(operation: OperationRecord) -> dict[str, object] | None:
    error = operation.error
    if error is None:
        return None
    return {
        "category": error.category.value,
        "code": str(error.code),
        "summary": error.developer.summary,
        "agent_sentence": error.agent_sentence,
    }


def _tagged(mapping: Mapping[str, object], source: str) -> dict[str, object]:
    tagged: dict[str, object] = dict(mapping)
    tagged["source"] = source
    return tagged


def _as_float(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        return float(value)
    return 0.0


def _chat_sort_key(entry: Mapping[str, object]) -> tuple[float, str]:
    timestamp = next(
        (
            entry[key]
            for key in ("requested_at", "created_at", "completed_at")
            if entry.get(key) is not None
        ),
        None,
    )
    tie = entry.get("operation_id") or entry.get("message_id") or ""
    return (_as_float(timestamp), str(tie))


def _operation_record(
    operation: OperationRecord, code_run: CodeRunRecord | None
) -> dict[str, object]:
    return {
        "operation_id": str(operation.operation_id),
        "context_id": str(operation.context_id),
        "step_id": None,
        "code_run_id": str(code_run.code_run_id) if code_run is not None else None,
        "request": _exported_json_object(operation.request),
        "requested_at": float(operation.requested_at),
        "terminal_at": operation.terminal_at,
        "phase": operation.phase.value,
        "outcome": None if operation.outcome is None else operation.outcome.value,
        "result": _model_dump(operation.result),
        "error": _operation_error(operation),
    }


def _merged_chat_entries(
    state: ContextState,
    channel_views: Sequence[ChannelMessageView],
    operations: Sequence[dict[str, object]],
    answers: Sequence[dict[str, object]],
) -> list[dict[str, object]]:
    """The conversation, what the model answered and what its code did."""

    channel_entries = [
        {
            "source": "channel",
            "message_id": str(view.message_id),
            "channel": str(view.channel),
            "created_at": view.created_at,
            "meta": addressable_channel_message_meta(view.meta).model_dump(mode="json"),
            "data": addressable_channel_message_data(view.data).model_dump(mode="json"),
            "attachments": [_model_dump(item) for item in view.attachments],
        }
        for view in channel_views
    ]
    middle: list[dict[str, object]] = [
        *channel_entries,
        *[_tagged(answer, "assistant") for answer in answers],
        *[_tagged(operation, "tool_call") for operation in operations],
    ]
    middle.sort(key=_chat_sort_key)
    return [
        {
            "source": "context",
            "context_id": str(state.record.context_id),
            "instructions": state.record.instructions,
            "title": state.record.title,
        },
        *middle,
    ]


def _file_event(
    operation: OperationRecord,
    path: str,
    direction: FileOperationDirection,
    code_run: CodeRunRecord,
) -> dict[str, object]:
    arguments = operation.request.arguments
    if not isinstance(arguments, dict):
        arguments = {}
    operation_id = str(operation.operation_id)
    event: dict[str, object] = {
        "op": direction.value,
        "path": path,
        "step_id": None,
        "code_run_id": str(code_run.code_run_id),
        "context_id": str(operation.context_id),
        "operation_id": operation_id,
        "before_hash": None,
        "after_hash": None,
        "before_text": None,
        "after_text": None,
        "diff": None,
        "before_size": None,
        "after_size": None,
        "mime": None,
        "capture_status": "complete",
    }
    if direction.value == "read":
        event["before_hash"] = arguments.get("content_hash")
        event["before_size"] = arguments.get("byte_size")
        return event

    before_text = arguments.get("before_text")
    after_text = arguments.get("after_text")
    before_status = arguments.get("before_status")
    after_status = arguments.get("after_status")
    event["before_text"] = before_text if isinstance(before_text, str) else None
    event["after_text"] = after_text if isinstance(after_text, str) else None
    if isinstance(before_text, str):
        event["before_hash"] = _sha256(before_text)
        event["before_size"] = len(before_text.encode("utf-8"))
    if isinstance(after_text, str):
        event["after_hash"] = _sha256(after_text)
        event["after_size"] = len(after_text.encode("utf-8"))
    if isinstance(before_text, str) and isinstance(after_text, str):
        event["diff"] = "\n".join(
            difflib.unified_diff(
                before_text.splitlines(),
                after_text.splitlines(),
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
                lineterm="",
            )
        )
    statuses = {status for status in (before_status, after_status) if status}
    unavailable = sorted(
        status for status in statuses if status not in {"captured", "absent"}
    )
    if unavailable:
        event["capture_status"] = "unavailable_" + "_".join(unavailable)
    return event


class RecordedRunManifest(BaseModel):
    """One instance.run_manifest_recorded fact and when the Host recorded it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    recorded_at: OccurredAt
    manifest: RunManifestRecorded


async def _recorded_run_manifests(
    instance_root: Path,
) -> tuple[RecordedRunManifest, ...]:
    """Every run manifest the Instance recorded, in log order."""

    definitions, _ = compose_effective_message_definition_registry(
        build_instance_message_definitions()
    )
    log = await SQLiteMessageLog.open_read_only(
        instance_message_log_path(instance_root),
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId(str(LOCAL_INSTANCE_ID)),
        validate_history=False,
    )
    recorded: list[RecordedRunManifest] = []
    after = LogPosition(0)
    try:
        while True:
            page = await log.read_by_name(
                RUN_MANIFEST_RECORDED_NAME, after=after, limit=_RUN_MANIFEST_PAGE
            )
            for position, _version, message in page:
                after = position
                recorded.append(
                    RecordedRunManifest(
                        message_id=message.meta.id,
                        recorded_at=message.meta.at,
                        manifest=RunManifestRecorded.model_validate(
                            message.data, from_attributes=True
                        ),
                    )
                )
            if len(page) < _RUN_MANIFEST_PAGE:
                return tuple(recorded)
    finally:
        await log.close()


def _run_manifests_in_effect(
    state: ContextState,
    recorded: Sequence[RecordedRunManifest],
) -> list[dict[str, object]]:
    """The manifests the Context ran under, oldest first.

    A manifest holds from when its Host recorded it until the next one. The
    Context ran under the one holding at its creation and the one holding
    when each of its Inferences started; a manifest recorded after
    the last of them configured nothing it did.
    """

    ordered = sorted(recorded, key=lambda item: float(item.recorded_at))
    instants = [
        float(instant)
        for instant in (
            state.record.creation_occurred_at,
            *(
                turn.requested_at or turn.completed_at
                for turn in state.code_runs.turns
                if turn.turn == 0
            ),
        )
        if instant is not None
    ]
    selected: dict[MessageId, RecordedRunManifest] = {}
    for instant in instants:
        holding = [item for item in ordered if float(item.recorded_at) <= instant]
        if holding:
            selected.setdefault(holding[-1].message_id, holding[-1])
    return [
        {
            "recorded_at": float(item.recorded_at),
            **item.manifest.model_dump(mode="json"),
        }
        for item in ordered
        if item.message_id in selected
    ]


async def _load_context_current_state(
    instance_root: Path,
    context_id: str,
    *,
    package_roots: PluginPackageRootStore,
    builtin_sources: tuple[CanonicalPluginPackage, ...],
    database_path: Path | None = None,
) -> tuple[ContextState, NativeMessages]:
    instance_definitions, _ = compose_effective_message_definition_registry(
        build_instance_message_definitions()
    )
    instance_log = await SQLiteMessageLog.open_read_only(
        instance_message_log_path(instance_root),
        definitions=instance_definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId(str(LOCAL_INSTANCE_ID)),
        validate_history=False,
    )
    try:
        recovered_instance = await recover_instance_state(
            instance_log, host_defaults=discover_host_environment_defaults()
        )
        instance = recovered_instance.state
    finally:
        await instance_log.close()
    reader = ResourcePluginPackageReader(
        state_selector=instance_resource_state,
        store=ContentAddressedResourceStore(instance_resources_root(instance_root)),
        scope=ResourceScope.INSTANCE,
    )
    message_packages = frozenset(
        str(package.manifest.name)
        for package in builtin_sources
        if package.manifest.definitions
    )
    await to_thread.run_sync(
        functools.partial(
            prepare_builtin_plugin_declarations,
            package_roots,
            builtin_sources,
            names=message_packages,
        )
    )
    with open_builtin_plugin_package_snapshot(
        package_roots, builtin_sources, names=message_packages
    ) as builtin_packages:
        builtin = load_builtin_plugin_message_artifacts(
            builtin_packages, scope=MessageScope.CONTEXT
        )
        artifacts = build_context_message_artifacts(
            instance_state=lambda: instance,
            instance_package_reader=reader,
            message_declarations=StoredPluginMessageDeclarationReader(package_roots),
            builtin_package_identities=builtin_plugin_package_identities(
                builtin_sources
            ),
            builtin_definitions=builtin.definitions,
            builtin_presentations=builtin.presentations,
        )
        owner_database = context_store_path(instance_root, ContextId(context_id))
        log = await SQLiteMessageLog.open_read_only(
            database_path or owner_database,
            definitions=artifacts.message_definitions,
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId(context_id),
            validate_history=False,
            owner_database=owner_database,
        )
        try:
            # The export reads the whole history, so it loads it explicitly.
            state = assemble_context_state(await log.read_complete_state())
            current = await artifacts.publication_loader.load_current(state)
            artifacts.publication_installer.install_current(
                definitions=current.definitions, presentations=current.presentations
            )
            await log.validate_typed_history()
            return state, await read_native_messages(log, state)
        finally:
            await log.close()


def _context_budget_crossings(state: ContextState) -> list[dict[str, object]]:
    """Each prompt of a released build's Step that crossed its context budget."""

    seqs = {str(record.code_run_id): record.seq for record in state.code_runs.records}
    return [
        {"step_index": seqs[item.code_run_id], **item.context_budget.model_dump()}
        for item in state.archived_code_runs
        if item.context_budget is not None
    ]


def _recorded_files(state: ContextState) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    for record in state.code_runs.records:
        if record.claim_id is None:
            continue
        for operation, path, direction in recorded_file_operations(
            state.operations.of_code_run(record.claim_id)
        ):
            if direction is not None:
                events.append(_file_event(operation, path, direction, record))
    return events


def _channel_messages_oldest_first(state: ContextState) -> list[ChannelMessageView]:
    """Project the Context's operator Channel history, oldest message first.

    Composed exactly as the real caller `ChannelUseCases._message_page` composes
    it: page every `communication.message_posted` Message on the Channel with
    `messages_for_channel` (newest-first, until `has_more` is false), then
    project each with `channel_message_view` using the same state slices and
    reply-count resolution. A Context with no operator Channel yet projects no
    messages, not a missing member.
    """

    channel = context_operator_channel(state.communication, state.record.context_id)
    if channel is None:
        return []
    channel_id = channel.definition.channel_id
    newest_first: list[PostedCommunicationMessage] = []
    cursor: MessageId | None = None
    while True:
        page = messages_for_channel(
            state.communication,
            channel_id,
            limit=200,
            before_message_id=cursor,
        )
        newest_first.extend(page.messages)
        if not page.has_more:
            break
        cursor = page.next_before_message_id
    return [
        channel_message_view(message, state=state) for message in reversed(newest_first)
    ]


def _python_value_bodies_member(
    state: ContextState,
    context_root: Path | None,
) -> bytes:
    """Each long text body the Context indexed, once."""

    if context_root is None:
        return b""
    repository = FilesystemPythonValueRepository(context_root)
    rows: list[dict[str, object]] = []
    for reference in sorted(
        text_value_refs(state),
        key=lambda item: str(item.python_value_id),
    ):
        try:
            text = repository.read_text(reference)
        except (PythonValueCorrupt, PythonValueUnavailable):
            continue
        rows.append(
            {
                "python_value_id": str(reference.python_value_id),
                "text": text,
            }
        )
    return _jsonl(rows)


def _is_complete(state: ContextState) -> bool:
    """Whether nothing this Context started still runs, waits or is paused."""

    return not state.code_runs.pending and context_execution_status(state) in {
        ContextExecutionStatus.IDLE,
        ContextExecutionStatus.FAILED,
    }


def build_trajectory_files(
    *,
    state: ContextState,
    context_id: str,
    context_root: Path | None = None,
    run_manifests: Sequence[RecordedRunManifest] = (),
    native: NativeMessages | None = None,
) -> tuple[dict[str, bytes], dict[str, object]]:
    """Build canonical trajectory members from one recovered Context snapshot.

    `native` holds the bodies of the model requests and CodeRuns the snapshot
    names; a Context without either needs none.
    """
    if state.record.context_id != context_id:
        raise ValueError("Trajectory Context identity differs from the recovered store")
    operations = list(state.operations.operations)
    operations.sort(
        key=lambda operation: (
            float(operation.requested_at),
            str(operation.operation_id),
        )
    )
    recorded_file_events = _recorded_files(state)
    native = native or NativeMessages()
    inferences = inference_rows(state, native)
    code_runs = code_run_rows(
        state,
        native,
        {
            str(event["code_run_id"])
            for event in recorded_file_events
            if event["op"] != "read"
        },
    )
    usage = _usage_payload(
        state,
        request_deviations(state, native),
    )
    committed_by: Mapping[OperationId, CodeRunRecord] = operation_code_runs(state)
    exported_operations = [
        _operation_record(operation, committed_by.get(operation.operation_id))
        for operation in operations
    ]
    context_projection = {
        "context_id": context_id,
        "instructions": state.record.instructions,
        "title": state.record.title,
        "lifecycle": state.record.lifecycle.value,
        "paused": state.record.paused,
        "log_position": int(state.log_position),
    }
    files: dict[str, bytes] = {
        "canonical/operations.jsonl": _jsonl(exported_operations),
        "canonical/inferences.jsonl": _jsonl(inferences),
        "canonical/inference_prompts.jsonl": _jsonl(native.prompts),
        "canonical/context_full.jsonl": _jsonl(context_full_rows(native)),
        "canonical/code_runs.jsonl": _jsonl(code_runs),
        "canonical/work_items.jsonl": _jsonl(work_item_rows(state)),
        "canonical/file_events.jsonl": _jsonl(recorded_file_events),
        "canonical/context_budget_crossings.jsonl": _jsonl(
            _context_budget_crossings(state)
        ),
        "canonical/context.json": _json_line(context_projection),
        "canonical/usage.json": _json_line(usage),
        "canonical/chat.jsonl": _jsonl(
            _merged_chat_entries(
                state,
                _channel_messages_oldest_first(state),
                exported_operations,
                inferences,
            )
        ),
        _PYTHON_VALUE_BODIES_MEMBER: _python_value_bodies_member(state, context_root),
    }
    now = datetime.now(UTC).isoformat()
    manifest: dict[str, object] = {
        "format": "perdura.context-trajectory",
        "schema_version": TRAJECTORY_SCHEMA_VERSION,
        "context_id": context_id,
        "model": None,
        "provider": None,
        "harness": os.environ.get("PERDURA_HARNESS"),
        "image": os.environ.get("PERDURA_IMAGE"),
        "perdura_revision": os.environ.get("PERDURA_REVISION"),
        "exported_at": now,
        "lifecycle": state.record.lifecycle.value,
        "complete": _is_complete(state),
        "redacted": False,
        "run_manifests": _run_manifests_in_effect(state, run_manifests),
        "data_sources": [
            "Context current state",
            "OperationRecord",
            "Inference model requests (canonical/inferences.jsonl, "
            "canonical/context_full.jsonl)",
            "Inference prompts as sent, configured secrets masked "
            "(canonical/inference_prompts.jsonl)",
            "CodeRun submissions and settlements (canonical/code_runs.jsonl)",
            "WorkItems and their result versions (canonical/work_items.jsonl)",
            "StepExecutionRecord",
            "AgentPromptSnapshot (canonical/step_prompts.jsonl, "
            "canonical/prompt_definitions.jsonl)",
            "Python value store (canonical/python_value_bodies.jsonl)",
            "Context usage projection",
            "Channel communication projection",
            "Instance run manifests (instance.run_manifest_recorded)",
            "Conversation context budget crossings (canonical/context_budget_crossings.jsonl)",
        ],
        "known_missing": [
            "provider HTTP envelopes and stream chunks were not persisted by Perdura",
            "provider/model identity is null when absent from persisted OperationRecord data",
            "retry attempt envelopes are not present in the current persisted OperationRecord schema",
            "MIME is unavailable for persisted file operations",
            *(
                (
                    "the section versions of the prompt an Inference rendered "
                    "were not persisted",
                )
                if inferences
                else ()
            ),
            *(
                (
                    "the prompt of a model request whose prompt_message_id is null "
                    "was not persisted",
                )
                if any(row["prompt_message_id"] is None for row in inferences)
                else ()
            ),
        ],
        "files": [
            {
                "path": path,
                "byte_size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
                "record_count": content.count(b"\n") if path.endswith("jsonl") else 1,
            }
            for path, content in sorted(files.items())
        ],
    }
    files["manifest.json"] = _json_line(manifest)
    return files, manifest


def _default_output_path() -> Path:
    return Path("perdura-trajectory.zip")


def _emit_error(payload: dict[str, object]) -> None:
    print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)


def _export_failed(context_id: str, output: Path, error: Exception) -> int:
    _emit_error(
        {
            "context_id": context_id,
            "output": str(output),
            "error_code": "trajectory_export_failed",
            "reason": str(error),
        }
    )
    return 1


def _export_current_files(
    message_log_path: Path,
    *,
    scratch: ProcessScratch,
    package_roots: PluginPackageRootStore,
    builtin_sources: tuple[CanonicalPluginPackage, ...],
    instance_dir: Path,
    context_id: str,
    context_root: Path,
) -> dict[str, bytes]:
    lease = materialize_current_message_log(message_log_path, scratch=scratch)
    try:
        with lease.acquire() as current_log_path:
            state, native = anyio.run(
                functools.partial(
                    _load_context_current_state,
                    instance_dir,
                    context_id,
                    database_path=current_log_path,
                    package_roots=package_roots,
                    builtin_sources=builtin_sources,
                )
            )
            run_manifests = anyio.run(_recorded_run_manifests, instance_dir)
            files, _manifest = build_trajectory_files(
                state=state,
                context_id=context_id,
                context_root=context_root,
                run_manifests=run_manifests,
                native=native,
            )
            return files
    finally:
        lease.retire()


def run_trajectory_export(
    *,
    paths: PerduraPaths,
    context_id: str,
    output: Path | None,
) -> int:
    selected_paths = ensure_instance_dir(paths)
    resolved_output = output or _default_output_path()
    context_root = context_store_root(
        selected_paths.instance_dir, ContextId(context_id)
    )
    message_log_path = context_store_path(
        selected_paths.instance_dir, ContextId(context_id)
    )
    if not message_log_path.is_file():
        _emit_error(
            {
                "context_id": context_id,
                "output": str(resolved_output),
                "error_code": "context_root_missing",
                "reason": "Context store does not exist.",
            }
        )
        return 1
    try:
        builtin_sources = canonical_builtin_plugin_packages()
        cache_root = instance_cache_root(selected_paths.instance_dir)
        with (
            InstanceCache.open(
                cache_root,
                keep={
                    PLUGIN_PACKAGES_AREA: (
                        str(package.content_digest) for package in builtin_sources
                    ),
                    PLUGIN_DECLARATIONS_AREA: retained_declaration_keys(cache_root),
                    EXTERNAL_CATALOG_AREA: (MANIFEST_CACHE_KEY,),
                },
            ) as instance_cache,
            open_process_scratch(instance_cache) as scratch,
        ):
            files = _export_current_files(
                message_log_path,
                scratch=scratch,
                package_roots=PluginPackageRootStore.for_user(instance_cache),
                builtin_sources=builtin_sources,
                instance_dir=selected_paths.instance_dir,
                context_id=context_id,
                context_root=context_root,
            )
    except Exception as exc:
        return _export_failed(context_id, resolved_output, exc)
    try:
        written_path = write_zip_exclusive(resolved_output, files)
    except FileExistsError:
        _emit_error(
            {
                "context_id": context_id,
                "output": str(resolved_output),
                "error_code": "output_already_exists",
                "reason": "Output path already exists; refusing to overwrite it.",
            }
        )
        return 1
    except Exception as exc:
        return _export_failed(context_id, resolved_output, exc)
    print(
        json.dumps({"output": str(written_path)}, ensure_ascii=False),
        file=protocol_stdout(),
    )
    return 0


def trajectory_export_selected(
    *,
    context_id: str,
    output: Path | None,
) -> int:
    selection = current_instance_selection()
    if selection is None:
        raise RuntimeError("CLI Instance selection is unavailable")
    return run_trajectory_export(
        paths=selection.paths,
        context_id=context_id,
        output=output,
    )


__all__ = ["run_trajectory_export", "trajectory_export_selected"]
