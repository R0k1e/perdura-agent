"""An input is refused, and not stored, when a row its answer needs is damaged.

A real Host runs one Workspace and Personal; the model's turns are scripted.
Rows are damaged in the Workspace's store while the Host runs. A message of the
person, a message or a delegation of Personal, a due timer and a changed file
each ask for work of the Workspace. The sender learns the reason, or a
diagnostic states it, and a timer or a file is told once the row reads again.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from time import time

import anyio
import pytest
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    personal_context_id,
)
from helpers.damaged_rows import (
    captured_refusals,
    damaged_as_its_work_is_reminded,
    damaged_rows,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from httpx import Response
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticDraft,
)
from perdura.app.source_supervision import state_source_failure, tell_unavailable
from perdura.infra.persistence.context.layout import (
    context_store_path,
    context_workspace_root,
)
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.events.source_failure import (
    SourceHandling,
    SourceIdentity,
    SourceKind,
)
from perdura.kernel.context.rows import (
    CODE_RUN,
    CONFIGURATION,
    CONFIGURATION_PART,
    INFERENCE,
    INPUT,
    MESSAGE,
    NOTE,
    SECTION_ENTRY,
    TURN,
)
from perdura.primitive.identities import ContextId, OccurredAt

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_POST = "communication.post_message"
_RECEIVE = "work.receive_delegation"
_FIRED = "event.fired"


@pytest.fixture
def refusals(monkeypatch: pytest.MonkeyPatch) -> list[RuntimeDiagnosticDraft]:
    return captured_refusals(monkeypatch)


def _facts(root: Path, context_id: str, column: str, name: str) -> int:
    store = context_store_path(root, ContextId(context_id))
    with closing(sqlite3.connect(store)) as connection:
        (count,) = connection.execute(
            {
                "command": "SELECT COUNT(*) FROM message_log WHERE command_name = ?",
                "fact": "SELECT COUNT(*) FROM message_log WHERE name = ?",
            }[column],
            (name,),
        ).fetchone()
    return int(count)


async def _until_fired(root: Path, context_id: str) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not _facts(root, context_id, "fact", _FIRED):
            await anyio.sleep(0.05)


async def _until_stated(refusals: list[RuntimeDiagnosticDraft]) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not refusals:
            await anyio.sleep(0.05)


async def _post(host: LaneHost, context_id: str, text: str, key: str) -> Response:
    channel = operator_channel_id(ContextId(context_id))
    return await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/{channel}/messages",
        json={"message": text},
        headers=headers(key, key),
    )


@pytest.mark.parametrize(
    "kind",
    [CONFIGURATION, CONFIGURATION_PART, TURN, NOTE, SECTION_ENTRY, MESSAGE],
    ids=lambda kind: kind.name,
)
async def test_a_message_whose_answer_needs_a_damaged_row_is_not_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ["Noted."] * 6):
        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            await converse(host, workspace, "Hello")
            accepted = await _post(host, workspace, "Hello again", "again")
            assert accepted.status_code == 200, accepted.text
            await converse(host, workspace, "And once more")
            stored = _facts(root, workspace, "command", _POST)

            async with damaged_rows(root, workspace, kind.name):
                refused = await _post(host, workspace, "Still there?", "ask")
                assert refused.status_code == 503, refused.text
                detail = refused.json()["detail"]["detail"]
                assert detail.pop("record")["kind"] == kind.name
                assert detail == {
                    "context_id": workspace,
                    "cause": "owner_failed",
                    "failure": "records_invalid",
                    "plugins": [],
                }
                assert _facts(root, workspace, "command", _POST) == stored
                # What was stored before is still acknowledged.
                again = await _post(host, workspace, "Hello again", "again")
                assert again.json() == accepted.json()

            # The refusal took nothing out of service.
            await converse(host, workspace, "Readable again?")


@pytest.mark.parametrize("kind", [INPUT, INFERENCE], ids=lambda kind: kind.name)
async def test_a_damaged_row_that_no_answer_needs_blocks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind
) -> None:
    """The new message is answered, and nothing answered before comes again."""

    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ["Noted."] * 6) as inference:
        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            await converse(host, workspace, "Hello")
            await converse(host, workspace, "Hello again")
            asked = inference.request_count
            inference.answer_when("Still there?", "Yes, I am.")
            async with damaged_rows(root, workspace, kind.name):
                posted = await _post(host, workspace, "Still there?", "ask")
                assert posted.status_code == 200, posted.text
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while (
                        _facts(root, workspace, "fact", "inference.reply_recorded") < 3
                    ):
                        await anyio.sleep(0.05)
                await converse(host, workspace, "One more")
                assert _facts(root, workspace, "fact", "inference.reply_recorded") == 4
            assert inference.request_count == asked + 2


async def test_damaged_code_refuses_the_input_and_leaves_the_rest_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    counts = code_tool_turn("Counting.", "total = 6 * 7", title="Count")
    async with scripted_inference(
        root, monkeypatch, [counts, *["Noted."] * 6]
    ) as inference:
        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            personal = await personal_context_id(host)
            await converse(host, workspace, "Count it")
            stored = _facts(root, workspace, "command", _POST)

            async with damaged_rows(root, workspace, CODE_RUN.name):
                refused = await _post(host, workspace, "Still there?", "ask")
                assert refused.status_code == 503, refused.text
                detail = refused.json()["detail"]["detail"]
                assert detail.pop("record")["kind"] == CODE_RUN.name
                assert detail == {
                    "context_id": workspace,
                    "cause": "owner_failed",
                    "failure": "records_invalid",
                    "plugins": [],
                }
                assert _facts(root, workspace, "command", _POST) == stored

                # Its history is readable, and another Context works on.
                channel = operator_channel_id(ContextId(workspace))
                activity = await host.http.get(
                    f"/ui-api/v1/contexts/{workspace}/channels/{channel}/activity",
                    params={"limit": 50},
                )
                assert activity.status_code == 200, activity.text
                ran = [
                    item["code_run"]["title"]
                    for item in activity.json()["items"]
                    if item["kind"] == "code_run"
                ]
                assert ran == ["Count"]
                inference.answer_when("beside it", "I still answer.")
                await converse(host, personal, "beside it")

            await converse(host, workspace, "Readable again?")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only a canonical Context id is quoted into a fixed program; it runs no shell command.",
)
def _ask(workspace: str):
    return code_tool_turn(
        "Asking the Workspace twice.",
        f"""agent = me.get({workspace!r})
said = []
for ask in (agent.delegate, agent.send):
    try:
        await ask("Count the files")
    except Exception as error:
        said.append(str(error))
assert len(said) == 2, said
assert all("a stored record it needs is damaged" in text for text in said), said
print("both refused")""",
    )


async def test_an_agent_reads_why_the_agent_below_cannot_take_its_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ["Noted."]) as inference:
        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            personal = await personal_context_id(host)
            await converse(host, workspace, "Hello")
            stored = _facts(root, workspace, "command", _POST)
            async with damaged_rows(root, workspace, CONFIGURATION.name):
                inference.answer_when("ask-it", _ask(workspace))
                inference.answer_when("both refused", "It cannot take the request.")
                await converse(host, personal, "ask-it")
            assert _facts(root, workspace, "command", _POST) == stored
            assert _facts(root, workspace, "command", _RECEIVE) == 0
            assert _facts(root, personal, "fact", "work.delegated") == 0


async def test_a_due_timer_waits_until_its_firing_can_be_answered(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refusals: list[RuntimeDiagnosticDraft],
) -> None:
    root = tmp_path / "instance"
    now = OccurredAt(time())

    async def wait_until(_clock: SystemScheduleClock, due_at: OccurredAt) -> None:
        while now < due_at:
            await anyio.sleep(0.02)

    monkeypatch.setattr(SystemScheduleClock, "wait_until", wait_until)
    monkeypatch.setattr(ContextHostRuntime, "command_time", lambda _: now)
    subscribe = code_tool_turn(
        "Subscribing a timer.",
        "await events.subscribe(source=events.source.timer.every(0.5, max_fires=1))",
    )
    async with scripted_inference(root, monkeypatch, [subscribe, *["Noted."] * 6]):
        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            await converse(host, workspace, "Set a timer")
            async with damaged_rows(root, workspace, CONFIGURATION.name):
                now = OccurredAt(time() + 1)
                await _until_stated(refusals)
                assert _facts(root, workspace, "fact", _FIRED) == 0
            (stated,) = refusals
            assert stated.context_id == workspace
            assert "a stored record it needs is damaged" in stated.summary
            await converse(host, workspace, "Readable again?")
            await _until_fired(root, workspace)


async def test_a_changed_file_is_told_after_its_context_reads_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refusals: list[RuntimeDiagnosticDraft],
) -> None:
    root = tmp_path / "instance"
    subscribe = code_tool_turn(
        "Watching a directory.",
        """from pathlib import Path
(Path(me.workspace) / "inbox").mkdir(exist_ok=True)
await events.subscribe(
    source=events.source.file.watch(["inbox/*.txt"], changes=["created"])
)""",
    )
    async with scripted_inference(root, monkeypatch, [subscribe, *["Noted."] * 6]):
        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            await converse(host, workspace, "Watch the inbox")
            inbox = context_workspace_root(root, ContextId(workspace)) / "inbox"
            async with damaged_rows(root, workspace, CONFIGURATION.name):
                (inbox / "one.txt").write_text("arrived", encoding="utf-8")
                await _until_stated(refusals)
                assert _facts(root, workspace, "fact", _FIRED) == 0
            (stated,) = refusals
            assert stated.context_id == workspace
            assert "inbox/one.txt" in stated.summary

        async with open_lane_host(root):
            await _until_fired(root, workspace)


async def test_a_notice_to_a_context_that_cannot_answer_waits_and_ends_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refusals: list[RuntimeDiagnosticDraft],
) -> None:
    """The Host itself writes it, so no sender is there to be refused.

    A notice wakes Personal at once; an Agent below that is done reads it later.
    """

    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ["Noted."] * 6):
        async with open_lane_host(root) as host:
            personal = ContextId(await personal_context_id(host))
            await converse(host, personal, "Hello")
            runtime = host_server_state(host.app).services.runtime
            mailbox = SourceIdentity(kind=SourceKind.EMAIL, name="main")
            async with damaged_rows(root, personal, CONFIGURATION.name):
                await tell_unavailable(
                    runtime, personal, mailbox, occurrence="one", reason="It is down."
                )
                await _until_stated(refusals)
                # Its owner still answers and takes what the Host has to say.
                await state_source_failure(
                    runtime,
                    context_id=personal,
                    source=mailbox,
                    handling=SourceHandling.RESTORED,
                    occurrence="one",
                )
            (stated,) = refusals
            assert stated.context_id == personal
            assert (
                f"a stored record it needs is damaged ({CONFIGURATION.name} "
                in stated.summary
            )
            await converse(host, personal, "Readable again?")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal,
                predicate=lambda state: not state.open_inputs,
                what="the notices to be taken",
            )


async def test_a_reminder_that_meets_a_damaged_row_waits_and_ends_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refusals: list[RuntimeDiagnosticDraft],
) -> None:
    root = tmp_path / "instance"
    leaves_work_open = code_tool_turn(
        "Starting.",
        'item = await work.create("Report", refs=[], done_when="It is sent.")',
        title="Start",
    )
    script = ["Noted.", leaves_work_open, *["Noted."] * 6]
    async with scripted_inference(root, monkeypatch, script):
        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            await converse(host, workspace, "Hello")
            async with damaged_as_its_work_is_reminded(
                root, workspace, CONFIGURATION.name
            ):
                accepted = await _post(host, workspace, "Start the report", "start")
                assert accepted.status_code == 200, accepted.text
                await _until_stated(refusals)
                assert _facts(root, workspace, "fact", "work.idle_reminded") == 1
            (stated,) = refusals
            assert stated.context_id == workspace
            assert (
                f"a stored record it needs is damaged ({CONFIGURATION.name} "
                in stated.summary
            )
            await converse(host, workspace, "Readable again?")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=workspace,
                predicate=lambda state: not state.open_inputs,
                what="the reminder to be taken",
            )
