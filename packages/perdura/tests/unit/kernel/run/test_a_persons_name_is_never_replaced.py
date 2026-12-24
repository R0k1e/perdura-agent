"""Automatic execution names are immutable; Context titles accept manual edits."""

from __future__ import annotations

import pytest
from helpers.long_context_history import long_context
from perdura.abi.context import ContextTitleSource
from perdura.abi.execution.run_name import RunNameSource
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.metadata_commands import (
    ChangeContextMetadata,
    metadata_command_definitions,
    metadata_message_definitions,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy.runs import recorded_name
from perdura.kernel.run.name_record import RunNameRecord
from perdura.kernel.run.naming_commands import (
    RUN_NAMED,
    RunNamed,
    run_naming_message_definitions,
)
from perdura.primitive.identities import MessageId, OccurredAt, RuntimeComponentId

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test"),
)
_AUTO = RunNameRecord(
    name="Automatic",
    source=RunNameSource.AUTO,
    model_id="model",
    usage=UsageMetrics(input_tokens=3, output_tokens=2, total_tokens=5),
)


def _state() -> ContextState:
    return long_context(runs=1, steps_per_run=1, messages_per_run=0).state


def _named(state: ContextState, record: RunNameRecord, key: str) -> ContextState:
    (definition,) = run_naming_message_definitions()
    run_id = state.runs[0].invocation.run_id
    message = Message(
        meta=MessageMeta(
            id=MessageId(key),
            name=RUN_NAMED,
            source=_SOURCE,
            at=OccurredAt(1.0),
        ),
        data=RunNamed(
            context_id=state.record.context_id,
            run_id=run_id,
            record=record,
        ),
    )
    reduced = definition.reducer(state, message)
    assert isinstance(reduced, ContextState)
    return reduced


def test_historical_run_name_decoding_never_replaces_a_recorded_name() -> None:
    state = _named(_state(), _AUTO, "first")
    run_id = state.runs[0].invocation.run_id

    with pytest.raises(ContextCommandRefused):
        _named(state, _AUTO.model_copy(update={"name": "Another"}), "second")
    assert recorded_name(state, run_id) == _AUTO


def _retitled(
    state: ContextState, title: str, source: ContextTitleSource, key: str
) -> tuple[ContextState, tuple[str, ...]]:
    (decision,) = metadata_command_definitions()
    (definition,) = metadata_message_definitions()
    messages = decision.decision(
        ChangeContextMetadata(
            context_id=state.record.context_id,
            expected_revision=state.record.revision,
            title=title,
            title_source=source,
            message_id=MessageId(key),
            occurred_at=OccurredAt(1.0),
            source=_SOURCE,
        ),
        state,
    )
    reduced = definition.reducer(state, messages[0])
    assert isinstance(reduced, ContextState)
    return reduced, tuple(str(message.meta.name) for message in messages)


def test_an_automatic_title_lands_only_on_an_untitled_context() -> None:
    untitled = _state().model_copy(
        update={
            "record": _state().record.model_copy(
                update={
                    "title": None,
                    "title_source": ContextTitleSource.UNKNOWN,
                    "opened_message_id": MessageId("opened"),
                }
            )
        }
    )

    titled, names = _retitled(untitled, "Automatic", ContextTitleSource.AUTO, "auto")

    assert (titled.record.title, titled.record.title_source) == (
        "Automatic",
        ContextTitleSource.AUTO,
    )
    assert str(CONTEXT_CHANGED) not in names
    with pytest.raises(ContextCommandRefused):
        _retitled(titled, "Again", ContextTitleSource.AUTO, "again")
    renamed, _ = _retitled(titled, "Mine", ContextTitleSource.MANUAL, "manual")
    assert (renamed.record.title, renamed.record.title_source) == (
        "Mine",
        ContextTitleSource.MANUAL,
    )
