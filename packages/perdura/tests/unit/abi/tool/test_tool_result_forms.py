from __future__ import annotations

import pytest
from helpers.result_gist import result_gist
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.async_result import AsyncResultMixin
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.registration import builtin_handle
from perdura.abi.tool.specification import (
    AsyncResultProtocol,
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleMethodExecutorKind,
    HandleMethodSpec,
    HandleSpec,
    HistoricalProtocol,
    ObservableProtocol,
    ToolCallKind,
    ToolGist,
    ToolResultEmission,
    ToolReturnKind,
    ToolSpec,
    ToolTier,
)
from pydantic import Field


def _tool_fields(**overrides: object) -> dict[str, object]:
    fields: dict[str, object] = {
        "name": "probe",
        "module": "fixture",
        "description": "Read one thing.",
        "tier": ToolTier.NAMED,
        "signature": "await fixture.probe() -> str",
        "call_kind": ToolCallKind.SYSCALL,
        "return_kind": ToolReturnKind.VALUE,
        "result_authority": MessageAuthority.RUNTIME,
    }
    fields.update(overrides)
    return fields


def _method_fields(**overrides: object) -> dict[str, object]:
    fields: dict[str, object] = {
        "name": "probe",
        "description": "Read one thing.",
        "signature": "async def probe() -> str",
        "executor_kind": HandleMethodExecutorKind.PYTHON_HANDLER,
        "return_kind": ToolReturnKind.VALUE,
        "result_authority": MessageAuthority.RUNTIME,
    }
    fields.update(overrides)
    return fields


def test_a_tool_that_emits_and_declares_no_form_is_refused() -> None:
    with pytest.raises(ValueError, match=r"fixture\.probe"):
        ToolSpec.model_validate(_tool_fields())

    for form in ToolGist:
        assert ToolSpec.model_validate(_tool_fields(gist=form)).gist is form


def test_a_handle_method_that_emits_and_declares_no_form_is_refused() -> None:
    with pytest.raises(ValueError, match="probe"):
        HandleMethodSpec.model_validate(_method_fields())

    for form in ToolGist:
        assert HandleMethodSpec.model_validate(_method_fields(gist=form)).gist is form


def test_a_callable_that_mints_no_row_states_no_form() -> None:
    silent = ToolResultEmission.SUPPRESS

    assert ToolSpec.model_validate(_tool_fields(result_emission=silent)).gist is None
    with pytest.raises(ValueError):
        ToolSpec.model_validate(
            _tool_fields(result_emission=silent, gist=ToolGist.VALUE)
        )


def test_a_handle_method_cannot_silence_its_row_and_so_always_states_a_form() -> None:
    """A Handle method's emission is inert: its row is minted, so it is declared."""

    silent = ToolResultEmission.SUPPRESS

    with pytest.raises(ValueError, match="probe"):
        HandleMethodSpec.model_validate(_method_fields(result_emission=silent))
    assert (
        HandleMethodSpec.model_validate(
            _method_fields(result_emission=silent, gist=ToolGist.VALUE)
        ).gist
        is ToolGist.VALUE
    )


@pytest.mark.parametrize(
    "protocol",
    [
        AsyncResultProtocol(result_authority=MessageAuthority.RUNTIME),
        ObservableProtocol(operation="fixture.observe"),
        HistoricalProtocol(operation="fixture.history"),
    ],
)
def test_a_handle_that_keeps_a_protocol_default_states_its_form(
    protocol: AsyncResultProtocol | ObservableProtocol | HistoricalProtocol,
) -> None:
    def spec(declared: object) -> HandleSpec:
        return HandleSpec(
            handle_type="FixtureHandle",
            tier=HandleDisclosureTier.CHAIN,
            description="A fixture handle.",
            visible_prefix="fixture",
            resource_type="fixture",
            identity_fields=("operation_id",),
            protocols=(declared,),
        )

    with pytest.raises(ValueError, match=r"__await__|observe|history"):
        spec(protocol)

    declared = spec(protocol.model_copy(update={"gist": ToolGist.DIGEST}))
    reader = declared.result_reader()
    methods = (*declared.methods, *(() if reader is None else (reader,)))
    assert {method.gist for method in methods if method.name != "state"} == {
        ToolGist.DIGEST
    }


def _result_handle_spec(form: ToolGist) -> HandleSpec:
    return HandleSpec(
        handle_type="FixtureResultHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="A fixture result handle.",
        visible_prefix="fixture",
        resource_type="fixture",
        identity_fields=("operation_id",),
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
        protocols=(
            AsyncResultProtocol(gist=form, result_authority=MessageAuthority.RUNTIME),
        ),
    )


def test_a_result_handle_whose_get_is_a_digest_supplies_that_digest() -> None:
    """GIST-READY: the digest ``get`` declares is one function, or registration refuses."""

    class _Undigested(AsyncResultMixin, BaseHandle):
        contract = _result_handle_spec(ToolGist.DIGEST)
        operation_id: str = Field(frozen=True)

    class _Digested(AsyncResultMixin, BaseHandle):
        contract = _result_handle_spec(ToolGist.DIGEST)
        operation_id: str = Field(frozen=True)

        @classmethod
        def result_digest(cls, value: object) -> object:
            return {"chars": len(str(value))}

    class _ValueWithDigest(_Digested):
        contract = _result_handle_spec(ToolGist.VALUE)

    with pytest.raises(TypeError, match="FixtureResultHandle"):
        builtin_handle(_Undigested)
    with pytest.raises(TypeError, match="FixtureResultHandle"):
        builtin_handle(_ValueWithDigest)

    assert builtin_handle(_Digested) is _Digested
    large = "x" * 500
    assert result_gist(_Digested, large) == {"chars": 500}
    assert result_gist(_Digested, "abcd") == "abcd", "a small result is its own gist"
