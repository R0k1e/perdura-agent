"""The upgrade gives a released namespace to its CodeRun without copying it.

The generation a released Run published is published once more, owned by the
CodeRun its Step became: a new manifest beside links to the released files.
The released generation stays readable to the released build, a repeated
upgrade accepts what an earlier one published, and the upgraded Host keeps
the released generation as long as the backup of the upgrade names it.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from perdura.infra.persistence.instance.generation_upgrade_runner import (
    upgrade_message_log_generation,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_upgrade_snapshot_root,
    upgrade_snapshot_store,
)
from perdura.infra.persistence.message_log.format_identity import (
    PERSISTENCE_FORMAT_REVISION,
)
from perdura.infra.persistence.message_log.generation_upgrade import (
    default_generation_migrator_chain,
)
from perdura.infra.persistence.message_log.record_payload import (
    unpack_record_payload,
)
from perdura.infra.persistence.message_log.released_upgrade.namespace_owner import (
    give_generation_to_code_run,
)
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    FilesystemNamespaceGenerationStore,
    namespace_generation_dir,
)
from perdura.kernel.execution.namespace_generation import (
    NamespaceCodeRunOwner,
    NamespaceGenerationRef,
    NamespaceLineageEntry,
)
from perdura.primitive.identities import ContextId, MessageId, RunId

_RELEASED = (
    Path(__file__).parents[3] / "fixtures/persisted/released_step_work_1/card_held"
)
_CLAIM = MessageId("code-run-claim:released")


def _copy(tmp_path: Path) -> tuple[Path, ContextId, Path]:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / "instance", root)
    context_id = ContextId(
        json.loads((_RELEASED / "identities.json").read_text())["context_id"]
    )
    segment = sha256(str(context_id).encode("utf-8")).hexdigest()
    return root, context_id, root / "contexts" / segment


def _released_head(store: Path) -> tuple[RunId, NamespaceGenerationRef]:
    with sqlite3.connect(f"file:{store / 'domain.db'}?mode=ro", uri=True) as db:
        (row,) = db.execute(
            "SELECT payload_json FROM actor_state_record "
            "WHERE partition = 'context.namespace_head'"
        ).fetchall()
    head = json.loads(unpack_record_payload(row[0]))
    return RunId(head["run_id"]), NamespaceGenerationRef.model_validate(
        head["generation"]
    )


def _files(directory: Path) -> dict[Path, Path]:
    return {
        path.relative_to(directory): path
        for path in directory.rglob("*")
        if path.is_file()
    }


def test_the_code_run_reads_the_released_files_through_links(tmp_path: Path) -> None:
    root, context_id, store = _copy(tmp_path)
    run_id, released = _released_head(store)
    source = namespace_generation_dir(
        root, context_id, released.step_terminal_message_id
    )
    before = {name: path.read_bytes() for name, path in _files(source).items()}

    given = give_generation_to_code_run(store, context_id, released, _CLAIM)

    assert given is not None
    generations = FilesystemNamespaceGenerationStore(root)
    owner = NamespaceCodeRunOwner(claim_id=_CLAIM)
    assert generations.read(context_id, owner, (given,)) is not None
    target = namespace_generation_dir(root, context_id, given.step_terminal_message_id)
    linked = _files(target)
    assert set(linked) == set(before)
    for name, path in linked.items():
        if name.name != "manifest.json":
            assert os.path.samefile(path, source / name)
    # The released generation is as the released build left it.
    assert {name: path.read_bytes() for name, path in _files(source).items()} == before
    assert generations.read(context_id, run_id, (released,)) is not None
    # A repeated upgrade, after a kill or not, publishes the same generation.
    assert give_generation_to_code_run(store, context_id, released, _CLAIM) == given
    staged = [path for path in target.parent.iterdir() if ".staging-" in path.name]
    assert not staged


def test_the_released_generation_stays_while_the_backup_names_it(
    tmp_path: Path,
) -> None:
    root, context_id, store = _copy(tmp_path)
    run_id, released = _released_head(store)
    source = namespace_generation_dir(
        root, context_id, released.step_terminal_message_id
    )
    manifest = (source / "manifest.json").read_bytes()
    backed_up = upgrade_snapshot_store(root, store.relative_to(root) / "domain.db")
    backed_up.parent.mkdir(parents=True)
    shutil.copyfile(store / "domain.db", backed_up)
    given = give_generation_to_code_run(store, context_id, released, _CLAIM)
    assert given is not None
    head = NamespaceLineageEntry(code_run_claim_id=_CLAIM, generation=given)
    generations = FilesystemNamespaceGenerationStore(root)
    staged = source.parent / f".{source.name}.staging-left-by-a-kill"
    staged.mkdir()

    # The upgraded Host keeps only its lineage, and what the backup names.
    generations.retain_lineage(context_id, (head,))

    assert (source / "manifest.json").read_bytes() == manifest
    assert generations.read(context_id, run_id, (released,)) is not None
    assert not staged.exists()
    # Once the backup goes, so does the released generation.
    shutil.rmtree(instance_upgrade_snapshot_root(root))
    generations.retain_lineage(context_id, (head,))
    assert not source.exists()
    assert generations.read(context_id, head.owner, (given,)) is not None


def test_a_switch_between_versions_of_one_format_keeps_the_lineage_only(
    tmp_path: Path,
) -> None:
    root, context_id, store = _copy(tmp_path)
    _run_id, released = _released_head(store)
    upgrade_message_log_generation(
        root, store / "domain.db", chain=default_generation_migrator_chain()
    )
    with closing(sqlite3.connect(store / "domain.db")) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (
            PERSISTENCE_FORMAT_REVISION,
        )
    backed_up = upgrade_snapshot_store(root, store.relative_to(root) / "domain.db")
    backed_up.parent.mkdir(parents=True)
    shutil.copyfile(store / "domain.db", backed_up)
    source = namespace_generation_dir(
        root, context_id, released.step_terminal_message_id
    )
    assert source.exists()

    FilesystemNamespaceGenerationStore(root).retain_lineage(context_id, ())

    assert not source.exists()


def test_a_store_away_from_its_instance_keeps_the_released_name(
    tmp_path: Path,
) -> None:
    _root, context_id, store = _copy(tmp_path)
    _run_id, released = _released_head(store)
    away = tmp_path / "scratch"
    away.mkdir()

    assert give_generation_to_code_run(away, context_id, released, _CLAIM) is None
    assert give_generation_to_code_run(None, context_id, released, _CLAIM) is None
