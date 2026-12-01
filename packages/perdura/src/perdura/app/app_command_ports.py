"""Dispatch verified App bindings through the Context-owned shell invocation port."""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from anyio import Semaphore, WouldBlock
from perdura.abi.execution.syscall import AppPortOperationOrigin
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.port import PluginPortBinding
from perdura.abi.plugin.ui import AppCommandPort, PluginUiRegistration
from perdura.abi.tool.shell_arguments import ShellSpawnArguments
from perdura.app.application_boundary import (
    BoundaryError,
    BoundaryProblem,
    ConflictBoundaryError,
    ForbiddenBoundaryError,
    NotFoundBoundaryError,
    TimeoutBoundaryError,
    UnavailableBoundaryError,
    ValidationBoundaryError,
)
from perdura.primitive.identities import (
    ContextId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RequestId,
)
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError
from pydantic_core import from_json
from returns.result import Failure, Result, Success

APP_REQUEST_BYTES = 64 * 1024
APP_OUTPUT_BYTES = 256 * 1024
_APP_COMMAND_CONCURRENCY = 16
_JSON_VALUE = TypeAdapter(JsonValue)


class AppPortProblemCode(StrEnum):
    UNAVAILABLE = "command_unavailable"
    BUSY = "command_busy"
    PORT_NOT_GRANTED = "port_not_granted"
    REQUEST_TOO_LARGE = "request_too_large"
    INVALID_REQUEST = "invalid_request"
    RESPONSE_TOO_LARGE = "response_too_large"
    INVALID_RESPONSE = "invalid_response"
    COMMAND_FAILED = "command_failed"
    PERMISSION_REFUSED = "permission_refused"
    TIMED_OUT = "command_timed_out"
    CANCELLED = "command_cancelled"
    OUTCOME_UNKNOWN = "command_outcome_unknown"


class AppPortProblem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: AppPortProblemCode
    message: str
    detail: JsonValue = None


def app_port_boundary_error(problem: AppPortProblem) -> BoundaryError:
    boundary = BoundaryProblem(
        message=problem.message,
        detail={"app_port_problem": problem.model_dump(mode="json")},
    )
    match problem.code:
        case AppPortProblemCode.UNAVAILABLE:
            return UnavailableBoundaryError(problem=boundary)
        case AppPortProblemCode.BUSY | AppPortProblemCode.OUTCOME_UNKNOWN:
            return ConflictBoundaryError(problem=boundary)
        case AppPortProblemCode.PORT_NOT_GRANTED:
            return NotFoundBoundaryError(problem=boundary)
        case AppPortProblemCode.PERMISSION_REFUSED:
            return ForbiddenBoundaryError(problem=boundary)
        case AppPortProblemCode.TIMED_OUT:
            return TimeoutBoundaryError(problem=boundary)
        case _:
            return ValidationBoundaryError(problem=boundary)


class AppShellArgumentBinder(Protocol):
    def __call__(
        self, *, data_dir: Path, script: Path | None
    ) -> ShellSpawnArguments: ...


@dataclass(frozen=True)
class AppShellInvocation:
    origin: AppPortOperationOrigin
    command: AppCommandPort
    bind_placement: AppShellArgumentBinder
    stdout_limit: int


class AppRequestTooLarge(ValueError):
    pass


def _bind_placement(
    command: AppCommandPort, request_json: str, *, data_dir: Path, script: Path | None
) -> ShellSpawnArguments:
    """Use paths mapped and leased by the invocation's sandbox owner."""
    if (
        not data_dir.is_absolute()
        or (command.script is None and script is not None)
        or (command.script is not None and (script is None or not script.is_absolute()))
    ):
        raise ValueError("Invalid sandbox placement for the App command")
    arguments = command.spawn
    stdin = (
        '{"data_dir":' + json.dumps(str(data_dir)) + ',"request":' + request_json + "}"
    )
    if len(stdin.encode()) > APP_REQUEST_BYTES:
        raise AppRequestTooLarge("App command stdin exceeds its byte limit")
    return arguments.model_copy(
        update={
            "command": arguments.command
            if script is None
            else (*arguments.command, str(script)),
            "input": stdin,
        }
    )


@dataclass(frozen=True)
class AppShellOutput:
    exit_code: int
    stdout: bytes
    overflowed: bool = False


class RunAppShellInvocation(Protocol):
    async def run_one_invocation(
        self, invocation: AppShellInvocation
    ) -> Result[AppShellOutput, AppPortProblem]:
        """Recheck the origin and require confinement at the shared shell handoff.

        Own request, dispatch fence, bounded capture, terminal evidence and
        receiver release, including on cancellation. Return the recorded
        terminal projection. Use current Context authority without a Run.
        """
        ...


class AppCommandDispatcher:
    def __init__(self, runner: RunAppShellInvocation | None = None) -> None:
        self._runner = runner
        self._active: set[tuple[ContextId, PluginName]] = set()
        self._capacity = Semaphore(_APP_COMMAND_CONCURRENCY)

    def bind_default_runner(self, runner: RunAppShellInvocation) -> None:
        if self._runner is None:
            self._runner = runner

    async def dispatch(
        self,
        *,
        registration: PluginUiRegistration,
        binding: PluginPortBinding,
        digest: PluginContentDigest,
        port_name: str,
        request: JsonObject,
    ) -> Result[JsonValue, AppPortProblem]:
        view = registration.view.command_app
        command = (
            None
            if view is None
            else next((port for port in view.commands if port.name == port_name), None)
        )
        if (
            registration.instance_key != binding.instance_key
            or binding.context_id is None
            or command is None
        ):
            return Failure(
                AppPortProblem(
                    code=AppPortProblemCode.PORT_NOT_GRANTED,
                    message="This App port is unavailable.",
                )
            )
        runner = self._runner
        if runner is None:
            return Failure(
                AppPortProblem(
                    code=AppPortProblemCode.UNAVAILABLE,
                    message="Workspace command execution is unavailable.",
                )
            )
        try:
            request_json = json.dumps(request, allow_nan=False, separators=(",", ":"))
        except (ValueError, RecursionError):
            return Failure(
                AppPortProblem(
                    code=AppPortProblemCode.INVALID_REQUEST,
                    message="Send a JSON object to the App command.",
                )
            )
        if len(request_json.encode()) >= APP_REQUEST_BYTES:
            return Failure(
                AppPortProblem(
                    code=AppPortProblemCode.REQUEST_TOO_LARGE,
                    message="The App command input is too large.",
                )
            )
        key = (binding.context_id, PluginName(binding.instance_key.name))
        if key in self._active:
            return app_command_busy()
        try:
            self._capacity.acquire_nowait()
        except WouldBlock:
            return app_command_busy()
        self._active.add(key)
        try:
            terminal = await runner.run_one_invocation(
                AppShellInvocation(
                    origin=AppPortOperationOrigin(
                        context_id=binding.context_id,
                        declaring_context_id=ContextId(binding.instance_key.owner_id),
                        name=key[1],
                        version=PluginVersion(binding.instance_key.plugin_version),
                        content_digest=digest,
                        activation_message_id=binding.activation_message_id,
                        port_name=port_name,
                        call_id=RequestId(uuid4().hex),
                    ),
                    command=command,
                    bind_placement=partial(_bind_placement, command, request_json),
                    stdout_limit=APP_OUTPUT_BYTES,
                )
            )
            if isinstance(terminal, Failure):
                return Failure(terminal.failure())
            return _parse_output(terminal.unwrap())
        finally:
            self._active.remove(key)
            self._capacity.release()


def app_command_busy() -> Failure[AppPortProblem]:
    return Failure(
        AppPortProblem(
            code=AppPortProblemCode.BUSY,
            message="An App command is already running. Try again after it finishes.",
        )
    )


def _parse_output(output: AppShellOutput) -> Result[JsonValue, AppPortProblem]:
    if output.overflowed or len(output.stdout) > APP_OUTPUT_BYTES:
        return Failure(
            AppPortProblem(
                code=AppPortProblemCode.RESPONSE_TOO_LARGE,
                message="The App command returned too much output.",
            )
        )
    if output.exit_code != 0:
        return Failure(
            AppPortProblem(
                code=AppPortProblemCode.COMMAND_FAILED,
                message="The App command exited with an error.",
                detail={"exit_code": output.exit_code},
            )
        )
    try:
        parsed = _JSON_VALUE.validate_python(
            from_json(output.stdout, allow_inf_nan=False)
        )
    except (ValueError, ValidationError):
        return Failure(
            AppPortProblem(
                code=AppPortProblemCode.INVALID_RESPONSE,
                message="The App command must print one JSON value.",
            )
        )
    return Success(parsed)
