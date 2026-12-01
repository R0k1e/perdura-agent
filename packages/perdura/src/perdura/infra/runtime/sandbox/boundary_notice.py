"""Present the enforcement a resolved execution boundary actually holds.

Two readers. The operator reads every mode, realization and guarantee by its
name (`process_boundary_notice`). The Agent reads what its code is confined
in, in plain words (`agent_boundary_notice`): a mechanism name such as the
realization or a handshake timeout gives it nothing to act on. Both state the
same residual gaps with the same sentences.
"""

from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ResolvedProcessBoundary,
)

# What each resolved guarantee confines, in the Agent's words. A guarantee
# about the runtime's own mechanism confines nothing the Agent's code does.
_CONFINED: dict[ProcessBoundaryGuarantee, str | None] = {
    ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION: "files",
    ProcessBoundaryGuarantee.PRIVATE_TMP: "files",
    ProcessBoundaryGuarantee.COPY_ON_WRITE_HOME: "files",
    ProcessBoundaryGuarantee.PROCESS_LIFECYCLE: "processes",
    ProcessBoundaryGuarantee.USER_NAMESPACE: "processes",
    ProcessBoundaryGuarantee.PID_NAMESPACE: "processes",
    ProcessBoundaryGuarantee.IPC_NAMESPACE: "processes",
    ProcessBoundaryGuarantee.NO_NEW_PRIVILEGES: "processes",
    ProcessBoundaryGuarantee.CAPABILITY_DROP: "processes",
    ProcessBoundaryGuarantee.SYSCALL_RESTRICTIONS: "syscalls",
    ProcessBoundaryGuarantee.NATIVE_SECCOMP: "syscalls",
    ProcessBoundaryGuarantee.NETWORK_ISOLATION: "network",
    ProcessBoundaryGuarantee.TRANSPARENT_NETWORK_GATEWAY: "network",
    ProcessBoundaryGuarantee.ISOLATED_TASK_NETWORK: "network",
    ProcessBoundaryGuarantee.RESOURCE_LIMITS: "resources",
    ProcessBoundaryGuarantee.PYTHON_CONFINEMENT: None,
    ProcessBoundaryGuarantee.ZMQ_HANDSHAKE_TIMEOUT: None,
}
_CONFINED_ORDER = ("files", "processes", "syscalls", "network", "resources")
_SHARED_LOOPBACK = "your code shares loopback with the computer running it"


def _residual_lines(boundary: ResolvedProcessBoundary) -> list[str]:
    """The sentences that state what the boundary does not hold."""

    lines: list[str] = []
    if boundary.isolation_released:
        lines.append(
            "Python path/process guards and platform syscall restrictions are released. "
            "Direct Python and native I/O have the user's authority."
        )
    elif ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION not in boundary.guarantees:
        lines.append(
            "File confinement and process API guards run inside Python only. "
            "C extensions, ctypes and raw native syscalls can escape these checks; "
            "this is not an OS filesystem, syscall or network isolation boundary."
        )
    if ProcessBoundaryGuarantee.NETWORK_ISOLATION not in boundary.guarantees:
        lines.append(
            "Raw Python/native sockets are not mediated by network permissions. "
            "Network tools use the admitted endpoint permissions."
        )
    return lines


def process_boundary_notice(boundary: ResolvedProcessBoundary) -> str:
    """The operator's statement: every mode, realization and guarantee by name."""

    guarantees = ", ".join(item.value for item in boundary.guarantees) or "none"
    lines = [
        f"Sandbox mode: {boundary.mode.value}; realization: {boundary.kind.value}; "
        f"isolation released: {str(boundary.isolation_released).lower()}.",
        f"Resolved guarantees: {guarantees}.",
    ]
    if boundary.degradation is not None:
        lines.append(
            f"Degradation: {boundary.degradation.code.value}: "
            f"{boundary.degradation.detail}"
        )
    lines.extend(_residual_lines(boundary))
    if not boundary.isolates_the_task_network:
        lines.append(
            "The Task and Host share loopback; no separate Task network environment "
            "is guaranteed."
        )
    return "\n".join(lines)


def _listed(words: list[str]) -> str:
    if len(words) == 1:
        return words[0]
    return f"{', '.join(words[:-1])} and {words[-1]}"


def agent_boundary_notice(boundary: ResolvedProcessBoundary) -> str:
    """The Agent's statement: what its code is confined in, in plain words."""

    confined = {
        word
        for guarantee in boundary.guarantees
        if (word := _CONFINED.get(guarantee)) is not None
    }
    words = [word for word in _CONFINED_ORDER if word in confined]
    shares_loopback = not boundary.isolates_the_task_network
    lines: list[str] = []
    if words and not boundary.isolation_released:
        verb = "is" if words == ["network"] else "are"
        # Without OS file isolation the guards run inside Python only, which a
        # residual line states; the opening does not call that an OS sandbox.
        sandbox = (
            "an OS sandbox"
            if ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION in boundary.guarantees
            else "a sandbox"
        )
        opening = f"Your code runs in {sandbox}: {_listed(words)} {verb} confined"
        if shares_loopback:
            opening = f"{opening}; {_SHARED_LOOPBACK}"
        lines.append(f"{opening}.")
    elif shares_loopback:
        lines.append(f"{_SHARED_LOOPBACK[0].upper()}{_SHARED_LOOPBACK[1:]}.")
    if boundary.degradation is not None:
        lines.append("Some requested sandbox protections are unavailable.")
    lines.extend(_residual_lines(boundary))
    return "\n".join(lines)
