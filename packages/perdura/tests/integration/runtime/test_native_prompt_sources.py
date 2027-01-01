"""What reaches the model of a native inference, read from its recorded request.

A real Host runs each Context on the CodeRun path and a scripted endpoint
records every request. Each test gives the Context something to know --
an instruction file, a Skill, a memory, a permission, an image, a referenced
file -- and reads it back from the request the next inference sent.
"""

import base64
import io
import json
import re
from ast import literal_eval
from collections.abc import Iterator, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory

import anyio
import pytest
from helpers.builtin_plugins import builtin_registry
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import (
    converse,
    first_turn_ends,
    permitted_workspace_context,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.mcp_fixture import running_mcp_fixture
from helpers.native_inference_inputs import native_input_facts
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ProviderRefusal,
    QueuedInferenceServer,
    code_tool_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.streaming_origin import StreamingOrigin
from helpers.told_firing import ToldFiring
from mcp.server.fastmcp import FastMCP
from perdura.infra.persistence.context.layout import (
    context_shared_root,
    context_workspace_root,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferencePhase
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from PIL import Image
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def outside_tmp() -> Iterator[Path]:
    """Every mode may write /tmp, which would hide what a mode refuses."""

    with TemporaryDirectory(prefix="perdura-prompt-", dir="/var/tmp") as root:
        yield Path(root).resolve()


def _contents(payload: object) -> list[str | list[dict[str, object]]]:
    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    return [message["content"] for message in messages]


def _plain(content: str | list[dict[str, object]]) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(str(block.get("text", "")) for block in content)


def _request(payload: object) -> tuple[str, str, str]:
    """The system text, the cached context and the changing rest."""

    system, stable, *volatile = (_plain(item) for item in _contents(payload))
    return system, stable, "\n".join(volatile)


def _last(inference: QueuedInferenceServer) -> tuple[str, str, str]:
    return _request(inference.received_payloads[-1])


async def _run_code(host: LaneHost, context: str, text: str) -> ContextView:
    """Say ``text`` and wait until the code it led to settled."""

    server = host_server_state(host.app)
    before = len(
        (await view_context(server.services.runtime, ContextId(context))).code_run_ends
    )
    await converse(host, context, text)
    return await wait_for_context_state(
        server,
        context_id=context,
        predicate=lambda state: len(state.code_run_ends) > before
        and bool(state.inferences)
        and all(
            admission.lifecycle is not None
            and admission.lifecycle.phase is not InferencePhase.QUEUED
            for admission in state.inferences
        ),
        what=f"the code answering {text!r}",
    )


def _value(state: ContextView) -> object:
    settled = state.code_run_ends[-1]
    assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
    assert settled.value_excerpt is not None
    return literal_eval(settled.value_excerpt)


async def test_a_workspace_instruction_change_wakes_the_waiting_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with (
        scripted_inference(
            tmp_path, monkeypatch, ("Waiting.", "Read.", "Updated.")
        ) as inference,
        open_lane_host(tmp_path) as host,
    ):
        context = await permitted_workspace_context(host)
        rules = context_workspace_root(tmp_path, ContextId(context)) / "AGENTS.md"
        await converse(host, context, "Wait for the instructions.")
        for count, text in enumerate(("Use kroner.", "Use yen."), start=2):
            rules.write_text(text)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda view, count=count: len(view.inference_facts) >= count
                and view.active_inference is None,
                what="the Agent to answer the file change",
            )
            assert text in "".join(_last(inference))
        changes = [
            ToldFiring.model_validate(fact["body"]).event
            for fact in native_input_facts(inference, kinds={"event.fired"})
        ]
        assert [(change["path"], change["change"]) for change in changes] == [
            ("AGENTS.md", "created"),
            ("AGENTS.md", "modified"),
        ]


async def test_an_edited_instruction_file_is_in_the_next_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path, monkeypatch, ("One.", "Two.", "Three.")
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            rules = context_workspace_root(tmp_path, ContextId(context)) / "AGENTS.md"
            rules.parent.mkdir(parents=True, exist_ok=True)
            rules.write_text("Quote every price in kroner.\n", encoding="utf-8")
            await converse(host, context, "First")
            first_system, first_stable, _ = _last(inference)
            assert "Quote every price in kroner." in first_stable

            rules.write_text("Quote every price in yen.\n", encoding="utf-8")
            assert inference.request_count == 1
            await converse(host, context, "Second")
            system, stable, _ = _last(inference)
            assert "Quote every price in yen." in "".join(_last(inference))
            assert "latest" in system and "withdrawn" in system and "update" in system
            assert re.search(
                r" update\]\n\[Instructions\].*?AGENTS\.md\nQuote every price in yen\.",
                _last(inference)[2],
                re.S,
            )
            assert stable == first_stable
            # The edit leaves what the first cache breakpoint covers as it was.
            assert system == first_system
            head = first_stable.partition("# run:AGENTS.md")[0]
            assert stable.startswith(head)

            rules.unlink()
            await converse(host, context, "Third")
            assert "Quote every price in yen." in "".join(_last(inference))
            assert "[Instructions] run:AGENTS.md withdrawn" in _last(inference)[2]
            state = await view_context(
                host_server_state(host.app).services.runtime, ContextId(context)
            )
            assert not state.subscriptions


async def test_revoked_write_permission_replaces_the_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, ("One.", "Two.")) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            await converse(host, context, "First")
            changed = await host.http.patch(
                "/ui-api/v1/settings/instance",
                json={"execution": {"sandbox": "read-only", "approval": "never"}},
                headers=headers("revoke", "revoke"),
            )
            assert changed.status_code == 200, changed.text
            await converse(host, context, "Second")
    system, stable, tail = _last(inference)
    assert "me.workspace allowed" in stable
    assert re.search(
        r" update\]\n\[Permissions\]\n# write: me.workspace refused", tail
    ), tail
    assert "update" in system and "replaces" in system and "latest" in system


async def test_an_active_skill_is_in_the_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "vendor-onboarding"
    source.mkdir()
    (source / "SKILL.md").write_text(
        "---\nname: vendor-onboarding\ndescription: Onboard a new vendor.\n"
        "metadata:\n  version: 1.0.0\n"
        "  when_to_use: Use when a task asks to onboard a vendor.\n---\n\n"
        "# Vendor Onboarding\n\nCheck the vendor's tax number first.\n",
        encoding="utf-8",
    )
    store = tmp_path / "instance"
    async with scripted_inference(store, monkeypatch, ("Ready.", "Yes.")) as inference:
        async with open_lane_host(store) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Onboard vendors",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        plugins=[source],
                        skill_eager_activation=["vendor-onboarding"],
                        mcp_servers=[],
                    ),
                ),
                idempotency_key=IdempotencyKey("vendor-onboarding"),
            )
            assert isinstance(created, Success), created
            context = str(created.unwrap().context_id)
            # Its end first, so that no Inference reads the message with it.
            await first_turn_ends(host, context)
            await converse(host, context, "Are you ready?")
            # The opening and the message, and no inference for the Skill that
            # each of their Runs carries on.
            assert inference.request_count == 2
            for payload in inference.received_payloads:
                _, stable, _ = _request(payload)
                assert "Check the vendor's tax number first." in stable


_RESOLVE_TOOLS = """\
import json
from importlib import import_module

def resolved(name):
    first, *rest = name.split(".")
    try:
        target = globals().get(first) or import_module(first)
        for part in rest:
            target = getattr(target, part)
    except (AttributeError, ImportError):
        return False
    return callable(target) and type(target).__name__ != "AbsentTool"

names = json.loads((me.workspace / "names.json").read_text())
found = [name for name in names["tools"] if resolved(name)]
(me.workspace / "found.json").write_text(json.dumps(found))
"""

_EVERY_ACCOUNT = """\
documented = [name for name in names["tools"] if "not available" not in str(await man(name))]
said = {}
try:
    suspend()
except Exception as error:
    said["suspend"] = str(error)
modules = {name: (await man(name)).kind for name in (
    "comms.email", "comms.email.setup", "comms.feishu", "comms.feishu.setup"
)}
listed = await me.packages.list()
packages = ["me.packages" in str(await man("me")), sorted(listed)]
(me.workspace / "asked.json").write_text(json.dumps(
    [me.tools, documented, said, modules, packages]
))
"""


def _tool_names(system: str) -> list[str]:
    """Every Tool of a module the catalog names, with or without its signature."""

    names: list[str] = []
    module = ""
    for line in system.partition("[Capabilities]\n")[2].splitlines():
        row = line.strip()
        call = row.removeprefix("await ").partition("(")[0]
        if row.startswith("module "):
            module = row.removeprefix("module ").partition(":")[0]
        elif module and call.startswith(f"{module}."):
            names.append(call)
        elif module and re.fullmatch(r"[a-z_]+(, [a-z_]+)*", row):
            names.extend(f"{module}.{name}" for name in row.split(", "))
    return names


async def test_the_catalog_names_exactly_what_code_can_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, ("Hello.",)) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Hello")
            system, _, _ = _last(inference)
            tools = tuple(builtin_registry().iter_tool_specs())
            registered = sorted(tool.qualified_name for tool in tools)
            top_level = {tool.qualified_name for tool in tools if not tool.module}
            workspace = context_workspace_root(tmp_path, ContextId(context))
            (workspace / "names.json").write_text(
                json.dumps({"tools": registered}),
                encoding="utf-8",
            )

            inference.load(
                (
                    code_tool_turn("Find every call.", _RESOLVE_TOOLS),
                    "Found.",
                )
            )
            await _run_code(host, context, "Find them")
            found = json.loads((workspace / "found.json").read_text())
            assert sorted(set(found) - top_level) == sorted(_tool_names(system))

            inference.load(
                (code_tool_turn("Ask every account.", _EVERY_ACCOUNT), "Asked.")
            )
            await _run_code(host, context, "Ask them")
            named, documented, said, modules, packages = json.loads(
                (workspace / "asked.json").read_text()
            )
            assert named == found
            assert set(found) <= set(documented)
            assert "suspend" not in documented
            assert said["suspend"].startswith("suspend is not available to code.")
            assert modules == {
                "comms.email": "module",
                "comms.email.setup": "module",
                "comms.feishu": "module",
                "comms.feishu.setup": "module",
            }
            assert {
                "comms.email.connect",
                "comms.email.setup.begin",
                "comms.feishu.setup.begin",
            } <= set(found)
            assert packages == [True, ["stderr", "stdout", "warning"]]


async def test_a_changing_clock_leaves_the_cached_context_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, ("One.", "Two.")) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "First")
            await converse(host, context, "Second")
            first, second = (
                _request(payload) for payload in inference.received_payloads
            )
            assert first[:2] == second[:2]
            times = [
                [line for line in rest.splitlines() if line.startswith("The time is ")]
                for _, _, rest in (first, second)
            ]
            assert [len(lines) for lines in times] == [1, 1]


_WRITE_EVERYWHERE = """\
from pathlib import Path

def writes(folder):
    target = Path(folder) / "written-by-the-probe.txt"
    try:
        target.write_text("probe")
    except PermissionError:
        return False
    return True

async def connects():
    try:
        await web.download(__ORIGIN__)
    except PermissionError:
        return False
    except Exception:
        return True
    return True

(writes(me.workspace), writes(me.agentdir), writes(me.userdir), await connects())
"""


@pytest.mark.parametrize(
    "settings",
    [
        {"sandbox": "workspace-write", "approval": "on-request"},
        {"sandbox": "read-only", "approval": "never"},
    ],
    ids=["workspace-write", "read-only"],
)
async def test_the_stated_permissions_are_the_ones_code_meets(
    outside_tmp: Path, monkeypatch: pytest.MonkeyPatch, settings: dict[str, str]
) -> None:
    with StreamingOrigin() as origin:
        program = _WRITE_EVERYWHERE.replace("__ORIGIN__", repr(origin.url("/hello")))
        await _states_what_code_meets(outside_tmp, monkeypatch, settings, program)


async def _states_what_code_meets(
    root: Path, monkeypatch: pytest.MonkeyPatch, settings: dict[str, str], program: str
) -> None:
    async with scripted_inference(
        root,
        monkeypatch,
        (code_tool_turn("Write in each folder.", program), "Done."),
    ) as inference:
        async with open_lane_host(root) as host:
            changed = await host.http.patch(
                "/ui-api/v1/settings/instance",
                json={"execution": settings},
                headers=headers("folders", "folders"),
            )
            assert changed.status_code == 200, changed.text
            context = await personal_context_id(host)
            written = _value(await _run_code(host, context, "Try the folders"))
            _, stable, _ = _last(inference)
            (writable,), (network,) = (
                [line for line in stable.splitlines() if line.startswith(start)]
                for start in ("# write: ", "# network: ")
            )
            assert isinstance(written, tuple)
            stated = tuple(
                f"{name} allowed" in writable
                for name in ("me.workspace", "me.agentdir", "me.userdir")
            )
            assert (*stated, network.endswith("allowed")) == written


def _counting_server() -> FastMCP:
    server = FastMCP("counting", stateless_http=True)

    @server.tool()
    def add_one(value: int) -> int:
        return value + 1

    return server


async def test_the_request_names_the_mcp_servers_connected_ahead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ahead = "mcp_counting: MCP server 'counting', "
    async with (
        running_mcp_fixture(_counting_server()) as url,
        scripted_inference(
            tmp_path,
            monkeypatch,
            (
                code_tool_turn(
                    "Call it.",
                    "(await mcp_counting.call('add_one', value=41))['content']",
                ),
                "Done.",
                "Nothing more.",
            ),
        ) as inference,
        open_lane_host(tmp_path) as host,
    ):
        context = await permitted_workspace_context(host)
        path = f"/ui-api/v1/contexts/{context}/plugins/tool-mcp/config"
        current = await host.http.get(path)
        assert current.status_code == 200, current.text
        declared = await host.http.patch(
            path,
            json={
                "expected_revision": current.json()["revision"],
                "values": {
                    "servers": [
                        {"name": "counting", "transport": "streamable-http", "url": url}
                    ],
                    "mcp_eager_activation": True,
                },
                "removals": [],
            },
            headers=headers("declare-the-server", "declare-the-server"),
        )
        assert declared.status_code == 200, declared.text
        called = _value(await _run_code(host, context, "Call the server"))
        assert {"type": "text", "text": "42"} in called
        # The next inference states what the first code connected.
        await converse(host, context, "And now?")
        stated = [
            line
            for payload in inference.received_payloads
            for line in "\n".join(_request(payload)).splitlines()
            if line.startswith(ahead)
        ]
        assert stated[0] == ahead + "connects when this Agent's code first runs"
        assert stated[-1] == ahead + "connected"


async def test_memory_reaches_the_request_by_index_and_by_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, ("One.", "Two.")) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            memory = context_workspace_root(tmp_path, ContextId(context)) / "memory"
            memory.mkdir(parents=True, exist_ok=True)
            (memory / "harvest-ledger.md").write_text(
                "---\ntype: Reference\ntitle: Harvest ledger\n"
                "description: Where the harvest ledger is kept\n---\n\n"
                "The harvest ledger lives in the blue cabinet.\n",
                encoding="utf-8",
            )
            (memory / "index.md").write_text(
                "# Index\n\n- [Harvest ledger](harvest-ledger.md)\n", encoding="utf-8"
            )
            await converse(host, context, "harvest ledger")
            _, stable, rest = _last(inference)
            assert "[Harvest ledger](harvest-ledger.md)" in rest
            assert "blue cabinet" in rest
            assert "blue cabinet" not in stable


_HOUSE_STYLE = """\
from perdura.abi.plugin.data_plane import (
    DataPlaneContentPath,
    DataPlaneContentRoot,
    DataPlanePathsSource,
)
from perdura.abi.plugin.declaration_document import PluginDataPlaneSurfaceDocument

def register(ctx):
    ctx.declare_data_plane_surface(
        PluginDataPlaneSurfaceDocument(
            section_kind="house_style",
            title="House Style",
            paths=DataPlanePathsSource(
                paths=(
                    DataPlaneContentPath(
                        root=DataPlaneContentRoot.CONTEXT_SHARED,
                        relative_path="STYLE.md",
                    ),
                )
            ),
        )
    )
"""


async def test_what_a_plugin_contributes_is_in_the_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "house-style"
    (source / "dev.perdura").mkdir(parents=True)
    (source / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "house-style",
                "version": "1.0.0",
                "description": "House style.",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (source / "dev.perdura" / "plugin.py").write_text(_HOUSE_STYLE, encoding="utf-8")
    store = tmp_path / "instance"
    async with scripted_inference(store, monkeypatch, ("Ready.", "Yes.")) as inference:
        async with open_lane_host(store) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Write letters",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID, plugins=[source], mcp_servers=[]
                    ),
                ),
                idempotency_key=IdempotencyKey("house-style"),
            )
            assert isinstance(created, Success), created
            context = created.unwrap().context_id
            shared = context_shared_root(store, ContextId(str(context)))
            shared.mkdir(parents=True, exist_ok=True)
            (shared / "STYLE.md").write_text("Sign as the Harbour Office.\n")
            await converse(host, str(context), "Are you ready?")
            assert "Sign as the Harbour Office." in "".join(_last(inference))


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 30, 30)).save(buffer, "PNG")
    return buffer.getvalue()


async def _send_files(
    host: LaneHost,
    context: str,
    text: str,
    files: Sequence[tuple[str, bytes, str]],
) -> None:
    attachments = []
    for name, data, media_type in files:
        uploaded = await host.http.post(
            f"/api/v1/contexts/{context}/upload",
            files={"file": (name, data, media_type)},
            headers=headers(f"upload-{name}", f"upload-{name}"),
        )
        assert uploaded.status_code == 200, uploaded.text
        attachments.append(
            {"name": name, "resource_id": uploaded.json()["resource_id"]}
        )
    channel = operator_channel_id(ContextId(context))
    posted = await host.http.post(
        f"/api/v1/contexts/{context}/channels/{channel}/messages",
        json={"message": text, "attachments": attachments},
        headers=headers("with-files", "with-files"),
    )
    assert posted.status_code == 200, posted.text


@pytest.mark.parametrize(
    ("model_name", "accepts"),
    [("gpt-4o", True), ("gpt-3.5-turbo", False)],
    ids=["image-model", "text-model"],
)
async def test_an_attached_image_reaches_a_model_that_reads_images(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model_name: str,
    accepts: bool,
) -> None:
    image = _png()
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Open the files.",
                "[path.read_bytes()[:4] for path in "
                'sorted((me.agentdir / "attachments").rglob("*.*"))]',
            ),
            "Seen.",
        ),
        model_name=model_name,
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await _send_files(
                host,
                context,
                "What is in these?",
                (
                    ("photo.png", image, "image/png"),
                    ("notes.txt", b"plain notes", "text/plain"),
                ),
            )
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda current: bool(current.code_run_ends)
                and bool(current.inferences)
                and all(
                    admission.lifecycle is not None
                    and admission.lifecycle.phase is not InferencePhase.QUEUED
                    for admission in current.inferences
                ),
                what="the code that opened the attachments",
            )
            opened = _value(state)
            assert isinstance(opened, list)
            assert sorted(opened) == sorted([image[:4], b"plai"])
            sent = json.dumps(inference.received_payloads[0])
            encoded = base64.b64encode(image).decode("ascii")
            assert (encoded in sent) is accepts
            _, _, rest = _request(inference.received_payloads[0])
            assert "photo.png" in rest
            assert "notes.txt" in rest
            if not accepts:
                blocks = _contents(inference.received_payloads[0])[-1]
                assert isinstance(blocks, list)
                assert "photo.png" in str(blocks[-1].get("text"))


_OVERFLOW = ProviderRefusal(
    status=400,
    body={
        "error": {
            "message": "This model's maximum context length was exceeded",
            "type": "invalid_request_error",
            "code": "context_length_exceeded",
        }
    },
)


async def test_a_continued_inference_holds_the_image_of_its_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = _png()
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (code_tool_turn("Look.", "1"), _OVERFLOW, "Maintained.", "Seen."),
        model_name="gpt-4o",
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await _send_files(
                host,
                context,
                "What is in this?",
                (("photo.png", image, "image/png"),),
            )
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda _state: inference.request_count == 4,
                what="the inference that goes on with the message",
            )
        first, _, maintenance, continued = inference.received_payloads
        encoded = base64.b64encode(image).decode("ascii")
        assert encoded in json.dumps(first)
        assert encoded not in json.dumps(maintenance)
        assert encoded in json.dumps(continued)


_KEEP_LEDGER = """\
from pathlib import Path

memory = Path(str(me.workspace)) / "memory"
memory.mkdir(parents=True, exist_ok=True)
(memory / "harvest-ledger.md").write_text(
    "---\\ntype: Reference\\ntitle: Harvest ledger\\n"
    "description: Where the harvest ledger is kept\\n---\\n\\n"
    "The harvest ledger lives in the blue cabinet.\\n"
)
None
"""


async def test_a_continued_inference_recalls_for_the_input_it_goes_on_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (code_tool_turn("Note it.", _KEEP_LEDGER), _OVERFLOW, "Maintained.", "Done."),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="harvest ledger",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID, plugins=[], mcp_servers=[]
                    ),
                ),
                idempotency_key=IdempotencyKey("harvest"),
            )
            assert isinstance(created, Success), created
            context = str(created.unwrap().context_id)
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda _state: inference.request_count == 4,
                what="the inference that goes on with the instructions",
            )
            (settled,) = state.code_run_ends
            assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
        _, _, rest = _last(inference)
        # Recalled for the instructions, after the input it goes on with.
        assert "blue cabinet" in rest.rpartition("[Input]")[2]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed reference reader interpolates only three Message identity strings as Python literals; it starts no process or installation.",
)
def _reference_price_code(pinned_id: str, dashboard_id: str, live_id: str) -> str:
    if not all(isinstance(value, str) for value in (pinned_id, dashboard_id, live_id)):
        raise ValueError("Reference identities must be strings")
    return f"""\
from hashlib import sha256

files = tuple((me.agentdir / "reference-inputs").rglob("content"))
def delivered(reference_id):
    directory = sha256(reference_id.encode()).hexdigest()
    return sorted(path.read_text(encoding="utf-8") for path in files if path.parent.name == directory)

{{"pinned": delivered({pinned_id!r}), "dashboard": delivered({dashboard_id!r}),
 "live": delivered({live_id!r})}}
"""


async def test_code_opens_the_content_a_reference_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, ()) as inference:
        async with open_lane_host(tmp_path) as host:
            reader = await personal_context_id(host)
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={"name": "Source"},
                headers=headers("source", "source"),
            )
            assert created.status_code == 200, created.text
            source = str(created.json()["context_id"])
            runtime = host_server_state(host.app).services.runtime

            async def publish(data: bytes, version: str | None) -> None:
                key = f"publish-{version}"
                uploaded = await host.http.post(
                    f"/api/v1/contexts/{source}/upload",
                    files={"file": ("shared.txt", data, "text/plain")},
                    headers=headers(f"up-{key}", f"up-{key}"),
                )
                assert uploaded.status_code == 200, uploaded.text
                published = await host.http.post(
                    f"/ui-api/v1/contexts/{source}/exports",
                    json={
                        "export_id": "prices",
                        "resource_id": uploaded.json()["resource_id"],
                        "expected_version": version,
                        "label": "Price list",
                    },
                    headers=headers(key, key),
                )
                assert published.status_code == 200, published.text

            await publish(b"apples 4", None)
            exports_response = await host.http.get(
                f"/ui-api/v1/contexts/{source}/exports"
            )
            assert exports_response.status_code == 200, exports_response.text
            (first_export,) = exports_response.json()["exports"]
            first_version = first_export["version"]
            granted = await host.http.patch(
                f"/ui-api/v1/contexts/{source}/resource-grants",
                json={
                    "expected_revision": (
                        await view_context(runtime, ContextId(source))
                    ).record.revision,
                    "resource_grants": [
                        {
                            "resource": "context",
                            "export_id": None,
                            "audience": "context",
                            "grantee_context_id": reader,
                            "access": "read_only",
                        },
                        {
                            "resource": "export",
                            "audience": "context",
                            "grantee_context_id": reader,
                            "export_id": "prices",
                            "access": "read_only",
                        },
                    ],
                },
                headers=headers("grant", "grant"),
            )
            assert granted.status_code == 200, granted.text
            inference.load(
                (
                    code_tool_turn(
                        "Pin the first publication.",
                        f"owner = me.get(me.context_id)\n"
                        f"source = me.get({source!r})\n"
                        f"pinned = await owner.attach_reference(source, resource='prices', "
                        f"mode='pinned', version={first_version!r})\n"
                        "pinned['reference_id']",
                    ),
                    "Pinned.",
                )
            )
            pinned_id = _value(
                await _run_code(host, reader, "Pin the first price list")
            )
            assert isinstance(pinned_id, str)
            pinned = await host.http.post(
                f"/ui-api/v1/contexts/{reader}/references",
                json={
                    "source_context_id": source,
                    "export_id": "prices",
                    "mode": "pinned",
                    "version": first_version,
                    "label": "Pinned price list",
                },
                headers=headers("attach-pinned", "attach-pinned"),
            )
            assert pinned.status_code == 200, pinned.text
            dashboard_id = pinned.json()["reference_id"]
            assert dashboard_id != pinned_id
            attached = await host.http.post(
                f"/ui-api/v1/contexts/{reader}/references",
                json={
                    "source_context_id": source,
                    "export_id": "prices",
                    "mode": "live",
                    "version": None,
                    "label": "Live price list",
                },
                headers=headers("attach-live", "attach-live"),
            )
            assert attached.status_code == 200, attached.text
            reference = attached.json()
            assert reference["origin_inference_id"] is None
            assert "origin_run_id" not in reference
            listed = await host.http.get(f"/ui-api/v1/contexts/{reader}/exports")
            assert listed.status_code == 200, listed.text
            assert reference in listed.json()["references"]
            assert pinned.json() in listed.json()["references"]
            live_id = reference["reference_id"]
            await publish(b"bananas 2", first_version)

            inference.load(
                (
                    code_tool_turn(
                        "Read the list.",
                        _reference_price_code(pinned_id, dashboard_id, live_id),
                    ),
                    "Read.",
                )
            )
            first_read = _value(await _run_code(host, reader, "Read the references"))
            assert first_read == {
                "pinned": ["apples 4"],
                "dashboard": ["apples 4"],
                "live": ["bananas 2"],
            }

            exports_response = await host.http.get(
                f"/ui-api/v1/contexts/{source}/exports"
            )
            assert exports_response.status_code == 200, exports_response.text
            (current_export,) = exports_response.json()["exports"]
            await publish(b"cherries 8", current_export["version"])
            revision = (await view_context(runtime, ContextId(source))).record.revision
            revoked = await host.http.patch(
                f"/ui-api/v1/contexts/{source}/resource-grants",
                json={"expected_revision": revision, "resource_grants": []},
                headers=headers("revoke", "revoke"),
            )
            assert revoked.status_code == 200, revoked.text

            inference.load(
                (
                    code_tool_turn(
                        "Read the list again.",
                        _reference_price_code(pinned_id, dashboard_id, live_id),
                    ),
                    "Read.",
                )
            )
            second_read = _value(
                await _run_code(host, reader, "Read the references again")
            )
            assert second_read == first_read


async def test_recall_covers_a_batch_and_skips_an_old_conversation_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            "Ready.",
            code_tool_turn(
                "File a note.",
                'await wiki.write("fresh.md", "The harvest is in the red safe.", title="Harvest")',
                background=True,
                notify="always",
            ),
            "Filed.",
            "Read.",
        ),
    ) as inference:
        inference.hold_first_response()
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            memory = context_workspace_root(tmp_path, ContextId(context)) / "memory"
            memory.mkdir(parents=True, exist_ok=True)
            for topic, place in (
                ("harvest", "blue cabinet"),
                ("renewal", "green drawer"),
            ):
                (memory / f"{topic}.md").write_text(
                    f"---\ntype: Reference\ntitle: {topic}\n"
                    f"description: Where the {topic} is kept\n---\n\n"
                    f"The {topic} lives in the {place}.\n",
                    encoding="utf-8",
                )
            await post_directed_message(host, context, "Start")
            assert await anyio.to_thread.run_sync(
                inference.first_response_requested.wait,
                RUNTIME_OBSERVATION_BUDGET_SECONDS,
            )
            await post_directed_message(host, context, "harvest")
            await post_directed_message(host, context, "renewal")
            inference.release_first_response()
            await inference.await_script_consumed()
    _, _, rest = _request(inference.received_payloads[1])
    assert "blue cabinet" in rest
    assert "green drawer" in rest
    _, _, continued = _last(inference)
    assert "red safe" not in continued.rpartition("[Input]")[2]


async def test_model_receives_standing_rules_for_evidence_and_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, ("Read.",)) as inference:
        async with open_lane_host(tmp_path) as host:
            await converse(host, await personal_context_id(host), "Review the results")
    system, _, _ = _last(inference)
    protocol = system.partition("[Capabilities]")[0]
    assert len(protocol) < 3000
    concepts = [
        (r"check|verify", r"outcome|result"),
        (r"uncertain|unknown", r"effect", r"success|claim"),
        (r"memory|remember", r"live|current|observed"),
        (r"save|record|write", r"preference"),
        (r"never|not", r"repeat|rerun|re-run", r"more|larger"),
    ]
    sentences = re.split(r"[.\n]", protocol.lower())
    missing = [
        rule
        for rule in concepts
        if not any(
            all(re.search(term, sentence) for term in rule) for sentence in sentences
        )
    ]
    assert not missing, missing
