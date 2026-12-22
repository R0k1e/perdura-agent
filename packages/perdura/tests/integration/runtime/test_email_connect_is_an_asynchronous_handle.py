"""comms.email.connect is asynchronous across a real Context conversation.

Every test here drives public Context creation and messages against a real instance, a real sandbox
subprocess and real ``imaplib`` / ``smtplib`` clients talking to the scripted
loopback mail servers of ``scripted_mail_servers``. The behaviors under test live
in the window between a Step submitting ``comms.email.connect`` and the mail servers
answering it, so the servers are the ones that decide when that window closes:
they accept TCP, hold their greeting, and report how many connections they
accepted and how many of those have been closed.

The Agent's own turns come from a script. The mailbox profile is committed the
way an Agent commits it, through ``comms.email.setup.begin`` in the Step before
the one that connects.

Scenarios of an email connect as an asynchronous Handle:
- ASYNC-001, ASYNC-002 and LIFETIME-001:
  ``test_a_connect_is_submitted_by_code_that_ends_before_the_servers_greet``
- WWS terminal-batch settlement with a same-Run Handle wake:
  ``test_a_connect_is_submitted_by_code_that_ends_before_the_servers_greet``
- SHARE-001:
  ``test_two_handles_for_one_name_make_one_connection_attempt``
- CANCEL-001:
  ``test_cancel_closes_every_connection_the_attempt_opened``

Scenarios of an email list costing a constant number of exchanges:
- COST-001, PEEK-001, ROW-001, EXCERPT-001:
  ``test_a_real_run_lists_a_mailbox_through_the_tool``
  (the connected mailbox is the same harness; the listing is what it observes)

"""

from __future__ import annotations

import hashlib
import re
import threading
from collections import deque
from collections.abc import Callable
from email.message import EmailMessage
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.email_corpus import attachment_bytes
from helpers.grounded_work_prelude import GROUNDED_WORK_PRELUDE_STEPS, grounded_programs
from helpers.host_context_observation import (
    wait_for_context_state,
    wait_for_run_phase,
)
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    ExecutePythonTurn,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    execute_python_turn,
    return_expression,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_mail_servers import (
    FOLDERS,
    ImapCommand,
    ScriptedIMAPServer,
    ScriptedSMTPServer,
)
from helpers.scripted_mailbox_run import (
    MailboxContext,
    a_started_run,
    assert_default_mailbox_profile_admitted,
    mailbox_permission_setup,
    setup_program,
    snapshot_of,
)
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.abi.context import ContextExecutionStatus as RuntimeContextExecutionStatus
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.network import DEFAULT_NETWORK_STREAM_POLICY
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    StepOperationOrigin,
)
from perdura.abi.runtime_diagnostics import RuntimeDiagnosticCode
from perdura.api.http.deps import HostServerState
from perdura.app.email_connection_use_cases import EmailConnectionUseCases
from perdura.bootstrap.application_host import ShutdownClock
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    StepTerminalKind,
)
from perdura.primitive.identities import (
    ContextId as RuntimeContextId,
)
from perdura.primitive.identities import (
    EmailConnectionId,
    OperationId,
)
from perdura.primitive.identities import (
    RunId as RuntimeRunId,
)
from perdura.sdk import (
    ChannelId,
    Client,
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

# Half the transport's idle timeout: a connection closed within it was closed by
# the cancel, not by the idle timeout that would close a leaked one.
_CLOSED_BEFORE_THE_IDLE_TIMEOUT_SECONDS = (
    DEFAULT_NETWORK_STREAM_POLICY.idle_timeout_seconds / 2
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="This turn composes the loopback mailbox setup producer with a fixed observation report; it does not acquire dependencies.",
)
def _configure_mailbox_then_stop(
    *, imap_port: int, smtp_port: int
) -> ExecutePythonTurn:
    setup = setup_program(imap_port=imap_port, smtp_port=smtp_port)
    return execute_python_turn(
        "Configure the mailbox before its next invocation.",
        setup.code
        + '\nobservation_report = {"configured": True}\n'
        + written_report_return("observation_report", return_value=None),
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The mailbox name and scripted server coordinates are scenario data in a fixed asynchronous email-connect program.",
)
def _connect_program(*, handles: int, wait: bool) -> ExecutePythonTurn:
    """One Step that starts connecting and, if asked, parks until it is done.

    KEEP the follower when wait=True: await suspend() parks; the next Provider
    turn is a new Step. Collapse only a return-only turn after work that did not
    suspend.
    """

    names = [f"connecting_{index}" for index in range(handles)]
    connects = "\n".join(
        f'{name} = comms.email.connect(name="default")' for name in names
    )
    parked = "await suspend()\n" if wait else ""
    return execute_python_turn(
        "Starting to connect the committed mailbox.",
        f"""{connects}
submitted_types = [type(await item.handle()).__name__ for item in [{", ".join(names)}]]
{parked}""",
    )


_WAKE_MARKER = "connect-collector-wake.marker"
_CONNECT_WITH_SECONDARY_HANDLE_WAKE = execute_python_turn(
    "Starting the connection and a separate Shell Handle.",
    f"""from pathlib import Path

scenario_work = await work.create(
    goal="Connect the configured mailbox.",
    refs=[],
    done_when=["the mailbox connection is read"],
)
await scenario_work.start()
connecting_0 = comms.email.connect(name="default")
wake_work = await work.create(
    goal="Observe an independent Handle wake while the mailbox connects",
    refs=[],
    done_when=["the independent Handle result is read"],
)
await wake_work.start()
wake_session = await shell.new_session()
wake_marker = str(Path(me.agentdir) / {_WAKE_MARKER!r})
wake_handle = wake_session.spawn(
    [
        "bash",
        "-c",
        'while [ ! -e "$1" ]; do sleep 0.1; done; printf wake',
        "connect-collector-wake",
        wake_marker,
    ],
    timeout=None,
)
"""
    + return_expression(),
)


_COLLECT_AFTER_SECONDARY_HANDLE_WAKE = execute_python_turn(
    "Reading both terminal Handles and closing their WorkItems.",
    """mailbox = await connecting_0
wake_result = await wake_handle
await wake_session.close()
await scenario_work.complete()
await wake_work.complete()
observation_report = {
    "submitted_type": type(connecting_0).__name__,
    "mailbox_type": type(mailbox).__name__,
    "wake_stdout": wake_result["stdout"],
    "folders": list(await mailbox.list_folders()),
}
"""
    + written_report_return("observation_report", return_value=None),
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The selected email handle is scenario-owned; the generated turn only reads its result and writes an observation report.",
)
def _collect_program(*, handles: int, list_folders: bool) -> ExecutePythonTurn:
    gets = "\n".join(
        f"mailbox_{index} = await connecting_{index}" for index in range(handles)
    )
    folders = "list(await mailbox_0.list_folders())" if list_folders else "None"
    return execute_python_turn(
        "Collecting the connected mailbox.",
        f"""{gets}
observation_report = {{
    "submitted_types": submitted_types,
    "mailbox_types": [
        type(item).__name__
        for item in [{", ".join(f"mailbox_{index}" for index in range(handles))}]
    ],
    "folders": {folders},
}}
await scenario_work.complete()
"""
        + written_report_return("observation_report", return_value=None),
    )


# KEEP as a later Step when connect did not suspend: cancel from a later Step is the contract.
_CANCEL_PROGRAM = execute_python_turn(
    "Cancelling the connection from a later Step.",
    """cancel_first = await connecting_0.cancel()
cancel_second = await connecting_0.cancel()
observation_report = {"first": cancel_first, "second": cancel_second}
await scenario_work.complete()
"""
    + written_report_return("observation_report", return_value=None),
)


_RETURN_AGAIN = "The mailbox is configured."


class _HoldingInference(QueuedInferenceServer):
    """A model endpoint that holds one Agent turn until the test's condition holds.

    The Agent's Step that cancels must run while the connection attempt is in
    flight at the server, not before it has reached it. The server is the only
    place that can hold that turn, so the turn is held here rather than raced:
    ``hold_until`` blocks this request's handler thread on the mail server's own
    observation.
    """

    def __init__(
        self,
        responses: tuple[ScriptedTurn, ...],
        *,
        hold_turn: int | None = None,
        hold_until: Callable[[], object] = lambda: None,
    ) -> None:
        super().__init__(responses)
        self._responses = deque(responses)
        self._hold_turn = hold_turn
        self._hold_until = hold_until
        self._turns = 0
        self._lock = threading.Lock()
        self.held_turn_started = threading.Event()
        # Set once the configuring Run has ended; the script then belongs to
        # the Run the test starts next.
        self.configuring_run_ended = threading.Event()
        self._configuring_run_requests = 0

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        """Answer a notice that wakes the Agent before the connect is asked for.

        The configuring inference's one scripted turn configures the mailbox
        and writes its report. A notice committed around that end can wake the
        Agent for one more inference, depending on how the commits interleave.
        It is answered with a text reply here, by what it is, so it never
        takes a turn the connect inference's script counts on.
        """

        answered = super()._answer_outside_the_script(request)
        if answered is not None or self.configuring_run_ended.is_set():
            return answered
        with self._lock:
            self._configuring_run_requests += 1
            first = self._configuring_run_requests == 1
        return None if first else _RETURN_AGAIN

    def _select_response(self) -> ScriptedTurn:
        with self._lock:
            self._turns += 1
            held = self._turns == self._hold_turn
        if held:
            self.held_turn_started.set()
            self._hold_until()
        return self._responses.popleft()


def _connect_operations(snapshot: ContextState) -> tuple[OperationRecord, ...]:
    """The durable email connect Handle operations, told apart by their identity.

    The submitting syscall is an ordinary recorded operation with the same name;
    only the Handle operation's request arguments carry an ``email_connect``
    identity.
    """

    return tuple(
        operation
        for operation in snapshot.operations.operations
        if isinstance(operation.request.arguments, dict)
        and isinstance(operation.request.arguments.get("identity"), dict)
        and operation.request.arguments["identity"].get("kind") == "email_connect"
    )


def _shell_invocation_operations(snapshot: ContextState) -> tuple[OperationRecord, ...]:
    """The durable Shell Handle operations, excluding the synchronous spawn call."""

    return tuple(
        operation
        for operation in snapshot.operations.operations
        if isinstance(operation.request.arguments, dict)
        and isinstance(operation.request.arguments.get("identity"), dict)
        and operation.request.arguments["identity"].get("kind") == "shell_invocation"
    )


def _submitting_step_is_completed(
    snapshot: ContextState, operation: OperationRecord
) -> bool:
    origin = operation.origin
    assert isinstance(origin, StepOperationOrigin)
    step = next(step for step in snapshot.steps if step.step_id == origin.step_id)
    return (
        step.terminal is not None and step.terminal.kind is StepTerminalKind.COMPLETED
    )


async def _connect_run_id(
    state: HostServerState, started: MailboxContext, client: Client
) -> RuntimeRunId:
    sent = await client.channels.send_message(
        ContextId(started.context_id),
        ChannelId(started.channel_id),
        MessageRequest(message="Connect the configured mailbox."),
        idempotency_key=IdempotencyKey("connect-mailbox"),
    )
    assert isinstance(sent, Success), sent
    message_id = sent.unwrap().message_id
    snapshot = await wait_for_context_state(
        state,
        context_id=started.context_id,
        predicate=lambda current: any(
            run.invocation.communication_origin is not None
            and str(run.invocation.communication_origin.message_id) == message_id
            for run in current.runs
        ),
        what="the directed input to admit its execution",
    )
    return next(
        run.invocation.run_id
        for run in snapshot.runs
        if run.invocation.communication_origin is not None
        and str(run.invocation.communication_origin.message_id) == message_id
    )


async def _wait_for_connect_run(
    state: HostServerState, context_id: str, run_id: RuntimeRunId
) -> ContextState:
    return await wait_for_context_state(
        state,
        context_id=context_id,
        predicate=lambda snapshot: context_execution_status(snapshot)
        in {RuntimeContextExecutionStatus.IDLE, RuntimeContextExecutionStatus.FAILED},
        what="the email connect Run to settle",
        run_id=run_id,
    )


async def _wait_for_configuring_run_to_end(
    state: HostServerState,
    started: MailboxContext,
    client: Client,
    inference: _HoldingInference,
):
    """Join the inference that configures the mailbox, then hand the script on.

    The result is the Context's completion. The Context must also hold no
    live inference before the connect inference's turns are counted: a turn
    this inference still takes would otherwise be the connect inference's.
    """

    completed = await wait_for_context_completion(client, ContextId(started.context_id))
    await wait_for_context_state(
        state,
        context_id=started.context_id,
        predicate=lambda snapshot: bool(snapshot.code_runs.settled)
        and snapshot.code_runs.active_inference() is None,
        what="the configuring inference to end",
    )
    inference.configuring_run_ended.set()
    return completed


_OPEN_SCENARIO_WORK = """scenario_work = await work.create(
    goal="Connect the configured mailbox.",
    refs=[],
    done_when=["the mailbox connection is read"],
)
await scenario_work.start()
"""


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Joins this module's fixed connect and collect programs into one native turn; no process or installer is generated.",
)
def _connect_and_collect_program(
    *, handles: int, list_folders: bool
) -> ExecutePythonTurn:
    """One turn that opens its Work, connects and reads the mailbox."""

    connect = _connect_program(handles=handles, wait=False)
    collect = _collect_program(handles=handles, list_folders=list_folders)
    return execute_python_turn(
        collect.summary, _OPEN_SCENARIO_WORK + connect.code + collect.code
    )


async def _ask_to_connect(
    state: HostServerState, started: MailboxContext, client: Client
) -> int:
    """Ask the Agent to connect; the number of CodeRuns settled before."""

    settled = len(snapshot_of(state, started).code_runs.settled)
    sent = await client.channels.send_message(
        ContextId(started.context_id),
        ChannelId(started.channel_id),
        MessageRequest(message="Connect the configured mailbox."),
        idempotency_key=IdempotencyKey("connect-mailbox"),
    )
    assert isinstance(sent, Success), sent
    return settled


async def _wait_for_connect_code(
    state: HostServerState, started: MailboxContext, settled: int
) -> ContextState:
    """Wait until this many CodeRuns have settled and no inference is live."""

    snapshot = await wait_for_context_state(
        state,
        context_id=started.context_id,
        predicate=lambda current: len(current.code_runs.settled) >= settled
        and current.code_runs.active_inference() is None,
        what=f"{settled} CodeRuns to settle with no live inference",
    )
    for item in snapshot.code_runs.settled:
        assert item.outcome is CodeRunOutcome.SUCCEEDED, item.traceback
    return snapshot


def _submitting_code_has_ended(
    snapshot: ContextState, operation: OperationRecord
) -> bool:
    origin = operation.origin
    assert isinstance(origin, CodeRunOperationOrigin)
    return any(
        item.claim.claim_id == origin.claim_message_id
        and item.outcome is CodeRunOutcome.SUCCEEDED
        for item in snapshot.code_runs.settled
    )


async def _close_mailbox_context(client: Client, started: MailboxContext) -> None:
    context_id = ContextId(started.context_id)
    lifecycle = await client.workspaces.lifecycle(context_id)
    assert isinstance(lifecycle, Success), lifecycle
    closed = await client.workspaces.archive(
        context_id,
        PublicWorkspaceArchiveRequest(expected_revision=lifecycle.unwrap().revision),
        wait_for_archived=True,
        idempotency_key=IdempotencyKey("close-mailbox"),
    )
    assert isinstance(closed, Success), closed


async def _wait_for_connect_operation_terminal(
    state: HostServerState,
    context_id: RuntimeContextId,
    run_id: RuntimeRunId,
    operation_id: OperationId,
) -> ContextState:
    return await wait_for_context_state(
        state,
        context_id=str(context_id),
        predicate=lambda snapshot: snapshot.operations.require(operation_id).outcome
        is not None,
        what="the email connect Operation to settle",
        run_id=run_id,
    )


def _registered_connection_names(state: HostServerState) -> list[str]:
    """The canonical connections the Instance holds, read from Instance state."""

    return [
        item.name for item in state.services.runtime.state.gateways.email_connections
    ]


# ── ASYNC-001, ASYNC-002, LIFETIME-001 ──────────────────────────────────────


@pytest.mark.anyio
async def test_a_connect_is_submitted_by_code_that_ends_before_the_servers_greet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Code that submits a connect ends before the connection is made.

    Neither server sends a greeting until the test says so, so a connect that
    made its connection inside the submitting CodeRun could not have let that
    CodeRun end. A separate Shell Handle ends and a message starts a collecting
    inference while connect is still executing. The test holds that
    inference's model turn until the email Operation settles.
    """

    with (
        ScriptedSMTPServer(hold_greeting=True) as smtp,
        ScriptedIMAPServer(hold_greeting=True, idle_silent=True) as imap,
    ):
        release_held_turn = threading.Event()
        inference = _HoldingInference(
            (
                _configure_mailbox_then_stop(imap_port=imap.port, smtp_port=smtp.port),
                _CONNECT_WITH_SECONDARY_HANDLE_WAKE,
                _COLLECT_AFTER_SECONDARY_HANDLE_WAKE,
            ),
            hold_turn=3,
            hold_until=release_held_turn.wait,
        )
        async with a_started_run(
            tmp_path / "instance",
            monkeypatch,
            inference,
            task="connect a mailbox whose servers are slow to greet",
            configure_created=mailbox_permission_setup(
                imap_port=imap.port, smtp_port=smtp.port
            ),
        ) as (state, started, observe, _client):
            outer_run = await _wait_for_configuring_run_to_end(
                state, started, _client, inference
            )
            assert isinstance(outer_run, Success), outer_run
            settled = await _ask_to_connect(state, started, _client)
            admitted_snapshot = await _wait_for_connect_code(
                state, started, settled + 1
            )
            assert_default_mailbox_profile_admitted(admitted_snapshot)
            await smtp.until(
                lambda: smtp.accepted_connections >= 1,
                what="the attempt reached the SMTP server",
            )
            # Both the email Operation and the independent shell wake are
            # pending after the submitting code ended. The adapter opens SMTP
            # before IMAP, so the SMTP greeting must be released before an
            # IMAP connection can be accepted.
            in_flight = snapshot_of(state, started)
            (operation,) = _connect_operations(in_flight)
            assert operation.phase is OperationPhase.EXECUTING
            assert operation.result is None
            assert _submitting_code_has_ended(in_flight, operation)
            assert _registered_connection_names(state) == []
            (wake_operation,) = _shell_invocation_operations(in_flight)
            assert wake_operation.phase is OperationPhase.EXECUTING

            wake_marker = (
                context_shared_root(
                    tmp_path / "instance",
                    RuntimeContextId(str(started.context_id)),
                )
                / _WAKE_MARKER
            )
            try:
                wake_marker.write_text("wake", encoding="utf-8")
                await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda snapshot: snapshot.operations.require(
                        wake_operation.operation_id
                    ).outcome
                    is not None,
                    what="the independent shell Handle to end",
                )
                # A Handle's end does not wake the Agent; the person asks it to
                # collect while connect is still running.
                collect = await _client.channels.send_message(
                    ContextId(started.context_id),
                    ChannelId(started.channel_id),
                    MessageRequest(message="Collect the mailbox."),
                    idempotency_key=IdempotencyKey("collect-mailbox"),
                )
                assert isinstance(collect, Success), collect
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not inference.held_turn_started.is_set():
                        await anyio.sleep(0.01)

                # The collecting inference started before email connect
                # settled. Its model turn stays held until the email Operation
                # has settled.
                woken = snapshot_of(state, started)
                (still_connecting,) = _connect_operations(woken)
                assert still_connecting.phase is OperationPhase.EXECUTING
                (woken_shell_operation,) = _shell_invocation_operations(woken)
                assert woken_shell_operation.operation_id == wake_operation.operation_id
                assert woken_shell_operation.outcome is OperationOutcome.SUCCEEDED
                assert len(woken.code_runs.settled) == settled + 1
                assert woken.code_runs.active_inference() is not None

                smtp.release_greeting()
                imap.release_greeting()
                await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda snapshot: snapshot.operations.require(
                        operation.operation_id
                    ).outcome
                    is not None,
                    what="the email connect Operation to settle",
                )
                assert len(snapshot_of(state, started).code_runs.settled) == (
                    settled + 1
                )
            finally:
                release_held_turn.set()

            await _wait_for_connect_code(state, started, settled + 2)
            assert _registered_connection_names(state) == ["default"]
            assert smtp.open_connections >= 1
            assert imap.open_connections >= 1
            await _close_mailbox_context(_client, started)
            await smtp.until(
                lambda: smtp.closed_connections == smtp.accepted_connections,
                what="closed Context released SMTP",
            )
            await imap.until(
                lambda: imap.closed_connections == imap.accepted_connections,
                what="closed Context released IMAP",
            )
            assert _registered_connection_names(state) == []
            child_snapshot = snapshot_of(state, started)
            output = await read_written_json_object(
                tmp_path / "instance",
                ContextId(started.context_id),
                context="email connect observation report",
            )

            assert _registered_connection_names(state) == []
            assert imap.open_connections == 0

    assert (
        context_execution_status(outer_run.unwrap().state)
        is RuntimeContextExecutionStatus.IDLE
    ), outer_run.unwrap().error
    assert output == {
        "submitted_type": "EmailConnectHandle",
        "mailbox_type": "EmailHandle",
        "wake_stdout": "wake",
        "folders": list(FOLDERS),
    }
    (settled_connect,) = _connect_operations(child_snapshot)
    assert settled_connect.outcome is OperationOutcome.SUCCEEDED
    assert settled_connect.result is not None
    # CodeRuns: the configuring one, the submitting one, and the collector that
    # started while connect was still running.
    assert len(child_snapshot.code_runs.settled) == settled + 2


# ── SHARE-001 ───────────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_two_handles_for_one_name_make_one_connection_attempt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two connects for one name in one Step share one acquisition.

    Each handle is its own durable operation and each ``get()`` returns a mailbox,
    but the servers see one SMTP connection and one IMAP connection between them.
    """

    with (
        ScriptedSMTPServer(hold_greeting=True) as smtp,
        ScriptedIMAPServer(hold_greeting=True, idle_silent=True) as imap,
    ):
        inference = _HoldingInference(
            (
                _configure_mailbox_then_stop(imap_port=imap.port, smtp_port=smtp.port),
                *grounded_programs(
                    _connect_program(handles=2, wait=True),
                    _collect_program(handles=2, list_folders=False),
                ),
            ),
        )
        async with a_started_run(
            tmp_path / "instance",
            monkeypatch,
            inference,
            task="connect one mailbox twice in one step",
            configure_created=mailbox_permission_setup(
                imap_port=imap.port, smtp_port=smtp.port
            ),
        ) as (state, started, observe, _client):
            outer_run = await _wait_for_configuring_run_to_end(
                state, started, _client, inference
            )
            assert isinstance(outer_run, Success), outer_run
            connect_run_id = await _connect_run_id(state, started, _client)
            await wait_for_run_phase(
                state,
                context_id=started.context_id,
                run_id=connect_run_id,
                phase=RunPhase.WAITING,
            )
            await smtp.until(
                lambda: smtp.accepted_connections >= 1,
                what="the attempt reached the SMTP server",
            )
            assert len(_connect_operations(snapshot_of(state, started))) == 2

            smtp.release_greeting()
            imap.release_greeting()
            await _wait_for_connect_run(state, started.context_id, connect_run_id)
            assert _registered_connection_names(state) == ["default"]
            await _close_mailbox_context(_client, started)
            await smtp.until(
                lambda: smtp.closed_connections == smtp.accepted_connections,
                what="closed Context released SMTP",
            )
            await imap.until(
                lambda: imap.closed_connections == imap.accepted_connections,
                what="closed Context released IMAP",
            )
            assert _registered_connection_names(state) == []
            child_snapshot = snapshot_of(state, started)
            output = await read_written_json_object(
                tmp_path / "instance",
                ContextId(started.context_id),
                context="email connect shared-name observation report",
            )

    assert (
        context_execution_status(outer_run.unwrap().state)
        is RuntimeContextExecutionStatus.IDLE
    ), outer_run.unwrap().error
    assert output["submitted_types"] == ["EmailConnectHandle"] * 2
    assert output["mailbox_types"] == ["EmailHandle"] * 2
    assert len(_connect_operations(child_snapshot)) == 2
    assert {operation.outcome for operation in _connect_operations(child_snapshot)} == {
        OperationOutcome.SUCCEEDED
    }
    assert smtp.accepted_connections == 1
    assert imap.accepted_connections == 1


# ── CANCEL-001 ──────────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_cancel_closes_every_connection_the_attempt_opened(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancel from a later Step stops the attempt and closes what it opened.

    The Step that cancels is held until the attempt is at the SMTP server. After
    the cancel the servers are let past their greeting: a connection the runtime
    had really closed is seen as closed the moment a server reads from it, while
    one it still held open would stay open until the transport's idle timeout,
    which is far beyond this test's wait.
    """

    with (
        ScriptedSMTPServer(hold_greeting=True) as smtp,
        ScriptedIMAPServer(hold_greeting=True, idle_silent=True) as imap,
    ):
        inference = _HoldingInference(
            (
                _configure_mailbox_then_stop(imap_port=imap.port, smtp_port=smtp.port),
                *grounded_programs(
                    _connect_program(handles=1, wait=False),
                    _CANCEL_PROGRAM,
                ),
            ),
            hold_turn=GROUNDED_WORK_PRELUDE_STEPS + 3,
            hold_until=lambda: smtp.wait_until(
                lambda: smtp.accepted_connections >= 1,
                RUNTIME_OBSERVATION_BUDGET_SECONDS,
            ),
        )
        async with a_started_run(
            tmp_path / "instance",
            monkeypatch,
            inference,
            task="cancel a mailbox connection in flight",
            configure_created=mailbox_permission_setup(
                imap_port=imap.port, smtp_port=smtp.port
            ),
        ) as (state, started, observe, _client):
            outer_run = await _wait_for_configuring_run_to_end(
                state, started, _client, inference
            )
            assert isinstance(outer_run, Success), outer_run
            connect_run_id = await _connect_run_id(state, started, _client)
            await smtp.until(
                lambda: smtp.accepted_connections >= 1,
                what="the attempt reached the SMTP server before cancellation",
            )
            await wait_for_context_state(
                state,
                context_id=started.context_id,
                predicate=lambda snapshot: any(
                    operation.outcome is OperationOutcome.CANCELLED
                    for operation in _connect_operations(snapshot)
                ),
                what="the admitted connect operation was cancelled",
                run_id=connect_run_id,
            )
            smtp.release_greeting()
            imap.release_greeting()
            # This bound is the assertion: a connection the runtime still held
            # would be closed anyway once the transport's idle timeout ends it.
            with anyio.fail_after(_CLOSED_BEFORE_THE_IDLE_TIMEOUT_SECONDS):
                await smtp.until(
                    lambda: smtp.closed_connections == smtp.accepted_connections,
                    what="every accepted SMTP connection was closed",
                )
                await imap.until(
                    lambda: imap.closed_connections == imap.accepted_connections,
                    what="every accepted IMAP connection was closed",
                )
            assert _registered_connection_names(state) == []
            await _wait_for_connect_run(state, started.context_id, connect_run_id)
            await smtp.until(
                lambda: smtp.closed_connections == smtp.accepted_connections,
                what="settled Run released SMTP",
            )
            await imap.until(
                lambda: imap.closed_connections == imap.accepted_connections,
                what="settled Run released IMAP",
            )
            assert _registered_connection_names(state) == []
            child_snapshot = snapshot_of(state, started)
            output = await read_written_json_object(
                tmp_path / "instance",
                ContextId(started.context_id),
                context="email connect cancel observation report",
            )

    assert (
        context_execution_status(outer_run.unwrap().state)
        is RuntimeContextExecutionStatus.IDLE
    ), outer_run.unwrap().error
    first = output["first"]
    second = output["second"]
    assert isinstance(first, dict) and isinstance(second, dict)
    assert first["status"] == "cancelled"
    assert second["status"] == "already_ended"
    (cancelled,) = _connect_operations(child_snapshot)
    assert cancelled.outcome is OperationOutcome.CANCELLED


# ── COST-001, PEEK-001, ROW-001, EXCERPT-001 ────────────────────────────────

_MAILBOX_SIZE = 60

# KEEP: named_wake — connect wait=True parks; listing is the next Provider turn.
_LIST_PROGRAM = execute_python_turn(
    "Listing the connected mailbox twice, with different page sizes.",
    """account = await connecting_0
short_page = await account.list(limit=5)
rows = await account.list(limit=20)
listing_report = [
    {
        "subject": row.subject,
        "unread": row.unread,
        "has_attachments": row.has_attachments,
    }
    for row in rows
]""",
)

_READ_PROGRAM = execute_python_turn(
    "Reading the newest message the listing named.",
    """detail = await rows[0].read()
observation_report = {
    "short_page": len(short_page),
    "rows": listing_report,
    "text": detail["text"].strip(),
    "unread": rows[0].unread,
}
await scenario_work.complete()
"""
    + written_report_return("observation_report", return_value=None),
)


def _report_message(uid: int) -> bytes:
    """One report whose text is unique to it; every third one carries a file."""

    message = EmailMessage()
    message["From"] = "reports@example.test"
    message["To"] = "agent@example.test"
    message["Subject"] = f"Report {uid}"
    message.set_content(f"Body of report {uid}.")
    if uid % 3 == 0:
        message.add_attachment(
            attachment_bytes(4_000),
            maintype="application",
            subtype="pdf",
            filename=f"report-{uid}.pdf",
        )
    return message.as_bytes()


def _listing_fetch_counts(commands: list[ImapCommand]) -> list[int]:
    """How many FETCH commands each listing cost, told apart by its own SEARCH.

    ``get()`` also asks for the body structure, but only a listing asks for the
    named header fields, so only that FETCH belongs to a listing.
    """

    counts: list[int] = []
    for command in commands:
        if command.name == "SEARCH" and " ALL" in command.line:
            counts.append(0)
        elif command.name == "FETCH" and "HEADER.FIELDS" in command.line:
            counts[-1] += 1
    return counts


@pytest.mark.anyio
async def test_a_real_run_lists_a_mailbox_through_the_tool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``account.list()`` costs the same commands for 5 rows as for 20, reads nothing.

    The Agent's own Steps list the mailbox twice and then read one message with
    ``get()``. The mail server is the witness: it logs what each listing asked
    for and holds the flags afterwards, so the only message it can hold as read
    is the one ``get()`` read.
    """

    mailbox = {uid: _report_message(uid) for uid in range(1, _MAILBOX_SIZE + 1)}
    with (
        ScriptedSMTPServer(hold_greeting=True) as smtp,
        ScriptedIMAPServer(
            hold_greeting=True, idle_silent=True, mailbox=mailbox
        ) as imap,
    ):
        inference = _HoldingInference(
            (
                _configure_mailbox_then_stop(imap_port=imap.port, smtp_port=smtp.port),
                *grounded_programs(
                    _connect_program(handles=1, wait=True),
                    _LIST_PROGRAM,
                    _READ_PROGRAM,
                ),
            )
        )
        async with a_started_run(
            tmp_path / "instance",
            monkeypatch,
            inference,
            task="list a mailbox and read its newest message",
            configure_created=mailbox_permission_setup(
                imap_port=imap.port, smtp_port=smtp.port
            ),
        ) as (state, started, observe, _client):
            outer_run = await _wait_for_configuring_run_to_end(
                state, started, _client, inference
            )
            assert isinstance(outer_run, Success), outer_run
            connect_run_id = await _connect_run_id(state, started, _client)
            await wait_for_run_phase(
                state,
                context_id=started.context_id,
                run_id=connect_run_id,
                phase=RunPhase.WAITING,
            )
            await smtp.until(
                lambda: smtp.accepted_connections >= 1,
                what="the attempt reached the SMTP server",
            )
            smtp.release_greeting()
            imap.release_greeting()
            await _wait_for_connect_run(state, started.context_id, connect_run_id)
            output = await read_written_json_object(
                tmp_path / "instance",
                ContextId(started.context_id),
                context="email list observation report",
            )
        listing_fetches = _listing_fetch_counts(list(imap.commands))
        read_uids = imap.seen_uids

    assert (
        context_execution_status(outer_run.unwrap().state)
        is RuntimeContextExecutionStatus.IDLE
    ), outer_run.unwrap().error
    newest_first = list(range(_MAILBOX_SIZE, _MAILBOX_SIZE - 20, -1))
    assert output == {
        "short_page": 5,
        "rows": [
            {
                "subject": f"Report {uid}",
                "unread": True,
                "has_attachments": uid % 3 == 0,
            }
            for uid in newest_first
        ],
        "text": f"Body of report {_MAILBOX_SIZE}.",
        "unread": True,
    }
    short_page_fetches, page_fetches = listing_fetches
    assert short_page_fetches == page_fetches
    assert page_fetches < len(newest_first)
    assert read_uids == frozenset()


# ── Readable bodies and lazy attachment parts ──────────────────────────────

_QUOTATION = attachment_bytes(30_000)
_PRICE_LIST = attachment_bytes(50_000)[::-1]

# KEEP: named_wake — connect wait=True parks; reading is the next Provider turn.
_DOWNLOAD_PROGRAM = execute_python_turn(
    "Reading the quotation and saving its attachment.",
    """import hashlib
import os

account = await connecting_0
(message,) = await account.list(limit=5)
detail = await message.read()
first = await message.download_attachment(0)
escaped = await message.download_attachment(0, filename="../escape.pdf")
again = await message.download_attachment(0)
refused = {}
for label, index, bound in (("index", 7, None), ("max_bytes", 0, 100)):
    try:
        await message.download_attachment(index, max_bytes=bound)
        refused[label] = False
    except Exception:
        refused[label] = True
downloads = os.path.dirname(first["path"])


def digest(path):
    with open(path, "rb") as stream:
        return hashlib.sha256(stream.read()).hexdigest()


observation_report = {
    "text": detail["text"].strip(),
    "html": detail["html"].strip(),
    "attachments": detail["attachments"],
    "first": {key: first[key] for key in ("name", "content_type", "size_bytes", "index")},
    "names": [os.path.basename(item["path"]) for item in (first, escaped, again)],
    "under_agentdir": all(
        os.path.dirname(item["path"]) == os.path.join(str(me.agentdir), "downloads")
        for item in (first, escaped, again)
    ),
    "digests": [digest(item["path"]) for item in (first, escaped, again)],
    "listed": sorted(os.listdir(downloads)),
    "refused": refused,
}
await scenario_work.complete()
"""
    + written_report_return("observation_report", return_value=None),
)


def _quotation_message() -> bytes:
    message = EmailMessage()
    message["From"] = "delta@example.test"
    message["To"] = "agent@example.test"
    message["Subject"] = "Quotation Q-4471"
    message.set_content("Our quotation is attached.")
    message.add_alternative("<p>Our quotation is attached.</p>", subtype="html")
    message.add_attachment(
        _QUOTATION, maintype="application", subtype="pdf", filename="quotation.pdf"
    )
    message.add_attachment(
        _PRICE_LIST, maintype="application", subtype="pdf", filename="prices.pdf"
    )
    return message.as_bytes()


@pytest.mark.anyio
async def test_a_real_run_reads_a_body_and_saves_one_attachment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``get()`` reads the bodies and ``download_attachment()`` fetches one part.

    The mail server is the witness of every section the Agent's Steps asked for
    and of the flags it holds afterwards.
    """

    with (
        ScriptedSMTPServer(hold_greeting=True) as smtp,
        ScriptedIMAPServer(
            hold_greeting=True, idle_silent=True, mailbox={1: _quotation_message()}
        ) as imap,
    ):
        inference = _HoldingInference(
            (
                _configure_mailbox_then_stop(imap_port=imap.port, smtp_port=smtp.port),
                *grounded_programs(
                    _connect_program(handles=1, wait=True), _DOWNLOAD_PROGRAM
                ),
            )
        )
        async with a_started_run(
            tmp_path / "instance",
            monkeypatch,
            inference,
            task="read a quotation and save its attachment",
            configure_created=mailbox_permission_setup(
                imap_port=imap.port, smtp_port=smtp.port
            ),
        ) as (state, started, _observe, client):
            outer_run = await _wait_for_configuring_run_to_end(
                state, started, client, inference
            )
            assert isinstance(outer_run, Success), outer_run
            connect_run_id = await _connect_run_id(state, started, client)
            await wait_for_run_phase(
                state,
                context_id=started.context_id,
                run_id=connect_run_id,
                phase=RunPhase.WAITING,
            )
            await smtp.until(
                lambda: smtp.accepted_connections >= 1,
                what="the attempt reached the SMTP server",
            )
            smtp.release_greeting()
            imap.release_greeting()
            await _wait_for_connect_run(state, started.context_id, connect_run_id)
            output = await read_written_json_object(
                tmp_path / "instance",
                ContextId(started.context_id),
                context="email download observation report",
            )
        sections = [
            item
            for command in imap.commands
            if command.name == "FETCH"
            for item in re.findall(
                r"BODY(?:\.PEEK)?\[[^\]]*\]|RFC822(?:\.SIZE)?", command.line
            )
        ]
        read_uids = imap.seen_uids

    assert (
        context_execution_status(outer_run.unwrap().state)
        is RuntimeContextExecutionStatus.IDLE
    ), outer_run.unwrap().error
    digest = hashlib.sha256(_QUOTATION).hexdigest()
    assert output["text"] == "Our quotation is attached."
    assert output["html"] == "<p>Our quotation is attached.</p>"
    attachments = output["attachments"]
    assert isinstance(attachments, list)
    assert [
        (item["index"], item["name"], item["content_type"])
        for item in attachments
        if isinstance(item, dict)
    ] == [(0, "quotation.pdf", "application/pdf"), (1, "prices.pdf", "application/pdf")]
    assert output["first"] == {
        "name": "quotation.pdf",
        "content_type": "application/pdf",
        "size_bytes": len(_QUOTATION),
        "index": 0,
    }
    assert output["under_agentdir"] is True
    assert output["names"] == ["quotation.pdf", "escape.pdf", "quotation-1.pdf"]
    assert output["digests"] == [digest, digest, digest]
    assert output["listed"] == sorted(output["names"])
    assert output["refused"] == {"index": True, "max_bytes": True}
    # The read took the text and HTML sections and each download took the
    # quotation's section; nothing took the price list or the whole message,
    # including the INBOX watch reconciling the new mail on its own connection.
    content = [
        item for item in sections if "HEADER" not in item and item != "RFC822.SIZE"
    ]
    assert content == [
        "BODY.PEEK[1.1]",
        "BODY.PEEK[1.2]",
        "BODY.PEEK[2]",
        "BODY.PEEK[2]",
        "BODY.PEEK[2]",
    ]
    assert read_uids == frozenset()


@pytest.mark.anyio
async def test_restart_keeps_open_context_email_and_releases_closed_context_before_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "instance"
    with ScriptedSMTPServer() as smtp, ScriptedIMAPServer(idle_silent=True) as imap:
        inference = _HoldingInference(
            (
                _configure_mailbox_then_stop(imap_port=imap.port, smtp_port=smtp.port),
                _connect_and_collect_program(handles=1, list_folders=True),
            )
        )
        async with a_started_run(
            root,
            monkeypatch,
            inference,
            task="Retain the Context mailbox across restart",
            configure_created=mailbox_permission_setup(
                imap_port=imap.port, smtp_port=smtp.port
            ),
        ) as (state, started, observe, client):
            completed = await _wait_for_configuring_run_to_end(
                state, started, client, inference
            )
            assert isinstance(completed, Success), completed
            settled = await _ask_to_connect(state, started, client)
            await _wait_for_connect_code(state, started, settled + 1)
            (connection,) = EmailConnectionUseCases(
                state.services.runtime
            ).connections()
            assert connection.execution.context_id == started.context_id
            assert smtp.open_connections >= 1
            assert imap.open_connections >= 1
        assert smtp.open_connections == 0
        assert imap.open_connections == 0
        accepted_before_restart = smtp.accepted_connections
        app = create_test_http_app(root)
        async with app.router.lifespan_context(app):
            reopened = host_server_state(app)
            assert EmailConnectionUseCases(reopened.services.runtime).connections() == (
                connection,
            )
            assert smtp.accepted_connections == accepted_before_restart + 1
            snapshot = await reopened.services.runtime.snapshot(
                RuntimeContextId(started.context_id)
            )
            async with httpx.AsyncClient(
                base_url="http://perdura.test", transport=httpx.ASGITransport(app=app)
            ) as raw:
                attention = await raw.get(
                    "/ui-api/v1/diagnostics/attention",
                    params={"context_id": str(started.context_id)},
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                )
                assert attention.status_code == 200, attention.text
                residency_failures = [
                    item
                    for item in attention.json()
                    if item["subject"]
                    == RuntimeDiagnosticCode.CONTEXT_RESIDENCY_FAILED.value
                ]
                assert residency_failures == [], residency_failures
                closed = await raw.post(
                    f"/api/v1/workspaces/{started.context_id}:archive",
                    params={"wait_for_archived": "true"},
                    json={"expected_revision": snapshot.record.revision},
                    headers={
                        "Authorization": f"Bearer {http_app_token(app)}",
                        "X-Request-ID": "close-mailbox",
                        "Idempotency-Key": "close-mailbox",
                    },
                )
                assert closed.status_code == 200, closed.text
            assert (
                EmailConnectionUseCases(reopened.services.runtime).connections() == ()
            )
        accepted_after_close = (smtp.accepted_connections, imap.accepted_connections)
        closed_app = create_test_http_app(root)
        async with closed_app.router.lifespan_context(closed_app):
            assert (
                EmailConnectionUseCases(
                    host_server_state(closed_app).services.runtime
                ).connections()
                == ()
            )
            assert (
                smtp.accepted_connections,
                imap.accepted_connections,
            ) == accepted_after_close


@pytest.mark.anyio
async def test_archive_after_stop_is_requested_still_drops_the_email_lease(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Archive settlement commits the durable lease while the actor still accepts it.

    The stop clock is already marked and the Host is still serving. Leaving the
    lease behind would archive the Context and keep the connection the next
    Host is not supposed to restore.
    """

    root = tmp_path / "instance"
    with ScriptedSMTPServer() as smtp, ScriptedIMAPServer(idle_silent=True) as imap:
        inference = _HoldingInference(
            (
                _configure_mailbox_then_stop(imap_port=imap.port, smtp_port=smtp.port),
                _connect_and_collect_program(handles=1, list_folders=True),
            )
        )
        async with a_started_run(
            root,
            monkeypatch,
            inference,
            task="Archive a mailbox after stop is requested",
            configure_created=mailbox_permission_setup(
                imap_port=imap.port, smtp_port=smtp.port
            ),
        ) as (state, started, observe, client):
            completed = await _wait_for_configuring_run_to_end(
                state, started, client, inference
            )
            assert isinstance(completed, Success), completed
            settled = await _ask_to_connect(state, started, client)
            await _wait_for_connect_code(state, started, settled + 1)
            (connection,) = EmailConnectionUseCases(
                state.services.runtime
            ).connections()
            assert connection.execution.context_id == started.context_id
        assert smtp.open_connections == 0
        assert imap.open_connections == 0
        accepted_before_reopen = smtp.accepted_connections
        clock = ShutdownClock()
        app = create_test_http_app(root, shutdown_clock=clock, shutdown_deadline=30)
        async with app.router.lifespan_context(app):
            reopened = host_server_state(app)
            assert EmailConnectionUseCases(reopened.services.runtime).connections() == (
                connection,
            )
            assert smtp.accepted_connections == accepted_before_reopen + 1
            assert smtp.open_connections >= 1
            clock.mark()
            snapshot = await reopened.services.runtime.snapshot(
                RuntimeContextId(started.context_id)
            )
            async with httpx.AsyncClient(
                base_url="http://perdura.test", transport=httpx.ASGITransport(app=app)
            ) as raw:
                closed = await raw.post(
                    f"/api/v1/workspaces/{started.context_id}:archive",
                    params={"wait_for_archived": "true"},
                    json={"expected_revision": snapshot.record.revision},
                    headers={
                        "Authorization": f"Bearer {http_app_token(app)}",
                        "X-Request-ID": "archive-after-stop-requested",
                        "Idempotency-Key": "archive-after-stop-requested",
                    },
                )
                assert closed.status_code == 200, closed.text
            archived = await reopened.services.runtime.snapshot(
                RuntimeContextId(started.context_id)
            )
            assert archived.record.lifecycle is ContextLifecycle.CLOSED
            assert (
                EmailConnectionUseCases(reopened.services.runtime).connections() == ()
            )
            assert smtp.open_connections == 0
            assert imap.open_connections == 0
        accepted_after_archive = (smtp.accepted_connections, imap.accepted_connections)
        closed_app = create_test_http_app(root)
        async with closed_app.router.lifespan_context(closed_app):
            assert (
                EmailConnectionUseCases(
                    host_server_state(closed_app).services.runtime
                ).connections()
                == ()
            )
            assert (
                smtp.accepted_connections,
                imap.accepted_connections,
            ) == accepted_after_archive


@pytest.mark.anyio
async def test_a_failed_archive_release_retries_before_the_context_closes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused removal must not let the next public close drop the driver."""

    root = tmp_path / "instance"
    remove_calls = 0
    original_remove = EmailConnectionUseCases.remove

    async def remove_refused_once(
        self: EmailConnectionUseCases,
        connection_id: EmailConnectionId,
        *,
        operation_id: OperationId,
    ) -> None:
        nonlocal remove_calls
        remove_calls += 1
        if remove_calls == 1:
            raise RuntimeError("durable email removal refused")
        await original_remove(self, connection_id, operation_id=operation_id)

    with ScriptedSMTPServer() as smtp, ScriptedIMAPServer(idle_silent=True) as imap:
        inference = _HoldingInference(
            (
                _configure_mailbox_then_stop(imap_port=imap.port, smtp_port=smtp.port),
                _connect_and_collect_program(handles=1, list_folders=True),
            )
        )
        async with a_started_run(
            root,
            monkeypatch,
            inference,
            task="Retry archive after email removal fails",
            configure_created=mailbox_permission_setup(
                imap_port=imap.port, smtp_port=smtp.port
            ),
        ) as (state, started, _observe, client):
            completed = await _wait_for_configuring_run_to_end(
                state, started, client, inference
            )
            assert isinstance(completed, Success), completed
            settled = await _ask_to_connect(state, started, client)
            await _wait_for_connect_code(state, started, settled + 1)
            assert (
                len(EmailConnectionUseCases(state.services.runtime).connections()) == 1
            )
            monkeypatch.setattr(EmailConnectionUseCases, "remove", remove_refused_once)
            context_id = ContextId(started.context_id)
            lifecycle = await client.workspaces.lifecycle(context_id)
            assert isinstance(lifecycle, Success), lifecycle
            requested = await client.workspaces.archive(
                context_id,
                PublicWorkspaceArchiveRequest(
                    expected_revision=lifecycle.unwrap().revision
                ),
                wait_for_archived=False,
                idempotency_key=IdempotencyKey("archive-removal-fails"),
            )
            assert isinstance(requested, Success), requested
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while remove_calls < 1:
                    await anyio.sleep(0.01)
            retried = await client.workspaces.lifecycle(
                context_id, wait_for_archived=True
            )
            assert isinstance(retried, Success), retried
            archived = await state.services.runtime.snapshot(
                RuntimeContextId(started.context_id)
            )
            assert archived.record.lifecycle is ContextLifecycle.CLOSED
            assert EmailConnectionUseCases(state.services.runtime).connections() == ()
            assert smtp.open_connections == 0
            assert imap.open_connections == 0
