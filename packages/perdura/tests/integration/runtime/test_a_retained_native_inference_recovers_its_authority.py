"""An old native Inference gains its verified admission during store upgrade."""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import scripted_inference
from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.persistence.message_log import PERSISTENCE_FORMAT_REVISION
from perdura.infra.persistence.message_log.payload_bytes import decode_payload_bytes
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.primitive.identities import ContextId, MessageId, OperationId, RunId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "persisted"
    / "native_inference_pre_authority_1"
)


def _retained_prefix(database: Path, count: int) -> tuple[tuple[object, ...], ...]:
    with closing(
        sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
    ) as connection:
        return tuple(
            connection.execute(
                "SELECT * FROM message_log WHERE seq <= ? ORDER BY seq", (count,)
            )
        )


def _revision(database: Path) -> int:
    with closing(
        sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
    ) as connection:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])


def _admitted_configuration(database: Path, message_id: str) -> dict[str, object]:
    with closing(
        sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
    ) as connection:
        (payload,) = connection.execute(
            "SELECT data_json FROM message_log WHERE message_id = ? AND name = 'run.admitted'",
            (message_id,),
        ).fetchone()
    return json.loads(decode_payload_bytes(payload))["run"]["configuration_ref"]


async def test_a_retained_native_inference_recovers_its_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity = json.loads((_FIXTURE / "identities.json").read_text())
    root = tmp_path / "instance"
    shutil.copytree(_FIXTURE / "instance", root)
    context_id = ContextId(identity["context_id"])
    owner = context_store_root(root, context_id)
    for name in ("workspace", "shared", "resources"):
        (owner / name).mkdir(exist_ok=True)
    databases = (
        (owner / "domain.db", identity["context_message_count"]),
        (root / "_instance" / "db" / "domain.db", identity["instance_message_count"]),
    )
    before = tuple(_retained_prefix(database, count) for database, count in databases)
    configuration = _admitted_configuration(
        owner / "domain.db", identity["run_admission_message_id"]
    )
    assert all(_revision(database) == 4 for database, _ in databases)
    assert [len(rows) for rows in before] == [count for _, count in databases]
    inference_id = OperationId(identity["inference_id"])
    async with scripted_inference(root, monkeypatch, ()) as inference:
        async with open_lane_host(root) as host:
            state = await host_server_state(host.app).services.runtime.contexts.current(
                context_id
            )
            (admission,) = state.code_runs.admissions
            assert admission.origin.operation_id == inference_id
            assert admission.origin.run_id == RunId(identity["run_id"])
            assert (
                state.code_runs.admission_for_legacy_run(RunId(identity["run_id"]))
                == admission
            )
            assert tuple(
                turn.message_id
                for turn in state.code_runs.turns_for_inference(inference_id)
            ) == tuple(MessageId(item) for item in identity["turn_message_ids"])
            assert admission.origin.input_message_id == MessageId(
                identity["question_message_id"]
            )
            assert admission.admission_message_id == MessageId(
                identity["run_admission_message_id"]
            )
            assert admission.legacy_proof_message_id == MessageId(
                identity["reply_prompt_message_ids"][0]
            )
            assert admission.model_id == identity["model_id"]
            assert admission.lifecycle is not None
            assert admission.lifecycle.phase is InferencePhase.SUCCEEDED
            assert admission.lifecycle.terminal_message_id == MessageId(
                identity["turn_message_ids"][-1]
            )
            assert admission.configuration_ref.model_dump(mode="json") == configuration
            assert (
                admission.request_flags.model_dump(mode="json", exclude_none=True)
                == identity["request_flags"]
            )
            assert [str(turn.message_id) for turn in state.code_runs.turns] == identity[
                "turn_message_ids"
            ]
            # The owner opens with its current view: the answer is stored,
            # whether or not that view holds its body.
            assert state.communication.stores_message(
                MessageId(identity["answer_message_id"])
            )
            assert any(
                note.text == identity["private_note"] for note in state.code_runs.notes
            )
        async with open_lane_host(root) as restarted:
            recovered = await host_server_state(
                restarted.app
            ).services.runtime.contexts.current(context_id)
            assert recovered.code_runs.inference_admission(inference_id) == admission
            assert inference.request_count == 0
    assert all(
        _revision(database) == PERSISTENCE_FORMAT_REVISION for database, _ in databases
    )
    assert (
        tuple(_retained_prefix(database, count) for database, count in databases)
        == before
    )
