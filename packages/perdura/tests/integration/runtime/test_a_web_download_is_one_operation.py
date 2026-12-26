"""One web download is one Operation, and a file is whole or it is not there.

A local origin holds a body until the test releases it. The Agent's code, the
Host, its store, its files and the process that is killed are real.
"""

from __future__ import annotations

import asyncio
import errno
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from multiprocessing.connection import Connection
from pathlib import Path

import aiosqlite
import anyio
import pytest
from helpers.context_view import ContextView
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.inference_phases import SETTLED_PHASES
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    WAIT_FOR_RESULT_SECONDS,
    QueuedInferenceServer,
    code_tool_turn,
    configure_local_provider,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.streaming_origin import StreamingOrigin, block_payload
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.syscall import OperationOutcome
from perdura.app.context_runtime_queries import (
    ContextRuntimeQueries,
    PermissionRevision,
)
from perdura.infra.persistence.context.layout import (
    context_shared_root,
    context_store_path,
)
from perdura.infra.runtime.effects.running import EffectRow
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import OperationEnd
from perdura.kernel.syscall.messages import CALL_END_MESSAGE_NAMES
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import IdempotencyKey, PublicContextControlRequest
from returns.result import Success

pytestmark = pytest.mark.anyio

_DOWNLOAD = "web.download"
_BLOCK = 65536
_GATED = f"/gated?count=2&size={_BLOCK}"


@dataclass(frozen=True)
class _Workspace:
    """An Agent at work, whose messages each name the code that answers them."""

    host: LaneHost
    inference: QueuedInferenceServer
    root: Path
    context_id: str

    async def run(self, marker: str, code: str) -> None:
        self.inference.answer_when(
            marker, code_tool_turn("Run it.", code, wait=WAIT_FOR_RESULT_SECONDS)
        )
        await post_directed_message(self.host, self.context_id, marker)

    async def once(self, predicate, what: str) -> ContextView:
        return await wait_for_context_state(
            host_server_state(self.host.app),
            context_id=self.context_id,
            predicate=predicate,
            what=what,
        )

    async def ended(self, count: int) -> tuple[ContextView, CodeRunSettlement]:
        """The state after `count` CodeRuns, the last of which succeeded."""

        state = await self.once(
            lambda view: len(view.code_run_ends) >= count
            and not view.open_code_runs
            and all(fact.phase in SETTLED_PHASES for fact in view.inference_facts),
            f"CodeRun {count} to end",
        )
        end = state.code_run_ends[count - 1]
        assert end.outcome is CodeRunOutcome.SUCCEEDED, end.traceback
        return state, end

    async def nothing_open(self) -> ContextView:
        return await self.once(lambda view: not view.open_operations, "the end")

    async def disable_web(self) -> None:
        path = f"/ui-api/v1/contexts/{self.context_id}/plugins"
        current = await self.host.http.get(path)
        disabled = await self.host.http.patch(
            f"{path}/tool-web/binding",
            json={
                "expected_revision": current.json()["revision"],
                "decision": "disable",
            },
            headers={"Idempotency-Key": "disable-tool-web"},
        )
        assert disabled.status_code == 200, disabled.text


@asynccontextmanager
async def _model(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[QueuedInferenceServer]:
    with QueuedInferenceServer(["Noted."] * 8) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        yield inference


@asynccontextmanager
async def _workspace_of(
    root: Path, inference: QueuedInferenceServer
) -> AsyncIterator[_Workspace]:
    async with open_lane_host(root) as host:
        created = await host.http.post(
            "/api/v1/contexts",
            headers=headers("downloads", "downloads"),
            json={
                "instructions": "Keep the sheets.",
                "spec": {"model_id": SCRIPTED_MODEL_ID, "mcp_servers": []},
            },
        )
        assert created.status_code == 200, created.text
        yield _Workspace(host, inference, root, str(created.json()["context_id"]))


@asynccontextmanager
async def _workspace(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Workspace]:
    async with (
        _model(root, monkeypatch) as inference,
        _workspace_of(root, inference) as work,
    ):
        yield work


def _downloads(state: ContextView) -> list[NativeOperationRecord]:
    return [item for item in state.operations if item.request.name == _DOWNLOAD]


def _files(root: Path, context_id: str) -> dict[str, bytes]:
    folder = context_shared_root(root, ContextId(context_id)) / "downloads"
    return (
        {path.name: path.read_bytes() for path in folder.iterdir()}
        if folder.exists()
        else {}
    )


def _written_so_far(root: Path, context_id: str) -> bool:
    """Whether some of a file is written that is not whole yet."""

    files = _files(root, context_id)
    return any(name.endswith(".part") and body for name, body in files.items())


def _recorded_ends(root: Path, context_id: str) -> list[str]:
    names = {str(name) for name in CALL_END_MESSAGE_NAMES}
    with sqlite3.connect(context_store_path(root, ContextId(context_id))) as database:
        return [
            str(message_id)
            for message_id, name in database.execute(
                "SELECT message_id, name FROM message_log"
            )
            if name in names
        ]


async def _first_block(origin: StreamingOrigin) -> None:
    assert await anyio.to_thread.run_sync(
        origin.first_block_written.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
    )


async def _appears(path: Path) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not path.exists():
            await anyio.sleep(0.02)


def _start(origin: StreamingOrigin) -> str:
    return (
        f"download = await web.download({origin.url(_GATED)!r}, "
        "filename='sheet.bin').handle()\nNone"
    )


async def test_a_download_ends_once_however_it_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancel, timeout, failure and a whole body each end it, and only one does."""

    with StreamingOrigin() as origin:
        code = f"""
import asyncio
from pathlib import Path

async def ended(handle):
    try:
        return Path(await handle).name, Path(await handle).stat().st_size
    except (OperationCancelled, OperationTimedOut, OperationFailed) as error:
        return type(error).__name__, str(error)

async def cancels(handle):
    return (await handle.cancel())['status'] == 'cancelled'

cancelled = web.download({origin.url(_GATED)!r}, filename='cancelled.bin')
assert await cancels(cancelled)
name, text = await ended(cancelled)
assert name == 'OperationCancelled', text
assert f"Web download {{cancelled.download_id!r}} was cancelled" in text, text
assert not await cancels(cancelled)

late = web.download({origin.url(_GATED)!r}, filename='late.bin', timeout=0.5)
name, text = await ended(late)
assert name == 'OperationTimedOut', text
assert f"Web download {{late.download_id!r}} ran out of time" in text, text
assert not await cancels(late)

name, text = await ended(web.download({origin.url("/missing")!r}))
assert name == 'OperationFailed', text

big = web.download({origin.url("/blocks?count=4&size=1024")!r}, max_bytes=2048)
name, text = await ended(big)
assert name == 'OperationFailed', text

whole = web.download({origin.url("/hello")!r}, filename='whole.txt')
assert await ended(whole) == ('whole.txt', 5)
assert not await cancels(whole)

for index in range(12):
    url = {origin.url("/hello")!r} + '?race=' + str(index)
    handle = web.download(url, filename=f'race-{{index}}.txt')
    won, first = await asyncio.gather(cancels(handle), ended(handle))
    assert (first[0] == 'OperationCancelled') is won, (won, first)
    assert await ended(handle) == first
"""
        root = tmp_path / "instance"
        async with _workspace(root, monkeypatch) as work:
            await work.run("fetch-the-sheets", code)
            state, _ = await work.ended(1)
    downloads = _downloads(state)
    assert len(downloads) == 17
    assert [item.outcome for item in downloads[:5]] == [
        OperationOutcome.CANCELLED,
        OperationOutcome.TIMED_OUT,
        OperationOutcome.FAILED,
        OperationOutcome.FAILED,
        OperationOutcome.SUCCEEDED,
    ]
    missing, large = (item.error for item in downloads[2:4])
    assert missing is not None and "404" in missing.developer.summary
    assert large is not None and "larger than max_bytes" in large.developer.summary
    assert missing.code == large.code == "web_download_failed"
    # Every end in the log is the end of its own Operation: none has a second.
    assert sorted(_recorded_ends(root, work.context_id)) == sorted(
        str(operation.terminal_message_id) for operation in state.operations
    )
    # A stopped download leaves nothing, and a whole one is all there.
    files = _files(root, work.context_id)
    whole = [item for item in downloads if item.outcome is OperationOutcome.SUCCEEDED]
    assert len(files) == len(whole)
    assert set(files.values()) == {b"hello"}
    assert max(origin.asked.values()) <= 2


async def test_a_cancelled_download_no_longer_says_that_it_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = aiosqlite.Connection.commit

    async def slow_commit(database: aiosqlite.Connection) -> None:
        await anyio.sleep(0.05)
        await commit(database)

    with StreamingOrigin() as origin:
        async with _workspace(tmp_path / "instance", monkeypatch) as work:
            await work.run("start-the-sheet", _start(origin))
            await work.ended(1)
            await _first_block(origin)
            monkeypatch.setattr(aiosqlite.Connection, "commit", slow_commit)
            await work.run(
                "stop-the-sheet",
                """
assert (await download.cancel())['status'] == 'cancelled'
state = await download.state()
assert state['outcome'] == 'cancelled', state
""",
            )
            await work.ended(2)


async def test_downloads_do_not_need_the_plugin_that_started_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With Web switched off, code still reads, waits for and cancels its own."""

    root = tmp_path / "instance"
    with StreamingOrigin() as origin:
        code = f"""
import asyncio
from pathlib import Path

async def told(name):
    while not (Path(me.agentdir) / name).exists():
        await asyncio.sleep(0.02)

done = await web.download({origin.url("/hello")!r}, filename='done.txt').handle()
await done
waited = await web.download({origin.url(_GATED)!r}, filename='sheet.bin').handle()
stopped = await web.download({origin.url(_GATED)!r}, filename='not.bin').handle()
(Path(me.agentdir) / 'started').touch()
await told('web-is-off')
assert (await done.state())['outcome'] == 'succeeded'
assert Path(await done).read_bytes() == b'hello'
assert (await stopped.cancel())['status'] == 'cancelled'
assert (await stopped.state())['outcome'] == 'cancelled'
(Path(me.agentdir) / 'stopped').touch()
assert Path(await waited).stat().st_size == {2 * _BLOCK}
"""
        async with _workspace(root, monkeypatch) as work:
            await work.run("fetch-the-sheets", code)
            shared = context_shared_root(root, ContextId(work.context_id))
            await _appears(shared / "started")
            await work.disable_web()
            (shared / "web-is-off").touch()
            await _appears(shared / "stopped")
            origin.release.set()
            await work.ended(1)
    files = _files(root, work.context_id)
    assert files == {"done.txt": b"hello", "sheet.bin": block_payload(2 * _BLOCK)}


async def test_a_finished_download_is_read_after_its_code_and_by_the_next_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    read = """
from pathlib import Path
state = await download.state()
assert state['outcome'] == 'succeeded', state
assert 'gone' not in repr(download) and 'unknown' not in repr(download)
(Path(await download).name, Path(await download).stat().st_size)
"""
    with StreamingOrigin() as origin:
        async with _model(root, monkeypatch) as inference:
            async with _workspace_of(root, inference) as work:
                await work.run("start-the-sheet", _start(origin))
                await work.ended(1)
                origin.release.set()
                await work.nothing_open()
                await work.run("read-the-sheet", read)
                _, end = await work.ended(2)
                assert end.value_excerpt == f"('sheet.bin', {2 * _BLOCK})"
            async with open_lane_host(root) as host:
                again = _Workspace(host, inference, root, work.context_id)
                await again.run("read-it-again", read)
                _, end = await again.ended(3)
                assert end.value_excerpt == f"('sheet.bin', {2 * _BLOCK})"
    assert origin.asked == {_GATED: 1}


async def test_a_file_whose_end_cannot_be_recorded_leaves_the_download_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    end = EffectRow.end

    async def refuse_the_result(self: EffectRow, ended: OperationEnd) -> None:
        call = self.unrecorded
        if (
            ended.outcome is OperationOutcome.SUCCEEDED
            and call is not None
            and call.request.request.name == _DOWNLOAD
        ):
            raise RuntimeError("the store is full")
        await end(self, ended)

    monkeypatch.setattr(EffectRow, "end", refuse_the_result)
    with StreamingOrigin() as origin:
        async with _workspace(tmp_path / "instance", monkeypatch) as work:
            await work.run(
                "fetch-the-sheet",
                f"""
try:
    await web.download({origin.url("/hello")!r})
    raise AssertionError('no result was recorded')
except OperationOutcomeUnknown as error:
    assert 'may or may not have taken effect' in str(error), str(error)
""",
            )
            state, _ = await work.ended(1)
    (download,) = _downloads(state)
    assert download.outcome is OperationOutcome.OUTCOME_UNKNOWN
    assert origin.asked == {"/hello": 1}


async def test_a_full_disk_fails_the_download_and_leaves_nothing_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    revision = ContextRuntimeQueries.permission_revision

    def fill_up(
        self: ContextRuntimeQueries, context_id: ContextId
    ) -> PermissionRevision:
        if _written_so_far(root, str(context_id)):
            raise OSError(errno.ENOSPC, "No space left on device")
        return revision(self, context_id)

    monkeypatch.setattr(ContextRuntimeQueries, "permission_revision", fill_up)
    with StreamingOrigin() as origin:
        async with _workspace(root, monkeypatch) as work:
            await work.run(
                "fetch-the-sheet",
                f"""
try:
    await web.download({origin.url(f"/blocks?count=4&size={_BLOCK}")!r})
    raise AssertionError('the disk was full')
except OperationFailed:
    pass
""",
            )
            state, _ = await work.ended(1)
    (download,) = _downloads(state)
    assert download.outcome is OperationOutcome.FAILED
    assert download.error is not None
    assert "No space left on device" in download.error.developer.summary
    assert _files(root, work.context_id) == {}


async def test_a_read_only_sandbox_set_meanwhile_still_lets_the_file_arrive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Agent's own folder stays writable in every mode, so no rule stops this."""

    root = tmp_path / "instance"
    with StreamingOrigin() as origin:
        async with _workspace(root, monkeypatch) as work:
            await work.run("start-the-sheet", _start(origin))
            await work.ended(1)
            await _first_block(origin)
            changed = await work.host.http.patch(
                "/ui-api/v1/settings/instance",
                json={"execution": {"sandbox": "read-only", "approval": "never"}},
                headers={"Idempotency-Key": "read-only"},
            )
            assert changed.status_code == 200, changed.text
            origin.release.set()
            state = await work.nothing_open()
    (download,) = _downloads(state)
    assert download.outcome is OperationOutcome.SUCCEEDED
    assert _files(root, work.context_id) == {"sheet.bin": block_payload(2 * _BLOCK)}


async def test_two_downloads_of_one_name_keep_their_own_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    with StreamingOrigin() as origin:
        async with _workspace(root, monkeypatch) as work:
            await work.run("start-the-sheet", _start(origin))
            await work.ended(1)
            await _first_block(origin)
            await work.run(
                "fetch-the-same-name",
                f"""
from pathlib import Path
other = Path(await web.download({origin.url("/hello")!r}, filename='sheet.bin'))
assert other.read_bytes() == b'hello'
None
""",
            )
            await work.ended(2)
            origin.release.set()
            await work.run(
                "read-both",
                f"""
first = Path(await download)
assert first != other and other.read_bytes() == b'hello'
assert first.stat().st_size == {2 * _BLOCK}
""",
            )
            await work.ended(3)
    files = _files(root, work.context_id)
    assert set(files) == {"sheet.bin", "sheet-1.bin"}
    assert set(files.values()) == {b"hello", block_payload(2 * _BLOCK)}


async def test_a_paused_context_still_gets_the_file_it_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    with StreamingOrigin() as origin:
        async with _workspace(root, monkeypatch) as work:
            await work.run("start-the-sheet", _start(origin))
            state, _ = await work.ended(1)
            await _first_block(origin)
            paused = await work.host.sdk.contexts.pause(
                SdkContextId(work.context_id),
                PublicContextControlRequest(
                    expected_revision=state.record.control_revision
                ),
                idempotency_key=IdempotencyKey("pause-while-loading"),
            )
            assert isinstance(paused, Success), paused
            origin.release.set()
            state = await work.nothing_open()
    (download,) = _downloads(state)
    assert download.outcome is OperationOutcome.SUCCEEDED
    assert _files(root, work.context_id) == {"sheet.bin": block_payload(2 * _BLOCK)}


async def test_closing_its_context_ends_a_download_and_leaves_nothing_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    with StreamingOrigin() as origin:
        async with _workspace(root, monkeypatch) as work:
            await work.run("start-the-sheet", _start(origin))
            state, _ = await work.ended(1)
            await _first_block(origin)
            archived = await work.host.http.post(
                f"/api/v1/workspaces/{work.context_id}:archive",
                params={"wait_for_archived": "true"},
                headers=headers("archive", "archive"),
                json={"expected_revision": state.record.revision},
            )
            assert archived.status_code == 200, archived.text
            closed = await work.once(
                lambda view: view.record.lifecycle is ContextLifecycle.CLOSED,
                "the Context to close",
            )
    (download,) = _downloads(closed)
    assert download.outcome is OperationOutcome.OUTCOME_UNKNOWN
    ends = _recorded_ends(root, work.context_id)
    assert ends.count(str(download.terminal_message_id)) == 1
    assert _files(root, work.context_id) == {}


async def test_a_stopped_host_leaves_the_download_unknown_and_nothing_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    with StreamingOrigin() as origin:
        async with _model(root, monkeypatch) as inference:
            async with _workspace_of(root, inference) as work:
                await work.run("start-the-sheet", _start(origin))
                await work.ended(1)
                await _first_block(origin)
            assert _files(root, work.context_id) == {}
            async with open_lane_host(root) as host:
                again = _Workspace(host, inference, root, work.context_id)
                state = await again.nothing_open()
    (download,) = _downloads(state)
    assert download.outcome is OperationOutcome.OUTCOME_UNKNOWN
    ends = _recorded_ends(root, work.context_id)
    assert ends.count(str(download.terminal_message_id)) == 1
    assert origin.asked == {_GATED: 1}


_BOUND_EACH_CALL = """
from perdura.abi.execution.context import ExecutionContextSettingsPatch
await workspace.settings.configure(
    ExecutionContextSettingsPatch(operation_timeout=1.0), reason='Bound each call'
)
"""


@pytest.mark.parametrize("stopped", ["the code", "the Host"])
async def test_a_wait_past_every_limit_ends_at_once_when_it_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stopped: str
) -> None:
    """The origin answers only afterwards, so nothing but the stop ends the wait."""

    root = tmp_path / "instance"
    with StreamingOrigin() as origin:
        async with _model(root, monkeypatch) as inference:
            async with _workspace_of(root, inference) as work:
                awaits = f"await web.download({origin.url(_GATED)!r}, filename='a.bin')"
                await work.run("await-the-sheet", _BOUND_EACH_CALL + awaits)
                waiting = await work.once(
                    lambda view: len(view.open_operations) == 2, "the code to wait"
                )
                await anyio.sleep(2)
                if stopped == "the code":
                    cancelled = await work.host.sdk.contexts.cancel(
                        SdkContextId(work.context_id),
                        PublicContextControlRequest(
                            expected_revision=waiting.record.control_revision
                        ),
                        idempotency_key=IdempotencyKey("stop-this-code"),
                    )
                    assert isinstance(cancelled, Success), cancelled
                    ended = await work.once(
                        lambda view: bool(view.code_run_ends)
                        and len(view.open_operations) == 1,
                        "the code and its wait to end",
                    )
                    assert ended.code_run_ends[0].outcome is CodeRunOutcome.CANCELLED
                    (download,) = ended.open_operations
                    assert download.request.name == _DOWNLOAD
                    origin.release.set()
                    await work.nothing_open()
                    whole = {"a.bin": block_payload(2 * _BLOCK)}
                    assert _files(root, work.context_id) == whole
            if stopped == "the Host":
                assert not origin.release.is_set()
                assert _files(root, work.context_id) == {}


def _killed_in_a_download(root: Path, connection: Connection, cut: str) -> None:
    """Hold the Host while the file is half written, or once it is whole."""

    url = (root.parent / "url").read_text()
    revision = ContextRuntimeQueries.permission_revision
    end = EffectRow.end

    def before_a_write(
        self: ContextRuntimeQueries, context_id: ContextId
    ) -> PermissionRevision:
        if cut == "half written" and _written_so_far(root, str(context_id)):
            hold_host_at_cut(connection, b"half written")
        return revision(self, context_id)

    async def before_the_end(self: EffectRow, ended: OperationEnd) -> None:
        if _files(root, str(self.context_id)):
            hold_host_at_cut(connection, b"whole")
        await end(self, ended)

    async def run() -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(
                ContextRuntimeQueries,
                "permission_revision",
                before_a_write,
            )
            monkeypatch.setattr(EffectRow, "end", before_the_end)
            async with _workspace(root, monkeypatch) as work:
                (root.parent / "context").write_text(work.context_id)
                await work.run(
                    "fetch-the-sheet",
                    f"await web.download({url!r}, filename='sheet.bin')",
                )
                await work.ended(1)
        raise AssertionError(f"The download missed its cut: {cut}")

    asyncio.run(run())


@pytest.mark.parametrize("cut", ["half written", "whole"])
async def test_a_killed_host_never_shows_half_a_file(tmp_path: Path, cut: str) -> None:
    """The next Host removes what was half written, before anybody downloads."""

    root = tmp_path / "instance"
    path = f"/blocks?count=4&size={_BLOCK}"
    with StreamingOrigin() as origin:
        (tmp_path / "url").write_text(origin.url(path))
        await kill_host_at_cut(_killed_in_a_download, root, cut)
        context_id = (tmp_path / "context").read_text()
        # A half-written body never carries the name of the finished file.
        whole = {"sheet.bin": block_payload(4 * _BLOCK)} if cut == "whole" else {}
        shown = {
            name: body
            for name, body in _files(root, context_id).items()
            if not name.startswith(".")
        }
        assert shown == whole
        async with open_lane_host(root) as host:
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda view: not view.running_code
                and not view.open_operations,
                what="the interrupted download to end",
            )
            assert _files(root, context_id) == whole
    (download,) = _downloads(state)
    assert download.outcome is OperationOutcome.OUTCOME_UNKNOWN
    assert origin.asked == {path: 1}
