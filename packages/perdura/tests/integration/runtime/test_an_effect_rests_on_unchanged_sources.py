"""An effect that names its sources commits only while they are unchanged.

Each test drives a native Host with a scripted provider. A CodeRun reads a
source, the test changes it from outside the Agent, and a later call names it
with ``based_on``.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from helpers.conversation_runs import (
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.permissions_preview import run_permissions_preview
from helpers.queued_inference import (
    ExecutePythonTurn,
    code_tool_turn,
    scripted_inference,
)
from helpers.versioned_origin import Page, VersionedOrigin
from perdura.abi.execution.source_version import SourceRead, SourceVersionKind
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.host_egress import http_destination
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.permission import NetworkNamespace, PermissionLevel
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkPhase
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.execution")

_READ_BILL = (
    "from pathlib import Path\n"
    "bill = Path('bill.txt')\n"
    "if not bill.exists():\n"
    "    bill.write_text('total 100')\n"
    "total = bill.read_text()\n"
    "total"
)


def _attempt(call: str) -> str:
    """Act once, and report a refusal as the value the test reads."""

    return (
        "try:\n"
        f"    await {call}\n"
        "    seen = 'done'\n"
        "except StaleSource as stale:\n"
        "    seen = f'stale {stale.reference} | {stale.read} | {stale.current}'\n"
        "except OperationFailed as refused:\n"
        "    seen = f'refused {refused}'\n"
        "seen"
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Sends one fixed text to a Channel, with its ID as quoted data.",
)
def _send(channel: str, text: str, based_on: str) -> str:
    """Send to the Agent's own Channel."""

    return (
        "from perdura.abi.tool.communication_message import send_to_channel\n"
        + _attempt(f"send_to_channel({channel!r}, {text!r}, based_on={based_on})")
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Corrects one fixture file and sends two fixed texts to a Channel.",
)
def _correct_and_send(channel: str) -> str:
    return (
        _READ_BILL
        + "\nbill.write_text('total 150')\n"
        + _send(channel, "First", "[bill]")
        + "\nbill.write_text('total 175')\nfirst = seen\n"
        + _send(channel, "Second", "[bill]")
        + "\nfirst + ' ' + seen"
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Creates one WorkItem, with its goal as quoted data.",
)
def _open(goal: str, based_on: str) -> str:
    return _attempt(
        # An item left open would have the Runtime remind the Agent of it.
        f"(await work.create({goal!r}, done_when='seen', based_on={based_on}))"
        ".cancel(note='seen')"
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Downloads pages of the test origin, with each URL as quoted data.",
)
def _fetch(origin: VersionedOrigin, *names: str) -> str:
    return (
        "".join(
            f"{name} = await web.download({origin.url('/' + name)!r}, "
            f"filename='{name}.txt')\nopen({name}).read()\n"
            for name in names
        )
        + "None"
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Creates one WorkItem for each reference, with each goal as quoted data.",
)
def _open_each(*goals_and_sources: tuple[str, str]) -> str:
    return (
        "outcomes = []\n"
        + "".join(
            _open(goal, f"[{source}]") + "\noutcomes.append(seen.split()[0])\n"
            for goal, source in goals_and_sources
        )
        + "outcomes"
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Creates one WorkItem for each test page, with each URL as quoted data.",
)
def _open_rates(origin: VersionedOrigin, when: str) -> str:
    return _open_each(
        (f"tagged {when}", repr(origin.url("/tagged"))),
        # A downloaded file also stands for its page.
        (f"dated {when}", "dated"),
        (f"plain {when}", repr(origin.url("/plain"))),
    )


async def _settled(host: LaneHost, context: str, count: int) -> ContextState:
    """The complete state once ``count`` CodeRuns have settled."""

    runtime = host_server_state(host.app).services.runtime
    # A Host that just started opens the Context here.
    await runtime.contexts.current(ContextId(context))
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=lambda snapshot: len(snapshot.code_runs.settled) >= count,
        what=f"{count} CodeRuns to settle",
    )
    return await runtime.contexts.snapshot(ContextId(context))


def _value(settlement: CodeRunSettlement) -> str:
    assert settlement.outcome is CodeRunOutcome.SUCCEEDED, settlement.traceback
    return settlement.value_excerpt or ""


def _reads(state: ContextState) -> list[SourceRead]:
    return [
        read for operation in state.operations.operations for read in operation.sources
    ]


def _bill(state: ContextState) -> Path:
    return Path(
        next(read.source for read in _reads(state) if read.source.endswith("bill.txt"))
    )


def _goals(state: ContextState) -> list[str]:
    return [item.goal for item in state.work.items]


def _cards(state: ContextState) -> list[PostedCommunicationMessage]:
    return [
        message
        for message in state.communication.messages
        if isinstance(message.content, InteractionRequestContent)
    ]


def _texts(state: ContextState) -> list[str]:
    return [
        message.content.text
        for message in state.communication.messages
        if isinstance(message.content, TextMessageContent)
    ]


@pytest.mark.anyio
async def test_a_message_resting_on_an_updated_file_is_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(tmp_path, monkeypatch, ()) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            channel = str(operator_channel_id(ContextId(context)))
            inference.load(
                (
                    code_tool_turn("Read.", _READ_BILL),
                    "Read.",
                    code_tool_turn("Pay.", _send(channel, "Pay 100", "['bill.txt']")),
                    "Stale.",
                    code_tool_turn(
                        "Read again and pay.",
                        "total = bill.read_text()\n"
                        + _send(channel, "Pay 120", "['bill.txt']"),
                    ),
                    "Paid.",
                )
            )
            await converse(host, context, "Read the bill")
            before = await _settled(host, context, 1)
            (read,) = _reads(before)
            assert read.version is not None
            assert read.version.kind is SourceVersionKind.DIGEST
            _bill(before).write_text("total 120")

            await converse(host, context, "Pay it")
            refused = await _settled(host, context, 2)
            seen = _value(refused.code_runs.settled[-1])
            assert f"stale {read.source} | {read.version} | digest" in seen
            assert "Pay 100" not in _texts(refused)
            (failed,) = [
                operation
                for operation in refused.operations.operations
                if operation.request.based_on
            ]
            assert failed.outcome is OperationOutcome.FAILED
            assert failed.error is not None
            assert failed.error.code == "stale_source"

            await converse(host, context, "Read it again")
            paid = await _settled(host, context, 3)
            assert "done" in _value(paid.code_runs.settled[-1])
            assert _texts(paid).count("Pay 120") == 1


@pytest.mark.anyio
async def test_an_unchanged_file_lets_one_effect_commit_after_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path, monkeypatch, (code_tool_turn("Read.", _READ_BILL), "Read.")
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Read the bill")
        inference.load(
            (
                code_tool_turn("Pay.", _open("Pay 100", "['bill.txt']")),
                "Paid.",
            )
        )
        async with open_lane_host(tmp_path) as host:
            await converse(host, context, "Pay it")
            state = await _settled(host, context, 2)
            assert "done" in _value(state.code_runs.settled[-1])
            assert _goals(state).count("Pay 100") == 1
            # The comparison asked the model nothing.
            assert len(inference.received_payloads) == 2
        async with open_lane_host(tmp_path) as host:
            reopened = await _settled(host, context, 2)
            assert _goals(reopened).count("Pay 100") == 1


@pytest.mark.anyio
async def test_a_file_changed_while_the_host_was_down_stops_the_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path, monkeypatch, (code_tool_turn("Read.", _READ_BILL), "Read.")
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Read the bill")
            bill = _bill(await _settled(host, context, 1))
        bill.unlink()
        inference.load(
            (
                code_tool_turn("Pay.", _open("Pay 100", "['bill.txt']")),
                "Stale.",
            )
        )
        async with open_lane_host(tmp_path) as host:
            await converse(host, context, "Pay it")
            state = await _settled(host, context, 2)
            seen = _value(state.code_runs.settled[-1])
            assert seen.strip("'").startswith("stale")
            assert seen.strip("'").endswith("| None")
            assert "Pay 100" not in _goals(state)


@pytest.mark.anyio
async def test_a_changed_instruction_stops_what_rested_on_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    complete = (
        "judged = [e for e in me.context.tail if e['kind'] == 'settlement'][0]\n"
        "try:\n"
        "    await item.complete(based_on=[judged])\n"
        "    seen = 'completed'\n"
        "except StaleSource as stale:\n"
        "    seen = f'stale {stale.read} | {stale.current}'\n"
        "seen"
    )
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Judge the bill under the instructions.",
                "item = await work.create('Pay the bill', done_when='paid')\n"
                "await item.start()\n"
                "approved = True\napproved",
            ),
            "Judged.",
            "The instructions changed.",
            code_tool_turn("Finish.", complete),
            "Stopped.",
            # The Runtime reminds the Agent of the open item each time it goes
            # idle: after the judgement, the change and the second message.
            *(["It waits."] * 3),
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Judge the bill")
            state = await _settled(host, context, 1)
            changed = await host.http.patch(
                f"/ui-api/v1/contexts/{context}",
                json={
                    "expected_revision": state.record.revision,
                    "instructions": "Pay nothing above 50",
                },
                headers={"Idempotency-Key": "lower-the-limit"},
            )
            assert changed.status_code == 200, changed.text
            await converse(host, context, "Finish it")
            after = await _settled(host, context, 2)
            assert "stale revision 0 | revision 1" in _value(
                after.code_runs.settled[-1]
            )
            (item,) = after.work.items
            assert item.phase is WorkPhase.ACTIVE


@pytest.mark.anyio
async def test_a_replaced_template_stops_the_delivery_built_from_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    deliver = (
        "try:\n"
        "    await item.complete(files=['letter.txt'], based_on=['bill.txt'])\n"
        "    seen = 'completed'\n"
        "except StaleSource as stale:\n"
        "    seen = 'stale'\n"
        "seen"
    )
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Write the letter from the template.",
                _READ_BILL + "\n"
                "item = await work.create('Write the letter', done_when='written')\n"
                "await item.start()\n"
                "Path('letter.txt').write_text(f'Dear reader: {total}')",
            ),
            "Written.",
            # One answer after each delivery, and one for each time the Runtime
            # reminds the idle Agent of the open item before the next message.
            *(["Noted."] * 4),
        ),
    ) as inference:
        inference.answer_when("Deliver it", code_tool_turn("Deliver.", deliver))
        inference.answer_when(
            "Use the new template",
            code_tool_turn(
                "Write it again and deliver.",
                "Path('letter.txt').write_text(f'Dear reader: {bill.read_text()}')\n"
                + deliver,
            ),
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Write the letter")
            template = _bill(await _settled(host, context, 1))
            replacement = template.with_name("replacement.txt")
            replacement.write_text("total 200")
            os.replace(replacement, template)

            await converse(host, context, "Deliver it")
            stopped = await _settled(host, context, 2)
            assert "stale" in _value(stopped.code_runs.settled[-1])
            (item,) = stopped.work.items
            assert item.phase is WorkPhase.ACTIVE
            assert item.results == ()
            assert stopped.resources.records == ()

            await converse(host, context, "Use the new template")
            delivered = await _settled(host, context, 3)
            assert "completed" in _value(delivered.code_runs.settled[-1])
            (item,) = delivered.work.items
            assert item.phase is WorkPhase.COMPLETED
            assert [read.source for read in item.sources] == [str(template)]


@pytest.mark.anyio
async def test_code_that_rewrote_its_own_source_may_act_on_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(tmp_path, monkeypatch, ()) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            channel = str(operator_channel_id(ContextId(context)))
            inference.load(
                (
                    code_tool_turn(
                        "Read, rewrite and send twice.",
                        _correct_and_send(channel),
                    ),
                    "Sent.",
                )
            )
            await converse(host, context, "Correct the bill")
            state = await _settled(host, context, 1)
            assert "done done" in _value(state.code_runs.settled[-1])


@pytest.mark.anyio
async def test_concurrent_code_is_held_to_the_version_it_read_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(tmp_path, monkeypatch, ()) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)

            def reader(text: str) -> ExecutePythonTurn:
                return code_tool_turn(
                    text,
                    f"mine = {text!r}\n"
                    "seen_total = bill.read_text()\n"
                    f"ready_{text}.set()\n"
                    f"await go_{text}.wait()\n" + _open(text, "[bill]"),
                    background=True,
                    notify="never",
                )

            inference.load(
                (
                    code_tool_turn(
                        "Prepare.",
                        _READ_BILL + "\nimport asyncio\n"
                        "ready_old, go_old = asyncio.Event(), asyncio.Event()\n"
                        "ready_new, go_new = asyncio.Event(), asyncio.Event()\nNone",
                    ),
                    reader("old"),
                    code_tool_turn(
                        "Change the bill under the first reader.",
                        "await ready_old.wait()\nbill.write_text('total 130')\nNone",
                    ),
                    reader("new"),
                    code_tool_turn(
                        "Let both act.",
                        "await ready_new.wait()\ngo_old.set()\ngo_new.set()\nNone",
                    ),
                    "Both acted.",
                )
            )
            await converse(host, context, "Read it twice")
            state = await _settled(host, context, 5)
            values = [_value(item) for item in state.code_runs.settled]
            assert sum("stale" in value for value in values) == 1
            assert "old" not in _goals(state)
            assert _goals(state).count("new") == 1


@pytest.mark.anyio
async def test_a_page_is_compared_by_the_version_it_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with VersionedOrigin() as origin:
        dated = "Mon, 01 Dec 2025 10:00:00 GMT"
        origin.pages["/tagged"] = Page(b"rate 1", {"ETag": '"one"'})
        origin.pages["/dated"] = Page(b"rate 1", {"Last-Modified": dated})
        origin.pages["/plain"] = Page(b"rate 1")
        async with scripted_inference(tmp_path, monkeypatch, ()) as inference:
            run_permissions_preview(tmp_path)
            async with open_lane_host(tmp_path) as host:
                context = await personal_context_id(host)
                inference.load(
                    (
                        code_tool_turn(
                            "Fetch.", _fetch(origin, "tagged", "dated", "plain")
                        ),
                        "Fetched.",
                        code_tool_turn("Act.", _open_rates(origin, "before")),
                        "Acted.",
                        code_tool_turn("Act again.", _open_rates(origin, "after")),
                        "Stopped.",
                    )
                )
                await converse(host, context, "Fetch the rates")
                fetched = await _settled(host, context, 1)
                kinds = {
                    read.source: None if read.version is None else read.version.kind
                    for read in _reads(fetched)
                    if "://" in read.source
                }
                assert kinds == {
                    origin.url("/tagged"): SourceVersionKind.ETAG,
                    origin.url("/dated"): SourceVersionKind.MODIFIED,
                    origin.url("/plain"): None,
                }
                # Loading a Plugin's own files is not a read the code made.
                assert {
                    Path(read.source).name
                    for read in _reads(fetched)
                    if "://" not in read.source
                } == {"tagged.txt", "dated.txt", "plain.txt"}
                await converse(host, context, "Act on them")
                acted = await _settled(host, context, 2)
                assert _value(acted.code_runs.settled[-1]) == (
                    "['done', 'done', 'refused']"
                )
                assert origin.statuses.count(304) == 2

                origin.pages["/tagged"] = Page(b"rate 2", {"ETag": '"two"'})
                origin.pages["/dated"] = Page(
                    b"rate 2", {"Last-Modified": "Tue, 02 Dec 2025 10:00:00 GMT"}
                )
                await converse(host, context, "Act on them again")
                stopped = await _settled(host, context, 3)
                assert _value(stopped.code_runs.settled[-1]) == (
                    "['stale', 'stale', 'refused']"
                )
                assert not any("after" in text for text in _goals(stopped))


@pytest.mark.anyio
async def test_a_page_that_cannot_be_compared_stops_the_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with VersionedOrigin() as origin:
        names = ("removed", "silent")
        for name in names:
            origin.pages[f"/{name}"] = Page(b"rate 1", {"ETag": '"one"'})
        async with scripted_inference(
            tmp_path,
            monkeypatch,
            (
                code_tool_turn("Fetch.", _fetch(origin, *names)),
                "Fetched.",
                code_tool_turn(
                    "Act.",
                    _open_each(
                        *((name, repr(origin.url(f"/{name}"))) for name in names)
                    ),
                ),
                "Stopped.",
            ),
        ):
            run_permissions_preview(tmp_path)
            async with open_lane_host(tmp_path) as host:
                context = await personal_context_id(host)
                await converse(host, context, "Fetch the rates")
                await _settled(host, context, 1)
                del origin.pages["/removed"]
                origin.pages["/silent"] = Page(b"rate 1")
                await converse(host, context, "Act on them")
                state = await _settled(host, context, 2)
                # A removed page changed; one without a version cannot be told.
                assert _value(state.code_runs.settled[-1]) == "['stale', 'refused']"
                assert _goals(state) == []


@pytest.mark.anyio
async def test_code_that_read_more_than_is_recorded_cannot_be_cited_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn("Open the folder.", _READ_BILL),
            "Opened.",
            code_tool_turn(
                "Read many files.",
                "for index in range(1100):\n    Path(f'{index}.txt').read_text()\nNone",
            ),
            "Read.",
            code_tool_turn(
                "Act on all of it, then on one file.",
                "scan = [e for e in me.context.tail if e['kind'] == 'settlement'][-1]\n"
                + _open("all", "[scan]")
                + "\nwhole = seen.split()[0]\n"
                + _open("last", "['1099.txt']")
                + "\n[whole, seen.split()[0]]",
            ),
            "Acted.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Open the folder")
            folder = _bill(await _settled(host, context, 1)).parent
            for index in range(1100):
                (folder / f"{index}.txt").write_text(str(index))
            await converse(host, context, "Read them all")
            read = await _settled(host, context, 2)
            _value(read.code_runs.settled[-1])
            await converse(host, context, "Act on them")
            state = await _settled(host, context, 3)
            assert _value(state.code_runs.settled[-1]) == "['refused', 'done']"
            assert _goals(state) == ["last"]


@pytest.mark.anyio
async def test_a_read_is_recorded_while_another_thread_resolves_a_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resolving a path probes the file system without reading a source.

    Only the thread that resolves it is exempt from the record.
    """

    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Read beside a thread that resolves a path.",
                "import os, threading\n"
                "resolving, finish = threading.Event(), threading.Event()\n"
                "class Held:\n"
                "    def __fspath__(self):\n"
                "        resolving.set()\n"
                "        finish.wait()\n"
                "        return '.'\n"
                "resolver = threading.Thread(\n"
                "    target=os.path.realpath, args=(Held(),), daemon=True)\n"
                "resolver.start()\n"
                "resolving.wait()\n" + _READ_BILL + "\nfinish.set()\nresolver.join()",
            ),
            "Read.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Read the bill")
            state = await _settled(host, context, 1)
            _value(state.code_runs.settled[-1])
            assert [Path(read.source).name for read in _reads(state)] == ["bill.txt"]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Asks for one fixture endpoint, with its requirement as quoted data.",
)
def _send_and_ask() -> str:
    requirement = network_endpoint_requirement(
        http_destination("https://rates.example/"),
        instance_id=LOCAL_INSTANCE_ID,
        namespace=NetworkNamespace.TASK,
        level=PermissionLevel.READ_WRITE,
    ).model_dump(mode="json")
    return (
        f"asked = [{{'requirements': [{requirement!r}], 'reason': 'Fetch it'}}]\n"
        "rests = {'based_on': ['bill.txt']}\n"
        "outcomes = []\n"
        "for act in (\n"
        "    lambda: me.dashboard.send('Pay 100', files=['letter.txt'], **rests),\n"
        "    lambda: me.dashboard.request_approval(asked, **rests),\n"
        "    lambda: me.dashboard.request_confirmation('Pay?', 'Pay 100', **rests),\n"
        "):\n"
        "    try:\n"
        "        await act()\n"
        "        outcomes.append('done')\n"
        "    except StaleSource:\n"
        "        outcomes.append('stale')\n"
        "outcomes"
    )


@pytest.mark.anyio
async def test_a_file_message_and_a_card_rest_on_their_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Write the letter.",
                _READ_BILL + "\nPath('letter.txt').write_text(total)",
            ),
            "Written.",
            code_tool_turn("Send it and ask.", _send_and_ask()),
            "Stopped.",
            code_tool_turn(
                "Send it from the new bill.",
                "Path('letter.txt').write_text(bill.read_text())\n"
                "await me.dashboard.send(\n"
                "    'Pay 200', files=['letter.txt'], based_on=['bill.txt'])\n"
                "'sent'",
            ),
            "Sent.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            closed = await host.http.patch(
                "/ui-api/v1/settings/instance",
                json={"execution": {"network": False}},
                headers={"Idempotency-Key": "close-the-network"},
            )
            assert closed.status_code == 200, closed.text
            await converse(host, context, "Write the letter")
            _bill(await _settled(host, context, 1)).write_text("total 200")

            await converse(host, context, "Send it")
            stopped = await _settled(host, context, 2)
            assert (
                _value(stopped.code_runs.settled[-1]) == "['stale', 'stale', 'stale']"
            )
            assert "Pay 100" not in _texts(stopped)
            assert _cards(stopped) == []
            assert stopped.resources.records == ()

            await converse(host, context, "Send the new one")
            sent = await _settled(host, context, 3)
            assert "sent" in _value(sent.code_runs.settled[-1])
            (message,) = (
                posted
                for posted in sent.communication.messages
                if getattr(posted.content, "text", None) == "Pay 200"
            )
            assert [item.name for item in message.attachments] == ["letter.txt"]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Opens one workspace on a fixture folder, with its path as quoted data.",
)
def _open_folder(folder: Path) -> str:
    return _attempt(
        f"workspace.open('Pay the bill', folder={str(folder)!r}, based_on=['bill.txt'])"
    )


@pytest.mark.anyio
async def test_a_source_that_changes_while_a_person_decides_stops_the_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    folder = tmp_path / "project"
    folder.mkdir()
    instance = tmp_path / "instance"
    async with scripted_inference(
        instance,
        monkeypatch,
        (
            code_tool_turn("Read the bill.", _READ_BILL),
            "Read.",
            code_tool_turn("Open the folder.", _open_folder(folder), background=True),
            "I asked about the folder.",
            "The bill changed.",
        ),
    ):
        async with open_lane_host(instance) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Read the bill")
            bill = _bill(await _settled(host, context, 1))
            await post_directed_message(host, context, "Open my project")
            asked = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: bool(_cards(state))
                or len(state.code_runs.settled) > 1,
                what="the folder card",
            )
            (card,) = _cards(asked)
            bill.write_text("total 200")
            answered = await host.http.post(
                f"/api/v1/contexts/{context}/channels/messages/respond",
                json={
                    "channel_id": str(card.channel_id),
                    "reply_to_message_id": str(card.message_id),
                    "response": {"intent": "approval", "decision": "approve"},
                },
                headers=headers("answer-the-card", "answer-the-card"),
            )
            assert answered.status_code == 200, answered.text
            state = await _settled(host, context, 2)
            assert _value(state.code_runs.settled[-1]).strip("'").startswith("stale")
            contexts = host_server_state(host.app).services.runtime.state.contexts
            assert [
                entry
                for entry in contexts.entries
                if entry.intent.workspace_folder is not None
            ] == []
