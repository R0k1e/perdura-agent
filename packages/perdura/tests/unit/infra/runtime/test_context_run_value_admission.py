"""The actual Context call boundary persists transfers before recording a syscall."""

from pathlib import Path

import pytest
from helpers.python_values import encoded_python_value
from perdura.abi.execution.python_value import PythonValueRef
from perdura.abi.execution.syscall import (
    SandboxSyscallRequest,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.infra.runtime.execution.python_value_syscall import (
    PythonValueSandboxSyscallArgumentNormalizer,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.infra.runtime.sandbox.python_value import materialize_python_value
from perdura.kernel.context.python_value_retention import invocation_request_value_refs
from perdura.kernel.execution.python_value import (
    PythonValueGraph,
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueSlot,
)
from perdura.primitive.identities import OccurredAt, OperationId, StepId


class TransferReader:
    def __init__(self) -> None:
        self.reads: list[str] = []

    async def consume_python_value_transfer(self, uid: str) -> PythonValueGraph:
        self.reads.append(uid)
        return encoded_python_value({"question": "retained"})


@pytest.mark.anyio
async def test_context_creation_transfer_becomes_durable_value_before_recording(
    tmp_path: Path,
) -> None:
    repository = FilesystemPythonValueRepository(tmp_path)
    reader = TransferReader()
    normalizer = PythonValueSandboxSyscallArgumentNormalizer(
        repository=repository,
        transfer_reader=reader,
        clock=lambda: OccurredAt(5),
    )
    request = SandboxSyscallRequest(
        operation_id=OperationId("operation"),
        step_id=StepId("step"),
        deadline_at=OccurredAt(10),
        name=SyscallName("agents.create"),
        arguments={
            "goal": "Find answer",
            "arguments_transfer": {"shared_memory_uid": "transfer"},
            "return_contract_transfer": None,
        },
    )
    normalized = await normalizer.normalize(request, admit=True)
    assert isinstance(normalized.arguments, dict)
    reference = PythonValueRef.model_validate(normalized.arguments["arguments_ref"])
    retained = invocation_request_value_refs(
        SyscallRequest(
            name=request.name,
            result_authority=MessageAuthority.RUNTIME,
            arguments=normalized.arguments,
        )
    )
    assert retained == (reference,)
    assert repository.prune(frozenset(retained)) == ()
    assert materialize_python_value(repository.read(reference)) == {
        "question": "retained"
    }
    retried = await normalizer.normalize(request, admit=False)
    assert retried == normalized
    assert reader.reads == ["transfer"]


def test_delegated_value_is_self_contained_and_reuses_exact_canonical_bytes(
    tmp_path: Path,
) -> None:
    source = FilesystemPythonValueRepository(tmp_path / "source")
    target = FilesystemPythonValueRepository(tmp_path / "target")
    original = source.write(
        {"nested": [1, 2]},
        producer=PythonValueProducer(
            kind=PythonValueProducerKind.OPERATION,
            producer_id=PythonValueProducerId("source-op"),
        ),
        slot=PythonValueSlot.CONTEXT_ARGUMENTS,
        created_at=OccurredAt(1),
    )
    producer = PythonValueProducer(
        kind=PythonValueProducerKind.CONTEXT,
        producer_id=PythonValueProducerId("target-context"),
    )
    delegated = target.copy_from(
        source,
        original,
        producer=producer,
        slot=PythonValueSlot.CONTEXT_ARGUMENTS,
        created_at=OccurredAt(2),
    )
    assert delegated == target.copy_from(
        source,
        original,
        producer=producer,
        slot=PythonValueSlot.CONTEXT_ARGUMENTS,
        created_at=OccurredAt(3),
    )
    assert delegated != original
    source.prune(frozenset())
    assert materialize_python_value(target.read(delegated)) == {"nested": [1, 2]}
