"""Which failures can succeed later, and which are damage."""

import errno
import sqlite3
from pathlib import Path

import pytest
from perdura.abi.observability import ContextOwnerFailure, ContextUnavailableCause
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.process.exhausted_resource import (
    failure_to_try_again,
    refused_store_failure,
)
from perdura.kernel.messaging.message_log import MessageLogOperationFailed
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.contract_family("runtime.context")


def _sqlite(code: int) -> sqlite3.OperationalError:
    error = sqlite3.OperationalError("injected")
    error.sqlite_errorcode = code
    return error


def _raised_from(error: Exception, cause: BaseException) -> Exception:
    try:
        raise error from cause
    except Exception as raised:
        return raised


@pytest.mark.parametrize(
    ("error", "failure"),
    [
        (OSError(errno.EMFILE, "x"), ContextOwnerFailure.OPEN_FILES_EXHAUSTED),
        (OSError(errno.ENFILE, "x"), ContextOwnerFailure.OPEN_FILES_EXHAUSTED),
        (OSError(errno.ENOSPC, "x"), ContextOwnerFailure.DISK_FULL),
        (OSError(errno.EDQUOT, "x"), ContextOwnerFailure.DISK_FULL),
        (MemoryError(), ContextOwnerFailure.MEMORY_EXHAUSTED),
        (_sqlite(sqlite3.SQLITE_FULL), ContextOwnerFailure.DISK_FULL),
        (_sqlite(sqlite3.SQLITE_IOERR_NOMEM), ContextOwnerFailure.MEMORY_EXHAUSTED),
        (OSError(errno.EACCES, "x"), None),
        (OSError(errno.ENOENT, "x"), None),
        (_sqlite(sqlite3.SQLITE_NOTADB), None),
        (_sqlite(sqlite3.SQLITE_IOERR_READ), None),
        (ValueError("x"), None),
    ],
)
def test_the_failure_names_its_resource(
    error: Exception, failure: ContextOwnerFailure | None
) -> None:
    assert failure_to_try_again(error) is failure
    translated = MessageLogOperationFailed(
        location="test", path=Path("store"), reason="translated"
    )
    assert failure_to_try_again(_raised_from(translated, error)) is failure
    assert failure_to_try_again(ExceptionGroup("tasks", [error])) is failure


def test_damage_met_first_is_not_hidden_by_a_full_disk(tmp_path: Path) -> None:
    cleanup = _raised_from(OSError(errno.ENOSPC, "x"), _sqlite(sqlite3.SQLITE_CORRUPT))
    assert failure_to_try_again(cleanup) is None
    assert refused_store_failure(cleanup, tmp_path) is None


def test_only_a_store_that_is_there_is_refused_without_a_reason(tmp_path: Path) -> None:
    absent = tmp_path / "absent"
    with pytest.raises(sqlite3.OperationalError) as refused:
        sqlite3.connect(f"file:{absent}?mode=ro", uri=True)
    assert refused_store_failure(refused.value, absent) is None
    absent.mkdir()
    assert (
        refused_store_failure(refused.value, absent)
        is ContextOwnerFailure.STORE_NOT_OPENED
    )


@pytest.mark.parametrize("failure", list(ContextOwnerFailure))
def test_a_typed_refusal_is_believed(failure: ContextOwnerFailure) -> None:
    refusal = _raised_from(
        ContextRuntimeUnavailableError(
            ContextId("context"),
            cause=ContextUnavailableCause.OWNER_FAILED,
            failure=failure,
        ),
        OSError(errno.EMFILE, "x"),
    )
    expected = failure if failure.is_tried_again else None
    assert failure_to_try_again(refusal) is expected
