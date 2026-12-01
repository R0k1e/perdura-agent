"""Immutable provider-facing interaction rendering ABI."""

from __future__ import annotations

from enum import StrEnum, auto
from typing import Annotated, Literal

from perdura.abi.plugin.permission import AuthorizationBlock, PermissionRequest
from pydantic import BaseModel, Field, computed_field


class InteractionKind(StrEnum):
    APPROVAL = "approval"
    FORM = "form"


class ApprovalKind(StrEnum):
    APPROVAL = "approval"
    CONFIRMATION = "confirmation"


class FormKind(StrEnum):
    INPUT = "input"
    SECRET = auto()
    CHOOSE_ONE = "choose_one"
    CHOOSE_MANY = "choose_many"


class FormFieldKind(StrEnum):
    TEXT = "text"
    SECRET = auto()
    SINGLE_SELECT = "single_select"
    MULTI_SELECT = "multi_select"


class FormOption(BaseModel, frozen=True):
    value: str
    label: str
    description: str = ""
    preview: str = ""


class ApprovalInteraction(BaseModel, frozen=True):
    kind: Literal[InteractionKind.APPROVAL] = InteractionKind.APPROVAL
    approval_kind: ApprovalKind = ApprovalKind.APPROVAL
    title: str = "Approval needed"
    body: str = ""
    approve_label: str = "Allow once"
    always_label: str = "Always allow"
    deny_label: str = "Deny"
    allow_always: bool = True
    allow_comment: bool = True
    comment_placeholder: str = "Add context or an alternative path"
    permissions: tuple[PermissionRequest, ...] = ()
    blocks: tuple[AuthorizationBlock, ...] = ()
    waits_for_decision: bool = True

    @computed_field
    @property
    def permission_kind_label(self) -> str:
        if not self.permissions:
            return "CONFIRMATION"
        kinds = {
            requirement.object.kind.value.replace("_", " ").upper()
            for permission in self.permissions
            for requirement in permission.requirements
        }
        if len(kinds) == 1:
            return next(iter(kinds))
        return "MULTIPLE"


class FormField(BaseModel, frozen=True):
    key: str
    label: str
    description: str = ""
    field_kind: FormFieldKind = FormFieldKind.TEXT
    required: bool = True
    multiline: bool = False
    # A select field always admits a free-text answer beside its options.
    # An adapter whose surface cannot draw a text input renders the options
    # without one.
    options: tuple[FormOption, ...] = ()
    default: str = ""
    masked: bool = False


class FormInteraction(BaseModel, frozen=True):
    kind: Literal[InteractionKind.FORM] = InteractionKind.FORM
    form_kind: FormKind
    title: str = "Form"
    body: str = ""
    fields: tuple[FormField, ...]
    comment_allowed: bool = True
    comment_placeholder: str = ""
    # Empty means the adapter states its own localized submit label.
    submit_label: str = ""

    @computed_field
    @property
    def name(self) -> str:
        first = self.fields[0] if self.fields else None
        return first.label if first is not None else ""

    @computed_field
    @property
    def question(self) -> str:
        first = self.fields[0] if self.fields else None
        if first is None:
            return ""
        return first.description or first.label

    @computed_field
    @property
    def options(self) -> tuple[FormOption, ...]:
        first = self.fields[0] if self.fields else None
        return first.options if first is not None else ()


Interaction = Annotated[
    ApprovalInteraction | FormInteraction,
    Field(discriminator="kind"),
]


__all__ = [
    "ApprovalInteraction",
    "ApprovalKind",
    "FormField",
    "FormFieldKind",
    "FormInteraction",
    "FormKind",
    "FormOption",
    "Interaction",
    "InteractionKind",
]
