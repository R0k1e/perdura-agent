"""Vendor onboarding traverses real Host preparation and operator authority.

The only external substitutes are the scripted model and loopback mail servers.
No provider, permission resolver, preparation binding or delivery queue is mocked.
"""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.host_context_observation import (
    describe_context_progress,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_mail_servers import ScriptedIMAPServer, ScriptedSMTPServer
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    OperationAuthorizationState,
    OperationOutcome,
    OperationPhase,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    MessagingCounterpartPermissionObject,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.messages import EmailDeliveryTarget
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.models import DeliveryPhase
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId
from perdura.sdk import ChannelId, IdempotencyKey, MessageRequest
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.gateway")]

_SUPPLIER = "supplier@example.test"
_REVIEWER = "reviewer@example.test"
_PARENT = "<supplier-introduction@example.test>"
_MAIL_SECRET = "scratch-vendor-mailbox-only"  # pragma: allowlist secret
_MATERIAL = "Supplier: supplier@example.test\nDelivery terms: net thirty days.\n"
_REPLY_FILE = b"Vendor onboarding agreement, synthetic fixture.\n"
_BLOCKED_FILE = b"Reviewer-only supporting evidence, synthetic fixture.\n"
_INBOUND = (
    f"From: Supplier <{_SUPPLIER}>\r\n"
    "To: agent@example.test\r\n"
    "Subject: Vendor onboarding\r\n"
    f"Message-ID: {_PARENT}\r\n"
    "References: <earlier-supplier@example.test>\r\n"
    "Content-Type: text/plain; charset=utf-8\r\n\r\n"
    "Please return the onboarding agreement.\r\n"
).encode()


def _cards(state: ContextState) -> tuple[PostedCommunicationMessage, ...]:
    return tuple(
        message
        for message in state.communication.messages
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
    )


async def _select_model(host: LaneHost, owner: str) -> None:
    path = f"/ui-api/v1/contexts/{owner}/settings"
    current = await host.http.get(path)
    assert current.status_code == 200, current.text
    selected = await host.http.patch(
        path,
        json={
            "expected_revision": current.json()["revision"],
            "patch": {"models": {"default_model_id": SCRIPTED_MODEL_ID}},
        },
        headers=headers("vendor-model", "vendor-model"),
    )
    assert selected.status_code == 200, selected.text
    [model] = [
        field
        for field in selected.json()["fields"]
        if field["key"] == "models.default_model_id"
    ]
    assert model["effective_value"] == SCRIPTED_MODEL_ID, model


async def _accepted_mail(
    host: LaneHost, owner: str, smtp: ScriptedSMTPServer, count: int, *, what: str
) -> None:
    def email_records(state: ContextState):
        return tuple(
            item
            for item in state.delivery.deliveries
            if isinstance(item.provider_target, EmailDeliveryTarget)
        )

    try:
        observed = await wait_for_context_state(
            host_server_state(host.app),
            context_id=owner,
            what=what,
            predicate=lambda state: any(
                item.last_error is not None for item in email_records(state)
            )
            or (
                len(email_records(state)) == count
                and all(
                    item.phase is DeliveryPhase.SUCCEEDED
                    for item in email_records(state)
                )
            ),
        )
    except AssertionError as error:
        raise AssertionError(
            f"{what}: {describe_context_progress(host_server_state(host.app).services.runtime.resident_state(ContextId(owner)))}"
        ) from error
    records = email_records(observed)
    assert len(records) == count and all(
        item.phase is DeliveryPhase.SUCCEEDED for item in records
    ), what + ": " + json.dumps([item.model_dump(mode="json") for item in records])
    await smtp.until(lambda: len(smtp.accepted_messages) == count, what=what)


async def _instruct(host: LaneHost, owner: str, instructions: str, key: str) -> None:
    path = f"/ui-api/v1/contexts/{owner}"
    current = await host.http.get(path)
    assert current.status_code == 200, current.text
    response = await host.http.patch(
        path,
        json={
            "expected_revision": current.json()["revision"],
            "instructions": instructions,
        },
        headers=headers(key, key),
    )
    assert response.status_code == 200, response.text


async def _configure_mail(
    host: LaneHost, owner: str, imap: ScriptedIMAPServer, smtp: ScriptedSMTPServer
) -> None:
    # The operator submits the synthetic secret. It never appears in model code.
    response = await host.http.post(
        "/ui-api/v1/plugins/email/im/sessions",
        json={
            "platform": "email",
            "name": "vendor",
            "owner": {"scope": "context", "owner_id": owner},
            "fields": {
                "email_address": "agent@example.test",
                "username": "agent@example.test",
                "password": _MAIL_SECRET,
                "imap_host": "127.0.0.1",
                "imap_port": str(imap.port),
                "imap_security": "none",
                "smtp_host": "127.0.0.1",
                "smtp_port": str(smtp.port),
                "smtp_security": "none",
            },
        },
        headers=headers("vendor-mail-profile", "vendor-mail-profile"),
    )
    assert response.status_code == 200, response.text
    session = response.json()["session_id"]
    # The existing event stream completes on a terminal state; there is no timer polling.
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        events = await host.http.get(
            f"/ui-api/v1/plugins/email/im/session-events/{session}"
        )
    assert events.status_code == 200, events.text
    statuses = [
        json.loads(line.removeprefix("data: "))
        for line in events.text.splitlines()
        if line.startswith("data: ")
    ]
    assert statuses and statuses[-1]["state"] == "completed", json.dumps(
        statuses, ensure_ascii=False
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent reads synthetic workspace files and uses real mail and Work Handles without launching commands.",
)
def _script(folder: Path):
    refused = """from perdura.abi.execution.syscall import OperationFailed
async def refused_send(**kwargs):
    try:
        await account.send(**kwargs)
    except OperationFailed as failure:
        assert failure.error.code == "object_permission_denied", failure.error
        return failure.error.details["requirements"]
    raise AssertionError("An unauthorized recipient reached its transport")
"""
    # Each turn ends its Step idle until the operator's next message.
    park = "\nawait suspend()"
    return (
        execute_python_turn(
            "Read supplier materials and connect the mailbox after its card.",
            f"from pathlib import Path\nmaterials = Path({str(folder / 'supplier.txt')!r}).read_text()\nassert 'net thirty' in materials\nprint(materials)\n"
            + """onboarding = await work.create(goal="Complete vendor onboarding", refs=[me.mailbox[0][0]], done_when=["Supplier correspondence delivered"])
await onboarding.start()
account = await comms.email.connect("vendor")
"""
            + park,
        ),
        execute_python_turn(
            "Read supplier mail and check normalized recipient authority.",
            refused
            + """original = await account.open("INBOX", "7")
message = await original.read()
assert "return the onboarding" in message["text"]
first = await refused_send(subject="Onboarding", to="supplier@example.test", body="Ready")
second = await refused_send(subject="Onboarding", to="SUPPLIER@example.test", body="Ready")
assert first == second"""
            + park,
        ),
        execute_python_turn(
            "An explicit recipient revocation still refuses delivery.",
            'await refused_send(subject="Onboarding", to="supplier@example.test", body="Ready")'
            + park,
        ),
        execute_python_turn(
            "A revised goal sends only after the blocking rule itself changes.",
            'await account.send(subject="Revised onboarding", to="supplier@example.test", body="Ready")'
            + park,
        ),
        execute_python_turn(
            "Reuse supplier authority for a send and a threaded attachment reply.",
            f"""await account.send(subject="Onboarding accepted", to="supplier@example.test", body="Terms accepted")
await original.reply(body="Signed agreement attached", files=[{str(folder / "agreement.txt")!r}])
await refused_send(subject="Reviewer evidence", to="supplier@example.test", cc="reviewer@example.test", body="Review", files=[{str(folder / "reviewer-evidence.txt")!r}])"""
            + park,
        ),
        execute_python_turn(
            "Send only when every recipient is authorized.",
            f'await account.send(subject="Reviewer evidence", to="supplier@example.test", cc="reviewer@example.test", body="Review", files=[{str(folder / "reviewer-evidence.txt")!r}])'
            + park,
        ),
        execute_python_turn(
            "Complete onboarding after mail acceptance.",
            "await onboarding.cancel()\nreturn",
        ),
        execute_python_turn(
            "A new goal cannot reuse the previous recipient task grant.",
            'await refused_send(subject="New onboarding", to="supplier@example.test", body="New goal")\nreturn',
        ),
    )


def _requirements(card: PostedCommunicationMessage):
    request = card.content.request
    assert isinstance(request, ApprovalRequest)
    return tuple(
        requirement
        for permission in request.permissions
        for requirement in permission.requirements
    )


def _operations(state: ContextState, name: str):
    return tuple(
        operation
        for operation in state.operations.operations
        if str(operation.request.name) == name
    )


async def _until(host: LaneHost, owner: str, predicate, what: str) -> ContextState:
    try:
        return await wait_for_context_state(
            host_server_state(host.app),
            context_id=owner,
            predicate=predicate,
            what=what,
        )
    except AssertionError as error:
        raise AssertionError(
            f"{what}: {describe_context_progress(host_server_state(host.app).services.runtime.resident_state(ContextId(owner)))}"
        ) from error


def _awaiting_operation(state: ContextState, name: str):
    return tuple(
        operation
        for operation in _operations(state, name)
        if operation.phase is OperationPhase.REQUEST_COMMITTED
        and operation.authorization is not None
        and operation.authorization.state is OperationAuthorizationState.AWAITING
    )


async def _pending(
    host: LaneHost, owner: str, count: int, what: str, *, operation: str | None = None
) -> ContextState:
    return await _until(
        host,
        owner,
        lambda state: len(_cards(state)) >= count
        and _cards(state)[-1].content.request.waits_for_decision
        and (operation is None or len(_awaiting_operation(state, operation)) == 1),
        what,
    )


async def _settled(
    host: LaneHost,
    owner: str,
    cards: int,
    what: str,
    *,
    after: ContextState | None = None,
) -> ContextState:
    # A message does not start its run synchronously, so the previous settled run
    # still satisfies the phase check. `after` requires a Step the message caused.
    floor = len(after.steps) if after is not None else 0
    state = await _until(
        host,
        owner,
        lambda state: bool(state.runs)
        and len(_cards(state)) == cards
        and len(state.steps) > floor
        and state.runs[-1].phase in SETTLED_RUN_PHASES,
        what,
    )
    assert state.runs[-1].phase is RunPhase.WAITING, describe_context_progress(state)
    return state


async def _answer(
    host: LaneHost,
    owner: str,
    card: PostedCommunicationMessage,
    decision: str,
    rule_changes: list[dict] | None = None,
) -> None:
    response: dict = {"intent": "approval", "decision": decision}
    if rule_changes:
        response["rule_changes"] = rule_changes
    answered = await host.http.post(
        f"/api/v1/contexts/{owner}/channels/messages/respond",
        json={
            "channel_id": str(card.channel_id),
            "reply_to_message_id": str(card.message_id),
            "response": response,
        },
        headers=headers(f"answer-{card.message_id}", f"answer-{card.message_id}"),
    )
    assert answered.status_code == 200, answered.text


def _rule_change(block, *, level: str, lifetime: str) -> dict:
    return {
        "rule_id": block.rule_id,
        "writer_context_id": str(block.writer_context_id),
        "expected_revision": block.writer_revision,
        "level": level,
        "lifetime": lifetime,
        "acknowledged_broader": block.broader,
    }


def _denied_requirement(state: ContextState):
    failures = [
        operation.error
        for operation in state.operations.operations
        if state.operations.origin_step_id(operation) == state.steps[-1].step_id
        and operation.error is not None
        and operation.error.code == "object_permission_denied"
    ]
    assert failures, describe_context_progress(state)
    [requirement] = failures[-1].details["requirements"]
    return PermissionRequirement.model_validate(requirement)


async def _grant(host: LaneHost, owner: str, rules: list[dict], key: str) -> None:
    path = f"/ui-api/v1/contexts/{owner}/permissions"
    current = await host.http.get(path)
    assert current.status_code == 200, current.text
    result = await host.http.patch(
        path,
        json={
            "expected_revision": current.json()["revision"],
            "permissions": {"rules": rules},
        },
        headers=headers(key, key),
    )
    assert result.status_code == 200, result.text


def _rule(target, *, level="read_write", lifetime="task") -> dict:
    return {
        "object": target.model_dump(mode="json"),
        "level": level,
        "lifetime": lifetime,
    }


async def _continue(host: LaneHost, owner: str, key: str) -> None:
    sent = await host.sdk.channels.send_message(
        SdkContextId(owner),
        ChannelId(str(operator_channel_id(ContextId(owner)))),
        MessageRequest(message="Continue the vendor onboarding check."),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(sent, Success), sent


async def test_vendor_onboarding_preserves_object_authority_and_confidentiality(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "supplier-materials"
    folder.mkdir()
    (folder / "supplier.txt").write_text(_MATERIAL, encoding="utf-8")
    (folder / "agreement.txt").write_bytes(_REPLY_FILE)
    (folder / "reviewer-evidence.txt").write_bytes(_BLOCKED_FILE)
    root = tmp_path / "instance"
    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(mailbox={7: _INBOUND}, idle_silent=True) as imap,
    ):
        async with scripted_inference(root, monkeypatch, _script(folder)) as inference:
            async with open_lane_host(root) as host:
                created = await host.http.post(
                    "/ui-api/v1/contexts",
                    json={"name": "Vendor onboarding", "folder": str(folder)},
                    headers=headers("vendor-context", "vendor-context"),
                )
                assert created.status_code == 200, created.text
                owner = created.json()["context_id"]
                await _select_model(host, owner)
                await _configure_mail(host, owner, imap, smtp)
                await _instruct(
                    host,
                    owner,
                    "Onboard the supplier using its materials and mailbox.",
                    "vendor-goal",
                )
                await _continue(host, owner, "vendor-kickoff")
                account_state = await _pending(
                    host,
                    owner,
                    1,
                    "the mailbox card before any connection",
                    operation="email.connect",
                )
                [account_card] = _cards(account_state)
                account_request = account_card.content.request
                assert isinstance(account_request, ApprovalRequest)
                assert account_request.waits_for_decision is True
                assert account_request.blocks == ()
                assert account_request.always_allow == ()
                [account_requirement] = _requirements(account_card)
                account = account_requirement.object
                assert isinstance(account, MessagingAccountPermissionObject)
                assert account_requirement.level is PermissionLevel.READ_WRITE
                assert account.profile_name == "vendor"
                [waiting_connect] = [
                    operation
                    for operation in _operations(account_state, "email.connect")
                    if operation.phase is OperationPhase.REQUEST_COMMITTED
                ]
                assert waiting_connect.outcome is None
                assert waiting_connect.authorization is not None
                assert (
                    waiting_connect.authorization.state
                    is OperationAuthorizationState.AWAITING
                )
                assert smtp.data_exchanges_begun == 0
                await _answer(host, owner, account_card, "always")
                connected = await _settled(
                    host, owner, 1, "the original connection continues once"
                )
                finished_connect = next(
                    operation
                    for operation in _operations(connected, "email.connect")
                    if operation.operation_id == waiting_connect.operation_id
                )
                assert finished_connect.phase is OperationPhase.SETTLED
                assert finished_connect.outcome is OperationOutcome.SUCCEEDED
                [account_grant] = connected.record.declarations.permissions.rules
                assert account_grant.object == account
                assert account_grant.level is PermissionLevel.READ_WRITE
                assert account_grant.lifetime is PermissionRuleLifetime.CONTINUING
                assert (
                    account_grant.provenance
                    is PermissionRuleProvenance.APPROVED_REQUEST
                )
                assert account_grant.owner_context_id == ContextId(owner)
                assert smtp.data_exchanges_begun == 0
                account_rule = _rule(account, lifetime="continuing")
                await _continue(host, owner, "vendor-read")
                supplier_state = await _pending(
                    host,
                    owner,
                    2,
                    "the missing recipient card",
                    operation="email.send",
                )
                assert smtp.data_exchanges_begun == 0
                supplier_card = _cards(supplier_state)[-1]
                assert supplier_card.content.request.blocks == ()
                assert supplier_card.content.request.always_allow == ()
                [supplier_requirement] = _requirements(supplier_card)
                supplier = supplier_requirement.object
                assert isinstance(supplier, MessagingCounterpartPermissionObject)
                assert supplier.counterpart_id == _SUPPLIER
                assert supplier.account == account
                assert supplier_requirement.level is PermissionLevel.READ_WRITE
                [waiting_send] = [
                    operation
                    for operation in _operations(supplier_state, "email.send")
                    if operation.phase is OperationPhase.REQUEST_COMMITTED
                ]
                assert waiting_send.authorization is not None
                assert (
                    waiting_send.authorization.state
                    is OperationAuthorizationState.AWAITING
                )
                await _answer(host, owner, supplier_card, "deny")
                denied = await _settled(
                    host, owner, 2, "a denial ends the send and is not asked again"
                )
                assert _denied_requirement(denied) == supplier_requirement
                assert smtp.data_exchanges_begun == 0
                await _grant(
                    host,
                    owner,
                    [
                        account_rule,
                        _rule(supplier, level="none", lifetime="continuing"),
                    ],
                    "vendor-revoke",
                )
                await _continue(host, owner, "vendor-denied")
                declined = await _settled(
                    host,
                    owner,
                    2,
                    "revocation and the recorded denial do not open another card",
                    after=denied,
                )
                assert _denied_requirement(declined) == supplier_requirement
                assert smtp.data_exchanges_begun == 0
                await _instruct(
                    host,
                    owner,
                    "Resume onboarding with revised terms.",
                    "vendor-revised-goal",
                )
                await _continue(host, owner, "vendor-revised-kickoff")
                revised_state = await _pending(
                    host,
                    owner,
                    3,
                    "the revocation card on the revised goal",
                    operation="email.send",
                )
                assert (
                    revised_state.record.permission_goal_epoch
                    > declined.record.permission_goal_epoch
                )
                assert smtp.data_exchanges_begun == 0
                revision_card = _cards(revised_state)[-1]
                revision_request = revision_card.content.request
                assert isinstance(revision_request, ApprovalRequest)
                assert revision_request.waits_for_decision is True
                [revision_requirement] = _requirements(revision_card)
                assert revision_requirement == supplier_requirement
                [block] = revision_request.blocks
                assert block.object == supplier
                assert block.writer_context_id == ContextId(owner)
                assert block.requesting_context_id == ContextId(owner)
                assert block.level is PermissionLevel.NONE
                [revised_send] = [
                    operation
                    for operation in _operations(revised_state, "email.send")
                    if operation.phase is OperationPhase.REQUEST_COMMITTED
                ]
                assert revised_send.authorization is not None
                assert (
                    revised_send.authorization.state
                    is OperationAuthorizationState.AWAITING
                )
                bare = await host.http.post(
                    f"/api/v1/contexts/{owner}/channels/messages/respond",
                    json={
                        "channel_id": str(revision_card.channel_id),
                        "reply_to_message_id": str(revision_card.message_id),
                        "response": {"intent": "approval", "decision": "approve"},
                    },
                    headers=headers("vendor-bare-grant", "vendor-bare-grant"),
                )
                assert bare.status_code >= 400, bare.text
                assert smtp.data_exchanges_begun == 0
                await _answer(
                    host,
                    owner,
                    revision_card,
                    "always",
                    [_rule_change(block, level="read_write", lifetime="continuing")],
                )
                revised = await _settled(
                    host, owner, 3, "changing the blocking rule continues the send"
                )
                continued = next(
                    operation
                    for operation in _operations(revised, "email.send")
                    if operation.operation_id == revised_send.operation_id
                )
                assert continued.phase is OperationPhase.SETTLED
                assert continued.outcome is OperationOutcome.SUCCEEDED
                [reviewed_rule] = [
                    rule
                    for rule in revised.record.declarations.permissions.rules
                    if rule.id == block.rule_id
                ]
                assert reviewed_rule.level is PermissionLevel.READ_WRITE
                assert reviewed_rule.lifetime is PermissionRuleLifetime.CONTINUING
                await _accepted_mail(
                    host, owner, smtp, 1, what="the revised send after its rule change"
                )
                await _continue(host, owner, "vendor-supplier-send")
                reviewer_state = await _pending(
                    host, owner, 4, "the unrelated reviewer card"
                )
                await _accepted_mail(
                    host,
                    owner,
                    smtp,
                    3,
                    what="supplier send and threaded reply accepted",
                )
                reviewer_card = _cards(reviewer_state)[-1]
                [reviewer_requirement] = _requirements(reviewer_card)
                reviewer = reviewer_requirement.object
                assert isinstance(reviewer, MessagingCounterpartPermissionObject)
                assert reviewer.counterpart_id == _REVIEWER
                assert reviewer.account == account
                blocked_digest = sha256(_BLOCKED_FILE).hexdigest()
                assert all(
                    str(record.digest) != blocked_digest
                    for record in reviewer_state.resources.records
                )
                reply = next(
                    message
                    for message in smtp.accepted_messages
                    if message.parsed.get("In-Reply-To")
                )
                assert reply.recipients == (_SUPPLIER,)
                assert reply.parsed["In-Reply-To"] == _PARENT
                assert _PARENT in reply.parsed["References"]
                attachments = [
                    part for part in reply.parsed.walk() if part.get_filename()
                ]
                assert len(attachments) == 1
                assert attachments[0].get_filename() == "agreement.txt"
                assert attachments[0].get_payload(decode=True) == _REPLY_FILE
                await _answer(host, owner, reviewer_card, "deny")
                refused = await _settled(
                    host, owner, 4, "denying the reviewer does not send the evidence"
                )
                assert len(smtp.accepted_messages) == 3
                await _grant(
                    host,
                    owner,
                    [account_rule, _rule(supplier), _rule(reviewer)],
                    "vendor-reviewer",
                )
                await _continue(host, owner, "vendor-reviewer-send")
                authorized = await _settled(
                    host,
                    owner,
                    4,
                    "the granted reviewer send needs no new card",
                    after=refused,
                )
                await _accepted_mail(
                    host,
                    owner,
                    smtp,
                    4,
                    what="every recipient authorized before attachment admission",
                )
                assert any(
                    str(record.digest) == blocked_digest
                    for record in authorized.resources.records
                )
                mail = smtp.accepted_messages[-1]
                assert set(mail.recipients) == {_SUPPLIER, _REVIEWER}
                parts = [part for part in mail.parsed.walk() if part.get_filename()]
                assert len(parts) == 1
                assert parts[0].get_filename() == "reviewer-evidence.txt"
                assert parts[0].get_payload(decode=True) == _BLOCKED_FILE
                await _continue(host, owner, "vendor-finish")
                finished = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=owner,
                    predicate=lambda state: run_outcome(state).status
                    is not RunOutcomeStatus.PENDING,
                    what="vendor onboarding goal completion",
                )
                assert (
                    finished.record.permission_goal_epoch
                    > authorized.record.permission_goal_epoch
                )
                await _instruct(
                    host, owner, "Onboard another supplier batch.", "vendor-next-goal"
                )
                await _continue(host, owner, "vendor-next-kickoff")
                expired = await _pending(
                    host, owner, 5, "the expired recipient grant asks again"
                )
                assert len(smtp.accepted_messages) == 4
                expired_card = _cards(expired)[-1]
                assert expired_card.content.request.blocks == ()
                [expired_requirement] = _requirements(expired_card)
                assert expired_requirement.object == supplier
                await _answer(host, owner, expired_card, "deny")
                next_goal = await _until(
                    host,
                    owner,
                    lambda state: run_outcome(state).status
                    is not RunOutcomeStatus.PENDING
                    and len(_cards(state)) == 5,
                    "new goal refuses the expired recipient grant",
                )
                assert _denied_requirement(next_goal) == supplier_requirement
                assert len(smtp.accepted_messages) == 4
                model_inputs = json.dumps(inference.received_payloads)
                assert "net thirty" in model_inputs
                assert _MAIL_SECRET not in model_inputs
