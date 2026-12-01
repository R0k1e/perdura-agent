"""A mailbox account and its counterparts are authorized exactly, call by call.

A real Host runs a scripted Agent against loopback mail servers. The operator
API writes the rules; the Agent never sees the mailbox secret. The asserted
observations are cards, refusals, the Operation outcomes and what the SMTP
server accepted.
"""

from __future__ import annotations

import json
from pathlib import Path

import anyio
import pytest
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
    AllPermissionObjects,
    MessagingAccountPermissionObject,
    MessagingCounterpartPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.state import ContextState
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
_PARENT = "<supplier-introduction@example.test>"
_MAIL_SECRET = "scratch-object-mailbox-only"  # pragma: allowlist secret
_INBOUND = (
    f"From: Supplier <{_SUPPLIER}>\r\n"
    "To: agent@example.test\r\n"
    "Subject: Introduction\r\n"
    f"Message-ID: {_PARENT}\r\n"
    "Content-Type: text/plain; charset=utf-8\r\n\r\n"
    "Please confirm.\r\n"
).encode()

# An open WorkItem with no registered wait does not let suspend park.
_PARK = "\nawait ledger.wait(timeout=86400)\nawait suspend()"
_START = (
    'ledger = await work.create(goal="Keep the mailbox", refs=[me.mailbox[0][0]], '
    'done_when=["Mailbox used"])\nawait ledger.start()\n'
)
_REFUSED = """from perdura.abi.execution.syscall import OperationFailed
async def refused(action):
    try:
        await action()
    except OperationFailed as failure:
        assert failure.error.code == "object_permission_denied", failure.error
        return failure.error.details["requirements"]
    raise AssertionError("A revoked object reached its transport")
"""


def _cards(state: ContextState) -> tuple[PostedCommunicationMessage, ...]:
    return tuple(
        message
        for message in state.communication.messages
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
    )


def _requirements(
    card: PostedCommunicationMessage,
) -> tuple[PermissionRequirement, ...]:
    request = card.content.request
    assert isinstance(request, ApprovalRequest)
    return tuple(
        requirement
        for permission in request.permissions
        for requirement in permission.requirements
    )


def _awaiting(state: ContextState, name: str):
    return tuple(
        operation
        for operation in state.operations.operations
        if str(operation.request.name) == name
        and operation.phase is OperationPhase.REQUEST_COMMITTED
        and operation.authorization is not None
        and operation.authorization.state is OperationAuthorizationState.AWAITING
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
        resident = host_server_state(host.app).services.runtime.resident_state(
            ContextId(owner)
        )
        raise AssertionError(
            f"{what}: cards={len(_cards(resident))} steps={len(resident.steps)} "
            f"last={[(c.content.request.waits_for_decision, len(c.content.request.blocks)) for c in _cards(resident)]} "
            f"ops={[(str(o.request.name), str(o.phase), None if o.authorization is None else str(o.authorization.state)) for o in resident.operations.operations if str(o.request.name).startswith('email')]} "
            f"awaiting={[str(o.request.name) + str(o.phase) for o in resident.operations.operations if o.authorization is not None and o.authorization.state is OperationAuthorizationState.AWAITING]} "
            f"{describe_context_progress(resident)[:300]}"
        ) from error


async def _asked(
    host: LaneHost, owner: str, cards: int, operation: str, what: str
) -> ContextState:
    return await _until(
        host,
        owner,
        lambda state: len(_cards(state)) == cards
        and _cards(state)[-1].content.request.waits_for_decision
        and len(_awaiting(state, operation)) == 1,
        what,
    )


async def _parked(
    host: LaneHost, owner: str, cards: int, what: str, *, after: ContextState | None
) -> ContextState:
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
    host: LaneHost, owner: str, card: PostedCommunicationMessage, decision: str
) -> None:
    answered = await host.http.post(
        f"/api/v1/contexts/{owner}/channels/messages/respond",
        json={
            "channel_id": str(card.channel_id),
            "reply_to_message_id": str(card.message_id),
            "response": {"intent": "approval", "decision": decision},
        },
        headers=headers(f"answer-{card.message_id}", f"answer-{card.message_id}"),
    )
    assert answered.status_code == 200, answered.text


async def _goal(host: LaneHost, owner: str, goal: str, key: str) -> None:
    path = f"/ui-api/v1/contexts/{owner}"
    current = await host.http.get(path)
    assert current.status_code == 200, current.text
    response = await host.http.patch(
        path,
        json={"expected_revision": current.json()["revision"], "goal": goal},
        headers=headers(key, key),
    )
    assert response.status_code == 200, response.text


async def _rules(host: LaneHost, owner: str, rules: list[dict], key: str) -> None:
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


def _rule(target, level: str, lifetime: str = "continuing") -> dict:
    return {
        "object": target.model_dump(mode="json"),
        "level": level,
        "lifetime": lifetime,
    }


async def _continue(host: LaneHost, owner: str, key: str) -> None:
    sent = await host.sdk.channels.send_message(
        SdkContextId(owner),
        ChannelId(str(operator_channel_id(ContextId(owner)))),
        MessageRequest(message="Continue."),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(sent, Success), sent


async def _start_host(
    host: LaneHost,
    imap: ScriptedIMAPServer,
    smtp: ScriptedSMTPServer,
    goal: str,
    folder: Path,
) -> str:
    folder.mkdir()
    created = await host.http.post(
        "/ui-api/v1/contexts",
        json={"name": "Mailbox objects", "folder": str(folder)},
        headers=headers("object-context", "object-context"),
    )
    assert created.status_code == 200, created.text
    owner = created.json()["context_id"]
    path = f"/ui-api/v1/contexts/{owner}/settings"
    current = await host.http.get(path)
    selected = await host.http.patch(
        path,
        json={
            "expected_revision": current.json()["revision"],
            "patch": {"models": {"default_model_id": SCRIPTED_MODEL_ID}},
        },
        headers=headers("object-model", "object-model"),
    )
    assert selected.status_code == 200, selected.text
    profile = await host.http.post(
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
        headers=headers("object-mail-profile", "object-mail-profile"),
    )
    assert profile.status_code == 200, profile.text
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        events = await host.http.get(
            "/ui-api/v1/plugins/email/im/session-events/" + profile.json()["session_id"]
        )
    statuses = [
        json.loads(line.removeprefix("data: "))
        for line in events.text.splitlines()
        if line.startswith("data: ")
    ]
    assert statuses and statuses[-1]["state"] == "completed", statuses
    await _goal(host, owner, goal, "object-goal")
    return owner


def _send(subject: str) -> str:
    return f'await account.send(subject={subject!r}, to="{_SUPPLIER}", body="Ready")'


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent uses real mail and Work Handles without launching commands.",
)
def _once_script():
    return (
        execute_python_turn(
            "Connect the mailbox after its card.",
            _START + 'connecting = await comms.email.connect("vendor")\n'
            "await ledger.wait(connecting)" + _PARK,
        ),
        execute_python_turn(
            "Send after the recipient card.",
            "account = await connecting.get()\n" + _send("First") + _PARK,
        ),
        execute_python_turn("Send again in the same goal.", _send("Second") + _PARK),
        execute_python_turn("Send under a revised goal.", _send("Revised") + _PARK),
        execute_python_turn("Finish.", "await ledger.cancel()\nreturn"),
    )


async def test_an_all_object_grant_asks_for_the_account_and_allow_once_ends_with_its_goal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(mailbox={7: _INBOUND}, idle_silent=True) as imap,
    ):
        async with scripted_inference(
            tmp_path / "instance", monkeypatch, _once_script()
        ):
            async with open_lane_host(tmp_path / "instance") as host:
                owner = await _start_host(
                    host, imap, smtp, "Keep the mailbox.", tmp_path / "materials"
                )
                await _rules(
                    host,
                    owner,
                    [
                        _rule(
                            AllPermissionObjects(instance_id=LOCAL_INSTANCE_ID),
                            "read_write",
                        )
                    ],
                    "object-all-objects",
                )
                await _continue(host, owner, "object-kickoff")
                asked = await _asked(
                    host, owner, 1, "email.connect", "the account card"
                )
                [requirement] = _requirements(_cards(asked)[-1])
                assert isinstance(requirement.object, MessagingAccountPermissionObject)
                assert smtp.data_exchanges_begun == 0
                await _answer(host, owner, _cards(asked)[-1], "approve")
                connected = await _parked(
                    host, owner, 1, "the original connect continues", after=None
                )
                connects = [
                    operation
                    for operation in connected.operations.operations
                    if str(operation.request.name) == "email.connect"
                ]
                assert connects and all(
                    operation.outcome is OperationOutcome.SUCCEEDED
                    for operation in connects
                )

                await _continue(host, owner, "object-first-send")
                asked = await _asked(host, owner, 2, "email.send", "the recipient card")
                [recipient] = _requirements(_cards(asked)[-1])
                assert isinstance(
                    recipient.object, MessagingCounterpartPermissionObject
                )
                assert recipient.object.counterpart_id == _SUPPLIER
                assert smtp.data_exchanges_begun == 0
                await _answer(host, owner, _cards(asked)[-1], "approve")
                sent = await _parked(
                    host, owner, 2, "the first send continues", after=connected
                )
                await smtp.until(lambda: len(smtp.accepted_messages) == 1, what="first")

                await _continue(host, owner, "object-second-send")
                second = await _parked(
                    host, owner, 2, "the same goal sends without a card", after=sent
                )
                await smtp.until(
                    lambda: len(smtp.accepted_messages) == 2, what="second"
                )

                await _goal(host, owner, "Keep the mailbox, revised.", "object-revised")
                await _continue(host, owner, "object-revised-send")
                again = await _until(
                    host,
                    owner,
                    lambda state: len(_cards(state)) == 3
                    and _cards(state)[-1].content.request.waits_for_decision,
                    "the revised goal asks again",
                )
                assert len(smtp.accepted_messages) == 2
                asked_objects = {
                    item.object for item in _requirements(_cards(again)[-1])
                }
                assert recipient.object in asked_objects
                assert second.runs


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent uses real mail and Work Handles without launching commands.",
)
def _revocation_script(attempts: str):
    return (
        execute_python_turn(
            "Connect and send once.",
            _START + 'connecting = await comms.email.connect("vendor")\n'
            "await ledger.wait(connecting)\n"
            "account = await connecting.get()\n"
            "original = await account.open('INBOX', '7')\n"
            "await original.get()\n" + _send("Granted") + _PARK,
        ),
        execute_python_turn("Use the revoked object.", _REFUSED + attempts + _PARK),
        execute_python_turn("Finish.", "await ledger.cancel()\nreturn"),
    )


_ACCOUNT_ATTEMPTS = (
    'await refused(lambda: comms.email.connect("vendor"))\n'
    f'await refused(lambda: account.send(subject="Revoked", to="{_SUPPLIER}", body="x"))\n'
    'await refused(lambda: original.reply(body="Revoked"))\n'
)
_COUNTERPART_ATTEMPTS = (
    f'await refused(lambda: account.send(subject="Revoked", to="{_SUPPLIER}", body="x"))\n'
    'await refused(lambda: original.reply(body="Revoked"))\n'
)


async def _deny_every_card(
    host: LaneHost, owner: str, seen: int, floor: ContextState
) -> tuple[ContextState, set]:
    """Deny each blocking card the revoked attempts raise until the Agent parks."""

    blocked = set()
    while True:
        state = await _until(
            host,
            owner,
            lambda state, seen=seen: (
                len(_cards(state)) > seen
                and _cards(state)[-1].content.request.waits_for_decision
            )
            or (
                len(_cards(state)) == seen
                and len(state.steps) > len(floor.steps)
                and state.runs[-1].phase in SETTLED_RUN_PHASES
                and not any(
                    operation.authorization is not None
                    and operation.phase is OperationPhase.REQUEST_COMMITTED
                    for operation in state.operations.operations
                )
            ),
            "a blocking card or the parked Agent",
        )
        if len(_cards(state)) == seen:
            return state, blocked
        card = _cards(state)[-1]
        seen = len(_cards(state))
        for block in card.content.request.blocks:
            assert block.level is PermissionLevel.NONE
            blocked.add(block.object)
        await _answer(host, owner, card, "deny")


def _refusals(state: ContextState, since: int) -> list[str]:
    return [
        str(operation.error.code)
        for operation in state.operations.operations
        if operation.error is not None
        and str(operation.request.name).startswith("email.")
        and state.operations.origin_step_id(operation)
        in {step.step_id for step in state.steps[since:]}
    ]


async def _granted_mailbox(
    host: LaneHost, owner: str, smtp: ScriptedSMTPServer
) -> tuple[ContextState, object, object]:
    await _continue(host, owner, "revoke-kickoff")
    account_card = _cards(
        await _asked(host, owner, 1, "email.connect", "the account card")
    )[-1]
    [account_requirement] = _requirements(account_card)
    await _answer(host, owner, account_card, "always")
    state = await _asked(host, owner, 2, "email.send", "the recipient card")
    recipient_card = _cards(state)[-1]
    [recipient_requirement] = _requirements(recipient_card)
    await _answer(host, owner, recipient_card, "always")
    granted = await _parked(host, owner, 2, "the granted send continues", after=None)
    await smtp.until(lambda: len(smtp.accepted_messages) == 1, what="sent")
    return granted, account_requirement.object, recipient_requirement.object


async def test_a_revoked_account_refuses_connect_send_and_reply_with_its_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(mailbox={7: _INBOUND}, idle_silent=True) as imap,
    ):
        script = _revocation_script(_ACCOUNT_ATTEMPTS)
        async with scripted_inference(tmp_path / "instance", monkeypatch, script):
            async with open_lane_host(tmp_path / "instance") as host:
                owner = await _start_host(
                    host, imap, smtp, "Use the mailbox.", tmp_path / "materials"
                )
                granted, account, recipient = await _granted_mailbox(host, owner, smtp)
                await _rules(
                    host,
                    owner,
                    [_rule(account, "none"), _rule(recipient, "read_write")],
                    "revoke-account",
                )
                await _continue(host, owner, "revoke-account-turn")
                state, blocked = await _deny_every_card(
                    host, owner, len(_cards(granted)), granted
                )
                assert blocked == {account}
                assert set(_refusals(state, len(granted.steps))) == {
                    "object_permission_denied"
                }
                assert len(smtp.accepted_messages) == 1


async def test_a_revoked_counterpart_refuses_send_and_reply_with_its_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(mailbox={7: _INBOUND}, idle_silent=True) as imap,
    ):
        script = _revocation_script(_COUNTERPART_ATTEMPTS)
        async with scripted_inference(tmp_path / "instance", monkeypatch, script):
            async with open_lane_host(tmp_path / "instance") as host:
                owner = await _start_host(
                    host, imap, smtp, "Use the mailbox.", tmp_path / "materials"
                )
                granted, account, recipient = await _granted_mailbox(host, owner, smtp)
                await _rules(
                    host,
                    owner,
                    [_rule(account, "read_write"), _rule(recipient, "none")],
                    "revoke-counterpart",
                )
                await _continue(host, owner, "revoke-counterpart-turn")
                state, blocked = await _deny_every_card(
                    host, owner, len(_cards(granted)), granted
                )
                assert blocked == {recipient}
                assert set(_refusals(state, len(granted.steps))) == {
                    "object_permission_denied"
                }
                assert len(smtp.accepted_messages) == 1
