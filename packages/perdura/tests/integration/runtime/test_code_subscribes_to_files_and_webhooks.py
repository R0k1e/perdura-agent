"""Code subscribes to files and webhooks, and each firing runs its function.

A real Host runs a Workspace on the CodeRun path with scripted model turns.
The code registers a watch or a webhook; nothing about the request that
registered it has to live on. A watch fires after the Host restarted, and a
webhook delivery reaches its function. A watch on a protected folder asks, and
Allow once covers that watch's firings, also after a restart, and nothing else.
"""

import asyncio
import hashlib
import hmac
import json
from collections.abc import Iterator
from multiprocessing.connection import Connection
from pathlib import Path
from tempfile import TemporaryDirectory

import anyio
import httpx
import pytest
from helpers.config_service import build_test_secret_backend
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import permitted_workspace_context, post_directed_message
from helpers.damaged_rows import captured_refusals, damaged_rows
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.person_at_the_host import Json, Person
from helpers.power_loss import Drive
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.stored_secret import stored_secret
from perdura.abi.execution.sandbox_policy import EscalationKind
from perdura.abi.execution.syscall import (
    OperationAuthorizationState,
    OperationOutcome,
    OperationPhase,
)
from perdura.abi.plugin.events import EventSubscriptionOrigin, EventSubscriptionStatus
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import SubscriptionAction
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.execution import run_event_operations
from perdura.infra.runtime.webhook_delivery_supervisor import WebhookDeliverySupervisor
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.code_run_state import CodeRunOrigin, CodeRunOutcome
from perdura.kernel.context.rows import NOTE
from perdura.kernel.instance.webhook_delivery_state import WebhookTargetOutcomeStatus
from perdura.kernel.instance.webhooks import ATTACH_WEBHOOK_EVENT_TARGET
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import ContextId, MessageId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_PUBLIC_BASE = "https://hooks.example.com"

_WATCH_THE_INBOX = """async def note_arrival(event):
    import json
    (me.workspace / "arrived.json").write_text(json.dumps(event, default=str))

(me.workspace / "inbox").mkdir(exist_ok=True)
watch = await events.subscribe(
    events.source.file.watch(["inbox/*.txt"], changes=["created"]),
    note_arrival,
    name="Inbox",
)
watch.subscription_id"""

_LISTEN_FOR_ORDERS = """import json

async def note_order(event):
    import json
    (me.workspace / "order.json").write_text(json.dumps(event["payload"]))

endpoint = await events.webhook.register("orders")
await events.subscribe(events.source.webhook(endpoint["endpoint_id"]), note_order)
(me.workspace / "endpoint.json").write_text(json.dumps(endpoint))
endpoint["endpoint_id"]"""


def _subscription_runs(state: ContextView) -> list[CodeRunOutcome | None]:
    """How each CodeRun a subscription submitted settled, in order."""

    settled = {item.claim.code_run_id: item.outcome for item in state.code_run_ends}
    return [
        settled.get(record.code_run_id)
        for record in state.code_runs
        if record.origin is CodeRunOrigin.SUBSCRIPTION
    ]


def _asking(state: ContextView) -> dict[MessageId, str]:
    """The unanswered cards of calls of code, with the operation each is for."""

    return {
        card: str(operation.request.name)
        for operation in state.operations
        if operation.authorization is not None
        and operation.authorization.state is OperationAuthorizationState.AWAITING
        and operation.phase is OperationPhase.REQUEST_COMMITTED
        for card in operation.authorization.request_message_ids
    }


async def _answer(host: LaneHost, context: str, card: MessageId, decision: str) -> None:
    answered = await host.http.post(
        f"/ui-api/v1/contexts/{context}/channels/messages/respond",
        json={
            "channel_id": str(operator_channel_id(ContextId(context))),
            "reply_to_message_id": str(card),
            "response": {"intent": "approval", "decision": decision},
        },
        headers=headers(f"answer-{card}", f"answer-{card}"),
    )
    assert answered.status_code == 200, answered.text


async def _settled_code(
    host: LaneHost, context: str, count: int, *, allow: bool = True
) -> tuple[ContextView, dict[MessageId, str]]:
    """Wait for this many model CodeRuns to settle, answering every card."""

    asked: dict[MessageId, str] = {}

    def submitted(current: ContextView) -> int:
        return sum(
            1
            for item in current.code_run_ends
            if current.code_run(item.claim.code_run_id) is not None
            and current.code_run(item.claim.code_run_id).origin
            is CodeRunOrigin.INFERENCE
        )

    while True:
        state = await wait_for_context_state(
            host_server_state(host.app),
            context_id=context,
            predicate=lambda current: submitted(current) >= count
            or bool(_asking(current).keys() - asked.keys()),
            what=f"code {count} to ask or to settle",
        )
        if submitted(state) >= count:
            return state, asked
        for card, operation in _asking(state).items():
            if card not in asked:
                asked[card] = operation
                await _answer(host, context, card, "approve" if allow else "deny")


async def _subscription_ran(
    host: LaneHost, context: str, count: int, what: str
) -> ContextView:
    server = host_server_state(host.app)
    # A restarted Host holds a Context in memory once something reads it.
    await view_context(server.services.runtime, ContextId(context))
    state = await wait_for_context_state(
        server,
        context_id=context,
        predicate=lambda current: len(
            [outcome for outcome in _subscription_runs(current) if outcome is not None]
        )
        >= count,
        what=what,
    )
    assert _subscription_runs(state)[count - 1] is CodeRunOutcome.SUCCEEDED, [
        (item.outcome, item.detail) for item in state.code_run_ends
    ]
    return state


async def test_a_watch_code_registered_fires_after_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (code_tool_turn("Watch the inbox.", _WATCH_THE_INBOX), "Watching.")
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            await post_directed_message(host, context, "Watch the inbox")
            state, asked = await _settled_code(host, context, 1)
    registered = state.code_run_ends[0]
    assert registered.outcome is CodeRunOutcome.SUCCEEDED, registered.detail
    assert asked == {}
    inbox = context_workspace_root(tmp_path, ContextId(context)) / "inbox"
    (inbox / "one.txt").write_text("written while the Host is down")

    async with scripted_inference(tmp_path, monkeypatch, ("Noted.",) * 4):
        async with open_lane_host(tmp_path) as host:
            await _subscription_ran(host, context, 1, "the watch to run its function")
    arrived = json.loads((inbox.parent / "arrived.json").read_text())
    assert (arrived["path"], arrived["change"]) == ("inbox/one.txt", "created")


async def _subscribed(host: LaneHost, context: str) -> None:
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=lambda _current: any(
            target.context_id == ContextId(context)
            for record in host_server_state(
                host.app
            ).services.runtime.state.webhooks.endpoints
            for target in record.config.targets
        ),
        what="the webhook to reach its subscription",
    )


async def _deliver(
    host: LaneHost, root: Path, state: ContextView, endpoint: dict, order: str
) -> None:
    """Post one signed order to the endpoint."""

    context = str(state.record.context_id)
    binding = next(
        item
        for item in state.record.declarations.secret_bindings
        if item.name == endpoint["secret"]["name"]
    )
    secret = await stored_secret(
        build_test_secret_backend(root),
        SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.CONTEXT,
            owner_id=context,
            name=binding.name,
        ),
        binding.revision,
    )
    assert secret is not None
    body = json.dumps({"order": order}).encode()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=host.app),
        base_url="http://perdura.test",
    ) as ingress:
        delivered = await ingress.post(
            f"/ingress/v1/webhooks/{endpoint['endpoint_id']}",
            content=body,
            headers={
                "content-type": "application/json",
                "x-webhook-signature": hmac.new(
                    secret.encode(), body, hashlib.sha256
                ).hexdigest(),
            },
        )
    assert delivered.status_code == 200, delivered.text


async def _listening(host: LaneHost, root: Path) -> tuple[ContextView, dict]:
    """A Workspace whose function gets each order, and the endpoint for them."""

    context = await permitted_workspace_context(host)
    await post_directed_message(host, context, "Listen for orders")
    state, _asked = await _settled_code(host, context, 1)
    registered = state.code_run_ends[0]
    assert registered.outcome is CodeRunOutcome.SUCCEEDED, registered.detail
    workspace = context_workspace_root(root, ContextId(context))
    endpoint = json.loads((workspace / "endpoint.json").read_text())
    assert endpoint["url"].startswith(_PUBLIC_BASE)
    await _subscribed(host, context)
    return state, endpoint


async def test_a_webhook_code_registered_runs_its_function(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.yml").write_text(f"public_base_url: {_PUBLIC_BASE}\n")
    turns = (code_tool_turn("Listen for orders.", _LISTEN_FOR_ORDERS), "Listening.")
    async with scripted_inference(tmp_path, monkeypatch, (*turns, *("Noted.",) * 4)):
        async with open_lane_host(tmp_path) as host:
            state, endpoint = await _listening(host, tmp_path)
            context = state.record.context_id
            await _deliver(host, tmp_path, state, endpoint, "42")
            await _subscription_ran(host, context, 1, "the delivery to run")
    order = context_workspace_root(tmp_path, context) / "order.json"
    assert json.loads(order.read_text()) == {"order": "42"}


async def test_a_resumed_webhook_fires_once_per_delivery_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.yml").write_text(
        f"public_base_url: {_PUBLIC_BASE}\n"
        "runtime:\n  execution:\n    max_code_runs_without_progress: 1\n"
    )
    listen = _LISTEN_FOR_ORDERS.replace(
        '    import json\n    (me.workspace / "order.json")',
        '    if event["payload"]["order"] == "bad":\n'
        '        raise ValueError("bad order")\n'
        '    import json\n    (me.workspace / "order.json")',
    )
    turns = (code_tool_turn("Listen for orders.", listen), *("Noted.",) * 8)
    submit = ContextHostRuntime.submit_instance
    replayed = anyio.Event()

    async def repeat_attach(
        runtime: ContextHostRuntime, command: Command
    ) -> AppendReceipt:
        receipt = await submit(runtime, command)
        if command.name == ATTACH_WEBHOOK_EVENT_TARGET:
            assert await submit(runtime, command) == receipt
            replayed.set()
        return receipt

    async def deliver(host: LaneHost, order: str, count: int) -> None:
        server = host_server_state(host.app)
        prior = set(_received(host))
        await _deliver(host, tmp_path, state, endpoint, order)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while True:
                deliveries = server.services.runtime.state.webhooks.deliveries
                routed = [
                    item
                    for item in deliveries
                    if item.received_message_id not in prior and item.routed_message_id
                ]
                if routed:
                    break
                await anyio.sleep(0.01)
        assert len(deliveries) == count
        assert [item.effect_count for item in routed] == [1]
        finished = await _subscription_ran(host, context, count, order)
        assert len(_subscription_runs(finished)) == count
        path = context_workspace_root(tmp_path, context) / "order.json"
        assert json.loads(path.read_text()) == {"order": order}

    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            state, endpoint = await _listening(host, tmp_path)
            context = state.record.context_id
            person = Person(host)
            for count in range(1, 4):
                await _deliver(host, tmp_path, state, endpoint, "bad")
                failed = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context,
                    predicate=lambda view, expected=count: _subscription_runs(view)
                    == [CodeRunOutcome.FAILED] * expected,
                    what="the failed webhook action to end",
                )
                assert _subscription_runs(failed) == [CodeRunOutcome.FAILED] * count

            async def paused() -> Json | None:
                [row] = [
                    item
                    for item in await person.rows(
                        f"/ui-api/v1/contexts/{context}/events"
                    )
                    if item["origin"] == "agent"
                ]
                webhooks = host_server_state(host.app).services.runtime.state.webhooks
                if (
                    row["status"] == "paused"
                    and not webhooks.endpoints[0].config.targets
                ):
                    return row
                return None

            event = await person.until(paused, "a paused and detached webhook")
            monkeypatch.setattr(ContextHostRuntime, "submit_instance", repeat_attach)
            await person.change(
                "POST",
                f"/ui-api/v1/contexts/{context}/events/{event['event_id']}/resume",
            )
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await replayed.wait()
            [resumed] = [
                item
                for item in await person.rows(f"/ui-api/v1/contexts/{context}/events")
                if item["origin"] == "agent"
            ]
            assert resumed["status"] == "active"
            await deliver(host, "42", 4)
        async with open_lane_host(tmp_path) as host:
            await deliver(host, "43", 5)


def _received(host: LaneHost) -> list[MessageId]:
    """The deliveries the Instance has a record of."""

    webhooks = host_server_state(host.app).services.runtime.state.webhooks
    return [delivery.received_message_id for delivery in webhooks.deliveries]


async def test_a_delivery_its_sender_was_told_of_survives_a_power_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    root.mkdir()
    (root / "config.yml").write_text(f"public_base_url: {_PUBLIC_BASE}\n")
    drive = Drive(root, tmp_path / "drive")

    async def nobody_takes_it(_supervisor: WebhookDeliverySupervisor) -> None:
        return

    turns = (code_tool_turn("Listen for orders.", _LISTEN_FOR_ORDERS), "Listening.")
    async with scripted_inference(root, monkeypatch, (*turns, *("Noted.",) * 8)):
        async with open_lane_host(root) as host:
            state, endpoint = await _listening(host, root)
            context = state.record.context_id
            with monkeypatch.context() as patched:
                patched.setattr(WebhookDeliverySupervisor, "reconcile", nobody_takes_it)
                drive.attach(monkeypatch)
                await _deliver(host, root, state, endpoint, "42")
                drive.fail()
                (told,) = _received(host)
        drive.restore()
        order = context_workspace_root(root, context) / "order.json"
        assert not order.exists()

        async with open_lane_host(root) as host:
            assert _received(host) == [told], f"The power loss took delivery {told}"
            await _subscription_ran(host, context, 1, "the delivery to run")
    assert json.loads(order.read_text()) == {"order": "42"}


async def test_a_delivery_refused_for_a_damaged_row_is_stated_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.yml").write_text(f"public_base_url: {_PUBLIC_BASE}\n")
    refusals = captured_refusals(monkeypatch)
    # Without a function, the Agent itself answers each delivery.
    listen = _LISTEN_FOR_ORDERS.replace(", note_order)", ")")
    turns = (code_tool_turn("Listen for orders.", listen), "Listening.")
    async with scripted_inference(tmp_path, monkeypatch, (*turns, *("Noted.",) * 4)):
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            await post_directed_message(host, context, "Listen for orders")
            await _settled_code(host, context, 1)
            server = host_server_state(host.app)
            state = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda current: current.active_inference is None
                and not current.open_inputs
                and not current.open_code_runs,
                what="the Agent to rest",
            )
            workspace = context_workspace_root(tmp_path, ContextId(context))
            endpoint = json.loads((workspace / "endpoint.json").read_text())

            async def outcomes(count: int) -> list[WebhookTargetOutcomeStatus]:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while True:
                        ended = [
                            outcome.status
                            for delivery in server.services.runtime.state.webhooks.deliveries
                            for outcome in delivery.target_outcomes
                        ]
                        if len(ended) >= count:
                            return ended
                        await anyio.sleep(0.05)

            await _subscribed(host, context)
            async with damaged_rows(tmp_path, context, NOTE.name):
                for count, order in enumerate(("secret-one", "secret-two"), start=1):
                    await _deliver(host, tmp_path, state, endpoint, order)
                    assert set(await outcomes(count)) == {
                        WebhookTargetOutcomeStatus.FAILED
                    }
            await _deliver(host, tmp_path, state, endpoint, "taken")
            ended = await outcomes(3)
            assert ended.count(WebhookTargetOutcomeStatus.SUCCEEDED) == 1
    (stated,) = refusals
    assert stated.context_id == context
    assert "the webhook orders was not taken" in stated.summary
    assert "a stored record it needs is damaged" in stated.summary
    assert "secret" not in stated.summary


_REGISTER_REFUNDS = """import json

try:
    endpoint = await events.webhook.register("refunds")
    said = {"registered": endpoint["endpoint_id"]}
except Exception as failure:
    said = {"refused": type(failure).__name__, "why": str(failure)}
(me.workspace / "refunds.json").write_text(json.dumps(said))
said"""


async def _turn_the_network_off(host: LaneHost) -> None:
    closed = await host.http.patch(
        "/ui-api/v1/settings/instance",
        json={"execution": {"network": False}},
        headers=headers("network-off", "network-off"),
    )
    assert closed.status_code == 200, closed.text


async def test_a_webhook_registered_after_the_network_is_turned_off_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The registration checks the network when it runs, not only once."""

    (tmp_path / "config.yml").write_text(f"public_base_url: {_PUBLIC_BASE}\n")
    turns = (
        code_tool_turn("Listen for orders.", _LISTEN_FOR_ORDERS),
        "Listening.",
        code_tool_turn("Listen for refunds.", _REGISTER_REFUNDS),
        "Tried.",
    )
    async with scripted_inference(tmp_path, monkeypatch, (*turns, *("Noted.",) * 4)):
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            await post_directed_message(host, context, "Listen for orders")
            state, _asked = await _settled_code(host, context, 1)
            assert state.code_run_ends[0].outcome is CodeRunOutcome.SUCCEEDED

            await _turn_the_network_off(host)
            await post_directed_message(host, context, "Listen for refunds")
            state, asked = await _settled_code(host, context, 2, allow=False)
            workspace = context_workspace_root(tmp_path, ContextId(context))
            said = json.loads((workspace / "refunds.json").read_text())
            endpoints = [
                record.config.name
                for record in host_server_state(
                    host.app
                ).services.runtime.state.webhooks.endpoints
            ]
    assert "registered" not in said, said
    assert endpoints == ["orders"]
    # The record states why: the network, refused or declined on its card.
    refused = [
        operation
        for operation in state.operations
        if str(operation.request.name) == "webhook.register"
        and operation.outcome is not OperationOutcome.SUCCEEDED
    ]
    assert len(refused) == 1, said
    assert (
        "network" in json.dumps(refused[0].model_dump(mode="json"), default=str).lower()
    ), refused[0]
    assert len(asked) <= 1


@pytest.fixture
def protected_folder(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A folder under a protected home directory, which a watch asks to read."""

    with TemporaryDirectory(prefix="perdura-watch-", dir="/var/tmp") as directory:
        home = Path(directory).resolve() / "home"
        folder = home / ".ssh" / "drops"
        folder.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        yield folder


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the fixture's protected folder is quoted into a fixed watch.",
)
def _watch_the_drops(folder: Path) -> str:
    return f"""async def note_drop(event):
    import json
    (me.workspace / "dropped.json").write_text(json.dumps(event, default=str))

drops = await events.subscribe(events.source.file.watch([{str(folder)!r}]), note_drop)
drops.subscription_id"""


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the fixture's protected folder is quoted into a fixed read.",
)
def _read_a_drop(folder: Path) -> str:
    return f"""try:
    read = open({str(folder / "one.txt")!r}).read()
except Exception as failure:
    read = type(failure).__name__
read"""


_UNSUBSCRIBE = """for row in await events.list_subscriptions():
    if row["origin"] == "agent":
        await me.get(row["subscription_id"]).unsubscribe()
"""


def _watch_cards(state: ContextView, folder: Path) -> list[MessageId]:
    """The cards that asked to watch the folder."""

    return [
        message.message_id
        for message in state.messages
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(request := message.content.request, ApprovalRequest)
        and [(item.kind, item.target) for item in request.always_allow]
        == [(EscalationKind.READ_PROTECTED, str(folder))]
        and any(
            isinstance(permission.action, SubscriptionAction)
            and permission.action.target == str(folder)
            for permission in request.permissions
        )
    ]


async def test_allow_once_covers_the_firings_of_the_watch_it_was_given_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protected_folder: Path
) -> None:
    """Its firings, also after a restart; not another read, not a new watch."""

    turns = (code_tool_turn("Watch the drops.", _watch_the_drops(protected_folder)),)
    async with scripted_inference(tmp_path, monkeypatch, (*turns, "Watching.")):
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            await post_directed_message(host, context, "Watch the drops")
            state, asked = await _settled_code(host, context, 1)
    assert state.code_run_ends[0].outcome is CodeRunOutcome.SUCCEEDED
    assert list(asked) == _watch_cards(state, protected_folder)
    (protected_folder / "one.txt").write_text("dropped while the Host is down")

    turns = (
        code_tool_turn("Read the drop.", _read_a_drop(protected_folder)),
        "Read.",
        code_tool_turn(
            "Watch the drops again.", _UNSUBSCRIBE + _watch_the_drops(protected_folder)
        ),
        "Watching again.",
    )
    async with scripted_inference(tmp_path, monkeypatch, (*turns, *("Noted.",) * 4)):
        async with open_lane_host(tmp_path) as host:
            await _subscription_ran(host, context, 1, "the drop to run the watch")
            dropped = json.loads(
                (
                    context_workspace_root(tmp_path, ContextId(context))
                    / "dropped.json"
                ).read_text()
            )
            assert dropped["path"] == "one.txt"

            # Another read of the folder is not the watch: this grant does not
            # admit it. Whether the read is refused at once or asks on its own
            # card (declined here), it reads nothing.
            await post_directed_message(host, context, "Read the drop")
            state, asked = await _settled_code(host, context, 2, allow=False)
            assert not set(asked) & set(_watch_cards(state, protected_folder))
            values = [item.value_excerpt for item in state.code_run_ends]
            assert repr("dropped while the Host is down") not in values
            assert repr("PermissionError") in values

            # A cancelled watch takes its approval with it: a new one asks.
            await post_directed_message(host, context, "Watch the drops again")
            state, asked = await _settled_code(host, context, 3)
            assert list(asked) == _watch_cards(state, protected_folder)[1:]
            assert sorted(
                record.status
                for record in state.subscriptions
                if record.subscription.origin is EventSubscriptionOrigin.AGENT
            ) == [EventSubscriptionStatus.ACTIVE, EventSubscriptionStatus.CANCELLED]


def _hold_after_the_watch_is_recorded(
    root: Path, connection: Connection, cut: str
) -> None:
    """Register an allowed-once watch, and hold once its record is written.

    The cut stands between the committed registration and the reply to the
    code, where a Host that dies leaves the call without its outcome.
    """

    folder = Path(cut)

    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        turns = (code_tool_turn("Watch the drops.", _watch_the_drops(folder)),)
        async with scripted_inference(root, monkeypatch, (*turns, "Watching.")):
            async with open_lane_host(root) as host:
                context = await permitted_workspace_context(host)

                def hold(_subscription: object) -> object:
                    hold_host_at_cut(connection, context.encode())
                    raise AssertionError("The Host is killed at its cut")

                monkeypatch.setattr(run_event_operations, "subscription_row", hold)
                await post_directed_message(host, context, "Watch the drops")
                await _settled_code(host, context, 1)

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


async def test_a_host_killed_after_recording_an_allowed_once_watch_recovers_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protected_folder: Path
) -> None:
    """Recovery neither fails on the record, nor asks again, nor grants twice."""

    store = tmp_path / "instance"
    context = (
        await kill_host_at_cut(
            _hold_after_the_watch_is_recorded, store, str(protected_folder)
        )
    ).decode()
    (protected_folder / "one.txt").write_text("dropped after the kill")

    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8):
        async with open_lane_host(store) as host:
            state = await _subscription_ran(host, context, 1, "the drop to fire")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda current: not [
                    operation
                    for operation in current.open_operations
                    if str(operation.request.name) == "event.register_subscription"
                ],
                what="the registration to settle",
            )
    workspace = context_workspace_root(store, ContextId(context))
    assert json.loads((workspace / "dropped.json").read_text())["path"] == "one.txt"
    # One card was asked, before the kill, and no other since.
    cards = _watch_cards(state, protected_folder)
    assert len(cards) == 1
    assert not _asking(state)
    # The watch holds the one grant its card gave, once.
    [watch] = [
        record
        for record in state.subscriptions
        if record.subscription.origin is EventSubscriptionOrigin.AGENT
    ]
    assert watch.status is EventSubscriptionStatus.ACTIVE
    assert [(item.kind, item.target) for item in watch.subscription.allowed_once] == [
        (EscalationKind.READ_PROTECTED, str(protected_folder))
    ]
    # Recovery settled the call that lost its reply.
    [registration] = [
        operation
        for operation in state.operations
        if str(operation.request.name) == "event.register_subscription"
    ]
    assert registration.phase is OperationPhase.SETTLED
    # The call that lost its reply is told so; its command is not submitted
    # again, so no second record can differ from the first.
    assert registration.outcome is OperationOutcome.OUTCOME_UNKNOWN
    assert (
        "fingerprint"
        not in json.dumps(registration.model_dump(mode="json"), default=str).lower()
    )
