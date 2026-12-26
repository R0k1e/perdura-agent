"""Damage in the stored state of one Context stops only that Context."""

import errno
import json
import os
import shutil
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import anyio
import perdura.infra.persistence.instance.generation_upgrade_runner as upgrade_runner
import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    personal_context_id,
    post_directed_message,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.lost_lookup import lose_a_lookup
from helpers.queued_inference import (
    QueuedInferenceServer,
    code_tool_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.wire_recording_origin import WireRecordingOrigin
from perdura.abi.json import JsonObject
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
)
from perdura.contracts.config.models import RuntimeCheckStatus
from perdura.infra.persistence.context.layout import (
    context_store_path,
    context_store_root,
)
from perdura.infra.persistence.instance.store_layout import store_resources_root
from perdura.infra.persistence.message_log.format_identity import (
    PERSISTENCE_FORMAT_REVISION,
)
from perdura.infra.setup.runtime_checks import instance_store_check
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.rows import CONFIGURATION, CONTEXT
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

# The revision the grounded write upgrade starts from.
# An Instance the released v0.1.4 left: Personal delegated to one Workspace.
_RELEASED = (
    Path(__file__).parents[2] / "fixtures/persisted/released_step_work_1/delegated"
)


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
    state = await view_context(
        host_server_state(host.app).services.runtime.contexts, ContextId(context_id)
    )
    admission = state.active_inference
    assert admission is not None
    return admission


def _damage_row(root: Path, context_id: ContextId, kind: str, key: str) -> None:
    store = context_store_path(root, context_id)
    with closing(sqlite3.connect(store)) as connection, connection:
        damaged = connection.execute(
            "UPDATE object SET body = X'7b7d' WHERE kind = ? AND key = ?",
            (kind, key),
        )
        assert damaged.rowcount == 1


def _configuration(root: Path, admission: InferenceAdmission) -> None:
    """Leave the admitted configuration unreadable. No Host may be running."""

    _damage_row(
        root,
        admission.context_id,
        CONFIGURATION.name,
        admission.configuration_ref.sha256,
    )


def _metadata(root: Path, admission: InferenceAdmission) -> None:
    _damage_row(root, admission.context_id, CONTEXT.name, str(admission.context_id))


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


def _lookups(root: Path, admission: InferenceAdmission) -> None:
    """A killed Host's store that lost one lookup from one of its two copies."""

    lose_a_lookup(context_store_path(root, admission.context_id))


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
        (_lookups, "records_invalid"),
    ],
)


async def _listed(host: LaneHost, plane: str) -> tuple[set[str], list[JsonObject]]:
    """The identities a public list gives, and what it names as unavailable."""

    answer = await host.http.get(f"/api/v1/{plane}")
    assert answer.status_code == 200, answer.text
    listed = answer.json()
    # An answer without damage has the released fields and no other.
    assert listed.get("unavailable") != []
    key = "context_id" if plane == "contexts" else "workspace_id"
    return {item[key] for item in listed["items"]}, listed.get("unavailable", [])


def _damaged_record(
    damage: Callable[[Path, InferenceAdmission], None], admission: InferenceAdmission
) -> dict[str, object]:
    """What a refusal adds when one row is the cause; a broken store names none."""

    keys = {
        _configuration: (CONFIGURATION, admission.configuration_ref.sha256),
        _metadata: (CONTEXT, str(admission.context_id)),
    }
    if damage not in keys:
        return {}
    kind, key = keys[damage]
    return {"record": {"kind": kind.name, "key": key}}


def _cause(
    context_id: str, failure: str, record: dict[str, object] | None = None
) -> dict[str, object]:
    return {
        **(record or {}),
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
            assert await _listed(host, "contexts") == ({personal, workspace}, [])
            assert await _listed(host, "workspaces") == ({workspace}, [])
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
            assert refused.json()["detail"]["detail"] == _cause(
                workspace, failure, _damaged_record(damage, admission)
            )
            for plane, sound in (("contexts", {personal}), ("workspaces", set())):
                items, (named,) = await _listed(host, plane)
                assert items == sound
                assert named == {
                    **_cause(workspace, failure),
                    "parent_context_id": personal,
                    "layer": "workspace",
                    "title": named["title"],
                    "unavailable_context_id": workspace,
                }
                assert named["title"]
            # The Dashboard's lists name it in the same words.
            activity = await host.http.post("/ui-api/v1/activity/query", json={})
            assert activity.status_code == 200, activity.text
            assert activity.json()["unavailable"] == [named]
            assert personal in {
                item["context_id"] for item in activity.json()["sources"]
            }
            assert workspace not in {
                item["context_id"] for item in activity.json()["items"]
            }
            targets = await host.http.get(
                f"/ui-api/v1/contexts/{personal}/permissions/objects"
            )
            assert targets.status_code == 200, targets.text
            assert targets.json()["unavailable"] == [named]
            # It can still be named by a rule: nothing about it was taken back.
            assert workspace in {
                item.get("context_id")
                for item in targets.json()["objects"]
                if item["kind"] == "context"
            }
            results = await host.http.get(
                f"/ui-api/v1/contexts/{workspace}/workspace-results"
            )
            assert results.status_code == 200, results.text
            assert results.json()["items"] == []
            assert results.json()["unavailable"] == [named]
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

    The saved configuration of one of its own Inferences is no declaration, and
    no declaration is found by a lookup: the workspace goes on answering then.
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
            assert refused.json()["detail"]["detail"] == _cause(
                personal, failure, _damaged_record(damage, admission)
            )
            row = await _row(host, workspace)
            assert row["availability"] == "available"
            if damage in {_configuration, _lookups}:
                await converse(host, workspace, "Still there?")
            else:
                channel = operator_channel_id(ContextId(workspace))
                posted = await host.http.post(
                    f"/api/v1/contexts/{workspace}/channels/{channel}/messages",
                    json={"message": "Still there?"},
                    headers=headers("ask-workspace", "ask-workspace"),
                )
                assert posted.status_code == 503, posted.text
                assert posted.json()["detail"]["detail"] == _cause(
                    personal, failure, _damaged_record(damage, admission)
                )
            settings = await host.http.get("/ui-api/v1/settings/instance")
            assert settings.status_code == 200, settings.text
            assert [fault.context_id for fault in owner_faults] == [personal]
        assert _stored(root, personal) == before


def _store_format(root: Path, context_id: str) -> int:
    store = context_store_path(root, ContextId(context_id))
    with closing(sqlite3.connect(store)) as connection:
        (revision,) = connection.execute("PRAGMA user_version").fetchone()
    return int(revision)


def _released_instance(root: Path) -> tuple[str, str]:
    """Copy an Instance the released v0.1.4 left; return Personal and its Workspace."""

    shutil.copytree(_RELEASED / "instance", root)
    identities = json.loads((_RELEASED / "identities.json").read_text())
    personal = str(identities["personal_id"])
    (workspace,) = (str(owner) for owner in identities["workspace_ids"])
    for owner in (personal, workspace):
        # The fixture's empty owned directories have no tracked files.
        directory = context_store_root(root, ContextId(owner))
        for name in ("workspace", "shared", "resources"):
            (directory / name).mkdir(exist_ok=True)
    return personal, workspace


def _unreadable_operations(root: Path, context_id: str) -> None:
    """Records the upgrade step reads that do not parse, nor match their digest."""

    store = context_store_path(root, ContextId(context_id))
    with closing(sqlite3.connect(store)) as connection, connection:
        damaged = connection.execute(
            "UPDATE actor_state_record SET payload_json = '{]' "
            "WHERE partition = 'context.operation'"
        )
        assert damaged.rowcount


def _subscriptions_without_their_registration(root: Path, context_id: str) -> None:
    """The log lost the facts that say when each subscription began."""

    store = context_store_path(root, ContextId(context_id))
    with closing(sqlite3.connect(store)) as connection, connection:
        lost = connection.execute(
            "DELETE FROM message_log WHERE name = 'event.subscription_registered'"
        )
        assert lost.rowcount


@pytest.mark.parametrize(
    "damage", [_unreadable_operations, _subscriptions_without_their_registration]
)
async def test_a_store_that_cannot_be_upgraded_stops_only_its_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner_faults: list[RuntimeDiagnosticDraft],
    damage: Callable[[Path, str], None],
) -> None:
    """The other stores take the new format; that one keeps its own until it reads."""

    root = tmp_path / "instance"
    personal, workspace = _released_instance(root)
    async with scripted_inference(root, monkeypatch, ["Noted."] * 6):
        # Configuring the provider opened and upgraded every store; the
        # Workspace's goes back to what the release wrote.
        store = context_store_path(root, ContextId(workspace))
        store.write_bytes(
            (_RELEASED / "instance" / store.relative_to(root)).read_bytes()
        )
        assert _store_format(root, workspace) == 1
        readable = _stored(root, workspace)
        damage(root, workspace)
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


async def test_a_readonly_context_directory_stops_only_its_context_during_upgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner_faults: list[RuntimeDiagnosticDraft],
) -> None:
    """A read-only Context directory fails only that Context and opens once writable."""

    root = tmp_path / "instance"
    personal, workspace = _released_instance(root)
    store = context_store_path(root, ContextId(workspace))
    store_dir = store.parent
    before = _stored(root, workspace)
    assert before is not None

    async with scripted_inference(root, monkeypatch, ["Noted."] * 6):
        # Configuring the provider upgraded every store; return the Workspace
        # store to what v0.1.4 wrote and lock its directory read-only with an
        # abandoned reservation file inside it.
        store.write_bytes(before)
        residue = store_dir / ".domain.db.abcdefgh.provisioning"
        residue.write_bytes(b"abandoned")
        assert _store_format(root, workspace) == 1
        os.chmod(store, 0o400)
        os.chmod(store_dir, 0o500)
        try:
            async with open_lane_host(root) as host:
                await converse(host, personal, "Still there?")
                row = await _row(host, workspace)
                assert row["availability"] == "unavailable"
                assert row["unavailable_cause"] == "owner_failed"
                assert row["unavailable_failure"] == "store_failed"
                refused = await host.http.get(f"/ui-api/v1/contexts/{workspace}")
                assert refused.status_code == 503, refused.text
                assert refused.json()["detail"]["detail"] == _cause(
                    workspace, "store_failed"
                )
                assert [fault.context_id for fault in owner_faults] == [workspace]
            assert _stored(root, workspace) == before
            assert _store_format(root, workspace) == 1
            assert _store_format(root, personal) == PERSISTENCE_FORMAT_REVISION
        finally:
            os.chmod(store_dir, 0o700)
            os.chmod(store, 0o600)

        async with open_lane_host(root) as host:
            await converse(host, workspace, "Back again?")
            assert (await _row(host, workspace))["availability"] == "available"
        assert not residue.exists()
        assert _store_format(root, workspace) == PERSISTENCE_FORMAT_REVISION


async def test_an_enospc_on_one_context_store_stops_only_that_context_during_upgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner_faults: list[RuntimeDiagnosticDraft],
) -> None:
    """ENOSPC on one Context store leaves sibling Contexts open and recovers once gone."""

    root = tmp_path / "instance"
    personal, workspace = _released_instance(root)
    store = context_store_path(root, ContextId(workspace))
    before = _stored(root, workspace)
    assert before is not None

    async with scripted_inference(root, monkeypatch, ["Noted."] * 6):
        store.write_bytes(before)
        assert _store_format(root, workspace) == 1
        original_publish = upgrade_runner.publish_message_log_upgrade
        fail_workspace = True

        def publish_with_enospc(source: Path, *, plan) -> None:
            if fail_workspace and source == store:
                raise OSError(errno.ENOSPC, "No space left on device", str(source))
            original_publish(source, plan=plan)

        monkeypatch.setattr(
            upgrade_runner, "publish_message_log_upgrade", publish_with_enospc
        )

        async with open_lane_host(root) as host:
            await converse(host, personal, "Still there?")
            row = await _row(host, workspace)
            assert row["availability"] == "unavailable"
            assert row["unavailable_cause"] == "owner_failed"
            assert row["unavailable_failure"] == "store_failed"
            assert [fault.context_id for fault in owner_faults] == [workspace]
        assert _stored(root, workspace) == before
        assert _store_format(root, workspace) == 1

        fail_workspace = False
        async with open_lane_host(root) as host:
            await converse(host, workspace, "Space is back?")
            assert (await _row(host, workspace))["availability"] == "available"
        assert _store_format(root, workspace) == PERSISTENCE_FORMAT_REVISION


async def test_an_agent_reads_that_a_saved_result_is_lost_and_works_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    with WireRecordingOrigin() as origin:
        fetch = f"pending = web.request('GET', {origin.url('/large')!r})\nawait pending"
        async with scripted_inference(
            root, monkeypatch, (code_tool_turn("Read it.", fetch), "Done.")
        ) as inference:
            async with open_lane_host(root) as host:
                context_id = await personal_context_id(host)
                await converse(host, context_id, "Read the page")
            values = store_resources_root(
                context_store_root(root, ContextId(context_id))
            )
            for value in values.rglob("*"):
                if value.is_file():
                    value.unlink()

            inference.load(
                (
                    code_tool_turn(
                        "Look again.",
                        "try:\n    await pending\n"
                        "except Exception as error:\n    print('READ', error)",
                    ),
                    "It is lost.",
                )
            )
            async with open_lane_host(root) as host:
                before = len(inference.received_payloads)
                await converse(host, context_id, "Look at it again")
                prompt, answered = map(
                    json.dumps, inference.received_payloads[before : before + 2]
                )
    assert "The saved content is lost: its file is gone" in prompt
    read = answered.rsplit("READ", 1)[-1]
    assert "a stored record it needs is damaged (operation " in read
