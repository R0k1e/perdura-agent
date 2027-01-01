# Stores a released build wrote

Stores the released Perdura v0.1.4 (`b3077220f66d1c591f11afe37a3d3dac3a27e76a`,
the format every release wrote, revision 1) left, each stopped in one state
while it worked in Runs and Steps. They are the source the one-step upgrade to
the current revision reads. `identities.json` names each store's Contexts.

| Store | State the Host left |
| --- | --- |
| `three_steps` | Three Steps added up, failed to open the ledger and reported. |
| `awaiting_approval` | Killed while a command outside the sandbox awaited approval. |
| `killed_python` | Killed while a Step's Python ran. |
| `killed_effect` | Killed while a Step's command outside the sandbox ran. |
| `killed_pause`, `killed_cancel` | Killed after a pause or a cancel reached a Step's running code. |
| `model_never_answered` | Stopped while the model of a Step had not answered. |
| `delegated` | Personal opened a workspace, the workspace returned, and Personal read its outcome. |
| `killed_last` | Killed while a Step's Python ran, with no restart left for its Run. |
| `two_steps` | Two Steps of one Run ended, the second after the first's output. |
| `stopped_between_steps` | Stopped after one Step ended and before the next began. |
| `work_fact_before_receipt` | Stopped after a WorkItem fact committed and before its receipt did. |
| `instance_settings` | Activated a Plugin, registered a webhook with a secret and took one delivery, and registered a gateway profile and session, an email connection and an email binding. |
| `retired_subscriptions` | A Task watched a folder with a message action and kept a timer with a command action, created a WorkItem it never started, then waited. |
| `child_published` | Personal opened a workspace; the workspace completed a WorkItem with a file and was killed while its Run went on, before the build told Personal. |
| `child_unpublished` | Personal opened a workspace, which was killed while its first Run worked, before it published anything. |
| `children_told` | Personal opened three workspaces one after another; each completed a WorkItem with a file and suspended, the build told Personal, which read each result, and the Host stopped with nothing open. |
| `card_held` | A Task asked for a confirmation, kept the card in its namespace and ended its Step; nobody answered. |
| `namespace_kinds` | Personal kept a value, a helper function, two imported modules, a card and two workspaces in its namespace over five Runs, then closed one workspace; the other was archived. Each workspace kept a value. |
| `goal_revised` | The instructions were revised once, then killed while a Step's Python ran. |
| `idle_maintenance` | A message was answered, then killed while the idle Maintenance round that followed ran its Python. |

## Capture

A clone at the release tag added this module as
`packages/perdura/tests/integration/runtime/test_capture_released_stores.py`
and ran it with `RELEASED_CAPTURE_DIR=<directory> just targeted <module>`. On
import it fixes the Instance root under `/private/var/tmp/perdura-released`,
the Home of the default File refusals at `/perdura-fixture-home` and the Host
principal at `posix-euid:1000`, so the stores carry no value of the machine
that wrote them.

```python
"""Capture stores a released (v0.1.4) Host writes, each stopped in one state."""

from __future__ import annotations

import asyncio
import json as _json
import os
import shutil as _shutil
from collections.abc import Callable
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import perdura.bootstrap.application_host as _application_host
import perdura.infra.process.host_cli as _host_cli
import pytest
from helpers.conversation_runs import (
    converse,
    permitted_personal_context,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sandbox_killing_inference import write_runtime_overlay
import perdura.infra.persistence.message_log.sqlite as sqlite_adapter
from helpers.recorded_run import run_and_record
from perdura.abi.execution.run_phase import RunPhase
from perdura.bootstrap.application_host import ShutdownClock as _ShutdownClock
from perdura.primitive.identities import MessageId
from pydantic import BaseModel, ConfigDict
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId

import hashlib
import hmac
from helpers.email_delivery import email_delivery_account, email_delivery_credentials
from helpers.http_sdk_lane_app import application_services, call_context
from perdura.abi.plugin.email import (
    EmailBinding,
    EmailBindingId,
    EmailConnection,
    EmailExecutionOwner,
    email_connection_identity,
)
from perdura.abi.plugin.endpoint import im_session_endpoint_id
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    GatewaySession,
    GatewaySessionId,
    gateway_profile_id,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.abi.plugin.webhook import WebhookEndpointId, WebhookSecretRef
from perdura.app.application_boundary import MutationCallContext
from perdura.kernel.instance.gateways import (
    REGISTER_EMAIL_CONNECTION,
    REGISTER_GATEWAY_PROFILE,
    REGISTER_GATEWAY_SESSION,
    SET_EMAIL_BINDING,
    RegisterEmailConnection,
    RegisterGatewayProfile,
    RegisterGatewaySession,
    SetEmailBinding,
)
from perdura.kernel.instance.webhooks import (
    REGISTER_WEBHOOK_ENDPOINT,
    RegisterWebhookEndpoint,
    WebhookAuthKind,
    WebhookEndpointConfig,
)
from perdura.kernel.messaging.command import Command
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import CommandId, OccurredAt, OperationId, RunId
from returns.result import Success
from perdura.sdk import ContextCreateRequest, ContextCreateSpec
import json

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

OUT = Path(os.environ.get("RELEASED_CAPTURE_DIR", "/nonexistent"))
ROOT = Path("/private/var/tmp/perdura-released")
_refusals = _application_host.default_file_refusals
_application_host.default_file_refusals = lambda *, host_home: _refusals(
    host_home=Path("/perdura-fixture-home")
)
_environment = _host_cli.HostCliExecutor.execution_environment


def _neutral_environment(self, *, instance_id, context_id):
    return _environment(
        self, instance_id=instance_id, context_id=context_id
    ).model_copy(update={"principal_identity": "posix-euid:1000"})


_host_cli.HostCliExecutor.execution_environment = _neutral_environment

_SUMS = "total = 6 * 7\nprint('the total is', total)"
_FAILS = "raise ValueError('the ledger is locked')"
_REPLIES = 'await me.dashboard.send("Reported.")\nreturn'
_LONG = (
    "from pathlib import Path\n"
    "with (Path(me.agentdir) / 'mark').open('a') as mark:\n"
    "    mark.write('x')\n"
    "import asyncio\n"
    "await asyncio.sleep(900)"
)
_EFFECT = (
    "from pathlib import Path\n"
    "mark = Path(me.agentdir) / 'mark'\n"
    "ran = shell.external(['/bin/sh', '-c', f'printf x >> \"{mark}\"; sleep 900'], "
    "justification='Mark the ledger.')\n"
    "print((await ran)['stdout'])"
)
_UNTIL_RELEASED = (
    "from pathlib import Path\n"
    "(Path(me.agentdir) / 'mark').write_text('x')\n"
    "while not (Path(me.agentdir) / 'released').exists():\n"
    "    pass\n"
    "print('the first part is done')"
)
_CUTS = {
    "python": _LONG,
    "last": _LONG,
    "effect": _EFFECT,
    "pause": _LONG,
    "cancel": _LONG,
}


def _store(name: str) -> Path:
    if (ROOT / name).exists():
        _shutil.rmtree(ROOT / name)
    (ROOT / name).mkdir(parents=True)
    return ROOT / name / "instance"


def _keep(store: Path, name: str, **facts: object) -> None:
    target = OUT / name
    if target.exists():
        _shutil.rmtree(target)
    _shutil.copytree(
        store,
        target / "instance",
        symlinks=True,
        ignore=_shutil.ignore_patterns("*.lock", "*.lock.*", "cache", "runtime", "logs"),
    )
    (target / "identities.json").write_text(
        _json.dumps(facts, sort_keys=True, indent=2) + "\n"
    )


def _marks(store: Path) -> str:
    return "".join(path.read_text() for path in store.rglob("mark"))


async def _reached(
    host: LaneHost, context_id: str, predicate: Callable[[ContextState], bool], what: str
) -> ContextState:
    runtime = host_server_state(host.app).services.runtime
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await runtime.snapshot(ContextId(context_id))
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=predicate,
        what=what,
    )


async def _allow_host_commands(host: LaneHost) -> None:
    allowed = await host.http.patch(
        "/ui-api/v1/settings/instance",
        json={
            "execution": {"always_allow": [{"kind": "shell-external", "target": "*"}]}
        },
        headers=headers("allow-host-commands", "allow-host-commands"),
    )
    assert allowed.status_code == 200, allowed.text


async def _control(host: LaneHost, context_id: str, action: str) -> None:
    answer = await host.http.post(
        f"/ui-api/v1/contexts/{context_id}:{action}",
        json={"expected_revision": 0},
        headers=headers(action, action),
    )
    assert answer.status_code == 200, answer.text


async def test_capture_three_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("three_steps")
    turns = (
        execute_python_turn("Add up.", _SUMS),
        execute_python_turn("Open the ledger.", _FAILS),
        execute_python_turn("Report.", _REPLIES),
    )
    async with scripted_inference(store, monkeypatch, turns):
        async with open_lane_host(store) as host:
            context_id = await permitted_personal_context(host)
            await converse(host, context_id, "Add up the ledger.")
    _keep(store, "three_steps", context_id=context_id)


def _hold_while_code_runs(root: Path, connection: Connection, cut: str) -> None:
    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        turn = execute_python_turn("Long work.", _CUTS[cut])
        if cut == "last":
            write_runtime_overlay(
                root, {"step_execution": {"max_system_recovery_restarts": 0}}
            )
        async with scripted_inference(root, monkeypatch, (turn,)):
            async with open_lane_host(root) as host:
                await _allow_host_commands(host)
                context_id = await permitted_personal_context(host)
                await post_directed_message(host, context_id, "Add up the ledger.")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not _marks(root):
                        await anyio.sleep(0.05)
                if cut in {"pause", "cancel"}:
                    await _control(host, context_id, cut)
                    await _reached(
                        host,
                        context_id,
                        lambda state: state.runs[0].phase is not RunPhase.RUNNING,
                        "the control to reach the Run",
                    )
                hold_host_at_cut(connection, context_id.encode())

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


def _hold_while_approval_waits(root: Path, connection: Connection, cut: str) -> None:
    del cut

    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        turn = execute_python_turn("Mark.", _EFFECT)
        async with scripted_inference(root, monkeypatch, (turn,)):
            async with open_lane_host(root) as host:
                context_id = await personal_context_id(host)
                await post_directed_message(host, context_id, "Add up the ledger.")
                await _reached(
                    host,
                    context_id,
                    lambda state: any(
                        operation.authorization is not None
                        for operation in state.current_operations.operations
                    ),
                    "the command to await its approval",
                )
                hold_host_at_cut(connection, context_id.encode())

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


@pytest.mark.parametrize("cut", ["python", "last", "effect", "pause", "cancel"])
async def test_capture_killed(cut: str) -> None:
    name = f"killed_{cut}"
    store = _store(name)
    context_id = (await kill_host_at_cut(_hold_while_code_runs, store, cut)).decode()
    _keep(store, name, context_id=context_id)


async def test_capture_awaiting_approval() -> None:
    store = _store("awaiting_approval")
    killed = await kill_host_at_cut(_hold_while_approval_waits, store, "approval")
    _keep(store, "awaiting_approval", context_id=killed.decode())


_HAND_OFF = execute_python_turn(
    "Hand the app to a workspace.",
    "ws = await workspace.open('Build the tiny tracker app.')\nreturn",
)
_WORKSPACE_RETURNS = execute_python_turn("The app is built.", "return")
_PERSONAL_READS = execute_python_turn(
    "The workspace returned; read it.", "outcome = await ws.result()\nreturn"
)
_ENDED = (RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED, RunPhase.WAITING)


async def test_capture_delegated(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("delegated")
    turns = (_HAND_OFF, _WORKSPACE_RETURNS, _PERSONAL_READS)
    async with scripted_inference(store, monkeypatch, turns) as inference:
        async with open_lane_host(store) as host:
            state = host_server_state(host.app)
            personal_id = await personal_context_id(host)
            await post_directed_message(host, personal_id, "Build me a tracker app.")
            await wait_for_context_state(
                state,
                context_id=personal_id,
                predicate=lambda current: len(current.runs) == 2
                and current.runs[-1].phase in _ENDED
                and inference.unserved_turns == 0,
                what="Personal reading the workspace's outcome",
            )
            workspace_ids = [
                str(entry.intent.context_id)
                for entry in state.services.runtime.state.contexts.entries
                if entry.intent.parent_context_id == ContextId(personal_id)
            ]
    _keep(store, "delegated", personal_id=personal_id, workspace_ids=workspace_ids)


async def test_capture_model_never_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("model_never_answered")
    async with scripted_inference(store, monkeypatch, ("Never read.",)) as inference:
        inference.hold_first_response()
        async with open_lane_host(store) as host:
            context_id = await permitted_personal_context(host)
            await post_directed_message(host, context_id, "Add up the ledger.")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not inference.received_payloads:
                    await anyio.sleep(0.01)
        inference.release_first_response()
    _keep(store, "model_never_answered", context_id=context_id)


async def test_capture_two_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("two_steps")
    turns = (
        execute_python_turn("Add up.", _SUMS),
        execute_python_turn("Report.", _REPLIES),
    )
    async with scripted_inference(store, monkeypatch, turns):
        async with open_lane_host(store) as host:
            context_id = await permitted_personal_context(host)
            await converse(host, context_id, "Add up the ledger.")
    _keep(store, "two_steps", context_id=context_id)


async def test_capture_stopped_between_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("stopped_between_steps")
    shutdown = _ShutdownClock()

    async def release_on_stop() -> None:
        await shutdown.provider_stop.wait()
        (mark,) = store.rglob("mark")
        mark.with_name("released").touch()

    turn = execute_python_turn("First part.", _UNTIL_RELEASED)
    async with scripted_inference(store, monkeypatch, (turn,)):
        async with anyio.create_task_group() as stopping:
            async with open_lane_host(store, shutdown_clock=shutdown) as host:
                context_id = await permitted_personal_context(host)
                await post_directed_message(host, context_id, "Add up the ledger.")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not _marks(store):
                        await anyio.sleep(0.05)
                stopping.start_soon(release_on_stop)
    _keep(store, "stopped_between_steps", context_id=context_id)


class _ReceiptCut(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    completion: MessageId


def _crash_between_fact_and_receipt(
    root: Path, connection: Connection, cut: str
) -> None:
    if cut != "before-receipt":
        raise ValueError("Unexpected receipt cut")
    write = sqlite_adapter.write_receipt_work_on

    def write_at_cut(database, position, history) -> None:
        completed = next(
            (item for item in history.items if item.terminal_at is not None), None
        )
        if completed is not None:
            owner = database.execute("SELECT owner_id FROM actor_state_root").fetchone()
            hold_host_at_cut(
                connection,
                _ReceiptCut(
                    context_id=ContextId(owner[0]),
                    completion=completed.activity[-1],
                )
                .model_dump_json()
                .encode(),
            )
        write(database, position, history)

    async def run() -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(sqlite_adapter, "write_receipt_work_on", write_at_cut)
            await run_and_record(
                root,
                monkeypatch,
                (
                    execute_python_turn(
                        "Complete the receipt exercise.",
                        'item = await work.create("Atomic receipt", done_when="The item is completed.")\n'
                        "await item.start()\nawait item.complete()\nreturn True",
                    ),
                ),
                task="Keep the Work completion with its receipt",
            )
        raise AssertionError("Work completion missed the transaction cut")

    asyncio.run(run())


async def test_capture_work_fact_before_receipt() -> None:
    store = _store("work_fact_before_receipt")
    proposed = _ReceiptCut.model_validate_json(
        await kill_host_at_cut(_crash_between_fact_and_receipt, store, "before-receipt")
    )
    _keep(
        store,
        "work_fact_before_receipt",
        context_id=str(proposed.context_id),
        completion=str(proposed.completion),
    )


async def test_capture_killed_last() -> None:
    await test_capture_killed("last")


# What the person asked for at each file: quotes, lines and other scripts.
_FOLDER_TEXT = """Summarize "yesterday's" mail, then file it under \\inbox.
整理昨天的邮件 — è \t{done}"""
_SUBSCRIBE = (
    "await events.subscribe(source=events.source.file.watch(['*.txt']), "
    f"action=events.action.msg({_FOLDER_TEXT!r}))\n"
    "await events.subscribe(source=events.source.timer.every(3600.0, max_fires=3), "
    "action=events.action.spawn(['bash', '-c', \"echo '早' >> log.txt\"]))\n"
    "await work.create(goal='Keep the log', done_when=['The log is kept.'])\n"
    "await suspend()"
)


async def test_capture_retired_subscriptions(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("retired_subscriptions")
    turns = (execute_python_turn("Watch the workspace.", _SUBSCRIBE),)
    async with scripted_inference(store, monkeypatch, turns) as inference:
        async with open_lane_host(store) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal="Watch the workspace and keep the log.",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("retired-subscriptions"),
            )
            assert isinstance(created, Success), created
            context_id = str(created.unwrap().context_id)
            await _reached(
                host,
                context_id,
                lambda state: len(state.events.subscriptions) >= 2
                and inference.unserved_turns == 0
                and len(state.work.items) == 1
                and bool(state.runs)
                and state.runs[-1].phase is RunPhase.WAITING,
                "the Task to subscribe and wait",
            )
    _keep(store, "retired_subscriptions", context_id=context_id)


# Instance settings: plugin, secret, webhook, IM and email.
_SECRET = "merge-webhook-secret-value"  # pragma: allowlist secret
_SECRET_NAME = "MERGE_WEBHOOK_SECRET"  # pragma: allowlist secret

async def _submit(
    host: LaneHost, name: str, command_name: object, data: object
) -> None:
    services = application_services(host)
    command = Command(
        command_id=CommandId(f"merge:{name}"),
        name=command_name,  # type: ignore[arg-type]
        data=data,  # type: ignore[arg-type]
    )
    await host.loop.run(lambda: services.runtime.submit_instance(command))


async def _secret_binding(host: LaneHost) -> SecretBindingMetadata:
    services = application_services(host)
    written = await host.loop.run(
        lambda: services.settings.dashboard_write_instance_secret(
            MutationCallContext(
                call=call_context("merge-secret"),
                idempotency_key=IdempotencyKey("merge-secret"),
            ),
            services.runtime,
            _SECRET_NAME,
            _SECRET,
        )
    )
    assert isinstance(written, Success)
    binding = next(
        item
        for item in services.runtime.state.settings.secret_bindings
        if item.name == _SECRET_NAME
    )
    return SecretBindingMetadata(
        name=binding.name,
        owner=IMProfileOwner.instance(),
        binding_identity=binding.binding_identity,
    )


async def _record_settings(host: LaneHost) -> None:
    activated = await host.http.post(
        "/ui-api/v1/plugins/tool-web/0.1.0/activate",
        params={"scope": "instance"},
        headers=headers("merge-activate", "merge-activate"),
    )
    assert activated.status_code == 200, activated.text
    credential = await _secret_binding(host)
    await _submit(
        host,
        "webhook",
        REGISTER_WEBHOOK_ENDPOINT,
        RegisterWebhookEndpoint(
            config=WebhookEndpointConfig(
                endpoint_id=WebhookEndpointId("merge-endpoint"),
                provider="merge",
                auth_kind=WebhookAuthKind.HMAC_SHA256,
                credential_ref=WebhookSecretRef(_SECRET_NAME),
                credential_binding=credential,
                deliver_only=True,
            ),
            message_id=MessageId("merge:webhook:0"),
            occurred_at=OccurredAt(1.0),
        ),
    )
    body = json.dumps({"event": "merge"}).encode("utf-8")
    delivered = await host.http.post(
        "/ingress/v1/webhooks/merge-endpoint",
        content=body,
        headers={
            **headers("merge-webhook-delivery"),
            "content-type": "application/json",
            "x-webhook-signature": hmac.new(
                _SECRET.encode("utf-8"), body, hashlib.sha256
            ).hexdigest(),
        },
    )
    assert delivered.status_code == 200, delivered.text
    owner = IMProfileOwner.instance()
    profile = GatewayProfile(
        profile_id=gateway_profile_id(owner, "telegram", "main"),
        owner=owner,
        platform="telegram",
        connection_name="main",
    )
    await _submit(
        host,
        "profile",
        REGISTER_GATEWAY_PROFILE,
        RegisterGatewayProfile(
            profile=profile,
            message_id=MessageId("merge:profile:0"),
            occurred_at=OccurredAt(2.0),
        ),
    )
    await _submit(
        host,
        "session",
        REGISTER_GATEWAY_SESSION,
        RegisterGatewaySession(
            session=GatewaySession(
                session_id=GatewaySessionId(
                    im_session_endpoint_id("telegram", "main", "room")
                ),
                profile_id=profile.profile_id,
                platform="telegram",
                connection_name="main",
            ),
            message_id=MessageId("merge:session:0"),
            occurred_at=OccurredAt(3.0),
        ),
    )
    personal = application_services(host).runtime.state.contexts.personal_context_id
    assert personal is not None
    execution = EmailExecutionOwner(context_id=personal, run_id=RunId("merge-run"))
    address = "agent@example.test"
    connection = EmailConnection(
        connection_id=email_connection_identity(
            owner, "main", execution, acquisition_id=OperationId("merge-acquire")
        ),
        execution=execution,
        owner=owner,
        name="main",
        email_address=address,
        credential_selection=email_delivery_credentials(
            email_delivery_account(address, owner=owner)
        ),
        acquisition_id=OperationId("merge-acquire"),
    )
    await _submit(
        host,
        "email-connection",
        REGISTER_EMAIL_CONNECTION,
        RegisterEmailConnection(
            connection=connection,
            message_id=MessageId("merge:email-connection:0"),
            occurred_at=OccurredAt(4.0),
        ),
    )
    await _submit(
        host,
        "email-binding",
        SET_EMAIL_BINDING,
        SetEmailBinding(
            binding=EmailBinding(
                binding_id=EmailBindingId("merge-binding"),
                connection_id=connection.connection_id,
                channel="inbox",
                folder="INBOX",
                owner_context_id=ContextId(personal),
            ),
            message_id=MessageId("merge:email-binding:0"),
            occurred_at=OccurredAt(5.0),
        ),
    )


async def test_capture_instance_settings() -> None:
    store = _store("instance_settings")
    async with open_lane_host(store) as host:
        await _record_settings(host)
        personal = application_services(host).runtime.state.contexts.personal_context_id
    _keep(store, "instance_settings", personal_id=str(personal))


_DELIVERS = """from pathlib import Path
app = await work.create("Build the tracker app", refs=[me.context], done_when="The app file is ready.")
await app.start()
path = Path(me.workspace) / "tracker.html"
path.write_text("<h1>Tracker</h1>")
await app.complete(title="Tracker app", files=[path])
"""
_THEN_LONG = _LONG
_SUSPENDS = "await suspend()"
_NOTED = execute_python_turn("Noted.", "return")


def _workspace_of(host: LaneHost, personal_id: str) -> str | None:
    entries = host_server_state(host.app).services.runtime.state.contexts.entries
    return next(
        (
            str(entry.intent.context_id)
            for entry in entries
            if entry.intent.parent_context_id == ContextId(personal_id)
        ),
        None,
    )


def _hold_while_child_runs(root: Path, connection: Connection, cut: str) -> None:
    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        if cut == "published":
            turns = (_HAND_OFF, execute_python_turn("Deliver, then go on.", _DELIVERS + _THEN_LONG))
        elif cut == "told":
            turns = (
                _HAND_OFF,
                execute_python_turn("Deliver and wait.", _DELIVERS + _SUSPENDS),
                _NOTED,
                execute_python_turn("Go on.", _THEN_LONG),
            )
        else:
            turns = (_HAND_OFF, execute_python_turn("Work on it.", _THEN_LONG))
        async with scripted_inference(root, monkeypatch, turns):
            async with open_lane_host(root) as host:
                personal_id = await personal_context_id(host)
                await post_directed_message(host, personal_id, "Build me a tracker app.")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while (workspace_id := _workspace_of(host, personal_id)) is None:
                        await anyio.sleep(0.05)
                if cut == "told":
                    await _reached(
                        host,
                        personal_id,
                        lambda state: len(state.runs) == 2
                        and state.runs[-1].phase in _ENDED,
                        "Personal woken by the delivered result",
                    )
                    await post_directed_message(host, workspace_id, "Go on with it.")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not _marks(root):
                        await anyio.sleep(0.05)
                hold_host_at_cut(
                    connection, _json.dumps([personal_id, workspace_id]).encode()
                )

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


@pytest.mark.parametrize("cut", ["published", "told", "unpublished"])
async def test_capture_child_running(cut: str) -> None:
    name = f"child_{cut}"
    store = _store(name)
    personal_id, workspace_id = _json.loads(
        await kill_host_at_cut(_hold_while_child_runs, store, cut)
    )
    _keep(store, name, personal_id=personal_id, workspace_id=workspace_id)


_TOLD_CHILDREN = 3


def _hand_off(number: int) -> object:
    return execute_python_turn(
        f"Hand app {number} to a workspace.",
        f"ws = await workspace.open('Build tiny app number {number}.')\nreturn",
    )


async def test_capture_children_told(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("children_told")
    turns = []
    for number in range(1, _TOLD_CHILDREN + 1):
        turns += [
            _hand_off(number),
            execute_python_turn("Deliver and wait.", _DELIVERS + _SUSPENDS),
            _NOTED,
        ]
    async with scripted_inference(store, monkeypatch, tuple(turns)) as inference:
        async with open_lane_host(store) as host:
            state = host_server_state(host.app)
            personal_id = await personal_context_id(host)
            for number in range(1, _TOLD_CHILDREN + 1):
                await post_directed_message(host, personal_id, f"Build app {number}.")
                await _reached(
                    host,
                    personal_id,
                    lambda current, number=number: len(current.runs) == 2 * number
                    and current.runs[-1].phase in _ENDED,
                    f"Personal told of workspace {number}",
                )
            assert inference.unserved_turns == 0
            workspace_ids = [
                str(entry.intent.context_id)
                for entry in state.services.runtime.state.contexts.entries
                if entry.intent.parent_context_id == ContextId(personal_id)
            ]
    assert len(workspace_ids) == _TOLD_CHILDREN
    _keep(store, "children_told", personal_id=personal_id, workspace_ids=workspace_ids)


_HOLDS_A_CARD = execute_python_turn(
    "Ask whether to ship, and keep the card.",
    'card = await me.dashboard.request_confirmation(title="Ship it?", body="Ship the build.")\nreturn',
)


async def test_capture_card_held(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("card_held")
    async with scripted_inference(store, monkeypatch, (_HOLDS_A_CARD,)) as inference:
        async with open_lane_host(store) as host:
            context_id = await permitted_personal_context(host)
            await post_directed_message(host, context_id, "Ask me about shipping.")
            await _reached(
                host,
                context_id,
                lambda state: len(state.runs) == 1
                and state.runs[-1].phase in _ENDED
                and inference.unserved_turns == 0,
                "the Run that asked to end",
            )
    _keep(store, "card_held", context_id=context_id)


_KEEPS_EVERY_KIND = execute_python_turn(
    "Keep a ledger, a helper, modules and a card, then hand notes to a workspace.",
    "import itertools\n"
    "import math as maths\n"
    "def double(value):\n"
    "    return value * 2\n"
    "ledger = {'total': 42}\n"
    'card = await me.dashboard.request_confirmation(title="Ship it?", body="Ship the build.")\n'
    "notes = await workspace.open('Keep notes.')\n"
    "return",
)
_NOTES_KEEP = execute_python_turn("Notes kept.", "kept_notes = ['first']\nreturn")
_SAYS_NOTED = execute_python_turn("Noted.", 'await me.dashboard.send("Noted.")\nreturn')
_HANDS_PLAN = execute_python_turn(
    "Hand a plan to a workspace.", "plan = await workspace.open('Draft a plan.')\nreturn"
)
_PLAN_KEEPS = execute_python_turn("Plan drafted.", "outline = ['a', 'b']\nreturn")
_CLOSES_NOTES = execute_python_turn("Close the notes.", "await notes.close()\nreturn")


def _children(host: LaneHost, personal_id: str) -> list[str]:
    entries = host_server_state(host.app).services.runtime.state.contexts.entries
    return [
        str(entry.intent.context_id)
        for entry in entries
        if entry.intent.parent_context_id == ContextId(personal_id)
    ]


async def test_capture_namespace_kinds(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store("namespace_kinds")
    turns = (
        _KEEPS_EVERY_KIND,
        _NOTES_KEEP,
        _SAYS_NOTED,
        _HANDS_PLAN,
        _PLAN_KEEPS,
        _SAYS_NOTED,
        _CLOSES_NOTES,
    )
    async with scripted_inference(store, monkeypatch, turns) as inference:
        async with open_lane_host(store) as host:
            personal_id = await personal_context_id(host)
            await post_directed_message(host, personal_id, "Set things up.")
            await _reached(
                host,
                personal_id,
                lambda state: len(state.runs) == 2
                and state.runs[-1].phase in _ENDED,
                "Personal told the notes are kept",
            )
            await post_directed_message(host, personal_id, "Draft a plan too.")
            await _reached(
                host,
                personal_id,
                lambda state: len(state.runs) == 4
                and state.runs[-1].phase in _ENDED,
                "Personal told the plan is drafted",
            )
            await post_directed_message(host, personal_id, "Close the notes.")
            await _reached(
                host,
                personal_id,
                lambda state: len(state.runs) == 5
                and state.runs[-1].phase in _ENDED
                and inference.unserved_turns == 0,
                "Personal closing the notes",
            )
            notes_id, plan_id = _children(host, personal_id)
            lifecycle = await host.http.get(
                f"/ui-api/v1/workspaces/{plan_id}/lifecycle",
                headers=headers("plan-lifecycle", "plan-lifecycle"),
            )
            assert lifecycle.status_code == 200, lifecycle.text
            archived = await host.http.post(
                f"/ui-api/v1/workspaces/{plan_id}:archive",
                params={"wait_for_archived": "true"},
                json={"expected_revision": lifecycle.json()["revision"]},
                headers=headers("archive-plan", "archive-plan"),
            )
            assert archived.status_code == 200, archived.text
    _keep(
        store,
        "namespace_kinds",
        personal_id=personal_id,
        closed_workspace_id=notes_id,
        archived_workspace_id=plan_id,
    )


def _hold_after_goal_revised(root: Path, connection: Connection, cut: str) -> None:
    del cut

    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        turn = execute_python_turn("Long work.", _LONG)
        async with scripted_inference(root, monkeypatch, (turn,)):
            async with open_lane_host(root) as host:
                await _allow_host_commands(host)
                context_id = await permitted_personal_context(host)
                current = await host.http.get(f"/ui-api/v1/contexts/{context_id}")
                assert current.status_code == 200, current.text
                changed = await host.http.patch(
                    f"/ui-api/v1/contexts/{context_id}",
                    json={
                        "expected_revision": current.json()["revision"],
                        "goal": "Keep the household ledger balanced.",
                    },
                    headers=headers("revise-goal", "revise-goal"),
                )
                assert changed.status_code == 200, changed.text
                await post_directed_message(host, context_id, "Add up the ledger.")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not _marks(root):
                        await anyio.sleep(0.05)
                hold_host_at_cut(connection, context_id.encode())

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


async def test_capture_goal_revised() -> None:
    store = _store("goal_revised")
    killed = await kill_host_at_cut(_hold_after_goal_revised, store, "python")
    _keep(store, "goal_revised", context_id=killed.decode())


_NORMAL_REPLY = execute_python_turn(
    "Answering the incoming message.",
    'await me.mailbox[me.step][0].reply("done")\nreturn',
)


def _hold_in_idle_maintenance(root: Path, connection: Connection, cut: str) -> None:
    del cut

    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        from time import time

        from helpers.conversation_runs import converse
        from perdura.primitive.identities import OccurredAt

        maintain = execute_python_turn("Maintaining the namespace.", _LONG)
        async with scripted_inference(root, monkeypatch, (_NORMAL_REPLY, maintain)):
            async with open_lane_host(root) as host:
                context_id = await permitted_personal_context(host)
                await converse(host, context_id, "Leave some names to maintain")
                runtime = host_server_state(host.app).services.runtime
                await runtime.conversations.reconcile_idle_maintenance(
                    ContextId(context_id), OccurredAt(time() + 3600), lambda *_: True
                )
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not _marks(root):
                        await anyio.sleep(0.05)
                hold_host_at_cut(connection, context_id.encode())

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


async def test_capture_idle_maintenance() -> None:
    store = _store("idle_maintenance")
    killed = await kill_host_at_cut(_hold_in_idle_maintenance, store, "maintenance")
    _keep(store, "idle_maintenance", context_id=killed.decode())
```

The copy kept each Instance and Context `domain.db`, with the WAL a killed Host
left checkpointed into it as the next opening would, and each Context's
`namespace`, `shared`, `resources` and `python-values` files, and the
`secrets` folder of `instance_settings`, whose webhook secret is the test
value above. It left out the API token, credentials, other secrets,
configuration, traces, caches, Task environments and diagnostics; a consumer
configures its own scripted provider.

The copy compacts each database with `VACUUM`; the stores of the first
capture, the eleven rows above `instance_settings`, were copied before that
line was added. `child_told`, which the module also captures, is not kept:
its workspace's delivering Run parked and told Personal, and the next message
started a new Run, so the build never left a told result owed.

```python
import json, shutil, sqlite3, sys
from pathlib import Path
src = Path(sys.argv[1]); dst = Path(sys.argv[2])
if dst.exists():
    shutil.rmtree(dst)
for scenario in sorted(p for p in src.iterdir() if p.is_dir()):
    out = dst / scenario.name
    out.mkdir(parents=True)
    shutil.copy2(scenario / "identities.json", out / "identities.json")
    inst = scenario / "instance"
    dbs = [inst / "_instance/db/domain.db", *sorted((inst / "contexts").glob("*/domain.db"))]
    for db in dbs:
        target = out / db.relative_to(scenario)
        target.parent.mkdir(parents=True, exist_ok=True)
        for suffix in ("", "-wal", "-shm"):
            if Path(str(db) + suffix).exists():
                shutil.copy2(str(db) + suffix, str(target) + suffix)
        connection = sqlite3.connect(target)
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("VACUUM")
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        connection.close()
        for suffix in ("-wal", "-shm"):
            Path(str(target) + suffix).unlink(missing_ok=True)
    for context in sorted((inst / "contexts").iterdir()):
        for part in ("namespace", "shared", "resources", "python-values"):
            if (context / part).exists():
                shutil.copytree(context / part, out / context.relative_to(scenario) / part)
    if scenario.name == "instance_settings":
        shutil.copytree(inst / "secrets", out / "instance/secrets")
for path in sorted(dst.rglob("*")):
    if path.is_file():
        print(path.relative_to(dst), path.stat().st_size)
```
