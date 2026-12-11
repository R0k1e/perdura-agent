"""Closed interaction request and response data carried across plugin boundaries."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum, unique
from pathlib import PurePath
from types import MappingProxyType
from typing import Annotated, Literal, Self

from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    EscalationKind,
    allow_covers,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.interaction_intent import InteractionIntent
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    AuthorizationBlock,
    PermissionLevel,
    PermissionRequest,
    PermissionRuleLifetime,
)
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def require_context_scope(scope: OwnerScopeKind) -> OwnerScopeKind:
    """Single authority for the user-selectable owner scope of a secret card.

    A secret request card routes accepted answers to its owning Context
    partition; the Instance partition is operator-only and never appears on a
    card. This rejects Instance scope at the contract boundary so no card
    request or reply can smuggle it in.
    """
    if scope is not OwnerScopeKind.CONTEXT:
        raise ValueError(
            "secret card scope must be CONTEXT; the INSTANCE partition is "
            f"operator-only and never card-selectable; scope={scope.value!r}"
        )
    return scope


# The Handle type each interaction request returns. One type per intent, so the
# type an Agent holds already says which answer its get() returns.
INTERACTION_REQUEST_HANDLE_TYPES: Mapping[InteractionIntent, str] = MappingProxyType(
    {
        InteractionIntent.APPROVAL: "ApprovalRequestHandle",
        InteractionIntent.CONFIRMATION: "ConfirmationRequestHandle",
        InteractionIntent.COLLECT_INPUT: "InputRequestHandle",
        InteractionIntent.COLLECT_SECRET: "SecretRequestHandle",  # pragma: allowlist secret
        InteractionIntent.CHOOSE_ONE: "ChooseOneRequestHandle",
        InteractionIntent.CHOOSE_MANY: "ChooseManyRequestHandle",
    }
)
if INTERACTION_REQUEST_HANDLE_TYPES.keys() != set(InteractionIntent):
    raise ValueError(
        "interaction_protocol: every InteractionIntent needs a request Handle "
        f"type; mapped={sorted(INTERACTION_REQUEST_HANDLE_TYPES)!r}"
    )


PERSON_PRESENT_TOOL_MODULE = "communication.person_present"
"""The withdrawable name for requests that need a person on a user channel.

Not a registered tool module. A NON_INTERACTIVE Run lists it among the
Step snapshot's withdrawn modules so those four methods leave the catalog
and the live Handle type, and every Agent-facing passage that enumerates
them is dropped. Hide is not auto-confirm.
"""

PERSON_PRESENT_METHODS = frozenset(
    {
        "request_input",
        "request_secret",
        "request_choice",
        "request_choices",
    }
)
PERSON_PRESENT_HANDLE_TYPES = frozenset(
    {
        "UserChannelHandle",
        "UserChannelReplyHandle",
        "IMSessionHandle",
    }
)


@unique
class ApprovalDecision(StrEnum):
    """A person's answer to an approval.

    For a sandbox leaving, ``approve`` admits the shown item once, ``for_task``
    admits the chosen scope until the current goal settles, and ``always``
    stores the chosen scope on the instance. For a domain object, ``approve``
    and ``for_task`` both grant it for the current goal.
    """

    APPROVE = "approve"
    TASK = "for_task"
    ALWAYS = "always"
    DENY = "deny"


class ApprovalTermination(StrEnum):
    """How a non-grant answer ends the pending operation.

    All three terminate it. None of them asks again. A later change of a
    recorded block is a new operator command, not another automatic card.
    """

    DENY = "deny"
    KEEP_BLOCKED = "keep_blocked"
    CANCEL = "cancel"


class ApprovalRuleChange(BaseModel):
    """One explicit edit of the rule that is actually blocking the object.

    A positive approval button does not carry this. The operator names the
    writer, the rule, and the revision they saw. ``acknowledged_broader`` is
    required when that rule also covers other objects or Contexts.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    rule_id: str = Field(min_length=1)
    writer_context_id: ContextId
    expected_revision: int = Field(ge=0)
    level: PermissionLevel
    lifetime: PermissionRuleLifetime
    acknowledged_broader: bool = False


class ChoiceOption(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: str = Field(min_length=1)
    label: str = Field(min_length=1)
    description: str = ""
    preview: str = ""


class InputField(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str = Field(min_length=1)
    label: str = Field(min_length=1)
    description: str = ""
    required: bool = True
    multiline: bool = False
    default: str = ""


class SecretField(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str = Field(min_length=1)
    label: str = Field(min_length=1)
    description: str = ""
    required: bool = True


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    intent: Literal[InteractionIntent.APPROVAL]
    # None means nobody authored a title: each surface states one from the
    # permissions, and plain text uses their reasons.
    title: str | None = Field(default=None, min_length=1)
    permissions: tuple[PermissionRequest, ...] = Field(min_length=1)
    goal_epoch: int = Field(ge=0)
    # The exact items of the leavings this card asks for. Empty on cards that
    # are not sandbox leavings.
    always_allow: tuple[AlwaysAllowEntry, ...] = ()
    # Wider grants the person may choose for this task or always. Each covers
    # at least one item; none covers a command run as root.
    scope_options: tuple[AlwaysAllowEntry, ...] = ()
    allow_task: bool = True
    allow_always: bool = True
    allow_comment: bool = True
    comment_placeholder: str = ""
    approve_label: str = "Allow once"
    always_label: str = "Always allow"
    deny_label: str = "Deny"
    # Explicit revocations shown on this card. A grant button does not override them.
    blocks: tuple[AuthorizationBlock, ...] = ()
    # False for a sandbox-never remediation: the current call does not wait.
    waits_for_decision: bool = True

    @model_validator(mode="after")
    def _require_options_that_cover_an_item(self) -> Self:
        for option in self.scope_options:
            if option in self.always_allow or not any(
                allow_covers(option, item) for item in self.always_allow
            ):
                raise ValueError("A scope option widens an item this card shows")
            if option.target == "*" or (
                option.kind
                in {EscalationKind.WRITE_OUTSIDE, EscalationKind.READ_PROTECTED}
                and _unsafe_directory(option.target)
            ):
                raise ValueError(
                    "A scope option names one bounded folder, host or command"
                )
        if any(
            item.command is not None and item.command.elevated
            for item in self.always_allow
        ) and (self.allow_task or self.allow_always or self.scope_options):
            raise ValueError("A command run as root is allowed only once")
        return self

    def sandbox_entries_for(
        self, response: ApprovalResponse
    ) -> tuple[AlwaysAllowEntry, ...]:
        """The grants an answer makes: the shown items, or a scope the card offered."""
        if response.decision is ApprovalDecision.DENY:
            return ()
        scope = response.scope
        if scope is None:
            return self.always_allow
        if response.decision is ApprovalDecision.APPROVE:
            raise ValueError("Allow once admits only the item shown")
        if scope not in self.scope_options:
            raise ValueError("The selected scope is not offered on this approval")
        return (
            scope,
            *(item for item in self.always_allow if not allow_covers(scope, item)),
        )


def _unsafe_directory(value: str) -> bool:
    directory = PurePath(value)
    return (
        not directory.is_absolute()
        or directory == PurePath(directory.anchor)
        or ".." in directory.parts
        or str(directory) != value
    )


class ConfirmationRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    intent: Literal[InteractionIntent.CONFIRMATION]
    title: str = Field(min_length=1)
    body: str
    cancel_label: str | None = None
    allow_comment: bool = True
    comment_placeholder: str = ""


class CollectInputRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    intent: Literal[InteractionIntent.COLLECT_INPUT]
    title: str = Field(min_length=1)
    body: str
    fields: tuple[InputField, ...] = Field(min_length=1)
    # Empty means the surface states its own localized submit label.
    submit_label: str = ""


class CollectSecretRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    intent: Literal[InteractionIntent.COLLECT_SECRET]
    title: str = Field(min_length=1)
    body: str
    fields: tuple[SecretField, ...] = Field(min_length=1)
    # Empty means the surface states its own localized submit label.
    submit_label: str = ""
    proposed_scope: Literal[OwnerScopeKind.CONTEXT] = OwnerScopeKind.CONTEXT

    @field_validator("proposed_scope")
    @classmethod
    def _validate_proposed_scope(cls, value: OwnerScopeKind) -> OwnerScopeKind:
        return require_context_scope(value)


class ChooseOneRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    intent: Literal[InteractionIntent.CHOOSE_ONE]
    title: str = Field(min_length=1)
    body: str
    question: str = Field(min_length=1)
    options: tuple[ChoiceOption, ...] = Field(min_length=2)


class ChooseManyRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    intent: Literal[InteractionIntent.CHOOSE_MANY]
    title: str = Field(min_length=1)
    body: str
    question: str = Field(min_length=1)
    options: tuple[ChoiceOption, ...] = Field(min_length=2)


InteractionRequest = Annotated[
    ApprovalRequest
    | ConfirmationRequest
    | CollectInputRequest
    | CollectSecretRequest
    | ChooseOneRequest
    | ChooseManyRequest,
    Field(discriminator="intent"),
]


class InputAnswer(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    field_key: str = Field(min_length=1)
    value: str


class SecretReferenceAnswer(BaseModel):
    """Opaque secret-backend evidence; plaintext never enters a Message."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    field_key: str = Field(min_length=1)
    secret_name: str = Field(min_length=1)
    secret_revision: str = Field(min_length=1)


class ApprovalResponse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    intent: Literal[InteractionIntent.APPROVAL]
    decision: ApprovalDecision
    comment: str = ""
    rule_changes: tuple[ApprovalRuleChange, ...] = ()
    termination: ApprovalTermination | None = None
    # The wider grant the person chose for ``for_task`` or ``always``; one of the
    # card's scope options. None grants exactly the items shown.
    scope: AlwaysAllowEntry | None = None

    @model_validator(mode="after")
    def _keep_grant_and_termination_apart(self) -> Self:
        if self.decision is ApprovalDecision.DENY:
            if self.rule_changes or self.scope is not None:
                raise ValueError(
                    "A denial does not select a grant or change a permission rule"
                )
            return self
        if self.termination is not None:
            raise ValueError("Only a denial carries a termination")
        return self


class ConfirmationResponse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    intent: Literal[InteractionIntent.CONFIRMATION]
    confirmed: bool
    comment: str = ""


class CollectInputResponse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    intent: Literal[InteractionIntent.COLLECT_INPUT]
    answers: tuple[InputAnswer, ...] = ()
    rejected: bool = False
    comment: str = ""

    @model_validator(mode="after")
    def _require_answers_for_acceptance(self) -> Self:
        # A declined form carrying answers is refused where a new reply is
        # admitted; a stored reply keeps decoding, and its answers never reach
        # the Agent because a declined answer projects no values.
        if not self.rejected and not self.answers:
            raise ValueError(
                "CollectInputResponse.answers must be non-empty when submitted"
            )
        return self


class CollectSecretResponse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    intent: Literal[InteractionIntent.COLLECT_SECRET]
    answers: tuple[SecretReferenceAnswer, ...] = ()
    scope: Literal[OwnerScopeKind.CONTEXT] | None = None
    rejected: bool = False
    comment: str = ""

    @model_validator(mode="after")
    def _require_answers_only_for_acceptance(self) -> Self:
        if self.rejected and self.answers:
            raise ValueError(
                "CollectSecretResponse.answers must be empty when rejected; "
                f"answer_count={len(self.answers)}"
            )
        if not self.rejected and not self.answers:
            raise ValueError(
                "CollectSecretResponse.answers must be non-empty when accepted"
            )
        if self.rejected and self.scope is not None:
            raise ValueError(
                "CollectSecretResponse.scope must be null when rejected; "
                f"scope={self.scope.value!r}"
            )
        if not self.rejected and self.scope is None:
            raise ValueError(
                "CollectSecretResponse.scope must be CONTEXT when accepted"
            )
        if not self.rejected and self.scope is not OwnerScopeKind.CONTEXT:
            raise ValueError(
                "CollectSecretResponse.scope must be CONTEXT; INSTANCE is operator-only"
            )
        return self


class ChooseOneResponse(BaseModel):
    """One option, free text, or both; never neither."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    intent: Literal[InteractionIntent.CHOOSE_ONE]
    selected_value: str | None = Field(default=None, min_length=1)
    custom_text: str = ""

    @field_validator("custom_text")
    @classmethod
    def _strip_custom_text(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def _require_a_selection_or_text(self) -> Self:
        if self.selected_value is None and self.custom_text == "":
            raise ValueError(
                "ChooseOneResponse requires a selected_value or non-blank "
                "custom_text; both are absent"
            )
        return self


class ChooseManyResponse(BaseModel):
    """Any unique options, free text, or both; never neither."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    intent: Literal[InteractionIntent.CHOOSE_MANY]
    selected_values: tuple[str, ...] = ()
    custom_text: str = ""

    @field_validator("custom_text")
    @classmethod
    def _strip_custom_text(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def _require_unique_values_or_text(self) -> Self:
        if len(self.selected_values) != len(set(self.selected_values)):
            raise ValueError(
                "ChooseManyResponse.selected_values must be unique; "
                f"selected_values={self.selected_values!r}"
            )
        if not self.selected_values and self.custom_text == "":
            raise ValueError(
                "ChooseManyResponse requires a selected value or non-blank "
                "custom_text; both are absent"
            )
        return self


InteractionResponse = Annotated[
    ApprovalResponse
    | ConfirmationResponse
    | CollectInputResponse
    | CollectSecretResponse
    | ChooseOneResponse
    | ChooseManyResponse,
    Field(discriminator="intent"),
]


@unique
class InteractionAnswerStatus(StrEnum):
    """What the person did with an interaction card, as ``get()`` states it.

    ``answered`` is an explicit submit or yes. ``declined`` is the card's
    decline action: a declined form returns no values, and a confirmation
    answered no is declined with ``confirmed`` false.
    """

    ANSWERED = "answered"
    DECLINED = "declined"


def interaction_answer_status(response: InteractionResponse) -> InteractionAnswerStatus:
    """Whether a response declines its card."""

    match response:
        case ConfirmationResponse():
            declined = not response.confirmed
        case CollectInputResponse() | CollectSecretResponse():
            declined = response.rejected
        case ApprovalResponse() | ChooseOneResponse() | ChooseManyResponse():
            declined = False
    return (
        InteractionAnswerStatus.DECLINED
        if declined
        else InteractionAnswerStatus.ANSWERED
    )


def interaction_answer(
    *,
    response_message_id: str,
    response: InteractionResponse,
) -> JsonObject:
    """The value an answered interaction request Handle's ``get()`` returns.

    The one projection of an answer: the request Handle's ``get()`` reads it,
    and the delivered reply states the answer in exactly this shape, once
    (INTERACTION-ANSWER-IS-ITS-RESULT). The reducer admits only a response whose intent
    matches its request's, so the response alone decides the shape.
    """

    # No "ok" flag: every non-answered interaction state raises before an
    # answer is built (the request Handle's get), so a constant "ok": True here
    # would teach the Agent a dead branch (RETURN-SHAPE-003).
    base: JsonObject = {
        "status": interaction_answer_status(response).value,
        "message_id": response_message_id,
    }
    match response:
        case ApprovalResponse():
            return {
                **base,
                "decision": response.decision.value,
                "comment": response.comment,
            }
        case ConfirmationResponse():
            return {
                **base,
                "confirmed": response.confirmed,
                "comment": response.comment,
            }
        case CollectInputResponse() if response.rejected:
            return {**base, "comment": response.comment}
        case CollectInputResponse():
            return {
                **base,
                "values": {
                    answer.field_key: answer.value for answer in response.answers
                },
                "comment": response.comment,
            }
        case CollectSecretResponse() if response.rejected:
            return {**base, "comment": response.comment}
        case CollectSecretResponse():
            return {
                **base,
                "scope": None if response.scope is None else response.scope.value,
                "secret_refs": {
                    answer.field_key: OpaqueSecretRef(
                        name=answer.secret_name
                    ).model_dump(mode="json")
                    for answer in response.answers
                },
                "comment": response.comment,
            }
        case ChooseOneResponse():
            return {
                **base,
                "value": response.selected_value,
                "other_text": response.custom_text,
            }
        case ChooseManyResponse():
            return {
                **base,
                "values": list(response.selected_values),
                "other_text": response.custom_text,
            }


__all__ = [
    "INTERACTION_REQUEST_HANDLE_TYPES",
    "PERSON_PRESENT_HANDLE_TYPES",
    "PERSON_PRESENT_METHODS",
    "PERSON_PRESENT_TOOL_MODULE",
    "ApprovalDecision",
    "ApprovalRequest",
    "ApprovalResponse",
    "ChoiceOption",
    "ChooseManyRequest",
    "ChooseManyResponse",
    "ChooseOneRequest",
    "ChooseOneResponse",
    "CollectInputRequest",
    "CollectInputResponse",
    "CollectSecretRequest",
    "CollectSecretResponse",
    "ConfirmationRequest",
    "ConfirmationResponse",
    "InputAnswer",
    "InputField",
    "InteractionAnswerStatus",
    "InteractionIntent",
    "InteractionRequest",
    "InteractionResponse",
    "SecretField",
    "SecretReferenceAnswer",
    "interaction_answer",
    "interaction_answer_status",
    "require_context_scope",
]
