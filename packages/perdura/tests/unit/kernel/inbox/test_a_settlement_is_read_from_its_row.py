"""An input that says code ended holds only which CodeRun; its rows say how."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.lived_context import open_lived_context
from perdura.abi.execution.file_read_capture import (
    FILE_READ_OP_OPEN_READ,
    CapturedFileRead,
)
from perdura.abi.execution.file_write_capture import (
    FILE_WRITE_OP_OPEN_WRITE,
    CapturedFileWrite,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.source_version import SourceRead
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.rows import CODE_RUN_SETTLEMENT, INPUT
from perdura.kernel.execution.captured_file_operations import CapturedFileOperations
from perdura.kernel.inbox.said_rows import what_input_says
from perdura.primitive.identities import OperationId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.persistence")]

_FILES = CapturedFileOperations(
    writes=(
        CapturedFileWrite(
            operation_id=OperationId("write"),
            op_name=FILE_WRITE_OP_OPEN_WRITE,
            path="/work/report.txt",
            before_status=WriteContentCaptureStatus.ABSENT,
            after_status=WriteContentCaptureStatus.CAPTURED,
            after_text="new",
            after_sha256="b" * 64,
        ),
    ),
    reads=(
        CapturedFileRead(
            operation_id=OperationId("read"),
            op_name=FILE_READ_OP_OPEN_READ,
            path="/work/config.yaml",
            content_hash="a" * 64,
            byte_size=12,
        ),
    ),
)


@pytest.mark.parametrize("outcome", [CodeRunOutcome.SUCCEEDED, CodeRunOutcome.FAILED])
async def test_the_model_reads_how_code_ended_and_which_files_it_read(
    tmp_path: Path, outcome: CodeRunOutcome
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    try:
        claim = await context.runs("code")
        # A call of the same code is no file it reported.
        await context.calls(claim, "shell.external", {"command": "make"})
        settled = await context.ends(
            claim,
            outcome=outcome,
            awaited=False,
            reads=(SourceRead(source="/work/notes.md"),),
            captured_files=_FILES,
            stdout_tail="done\n",
        )
        ((stored, said),) = await context.store.read(
            lambda rows: [
                (entry.body, what_input_says(rows, entry).body)
                for entry in rows.where(INPUT, "unclaimed", "1")
                if entry.message_id == settled
            ]
        )
        (row,) = await context.store.read(lambda rows: rows.all(CODE_RUN_SETTLEMENT))
    finally:
        await context.close()

    assert stored == {"code_run_id": "code"}
    assert said == {
        **row.model_dump(mode="json"),
        "source_reads": {
            "operation_id": "code:read",
            "reads": [{"source": "/work/notes.md"}],
        },
        "captured_files": _FILES.model_dump(mode="json"),
    }
    assert said["stdout_tail"] == "done\n"
