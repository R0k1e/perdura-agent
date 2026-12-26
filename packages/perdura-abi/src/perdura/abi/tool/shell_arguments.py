"""The shared public arguments of an ordinary shell spawn."""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.execution.agent_failure import validate_tool_arguments
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.primitive.secret_input import SecretInput
from pydantic import BaseModel, ConfigDict, Field, StrictInt

DEFAULT_SHELL_TIMEOUT_SECONDS = 30


def _spawn_parameters(timeout: int | None) -> str:
    return (
        "command: list[str], "
        f"timeout: int | None = {timeout}, "
        "env: dict[str, str | OpaqueSecretRef] | None = None, "
        "input: str | OpaqueSecretRef | None = None"
    )


SHELL_SPAWN_PARAMETERS = _spawn_parameters(DEFAULT_SHELL_TIMEOUT_SECONDS)
# A command in a session a caller holds has no limit unless the call states one.
SHELL_SESSION_SPAWN_PARAMETERS = _spawn_parameters(None)
SHELL_SPAWN_SECRET_INPUTS = (
    SecretInput(path="env", sink="shell.spawn.env"),
    SecretInput(path="input", sink="shell.spawn.input"),
)
SHELL_SPAWN_COMMAND_HINT = (
    'command is an argv list, e.g. ["curl", "-s", url]; for shell syntax '
    'pass ["bash", "-lc", "<script>"], and a multi-line script as '
    "input='''...'''."
)


class ShellSpawnArguments(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    command: tuple[str, ...] = Field(min_length=1)
    timeout: StrictInt | None = Field(default=DEFAULT_SHELL_TIMEOUT_SECONDS, gt=0)
    env: tuple[tuple[str, str | OpaqueSecretRef], ...] = ()
    input: str | OpaqueSecretRef | None = None


def bind_shell_spawn(arguments: Mapping[str, object]) -> ShellSpawnArguments:
    """Normalize the public list/dict forms to a frozen, validated call."""

    raw_env = arguments.get("env")
    if raw_env is not None and not isinstance(raw_env, dict):
        raise ValueError("shell: env must be a dict")
    environment = (
        tuple((str(name), value) for name, value in raw_env.items())
        if raw_env is not None
        else ()
    )
    if any(value is None for _, value in environment):
        raise ValueError("shell: env values must be non-null")
    command = arguments.get("command")
    return validate_tool_arguments(
        ShellSpawnArguments,
        {
            "command": command if isinstance(command, list) else None,
            "timeout": arguments.get("timeout", DEFAULT_SHELL_TIMEOUT_SECONDS),
            "env": environment,
            "input": arguments.get("input"),
        },
        hints={"command": SHELL_SPAWN_COMMAND_HINT},
    )
