"""Code runs under the security flags of the request that started it.

An operator can state a sandbox for one new Agent's opening request. Code that
request submits may write where that sandbox allows, whatever the Instance's
own setting is, also once the request goes on after its context was full or
after something it started has come back. The next request runs under the
Instance's setting again, at once, even while the first one's code still runs.
"""

import json
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from helpers.conversation_runs import answered, post_directed_message
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ProviderRefusal,
    code_tool_turn,
    configure_local_provider,
    execute_python_turn,
    scripted_inference,
)
from helpers.stored_configurations import (
    admit_later_runs_under_another_configuration,
    damage_run_configuration,
    forget_request_flags,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.app.context_command_admission import ContextCommandAdmission
from perdura.contracts.public.context_creation import (
    ContextCreateRequest,
    ContextCreateSpec,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferencePhase
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.received_message import RECEIVE_CONTEXT_MESSAGE
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.run.maintenance_round import is_idle_maintenance
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId
from perdura.sdk import IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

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


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only a fixed file name is quoted into a fixed write attempt; no process or installer is generated.",
)
def _write(name: str) -> str:
    return f"""from pathlib import Path
try:
    Path({name!r}).write_text("written", encoding="utf-8")
    refused = False
except (OperationFailed, PermissionError):
    refused = True
refused"""


def _reason(name: str) -> str:
    return f"""from pathlib import Path
try:
    Path({name!r}).write_text("written", encoding="utf-8")
    reason = "written"
except PermissionError as error:
    reason = str(error)
reason"""


_EVERY_WAY = """import asyncio, os, shutil
from pathlib import Path

def copy():
    shutil.copyfile("kept.txt", "copy.txt")

written = []
for name, attempt in {
    "open": lambda: open("a.txt", "w").close(),
    "path": lambda: Path("b.txt").write_text("b"),
    "append": lambda: open("kept.txt", "a").close(),
    "descriptor": lambda: os.open("c.txt", os.O_CREAT | os.O_WRONLY),
    "copy": copy,
    "mkdir": lambda: os.mkdir("d"),
    "symlink": lambda: os.symlink("kept.txt", "e"),
    "link": lambda: os.link("kept.txt", "f"),
    "rename": lambda: os.rename("kept.txt", "g"),
    "unlink": lambda: os.unlink("kept.txt"),
    "chmod": lambda: os.chmod("kept.txt", 0o777),
}.items():
    try:
        attempt()
        written.append(name)
    except PermissionError:
        pass
try:
    await asyncio.to_thread(copy)
    written.append("to_thread")
except PermissionError:
    pass
[Path("kept.txt").read_text(), written]"""


async def _requests(host: LaneHost, context_id: str, count: int) -> ContextState:
    """Wait for this many Runs to end, whatever code still runs."""

    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda current: len(current.runs) >= count
        and all(run.phase in SETTLED_RUN_PHASES for run in current.runs),
        what=f"{count} requests to be answered",
    )


async def _settled(host: LaneHost, context_id: str, count: int) -> str | None:
    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda current: len(current.code_runs.settled) >= count
        and all(run.phase in SETTLED_RUN_PHASES for run in current.runs),
        what=f"CodeRun {count} and its request to end",
    )
    ended = state.code_runs.settled[count - 1]
    assert ended.outcome is CodeRunOutcome.SUCCEEDED, ended.traceback
    return ended.value_excerpt


def _states_refused(payload: object) -> bool:
    """Whether the request tells the model its code may not write its folder."""

    text = json.dumps(payload)
    stated = text[text.index("# write: ") :].partition("\\n")[0]
    return "me.workspace allowed" not in stated


async def _request(
    host: LaneHost, folder: Path, instance_sandbox: str, requested: SandboxMode | None
) -> str:
    """Create an Agent whose opening request states this sandbox."""

    changed = await host.http.patch(
        "/ui-api/v1/settings/instance",
        json={"execution": {"sandbox": instance_sandbox, "approval": "never"}},
        headers=headers("instance-policy", "instance-policy"),
    )
    assert changed.status_code == 200, changed.text
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Write the effect file",
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=(),
                folder=str(folder),
                sandbox=requested,
                approval=ApprovalPolicy.NEVER,
            ),
        ),
        idempotency_key=IdempotencyKey("operator-flags"),
    )
    assert isinstance(created, Success), created
    return str(created.unwrap().context_id)


@pytest.fixture
def folder() -> Iterator[Path]:
    """A workspace folder outside the temporary directories every sandbox may write."""

    with tempfile.TemporaryDirectory(
        prefix="perdura-request-flags-", dir="/var/tmp"
    ) as directory:
        yield Path(directory)


@pytest.mark.parametrize(
    ("instance_sandbox", "requested", "refused", "later_refused"),
    [
        pytest.param(
            "workspace-write", SandboxMode.READ_ONLY, True, False, id="narrowed"
        ),
        pytest.param(
            "read-only", SandboxMode.WORKSPACE_WRITE, False, True, id="widened"
        ),
        pytest.param("read-only", None, True, True, id="unstated"),
    ],
)
async def test_the_sandbox_of_a_request_bounds_its_code(
    tmp_path: Path,
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    instance_sandbox: str,
    requested: SandboxMode | None,
    refused: bool,
    later_refused: bool,
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (
                execute_python_turn("Write it.", _write("first.txt")),
                "Noted.",
                execute_python_turn("Again.", _write("later.txt")),
                "Noted.",
            ),
        ) as inference,
        open_lane_host(root) as host,
    ):
        context_id = await _request(host, folder, instance_sandbox, requested)
        assert await _settled(host, context_id, 1) == str(refused)
        assert (folder / "first.txt").exists() is not refused
        await post_directed_message(host, context_id, "Write another file")
        assert await _settled(host, context_id, 2) == str(later_refused)
        assert (folder / "later.txt").exists() is not later_refused
        # Each request states what its own code met.
        assert [_states_refused(item) for item in inference.received_payloads] == [
            refused,
            refused,
            later_refused,
            later_refused,
        ]


@pytest.mark.parametrize(
    ("instance_sandbox", "requested", "refused"),
    [
        pytest.param("workspace-write", SandboxMode.READ_ONLY, True, id="narrowed"),
        pytest.param("read-only", SandboxMode.WORKSPACE_WRITE, False, id="widened"),
    ],
)
async def test_a_request_keeps_its_sandbox_after_its_context_was_full(
    tmp_path: Path,
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    instance_sandbox: str,
    requested: SandboxMode,
    refused: bool,
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (
                execute_python_turn("Write it.", _write("first.txt")),
                _OVERFLOW,
                "Maintained.",
                execute_python_turn("Go on.", _write("continued.txt")),
                "Noted.",
            ),
        ) as inference,
        open_lane_host(root) as host,
    ):
        context_id = await _request(host, folder, instance_sandbox, requested)
        continued = await _settled(host, context_id, 2)
        state = await wait_for_context_state(
            host_server_state(host.app),
            context_id=context_id,
            predicate=lambda current: len(current.runs) == 3,
            what="the full inference, its Maintenance and the one that goes on",
        )
        assert [is_idle_maintenance(run.invocation) for run in state.runs] == [
            False,
            True,
            False,
        ]
        assert continued == str(refused)
        assert (folder / "first.txt").exists() is not refused
        assert (folder / "continued.txt").exists() is not refused
        assert _states_refused(inference.received_payloads[3]) is refused


# A background CodeRun that ends once the test releases it.
_HELD = """import asyncio
from pathlib import Path
while not Path("release").exists():
    await asyncio.sleep(0.1)
try:
    Path("held.txt").write_text("written", encoding="utf-8")
    held_refused = False
except PermissionError:
    held_refused = True
held_refused"""

_FIRES = """import asyncio
from pathlib import Path

async def ledger(event):
    try:
        Path("action.txt").write_text("written", encoding="utf-8")
    except PermissionError:
        return True
    return False

await events.subscribe(events.source.timer.after(0.5), ledger, name="Ledger")
await events.subscribe(events.source.timer.after(4.0), name="Check-in")"""

_NARROWED_OR_WIDENED = pytest.mark.parametrize(
    ("instance_sandbox", "requested", "refused"),
    [
        pytest.param("workspace-write", SandboxMode.READ_ONLY, True, id="narrowed"),
        pytest.param("read-only", SandboxMode.WORKSPACE_WRITE, False, id="widened"),
    ],
)


@_NARROWED_OR_WIDENED
async def test_a_background_result_continues_under_the_flags_that_started_it(
    tmp_path: Path,
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    instance_sandbox: str,
    requested: SandboxMode,
    refused: bool,
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (
                code_tool_turn("Count.", _HELD, background=True),
                "It runs.",
                execute_python_turn("Write it.", _write("continued.txt")),
                "Noted.",
            ),
        ) as inference,
        open_lane_host(root) as host,
    ):
        context_id = await _request(host, folder, instance_sandbox, requested)
        await _requests(host, context_id, 1)
        (folder / "release").touch()
        assert await _settled(host, context_id, 2) == str(refused)
        assert (folder / "continued.txt").exists() is not refused
        assert _states_refused(inference.received_payloads[2]) is refused


@_NARROWED_OR_WIDENED
async def test_a_timer_works_under_the_flags_of_the_request_that_set_it(
    tmp_path: Path,
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    instance_sandbox: str,
    requested: SandboxMode,
    refused: bool,
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (
                execute_python_turn("Set the timers.", _FIRES),
                "They are set.",
                execute_python_turn("Write it.", _write("fired.txt")),
                "Noted.",
            ),
        ),
        open_lane_host(root) as host,
    ):
        context_id = await _request(host, folder, instance_sandbox, requested)
        assert await _settled(host, context_id, 2) == str(refused)
        assert (folder / "action.txt").exists() is not refused
        assert await _settled(host, context_id, 3) == str(refused)
        assert (folder / "fired.txt").exists() is not refused


async def test_a_question_is_answered_while_narrower_code_runs(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (
                code_tool_turn("Count.", _HELD, background=True, title="Count lines"),
                "It runs.",
                execute_python_turn("Write it.", _reason("during.txt")),
                "Not while the count runs.",
                "The count is done.",
                execute_python_turn("Write it.", _write("after.txt")),
                "Written.",
            ),
        ) as inference,
        open_lane_host(root) as host,
    ):
        context_id = await _request(
            host, folder, "workspace-write", SandboxMode.READ_ONLY
        )
        await _requests(host, context_id, 1)
        await post_directed_message(host, context_id, "Write a file meanwhile")
        refusal = await _settled(host, context_id, 1)
        answered = await _requests(host, context_id, 2)
        (held,) = answered.code_runs.running
        assert refusal is not None
        assert f"CodeRun {held.code_run_id}" in refusal
        assert "Count lines" in refusal
        assert not (folder / "during.txt").exists()
        # What the model read about its permissions is what its code met.
        assert _states_refused(inference.received_payloads[2])
        (folder / "release").touch()
        assert await _settled(host, context_id, 2) == "True"
        await _requests(host, context_id, 3)
        await post_directed_message(host, context_id, "Write it now")
        assert await _settled(host, context_id, 3) == "False"
        assert (folder / "after.txt").exists()


async def test_narrower_code_stays_narrow_beside_wider_code(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (
                code_tool_turn("Count.", _HELD, background=True),
                "It runs.",
                execute_python_turn("Try.", _EVERY_WAY),
                "Nothing was written.",
                "The count is done.",
            ),
        ),
        open_lane_host(root) as host,
    ):
        (folder / "kept.txt").write_text("kept", encoding="utf-8")
        context_id = await _request(
            host, folder, "read-only", SandboxMode.WORKSPACE_WRITE
        )
        await _requests(host, context_id, 1)
        await post_directed_message(host, context_id, "Look at the folder")
        assert await _settled(host, context_id, 1) == "['kept', []]"
        answered = await _requests(host, context_id, 2)
        assert answered.code_runs.running
        assert [item.name for item in folder.iterdir()] == ["kept.txt"]
        # The wider code goes on as it started.
        (folder / "release").touch()
        assert await _settled(host, context_id, 2) == "False"
        assert (folder / "held.txt").exists()


async def test_a_child_agent_works_under_the_flags_of_the_work_that_asks(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    attempt = _write(str(folder / "child.txt"))
    with DelegatedWorkInference(
        "Ready.",
        "Ready.",
        "Ready.",
        "Ready.",
        tasks={"write-the-ledger": f"{attempt}\nawait item.complete(result=refused)"},
    ) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        # The joined marker appears only in the child's requests.
        inference.answer_when(
            "Write the effect file",
            execute_python_turn(
                "Hand it over.",
                "helper = await agents.create('Keep numbers')\n"
                "item = await helper.delegate('write-' + 'the-ledger')\n"
                "await item",
            ),
        )
        async with open_lane_host(root) as host:
            context_id = await _request(
                host, folder, "workspace-write", SandboxMode.READ_ONLY
            )
            assert await _settled(host, context_id, 1) == "True"
            assert not (folder / "child.txt").exists()
            runtime = host_server_state(host.app).services.runtime
            (child_id,) = (
                entry.intent.context_id
                for entry in runtime.state.contexts.entries
                if str(entry.intent.parent_context_id) == context_id
            )
            child = runtime.resident_state(child_id)
            assert child.runs
            assert {run.configuration.settings.sandbox for run in child.runs} == {
                SandboxMode.READ_ONLY
            }


async def test_a_message_of_a_child_stays_within_the_work_that_sent_it(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The child speaks unasked, after its read-only work is done and wider work came."""

    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    release = str(folder / "release")
    with DelegatedWorkInference(
        *("Ready.",) * 6,
        tasks={
            "count-the-ledger": f"""import asyncio
from pathlib import Path
await item.complete(result="counted")
while not Path({release!r}).exists():
    await asyncio.sleep(0.05)
await me.parent.send("The ledger changed")"""
        },
    ) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        inference.answer_when(
            "Write the effect file",
            execute_python_turn(
                "Hand it over.",
                "helper = await agents.create('Keep numbers')\n"
                "item = await helper.delegate('count-' + 'the-ledger')\n"
                "await item",
            ),
        )
        async with open_lane_host(root) as host:
            context_id = await _request(
                host, folder, "workspace-write", SandboxMode.READ_ONLY
            )
            await _settled(host, context_id, 1)
            asked = len((await _requests(host, context_id, 1)).runs)
            await post_directed_message(host, context_id, "Are you there?")
            answered = await _requests(host, context_id, asked + 1)
            assert (
                answered.runs[-1].configuration.settings.sandbox
                is SandboxMode.WORKSPACE_WRITE
            )
            (folder / "release").touch()
            told = await _requests(host, context_id, asked + 2)
            assert told.communication.messages[-1].request_flags is not None
            assert told.runs[-1].configuration.settings.sandbox is SandboxMode.READ_ONLY
            assert all(run.request_flags is not None for run in told.runs)


_REPEATS = """from pathlib import Path

async def ledger(event):
    try:
        Path("action.txt").write_text("written", encoding="utf-8")
    except PermissionError:
        return True
    return False

await events.subscribe(
    events.source.timer.every(1.0, max_fires=1000), ledger, name="Ledger"
)"""


@pytest.mark.parametrize("lost", [False, True], ids=["stored", "lost"])
async def test_code_of_a_request_from_before_flags_were_recorded(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch, lost: bool
) -> None:
    """Only the configuration of that request states its flags.

    When it does not read, nothing knows what the code may do, so it does not
    run. The work that goes on from it may do the least, and later requests
    have their own flags.
    """

    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    async with scripted_inference(
        root,
        monkeypatch,
        (execute_python_turn("Repeat it.", _REPEATS), *("Noted.",) * 200),
    ):
        async with open_lane_host(root) as host:
            context_id = await _request(
                host, folder, "workspace-write", SandboxMode.READ_ONLY
            )
            request = (await _requests(host, context_id, 1)).runs[0]
            await admit_later_runs_under_another_configuration(host)
        forget_request_flags(root, request)
        if lost:
            damage_run_configuration(root, request)

        async with open_lane_host(root) as host:
            runtime = host_server_state(host.app)
            before = len(
                runtime.services.runtime.resident_state(
                    request.invocation.context_id
                ).code_runs.settled
            )
            state = await wait_for_context_state(
                runtime,
                context_id=context_id,
                predicate=lambda current: any(
                    "settings of its request" in (item.detail or "")
                    if lost
                    else item.outcome is CodeRunOutcome.SUCCEEDED
                    for item in current.code_runs.settled[before:]
                ),
                what="the code of the earlier request to end",
            )
            assert not (folder / "action.txt").exists()
            if not lost:
                assert state.code_runs.settled[-1].value_excerpt == "True"
                return
            told = await wait_for_context_state(
                runtime,
                context_id=context_id,
                predicate=lambda current: any(
                    run.phase is RunPhase.SUCCEEDED for run in current.runs[1:]
                ),
                what="the model to answer the end of that code",
            )
            assert {
                run.configuration.settings.sandbox
                for run in told.runs[1:]
                if run.phase is RunPhase.SUCCEEDED
            } == {SandboxMode.READ_ONLY}
            asked = await post_directed_message(host, context_id, "Still there?")
            replied = await wait_for_context_state(
                runtime,
                context_id=context_id,
                predicate=lambda current: answered(current, asked),
                what="the next message to be answered",
            )
            (later,) = (
                run for run in replied.runs if run.invocation.input_message_id == asked
            )
            assert later.configuration.settings.sandbox is SandboxMode.WORKSPACE_WRITE


@pytest.mark.parametrize("lost", [False, True], ids=["stored", "lost"])
async def test_a_message_from_before_flags_were_recorded_still_arrives(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch, lost: bool
) -> None:
    """A child's message waits while the Host stops, and its Run states no flags."""

    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    submit_held = ContextCommandAdmission.submit_held

    async def not_yet(
        self: ContextCommandAdmission,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        if command.name == RECEIVE_CONTEXT_MESSAGE:
            raise ContextCommandRefused("The parent does not receive yet")
        return await submit_held(self, context_id, command, deadline=deadline)

    with DelegatedWorkInference(
        *("Ready.",) * 40,
        tasks={"count-the-ledger": 'await me.parent.send("The ledger changed")'},
    ) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        inference.answer_when(
            "Write the effect file",
            execute_python_turn(
                "Hand it over.",
                "helper = await agents.create('Keep numbers')\n"
                "await helper.delegate('count-' + 'the-ledger')\n"
                "None",
            ),
        )
        with monkeypatch.context() as patched:
            patched.setattr(ContextCommandAdmission, "submit_held", not_yet)
            async with open_lane_host(root) as host:
                context_id = await _request(
                    host, folder, "workspace-write", SandboxMode.READ_ONLY
                )
                await _settled(host, context_id, 1)
                (child_id,) = (
                    entry.intent.context_id
                    for entry in host_server_state(
                        host.app
                    ).services.runtime.state.contexts.entries
                    if str(entry.intent.parent_context_id) == context_id
                )
                child = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=str(child_id),
                    predicate=lambda current: any(
                        message.code_run_id is not None
                        for message in current.communication.messages
                    )
                    and not current.code_runs.running
                    and all(run.phase in SETTLED_RUN_PHASES for run in current.runs),
                    what="the child to send its message",
                )
                (sent,) = (
                    message.message_id
                    for message in child.communication.messages
                    if message.code_run_id is not None
                )
                await admit_later_runs_under_another_configuration(host)
        for run in child.runs:
            forget_request_flags(root, run)
        if lost:
            damage_run_configuration(root, child.runs[0])

        async with open_lane_host(root) as host:
            parent = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda current: any(
                    message.message_id == sent
                    for message in current.communication.messages
                ),
                what="the message to arrive",
            )
            (arrived,) = (
                message
                for message in parent.communication.messages
                if message.message_id == sent
            )
            assert arrived.request_flags is not None
            assert arrived.request_flags.sandbox is SandboxMode.READ_ONLY


async def test_native_background_result_restores_its_narrow_request_after_new_input(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (
                code_tool_turn("Count.", _HELD, background=True),
                "It runs.",
                "Still counting.",
                code_tool_turn("Write it.", _write("continued.txt")),
                "Noted.",
            ),
        ) as inference,
        open_lane_host(root) as host,
    ):
        context_id = await _request(
            host, folder, "workspace-write", SandboxMode.READ_ONLY
        )

        async def finished(count: int) -> ContextState:
            return await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: len(snapshot.code_runs.admissions) >= count
                and snapshot.code_runs.active_inference() is None,
                what=f"{count} native Inferences to settle",
            )

        first = await finished(1)
        assert first.runs == ()
        assert (
            first.code_runs.admissions[0].request_flags.sandbox is SandboxMode.READ_ONLY
        )
        assert first.code_runs.running
        asked = await post_directed_message(host, context_id, "Are you there?")
        second = await finished(2)
        first_admission, ordinary = second.code_runs.admissions
        assert ordinary.origin.input_message_id == asked
        assert ordinary.request_flags.sandbox is None
        assert (
            second.inference_configuration(
                ordinary.configuration_ref.sha256
            ).settings.sandbox
            is SandboxMode.WORKSPACE_WRITE
        )
        assert first_admission.lifecycle is not None
        assert first_admission.lifecycle.phase is InferencePhase.SUCCEEDED

        (folder / "release").touch()
        ended = await finished(3)
        assert ended.runs == ()
        continued = ended.code_runs.admissions[-1]
        assert continued.request_flags.sandbox is SandboxMode.READ_ONLY
        assert len(ended.code_runs.settled) == 2
        assert all(
            item.outcome is CodeRunOutcome.SUCCEEDED for item in ended.code_runs.settled
        )
        assert ended.code_runs.settled[-1].value_excerpt == "True"
        assert not (folder / "continued.txt").exists()
        assert _states_refused(inference.received_payloads[-2])


async def test_native_timer_registers_direct_request_flags_without_a_run(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (
                code_tool_turn(
                    "Set a timer.",
                    "await events.subscribe(events.source.timer.after(1.0), name='Check')",
                ),
                "Timer set.",
                code_tool_turn("Write after the timer.", _write("timer.txt")),
                "Noted.",
            ),
        ),
        open_lane_host(root) as host,
    ):
        context_id = await _request(
            host, folder, "workspace-write", SandboxMode.READ_ONLY
        )
        finished = await wait_for_context_state(
            host_server_state(host.app),
            context_id=context_id,
            predicate=lambda current: len(current.code_runs.admissions) >= 2
            and current.code_runs.active_inference() is None,
            what="the native timer's request and its following inference to end",
        )
        assert finished.runs == ()
        _, wake = finished.code_runs.admissions
        assert all(item.origin.run_id is None for item in finished.code_runs.admissions)
        (timer,) = [
            item.subscription
            for item in finished.events.subscriptions
            if item.subscription.name == "Check"
        ]
        assert timer.registered_by_run_id is None
        assert timer.request_flags is not None
        assert timer.request_flags.sandbox is SandboxMode.READ_ONLY
        assert wake.request_flags.sandbox is SandboxMode.READ_ONLY
        assert finished.code_runs.records[-1].run_id is None
        assert finished.code_runs.records[-1].inference_id == wake.origin.operation_id
        assert finished.code_runs.settled[-1].outcome is CodeRunOutcome.SUCCEEDED
        assert finished.code_runs.settled[-1].value_excerpt == "True"
        assert not (folder / "timer.txt").exists()
        address = str(wake.origin.operation_id)
        for resource in ("settings", "permissions"):
            observed = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/inferences/{address}/{resource}"
            )
            assert observed.status_code == 200, observed.text
            assert observed.json()["read_only"] is True
            assert observed.json()["inference_id"] == address
        roots = await host.http.get(
            f"/ui-api/v1/contexts/{context_id}/inferences/{address}/files/roots"
        )
        assert roots.status_code == 200, roots.text
        assert roots.json()["inference_id"] == address
        assert roots.json()["roots"]
        plugins = await host.http.get(
            f"/ui-api/v1/contexts/{context_id}/plugins",
            params={"inference_id": address},
        )
        assert plugins.status_code == 200, plugins.text
        assert plugins.json()["inference_id"] == address
        assert plugins.json()["read_only"] is True
        legacy_plugins = await host.http.get(
            f"/ui-api/v1/contexts/{context_id}/plugins",
            params={"run_id": address},
        )
        assert legacy_plugins.status_code == 200, legacy_plugins.text
        assert legacy_plugins.json()["inference_id"] == address
        assert legacy_plugins.json()["bindings"] == plugins.json()["bindings"]
        conflicting = await host.http.get(
            f"/ui-api/v1/contexts/{context_id}/plugins",
            params={"inference_id": address, "run_id": "different"},
        )
        assert conflicting.status_code == 422, conflicting.text
