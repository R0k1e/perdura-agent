"""Real Host IM activation keeps cancellation and crash delivery evidence."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import pytest
from helpers.builtin_plugins import (
    builtin_plugin_module,
    builtins_with_edited_source,
    ship_builtins,
)
from helpers.context_completion import (
    wait_for_store_completion,
)
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import post_directed_message
from helpers.damaged_rows import captured_refusals, damaged_rows
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
    return_expression,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
)
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import (
    IMAccountPermissionIdentity,
    IMChatType,
    IMConnectivityLevel,
    IMConnectivityProof,
    IMDirectConversation,
    IMEvent,
    IMMessageRef,
    IMSendRequest,
    IMSendResult,
    IMSendStatus,
)
from perdura.abi.plugin.im_presence import IMBotIdentity
from perdura.abi.plugin.permission import (
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
)
from perdura.abi.tool.handle_ready import IMActivationIdentity
from perdura.app.im_discovery_source import IMDiscoverySource
from perdura.app.plugin_host.implementation import PluginImplementations
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
)
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.rows import CONFIGURATION
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.handle_identity import handle_public_identity
from perdura.kernel.syscall.commands import RecordOperation
from perdura.primitive.identities import ContextId, MessageId, OperationId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SdkContextId
from pydantic import BaseModel, ConfigDict
from returns.result import Success

_CHAT = "oc_interrupted"


class _SendGate:
    def __init__(self, counter: Path, *, hold: bool) -> None:
        self.counter = counter
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        if not hold:
            self.release.set()
        self.adapters: list[_Adapter] = []
        self.requests: list[IMSendRequest] = []


class _Adapter:
    def __init__(self, config: dict[str, object], gate: _SendGate) -> None:
        self.app_id = str(config["app_id"])
        self.gate = gate
        self.inbound: asyncio.Queue[IMEvent] = asyncio.Queue()
        self.consumed = asyncio.Event()

    @property
    def permission_identity(self) -> IMAccountPermissionIdentity:
        return builtin_plugin_module(
            "feishu", "permission_identity"
        ).feishu_permission_identity(self.app_id)

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None

    async def events(self) -> AsyncIterator[IMEvent]:
        while True:
            yield await self.inbound.get()
            self.consumed.set()

    async def send(self, request: IMSendRequest) -> IMSendResult:
        self.gate.requests.append(request)
        with self.gate.counter.open("a", encoding="utf-8") as output:
            output.write("send\n")
        self.gate.entered.set()
        await self.gate.release.wait()
        return IMSendResult(
            status=IMSendStatus.SENT,
            message_ref=IMMessageRef(
                chat_id=request.chat_id, message_id="om_confirmed"
            ),
            raw={},
        )

    async def greet_setup_person(
        self, person: str, text: str, *, idempotency_key: str = ""
    ) -> IMDirectConversation | None:
        del person, text, idempotency_key
        raise AssertionError("Explicit discovered activation must use its exact chat")

    def bot_identity(self) -> IMBotIdentity:
        return IMBotIdentity(name="Test assistant", app_id=self.app_id)


class _Provider:
    def __init__(self, gate: _SendGate) -> None:
        self.gate = gate

    def build_startup_adapter(self, args, context, *, egress) -> _Adapter:
        del context, egress
        adapter = _Adapter(args, self.gate)
        self.gate.adapters.append(adapter)
        return adapter

    def build_restored_adapter(self, config, context, *, egress) -> _Adapter:
        return self.build_startup_adapter(config, context, egress=egress)

    async def verify_connectivity(self, fields):
        return Success(
            IMConnectivityProof(
                authenticated_credential_fields=("app_secret",),
                level=IMConnectivityLevel.CREDENTIAL_VALID,
                account_identity=IMAccountPermissionIdentity(
                    principal=str(fields["app_id"]), service="https://open.feishu.cn"
                ),
                summary="The isolated transport accepted its test credentials.",
            )
        )


def _install_provider(monkeypatch: pytest.MonkeyPatch, gate: _SendGate) -> None:
    original = PluginImplementations.resolve
    provider = _Provider(gate)

    def resolve(self, reference):
        return provider if reference.plugin == "feishu" else original(self, reference)

    monkeypatch.setattr(PluginImplementations, "resolve", resolve)


def _hold_sends_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let a send held by the test outlive the provider's attempt window.

    The provider declares a short send timeout; a Host busy enough to take longer
    than that to run the Agent's next turn would time the held send out and settle
    the activation before the test's cancellation, which is not what is observed.
    """

    original = PluginRegistry.resolve_delivery_policy

    def resolve(self: PluginRegistry, provider: str) -> DeliveryPolicy:
        policy = original(self, provider)
        return policy.model_copy(
            update={"timeout_seconds": RUNTIME_OBSERVATION_BUDGET_SECONDS * 2}
        )

    monkeypatch.setattr(PluginRegistry, "resolve_delivery_policy", resolve)


_SETUP = execute_python_turn(
    "Prepare the isolated IM profile.",
    """setup = comms.feishu.setup.begin(name="work", scope="context", app_id="cli_interruption", app_secret="test-only")
item = await work.create("Prepare IM", refs=[], done_when="The IM profile is configured.")
"""
    + return_expression(),
)
_STAGE = execute_python_turn(
    "Park before choosing the operator-authorized conversation.",
    """assert (await setup)["status"] == "completed"
await item.complete()
"""
    + return_expression(),
)
_ACTIVATE = execute_python_turn(
    "Activate the explicit conversation and await its confirmation.",
    """profile = next(p for p in await comms.list_configured() if p.name == "work")
item = await work.create("Connect IM", refs=[], done_when="The confirmation send has ended.")
activation = profile.activate_for_context(chat_id="oc_interrupted", greeting="You can chat here now.")
"""
    + return_expression(),
)
_RETAINED_INPUT = execute_python_turn(
    "Accept the preserved discovery message while the confirmation is pending.",
    return_expression(),
)
_REPORT = execute_python_turn(
    "Read the recovered activation outcome without sending again.",
    """try:
    result = await activation
    assert await activation == result
    report = {"status": result["status"], "verified": result["verification_delivered"]}
except Exception:
    report = {"failed": True}
await item.complete()
"""
    + written_report_return(return_value=None),
)
_CANCEL = execute_python_turn(
    "Cancel the pending activation, read its outcome and queue another send.",
    """await activation.cancel()
try:
    await activation
except Exception:
    report = {"cancelled_get_failed": True}
else:
    report = {"cancelled_get_failed": False}
await item.complete()
conversation = next(session for session in await profile.sessions() if session.session_id == "oc_interrupted")
followup = await conversation.send("Delivery after cancellation.")
"""
    + written_report_return(return_value=None),
)

_CLOSE = execute_python_turn(
    "End the work after the activation settled.", return_expression()
)
_LEAVE_NO_WORK = execute_python_turn(
    "Complete the work, so that no reminder of it comes.",
    "await item.complete()\n" + return_expression(),
)


class _NotingInference(QueuedInferenceServer):
    """Answer the wakes that follow the scripted turns with a note.

    A queued send's delivery outcome, and a late notice around a cancelled
    activation, wake the Agent once more after the script's last turn.
    """

    def _answer_outside_the_script(self, request):
        answered = super()._answer_outside_the_script(request)
        if answered is None and not self._responses:
            return "The outcome is noted."
        return answered


@asynccontextmanager
async def scripted_inference(root, monkeypatch, turns):
    with _NotingInference(turns) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        yield inference


def _activation(state: ContextView) -> OperationRecord | None:
    return next(
        (
            operation
            for operation in state.operations
            if operation.request.name == "im.activation"
        ),
        None,
    )


async def _start_parked_activation(
    host: LaneHost, gate: _SendGate, *, source_held: bool = False
) -> ContextId:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Connect a controlled IM profile across a delivery interruption.",
            spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
        ),
        idempotency_key=IdempotencyKey("im-delivery-interruption"),
    )
    assert isinstance(created, Success), created
    context_id = ContextId(str(created.unwrap().context_id))
    stage = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: len(state.code_run_ends) >= 2
        and state.active_inference is None,
        what="the setup to complete and the Agent to park before activation",
    )
    [account] = [
        admission.account
        for configuration in stage.record.declarations.plugin_configurations
        if str(configuration.name) == "feishu"
        for admission in configuration.credential_admissions
        if admission.account.profile_name == "work"
    ]
    [adapter] = gate.adapters
    adapter.inbound.put_nowait(
        IMEvent(
            chat_id=_CHAT,
            sender_id="ou_interruption",
            sender_name="Test person",
            text="Discover this test conversation.",
            message_id="om_discovery",
            chat_type=IMChatType.DIRECT,
            raw={},
        )
    )
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await adapter.consumed.wait()
    counterpart = MessagingCounterpartPermissionObject(
        instance_id=account.instance_id,
        account=account,
        counterpart_kind=MessagingCounterpartKind.CHAT,
        counterpart_id=_CHAT,
    )
    path = f"/ui-api/v1/contexts/{context_id}/permissions"
    before = await host.http.get(path)
    assert before.status_code == 200, before.text
    granted = await host.http.patch(
        path,
        headers={"Idempotency-Key": "grant-interrupted-confirmation-target"},
        json={
            "expected_revision": before.json()["revision"],
            "permissions": {
                "rules": [
                    {
                        "object": target.model_dump(mode="json"),
                        "level": "read_write",
                        "lifetime": "task",
                    }
                    for target in (account, counterpart)
                ]
            },
        },
    )
    assert granted.status_code == 200, granted.text
    await post_directed_message(host, context_id, "Start the authorized activation.")
    if not source_held:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await gate.entered.wait()
    pending = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: (operation := _activation(state)) is not None
        and operation.outcome is None
        and len(state.code_run_ends) >= (3 if source_held else 4)
        and state.active_inference is None,
        what="the Agent to accept its preserved first message and park on activation",
    )
    operation = _activation(pending)
    assert operation is not None
    identity = handle_public_identity(operation)
    assert isinstance(identity, IMActivationIdentity)
    assert identity.delivery is not None
    [delivery] = [
        record
        for record in pending.sends
        if record.message_id == identity.delivery.message_id
    ]
    if source_held:
        # A provider attempt is a post-commit effect of the greeting's commit
        # and is not ordered behind the inbound catch-up the test holds. An
        # observer pass whose inbound step ran before the attach and whose
        # outbound step reads the greeting starts the attempt; a later pass
        # waits behind the hold. The held provider completes no attempt.
        assert not delivery.settled, delivery
    else:
        assert delivery.progress == "attempting", delivery
    return context_id


class _CrashEvidence(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    operation_id: OperationId
    message_id: MessageId


def _evidence(state: ContextView) -> _CrashEvidence:
    operation = _activation(state)
    assert operation is not None and operation.outcome is None
    identity = handle_public_identity(operation)
    assert isinstance(identity, IMActivationIdentity) and identity.delivery is not None
    return _CrashEvidence(
        context_id=state.record.context_id,
        operation_id=operation.operation_id,
        message_id=identity.delivery.message_id,
    )


class _SourceCrashEvidence(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    source_key: str


def _send_phase(state: ContextView, operation_id: OperationId) -> OperationPhase | None:
    """The phase of an open send, None for any other Operation."""

    return next(
        (
            send.operation.phase
            for send in state.open_sends
            if send.operation.operation_id == operation_id
        ),
        None,
    )


def _host_at_delivery_cut(root: Path, connection: Connection, cut: str) -> None:
    async def run() -> None:
        monkeypatch = pytest.MonkeyPatch()
        gate = _SendGate(root.parent / f"{root.name}-send-count", hold=True)
        gate.counter.touch()
        _install_provider(monkeypatch, gate)
        original = ContextHostRuntime.submit

        async def submit(
            self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
        ) -> AppendReceipt:
            if (
                cut == "posted"
                and isinstance(command.data, RecordOperation)
                and command.data.started is not None
                and (snapshot := self.contexts.read_at_once(context_id, ContextView.of))
                and _send_phase(snapshot, command.data.operation_id) is not None
            ):
                # The greeting is committed, its send is open and has not started.
                # The Agent first ends its turn, so the restart keeps its names.
                while (
                    len(snapshot.code_run_ends) < 4
                    or snapshot.active_inference is not None
                ):
                    await anyio.sleep(0.01)
                    snapshot = self.contexts.read_at_once(context_id, ContextView.of)
                assert _send_phase(snapshot, command.data.operation_id) is (
                    OperationPhase.REQUEST_COMMITTED
                )
                hold_host_at_cut(
                    connection, _evidence(snapshot).model_dump_json().encode()
                )
            receipt = await original(self, context_id, command, deadline=deadline)
            if (
                cut == "acknowledged"
                and (snapshot := self.contexts.read_at_once(context_id, ContextView.of))
                and _activation(snapshot) is not None
                and any(send.delivered for send in snapshot.sends)
            ):
                hold_host_at_cut(
                    connection, _evidence(snapshot).model_dump_json().encode()
                )
            return receipt

        if cut == "source_committed":

            async def consume_at_cut(source, record, context_id, command_id, receipt):
                state = await view_context(source.runtime, context_id)
                assert any(
                    message.message_id in receipt.message_ids
                    for message in state.messages
                )
                assert any(
                    item.header.source_key == record.header.source_key
                    for item in source.runtime.state.gateways.im_discoveries
                )
                hold_host_at_cut(
                    connection,
                    _SourceCrashEvidence(
                        context_id=context_id, source_key=str(record.header.source_key)
                    )
                    .model_dump_json()
                    .encode(),
                )

            monkeypatch.setattr(IMDiscoverySource, "consume", consume_at_cut)
        if cut in {"acknowledged", "posted"}:
            monkeypatch.setattr(ContextHostRuntime, "submit", submit)
        try:
            async with open_lane_host(root) as host:
                context_id = await _start_parked_activation(host, gate)
                if cut == "attempting":
                    pending = await view_context(
                        host_server_state(host.app).services.runtime, context_id
                    )
                    hold_host_at_cut(
                        connection, _evidence(pending).model_dump_json().encode()
                    )
                elif cut == "acknowledged":
                    gate.release.set()
                    await asyncio.Event().wait()
                else:
                    raise ValueError(f"Unknown delivery cut: {cut}")
        finally:
            monkeypatch.undo()

    asyncio.run(run())


@pytest.mark.anyio
@pytest.mark.parametrize("cancel_after_ack", [False, True])
async def test_cancelling_a_pending_activation_cannot_be_overwritten_by_a_late_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_after_ack: bool
) -> None:
    root = tmp_path / "cancel-activation"
    gate = _SendGate(tmp_path / "cancel-send-count", hold=True)
    _install_provider(monkeypatch, gate)
    _hold_sends_open(monkeypatch)
    completion_entered = asyncio.Event()
    completion_release = asyncio.Event()
    completion_finished = asyncio.Event()
    original = ContextHostRuntime.submit_if_operation_pending

    async def submit_if_pending(
        self,
        context_id: ContextId,
        operation_id: OperationId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt | None:
        completion_entered.set()
        await completion_release.wait()
        receipt = await original(
            self, context_id, operation_id, command, deadline=deadline
        )
        assert receipt is None
        completion_finished.set()
        return receipt

    if cancel_after_ack:
        monkeypatch.setattr(
            ContextHostRuntime, "submit_if_operation_pending", submit_if_pending
        )
    async with scripted_inference(
        root,
        monkeypatch,
        (_SETUP, _STAGE, _ACTIVATE, _RETAINED_INPUT),
    ) as inference:
        # A reminder of the open work may be asked first.
        inference.answer_when("Cancel this activation.", _CANCEL)
        async with open_lane_host(root) as host:
            try:
                context_id = await _start_parked_activation(host, gate)
                if cancel_after_ack:
                    gate.release.set()
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await completion_entered.wait()
                    before_cancel = await view_context(
                        host_server_state(host.app).services.runtime, context_id
                    )
                    pending_activation = _activation(before_cancel)
                    assert pending_activation is not None
                    assert pending_activation.outcome is None
                    [acknowledged] = before_cancel.sends
                    assert acknowledged.delivered
                await post_directed_message(host, context_id, "Cancel this activation.")
                cancelled = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context_id,
                    predicate=lambda state: (operation := _activation(state))
                    is not None
                    and operation.outcome is OperationOutcome.CANCELLED,
                    what="the Agent cancellation to settle its activation",
                )
                evidence = _activation(cancelled)
                assert evidence is not None
                gate.release.set()
                if cancel_after_ack:
                    completion_release.set()
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await completion_finished.wait()
                final = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context_id,
                    predicate=lambda state: len(state.sends) == 2
                    and all(record.delivered for record in state.sends),
                    what="the observer to retain the confirmation acknowledgement and deliver the follow-up",
                )
                assert (
                    final.operation(evidence.operation_id).outcome
                    is OperationOutcome.CANCELLED
                )
                result = await wait_for_store_completion(
                    host.store_root, SdkContextId(str(context_id))
                )
                assert isinstance(result, Success), result
                report = await read_written_json_object(
                    root, context_id, context="cancelled IM activation"
                )
                assert report["cancelled_get_failed"] is True
                assert gate.counter.read_text().splitlines() == ["send", "send"]
                assert [request.text for request in gate.requests] == [
                    "You can chat here now.",
                    "Delivery after cancellation.",
                ]
            finally:
                gate.release.set()
                completion_release.set()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("cut", "outcome", "upgraded"),
    [
        ("acknowledged", OperationOutcome.SUCCEEDED, False),
        ("attempting", OperationOutcome.OUTCOME_UNKNOWN, False),
        # The Message is committed and its send has not started.
        ("posted", OperationOutcome.SUCCEEDED, False),
        # A Handle an earlier Run holds is read after its Builtins changed.
        ("acknowledged", OperationOutcome.SUCCEEDED, True),
    ],
)
async def test_restart_uses_the_committed_delivery_outcome_without_resending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cut: str,
    outcome: OperationOutcome,
    upgraded: bool,
) -> None:
    root = tmp_path / f"restart-{cut}"
    async with scripted_inference(
        root, monkeypatch, (_SETUP, _STAGE, _ACTIVATE, _RETAINED_INPUT, _REPORT)
    ):
        evidence = _CrashEvidence.model_validate_json(
            await kill_host_at_cut(_host_at_delivery_cut, root, cut)
        )
        counter = root.parent / f"{root.name}-send-count"
        before = [] if cut == "posted" else ["send"]
        assert counter.read_text().splitlines() == before
        gate = _SendGate(counter, hold=False)
        _install_provider(monkeypatch, gate)
        if upgraded:
            shipped = canonical_builtin_plugin_packages()
            edited = builtins_with_edited_source(
                tmp_path / "upgraded",
                shipped,
                frozenset(str(item.manifest.name) for item in shipped),
            )
            ship_builtins(monkeypatch, tmp_path / "upgraded", edited)
        async with open_lane_host(root) as host:
            resumed = await host.http.get(f"/ui-api/v1/contexts/{evidence.context_id}")
            assert resumed.status_code == 200, resumed.text
            recovered = await wait_for_context_state(
                host_server_state(host.app),
                context_id=evidence.context_id,
                predicate=lambda state: state.operation(evidence.operation_id).outcome
                is outcome,
                what="the delivery observer to recover the pending activation from canonical evidence",
            )
            activation = recovered.operation(evidence.operation_id)
            assert activation.outcome is outcome
            [delivery] = [
                record
                for record in recovered.sends
                if record.message_id == evidence.message_id
            ]
            assert delivery.operation.outcome is outcome
            assert delivery.delivery.attempts == 1
            # The recovered activation's end wakes the Agent, which reads it. An
            # idle Context drops its history, so the complete state is asked.
            runtime = host_server_state(host.app).services.runtime
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not any(
                    operation.request.name == "file.write"
                    and operation.outcome is OperationOutcome.SUCCEEDED
                    for operation in (
                        await view_context(runtime, evidence.context_id)
                    ).operations
                ):
                    await anyio.sleep(0.05)
            result = await wait_for_store_completion(
                host.store_root, SdkContextId(str(evidence.context_id))
            )
            assert isinstance(result, Success), result
            report = await read_written_json_object(
                root,
                evidence.context_id,
                context="recovered IM activation",
            )
            assert report == (
                {"failed": True}
                if cut == "attempting"
                else {"status": "connected", "verified": True}
            )
        assert counter.read_text().splitlines() == ["send"]


@pytest.mark.anyio
async def test_restart_consumes_a_discovery_source_after_its_context_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "restart-discovery-receipt"
    async with scripted_inference(
        root, monkeypatch, (_SETUP, _STAGE, _ACTIVATE, _CLOSE)
    ):
        evidence = _SourceCrashEvidence.model_validate_json(
            await kill_host_at_cut(_host_at_delivery_cut, root, "source_committed")
        )
        gate = _SendGate(root.parent / f"{root.name}-send-count", hold=False)
        _install_provider(monkeypatch, gate)
        consumed = asyncio.Event()
        original = IMDiscoverySource.consume

        async def consume_and_observe(source, record, context_id, command_id, receipt):
            await original(source, record, context_id, command_id, receipt)
            if str(record.header.source_key) == evidence.source_key:
                consumed.set()

        monkeypatch.setattr(IMDiscoverySource, "consume", consume_and_observe)
        async with open_lane_host(root) as host:
            resumed = await host.http.get(f"/ui-api/v1/contexts/{evidence.context_id}")
            assert resumed.status_code == 200, resumed.text
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await consumed.wait()
            runtime = host_server_state(host.app).services.runtime
            state = await view_context(runtime, evidence.context_id)
            assert (
                sum(
                    isinstance(message.content, TextMessageContent)
                    and message.content.text == "Discover this test conversation."
                    for message in state.messages
                )
                == 1
            )
            assert not any(
                str(record.header.source_key) == evidence.source_key
                for record in runtime.state.gateways.im_discoveries
            )


@pytest.mark.anyio
@pytest.mark.parametrize("cancel_before_admission", [False, True])
async def test_discovery_admission_observes_its_pending_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_before_admission: bool
) -> None:
    root = tmp_path / "cancel-preserved-discovery"
    gate = _SendGate(tmp_path / "cancel-discovery-send-count", hold=True)
    _install_provider(monkeypatch, gate)
    release = asyncio.Event()
    original_replay = IMDiscoverySource.replay_available
    turns = (
        _SETUP,
        _STAGE,
        _ACTIVATE,
        *(() if cancel_before_admission else (_RETAINED_INPUT,)),
        _CLOSE,
    )
    async with scripted_inference(root, monkeypatch, turns) as inference:
        inference.answer_when("Cancel the pending connection.", _CANCEL)
        async with open_lane_host(root) as host:
            runtime = host_server_state(host.app).services.runtime

            # Every admission reads replay availability before it routes, so
            # holding it here holds every admission, whenever the attach lands.
            async def replay_after_release(source, record):
                if not release.is_set():
                    return False
                return await original_replay(source, record)

            monkeypatch.setattr(
                IMDiscoverySource, "replay_available", replay_after_release
            )
            try:
                context_id = await _start_parked_activation(
                    host, gate, source_held=True
                )
                retained_before = runtime.state.gateways.im_discoveries
                assert len(retained_before) == 1
                if cancel_before_admission:
                    await post_directed_message(
                        host, context_id, "Cancel the pending connection."
                    )
                    await wait_for_context_state(
                        host_server_state(host.app),
                        context_id=context_id,
                        predicate=lambda state: (operation := _activation(state))
                        is not None
                        and operation.outcome is OperationOutcome.CANCELLED,
                        what="cancellation before the first-message admission hold",
                    )
                release.set()
                gate.release.set()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await gate.entered.wait()
                (adapter,) = gate.adapters
                adapter.consumed.clear()
                adapter.inbound.put_nowait(
                    IMEvent(
                        chat_id=_CHAT,
                        sender_id="ou_interruption",
                        sender_name="Test person",
                        text="Discover this test conversation.",
                        message_id="om_discovery",
                        chat_type=IMChatType.DIRECT,
                        raw={},
                    )
                )
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await adapter.consumed.wait()
                state = await view_context(runtime, context_id)
                assert sum(
                    isinstance(message.content, TextMessageContent)
                    and message.content.text == "Discover this test conversation."
                    for message in state.messages
                ) == (0 if cancel_before_admission else 1)
                assert runtime.state.gateways.im_discoveries == (
                    retained_before if cancel_before_admission else ()
                )
                fresh = IMEvent(
                    chat_id=_CHAT,
                    sender_id="ou_interruption",
                    sender_name="Test person",
                    text="Fresh input after the connection attempt.",
                    message_id="om_after_attempt",
                    chat_type=IMChatType.DIRECT,
                    raw={},
                )
                for _ in range(2):
                    adapter.consumed.clear()
                    adapter.inbound.put_nowait(fresh)
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await adapter.consumed.wait()
                state = await view_context(runtime, context_id)
                assert (
                    sum(
                        isinstance(message.content, TextMessageContent)
                        and message.content.text == fresh.text
                        for message in state.messages
                    )
                    == 1
                )
                assert runtime.state.gateways.im_discoveries == (
                    retained_before if cancel_before_admission else ()
                )

            finally:
                release.set()
                gate.release.set()


@pytest.mark.anyio
async def test_a_message_refused_for_a_damaged_row_is_stated_once_until_one_is_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "damaged-receiver"
    gate = _SendGate(tmp_path / "damaged-receiver-send-count", hold=True)
    _install_provider(monkeypatch, gate)
    refusals = captured_refusals(monkeypatch)
    turns = (_SETUP, _STAGE, _ACTIVATE, _RETAINED_INPUT, _LEAVE_NO_WORK)
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            context_id = await _start_parked_activation(host, gate)
            gate.release.set()

            async def rested() -> None:
                # An Inference that starts meanwhile would read the damaged row.
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context_id,
                    predicate=lambda state: (operation := _activation(state))
                    is not None
                    and operation.outcome is OperationOutcome.SUCCEEDED
                    and state.active_inference is None
                    and not state.open_inputs
                    and not state.open_code_runs
                    and not state.open_work
                    and len(state.code_run_ends) == len(turns),
                    what="the activation and its final WorkItem to finish",
                )

            await rested()
            (adapter,) = gate.adapters

            async def say(text: str) -> None:
                adapter.consumed.clear()
                adapter.inbound.put_nowait(
                    IMEvent(
                        chat_id=_CHAT,
                        sender_id="ou_interruption",
                        sender_name="Test person",
                        title="Release room",
                        text=text,
                        message_id=f"om_{text}",
                        chat_type=IMChatType.DIRECT,
                        raw={},
                    )
                )
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await adapter.consumed.wait()

            async with damaged_rows(root, context_id, CONFIGURATION.name):
                await say("first-refused")
                await say("second-refused")
            assert len(refusals) == 1, [item.summary for item in refusals]
            stated = refusals[0]
            assert stated.context_id == context_id
            assert "'Release room' on the feishu connection 'work'" in stated.summary
            assert "a stored record it needs is damaged" in stated.summary
            assert "refused" not in stated.summary

            await say("taken")
            await rested()
            assert len(refusals) == 1
            async with damaged_rows(root, context_id, CONFIGURATION.name):
                await say("third-refused")
            assert len(refusals) == 2

            state = await view_context(
                host_server_state(host.app).services.runtime, context_id
            )
            said = [
                message.content.text
                for message in state.messages
                if isinstance(message.content, TextMessageContent)
            ]
            assert "taken" in said
            assert not [text for text in said if text.endswith("-refused")]
            # Nothing was answered into the chat: only the greeting was sent.
            assert len(gate.requests) == 1
