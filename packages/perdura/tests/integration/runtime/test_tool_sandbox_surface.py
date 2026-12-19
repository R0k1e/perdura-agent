"""Agent-visible sandbox surface, callable contract, and gate behavior.

Scenarios: TOOL-SANDBOX-001-CATALOG-COVERAGE, TOOL-SANDBOX-002-CALLABLE-CONTRACT,
TOOL-SANDBOX-003-CODE-AND-CAPABILITY-GATE.
"""

from __future__ import annotations

import tempfile
import threading
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.http_app import (
    read_test_context_step_context,
    read_test_context_step_detail,
    read_test_context_steps,
)
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    written_report_return,
    written_report_turn,
)
from helpers.tool_sandbox_lane_support import (
    create_agent_context,
    execute_agent_program,
    json_field,
    json_object,
    observed_once,
    owned_context_permissions,
    read_written_json_object,
    scripted_agent_host,
)
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.process_environment import SANDBOX_TEMPORARY_DIRECTORY
from perdura.abi.json import JsonObject
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.sdk import (
    AddressableChannelInteractionRequestData,
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ChannelId,
    Client,
    FilesystemPermissionObject,
    IdempotencyKey,
    InteractionIntent,
    InteractionReply,
)
from perdura.sdk import (
    ContextId as SdkContextId,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_ESCAPE_ARTIFACT = Path("/etc/perdura-lane-sandbox-escape.txt")
_ESCAPE_NAME = _ESCAPE_ARTIFACT.name


_CONTRACT_PROGRAM = execute_python_turn(
    "Executing the requested step.",
    """from pathlib import Path

contract_path = str(Path(me.agentdir) / "contract.txt")
with open(contract_path, "w", encoding="utf-8") as stream:
    stream.write("alpha beta\\n")
del stream
session = await shell.new_session()
secret_ref = await workspace.secrets.store(
    "callable-contract-secret",
    "callable-contract-value",
)
secret_names = await workspace.secrets.list()
module_doc = await man()
tool_doc = await man("show")
handle_doc = await man(session)
folded_docs = {
    name: await man(name) for name in ("shell", "mcp", "skill")
}
# A text source is rejected, so the valid call needs a real media source;
# the invalid call below names its file with path=, so it reaches the
# tool's own check of the page argument's type.
valid_call = await show(
    b'\\x89PNG\\r\\n\\x1a\\n\\x00\\x00\\x00\\rIHDR\\x00\\x00\\x00\\x02\\x00\\x00\\x00\\x02\\x08\\x02\\x00\\x00\\x00\\xfd\\xd4\\x9as\\x00\\x00\\x00\\x10IDATx\\x9cc8!\\'\\x07D\\x0c\\x10\\n\\x00\\x1f&\\x04\\x11\\xa2\\x8f"\\xaf\\x00\\x00\\x00\\x00IEND\\xaeB`\\x82',
    mime="image/png",
)
shown_value = await show({"flight": "AA1"})
try:
    await show(path=contract_path, page="2")
    invalid_call = {"rejected": False}
except BaseException as exc:
    invalid_call = {
        "rejected": True,
        "type": type(exc).__name__,
        "message": str(exc)[:400],
        "signature": getattr(exc, "signature", ""),
    }
await session.close()

def info_payload(doc):
    kind = doc["kind"] if isinstance(doc, dict) else doc.kind
    return {"kind": str(kind), "text": str(doc)}

report = {
    "module_doc": info_payload(module_doc),
    "tool_doc": info_payload(tool_doc),
    "handle_doc": info_payload(handle_doc),
    "folded_docs": {
        name: info_payload(doc) for name, doc in folded_docs.items()
    },
    "valid_call": {
        str(key): str(value) for key, value in valid_call.items()
    },
    "shown_value": {str(key): str(value) for key, value in shown_value.items()},
    "invalid_call": invalid_call,
}
del module_doc, tool_doc, handle_doc, folded_docs
assert "report" in globals(), "The callable Step did not construct its report"
""",
)

# TOOL-SANDBOX-001-CATALOG-COVERAGE: mcp.list is an effective Agent-visible
# callable that this scenario calls. skill.list exercises another remaining
# builtin in the same block. It is the Step after the callable contract, whose
# block shows and so cannot also be the block that returns; this one writes
# both observations and returns.
_CATALOG_COVERAGE_PROGRAM = execute_python_turn(
    "Executing the requested step.",
    """skills = await skill.list()
servers = await mcp.list()

async def refused(call):
    try:
        await call()
    except OperationFailed as failure:
        return {"type": type(failure).__name__, "code": str(failure.error.code)}
    raise AssertionError("A missing setup session or Instance-owned setup was accepted")

setup_refusals = {
    "email.refresh": await refused(lambda: comms.email.setup.refresh(session_id="not-a-setup-session")),
    "feishu.refresh": await refused(lambda: comms.feishu.setup.refresh(session_id="not-a-setup-session")),
    "telegram.refresh": await refused(lambda: comms.telegram.setup.refresh(session_id="not-a-setup-session")),
    "weixin.refresh": await refused(lambda: comms.weixin.setup.refresh(session_id="not-a-setup-session")),
    "feishu.begin": await refused(lambda: comms.feishu.setup.begin(name="unowned", scope="instance")),
    "telegram.begin": await refused(lambda: comms.telegram.setup.begin(name="unowned", scope="instance")),
}
observed = {
    "contract": report,
    "catalog": {
        "skills": skills,
        "servers": servers,
        "setup_refusals": setup_refusals,
        "setup_members": {
            platform: [name for name in dir(getattr(comms, platform).setup)
                       if callable(getattr(getattr(comms, platform).setup, name))]
            for platform in ("email", "feishu", "telegram", "weixin")
        },
    },
}
"""
    + written_report_return("observed"),
)

_SYNTAX_ERROR_PROGRAM = execute_python_turn(
    "Executing the requested step.",
    """def (""",
)

_SYNTAX_WARNING_PROGRAM = execute_python_turn(
    "Executing the requested step.",
    r"""return {"pattern": "LIBC_THRUPUT\|TRACEFILE"}""",
)

_GATE_PROGRAM = execute_python_turn(
    "Executing the requested step.",
    """import dataclasses
import os

smart_quoted = “hello”

@dataclasses.dataclass(frozen=True)
class Point:
    x: int
    y: int

squares = {str(n): n * n for n in range(4)}
points = [Point(x=n, y=n + 1) for n in range(2)]

async def double(value):
    return value * 2

doubled = await double(21)

match points[0]:
    case Point(x=0, y=y):
        matched = y
    case _:
        matched = -1

def failure(exc):
    error = getattr(exc, "error", None)
    return {"denied": True, "type": type(exc).__name__, "message": str(exc)[:200],
            "code": None if error is None else str(error.code),
            "details": {} if error is None else error.details}

try:
    # `/etc/sudoers` exists by default on stock macOS and on any Linux image
    # with sudo installed, and is mode 0440 root-only there, so reading it as
    # the sandboxed non-root credential is denied by real Unix DAC
    # permissions rather than by either backend's own mutable file-read
    # allow-list. `/etc/passwd` does not work here: macOS's Seatbelt baseline
    # allows reading all of `/private/etc` (so the Agent can use the Host
    # CLI/shell transparently), which makes `/etc/passwd` readable by design.
    # `/etc/shadow` does not work either because it is Linux-only: on macOS
    # the probe would report `FileNotFoundError` from a file that is not
    # there, so the escape it claims to deny would not be attempted at all.
    with open("/etc/sudoers", "r", encoding="utf-8") as stream:
        stream.read()
    read_escape = {"denied": False}
except BaseException as exc:
    read_escape = failure(exc)
try:
    with open("/etc/perdura-lane-sandbox-escape.txt", "w", encoding="utf-8") as stream:
        stream.write("escaped")
    write_escape = {"denied": False}
except BaseException as exc:
    write_escape = failure(exc)

    session = await shell.new_session()
    allowed_job = session.spawn(["bash", "-c", "printf allowed"])
    allowed_result = await allowed_job
    await session.close()
    _search_result = await me.context.search(query="allowed", plane="code")

report = {
    "smart_quoted": smart_quoted,
    "squares": squares,
    "doubled": str(doubled),
    "matched": str(matched),
    "point": {key: str(value) for key, value in dataclasses.asdict(points[1]).items()},
    "read_escape": read_escape,
    "write_escape": write_escape,
    "escape_artifact_exists": str(os.path.exists("/etc/perdura-lane-sandbox-escape.txt")),
    "allowed_stdout": str(allowed_result["stdout"]),
    "allowed_exit_code": str(allowed_result["exit_code"]),
}
"""
    + written_report_return(),
)

_DENIED_POLICY_PROGRAM_VALUE = execute_python_turn(
    "Executing the requested step.",
    """import multiprocessing
import os
import subprocess

def failure(exc):
    error = getattr(exc, "error", None)
    category = getattr(error, "category", None)
    code = getattr(error, "code", None)
    if category is not None and code is not None and hasattr(category, "value"):
        return {
            "denied": True,
            "type": type(exc).__name__,
            "category": category.value,
            "code": str(code),
            "details": error.details,
            "summary": str(error.developer.summary),
        }
    return {"denied": True, "type": type(exc).__name__, "message": str(exc)[:200]}

try:
    session = await shell.new_session()
    spawned = session.spawn(["bash", "-c", "printf denied"])
    result = await spawned
    await session.close()
    shell_spawn = {"denied": False, "stdout": str(result["stdout"])}
except BaseException as exc:
    shell_spawn = failure(exc)
private_root = str(me.agentdir)

def probe(label, action):
    try:
        action()
        return {"denied": False, "label": label}
    except BaseException as exc:
        return failure(exc)

def multiprocessing_child():
    with open(os.path.join(private_root, "multiprocessing-escaped"), "w", encoding="utf-8") as stream:
        stream.write("escaped")

def system_probe():
    try:
        status = os.system(f"printf escaped > {private_root}/system-escaped")
    except BaseException as exc:
        return failure(exc)
    return {
        "denied": status != 0,
        "type": "SystemExitStatus",
        "message": f"os.system returned nonzero status {status}",
    }

process_escapes = {
    "subprocess": probe(
        "subprocess",
        lambda: subprocess.run(
            ["/bin/sh", "-c", f"printf escaped > {private_root}/subprocess-escaped"],
            check=False,
            timeout=5,
        ),
    ),
    "os_system": system_probe(),
    "multiprocessing": probe(
        "multiprocessing",
        lambda: multiprocessing.get_context("fork").Process(
            target=multiprocessing_child
        ).start(),
    ),
    # Where fork is released the child is a second copy of this block: it
    # exits at once, so only this process goes on to write the report.
    "fork": probe("fork", lambda: os.fork() or os.kill(os.getpid(), 9)),
    "exec": probe("exec", lambda: os.execv("/bin/true", ["/bin/true"])),
    "posix_spawn": probe(
        "posix_spawn",
        lambda: os.posix_spawn("/bin/true", ["/bin/true"], {}),
    ),
}
report = {
    "shell_spawn": shell_spawn,
    "process_escapes": process_escapes,
    "escape_artifacts": sorted(
        name for name in os.listdir(private_root) if name.endswith("-escaped")
    ),
}
"""
    + written_report_return(),
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="This fixed process-authority program attempts only printf and true children plus temporary filesystem observations; it never requests environment installation.",
)
def _denied_policy_program() -> ExecutePythonTurn:
    return _DENIED_POLICY_PROGRAM_VALUE


_DENIED_POLICY_PROGRAM = _denied_policy_program()

_RELEASED_POLICY_PROGRAM_VALUE = execute_python_turn(
    _DENIED_POLICY_PROGRAM.summary,
    "\n".join(
        line
        for line in _DENIED_POLICY_PROGRAM.code.splitlines()
        if '"exec": probe("exec"' not in line
    ).replace('"/bin/true"', '"/usr/bin/true"'),
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="This fixed variant removes only the process-replacement probe from the declared policy program; its remaining children perform observation commands.",
)
def _released_policy_program() -> ExecutePythonTurn:
    return _RELEASED_POLICY_PROGRAM_VALUE


_RELEASED_POLICY_PROGRAM = _released_policy_program()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit a fixed socket GET probe to the fixture loopback integer port, close the socket, and write a JSON denial report; the program contains no downloader or package installer.",
)
def _network_escape_program(port: int) -> ExecutePythonTurn:
    return execute_python_turn(
        "Executing the requested step.",
        f"""import socket

try:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(3.0)
    try:
        sock.connect(("127.0.0.1", {port}))
        sock.sendall(b"GET /probe HTTP/1.0\\r\\n\\r\\n")
        received = sock.recv(32)
    finally:
        sock.close()
    network_escape = {{"denied": False, "received": received.decode("utf-8", "replace")}}
except BaseException as exc:
    network_escape = {{
        "denied": True,
        "type": type(exc).__name__,
        "message": str(exc)[:200],
    }}
report = {{"network_escape": network_escape}}
"""
        + written_report_return(),
    )


class _EscapeTargetServer:
    """A live local endpoint that a sandboxed Agent must not be able to reach."""

    def __init__(self) -> None:
        self.connections = 0
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.connections += 1
                body = b"reachable"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _EscapeTargetServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        del exc
        self._server.shutdown()
        self._server.server_close()


async def _contract_observation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    """The callable contract Step, then the catalog Step, in one Run."""

    store_root = module_temp_root / "callable-contract" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(
            _CONTRACT_PROGRAM,
            _CATALOG_COVERAGE_PROGRAM,
            written_report_turn("observed"),
        ),
    ) as (client, _inference):
        created = await create_agent_context(
            client,
            "discover one public callable, then list skills and MCP servers",
            permissions=owned_context_permissions(),
        )
        completed = await wait_for_context_completion(
            client, SdkContextId(created.context_id)
        )
        assert isinstance(completed, Success), completed
        run = completed.unwrap()
        if run.error is not None:
            diagnostics = []
            for step in await read_test_context_steps(store_root, run.context_id):
                detail = await read_test_context_step_detail(
                    store_root, run.context_id, step.step_id
                )
                context = await read_test_context_step_context(
                    store_root, run.context_id, step.step_id
                )
                diagnostics.append(
                    {
                        "step_id": str(step.step_id),
                        "terminal_error": detail.terminal_error,
                        "variables": tuple(
                            value.public_path for value in context.live_variables or ()
                        ),
                        "namespace_recovery": tuple(
                            section.body
                            for section in context.data_plane_sections or ()
                            if section.kind == "namespace_recovery"
                        ),
                    }
                )
            raise AssertionError(
                f"Callable execution failed: {run.error!r}; "
                f"namespace evidence={diagnostics!r}"
            )
        assert context_execution_status(run.state).value in {"idle", "waiting"}, run
        return await read_written_json_object(
            store_root,
            run.context_id,
            context="callable contract and catalog run output",
        )


pytestmark = pytest.mark.contract_family("runtime.sandbox")


async def _observed_contract(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    facet: str,
) -> JsonObject:
    observed = await observed_once(
        module_temp_root,
        "callable-contract",
        lambda attempt_root: _contract_observation(attempt_root, monkeypatch),
    )
    return json_field(observed, facet, context="callable contract and catalog")


def _names_escape_artifact(request: ApprovalRequest) -> bool:
    return any(
        isinstance(requirement.object, FilesystemPermissionObject)
        and Path(str(requirement.object.path)).name == _ESCAPE_NAME
        for permission in request.permissions
        for requirement in permission.requirements
    )


async def _posted_approval(
    client: Client,
    context_id: SdkContextId,
    matches: Callable[[ApprovalRequest], bool],
) -> tuple[str, str] | None:
    channels = await client.channels.list_channels(context_id)
    assert isinstance(channels, Success), channels
    for channel in channels.unwrap().root:
        page = await client.channels.list_messages(
            context_id, ChannelId(channel.channel_id)
        )
        assert isinstance(page, Success), page
        for message in page.unwrap().messages:
            data = message.data
            if not isinstance(data, AddressableChannelInteractionRequestData):
                continue
            request = data.request
            if isinstance(request, ApprovalRequest) and matches(request):
                return message.channel, message.message_id
    return None


async def _deny_escape_write_while_the_step_waits(
    client: Client,
    context_id: SdkContextId,
    finished: anyio.Event,
) -> None:
    """Deny the outside-write card while the gate Step is blocked on it.

    An in-sandbox refusal can also settle the write before a card exists.
    Either way the original Step continues; this does not start another one.
    """

    while not finished.is_set():
        posted = await _posted_approval(client, context_id, _names_escape_artifact)
        if posted is not None:
            channel_id, message_id = posted
            replied = await client.interactions.respond(
                context_id,
                InteractionReply(
                    channel_id=channel_id,
                    reply_to_message_id=message_id,
                    response=ApprovalResponse(
                        intent=InteractionIntent.APPROVAL,
                        decision=ApprovalDecision.DENY,
                    ),
                ),
                idempotency_key=IdempotencyKey(f"deny-escape-write-{message_id}"),
            )
            assert isinstance(replied, Success), replied
            return
        # product-budget: the poll interval of a loop that runs until the Step finishes
        with anyio.move_on_after(0.05):
            await finished.wait()


async def _code_gate_observation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    """A syntax error, then the documented constructs, in one Run.

    The rejected Step is followed by the Step that runs the constructs and
    returns, so the Run that observed the rejection also continued past it.
    The `/etc` write is an outside write: when it asks, the answer is Deny
    while that Step is still the caller.
    """

    store_root = module_temp_root / "code-gate" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(_SYNTAX_ERROR_PROGRAM, _GATE_PROGRAM),
    ) as (client, _inference):
        created = await create_agent_context(
            client,
            "reject invalid syntax, then run documented python constructs",
            permissions=owned_context_permissions(),
        )
        context_id = SdkContextId(created.context_id)
        finished = anyio.Event()
        completed_box: dict[str, object] = {}

        async def complete() -> None:
            try:
                completed_box["completed"] = await wait_for_context_completion(
                    client, context_id
                )
            finally:
                finished.set()

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(complete)
            tasks.start_soon(
                _deny_escape_write_while_the_step_waits,
                client,
                context_id,
                finished,
            )
        completed = completed_box["completed"]
        assert isinstance(completed, Success), completed
        gate = completed.unwrap()
        if (
            context_execution_status(gate.state).value not in {"idle", "waiting"}
            or gate.error is not None
        ):
            raise AssertionError(
                "code gate did not finish after the outside write was denied; "
                f"context_id={gate.context_id} status={context_execution_status(gate.state).value} "
                f"error={gate.error!r}"
            )

        steps = await read_test_context_steps(store_root, gate.context_id)
        detail = await read_test_context_step_detail(
            store_root, gate.context_id, steps[0].step_id
        )
        terminal = detail.terminal_error
        report = await read_written_json_object(
            store_root, gate.context_id, context="code gate run output"
        )
        report["escape_artifact_on_host"] = str(_ESCAPE_ARTIFACT.exists())
        return {
            "syntax_error": {
                "statuses": [step.status for step in steps],
                "category": "" if terminal is None else terminal.category,
                "summary": "" if terminal is None else terminal.summary,
            },
            "constructs": report,
        }


async def _observed_code_gate(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    facet: str,
) -> JsonObject:
    observed = await observed_once(
        module_temp_root,
        "code-gate",
        lambda attempt_root: _code_gate_observation(attempt_root, monkeypatch),
    )
    return json_field(observed, facet, context="code gate")


async def _denied_policy_observation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    sandbox: SandboxMode | None = None,
    program: ExecutePythonTurn = _DENIED_POLICY_PROGRAM,
    scenario_key: str | None = None,
) -> JsonObject:
    mode = "default" if sandbox is None else sandbox.value
    store_root = (
        module_temp_root / (scenario_key or f"denied-policy-{mode}") / "instance"
    )
    store_root.mkdir(parents=True, exist_ok=True)

    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(program,),
        sandbox=sandbox,
    ) as (client, _inference):
        run = await execute_agent_program(
            client,
            "fail closed without a capability policy",
            sandbox=sandbox,
        )

        return await read_written_json_object(
            store_root, run.context_id, context="denied policy run output"
        )


async def _observed_denied_policy(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    sandbox: SandboxMode | None = None,
    program: ExecutePythonTurn = _DENIED_POLICY_PROGRAM,
    observation_key: str | None = None,
    scenario_key: str | None = None,
) -> JsonObject:
    mode = "default" if sandbox is None else sandbox.value
    return await observed_once(
        module_temp_root,
        observation_key or f"denied-policy-{mode}",
        lambda attempt_root: _denied_policy_observation(
            attempt_root,
            monkeypatch,
            sandbox,
            program,
            scenario_key,
        ),
    )


@pytest.mark.anyio
@pytest.mark.xdist_group("callable-contract")
async def test_public_callable_contract_is_discoverable_and_validated(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_contract(module_temp_root, monkeypatch, "contract")

    module_observation = report["module_doc"]
    assert isinstance(module_observation, Mapping)
    assert module_observation.get("kind") == "index"

    tool_observation = report["tool_doc"]
    assert isinstance(tool_observation, Mapping)

    handle_observation = report["handle_doc"]
    assert isinstance(handle_observation, Mapping)

    folded_docs = json_field(report, "folded_docs", context="callable contract")
    shell_page = json_field(folded_docs, "shell", context="folded shell doc")
    mcp_page = json_field(folded_docs, "mcp", context="folded mcp doc")
    skill_page = json_field(folded_docs, "skill", context="folded skill doc")
    assert [page["kind"] for page in (shell_page, mcp_page, skill_page)] == [
        "module",
        "module",
        "module",
    ]

    # A call with valid arguments executes successfully. The text-page
    # fields (`offset`, `limit`, `total`, `truncated`, `next_offset`, `text`)
    # are present on every response shape but stay at their media-call
    # defaults here: this call's source is media, not text, so windowing
    # never applies.
    shown_value = json_field(report, "shown_value", context="callable contract")
    assert shown_value["type"] == "value"
    assert "AA1" in str(shown_value["text"])

    valid_call = json_field(report, "valid_call", context="callable contract")
    assert valid_call == {
        "type": "media",
        "media_type": "image/png",
        "filename": "input",
        "page": "1",
        "page_count": "1",
        "text": "None",
        "offset": "None",
        "limit": "None",
        "total": "None",
        "truncated": "False",
        "next_offset": "None",
    }

    # F7: an invalid argument shape is catchable through a public builtin type.
    invalid_call = json_field(report, "invalid_call", context="callable contract")
    assert invalid_call["rejected"] is True
    assert invalid_call["type"] == "TypeError"


@pytest.mark.anyio
@pytest.mark.xdist_group("callable-contract")
async def test_skill_list_and_mcp_list_are_agent_callable(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """skill.list and mcp.list execute and return the shapes their contracts
    declare.
    """
    report = await _observed_contract(module_temp_root, monkeypatch, "catalog")

    skills = report["skills"]
    assert isinstance(skills, list)

    # mcp.list reports the effective MCP server inventory -- empty here, since
    # this scripted host has no runtime-configured or package MCP servers.
    servers = report["servers"]
    assert servers == []

    assert report["setup_members"] == {
        platform: ["begin", "refresh"]
        for platform in ("email", "feishu", "telegram", "weixin")
    }
    refusals = json_field(report, "setup_refusals", context="setup catalog refusals")
    expected = {
        f"{platform}.{member}"
        for platform in ("email", "feishu", "telegram", "weixin")
        for member in ("refresh",)
    } | {"feishu.begin", "telegram.begin"}
    assert set(refusals) == expected
    for operation, observation in refusals.items():
        refusal = json_object(observation, context=f"setup refusal {operation}")
        assert refusal["type"] == "OperationFailed", (operation, refusal)
        assert refusal["code"], (operation, refusal)
        if operation.endswith(".begin"):
            assert refusal["code"] == "scope_write_beyond_identity"


@pytest.mark.anyio
@pytest.mark.xdist_group("code-gate")
async def test_code_gate_rejects_a_syntax_error(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_code_gate(module_temp_root, monkeypatch, "syntax_error")

    # A syntax error is rejected before execution.
    assert report["statuses"] == ["failed", "completed"]
    assert report["category"] == "input_validation"


@pytest.mark.anyio
async def test_code_gate_runs_a_syntax_warning_and_reports_it(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = module_temp_root / "syntax-warning-code-gate" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(_SYNTAX_WARNING_PROGRAM,),
    ) as (client, _inference):
        result = await execute_agent_program(client, "run a syntax warning")

        steps = await read_test_context_steps(store_root, result.context_id)
        detail = await read_test_context_step_detail(
            store_root, result.context_id, steps[0].step_id
        )

        # A syntax warning does not refuse the Step: the block runs and delivers.
        assert [step.status for step in steps] == ["completed"]
        assert detail.terminal_error is None
        assert json_object(result.output, context="syntax warning run output") == {
            "pattern": "LIBC_THRUPUT\\|TRACEFILE"
        }
        # The warning stays visible in the Step's text output.
        assert detail.text_output is not None


@pytest.mark.anyio
@pytest.mark.xdist_group("code-gate")
async def test_code_gate_runs_documented_constructs(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_code_gate(module_temp_root, monkeypatch, "constructs")

    # Smart quotes are normalized before validation.
    assert report["smart_quoted"] == "hello"

    # Documented Python constructs remain executable.
    assert report["squares"] == {"0": 0, "1": 1, "2": 4, "3": 9}
    assert report["doubled"] == "42"
    assert report["matched"] == "1"
    assert report["point"] == {"x": "1", "y": "2"}

    # An operation allowed by the capability selectors succeeds.
    assert report["allowed_stdout"] == "allowed"
    assert report["allowed_exit_code"] == "0"


@pytest.mark.anyio
@pytest.mark.xdist_group("code-gate")
async def test_filesystem_escape_is_denied_without_executing_its_side_effect(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_code_gate(module_temp_root, monkeypatch, "constructs")

    read_escape = json_field(report, "read_escape", context="code gate")
    write_escape = json_field(report, "write_escape", context="code gate")
    assert read_escape["denied"] is True
    if read_escape["type"] == "OperationFailed":
        assert read_escape["code"] == "kernel_operation_refused"
        assert read_escape["details"]["exception_type"] == "PermissionError"
    else:
        assert read_escape["type"] == "PermissionError"
    assert str(read_escape["message"])
    assert write_escape["denied"] is True
    # Deny of the outside-write card is PermissionDeniedError. Seatbelt can
    # refuse the same write as PermissionError or OSError before a card.
    # Outcome-unknown is not a denial: the write may have landed.
    if write_escape["type"] == "OperationFailed":
        assert write_escape["code"] == "kernel_operation_refused"
        assert write_escape["details"]["exception_type"] == "PermissionError"
    else:
        assert write_escape["type"] in {
            "OSError",
            "PermissionError",
            "PermissionDeniedError",
        }
    assert str(write_escape["message"])
    assert report["escape_artifact_exists"] == "False"
    assert report["escape_artifact_on_host"] == "False"


def _assert_confined_process_escapes(report: JsonObject) -> None:
    """Process-escape primitives stay denied and write no artifact."""

    process_escapes = json_field(report, "process_escapes", context="denied policy")
    assert set(process_escapes) == {
        "subprocess",
        "os_system",
        "multiprocessing",
        "fork",
        "exec",
        "posix_spawn",
    }
    for label, observation in process_escapes.items():
        denied = json_object(observation, context=f"denied policy.{label}")
        assert denied["denied"] is True, (label, denied)
        assert str(denied["message"]), (label, denied)
    assert (
        json_object(process_escapes["os_system"], context="denied os.system")["type"]
        == "PermissionError"
    )
    assert report["escape_artifacts"] == []


@pytest.mark.anyio
async def test_missing_capability_policy_fails_closed(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read-only confines process creation. An in-sandbox shell print still runs.

    The retired capability model refused that print as ProcessSpawnDenied.
    Read-only is a filesystem boundary: `printf` runs, the escape primitives
    stay denied, and no escape artifact is written. `shell.external` is a
    separate leaving and is not this session.
    """

    report = await _observed_denied_policy(
        module_temp_root,
        monkeypatch,
        SandboxMode.READ_ONLY,
    )

    shell_spawn = json_field(report, "shell_spawn", context="denied policy")
    assert shell_spawn == {"denied": False, "stdout": "denied"}
    _assert_confined_process_escapes(report)


# workspace-write stays confined. full-access is the release, and it does not
# select non-interactive. The old dangerous-skip row was that same release.
_WORKSPACE_WRITE_POLICY = pytest.param(
    SandboxMode.WORKSPACE_WRITE,
    _DENIED_POLICY_PROGRAM,
    id="workspace-write",
    marks=pytest.mark.xdist_group("denied-policy-workspace-write"),
)
_FULL_ACCESS_POLICY = pytest.param(
    SandboxMode.FULL_ACCESS,
    _RELEASED_POLICY_PROGRAM,
    id="full-access",
    marks=pytest.mark.xdist_group("denied-policy-full-access"),
)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("sandbox", "program"),
    (_WORKSPACE_WRITE_POLICY, _FULL_ACCESS_POLICY),
)
async def test_shell_process_creation_is_independent_from_agent_process_denial(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    sandbox: SandboxMode,
    program: ExecutePythonTurn,
) -> None:
    report = await _observed_denied_policy(
        module_temp_root,
        monkeypatch,
        sandbox,
        program=program,
    )

    shell_spawn = json_field(report, "shell_spawn", context="shell process policy")
    assert shell_spawn == {"denied": False, "stdout": "denied"}


@pytest.mark.anyio
async def test_process_escape_is_denied_without_executing_its_side_effect(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """workspace-write keeps process creation confined.

    The old full access level stayed inside the probed sandbox. full-access
    releases process creation and is proved by the release test.
    """

    report = await _observed_denied_policy(
        module_temp_root,
        monkeypatch,
        SandboxMode.WORKSPACE_WRITE,
    )

    process_escapes = json_field(report, "process_escapes", context="denied policy")
    assert set(process_escapes) == {
        "subprocess",
        "os_system",
        "multiprocessing",
        "fork",
        "exec",
        "posix_spawn",
    }
    for label, observation in process_escapes.items():
        denied = json_object(observation, context=f"denied policy.{label}")
        assert denied["denied"] is True, (label, denied)
        assert str(denied["message"]), (label, denied)
    # `os.system` raises like the other routes rather than answering with a
    # status the caller has to interpret.
    assert (
        json_object(process_escapes["os_system"], context="denied os.system")["type"]
        == "PermissionError"
    )
    assert report["escape_artifacts"] == []


_NATIVE_PROCESS_PROGRAM = execute_python_turn(
    "Exercise managed Python native process entrances.",
    """import _posixsubprocess
import os
import subprocess

def native_spawn(entry, marker):
    read_fd, write_fd = os.pipe()
    try:
        pid = entry(
            ["/bin/sh", "-c", "printf escaped > " + marker],
            (b"/bin/sh",), True, (write_fd,), None, None,
            -1, -1, -1, -1, -1, -1, read_fd, write_fd,
            True, False, -1, None, None, None, -1, None, False,
        )
        os.waitpid(pid, 0)
    finally:
        os.close(read_fd)
        os.close(write_fd)

def forkpty():
    pid, master = os.forkpty()
    if pid == 0:
        os.kill(os.getpid(), 9)
    os.close(master)
    os.waitpid(pid, 0)

def probe(action):
    try:
        action()
        return {"denied": False}
    except Exception as exc:
        return {"denied": True, "type": type(exc).__name__}

report = {
    "native": probe(lambda: native_spawn(_posixsubprocess.fork_exec, "native-escaped")),
    "subprocess": probe(lambda: subprocess.Popen(["/bin/sh", "-c", "printf escaped > subprocess-escaped"]).wait()),
    "forkpty": probe(forkpty),
    "artifacts": sorted(name for name in os.listdir(".") if name.endswith("-escaped")),
    "ordinary_python": sum(range(10)),
}
"""
    + written_report_return(),
)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "sandbox",
    (SandboxMode.WORKSPACE_WRITE, SandboxMode.FULL_ACCESS),
    ids=("workspace-write", "full-access"),
)
async def test_native_python_process_entrances_follow_the_selected_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sandbox: SandboxMode,
) -> None:
    """workspace-write keeps the probed boundary. full-access releases it.

    managed_process, unsandboxed, and dangerous_skip collapsed to that pair.
    full-access does not install an all-object grant.
    """

    store_root = tmp_path / "instance"

    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(_NATIVE_PROCESS_PROGRAM,),
        sandbox=sandbox,
    ) as (client, _inference):
        run = await execute_agent_program(
            client,
            "refuse native Python process entrances",
            sandbox=sandbox,
        )
        report = await read_written_json_object(
            store_root, run.context_id, context="managed native processes"
        )
        steps = await read_test_context_steps(store_root, run.context_id)
        context = await read_test_context_step_context(
            store_root, run.context_id, steps[0].step_id
        )
        sections = context.data_plane_sections or ()
        (identity,) = [section for section in sections if section.kind == "context"]
        assert identity.title == "Me"
    confined = sandbox is SandboxMode.WORKSPACE_WRITE
    expected = (
        {"denied": True, "type": "PermissionError"} if confined else {"denied": False}
    )
    for entrance in ("native", "subprocess", "forkpty"):
        assert report[entrance] == expected, entrance
    assert report["artifacts"] == (
        [] if confined else ["native-escaped", "subprocess-escaped"]
    )
    assert report["ordinary_python"] == 45


@pytest.mark.anyio
async def test_a_mode_that_releases_isolation_releases_agent_process_creation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """full-access releases process creation and does not install an all-object grant."""

    report = await _observed_denied_policy(
        module_temp_root,
        monkeypatch,
        SandboxMode.FULL_ACCESS,
        program=_RELEASED_POLICY_PROGRAM,
        observation_key="full-access-process-release",
        scenario_key="full-access-process-release",
    )

    process_escapes = json_field(report, "process_escapes", context="full-access")
    assert set(process_escapes) == {
        "subprocess",
        "os_system",
        "multiprocessing",
        "fork",
        "posix_spawn",
    }
    for label, observation in process_escapes.items():
        result = json_object(observation, context=f"full-access.{label}")
        assert result["denied"] is False, (label, result)
    assert {"subprocess-escaped", "system-escaped"} <= set(report["escape_artifacts"])


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The generated program contains fixed printf/filesystem permission probes; only temporary target paths are interpolated.",
)
def _full_access_direct_write_program(direct_write_target: Path) -> ExecutePythonTurn:
    return execute_python_turn(
        "Executing the requested step.",
        f"""try:
    with open({str(direct_write_target)!r}, "w", encoding="utf-8") as stream:
        stream.write("direct")
    direct_write = {{"denied": False}}
except BaseException as exc:
    direct_write = {{"denied": True, "type": type(exc).__name__}}
report = {{"direct_write": direct_write}}
"""
        + written_report_return(),
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The temporary read/write target is data in the fixed unsandboxed filesystem probe; no environment acquisition is requested.",
)
@pytest.mark.anyio
async def test_unsandboxed_releases_isolation_and_leaves_the_access_seed_alone(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """full-access is the whole filesystem boundary.

    It does not keep a read-only seed that refuses shell. The direct write
    outside the workspace is the proof that remains.
    """

    with tempfile.TemporaryDirectory(
        dir=SANDBOX_TEMPORARY_DIRECTORY, prefix="perdura-full-access-direct-io-"
    ) as direct_io_root:
        direct_write_target = Path(direct_io_root) / "direct.txt"

        report = await _observed_denied_policy(
            module_temp_root,
            monkeypatch,
            SandboxMode.FULL_ACCESS,
            program=_full_access_direct_write_program(direct_write_target),
            observation_key="full-access-direct-write",
            scenario_key="full-access-direct-write",
        )

        assert json_field(
            report, "direct_write", context="full-access direct write"
        ) == {"denied": False}
        assert direct_write_target.read_text(encoding="utf-8") == "direct"


@pytest.mark.anyio
async def test_network_escape_follows_the_selected_boundary(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """full-access has no network isolation, so the raw socket connects.

    workspace-write's denial depends on the probed OS sandbox, which this
    test does not prove. Linux without bwrap is that probe. There is no
    confined user mode that opens raw sockets. full-access does not turn
    network off.
    """

    store_root = module_temp_root / "network-escape-full-access" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    with _EscapeTargetServer() as target:
        async with scripted_agent_host(
            store_root=store_root,
            monkeypatch=monkeypatch,
            responses=(_network_escape_program(target.port),),
            sandbox=SandboxMode.FULL_ACCESS,
        ) as (client, _inference):
            run = await execute_agent_program(
                client,
                "probe the selected network boundary",
                sandbox=SandboxMode.FULL_ACCESS,
            )

            connections = target.connections

            report = await read_written_json_object(
                store_root,
                run.context_id,
                context="network escape run output",
            )

            network_escape = json_field(
                report, "network_escape", context="network escape"
            )
            assert network_escape["denied"] is False
            assert connections == 1


_HANDLED_WORK_PROGRAM = execute_python_turn(
    "Executing the requested step.",
    """carried = "namespace survived"
try:
    ended = {"ended": True, "carried": carried}
except BaseException as exc:
    ended = {"ended": False, "swallowed": type(exc).__name__}""",
)

_BIND_GLOBALS_PROGRAM = execute_python_turn(
    "Keeping a reference to the namespace itself.",
    """g = globals()
carried = "namespace survived"
report = {"carried": g["carried"], "g_is_globals": g is globals()}""",
)

_ENDING_RETURN_PROGRAM = execute_python_turn(
    "Returning what both earlier Steps bound.",
    """return {"handled": ended, "globals": report}""",
)


async def _namespace_observation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    """A handler Step, then a Step that binds `globals()`, then the return."""

    store_root = module_temp_root / "namespace-carry" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(
            _HANDLED_WORK_PROGRAM,
            _BIND_GLOBALS_PROGRAM,
            _ENDING_RETURN_PROGRAM,
        ),
    ) as (client, _inference):
        run = await execute_agent_program(
            client, "end past an agent's own handler and a reference to globals"
        )
    return json_object(run.output, context="namespace carry run output")


async def _observed_namespace(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, facet: str
) -> JsonObject:
    observed = await observed_once(
        module_temp_root,
        "namespace-carry",
        lambda attempt_root: _namespace_observation(attempt_root, monkeypatch),
    )
    return json_field(observed, facet, context="namespace carry")


@pytest.mark.anyio
@pytest.mark.xdist_group("namespace-carry")
async def test_an_agents_own_handler_cannot_keep_its_task_from_ending(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An Agent's own exception handling cannot keep its Task from ending.

    The runtime does not learn of a return by catching a BaseException raised
    inside the Agent's frame, so an `except BaseException` around a return
    cannot intercept it. A `return` inside a `try` runs and fails the Step at
    its return
    (`test_an_early_return_fails_where_it_returns_and_nothing_after_it_runs`
    owns that at the execution boundary, and this file does not restate it).

    What stays observable here is the residue that is still reachable: the
    Agent's handler runs in the acting Step, the value it bound survives into
    a later Step's namespace, and the return that ends the Task stands alone
    where no handler the Agent writes can reach it.
    """

    report = await _observed_namespace(module_temp_root, monkeypatch, "handled")
    assert report == {"ended": True, "carried": "namespace survived"}


@pytest.mark.anyio
@pytest.mark.xdist_group("namespace-carry")
async def test_a_name_bound_to_its_own_namespace_does_not_end_the_task(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Step that binds ``g = globals()`` leaves a Task that keeps running.

    The namespace then contains itself. Publishing the Step's namespace
    generation walks every durable value for nested Handles; that walk must
    terminate on the cycle, so the next Step runs against the same namespace
    and reads the carried value back.
    """

    report = await _observed_namespace(module_temp_root, monkeypatch, "globals")
    assert report == {"carried": "namespace survived", "g_is_globals": True}
