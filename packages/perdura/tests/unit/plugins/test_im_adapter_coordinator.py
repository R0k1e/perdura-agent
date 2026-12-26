from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Never
from urllib.parse import parse_qs, urlparse

import anyio
import httpx
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.source_delays import record_source_delays
from helpers.wire_recording_origin import WireRecordingOrigin
from perdura.abi.plugin.delivery import DeliveryErrorCategory, ProviderDeliveryError
from perdura.abi.plugin.gateway import (
    IMAccountPermissionIdentity,
    IMAdapter,
    IMDirectConversation,
    IMEvent,
    IMMessageRef,
    IMSendRequest,
    IMSendResult,
    IMSendStatus,
)
from perdura.abi.plugin.gateway_profile_generation import (
    GatewayProfileRuntimeFailure,
    GatewayProfileRuntimeReady,
    GatewayProfileRuntimeStatus,
    GatewayProfileRuntimeStopped,
)
from perdura.abi.plugin.interaction import (
    ApprovalInteraction,
    ApprovalKind,
    Interaction,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.im_delivery_use_cases import IMDeliveryUseCases
from perdura.app.provider_request import SendAttempt
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    IMAdapterRuntime,
)
from perdura.kernel.context.events.source_failure import SourceHandling
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.instance.gateways import GatewayProfile, GatewayProfileId
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
)


@dataclass
class _Adapter:
    calls: list[str] = field(default_factory=list)

    async def connect(self) -> None:
        self.calls.append("connect")

    async def disconnect(self) -> None:
        await anyio.sleep(0)
        self.calls.append("disconnect")

    async def events(self) -> AsyncIterator[IMEvent]:
        yield IMEvent(
            chat_id="chat-1",
            sender_id="user-1",
            sender_name="User",
            text="hello",
            raw={},
        )
        await anyio.sleep_forever()

    async def send(self, request: IMSendRequest) -> IMSendResult:
        return IMSendResult(
            status=IMSendStatus.SENT,
            message_ref=IMMessageRef(
                platform="example",
                connection_name="main",
                chat_id=request.chat_id,
            ),
            raw={},
        )


class _DeliveryLineage:
    def __init__(self, account):
        self.account = account
        self.counterpart = MessagingCounterpartPermissionObject(
            instance_id=account.instance_id,
            account=account,
            counterpart_kind=MessagingCounterpartKind.CHAT,
            counterpart_id="chat-1",
        )
        owner = ContextId("actual-delivery-owner")
        self.record = ContextRecord(
            context_id=owner,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Send",
            instructions="Deliver the prepared message",
            declarations=ContextDeclarations(
                permissions=PermissionConfiguration(
                    rules=tuple(
                        ObjectPermissionRule(
                            id=f"delivery-{index}",
                            object=target,
                            level=PermissionLevel.READ_WRITE,
                            lifetime=PermissionRuleLifetime.CONTINUING,
                            owner_context_id=owner,
                            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
                        )
                        for index, target in enumerate((account, self.counterpart))
                    )
                )
            ),
        )
        self.lock = anyio.Lock()
        self.entered = anyio.Event()
        self.release = anyio.Event()
        self.gated = False

    @asynccontextmanager
    async def current_lineage(self, context_id):
        if context_id != self.record.context_id:
            raise ValueError("The actual delivery owner is required")
        if self.gated:
            self.entered.set()
            await self.release.wait()
        async with self.lock:
            yield ContextLineage(nodes=(self.record,))

    def revoke(self, subject):
        rules = self.record.declarations.permissions.rules
        if subject == "missing":
            changed = ()
        else:
            target = self.account if subject == "account" else self.counterpart
            changed = tuple(
                rule.model_copy(update={"level": PermissionLevel.NONE})
                if rule.object == target
                else rule
                for rule in rules
            )
        self.record = self.record.model_copy(
            update={
                "declarations": ContextDeclarations(
                    permissions=PermissionConfiguration(rules=changed)
                ),
            }
        )


class _WireAdapter(_Adapter):
    def __init__(self, origin):
        super().__init__()
        self.origin = origin
        self.sending = anyio.Event()
        self.release_send = anyio.Event()
        self.gate_send = False
        self.responded = anyio.Event()
        self.release_response = anyio.Event()
        self.gate_response = False

    @property
    def permission_identity(self):
        return IMAccountPermissionIdentity(
            principal="account-one", service=self.origin.url("/send")
        )

    def require_interaction_supported(self, interaction: Interaction) -> None:
        del interaction

    async def _send(self, path, payload, chat_id):
        self.sending.set()
        if self.gate_send:
            await self.release_send.wait()
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.post(self.origin.url(path), json=payload)
            response.raise_for_status()
        self.responded.set()
        if self.gate_response:
            await self.release_response.wait()
        return IMSendResult(
            status=IMSendStatus.SENT,
            message_ref=IMMessageRef(
                platform="example",
                connection_name="main",
                chat_id=chat_id,
                message_id="wire-receipt",
            ),
            raw={},
        )

    async def send(self, request):
        return await self._send(
            "/send", {"chat_id": request.chat_id, "text": request.text}, request.chat_id
        )

    async def send_interaction(self, chat_id, request_message_id, interaction):
        return await self._send(
            "/interaction",
            {
                "chat_id": chat_id,
                "request_message_id": request_message_id,
                "title": interaction.title,
            },
            chat_id,
        )


async def _send_direct_delivery(runtime, lineage, account, interaction):
    authority = IMDeliveryUseCases(lineage)

    async def authorize(
        context_id,
        selected_account,
        counterpart_id,
        native_delivery: SendAttempt | None = None,
    ):
        assert native_delivery is None
        await authority.authorize(
            context_id, selected_account, counterpart_id, native_delivery
        )

    return await runtime.send_delivery(
        IMSendRequest(chat_id="chat-1", text="frozen text"),
        context_id=lineage.record.context_id,
        authorize=authorize,
        endpoint_id="im:example:main:chat-1",
        profile_id=GatewayProfileId("example:main"),
        profile_owner=account.owner,
        expected_account=account,
        interaction=ApprovalInteraction(
            approval_kind=ApprovalKind.CONFIRMATION, title="Decision"
        )
        if interaction
        else None,
        request_message_id="frozen-message",
        native_delivery=None,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("interaction", [False, True])
@pytest.mark.parametrize("subject", ["account", "counterpart", "missing"])
async def test_current_delivery_authority_refuses_before_real_im_http_send(
    interaction, subject
):
    with WireRecordingOrigin(host="127.0.0.1") as origin:
        adapter = _WireAdapter(origin)
        profile = GatewayProfile(
            profile_id=GatewayProfileId("example:main"),
            owner=IMProfileOwner.instance(),
            platform="example",
            connection_name="main",
        )
        account = MessagingAccountPermissionObject(
            instance_id=InstanceId("local"),
            owner=profile.owner,
            platform="example",
            profile_name="main",
            account_identity="account-one",
            service_identity=origin.url("/send"),
        )
        lineage = _DeliveryLineage(account)
        lineage.gated = True
        outcome = []

        async def deliver(runtime):
            with pytest.raises(ProviderDeliveryError) as failure:
                await _send_direct_delivery(runtime, lineage, account, interaction)
            outcome.append(failure.value)

        async with IMAdapterRuntime(
            builder=_Builder(adapter), ingress=_Ingress()
        ) as runtime:
            await runtime.connect(profile)
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(deliver, runtime)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await lineage.entered.wait()
                async with lineage.lock:
                    lineage.revoke(subject)
                lineage.release.set()
            assert len(outcome) == 1
            assert isinstance(outcome[0], ProviderDeliveryError)
            assert outcome[0].failure.category is DeliveryErrorCategory.AUTHENTICATION
            assert outcome[0].failure.possibly_delivered is False
            assert origin.requests_for("/send") == ()
            assert origin.requests_for("/interaction") == ()


@pytest.mark.anyio
@pytest.mark.parametrize("interaction", [False, True])
async def test_authorized_im_send_releases_current_policy_before_real_http(interaction):
    with WireRecordingOrigin(host="127.0.0.1") as origin:
        adapter = _WireAdapter(origin)
        adapter.gate_send = True
        profile = GatewayProfile(
            profile_id=GatewayProfileId("example:main"),
            owner=IMProfileOwner.instance(),
            platform="example",
            connection_name="main",
        )
        account = MessagingAccountPermissionObject(
            instance_id=InstanceId("local"),
            owner=profile.owner,
            platform="example",
            profile_name="main",
            account_identity="account-one",
            service_identity=origin.url("/send"),
        )
        lineage = _DeliveryLineage(account)
        outcomes = []

        async def deliver(runtime):
            outcomes.append(
                await _send_direct_delivery(runtime, lineage, account, interaction)
            )

        async with IMAdapterRuntime(
            builder=_Builder(adapter), ingress=_Ingress()
        ) as runtime:
            await runtime.connect(profile)
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(deliver, runtime)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await adapter.sending.wait()
                    async with lineage.lock:
                        adapter.release_send.set()
            assert outcomes[0].status is IMSendStatus.SENT
            path = "/interaction" if interaction else "/send"
            expected = (
                {
                    "chat_id": "chat-1",
                    "request_message_id": "frozen-message",
                    "title": "Decision",
                }
                if interaction
                else {"chat_id": "chat-1", "text": "frozen text"}
            )
            assert json.loads(origin.only_request_for(path).payload) == expected


@pytest.mark.anyio
@pytest.mark.parametrize("after_contact", [False, True])
async def test_replaced_im_generation_cannot_complete_another_adapters_delivery(
    after_contact,
):
    with WireRecordingOrigin(host="127.0.0.1") as origin:
        adapter = _WireAdapter(origin)
        adapter.gate_response = after_contact
        profile = GatewayProfile(
            profile_id=GatewayProfileId("example:main"),
            owner=IMProfileOwner.instance(),
            platform="example",
            connection_name="main",
        )
        account = MessagingAccountPermissionObject(
            instance_id=InstanceId("local"),
            owner=profile.owner,
            platform="example",
            profile_name="main",
            account_identity="account-one",
            service_identity=origin.url("/send"),
        )
        lineage = _DeliveryLineage(account)
        lineage.gated = not after_contact
        outcomes = []

        async def deliver(runtime):
            with pytest.raises(ProviderDeliveryError) as failure:
                await _send_direct_delivery(runtime, lineage, account, False)
            outcomes.append(failure.value)

        async with IMAdapterRuntime(
            builder=_Builder(adapter), ingress=_Ingress()
        ) as runtime:
            await runtime.connect(profile)
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(deliver, runtime)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await (
                        adapter.responded if after_contact else lineage.entered
                    ).wait()
                await runtime.disconnect(
                    platform=profile.platform, name=profile.connection_name
                )
                runtime.replace_builder_for_future_connections(
                    _Builder(_WireAdapter(origin))
                )
                await runtime.connect(profile)
                (adapter.release_response if after_contact else lineage.release).set()
            assert isinstance(outcomes[0], ProviderDeliveryError)
            assert (
                outcomes[0].failure.category
                is DeliveryErrorCategory.TRANSPORT_UNAVAILABLE
            )
            assert outcomes[0].failure.possibly_delivered is after_contact
            assert len(origin.requests_for("/send")) == int(after_contact)


@pytest.mark.anyio
async def test_cancelling_im_authorization_wait_contacts_no_provider():
    with WireRecordingOrigin(host="127.0.0.1") as origin:
        adapter = _WireAdapter(origin)
        profile = GatewayProfile(
            profile_id=GatewayProfileId("example:main"),
            owner=IMProfileOwner.instance(),
            platform="example",
            connection_name="main",
        )
        account = MessagingAccountPermissionObject(
            instance_id=InstanceId("local"),
            owner=profile.owner,
            platform="example",
            profile_name="main",
            account_identity="account-one",
            service_identity=origin.url("/send"),
        )
        lineage = _DeliveryLineage(account)
        lineage.gated = True

        async def deliver(runtime):
            await _send_direct_delivery(runtime, lineage, account, False)

        async with IMAdapterRuntime(
            builder=_Builder(adapter), ingress=_Ingress()
        ) as runtime:
            await runtime.connect(profile)
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(deliver, runtime)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await lineage.entered.wait()
                tasks.cancel_scope.cancel()
            assert origin.requests_for("/send") == ()


@dataclass
class _CloseOrderedAdapter(_Adapter):
    consumer_started: anyio.Event = field(default_factory=anyio.Event)
    consumer_finished: anyio.Event = field(default_factory=anyio.Event)
    disconnected_after_consumer: bool = False

    async def disconnect(self) -> None:
        self.disconnected_after_consumer = self.consumer_finished.is_set()
        self.calls.append("disconnect")

    async def events(self) -> AsyncIterator[IMEvent]:
        self.consumer_started.set()
        try:
            yield IMEvent(
                chat_id="chat-1",
                sender_id="user-1",
                sender_name="User",
                text="hello",
                raw={},
            )
            await anyio.sleep_forever()
        finally:
            self.consumer_finished.set()


@dataclass(frozen=True)
class _Builder:
    adapter: IMAdapter

    def build(self, profile: GatewayProfile) -> IMAdapter:
        assert profile.platform == "example"
        return self.adapter


@dataclass
class _Ingress:
    events: list[IMEvent] = field(default_factory=list)
    received: anyio.Event = field(default_factory=anyio.Event)

    async def ingest_provider_event(
        self, profile: GatewayProfile, event: IMEvent
    ) -> None:
        assert profile.profile_id == GatewayProfileId("example:main")
        self.events.append(event)
        self.received.set()


@dataclass
class _MultiProfileIngress:
    events: list[tuple[GatewayProfileId, IMEvent]] = field(default_factory=list)
    received: anyio.Event = field(default_factory=anyio.Event)

    async def ingest_provider_event(
        self, profile: GatewayProfile, event: IMEvent
    ) -> None:
        self.events.append((profile.profile_id, event))
        self.received.set()


@dataclass
class _FailingAdapter:
    calls: list[str] = field(default_factory=list)

    async def connect(self) -> None:
        self.calls.append("connect")

    async def disconnect(self) -> None:
        self.calls.append("disconnect")

    async def events(self) -> AsyncIterator[IMEvent]:
        raise ValueError("provider event stream failed")
        yield

    async def send(self, request: IMSendRequest) -> Never:
        del request
        raise AssertionError("send is not part of this scenario")


@dataclass
class _ConnectFailingAdapter:
    async def connect(self) -> None:
        raise ImportError(
            "cannot import name 'Client' from 'lark_oapi.ws.client'; "
            "api_key=runtime-secret"
        )

    async def disconnect(self) -> None:
        pass

    async def events(self) -> AsyncIterator[IMEvent]:
        raise AssertionError("events is not part of this scenario")
        yield

    async def send(self, request: IMSendRequest) -> Never:
        del request
        raise AssertionError("send is not part of this scenario")


@dataclass(frozen=True)
class _ProfileBuilder:
    adapters: dict[GatewayProfileId, IMAdapter]

    def build(self, profile: GatewayProfile) -> IMAdapter:
        return self.adapters[profile.profile_id]


@dataclass
class _FailureReporter:
    failures: list[GatewayProfileRuntimeFailure] = field(default_factory=list)
    ready_generations: list[GatewayProfileRuntimeReady] = field(default_factory=list)
    stopped_generations: list[GatewayProfileRuntimeStopped] = field(
        default_factory=list
    )
    reported: anyio.Event = field(default_factory=anyio.Event)

    async def ready(self, ready: GatewayProfileRuntimeReady) -> None:
        self.ready_generations.append(ready)

    async def stopped(self, stopped: GatewayProfileRuntimeStopped) -> None:
        self.stopped_generations.append(stopped)

    async def report(self, failure: GatewayProfileRuntimeFailure) -> None:
        self.failures.append(failure)
        self.reported.set()


@pytest.mark.anyio
async def test_im_adapter_coordinator_delivers_ingress_and_disconnects_under_raii() -> (
    None
):
    adapter = _Adapter()
    ingress = _Ingress()
    runtime = IMAdapterRuntime(builder=_Builder(adapter), ingress=ingress)
    profile = GatewayProfile(
        profile_id=GatewayProfileId("example:main"),
        owner=IMProfileOwner.instance(),
        platform="example",
        connection_name="main",
    )

    async with runtime:
        await runtime.connect(profile)
        await ingress.received.wait()
        result = await runtime.disconnect(platform="example", name="main")

    assert result["status"] == "disconnected"
    assert [event.text for event in ingress.events] == ["hello"]


@pytest.mark.anyio
async def test_replacing_builder_preserves_live_profile_and_updates_future_connects() -> (
    None
):
    peer_id = GatewayProfileId("example:peer")
    main_id = GatewayProfileId("example:main")
    peer_adapter = _Adapter()
    main_adapter = _Adapter()
    ingress = _MultiProfileIngress()
    runtime = IMAdapterRuntime(
        builder=_ProfileBuilder({peer_id: peer_adapter}),
        ingress=ingress,
    )
    peer = GatewayProfile(
        profile_id=peer_id,
        owner=IMProfileOwner.instance(),
        platform="example",
        connection_name="peer",
    )
    main = GatewayProfile(
        profile_id=main_id,
        owner=IMProfileOwner.instance(),
        platform="example",
        connection_name="main",
    )

    async with runtime:
        await runtime.connect(peer)
        peer_before = runtime.profile_runtime(peer_id)
        assert peer_before["status"] == "ready"
        assert peer_before["generation_id"]

        runtime.replace_builder_for_future_connections(
            _ProfileBuilder({main_id: main_adapter})
        )

        assert runtime.profile_runtime(peer_id) == peer_before
        await runtime.connect(main)

        assert runtime.profile_runtime(peer_id) == peer_before
        assert runtime.profile_runtime(main_id)["status"] == "ready"


@pytest.mark.anyio
async def test_disconnect_waits_for_profile_consumer_before_closing_adapter() -> None:
    adapter = _CloseOrderedAdapter()
    ingress = _MultiProfileIngress()
    runtime = IMAdapterRuntime(builder=_Builder(adapter), ingress=ingress)
    profile = GatewayProfile(
        profile_id=GatewayProfileId("example:main"),
        owner=IMProfileOwner.instance(),
        platform="example",
        connection_name="main",
    )

    async with runtime:
        await runtime.connect(profile)
        await adapter.consumer_started.wait()
        await runtime.disconnect(platform="example", name="main")

    assert adapter.disconnected_after_consumer


@pytest.mark.anyio
async def test_outer_cancellation_disconnects_without_corrupting_scope_stack() -> None:
    adapter = _Adapter()
    ingress = _Ingress()
    runtime = IMAdapterRuntime(builder=_Builder(adapter), ingress=ingress)
    profile = GatewayProfile(
        profile_id=GatewayProfileId("example:main"),
        owner=IMProfileOwner.instance(),
        platform="example",
        connection_name="main",
    )

    with anyio.CancelScope() as outer_scope:
        async with runtime:
            await runtime.connect(profile)
            await ingress.received.wait()
            outer_scope.cancel()
            await anyio.sleep(0)

    assert outer_scope.cancelled_caught


@pytest.mark.anyio
async def test_connecting_one_profile_twice_starts_one_live_transport() -> None:
    adapter = _Adapter()
    ingress = _Ingress()
    runtime = IMAdapterRuntime(builder=_Builder(adapter), ingress=ingress)
    profile = GatewayProfile(
        profile_id=GatewayProfileId("example:main"),
        owner=IMProfileOwner.instance(),
        platform="example",
        connection_name="main",
    )

    async with runtime:
        await runtime.connect(profile)
        await runtime.connect(profile)

    assert adapter.calls == ["connect", "disconnect"]


class _HeldReceivers:
    """Count receivers starting, stopping and running across built adapters.

    Startup and teardown both count as in flight, so an overlap of one
    receiver's release with another's start is visible. A build listed in
    `released_builds` connects without waiting; every other build waits for
    `release`. A build in `failing_builds` ends its inbound stream with an error.
    """

    def __init__(
        self,
        *,
        released_builds: frozenset[int] = frozenset(),
        failing_builds: frozenset[int] = frozenset(),
    ) -> None:
        self.builds = 0
        self.in_flight = 0
        self.max_in_flight = 0
        self.running = 0
        self.starts_entered = 0
        self.entered = anyio.Event()
        self.release = anyio.Event()
        self.released_builds = released_builds
        self.failing_builds = failing_builds

    def build(self, profile: GatewayProfile) -> IMAdapter:
        del profile
        self.builds += 1
        return _HeldReceiver(self, self.builds)

    def begin(self) -> None:
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)

    def end(self) -> None:
        self.in_flight -= 1


class _HeldReceiver:
    def __init__(self, receivers: _HeldReceivers, number: int) -> None:
        self._receivers = receivers
        self._number = number
        self._connected = False

    async def connect(self) -> None:
        receivers = self._receivers
        receivers.begin()
        receivers.starts_entered += 1
        receivers.entered.set()
        try:
            if self._number not in receivers.released_builds:
                await receivers.release.wait()
            self._connected = True
            receivers.running += 1
        finally:
            receivers.end()

    async def disconnect(self) -> None:
        receivers = self._receivers
        receivers.begin()
        try:
            await anyio.sleep(0.02)
            if self._connected:
                self._connected = False
                receivers.running -= 1
        finally:
            receivers.end()

    async def events(self) -> AsyncIterator[IMEvent]:
        if self._number in self._receivers.failing_builds:
            raise ValueError("provider event stream failed")
        await anyio.sleep_forever()
        yield IMEvent(
            chat_id="chat-1", sender_id="user-1", sender_name="User", text="", raw={}
        )

    async def send(self, request: IMSendRequest) -> Never:
        del request
        raise AssertionError("send is not part of this scenario")


class _NoIngress:
    async def ingest_provider_event(
        self, profile: GatewayProfile, event: IMEvent
    ) -> None:
        raise AssertionError("no inbound event is part of this scenario")


def _held_runtime(receivers: _HeldReceivers) -> IMAdapterRuntime:
    return IMAdapterRuntime(builder=receivers, ingress=_NoIngress())


_HELD_PROFILE = GatewayProfile(
    profile_id=GatewayProfileId("example:main"),
    owner=IMProfileOwner.instance(),
    platform="example",
    connection_name="main",
)


async def _settle_waiters() -> None:
    await anyio.wait_all_tasks_blocked()


@pytest.mark.anyio
async def test_a_restore_and_a_setup_activation_start_one_receiver() -> None:
    receivers = _HeldReceivers()
    runtime = _held_runtime(receivers)

    async with runtime:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(runtime.connect, _HELD_PROFILE)
            await receivers.entered.wait()
            tasks.start_soon(runtime.connect, _HELD_PROFILE)
            await _settle_waiters()
            receivers.release.set()

        assert receivers.running == 1

    assert receivers.starts_entered == 1
    assert receivers.max_in_flight == 1
    assert receivers.running == 0


@pytest.mark.anyio
async def test_an_explicit_connect_waits_for_a_starting_background_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record_source_delays(monkeypatch)
    receivers = _HeldReceivers(
        released_builds=frozenset({1}), failing_builds=frozenset({1})
    )
    runtime = _held_runtime(receivers)

    async with runtime:
        await runtime.connect(_HELD_PROFILE)
        # The first receiver fails; its background reconnect starts a second one.
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while receivers.starts_entered < 2:
                await anyio.sleep(0.01)
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(runtime.connect, _HELD_PROFILE)
            await _settle_waiters()
            receivers.release.set()

        assert receivers.running == 1

    assert receivers.max_in_flight == 1
    assert receivers.running == 0


@dataclass
class _ToldContexts:
    """The notices a connection sent to its one Context."""

    told: list[tuple[SourceHandling, str]] = field(default_factory=list)

    async def source_contexts(self, profile: GatewayProfile) -> tuple[ContextId, ...]:
        del profile
        return (ContextId("ctx-1"),)

    async def state_source(
        self,
        profile: GatewayProfile,
        context_id: ContextId,
        *,
        handling: SourceHandling,
        occurrence: str,
        reason: str = "",
    ) -> None:
        del profile, context_id, occurrence
        self.told.append((handling, reason))


@dataclass
class _SecondNoticeWaits:
    """Every retry comes at once; the notice due after the first one waits an hour."""

    # In the order asked: retry; retry and notice; retry and notice.
    answers: Iterator[float] = field(
        default_factory=lambda: iter((0.0, 0.0, 3600.0, 0.0, 0.0))
    )

    def delay(self, count: int) -> float:
        del count
        return next(self.answers)


@pytest.mark.anyio
async def test_a_notice_tells_the_context_which_outages_it_did_not_hear_of(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits = _SecondNoticeWaits()
    monkeypatch.setattr(
        "perdura.infra.runtime.source_retries.SOURCE_RETRY_BACKOFF",
        waits,
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.source_retries.SOURCE_NOTICE_BACKOFF",
        waits,
    )
    contexts = _ToldContexts()
    # The connection fails three times and then stays.
    runtime = IMAdapterRuntime(
        builder=_HeldReceivers(
            released_builds=frozenset({1, 2, 3, 4}),
            failing_builds=frozenset({1, 2, 3}),
        ),
        ingress=_NoIngress(),
        source_failures=contexts,
    )

    async with runtime:
        await runtime.connect(_HELD_PROFILE)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while len(contexts.told) < 4:
                await anyio.sleep(0.01)

    away, back = SourceHandling.UNAVAILABLE, SourceHandling.RESTORED
    assert [handling for handling, _reason in contexts.told] == [away, back] * 2
    first, second = (reason for handling, reason in contexts.told if handling is away)
    assert "unreported" not in first
    assert second.startswith("1 outage since ")
    assert second.endswith(f" went unreported; now: {first}")


@pytest.mark.anyio
async def test_a_disconnect_during_startup_leaves_no_receiver_running() -> None:
    receivers = _HeldReceivers()
    runtime = _held_runtime(receivers)

    async with runtime:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(runtime.connect, _HELD_PROFILE)
            await receivers.entered.wait()

            async def disconnect() -> None:
                await runtime.disconnect(platform="example", name="main")

            tasks.start_soon(disconnect)
            await _settle_waiters()
            receivers.release.set()

        assert receivers.running == 0

    assert receivers.starts_entered == 1
    assert receivers.max_in_flight == 1


class _SavedReceivers(_HeldReceivers):
    """Receivers of an account whose saved settings a person can change."""

    settings = "saved"

    def saved_settings(self, profile: GatewayProfile) -> object:
        del profile
        return self.settings


@pytest.mark.anyio
async def test_a_restore_leaves_a_disconnected_account_alone() -> None:
    receivers = _SavedReceivers(released_builds=frozenset(range(1, 5)))
    runtime = _held_runtime(receivers)

    async def disconnect() -> None:
        await runtime.disconnect(platform="example", name="main")

    async with runtime:
        await runtime.restore(_HELD_PROFILE)
        assert receivers.running == 1
        # Its Context is visited while the disconnect holds the account.
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(disconnect)
            await _settle_waiters()
            tasks.start_soon(runtime.restore, _HELD_PROFILE)
        assert receivers.running == 0
        await runtime.restore(_HELD_PROFILE)
        assert receivers.starts_entered == 1

        await runtime.connect(_HELD_PROFILE)
        assert receivers.running == 1
        await disconnect()
        receivers.settings = "changed"
        await runtime.restore(_HELD_PROFILE)
        assert receivers.running == 1


@pytest.mark.anyio
async def test_connect_failure_reports_sanitized_actionable_cause() -> None:
    adapter = _ConnectFailingAdapter()
    ingress = _Ingress()
    reporter = _FailureReporter()
    runtime = IMAdapterRuntime(
        builder=_Builder(adapter),
        ingress=ingress,
        failure_reporter=reporter,
    )
    profile = GatewayProfile(
        profile_id=GatewayProfileId("example:main"),
        owner=IMProfileOwner.instance(),
        platform="example",
        connection_name="main",
    )

    async with runtime:
        with pytest.raises(ImportError):
            await runtime.connect(profile)

    assert len(reporter.failures) == 1
    failure = reporter.failures[0]
    assert failure.error_type == "ImportError"
    assert failure.error_message == (
        "cannot import name 'Client' from 'lark_oapi.ws.client'; api_key=[REDACTED]"
    )


@pytest.mark.anyio
async def test_builder_failure_settles_profile_and_allows_a_sibling() -> None:
    failed = GatewayProfile(
        profile_id=GatewayProfileId("example:failed-build"),
        owner=IMProfileOwner.instance(),
        platform="example",
        connection_name="failed-build",
    )
    sibling = failed.model_copy(
        update={
            "profile_id": GatewayProfileId("example:sibling"),
            "connection_name": "sibling",
        }
    )
    adapter = _Adapter()

    class Builder:
        def build(self, profile: GatewayProfile) -> IMAdapter:
            if profile.profile_id == failed.profile_id:
                raise ValueError("Configured adapter cannot be constructed")
            return adapter

    reporter = _FailureReporter()
    runtime = IMAdapterRuntime(
        builder=Builder(), ingress=_MultiProfileIngress(), failure_reporter=reporter
    )
    async with runtime:
        with pytest.raises(ValueError):
            await runtime.connect(failed)
        assert (
            runtime.profile_status(failed.profile_id)
            is GatewayProfileRuntimeStatus.FAILED
        )
        assert len(reporter.failures) == 1
        assert reporter.failures[0].error_type == "ValueError"
        await runtime.connect(sibling)
        assert (
            runtime.profile_status(sibling.profile_id)
            is GatewayProfileRuntimeStatus.READY
        )


@pytest.mark.anyio
async def test_one_profile_consumer_failure_does_not_cancel_sibling_or_host() -> None:
    failing = _FailingAdapter()
    healthy = _Adapter()
    ingress = _MultiProfileIngress()
    reporter = _FailureReporter()
    failed_profile = GatewayProfile(
        profile_id=GatewayProfileId("example:failed"),
        owner=IMProfileOwner.instance(),
        platform="example",
        connection_name="failed",
    )
    healthy_profile = GatewayProfile(
        profile_id=GatewayProfileId("example:healthy"),
        owner=IMProfileOwner.instance(),
        platform="example",
        connection_name="healthy",
    )
    runtime = IMAdapterRuntime(
        builder=_ProfileBuilder(
            {
                failed_profile.profile_id: failing,
                healthy_profile.profile_id: healthy,
            }
        ),
        ingress=ingress,
        failure_reporter=reporter,
    )

    async with runtime:
        await runtime.connect(healthy_profile)
        await ingress.received.wait()
        await runtime.connect(failed_profile)
        await reporter.reported.wait()
        assert runtime.profile_status(failed_profile.profile_id) is (
            GatewayProfileRuntimeStatus.FAILED
        )
        assert runtime.profile_status(healthy_profile.profile_id) is (
            GatewayProfileRuntimeStatus.READY
        )

    assert len(reporter.failures) == 1
    assert len(reporter.ready_generations) == 2
    assert reporter.failures[0].profile_id == failed_profile.profile_id
    # A failed transport already ended; only the healthy one is stopped.
    assert [item.profile_id for item in reporter.stopped_generations] == [
        healthy_profile.profile_id
    ]


@pytest.mark.anyio
async def test_prepared_delivery_requires_the_exact_connected_account_binding() -> None:
    class BoundAdapter(_Adapter):
        @property
        def permission_identity(self):
            return IMAccountPermissionIdentity(
                principal="account-one", service="https://example.test"
            )

        async def send(self, request):
            self.calls.append("send")
            return await super().send(request)

    adapter = BoundAdapter()
    runtime = IMAdapterRuntime(builder=_Builder(adapter), ingress=_Ingress())
    profile = GatewayProfile(
        profile_id=GatewayProfileId("example:main"),
        owner=IMProfileOwner.instance(),
        platform="example",
        connection_name="main",
    )
    expected = MessagingAccountPermissionObject(
        instance_id=InstanceId("local"),
        owner=profile.owner,
        platform="example",
        profile_name="main",
        account_identity="account-one",
        service_identity="https://example.test",
    )
    lineage = _DeliveryLineage(expected)
    authorization = IMDeliveryUseCases(lineage).authorize
    async with runtime:
        await runtime.connect(profile)
        for replaced in (
            expected.model_copy(update={"account_identity": "account-two"}),
            expected.model_copy(
                update={"service_identity": "https://other.example.test"}
            ),
        ):
            with pytest.raises(ProviderDeliveryError) as refused:
                await runtime.send_delivery(
                    IMSendRequest(chat_id="chat-1", text="Hello"),
                    context_id=lineage.record.context_id,
                    authorize=authorization,
                    native_delivery=None,
                    endpoint_id="im:example:main:chat-1",
                    profile_id=profile.profile_id,
                    profile_owner=profile.owner,
                    expected_account=replaced,
                    interaction=None,
                    request_message_id="message",
                )
            failure = refused.value.failure
            assert failure.category is DeliveryErrorCategory.AUTHENTICATION
            assert failure.possibly_delivered is False
        assert "send" not in adapter.calls
        result = await runtime.send_delivery(
            IMSendRequest(chat_id="chat-1", text="Hello"),
            context_id=lineage.record.context_id,
            authorize=authorization,
            native_delivery=None,
            endpoint_id="im:example:main:chat-1",
            profile_id=profile.profile_id,
            profile_owner=profile.owner,
            expected_account=expected,
            interaction=None,
            request_message_id="message",
        )
        assert result.status is IMSendStatus.SENT
        assert adapter.calls.count("send") == 1


@pytest.mark.anyio
@pytest.mark.parametrize("changed_field", ["principal", "service"])
async def test_restored_account_mismatch_is_not_published_and_a_sibling_connects(
    changed_field: str,
) -> None:
    expected = IMAccountPermissionIdentity(
        principal="authenticated-account", service="https://provider.example.test"
    )
    actual = expected.model_copy(update={changed_field: "different"})

    class IdentityAdapter(_Adapter):
        def __init__(self, identity: IMAccountPermissionIdentity) -> None:
            super().__init__()
            self.identity = identity

        @property
        def permission_identity(self) -> IMAccountPermissionIdentity:
            return self.identity

    failed = GatewayProfile(
        profile_id=GatewayProfileId("example:failed-identity"),
        owner=IMProfileOwner.instance(),
        platform="example",
        connection_name="failed-identity",
    )
    sibling = failed.model_copy(
        update={
            "profile_id": GatewayProfileId("example:sibling-identity"),
            "connection_name": "sibling-identity",
        }
    )
    failed_adapter, sibling_adapter = IdentityAdapter(actual), IdentityAdapter(expected)

    class IdentityBuilder:
        def build(self, profile: GatewayProfile) -> IMAdapter:
            return (
                failed_adapter
                if profile.profile_id == failed.profile_id
                else sibling_adapter
            )

        def expected_account_identity(
            self, profile: GatewayProfile
        ) -> IMAccountPermissionIdentity:
            return expected

    reporter = _FailureReporter()
    runtime = IMAdapterRuntime(
        builder=IdentityBuilder(),
        ingress=_MultiProfileIngress(),
        failure_reporter=reporter,
    )
    async with runtime:
        with pytest.raises(PermissionError):
            await runtime.connect(failed)
        assert (
            runtime.profile_status(failed.profile_id)
            is GatewayProfileRuntimeStatus.FAILED
        )
        with pytest.raises(PermissionError):
            runtime.bound_account_permission_identity(
                profile_id=failed.profile_id, owner=failed.owner
            )
        assert failed_adapter.calls == ["connect", "disconnect"]
        await runtime.connect(sibling)
        assert (
            runtime.bound_account_permission_identity(
                profile_id=sibling.profile_id, owner=sibling.owner
            )
            == expected
        )
        assert [ready.profile_id for ready in reporter.ready_generations] == [
            sibling.profile_id
        ]


@dataclass
class _TextOnlyAdapter(_Adapter):
    sent: list[IMSendRequest] = field(default_factory=list)

    async def send(self, request: IMSendRequest) -> IMSendResult:
        self.sent.append(request)
        return await super().send(request)

    async def greet_setup_person(
        self, person: str, text: str, *, idempotency_key: str = ""
    ) -> IMDirectConversation:
        self.sent.append(
            IMSendRequest(chat_id=person, text=text, idempotency_key=idempotency_key)
        )
        return IMDirectConversation(chat_id=person, message_id="greeting-message")


@pytest.mark.anyio
@pytest.mark.parametrize("greeting", (False, True))
async def test_text_only_carrier_preserves_the_dashboard_approval_instead_of_refusing_it(
    greeting,
):
    adapter = _TextOnlyAdapter()
    ingress = _Ingress()
    profile = GatewayProfile(
        profile_id=GatewayProfileId("example:main"),
        owner=IMProfileOwner.instance(),
        platform="example",
        connection_name="main",
    )
    runtime = IMAdapterRuntime(
        builder=_Builder(adapter),
        ingress=ingress,
        dashboard_base_url="https://dashboard.example.test",
    )
    interaction = ApprovalInteraction(
        title="Account access",
        body="Read buyer@example.test through the purchasing account",
    )
    async with runtime:
        await runtime.connect(profile)
        runtime.require_interaction_supported(
            endpoint_id="im:example:main:chat-1", interaction=interaction
        )
        with pytest.raises(ValueError):
            runtime.require_interaction_supported(
                endpoint_id="im:example:main:chat-1",
                interaction=ApprovalInteraction(
                    approval_kind=ApprovalKind.CONFIRMATION
                ),
            )
        result = await runtime.send_delivery(
            IMSendRequest(
                chat_id="chat-1",
                text="original summary",
                setup_person="setup-person" if greeting else "",
            ),
            context_id=ContextId("requesting-workspace"),
            endpoint_id="im:example:main:chat-1",
            profile_id=profile.profile_id,
            profile_owner=profile.owner,
            expected_account=None,
            interaction=interaction,
            request_message_id="canonical-permission-card",
        )
    assert result.status is IMSendStatus.SENT
    assert result.message_ref.message_id == ("greeting-message" if greeting else "")
    [notification] = adapter.sent
    assert interaction.body in notification.text
    assert "canonical-permission-card" in notification.text
    [url] = [part for part in notification.text.split() if part.startswith("https://")]
    parsed = urlparse(url)
    assert parsed.netloc == "dashboard.example.test"
    assert parse_qs(parsed.query)["context"] == ["requesting-workspace"]


class _RotatingReceivers(_HeldReceivers):
    """Held receivers whose builder reports the credentials a start would use."""

    def __init__(self, credentials: str, **kwargs: frozenset[int]) -> None:
        super().__init__(**kwargs)
        self.credentials = credentials
        self.built_with: list[str] = []
        self.events: list[str] = []

    def credential_fingerprint(self, profile: GatewayProfile) -> str:
        del profile
        return self.credentials

    def build(self, profile: GatewayProfile) -> IMAdapter:
        self.built_with.append(self.credentials)
        receiver = super().build(profile)
        original_connect = receiver.connect
        original_disconnect = receiver.disconnect
        number = self.builds

        async def connect() -> None:
            self.events.append(f"start:{number}")
            await original_connect()

        async def disconnect() -> None:
            await original_disconnect()
            self.events.append(f"closed:{number}")

        receiver.connect = connect  # type: ignore[method-assign]
        receiver.disconnect = disconnect  # type: ignore[method-assign]
        return receiver


@pytest.mark.anyio
async def test_setup_with_new_credentials_replaces_the_live_receiver() -> None:
    receivers = _RotatingReceivers("token-1", released_builds=frozenset({1, 2}))
    runtime = _held_runtime(receivers)

    async with runtime:
        await runtime.connect(_HELD_PROFILE)
        receivers.credentials = "token-2"
        await runtime.connect(_HELD_PROFILE)

        assert receivers.running == 1
        assert receivers.built_with == ["token-1", "token-2"]
        assert receivers.events.index("closed:1") < receivers.events.index("start:2")

    assert receivers.max_in_flight == 1
    assert receivers.running == 0


@pytest.mark.anyio
async def test_setup_with_unchanged_credentials_keeps_the_receiver() -> None:
    receivers = _RotatingReceivers("token-1", released_builds=frozenset({1, 2}))
    runtime = _held_runtime(receivers)

    async with runtime:
        await runtime.connect(_HELD_PROFILE)
        await runtime.connect(_HELD_PROFILE)

        assert receivers.builds == 1
        assert receivers.running == 1


@pytest.mark.anyio
async def test_a_resetup_racing_a_restore_never_overlaps_receivers() -> None:
    receivers = _RotatingReceivers("token-1", released_builds=frozenset({2}))
    runtime = _held_runtime(receivers)

    async with runtime:
        async with anyio.create_task_group() as tasks:
            # Host restore holds the first startup while setup rotates the
            # credentials and connects again.
            tasks.start_soon(runtime.connect, _HELD_PROFILE)
            await receivers.entered.wait()
            receivers.credentials = "token-2"
            tasks.start_soon(runtime.connect, _HELD_PROFILE)
            tasks.start_soon(runtime.connect, _HELD_PROFILE)
            await _settle_waiters()
            receivers.release.set()

        assert receivers.running == 1
        assert receivers.built_with == ["token-1", "token-2"]

    assert receivers.max_in_flight == 1
    assert receivers.running == 0
