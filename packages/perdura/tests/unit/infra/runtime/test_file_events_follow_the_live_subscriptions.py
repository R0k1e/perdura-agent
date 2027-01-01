"""A binding learns which files are watched, what is new, and whether code settled."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.conversation_rows import code_claim
from helpers.damaged_rows import damaged_store_rows
from perdura.abi.execution.filesystem_identity import (
    FilesystemIdentity,
    FilesystemNamespace,
)
from perdura.abi.execution.sandbox_policy import RequestFlags, SandboxMode
from perdura.abi.plugin.data_plane import DataPlaneContentRoot
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import (
    RUNTIME_INSTRUCTION_WATCH_ID_PREFIX,
    EventSubscriptionOrigin,
    FileEventSource,
    FilesystemWatchSource,
    SubscriptionId,
    TimerEverySource,
    WebhookEventSource,
)
from perdura.infra.runtime.file_event_questions import (
    active_watches,
    file_events,
    webhook_subscriptions,
)
from perdura.kernel.context.code_run_state import (
    CodeRunOutcome,
    CodeRunSettlement,
    ContextInferenceOrigin,
    InferenceAdmission,
)
from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.kernel.context.events.models import (
    EventSubscriptionRecord,
    HeldSubscription,
)
from perdura.kernel.context.rows import SUBSCRIPTION
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)

pytestmark = pytest.mark.anyio

_IDENTITY = FilesystemIdentity(
    instance_id="instance",
    namespace=FilesystemNamespace.HOST,
    owner_context_id=None,
    path="/work",
)
_WATCHED = FilesystemWatchSource(
    identity=_IDENTITY, requested_identity=_IDENTITY, aliases=()
)


def _watch(identity: str, source=None, **fields: object) -> EventSubscriptionRecord:
    is_file = source is None
    return EventSubscriptionRecord(
        subscription=HeldSubscription.model_validate(
            {
                "subscription_id": identity,
                "owner_context_id": CONTEXT,
                "source": source
                or FileEventSource(
                    root=DataPlaneContentRoot.RUN_WORKDIR,
                    directory="/work",
                    paths=("*.txt",),
                ),
                "filesystem_source": _WATCHED if is_file else None,
                "origin": EventSubscriptionOrigin.AGENT,
                **fields,
            }
        ),
        registered_message_id=MessageId(f"{identity}:registered"),
        registered_at=OccurredAt(1.0),
    )


async def _names(store: ContextStore) -> list[str]:
    return [
        str(record.subscription.subscription_id)
        for record in (await store.read(file_events)).active
    ]


async def test_only_active_file_subscriptions_are_watched(tmp_path: Path) -> None:
    first, second = _watch("first"), _watch("second")
    store = await open_context_store(
        tmp_path / "domain.db",
        first,
        _watch("timer", TimerEverySource(seconds=10)),
        _watch("hook", WebhookEventSource(endpoint_id="deploys")),
        # The Runtime once watched instruction files this way.
        _watch(
            f"{RUNTIME_INSTRUCTION_WATCH_ID_PREFIX}agents",
            origin=EventSubscriptionOrigin.RUNTIME,
        ),
        second,
    )
    watched = ["first", f"{RUNTIME_INSTRUCTION_WATCH_ID_PREFIX}agents", "second"]
    assert await _names(store) == watched
    newest = (await store.read(file_events)).last_place
    for harmed in ("first", "hook", "timer", "second"):
        with damaged_store_rows(
            tmp_path / "domain.db", SUBSCRIPTION.name, keys=(harmed,)
        ):
            assert await _names(store) == [name for name in watched if name != harmed]
            assert (await store.read(file_events)).last_place == newest
            assert ("deploys", "hook") in (
                await store.read(webhook_subscriptions)
            ) or harmed == "hook"
    assert await store.read(webhook_subscriptions) == {("deploys", "hook")}
    await store.step(lambda tx: tx.put(first.model_copy(update={"cancelled": True})))
    assert await _names(store) == watched[1:]
    await store.log.close()


async def test_a_later_registration_has_a_later_place(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db", _watch("first"))
    before = await store.read(file_events)
    # Firing rewrites the record and does not move it.
    await store.step(
        lambda tx: tx.put(_watch("first").model_copy(update={"fire_count": 1}))
    )
    fired = await store.read(file_events)
    assert fired.active != before.active
    assert fired.places == before.places
    assert fired.last_place == before.last_place
    await store.step(lambda tx: tx.put(_watch("second")))
    after = await store.read(file_events)
    assert after.places[SubscriptionId("first")] <= before.last_place
    assert after.places[SubscriptionId("second")] > before.last_place
    await store.log.close()


async def test_a_settled_code_run_is_a_moment(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db", _watch("first"))
    before = await store.read(file_events)
    await store.step(lambda tx: None)
    idle = await store.read(file_events)
    assert idle.last_settled == before.last_settled
    assert idle.now.position > before.now.position
    await store.step(
        lambda tx: tx.put(
            CodeRunSettlement(claim=code_claim("a"), outcome=CodeRunOutcome.SUCCEEDED)
        )
    )
    assert (await store.read(file_events)).last_settled > before.last_settled
    await store.log.close()


async def test_a_watch_is_observed_as_it_was_registered(tmp_path: Path) -> None:
    flags = RequestFlags(sandbox=SandboxMode.READ_ONLY)
    recorded = _watch("recorded", request_flags=flags)
    released = _watch("released", registered_by_run_id=RunId("run"))
    unknown = _watch("unknown", registered_by_run_id=RunId("another"))
    foreign = _watch("foreign", owner_context_id=ContextId("another"))
    cancelled = _watch("cancelled").model_copy(update={"cancelled": True})
    store = await open_context_store(
        tmp_path / "domain.db",
        InferenceAdmission(
            context_id=CONTEXT,
            origin=ContextInferenceOrigin(
                operation_id=OperationId("inference"),
                input_message_id=MessageId("input"),
                run_id=RunId("run"),
            ),
            admission_message_id=MessageId("admitted"),
            admitted_at=OccurredAt(1.0),
            request_message_id=MessageId("input"),
            configuration_ref=RunConfigurationRef(sha256="0" * 64, size=1),
            request_flags=flags,
            permission_goal_epoch=0,
            goal_revision=0,
            responsible_endpoint_id=context_endpoint_id(CONTEXT),
        ),
        recorded,
        released,
        unknown,
        foreign,
        cancelled,
    )
    changed = _watch("recorded", name="another")
    asked = (recorded, released, unknown, foreign, _watch("cancelled"), _watch("gone"))
    now, active = await store.read(lambda rows: active_watches(rows, asked))
    assert now.record.context_id == CONTEXT
    assert [
        (str(item.record.subscription.subscription_id), item.flags) for item in active
    ] == [
        ("recorded", flags),
        ("released", flags),
        ("unknown", RequestFlags()),
    ]
    _, stale = await store.read(lambda rows: active_watches(rows, (changed,)))
    assert stale == ()
    await store.log.close()
