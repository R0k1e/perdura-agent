"""Prose documentation for the IM module.

Signatures are rendered from the registered tool/handle contracts by
``perdura.abi.tool.catalog``; this file carries only prose.
"""

from __future__ import annotations

from perdura.abi.plugin.declaration_document import (
    PluginGatewayCallback,
    PluginGatewayMetadata,
)
from perdura.abi.plugin.gateway import (
    IMActivationResult,
    IMSetupSessionState,
)
from perdura.abi.plugin.gateway_setup_calls import IM_MODULE_ROOT
from perdura.abi.plugin.host_ports import scope_write_rows
from perdura.abi.plugin.im_setup_state import IMSetupState
from perdura.abi.plugin.localized_text import resolve_localized_text
from perdura.abi.plugin.ui import plugin_display_name
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.shape_documentation import ShapeDoc, shape_doc_from_model
from perdura.abi.tool.taught_passage import TaughtPassage
from perdura.plugins.builtin.im.session_after_state import (
    IM_SESSION_ATTACHMENT_SHAPE,
)
from perdura.plugins.builtin.im.setup_driver import IMSetupDriver

# The clause of a provider's setup text that waits to be woken by the settle
# Handle's readiness, a wake only the work lifecycle's event wakes keep.
SETTLE_WAKE_PASSAGES = (
    TaughtPassage(
        module="work",
        passage=" and wait on that Handle to be woken once when the session ends",
    ),
)


def get_module_taught_passages() -> tuple[TaughtPassage, ...]:
    """The passages of the im docs and Shapes that teach work."""

    return ()


_SETUP_STATE_VALUES = ", ".join(state.value for state in IMSetupSessionState)


def get_profile_workflow_description() -> str:
    return "One configured IM profile: saved credentials and transport settings, with secrets held as opaque references."


def get_setup_module_docs(platform: str) -> ModuleDocs:
    """Keep provider setup callable through guide/man, not broad static prompt."""

    return ModuleDocs(
        prompt_summary=f"Configure {plugin_display_name(platform)} accounts.",
        scope_writes=scope_write_rows(
            IMSetupDriver.operation_declarations(), module=IM_MODULE_ROOT
        ),
        info_doc=(
            "Call this provider's begin(name, scope='context', **fields) using the fields on its provider page; it returns an IMSetupHandle immediately. Read it with get(); settle() returns a Handle for the final state and cancel() stops setup. refresh() creates a fresh challenge only for QR/link providers; credential providers cannot refresh."
        ),
    )


def get_module_shape_docs() -> tuple[ShapeDoc, ...]:
    """Return named public IM shape docs."""
    im_setup_state = shape_doc_from_model(
        IMSetupState,
        name="IMSetupStateDict",
        summary="Setup state returned by await setup_handle.get().",
        descriptions={
            "session_id": "Setup session identifier used for setup state replies and, where the provider has one, refresh.",
            "platform": "Provider platform name.",
            "name": "Short profile name passed to setup.begin.",
            "status": f"Lifecycle state; one of {_SETUP_STATE_VALUES}.",
            "guide": "Machine-readable or human-readable next-step guide for the current setup state.",
            "message": "Setup status and how to correct a failure.",
            "recovery_code": "Machine-readable recovery code.",
            "missing_fields": "Required setup inputs to pass to begin again.",
            "artifacts": "Named challenge values, such as a verification page and user code or a QR image.",
            "expire_at": "Challenge expiry in Unix epoch seconds, when provided.",
            "user_visible_instruction": "The exact text to show the user, when one is provided.",
        },
        type_text={
            "session_id": "str",
            "platform": "str",
            "name": "str",
            "status": "str",
            "guide": "str",
            "message": "str",
            "recovery_code": "str",
            "missing_fields": "list[str]",
            "artifacts": "dict[str, str]",
            "expire_at": "float | None",
            "user_visible_instruction": "str",
        },
    )
    im_activation_result = shape_doc_from_model(
        IMActivationResult,
        name="IMActivationResultDict",
        summary="Result of await activation.get() on the IMActivationHandle that profile.activate_for_context(greeting=..., chat_id=...) returns.",
        descriptions={
            "status": "Activation status: connected, attached_verification_pending, or attached_verification_failed.",
            "platform": "Provider platform name.",
            "name": "Configured profile name.",
            "activation_phase": "Where activation stands relative to attach/verify.",
            "next_action": "The single next call the Agent should make to advance activation.",
            "context_addressable": "True once this profile can be reached from this execution.",
            "attached_session_id": "The discovered session that was attached, once one exists.",
            "channel_id": "The backing channel id for the attached session, once one exists.",
            "setup_person_conversation": "True when this selected conversation is verified as belonging to the person who completed setup; an explicit denial still overrides that ownership.",
            "verification_supported": "Whether this platform supports the mandatory verification greeting.",
            "verification_delivered": "Whether the provider acknowledged the verification greeting.",
            "verification_message_id": "The verification greeting's Message id, once it is posted.",
            "verification_error_type": "Machine-readable verification failure category, once one occurs; with status attached_verification_pending it is the abandoned earlier greeting's.",
            "verification_error": "Verification failure explanation, once one occurs.",
            "verification_possibly_delivered": "True when the failed greeting may still have reached the provider, so its delivery is unconfirmed rather than known to have failed.",
        },
        type_text={
            "status": "str",
            "platform": "str",
            "name": "str",
            "activation_phase": "str",
            "next_action": "str",
            "context_addressable": "bool",
            "attached_session_id": "str",
            "channel_id": "str",
            "setup_person_conversation": "bool",
            "verification_supported": "bool",
            "verification_delivered": "bool",
            "verification_message_id": "str",
            "verification_error_type": "str",
            "verification_error": "str",
            "verification_possibly_delivered": "bool",
        },
    )
    return (
        im_setup_state,
        im_activation_result,
        IM_SESSION_ATTACHMENT_SHAPE,
    )


def render_im_provider_spec(spec: PluginGatewayMetadata) -> str:
    """Render one IM provider's dynamic setup contract for man().

    Setup/connect call signatures come from the registered contracts; this
    renders only the per-provider metadata a signature cannot express (mode,
    capability flags, setup fields, instructions). Whether a provider exposes
    onboarding tools is decided by whether its plugin registered them under
    ``comms.<platform>.setup``, so this prose never names them: a provider that
    registered none has no such module, and one that did has its signatures
    rendered from those contracts.
    """
    display_name = plugin_display_name(spec.platform)
    lines = [
        f"comms.{spec.platform}",
        f"  {display_name} setup contract.",
        f"  setup_mode: {spec.setup_mode.value}",
        f"  startup_supported: {PluginGatewayCallback.BUILD_STARTUP_ADAPTER in spec.runtime_methods}",
    ]
    if spec.supported_media:
        lines.append(
            "  supported_media: "
            + ", ".join(
                media_kind.value
                for media_kind in sorted(
                    spec.supported_media,
                    key=lambda item: item.value,
                )
            )
        )
    if spec.setup_fields:
        lines.append("")
        lines.append("Fields:")
        for field in spec.setup_fields:
            flags = []
            if field.required:
                flags.append("required")
            if field.secret:
                flags.append("secret")
            if field.advanced:
                flags.append("advanced")
            suffix = f" ({', '.join(flags)})" if flags else ""
            lines.append(
                f"  {field.key}: {resolve_localized_text(field.label)}{suffix}"
            )
            if field.helper:
                lines.append(f"    {resolve_localized_text(field.helper)}")
            if field.source_url:
                lines.append(f"    source: {field.source_url}")
            if field.validation_hint:
                lines.append(
                    f"    validation: {resolve_localized_text(field.validation_hint)}"
                )
    if spec.user_instructions:
        lines.append("")
        lines.append("User instructions:")
        lines.extend(f"  {instruction}" for instruction in spec.user_instructions)
    connect_description = spec.connect_description.strip()
    if connect_description:
        lines.append("")
        lines.append("Connect workflow:")
        lines.extend(f"  {line}" for line in connect_description.splitlines())
    return "\n".join(lines)
