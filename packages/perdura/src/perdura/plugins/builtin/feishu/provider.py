"""Internal Feishu provider contract for the IM plugin.

Feishu is a first-class IM channel with two onboarding paths that converge on
one runtime:

* QR (default): the app-registration device flow auto-provisions a bot and
  returns ``app_id`` / ``app_secret`` — no key entry.
* Manual: the operator supplies ``app_id`` / ``app_secret`` directly (advanced).

Branching is decided purely by whether credentials are already present
(:func:`_needs_interactive_login`). Both paths feed the unchanged
:class:`FeiShuAdapter` (lark-oapi WSClient long connection). The spec reaches
it through ``FEISHU_LIVE_ADAPTER``, which the Host resolves when a Feishu
gateway first connects or verifies.
"""

import time
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Protocol, runtime_checkable

import anyio
import anyio.to_thread
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import (
    GatewayRestoredAdapterContext,
    GatewayStartupAdapterContext,
    IMAccountPermissionIdentity,
    IMAdapter,
    IMCapability,
    IMConnectivityProof,
    IMInteractiveLoginEvent,
    IMInteractiveLoginEventKind,
    IMMediaKind,
    IMProviderSpec,
    IMSetupMode,
)
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.im_profile import IMPluginProfileConfig, profile_principal_value
from perdura.abi.plugin.implementation import (
    PluginImplementationReference,
    PluginImplementationResolver,
)
from perdura.abi.plugin.localized_text import LocaleText
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.ownership import ALL_IM_OWNER_SCOPES
from perdura.plugins.builtin.feishu.app_registration import (
    FeishuAppRegistration,
    FeishuBrand,
    RegisterChallenge,
    RegisteredApp,
    RegisterPollState,
)
from perdura.plugins.builtin.feishu.permission_identity import (
    feishu_permission_identity,
)
from perdura.plugins.gateway.common.provider_helpers import (
    require_str,
    setup_field,
)
from perdura.plugins.gateway.common.qr_artifact_render import write_qr_artifact
from returns.result import Failure, Result


@runtime_checkable
class FeishuLiveAdapter(Protocol):
    def build_startup_adapter(
        self,
        args: dict[str, object],
        context: GatewayStartupAdapterContext,
        *,
        egress: HostConfiguredEgressFactory,
    ) -> IMAdapter: ...

    def build_restored_adapter(
        self,
        config: dict[str, object],
        context: GatewayRestoredAdapterContext,
        *,
        egress: HostConfiguredEgressFactory,
    ) -> IMAdapter: ...

    async def verify_connectivity(
        self, fields: dict[str, object]
    ) -> Result[IMConnectivityProof, str]: ...


FEISHU_LIVE_ADAPTER = PluginImplementationReference(
    plugin=plugin_name("feishu"),
    module="perdura.plugins.builtin.feishu.live_adapter",
    interface=FeishuLiveAdapter,
)


def _persist_runtime_config(args: dict[str, object]) -> dict[str, object]:
    require_str(args, "app_id", caller="im.profile.start")
    require_str(args, "app_secret", caller="im.profile.start")
    return {
        "app_id": args["app_id"],
        "app_secret": args["app_secret"],
        "encrypt_key": args.get("encrypt_key"),
        "verification_token": args.get("verification_token"),
    }


# ── QR onboarding (app-registration device flow) ──────────────────────────────


@dataclass(frozen=True)
class _SetupOutcome:
    """Terminal result of the registration poll loop, projected to an event kind."""

    kind: IMInteractiveLoginEventKind
    app: RegisteredApp | None = None
    recovery_code: str = ""
    message: str = ""
    fields: dict[str, str] = field(default_factory=dict)
    # The open_id of the person who scanned, as the registration reported it.
    setup_principal: str = ""


def _brand(args: dict[str, object]) -> FeishuBrand:
    if str(args.get("brand") or "").strip().lower() == FeishuBrand.LARK.value:
        return FeishuBrand.LARK
    return FeishuBrand.FEISHU


def _needs_interactive_login(args: dict[str, object]) -> bool:
    return not (str(args.get("app_id") or "") and str(args.get("app_secret") or ""))


def _feishu_state_dir(checkpoint_dir: str, name: str) -> Path:
    return Path(checkpoint_dir) / "gateway" / "feishu" / name


def _registered_app_fields(app: RegisteredApp) -> dict[str, str]:
    return {"app_id": app.app_id, "app_secret": app.app_secret}


async def _await_registration(
    reg: FeishuAppRegistration,
    challenge: RegisterChallenge,
) -> _SetupOutcome:
    """Poll the registration endpoint until a terminal state or the deadline."""
    deadline = anyio.current_time() + challenge.expires_in_s
    while anyio.current_time() < deadline:
        await anyio.sleep(challenge.interval_s)
        result = await reg.poll(challenge)
        # `returns.Result` widens the captured value to the base class's
        # `_ValueType_co | _ErrorType_co` annotation when destructured via
        # `match Success(x)/Failure(x)` pattern capture, so branch on
        # `isinstance` and read through the correctly-typed `unwrap`/
        # `failure` accessors instead.
        if isinstance(result, Failure):
            error = result.failure()
            return _SetupOutcome(
                kind=IMInteractiveLoginEventKind.FAILED,
                recovery_code="retry_feishu_qr_login",
                message=f"Feishu app registration failed: {error}",
            )
        poll = result.unwrap()
        if poll.state is RegisterPollState.CONFIRMED and poll.app is not None:
            return _SetupOutcome(
                kind=IMInteractiveLoginEventKind.CREDENTIALS_READY,
                app=poll.app,
                recovery_code="verify_connectivity",
                message="Bot created; validating credentials.",
                fields=_registered_app_fields(poll.app),
                setup_principal=poll.app.open_id,
            )
        if poll.state is RegisterPollState.DENIED:
            return _SetupOutcome(
                kind=IMInteractiveLoginEventKind.FAILED,
                recovery_code="restart_feishu_qr_login",
                message="User denied the bot authorization in Feishu.",
            )
        if poll.state is RegisterPollState.EXPIRED:
            return _SetupOutcome(
                kind=IMInteractiveLoginEventKind.EXPIRED,
                recovery_code="restart_feishu_qr_login",
                message="Feishu QR challenge expired before confirmation.",
            )
    return _SetupOutcome(
        kind=IMInteractiveLoginEventKind.EXPIRED,
        recovery_code="restart_feishu_qr_login",
        message="Feishu QR challenge timed out before confirmation.",
    )


async def _run_setup_session(
    egress: HostConfiguredEgressFactory,
    name: str,
    args: dict[str, object],
    checkpoint_dir: str,
) -> AsyncIterator[IMInteractiveLoginEvent]:
    reg = FeishuAppRegistration(egress=egress, brand=_brand(args))
    begin_result = await reg.begin()
    # `returns.Result` widens the captured value to the base class's
    # `_ValueType_co | _ErrorType_co` annotation when destructured via
    # `match Success(x)/Failure(x)` pattern capture, so branch on
    # `isinstance` and read through the correctly-typed `unwrap`/`failure`
    # accessors instead.
    if isinstance(begin_result, Failure):
        error = begin_result.failure()
        yield IMInteractiveLoginEvent(
            kind=IMInteractiveLoginEventKind.FAILED,
            fields={},
            recovery_code="retry_feishu_qr_login",
            message=f"Feishu app registration failed to start: {error}",
        )
        return
    challenge = begin_result.unwrap()
    artifact = write_qr_artifact(
        challenge.verification_uri_complete,
        directory=_feishu_state_dir(checkpoint_dir, name),
    )
    yield IMInteractiveLoginEvent(
        kind=IMInteractiveLoginEventKind.WAITING_FOR_SCAN,
        fields={},
        qr_content=challenge.verification_uri_complete,
        qr_artifact=artifact,
        expire_at=int((time.time() + challenge.expires_in_s) * 1000),
        recovery_code="scan_qr_with_feishu",
        message=(
            "Scan with Feishu/Lark, confirm authorization to create the bot, "
            "and the bot then greets you when the Agent activates the profile."
        ),
    )
    outcome = await _await_registration(reg, challenge)
    yield IMInteractiveLoginEvent(
        kind=outcome.kind,
        fields=outcome.fields,
        setup_principal=outcome.setup_principal,
        recovery_code=outcome.recovery_code,
        message=outcome.message,
    )


def build_provider_spec(
    egress: HostConfiguredEgressFactory,
    implementations: PluginImplementationResolver,
) -> IMProviderSpec:
    """Declare Feishu, bound to the Host egress this plugin was handed.

    App registration and inbound media use that owner. Other live adapter
    connections are opened by ``lark_oapi`` itself.
    """

    def build_startup_adapter(
        args: dict[str, object],
        context: GatewayStartupAdapterContext,
    ) -> IMAdapter:
        live_adapter = implementations.resolve(FEISHU_LIVE_ADAPTER)
        return live_adapter.build_startup_adapter(args, context, egress=egress)

    def build_restored_adapter(
        config: dict[str, object],
        context: GatewayRestoredAdapterContext,
    ) -> IMAdapter:
        live_adapter = implementations.resolve(FEISHU_LIVE_ADAPTER)
        return live_adapter.build_restored_adapter(config, context, egress=egress)

    async def verify_connectivity(
        fields: dict[str, object],
    ) -> Result[IMConnectivityProof, str]:
        # The first use imports the SDK, which takes seconds.
        live_adapter = await anyio.to_thread.run_sync(
            implementations.resolve, FEISHU_LIVE_ADAPTER
        )
        return await live_adapter.verify_connectivity(fields)

    return replace(
        build_provider_declaration(),
        build_startup_adapter=build_startup_adapter,
        build_restored_adapter=build_restored_adapter,
        persist_runtime_config=_persist_runtime_config,
        needs_interactive_login=_needs_interactive_login,
        run_setup_session=partial(_run_setup_session, egress),
        verify_connectivity=verify_connectivity,
    )


def _permission_identity(
    profile: IMPluginProfileConfig, secrets: Mapping[str, str]
) -> IMAccountPermissionIdentity:
    return feishu_permission_identity(
        profile_principal_value(profile, "app_id", secrets)
    )


def build_provider_declaration() -> IMProviderSpec:
    """Return provider facts without acquiring runtime capabilities."""
    return IMProviderSpec(
        permission_identity=_permission_identity,
        supported_owner_scopes=ALL_IM_OWNER_SCOPES,
        delivery_policy=DeliveryPolicy(
            timeout_seconds=15.0, max_attempts=3, backoff_seconds=(1.0, 3.0)
        ),
        platform="feishu",
        connect_tool_name="connect",
        connect_description="Use a configured feishu profile. Inspect profile.sessions(), choose the conversation intended by the user, and call profile.activate_for_context(chat_id=chosen_session.session_id, greeting=short_localized_confirmation). Omit chat_id to try the verified setup person first. If neither a verified setup person nor a conversation is available, request an incoming message. Await actual provider acknowledgement; ordinary rejection or timeout does not establish a user-first requirement. Setup, account activation and counterpart sends retain their separate authorization boundaries.",
        connect_signature="def activate_for_context(*, greeting: str, chat_id: str | None = None) -> IMActivationHandle",
        capabilities=frozenset(
            {
                IMCapability.INBOUND_EVENTS,
                IMCapability.OUTBOUND_SEND,
                IMCapability.INTERACTIVE_CARDS,
            }
        ),
        supported_media=frozenset({IMMediaKind.FILE, IMMediaKind.IMAGE}),
        setup_hint="Feishu onboarding defaults to QR scan (auto-creates the bot via the app-registration device flow); manual app id/secret entry is the advanced fallback. Inbound uses the WSClient long connection — no public webhook URL is required.",
        setup_mode=IMSetupMode.QR,
        required_user_inputs=("Feishu/Lark mobile app for QR scan",),
        secret_inputs=("feishu_app_id", "feishu_app_secret"),
        user_instructions=(
            "Default: scan the QR with the Feishu/Lark app, confirm to auto-create the bot; the bot then greets you when the Agent activates the profile.",
            "Advanced fallback: create a bot app in the Feishu/Lark Developer Console and supply its app id and app secret directly.",
            "Inbound uses the WebSocket long connection, so no public webhook URL is required.",
        ),
        first_message_instruction=(
            "send one message to the generated bot so the session can be discovered."
        ),
        agent_actions=(
            "Start the documented feishu setup flow with an explicit profile name and owner scope; attach any challenge image to the message with files=, state the link or user action when required, and keep credentials in the opaque secret mechanism.",
            "After setup, inspect profile.sessions() and identify the intended discovered conversation. Activate it with profile.activate_for_context(chat_id=chosen_session.session_id, greeting=short_localized_confirmation). When setup records a verified person, omit chat_id to try that person first. Keep the greeting short and in the current request language. Never infer a destination from ordering.",
            "Await activation to inspect attachment and verification delivery. Report the existing runtime failure and guide rather than restarting a completed setup.",
        ),
        post_connect_discovery=(
            "Setup starts the configured backend transport. Discover sessions with profile.sessions(), choose the exact intended session_id, and pass it as chat_id to profile.activate_for_context. No session is selected implicitly. When setup records a verified counterpart, omit chat_id and supply a short localized greeting to try bot-first. Only an explicit provider requirement for inbound permits a first-message fallback."
        ),
        setup_fields=(
            setup_field(
                "app_id",
                (
                    LocaleText(locale="en", text="App ID"),
                    LocaleText(locale="zh-CN", text="应用 ID"),
                ),
                (
                    LocaleText(
                        locale="en",
                        text="Acquired by QR login, or paste the app ID from the Feishu or Lark developer console.",
                    ),
                    LocaleText(
                        locale="zh-CN",
                        text="扫码后自动获取\uff0c也可从飞书或 Lark 开放平台复制应用 ID。",
                    ),
                ),
                advanced=True,
                system_written=True,
                source_url="https://open.feishu.cn/app",
            ),
            setup_field(
                "app_secret",
                (
                    LocaleText(locale="en", text="App secret"),
                    LocaleText(locale="zh-CN", text="应用密钥"),
                ),
                (
                    LocaleText(
                        locale="en",
                        text="Acquired by QR login, or paste the app secret from the Feishu or Lark developer console.",
                    ),
                    LocaleText(
                        locale="zh-CN",
                        text="扫码后自动获取\uff0c也可从飞书或 Lark 开放平台复制应用密钥。",
                    ),
                ),
                secret=True,
                advanced=True,
                system_written=True,
                source_url="https://open.feishu.cn/app",
            ),
            setup_field(
                "brand",
                (
                    LocaleText(locale="en", text="Brand"),
                    LocaleText(locale="zh-CN", text="平台"),
                ),
                (
                    LocaleText(
                        locale="en",
                        text="Choose feishu or lark as the starting login platform; Lark accounts are also detected during scanning.",
                    ),
                    LocaleText(
                        locale="zh-CN",
                        text="选择扫码登录的平台\uff0c扫描时会自动识别 Lark 账号。",
                    ),
                ),
                advanced=True,
                validation_hint=(
                    LocaleText(locale="en", text="Use 'feishu' or 'lark'."),
                    LocaleText(locale="zh-CN", text="填写 feishu 或 lark。"),
                ),
            ),
            setup_field(
                "encrypt_key",
                (
                    LocaleText(locale="en", text="Encrypt key"),
                    LocaleText(locale="zh-CN", text="加密密钥"),
                ),
                (
                    LocaleText(
                        locale="en",
                        text="Optional event encryption key when message event encryption is enabled.",
                    ),
                    LocaleText(
                        locale="zh-CN", text="启用消息事件加密时填写\uff0c可选。"
                    ),
                ),
                secret=True,
                advanced=True,
            ),
            setup_field(
                "verification_token",
                (
                    LocaleText(locale="en", text="Verification token"),
                    LocaleText(locale="zh-CN", text="验证令牌"),
                ),
                (
                    LocaleText(
                        locale="en",
                        text="Optional event verification token for callback verification.",
                    ),
                    LocaleText(
                        locale="zh-CN", text="用于验证事件回调的令牌\uff0c可选。"
                    ),
                ),
                secret=True,
                advanced=True,
            ),
        ),
    )
