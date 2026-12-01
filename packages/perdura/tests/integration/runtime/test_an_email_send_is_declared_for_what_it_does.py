"""An email send returns while the SMTP server is still holding the message.

Every test here drives the public run API against a real instance, a real sandbox
subprocess and a real ``smtplib`` client talking to the scripted loopback mail
servers of ``scripted_mail_servers``. The SMTP server takes the message through
``DATA`` and then holds the end of that exchange until the test releases it, which
is the state of a mail server that is slow to say it accepted a message.

The behavior under test is a relation between two observations of one run: the
Agent's Step, and with it the Run, ends while the server still has an unfinished
exchange, and the operation the Agent called is recorded as having succeeded. What
the syscall class is follows from that, and no duration is asserted.

Scenarios:
- SMTP-DECOUPLED-001 and CLASS-SEND-001:
  ``test_a_send_returns_while_the_smtp_server_is_stalled``
"""

from __future__ import annotations

from email import message_from_bytes
from hashlib import sha256
from pathlib import Path

import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.grounded_work_prelude import grounded_programs
from helpers.host_context_observation import wait_for_context_state
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    written_report_return,
)
from helpers.scripted_mail_servers import ScriptedIMAPServer, ScriptedSMTPServer
from helpers.scripted_mailbox_run import (
    a_started_run,
    assert_default_mailbox_profile_admitted,
    mailbox_permission_setup,
    setup_program,
)
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.abi.context import ContextExecutionStatus as RuntimeContextExecutionStatus
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationRecord,
    StepOperationOrigin,
)
from perdura.infra.persistence.context.layout import context_resources_root
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.models import DeliveryPhase
from perdura.kernel.execution.models import (
    StepTerminalKind,
)
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.sdk import (
    ChannelId,
    ContextExecutionStatus,
    ContextId,
    IdempotencyKey,
    MessageRequest,
    PublicWorkspaceArchiveRequest,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.gateway")

_RECIPIENTS = ("ops@example.test", "cfo@example.test", "audit@example.test")
_ATTACHMENT_NAME = "report.bin"

# The Run grants the account and recipients the Agent sends to: a send
# is authorised by them, and the approval is not what this test is about.


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only scripted loopback IMAP and SMTP ports are inserted into the fixed mailbox-configuration turn.",
)
def _configure_mailbox_then_stop(*, imap_port: int, smtp_port: int):
    setup = setup_program(imap_port=imap_port, smtp_port=smtp_port)
    return execute_python_turn(
        "Save the mailbox profile for a later invocation.",
        setup.code
        + '\nobservation_report = {"configured": True}\n'
        + written_report_return("observation_report", return_value=None),
    )


_CONNECT_PROGRAM = execute_python_turn(
    "Starting to connect the committed mailbox.",
    """connecting = await comms.email.connect(name="default")
await scenario_work.wait([connecting])
await suspend()""",
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit synthetic attachment writes, submission and email send to literal scripted recipients, then checksum and JSON report writing; no subprocess or dependency installer is generated.",
)
def _send_program():
    return execute_python_turn(
        "Sending one message with an attachment and returning its receipt.",
        f"""from pathlib import Path

account = await connecting.get()
report = Path(me.agentdir) / "{_ATTACHMENT_NAME}"
report.write_bytes(bytes(range(256)) * 4096)
await scenario_work.complete(
    title="Quarterly numbers", files=[str(report)]
)
submitted = {{"context_id": me.context.context_id, "work_item_id": scenario_work.work_item_id, "version": scenario_work.result["version"]}}
report.write_bytes(bytes(reversed(range(256))) * 4096)
observation_report = await account.send(
    subject="Quarterly numbers",
    to={list(_RECIPIENTS)!r},
    body=f"Submission {{submitted['context_id']}}/{{submitted['work_item_id']}}/v{{submitted['version']}}",
    files=[str(report)],
)
observation_report["submission"] = submitted
from hashlib import sha256
observation_report["changed_source_sha256"] = sha256(report.read_bytes()).hexdigest()
"""
        + written_report_return("observation_report", return_value=None),
    )


_SEND_PROGRAM = _send_program()


def _send_operations(snapshot: ContextState) -> tuple[OperationRecord, ...]:
    return tuple(
        operation
        for operation in snapshot.operations.operations
        if str(operation.request.name) == "email.send"
    )


@pytest.mark.anyio
@pytest.mark.parametrize("reject_first_data", (False, True))
async def test_a_send_returns_while_the_smtp_server_is_stalled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reject_first_data: bool,
) -> None:
    """The Step ends and the operation succeeds; the message is delivered later.

    The SMTP server has read the whole message and answered nothing when the Run
    is observed terminal, so a send that waited on the SMTP exchange could not
    have let its Step end. The delivery is the durable delivery worker's, so once
    the server acknowledges, exactly one message reaches it.
    """

    with (
        ScriptedSMTPServer(hold_data=True, reject_first_data=reject_first_data) as smtp,
        ScriptedIMAPServer(idle_silent=True) as imap,
    ):
        inference = QueuedInferenceServer(
            (
                _configure_mailbox_then_stop(imap_port=imap.port, smtp_port=smtp.port),
                *grounded_programs(
                    _CONNECT_PROGRAM,
                    _SEND_PROGRAM,
                ),
            )
        )
        async with a_started_run(
            tmp_path / "instance",
            monkeypatch,
            inference,
            task="send one message to a mail server that is slow to accept it",
            configure_created=mailbox_permission_setup(
                imap_port=imap.port, smtp_port=smtp.port, recipients=_RECIPIENTS
            ),
        ) as (state, started, observe, _client):
            observed = await wait_for_context_completion(
                _client, ContextId(started.context_id)
            )
            assert isinstance(observed, Success), observed
            assert observed.unwrap().execution_status is ContextExecutionStatus.IDLE, (
                observed.unwrap().execution_error
            )
            directed = await _client.channels.send_message(
                ContextId(started.context_id),
                ChannelId(started.channel_id),
                MessageRequest(message="Send the quarterly message."),
                idempotency_key=IdempotencyKey("send-quarterly-message"),
            )
            assert isinstance(directed, Success), directed
            await smtp.until(
                lambda: smtp.data_exchanges_begun >= 1,
                what="the SMTP server began the DATA exchange",
            )
            child_snapshot = await wait_for_context_state(
                state,
                context_id=started.context_id,
                predicate=lambda snapshot: bool(_send_operations(snapshot))
                and context_execution_status(snapshot)
                in {
                    RuntimeContextExecutionStatus.IDLE,
                    RuntimeContextExecutionStatus.FAILED,
                },
                what="the email send Run to settle",
            )
            (recorded_send,) = _send_operations(child_snapshot)
            runtime_send_run_id = recorded_send.run_id
            if runtime_send_run_id is None:
                raise TypeError(
                    "An Agent email send must retain its execution provenance"
                )
            assert_default_mailbox_profile_admitted(child_snapshot, runtime_send_run_id)
            send_run = child_snapshot.run(runtime_send_run_id)
            assert send_run.phase is RunPhase.SUCCEEDED, send_run.error
            receipt = await read_written_json_object(
                tmp_path / "instance",
                started.context_id,
                context="email send result report",
            )

            # The send Run is over while the server holds an exchange it has not
            # acknowledged: nothing was accepted, and the delivery is not done.
            (retained_connection,) = (
                state.services.runtime.state.gateways.email_connections
            )
            assert retained_connection.execution.context_id == started.context_id
            assert smtp.accepted_connections == 2
            assert smtp.data_exchanges_begun == 1
            assert smtp.accepted_messages == ()
            (delivery,) = child_snapshot.delivery.deliveries
            assert delivery.phase is not DeliveryPhase.SUCCEEDED

            before_results = child_snapshot.results
            (completed_version,) = before_results.versions
            assert (
                receipt["submission"]["version"] == completed_version.ref.version == 1
            )
            (completion,) = before_results.completions
            assert str(completion.work_item_id) == receipt["submission"]["work_item_id"]
            assert completion.refs == (completed_version.ref,)
            posted = await state.services.runtime.get_message(
                RuntimeContextId(started.context_id), delivery.message_id
            )
            assert posted is not None
            payload = posted[2].data
            assert isinstance(payload, MessagePosted)
            (attachment,) = payload.attachments
            frozen_resource = child_snapshot.resources.require(
                completed_version.file.resource.resource_id
            )
            sent_resource = child_snapshot.resources.require(attachment.resource_id)
            resource_store = ContentAddressedResourceStore(
                context_resources_root(
                    tmp_path / "instance", RuntimeContextId(started.context_id)
                )
            )
            assert resource_store.read(frozen_resource) == bytes(range(256)) * 4096
            changed_content = bytes(reversed(range(256))) * 4096
            assert resource_store.read(sent_resource) == changed_content
            assert (
                receipt["changed_source_sha256"] == sha256(changed_content).hexdigest()
            )

            smtp.release_data()
            await smtp.until(
                lambda: len(smtp.accepted_messages) == 1,
                what="the SMTP server acknowledged the message",
            )
            settled = await wait_for_context_state(
                state,
                context_id=started.context_id,
                predicate=lambda snapshot: all(
                    record.phase is DeliveryPhase.SUCCEEDED
                    for record in snapshot.delivery.deliveries
                ),
                what="every durable delivery succeeded",
            )
            delivered = settled.delivery.deliveries
            assert settled.results == before_results
            assert settled.resources == child_snapshot.resources
            assert resource_store.read(frozen_resource) == bytes(range(256)) * 4096
            closed = await _client.workspaces.archive(
                ContextId(started.context_id),
                PublicWorkspaceArchiveRequest(
                    expected_revision=settled.record.revision
                ),
                wait_for_archived=True,
                idempotency_key=IdempotencyKey("close-sent-mailbox"),
            )
            assert isinstance(closed, Success), closed
            assert state.services.runtime.state.gateways.email_connections == ()
            await imap.until(
                lambda: imap.closed_connections == imap.accepted_connections,
                what="Context close released its incoming mailbox sockets",
            )

    assert observed.unwrap().execution_status is ContextExecutionStatus.IDLE, (
        observed.unwrap().execution_error
    )
    assert receipt["status"] == "queued"
    assert receipt["delivery_id"] == str(delivery.delivery_id)
    assert receipt["message_id"] == str(delivery.message_id)

    (operation,) = _send_operations(child_snapshot)
    assert operation.outcome is OperationOutcome.SUCCEEDED
    assert isinstance(operation.origin, StepOperationOrigin)
    origin_step = next(
        step
        for step in child_snapshot.steps_of(runtime_send_run_id)
        if step.step_id == operation.origin.step_id
    )
    assert origin_step.terminal is not None
    assert origin_step.terminal.kind is StepTerminalKind.COMPLETED

    (accepted,) = smtp.accepted_messages
    assert accepted.sender == "agent@example.test"
    assert set(accepted.recipients) == set(_RECIPIENTS)
    parsed = message_from_bytes(accepted.raw)
    assert [part.get_filename() for part in parsed.walk() if part.get_filename()] == [
        _ATTACHMENT_NAME
    ]
    assert [record.delivery_id for record in delivered] == [delivery.delivery_id]
    assert all(record.phase is DeliveryPhase.SUCCEEDED for record in delivered)
    assert smtp.data_exchanges_begun == (2 if reject_first_data else 1)
    assert delivered[0].completed_attempts == (2 if reject_first_data else 1)
    (sent_attachment,) = [part for part in parsed.walk() if part.get_filename()]
    assert sent_attachment.get_payload(decode=True) == changed_content
    (notification_body,) = [
        part for part in parsed.walk() if part.get_content_type() == "text/plain"
    ]
    notification_content = notification_body.get_payload(decode=True)
    assert isinstance(notification_content, bytes)
    assert receipt["submission"]["work_item_id"].encode() in notification_content
    assert f"v{completed_version.ref.version}".encode() in notification_content
