"""One live check reads rows only, and one hold serves a task that has it."""

from pathlib import Path

import anyio
import pytest
from helpers.code_call_operations import open_code_call_context
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.runtime.execution.long_text_spill import spill_json_value
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.primitive.identities import OccurredAt

pytestmark = pytest.mark.anyio


async def test_a_task_that_holds_goes_on_under_its_hold() -> None:
    coordinator = ContextAdmissionCoordinator()
    order: list[str] = []

    async def other() -> None:
        async with coordinator.held():
            order.append("other")

    async with anyio.create_task_group() as tasks:
        async with coordinator.held():
            tasks.start_soon(other)
            await anyio.lowlevel.checkpoint()
            async with coordinator.held():
                order.append("inner")
            # The inner end released nothing.
            coordinator.require_held()
            await anyio.lowlevel.checkpoint()
            order.append("outer")
            # What waits outside the hold still refuses to start under one.
            with pytest.raises(RuntimeError):
                async with coordinator.hold():
                    raise AssertionError("A second lock was taken")
    assert order == ["inner", "outer", "other"]
    assert not coordinator.held_by_current_task()


async def test_the_live_check_does_not_read_a_long_argument_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = await open_code_call_context(tmp_path)
    text = "A long letter. " * 20_000
    stored = spill_json_value(
        {"text": text},
        repository=FilesystemPythonValueRepository(
            context_store_root(tmp_path, code.context_id)
        ),
        created_at=OccurredAt(1.0),
    )
    assert isinstance(stored, dict)
    call = await code.records_call("communication.channel.send", stored)
    reads: list[object] = []
    read_text = FilesystemPythonValueRepository.read_text

    def counted(self: FilesystemPythonValueRepository, reference: object) -> str:
        reads.append(reference)
        return read_text(self, reference)

    monkeypatch.setattr(FilesystemPythonValueRepository, "read_text", counted)
    operations = code.executor(call).call
    async with code.coordinator.hold():
        await operations.validate("communication.channel.send", {"text": text})
        assert len(reads) == 1
        for _ in range(3):
            await operations.live_held()
        assert len(reads) == 1
        with pytest.raises(ContextAccessDenied, match="arguments"):
            await operations.validate("communication.channel.send", {"text": "Other"})
    await code.held.close()
