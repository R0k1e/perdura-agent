"""Confirmed Weixin QR login commits and wakes without a second getupdates probe.

The public Host and the real Weixin provider run here. The QR exchange is a
held provider double, and getupdates is a held transport boundary. The Agent's
code awaits the setup's settlement in the background and its inference ends.
Fresh confirmation must reach a saved profile, a settled lifecycle, the
CodeRun's settlement and the next inference while that boundary is still
held. Supplied credentials still cross it. A failed receiver start is one
attempt. Cancellation during startup does not overlap another connect: the
saved profile's residency replay may start only after that attempt releases
the owner lock, and a held connect is not a live receiver. A later inference's
code cancels the Handle an earlier CodeRun left pending and joins its startup.
The first inbound payload is delivered on the one receiver. Two contexts
released together each wake once and each start one receiver.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from helpers.builtin_plugins import builtin_plugin_module
from helpers.computing_step import COMPUTE_UNTIL_RELEASED, release_computing_step
from helpers.host_context_observation import (
    describe_context_progress,
    parked,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_state,
)
from helpers.queued_inference import (
    QueuedInferenceServer,
    code_tool_turn,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.syscall import (
    CodeOperationOrigin,
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    SyscallName,
)
from perdura.abi.plugin.gateway import IMSetupSessionState
from perdura.api.http.deps import HostServerState
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.kernel.context.code_run_state import (
    CodeRunOutcome,
    CodeRunRecord,
    InferenceAdmission,
)
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextHistoryNotLoaded, ContextState
from perdura.plugins.builtin.weixin.adapter import (
    EP_GET_UPDATES,
    WeixinAdapter,
    WeixinQRChallenge,
    WeixinQRCredentials,
)
from perdura.primitive.identities import ContextId, MessageId, OperationId
from perdura.sdk import (
    ChannelId,
    Client,
    ContextCreated,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    MessageRequest,
    PublicWorkspaceArchiveRequest,
)
from perdura.sdk import ContextId as PublicContextId
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.gateway")

_QR_SCAN_URL = "https://weixin.example.test/confirmation-wake-qr"
_ACCOUNT_ID = "weixin-account-42"
_SETUP_PERSON = "weixin-user-42"
_BASE_URL = "https://weixin.example.test/api"
_NEXT_CURSOR = "receiver-cursor-1"
# The longest inline wait the code tool admits, so code the test holds open
# never moves to the background on its own.
_INLINE_WAIT_SECONDS = 600.0

# The setup's code awaits the settlement in the background; the inference
# that started it answers with this note and ends.
_SETUP_WAITS = "The Weixin setup waits for the QR confirmation."
# The inference the settled CodeRun wakes answers with this note and ends.
_WOKE = "The login wake started this inference."

_AWAIT_SETTLEMENT_IN_BACKGROUND = code_tool_turn(
    "Start Weixin setup and await its settlement in the background.",
    """setup_handle = comms.weixin.setup.begin(name="main", scope="context")
challenge = await setup_handle
final = await setup_handle.settle()
{"session_id": setup_handle.session_id, "status": final["status"]}""",
    background=True,
    notify="always",
)

_SUPPLIED_CREDENTIALS = code_tool_turn(
    "Save Weixin credentials supplied on the setup call.",
    """setup_handle = comms.weixin.setup.begin(
    name="main",
    scope="context",
    account_id="supplied-account",
    token="supplied-token",
)
try:
    await setup_handle
except OperationFailed:
    pass
"""
    + return_expression(),
    wait=_INLINE_WAIT_SECONDS,
)

# The settlement Handle stays pending after this code ends, so the inference
# ends with nothing running.
_LEAVE_SETTLEMENT_PENDING = execute_python_turn(
    "Start Weixin setup and keep its settlement Handle.",
    """setup_handle = comms.weixin.setup.begin(name="main", scope="context")
challenge = await setup_handle
settlement = await setup_handle.settle().handle()
"""
    + return_expression(),
)

_CANCEL_REPORT = """first_cancel = await settlement.cancel()
second_cancel = await settlement.cancel()
import json
from pathlib import Path
report = {
    "session_id": setup_handle.session_id,
    "first_cancel": first_cancel,
    "second_cancel": second_cancel,
}
(Path(me.agentdir) / "cancel-report.json").write_text(
    json.dumps(report), encoding="utf-8"
)
"""

_CANCEL_DURING_STARTUP = code_tool_turn(
    "Start setup and cancel it from the code that holds its pending Handle.",
    """setup_handle = comms.weixin.setup.begin(name="main", scope="context")
await setup_handle
settlement = await setup_handle.settle().handle()
"""
    + COMPUTE_UNTIL_RELEASED
    + _CANCEL_REPORT
    + return_expression(),
    wait=_INLINE_WAIT_SECONDS,
)

_CANCEL_FROM_LATER_INFERENCE = code_tool_turn(
    "Cancel the pending setup from the inference this message started.",
    _CANCEL_REPORT + return_expression(),
    wait=_INLINE_WAIT_SECONDS,
)


class _LoginSignals:
    def __init__(self) -> None:
        self.waiting_for_confirmation = asyncio.Event()
        self.credentials_ready = asyncio.Event()
        self.confirmation_waiters = 0
        self.waiters_changed = asyncio.Condition()
        self.confirmed_at: float | None = None
        self.credentials: WeixinQRCredentials | None = None
        self.qr_artifact: Path | None = None


class _ControlledQRLoginClient:
    def __init__(self, signals: _LoginSignals) -> None:
        self._signals = signals

    async def start(self) -> WeixinQRChallenge:
        assert self._signals.qr_artifact is not None
        return WeixinQRChallenge(
            qrcode="confirmation-wake-token",
            scan_url=_QR_SCAN_URL,
            qr_artifact=str(self._signals.qr_artifact),
            expires_at=int((time.time() + 600.0) * 1000),
        )

    async def wait_confirmed(
        self, challenge: WeixinQRChallenge
    ) -> WeixinQRCredentials | None:
        assert challenge.scan_url == _QR_SCAN_URL
        async with self._signals.waiters_changed:
            self._signals.confirmation_waiters += 1
            self._signals.waiters_changed.notify_all()
        self._signals.waiting_for_confirmation.set()
        await self._signals.credentials_ready.wait()
        if self._signals.credentials is not None and self._signals.confirmed_at is None:
            self._signals.confirmed_at = time.time()
        return self._signals.credentials


class _GetUpdatesGate:
    """Hold every getupdates call until the test releases a response."""

    def __init__(self) -> None:
        self.calls = 0
        self.cursors: list[str] = []
        self.message_responses = 0
        self.entered = asyncio.Event()
        self._calls_changed = asyncio.Condition()
        self._responses: asyncio.Queue[Mapping[str, object]] = asyncio.Queue()

    def respond(self, payload: Mapping[str, object]) -> None:
        self._responses.put_nowait(payload)

    async def hold(self, body: object) -> httpx.Response:
        cursor = ""
        if isinstance(body, dict):
            raw_cursor = body.get("get_updates_buf")
            if raw_cursor is not None:
                cursor = str(raw_cursor)
        async with self._calls_changed:
            self.calls += 1
            self.cursors.append(cursor)
            self.entered.set()
            self._calls_changed.notify_all()
        payload = await self._responses.get()
        messages = payload.get("msgs")
        if isinstance(messages, list) and messages:
            self.message_responses += 1
        return httpx.Response(
            200,
            json=dict(payload),
            request=httpx.Request("POST", f"{_BASE_URL}/{EP_GET_UPDATES}"),
        )

    async def wait_calls(self, count: int) -> None:
        async with self._calls_changed:
            while self.calls < count:
                await self._calls_changed.wait()


class _HeldReceiverStartup:
    """Hold each receiver startup and tell setup-owned attempts from replayed ones.

    Context residency replays a saved profile and may start it before or after
    the setup session does, so which attempt is first is not fixed. A startup
    begun by the setup session runs in its setup task; that attempt is what a
    setup cancel must join.
    """

    def __init__(self) -> None:
        self.calls = 0
        self.in_flight = 0
        self.max_in_flight = 0
        self.setup_in_flight = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def connect(self, adapter: WeixinAdapter) -> None:
        del adapter
        task = asyncio.current_task()
        from_setup = task is not None and task.get_name().startswith("plugin-gateway-")
        self.calls += 1
        self.in_flight += 1
        self.setup_in_flight += from_setup
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        self.entered.set()
        try:
            await self.release.wait()
            raise asyncio.CancelledError()
        finally:
            self.in_flight -= 1
            self.setup_in_flight -= from_setup


def _install_held_startup(monkeypatch: pytest.MonkeyPatch) -> _HeldReceiverStartup:
    held = _HeldReceiverStartup()
    adapter_type = builtin_plugin_module("weixin", "adapter").WeixinAdapter

    async def connect(adapter: WeixinAdapter) -> None:
        await held.connect(adapter)

    monkeypatch.setattr(adapter_type, "connect", connect)
    return held


def _install_startup_failing_when_its_context_closes(
    monkeypatch: pytest.MonkeyPatch,
    closing: Callable[[], bool],
) -> asyncio.Event:
    """Fail each receiver startup with an ordinary error once its Context closes.

    A closing Context retires the bindings its startup reads, so the startup
    fails with a plain error. This one raises it the moment the Context stops
    being open, ahead of the close's own cancellation of the setup worker.
    """

    entered = asyncio.Event()
    adapter_type = builtin_plugin_module("weixin", "adapter").WeixinAdapter

    async def connect(adapter: WeixinAdapter) -> None:
        del adapter
        entered.set()
        while not closing():
            await asyncio.sleep(0)
        raise RuntimeError("the Context closed under this startup")

    monkeypatch.setattr(adapter_type, "connect", connect)
    return entered


@asynccontextmanager
async def _release_on_exit(
    event: asyncio.Event,
    entered: asyncio.Event,
    diagnose: Callable[[], None] | None = None,
) -> AsyncIterator[asyncio.Event]:
    expired = asyncio.Event()

    async def bound() -> None:
        await entered.wait()
        await asyncio.sleep(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        expired.set()
        try:
            if diagnose is not None:
                diagnose()
            for task in asyncio.all_tasks():
                chain: object = task.get_coro()
                frames: list[str] = []
                while inspect.iscoroutine(chain):
                    frame = chain.cr_frame
                    if frame is not None:
                        frames.append(
                            f"{frame.f_code.co_filename}:{frame.f_lineno}:{frame.f_code.co_name}"
                        )
                    chain = chain.cr_await
                print(
                    json.dumps(
                        {
                            "event": "weixin.startup_waiter_pending",
                            "task": task.get_name(),
                            "await_chain": frames,
                        }
                    ),
                    flush=True,
                )
        finally:
            event.set()

    watchdog = asyncio.create_task(bound(), name="weixin-startup-probe-cleanup")
    try:
        yield expired
    finally:
        event.set()
        watchdog.cancel()
        await asyncio.gather(watchdog, return_exceptions=True)


def _cancel_snapshot(
    host: HostServerState,
    store_root: Path,
    context_id: str,
    inference: QueuedInferenceServer,
) -> None:
    snapshot = host.services.runtime.resident_state(ContextId(context_id))
    names = {
        SyscallName(f"im.setup.{name}")
        for name in ("begin", "lifecycle", "settle", "cancel")
    }
    operations = [
        {
            "id": str(operation.operation_id),
            "name": str(operation.request.name),
            "kind": operation.request.arguments.get("kind"),
            "claim": None
            if (claim := _code_run_claim(snapshot, operation)) is None
            else str(claim),
            "phase": operation.phase.value,
            "outcome": None if operation.outcome is None else operation.outcome.value,
            "has_result": operation.result is not None,
            "has_error": operation.error is not None,
        }
        for operation in _known_operations(snapshot)
        if operation.request.name in names
    ]
    report_path = (
        context_shared_root(store_root, ContextId(context_id)) / "cancel-report.json"
    )
    report = (
        json.loads(report_path.read_text(encoding="utf-8"))
        if report_path.is_file()
        else None
    )
    print(
        json.dumps(
            {
                "event": "weixin.cancel_control_snapshot",
                "context": context_id,
                "requests": inference.request_count,
                "inferences": [
                    {"id": str(fact.inference_id), "phase": fact.phase.value}
                    for fact in inference_read_facts(snapshot)
                ],
                "code_runs": [
                    {"id": str(record.code_run_id), "settled": record.settled_at}
                    for record in snapshot.code_runs.records
                ],
                "operations": operations,
                "cancel_report": report,
            }
        ),
        flush=True,
    )


def _install_qr_login(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _LoginSignals:
    signals = _LoginSignals()
    artifact = tmp_path / "weixin-confirmation-qr.txt"
    artifact.write_text("controlled QR artifact", encoding="utf-8")
    signals.qr_artifact = artifact
    monkeypatch.setattr(
        builtin_plugin_module("weixin", "adapter"),
        "build_weixin_qr_login_client",
        lambda **_kwargs: _ControlledQRLoginClient(signals),
    )
    return signals


def _install_getupdates_gate(monkeypatch: pytest.MonkeyPatch) -> _GetUpdatesGate:
    original = httpx.AsyncClient.post
    gate = _GetUpdatesGate()

    async def routed(client, url, *args, **kwargs):
        if str(url).endswith(f"/{EP_GET_UPDATES}"):
            return await gate.hold(kwargs.get("json"))
        return await original(client, url, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", routed)
    return gate


def _confirm(signals: _LoginSignals) -> None:
    signals.credentials = WeixinQRCredentials(
        account_id=_ACCOUNT_ID,
        token="controlled-weixin-secret",
        base_url=_BASE_URL,
        user_id=_SETUP_PERSON,
    )
    signals.credentials_ready.set()


def _known_operations(snapshot: ContextState) -> tuple[OperationRecord, ...]:
    """Every Operation when the history is loaded, else the current ones.

    A Context whose inference ended may drop its history from residency; its
    unsettled Operations stay current.
    """

    try:
        return tuple(snapshot.operations.operations)
    except ContextHistoryNotLoaded:
        return tuple(snapshot.current_operations.operations)


def _lifecycle_operations(snapshot: ContextState) -> tuple[OperationRecord, ...]:
    return tuple(
        operation
        for operation in _known_operations(snapshot)
        if operation.request.name == SyscallName("im.setup.lifecycle")
        and operation.request.arguments.get("kind") == "im_setup_lifecycle"
    )


def _lifecycle(snapshot: ContextState) -> OperationRecord:
    matches = _lifecycle_operations(snapshot)
    if len(matches) != 1:
        raise AssertionError(
            f"expected one IM setup lifecycle, got {matches!r}; "
            f"{describe_context_progress(snapshot)}"
        )
    return matches[0]


def _code_run_claim(
    snapshot: ContextState, operation: OperationRecord
) -> MessageId | None:
    """The claim of the CodeRun whose code started this Operation, if any."""

    origin = operation.origin
    seen: set[OperationId] = set()
    while isinstance(origin, CodeOperationOrigin):
        if origin.code_operation_id in seen:
            return None
        seen.add(origin.code_operation_id)
        parent = snapshot.operations.get(origin.code_operation_id)
        if parent is None:
            return None
        origin = parent.origin
    if isinstance(origin, CodeRunOperationOrigin):
        return origin.claim_message_id
    return None


def _noted(snapshot: ContextState, text: str) -> int:
    return sum(1 for note in snapshot.code_runs.notes if note.text == text)


def _setup_code_run(snapshot: ContextState) -> CodeRunRecord:
    """The CodeRun that began the setup: the Context's first one."""

    if not snapshot.code_runs.records:
        raise AssertionError(
            f"expected the setup CodeRun; {describe_context_progress(snapshot)}"
        )
    return snapshot.code_runs.records[0]


async def _create_context(client: Client, *, task: str, key: str) -> ContextCreated:
    created = await client.contexts.create(
        ContextCreateRequest(
            instructions=task,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
                sandbox=SandboxMode.WORKSPACE_WRITE,
            ),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created
    return created.unwrap()


async def _wait_until_setup_waits(
    state: HostServerState, context_id: str
) -> ContextState:
    """The setup's code awaits in the background after its inference ended."""

    return await wait_for_context_state(
        state,
        context_id=context_id,
        predicate=lambda observed: bool(
            _lifecycle_operations(observed)
            and observed.code_runs.running
            and observed.code_runs.active_inference() is None
            and _noted(observed, _SETUP_WAITS) == 1
            and any(
                _is_settlement_handle(operation)
                for operation in _known_operations(observed)
            )
        ),
        what="the setup's inference to end while its code awaits the settlement",
    )


async def _wait_until_parked(state: HostServerState, context_id: str) -> ContextState:
    """The code that keeps the settlement Handle ended, and so did its inference."""

    return await wait_for_context_state(
        state,
        context_id=context_id,
        predicate=lambda observed: bool(
            parked(observed)
            and _lifecycle_operations(observed)
            and any(
                _is_settlement_handle(operation)
                for operation in _known_operations(observed)
            )
        ),
        what="the setup's code and inference to end with its Handle pending",
    )


async def _profiles(dashboard: httpx.AsyncClient, context_id: str) -> list[object]:
    response = await dashboard.get(
        f"/ui-api/v1/contexts/{context_id}/plugins/weixin/config"
    )
    assert response.status_code == 200, response.text
    profiles = response.json()["config"]["local_values"].get("profiles", [])
    assert isinstance(profiles, list)
    return profiles


async def _presence(dashboard: httpx.AsyncClient) -> list[dict[str, object]]:
    response = await dashboard.get("/ui-api/v1/plugins/im/presence")
    assert response.status_code == 200, response.text
    body = response.json()
    assert isinstance(body, list)
    return [
        item
        for item in body
        if isinstance(item, dict) and item.get("platform") == "weixin"
    ]


async def _session(dashboard: httpx.AsyncClient, session_id: str) -> dict[str, object]:
    response = await dashboard.get(
        f"/ui-api/v1/plugins/weixin/im/sessions/{session_id}"
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert isinstance(body, dict)
    return body


def _is_settlement_handle(operation: OperationRecord) -> bool:
    """The durable wait, not the syscall that submitted it.

    Both records are named ``im.setup.settle``. The Handle is the one whose
    request carries the setup identity; the syscall only returns that Handle.
    """

    arguments = operation.request.arguments
    if not isinstance(arguments, dict):
        return False
    return operation.request.name == SyscallName("im.setup.settle") and isinstance(
        arguments.get("identity"), dict
    )


def _settle_operation(snapshot: ContextState) -> OperationRecord:
    matches = tuple(
        operation
        for operation in snapshot.operations.operations
        if _is_settlement_handle(operation)
    )
    if len(matches) != 1:
        raise AssertionError(
            f"expected one IM setup settlement Handle, got {matches!r}; "
            f"{describe_context_progress(snapshot)}"
        )
    return matches[0]


def _wakes_reading(
    snapshot: ContextState, record: CodeRunRecord
) -> tuple[InferenceAdmission, ...]:
    """The inferences that read this CodeRun's settlement."""

    if record.settled_message_id is None:
        return ()
    return snapshot.code_runs.admissions_reading(record.settled_message_id)


def _wake_committed(snapshot: ContextState) -> bool:
    lifecycle = _lifecycle_operations(snapshot)
    if not lifecycle or lifecycle[0].phase is not OperationPhase.SETTLED:
        return False
    if not snapshot.code_runs.records:
        return False
    return any(
        admission.lifecycle is not None and admission.lifecycle.settled_at is not None
        for admission in _wakes_reading(snapshot, _setup_code_run(snapshot))
    ) and bool(_noted(snapshot, _WOKE))


def _assert_prompt_wake(
    snapshot: ContextState,
    *,
    context_id: str,
    confirmed_at: float,
    model_request_received_at: float | None = None,
    model_session_id: str | None = None,
) -> None:
    final_lifecycle = _lifecycle(snapshot)
    assert final_lifecycle.outcome is OperationOutcome.SUCCEEDED
    assert final_lifecycle.terminal_at is not None
    assert final_lifecycle.terminal_at >= confirmed_at
    assert final_lifecycle.context_id == ContextId(context_id)
    record = _setup_code_run(snapshot)
    settlement = snapshot.code_runs.settlement(record.code_run_id)
    assert settlement is not None
    assert settlement.outcome is CodeRunOutcome.SUCCEEDED, settlement.traceback
    assert settlement.wakes
    assert record.settled_at is not None
    assert record.settled_at >= final_lifecycle.terminal_at
    settle = _settle_operation(snapshot)
    assert settle.outcome is OperationOutcome.SUCCEEDED
    assert _code_run_claim(snapshot, settle) == record.claim_id
    wakes = _wakes_reading(snapshot, record)
    if len(wakes) != 1:
        raise AssertionError(
            "expected one inference woken by the setup's settlement, "
            f"got {wakes!r}; {describe_context_progress(snapshot)}"
        )
    (woken,) = wakes
    # One inference started the setup, and one more woke on its settlement.
    assert len(snapshot.code_runs.admissions) == 2
    assert woken.context_id == ContextId(context_id)
    assert woken.origin.operation_id != record.inference_id
    assert woken.admitted_at >= record.settled_at
    assert woken.lifecycle is not None
    assert woken.lifecycle.failure is None, woken.lifecycle
    assert _noted(snapshot, _WOKE) == 1

    if model_request_received_at is not None:
        assert model_request_received_at >= woken.admitted_at
        print(
            json.dumps(
                {
                    "event": "weixin.confirmation_wake_trace",
                    "context_id": context_id,
                    "setup_code_run_id": str(record.code_run_id),
                    "wake_inference_id": str(woken.origin.operation_id),
                    "lifecycle_operation_id": str(final_lifecycle.operation_id),
                    "settlement_operation_id": str(settle.operation_id),
                    "settled_message_id": str(record.settled_message_id),
                    "qr_confirmation_received_at": confirmed_at,
                    "credential_commit_event_at": final_lifecycle.terminal_at,
                    "code_run_settled_at": record.settled_at,
                    "wake_inference_admitted_at": woken.admitted_at,
                    "model_request_received_at": model_request_received_at,
                    "observed_model_session_id": model_session_id,
                }
            ),
            flush=True,
        )


def _step_report(shared: Path) -> dict[str, object]:
    payload = json.loads((shared / "cancel-report.json").read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise AssertionError("cancel report must be an object")
    return {str(key): value for key, value in payload.items()}


async def _wait_for_session_state(
    dashboard: httpx.AsyncClient,
    session_id: str,
    expected: str,
    *,
    host: HostServerState,
    context_id: str,
) -> dict[str, object]:
    await wait_for_context_state(
        host,
        context_id=context_id,
        predicate=lambda observed: any(
            _is_settlement_handle(operation)
            and operation.phase is OperationPhase.SETTLED
            for operation in observed.operations.operations
        ),
        what="the setup settlement Handle to commit the terminal session state",
    )
    session = await _session(dashboard, session_id)
    assert session["state"] == expected, session
    return session


def _code_settled_and_parked(snapshot: ContextState, code_runs: int) -> bool:
    """The cancelling code awaited both cancels, settled, and its inference ended."""

    return len(snapshot.code_runs.settled) >= code_runs and parked(snapshot)


@pytest.mark.anyio
async def test_confirmed_qr_commits_and_wakes_while_getupdates_stays_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals = _install_qr_login(monkeypatch, tmp_path)
    gate = _install_getupdates_gate(monkeypatch)
    connect_calls = 0
    adapter_type = builtin_plugin_module("weixin", "adapter").WeixinAdapter
    original_connect = adapter_type.connect

    async def count_connect(adapter: WeixinAdapter) -> None:
        nonlocal connect_calls
        connect_calls += 1
        await original_connect(adapter)

    monkeypatch.setattr(adapter_type, "connect", count_connect)
    store_root = tmp_path / "weixin-confirmation-wake"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_AWAIT_SETTLEMENT_IN_BACKGROUND, _SETUP_WAITS, _WOKE),
    ) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                started = await _create_context(
                    client,
                    task="Confirm Weixin and wake when login is saved.",
                    key="run:weixin-confirmation-wake",
                )
                context_id = started.context_id
                async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await signals.waiting_for_confirmation.wait()
                waiting = await _wait_until_setup_waits(state, context_id)
                lifecycle = _lifecycle(waiting)
                assert lifecycle.phase is OperationPhase.EXECUTING
                assert inference.request_count == 2
                _confirm(signals)
                await wait_for_context_state(
                    state,
                    context_id=context_id,
                    predicate=lambda observed: (
                        _wake_committed(observed) and inference.request_count >= 3
                    ),
                    what="login commit, the setup's settlement, and the next inference",
                )
                committed = await read_test_context_state(
                    store_root, ContextId(context_id)
                )
                assert gate.message_responses == 0
                assert signals.confirmed_at is not None
                _assert_prompt_wake(
                    committed,
                    context_id=context_id,
                    confirmed_at=signals.confirmed_at,
                    model_request_received_at=inference.received_request_times[2],
                    model_session_id=inference.received_session_ids[2],
                )
                assert inference.request_count == 3
                assert inference.exhausted_requests == 0
                assert connect_calls == 1
                async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await gate.entered.wait()
                assert gate.calls == 1
                assert gate.cursors == [""]
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    profiles = await _profiles(dashboard, context_id)
                    assert len(profiles) == 1
                    profile = profiles[0]
                    assert isinstance(profile, dict)
                    assert profile["fields"]["account_id"] == _ACCOUNT_ID
                    assert profile["account_identity"]["principal"] == _ACCOUNT_ID
                    assert profile["setup_principal"] == _SETUP_PERSON
                    principal = profile["account_identity"]["principal"]
                    assert profile["setup_principal"] != principal
                    before_message = await _presence(dashboard)
                    assert len(before_message) == 1
                    assert before_message[0]["last_received_at"] is None
                    assert before_message[0]["awaiting_first_message"] is True
                    session = await _session(
                        dashboard, str(lifecycle.request.arguments["session_id"])
                    )
                    assert session["state"] == IMSetupSessionState.COMPLETED.value
                gate.respond(
                    {
                        "ret": 0,
                        "get_updates_buf": _NEXT_CURSOR,
                        "msgs": [
                            {
                                "message_id": "message-1",
                                "from_user_id": _SETUP_PERSON,
                                "to_user_id": _ACCOUNT_ID,
                                "item_list": [
                                    {"type": 1, "text_item": {"text": "hello"}}
                                ],
                            }
                        ],
                    }
                )
                async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await gate.wait_calls(2)
                assert gate.cursors == ["", _NEXT_CURSOR]
                assert gate.message_responses == 1
                assert connect_calls == 1
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    heard = await _presence(dashboard)
                assert len(heard) == 1
                assert heard[0]["last_received_at"] is not None
                assert heard[0]["last_drop_reason"] == ""
                [retained] = state.services.runtime.state.gateways.im_discoveries
                assert retained.header.account.owner.owner_id == context_id
                assert retained.header.account.account_identity == _ACCOUNT_ID
                assert (
                    retained.header.account.service_identity
                    == profile["account_identity"]["service"]
                )
                assert retained.header.chat_id == _SETUP_PERSON
                assert retained.header.sender_id == _SETUP_PERSON
                assert retained.packet_resource_id is not None


@pytest.mark.anyio
async def test_supplied_credentials_still_fail_on_the_real_getupdates_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _install_getupdates_gate(monkeypatch)
    store_root = tmp_path / "weixin-supplied-invalid"
    async with scripted_inference(store_root, monkeypatch, (_SUPPLIED_CREDENTIALS,)):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                started = await _create_context(
                    client,
                    task="Reject supplied Weixin credentials.",
                    key="run:weixin-supplied-invalid",
                )
                async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await gate.entered.wait()
                assert gate.calls == 1
                gate.respond({"ret": 1, "errmsg": "rejected"})
                failed = await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda observed: (
                        (lifecycle := _lifecycle_operations(observed))
                        and lifecycle[0].phase is OperationPhase.SETTLED
                        and lifecycle[0].outcome is OperationOutcome.FAILED
                    ),
                    what="supplied credentials to fail verification",
                )
                assert _lifecycle(failed).outcome is OperationOutcome.FAILED
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    assert await _profiles(dashboard, started.context_id) == []
                    assert await _presence(dashboard) == []
                assert gate.calls == 1
                assert gate.message_responses == 0


@pytest.mark.anyio
async def test_receiver_startup_failure_saves_the_profile_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals = _install_qr_login(monkeypatch, tmp_path)
    connect_calls = 0
    adapter_type = builtin_plugin_module("weixin", "adapter").WeixinAdapter

    async def fail_connect(adapter: WeixinAdapter) -> None:
        nonlocal connect_calls
        del adapter
        connect_calls += 1
        raise ValueError("receiver startup refused")

    monkeypatch.setattr(adapter_type, "connect", fail_connect)
    store_root = tmp_path / "weixin-startup-failure"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_AWAIT_SETTLEMENT_IN_BACKGROUND, _SETUP_WAITS, _WOKE),
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                started = await _create_context(
                    client,
                    task="Keep a saved Weixin profile when transport startup fails.",
                    key="run:weixin-startup-failure",
                )
                context_id = started.context_id
                async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await signals.waiting_for_confirmation.wait()
                await _wait_until_setup_waits(state, context_id)
                _confirm(signals)
                failed = await wait_for_context_state(
                    state,
                    context_id=context_id,
                    predicate=lambda observed: (
                        (lifecycle := _lifecycle_operations(observed))
                        and lifecycle[0].phase is OperationPhase.SETTLED
                    ),
                    what="startup failure to settle the setup lifecycle",
                )
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    profiles = await _profiles(dashboard, context_id)
                    session = await _wait_for_session_state(
                        dashboard,
                        str(_lifecycle(failed).request.arguments["session_id"]),
                        IMSetupSessionState.FAILED.value,
                        host=state,
                        context_id=context_id,
                    )
                    presence = await _presence(dashboard)
                # Context residency replays the saved profile and may attempt its
                # startup again, so the attempt count is not fixed; the saved
                # profile and the failed session are.
                assert connect_calls >= 1
                assert len(profiles) == 1
                assert isinstance(profiles[0], dict)
                assert profiles[0]["account_identity"]["principal"] == _ACCOUNT_ID
                assert session["state"] == IMSetupSessionState.FAILED.value
                assert presence == []
                assert _lifecycle(failed).context_id == ContextId(context_id)


@pytest.mark.anyio
async def test_setup_handle_cancel_joins_startup_without_overlapping_receivers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals = _install_qr_login(monkeypatch, tmp_path)
    held = _install_held_startup(monkeypatch)
    store_root = tmp_path / "weixin-cancel-startup"
    context_id = ""
    async with scripted_inference(
        store_root, monkeypatch, (_CANCEL_DURING_STARTUP,)
    ) as inference:
        app = create_test_http_app(store_root)
        async with (
            app.router.lifespan_context(app),
            _release_on_exit(
                held.release,
                held.entered,
                lambda: _cancel_snapshot(
                    host_server_state(app), store_root, context_id, inference
                ),
            ) as startup_timeout,
        ):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                started = await _create_context(
                    client,
                    task="Cancel Weixin while its receiver is starting.",
                    key="run:weixin-cancel-startup",
                )
                context_id = started.context_id
                async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await signals.waiting_for_confirmation.wait()
                await wait_for_context_state(
                    state,
                    context_id=context_id,
                    predicate=lambda observed: any(
                        _is_settlement_handle(operation)
                        for operation in _known_operations(observed)
                    ),
                    what="the settlement Handle to be submitted by the running code",
                )
                _confirm(signals)
                async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await held.entered.wait()
                assert held.calls == 1
                assert held.in_flight == 1
                shared = context_shared_root(store_root, ContextId(context_id))
                release_computing_step(shared)
                await wait_for_context_state(
                    state,
                    context_id=context_id,
                    predicate=lambda observed: _code_settled_and_parked(observed, 1),
                    what="the Handle cancellation and its code to finish",
                )
                cancelled = await read_test_context_state(
                    store_root, ContextId(context_id)
                )
                assert not startup_timeout.is_set()
                assert held.setup_in_flight == 0
                assert held.calls in {1, 2}
                assert held.max_in_flight == 1
                assert held.in_flight <= 1
                settlement = _settle_operation(cancelled)
                assert settlement.outcome is OperationOutcome.CANCELLED
                assert inference.exhausted_requests == 0
                assert inference.unserved_turns == 0
                report = _step_report(shared)
                assert report["first_cancel"] == {"status": "cancelled"}
                assert report["second_cancel"] == {"status": "already_ended"}
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    profiles = await _profiles(dashboard, context_id)
                    session = await _session(
                        dashboard,
                        str(_lifecycle(cancelled).request.arguments["session_id"]),
                    )
                    presence = await _presence(dashboard)
                assert len(profiles) == 1
                assert session["state"] == IMSetupSessionState.CANCELLED.value
                assert presence == []


@pytest.mark.anyio
async def test_a_later_inference_cancel_joins_the_source_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals = _install_qr_login(monkeypatch, tmp_path)
    held = _install_held_startup(monkeypatch)
    store_root = tmp_path / "weixin-cancel-from-later-inference"
    context_id = ""
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_LEAVE_SETTLEMENT_PENDING, _CANCEL_FROM_LATER_INFERENCE),
    ) as inference:
        app = create_test_http_app(store_root)
        async with (
            app.router.lifespan_context(app),
            _release_on_exit(
                held.release,
                held.entered,
                lambda: _cancel_snapshot(
                    host_server_state(app), store_root, context_id, inference
                ),
            ) as startup_timeout,
        ):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                started = await _create_context(
                    client,
                    task="Cancel Weixin from a later inference while its receiver starts.",
                    key="run:weixin-cancel-from-later-inference",
                )
                context_id = started.context_id
                async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await signals.waiting_for_confirmation.wait()
                await _wait_until_parked(state, context_id)
                _confirm(signals)
                async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await held.entered.wait()
                assert held.calls == 1
                assert held.in_flight == 1
                async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    wake = await client.channels.send_message(
                        PublicContextId(context_id),
                        ChannelId(started.channel_id),
                        MessageRequest(message="Cancel the pending setup."),
                        idempotency_key=IdempotencyKey(
                            "weixin-cancel-from-later-inference"
                        ),
                    )
                assert isinstance(wake, Success), wake
                assert not startup_timeout.is_set()
                await wait_for_context_state(
                    state,
                    context_id=context_id,
                    predicate=lambda observed: _code_settled_and_parked(observed, 2),
                    what="a later inference's cancellation to settle the source Handle",
                )
                cancelled = await read_test_context_state(
                    store_root, ContextId(context_id)
                )
                assert not startup_timeout.is_set()
                source, canceller = cancelled.code_runs.records[:2]
                assert source.inference_id != canceller.inference_id
                settlement = _settle_operation(cancelled)
                assert _code_run_claim(cancelled, settlement) == source.claim_id
                assert settlement.phase is OperationPhase.SETTLED
                assert settlement.outcome is OperationOutcome.CANCELLED
                cancel_operations = tuple(
                    operation
                    for operation in cancelled.operations.operations
                    if operation.request.name == SyscallName("im.setup.cancel")
                )
                assert len(cancel_operations) == 2
                assert all(
                    operation.phase is OperationPhase.SETTLED
                    and operation.outcome is OperationOutcome.SUCCEEDED
                    and _code_run_claim(cancelled, operation) == canceller.claim_id
                    for operation in cancel_operations
                )
                assert held.setup_in_flight == 0
                assert held.calls in {1, 2}
                assert held.max_in_flight == 1
                assert held.in_flight <= 1
                assert inference.exhausted_requests == 0
                assert inference.unserved_turns == 0
                report = _step_report(
                    context_shared_root(store_root, ContextId(context_id))
                )
                assert report["first_cancel"] == {"status": "cancelled"}
                assert report["second_cancel"] == {"status": "already_ended"}
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    profiles = await _profiles(dashboard, context_id)
                    session = await _session(
                        dashboard,
                        str(_lifecycle(cancelled).request.arguments["session_id"]),
                    )
                    presence = await _presence(dashboard)
                assert len(profiles) == 1
                assert session["state"] == IMSetupSessionState.CANCELLED.value
                assert presence == []


@pytest.mark.anyio
async def test_context_close_joins_startup_after_qr_authentication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals = _install_qr_login(monkeypatch, tmp_path)
    held = _install_held_startup(monkeypatch)
    store_root = tmp_path / "weixin-close-startup"
    context_id = ""
    async with scripted_inference(
        store_root, monkeypatch, (_LEAVE_SETTLEMENT_PENDING,)
    ) as inference:
        app = create_test_http_app(store_root)
        async with (
            app.router.lifespan_context(app),
            _release_on_exit(
                held.release,
                held.entered,
                lambda: _cancel_snapshot(
                    host_server_state(app), store_root, context_id, inference
                ),
            ) as startup_timeout,
        ):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                started = await _create_context(
                    client,
                    task="Close after QR authentication while transport starts.",
                    key="run:weixin-close-startup",
                )
                context_id = started.context_id
                async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await signals.waiting_for_confirmation.wait()
                await _wait_until_parked(state, context_id)
                _confirm(signals)
                async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await held.entered.wait()
                authenticated = state.services.runtime.resident_state(
                    ContextId(context_id)
                )
                assert _lifecycle(authenticated).outcome is OperationOutcome.SUCCEEDED
                closed = await client.workspaces.archive(
                    PublicContextId(context_id),
                    PublicWorkspaceArchiveRequest(
                        expected_revision=authenticated.record.revision
                    ),
                    wait_for_archived=True,
                    idempotency_key=IdempotencyKey("weixin-close-pending-startup"),
                )
                assert isinstance(closed, Success), closed
                assert not startup_timeout.is_set()
                assert closed.unwrap().lifecycle.value == "closed"
                settled = await wait_for_context_state(
                    state,
                    context_id=context_id,
                    predicate=lambda observed: observed.record.lifecycle
                    is ContextLifecycle.CLOSED,
                    what="the closed Context to retain authenticated setup history",
                )
                assert _lifecycle(settled).outcome is OperationOutcome.SUCCEEDED
                assert held.setup_in_flight == 0
                assert held.max_in_flight == 1
                assert held.in_flight == 0
                assert inference.exhausted_requests == 0
                assert inference.unserved_turns == 0
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    session = await _session(
                        dashboard,
                        str(_lifecycle(settled).request.arguments["session_id"]),
                    )
                    assert await _presence(dashboard) == []
                assert session["state"] == IMSetupSessionState.CANCELLED.value


@pytest.mark.anyio
async def test_a_setup_whose_startup_fails_because_its_context_closed_ends_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals = _install_qr_login(monkeypatch, tmp_path)
    context_id = ""
    store_root = tmp_path / "weixin-close-failing-startup"
    async with scripted_inference(
        store_root, monkeypatch, (_LEAVE_SETTLEMENT_PENDING,)
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)

            def closing() -> bool:
                observed = state.services.runtime.resident_state(ContextId(context_id))
                return observed.record.lifecycle is not ContextLifecycle.OPEN

            entered = _install_startup_failing_when_its_context_closes(
                monkeypatch, closing
            )
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                started = await _create_context(
                    client,
                    task="Close while the transport startup is failing.",
                    key="run:weixin-close-failing-startup",
                )
                context_id = started.context_id
                async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await signals.waiting_for_confirmation.wait()
                await _wait_until_parked(state, context_id)
                _confirm(signals)
                async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await entered.wait()
                authenticated = state.services.runtime.resident_state(
                    ContextId(context_id)
                )
                closed = await client.workspaces.archive(
                    PublicContextId(context_id),
                    PublicWorkspaceArchiveRequest(
                        expected_revision=authenticated.record.revision
                    ),
                    wait_for_archived=True,
                    idempotency_key=IdempotencyKey("weixin-close-failing-startup"),
                )
                assert isinstance(closed, Success), closed
                settled = await wait_for_context_state(
                    state,
                    context_id=context_id,
                    predicate=lambda observed: observed.record.lifecycle
                    is ContextLifecycle.CLOSED,
                    what="the closed Context to retain authenticated setup history",
                )
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    session = await _session(
                        dashboard,
                        str(_lifecycle(settled).request.arguments["session_id"]),
                    )
                assert session["state"] == IMSetupSessionState.CANCELLED.value


@pytest.mark.anyio
async def test_two_contexts_each_wake_once_while_getupdates_stays_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals = _install_qr_login(monkeypatch, tmp_path)
    gate = _install_getupdates_gate(monkeypatch)
    connect_calls = 0
    adapter_type = builtin_plugin_module("weixin", "adapter").WeixinAdapter
    original_connect = adapter_type.connect

    async def count_connect(adapter: WeixinAdapter) -> None:
        nonlocal connect_calls
        connect_calls += 1
        await original_connect(adapter)

    monkeypatch.setattr(adapter_type, "connect", count_connect)
    store_root = tmp_path / "weixin-confirmation-overlap"
    scripts = (
        _AWAIT_SETTLEMENT_IN_BACKGROUND,
        _SETUP_WAITS,
        _AWAIT_SETTLEMENT_IN_BACKGROUND,
        _SETUP_WAITS,
        _WOKE,
        _WOKE,
    )
    async with scripted_inference(store_root, monkeypatch, scripts) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                first_id = (
                    await _create_context(
                        client,
                        task="Confirm the first Weixin login without a second poll.",
                        key="run:weixin-confirmation-overlap-a",
                    )
                ).context_id
                await _wait_until_setup_waits(state, first_id)
                assert inference.request_count == 2
                second_id = (
                    await _create_context(
                        client,
                        task="Confirm the second Weixin login without a second poll.",
                        key="run:weixin-confirmation-overlap-b",
                    )
                ).context_id
                await _wait_until_setup_waits(state, second_id)
                assert inference.request_count == 4
                async with (
                    asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                    signals.waiters_changed,
                ):
                    await signals.waiters_changed.wait_for(
                        lambda: signals.confirmation_waiters >= 2
                    )
                assert signals.confirmation_waiters == 2
                _confirm(signals)
                await wait_for_context_state(
                    state,
                    context_id=first_id,
                    predicate=_wake_committed,
                    what="the first login to commit and wake its Agent",
                )
                await wait_for_context_state(
                    state,
                    context_id=second_id,
                    predicate=lambda observed: (
                        _wake_committed(observed) and inference.request_count == 6
                    ),
                    what="both logins to commit and start their model requests",
                )
                first_committed = await read_test_context_state(
                    store_root, ContextId(first_id)
                )
                second_committed = await read_test_context_state(
                    store_root, ContextId(second_id)
                )
                assert signals.confirmed_at is not None
                assert gate.message_responses == 0
                _assert_prompt_wake(
                    first_committed,
                    context_id=first_id,
                    confirmed_at=signals.confirmed_at,
                )
                _assert_prompt_wake(
                    second_committed,
                    context_id=second_id,
                    confirmed_at=signals.confirmed_at,
                )
                assert inference.request_count == 6
                assert inference.exhausted_requests == 0
                assert connect_calls == 2
                async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await gate.wait_calls(2)
                assert gate.calls == 2
                assert gate.cursors == ["", ""]
                assert gate.message_responses == 0
                assert connect_calls == 2
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    first_profiles = await _profiles(dashboard, first_id)
                    second_profiles = await _profiles(dashboard, second_id)
                    presence = await _presence(dashboard)
                assert len(first_profiles) == 1
                assert len(second_profiles) == 1
                assert len(presence) == 2
                assert all(row["last_received_at"] is None for row in presence)
                assert all(row["awaiting_first_message"] is True for row in presence)
