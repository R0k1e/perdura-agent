"""The files code read and wrote become Operations when the code settles."""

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
    FILE_WRITE_OP_UNLINK,
    CapturedFileWrite,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.rows import CODE_RUN_SETTLEMENT, OPERATION
from perdura.kernel.execution.captured_file_operations import CapturedFileOperations
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.vfs.policy.access_policy import (
    FileOperationDirection,
    file_operation_direction,
)
from perdura.primitive.identities import OperationId
from pydantic import ValidationError

_READ = CapturedFileRead(
    operation_id=OperationId("read"),
    op_name=FILE_READ_OP_OPEN_READ,
    path="/work/config.yaml",
    content_hash="a" * 64,
    byte_size=10_000_000,
)


def _write(**fields: object) -> CapturedFileWrite:
    return CapturedFileWrite.model_validate(
        {
            "operation_id": OperationId("write"),
            "op_name": FILE_WRITE_OP_OPEN_WRITE,
            "path": "/work/report.txt",
            "before_status": WriteContentCaptureStatus.CAPTURED,
            "before_text": "old",
            "after_status": WriteContentCaptureStatus.CAPTURED,
            "after_text": "new",
            **fields,
        }
    )


async def _settled_with(
    tmp_path: Path,
    captured: CapturedFileOperations,
    outcome: CodeRunOutcome = CodeRunOutcome.SUCCEEDED,
) -> dict[str, NativeOperationRecord]:
    lived = await open_lived_context(tmp_path / "domain.db")
    claim = await lived.runs(
        "code", await lived.answers(await lived.hears("Write the report"))
    )
    await lived.ends(claim, outcome=outcome, captured_files=captured)

    (settlement,) = await lived.store.read(lambda rows: rows.all(CODE_RUN_SETTLEMENT))
    # The settlement does not keep the files a second time.
    assert settlement.captured_files is None
    operations = await lived.store.read(lambda rows: rows.all(OPERATION))
    for operation in operations:
        assert operation.phase is OperationPhase.SETTLED
        assert operation.outcome is OperationOutcome.SUCCEEDED
        assert operation.origin == CodeRunOperationOrigin(
            claim_message_id=claim.claim_id
        )
    await lived.close()
    return {str(operation.operation_id): operation for operation in operations}


@pytest.mark.parametrize(
    "outcome",
    [CodeRunOutcome.SUCCEEDED, CodeRunOutcome.FAILED, CodeRunOutcome.CANCELLED],
)
async def test_what_code_read_and_wrote_are_calls_it_finished(
    tmp_path: Path, outcome: CodeRunOutcome
) -> None:
    calls = await _settled_with(
        tmp_path, CapturedFileOperations(reads=(_READ,), writes=(_write(),)), outcome
    )

    assert set(calls) == {"read", "write"}
    read, write = calls["read"].request, calls["write"].request
    assert file_operation_direction(str(read.name)) is FileOperationDirection.READ
    assert file_operation_direction(str(write.name)) is FileOperationDirection.WRITE
    # A read names its file and its version, never the content.
    assert read.arguments == {
        "path": "/work/config.yaml",
        "content_hash": "a" * 64,
        "byte_size": 10_000_000,
    }
    assert write.arguments["path"] == "/work/report.txt"
    assert write.arguments["before_text"] == "old"
    assert write.arguments["after_text"] == "new"


@pytest.mark.parametrize(
    ("change", "before", "after"),
    [
        (
            {
                "before_status": WriteContentCaptureStatus.ABSENT,
                "before_text": None,
            },
            ("absent", None),
            ("captured", "new"),
        ),
        (
            {
                "before_status": WriteContentCaptureStatus.OVER_THRESHOLD,
                "before_text": None,
            },
            ("over_threshold", None),
            ("captured", "new"),
        ),
        (
            {
                "op_name": FILE_WRITE_OP_UNLINK,
                "after_status": WriteContentCaptureStatus.ABSENT,
                "after_text": None,
            },
            ("captured", "old"),
            ("absent", None),
        ),
    ],
    ids=["new-file", "too-large-to-keep", "deleted"],
)
async def test_a_write_says_what_was_there_before_and_after(
    tmp_path: Path,
    change: dict[str, object],
    before: tuple[str, str | None],
    after: tuple[str, str | None],
) -> None:
    calls = await _settled_with(
        tmp_path, CapturedFileOperations(reads=(), writes=(_write(**change),))
    )

    arguments = calls["write"].request.arguments
    assert (arguments["before_status"], arguments["before_text"]) == before
    assert (arguments["after_status"], arguments["after_text"]) == after


def test_a_write_still_open_is_no_finished_call() -> None:
    with pytest.raises(ValidationError):
        CapturedFileOperations(
            reads=(), writes=(_write(after_status=None, after_text=None),)
        )
