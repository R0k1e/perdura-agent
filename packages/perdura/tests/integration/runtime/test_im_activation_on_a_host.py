"""A real Host activates only a discovered, explicitly granted Feishu chat.

Provider registration and transport are controlled external edges. Account and
counterpart authority come from exact current metadata through the operator API.
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import RunOutcomeStatus, wait_for_context_completion
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.im_activation import (
    BOT_FIRST_ACTIVATE_TURN,
    DELAYED_ACTIVATE_TURN,
    DELAYED_REPORT_TURN,
    FIRST_MESSAGE,
    PARKED_MARKER,
    SCAN_TURN,
    SCANNED_ACTIVATE_TURN,
    SCANNED_REPORT_TURN,
    SCANNER_OPEN_ID,
    SETTLED_MARKER,
    SPARE_SETUP_TURN,
    TYPED_ACTIVATE_TURN,
    TYPED_REPORT_TURN,
    TYPED_SETUP_TURN,
    FeishuDouble,
    activation_host,
    install_feishu_doubles,
    marked,
)
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    json_object,
    read_written_json_object,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.gateway import (
    IMAccountPermissionIdentity,
    IMEvent,
    IMSendStatus,
)
from perdura.abi.plugin.permission import (
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
)
from perdura.app.im_discovery_source import IMDiscoverySource
from perdura.kernel.communication.messages import (
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.communication.models import ImEndpointDescriptor, TextMessageContent
from perdura.kernel.delivery.sends import sends
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.gateway")


async def _run(
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    turns: tuple[ExecutePythonTurn, ...],
    report_turn: ExecutePythonTurn,
    first_message: IMEvent | None,
    scans: bool,
    delayed_send: bool = False,
    bot_first: bool = False,
    first_during_greeting: bool = False,
    duplicate_discovery: bool = False,
    pause_consumption: bool = False,
) -> tuple[JsonObject, list[FeishuDouble]]:
    scanned = threading.Event()
    source_committed = asyncio.Event()
    source_release = asyncio.Event()
    original_consume = IMDiscoverySource.consume
    if pause_consumption:

        async def consume_after_gate(source, record, context_id, command_id, receipt):
            source_committed.set()
            await source_release.wait()
            await original_consume(source, record, context_id, command_id, receipt)

        monkeypatch.setattr(IMDiscoverySource, "consume", consume_after_gate)
    doubles = install_feishu_doubles(monkeypatch, scanned)
    async with activation_host(store_root, monkeypatch, turns, report_turn) as (
        host,
        inference,
    ):
        client = host.sdk
        created = await client.contexts.create(
            ContextCreateRequest(
                instructions="connect feishu",
                spec=ContextCreateSpec(
                    model_id=SCRIPTED_MODEL_ID,
                    mcp_servers=[],
                ),
            ),
            idempotency_key=IdempotencyKey("im-activation"),
        )
        assert isinstance(created, Success), created
        context_id = ContextId(str(created.unwrap().context_id))
        if scans:
            await marked(store_root, context_id, SETTLED_MARKER)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(context_id),
                predicate=lambda current: len(current.code_runs.settled)
                >= len(turns) - 1
                and current.code_runs.active_inference() is None,
                what="the code that settles the scanned setup to end",
            )
            scanned.set()
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(context_id),
                predicate=lambda current: any(
                    admission.account.profile_name == "work"
                    for configuration in current.record.declarations.plugin_configurations
                    if str(configuration.name) == "feishu"
                    for admission in configuration.credential_admissions
                ),
                what="the scanned account to be configured",
            )
            # The person scanned; asking for the activation wakes the Agent.
            await post_directed_message(
                host, str(context_id), "Activate the scanned profile."
            )
        ready = await anyio.to_thread.run_sync(
            inference.activation_requested.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        snapshot = host_server_state(host.app).services.runtime.resident_state(
            context_id
        )
        assert ready, [n.text for n in snapshot.code_runs.notes]
        [account] = [
            admission.account
            for configuration in snapshot.record.declarations.plugin_configurations
            if str(configuration.name) == "feishu"
            for admission in configuration.credential_admissions
            if admission.account.profile_name == "work"
        ]
        work = next(
            double for double in doubles if double.app_id == account.account_identity
        )
        assert work.permission_identity == IMAccountPermissionIdentity(
            principal=account.account_identity, service=account.service_identity
        )
        assert work.sent == []
        assert work.greeted == []
        if delayed_send:
            work.send_release.clear()
        assert not any(
            isinstance(endpoint.endpoint.descriptor, ImEndpointDescriptor)
            and endpoint.endpoint.descriptor.platform == "feishu"
            for endpoint in snapshot.communication.endpoints
        )
        assert not any(
            operation.request.name == "im.activation"
            for operation in snapshot.operations.operations
        )
        discovery = first_message or FIRST_MESSAGE.model_copy(
            update={"sender_id": SCANNER_OPEN_ID, "message_id": "om_scanner-first"}
        )
        if not bot_first:
            work.inbound.put_nowait(discovery)
            await asyncio.wait_for(
                work.ingress_consumed.wait(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            if duplicate_discovery:
                work.ingress_consumed.clear()
                work.inbound.put_nowait(discovery)
                await asyncio.wait_for(
                    work.ingress_consumed.wait(),
                    timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                )
            before_authorization = host_server_state(
                host.app
            ).services.runtime.resident_state(context_id)
            assert not any(
                isinstance(message.content, TextMessageContent)
                and message.content.text == discovery.text
                for message in before_authorization.communication.all_messages()
            )
        counterpart = MessagingCounterpartPermissionObject(
            instance_id=account.instance_id,
            account=account,
            counterpart_kind=MessagingCounterpartKind.CHAT,
            counterpart_id=discovery.chat_id,
        )
        current = await host.http.get(f"/ui-api/v1/contexts/{context_id}/permissions")
        assert current.status_code == 200, current.text
        granted = await host.http.patch(
            f"/ui-api/v1/contexts/{context_id}/permissions",
            headers={"Idempotency-Key": "grant-exact-feishu-account-and-chat"},
            json={
                "expected_revision": current.json()["revision"],
                "permissions": {
                    "rules": [
                        {
                            "object": target.model_dump(mode="json"),
                            "level": "read_write",
                            "lifetime": "task",
                        }
                        for target in (
                            (account,) if bot_first else (account, counterpart)
                        )
                    ]
                },
            },
        )
        assert granted.status_code == 200, granted.text
        inference.activation_released.set()
        if pause_consumption:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await source_committed.wait()
            committed = host_server_state(host.app).services.runtime.resident_state(
                context_id
            )
            assert (
                sum(
                    isinstance(message.content, TextMessageContent)
                    and message.content.text == discovery.text
                    for message in committed.communication.all_messages()
                )
                == 1
            )
            work.ingress_consumed.clear()
            work.inbound.put_nowait(discovery)
            source_release.set()
            await asyncio.wait_for(
                work.ingress_consumed.wait(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
        await marked(
            store_root,
            context_id,
            PARKED_MARKER,
            unexpected_report=inference.report_requested,
        )
        if delayed_send:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await work.send_entered.wait()
            pending = host_server_state(host.app).services.runtime.resident_state(
                context_id
            )
            (pending_activation,) = [
                operation
                for operation in pending.operations.operations
                if operation.request.name == "im.activation"
            ]
            assert pending_activation.outcome is None, pending_activation.error
            assert pending_activation.result is None
            assert (len(work.greeted) if bot_first else len(work.sent)) == 1
            assert work.receipts == []
            if first_during_greeting:
                work.inbound.put_nowait(discovery)
                await work.ingress_consumed.wait()
            subscription = host_server_state(host.app).services.runtime.subscribe(
                context_id
            )
            try:
                work.send_release.set()
                while True:
                    state = host_server_state(host.app).services.runtime.resident_state(
                        context_id
                    )
                    if any(
                        operation.request.name == "im.activation"
                        and operation.outcome is not None
                        for operation in state.operations.operations
                    ):
                        break
                    await subscription.receive()
            finally:
                with anyio.CancelScope(shield=True):
                    await subscription.aclose()
        subscription = host_server_state(host.app).services.runtime.subscribe(
            context_id
        )
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while True:
                    state = host_server_state(host.app).services.runtime.resident_state(
                        context_id
                    )
                    if any(
                        operation.request.name == "im.activation"
                        and operation.outcome is not None
                        for operation in state.operations.operations
                    ):
                        break
                    await subscription.receive()
        finally:
            with anyio.CancelScope(shield=True):
                await subscription.aclose()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            reporting = await anyio.to_thread.run_sync(
                inference.report_requested.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            assert reporting
            bound = host_server_state(host.app).services.runtime.resident_state(
                context_id
            )
            destinations = [
                endpoint.endpoint
                for endpoint in bound.communication.endpoints
                if isinstance(endpoint.endpoint.descriptor, ImEndpointDescriptor)
                and endpoint.endpoint.descriptor.platform == account.platform
                and endpoint.endpoint.descriptor.connection == account.profile_name
                and endpoint.endpoint.descriptor.session == discovery.chat_id
            ]
            (destination,) = destinations
            assert isinstance(destination.descriptor, ImEndpointDescriptor)
            assert destination.descriptor.profile_owner == account.owner
            assert destination.descriptor.profile_id is not None
            assert destination.descriptor.owner_context_id == context_id
            (activation_operation,) = [
                operation
                for operation in bound.operations.operations
                if operation.request.name == "im.activation"
                and operation.result is not None
            ]
            assert activation_operation.result is not None
            activation_result = json_object(
                activation_operation.result.value, context="immutable activation result"
            )
            verification_message_id = activation_result["verification_message_id"]
            assert isinstance(verification_message_id, str) and verification_message_id
            subscription = host_server_state(host.app).services.runtime.subscribe(
                context_id
            )
            try:
                while True:
                    verified = host_server_state(
                        host.app
                    ).services.runtime.resident_state(context_id)
                    deliveries = [
                        delivery
                        for delivery in sends(verified.current_operations).values()
                        if delivery.message_id == verification_message_id
                    ]
                    assert len(deliveries) <= 1, deliveries
                    if deliveries:
                        verification = deliveries[0]
                        assert verification.progress != "abandoned", (
                            verification.operation.model_dump_json()
                        )
                        if verification.delivered:
                            break
                    await subscription.receive()
            finally:
                with anyio.CancelScope(shield=True):
                    await subscription.aclose()
            if not bot_first:
                assert verification.delivery.endpoint_id == destination.endpoint_id
            assert isinstance(verification.delivery.provider_target, ImDeliveryTarget)
            if bot_first:
                assert verification.delivery.provider_target.chat_id is None
                assert (
                    verification.delivery.provider_target.setup_person
                    == SCANNER_OPEN_ID
                )
            else:
                assert (
                    verification.delivery.provider_target.chat_id == discovery.chat_id
                )
            assert (
                verification.delivery.provider_target.profile_id
                == destination.descriptor.profile_id
            )
            assert verification.delivery.provider_target.profile_owner == account.owner
            assert isinstance(
                verification.delivery.provider_target.binding,
                PreparedAccountDeliveryBinding,
            )
            assert verification.delivery.provider_target.binding.account == account
            assert verification.delivery.attempts == 1
            assert verification.receipt is not None
            if bot_first:
                assert work.sent == []
                assert work.greeted == [SCANNER_OPEN_ID]
                assert len(work.greeting_receipts) == 1
                assert (
                    verification.receipt.receipt_id
                    == work.greeting_receipts[0].message_id
                )
                assert verification.receipt.im_conversation_id == discovery.chat_id
            else:
                assert len(work.sent) == len(work.receipts) == 1
                assert work.receipts[0].status is IMSendStatus.SENT
                assert (
                    verification.receipt.receipt_id
                    == work.receipts[0].message_ref.message_id
                )
            assert verification.receipt.refused_recipients == ()
            (greeting,) = [
                message
                for message in verified.communication.all_messages()
                if message.message_id == verification_message_id
            ]
            assert isinstance(greeting.content, TextMessageContent)
            verification_text = greeting.content.text
            if bot_first:
                assert work.greeting_texts == [verification_text]
            else:
                assert work.sent[0].text == verification_text
                assert work.sent[0].chat_id == discovery.chat_id
            # Discovery does not bind delivery or promise replay. This distinct
            # event traverses the actual adapter only after canonical binding.
            if duplicate_discovery:
                work.ingress_consumed.clear()
                work.inbound.put_nowait(discovery)
                await asyncio.wait_for(
                    work.ingress_consumed.wait(),
                    timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                )
            incoming = discovery.model_copy(
                update={
                    "message_id": f"{discovery.message_id}-after-binding",
                    "text": discovery.text + " after binding",
                }
            )
            work.ingress_consumed.clear()
            work.inbound.put_nowait(incoming)
            await work.ingress_consumed.wait()
            inference.report_released.set()
            completed = await wait_for_context_completion(
                client, SdkContextId(str(context_id))
            )
        if not isinstance(completed, Success):
            observed = host_server_state(host.app).services.runtime.resident_state(
                context_id
            )
            raise AssertionError(
                (
                    completed,
                    [(run.phase.value, repr(run.error)) for run in observed.runs],
                    [repr(step.terminal) for step in observed.steps],
                )
            )
        assert completed.unwrap().status is RunOutcomeStatus.RETURNED, (
            completed.unwrap()
        )
        settled = host_server_state(host.app).services.runtime.resident_state(
            context_id
        )
        received = [
            message
            for message in settled.communication.all_messages()
            if isinstance(message.content, TextMessageContent)
            and message.content.text == incoming.text
        ]
        assert len(received) == 1, json.dumps(
            {
                "incoming": incoming.model_dump(mode="json"),
                "communication": settled.communication.model_dump(mode="json"),
                "activations": [
                    operation.model_dump(mode="json")
                    for operation in settled.operations.operations
                    if operation.request.name == "im.activation"
                ],
                "instructions": completed.unwrap().model_dump(mode="json"),
            }
        )
        assert received[0].sender_endpoint_id == destination.endpoint_id
        discovered_messages = [
            message
            for message in settled.communication.all_messages()
            if isinstance(message.content, TextMessageContent)
            and message.content.text == discovery.text
        ]
        assert len(discovered_messages) == (
            1 if first_during_greeting or not bot_first else 0
        )
        assert (
            sum(
                operation.request.name == "im.activation"
                for operation in settled.operations.operations
            )
            == 1
        )
        report = await read_written_json_object(
            store_root,
            context_id,
            context="IM activation report",
        )
        assert report.pop("verification_message_id") == verification_message_id
        assert (
            work.greeting_texts.count(verification_text)
            if bot_first
            else sum(request.text == verification_text for request in work.sent)
        ) == 1
    return report, doubles


@pytest.mark.anyio
async def test_explicit_discovered_conversation_retains_ingress_and_verification_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report, doubles = await _run(
        tmp_path / "instance",
        monkeypatch,
        turns=(TYPED_SETUP_TURN, TYPED_ACTIVATE_TURN),
        report_turn=TYPED_REPORT_TURN,
        first_message=FIRST_MESSAGE,
        scans=False,
    )

    assert report == {
        "activation_refusals": ["missing", "unknown"],
        "status": "connected",
        "session": "oc_direct",
        "verification_delivered": True,
    }
    assert [double.greeted for double in doubles] == [[]]


@pytest.mark.anyio
async def test_scanned_profile_attaches_only_the_explicitly_granted_discovered_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report, doubles = await _run(
        tmp_path / "instance",
        monkeypatch,
        turns=(SPARE_SETUP_TURN, SCAN_TURN, SCANNED_ACTIVATE_TURN),
        report_turn=SCANNED_REPORT_TURN,
        first_message=None,
        scans=True,
    )

    assert "error" not in report, report
    assert report["activation_refusals"] == ["unknown"]
    assert report["trace"] == [
        ["spare", "completed"],
        ["challenge", "waiting_for_scan"],
        ["setup", "completed"],
    ]
    assert (
        report["status"],
        report["session"],
        report["setup_person_conversation"],
        report["sent"],
    ) == ("connected", "oc_direct", False, True)
    work = next(double for double in doubles if double.app_id == "cli_scanned")
    spare = next(double for double in doubles if double.app_id == "cli_spare")
    assert work.greeted == []
    assert spare.greeted == []
    assert {request.chat_id for request in work.sent} == {"oc_direct"}


@pytest.mark.anyio
async def test_an_activation_has_no_outcome_until_its_provider_acknowledges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report, doubles = await _run(
        tmp_path / "instance",
        monkeypatch,
        turns=(TYPED_SETUP_TURN, DELAYED_ACTIVATE_TURN),
        report_turn=DELAYED_REPORT_TURN,
        first_message=FIRST_MESSAGE,
        scans=False,
        delayed_send=True,
    )
    assert report == {
        "pending_wait_expired": True,
        "activation_refusals": ["missing", "unknown"],
        "status": "connected",
        "session": "oc_direct",
        "verification_delivered": True,
    }
    assert sum(len(double.sent) for double in doubles) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("first_during_greeting", [False, True])
async def test_a_scanned_profile_greets_its_person_and_advances_without_a_dashboard_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_during_greeting: bool
) -> None:
    report, doubles = await _run(
        tmp_path / "instance",
        monkeypatch,
        turns=(SPARE_SETUP_TURN, SCAN_TURN, BOT_FIRST_ACTIVATE_TURN),
        report_turn=SCANNED_REPORT_TURN,
        first_message=None,
        scans=True,
        bot_first=True,
        delayed_send=first_during_greeting,
        first_during_greeting=first_during_greeting,
    )
    assert "error" not in report, report
    assert report["activation_refusals"] == []
    assert report["status"] == "connected"
    assert report["session"] == "oc_direct"
    assert report["setup_person_conversation"] is True
    assert report["sent"] is True
    work = next(double for double in doubles if double.app_id == "cli_scanned")
    assert work.greeted == [SCANNER_OPEN_ID]
    assert len(work.sent) == 1
    assert work.sent[0].chat_id == "oc_direct"


@pytest.mark.anyio
async def test_a_discovery_source_is_delivered_once_across_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report, _ = await _run(
        tmp_path / "instance",
        monkeypatch,
        turns=(TYPED_SETUP_TURN, TYPED_ACTIVATE_TURN),
        report_turn=TYPED_REPORT_TURN,
        first_message=FIRST_MESSAGE,
        scans=False,
        duplicate_discovery=True,
    )
    assert report["status"] == "connected"
    assert report["verification_delivered"] is True


@pytest.mark.anyio
async def test_a_context_receipt_precedes_consuming_its_discovery_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report, _ = await _run(
        tmp_path / "instance",
        monkeypatch,
        turns=(TYPED_SETUP_TURN, TYPED_ACTIVATE_TURN),
        report_turn=TYPED_REPORT_TURN,
        first_message=FIRST_MESSAGE,
        scans=False,
        duplicate_discovery=True,
        pause_consumption=True,
    )
    assert report["status"] == "connected"
    assert report["verification_delivered"] is True
