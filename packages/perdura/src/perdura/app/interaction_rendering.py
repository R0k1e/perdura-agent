"""Project authoritative product Interaction requests into provider rendering ABI."""

from __future__ import annotations

from perdura.abi.plugin.interaction import (
    ApprovalInteraction,
    ApprovalKind,
    FormField,
    FormFieldKind,
    FormInteraction,
    FormKind,
    FormOption,
    Interaction,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalRequest,
    ChooseManyRequest,
    ChooseOneRequest,
    CollectInputRequest,
    CollectSecretRequest,
    ConfirmationRequest,
    InteractionRequest,
)
from perdura.abi.plugin.permission_presentation import (
    permission_object_label,
    permission_request_body,
)

# A provider renders an approval nobody titled with its own default title.
_PROVIDER_DEFAULTS = ApprovalInteraction()


def render_interaction_request(request: InteractionRequest) -> Interaction:
    """Map one closed product request variant to neutral provider rendering data."""
    if isinstance(request, ApprovalRequest):
        body = permission_request_body(request.permissions)
        if request.blocks:
            body += "\n\nRecorded refusals:\n" + "\n".join(
                f"{permission_object_label(block.object)}: rule {block.rule_id} "
                f"in Context {block.writer_context_id} at revision {block.writer_revision}; "
                f"requested by Context {block.requesting_context_id}; "
                + (
                    "also covers other objects or descendant Contexts. "
                    if block.broader
                    else ""
                )
                + "Changing this rule is continuing and affects its existing scope."
                for block in request.blocks
            )
        if not request.waits_for_decision:
            body += "\n\nThis operation was refused without waiting. Review the recorded card in Dashboard to change future authority; this attempt stays stopped."
        return ApprovalInteraction(
            approval_kind=ApprovalKind.APPROVAL,
            title=(
                _PROVIDER_DEFAULTS.title
                if request.waits_for_decision
                else "Permission refused"
            )
            if request.title is None
            else request.title,
            body=body,
            approve_label=request.approve_label,
            always_label=request.always_label,
            deny_label=request.deny_label,
            allow_always=request.allow_always,
            allow_comment=request.allow_comment,
            comment_placeholder=request.comment_placeholder,
            permissions=request.permissions,
            blocks=request.blocks,
            waits_for_decision=request.waits_for_decision,
        )
    if isinstance(request, ConfirmationRequest):
        return ApprovalInteraction(
            approval_kind=ApprovalKind.CONFIRMATION,
            title=request.title,
            # A chat app shows the body, so the question leads it.
            body="\n".join(filter(None, (request.title, request.body))),
            approve_label="Yes",
            deny_label="No",
            allow_always=False,
            allow_comment=request.allow_comment,
            comment_placeholder=request.comment_placeholder,
            permissions=(),
        )
    if isinstance(request, CollectInputRequest):
        return FormInteraction(
            form_kind=FormKind.INPUT,
            title=request.title,
            body=request.body,
            fields=tuple(
                FormField(
                    key=field.key,
                    label=field.label,
                    description=field.description,
                    field_kind=FormFieldKind.TEXT,
                    required=field.required,
                    multiline=field.multiline,
                    default=field.default,
                )
                for field in request.fields
            ),
            submit_label=request.submit_label,
        )
    if isinstance(request, CollectSecretRequest):
        return FormInteraction(
            form_kind=FormKind.SECRET,
            title=request.title,
            body=request.body,
            fields=tuple(
                FormField(
                    key=field.key,
                    label=field.label,
                    description=field.description,
                    field_kind=FormFieldKind.SECRET,
                    required=field.required,
                    masked=True,
                )
                for field in request.fields
            ),
            submit_label=request.submit_label,
        )
    if isinstance(request, ChooseOneRequest | ChooseManyRequest):
        many = isinstance(request, ChooseManyRequest)
        return FormInteraction(
            form_kind=FormKind.CHOOSE_MANY if many else FormKind.CHOOSE_ONE,
            title=request.title,
            body=request.body,
            fields=(
                FormField(
                    key="response",
                    label=request.question,
                    field_kind=(
                        FormFieldKind.MULTI_SELECT
                        if many
                        else FormFieldKind.SINGLE_SELECT
                    ),
                    options=tuple(
                        FormOption(
                            value=option.value,
                            label=option.label,
                            description=option.description,
                            preview=option.preview,
                        )
                        for option in request.options
                    ),
                ),
            ),
        )
    raise ValueError(
        "render_interaction_request: unsupported product InteractionRequest; "
        f"request_type={type(request).__name__!r} request={request!r}"
    )


__all__ = ["render_interaction_request"]
