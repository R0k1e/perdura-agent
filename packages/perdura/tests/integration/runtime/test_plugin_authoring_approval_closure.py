"""Confirmed Plugin authoring closes through the real Dashboard iframe Bridge."""

from __future__ import annotations

import json
from collections import deque
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit, urlunsplit

import anyio
import httpx
import pytest
from helpers.context_completion import RunOutcome, RunOutcomeStatus, run_outcome
from helpers.host_context_observation import (
    describe_context_progress,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app
from helpers.queued_inference import (
    ExecutePythonTurn,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.served_http_app import serve_http_app, served_app_client
from helpers.subprocess_environment import node_executable, subprocess_environment
from helpers.tool_sandbox_lane_support import (
    allow_instance_leavings,
    observed_once,
    patch_context_permission_rules,
    read_written_json_object,
)
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_owned_operations import PluginOperation
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.plugin.catalog import PluginAdmissionStatus
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    PluginBindingPermissionObject,
    PluginCatalogPermissionObject,
)
from perdura.api.http.deps import HostServerState
from perdura.app.app_command_ports import (
    AppPortProblem,
    AppPortProblemCode,
    AppShellInvocation,
    AppShellOutput,
)
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.transport.remote_access.access import PERDURA_DASHBOARD_PORT_ENV
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.sdk import (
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
    MessageRequest,
    NetworkNamespace,
    PermissionLevel,
    PublicContextControlRequest,
)
from perdura.sdk._generated.models import (
    AddressableChannelInteractionRequestData,
    ChannelMessageView,
    ConfirmationRequest,
)
from pydantic import TypeAdapter
from returns.result import Failure, Result, Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_PLUGIN_NAME = "calculator-workbench"
_PLUGIN_VERSION = "0.1.0"
_VERIFICATION_GOAL = "verify the enabled calculator workbench UI"
_CALCULATE_PORT = "calculator.calculate"
_HISTORY_PORT = "calculator.history"
_PLUGIN_OPERATIONS = {item.value: item for item in PluginOperation}
_UNCONFIRMED_KEY = "plugin-authoring-refused-and-cancelled"

_CONFIRMATION_WAIT_PERMISSION = PermissionRulesDraft()


def _recorded_plugin_operations(
    state: HostServerState, started: ContextCreated
) -> frozenset[PluginOperation]:
    context_id = RuntimeContextId(started.context_id)
    snapshot = state.services.runtime.resident_state(context_id)
    return frozenset(
        _PLUGIN_OPERATIONS[str(operation.request.name)]
        for operation in snapshot.operations.operations
        if str(operation.request.name) in _PLUGIN_OPERATIONS
    )


_AUTHORING_AND_BINDING_PERMISSION = PermissionRulesDraft(
    rules=[
        ObjectPermissionRuleDraft(
            object=PluginCatalogPermissionObject(
                instance_id=str(LOCAL_INSTANCE_ID), catalog_identity="plugins"
            ),
            level=PermissionLevel.READ_WRITE,
            lifetime=PermissionRuleLifetime.CONTINUING,
        ),
        ObjectPermissionRuleDraft(
            object=NetworkEndpointPermissionObject(
                instance_id=str(LOCAL_INSTANCE_ID),
                namespace=NetworkNamespace.HOST,
                host="plugin-ui.perdura.invalid",
                port=80,
            ),
            level=PermissionLevel.READ,
            lifetime=PermissionRuleLifetime.CONTINUING,
        ),
    ]
)

_REQUEST_CONFIRMATION_PROGRAM = execute_python_turn(
    "Presenting the exact plugin proposal.",
    """confirmation_work = await work.create(
    goal="receive the Requester's calculator workbench decision",
    refs=[],
    done_when=["the Requester answered the confirmation"])
await confirmation_work.start()
confirmation_request = me.dashboard.request_confirmation(
    title="Create calculator-workbench@0.1.0?",
    body=(
        "Plugin proposal\\n\\n"
        "Package\\n"
        "  Name: calculator-workbench\\n"
        "  Version: 0.1.0\\n"
        "  Draft: me.agentdir/plugins/calculator-workbench\\n\\n"
        "Scope\\n"
        "  Effective for: explicitly requested Context\\n\\n"
        "Capabilities\\n"
        "  Backend ports: calculator.calculate, calculator.history\\n"
        "  UI ports: calculator.calculate, calculator.history\\n"
        "  UI bridge: perdura.dashboard.bridge.v1\\n\\n"
        "Behavior\\n"
        "  • Evaluate four arithmetic operations.\\n"
        "  • Save and display the current Context history.\\n"
        "  • Clear the current Context history.\\n\\n"
        "Execution\\n"
        "  Network: none\\n"
        "  Steps: create → validate → install → enable → verify"
    ))""",
)

_MANIFEST = """{
  "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
  "name": "calculator-workbench",
  "version": "0.1.0",
  "description": "Context-bound calculator workbench.",
  "extensions": {
    "dev.perdura": {
      "abi": 1,
      "ui": {
        "icon": "calculator",
        "path": "dashboard/index.html",
        "requires_host_bridge": "perdura.dashboard.bridge.v1",
        "ports": ["calculator.calculate", "calculator.history"],
        "command_app": {
          "title": "Calculator Workbench",
          "commands": [
            {"name": "calculator.calculate", "spawn": {"command": ["true"]}},
            {"name": "calculator.history", "spawn": {"command": ["true"]}}
          ]
        }
      }
    }
  }
}
"""


class CalculatorCommandRunner:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.history: dict[RuntimeContextId, list[dict[str, str]]] = {}

    async def run_one_invocation(
        self, invocation: AppShellInvocation
    ) -> Result[AppShellOutput, AppPortProblem]:
        arguments = invocation.bind_placement(data_dir=self.root, script=None)
        assert isinstance(arguments.input, str)
        request = json.loads(arguments.input)["request"]
        history = self.history.setdefault(invocation.origin.context_id, [])
        if invocation.origin.port_name == _HISTORY_PORT:
            if request["action"] == "clear":
                history.clear()
            payload = {"history": history}
        else:
            expression = str(request["expression"])
            values = {
                "1 + 2 * 3": "7",
                "6 * 7": "42",
                "8 * 8": "64",
                "9 * 9": "81",
                "10 * 10": "100",
                "11 * 11": "121",
                "12 * 12": "144",
            }
            if expression not in values:
                return Failure(
                    AppPortProblem(
                        code=AppPortProblemCode.COMMAND_FAILED,
                        message="The calculation failed.",
                    )
                )
            result = values[expression]
            history.append({"expression": expression, "result": result})
            payload = {"result": result, "history": history}
        return Success(AppShellOutput(exit_code=0, stdout=json.dumps(payload).encode()))


# Keep the real authoring effects behind the confirmation decision. The next
# Step returns the report after consuming the Work completion notice.
def _authoring_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Applying the confirmed plugin proposal.",
        f"""import time
from pathlib import Path

confirmation = await confirmation_request
await confirmation_work.complete()
confirmed = confirmation["status"] == "answered" and confirmation["confirmed"] is True
if not confirmed:
    authoring_report = {{"status": "not_confirmed"}}
else:
    draft = await workspace.plugins.dev.new(name={_PLUGIN_NAME!r}, version={_PLUGIN_VERSION!r})
    plugin_path = draft["path"]
    draft_root = Path(plugin_path)
    (draft_root / "plugin.json").write_text({_MANIFEST!r}, encoding="utf-8")

    installed = await workspace.plugins.install(path=plugin_path)
    binding = await workspace.plugins.enable(
        name=installed["name"], version=installed["version"]
    )
    authoring_report = {{
        "status": installed["status"],
        "binding_context_id": binding["context_id"],
        "name": installed["name"],
        "version": installed["version"],
    }}
""",
    )


# The next Step can edit the manifest after observing the scaffolded file.
def _scaffold_and_observe_program() -> ExecutePythonTurn:
    # KEEP: file.show in this Step; the next Step mutates the same paths (grounded write).
    return execute_python_turn(
        "Scaffolding the confirmed draft and observing its default files.",
        f"""from pathlib import Path

confirmation = await confirmation_request
await confirmation_work.complete()
confirmed = confirmation["status"] == "answered" and confirmation["confirmed"] is True
if not confirmed:
    authoring_report = {{"status": "not_confirmed"}}
else:
    draft = await workspace.plugins.dev.new(name={_PLUGIN_NAME!r}, version={_PLUGIN_VERSION!r})
    plugin_path = draft["path"]
    draft_root = Path(plugin_path)
    await show(path=str(draft_root / "plugin.json"))""",
    )


def _apply_and_verify_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Overwriting the observed draft and binding the exact package to its Context.",
        f"""from pathlib import Path
(draft_root / "plugin.json").write_text({_MANIFEST!r}, encoding="utf-8")

installed = await workspace.plugins.install(path=plugin_path)
binding = await workspace.plugins.enable(
    name=installed["name"], version=installed["version"]
)
verification = await agents.create({_VERIFICATION_GOAL!r})
authoring_report = {{
    "status": installed["status"],
    "binding_context_id": binding["context_id"],
    "name": installed["name"],
    "version": installed["version"],
    "verification_context_id": str(verification.context_id),
}}
"""
        + written_report_return("authoring_report", return_value=True),
    )


_VERIFY_PLUGIN_UI_PROGRAM = execute_python_turn(
    "Verify the child can operate its inherited Plugin app in its browser.",
    f"""capabilities = await me.capabilities()
plugin = next(
    item
    for item in capabilities["plugins"]
    if item["name"] == {_PLUGIN_NAME!r} and item["version"] == {_PLUGIN_VERSION!r}
)
ui = plugin["ui"]
if sorted(ui["ports"]) != sorted([{_CALCULATE_PORT!r}, {_HISTORY_PORT!r}]):
    raise RuntimeError(f"Plugin UI Bridge ports do not match: {{ui['ports']!r}}")
session = await browser.create()
try:
    page = await session.new_page()
    await page.goto(
        f"http://plugin-ui.perdura.invalid/{{plugin['name']}}/{{plugin['version']}}"
    )
    app = page.frame_locator("iframe.dashboard-frame")
    import json
    await app.locator("#request").fill(json.dumps({{"expression": "1 + 2 * 3"}}))
    await app.get_by_role("button", name="calculator.calculate").click()
    result = app.locator("pre:not(:empty)")
    await result.wait_for()
    assert json.loads(await result.text_content())["result"] == "7"
    assert await page.locator("nav").count() == 0
    statuses = await page.evaluate('''async () => {{
        const paths = [
            "/dashboard/ui", "/ui-api/v1/settings/instance",
            "/ui-api/v1/contexts/other/applications", "/api/v1/contexts",
            "/_app/assets/plugin.json",
        ];
        const statuses = await Promise.all(paths.map(async path => (await fetch(path)).status));
        statuses.push((await fetch("/_app/ports/calculator.undeclared", {{
            method: "POST", body: "{{}}",
        }})).status);
        return statuses;
    }}''')
    assert statuses == [404, 404, 404, 404, 404, 404], statuses
    for width in (1440, 390):
        await page.set_viewport_size({{"width": width, "height": 900}})
        await page.screenshot(path=f"agent-app-{{width}}.png")
    await app.locator("#request").fill(json.dumps({{"action": "clear"}}))
    await app.get_by_role("button", name="calculator.history").click()
    await result.wait_for()
    assert json.loads(await result.text_content())["history"] == []
finally:
    await session.close()
report = {{"ui_ports": ui["ports"], "app_link": ui["app_link"]}}
""",
)


class _VerificationAdmissionInference(QueuedInferenceServer):
    """Keep the verifier's existing first program behind actual-target setup."""

    def __init__(self, responses: Sequence[ScriptedTurn]) -> None:
        super().__init__(responses)
        self._responses = deque(responses)
        self.verification_authorized = Event()

    def _select_response(self) -> ScriptedTurn:
        response = self._responses.popleft()
        if (
            response is _VERIFY_PLUGIN_UI_PROGRAM
            and not self.verification_authorized.wait(
                RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
        ):
            raise TimeoutError("The actual verifier binding was not authorized")
        return response


@asynccontextmanager
async def _confirmed_inference(
    store_root: Path, monkeypatch: pytest.MonkeyPatch, responses: Sequence[ScriptedTurn]
) -> AsyncIterator[_VerificationAdmissionInference]:
    inference = _VerificationAdmissionInference(responses)
    with inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        try:
            yield inference
        finally:
            inference.verification_authorized.set()


# The creator acknowledges its verifier once the verifier has returned.
_ACKNOWLEDGE_VERIFICATION_PROGRAM: ScriptedTurn = (
    "The finished verification is acknowledged."
)


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="The checked-in pluginAuthoringFrameFlow.mjs runs through the prepared Node and Playwright installation against the loopback Dashboard; it does not invoke npm or install browsers.",
)
async def _verify_operator_plugin_ui(
    *,
    base_url: str,
    context_id: str,
    inference_id: str,
    application_id: str,
    credential: str,
) -> JsonObject:
    completed = await anyio.run_process(
        [
            node_executable(),
            "apps/dashboard-web/tests/integration/pluginAuthoringFrameFlow.mjs",
            base_url,
            context_id,
            inference_id,
            application_id,
        ],
        env={**subprocess_environment(), "PERDURA_TEST_API_TOKEN": credential},
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            "Operator Plugin UI verification failed: "
            + completed.stderr.decode("utf-8")[-4000:]
        )
    return TypeAdapter(JsonObject).validate_json(completed.stdout)


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="The checked-in appLinkFlow.mjs runs through the prepared Node and Playwright installation against the loopback Dashboard; it does not invoke npm or install browsers.",
)
async def _open_agent_app_link(link: str, *, credential: str) -> JsonObject:
    completed = await anyio.run_process(
        [
            node_executable(),
            "apps/dashboard-web/tests/integration/appLinkFlow.mjs",
            link,
        ],
        env={**subprocess_environment(), "PERDURA_TEST_API_TOKEN": credential},
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            "The Agent's app link did not open the app: "
            + completed.stderr.decode("utf-8")[-4000:]
        )
    return TypeAdapter(JsonObject).validate_json(completed.stdout)


@asynccontextmanager
async def _open_live_app(
    store_root: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[HostServerState, str]]:
    app = create_test_http_app(
        store_root, app_shell_invocation=CalculatorCommandRunner(store_root)
    )

    def configure_dashboard_port(port: int) -> None:
        monkeypatch.setenv(PERDURA_DASHBOARD_PORT_ENV, str(port))

    async with serve_http_app(
        app, before_lifespan=configure_dashboard_port
    ) as base_url:
        async with app.router.lifespan_context(app):
            yield host_server_state(app), base_url


def _run_request(
    task: str, *, permissions: PermissionRulesDraft | None = None
) -> ContextCreateRequest:
    # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
    del permissions
    return ContextCreateRequest(
        instructions=task,
        spec=ContextCreateSpec(
            model_id="fake-model",
            mcp_servers=[],
            sandbox=SandboxMode.FULL_ACCESS,
        ),
    )


async def _start_until_confirmation(
    state: HostServerState,
    client: Client,
    task: str,
    *,
    permissions: PermissionRulesDraft | None = None,
    raw: httpx.AsyncClient | None = None,
) -> tuple[ContextCreated, str, str]:
    started_result = await client.contexts.create(
        _run_request(task, permissions=permissions),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(started_result, Success), started_result
    started = started_result.unwrap()
    if permissions is _AUTHORING_AND_BINDING_PERMISSION:
        if raw is None:
            raise ValueError("Authoring setup requires its operator HTTP client")
        await patch_context_permission_rules(
            raw,
            started.context_id,
            PermissionRulesDraft(
                rules=[
                    *permissions.rules,
                    ObjectPermissionRuleDraft(
                        object=PluginBindingPermissionObject(
                            instance_id=str(LOCAL_INSTANCE_ID),
                            context_id=started.context_id,
                            package_name=_PLUGIN_NAME,
                        ),
                        level=PermissionLevel.READ_WRITE,
                        lifetime=PermissionRuleLifetime.CONTINUING,
                    ),
                ]
            ),
            idempotency_key="authorize-exact-authoring-binding",
        )
        await allow_instance_leavings(
            raw,
            (("plugin-change", _PLUGIN_NAME),),
            idempotency_key="always-allow-calculator-workbench",
        )
    subscription = state.services.runtime.subscribe(
        RuntimeContextId(started.context_id)
    )
    message: ChannelMessageView | None = None
    try:
        with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while message is None:
                messages_result = await client.channels.list_messages(
                    ContextId(started.context_id),
                    ChannelId(started.channel_id),
                    kind="interaction_request",
                )
                assert isinstance(messages_result, Success), messages_result
                messages = messages_result.unwrap().messages
                pending = tuple(
                    item
                    for item in messages
                    if isinstance(item.data, AddressableChannelInteractionRequestData)
                    and item.data.context_id == started.context_id
                    and item.data.request.intent is InteractionIntent.CONFIRMATION
                )
                if len(pending) > 1:
                    raise AssertionError(f"multiple confirmation requests: {pending!r}")
                if pending:
                    message = pending[0]
                else:
                    await subscription.receive()
    finally:
        await subscription.aclose()
    if message is None:
        snapshot = state.services.runtime.resident_state(
            RuntimeContextId(started.context_id)
        )
        raise AssertionError(
            "no plugin confirmation request reached the Context channel; "
            f"{describe_context_progress(snapshot)}"
        )
    data = message.data
    assert isinstance(data, AddressableChannelInteractionRequestData), data
    assert isinstance(data.request, ConfirmationRequest), data.request
    assert data.request.intent is InteractionIntent.CONFIRMATION
    assert data.request.title == "Create calculator-workbench@0.1.0?"
    assert data.request.body == (
        "Plugin proposal\n\n"
        "Package\n"
        "  Name: calculator-workbench\n"
        "  Version: 0.1.0\n"
        "  Draft: me.agentdir/plugins/calculator-workbench\n\n"
        "Scope\n"
        "  Effective for: explicitly requested Context\n\n"
        "Capabilities\n"
        "  Backend ports: calculator.calculate, calculator.history\n"
        "  UI ports: calculator.calculate, calculator.history\n"
        "  UI bridge: perdura.dashboard.bridge.v1\n\n"
        "Behavior\n"
        "  • Evaluate four arithmetic operations.\n"
        "  • Save and display the current Context history.\n"
        "  • Clear the current Context history.\n\n"
        "Execution\n"
        "  Network: none\n"
        "  Steps: create → validate → install → enable → verify"
    )
    return started, message.channel, message.message_id


async def _respond_to_confirmation(
    client: Client,
    started: ContextCreated,
    *,
    channel_id: str,
    request_message_id: str,
    confirmed: bool,
) -> None:
    response = await client.interactions.respond(
        ContextId(started.context_id),
        InteractionReply(
            channel_id=channel_id,
            reply_to_message_id=request_message_id,
            response=ConfirmationResponse(
                intent=InteractionIntent.CONFIRMATION, confirmed=confirmed
            ),
        ),
        idempotency_key=IdempotencyKey(f"plugin-authoring-confirmation:{confirmed}"),
    )
    assert isinstance(response, Success), response


async def _wait_for_settled_run(state: HostServerState, context_id: str) -> RunOutcome:
    settled = await wait_for_context_state(
        state,
        context_id=context_id,
        predicate=lambda snapshot: run_outcome(snapshot).status
        is not RunOutcomeStatus.PENDING,
        what="the Context's latest Run settled",
    )
    return run_outcome(settled)


async def _context_applications(
    raw: httpx.AsyncClient, started: ContextCreated
) -> list[JsonObject]:
    return await _context_applications_for_run(raw, context_id=started.context_id)


async def _context_applications_for_run(
    raw: httpx.AsyncClient, *, context_id: str, inference_id: str | None = None
) -> list[JsonObject]:
    response = await raw.get(
        f"/ui-api/v1/contexts/{context_id}/applications",
        params={} if inference_id is None else {"inference_id": inference_id},
    )
    assert response.status_code == 200, response.text
    return TypeAdapter(list[JsonObject]).validate_python(response.json()["items"])


async def _complete_first_run_setup(raw: httpx.AsyncClient) -> None:
    current = await raw.get("/ui-api/v1/setup/config")
    assert current.status_code == 200, current.text
    models = current.json()["models"]
    assert models is not None
    applied = await raw.post(
        "/ui-api/v1/setup/config",
        json={"models": models},
        headers={"Idempotency-Key": "complete-plugin-authoring-test-setup"},
    )
    assert applied.status_code == 200, applied.text
    completed = await raw.post(
        "/ui-api/v1/setup/complete",
        headers={"Idempotency-Key": "complete-plugin-authoring-test-probe"},
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["completed"] is True
    status = await raw.get("/ui-api/v1/setup/status")
    assert status.status_code == 200, status.text
    assert status.json() == {"phase": "complete"}


@pytest.mark.anyio
async def test_confirmed_authoring_verifies_real_dashboard_frame_and_plugin_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with _confirmed_inference(
        store_root,
        monkeypatch,
        (
            "Setup verification succeeded.",
            # Extra first turn: Glance may consume it when inventory makes the
            # opening window non-empty; otherwise it is a no-op Agent Step
            # before confirmation. Must be a fenced program so execute_python
            # still has a body if this turn is the Agent's.
            execute_python_turn("Noticing the Context has started.", """pass"""),
            _REQUEST_CONFIRMATION_PROGRAM,
            _scaffold_and_observe_program(),
            _apply_and_verify_program(),
            _VERIFY_PLUGIN_UI_PROGRAM,
            execute_python_turn(
                "Return the UI report after its browser completion notices.",
                written_report_return(return_value=True),
            ),
            _ACKNOWLEDGE_VERIFICATION_PROGRAM,
        ),
    ) as inference:
        async with _open_live_app(store_root, monkeypatch) as (state, base_url):
            async with (
                Client.connect(base_url, token=state.api_token.read()) as client,
                served_app_client(
                    base_url, token=InstanceApiToken(store_root).read()
                ) as raw,
            ):
                await _complete_first_run_setup(raw)
                (
                    started,
                    channel_id,
                    request_message_id,
                ) = await _start_until_confirmation(
                    state,
                    client,
                    "author and verify the confirmed calculator workbench",
                    permissions=_AUTHORING_AND_BINDING_PERMISSION,
                    raw=raw,
                )
                assert _recorded_plugin_operations(state, started) == frozenset()

                await _respond_to_confirmation(
                    client,
                    started,
                    channel_id=channel_id,
                    request_message_id=request_message_id,
                    confirmed=True,
                )
                # The operator supplied explicit Catalog and exact Context
                # binding rules. Confirmation states product intent; the real
                # authoring effects still use those current canonical rules.
                run = await _wait_for_settled_run(state, started.context_id)

                assert run.status is RunOutcomeStatus.RETURNED, run.error
                authoring_state = state.services.runtime.resident_state(
                    RuntimeContextId(started.context_id)
                )
                authoring_facts = inference_read_facts(authoring_state)
                report = await read_written_json_object(
                    store_root,
                    RuntimeContextId(started.context_id),
                    context="confirmed plugin authoring report",
                )
                assert report["status"] == PluginAdmissionStatus.INSTALLED.value
                assert report["binding_context_id"] == started.context_id
                assert report["name"] == _PLUGIN_NAME
                assert report["version"] == _PLUGIN_VERSION
                verification_context_id = report["verification_context_id"]
                assert isinstance(verification_context_id, str)
                assert verification_context_id != started.context_id
                await patch_context_permission_rules(
                    raw,
                    verification_context_id,
                    PermissionRulesDraft(
                        rules=[
                            *_AUTHORING_AND_BINDING_PERMISSION.rules,
                            ObjectPermissionRuleDraft(
                                object=PluginBindingPermissionObject(
                                    instance_id=str(LOCAL_INSTANCE_ID),
                                    context_id=verification_context_id,
                                    package_name=_PLUGIN_NAME,
                                ),
                                level=PermissionLevel.READ_WRITE,
                                lifetime=PermissionRuleLifetime.CONTINUING,
                            ),
                        ]
                    ),
                    idempotency_key="authorize-exact-verifier-binding",
                )
                inference.verification_authorized.set()
                assert _recorded_plugin_operations(state, started) == frozenset(
                    {
                        PluginOperation.NEW,
                        PluginOperation.PREPARE_INSTALL,
                        PluginOperation.INSTALL,
                    }
                )
                await _wait_for_settled_run(state, verification_context_id)
                # An Inference can end while its code still runs; the
                # verification is over once the verifier's code stops too.
                verification_state = await wait_for_context_state(
                    state,
                    context_id=verification_context_id,
                    predicate=lambda current: not current.code_runs.running,
                    what="the verifier's code to stop",
                )
                verification_run = run_outcome(verification_state)
                assert verification_state.record.parent_context_id == started.context_id
                verification_inference = inference_read_facts(verification_state)[-1]
                verification_admission = (
                    verification_state.code_runs.inference_for_public_id(
                        verification_inference.inference_id
                    )
                )
                assert verification_admission is not None
                child_code_trace = tuple(
                    {
                        "outcome": item.outcome.value,
                        "value": item.value_excerpt,
                        "traceback": item.traceback,
                    }
                    for item in verification_state.code_runs.settled
                )
                assert verification_run.status is RunOutcomeStatus.RETURNED, (
                    f"inference_phase={verification_inference.phase.value} "
                    f"inference_error={verification_inference.error!r} "
                    f"code={child_code_trace!r}; "
                    f"{verification_run.error}; "
                    f"{describe_context_progress(verification_state)}"
                )
                assert verification_run.output is True, child_code_trace
                goal_execution_index = len(authoring_facts) - 1
                # Creating an Agent delegates nothing: its return spends no
                # turn of its creator, which the operator asks next.
                creator = state.services.runtime.resident_state(
                    RuntimeContextId(started.context_id)
                )
                assert len(inference_read_facts(creator)) == goal_execution_index + 1
                asked = await client.channels.send_message(
                    ContextId(started.context_id),
                    ChannelId(channel_id),
                    MessageRequest(message="Acknowledge the verification."),
                    idempotency_key=IdempotencyKey("read-the-verification-result"),
                )
                assert isinstance(asked, Success), asked
                creator_after_verification = await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda snapshot: any(
                        execution.phase in SETTLED_RUN_PHASES
                        for execution in inference_read_facts(snapshot)[
                            goal_execution_index + 1 :
                        ]
                    ),
                    what="creator to acknowledge the finished verification",
                )
                creator_facts = inference_read_facts(creator_after_verification)
                verification_read = creator_facts[goal_execution_index + 1]
                assert verification_read.phase is RunPhase.SUCCEEDED, (
                    verification_read.error,
                    describe_context_progress(creator_after_verification),
                )
                assert (
                    run_outcome(creator_after_verification).status
                    is RunOutcomeStatus.RETURNED
                )
                assert creator_facts[0] == authoring_facts[0]
                inherited_plugin = next(
                    item
                    for item in verification_state.inference_configuration(
                        verification_admission.configuration_ref.sha256
                    ).plugins
                    if str(item.name) == _PLUGIN_NAME
                )
                assert inherited_plugin.origin.context_id == started.context_id
                assert inherited_plugin.binding is not None
                assert inherited_plugin.binding.version == _PLUGIN_VERSION
                verification_report = await read_written_json_object(
                    store_root,
                    RuntimeContextId(verification_context_id),
                    context="Plugin UI verification report",
                )
                app_link = verification_report.pop("app_link")
                assert verification_report == {
                    "ui_ports": [_CALCULATE_PORT, _HISTORY_PORT],
                }
                assert isinstance(app_link, str)
                assert urlsplit(app_link).netloc == urlsplit(base_url).netloc
                assert "/bridge/" not in app_link
                landed = await _open_agent_app_link(
                    app_link, credential=InstanceApiToken(store_root).read()
                )
                assert landed == {
                    "center": "app",
                    "context": started.context_id,
                    "item": {
                        "kind": "application",
                        "applicationId": f"context:{started.context_id}:plugin:{_PLUGIN_NAME}",
                    },
                    "frames": 1,
                }
                # The verifier inherited the app and is reclaimed once it settles;
                # a closed Context runs no App command. The creator owns the app
                # and stays open, so its page is the one the operator uses.
                app_context_id = started.context_id
                app_inference_id = str(creator_facts[-1].inference_id)
                applications = await _context_applications_for_run(
                    raw,
                    context_id=app_context_id,
                    inference_id=app_inference_id,
                )
                descriptor = next(
                    item
                    for item in applications
                    if item["plugin_name"] == _PLUGIN_NAME
                    and item["plugin_version"] == _PLUGIN_VERSION
                )
                bridge = descriptor["bridge"]
                assert isinstance(bridge, dict)
                assert (
                    descriptor["context_id"],
                    descriptor["inference_id"],
                    descriptor["plugin_name"],
                    descriptor["plugin_version"],
                ) == (
                    app_context_id,
                    app_inference_id,
                    _PLUGIN_NAME,
                    _PLUGIN_VERSION,
                )
                assert descriptor["unavailable_reason"] is None
                application_id = descriptor["id"]
                assert isinstance(application_id, str)
                async with httpx.AsyncClient(
                    base_url=base_url, trust_env=False
                ) as outsider:
                    for path in (
                        "/_app/descriptor",
                        "/_app/assets/dashboard/index.html",
                    ):
                        unauthenticated = await outsider.get(
                            path, headers={"Host": "plugin-ui.perdura.invalid"}
                        )
                        assert unauthenticated.status_code >= 400
                    unauthenticated = await outsider.get("/ui-api/v1/settings/instance")
                    assert unauthenticated.status_code == 401
                ui_report = await _verify_operator_plugin_ui(
                    base_url=base_url,
                    context_id=app_context_id,
                    inference_id=app_inference_id,
                    application_id=application_id,
                    credential=InstanceApiToken(store_root).read(),
                )
                assert ui_report == {
                    "verified_result": "7",
                    "verified_history": '[{"expression":"1 + 2 * 3","result":"7"}]',
                    "cleared_history": "[]",
                }
                src = descriptor["src"]
                assert isinstance(src, str)
                asset_url = urlsplit(src)
                asset_prefix = (
                    f"/bridge/v1/contexts/{bridge['token']}/"
                    f"{app_context_id}/plugins/{_PLUGIN_NAME}/"
                )
                assert asset_url.path == f"{asset_prefix}dashboard/index.html"
                declared = await raw.get(src)
                assert declared.status_code == 200, declared.text
                assert declared.headers["content-type"].startswith("text/html")
                undeclared_url = urlunsplit(
                    (
                        asset_url.scheme,
                        asset_url.netloc,
                        f"{asset_prefix}plugin.json",
                        asset_url.query,
                        asset_url.fragment,
                    )
                )
                undeclared = await raw.get(undeclared_url)
                assert undeclared.status_code in {403, 404}, undeclared.text
                private_manifest = _MANIFEST.strip()
                assert private_manifest not in undeclared.text
                assert undeclared.json()["detail"]["code"] == "not_found"
                assert bridge.get("ports") == [
                    _CALCULATE_PORT,
                    _HISTORY_PORT,
                ]

                # The reclaimed verifier lists the inherited app as unavailable,
                # with the refusal its port call meets.
                await wait_for_context_state(
                    state,
                    context_id=verification_context_id,
                    predicate=lambda current: current.record.lifecycle
                    is ContextLifecycle.CLOSED,
                    what="the settled verifier to be reclaimed",
                )
                closed = next(
                    item
                    for item in await _context_applications_for_run(
                        raw, context_id=verification_context_id
                    )
                    if item["plugin_name"] == _PLUGIN_NAME
                )
                assert closed["unavailable_reason"] == (
                    f"context_not_open: Context {verification_context_id} is closed"
                ), closed
                closed_bridge = closed["bridge"]
                assert isinstance(closed_bridge, dict)
                refused = await raw.post(
                    f"/bridge/v1/plugin-ports/{closed_bridge['token']}/{_CALCULATE_PORT}",
                    json={"expression": "1 + 1"},
                )
                assert refused.status_code == 403, refused.text


async def _refused_and_cancelled(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    """One Host refuses one proposal, then cancels a second Context."""
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            _REQUEST_CONFIRMATION_PROGRAM,
            _authoring_program(),
            execute_python_turn(
                "Return the proposal decision after its Work notice.",
                written_report_return("authoring_report", return_value=True),
            ),
            _REQUEST_CONFIRMATION_PROGRAM,
            # Served at once; it awaits the answer when the Context is cancelled.
            _authoring_program(),
        ),
    ):
        async with _open_live_app(store_root, monkeypatch) as (state, base_url):
            async with (
                Client.connect(base_url, token=state.api_token.read()) as client,
                served_app_client(
                    base_url, token=InstanceApiToken(store_root).read()
                ) as raw,
            ):
                (
                    refused,
                    channel_id,
                    request_message_id,
                ) = await _start_until_confirmation(
                    state,
                    client,
                    "refuse the calculator workbench proposal",
                    permissions=_CONFIRMATION_WAIT_PERMISSION,
                )
                await _respond_to_confirmation(
                    client,
                    refused,
                    channel_id=channel_id,
                    request_message_id=request_message_id,
                    confirmed=False,
                )
                refused_run = await _wait_for_settled_run(state, refused.context_id)
                observation: JsonObject = {
                    "refused": {
                        **await _no_plugin_operation(state, raw, refused),
                        "outcome": refused_run.status.value,
                        "error": None
                        if refused_run.error is None
                        else repr(refused_run.error),
                        "report": await read_written_json_object(
                            store_root,
                            RuntimeContextId(refused.context_id),
                            context="refused plugin authoring report",
                        )
                        if refused_run.status is RunOutcomeStatus.RETURNED
                        else None,
                    }
                }

                cancelled, _channel_id, _message_id = await _start_until_confirmation(
                    state,
                    client,
                    "cancel the calculator workbench proposal",
                    permissions=_CONFIRMATION_WAIT_PERMISSION,
                )
                # Cancel while the next code awaits the answer.
                parked = await wait_for_context_state(
                    state,
                    context_id=cancelled.context_id,
                    predicate=lambda current: bool(current.code_runs.settled)
                    and bool(current.code_runs.running),
                    what="the authoring code to await the confirmation",
                )
                cancellation = await client.contexts.cancel(
                    ContextId(cancelled.context_id),
                    PublicContextControlRequest(
                        expected_revision=parked.record.control_revision
                    ),
                    idempotency_key=IdempotencyKey("cancel-calculator-workbench"),
                )
                assert isinstance(cancellation, Success), cancellation
                controlled = cancellation.unwrap()
                assert controlled.control_revision == parked.record.control_revision + 1
                # Native cancellation ends the waiting Inference and stops the
                # code that awaited the confirmation; nothing new is admitted.
                snapshot = await wait_for_context_state(
                    state,
                    context_id=cancelled.context_id,
                    predicate=lambda current: not current.code_runs.running
                    and all(
                        fact.phase in SETTLED_RUN_PHASES
                        for fact in inference_read_facts(current)
                    ),
                    what="the cancelled Context's code and Inference to stop",
                )
                assert [
                    fact.inference_id for fact in inference_read_facts(snapshot)
                ] == [fact.inference_id for fact in inference_read_facts(parked)]
                assert snapshot.record.control_action is not None
                assert snapshot.record.control_action.value == "cancel"
                assert snapshot.record.control_revision == controlled.control_revision
                observation["cancelled"] = {
                    **await _no_plugin_operation(state, raw, cancelled),
                    "outcome": run_outcome(snapshot).status.value,
                    "control_action": snapshot.record.control_action.value,
                    "code_outcomes": [
                        item.outcome.value for item in snapshot.code_runs.settled
                    ],
                    "code_details": [
                        item.detail or (item.traceback or "")
                        for item in snapshot.code_runs.settled
                    ],
                }
    return observation


async def _no_plugin_operation(
    state: HostServerState, raw: httpx.AsyncClient, started: ContextCreated
) -> JsonObject:
    applications = await _context_applications(raw, started)
    return validate_json_object_projection(
        {
            "plugin_operations": sorted(
                operation.value
                for operation in _recorded_plugin_operations(state, started)
            ),
            "plugin_applications": [
                item for item in applications if item["plugin_name"] == _PLUGIN_NAME
            ],
        },
        location="unconfirmed Plugin operation observation",
    )


async def _unconfirmed(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, run: str
) -> JsonObject:
    observation = await observed_once(
        module_temp_root,
        _UNCONFIRMED_KEY,
        lambda attempt_root: _refused_and_cancelled(attempt_root, monkeypatch),
    )
    read = observation[run]
    assert isinstance(read, dict), run
    return read


@pytest.mark.anyio
@pytest.mark.xdist_group(_UNCONFIRMED_KEY)
async def test_refused_confirmation_leaves_no_plugin_operation(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await _unconfirmed(module_temp_root, monkeypatch, "refused")

    assert run["plugin_operations"] == []
    assert run["plugin_applications"] == []
    assert run["outcome"] == RunOutcomeStatus.RETURNED.value, run["error"]
    assert run["report"] == {"status": "not_confirmed"}


@pytest.mark.anyio
@pytest.mark.xdist_group(_UNCONFIRMED_KEY)
async def test_cancelled_confirmation_leaves_no_plugin_operation(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await _unconfirmed(module_temp_root, monkeypatch, "cancelled")

    assert run["plugin_operations"] == []
    assert run["plugin_applications"] == []
    assert run["outcome"] == RunOutcomeStatus.CANCELLED.value
    assert run["control_action"] == "cancel"
    assert run["code_outcomes"] == [
        CodeRunOutcome.SUCCEEDED.value,
        CodeRunOutcome.CANCELLED.value,
    ], run["code_details"]


pytestmark = pytest.mark.contract_family("runtime.plugins")
