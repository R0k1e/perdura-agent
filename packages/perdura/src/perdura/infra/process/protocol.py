from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal, NewType

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

BrokerRequestId = NewType("BrokerRequestId", str)
BrokerProcessId = NewType("BrokerProcessId", str)

PROCESS_STREAM_CHUNK_BYTES = 16 * 1024
PROCESS_OUTPUT_WINDOW_BYTES = 256 * 1024


class BrokerMessageKind(StrEnum):
    READY = "ready"
    SPAWN = "spawn"
    SPAWNED = "spawned"
    ACQUIRED = "acquired"
    CONFIRM = "confirm"
    SPAWN_FAILED = "spawn_failed"
    STDIN = "stdin"
    STDIN_DRAINED = "stdin_drained"
    OUTPUT_CREDIT = "output_credit"
    SIGNAL = "signal"
    OUTPUT = "output"
    EXITED = "exited"
    SHUTDOWN = "shutdown"


class ManagedProcessKind(StrEnum):
    AGENT_BOOTSTRAP = "agent_bootstrap"
    COMPUTE = "compute"
    SHELL = "shell"
    TAILSCALE = "tailscale"
    SETUP = "setup"
    PROBE = "probe"
    HOOK = "hook"
    NETWORK_GATEWAY = "network_gateway"
    CONNECTOR = "connector"


class ProcessStreamMode(StrEnum):
    INHERIT = "inherit"
    PIPE = "pipe"
    DEVNULL = "devnull"
    STDOUT = "stdout"


class ProcessOutputChannel(StrEnum):
    STDOUT = "stdout"
    STDERR = "stderr"


class ReapSource(StrEnum):
    """Which mechanism produced a ProcessExited outcome.

    `OS_WAIT` is the ordinary path: `asyncio.subprocess.Process.wait()`
    resolved from the OS's own child-exit notification. `LIVENESS_FALLBACK`
    names the exceptional path: that call did not resolve within its bounded
    poll window, and an independent process-identity check confirmed the
    process was gone anyway (see `perdura.infra.process.process_liveness`).
    Diagnostic only -- no consumer branches control flow on this value.
    """

    OS_WAIT = "os_wait"
    LIVENESS_FALLBACK = "liveness_fallback"


class BrokerModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class BrokerReady(BrokerModel):
    kind: Literal[BrokerMessageKind.READY] = BrokerMessageKind.READY


class SpawnProcess(BrokerModel):
    kind: Literal[BrokerMessageKind.SPAWN] = BrokerMessageKind.SPAWN
    request_id: BrokerRequestId
    process_id: BrokerProcessId
    process_kind: ManagedProcessKind
    argv: tuple[str, ...]
    cwd: str | None
    environment: tuple[tuple[str, str], ...] | None
    stdin: ProcessStreamMode
    stdout: ProcessStreamMode
    stderr: ProcessStreamMode
    new_session: bool
    inherited_descriptors: tuple[int, ...]
    bootstrap_view_export_descriptor: int | None = None
    cwd_descriptor: int | None = None

    @model_validator(mode="after")
    def _require_bootstrap_export(self) -> SpawnProcess:
        if self.cwd_descriptor is not None and (
            self.cwd_descriptor < 0
            or self.cwd_descriptor not in self.inherited_descriptors
            or self.cwd is not None
            or self.process_kind is ManagedProcessKind.AGENT_BOOTSTRAP
        ):
            raise ValueError(
                "A workload directory requires its explicit inherited descriptor"
            )
        descriptor = self.bootstrap_view_export_descriptor
        if descriptor is not None and (
            self.process_kind is not ManagedProcessKind.AGENT_BOOTSTRAP
            or self.stdin is not ProcessStreamMode.DEVNULL
            or self.stdout is not ProcessStreamMode.DEVNULL
            or self.stderr is not ProcessStreamMode.PIPE
            or descriptor not in self.inherited_descriptors
        ):
            raise ValueError(
                "A private view export belongs only to the Agent bootstrap"
            )
        return self


class ProcessSpawned(BrokerModel):
    kind: Literal[BrokerMessageKind.SPAWNED] = BrokerMessageKind.SPAWNED
    request_id: BrokerRequestId
    process_id: BrokerProcessId
    pid: int


class ProcessAcquired(BrokerModel):
    kind: Literal[BrokerMessageKind.ACQUIRED] = BrokerMessageKind.ACQUIRED
    process_id: BrokerProcessId
    pid: int


class ConfirmProcess(BrokerModel):
    kind: Literal[BrokerMessageKind.CONFIRM] = BrokerMessageKind.CONFIRM
    process_id: BrokerProcessId


class ProcessSpawnFailed(BrokerModel):
    kind: Literal[BrokerMessageKind.SPAWN_FAILED] = BrokerMessageKind.SPAWN_FAILED
    request_id: BrokerRequestId
    process_id: BrokerProcessId
    error_type: str
    reason: str


class ProcessStdin(BrokerModel):
    kind: Literal[BrokerMessageKind.STDIN] = BrokerMessageKind.STDIN
    process_id: BrokerProcessId
    request_id: BrokerRequestId
    data: str
    eof: bool = False


class ProcessStdinDrained(BrokerModel):
    kind: Literal[BrokerMessageKind.STDIN_DRAINED] = BrokerMessageKind.STDIN_DRAINED
    request_id: BrokerRequestId
    error: str | None = None


class ProcessOutputCredit(BrokerModel):
    kind: Literal[BrokerMessageKind.OUTPUT_CREDIT] = BrokerMessageKind.OUTPUT_CREDIT
    process_id: BrokerProcessId
    channel: ProcessOutputChannel
    size: int = Field(gt=0, le=PROCESS_OUTPUT_WINDOW_BYTES)


class SignalProcess(BrokerModel):
    kind: Literal[BrokerMessageKind.SIGNAL] = BrokerMessageKind.SIGNAL
    process_id: BrokerProcessId
    signal_number: int
    process_group: bool


class ProcessOutput(BrokerModel):
    kind: Literal[BrokerMessageKind.OUTPUT] = BrokerMessageKind.OUTPUT
    process_id: BrokerProcessId
    channel: ProcessOutputChannel
    data: str
    eof: bool = False


class ProcessExited(BrokerModel):
    kind: Literal[BrokerMessageKind.EXITED] = BrokerMessageKind.EXITED
    process_id: BrokerProcessId
    # `None` names a liveness-fallback outcome: the process is confirmed
    # gone, but its real OS exit status was never observed to report.
    returncode: int | None
    reap_source: ReapSource = ReapSource.OS_WAIT


class BrokerShutdown(BrokerModel):
    kind: Literal[BrokerMessageKind.SHUTDOWN] = BrokerMessageKind.SHUTDOWN


BrokerRequest = Annotated[
    SpawnProcess
    | ConfirmProcess
    | ProcessStdin
    | ProcessOutputCredit
    | SignalProcess
    | BrokerShutdown,
    Field(discriminator="kind"),
]
BrokerResponse = Annotated[
    BrokerReady
    | ProcessAcquired
    | ProcessSpawned
    | ProcessSpawnFailed
    | ProcessStdinDrained
    | ProcessOutput
    | ProcessExited,
    Field(discriminator="kind"),
]

BROKER_REQUEST_ADAPTER = TypeAdapter(BrokerRequest)
BROKER_RESPONSE_ADAPTER = TypeAdapter(BrokerResponse)


__all__ = [
    "BROKER_REQUEST_ADAPTER",
    "BROKER_RESPONSE_ADAPTER",
    "PROCESS_OUTPUT_WINDOW_BYTES",
    "PROCESS_STREAM_CHUNK_BYTES",
    "BrokerMessageKind",
    "BrokerProcessId",
    "BrokerReady",
    "BrokerRequest",
    "BrokerRequestId",
    "BrokerResponse",
    "BrokerShutdown",
    "ConfirmProcess",
    "ManagedProcessKind",
    "ProcessAcquired",
    "ProcessExited",
    "ProcessOutput",
    "ProcessOutputChannel",
    "ProcessOutputCredit",
    "ProcessSpawnFailed",
    "ProcessSpawned",
    "ProcessStdin",
    "ProcessStdinDrained",
    "ProcessStreamMode",
    "ReapSource",
    "SignalProcess",
    "SpawnProcess",
]
