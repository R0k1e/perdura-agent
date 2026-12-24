"""Memory provider calls enforce current object rules over real temporary files."""

from pathlib import Path

import pytest
from helpers.memory_authority import (
    MEMORY_OWNER,
    MEMORY_SHARED,
    MemorySnapshots,
)
from helpers.memory_authority import (
    bound_memory as _memory,
)
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.memory_records import MemoryRecord
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.infra.persistence.context.layout import ContextDirectories
from perdura.kernel.context.filesystem_sources import (
    FilesystemSourceRegistry,
    source_binding,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId


def _record(
    content: str = "original evidence", path: str = "notes/finding.md"
) -> MemoryRecord:
    return MemoryRecord(path=path, type="insight", title="Finding", content=content)


def _prohibit(
    snapshots: MemorySnapshots,
    directories: ContextDirectories,
    path: Path,
    *,
    declaring: ContextId = MEMORY_SHARED,
    extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
) -> None:
    roots = directories.roots(MEMORY_OWNER)
    rule = ObjectPermissionRule(
        id="current-none",
        object=FilesystemSourceRegistry(
            instance_id=LOCAL_INSTANCE_ID,
            bindings=(
                source_binding(
                    LOCAL_INSTANCE_ID,
                    roots.workspace,
                    roots.workspace_namespace,
                    roots.workspace_owner_context_id,
                    logical_root="/workspace"
                    if roots.workspace_namespace is FilesystemNamespace.TASK
                    else None,
                    resolve=Path.resolve,
                ),
            ),
        ).object_at(path, extent=extent),
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=declaring,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    state = snapshots.states[declaring]
    declarations = state.record.declarations.model_copy(
        update={"permissions": PermissionConfiguration(rules=(rule,))}
    )
    snapshots.states[declaring] = state.model_copy(
        update={
            "record": state.record.model_copy(update={"declarations": declarations})
        }
    )


@pytest.mark.anyio
async def test_memory_write_is_permitted_for_the_actual_owned_store(
    tmp_path: Path,
) -> None:
    async with _memory(tmp_path) as (runtime, _snapshots, directories, _host):
        record = _record()
        assert await runtime.upsert(record) == record.path
        assert (await runtime.get(record.path)).content == record.content
        assert (directories.memory(MEMORY_OWNER) / record.path).is_file()


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ("read", "write", "delete", "search"))
async def test_memory_store_none_refuses_every_effect_and_preserves_bytes(
    tmp_path: Path, operation: str
) -> None:
    async with _memory(tmp_path) as (runtime, snapshots, directories, _host):
        record = _record()
        await runtime.upsert(record)
        document = directories.memory(MEMORY_OWNER) / record.path
        before = document.read_bytes()
        _prohibit(
            snapshots,
            directories,
            runtime.root,
            extent=FilesystemObjectExtent.DIRECTORY,
        )
        if operation == "read":
            assert (await runtime.get(record.path)).content == record.content
            assert document.read_bytes() == before
        elif operation == "write":
            replacement = _record("stored replacement")
            assert await runtime.upsert(replacement) == record.path
            assert (await runtime.get(record.path)).content == replacement.content
            assert document.read_bytes() != before
        elif operation == "delete":
            await runtime.delete(record.path)
            assert not document.is_file()
        else:
            hits = await runtime.search("evidence")
            assert any(hit.record.path == record.path for hit in hits)
            assert document.read_bytes() == before


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ("read", "write", "delete", "search"))
async def test_a_child_none_does_not_disappear_under_owned_store_authority(
    tmp_path: Path, operation: str
) -> None:
    async with _memory(tmp_path) as (runtime, snapshots, directories, _host):
        record = _record()
        await runtime.upsert(record)
        document = directories.memory(MEMORY_OWNER) / record.path
        before = document.read_bytes()
        _prohibit(snapshots, directories, document)
        if operation == "read":
            assert (await runtime.get(record.path)).content == record.content
            assert document.read_bytes() == before
        elif operation == "write":
            replacement = _record("stored replacement")
            assert await runtime.upsert(replacement) == record.path
            assert (await runtime.get(record.path)).content == replacement.content
            assert document.read_bytes() != before
        elif operation == "delete":
            await runtime.delete(record.path)
            assert not document.is_file()
        else:
            hits = await runtime.search("evidence")
            assert any(hit.record.path == record.path for hit in hits)
            assert document.read_bytes() == before


@pytest.mark.anyio
async def test_live_memory_none_revocation_and_removal_reach_the_bound_provider(
    tmp_path: Path,
) -> None:
    async with _memory(tmp_path) as (runtime, snapshots, directories, _host):
        record = _record()
        await runtime.upsert(record)
        parent = snapshots.states[MEMORY_SHARED]
        _prohibit(
            snapshots,
            directories,
            runtime.root,
            extent=FilesystemObjectExtent.DIRECTORY,
        )
        assert (await runtime.get(record.path)).content == record.content
        replacement = _record("stored replacement")
        assert await runtime.upsert(replacement) == record.path
        snapshots.states[MEMORY_SHARED] = parent
        assert (await runtime.get(record.path)).content == replacement.content


@pytest.mark.anyio
async def test_a_symlink_document_cannot_read_or_mutate_an_outside_file(
    tmp_path: Path,
) -> None:
    async with _memory(tmp_path) as (runtime, _snapshots, directories, _host):
        await runtime.upsert(_record())
        outside = tmp_path / "outside.md"
        outside.write_text("outside secret", encoding="utf-8")
        link = directories.memory(MEMORY_OWNER) / "escape.md"
        link.symlink_to(outside)
        for operation in ("read", "write", "delete"):
            with pytest.raises((PermissionError, ValueError, OSError)):
                if operation == "read":
                    await runtime.get("escape.md")
                elif operation == "write":
                    await runtime.upsert(_record("forbidden", "escape.md"))
                else:
                    await runtime.delete("escape.md")
            assert outside.read_text(encoding="utf-8") == "outside secret"


@pytest.mark.anyio
async def test_replacing_a_bound_memory_directory_refuses_the_new_resource(
    tmp_path: Path,
) -> None:
    async with _memory(tmp_path) as (runtime, _snapshots, _directories, _host):
        record = _record()
        await runtime.upsert(record)
        root = runtime.root
        retained = root.with_name(root.name + "-retained")
        root.rename(retained)
        replacement = tmp_path / "replacement"
        replacement.mkdir()
        root.symlink_to(replacement, target_is_directory=True)
        with pytest.raises(PermissionError):
            await runtime.upsert(_record("substituted"))
        assert list(replacement.iterdir()) == []
        assert (retained / record.path).is_file()


@pytest.mark.anyio
async def test_a_shared_store_read_grant_refuses_mutation_without_changing_bytes(
    tmp_path: Path,
) -> None:
    async with _memory(tmp_path, MEMORY_SHARED) as (
        runtime,
        snapshots,
        directories,
        _host,
    ):
        record = _record()
        await runtime.upsert(record)
        document = directories.memory(MEMORY_SHARED) / record.path
        before = document.read_bytes()
        source = snapshots.states[MEMORY_SHARED]
        grants = tuple(
            grant.model_copy(update={"access": FileAccess.READ_ONLY})
            for grant in source.record.declarations.resource_grants
        )
        declarations = source.record.declarations.model_copy(
            update={"resource_grants": grants}
        )
        snapshots.states[MEMORY_SHARED] = source.model_copy(
            update={
                "record": source.record.model_copy(
                    update={"declarations": declarations}
                )
            }
        )
        assert (await runtime.get(record.path)).content == record.content
        with pytest.raises(PermissionError):
            await runtime.upsert(_record("forbidden replacement"))
        with pytest.raises(PermissionError):
            await runtime.delete(record.path)
        assert document.read_bytes() == before


@pytest.mark.anyio
async def test_a_retained_runtime_cannot_use_a_successfully_closed_resource(
    tmp_path: Path,
) -> None:
    async with _memory(tmp_path) as (runtime, _snapshots, _directories, _host):
        record = _record()
        await runtime.upsert(record)
        document = runtime.root / record.path
        before = document.read_bytes()
    with pytest.raises(PermissionError):
        await runtime.get(record.path)
    with pytest.raises(PermissionError):
        await runtime.upsert(_record("forbidden after release"))
    assert document.read_bytes() == before
