"""Tool base class.

All tools inherit from Tool.

Local tools implement __call__ directly (sync or async) and execute entirely
inside the subprocess with no kernel round-trip.

Kernel tools implement async __call__ and call runtime bridge methods
using ctx saved in setup().
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.availability import AVAILABLE, CallableAvailability
from perdura.abi.tool.bounds import DeclaredBound
from perdura.abi.tool.released_call import ReleasedCall
from perdura.abi.tool.specification import (
    CallableExecutionSpec,
    ToolCallKind,
    ToolEffect,
    ToolGist,
    ToolResultEmission,
    ToolReturnKind,
    ToolSpec,
    ToolTier,
)
from perdura.primitive.secret_input import SecretInput


def tool_contract(
    *,
    name: str,
    description: str,
    signature: str,
    tier: ToolTier,
    call_kind: ToolCallKind,
    return_kind: ToolReturnKind,
    availability: CallableAvailability = AVAILABLE,
    gist: ToolGist | None = None,
    execution: CallableExecutionSpec | None = None,
    result_emission: ToolResultEmission = ToolResultEmission.EMIT,
    source: str = "builtin",
    handle_type: str = "",
    effect: ToolEffect = ToolEffect.MUTATE,
    bounds: tuple[DeclaredBound, ...] = (),
    result_authority: MessageAuthority,
    secret_parameters: tuple[str, ...] = (),
    secret_inputs: tuple[SecretInput, ...] = (),
    released_as: tuple[ReleasedCall, ...] = (),
) -> ToolSpec:
    """Build the class-local source contract for one concrete tool."""

    return ToolSpec(
        name=name,
        availability=availability,
        module="",
        description=description,
        tier=tier,
        signature=signature,
        source=source,
        call_kind=call_kind,
        return_kind=return_kind,
        execution=execution,
        result_emission=result_emission,
        gist=gist,
        handle_type=handle_type,
        bounds=bounds,
        effect=effect,
        result_authority=result_authority,
        secret_parameters=secret_parameters,
        secret_inputs=secret_inputs,
        released_as=released_as,
    )


class Tool:
    """Base class for all tools.

    Tools whose __call__ is a plain def are called synchronously by Module.
    Async tools return a coroutine and are awaited by the sandbox runtime.

    `contract = tool_contract(name='tool_name', description='...', signature='...')` is the source of truth.
    """

    contract: ClassVar[ToolSpec]
    __perdura_builtin_tool_module__: ClassVar[str]

    def setup(
        self, ctx: ISandboxCtx, /
    ) -> None:  # intentional hook with default no-op; subclasses override as needed
        """Called once when a tool is injected into the sandbox."""
        del ctx
        return None

    @property
    def spec(self) -> ToolSpec:
        return self._contract()

    def _contract(self) -> ToolSpec:
        contract = getattr(type(self), "contract", None)
        if not isinstance(contract, ToolSpec):
            raise TypeError(
                f"{type(self).__name__} must declare contract=tool_contract(name='tool_name', description='...', signature='...')"
            )
        return contract


@dataclass(frozen=True)
class ToolCallOutcome[ReturnT]:
    """Name each thing one call leaves behind, as the tool authored it.

    ``return_value`` is what the Agent's code receives. ``gist`` is what the
    call's ``tool_result`` Message carries: what the tool wrote to help the
    Agent use that result. A callable that declares ``ToolGist.DIGEST``
    returns one; a callable that declares ``ToolGist.VALUE`` and returns a
    plain value has declared that value to be both.
    """

    return_value: ReturnT
    gist: object
    # Nothing reads it. Plugins built for 0.1.4 or earlier still pass it.
    receipt_payload: object = None


class ToolGistContractError(RuntimeError):
    """A call's result does not match the gist form its callable declared."""


def returned_value(result: object) -> object:
    """What the caller's code receives from one call's result.

    A caller that invokes a callable without the invocation boundary (Host
    code, a provider test) takes the same value the Agent's code would.
    """

    if isinstance(result, ToolCallOutcome):
        return result.return_value
    return result
