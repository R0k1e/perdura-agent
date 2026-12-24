"""Damage in the stored state of one Context stops only that Context."""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    personal_context_id,
    post_directed_message,
)
from helpers.first_version_store import (
    remove_grounded_write_projection,
    remove_pending_event_projection,
    remove_work_terminal_projection,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    code_tool_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
)
from perdura.contracts.config.models import RuntimeCheckStatus
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.format_identity import (
    PERSISTENCE_FORMAT_REVISION,
)
from perdura.infra.setup.runtime_checks import instance_store_check
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.partitions.configuration import CONTEXT_RUN_CONFIGURATION
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

# The revision the grounded write upgrade starts from.
_BEFORE_GROUNDED_WRITES = 4


@pytest.fixture
def owner_faults(monkeypatch: pytest.MonkeyPatch) -> list[RuntimeDiagnosticDraft]:
    faults: list[RuntimeDiagnosticDraft] = []
    publish = BindableRuntimeDiagnosticSink.publish

    def capture(sink, diagnostic):
        if diagnostic.code is RuntimeDiagnosticCode.CONTEXT_OWNER_FAILED:
            faults.append(diagnostic)
        publish(sink, diagnostic)

    monkeypatch.setattr(BindableRuntimeDiagnosticSink, "publish", capture)
    return faults


async def _interrupted_inference(
    host: LaneHost, inference: QueuedInferenceServer, context_id: str
) -> InferenceAdmission:
    """An Inference whose model request has no answer when the Host stops."""

    inference.hold_first_response()
    await post_directed_message(host, context_id, "Work on this")
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not inference.first_response_requested.is_set():
            await anyio.sleep(0.02)
    state = await host_server_state(host.app).services.runtime.contexts.current(
        ContextId(context_id)
    )
    admission = state.code_runs.active_inference()
    assert admission is not None
    return admission


def _configuration(root: Path, admission: InferenceAdmission) -> None:
    """Leave the admitted configuration unreadable. No Host may be running."""

    store = context_store_path(root, admission.context_id)
    with closing(sqlite3.connect(store)) as connection, connection:
        damaged = connection.execute(
            "UPDATE actor_state_record SET payload_json = '{}' "
            "WHERE partition = ? AND record_key = ?",
            (
                CONTEXT_RUN_CONFIGURATION.partition.value,
                str(CONTEXT_RUN_CONFIGURATION.key(admission.configuration_ref.sha256)),
            ),
        )
        assert damaged.rowcount == 1


def _metadata(root: Path, admission: InferenceAdmission) -> None:
    store = context_store_path(root, admission.context_id)
    with closing(sqlite3.connect(store)) as connection, connection:
        damaged = connection.execute(
            "UPDATE actor_state_record SET payload_json = '{}' "
            "WHERE partition = 'context.metadata' AND record_key = ?",
            ("record\0singleton",),
        )
        assert damaged.rowcount == 1


def _bytes(root: Path, admission: InferenceAdmission) -> None:
    context_store_path(root, admission.context_id).write_bytes(b"not a store" * 99)


def _pages(root: Path, admission: InferenceAdmission) -> None:
    """A store whose first page reads and whose later pages do not."""

    store = context_store_path(root, admission.context_id)
    with closing(sqlite3.connect(store)) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        (size,) = connection.execute("PRAGMA page_size").fetchone()
    content = store.read_bytes()
    store.write_bytes(content[:size] + b"\xff" * (len(content) - size))


def _empty(root: Path, admission: InferenceAdmission) -> None:
    context_store_path(root, admission.context_id).write_bytes(b"")


def _absent(root: Path, admission: InferenceAdmission) -> None:
    context_store_path(root, admission.context_id).unlink()


async def _row(host: LaneHost, context_id: str) -> dict[str, object]:
    directory = await host.http.get("/ui-api/v1/workspaces")
    assert directory.status_code == 200, directory.text
    (row,) = (
        item for item in directory.json()["items"] if item["context_id"] == context_id
    )
    return row


_DAMAGES = pytest.mark.parametrize(
    ("damage", "failure"),
    [
        (_configuration, "records_invalid"),
        (_metadata, "records_invalid"),
        (_bytes, "store_failed"),
        (_pages, "store_failed"),
        (_empty, "store_failed"),
        (_absent, "store_failed"),
    ],
)


def _cause(context_id: str, failure: str) -> dict[str, object]:
    return {
        "context_id": context_id,
        "cause": "owner_failed",
        "failure": failure,
        "plugins": [],
    }


def _stored(root: Path, context_id: str) -> bytes | None:
    store = context_store_path(root, ContextId(context_id))
    return store.read_bytes() if store.exists() else None


@_DAMAGES
async def test_a_damaged_workspace_stops_alone_with_its_cause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner_faults: list[RuntimeDiagnosticDraft],
    damage: Callable[[Path, InferenceAdmission], None],
    failure: str,
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ["Noted."] * 6) as inference:
        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            personal = await personal_context_id(host)
            admission = await _interrupted_inference(host, inference, workspace)
        inference.release_first_response()
        damage(root, admission)
        before = _stored(root, workspace)
        # `perdura status` names the damage its check reads, and passes.
        check = instance_store_check(root)
        assert check.status is RuntimeCheckStatus.OK
        assert (check.reason is not None) == (
            damage in {_metadata, _bytes, _pages, _empty}
        )

        async with open_lane_host(root) as host:
            await converse(host, personal, "Still there?")
            row = await _row(host, workspace)
            assert row["availability"] == "unavailable"
            assert row["unavailable_cause"] == "owner_failed"
            assert row["unavailable_failure"] == failure
            refused = await host.http.get(f"/ui-api/v1/contexts/{workspace}")
            assert refused.status_code == 503, refused.text
            assert refused.json()["detail"]["detail"] == _cause(workspace, failure)
            # One failure, however often the Context is asked for.
            assert [fault.context_id for fault in owner_faults] == [workspace]
        assert _stored(root, workspace) == before


@_DAMAGES
async def test_a_damaged_personal_context_leaves_the_host_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner_faults: list[RuntimeDiagnosticDraft],
    damage: Callable[[Path, InferenceAdmission], None],
    failure: str,
) -> None:
    """Its workspaces stay readable, but new work needs its declarations.

    The person sees the cause and can change the Instance, and no other Personal
    Context takes its place.
    """

    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ["Noted."] * 6) as inference:
        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            personal = await personal_context_id(host)
            admission = await _interrupted_inference(host, inference, personal)
        inference.release_first_response()
        damage(root, admission)
        before = _stored(root, personal)

        async with open_lane_host(root) as host:
            refused = await host.http.get("/ui-api/v1/personal-context")
            assert refused.status_code == 503, refused.text
            assert refused.json()["detail"]["detail"] == _cause(personal, failure)
            row = await _row(host, workspace)
            assert row["availability"] == "available"
            channel = operator_channel_id(ContextId(workspace))
            posted = await host.http.post(
                f"/api/v1/contexts/{workspace}/channels/{channel}/messages",
                json={"message": "Still there?"},
                headers=headers("ask-workspace", "ask-workspace"),
            )
            assert posted.status_code == 503, posted.text
            assert posted.json()["detail"]["detail"] == _cause(personal, failure)
            settings = await host.http.get("/ui-api/v1/settings/instance")
            assert settings.status_code == 200, settings.text
            assert [fault.context_id for fault in owner_faults] == [personal]
        assert _stored(root, personal) == before


def _store_format(root: Path, context_id: str) -> int:
    store = context_store_path(root, ContextId(context_id))
    with closing(sqlite3.connect(store)) as connection:
        (revision,) = connection.execute("PRAGMA user_version").fetchone()
    return int(revision)


def _written_by_the_previous_format(root: Path, context_id: str) -> None:
    """Mark a store as written by the format before grounded write versions.

    The steps to the current format rewrite the records they read, and leave
    alone what they do not need to change.
    """

    store = context_store_path(root, ContextId(context_id))
    with closing(sqlite3.connect(store)) as connection, connection:
        remove_grounded_write_projection(connection)
        remove_pending_event_projection(connection)
        remove_work_terminal_projection(connection)
        connection.execute(f"PRAGMA user_version = {_BEFORE_GROUNDED_WRITES}")


def _unreadable_operations(root: Path, context_id: str) -> None:
    """Records the upgrade step reads that do not parse, nor match their digest."""

    store = context_store_path(root, ContextId(context_id))
    with closing(sqlite3.connect(store)) as connection, connection:
        damaged = connection.execute(
            "UPDATE actor_state_record SET payload_json = '{]' "
            "WHERE partition = 'context.operation'"
        )
        assert damaged.rowcount


async def test_a_store_that_cannot_be_upgraded_stops_only_its_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner_faults: list[RuntimeDiagnosticDraft],
) -> None:
    """The other stores take the new format; that one keeps its own until it reads."""

    root = tmp_path / "instance"
    turns = [
        code_tool_turn(
            "Create a workspace file and subscribe to a timer.",
            "from pathlib import Path\n"
            "(Path(me.workspace) / 'proof.txt').write_text('proof')\n"
            "await events.subscribe(source=events.source.timer.every(3600.0, max_fires=2))",
        ),
        *(["Noted."] * 6),
    ]
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            personal = await personal_context_id(host)
            await converse(host, workspace, "Work on this")
        for context_id in (workspace, personal):
            _written_by_the_previous_format(root, context_id)
        readable = _stored(root, workspace)
        _unreadable_operations(root, workspace)
        damaged = _stored(root, workspace)

        async with open_lane_host(root) as host:
            await converse(host, personal, "Still there?")
            row = await _row(host, workspace)
            assert row["availability"] == "unavailable"
            assert row["unavailable_failure"] == "store_failed"
            refused = await host.http.get(f"/ui-api/v1/contexts/{workspace}")
            assert refused.status_code == 503, refused.text
            assert refused.json()["detail"]["detail"] == _cause(
                workspace, "store_failed"
            )
            assert [fault.context_id for fault in owner_faults] == [workspace]
        assert _stored(root, workspace) == damaged
        assert _store_format(root, personal) == PERSISTENCE_FORMAT_REVISION

        # Repaired, the store reads again and is upgraded at the next start.
        assert readable is not None
        context_store_path(root, ContextId(workspace)).write_bytes(readable)
        async with open_lane_host(root) as host:
            await converse(host, workspace, "Back again?")
            assert (await _row(host, workspace))["availability"] == "available"
        assert _store_format(root, workspace) == PERSISTENCE_FORMAT_REVISION
