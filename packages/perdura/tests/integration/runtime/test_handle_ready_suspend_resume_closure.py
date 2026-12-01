"""Context work continues on canonical Handle readiness and human confirmation.

Each suspension ends its execution. A later Step restores the Context's
namespace, reads the Shell result, and completes Plugin pack, install and
binding without reopening an execution record.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import httpx
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.http_sdk_lane_app import LaneHost
from helpers.json_narrowing import as_dict, as_list
from helpers.queued_inference import (
    ExecutePythonTurn,
    QueuedInferenceServer,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    allow_instance_leavings,
    patch_context_permission_rules,
    read_written_json_object,
)
from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_owned_operations import PluginOperation
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.catalog import PluginAdmissionStatus
from perdura.abi.plugin.permission import (
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    PluginBindingPermissionObject,
    PluginCatalogPermissionObject,
)
from perdura.api.http.deps import HostServerState
from perdura.contracts.dashboard.steps import DashboardRunStepView
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.primitive.identities import (
    ContextId as RuntimeContextId,
)
from perdura.primitive.identities import (
    StepId,
)
from perdura.sdk import (
    AddressableChannelInteractionRequestData,
    ChannelId,
    Client,
    ConfirmationResponse,
    ContextCreated,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
    InteractionIntent,
    InteractionReply,
    InteractionRequestLifecycleState,
)
from perdura.sdk._generated.models import PermissionLevel
from returns.result import Success

_PLUGIN_NAME = "calculator-workbench"
_PLUGIN_VERSION = "0.1.0"

_MANIFEST = """{
  "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
  "name": "calculator-workbench",
  "version": "0.1.0",
  "description": "Context-scoped calculator workbench.",
  "extensions": {
    "dev.perdura": {
      "abi": 1,
      "ui": {
        "icon": "calculator",
        "path": "dashboard/index.html",
        "requires_host_bridge": "perdura.dashboard.bridge.v1",
        "ports": ["calculator.compute"],
        "command_app": {
          "title": "Calculator Workbench",
          "commands": [{
            "name": "calculator.compute",
            "spawn": {"command": ["python3"], "timeout": 5},
            "script": "commands/compute.py"
          }]
        }
      }
    }
  }
}
"""

_COMPUTE_COMMAND = """import json
import sys

call = json.load(sys.stdin)["request"]
print(json.dumps({"result": int(call["left"]) * int(call["right"])}))
"""


# KEEP: named_wake — spawn then suspend(); the next Provider turn is a new Step.
_SHELL_INSPECTION_PROGRAM = execute_python_turn(
    "Inspecting the workspace before authoring.",
    """session = await shell.new_session()
inspection = await session.spawn(
    ["bash", "-lc", "sleep 6; printf workbench"],
    timeout=None)
await suspend()""",
)


def _scaffold_observation_program() -> ExecutePythonTurn:
    """Read the Shell result and observe scaffold files before a later write."""
    return execute_python_turn(
        "Reviewing the plugin scaffold before authoring it.",
        f"""from pathlib import Path

inspected = await inspection.get()
if inspected["exit_code"] != 0:
    raise RuntimeError(f"shell inspection failed: {{inspected!r}}")
await session.close()

draft = await workspace.plugins.dev.new(name={_PLUGIN_NAME!r}, version={_PLUGIN_VERSION!r})
plugin_path = draft["path"]
draft_root = Path(plugin_path)
command_root = draft_root / "commands"
manifest_doc = await show(path=str(draft_root / "plugin.json"))""",
    )


def _plugin_authoring_program() -> ExecutePythonTurn:
    # KEEP: previous work did not park; this Step requests confirmation then suspends.
    return execute_python_turn(
        "Applying the plugin proposal after observing its scaffold.",
        f"""command_root.mkdir(parents=True, exist_ok=True)
(draft_root / "plugin.json").write_text({_MANIFEST!r}, encoding="utf-8")
(command_root / "compute.py").write_text({_COMPUTE_COMMAND!r}, encoding="utf-8")

confirmation_request = await me.dashboard.request_confirmation(
    title="Create calculator-workbench@0.1.0?",
    body=(
        "Plugin proposal\\n\\n"
        "Package\\n"
        "  Name: calculator-workbench\\n"
        "  Version: 0.1.0\\n"
        "  Draft: me.agentdir/plugins/calculator-workbench\\n\\n"
        "Scope\\n"
        "  Effective for: current Context\\n\\n"
        "Capabilities\\n"
        "  Backend ports: calculator.compute\\n"
        "  UI ports: calculator.compute\\n"
        "  UI bridge: perdura.dashboard.bridge.v1\\n\\n"
        "Behavior\\n"
        "  • Evaluate the requested calculation.\\n"
        "  • Save and display the current Context history.\\n"
        "  • Clear the current Context history.\\n\\n"
        "Execution\\n"
        "  Network: none\\n"
        "  Steps: create → validate → install → enable → verify"
    ))
await suspend()""",
    )


_confirmed_authoring_program = execute_python_turn(
    "Completing the confirmed plugin proposal.",
    """confirmation = await confirmation_request.get()
if confirmation["status"] != "answered" or confirmation["confirmed"] is not True:
    raise RuntimeError(
        f"the confirmed proposal requires an answered confirmation: "
        f"actual={confirmation!r}"
    )

# workspace.plugins.install from the Agent's own capability roots needs no Backend
# Catalog approval, so the
# confirmed proposal completes install, pack and Context binding in the
# same turn as the Dashboard confirmation, with no second interaction.
installed = await workspace.plugins.install(path=plugin_path)
packed = await workspace.plugins.dev.pack(path=plugin_path)
enabled = await workspace.plugins.enable(
    name=installed["name"],
    version=installed["version"])
binding = next(row for row in enabled["bindings"] if row["name"] == installed["name"])
report = {
    "inspected_stdout": inspected["stdout"],
    "status": installed["status"],
    "packed_digest": packed["content_digest"],
    "binding_version": binding["binding"]["version"],
    "disabled": binding["disabled"],
}
"""
    + written_report_return(return_value=True),
)

_COMMAND_MAY_FINISH_MARKER = "command_may_finish.marker"

# KEEP: named_wake — wait(pending) then suspend(); the next Provider turn is a new Step.
_SPAWN_PENDING_COMMAND_PROGRAM = execute_python_turn(
    "Starting a command that ends when released and waiting for it.",
    f"""from pathlib import Path

release_marker = str(Path(me.agentdir) / {_COMMAND_MAY_FINISH_MARKER!r})
session = await shell.new_session()
pending = await session.spawn(
    [
        "bash",
        "-c",
        'while [ ! -e "$1" ]; do sleep 0.1; done; printf released',
        "release-wait",
        release_marker,
    ],
    timeout=None)
pending_work = await work.create(
    goal="wait for the pending command",
    refs=[me.mailbox[0][0]],
    done_when=["the command finished"])
await pending_work.start()
await pending_work.wait(pending)
await suspend()""",
)

# The one Step the readiness earns. A Step the Task took before the command
# ended would park again here and leave `observed_stdout` unbound.
_READ_PENDING_RESULT_PROGRAM = execute_python_turn(
    "Reading the command result the previous Step waited for.",
    """pending_result = await pending.get()
observed_stdout = pending_result["stdout"]
await pending_work.complete()
await session.close()
report = {"stdout": observed_stdout}
"""
    + written_report_return(return_value=True),
)

_BARE_RELEASE_MARKER = "bare_spawn_may_finish.marker"

# No WorkItem and no wait(): the spawned program's Handle alone wakes the parked Task.
_SPAWN_AND_SUSPEND_PROGRAM = execute_python_turn(
    "Starting a program that exits when released and suspending.",
    f"""from pathlib import Path

release_marker = str(Path(me.agentdir) / {_BARE_RELEASE_MARKER!r})
session = await shell.new_session()
pending = await session.spawn(
    [
        "bash",
        "-c",
        'while [ ! -e "$1" ]; do sleep 0.1; done; printf released',
        "release-wait",
        release_marker,
    ],
    timeout=None)
await suspend()""",
)

_READ_SPAWN_RESULT_PROGRAM = execute_python_turn(
    "Reading the program result its exit woke.",
    """pending_result = await pending.get()
await session.close()
report = {"stdout": pending_result["stdout"]}
"""
    + written_report_return(return_value=True),
)


def _catalog_read_rule() -> ObjectPermissionRuleDraft:
    """The catalog read `workspace.plugins.dev.new` prepares before it writes a draft."""
    return ObjectPermissionRuleDraft(
        object=PluginCatalogPermissionObject(
            instance_id=str(LOCAL_INSTANCE_ID), catalog_identity="plugins"
        ),
        level=PermissionLevel.READ,
        lifetime=PermissionRuleLifetime.CONTINUING,
    )


def _authoring_permissions(context_id: str | None = None) -> PermissionRulesDraft:
    rules = [_catalog_read_rule()]
    if context_id is not None:
        rules.append(
            ObjectPermissionRuleDraft(
                object=PluginBindingPermissionObject(
                    instance_id=str(LOCAL_INSTANCE_ID),
                    context_id=context_id,
                    package_name=_PLUGIN_NAME,
                ),
                level=PermissionLevel.READ_WRITE,
                lifetime=PermissionRuleLifetime.CONTINUING,
            )
        )
    return PermissionRulesDraft(rules=rules)


def _creation_request(
    goal: str, *, permissions: PermissionRulesDraft | None = None
) -> ContextCreateRequest:
    # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
    del permissions
    return ContextCreateRequest(
        goal=goal,
        spec=ContextCreateSpec(
            model_id="fake-model",
            mcp_servers=[],
            sandbox=SandboxMode.FULL_ACCESS,
        ),
    )


async def _wait_for_confirmation(
    state: HostServerState, created: ContextCreated, client: Client
) -> tuple[str, str]:
    context_id = ContextId(created.context_id)
    runtime_context_id = RuntimeContextId(created.context_id)
    subscription = state.services.runtime.subscribe(runtime_context_id)
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while True:
                snapshot = state.services.runtime.resident_state(runtime_context_id)
                failed = [
                    step.terminal.error
                    for step in snapshot.steps
                    if step.terminal is not None and step.terminal.error is not None
                ]
                assert not failed, failed
                listed = await client.channels.list_messages(
                    context_id,
                    ChannelId(created.channel_id),
                    kind="interaction_request",
                )
                assert isinstance(listed, Success), listed
                for message in listed.unwrap().messages:
                    data = message.data
                    if (
                        isinstance(data, AddressableChannelInteractionRequestData)
                        and data.request.intent is InteractionIntent.CONFIRMATION
                        and data.lifecycle.state
                        is InteractionRequestLifecycleState.AWAITING_RESPONSE
                    ):
                        return str(message.channel), str(message.message_id)
                await subscription.receive()
    finally:
        await subscription.aclose()


def _step_id_at_index(steps: list[DashboardRunStepView], step_index: int) -> StepId:
    return next(step.step_id for step in steps if int(step.step_seq) == step_index)


@pytest.mark.anyio
async def test_shell_inspection_readiness_resumes_authoring_through_context_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            _SHELL_INSPECTION_PROGRAM,
            _scaffold_observation_program(),
            _plugin_authoring_program(),
        ),
    ) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            async with Client.connect(
                "http://perdura.test",
                token=http_app_token(app),
                transport=httpx.ASGITransport(app=app),
            ) as client:
                result = await client.contexts.create(
                    _creation_request(
                        "author the workbench after a shell inspection",
                        permissions=_authoring_permissions(),
                    ),
                    idempotency_key=IdempotencyKey(
                        "context:shell-inspection-authoring"
                    ),
                )
                assert isinstance(result, Success), result
                created = result.unwrap()
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as raw:
                    await patch_context_permission_rules(
                        raw,
                        created.context_id,
                        _authoring_permissions(created.context_id),
                        idempotency_key="authorize-calculator-workbench-binding",
                    )
                    await allow_instance_leavings(
                        raw,
                        (("plugin-change", _PLUGIN_NAME),),
                        idempotency_key="always-allow-calculator-workbench",
                    )
                owner = RuntimeContextId(created.context_id)
                channel_id, message_id = await _wait_for_confirmation(
                    state, created, client
                )
                await wait_for_context_state(
                    state,
                    context_id=owner,
                    predicate=lambda snapshot: len(snapshot.steps) == 3
                    and snapshot.runs[-1].phase is RunPhase.WAITING,
                    what="the confirmation Step to park before the human reply",
                )
                inference.enqueue_response(_confirmed_authoring_program)
                answered = await client.interactions.respond(
                    ContextId(created.context_id),
                    InteractionReply(
                        channel_id=channel_id,
                        reply_to_message_id=message_id,
                        response=ConfirmationResponse(
                            intent=InteractionIntent.CONFIRMATION, confirmed=True
                        ),
                    ),
                    idempotency_key=IdempotencyKey(
                        "shell-inspection-authoring-confirmation"
                    ),
                )
                assert isinstance(answered, Success), answered
                completed = await wait_for_context_completion(
                    client, ContextId(created.context_id)
                )
                assert isinstance(completed, Success), completed
                report = completed.unwrap()
                assert report.status.value == "returned", report
                assert report.error is None
                authored = await read_written_json_object(
                    store_root, owner, context="shell inspection authoring report"
                )
                assert set(authored) == {
                    "inspected_stdout",
                    "status",
                    "packed_digest",
                    "binding_version",
                    "disabled",
                }
                assert authored["inspected_stdout"] == "workbench"
                assert authored["status"] == PluginAdmissionStatus.INSTALLED.value
                assert isinstance(authored["packed_digest"], str)
                assert len(authored["packed_digest"]) == 64
                assert authored["binding_version"] == _PLUGIN_VERSION
                assert authored["disabled"] is False
                snapshot = state.services.runtime.resident_state(owner)
                assert snapshot.runs[-1].phase is RunPhase.SUCCEEDED
                assert any(
                    binding.name == _PLUGIN_NAME and binding.version == _PLUGIN_VERSION
                    for binding in snapshot.record.declarations.plugin_bindings
                )
                assert any(
                    operation.request.name == ContextHostOperation.ENABLE_PLUGIN.value
                    for step in snapshot.steps
                    for operation in snapshot.operations.submitted_by_step(step.step_id)
                )
                plugin_operations = {
                    operation.value: operation for operation in PluginOperation
                }
                assert frozenset(
                    plugin_operations[str(operation.request.name)]
                    for step in snapshot.steps
                    for operation in snapshot.operations.submitted_by_step(step.step_id)
                    if str(operation.request.name) in plugin_operations
                ) == frozenset(
                    {
                        PluginOperation.NEW,
                        PluginOperation.PREPARE_INSTALL,
                        PluginOperation.INSTALL,
                        PluginOperation.PACK,
                    }
                )
                steps = await read_test_context_steps(store_root, owner)
                assert len(steps) == 4
                assert len({step.run_id for step in steps}) == 3
                resumed = await read_test_context_step_context(
                    store_root, owner, _step_id_at_index(steps, 1)
                )
                assert resumed.mailbox_items is not None
                assert "handle.ready" in tuple(
                    str(item.message.meta.name) for item in resumed.mailbox_items
                )
                receipt = await read_test_context_step_context(
                    store_root, owner, _step_id_at_index(steps, 3)
                )
                assert receipt.mailbox_items is not None
                own_posts = tuple(
                    item
                    for item in receipt.mailbox_items
                    if str(item.message.meta.name) == "communication.message_posted"
                    and str(item.message.meta.authority) != "user"
                )
                assert own_posts
                assert all(item.message.guide == () for item in own_posts)


@pytest.mark.asyncio(loop_scope="session")
async def test_a_pending_command_wait_takes_one_step_per_readiness(
    host: LaneHost, lane_inference: QueuedInferenceServer
) -> None:
    lane_inference.load((_SPAWN_PENDING_COMMAND_PROGRAM, _READ_PENDING_RESULT_PROGRAM))
    state = host_server_state(host.app)
    result = await host.sdk.contexts.create(
        _creation_request("read a command result that is still pending"),
        idempotency_key=IdempotencyKey("context:pending-get-parks"),
    )
    assert isinstance(result, Success), result
    created = result.unwrap()
    owner = RuntimeContextId(created.context_id)
    parked = await host.on_loop(
        wait_for_context_state,
        state,
        context_id=owner,
        predicate=lambda current: bool(current.runs)
        and current.runs[-1].phase is RunPhase.WAITING,
        what="the pending command's first Step to park",
    )
    assert len(parked.steps) == 1
    assert parked.runs[-1].wait_reason is not None
    assert lane_inference.request_count == 1
    release = context_shared_root(host.store_root, owner) / _COMMAND_MAY_FINISH_MARKER
    release.parent.mkdir(parents=True, exist_ok=True)
    release.write_text("released", encoding="utf-8")
    completed = await wait_for_context_completion(
        host.sdk, ContextId(created.context_id)
    )
    assert isinstance(completed, Success), completed
    report = completed.unwrap()
    assert report.status.value == "returned", report
    assert report.error is None
    assert await host.read(
        read_written_json_object, owner, context="pending command stdout"
    ) == {"stdout": "released"}
    steps = await host.read(read_test_context_steps, owner)
    assert len(steps) == 2, [(step.step_seq, step.status) for step in steps]
    assert len({step.run_id for step in steps}) == 2
    resumed = await host.read(
        read_test_context_step_context, owner, _step_id_at_index(steps, 1)
    )
    assert resumed.mailbox_items is not None
    assert "handle.ready" in tuple(
        str(item.message.meta.name) for item in resumed.mailbox_items
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_a_spawned_program_that_exits_wakes_a_suspended_task_once(
    host: LaneHost, lane_inference: QueuedInferenceServer
) -> None:
    lane_inference.load((_SPAWN_AND_SUSPEND_PROGRAM, _READ_SPAWN_RESULT_PROGRAM))
    state = host_server_state(host.app)
    result = await host.sdk.contexts.create(
        _creation_request("wake on a program's exit"),
        idempotency_key=IdempotencyKey("context:bare-spawn-suspend"),
    )
    assert isinstance(result, Success), result
    created = result.unwrap()
    owner = RuntimeContextId(created.context_id)
    parked = await host.on_loop(
        wait_for_context_state,
        state,
        context_id=owner,
        predicate=lambda current: bool(current.runs)
        and current.runs[-1].phase is RunPhase.WAITING,
        what="the Step that spawned the program to park",
    )
    # The program is still running: the Task is parked and no further Step ran.
    assert len(parked.steps) == 1
    assert lane_inference.request_count == 1
    release = context_shared_root(host.store_root, owner) / _BARE_RELEASE_MARKER
    release.parent.mkdir(parents=True, exist_ok=True)
    release.write_text("released", encoding="utf-8")
    completed = await wait_for_context_completion(
        host.sdk, ContextId(created.context_id)
    )
    assert isinstance(completed, Success), completed
    assert completed.unwrap().status.value == "returned", completed
    assert await host.read(
        read_written_json_object, owner, context="spawned program stdout"
    ) == {"stdout": "released"}
    # One wake: the exit started exactly one more Step.
    steps = await host.read(read_test_context_steps, owner)
    assert len(steps) == 2, [(step.step_seq, step.status) for step in steps]
    assert lane_inference.request_count == 2
    resumed = await host.read(
        read_test_context_step_context, owner, _step_id_at_index(steps, 1)
    )
    assert resumed.mailbox_items is not None
    assert "handle.ready" in tuple(
        str(item.message.meta.name) for item in resumed.mailbox_items
    )


pytestmark = pytest.mark.contract_family("runtime.handles")


@pytest.mark.asyncio(loop_scope="session")
async def test_a_child_result_wait_reports_its_reason_in_the_woken_mailbox(
    host: LaneHost, lane_inference: QueuedInferenceServer
) -> None:
    lane_inference.load(
        (
            execute_python_turn(
                "Delegate and wait.",
                'pending_work = await work.create("Receive child result", '
                'refs=[me.mailbox[0][0]], done_when=["result received"])\n'
                "await pending_work.start()\n"
                'child = await agents.create("Return seven", returns=int)\n'
                "await pending_work.wait(child)\nawait suspend()",
            ),
            execute_python_turn("Return seven.", "return 7"),
            execute_python_turn(
                "Read result and finish.",
                "answer = await child.result()\nawait pending_work.complete()\n",
            ),
            execute_python_turn("Return result.", "return answer"),
        )
    )
    result = await host.sdk.contexts.create(
        _creation_request("receive a child result with its wait reason"),
        idempotency_key=IdempotencyKey("context:child-wait-reason"),
    )
    assert isinstance(result, Success), result
    created = result.unwrap()
    completed = await wait_for_context_completion(
        host.sdk, ContextId(created.context_id)
    )
    assert isinstance(completed, Success), completed
    assert completed.unwrap().error is None
    owner = RuntimeContextId(created.context_id)
    steps = await host.read(read_test_context_steps, owner)
    resumed = await host.read(
        read_test_context_step_context, owner, _step_id_at_index(steps, 1)
    )
    assert resumed.mailbox_items is not None
    reasons = [
        line["wake_reason"]
        for item in resumed.mailbox_items
        if str(item.message.meta.name) == "context.changed"
        for entry in as_list(item.message.data.get("lines"), description="Work lines")
        for line in [as_dict(entry, description="Work outcome")]
        if line.get("transition") == "wait_resolved"
    ]
    assert reasons == ["matching_message"]
    resolution_ids = {
        item.message.meta.message_id
        for item in resumed.mailbox_items
        if str(item.message.meta.name) == "context.changed"
        and any(
            as_dict(entry, description="Work outcome").get("transition")
            == "wait_resolved"
            for entry in as_list(
                item.message.data.get("lines"), description="Work lines"
            )
        )
    }
    assert len(resolution_ids) == 1
    following = await host.read(
        read_test_context_step_context, owner, _step_id_at_index(steps, 2)
    )
    assert following.mailbox_items is not None
    assert resolution_ids.isdisjoint(
        item.message.meta.message_id for item in following.mailbox_items
    )
