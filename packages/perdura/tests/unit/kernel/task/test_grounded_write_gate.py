"""Unit coverage for Context-derived pre-write grounding projections."""

from __future__ import annotations

import hashlib
import os

import pytest
from perdura.abi.execution.file_write_capture import GroundedWriteGrant
from perdura.abi.execution.syscall import (
    OperationOrigin,
    StepOperationOrigin,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.kernel.execution.grounded_write_gate import (
    grants_for_known_versions,
    grounded_write_grants,
    merge_grounded_write_versions,
    operation_grounded_write_versions,
)
from perdura.kernel.operation.records import NativeOperationState
from perdura.kernel.syscall.messages import (
    SYSCALL_REQUESTED,
    SYSCALL_SUCCEEDED,
    SyscallExecutionStarted,
    SyscallRequested,
    SyscallSucceeded,
    reduce_syscall_message,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
)
from perdura.primitive.operation_identity import derive_operation_id

_CONTEXT = ContextId("context")


def _content_hash(text: str) -> str:
    """The same identity the write-capture path records for file content."""

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _message(
    name: str,
    message_id: str,
    data: object,
    at: float,
    *,
    caused_by: str | None = None,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:job:task"),
            ),
            at=OccurredAt(at),
            caused_by=MessageId(caused_by) if caused_by is not None else None,
        ),
        data=data,
    )


def _operation_id(step_id: StepId) -> OperationId:
    return OperationId(derive_operation_id(step_id=str(step_id), operation_ordinal=1))


def _record_show(
    operations: NativeOperationState,
    *,
    step_id: StepId,
    context_id: ContextId,
    run_id: RunId,
    path: str,
    sha256: str,
    content_bytes: int | None = None,
    observed_content: bool | None = None,
    resolved_path: str | None = None,
) -> NativeOperationState:
    operation_id = _operation_id(step_id)
    origin: OperationOrigin = StepOperationOrigin(step_id=step_id)
    request = SyscallRequest(
        name="file.show",
        result_authority=MessageAuthority.RUNTIME,
        arguments={"path": path, "source_path": path, "page": 1},
    )
    request_message_id = f"{step_id}-request"
    result_value: dict[str, object] = {
        "kind": "text",
        "sha256": sha256,
        "resolved_path": resolved_path or os.path.realpath(path),
    }
    if content_bytes is not None:
        result_value["content_bytes"] = content_bytes
    if observed_content is not None:
        result_value["observed_content"] = observed_content
    for message in (
        _message(
            SYSCALL_REQUESTED,
            request_message_id,
            SyscallRequested(
                host_handle_source_operation_id=None,
                operation_id=operation_id,
                context_id=context_id,
                run_id=run_id,
                origin=origin,
                request=request,
                deadline_at=None,
            ),
            1.0,
        ),
        _message(
            "syscall.execution_started",
            f"{step_id}-started",
            SyscallExecutionStarted(operation_id=operation_id),
            1.1,
            caused_by=request_message_id,
        ),
        _message(
            SYSCALL_SUCCEEDED,
            f"{step_id}-success",
            SyscallSucceeded(
                operation_id=operation_id,
                result=SyscallResult(value=result_value),
            ),
            1.2,
            caused_by=request_message_id,
        ),
    ):
        operations = reduce_syscall_message(operations, message)
    return operations


def _record_memory_write(
    operations: NativeOperationState,
    *,
    step_id: StepId,
    context_id: ContextId,
    run_id: RunId,
    path: str,
    sha256: str,
    content_bytes: int | None = None,
    extra: dict[str, object] | None = None,
) -> NativeOperationState:
    operation_id = _operation_id(step_id)
    origin: OperationOrigin = StepOperationOrigin(step_id=step_id)
    request = SyscallRequest(
        name="memory.write_entry",
        result_authority=MessageAuthority.RUNTIME,
        arguments={"scope": "job", "entry": {"path": "notes/fact"}},
    )
    request_message_id = f"{step_id}-memory-request"
    result_value: dict[str, object] = {"document_file": path, "sha256": sha256}
    if content_bytes is not None:
        result_value["content_bytes"] = content_bytes
    if extra:
        result_value.update(extra)
    for message in (
        _message(
            SYSCALL_REQUESTED,
            request_message_id,
            SyscallRequested(
                host_handle_source_operation_id=None,
                operation_id=operation_id,
                context_id=context_id,
                run_id=run_id,
                origin=origin,
                request=request,
                deadline_at=None,
            ),
            1.0,
        ),
        _message(
            "syscall.execution_started",
            f"{step_id}-memory-started",
            SyscallExecutionStarted(operation_id=operation_id),
            1.1,
            caused_by=request_message_id,
        ),
        _message(
            SYSCALL_SUCCEEDED,
            f"{step_id}-memory-success",
            SyscallSucceeded(
                operation_id=operation_id,
                result=SyscallResult(value=result_value),
            ),
            1.2,
            caused_by=request_message_id,
        ),
    ):
        operations = reduce_syscall_message(operations, message)
    return operations


def _record_write(
    operations: NativeOperationState,
    *,
    step_id: StepId,
    ordinal: int,
    context_id: ContextId,
    run_id: RunId,
    path: str,
    before_text: str | None,
    after_text: str,
    at: float,
) -> NativeOperationState:
    """Record one captured write, stamped exactly as a same-Step write is.

    A `before_text` of `None` records a write that found no file at the path.

    Every write captured inside one Step carries that Step's own settlement
    instant, so two writes to one path in one Step carry the same
    `requested_at` and only their commit order tells them apart.
    """

    operation_id = OperationId(
        derive_operation_id(step_id=str(step_id), operation_ordinal=ordinal)
    )
    request_message_id = f"{step_id}-write-{ordinal}-request"
    for message in (
        _message(
            SYSCALL_REQUESTED,
            request_message_id,
            SyscallRequested(
                host_handle_source_operation_id=None,
                operation_id=operation_id,
                context_id=context_id,
                run_id=run_id,
                origin=StepOperationOrigin(step_id=step_id),
                request=SyscallRequest(
                    name="file.write",
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={
                        "path": path,
                        **(
                            {"before_status": "absent"}
                            if before_text is None
                            else {
                                "before_status": "captured",
                                "before_text": before_text,
                            }
                        ),
                        "after_status": "captured",
                        "after_text": after_text,
                        "after_sha256": _content_hash(after_text),
                    },
                ),
                deadline_at=None,
            ),
            at,
        ),
        _message(
            "syscall.execution_started",
            f"{step_id}-write-{ordinal}-started",
            SyscallExecutionStarted(operation_id=operation_id),
            at,
            caused_by=request_message_id,
        ),
        _message(
            SYSCALL_SUCCEEDED,
            f"{step_id}-write-{ordinal}-success",
            SyscallSucceeded(
                operation_id=operation_id,
                result=SyscallResult(value={"ok": True}),
            ),
            at,
            caused_by=request_message_id,
        ),
    ):
        operations = reduce_syscall_message(operations, message)
    return operations


def test_two_same_step_writes_to_one_path_resolve_by_commit_order() -> None:
    """COST-COMMIT-008: the later commit is the file's current content.

    Both writes carry the Step's own settlement stamp, so a wall clock cannot
    order them at all. Commit order can, and it says the file now holds what
    the second write left, which is the grant a later Step is given.
    """

    run_id = RunId("task-1")
    path = "/task/notes.md"
    first = "first"
    second = "second"
    third = "third"
    operations = _record_show(
        NativeOperationState(),
        step_id=StepId("step-show"),
        context_id=_CONTEXT,
        run_id=run_id,
        path=path,
        sha256=_content_hash(first),
    )
    operations = _record_write(
        operations,
        step_id=StepId("step-write"),
        ordinal=1,
        context_id=_CONTEXT,
        run_id=run_id,
        path=path,
        before_text=first,
        after_text=second,
        at=9.0,
    )
    operations = _record_write(
        operations,
        step_id=StepId("step-write"),
        ordinal=2,
        context_id=_CONTEXT,
        run_id=run_id,
        path=path,
        before_text=second,
        after_text=third,
        at=9.0,
    )

    grants = grounded_write_grants(
        context_id=_CONTEXT,
        operations=operations,
    )

    assert {grant.sha256 for grant in grants} == {
        _content_hash(first),
        _content_hash(second),
        _content_hash(third),
    }


@pytest.mark.parametrize(
    ("case_value_1", "case_value_2", "case_value_3", "case_value_4", "case_value_5"),
    [
        pytest.param(
            "/task/screenshot.png",
            "created",
            "overwritten",
            "step-overwrite",
            "overwritten",
            id="a_create_by_this_task_seeds_the_chain_a_later_step_may_mutate",
        ),
        pytest.param(
            "/task/created.txt",
            "tampered-by-something-else",
            "never-adopted",
            "step-after-tamper",
            "created",
            id="a_change_outside_the_chain_after_a_create_breaks_it",
        ),
    ],
)
def test_a_create_by_this_task_seeds_the_chain_a_later_step_may_mutate(
    case_value_1: str,
    case_value_2: str,
    case_value_3: str,
    case_value_4: str,
    case_value_5: str,
) -> None:
    run_id = RunId("task-1")
    path = case_value_1
    operations = _record_write(
        NativeOperationState(),
        step_id=StepId("step-create"),
        ordinal=1,
        context_id=_CONTEXT,
        run_id=run_id,
        path=path,
        before_text=None,
        after_text="created",
        at=9.0,
    )
    operations = _record_write(
        operations,
        step_id=StepId(case_value_4),
        ordinal=1,
        context_id=_CONTEXT,
        run_id=run_id,
        path=path,
        before_text=case_value_2,
        after_text=case_value_3,
        at=10.0,
    )
    grants = grounded_write_grants(
        context_id=_CONTEXT,
        operations=operations,
    )
    assert {grant.sha256 for grant in grants} == {
        _content_hash("created"),
        _content_hash(case_value_3),
    }


def test_a_succeeded_memory_write_entry_seeds_this_task_create_grant() -> None:
    run_id = RunId("task-1")
    path = "/task/memory/notes.md"
    body = "one assertion"
    operations = _record_memory_write(
        NativeOperationState(),
        step_id=StepId("step-write"),
        context_id=_CONTEXT,
        run_id=run_id,
        path=path,
        sha256=_content_hash(body),
        content_bytes=len(body.encode("utf-8")),
    )

    grants = grounded_write_grants(
        context_id=_CONTEXT,
        operations=operations,
    )

    assert grants == (
        GroundedWriteGrant(path=os.path.realpath(path), sha256=_content_hash(body)),
    )


def test_a_succeeded_memory_write_entry_seeds_created_index_files() -> None:
    run_id = RunId("task-1")
    document = "/task/memory/ops/notes.md"
    own_index = "/task/memory/ops/index.md"
    parent_index = "/task/memory/index.md"
    body = "one assertion"
    own_hash = _content_hash("* [Notes](notes.md)\n")
    parent_hash = _content_hash("* [ops](ops/)\n")
    operations = _record_memory_write(
        NativeOperationState(),
        step_id=StepId("step-write"),
        context_id=_CONTEXT,
        run_id=run_id,
        path=document,
        sha256=_content_hash(body),
        content_bytes=len(body.encode("utf-8")),
        extra={
            "index_file": own_index,
            "index_sha256": own_hash,
            "index_content_bytes": 20,
            "index_files": [
                {"path": own_index, "sha256": own_hash, "content_bytes": 20},
                {"path": parent_index, "sha256": parent_hash, "content_bytes": 14},
            ],
        },
    )

    grants = grounded_write_grants(
        context_id=_CONTEXT,
        operations=operations,
    )

    assert grants == (
        GroundedWriteGrant(path=os.path.realpath(parent_index), sha256=parent_hash),
        GroundedWriteGrant(path=os.path.realpath(own_index), sha256=own_hash),
        GroundedWriteGrant(path=os.path.realpath(document), sha256=_content_hash(body)),
    )


def test_a_memory_write_over_the_capture_threshold_seeds_nothing() -> None:
    run_id = RunId("task-1")
    path = "/task/memory/large.md"
    operations = _record_memory_write(
        NativeOperationState(),
        step_id=StepId("step-write"),
        context_id=_CONTEXT,
        run_id=run_id,
        path=path,
        sha256=_content_hash("body"),
        content_bytes=10_000_000,
    )

    grants = grounded_write_grants(
        context_id=_CONTEXT,
        operations=operations,
    )

    assert grants == ()


def test_a_create_alone_projects_the_hash_of_what_it_wrote() -> None:
    run_id = RunId("task-1")
    path = "/task/created.txt"
    operations = _record_write(
        NativeOperationState(),
        step_id=StepId("step-create"),
        ordinal=1,
        context_id=_CONTEXT,
        run_id=run_id,
        path=path,
        before_text=None,
        after_text="created",
        at=9.0,
    )

    grants = grounded_write_grants(
        context_id=_CONTEXT,
        operations=operations,
    )

    assert grants == (GroundedWriteGrant(path=path, sha256=_content_hash("created")),)


def test_a_successful_overwrite_records_its_result_as_known() -> None:
    """A successful write contributes its resulting byte identity."""

    run_id = RunId("task-1")
    operations = _record_write(
        NativeOperationState(),
        step_id=StepId("step-overwrite"),
        ordinal=1,
        context_id=_CONTEXT,
        run_id=run_id,
        path="/task/preexisting.txt",
        before_text="was already here",
        after_text="overwritten",
        at=9.0,
    )

    assert grounded_write_grants(
        context_id=_CONTEXT,
        operations=operations,
    ) == (
        GroundedWriteGrant(
            path="/task/preexisting.txt", sha256=_content_hash("overwritten")
        ),
    )


def test_no_history_produces_no_grants() -> None:
    assert (
        grounded_write_grants(
            context_id=_CONTEXT,
            operations=NativeOperationState(),
        )
        == ()
    )


def test_settled_file_show_projects_a_path_hash_grant() -> None:
    run_id = RunId("task-1")
    path = "/task/scheduler.txt"
    digest = "a" * 64
    operations = _record_show(
        NativeOperationState(),
        step_id=StepId("step-show"),
        context_id=_CONTEXT,
        run_id=run_id,
        path=path,
        sha256=digest,
    )

    grants = grounded_write_grants(
        context_id=_CONTEXT,
        operations=operations,
    )

    assert len(grants) == 1
    assert grants[0].path == path
    assert grants[0].sha256 == digest


def test_a_show_that_did_not_observe_content_grants_nothing() -> None:
    run_id = RunId("task-1")
    path = "/task/blob.bin"
    operations = _record_show(
        NativeOperationState(),
        step_id=StepId("step-show"),
        context_id=_CONTEXT,
        run_id=run_id,
        path=path,
        sha256="c" * 64,
        observed_content=False,
    )

    assert (
        grounded_write_grants(
            context_id=_CONTEXT,
            operations=operations,
        )
        == ()
    )


def test_a_show_that_did_not_observe_content_does_not_replace_a_grant() -> None:
    run_id = RunId("task-1")
    path = "/task/notes.txt"
    digest = "a" * 64
    operations = _record_show(
        NativeOperationState(),
        step_id=StepId("step-show"),
        context_id=_CONTEXT,
        run_id=run_id,
        path=path,
        sha256=digest,
    )
    operations = _record_show(
        operations,
        step_id=StepId("step-unattachable"),
        context_id=_CONTEXT,
        run_id=run_id,
        path=path,
        sha256="e" * 64,
        observed_content=False,
    )

    grants = grounded_write_grants(
        context_id=_CONTEXT,
        operations=operations,
    )

    assert grants == (GroundedWriteGrant(path=path, sha256=digest),)


def test_a_path_over_the_capture_threshold_produces_no_grant() -> None:
    """STATED-GUARANTEE-003: authorize_write_before_mutation can never
    re-read an over-threshold path to compare against a grant
    (capture_file_content reports it OVER_THRESHOLD, not CAPTURED), so
    projecting one for it would be a phantom claim of a bound the write
    side cannot check. This reproduces the asymmetry this clause closes:
    before the fix, a file.show over the capture threshold still produced a
    grant purely because the read side applied no such bound.
    """
    run_id = RunId("task-1")
    path = "/task/oversized.txt"
    operations = _record_show(
        NativeOperationState(),
        step_id=StepId("step-show"),
        context_id=_CONTEXT,
        run_id=run_id,
        path=path,
        sha256="b" * 64,
        content_bytes=2 * 1024 * 1024,
    )

    grants = grounded_write_grants(
        context_id=_CONTEXT,
        operations=operations,
        threshold_bytes=1024 * 1024,
    )

    assert grants == ()
    # Current-state preparation can apply a changed bound without reloading
    # the Operation. The retained fact names the version and its measured size.
    (operation,) = operations.operations
    known = merge_grounded_write_versions(
        (), operation_grounded_write_versions(operation)
    )
    assert grants_for_known_versions(known, threshold_bytes=1024 * 1024) == ()
    assert grants_for_known_versions(known, threshold_bytes=2 * 1024 * 1024) == (
        GroundedWriteGrant(path=path, sha256="b" * 64),
    )


def test_a_path_within_the_capture_threshold_still_grants() -> None:
    run_id = RunId("task-1")
    path = "/task/small.txt"
    digest = "d" * 64
    operations = _record_show(
        NativeOperationState(),
        step_id=StepId("step-show"),
        context_id=_CONTEXT,
        run_id=run_id,
        path=path,
        sha256=digest,
        content_bytes=512,
    )

    grants = grounded_write_grants(
        context_id=_CONTEXT,
        operations=operations,
        threshold_bytes=1024 * 1024,
    )

    assert grants == (GroundedWriteGrant(path=path, sha256=digest),)


def test_grants_survive_execution_boundaries() -> None:
    operations = _record_show(
        NativeOperationState(),
        step_id=StepId("step-show"),
        context_id=_CONTEXT,
        run_id=RunId("task-1"),
        path="/task/scheduler.txt",
        sha256="b" * 64,
    )

    assert grounded_write_grants(
        context_id=_CONTEXT,
        operations=operations,
    ) == (
        GroundedWriteGrant(
            path=os.path.realpath("/task/scheduler.txt"), sha256="b" * 64
        ),
    )


def test_same_opaque_run_id_in_another_context_cannot_supply_grounding() -> None:
    run_id = RunId("same-opaque-run")
    path = "/workspace/notes.md"
    operations = _record_show(
        NativeOperationState(),
        context_id=_CONTEXT,
        run_id=run_id,
        step_id=StepId("own-step"),
        path=path,
        sha256="a" * 64,
    )
    operations = _record_show(
        operations,
        context_id=ContextId("foreign"),
        run_id=run_id,
        step_id=StepId("foreign-step"),
        path=path,
        sha256="b" * 64,
    )
    assert grounded_write_grants(
        context_id=_CONTEXT,
        operations=operations,
    ) == (GroundedWriteGrant(path=path, sha256="a" * 64),)


@pytest.mark.parametrize("invalid_digest", ("legacy-hash", "z" * 64))
def test_an_opaque_observation_is_not_a_grounded_byte_version(
    invalid_digest: str,
) -> None:
    operations = _record_show(
        NativeOperationState(),
        step_id=StepId("legacy-show"),
        context_id=_CONTEXT,
        run_id=RunId("task"),
        path="/task/old.txt",
        sha256=invalid_digest,
    )
    operations = _record_show(
        operations,
        step_id=StepId("valid-show"),
        context_id=_CONTEXT,
        run_id=RunId("task"),
        path="/task/new.txt",
        sha256="a" * 64,
    )
    assert grounded_write_grants(context_id=_CONTEXT, operations=operations) == (
        GroundedWriteGrant(path="/task/new.txt", sha256="a" * 64),
    )
    assert len(operations.operations) == 2


def test_an_opaque_memory_digest_does_not_discard_valid_index_evidence() -> None:
    operations = _record_memory_write(
        NativeOperationState(),
        step_id=StepId("memory-write"),
        context_id=_CONTEXT,
        run_id=RunId("task"),
        path="/task/memory/notes.md",
        sha256="legacy-hash",
        extra={
            "index_file": "/task/memory/index.md",
            "index_sha256": "b" * 64,
            "index_files": [
                {"path": "/task/memory/old/index.md", "sha256": "invalid"},
                {"path": "/task/memory/new/index.md", "sha256": "c" * 64},
            ],
        },
    )
    assert grounded_write_grants(context_id=_CONTEXT, operations=operations) == (
        GroundedWriteGrant(path="/task/memory/index.md", sha256="b" * 64),
        GroundedWriteGrant(path="/task/memory/new/index.md", sha256="c" * 64),
    )
