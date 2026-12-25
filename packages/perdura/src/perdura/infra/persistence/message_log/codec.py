"""Typed row codec and decode diagnostics for SQLite MessageLog."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path

from perdura.abi.json import JsonValue
from perdura.abi.notice.message import Message, MessageMeta, MessageSource
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_history import MessageHistoryRecord
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.inference_admission import (
    InferenceAdmitted,
)
from perdura.kernel.context.inference_prompt_record import INFERENCE_PROMPT_RECORDED
from perdura.kernel.context.messages import RunAdmitted
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.execution.models import StepExecutionRecord
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.definition_publication_names import (
    INFERENCE_ADMITTED,
    RUN_ADMITTED,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.message_log import MessageLogDecodeFailed
from perdura.kernel.resource.errors import ResourceCorrupt
from perdura.kernel.run.configuration_storage import (
    RunConfigurationRef,
    StoredRun,
    StoredRunMessage,
)
from perdura.kernel.run.exit_receipts import EXIT_RECEIPT_FIELDS
from perdura.kernel.run.messages import (
    RUN_CANCEL_REQUESTED,
    RUN_FAILED,
    RUN_PAUSE_REQUESTED,
    STEP_EXIT_RECORDED,
    RunChanged,
    StepExitRecorded,
)
from perdura.kernel.run.step_storage import StoredStepExit
from perdura.kernel.syscall.messages import SYSCALL_SUCCEEDED
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    LogPosition,
    MessageId,
    OccurredAt,
    SchemaVersion,
)
from perdura.primitive.json import canonical_json as encode_canonical_json
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from .payload_bytes import decode_payload_bytes
from .result_bodies import hydrate_result_payload
from .schema import CURRENT_MESSAGE_LOG_GENERATION, EXPECTED_COLUMNS

_SOURCE_ADAPTER = TypeAdapter(MessageSource)
_JSON_VALUE_ADAPTER = TypeAdapter(JsonValue)
RUN_CONFIGURATION_MESSAGE_NAMES = frozenset(
    {RUN_ADMITTED, RUN_CANCEL_REQUESTED, RUN_FAILED, RUN_PAUSE_REQUESTED}
)


def persisted_message_payload(
    name: MessageName, logical_model: type[BaseModel]
) -> type[BaseModel]:
    if name == STEP_EXIT_RECORDED:
        return StoredStepExit
    if name == INFERENCE_ADMITTED:
        return InferenceAdmission
    return (
        StoredRunMessage if name in RUN_CONFIGURATION_MESSAGE_NAMES else logical_model
    )


def encode_message_payload(message: Message) -> str:
    data = message.data
    if isinstance(data, (RunAdmitted, RunChanged)):
        return canonical_json(StoredRunMessage(run=StoredRun.from_run(data.run)))
    if isinstance(data, InferenceAdmitted):
        return canonical_json(data.admission)
    if isinstance(data, StepExitRecorded):
        return canonical_json(StoredStepExit.from_exit(data))
    return canonical_json(data)


class StoredRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int
    command_id: str
    command_name: str
    command_fingerprint: str
    batch_index: int
    batch_size: int
    message_id: str
    name: str
    source: str
    occurred_at: float
    reply_to: str | None
    caused_by: str | None
    schema_version: int
    data_json: str


def stored_row(
    raw_row: sqlite3.Row | tuple[object, ...],
    *,
    path: Path,
    scope: MessageScope,
    generation: int = CURRENT_MESSAGE_LOG_GENERATION,
) -> StoredRow:
    try:
        fields = dict(zip(EXPECTED_COLUMNS, raw_row, strict=True))
        fields["data_json"] = decode_payload_bytes(fields["data_json"])
        return StoredRow.model_validate(fields)
    except (ValidationError, ValueError, TypeError) as error:
        raise _decode_error_from_raw(
            raw_row,
            path=path,
            scope=scope,
            generation=generation,
            reason=str(error),
        ) from error


def _missing_step_observation(identity: MessageId) -> StepExecutionRecord:
    raise ValueError(f"Step observation requires its owning history: {identity}")


def decode_stored_message(
    row: StoredRow,
    *,
    path: Path,
    scope: MessageScope,
    definitions: EffectiveMessageDefinitionRegistry | MessageDefinitionRegistry,
    generation: int = CURRENT_MESSAGE_LOG_GENERATION,
    owner_database: Path | None = None,
    run_configuration: Callable[[RunConfigurationRef], ResolvedContext] | None = None,
    step_exit: Callable[[StoredStepExit], StepExitRecorded] | None = None,
    prompt_sections: Callable[[object], object] | None = None,
) -> Message:
    try:
        name = parse_message_name(row.name)
        if name in EXIT_RECEIPT_FIELDS:
            raise ValueError("Step receipts must be read through their Step exit")
        version = SchemaVersion(row.schema_version)
        definition = definitions.resolve(name, version)
        if definition.scope != scope:
            raise ValueError(
                "stored Message scope does not match opened log scope; "
                f"stored_scope={definition.scope!r} opened_scope={scope!r}"
            )
        raw_payload: object = json.loads(row.data_json)
        if name == SYSCALL_SUCCEEDED and scope is MessageScope.CONTEXT:
            raw_payload = hydrate_result_payload(
                raw_payload, database=path, owner_database=owner_database
            )
        if name == INFERENCE_PROMPT_RECORDED:
            if prompt_sections is None:
                raise ValueError("A request record requires its owning section store")
            raw_payload = prompt_sections(raw_payload)
        if name in RUN_CONFIGURATION_MESSAGE_NAMES:
            if run_configuration is None:
                raise ValueError("Run history requires its owning configuration store")
            stored = StoredRunMessage.model_validate(
                definition.current_json(raw_payload, from_version=version)
            ).run
            run = stored.hydrate(run_configuration(stored.configuration_ref))
            payload = (
                RunAdmitted(run=run) if name == RUN_ADMITTED else RunChanged(run=run)
            )
        elif name == STEP_EXIT_RECORDED:
            exit_wire = StoredStepExit.model_validate(
                definition.current_json(raw_payload, from_version=version)
            )
            payload = (
                exit_wire.hydrate(_missing_step_observation)
                if step_exit is None
                else step_exit(exit_wire)
            )
        elif name == INFERENCE_ADMITTED:
            admission = InferenceAdmission.model_validate(
                definition.current_json(raw_payload, from_version=version)
            )
            configuration = (
                None
                if run_configuration is None
                else run_configuration(admission.configuration_ref)
            )
            payload = InferenceAdmitted(
                admission=admission, configuration=configuration
            )
        else:
            payload = definition.decode_payload(raw_payload, from_version=version)
        return Message(
            meta=MessageMeta(
                id=MessageId(row.message_id),
                name=name,
                source=_SOURCE_ADAPTER.validate_json(row.source),
                at=OccurredAt(row.occurred_at),
                reply_to=(
                    MessageId(row.reply_to) if row.reply_to is not None else None
                ),
                caused_by=(
                    MessageId(row.caused_by) if row.caused_by is not None else None
                ),
            ),
            data=payload,
        )
    except (
        LookupError,
        ValidationError,
        ValueError,
        TypeError,
        ResourceCorrupt,
    ) as error:
        raise MessageLogDecodeFailed(
            path=path,
            scope=scope,
            position=LogPosition(row.seq),
            message_id=row.message_id,
            name=row.name,
            actual_version=row.schema_version,
            supported_versions=_supported_versions(definitions, row.name),
            actual_generation=generation,
            expected_generation=CURRENT_MESSAGE_LOG_GENERATION,
            reason=str(error),
        ) from error


def decode_history_record(
    row: StoredRow,
    *,
    scope: MessageScope,
    owner_id: ActorStateOwnerId,
) -> MessageHistoryRecord:
    """Validate a stored envelope and JSON payload without domain definitions."""

    return MessageHistoryRecord(
        scope=scope,
        owner_id=owner_id,
        position=LogPosition(row.seq),
        command_id=CommandId(row.command_id),
        command_name=CommandName(row.command_name),
        command_fingerprint=CommandFingerprint(row.command_fingerprint),
        batch_index=row.batch_index,
        batch_size=row.batch_size,
        message_id=MessageId(row.message_id),
        message_name=row.name,
        source=_SOURCE_ADAPTER.validate_json(row.source),
        occurred_at=OccurredAt(row.occurred_at),
        reply_to=MessageId(row.reply_to) if row.reply_to is not None else None,
        caused_by=MessageId(row.caused_by) if row.caused_by is not None else None,
        schema_version=SchemaVersion(row.schema_version),
        data=_JSON_VALUE_ADAPTER.validate_json(row.data_json),
    )


def canonical_json(payload: BaseModel) -> str:
    exclude = getattr(type(payload), "message_log_exclude_fields", None)
    return encode_canonical_json(
        payload.model_dump(mode="json", by_alias=True, exclude=exclude)
    )


def _supported_versions(
    definitions: EffectiveMessageDefinitionRegistry | MessageDefinitionRegistry,
    raw_name: str,
) -> tuple[int, ...]:
    try:
        name = parse_message_name(raw_name)
    except (LookupError, ValueError, TypeError):
        return ()
    return tuple(int(version) for version in definitions.supported_versions(name))


def _decode_error_from_raw(
    raw_row: sqlite3.Row | tuple[object, ...],
    *,
    path: Path,
    scope: MessageScope,
    generation: int,
    reason: str,
) -> MessageLogDecodeFailed:
    raw_values = tuple(raw_row)
    raw_position = raw_values[0] if len(raw_values) > 0 else -1
    raw_message_id = raw_values[6] if len(raw_values) > 6 else "<missing>"
    raw_name = raw_values[7] if len(raw_values) > 7 else "<missing>"
    raw_version = raw_values[12] if len(raw_values) > 12 else -1
    position = (
        raw_position if isinstance(raw_position, int) and raw_position >= 0 else 0
    )
    message_id = (
        raw_message_id if isinstance(raw_message_id, str) else repr(raw_message_id)
    )
    name = raw_name if isinstance(raw_name, str) else repr(raw_name)
    actual_version = raw_version if isinstance(raw_version, int) else -1
    return MessageLogDecodeFailed(
        path=path,
        scope=scope,
        position=LogPosition(position),
        message_id=message_id,
        name=name,
        actual_version=actual_version,
        supported_versions=(),
        actual_generation=generation,
        expected_generation=CURRENT_MESSAGE_LOG_GENERATION,
        reason=reason,
    )


__all__ = []
