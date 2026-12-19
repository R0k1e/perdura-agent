"""Admit sandbox Python value transfers before syscall request persistence."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Protocol

from perdura.abi.execution.python_value import PythonValueTransfer
from perdura.abi.execution.syscall import SandboxSyscallRequest
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.kernel.execution.python_value import (
    PythonValueGraph,
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueSlot,
)
from perdura.primitive.identities import OccurredAt


class PythonValueTransferReader(Protocol):
    async def consume_python_value_transfer(self, uid: str) -> PythonValueGraph: ...


class SandboxSyscallArgumentNormalizer(Protocol):
    async def normalize(
        self,
        request: SandboxSyscallRequest,
        *,
        admit: bool,
    ) -> SandboxSyscallRequest: ...


class IdentitySandboxSyscallArgumentNormalizer:
    """Explicit normalizer for runtimes that expose no Python-value operations."""

    async def normalize(
        self,
        request: SandboxSyscallRequest,
        *,
        admit: bool,
    ) -> SandboxSyscallRequest:
        del admit
        return request


class PythonValueSandboxSyscallArgumentNormalizer:
    """Replace transient Run input transfers with deterministic durable refs."""

    _RUN_OPERATIONS: Mapping[str, tuple[str, str]] = {
        "agents.create": ("arguments_transfer", "return_contract_transfer"),
        "workspace.open": ("arguments_transfer", "return_contract_transfer"),
    }

    def __init__(
        self,
        *,
        repository: FilesystemPythonValueRepository,
        transfer_reader: PythonValueTransferReader,
        clock: Callable[[], OccurredAt],
    ) -> None:
        self._repository = repository
        self._transfer_reader = transfer_reader
        self._clock = clock

    async def normalize(
        self,
        request: SandboxSyscallRequest,
        *,
        admit: bool,
    ) -> SandboxSyscallRequest:
        transfer_fields = self._RUN_OPERATIONS.get(str(request.name))
        if transfer_fields is None:
            return request
        return await self._normalize_run_creation(
            request,
            transfer_fields=transfer_fields,
            admit=admit,
        )

    async def _normalize_run_creation(
        self,
        request: SandboxSyscallRequest,
        *,
        transfer_fields: tuple[str, str],
        admit: bool,
    ) -> SandboxSyscallRequest:
        if not isinstance(request.arguments, dict):
            raise ValueError(
                "PythonValueSandboxSyscallArgumentNormalizer.normalize: Run "
                "creation arguments must be a JSON object; "
                f"operation_id={request.operation_id!r} "
                f"actual_type={type(request.arguments).__name__!r}"
            )
        arguments = dict(request.arguments)
        arguments_transfer_field, contract_transfer_field = transfer_fields
        normalized = await self._normalize_run_fields(
            request,
            arguments,
            arguments_transfer_field=arguments_transfer_field,
            contract_transfer_field=contract_transfer_field,
            admit=admit,
        )
        return request.model_copy(update={"arguments": normalized})

    async def _normalize_run_fields(
        self,
        request: SandboxSyscallRequest,
        arguments: dict[str, object],
        *,
        arguments_transfer_field: str,
        contract_transfer_field: str,
        admit: bool,
    ) -> dict[str, object]:
        arguments_reference = await self._reference(
            request,
            arguments.get(arguments_transfer_field),
            slot=PythonValueSlot.CONTEXT_ARGUMENTS,
            admit=admit,
            required=True,
        )
        contract_reference = await self._reference(
            request,
            arguments.get(contract_transfer_field),
            slot=PythonValueSlot.CONTEXT_RETURN_CONTRACT,
            admit=admit,
            required=False,
        )
        del arguments[arguments_transfer_field]
        del arguments[contract_transfer_field]
        arguments["arguments_ref"] = arguments_reference
        arguments["return_contract_ref"] = contract_reference
        return arguments

    async def _reference(
        self,
        request: SandboxSyscallRequest,
        raw_transfer: object,
        *,
        slot: PythonValueSlot,
        admit: bool,
        required: bool,
    ) -> dict[str, object] | None:
        if raw_transfer is None:
            if required:
                raise ValueError(
                    "PythonValueSandboxSyscallArgumentNormalizer._reference: "
                    "required Python value transfer is absent; "
                    f"operation_id={request.operation_id!r} slot={slot.value!r}"
                )
            return None
        transfer = PythonValueTransfer.model_validate(raw_transfer)
        producer = PythonValueProducer(
            kind=PythonValueProducerKind.OPERATION,
            producer_id=PythonValueProducerId(str(request.operation_id)),
        )
        if admit:
            value = await self._transfer_reader.consume_python_value_transfer(
                transfer.shared_memory_uid
            )
            reference = self._repository.write(
                value,
                producer=producer,
                slot=slot,
                created_at=self._clock(),
            )
            return reference.model_dump(mode="json")
        deterministic_reference = self._repository.reference_for(
            producer=producer,
            slot=slot,
        )
        return deterministic_reference.model_dump(mode="json")


__all__ = [
    "IdentitySandboxSyscallArgumentNormalizer",
    "PythonValueSandboxSyscallArgumentNormalizer",
    "PythonValueTransferReader",
    "SandboxSyscallArgumentNormalizer",
]
