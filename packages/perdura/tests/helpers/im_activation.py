"""A real Host activates only a discovered, explicitly granted Feishu chat.

Provider registration and transport are controlled external edges. Account and
counterpart authority come from exact current metadata through the operator API.
"""

from __future__ import annotations

import asyncio
import threading
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import httpx
import pytest
from perdura.abi.plugin.gateway import (
    IMAccountPermissionIdentity,
    IMChatType,
    IMConnectivityLevel,
    IMConnectivityProof,
    IMDirectConversation,
    IMEvent,
    IMMessageRef,
    IMSendRequest,
    IMSendResult,
    IMSendStatus,
)
from perdura.abi.plugin.im_presence import IMBotIdentity
from perdura.app.plugin_host.implementation import PluginImplementations
from perdura.primitive.identities import ContextId
from returns.result import Success

from helpers.builtin_plugins import builtin_plugin_module
from helpers.http_app import read_test_contextdir_file
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    ExecutePythonTurn,
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
    input_text,
    return_expression,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

SCANNER_OPEN_ID = "ou_scanner"


class FeishuDouble:
    """The Feishu transport a live profile connects through, minus the network."""

    def __init__(self, config: dict[str, object]) -> None:
        self.app_id = str(config.get("app_id") or "")
        self.inbound: asyncio.Queue[IMEvent] = asyncio.Queue()
        self.greeted: list[str] = []
        self.sent: list[IMSendRequest] = []
        self.receipts: list[IMSendResult] = []
        self.greeting_texts: list[str] = []
        self.greeting_receipts: list[IMDirectConversation] = []
        self.ingress_consumed = asyncio.Event()
        self.disconnected = asyncio.Event()
        self.send_entered = asyncio.Event()
        self.send_release = asyncio.Event()
        self.send_release.set()

    @property
    def permission_identity(self) -> IMAccountPermissionIdentity:
        return builtin_plugin_module(
            "feishu", "permission_identity"
        ).feishu_permission_identity(self.app_id)

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        self.disconnected.set()

    async def events(self) -> AsyncIterator[IMEvent]:
        while True:
            yield await self.inbound.get()
            self.ingress_consumed.set()

    async def send(self, request: IMSendRequest) -> IMSendResult:
        self.sent.append(request)
        self.send_entered.set()
        await self.send_release.wait()
        receipt = IMSendResult(
            status=IMSendStatus.SENT,
            message_ref=IMMessageRef(
                chat_id=request.chat_id, message_id=f"om_{len(self.sent)}"
            ),
            raw={},
        )
        self.receipts.append(receipt)
        return receipt

    async def greet_setup_person(
        self, person: str, text: str, *, idempotency_key: str = ""
    ) -> IMDirectConversation | None:
        del idempotency_key
        self.greeted.append(person)
        self.greeting_texts.append(text)
        self.send_entered.set()
        await self.send_release.wait()
        receipt = IMDirectConversation(chat_id="oc_direct", message_id="om_greeting")
        self.greeting_receipts.append(receipt)
        return receipt

    def bot_identity(self) -> IMBotIdentity:
        return IMBotIdentity(name="Work assistant", app_id=self.app_id)


class LiveFeishuDouble:
    """The Feishu live-adapter module, building transport doubles."""

    def __init__(self, doubles: list[FeishuDouble]) -> None:
        self.doubles = doubles

    def _build(self, config: dict[str, object]) -> FeishuDouble:
        double = FeishuDouble(config)
        self.doubles.append(double)
        return double

    def build_startup_adapter(self, args, context, *, egress) -> FeishuDouble:
        del context, egress
        return self._build(args)

    def build_restored_adapter(self, config, context, *, egress) -> FeishuDouble:
        del context, egress
        return self._build(config)

    async def verify_connectivity(self, fields):
        return Success(
            IMConnectivityProof(
                authenticated_credential_fields=("app_secret",),
                level=IMConnectivityLevel.CREDENTIAL_VALID,
                account_identity=IMAccountPermissionIdentity(
                    principal=str(fields["app_id"]), service="https://open.feishu.cn"
                ),
                summary="Test double connected.",
            )
        )


REGISTRATION = builtin_plugin_module("feishu", "app_registration")


class ScannedRegistration:
    """The QR app registration's two provider calls.

    The scan is confirmed once the test sets ``scanned``, after the Agent has
    settled on the setup, as a person scans after reading the QR.
    """

    def __init__(self, scanned: threading.Event) -> None:
        self.scanned = scanned

    async def begin(self):
        return Success(
            REGISTRATION.RegisterChallenge(
                device_code="device-code",
                verification_uri_complete="https://open.feishu.cn/page/launcher?user_code=TEST",
                interval_s=1,
                expires_in_s=60,
            )
        )

    async def poll(self, challenge):
        del challenge
        if not self.scanned.is_set():
            return Success(
                REGISTRATION.RegisterPoll(state=REGISTRATION.RegisterPollState.PENDING)
            )
        return Success(
            REGISTRATION.RegisterPoll(
                state=REGISTRATION.RegisterPollState.CONFIRMED,
                app=REGISTRATION.RegisteredApp(
                    app_id="cli_scanned",
                    app_secret="test-only",  # pragma: allowlist secret
                    open_id=SCANNER_OPEN_ID,
                ),
            )
        )


def install_feishu_doubles(
    monkeypatch: pytest.MonkeyPatch, scanned: threading.Event
) -> list[FeishuDouble]:
    doubles: list[FeishuDouble] = []
    live = LiveFeishuDouble(doubles)
    resolve = PluginImplementations.resolve

    def resolve_feishu_double(self, reference):
        # The Feishu plugin's one implementation seam: every adapter it builds
        # and its connectivity proof come from here.
        if reference.plugin == "feishu":
            return live
        return resolve(self, reference)

    monkeypatch.setattr(PluginImplementations, "resolve", resolve_feishu_double)
    monkeypatch.setattr(
        builtin_plugin_module("feishu", "provider"),
        "FeishuAppRegistration",
        lambda **_kwargs: ScannedRegistration(scanned),
    )
    return doubles


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds only the fixed JSON report write without a Goal return; no caller code, installation or launch configuration is accepted.",
)
def write_activation_report() -> str:
    return written_report_return(return_value=None).removesuffix("return\n")


ACTIVATION_ASKED = "Activate the scanned profile."
PARKED_MARKER = "parked-on-activation"
SETTLED_MARKER = "settled-on-scan"

TYPED_SETUP_TURN = execute_python_turn(
    "Set up the Feishu profile with typed credentials and wait for it.",
    """setup = comms.feishu.setup.begin(name="work", scope="context", app_id="cli_typed", app_secret="test-only")
item = await work.create("Connect Feishu", refs=[], done_when="A Feishu conversation is attached.")
state = await setup
await suspend()
""",
)

TYPED_ACTIVATE_TURN = execute_python_turn(
    "Activate the Feishu profile and wait on the activation.",
    f"""from pathlib import Path
if state["status"] != "completed":
    raise RuntimeError(f"setup ended {{state}}")
profile = next(p for p in await comms.list_configured() if p.name == "work")
sessions = await profile.sessions()
chosen = next(session for session in sessions if session.session_id == "oc_direct")
activation_refusals = []
for selection in ({{}}, {{"chat_id": "never-discovered"}}):
    try:
        await profile.activate_for_context(greeting="Connection ready.", **selection)
    except Exception:
        activation_refusals.append("missing" if not selection else "unknown")
    else:
        raise AssertionError("Activation accepted a missing or undiscovered chat")
activation = profile.activate_for_context(chat_id=chosen.session_id, greeting="Connection ready.")
(Path(me.agentdir) / "{PARKED_MARKER}").write_text("parked", encoding="utf-8")
await item.update(waiting_for=activation)
await suspend()
""",
)


# Reading the outcome is idempotent, so the readiness and the first message
# itself may wake the Agent once or twice without changing what it reports.
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds this fixed observation, lifecycle completion and report program; no caller code, installation or launch environment is accepted.",
)
def typed_report_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Report the activation outcome.",
        'outcome = await activation\nassert await activation == outcome\nawait item.complete()\nreport = {"activation_refusals": activation_refusals, "status": outcome["status"], "session": outcome["attached_session_id"], "verification_delivered": outcome["verification_delivered"], "verification_message_id": outcome["verification_message_id"]}\n'
        + write_activation_report(),
    )


TYPED_REPORT_TURN = typed_report_program()

DELAYED_ACTIVATE_TURN = TYPED_ACTIVATE_TURN.replace(
    'activation = profile.activate_for_context(chat_id=chosen.session_id, greeting="Connection ready.")',
    """activation = profile.activate_for_context(chat_id=chosen.session_id, greeting="Connection ready.")
import asyncio
# The provider holds the greeting until the test sees the park marker, so a
# bounded wait expires first; stopping it leaves the activation running.
try:
    async with asyncio.timeout(1):
        await activation
except TimeoutError:
    pending_wait_expired = True
else:
    raise AssertionError("An unacknowledged activation already had its outcome")""",
)

DELAYED_REPORT_TURN = TYPED_REPORT_TURN.replace(
    'report = {"activation_refusals": activation_refusals,',
    'report = {"pending_wait_expired": pending_wait_expired, "activation_refusals": activation_refusals,',
)

# The scanned flow records every refusal instead of failing its Step, so the
# report states which call asked rather than the Run stalling on it.
SPARE_SETUP_TURN = execute_python_turn(
    "Set up a spare Feishu profile first, then wait for it.",
    """trace = []
spare = comms.feishu.setup.begin(name="spare", scope="context", app_id="cli_spare", app_secret="test-only")
item = await work.create("Connect Feishu", refs=[], done_when="A Feishu conversation is attached.")
trace.append(["spare", (await spare)["status"]])
await suspend()
""",
)

SCAN_TURN = execute_python_turn(
    "Start the QR setup of the work profile and wait for the scan.",
    """setup = comms.feishu.setup.begin(name="work", scope="context")
trace.append(["challenge", (await setup)["status"]])
settled = setup.settle()
from pathlib import Path
(Path(me.agentdir) / "settled-on-scan").write_text("settled", encoding="utf-8")
await suspend()
""",
)

SCANNED_ACTIVATE_TURN = execute_python_turn(
    "Activate the scanned profile and wait on the activation.",
    f"""from pathlib import Path
trace.append(["setup", (await settled)["status"]])
profile = next(p for p in await comms.list_configured() if p.name == "work")
activation = None
try:
    sessions = await profile.sessions()
    chosen = next(session for session in sessions if session.session_id == "oc_direct")
    activation_refusals = []
    for selection in ({{"chat_id": "never-discovered"}},):
        try:
            await profile.activate_for_context(greeting="Connection ready.", **selection)
        except Exception:
            activation_refusals.append("missing" if not selection else "unknown")
        else:
            raise AssertionError("Activation accepted a missing or undiscovered chat")
    activation = profile.activate_for_context(chat_id=chosen.session_id, greeting="Connection ready.")
except Exception as error:
    trace.append(["activate", type(error).__name__, str(error)[:300]])
(Path(me.agentdir) / "{PARKED_MARKER}").write_text("parked", encoding="utf-8")
if activation is not None:
    await item.update(waiting_for=activation)
    await suspend()
""",
)


BOT_FIRST_ACTIVATE_TURN = execute_python_turn(
    "Activate the verified setup person and wait for provider acknowledgement.",
    f"""from pathlib import Path
trace.append(["setup", (await settled)["status"]])
profile = next(p for p in await comms.list_configured() if p.name == "work")
activation_refusals = []
activation = profile.activate_for_context(greeting="连接成功。")
(Path(me.agentdir) / "{PARKED_MARKER}").write_text("parked", encoding="utf-8")
await item.update(waiting_for=activation)
await suspend()
""",
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds this fixed observation, lifecycle completion and report program; no caller code, installation or launch environment is accepted.",
)
def scanned_report_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Report the activation and greet the person in the attached conversation.",
        'report = {"trace": trace, "activation_refusals": activation_refusals}\ntry:\n    outcome = await activation\n    assert await activation == outcome\n    report["status"] = outcome["status"]\n    report["session"] = outcome["attached_session_id"]\n    report["verification_message_id"] = outcome["verification_message_id"]\n    report["setup_person_conversation"] = outcome["setup_person_conversation"]\n    session = next(\n        s for s in await profile.sessions() if s.session_id == outcome["attached_session_id"]\n    )\n    await session.send("Connected.")\n    report["sent"] = True\n    await item.complete()\nexcept Exception as error:\n    report["error"] = f"{type(error).__name__}: {str(error)[:300]}"\n'
        + write_activation_report(),
    )


SCANNED_REPORT_TURN = scanned_report_program()

FIRST_MESSAGE = IMEvent(
    chat_id="oc_direct",
    sender_id="ou_person",
    sender_name="Alice",
    display_name="Alice",
    text="hello",
    message_id="om_first",
    chat_type=IMChatType.DIRECT,
    raw={},
)


async def marked(
    store_root: Path,
    context_id: ContextId,
    marker: str,
    *,
    unexpected_report: threading.Event | None = None,
) -> None:
    """Return once the Agent has written ``marker`` under its own directory."""

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            try:
                await read_test_contextdir_file(store_root, context_id, marker)
            except httpx.HTTPStatusError:
                if unexpected_report is not None and unexpected_report.is_set():
                    raise AssertionError(
                        "The Agent requested its report before publishing the activation marker"
                    ) from None
                await anyio.sleep(0.2)
                continue
            return


class ActivationInference(QueuedInferenceServer):
    def __init__(self, turns, activation_turn, report_turn, *, asked: str = ""):
        super().__init__(turns)
        # What the input that the activation turn answers says.
        self._activation_asked = asked
        self._responses = deque(turns)
        self.activation_turn = activation_turn
        self.report_turn = report_turn
        self.report_requested = threading.Event()
        self.report_released = threading.Event()
        self.activation_requested = threading.Event()
        self.activation_released = threading.Event()

    def _select_response(self):
        turn = self._responses.popleft()
        if turn is self.activation_turn:
            self.activation_requested.set()
            if not self.activation_released.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise TimeoutError(
                    "The operator did not finish exact activation target setup"
                )
        if turn is self.report_turn:
            self.report_requested.set()
            if not self.report_released.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise TimeoutError(
                    "Post-binding ingress did not finish before its report"
                )
        return turn

    def _answer_outside_the_script(self, request):
        response = super()._answer_outside_the_script(request)
        if (
            response is None
            and self._responses
            and self._responses[0] is self.activation_turn
            and self._activation_asked not in input_text(request.payload)
        ):
            return "Nobody asked for the activation yet."
        if response is None and self.report_requested.is_set() and not self._responses:
            # Messages the bound conversation sends after the report wake the
            # Agent again; it only notes them.
            return "The conversation is attached."
        return response


def parked(turn: ExecutePythonTurn) -> ExecutePythonTurn:
    """A turn whose code ends its inference where it used to wait for a wake.

    The code's handles stay in the Context's namespace; their end wakes the
    Agent again, and its next inference answers with the next turn.
    """

    return turn.replace("await suspend()", return_expression())


@asynccontextmanager
async def activation_host(store_root, monkeypatch, turns, report_turn, *, asked=""):
    native_turns = tuple(parked(turn) for turn in turns)
    with ActivationInference(
        (*native_turns, report_turn), native_turns[-1], report_turn, asked=asked
    ) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        async with open_lane_host(store_root) as host:
            try:
                yield host, inference
            finally:
                inference.activation_released.set()
                inference.report_released.set()
