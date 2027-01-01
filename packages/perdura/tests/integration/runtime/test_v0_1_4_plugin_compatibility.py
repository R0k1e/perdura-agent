"""Immutable v0.1.4 plugin fixtures load and work in a real Host."""

from __future__ import annotations

import json
from contextlib import ExitStack
from pathlib import Path
from typing import Protocol, runtime_checkable

import anyio
import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import converse, first_turn_ends
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.http_sdk_lane_app import open_lane_host
from helpers.instance_cache import plugin_package_root_store_for_tests
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    input_text,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.served_http_app import serve_http_app, served_app_client
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.context import PluginRuntimeContext as RuntimeCapabilities
from perdura.abi.plugin.gateway import (
    IMCapability,
    IMMediaKind,
    IMSendRequest,
    IMSendStatus,
    IngressQueuesConfig,
)
from perdura.abi.plugin.gateway_catalog import (
    build_startup_im_adapter,
    get_im_setup_contract,
)
from perdura.abi.plugin.hooks import HookPhase, ToolPreUseHookInput
from perdura.abi.plugin.host_ports import (
    PluginKernelOpRegistrar,
)
from perdura.abi.plugin.memory_records import MemoryContextSnapshot
from perdura.abi.plugin.ownership import (
    INSTANCE_CONFIGURATION_CHAIN,
    OwnerScopeKind,
    PluginContributionOwner,
    PluginInstanceKey,
)
from perdura.abi.plugin.port import PluginPortBinding, PluginPortContext
from perdura.abi.plugin.provider import (
    LLMMessage,
    ProviderAccountUsageRequest,
    ProviderInferenceConfig,
)
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.host_services import SetupPluginSecretService
from perdura.app.plugin_host.implementation import PluginImplementations
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.runtime_context import PluginRuntimeContext
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.infra.plugin.manager import load_package
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.plugin.package_archive import (
    build_canonical_source_members,
    build_canonical_source_package,
)
from perdura.kernel.agent.plugin_driver_registry import StartedRuntime
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    PluginName,
    PluginVersion,
    RunId,
    StepId,
)
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)


@runtime_checkable
class _V014MemoryRuntime(Protocol):
    def bind_runtime(
        self, *, root: Path, context_id: ContextId
    ) -> _V014MemoryRuntime: ...
    async def initialize(self) -> None: ...
    async def build_context_snapshot(self) -> MemoryContextSnapshot: ...
    async def shutdown(self) -> None: ...


@runtime_checkable
class _V014MemoryFactory(Protocol):
    def __call__(self, ctx: RuntimeCapabilities) -> _V014MemoryRuntime: ...


pytestmark = pytest.mark.anyio

_V014_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "v0_1_4_plugins"


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    return home


async def _payloads_of_a_run_with(
    package: str,
    program: object,
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    child_turns: tuple[str, ...] = (),
) -> list[dict]:
    """What a Context with one v0.1.4 package sends once *program* succeeded."""

    async with (
        scripted_inference(
            store_root, monkeypatch, ("Ready.", program, "Done.", *child_turns)
        ) as inference,
        open_lane_host(store_root) as host,
    ):
        created = (
            await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Work with a v0.1.4 package.",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=[],
                        plugins=[_V014_FIXTURES / package],
                    ),
                ),
                idempotency_key=IdempotencyKey(f"v014-{package}"),
            )
        ).unwrap()
        await first_turn_ends(host, str(created.context_id))
        await converse(host, str(created.context_id), "Run the program.")
        state = await view_context(
            host_server_state(host.app).services.runtime, created.context_id
        )
        (ended,) = state.code_run_ends
        assert ended.outcome.value == "succeeded", ended.traceback
        (told,) = (
            json.loads(message["content"])
            for payload in inference.received_payloads
            for message in payload["messages"]
            if message["role"] == "tool"
        )
        assert told["outcome"] == "succeeded", told
    return inference.received_payloads


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Calls immutable v0.1.4 skill and extended ABI fixture tools in the sandbox.",
)
def _exercise_v014_sandbox_plugins():
    return execute_python_turn(
        "Exercise v0.1.4 skill and extended ABI plugins.",
        """skills = await skill.list()
assert any(item["name"] == "example-skill" for item in skills), skills
activated = await skill.activate("example-skill")
assert activated["name"] == "example-skill" and activated["state"] == "active", activated
summary = await v014_extended_probe()
assert summary["events"]["action_kinds"] == ["msg", "spawn", "code", "msg"], summary
assert summary["events"]["hold_reason"] == "consecutive_failures", summary
assert summary["events"]["firing_ordinal"] == 1, summary
assert summary["setup_contract"]["platform"] == "v014_im", summary
assert summary["setup_contract"]["parsed_platform"] == "v014_im", summary
assert summary["setup_contract"]["capabilities"] == [
    "inbound_events",
    "outbound_send",
], summary
assert summary["setup_contract"]["supported_media"] == ["image", "file"], summary
assert summary["setup_contract"]["instructions"] == ["Scan the QR code."], summary
assert summary["setup_contract"]["agent_guidance"] == ["Wait for ready state."], summary
assert summary["setup_contract"]["credential_sources"] == 1, summary
assert summary["setup_contract"]["runtime_checks"] == 1, summary
assert summary["setup_contract"]["qr_ready_state"] == "ready", summary
assert summary["setup_contract"]["post_connect"] == 1, summary
assert summary["permissions"] == {
    "deferred_is_cancelled": True,
    "requestable_count": 1,
    "alternatives_count": 1,
    "approval_call_prefix": True,
}, summary
assert summary["tool_result"] == {
    "repeats_plain_value": False,
    "has_presentation": True,
    "has_visibility": True,
    "guide_contributor_id": "permission-denial-next-call",
    "guide_name": "v014-extended-abi",
    "permission_denial_id": "permission-denial-next-call",
    "denial_guides_count": 1,
}, summary
assert summary["misc"] == {
    "is_dashboard_endpoint": True,
    "shell_owner_run_id": "run-1",
    "truncated_guide_count": 1,
    "settled_message_name": "plugin.im.setup_session_settled",
    "settled_status": "ready",
    "binding_run_id": None,
    "context_run_id": None,
    "registrar_proto_checked": True,
}, summary""",
    )


async def test_v0_1_4_tool_config_skill_filesystem_and_extended_abi_in_real_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_home(tmp_path, monkeypatch)
    store_root = tmp_path / "instance"
    async with (
        scripted_inference(
            store_root,
            monkeypatch,
            ("Ready.", _exercise_v014_sandbox_plugins(), "Done."),
        ) as inference,
        open_lane_host(store_root) as host,
    ):
        created = (
            await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Exercise v0.1.4 plugin fixtures.",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=[],
                        plugins=[
                            _V014_FIXTURES / "example_skill",
                            _V014_FIXTURES / "example_filesystem_plane",
                            _V014_FIXTURES / "example_hook",
                            _V014_FIXTURES / "v014_extended_abi",
                        ],
                    ),
                ),
                idempotency_key=IdempotencyKey("v014-sandbox-plugins"),
            )
        ).unwrap()
        await first_turn_ends(host, str(created.context_id))
        await converse(host, str(created.context_id), "Run v0.1.4 probes.")
    told = json.loads(inference.received_payloads[2]["messages"][-1]["content"])
    assert told["outcome"] == "succeeded", told


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Starts the jobs of v0.1.4 fixtures, which only wait and return a word.",
)
def _reads_the_result_of_a_v014_job(start: str, read: str, *, wrapped: bool):
    return execute_python_turn(
        "Start a job of the v0.1.4 package and read what it returns.",
        f"""for name, seconds in {{"short": 0.0, "long": 1.0}}.items():
    job = await {start}(name, seconds)
    result = f"result-of-{{name}}"
    expected = {{"report": result}} if {wrapped} else result
    for _ in range(2):
        assert await job{read} == expected, job""",
    )


@pytest.mark.parametrize(
    ("package", "start", "read", "wrapped"),
    (
        ("released_jobs", "job_start", "", False),
        ("released_plain_reader", "report_start", ".get()", True),
        ("released_readers", "digest_start", ".get()", True),
    ),
)
async def test_an_awaited_v014_tool_gives_a_handle_its_own_reader_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    package: str,
    start: str,
    read: str,
    wrapped: bool,
) -> None:
    _isolate_home(tmp_path, monkeypatch)
    await _payloads_of_a_run_with(
        package,
        _reads_the_result_of_a_v014_job(start, read, wrapped=wrapped),
        tmp_path / "instance",
        monkeypatch,
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Runs echo in the sandbox, and calls that a v0.1.4 hook refuses.",
)
def _calls_a_v014_package_gates():
    return execute_python_turn(
        "Make the calls the v0.1.4 hooks select.",
        """async def refusal(call):
    try:
        await call
    except Exception as error:
        return str(error)
    return None
allowed = await shell.spawn(["echo", "hello"])
assert allowed["stdout"].strip() == "hello", allowed
session = await shell.new_session()
for name, call in {
    "shell.session.spawn": shell.spawn(["echo", "only-the-gate"]),
    "user_channel.send": me.dashboard.send("only-the-gate"),
    "agents.create": agents.create("only-the-gate"),
}.items():
    assert f"held-by-the-gate {name}" in str(await refusal(call)), name
held = await refusal(session.spawn(["echo", "only-the-gate"]))
assert "held-by-the-gate shell.session.spawn" in str(held), held
await me.dashboard.send("hello person")
child = await agents.create("Take a task.")
sent = await refusal(child.send("only-the-gate"))
assert "held-by-the-gate agents.send" in str(sent), sent
delegated = await refusal(child.delegate("only-the-gate"))
assert "closed-channel agents.delegate" in str(delegated), delegated
report = await watch_report()
assert all(
    item["has_run"] and item["has_step"] and item["step_seq_is_int"]
    for item in report
), report
told = [(item["phase"], item["tool"], item.get("args")) for item in report]
spawn = ["command", "env", "input", "session_id", "timeout", "workdir"]
send = ["alert", "channel_id", "files", "reply_to_message_id", "text"]
assert told[0] == ("tool.pre_use", "shell.session.spawn", spawn), told
assert ("tool.post_use", "shell.invocation.get", None) in told, told
assert ("tool.pre_use", "user_channel.send", send) in told, told
assert not {"shell.spawn", "channel.send"} & {item[1] for item in told}, told""",
    )


async def test_a_v0_1_4_hook_acts_on_the_calls_that_do_the_work_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_home(tmp_path, monkeypatch)
    await _payloads_of_a_run_with(
        "hooks_by_tool_name",
        _calls_a_v014_package_gates(),
        tmp_path / "instance",
        monkeypatch,
        child_turns=("Ready for a task.",),
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Reads one file it wrote through the operations of a v0.1.4 fixture.",
)
def _reads_through_a_v014_operation():
    return execute_python_turn(
        "Ask the v0.1.4 package what its call was given.",
        """from pathlib import Path
Path("ledger.txt").write_text("first line\\nsecond line\\n")
assert await ledger_read(str(Path("ledger.txt").resolve())) == "first line"
assert await ledger_inputs() == {"inputs": 0}
assert (await ledger_roots())["roots"] > 0
profile = await ledger_profile()
assert profile["workdir_is_writable"] is True, profile
entry = await ledger_entry()
assert await ledger_entry() == entry
assert "None" not in str(entry), entry""",
    )


async def test_a_v0_1_4_operation_reads_files_and_facts_through_its_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_home(tmp_path, monkeypatch)
    await _payloads_of_a_run_with(
        "released_ledger",
        _reads_through_a_v014_operation(),
        tmp_path / "instance",
        monkeypatch,
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Calls the Tools of a v0.1.4 fixture, which touch only their own process.",
)
def _uses_the_sandbox_through_a_v014_tool():
    return execute_python_turn(
        "Use what the v0.1.4 Tools read from their sandbox.",
        """import asyncio
assert await notebook_mode() == "agent_step"
value = {"a": [1, 2], "b": {3}}
assert await notebook_copy(value) == value
session = await shell.new_session()
assert await notebook_same_handle(session) == {
    "type": type(session).__name__, "same": True
}
assert await notebook_work("w_none") is True
sent = await me.dashboard.send("an answer to look up")
assert await asyncio.gather(
    notebook_message(sent.message_id), notebook_message("m_none")
) == ["an answer to look up", "no such message"]""",
    )


async def test_a_v0_1_4_tool_uses_its_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_home(tmp_path, monkeypatch)
    await _payloads_of_a_run_with(
        "released_notebook",
        _uses_the_sandbox_through_a_v014_tool(),
        tmp_path / "instance",
        monkeypatch,
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY, reason="Creates one WorkItem and opens one shell session."
)
def _makes_work_and_a_handle():
    return execute_python_turn(
        "Have work and a Handle.",
        """await work.create("keep the harbour log", done_when=["the log is kept"])
session = await shell.new_session()
await me.dashboard.send("begun")""",
    )


async def test_a_v0_1_4_guide_reads_the_work_and_the_handles_of_its_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_home(tmp_path, monkeypatch)
    store_root = tmp_path / "instance"
    async with (
        scripted_inference(
            store_root,
            monkeypatch,
            ("Ready.", _makes_work_and_a_handle(), "Done.", "Read."),
        ) as inference,
        open_lane_host(store_root) as host,
    ):
        inference.note_alone("work.idle_reminded")
        created = (
            await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Work under the guide of a v0.1.4 package.",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=[],
                        plugins=[_V014_FIXTURES / "released_guides"],
                    ),
                ),
                idempotency_key=IdempotencyKey("v014-released-guides"),
            )
        ).unwrap()
        await first_turn_ends(host, str(created.context_id))
        await converse(host, str(created.context_id), "Begin the work.")
        await converse(host, str(created.context_id), "Go on.")
    (read,) = (
        json.dumps(payload["messages"][-1])
        for payload in inference.received_payloads
        if "Go on." in input_text(payload)
    )
    assert "GUIDE communication.message_posted" in read, read
    assert "work_item_goals=1" in read, read
    assert "handle_names=" in read, read


async def test_v0_1_4_gateway_provider_memory_hook_api_ui_and_scaffold_in_real_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_home(tmp_path, monkeypatch)
    store_root = tmp_path / "instance"
    app = create_test_http_app(store_root)
    fixture_names = (
        "example_api",
        "example_config",
        "example_filesystem_plane",
        "example_gateway",
        "example_hook",
        "example_memory",
        "example_provider",
        "example_skill",
        "example_tool",
        "example_ui",
        "scaffold_list_app",
        "v014_extended_abi",
    )

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS * 2):
        async with serve_http_app(app) as base_url, app.router.lifespan_context(app):
            async with served_app_client(base_url, token=http_app_token(app)) as client:
                # 1. Admit every v0.1.4 fixture through the real Host HTTP API.
                admitted_names: dict[str, str] = {}
                for folder in fixture_names:
                    folder_root = _V014_FIXTURES / folder
                    if folder == "example_ui":
                        # Static UI archives carry manifest + dashboard/** (also required in v0.1.4).
                        members = {
                            p.relative_to(folder_root).as_posix(): p.read_bytes()
                            for p in sorted(folder_root.rglob("*"))
                            if p.is_file() and p.name != "README.md"
                        }
                        pkg = build_canonical_source_members(folder_root, members)
                    else:
                        pkg = build_canonical_source_package(folder_root)
                    response = await client.post(
                        "/ui-api/v1/plugins/package",
                        files={
                            "file": (f"{folder}.zip", pkg.content, "application/zip")
                        },
                        headers={"Idempotency-Key": f"admit-{folder}"},
                    )
                    assert response.is_success, f"{folder}: {response.text}"
                    admitted_names[folder] = str(pkg.manifest.name)
                    if folder == "example_hook":
                        # v0.1.4 had no Tool of this name either and said nothing.
                        (warning,) = response.json()["warnings"]
                        assert "shell.run" in warning

                # 2. Activate instance-scoped plugins and inspect exposed Host surfaces.
                # Note: example_memory is admitted above and exercised in its own
                # PluginRegistry below because an Instance holds one memory surface
                # at a time (builtin llm-wiki is already active on this Host).
                for folder in (
                    "example_api",
                    "example_config",
                    "example_filesystem_plane",
                    "example_gateway",
                    "example_hook",
                    "example_provider",
                    "example_skill",
                    "example_tool",
                    "example_ui",
                    "v014_extended_abi",
                ):
                    name = admitted_names[folder]
                    activated = await client.post(
                        f"/ui-api/v1/plugins/{name}/0.1.0/activate",
                        params={"scope": "instance"},
                        headers={"Idempotency-Key": f"activate-{folder}"},
                    )
                    assert activated.status_code == 200, f"{folder}: {activated.text}"
                    assert activated.json()["status"] == "active"

                # 3. Verify declared plugin details via real Host HTTP routes.
                api_detail = await client.get(
                    "/ui-api/v1/plugins/example-api/0.1.0/detail"
                )
                assert api_detail.status_code == 200, api_detail.text
                assert api_detail.json()["name"] == "example-api"

                hook_detail = await client.get(
                    "/ui-api/v1/plugins/example-hook/0.1.0/detail"
                )
                assert hook_detail.status_code == 200, hook_detail.text
                (warning,) = hook_detail.json()["warnings"]
                assert "shell.run" in warning

                ext_detail = await client.get(
                    "/ui-api/v1/plugins/v014-extended-abi/0.1.0/detail"
                )
                assert ext_detail.status_code == 200, ext_detail.text
                assert ext_detail.json()["name"] == "v014-extended-abi"

                # 4. Bind v0.1.4 example-ui and scaffold-list-app to a workspace,
                # fetch the served UI asset, and invoke scaffold command ports.
                workspace = (
                    await client.post(
                        "/ui-api/v1/contexts",
                        json={"name": "v0.1.4 scaffold"},
                        headers={"Idempotency-Key": "create-v014-scaffold-workspace"},
                    )
                ).json()["context_id"]
                before = (
                    await client.get(f"/ui-api/v1/contexts/{workspace}/plugins")
                ).json()
                bound_ui = await client.patch(
                    f"/ui-api/v1/contexts/{workspace}/plugins/example-ui/binding",
                    headers={"Idempotency-Key": "bind-v014-example-ui"},
                    json={
                        "decision": "bind",
                        "version": "0.1.0",
                        "expected_revision": before["revision"],
                    },
                )
                assert bound_ui.is_success, bound_ui.text
                bound = await client.patch(
                    f"/ui-api/v1/contexts/{workspace}/plugins/scaffold-list-app/binding",
                    headers={"Idempotency-Key": "bind-v014-scaffold"},
                    json={
                        "decision": "bind",
                        "version": "0.1.0",
                        "expected_revision": bound_ui.json()["revision"],
                    },
                )
                assert bound.is_success, bound.text
                apps = (
                    await client.get(f"/ui-api/v1/contexts/{workspace}/applications")
                ).json()["items"]
                example_ui_app = next(
                    item for item in apps if item["plugin_name"] == "example-ui"
                )
                ui_asset = await client.get(example_ui_app["src"])
                assert ui_asset.status_code == 200, ui_asset.text
                assert "<html" in ui_asset.text.lower()
                scaffold_app = next(
                    item for item in apps if item["plugin_name"] == "scaffold-list-app"
                )
                assert set(scaffold_app["bridge"]["ports"]) == {
                    "scaffold-list-app.status",
                    "scaffold-list-app.refresh",
                }
                token = scaffold_app["bridge"]["token"]
                status_resp = await client.post(
                    f"/bridge/v1/plugin-ports/{token}/scaffold-list-app.status",
                    json={},
                )
                assert status_resp.status_code == 200, status_resp.text
                assert len(status_resp.json()["items"]) == 2
                refresh_resp = await client.post(
                    f"/bridge/v1/plugin-ports/{token}/scaffold-list-app.refresh",
                    json={},
                )
                assert refresh_resp.status_code == 200, refresh_resp.text
                assert refresh_resp.json()["updated_at"] is not None

    # 5. Exercise gateway, provider, memory, hook, tool/config driver, and port
    # surfaces loaded via the production plugin loader from the immutable v0.1.4 packages.
    class _EmptySecrets:
        def resolve_secret_value(self, name: str | None) -> str | None:
            del name
            return None

        def secret_configured(self, name: str) -> bool:
            del name
            return False

        def read_secret_bindings(self) -> dict[str, SecretBindingMetadata]:
            return {}

    class _RecordedDrivers:
        def __init__(self) -> None:
            self.registrars: dict[str, PluginKernelOpRegistrar] = {}

        def track_runtime(self, runtime: StartedRuntime, *, owner: str) -> None:
            del runtime, owner

        def install_execution_registrar(
            self,
            registrar: PluginKernelOpRegistrar,
            *,
            owner: str,
            scope: PluginContributionOwner,
            module: str | None = None,
        ) -> None:
            del scope, module
            self.registrars[owner] = registrar

        def release_owner(self, owner: str) -> None:
            self.registrars.pop(owner, None)

    registry = PluginRegistry()
    drivers = _RecordedDrivers()
    host_context = PluginContext(
        plugin_name="host",
        registry=registry,
        driver_registry=drivers,
        secrets=SetupPluginSecretService(_EmptySecrets()),
    )
    package_store = plugin_package_root_store_for_tests()
    with ExitStack() as holds:
        for folder in (
            "example_config",
            "example_gateway",
            "example_provider",
            "example_memory",
            "example_hook",
            "example_api",
            "example_tool",
            "v014_extended_abi",
        ):
            canonical = build_canonical_source_package(_V014_FIXTURES / folder)
            loaded_pkg = package_store.open(canonical, holds=holds)
            status = load_package(host_context, loaded_pkg)
            assert status.status is PluginLoadStatus.LOADED, f"{folder}: {status}"

        # Unchanged v0.1.4 example_tool and example_config tool/driver surfaces
        tool_ops = {op.name: op for op in drivers.registrars["example-tool"].ops()}
        assert await tool_ops["example_tool.status"].provider({}, object()) == {
            "configured": False
        }
        config_ops = {op.name: op for op in drivers.registrars["example-config"].ops()}
        assert await config_ops["example_config.state"].provider({}, object()) == {
            "api_key_configured": False,
            "region_configured": False,
        }

        # Gateway surface + full v0.1.4 IMSetupContract fields + startup adapter send
        contract = get_im_setup_contract(registry, "example_gateway")
        assert contract.platform == "example_gateway"
        assert contract.startup_supported is True
        assert set(contract.capabilities) == {
            IMCapability.INBOUND_EVENTS,
            IMCapability.OUTBOUND_SEND,
        }
        assert set(contract.supported_media) == {IMMediaKind.FILE, IMMediaKind.IMAGE}
        assert len(contract.instructions) == 2
        assert len(contract.agent_guidance) == 2
        assert len(contract.credential_sources) == 2
        assert len(contract.runtime_checks) >= 2
        assert len(contract.post_connect) == 1
        assert contract.qr_flow is None
        adapter = build_startup_im_adapter(
            registry,
            "example_gateway",
            {"name": "main"},
            ingress_queues=IngressQueuesConfig(),
        )
        send_result = await adapter.send(IMSendRequest(chat_id="c-1", text="hello"))
        assert send_result.status is IMSendStatus.SENT

        # Provider surface: complete + account usage fetcher
        owner_chain = INSTANCE_CONFIGURATION_CHAIN
        provider_cap = registry.provider_registry.resolve_capability(
            "example-provider",
            chain=owner_chain,
        )
        assert provider_cap is not None
        provider_spec = registry.provider_registry.require(
            "example-provider",
            chain=owner_chain,
        )
        service = provider_spec.factory(
            ProviderInferenceConfig(
                default_model_id="example-model",
                seed=0,
                models={},
            ),
            "example-model",
        )
        completion = await service.complete(
            [LLMMessage(role="user", content="hi")],
            deadline=LocalDeadline.idle_only(),
            stream_idle_timeout_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS,
            model_name="example-model",
        )
        assert isinstance(completion, Success)
        assert completion.unwrap().content == "example provider output"
        assert provider_cap.account_usage_fetcher is not None
        usage = provider_cap.account_usage_fetcher(
            ProviderAccountUsageRequest(
                provider="example-provider",
                api_key="test-key",  # pragma: allowlist secret
            )
        )
        assert usage.snapshot is not None
        assert usage.snapshot.provider == "example-provider"

        # Memory surface: registered on the Host registry; invoke its factory
        # directly (v0.1.4 example_memory itself omitted MemoryRuntime.with_filesystem).
        assert "example-memory" in registry.memory_providers
        assert (
            registry.memory_providers["example-memory"].name
            == "example-external-memory"
        )
        mem_pkg = package_store.open(
            build_canonical_source_package(_V014_FIXTURES / "example_memory"),
            holds=holds,
        )
        assert mem_pkg.declarations is not None
        (mem_decl,) = mem_pkg.declarations.memory
        mem_factory = PLUGIN_MODULE_LOADER.resolve(mem_pkg.module, mem_decl.factory)
        assert isinstance(mem_factory, _V014MemoryFactory)
        memory_runtime = mem_factory(
            PluginRuntimeContext(
                plugin_name="example-memory",
                instance_key=None,
                implementations=PluginImplementations(
                    module_loader=PLUGIN_MODULE_LOADER.load_module
                ).for_package(mem_pkg.module),
                gateway_specs=registry,
            )
        ).bind_runtime(
            root=tmp_path / "memory-root",
            context_id=ContextId("ctx-v014"),
        )
        await memory_runtime.initialize()
        snapshot = await memory_runtime.build_context_snapshot()
        assert snapshot.metadata == {"plugin": "example-external-memory"}
        await memory_runtime.shutdown()

        # Hook surface: refuses rm -rf, allows safe command
        (selected_hook,) = registry.hook_registry.hooks_for(
            HookPhase.TOOL_PRE_USE, "shell.run"
        )
        refused = await selected_hook.hook.run(
            ToolPreUseHookInput(
                phase=HookPhase.TOOL_PRE_USE,
                context_id=ContextId("ctx-v014"),
                run_id=RunId("run-v014"),
                step_id=StepId("step-v014"),
                step_seq=0,
                tool_name="shell.run",
                args={"cmd": "rm -rf /tmp/x"},
            )
        )
        assert refused.refusal is not None
        assert refused.refusal.code == "dangerous_shell_command"
        allowed = await selected_hook.hook.run(
            ToolPreUseHookInput(
                phase=HookPhase.TOOL_PRE_USE,
                context_id=ContextId("ctx-v014"),
                run_id=RunId("run-v014"),
                step_id=StepId("step-v014"),
                step_seq=0,
                tool_name="shell.run",
                args={"cmd": "echo safe"},
            )
        )
        assert allowed.refusal is None

        # Port surfaces: example_api + v014_extended_abi (including run_id)
        api_provider = registry.resolve_plugin_port_provider(
            "example-api", "example.surface"
        )
        assert api_provider is not None
        api_key = PluginInstanceKey(
            owner_kind=OwnerScopeKind.INSTANCE,
            owner_id="instance",
            name=PluginName("example-api"),
            plugin_version=PluginVersion("0.1.0"),
        )
        api_result = await api_provider.provider.invoke(
            PluginPortContext.model_validate(
                {
                    "instance_key": api_key,
                    "port_name": "example.surface",
                    "context_id": None,
                    "run_id": None,
                    "request": {"ping": "v014"},
                }
            )
        )
        assert api_result.model_dump(mode="json") == {
            "status": "ok",
            "received": {"ping": "v014"},
        }

        ext_provider = registry.resolve_plugin_port_provider(
            "v014-extended-abi", "v014_extended.inspect"
        )
        assert ext_provider is not None
        ext_key = PluginInstanceKey(
            owner_kind=OwnerScopeKind.INSTANCE,
            owner_id="instance",
            name=PluginName("v014-extended-abi"),
            plugin_version=PluginVersion("0.1.0"),
        )
        ext_binding = PluginPortBinding.create(
            instance_key=ext_key,
            activation_message_id=MessageId("msg-v014"),
            context_id=None,
            run_id=None,
        )
        assert ext_binding.run_id is None
        ext_result = await ext_provider.provider.invoke(
            PluginPortContext.model_validate(
                {
                    "instance_key": ext_key,
                    "port_name": "v014_extended.inspect",
                    "context_id": None,
                    "run_id": None,
                    "request": {"probe": True},
                }
            )
        )
        ext_payload = ext_result.model_dump(mode="json")
        assert ext_payload["status"] == "ok"
        assert ext_payload["port_run_id"] is None
        assert ext_payload["received"] == {"probe": True}
        assert ext_payload["summary"]["misc"]["binding_run_id"] is None


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Calls a v0.1.4 fixture that only builds and reads data types.",
)
def _reads_the_types_of_a_v014_package():
    return execute_python_turn(
        "Build and read the released types.",
        """report = await released_types()
assert report == {
    "deliveries": [
        ["context-1", "run-1", "pending", None, False],
        ["context-1", "run-2", "consumed", "step-2", True],
        ["context-1", "run-3", "reserved", "step-3", False],
    ],
    "origin": ["step", "context-1", "run-1", "step-1"],
    "card_run_id": "run-1",
    "provider": ["mail", "_Account", "host", "password"],
    "links": ["web", "show", "web.search"],
    "refused": [True, True, True],
}, report""",
    )


async def test_a_v014_package_builds_and_reads_the_types_it_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the same package answers on a v0.1.4 Host."""

    _isolate_home(tmp_path, monkeypatch)
    await _payloads_of_a_run_with(
        "released_types",
        _reads_the_types_of_a_v014_package(),
        tmp_path / "instance",
        monkeypatch,
    )
