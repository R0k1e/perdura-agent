"""An inbox append and Step transition cost what changed, not prior history.

The former Job command harness is retired. These cases exercise the native
RunInboxState incremental admission boundary directly: one new frame/delivery
and one delivery phase change have the same read cost beside short and long
already-consumed Run histories. A payload decode remains one canonical
definition decode and one serialization, regardless of unrelated inbox size.
"""

from __future__ import annotations

import pytest
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.tool_result import (
    PluginToolResultPayload,
    SyscallResult,
    build_plugin_tool_result_definition,
)
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.run.inbox_models import (
    RunInboxDelivery,
    RunInboxFrame,
    RunInboxState,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
    StepId,
)
from perdura.primitive.identity_span import IdentitySpan
from pydantic_core import SchemaSerializer, SchemaValidator

_RUN_ID = RunId("run-inbox-cost")
_SMALL_HISTORY = 12
_LARGE_HISTORY = 240
_FRAME_FIELDS = frozenset(RunInboxFrame.model_fields)
_DELIVERY_FIELDS = frozenset(RunInboxDelivery.model_fields)
_HISTORY_READS: list[int] = []


class _ConsumedFrame(RunInboxFrame):
    """A historical frame that records reads of its own fields."""

    def __getattribute__(self, name: str) -> object:
        if name in _FRAME_FIELDS:
            _HISTORY_READS.append(id(self))
        return super().__getattribute__(name)


class _ConsumedDelivery(RunInboxDelivery):
    """A historical delivery that records reads of its own fields."""

    def __getattribute__(self, name: str) -> object:
        if name in _DELIVERY_FIELDS:
            _HISTORY_READS.append(id(self))
        return super().__getattribute__(name)


def _frame(message_id: MessageId, *, index: int) -> RunInboxFrame:
    return RunInboxFrame(
        message_id=message_id,
        schema_version=SchemaVersion(1),
        meta=MessageMeta(
            id=message_id,
            name=MessageName("plugin.shell.tool_result"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:inbox-cost"),
            ),
            at=OccurredAt(float(index)),
        ),
        payload={"operation_id": f"operation-{index}"},
    )


def _history(size: int) -> RunInboxState:
    frames: list[RunInboxFrame] = []
    deliveries: list[RunInboxDelivery] = []
    for index in range(size):
        plain_frame = _frame(MessageId(f"history-{index}"), index=index)
        frames.append(
            _ConsumedFrame.model_validate(plain_frame.model_dump(mode="python"))
        )
        deliveries.append(
            _ConsumedDelivery.model_construct(
                run_id=_RUN_ID,
                message_id=MessageId(f"history-{index}"),
                position=index + 1,
                wake_eligible=True,
                phase=RunInboxDeliveryPhase.CONSUMED,
                reserved_by_step_id=None,
            )
        )
    inbox = RunInboxState.model_construct(
        frames=tuple(frames), deliveries=tuple(deliveries)
    )
    # Build and retain the production keyed index before measuring the next
    # append. The one-time index build is not charged to a subsequent change.
    assert inbox.has_frame(MessageId("history-0"))
    _HISTORY_READS.clear()
    return inbox


def _admit(
    previous: RunInboxState,
    candidate: RunInboxState,
    *,
    frame_span: IdentitySpan | None,
    delivery_span: IdentitySpan | None,
) -> RunInboxState:
    return RunInboxState.admit_change(
        previous=previous,
        candidate=candidate,
        fields={"frames": candidate.frames, "deliveries": candidate.deliveries},
        spans={"frames": frame_span, "deliveries": delivery_span},
    ) or pytest.fail("native inbox change unexpectedly fell back")


def _append_and_reserve(inbox: RunInboxState, ordinal: int) -> tuple[int, int]:
    before = len(inbox.frames)
    message_id = MessageId(f"arrival-{ordinal}")
    frame = _frame(message_id, index=ordinal)
    delivery = RunInboxDelivery(
        run_id=_RUN_ID,
        message_id=message_id,
        position=before + 1,
    )
    received = inbox.received(frame, (delivery,))
    appended = _admit(
        inbox,
        received,
        frame_span=IdentitySpan(before, before, before + 1),
        delivery_span=IdentitySpan(before, before, before + 1),
    )
    append_reads = len(_HISTORY_READS)

    _HISTORY_READS.clear()
    reserved_delivery = appended.deliveries[-1].model_copy(
        update={
            "phase": RunInboxDeliveryPhase.RESERVED,
            "reserved_by_step_id": StepId(f"step-{ordinal}"),
        }
    )
    reserved = appended.with_deliveries_replaced(
        {len(appended.deliveries) - 1: reserved_delivery}
    )
    position = len(appended.deliveries) - 1
    _admit(
        appended,
        reserved,
        frame_span=None,
        delivery_span=IdentitySpan(position, position + 1, position + 1),
    )
    transition_reads = len(_HISTORY_READS)
    return append_reads, transition_reads


@pytest.mark.anyio
async def test_one_arrival_and_step_transition_read_only_a_constant_history_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PERDURA_CROSS_CHECK_INCREMENTAL_STATE", raising=False)
    observed = {
        size: _append_and_reserve(_history(size), size)
        for size in (_SMALL_HISTORY, _LARGE_HISTORY)
    }

    assert observed[_LARGE_HISTORY] == observed[_SMALL_HISTORY]


class _CountingValidator:
    def __init__(self, inner: SchemaValidator, calls: list[str]) -> None:
        self._inner = inner
        self._calls = calls

    def validate_python(self, *args: object, **kwargs: object) -> object:
        self._calls.append("validate")
        return self._inner.validate_python(*args, **kwargs)

    def validate_json(self, *args: object, **kwargs: object) -> object:
        self._calls.append("validate")
        return self._inner.validate_json(*args, **kwargs)

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


class _CountingSerializer:
    def __init__(self, inner: SchemaSerializer, calls: list[str]) -> None:
        self._inner = inner
        self._calls = calls

    def to_python(self, *args: object, **kwargs: object) -> object:
        self._calls.append("dump")
        return self._inner.to_python(*args, **kwargs)

    def to_json(self, *args: object, **kwargs: object) -> object:
        self._calls.append("dump")
        return self._inner.to_json(*args, **kwargs)

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


def _context_definitions() -> EffectiveMessageDefinitionRegistry:
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    registry.register(
        build_plugin_tool_result_definition(
            PluginName("shell"), scope=MessageScope.CONTEXT
        )
    )
    registry.close()
    return compose_effective_message_definition_registry(registry)[0]


@pytest.mark.anyio
async def test_one_new_run_frame_has_one_decode_and_dump_at_any_history_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    definitions = _context_definitions()
    calls: list[str] = []
    monkeypatch.setattr(
        PluginToolResultPayload,
        "__pydantic_validator__",
        _CountingValidator(PluginToolResultPayload.__pydantic_validator__, calls),
    )
    monkeypatch.setattr(
        PluginToolResultPayload,
        "__pydantic_serializer__",
        _CountingSerializer(PluginToolResultPayload.__pydantic_serializer__, calls),
    )
    payload = PluginToolResultPayload(
        operation_id=OperationId("new-operation"),
        tool_name="shell.run",
        result=SyscallResult(value={"stdout": "measured"}),
    )
    raw = payload.model_dump(mode="json")
    observed: dict[int, tuple[int, int]] = {}

    for size in (_SMALL_HISTORY, _LARGE_HISTORY):
        _history(size)
        frame = RunInboxFrame(
            message_id=MessageId(f"payload-{size}"),
            schema_version=SchemaVersion(1),
            meta=MessageMeta(
                id=MessageId(f"payload-{size}"),
                name=MessageName("plugin.shell.tool_result"),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("test:payload-cost"),
                ),
                at=OccurredAt(float(size)),
            ),
            payload=raw,
        )
        calls.clear()
        decoded = frame.framed_message(definitions)[1]
        encoded = decoded.data.model_dump(mode="json")
        assert encoded == raw
        observed[size] = (calls.count("validate"), calls.count("dump"))

    assert observed[_LARGE_HISTORY] == observed[_SMALL_HISTORY] == (1, 1)
