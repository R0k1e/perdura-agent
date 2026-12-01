from __future__ import annotations

import io
import os
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TextIO

from perdura.abi.execution.python_value import validate_python_return
from perdura.infra.runtime.sandbox.blob_store import (
    shared_blob_journal_directory,
    write_python_value_shm,
    write_raw_shm,
)
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.syscall_bus import write_msg
from perdura.primitive.durable_io import make_directories
from pydantic import ValidationError

RETURN_CONTRACT_REJECTION_LOCATION = (
    "perdura/infra/runtime/sandbox/exec_output.py:validate_inline"
)


class StepTextAccumulator:
    """One ordered volatile text owner shared by both Step streams."""

    def __init__(
        self,
        *,
        spool_path: Path | None = None,
        closing_notes: Callable[[], str] | None = None,
    ) -> None:
        """``closing_notes`` yields the runtime's own factual lines for the
        Step, read once when the text is finished so they see its end state."""

        self._closing_notes = closing_notes
        self._parts: list[str] = []
        self._block_first_part = 0
        self._spool: TextIO | None = None
        if spool_path is not None:
            make_directories(spool_path.parent)
            self._spool = spool_path.open("w", encoding="utf-8")

    def append(self, text: str) -> None:
        if text:
            self._parts.append(text)
            if self._spool is not None:
                self._spool.write(text)
                self._spool.flush()

    def begin_block(self) -> None:
        """Mark where the block's own text starts.

        What is already here was written by the runtime about the submitted
        source, before any of it ran. It stays in the Step's text; it is not
        something the block produced.
        """
        self._block_first_part = len(self._parts)

    @property
    def block_wrote_text(self) -> bool:
        """Whether either stream received text since the block began."""
        return len(self._parts) > self._block_first_part

    @property
    def text(self) -> str:
        return "".join(self._parts)

    def finish(self) -> str:
        notes_source, self._closing_notes = self._closing_notes, None
        if notes_source is not None:
            notes = notes_source()
            if notes:
                separator = "" if not self._parts or self.text.endswith("\n") else "\n"
                self.append(f"{separator}{notes}\n")
        spool = self._spool
        if spool is not None:
            spool.close()
            self._spool = None
        return self.text


class PrintWriter(io.StringIO):
    def __init__(self, *, accumulator: StepTextAccumulator) -> None:
        super().__init__()
        self._accumulator = accumulator

    def write(self, s: str) -> int:
        if not s:
            return 0
        self._accumulator.append(s)
        return len(s)

    def flush(self) -> None:
        return None

    def getvalue(self) -> str:
        return self._accumulator.text

    def begin_block(self) -> None:
        self._accumulator.begin_block()

    @property
    def block_wrote_text(self) -> bool:
        return self._accumulator.block_wrote_text

    def finish(self) -> str:
        return self._accumulator.finish()


def validate_artifacts(
    payload: dict[str, Any],
    workdir: str,
) -> tuple[list[str], dict[str, Any]]:
    raw = payload["_artifact"]
    match raw:
        case str():
            paths = [raw]
        case list():
            paths = [str(p) for p in raw]
        case _:
            return [
                f"_artifact must be str or list[str], got {type(raw).__name__}"
            ], payload

    workdir_real = os.path.realpath(workdir)
    errors: list[str] = []
    resolved: list[str] = []
    for path in paths:
        abs_path = os.path.realpath(os.path.join(workdir_real, path))
        if not abs_path.startswith(workdir_real + os.sep) and abs_path != workdir_real:
            errors.append(f"_artifact path escapes workdir: {path!r}")
        elif not os.path.exists(abs_path):
            errors.append(f"_artifact file not found: {path!r}")
        else:
            resolved.append(abs_path)

    if errors:
        return errors, payload
    return [], {**payload, "_artifact": resolved}


def validate_inline(
    payload: object,
    ns: dict[str, Any],
    ctx: SandboxProcessContext,
) -> tuple[list[str], Any]:
    errors: list[str] = []
    resolved_payload = payload
    if isinstance(payload, Mapping) and "_artifact" in payload:
        payload_map = {str(key): value for key, value in payload.items()}
        artifact_errors, resolved_payload = validate_artifacts(payload_map, ctx.workdir)
        errors.extend(artifact_errors)
    return_contract = ns.get("_return_contract")
    try:
        validated_payload = validate_python_return(
            resolved_payload,
            return_contract,
        )
    except Exception as error:
        errors.append(_return_contract_error_sentence(error))
        return errors, resolved_payload
    return errors, validated_payload


def _return_contract_error_sentence(error: Exception) -> str:
    """The returned value's field-level reasons, with no internal location.

    This message becomes
    `StepError.summary` (`exec_flow.py`'s "Goal validation failed:\n" +
    "\n".join(validation_errors)`), which is what
    `step_report_transform.StepReportProjection.error_sentence` now surfaces
    to the Agent verbatim for a `RETURN_CONTRACT_REJECTION_LOCATION` failure.
    It therefore states neither this module's file location nor Python
    type names (MBX-004). A `pydantic.ValidationError` (the only exception
    `validate_python_return` raises for a value that fails its contract) is
    rendered as one reason per field, `loc: msg`, the same shape a caller
    already reads with `.errors()`; any other exception (a misconfigured
    contract, not a value shape one) keeps its plain message with no
    location prefix or type-name tail.
    """

    if isinstance(error, ValidationError):
        reasons = "; ".join(
            f"{'.'.join(str(part) for part in issue['loc']) or 'value'}: {issue['msg']}"
            for issue in error.errors()
        )
        return f"The returned value did not match its return contract: {reasons}"
    return f"The returned value did not match its return contract: {error}"


def shm_put_raw_impl(
    ctx: SandboxProcessContext,
    data: bytes | memoryview,
    *,
    purpose: str,
) -> str:
    """Hand ``data`` to the Host as one segment of exactly its size."""
    uid = write_raw_shm(
        data,
        namespace=ctx.blob_namespace,
        journal_directory=shared_blob_journal_directory(ctx.patch),
    )
    write_msg(
        ctx,
        {
            "type": "shm_created",
            "uid": uid,
            "purpose": purpose,
            "request_id": uuid.uuid4().hex,
        },
    )
    return uid


def shm_put_python_value_impl(
    ctx: SandboxProcessContext,
    value: object,
    *,
    purpose: str,
) -> str:
    uid = write_python_value_shm(
        value,
        namespace=ctx.blob_namespace,
        journal_directory=shared_blob_journal_directory(ctx.patch),
    )
    write_msg(
        ctx,
        {
            "type": "shm_created",
            "uid": uid,
            "purpose": purpose,
            "request_id": uuid.uuid4().hex,
        },
    )
    return uid
