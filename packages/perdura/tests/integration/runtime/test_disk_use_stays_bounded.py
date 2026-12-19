"""A Context keeps only the values and environment its state needs on disk.

An unreferenced Python value is pruned by the Context's own execution loop
while the values its committed records reference survive Host restarts. An
archived workspace leaves its venv behind an install record and gets it back
when it is restored.
"""

from __future__ import annotations

import json
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import converse, permitted_workspace_context
from helpers.host_context_observation import PARK_PROGRAM, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    context_store_root,
    context_workspace_root,
    runtime_environment_root,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
    context_python_values_root,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.execution.python_value import (
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueSlot,
    PythonValueUnavailable,
)
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId, OccurredAt, RunId

pytestmark = pytest.mark.contract_family("runtime.namespace")

_RUN_LONG_STDOUT = execute_python_turn(
    "Keep a stdout longer than the observation bound.",
    """session = await shell.new_session()
spawned = session.spawn(
    ["python", "-c", "import sys; sys.stdout.write('y' * 33001)"]
)
completed = await spawned
await session.close()
"""
    # Parked, the workspace stays open: Perdura closes one that returned, at a
    # time this test does not decide.
    + PARK_PROGRAM,
)


def _value_names(store_root: Path, context_id: ContextId) -> frozenset[str]:
    root = context_python_values_root(context_store_root(store_root, context_id))
    if not root.is_dir():
        return frozenset()
    return frozenset(
        child.name for child in root.iterdir() if not child.name.startswith(".")
    )


def _manifest_checksums(store_root: Path, context_id: ContextId) -> dict[str, str]:
    root = context_python_values_root(context_store_root(store_root, context_id))
    return {
        name: json.loads((root / name / "manifest.json").read_text(encoding="utf-8"))[
            "checksum"
        ]
        for name in _value_names(store_root, context_id)
    }


async def _until(condition, what: str) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not condition():
            await anyio.sleep(0.05)
    assert condition(), what


@pytest.mark.anyio
async def test_an_unreferenced_value_is_pruned_and_referenced_ones_survive_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    store_root.mkdir()
    async with (
        scripted_inference(store_root, monkeypatch, (_RUN_LONG_STDOUT,)),
        open_lane_host(store_root) as host,
    ):
        context_id = ContextId(await permitted_workspace_context(host))
        run_id = await converse(host, str(context_id), "Keep one long value.")
        kept = host_server_state(host.app).services.runtime.resident_state(context_id)
        assert kept.run(RunId(run_id)).phase is RunPhase.WAITING
    referenced = _manifest_checksums(store_root, context_id)
    assert referenced

    # A value no committed record names, as a writer that died before its
    # commit leaves behind.
    orphan = FilesystemPythonValueRepository(
        context_store_root(store_root, context_id)
    ).write_text(
        "an orphan nobody committed",
        producer=PythonValueProducer(
            kind=PythonValueProducerKind.STEP,
            producer_id=PythonValueProducerId("never-committed"),
        ),
        slot=PythonValueSlot.LONG_TEXT,
        created_at=OccurredAt(1.0),
    )
    assert str(orphan.python_value_id) in _value_names(store_root, context_id)

    # An idle Context resumes from its current state and prunes when it next
    # works, because that is what loads the history pruning reads.
    async with (
        scripted_inference(
            store_root,
            monkeypatch,
            (execute_python_turn("Keep waiting.", PARK_PROGRAM),),
        ),
        open_lane_host(store_root) as host,
    ):
        await converse(host, str(context_id), "Go on.")
        await _until(
            lambda: str(orphan.python_value_id)
            not in _value_names(store_root, context_id),
            "the restarted Context loop prunes the orphan",
        )
        assert _manifest_checksums(store_root, context_id) == referenced

    app = create_test_http_app(store_root)
    async with app.router.lifespan_context(app):
        assert _manifest_checksums(store_root, context_id) == referenced
    values = FilesystemPythonValueRepository(context_store_root(store_root, context_id))
    with pytest.raises(PythonValueUnavailable):
        values.read_text(orphan)


@pytest.mark.anyio
async def test_an_archived_workspace_leaves_its_venv_and_gets_it_back_on_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    store_root.mkdir()
    turns = (
        execute_python_turn("Do the first piece.", "return"),
        execute_python_turn(
            "Do the second piece in the restored environment.",
            "import sys\nfrom pathlib import Path\n"
            "(Path(me.workspace) / 'restored.txt').write_text(sys.prefix)\n"
            "return",
        ),
    )
    async with (
        scripted_inference(store_root, monkeypatch, turns),
        open_lane_host(store_root) as host,
    ):
        workspace = ContextId(await permitted_workspace_context(host))
        await converse(host, str(workspace), "Do the first piece.")
        environment_root = context_environment_root(store_root, workspace)
        venv = runtime_environment_root(environment_root)
        record = environment_root.parent / f".{environment_root.name}-installed.txt"
        assert venv.is_dir()

        state = host_server_state(host.app)
        revision = state.services.runtime.resident_state(workspace).record.revision
        archived = await host.http.post(
            f"/api/v1/workspaces/{workspace}:archive",
            params={"wait_for_archived": "true"},
            headers=headers("archive-evicts", "archive-evicts"),
            json={"expected_revision": revision},
        )
        assert archived.status_code == 200, archived.text
        assert archived.json()["lifecycle"] == ContextLifecycle.CLOSED.value
        await _until(
            lambda: not venv.exists() and record.is_file(),
            "the closed workspace's venv is evicted behind its record",
        )

        revision = state.services.runtime.resident_state(workspace).record.revision
        restored = await host.http.post(
            f"/api/v1/workspaces/{workspace}:restore",
            headers=headers("restore-rebuilds", "restore-rebuilds"),
            json={"expected_revision": revision},
        )
        assert restored.status_code == 200, restored.text
        run_id = await converse(host, str(workspace), "Do the second piece.")
        settled = state.services.runtime.resident_state(workspace).run(RunId(run_id))
        assert settled.phase in SETTLED_RUN_PHASES
        written = list(
            context_store_root(store_root, workspace).rglob("restored.txt")
        ) + list(context_workspace_root(store_root, workspace).rglob("restored.txt"))
        assert written, "the restored Step did not run its code"
        assert written[0].read_text(encoding="utf-8").endswith(".venv")
        assert venv.is_dir()
        assert not record.exists()


@pytest.mark.anyio
async def test_archive_takes_over_a_finished_automatic_reclaim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    store_root.mkdir()
    async with (
        scripted_inference(
            store_root, monkeypatch, (execute_python_turn("Finish.", "return"),)
        ),
        open_lane_host(store_root) as host,
    ):
        workspace = await permitted_workspace_context(host)
        lifecycle_url = f"/api/v1/workspaces/{workspace}/lifecycle"
        await converse(host, workspace, "Finish this.")
        await wait_for_context_state(
            host_server_state(host.app),
            context_id=workspace,
            predicate=lambda state: state.record.lifecycle is ContextLifecycle.CLOSED,
            what="the automatic reclaim completed",
        )
        reclaimed = await host.http.get(lifecycle_url)
        assert reclaimed.status_code == 200, reclaimed.text
        detail_url = f"/ui-api/v1/contexts/{workspace}"
        detail = await host.http.get(detail_url)
        assert detail.json()["reopens_on_message"] is True, detail.text

        request_revision = reclaimed.json()["revision"]
        for request_id in ("archive-reclaimed", "replay-archive-reclaimed"):
            archived = await host.http.post(
                f"/api/v1/workspaces/{workspace}:archive",
                params={"wait_for_archived": "true"},
                headers=headers(request_id, "archive-reclaimed"),
                json={"expected_revision": request_revision},
            )
            assert archived.status_code == 200, archived.text
            assert archived.json()["lifecycle"] == ContextLifecycle.CLOSED.value
            assert archived.json()["revision"] == request_revision
        detail = await host.http.get(detail_url)
        assert detail.json()["reopens_on_message"] is False, detail.text
        channel = operator_channel_id(ContextId(workspace))
        refused = await host.http.post(
            f"/api/v1/contexts/{workspace}/channels/{channel}/messages",
            headers=headers("send-to-archived", "send-to-archived"),
            json={"message": "Please reopen."},
        )
        assert refused.status_code == 403, refused.text
