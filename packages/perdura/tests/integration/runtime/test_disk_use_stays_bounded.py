"""A Context keeps only the values and environment its state needs on disk.

A value no committed fact names is discarded when its Context next opens,
while the values its committed facts name survive Host restarts. An
archived workspace leaves its venv behind an install record and gets it back
when it is restored.
"""

from __future__ import annotations

import os
from pathlib import Path

import anyio
import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import converse, permitted_workspace_context
from helpers.host_context_observation import (
    PARK_PROGRAM,
    parked,
)
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    context_resources_root,
    context_store_root,
    context_workspace_root,
    runtime_environment_root,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
    legacy_values_root,
)
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.execution.python_value import (
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueSlot,
    PythonValueUnavailable,
)
from perdura.primitive.identities import ContextId, InferenceAddress, OccurredAt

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


def _stored_digests(store_root: Path, context_id: ContextId) -> frozenset[str]:
    root = context_resources_root(store_root, context_id) / "sha256"
    if not root.is_dir():
        return frozenset()
    return frozenset(
        path.name for path in root.glob("*/*") if not path.name.startswith(".")
    )


async def _until(condition, what: str) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not condition():
            await anyio.sleep(0.05)
    assert condition(), what


@pytest.mark.anyio
async def test_an_uncommitted_value_is_discarded_and_committed_ones_survive_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    store_root.mkdir()
    async with (
        scripted_inference(store_root, monkeypatch, (_RUN_LONG_STDOUT,)),
        open_lane_host(store_root) as host,
    ):
        context_id = ContextId(await permitted_workspace_context(host))
        await converse(host, str(context_id), "Keep one long value.")
        kept = await view_context(
            host_server_state(host.app).services.runtime, context_id
        )
        assert parked(kept)
    referenced = _stored_digests(store_root, context_id)
    assert referenced
    assert not legacy_values_root(context_store_root(store_root, context_id)).exists()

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
    assert orphan.digest in _stored_digests(store_root, context_id)
    (orphan_path,) = context_resources_root(store_root, context_id).glob(
        f"sha256/*/{orphan.digest}"
    )
    os.utime(orphan_path, (1.0, 1.0))

    # An idle Context resumes from its current state and discards what its
    # value index does not name when it next works, because that is what
    # loads the history the index is part of.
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
            lambda: orphan.digest not in _stored_digests(store_root, context_id),
            "the reopened Context discards the uncommitted value",
        )
        assert referenced <= _stored_digests(store_root, context_id)

    app = create_test_http_app(store_root)
    async with app.router.lifespan_context(app):
        assert referenced <= _stored_digests(store_root, context_id)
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
        execute_python_turn(
            "Do the first piece.", "None  # perdura-test: report returned"
        ),
        execute_python_turn(
            "Do the second piece in the restored environment.",
            "import sys\nfrom pathlib import Path\n"
            "(Path(me.workspace) / 'restored.txt').write_text(sys.prefix)\n"
            "None  # perdura-test: report returned",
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
        revision = (
            await view_context(state.services.runtime, workspace)
        ).record.revision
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

        revision = (
            await view_context(state.services.runtime, workspace)
        ).record.revision
        restored = await host.http.post(
            f"/api/v1/workspaces/{workspace}:restore",
            headers=headers("restore-rebuilds", "restore-rebuilds"),
            json={"expected_revision": revision},
        )
        assert restored.status_code == 200, restored.text
        inference_id = await converse(host, str(workspace), "Do the second piece.")
        settled = (await view_context(state.services.runtime, workspace)).inference_at(
            InferenceAddress(inference_id)
        )
        assert settled is not None and settled.lifecycle is not None
        assert settled.lifecycle.phase is not InferencePhase.QUEUED
        written = list(
            context_store_root(store_root, workspace).rglob("restored.txt")
        ) + list(context_workspace_root(store_root, workspace).rglob("restored.txt"))
        assert written, "the restored Step did not run its code"
        assert written[0].read_text(encoding="utf-8").endswith(".venv")
        assert venv.is_dir()
        assert not record.exists()
