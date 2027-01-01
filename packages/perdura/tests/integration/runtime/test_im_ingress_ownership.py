"""Public IM acquisition and accepted-event ownership under failure/cancellation."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import anyio
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.source_delays import record_source_delays, tell_every_outage
from helpers.source_notices import NotedContexts, StoppedWhileRead
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    GatewayProfileId,
    IMEvent,
    IMMessageRef,
    IMSendRequest,
    IMSendResult,
    IMSendStatus,
    InboundEventRefusalKind,
    InboundEventRefused,
)
from perdura.abi.plugin.gateway_profile_generation import GatewayProfileRuntimeStatus
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.provider_stream_liveness import ProviderStop, bind_provider_stop
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    IMAccountLacksDependencies,
    IMAdapterRuntime,
)
from perdura.kernel.context.events.source_failure import SourceHandling
from perdura.primitive.identities import ContextId

_PROFILE = GatewayProfile(
    profile_id=GatewayProfileId("example:main"),
    owner=IMProfileOwner.instance(),
    platform="example",
    connection_name="main",
)
_EVENT = IMEvent(
    chat_id="chat",
    sender_id="user",
    sender_name="User",
    text="hello",
    message_id="1",
    raw={},
)


@dataclass
class _Adapter:
    mode: str = "ready"
    acquired: anyio.Event = field(default_factory=anyio.Event)
    closed: anyio.Event = field(default_factory=anyio.Event)
    acknowledged: anyio.Event = field(default_factory=anyio.Event)
    cleanup_count: int = 0

    async def connect(self) -> None:
        self.acquired.set()
        if self.mode == "failure":
            raise OSError("provider login failed")
        if self.mode == "cancel":
            await anyio.Event().wait()

    async def disconnect(self) -> None:
        # A cancellation checkpoint proves acquisition cleanup is shielded.
        await anyio.lowlevel.checkpoint()
        self.cleanup_count += 1
        self.closed.set()

    async def events(self) -> AsyncIterator[IMEvent]:
        yield _EVENT
        await anyio.Event().wait()

    async def acknowledge(self, event: IMEvent) -> None:
        if event != _EVENT:
            raise ValueError("Unexpected provider event")
        self.acknowledged.set()

    async def send(self, request: IMSendRequest) -> IMSendResult:
        return IMSendResult(
            status=IMSendStatus.SENT,
            message_ref=IMMessageRef(platform="example", chat_id=request.chat_id),
            raw={},
        )


@dataclass
class _Builder:
    adapter: _Adapter

    def build(self, profile: GatewayProfile) -> _Adapter:
        return self.adapter


@dataclass
class _Ingress:
    failure: bool = False
    refusal: bool = False
    entered: anyio.Event = field(default_factory=anyio.Event)
    release: anyio.Event = field(default_factory=anyio.Event)

    async def ingest_provider_event(
        self, profile: GatewayProfile, event: IMEvent
    ) -> None:
        self.entered.set()
        await self.release.wait()
        if self.failure:
            raise OSError("canonical store unavailable")
        if self.refusal:
            raise InboundEventRefused(
                InboundEventRefusalKind.INGRESS_POLICY, "event is inadmissible"
            )


@dataclass
class _ReadyReporter:
    entered: anyio.Event = field(default_factory=anyio.Event)

    async def ready(self, ready: object) -> None:
        self.entered.set()
        await anyio.Event().wait()

    async def stopped(self, stopped: object) -> None:
        pass

    async def report(self, failure: object) -> None:
        pass


@pytest.mark.anyio
async def test_failed_acquisition_releases_adapter_before_returning() -> None:
    adapter = _Adapter(mode="failure")
    async with IMAdapterRuntime(
        builder=_Builder(adapter), ingress=_Ingress()
    ) as runtime:
        with pytest.raises(OSError, match="login"):
            await runtime.connect(_PROFILE)
        assert adapter.cleanup_count == 1
        assert (
            runtime.profile_status(_PROFILE.profile_id)
            is GatewayProfileRuntimeStatus.FAILED
        )
    assert adapter.cleanup_count == 1


@pytest.mark.anyio
async def test_cancelled_acquisition_joins_shielded_cleanup() -> None:
    adapter = _Adapter(mode="cancel")
    cancel_scope = anyio.CancelScope()
    async with IMAdapterRuntime(
        builder=_Builder(adapter), ingress=_Ingress()
    ) as runtime:

        async def connect() -> None:
            with cancel_scope:
                await runtime.connect(_PROFILE)

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(connect)
            await adapter.acquired.wait()
            cancel_scope.cancel()
        assert adapter.cleanup_count == 1
        assert (
            runtime.profile_status(_PROFILE.profile_id)
            is GatewayProfileRuntimeStatus.FAILED
        )


@pytest.mark.anyio
async def test_cancelled_ready_publication_releases_acquired_adapter() -> None:
    adapter = _Adapter()
    reporter = _ReadyReporter()
    cancel_scope = anyio.CancelScope()
    async with IMAdapterRuntime(
        builder=_Builder(adapter), ingress=_Ingress(), failure_reporter=reporter
    ) as runtime:

        async def connect() -> None:
            with cancel_scope:
                await runtime.connect(_PROFILE)

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(connect)
            await reporter.entered.wait()
            cancel_scope.cancel()
        assert adapter.cleanup_count == 1


@pytest.mark.anyio
@pytest.mark.parametrize("refusal", [False, True])
async def test_provider_ack_waits_for_canonical_ingress_disposition(
    refusal: bool,
) -> None:
    adapter = _Adapter()
    ingress = _Ingress(refusal=refusal)
    async with IMAdapterRuntime(builder=_Builder(adapter), ingress=ingress) as runtime:
        await runtime.connect(_PROFILE)
        await ingress.entered.wait()
        assert adapter.acknowledged.is_set() is False
        ingress.release.set()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await adapter.acknowledged.wait()


@pytest.mark.anyio
async def test_store_failure_disconnects_without_acknowledging() -> None:
    adapter = _Adapter()
    ingress = _Ingress(failure=True)
    async with IMAdapterRuntime(builder=_Builder(adapter), ingress=ingress) as runtime:
        await runtime.connect(_PROFILE)
        await ingress.entered.wait()
        ingress.release.set()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await adapter.closed.wait()
        assert adapter.acknowledged.is_set() is False
        assert (
            runtime.profile_status(_PROFILE.profile_id)
            is GatewayProfileRuntimeStatus.FAILED
        )


@dataclass
class _DyingAdapter:
    """A connection whose inbound stream ends as soon as it is ready."""

    ends_normally: bool = False
    closed: anyio.Event = field(default_factory=anyio.Event)

    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        self.closed.set()

    async def events(self) -> AsyncIterator[IMEvent]:
        if self.ends_normally:
            return
        raise ConnectionError("provider websocket closed")
        yield

    async def send(self, request: IMSendRequest) -> IMSendResult:
        raise AssertionError("send is not part of this scenario")


@dataclass
class _SequenceBuilder:
    """Each build hands out the next adapter, or raises the next failure."""

    adapters: list[object]
    builds: int = 0

    def build(self, profile: GatewayProfile) -> object:
        adapter = self.adapters[min(self.builds, len(self.adapters) - 1)]
        self.builds += 1
        if isinstance(adapter, Exception):
            raise adapter
        return adapter


async def _until(facts: NotedContexts, count: int) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await facts.until(count)


@pytest.mark.anyio
@pytest.mark.parametrize("ends_normally", [False, True], ids=["error", "exhausted"])
async def test_a_dead_connection_tells_its_contexts_reconnects_and_tells_them_again(
    monkeypatch: pytest.MonkeyPatch, ends_normally: bool
) -> None:
    """A ready connection whose receiver ends is stated, reconnected and restored.

    Every routed Context is told it is unavailable; a background reconnect
    from the same profile builds a fresh adapter, and once it is ready the
    same Contexts are told it is restored.
    """

    record_source_delays(monkeypatch)
    dying = _DyingAdapter(ends_normally=ends_normally)
    healthy = _Adapter()
    builder = _SequenceBuilder([dying, OSError("provider still down"), healthy])
    facts = NotedContexts(routed=(ContextId("routed-a"), ContextId("routed-b")))
    async with IMAdapterRuntime(
        builder=builder, ingress=_Ingress(), source_failures=facts
    ) as runtime:
        await runtime.connect(_PROFILE)
        await anyio.wait_all_tasks_blocked()
        assert dying.closed.is_set()
        await _until(facts, 4)
        assert (
            facts.handlings()
            == [SourceHandling.UNAVAILABLE] * 2 + [SourceHandling.RESTORED] * 2
        )
        assert {context for context, _fact in facts.facts} == {
            ContextId("routed-a"),
            ContextId("routed-b"),
        }
        assert builder.builds == 3
        assert (
            runtime.profile_status(_PROFILE.profile_id)
            is GatewayProfileRuntimeStatus.READY
        )


_AWAY, _BACK = SourceHandling.UNAVAILABLE, SourceHandling.RESTORED
_FIRST, _SECOND = ContextId("routed-a"), ContextId("routed-b")


@pytest.mark.anyio
async def test_a_context_that_cannot_be_told_hears_of_the_outage_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record_source_delays(monkeypatch, seconds=0.01)
    builder = _SequenceBuilder([_DyingAdapter(), OSError("provider still down")])
    facts = NotedContexts(routed=(_FIRST, _SECOND), unreadable={_FIRST})
    async with IMAdapterRuntime(
        builder=builder, ingress=_Ingress(), source_failures=facts
    ) as runtime:
        await runtime.connect(_PROFILE)
        await _until(facts, 1)
        assert (facts.heard(_FIRST), facts.heard(_SECOND)) == ([], [_AWAY])
        facts.unreadable = set()
        await _until(facts, 2)
        assert facts.heard(_FIRST) == [_AWAY]
        # One that cannot be told keeps the other from hearing of the end no more.
        facts.unreadable = {_FIRST}
        builder.adapters.append(_Adapter())
        await _until(facts, 3)
        assert (facts.heard(_FIRST), facts.heard(_SECOND)) == ([_AWAY], [_AWAY, _BACK])
        facts.unreadable = set()
        await _until(facts, 4)
        assert facts.heard(_FIRST) == [_AWAY, _BACK]


@pytest.mark.anyio
async def test_a_person_who_connects_again_ends_the_outage_the_contexts_know(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record_source_delays(monkeypatch, seconds=3600)
    builder = _SequenceBuilder([_DyingAdapter(), _Adapter()])
    facts = NotedContexts(routed=(_FIRST,))
    async with IMAdapterRuntime(
        builder=builder, ingress=_Ingress(), source_failures=facts
    ) as runtime:
        await runtime.connect(_PROFILE)
        await _until(facts, 1)
        await runtime.connect(_PROFILE)
        await _until(facts, 2)
        assert facts.heard(_FIRST) == [_AWAY, _BACK]


class _ForbiddenAfterItsFirstConnection(_SequenceBuilder):
    forbidden = True

    def refusal(self, profile: GatewayProfile) -> str | None:
        del profile
        return "A rule forbids it." if self.builds and self.forbidden else None


@pytest.mark.anyio
async def test_an_outage_that_ends_when_a_rule_is_removed_is_told_as_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record_source_delays(monkeypatch, seconds=0.01)
    builder = _ForbiddenAfterItsFirstConnection([_DyingAdapter(), _Adapter()])
    facts = NotedContexts(routed=(_FIRST,))
    async with IMAdapterRuntime(
        builder=builder, ingress=_Ingress(), source_failures=facts
    ) as runtime:
        await runtime.connect(_PROFILE)
        await _until(facts, 1)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while not runtime.presence(lambda _profile: False):
                await anyio.sleep(0.01)
            builder.forbidden = False
            # Every visit of an open Context asks for its accounts again.
            while len(facts.commands) < 2:
                await runtime.restore(_PROFILE)
                await anyio.sleep(0.01)
        assert facts.heard(_FIRST) == [_AWAY, _BACK]


@pytest.mark.anyio
async def test_the_next_host_tells_the_end_of_an_outage_and_not_its_begin_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delays = record_source_delays(monkeypatch, seconds=0.01)
    facts = NotedContexts(routed=(_FIRST, _SECOND))
    down = OSError("provider still down")

    def host(*adapters: object) -> IMAdapterRuntime:
        return IMAdapterRuntime(
            builder=_SequenceBuilder(list(adapters)),
            ingress=_Ingress(),
            source_failures=facts,
        )

    async with host(_DyingAdapter(), down) as first:
        await first.connect(_PROFILE)
        await _until(facts, 2)
    failures = len(delays.asked)
    async with host(down) as second:
        await second.restore(_PROFILE)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while len(delays.asked) < failures + 3:
                await anyio.sleep(0.01)
    assert facts.handlings() == [_AWAY] * 2
    facts.unreadable = {_FIRST}
    async with host(_Adapter()) as third:
        await third.restore(_PROFILE)
        await _until(facts, 3)
        facts.unreadable = set()
        await _until(facts, 4)
    async with host(_Adapter()) as fourth:
        await fourth.restore(_PROFILE)
    assert facts.heard(_FIRST) == facts.heard(_SECOND) == [_AWAY, _BACK]


@pytest.mark.anyio
async def test_an_account_without_its_packages_is_away_until_a_later_host_connects_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delays = record_source_delays(monkeypatch, seconds=0.01)
    facts = NotedContexts(routed=(_FIRST, _SECOND), unreadable={_FIRST})
    lacks = IMAccountLacksDependencies("no module named vendor_sdk")
    for _host in range(2):
        builder = _SequenceBuilder([lacks])
        async with IMAdapterRuntime(
            builder=builder, ingress=_Ingress(), source_failures=facts
        ) as runtime:
            await runtime.restore(_PROFILE)
            await _until(facts, 1)
            facts.unreadable = set()
            await _until(facts, 2)
            rounds = len(delays.asked)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while len(delays.asked) < rounds + 3:
                    # Every visit of an open Context asks for its accounts again.
                    await runtime.restore(_PROFILE)
                    await anyio.sleep(0.01)
            assert builder.builds == 1
    assert facts.heard(_FIRST) == facts.heard(_SECOND) == [_AWAY]
    assert "packages" in facts.facts[0][1].reason

    async with IMAdapterRuntime(
        builder=_SequenceBuilder([_Adapter()]),
        ingress=_Ingress(),
        source_failures=facts,
    ) as runtime:
        await runtime.restore(_PROFILE)
        await _until(facts, 4)
    assert facts.heard(_FIRST) == facts.heard(_SECOND) == [_AWAY, _BACK]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error",
    [OSError("provider down"), IMAccountLacksDependencies("no module")],
    ids=["down", "no-packages"],
)
async def test_no_outage_is_told_once_the_stop_has_begun(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    tell_every_outage(monkeypatch)
    facts = StoppedWhileRead(routed=(_FIRST,))
    with bind_provider_stop(facts.stop):
        async with IMAdapterRuntime(
            builder=_SequenceBuilder([error]), ingress=_Ingress(), source_failures=facts
        ) as runtime:
            await runtime.restore(_PROFILE)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not facts.stop.is_set() or runtime.presence(lambda _p: False):
                    await anyio.sleep(0.01)
    assert facts.commands == []


@pytest.mark.anyio
async def test_a_connection_that_comes_and_goes_waits_longer_each_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Coming back for a moment does not start its delay afresh; a person does."""

    delays = record_source_delays(monkeypatch)
    builder = _SequenceBuilder([*(_DyingAdapter() for _ in range(4)), _Adapter()])
    facts = NotedContexts(routed=(ContextId("routed-a"),))

    async def back_for_good() -> None:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while builder.builds < len(builder.adapters) or facts.handlings()[-1:] != [
                SourceHandling.RESTORED
            ]:
                await anyio.sleep(0.01)
        # A connection that dies before anybody heard that it is back stays in
        # the episode its Contexts know; each episode is told and ended once.
        told = facts.handlings()
        assert told == [SourceHandling.UNAVAILABLE, SourceHandling.RESTORED] * (
            len(told) // 2
        )

    async with IMAdapterRuntime(
        builder=builder, ingress=_Ingress(), source_failures=facts
    ) as runtime:
        await runtime.connect(_PROFILE)
        await back_for_good()
        assert delays.asked == [1, 2, 3, 4]

        await runtime.disconnect(platform="example", name="main")
        builder.adapters = [_DyingAdapter(), _Adapter()]
        builder.builds = 0
        facts.commands.clear()
        await runtime.connect(_PROFILE)
        await back_for_good()
        assert delays.asked == [1, 2, 3, 4, 1]


@pytest.mark.anyio
@pytest.mark.parametrize("ends_normally", [False, True], ids=["error", "exhausted"])
async def test_a_disconnect_stops_the_background_reconnect(
    monkeypatch: pytest.MonkeyPatch, ends_normally: bool
) -> None:
    """A person disconnecting a failed connection ends its reconnect."""

    record_source_delays(monkeypatch, seconds=3600)
    builder = _SequenceBuilder([_DyingAdapter(ends_normally=ends_normally), _Adapter()])
    facts = NotedContexts(routed=(ContextId("routed-a"),))
    async with IMAdapterRuntime(
        builder=builder, ingress=_Ingress(), source_failures=facts
    ) as runtime:
        await runtime.connect(_PROFILE)
        await _until(facts, 1)
        assert facts.handlings() == [SourceHandling.UNAVAILABLE]
        assert runtime.profile_runtime(_PROFILE.profile_id)["status"] == "failed"

        result = await runtime.disconnect(platform="example", name="main")

        assert result["status"] == "disconnected"
        assert runtime.profile_runtime(_PROFILE.profile_id)["status"] != "failed"
        # Nothing is left to reconnect: a second disconnect finds no connection.
        with pytest.raises(ValueError):
            await runtime.disconnect(platform="example", name="main")
    assert builder.builds == 1
    assert facts.handlings() == [SourceHandling.UNAVAILABLE]


@pytest.mark.anyio
async def test_stopping_a_waiting_receiver_does_not_report_an_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record_source_delays(monkeypatch)
    stop = ProviderStop()
    adapter = _Adapter()
    builder = _SequenceBuilder([adapter, _Adapter()])
    facts = NotedContexts(routed=(_FIRST,))
    ingress = _Ingress()
    ingress.release.set()
    with bind_provider_stop(stop):
        async with IMAdapterRuntime(
            builder=builder, ingress=ingress, source_failures=facts
        ) as runtime:
            await runtime.connect(_PROFILE)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await adapter.acknowledged.wait()
            await anyio.wait_all_tasks_blocked()
            stop.set()
            await anyio.wait_all_tasks_blocked()
            assert (
                runtime.profile_status(_PROFILE.profile_id)
                is GatewayProfileRuntimeStatus.READY
            )
    assert adapter.cleanup_count == 1
    assert builder.builds == 1
    assert facts.handlings() == []
