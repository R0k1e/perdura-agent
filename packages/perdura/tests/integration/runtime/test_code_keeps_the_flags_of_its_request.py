"""Code runs under the security flags of the request that started it.

An operator can state a sandbox for one new Agent's opening request. Code that
request submits may write where that sandbox allows, whatever the Instance's
own setting is, also once the request goes on after its context was full or
after something it started has come back. The next request runs under the
Instance's setting again, at once, even while the first one's code still runs.
"""

import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import post_directed_message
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
    request_text,
    scripted_inference,
)
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.contracts.public.context_creation import (
    ContextCreateRequest,
    ContextCreateSpec,
)
from perdura.kernel.context.code_run_state import (
    CodeRunOutcome,
    CodeRunSettlement,
    InferenceAdmission,
    InferencePhase,
)
from perdura.sdk import IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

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


def _inferences(state: ContextView) -> tuple[InferenceAdmission, ...]:
    """The Context's Inferences in admission order."""

    return tuple(item for item in state.inferences if item.lifecycle)


def _all_ended(state: ContextView) -> bool:
    return all(
        item.lifecycle is not None and item.lifecycle.phase is not InferencePhase.QUEUED
        for item in _inferences(state)
    )


def _sandbox(state: ContextView, inference: InferenceAdmission) -> SandboxMode:
    """The sandbox an Inference's code works under."""

    stated = inference.request_flags.sandbox
    if stated is not None:
        return stated
    return state.configuration_of(inference).settings.sandbox


async def _requests(host: LaneHost, context_id: str, count: int) -> ContextView:
    """Wait for this many Inferences to end, whatever code still runs."""

    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda current: len(_inferences(current)) >= count
        and _all_ended(current),
        what=f"{count} requests to be answered",
    )


async def _settled(host: LaneHost, context_id: str, count: int) -> str | None:
    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda current: len(current.code_run_ends) >= count
        and _all_ended(current),
        what=f"CodeRun {count} and its request to end",
    )
    ended = state.code_run_ends[count - 1]
    assert ended.outcome is CodeRunOutcome.SUCCEEDED, ended.traceback
    return ended.value_excerpt


async def _ended_as(host: LaneHost, context_id: str, title: str) -> str | None:
    """What the CodeRun of this title returned, whenever it ran."""

    def ends(state: ContextView) -> list[CodeRunSettlement]:
        return [
            end
            for run in state.code_runs
            if run.title == title
            and (end := state.code_run_end(run.code_run_id)) is not None
        ]

    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda current: bool(ends(current)) and _all_ended(current),
        what=f"CodeRun {title!r} and its request to end",
    )
    [ended] = ends(state)
    assert ended.outcome is CodeRunOutcome.SUCCEEDED, ended.traceback
    return ended.value_excerpt


def _states_refused(payload: object) -> list[bool]:
    """Whether code may not write its folder, each time the request says it."""

    return [
        "me.workspace allowed" not in line
        for line in request_text(payload).splitlines()
        if line.startswith("# write: ")
    ]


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
        # Each request states what its own code met: at the start, and once
        # after it when that has changed.
        later = [refused] if later_refused is refused else [refused, later_refused]
        assert [_states_refused(item) for item in inference.received_payloads] == [
            [refused],
            [refused],
            later,
            later,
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
            predicate=lambda current: len(_inferences(current)) == 3,
            what="the full inference, its Maintenance and the one that goes on",
        )
        assert [item.maintenance for item in _inferences(state)] == [
            False,
            True,
            False,
        ]
        assert continued == str(refused)
        assert (folder / "first.txt").exists() is not refused
        assert (folder / "continued.txt").exists() is not refused
        assert _states_refused(inference.received_payloads[3])[-1] is refused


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
        assert _states_refused(inference.received_payloads[2])[-1] is refused


@_NARROWED_OR_WIDENED
async def test_a_timer_works_under_the_flags_of_the_request_that_set_it(
    tmp_path: Path,
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    instance_sandbox: str,
    requested: SandboxMode,
    refused: bool,
) -> None:
    root = tmp_path / "instance"
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (
                execute_python_turn("Set the timers.", _FIRES),
                "They are set.",
                "Noted.",
            ),
        ) as inference,
        open_lane_host(root) as host,
    ):
        # Either timer may fire while the code that set it still settles, so
        # what each one started is named, not counted.
        inference.answer_when(
            "event.fired",
            code_tool_turn("Write it.", _write("fired.txt"), title="Write it"),
        )
        context_id = await _request(host, folder, instance_sandbox, requested)
        assert await _ended_as(host, context_id, "Ledger") == str(refused)
        assert (folder / "action.txt").exists() is not refused
        assert await _ended_as(host, context_id, "Write it") == str(refused)
        assert (folder / "fired.txt").exists() is not refused


async def test_a_question_is_answered_while_narrower_code_runs(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
        (held,) = answered.running_code
        assert refusal is not None
        assert f"CodeRun {held.code_run_id}" in refusal
        assert "Count lines" in refusal
        assert not (folder / "during.txt").exists()
        # What the model read about its permissions is what its code met.
        assert _states_refused(inference.received_payloads[2])[-1]
        (folder / "release").touch()
        assert await _settled(host, context_id, 2) == "True"
        await _requests(host, context_id, 3)
        await post_directed_message(host, context_id, "Write it now")
        assert await _settled(host, context_id, 3) == "False"
        assert (folder / "after.txt").exists()


async def test_narrower_code_stays_narrow_beside_wider_code(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
        assert answered.running_code
        assert [item.name for item in folder.iterdir()] == ["kept.txt"]
        # The wider code goes on as it started.
        (folder / "release").touch()
        assert await _settled(host, context_id, 2) == "False"
        assert (folder / "held.txt").exists()


async def test_a_child_agent_works_under_the_flags_of_the_work_that_asks(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
            child = await view_context(runtime, child_id)
            assert _inferences(child)
            assert {_sandbox(child, item) for item in _inferences(child)} == {
                SandboxMode.READ_ONLY
            }


async def test_a_message_of_a_child_stays_within_the_work_that_sent_it(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The child speaks unasked, after its read-only work is done and wider work came."""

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
            asked = len(_inferences(await _requests(host, context_id, 1)))
            await post_directed_message(host, context_id, "Are you there?")
            answered = await _requests(host, context_id, asked + 1)
            assert (
                _sandbox(answered, _inferences(answered)[-1])
                is SandboxMode.WORKSPACE_WRITE
            )
            (folder / "release").touch()
            told = await _requests(host, context_id, asked + 2)
            assert told.messages[-1].request_flags is not None
            assert _sandbox(told, _inferences(told)[-1]) is SandboxMode.READ_ONLY


async def test_native_background_result_restores_its_narrow_request_after_new_input(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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

        async def finished(count: int) -> ContextView:
            return await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: len(snapshot.inferences) >= count
                and snapshot.active_inference is None,
                what=f"{count} native Inferences to settle",
            )

        first = await finished(1)
        assert first.inferences[0].request_flags.sandbox is SandboxMode.READ_ONLY
        assert first.running_code
        asked = await post_directed_message(host, context_id, "Are you there?")
        second = await finished(2)
        first_admission, ordinary = second.inferences
        assert ordinary.origin.input_message_id == asked
        assert ordinary.request_flags.sandbox is None
        assert (
            second.configuration_of(ordinary).settings.sandbox
            is SandboxMode.WORKSPACE_WRITE
        )
        assert first_admission.lifecycle is not None
        assert first_admission.lifecycle.phase is InferencePhase.SUCCEEDED

        (folder / "release").touch()
        ended = await finished(3)
        continued = ended.inferences[-1]
        assert continued.request_flags.sandbox is SandboxMode.READ_ONLY
        assert len(ended.code_run_ends) == 2
        assert all(
            item.outcome is CodeRunOutcome.SUCCEEDED for item in ended.code_run_ends
        )
        assert ended.code_run_ends[-1].value_excerpt == "True"
        assert not (folder / "continued.txt").exists()
        assert _states_refused(inference.received_payloads[-2])[-1]


async def test_native_timer_registers_direct_request_flags_without_a_run(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
            predicate=lambda current: len(current.inferences) >= 2
            and current.active_inference is None,
            what="the native timer's request and its following inference to end",
        )
        _, wake = finished.inferences
        assert all(item.origin.run_id is None for item in finished.inferences)
        (timer,) = [
            item.subscription
            for item in finished.subscriptions
            if item.subscription.name == "Check"
        ]
        assert timer.registered_by_run_id is None
        assert timer.request_flags is not None
        assert timer.request_flags.sandbox is SandboxMode.READ_ONLY
        assert wake.request_flags.sandbox is SandboxMode.READ_ONLY
        assert finished.code_runs[-1].run_id is None
        assert finished.code_runs[-1].inference_id == wake.origin.operation_id
        assert finished.code_run_ends[-1].outcome is CodeRunOutcome.SUCCEEDED
        assert finished.code_run_ends[-1].value_excerpt == "True"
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
