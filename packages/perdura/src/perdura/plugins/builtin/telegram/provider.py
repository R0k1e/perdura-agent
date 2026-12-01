"""Internal Telegram provider contract for the IM plugin."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from functools import partial

from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import (
    GatewayRestoredAdapterContext,
    GatewayStartupAdapterContext,
    IMAccountPermissionIdentity,
    IMAdapter,
    IMCapability,
    IMConnectivityProof,
    IMIngressMechanism,
    IMMediaKind,
    IMProviderSpec,
    IMSetupField,
    IMSetupMode,
)
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.im_profile import IMPluginProfileConfig, profile_principal_value
from perdura.abi.plugin.ownership import ALL_IM_OWNER_SCOPES
from perdura.plugins.builtin.telegram.adapter import (
    TelegramAdapter,
    verify_telegram_connectivity,
)
from perdura.plugins.builtin.telegram.permission_identity import (
    telegram_permission_identity,
)
from perdura.plugins.gateway.common.provider_helpers import (
    int_arg,
    optional_str,
    require_str,
    secret_arg,
)
from returns.result import Result


def _telegram_poll_timeout(args: dict[str, object]) -> int:
    return int_arg(args, "poll_timeout", 30)


def _build_startup_adapter(
    egress: HostConfiguredEgressFactory,
    args: dict[str, object],
    context: GatewayStartupAdapterContext,
) -> IMAdapter:
    return TelegramAdapter(
        token=optional_str(args, "token") or None,
        egress=egress,
        poll_timeout=_telegram_poll_timeout(args),
        connection_name=optional_str(args, "name") or "main",
    )


def _build_restored_adapter(
    egress: HostConfiguredEgressFactory,
    config: dict[str, object],
    context: GatewayRestoredAdapterContext,
) -> IMAdapter:
    return TelegramAdapter(
        token=context.secret_resolver.resolve_persisted_secret_arg(
            secret_arg(config, "token", caller="gateway.restore")
        ),
        egress=egress,
        poll_timeout=_telegram_poll_timeout(config),
        connection_name=context.connection_name or "main",
    )


def _persist_runtime_config(args: dict[str, object]) -> dict[str, object]:
    require_str(args, "token", caller="im.profile.start")
    return {
        "token": args["token"],
        "poll_timeout": _telegram_poll_timeout(args),
    }


async def _verify_connectivity(
    egress: HostConfiguredEgressFactory,
    fields: dict[str, object],
) -> Result[IMConnectivityProof, str]:
    return await verify_telegram_connectivity(egress, str(fields.get("token") or ""))


def build_provider_spec(egress: HostConfiguredEgressFactory) -> IMProviderSpec:
    """Declare Telegram, bound to the Host egress this plugin was handed.

    The three callables the Host later invokes carry that binding, so the
    provider spec is the only place the factory has to be named.
    """

    return replace(
        build_provider_declaration(),
        build_startup_adapter=partial(_build_startup_adapter, egress),
        build_restored_adapter=partial(_build_restored_adapter, egress),
        persist_runtime_config=_persist_runtime_config,
        verify_connectivity=partial(_verify_connectivity, egress),
    )


def _permission_identity(
    profile: IMPluginProfileConfig, secrets: Mapping[str, str]
) -> IMAccountPermissionIdentity:
    return telegram_permission_identity(
        profile_principal_value(profile, "token", secrets)
    )


def build_provider_declaration() -> IMProviderSpec:
    """Return provider facts without acquiring runtime capabilities."""
    return IMProviderSpec(
        permission_identity=_permission_identity,
        delivery_policy=DeliveryPolicy(
            timeout_seconds=15.0, max_attempts=3, backoff_seconds=(1.0, 3.0)
        ),
        supported_owner_scopes=ALL_IM_OWNER_SCOPES,
        platform="telegram",
        connect_tool_name="connect",
        connect_description=(
            "Use a configured telegram profile. Inspect profile.sessions(), choose the conversation intended by the user, and call profile.activate_for_context(chat_id=chosen_session.session_id, greeting=short_localized_confirmation). Omit chat_id to try the verified setup person first. If neither a verified setup person nor a conversation is available, request an incoming message. Await actual provider acknowledgement; ordinary rejection or timeout does not establish a user-first requirement. Setup, account activation and counterpart sends retain their separate authorization boundaries."
        ),
        connect_signature="async def activate_for_context(*, greeting: str, chat_id: str | None = None) -> IMActivationHandle",
        capabilities=frozenset(
            {
                IMCapability.INBOUND_EVENTS,
                IMCapability.OUTBOUND_SEND,
                IMCapability.INTERACTIVE_CARDS,
            }
        ),
        supported_media=frozenset({IMMediaKind.FILE, IMMediaKind.IMAGE}),
        ingress_mechanisms=frozenset(
            {IMIngressMechanism.WEBHOOK, IMIngressMechanism.POLLING}
        ),
        setup_hint="Telegram requires a bot token from @BotFather.",
        setup_mode=IMSetupMode.CREDENTIAL,
        required_user_inputs=("Telegram bot token from @BotFather",),
        secret_inputs=("telegram_bot_token",),
        user_instructions=(
            "Open Telegram @BotFather, create or select a bot, and copy the bot token.",
            "After the token is validated, send one message to the bot so the session can be discovered.",
            "For group use, configure BotFather privacy mode according to whether the bot should see non-command messages.",
        ),
        first_message_instruction=(
            "send one message to the Telegram bot so the chat_id can be discovered."
        ),
        agent_actions=(
            "Start the documented telegram setup flow with an explicit profile name and owner scope; attach any challenge image to the message with files=, state the link or user action when required, and keep credentials in the opaque secret mechanism.",
            "After setup, inspect profile.sessions() and identify the intended discovered conversation. Activate it with profile.activate_for_context(chat_id=chosen_session.session_id, greeting=short_localized_confirmation). When setup records a verified person, omit chat_id to try that person first. Keep the greeting short and in the current request language. Never infer a destination from ordering.",
            "Use activation.get() to inspect attachment and verification delivery. Report the existing runtime failure and guide rather than restarting a completed setup.",
        ),
        setup_fields=(
            IMSetupField(
                key="token",
                label="Bot token",
                required=True,
                secret=True,
                helper="Create or select a bot in Telegram @BotFather and copy the bot token.",
                source_url="https://t.me/BotFather",
                validation_hint="Token format usually looks like 123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11.",
            ),
            IMSetupField(
                key="poll_timeout",
                label="Poll timeout",
                advanced=True,
                helper="Long-poll timeout in seconds.",
                validation_hint="Use a positive integer. Default is 30.",
            ),
        ),
    )
