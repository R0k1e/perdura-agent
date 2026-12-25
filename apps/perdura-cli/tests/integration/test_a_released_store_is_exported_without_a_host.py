"""A store the released v0.1.4 left is exported before any Host upgraded it.

The export reads an upgraded scratch copy. The store itself stays as it was,
and every call its code made is in the archive with what it returned.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

import pytest
from perdura.cli.composition.trajectory import run_trajectory_export
from perdura.infra.config.paths import build_instance_paths
from perdura.infra.persistence.context.layout import context_store_path
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.contract_family("cli.public")
_STORES = (
    Path(__file__).resolve().parents[4]
    / "packages/perdura/tests/fixtures/persisted/released_step_work_1"
)


def _contexts(root: Path) -> list[str]:
    found = []
    for store in sorted(root.glob("contexts/*/domain.db")):
        with closing(sqlite3.connect(f"file:{store}?mode=ro", uri=True)) as database:
            ((owner,),) = database.execute("SELECT owner_id FROM actor_state_root")
        found.append(str(owner))
    return found


@pytest.mark.parametrize(
    ("store", "calls"),
    [
        ("delegated", {"workspace.open"}),
        ("child_published", {"workspace.open", "work.complete"}),
        ("killed_effect", {"shell.invocation"}),
    ],
)
def test_a_released_store_is_exported_as_it_lies(
    tmp_path: Path, store: str, calls: set[str]
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_STORES / store / "instance", root)
    made: set[str] = set()
    for context_id in _contexts(root):
        source = context_store_path(root, ContextId(context_id))
        before = source.read_bytes()
        output = tmp_path / f"{context_id}.zip"
        assert (
            run_trajectory_export(
                paths=build_instance_paths(repo_root=tmp_path, instance_dir=root),
                context_id=context_id,
                output=output,
            )
            == 0
        )
        assert source.read_bytes() == before
        with ZipFile(output) as archive:
            files = {
                name: [json.loads(line) for line in archive.read(name).splitlines()]
                for name in archive.namelist()
            }
        operations = {
            row["operation_id"]: row for row in files["canonical/operations.jsonl"]
        }
        made |= {row["request"]["name"] for row in operations.values()}
        code_runs = files["canonical/code_runs.jsonl"]
        assert code_runs
        assert all(row["archived"] is not None and row["code"] for row in code_runs)
        # Every call names the code that made it, and the code names its calls.
        assert {
            call: row["code_run_id"]
            for row in code_runs
            for call in row["operation_ids"]
        } == {
            identity: row["code_run_id"]
            for identity, row in operations.items()
            if row["code_run_id"] is not None
        }
        (usage,) = files["canonical/usage.json"]
        assert usage["request_count"] == len(files["canonical/inferences.jsonl"])
        assert usage["input_tokens"] > 0
    assert calls <= made
