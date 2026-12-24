"""An email send reports how it ended to the Agent that sent it, success included.

Each case drives the public Context API against a real instance, a real sandbox
subprocess and a real ``smtplib`` client talking to the scripted loopback SMTP
server; the Agent's turns are scripted. The sending Step queues the message and
parks with ``suspend()``. The server's answer then wakes the Agent, and the woken
Step records what its mailbox holds. The outcome is read as the Agent reads it:
the item's kind and its gist values, never its wording.

Scenarios:
- the server accepts every recipient: an accepted outcome naming the message;
- the server accepts the message and refuses one recipient: the accepted
  outcome lists that recipient and the server's reply code;
- the server refuses the message: the failed outcome names the message.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.execution_path import native_execution
from helpers.native_communication_inference import (
    NativeCommunicationInference,
    wait_for_communication_code,
    wait_for_delivery_inputs,
)
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    written_report_return,
)
from helpers.scripted_mail_servers import ScriptedIMAPServer, ScriptedSMTPServer
from helpers.scripted_mailbox_run import (
    a_started_run,
    mailbox_permission_setup,
    setup_program,
)
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.sdk import (
    ChannelId,
    ContextId,
    IdempotencyKey,
    MessageRequest,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.gateway")]

_TO = "ops@example.test"
_CC = "cfo@example.test"
_SUBJECT = "Weekly status"
_SUCCEEDED = "communication.delivery_succeeded"
_ABANDONED = "communication.delivery_abandoned"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Append a constant return to setup_program's fixed scripted loopback mailbox configuration; only typed IMAP/SMTP port data is forwarded.",
)
def _configure_program(*, imap_port: int, smtp_port: int):
    setup = setup_program(imap_port=imap_port, smtp_port=smtp_port)
    if native_execution():
        return execute_python_turn(
            "Saving the mailbox profile.",
            setup.code
            + "\nconfigured = True\n"
            + written_report_return("configured", return_value=None),
        )
    return execute_python_turn("Saving the mailbox profile.", setup.code + "\nreturn")


_SEND_PROGRAM = execute_python_turn(
    "Sending the status message and waiting for how it ends.",
    f"""connecting = comms.email.connect(name="default")
account = await connecting
receipt = await account.send(subject={_SUBJECT!r}, to={_TO!r}, cc={_CC!r}, body="All green.")
await suspend()""",
)

_RECORD_OUTCOME_PROGRAM = execute_python_turn(
    "Recording the send outcome that woke me.",
    """report = {
    "receipt": receipt,
    "items": [
        {"name": item.meta["name"], "gist": item.gist}
        for item in me.mailbox[me.step]
    ],
}
"""
    + written_report_return("report", return_value=None),
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit only the fixed loopback mail send and its queued receipt report.",
)
def _native_send_program():
    return execute_python_turn(
        "Send one status message and record its queued receipt.",
        f"""account = await comms.email.connect(name="default")
receipt = await account.send(subject={_SUBJECT!r}, to={_TO!r}, cc={_CC!r}, body="All green.")
report = {{"receipt": receipt}}
"""
        + written_report_return("report", return_value=None),
    )


def _outcome(report: dict[str, object], name: str) -> dict[str, object]:
    items = report["items"]
    assert isinstance(items, list), report
    (outcome,) = [
        item["gist"]
        for item in items
        if isinstance(item, dict) and item.get("name") == name
    ]
    assert isinstance(outcome, dict), outcome
    return outcome


async def _send_and_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    smtp: ScriptedSMTPServer,
) -> dict[str, object]:
    with ScriptedIMAPServer(idle_silent=True) as imap:
        task = "send one status message and learn how it ended"
        send_request = "Send the weekly status."
        configure = _configure_program(imap_port=imap.port, smtp_port=smtp.port)
        native = native_execution()
        inference: QueuedInferenceServer
        if native:
            directed_inference = NativeCommunicationInference()
            directed_inference.answer_when(task, configure)
            directed_inference.answer_when(send_request, _native_send_program())
            inference = directed_inference
        else:
            inference = QueuedInferenceServer(
                (configure, _SEND_PROGRAM, _RECORD_OUTCOME_PROGRAM)
            )
        async with a_started_run(
            tmp_path / "instance",
            monkeypatch,
            inference,
            task=task,
            configure_created=mailbox_permission_setup(
                imap_port=imap.port, smtp_port=smtp.port, recipients=(_TO, _CC)
            ),
        ) as (state, started, _observe, client):
            if native:
                await wait_for_communication_code(state, started.context_id, 1)
            configured = await wait_for_store_completion(
                tmp_path / "instance", ContextId(started.context_id)
            )
            assert isinstance(configured, Success), configured
            directed = await client.channels.send_message(
                ContextId(started.context_id),
                ChannelId(started.channel_id),
                MessageRequest(message=send_request),
                idempotency_key=IdempotencyKey("send-weekly-status"),
            )
            assert isinstance(directed, Success), directed
            if isinstance(inference, NativeCommunicationInference):
                await wait_for_communication_code(state, started.context_id, 2)
                notices = await wait_for_delivery_inputs(
                    state, started.context_id, inference
                )
                report = await read_written_json_object(
                    tmp_path / "instance",
                    RuntimeContextId(started.context_id),
                    context="send outcome report",
                )
                report["items"] = [
                    {"name": notice["kind"], "gist": notice["body"]}
                    for notice in notices
                ]
                return report
            await inference.await_script_consumed()
            finished = await wait_for_store_completion(
                tmp_path / "instance", ContextId(started.context_id)
            )
            assert isinstance(finished, Success), finished
            assert finished.unwrap().status is RunOutcomeStatus.RETURNED, (
                finished.unwrap().error
            )
            report = await read_written_json_object(
                tmp_path / "instance",
                RuntimeContextId(started.context_id),
                context="send outcome report",
            )
    return report


async def test_an_accepted_send_reaches_its_sender(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with ScriptedSMTPServer() as smtp:
        report = await _send_and_record(tmp_path, monkeypatch, smtp)
        assert len(smtp.accepted_messages) == 1

    receipt = report["receipt"]
    assert isinstance(receipt, dict), report
    accepted = _outcome(report, _SUCCEEDED)
    assert accepted["message_id"] == receipt["message_id"]
    assert accepted["subject"] == _SUBJECT
    assert accepted["refused_recipients"] == []


async def test_a_partly_refused_send_names_each_refused_recipient(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with ScriptedSMTPServer(
        recipient_refusals={_CC: b"550 5.1.1 mailbox unavailable"}
    ) as smtp:
        report = await _send_and_record(tmp_path, monkeypatch, smtp)
        (delivered,) = smtp.accepted_messages
        assert delivered.recipients == (_TO,)

    receipt = report["receipt"]
    assert isinstance(receipt, dict), report
    accepted = _outcome(report, _SUCCEEDED)
    assert accepted["message_id"] == receipt["message_id"]
    (refused,) = accepted["refused_recipients"]
    assert refused["recipient"] == _CC
    assert str(refused["reason"]).split()[0] == "550"


async def test_a_refused_send_names_the_message_that_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with ScriptedSMTPServer(data_refusal=b"554 5.7.1 message refused") as smtp:
        report = await _send_and_record(tmp_path, monkeypatch, smtp)
        assert smtp.accepted_messages == ()

    receipt = report["receipt"]
    assert isinstance(receipt, dict), report
    failed = _outcome(report, _ABANDONED)
    assert failed["message_id"] == receipt["message_id"]
    assert failed["subject"] == _SUBJECT
    items = report["items"]
    assert isinstance(items, list)
    assert _SUCCEEDED not in {item["name"] for item in items}
