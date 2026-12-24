"""An IM setup session is an asynchronous Handle operation, through a real Run.

The Weixin cases run a real instance, a real sandbox subprocess and the real
setup coordinator; only the provider's QR login client is a double, and
it is held and released by the test. That window -- between a Step starting a
session and the provider answering -- is exactly where the behavior under test
lives, and nothing below this layer can reach it.

Scenarios:
``begin-returns-a-handle-before-the-provider-answers``,
``a-slow-qr-arrives-as-a-value-of-the-handle``,
``the-settlement-is-delivered-to-the-run-exactly-once`` (the round settle()
submits, and the one outcome it commits) and
``cancel-stops-the-session-and-settles-the-handle``.

A session that ends by itself -- completed, expired, or cancelled by another
route -- is a value of get(), driven in the driver test, where the ending is a
construction rather than a race against a provider double.

``OWNER-001``, ``OWNER-002``, ``BOUND-001`` and ``SECRET-001`` are driven at the
driver's own public protocols by ``tests/unit/plugins/test_im_setup_driver.py``,
where a released Context, a settled Run and a round bound are constructions
rather than races.

The email and Telegram case reads a terminal setup state for missing inputs.
The slow-reservation case holds the Host's session reservation past an inline
call's one-second ceiling, as a loaded Host scheduling it does, and the Step
still receives its Handle.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from helpers.builtin_plugins import builtin_plugin_module
from helpers.context_completion import (
    RunOutcomeStatus,
    run_outcome,
    wait_for_store_completion,
)
from helpers.execution_path import native_execution
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.native_communication_inference import (
    NativeCommunicationInference,
    wait_for_communication_code,
)
from helpers.queued_inference import (
    ExecutePythonTurn,
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    read_written_json_object,
    scripted_agent_host,
)
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.plugin.gateway import IMSetupSessionStartRequest, IMSetupSessionStatus
from perdura.infra.setup.gateway_sessions import GatewaySetupCoordinator
from perdura.plugins.builtin.weixin.adapter import WeixinQRChallenge
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ChannelId,
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    MessageRequest,
)
from perdura.sdk import (
    ContextId as SDKContextId,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.gateway")

_QR_SCAN_URL = "https://weixin.example.test/qr/held-qr-token"
# Longer than the one-second ceiling of an inline syscall: the time a loaded
# Host can spend scheduling a reservation that does no work of its own.
_SLOW_RESERVATION_SECONDS = 2.0

# KEEP: named_wake — wait Handle readiness parks; the next Provider turn is a new Step.
# The provider holds its QR past the five-second settle window, so the setup
# call's Step ends while the Handle remains available to the following Step.
_BEGIN_PROGRAM = execute_python_turn(
    "Starting the Weixin setup session.",
    """setup_handle = comms.weixin.setup.begin(name="main", scope="context")
handle_type = type(await setup_handle.handle()).__name__
await suspend()""",
)

_SETTLE_AND_STOP_PROGRAM = execute_python_turn(
    "Showing the challenge, then stopping the session.",
    """challenge = await setup_handle
settlement_handle = await setup_handle.settle().handle()
first_cancel = await settlement_handle.cancel()
second_cancel = await settlement_handle.cancel()
try:
    await settlement_handle
    settlement_error = None
except BaseException as exc:
    settlement_error = type(exc).__name__
setup_report = {
    "handle_type": handle_type,
    "challenge_status": challenge["status"],
    "challenge_qr_content": challenge["artifacts"]["qr_content"],
    "challenge_session_id": challenge["session_id"],
    "settlement_handle_type": type(settlement_handle).__name__,
    "settlement_session_id": settlement_handle.session_id,
    "first_cancel": first_cancel,
    "second_cancel": second_cancel,
    "settlement_error": settlement_error,
}
"""
    + written_report_return("setup_report"),
)


class _HeldQRLoginClient:
    """A QR login the test starts, delays and ends on purpose.

    ``start`` does not answer until :attr:`challenge_released` is set, which is
    what makes the challenge take longer than the Step that asked for it.
    ``wait_confirmed`` never answers, which is what a QR login waiting for a
    person does: the session stays open until something stops it, so the
    cancellation below is the only thing that can end it.
    """

    challenge_released = asyncio.Event()
    started = asyncio.Event()

    def __init__(self, qr_artifact: Path) -> None:
        self._qr_artifact = qr_artifact

    async def start(self) -> WeixinQRChallenge:
        type(self).started.set()
        await type(self).challenge_released.wait()
        return WeixinQRChallenge(
            qrcode="held-qr-token",
            scan_url=_QR_SCAN_URL,
            qr_artifact=str(self._qr_artifact),
            expires_at=int((time.time() + 600) * 1000),
        )

    async def wait_confirmed(self, challenge: WeixinQRChallenge) -> None:
        del challenge
        await asyncio.Event().wait()
        return None


@pytest.fixture
def held_qr_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[type[_HeldQRLoginClient]]:
    """Install a held QR login client for the real setup permission path."""

    qr_artifact = tmp_path / "weixin-qr.txt"
    qr_artifact.write_text("weixin qr artifact", encoding="utf-8")
    _HeldQRLoginClient.challenge_released = asyncio.Event()
    _HeldQRLoginClient.started = asyncio.Event()
    monkeypatch.setattr(
        builtin_plugin_module("weixin", "adapter"),
        "build_weixin_qr_login_client",
        lambda **_kwargs: _HeldQRLoginClient(qr_artifact),
    )
    yield _HeldQRLoginClient


async def _release_when_started(login: type[_HeldQRLoginClient]) -> None:
    """Let the provider answer once a Step has actually asked it to start.

    Releasing before the session exists would make the challenge arrive inside
    the call that started it, which is the synchronous shape these cases exist
    to show is gone.
    """

    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await login.started.wait()
    login.challenge_released.set()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit only foreign IM setup settle/refresh attempts with repr-quoted operation/session identities and a JSON refusal report; no process or package operations are generated.",
)
def _foreign_setup_program(*, operation_id: str, session_id: object):
    return execute_python_turn(
        "Refuse another Context's live QR setup session.",
        "from perdura.abi.plugin.im_setup_handle import IMSetupHandle\n"
        f"foreign_handle = IMSetupHandle(operation_id={operation_id!r}, "
        f"session_id={session_id!r}, platform='weixin', name='main')\n"
        "try:\n"
        "    await foreign_handle.settle()\n"
        "except OperationFailed as failure:\n"
        "    foreign_report = {'settle_refused': True}\n"
        "else:\n"
        "    foreign_report = {'settle_refused': False}\n"
        "try:\n"
        f"    await comms.weixin.setup.refresh(session_id={session_id!r})\n"
        "except OperationFailed as failure:\n"
        "    foreign_report['refresh_refused'] = True\n"
        "else:\n"
        "    foreign_report['refresh_refused'] = False\n"
        + written_report_return("foreign_report"),
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Re-emit this module's own scripted setup turn without its trailing Step suspend; no caller-supplied code, process or dependency acquisition.",
)
def _native_setup_turn(program: ExecutePythonTurn) -> ExecutePythonTurn:
    return execute_python_turn(
        program.summary, program.code.removesuffix("await suspend()")
    )


async def _run_setup_program(
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    login: type[_HeldQRLoginClient],
    programs: tuple[ExecutePythonTurn, ...],
    *,
    idempotency_key: str,
) -> dict[str, object]:
    owner_request = "Connect my WeChat account."
    foreign_request = "Try to continue another Context's setup session."
    continuation = "Read the QR and stop the setup session."
    if native_execution():
        directed = NativeCommunicationInference()
        directed.answer_when(
            owner_request,
            _native_setup_turn(programs[0]),
        )
        selected = directed
    else:
        selected = QueuedInferenceServer(programs[:1])
    with selected as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                started_result = await client.contexts.create(
                    ContextCreateRequest(
                        instructions=owner_request,
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                            sandbox=SandboxMode.WORKSPACE_WRITE,
                        ),
                    ),
                    idempotency_key=IdempotencyKey(idempotency_key),
                )
                assert isinstance(started_result, Success), started_result
                started = started_result.unwrap()
                async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await login.started.wait()
                    pending = await wait_for_context_state(
                        host_server_state(app),
                        context_id=started.context_id,
                        predicate=lambda current: any(
                            str(operation.request.name) == "im.setup.begin"
                            and isinstance(
                                operation.request.arguments.get("identity"), dict
                            )
                            for operation in current.operations.operations
                        ),
                        what="the owner setup session to be admitted",
                    )
                source = next(
                    operation
                    for operation in pending.operations.operations
                    if str(operation.request.name) == "im.setup.begin"
                    and isinstance(operation.request.arguments.get("identity"), dict)
                )
                identity = source.request.arguments["identity"]
                assert isinstance(identity, dict)
                foreign_program = _foreign_setup_program(
                    operation_id=str(source.operation_id),
                    session_id=identity["session_id"],
                )
                if isinstance(inference, NativeCommunicationInference):
                    await wait_for_communication_code(
                        host_server_state(app), started.context_id, 1
                    )
                    assert not login.challenge_released.is_set()
                    inference.answer_when(foreign_request, foreign_program)
                else:
                    inference.enqueue_response(foreign_program)
                foreign_result = await client.contexts.create(
                    ContextCreateRequest(
                        instructions=foreign_request,
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                            sandbox=SandboxMode.WORKSPACE_WRITE,
                        ),
                    ),
                    idempotency_key=IdempotencyKey(idempotency_key + ":foreign"),
                )
                assert isinstance(foreign_result, Success), foreign_result
                foreign = foreign_result.unwrap()
                async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    foreign_outcome = await wait_for_store_completion(
                        store_root, SDKContextId(foreign.context_id)
                    )
                assert isinstance(foreign_outcome, Success), foreign_outcome
                foreign_report = await read_written_json_object(
                    store_root,
                    ContextId(foreign.context_id),
                    context="foreign setup refusal report",
                )
                assert dict(foreign_report) == {
                    "settle_refused": True,
                    "refresh_refused": True,
                }
                if isinstance(inference, NativeCommunicationInference):
                    assert len(programs) == 2
                    inference.answer_when(continuation, programs[1])
                    await _release_when_started(login)
                    resumed = await client.channels.send_message(
                        SDKContextId(started.context_id),
                        ChannelId(started.channel_id),
                        MessageRequest(message=continuation),
                        idempotency_key=IdempotencyKey(idempotency_key + ":continue"),
                    )
                    assert isinstance(resumed, Success), resumed
                    await wait_for_communication_code(
                        host_server_state(app), started.context_id, 2
                    )
                    return dict(
                        await read_written_json_object(
                            store_root,
                            ContextId(started.context_id),
                            context="im setup session report",
                        )
                    )
                for program in programs[1:]:
                    inference.enqueue_response(program)
                await _release_when_started(login)
                async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    observed = await wait_for_context_state(
                        host_server_state(app),
                        context_id=started.context_id,
                        predicate=lambda current: run_outcome(current).status
                        is not RunOutcomeStatus.PENDING
                        or any(
                            step.terminal is not None
                            and step.terminal.error is not None
                            for step in current.steps
                        ),
                        what="setup settlement to complete or record a refusal",
                    )
                failures = [
                    step.terminal.error
                    for step in observed.steps
                    if step.terminal is not None and step.terminal.error is not None
                ]
                assert failures == [], failures
                result_page = await wait_for_store_completion(
                    store_root, SDKContextId(started.context_id)
                )
                assert isinstance(result_page, Success), result_page
                return dict(
                    await read_written_json_object(
                        store_root,
                        ContextId(started.context_id),
                        context="im setup session report",
                    )
                )


@pytest.mark.anyio
async def test_a_held_qr_arrives_as_a_value_and_the_session_is_stopped_through_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    held_qr_login: type[_HeldQRLoginClient],
) -> None:
    output = await _run_setup_program(
        tmp_path / "instance",
        monkeypatch,
        held_qr_login,
        (_BEGIN_PROGRAM, _SETTLE_AND_STOP_PROGRAM),
        idempotency_key="run:im-setup-is-an-asynchronous-handle",
    )

    # ASYNC-001: what begin handed the sandbox is the Handle, not a state; the
    # Step that called it ended while the provider was still holding the QR.
    assert output["handle_type"] == "IMSetupHandle"
    # ASYNC-002 and ASYNC-004: the challenge the provider held past the
    # five-second settle window reached the woken Step carrying the QR, instead
    # of a `starting` state with nothing in it.
    assert output["challenge_status"] == "waiting_for_scan"
    assert output["challenge_qr_content"] == _QR_SCAN_URL
    # ASYNC-003: settle() answers with a Handle of the same kind over the same
    # session, which is what a wait is registered on.
    assert output["settlement_handle_type"] == "IMSetupHandle"
    assert output["settlement_session_id"] == output["challenge_session_id"]
    session_id = output["challenge_session_id"]
    assert isinstance(session_id, str)
    assert session_id.startswith("weixin:main:")
    # CANCEL-001: the first cancel stops the session and commits its pending
    # round CANCELLED, which is why get() raises instead of answering; the
    # second has nothing left to stop and says so.
    first_cancel = output["first_cancel"]
    second_cancel = output["second_cancel"]
    assert isinstance(first_cancel, dict)
    assert isinstance(second_cancel, dict)
    assert first_cancel["status"] == "cancelled"
    assert second_cancel["status"] == "already_ended"
    assert output["settlement_error"] == "OperationCancelled"


@pytest.mark.anyio
async def test_missing_setup_fields_end_the_first_handle_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt = execute_python_turn(
        "Try setting up email and Telegram without the required fields.",
        """email = comms.email.setup.begin(
    name="mailbox" + "@" + "outlook.com", scope="context"
)
telegram = comms.telegram.setup.begin(name="bot", scope="context")
report = {"email": await email, "telegram": await telegram}
"""
        + written_report_return(),
    )
    store_root = tmp_path / "instance"
    async with scripted_agent_host(
        store_root=store_root, monkeypatch=monkeypatch, responses=(attempt,)
    ) as (client, inference):
        result = await execute_agent_program(
            client, "Set up email and Telegram", inference=inference
        )
        report = await read_written_json_object(
            store_root,
            SDKContextId(str(result.context_id)),
            context="missing setup fields",
        )

    for platform, field in (("email", "email_address"), ("telegram", "token")):
        state = report[platform]
        assert isinstance(state, dict)
        assert state["status"] == "failed", state
        assert state["recovery_code"] == "missing_required_fields"
        missing_fields = state["missing_fields"]
        message = state["message"]
        assert isinstance(missing_fields, list) and field in missing_fields
        assert isinstance(message, str) and field in message
        assert not state.get("artifacts")
        assert not state.get("user_visible_instruction")
        assert state.get("expire_at") is None


@pytest.mark.anyio
async def test_a_setup_begin_returns_its_handle_while_the_host_is_slow_to_reserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reserve = GatewaySetupCoordinator.reserve_setup_session

    async def slow_reserve(
        coordinator: GatewaySetupCoordinator,
        request: IMSetupSessionStartRequest,
        *,
        owner_private_root: Path | None = None,
    ) -> IMSetupSessionStatus:
        await asyncio.sleep(_SLOW_RESERVATION_SECONDS)
        return await reserve(
            coordinator, request, owner_private_root=owner_private_root
        )

    monkeypatch.setattr(GatewaySetupCoordinator, "reserve_setup_session", slow_reserve)
    attempt = execute_python_turn(
        "Start an email setup while the Host is slow to reserve it.",
        """email = comms.email.setup.begin(
    name="mailbox" + "@" + "outlook.com", scope="context"
)
report = {"handle_type": type(await email.handle()).__name__, "first_round": await email}
"""
        + written_report_return(),
    )
    store_root = tmp_path / "instance"
    async with scripted_agent_host(
        store_root=store_root, monkeypatch=monkeypatch, responses=(attempt,)
    ) as (client, inference):
        result = await execute_agent_program(
            client, "Set up email", inference=inference
        )
        report = await read_written_json_object(
            store_root,
            SDKContextId(str(result.context_id)),
            context="slow setup reservation",
        )

    assert report["handle_type"] == "IMSetupHandle"
    first_round = report["first_round"]
    assert isinstance(first_round, dict)
    assert first_round["status"] == "failed", first_round
    assert first_round["recovery_code"] == "missing_required_fields"
