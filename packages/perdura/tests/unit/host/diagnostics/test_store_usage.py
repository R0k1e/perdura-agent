"""Store usage states logical bytes per root, and unavailable rather than zero."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from helpers.context_directory import acknowledge_context_ready, admit_context_intent
from helpers.context_execution import responsible_descriptor
from perdura.abi.tool.availability import AgentRole
from perdura.infra.diagnostics.store_usage import StoreUsageReader
from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.persistence.instance.store_layout import instance_cache_root
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningIntent,
)
from perdura.primitive.identities import ContextId, MessageId, OperationId


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _directory() -> ContextDirectory:
    directory = ContextDirectory()
    for context_id, parent, layer in (
        ("root", None, AgentRole.PERSONAL),
        ("a", "root", AgentRole.WORKSPACE),
        ("b", "a", AgentRole.CHILD),
    ):
        directory = admit_context_intent(
            directory,
            ContextProvisioningIntent(
                initial_responsible=responsible_descriptor(ContextId(context_id)),
                initial_declarations=ContextDeclarations(),
                parent_endpoint=None
                if parent is None
                else responsible_descriptor(ContextId(parent)),
                context_id=ContextId(context_id),
                parent_context_id=None if parent is None else ContextId(parent),
                layer=layer,
                operation_id=OperationId(f"{context_id}-op"),
                title=context_id,
                instructions="",
            ),
            MessageId(f"{context_id}-intent"),
        )
        directory = acknowledge_context_ready(
            directory,
            ContextId(context_id),
            MessageId(f"{context_id}-intent"),
            MessageId(f"{context_id}-opened"),
        )
    return directory


def _write(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)


@pytest.fixture
def instance(tmp_path: Path) -> Iterator[Path]:
    root = tmp_path / "instance"
    _write(context_store_root(root, ContextId("root")) / "domain.db", 10)
    a = context_store_root(root, ContextId("a"))
    _write(a / "workspace" / "one.txt", 100)
    os.link(a / "workspace" / "one.txt", a / "workspace" / "same-inode.txt")
    (a / "workspace" / "link").symlink_to(tmp_path)
    b = context_store_root(root, ContextId("b"))
    _write(b / "runs" / "r" / "out.bin", 1000)
    _write(instance_cache_root(root) / "plugin-packages" / "entry" / "f", 7)
    _write(tmp_path / "shared-environments" / "env" / "lib", 3)
    yield root


def _reader(instance: Path) -> StoreUsageReader:
    return StoreUsageReader(
        instance_root=instance,
        directory=_directory,
        shared_task_environment_root=instance.parent / "shared-environments",
    )


@pytest.mark.anyio
async def test_a_subtree_figure_is_the_sum_of_its_members(instance: Path) -> None:
    reader = _reader(instance)
    a_bytes, a_subtree, a_count = await reader.context(ContextId("a"))
    b_bytes, b_subtree, b_count = await reader.context(ContextId("b"))
    assert (a_count, b_count) == (2, 1)
    assert a_bytes.bytes == 100
    assert b_bytes.bytes == b_subtree.bytes == 1000
    assert a_subtree.bytes == 100 + 1000
    storage = await reader.runtime()
    root_bytes, _, _ = await reader.context(ContextId("root"))
    assert storage.state_bytes.bytes == sum(
        figure.bytes or 0 for figure in (root_bytes, a_bytes, b_bytes)
    )
    assert {row.root: row.usage.bytes for row in storage.cache_roots} == {
        "plugin-packages": 7
    }
    assert storage.shared_task_environment_bytes.bytes == 3


@pytest.mark.anyio
async def test_a_root_that_cannot_be_listed_is_unavailable_and_not_zero(
    instance: Path,
) -> None:
    unlisted = context_store_root(instance, ContextId("b")) / "runs"
    unlisted.chmod(0)
    try:
        reader = _reader(instance)
        b_bytes, _, _ = await reader.context(ContextId("b"))
        a_bytes, a_subtree, _ = await reader.context(ContextId("a"))
        runtime = await reader.runtime()
    finally:
        # Restored before teardown, so the test tree can be removed.
        unlisted.chmod(0o755)
    assert b_bytes.bytes is None and b_bytes.unavailable_reason
    assert a_subtree.bytes is None and a_subtree.unavailable_reason
    assert a_bytes.bytes == 100
    assert runtime.state_bytes.bytes is None
