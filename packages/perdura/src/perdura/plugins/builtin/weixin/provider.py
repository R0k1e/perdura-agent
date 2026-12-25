"""Internal Weixin provider contract for the IM plugin."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from functools import partial
from pathlib import Path

import perdura.plugins.builtin.weixin.adapter as adapter
from perdura.abi.execution.agent_failure import exception_text
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import (
    GatewayRestoredAdapterContext,
    GatewayStartupAdapterContext,
    IMAccountPermissionIdentity,
    IMAdapter,
    IMCapability,
    IMInteractiveLoginEvent,
    IMInteractiveLoginEventKind,
    IMMediaKind,
    IMProviderSpec,
    IMSetupMode,
)
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.im_profile import IMPluginProfileConfig, profile_principal_value
from perdura.abi.plugin.localized_text import LocaleText
from perdura.abi.plugin.ownership import ALL_IM_OWNER_SCOPES
from perdura.plugins.builtin.weixin.permission_identity import (
    weixin_permission_identity,
)
from perdura.plugins.gateway.common.provider_helpers import (
    bool_arg,
    optional_path_str,
    optional_str,
    resolve_optional_persisted_secret_arg,
    setup_field,
)


def _persist_runtime_config(args: dict[str, object]) -> dict[str, object]:
    return {
        "account_id": args.get("account_id"),
        "token": args.get("token"),
        "base_url": args.get("base_url"),
        "cdn_base_url": args.get("cdn_base_url"),
        "auth_dir": args.get("auth_dir"),
        "split_multiline_messages": args.get("split_multiline_messages"),
    }


def _build_startup_adapter(
    egress: HostConfiguredEgressFactory,
    args: dict[str, object],
    context: GatewayStartupAdapterContext,
) -> IMAdapter:
    return adapter.WeixinAdapter(
        account_id=optional_str(args, "account_id"),
        token=optional_str(args, "token"),
        base_url=optional_str(args, "base_url"),
        cdn_base_url=optional_str(args, "cdn_base_url"),
        auth_dir=optional_str(args, "auth_dir"),
        split_multiline_messages=bool_arg(args, "split_multiline_messages", False),
        queue_config=context.ingress_queues.weixin,
        egress=egress,
    )


def _build_restored_adapter(
    egress: HostConfiguredEgressFactory,
    config: dict[str, object],
    context: GatewayRestoredAdapterContext,
) -> IMAdapter:
    return adapter.WeixinAdapter(
        account_id=resolve_optional_persisted_secret_arg(
            config, "account_id", secret_resolver=context.secret_resolver
        ),
        token=resolve_optional_persisted_secret_arg(
            config, "token", secret_resolver=context.secret_resolver
        ),
        base_url=optional_str(config, "base_url"),
        cdn_base_url=optional_str(config, "cdn_base_url"),
        auth_dir=optional_path_str(config, "auth_dir"),
        split_multiline_messages=bool_arg(config, "split_multiline_messages", False),
        queue_config=context.ingress_queues.weixin,
        egress=egress,
    )


def _needs_interactive_login(args: dict[str, object]) -> bool:
    return not str(args.get("account_id") or "") or args.get("token") is None


async def _run_setup_session(
    egress: HostConfiguredEgressFactory,
    name: str,
    args: dict[str, object],
    checkpoint_dir: str,
):
    client = adapter.build_weixin_qr_login_client(
        egress=egress,
        args={"name": name, **args},
        checkpoint_dir=Path(checkpoint_dir),
    )
    try:
        challenge = await client.start()
    except Exception as exc:
        yield IMInteractiveLoginEvent(
            kind=IMInteractiveLoginEventKind.FAILED,
            fields={},
            recovery_code="retry_weixin_qr_login",
            message=f"Weixin QR login failed to start: {exception_text(exc)}",
        )
        return
    yield IMInteractiveLoginEvent(
        kind=IMInteractiveLoginEventKind.WAITING_FOR_SCAN,
        fields={},
        qr_content=challenge.scan_url,
        qr_artifact=challenge.qr_artifact,
        expire_at=challenge.expires_at,
        recovery_code="scan_qr_with_wechat",
        message="Scan this QR code with WeChat and confirm login on the phone.",
    )
    try:
        credentials = await client.wait_confirmed(challenge)
    except Exception as exc:
        yield IMInteractiveLoginEvent(
            kind=IMInteractiveLoginEventKind.FAILED,
            fields={},
            recovery_code="retry_weixin_qr_login",
            message=f"Weixin QR login failed: {exception_text(exc)}",
        )
        return
    if credentials is None:
        yield IMInteractiveLoginEvent(
            kind=IMInteractiveLoginEventKind.EXPIRED,
            fields={},
            recovery_code="restart_weixin_qr_login",
            message="Weixin QR code expired before confirmation.",
        )
        return
    connect_args = adapter.weixin_credentials_to_connect_args(
        {"name": name, **args}, credentials
    )
    yield IMInteractiveLoginEvent(
        kind=IMInteractiveLoginEventKind.CREDENTIALS_READY,
        fields={
            "account_id": str(connect_args.get("account_id") or ""),
            "token": str(connect_args.get("token") or ""),
            "base_url": str(connect_args.get("base_url") or ""),
            "cdn_base_url": str(connect_args.get("cdn_base_url") or ""),
            "auth_dir": str(connect_args.get("auth_dir") or ""),
        },
        setup_principal=credentials.user_id,
        authenticated_credential_fields=("token",),
        account_identity=weixin_permission_identity(
            credentials.account_id,
            credentials.base_url,
            str(
                connect_args.get("cdn_base_url") or adapter.DEFAULT_WEIXIN_CDN_BASE_URL
            ),
        ),
        message=(
            "Weixin QR login confirmed the returned account. The profile is being "
            "saved; its receiving transport will start next. After setup completes, "
            "activate the verified setup person with a short localized greeting."
        ),
    )


async def _verify_connectivity(
    egress: HostConfiguredEgressFactory,
    fields: dict[str, object],
):
    return await adapter.verify_weixin_connectivity(
        egress=egress,
        account_id=str(fields.get("account_id") or ""),
        token=str(fields.get("token") or ""),
        base_url=str(fields.get("base_url") or ""),
    )


def build_provider_spec(egress: HostConfiguredEgressFactory) -> IMProviderSpec:
    return replace(
        build_provider_declaration(),
        build_startup_adapter=partial(_build_startup_adapter, egress),
        build_restored_adapter=partial(_build_restored_adapter, egress),
        persist_runtime_config=_persist_runtime_config,
        needs_interactive_login=_needs_interactive_login,
        run_setup_session=partial(_run_setup_session, egress),
        verify_connectivity=partial(_verify_connectivity, egress),
    )


def _permission_identity(
    profile: IMPluginProfileConfig, secrets: Mapping[str, str]
) -> IMAccountPermissionIdentity:
    return weixin_permission_identity(
        profile_principal_value(profile, "account_id", secrets),
        profile.fields.get("base_url") or adapter.DEFAULT_WEIXIN_BASE_URL,
        profile.fields.get("cdn_base_url") or adapter.DEFAULT_WEIXIN_CDN_BASE_URL,
    )


def build_provider_declaration() -> IMProviderSpec:
    """Return provider facts without acquiring runtime capabilities."""
    return IMProviderSpec(
        permission_identity=_permission_identity,
        supported_owner_scopes=ALL_IM_OWNER_SCOPES,
        delivery_policy=DeliveryPolicy(
            timeout_seconds=15.0, max_attempts=3, backoff_seconds=(1.0, 3.0)
        ),
        platform="weixin",
        connect_tool_name="connect",
        connect_description="Use a configured weixin profile. Inspect profile.sessions(), choose the conversation intended by the user, and call profile.activate_for_context(chat_id=chosen_session.session_id, greeting=short_localized_confirmation). Omit chat_id to try the verified setup person first. If neither a verified setup person nor a conversation is available, request an incoming message. Await actual provider acknowledgement; ordinary rejection or timeout does not establish a user-first requirement. Setup, account activation and counterpart sends retain their separate authorization boundaries.",
        connect_signature="def activate_for_context(*, greeting: str, chat_id: str | None = None) -> IMActivationHandle",
        capabilities=frozenset(
            {IMCapability.INBOUND_EVENTS, IMCapability.OUTBOUND_SEND}
        ),
        supported_media=frozenset({IMMediaKind.FILE, IMMediaKind.IMAGE}),
        setup_hint="Weixin should use iLink QR login and long-polling; no public webhook or external gateway URL is required.",
        setup_mode=IMSetupMode.QR,
        required_user_inputs=("WeChat mobile app for QR scan",),
        user_instructions=(
            "Scan the iLink QR code with WeChat and confirm login on the phone; the bot then greets you when the Agent activates the profile.",
            "If the bot cannot greet you, send one DM to the iLink bot identity; ordinary WeChat group delivery may not work for this account type.",
        ),
        first_message_instruction=(
            "send one DM to the iLink bot identity so the session can be discovered."
        ),
        agent_actions=(
            "Start the documented weixin setup flow with an explicit profile name and owner scope; attach any challenge image to the message with files=, state the link or user action when required, and keep credentials in the opaque secret mechanism.",
            "After setup, inspect profile.sessions() and identify the intended discovered conversation. Activate it with profile.activate_for_context(chat_id=chosen_session.session_id, greeting=short_localized_confirmation). When setup records a verified person, omit chat_id to try that person first. Keep the greeting short and in the current request language. Never infer a destination from ordering.",
            "Await activation to inspect attachment and verification delivery. Report the existing runtime failure and guide rather than restarting a completed setup.",
        ),
        post_connect_discovery=(
            "Setup starts the configured backend transport. Discover sessions with profile.sessions(), choose the exact intended session_id, and pass it as chat_id to profile.activate_for_context. No session is selected implicitly. When setup records a verified counterpart, omit chat_id and supply a short localized greeting to try bot-first. Only an explicit provider requirement for inbound permits a first-message fallback."
        ),
        setup_fields=(
            setup_field(
                "account_id",
                (
                    LocaleText(locale="en", text="Account ID"),
                    LocaleText(locale="zh-CN", text="账号 ID"),
                ),
                (
                    LocaleText(
                        locale="en",
                        text="Saved account id returned by a completed iLink QR login.",
                    ),
                    LocaleText(locale="zh-CN", text="扫码登录后保存的账号 ID。"),
                ),
                advanced=True,
                system_written=True,
            ),
            setup_field(
                "token",
                (
                    LocaleText(locale="en", text="Saved token"),
                    LocaleText(locale="zh-CN", text="已保存的令牌"),
                ),
                (
                    LocaleText(
                        locale="en",
                        text="Bot token saved automatically after scanning the login QR code.",
                    ),
                    LocaleText(locale="zh-CN", text="扫码登录后自动保存的机器人令牌。"),
                ),
                secret=True,
                advanced=True,
                system_written=True,
            ),
            setup_field(
                "base_url",
                (
                    LocaleText(locale="en", text="Base URL"),
                    LocaleText(locale="zh-CN", text="API 地址"),
                ),
                (
                    LocaleText(
                        locale="en", text="Optional iLink API base URL override."
                    ),
                    LocaleText(locale="zh-CN", text="可选\uff0c指定 iLink API 地址。"),
                ),
                advanced=True,
            ),
            setup_field(
                "cdn_base_url",
                (
                    LocaleText(locale="en", text="CDN base URL"),
                    LocaleText(locale="zh-CN", text="CDN 地址"),
                ),
                (
                    LocaleText(
                        locale="en", text="Optional iLink CDN base URL override."
                    ),
                    LocaleText(locale="zh-CN", text="可选\uff0c指定 iLink CDN 地址。"),
                ),
                advanced=True,
            ),
            setup_field(
                "auth_dir",
                (
                    LocaleText(locale="en", text="Auth directory"),
                    LocaleText(locale="zh-CN", text="登录信息目录"),
                ),
                (
                    LocaleText(
                        locale="en",
                        text="Optional directory for persisted QR login state.",
                    ),
                    LocaleText(
                        locale="zh-CN", text="可选\uff0c保存扫码登录信息的目录。"
                    ),
                ),
                advanced=True,
                system_written=True,
            ),
            setup_field(
                "split_multiline_messages",
                (
                    LocaleText(locale="en", text="Split multiline messages"),
                    LocaleText(locale="zh-CN", text="拆分多行消息"),
                ),
                (
                    LocaleText(
                        locale="en", text="Send multiline text as separate messages."
                    ),
                    LocaleText(locale="zh-CN", text="将多行文本分成多条消息发送。"),
                ),
                advanced=True,
                validation_hint=(
                    LocaleText(locale="en", text="Use true or false."),
                    LocaleText(locale="zh-CN", text="填写 true 或 false。"),
                ),
            ),
        ),
    )
