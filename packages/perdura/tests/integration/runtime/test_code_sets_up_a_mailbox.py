"""Native code sets up a mailbox, connects it and reads it.

The mail servers are the scripted loopback servers; everything else is a real
Host. One CodeRun commits the mailbox profile; the next connects with it,
lists the mailbox and sends one message, which the SMTP server receives.
"""

from __future__ import annotations

from email.message import EmailMessage
from pathlib import Path

import pytest
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.scripted_mail_servers import ScriptedIMAPServer, ScriptedSMTPServer
from helpers.scripted_mailbox_run import (
    MailboxContext,
    mailbox_permission_setup,
    setup_program,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.run.models import SETTLED_RUN_PHASES

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.gateway")]

_READ = """account = await comms.email.connect(name="default")
rows = await account.list(limit=5)
await account.send(subject="Status", to="boss@example.test", body="All green.")
[row.subject for row in rows]"""


@pytest.fixture(autouse=True)
def native_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The loopback server ports are scenario data in the fixed mailbox setup program.",
)
def _setup(*, imap_port: int, smtp_port: int) -> str:
    return (
        setup_program(imap_port=imap_port, smtp_port=smtp_port).code
        + '\n(await setup)["status"]'
    )


def _report() -> bytes:
    message = EmailMessage()
    message["From"] = "reports@example.test"
    message["To"] = "agent@example.test"
    message["Subject"] = "Monthly report"
    message.set_content("The report.")
    return message.as_bytes()


async def _values(host: LaneHost, context: str, count: int) -> list[str | None]:
    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=lambda current: len(current.code_runs.settled) >= count
        and all(run.phase in SETTLED_RUN_PHASES for run in current.runs),
        what=f"{count} CodeRuns to end",
    )
    for ended in state.code_runs.settled:
        assert ended.outcome is CodeRunOutcome.SUCCEEDED, ended.traceback
    return [ended.value_excerpt for ended in state.code_runs.settled]


async def test_code_sets_up_a_mailbox_and_reads_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(idle_silent=True, mailbox={1: _report()}) as imap,
    ):
        script = (
            code_tool_turn(
                "Set up the mailbox.",
                _setup(imap_port=imap.port, smtp_port=smtp.port),
            ),
            "The mailbox is set up.",
            code_tool_turn("Read the mailbox.", _READ),
            "One report.",
        )
        async with scripted_inference(tmp_path, monkeypatch, script):
            async with open_lane_host(tmp_path) as host:
                context = await personal_context_id(host)
                await mailbox_permission_setup(
                    imap_port=imap.port,
                    smtp_port=smtp.port,
                    recipients=("boss@example.test",),
                )(host.http, MailboxContext(context_id=context, channel_id=""))
                await converse(host, context, "Set up my mailbox")
                await converse(host, context, "What is in it?")
                values = await _values(host, context, 2)
                await smtp.until(
                    lambda: len(smtp.accepted_messages) == 1, what="the status mail"
                )
    assert values == ["'completed'", "['Monthly report']"], values
