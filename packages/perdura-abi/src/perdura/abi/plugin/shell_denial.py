"""How a finished shell invocation's boundary refusals meet its exit status.

The exit status decides the outcome. A command that exits 0 succeeded, and the
refusals it met along the way (a version check the network boundary refused, a
path a scan could not read) are notices on its result. A command that exits
otherwise after meeting a refusal is refused: its failure carries that refusal,
as every other asynchronous Handle reports one. This module is the one reading
of both; the shell driver settles an invocation on it.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum

from perdura.abi.execution.expected_failure import expected_syscall_error
from perdura.abi.execution.syscall import (
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.plugin.permission_presentation import permission_object_label
from perdura.abi.plugin.permission_refusal import PermissionRefusal
from perdura.abi.tool.results import ShellCommandResult
from pydantic import BaseModel, ConfigDict, TypeAdapter

_PERMISSION_REFUSALS = TypeAdapter(tuple[PermissionRefusal, ...])

SHELL_BOUNDARY_DENIED = SyscallErrorCode("shell_boundary_denied")
"""The code of the failure a shell invocation the sandbox refused settles on."""


class ShellRefusalKind(StrEnum):
    """A refusal shape the boundary's classifier recognises structurally."""

    READ_ONLY_SYSTEM_PATH = "read_only_system_path"
    """A write the Host's system tree refused: the Task's view mounts it
    read-only for the ordinary Shell and ``shell.sudo`` alike."""

    PROTECTED_PATH = "protected_path"
    """A protected key or credential path: a command in the sandbox never opens
    one, and an approved ``shell.external`` command does."""


class ShellRefusalRoute(StrEnum):
    """The surface that does what a refused command could not."""

    SHELL_EXTERNAL = "shell.external"


class ShellBoundaryDenialDetails(BaseModel):
    """Structural boundary evidence and exact canonical permission refusals.

    Process output remains available on the failure. Only a refusal from the
    live permission boundary carries a validated automatic-request identity;
    stderr classification supplies no permission object or approval request.
    A scheduled command's refused firing names ``denied_path`` to the live
    policy as a write of that exact path; the policy, not stderr, decides
    whether a person is asked for it. ``refusal_kind`` names a recognised
    refusal shape, and ``route`` the surface that does what it refused.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    exit_code: int | None
    stdout: str
    stderr: str
    denied_path: str | None = None
    writable_roots: tuple[str, ...] = ()
    refusal_kind: ShellRefusalKind | None = None
    route: ShellRefusalRoute | None = None
    guidance: str
    permission_refusals: tuple[PermissionRefusal, ...] = ()


def _refusal_notice(refusal: PermissionRefusal) -> str:
    """One canonical refusal as a sentence that names what was refused."""

    error = refusal.to_exception()
    refused = ", ".join(
        dict.fromkeys(
            permission_object_label(requirement.object)
            for requirement in error.requirements
        )
    )
    return f"{refused}: {error.agent_sentence}"


def _boundary_notices(data: Mapping[str, object]) -> tuple[str, ...]:
    """What the boundary refused while one invocation ran, one sentence each.

    ``data`` is the command's result with the boundary fields
    ``_augment_with_boundary`` merged into it: a refusal recognised from the
    command's own diagnostics reads as its guidance, and each canonical
    permission refusal names the object it refused.
    """

    notices: list[str] = []
    guidance = data.get("guidance")
    if data.get("boundary_violation") is True and isinstance(guidance, str):
        notices.append(guidance)
    notices.extend(
        _refusal_notice(refusal)
        for refusal in _PERMISSION_REFUSALS.validate_python(
            data.get("permission_refusals") or ()
        )
    )
    return tuple(dict.fromkeys(notice for notice in notices if notice))


def shell_command_result(data: Mapping[str, object]) -> ShellCommandResult:
    """The result awaiting the Handle returns for an invocation that was not refused."""

    return ShellCommandResult.model_validate(
        {
            "exit_code": data.get("exit_code"),
            "stdout": data.get("stdout"),
            "stderr": data.get("stderr"),
            "refusals": list(_boundary_notices(data)),
        }
    )


def shell_boundary_denial(
    data: Mapping[str, object],
    *,
    invocation_id: str,
) -> SyscallError | None:
    """The failure one finished invocation settles on, when a boundary refused it.

    ``data`` is the command's result with the boundary fields
    ``_augment_with_boundary`` merged into it. A command that exited 0 is not
    refused: what the boundary refused along the way stays on its result. An
    invocation that hit no boundary and published no canonical permission
    refusal is not refused, whatever its exit code, and has no failure.
    """

    if data.get("exit_code") == 0:
        return None
    refusals = _PERMISSION_REFUSALS.validate_python(
        data.get("permission_refusals") or ()
    )
    if data.get("boundary_violation") is not True and not refusals:
        return None
    raw_guidance = data.get("guidance")
    guidance = (
        raw_guidance
        if isinstance(raw_guidance, str) and raw_guidance
        else " ".join(
            dict.fromkeys(refusal.to_exception().agent_sentence for refusal in refusals)
        )
        if refusals
        else "The sandbox refused a permission this command needed."
    )
    exit_code = data.get("exit_code")
    stdout = data.get("stdout")
    stderr = data.get("stderr")
    raw_path = data.get("denied_path")
    raw_roots = data.get("writable_roots")
    raw_kind = data.get("refusal_kind")
    raw_route = data.get("route")
    details = ShellBoundaryDenialDetails(
        exit_code=exit_code if isinstance(exit_code, int) else None,
        stdout=stdout if isinstance(stdout, str) else "",
        stderr=stderr if isinstance(stderr, str) else "",
        denied_path=raw_path if isinstance(raw_path, str) else None,
        writable_roots=(
            tuple(str(root) for root in raw_roots)
            if isinstance(raw_roots, list)
            else ()
        ),
        refusal_kind=ShellRefusalKind(raw_kind) if isinstance(raw_kind, str) else None,
        route=ShellRefusalRoute(raw_route) if isinstance(raw_route, str) else None,
        guidance=guidance,
        permission_refusals=refusals,
    )
    return expected_syscall_error(
        guidance,
        category=SyscallErrorCategory.POLICY,
        code=SHELL_BOUNDARY_DENIED,
        summary=(
            f"Shell invocation {invocation_id!r} was refused at a permission boundary"
        ),
        details=details.model_dump(mode="json"),
    )


__all__ = [
    "SHELL_BOUNDARY_DENIED",
    "ShellBoundaryDenialDetails",
    "ShellRefusalKind",
    "ShellRefusalRoute",
    "shell_boundary_denial",
    "shell_command_result",
]
