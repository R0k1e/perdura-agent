"""Context release during package install or email connect settles to unknown outcome.

Both tests drive a real Host and real sandbox CodeRuns. While the asynchronous
work is held at a real boundary (the package command port or loopback mail
servers holding their greeting), the Host stops and releases the Context. The
tests inspect the persisted rows before reopening, then reopen the Host and
check what the next start records and tells later code without replaying.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.inference_phases import SETTLED_PHASES
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_mail_servers import ScriptedIMAPServer, ScriptedSMTPServer
from helpers.scripted_mailbox_run import (
    MailboxContext,
    mailbox_permission_setup,
    setup_program,
)
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.plugin.package_runtime import PreparedPackageExecution
from perdura.abi.tool.results import ShellResult
from perdura.app.email_connection_use_cases import EmailConnectionUseCases
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.context_row_reads import read_context_rows
from perdura.infra.runtime.sandbox.shell_runtime_ports import ManagedPackageCommands
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio


def _stored_context(store: Path, context_id: str) -> ContextView:
    owner = ContextId(context_id)
    return read_context_rows(context_store_path(store, owner), owner, ContextView.of)


async def _wait_state(
    host: LaneHost,
    context_id: str,
    predicate: Callable[[ContextView], bool],
    what: str,
) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=predicate,
        what=what,
    )


async def _wait_settled(
    host: LaneHost, context_id: str, count: int
) -> tuple[ContextView, CodeRunSettlement]:
    state = await _wait_state(
        host,
        context_id,
        lambda current: len(current.code_run_ends) >= count
        and not current.open_code_runs
        and all(fact.phase in SETTLED_PHASES for fact in current.inference_facts),
        f"CodeRun {count} to settle",
    )
    return state, state.code_run_ends[count - 1]


async def _send_operator_message(
    host: LaneHost, context_id: str, text: str, key: str
) -> None:
    response = await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/{operator_channel_id(ContextId(context_id))}/messages",
        headers=headers(key, key),
        json={"message": text},
    )
    assert response.status_code == 200, response.text


_INSTALL_LOCAL_WHEEL = r"""import zipfile
wheel = "release_probe-1.0-py3-none-any.whl"
with zipfile.ZipFile(wheel, "w") as archive:
    archive.writestr("release_probe.py", "VALUE = 1\n")
    archive.writestr(
        "release_probe-1.0.dist-info/METADATA",
        "Metadata-Version: 2.1\nName: release-probe\nVersion: 1.0\n",
    )
    archive.writestr(
        "release_probe-1.0.dist-info/WHEEL",
        "Wheel-Version: 1.0\nGenerator: probe\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    )
    archive.writestr("release_probe-1.0.dist-info/RECORD", "")
installed = me.packages.install(wheel)
await installed.handle()
"""


async def test_context_release_during_package_install_records_unknown_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "package-release"
    started = asyncio.Event()
    cancelled = asyncio.Event()
    calls = 0

    async def hold_install(
        self: ManagedPackageCommands,
        prepared: PreparedPackageExecution,
        ctx: StepKernelCtx,
        *,
        operation_id: str,
    ) -> ShellResult:
        nonlocal calls
        del self, prepared, ctx, operation_id
        calls += 1
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("held package install should be cancelled on release")

    monkeypatch.setattr(ManagedPackageCommands, "__call__", hold_install)

    async with scripted_inference(
        root,
        monkeypatch,
        (
            code_tool_turn("Start installing the local wheel.", _INSTALL_LOCAL_WHEEL),
            "Started.",
            code_tool_turn(
                "Await the package handle after restart.",
                "try:\n"
                "    await installed\n"
                "    outcome = ('ok', '')\n"
                "except BaseException as exc:\n"
                "    outcome = (type(exc).__name__, str(exc))\n"
                "outcome",
            ),
            "Checked.",
        ),
    ) as inference:
        inference.note_alone("call_settled")
        async with open_lane_host(root) as host:
            created = await host.http.post(
                "/api/v1/contexts",
                headers=headers("pkg-ws", "pkg-ws"),
                json={
                    "instructions": "Install one local wheel.",
                    "spec": {"model_id": SCRIPTED_MODEL_ID, "mcp_servers": []},
                },
            )
            assert created.status_code == 200, created.text
            context_id = str(created.json()["context_id"])

            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await started.wait()
            state, first = await _wait_settled(host, context_id, 1)
            assert first.outcome is CodeRunOutcome.SUCCEEDED, first.traceback
            running = [
                op
                for op in state.operations
                if str(op.request.name).startswith("runtime.package.install")
                and op.phase is OperationPhase.EXECUTING
            ]
            assert len(running) == 1, running
            operation_id = running[0].operation_id
            assert running[0].outcome is None

        assert cancelled.is_set()
        assert calls == 1

        stored = _stored_context(root, context_id)
        after_release = stored.operation(operation_id)
        assert after_release.phase is OperationPhase.SETTLED
        assert after_release.outcome is OperationOutcome.OUTCOME_UNKNOWN

        async with open_lane_host(root) as reopened:
            recovered = await _wait_state(
                reopened,
                context_id,
                lambda current: current.operation(operation_id).phase
                is OperationPhase.SETTLED,
                "package install operation on next Host start",
            )
            settled_op = recovered.operation(operation_id)
            assert settled_op.outcome is OperationOutcome.OUTCOME_UNKNOWN

            await _send_operator_message(
                reopened, context_id, "Check the package handle", "pkg-check"
            )
            _, second = await _wait_settled(reopened, context_id, 2)
            assert second.outcome is CodeRunOutcome.SUCCEEDED, second.traceback
            excerpt = second.value_excerpt or ""
            assert "('ok'" not in excerpt, excerpt
            assert "unknown" in excerpt.lower() or "Operation" in excerpt, excerpt
            assert calls == 1


async def test_context_release_during_email_connect_records_unknown_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "email-release"
    with (
        ScriptedSMTPServer(hold_greeting=True) as smtp,
        ScriptedIMAPServer(hold_greeting=True) as imap,
    ):
        setup = setup_program(imap_port=imap.port, smtp_port=smtp.port)
        async with scripted_inference(
            root,
            monkeypatch,
            (
                code_tool_turn("Configure the mailbox.", setup.code),
                "Configured.",
                code_tool_turn(
                    "Start connecting the mailbox.",
                    'connecting = comms.email.connect(name="default")\n'
                    "await connecting.handle()\n",
                ),
                "Connecting.",
                code_tool_turn(
                    "Check the connect handle after restart.",
                    "try:\n"
                    "    await connecting\n"
                    "    outcome = ('ok', '')\n"
                    "except BaseException as exc:\n"
                    "    outcome = (type(exc).__name__, str(exc))\n"
                    "outcome",
                ),
                "Checked.",
            ),
        ) as inference:
            inference.note_alone("call_settled")
            async with open_lane_host(root) as host:
                created = await host.http.post(
                    "/ui-api/v1/contexts",
                    headers={"Idempotency-Key": "mail-ws"},
                    json={"name": "Configure and connect the mailbox."},
                )
                assert created.status_code == 200, created.text
                context_id = str(created.json()["context_id"])

                await mailbox_permission_setup(
                    imap_port=imap.port, smtp_port=smtp.port
                )(
                    host.http,
                    MailboxContext(
                        context_id=context_id,
                        channel_id=str(operator_channel_id(ContextId(context_id))),
                    ),
                )
                await _send_operator_message(
                    host, context_id, "Configure the mailbox now", "mail-setup"
                )
                _, configured = await _wait_settled(host, context_id, 1)
                assert configured.outcome is CodeRunOutcome.SUCCEEDED, (
                    configured.traceback
                )

                await _send_operator_message(
                    host, context_id, "Connect the mailbox now", "mail-connect"
                )
                await smtp.until(
                    lambda: smtp.accepted_connections >= 1,
                    what="email connect attempt to reach the SMTP server",
                )
                state, started_run = await _wait_settled(host, context_id, 2)
                assert started_run.outcome is CodeRunOutcome.SUCCEEDED, (
                    started_run.traceback
                )
                running = [
                    op
                    for op in state.operations
                    if str(op.request.name) == "email.connect"
                    and op.phase is OperationPhase.EXECUTING
                ]
                assert len(running) == 1, running
                operation_id = running[0].operation_id
                assert running[0].outcome is None
                assert (
                    EmailConnectionUseCases(
                        host_server_state(host.app).services.runtime
                    ).connections()
                    == ()
                )

            smtp.release_greeting()
            imap.release_greeting()
            await smtp.until(
                lambda: smtp.closed_connections == smtp.accepted_connections,
                what="Host stop to close SMTP connection",
            )
            await imap.until(
                lambda: imap.closed_connections == imap.accepted_connections,
                what="Host stop to close IMAP connection",
            )
            accepted_before_restart = (
                smtp.accepted_connections,
                imap.accepted_connections,
            )

            stored = _stored_context(root, context_id)
            after_release = stored.operation(operation_id)
            assert after_release.phase is OperationPhase.SETTLED
            assert after_release.outcome is OperationOutcome.OUTCOME_UNKNOWN

            async with open_lane_host(root) as reopened:
                recovered = await _wait_state(
                    reopened,
                    context_id,
                    lambda current: current.operation(operation_id).phase
                    is OperationPhase.SETTLED,
                    "email connect operation on next Host start",
                )
                settled_op = recovered.operation(operation_id)
                assert settled_op.outcome is OperationOutcome.OUTCOME_UNKNOWN
                assert (
                    EmailConnectionUseCases(
                        host_server_state(reopened.app).services.runtime
                    ).connections()
                    == ()
                )

                await _send_operator_message(
                    reopened, context_id, "Check the connect handle", "mail-check"
                )
                _, third = await _wait_settled(reopened, context_id, 3)
                assert third.outcome is CodeRunOutcome.SUCCEEDED, third.traceback
                excerpt = third.value_excerpt or ""
                assert "('ok'" not in excerpt, excerpt
                assert "unknown" in excerpt.lower() or "Operation" in excerpt, excerpt
                assert (
                    smtp.accepted_connections,
                    imap.accepted_connections,
                ) == accepted_before_restart
