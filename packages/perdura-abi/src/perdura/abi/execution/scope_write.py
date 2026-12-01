"""Context principals and declarations for scoped statement writes."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum, unique

from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict


class ContextPrincipal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId


@unique
class ScopeWriter(StrEnum):
    CONTEXT = "context_principal"
    OPERATOR = "operator"


@unique
class ScopeJudgement(StrEnum):
    IDENTITY = "identity"
    PROPOSAL = "proposal"
    PLACE = "place"


@dataclass(frozen=True)
class ScopeArgument:
    judged: ScopeJudgement
    tool: str
    argument: str = "scope"
    called_as: str | None = None

    def __post_init__(self) -> None:
        if not self.tool.strip() or not self.argument.strip():
            raise ValueError("Scope declaration requires non-blank tool and argument")


class ScopeWriteRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    operation: str
    writers: dict[OwnerScopeKind, ScopeWriter]


def scope_write_row(module: str | None, declaration: ScopeArgument) -> ScopeWriteRow:
    if declaration.judged is not ScopeJudgement.IDENTITY:
        raise ValueError("Only an identity-judged declaration has statement writers")
    return ScopeWriteRow(
        operation=(
            declaration.called_as
            or (declaration.tool if module is None else f"{module}.{declaration.tool}")
        ),
        writers={
            OwnerScopeKind.CONTEXT: ScopeWriter.CONTEXT,
            OwnerScopeKind.INSTANCE: ScopeWriter.OPERATOR,
        },
    )


def scope_write_table(rows: Sequence[ScopeWriteRow]) -> str:
    scopes = (OwnerScopeKind.CONTEXT, OwnerScopeKind.INSTANCE)
    lines = [
        "| scoped call | scope='context' | scope='instance' |",
        "| --- | --- | --- |",
    ]
    for row in sorted(rows, key=lambda item: item.operation):
        cells = " | ".join(
            "the owning Context principal"
            if row.writers[scope] is ScopeWriter.CONTEXT
            else "the operator only"
            for scope in scopes
        )
        lines.append(f"| `{row.operation}` | {cells} |")
    return "\n".join(lines)


@unique
class ScopeWriteRefusalCode(StrEnum):
    BEYOND_IDENTITY = "scope_write_beyond_identity"
    OPERATOR_STATEMENT = "scope_write_operator_statement"


class ScopeWriteRefused(Exception):
    def __init__(
        self,
        *,
        code: ScopeWriteRefusalCode,
        operation: str,
        scope: OwnerScopeKind,
        caller: ContextPrincipal,
        writable_by: tuple[ScopeWriter, ...],
        statement: str | None = None,
    ) -> None:
        if (code is ScopeWriteRefusalCode.OPERATOR_STATEMENT) != (
            statement is not None
        ):
            raise ValueError("Only a named statement refusal names its statement")
        self.code, self.operation, self.scope = code, operation, scope
        self.caller, self.writable_by, self.statement = caller, writable_by, statement
        super().__init__(
            f"{code.value}: operation={operation!r} scope={scope.value!r} "
            f"context_id={caller.context_id!r} statement={statement!r}"
        )

    @property
    def agent_sentence(self) -> str:
        who = " or ".join(
            "the owning Context principal"
            if writer is ScopeWriter.CONTEXT
            else "the operator"
            for writer in self.writable_by
        )
        subject = (
            self.operation
            if self.statement is None
            else f"{self.operation} statement {self.statement}"
        )
        return f"{subject} at {self.scope.value} scope is written by {who}."
