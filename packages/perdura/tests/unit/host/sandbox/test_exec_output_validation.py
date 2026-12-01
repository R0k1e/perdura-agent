"""Behavior tests for sandbox Python return-contract validation."""

from __future__ import annotations

from pathlib import Path

from perdura.infra.runtime.sandbox.exec_output import validate_inline
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.primitive.identities import ContextId, RunId
from pydantic import BaseModel, ConfigDict, TypeAdapter


class _Recommendation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    symbol: str
    buy: bool


def _validate(
    value: object,
    contract: object,
    *,
    workdir: Path,
) -> tuple[list[str], object]:
    return validate_inline(
        value,
        {"_return_contract": contract},
        SandboxProcessContext(
            patch={},
            workdir=str(workdir),
            context_id=ContextId("context"),
            run_id=RunId("run"),
            runtime_identity="return-contract-runtime",
        ),
    )


def test_python_type_contract_materializes_the_declared_value(
    tmp_path: Path,
) -> None:
    errors, value = _validate(
        {"symbol": "BTC", "buy": True},
        _Recommendation,
        workdir=tmp_path,
    )

    assert errors == []
    assert value == _Recommendation(symbol="BTC", buy=True)


def test_type_adapter_contract_preserves_python_container_types(
    tmp_path: Path,
) -> None:
    errors, value = _validate(
        ("BTC", "ETH"),
        TypeAdapter(tuple[str, ...]),
        workdir=tmp_path,
    )

    assert errors == []
    assert value == ("BTC", "ETH")


def test_an_internal_program_keeps_its_python_result(tmp_path: Path) -> None:
    original = object()
    errors, value = validate_inline(
        original,
        {"_return_contract": None},
        SandboxProcessContext(
            patch={},
            workdir=str(tmp_path),
            context_id=ContextId("context"),
            run_id=RunId("execution"),
            runtime_identity="internal-result-runtime",
        ),
    )
    assert errors == []
    assert value is original


def test_python_contract_failure_reports_field_level_reasons_with_no_location(
    tmp_path: Path,
) -> None:
    errors, value = _validate(
        {"symbol": "BTC"},
        _Recommendation,
        workdir=tmp_path,
    )

    assert value == {"symbol": "BTC"}
    assert len(errors) == 1
    assert "buy" in errors[0]


def test_list_str_contract_materializes_the_declared_list(tmp_path: Path) -> None:
    errors, value = _validate(["a.md", "b.md"], list[str], workdir=tmp_path)

    assert errors == []
    assert value == ["a.md", "b.md"]


def test_list_str_contract_failure_keeps_the_rejected_list(
    tmp_path: Path,
) -> None:
    errors, value = _validate([1, 2], list[str], workdir=tmp_path)

    assert value == [1, 2]
    assert len(errors) == 1
