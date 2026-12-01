"""Static Email gateway facts shared by admission and runtime construction."""

from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.email import EmailSecurity
from perdura.abi.plugin.email_credentials import (
    MICROSOFT_REFRESH_FIELD,
    MICROSOFT_SIGN_IN_FIELD,
)
from perdura.abi.plugin.gateway import (
    IMCapability,
    IMMediaKind,
    IMProviderSpec,
    IMSetupField,
    IMSetupMode,
)
from perdura.abi.plugin.ownership import ALL_IM_OWNER_SCOPES
from perdura.plugins.builtin.email.connect_handle import ConnectTool

_SECURITY_CHOICES = ", ".join(member.value for member in EmailSecurity)


def build_provider_declaration() -> IMProviderSpec:
    return IMProviderSpec(
        delivery_policy=DeliveryPolicy(
            timeout_seconds=30.0,
            max_attempts=3,
            backoff_seconds=(2.0, 5.0),
        ),
        supported_owner_scopes=ALL_IM_OWNER_SCOPES,
        platform="email",
        connect_tool_name="connect",
        connect_description=(
            "Connect a saved mailbox by name. Await get() on the returned handle for the connected account."
        ),
        # Single authority: the agent-facing connect signature lives on the
        # tool contract (idempotent — config is optional on reuse by name).
        connect_signature=ConnectTool.contract.signature,
        capabilities=frozenset(
            {
                IMCapability.INBOUND_EVENTS,
                IMCapability.OUTBOUND_SEND,
                IMCapability.THREADS,
            }
        ),
        supported_media=frozenset({IMMediaKind.FILE}),
        setup_hint=(
            "Start with the email address. Microsoft mailboxes sign in on a Microsoft page with a code."
        ),
        setup_mode=IMSetupMode.IMAP_SMTP,
        # Declared so normalization keeps these keys, secret
        # partitioning routes the credentials to the secret store, and
        # the runtime reads the profile that was written.
        setup_fields=(
            IMSetupField(
                key="email_address",
                label="Email address",
                required=True,
                helper="The mailbox this connection sends and receives as.",
            ),
            IMSetupField(
                key="imap_host",
                label="IMAP host",
                required=True,
            ),
            IMSetupField(
                key="imap_port",
                label="IMAP port",
                required=True,
                validation_hint="Usually 993 for implicit TLS.",
            ),
            IMSetupField(
                key="imap_security",
                label="IMAP security",
                advanced=True,
                helper=f"one of {_SECURITY_CHOICES}; defaults to tls.",
            ),
            IMSetupField(
                key="smtp_host",
                label="SMTP host",
                required=True,
            ),
            IMSetupField(
                key="smtp_port",
                label="SMTP port",
                required=True,
                validation_hint="Usually 587 for STARTTLS.",
            ),
            IMSetupField(
                key="smtp_security",
                label="SMTP security",
                advanced=True,
                helper=f"one of {_SECURITY_CHOICES}; defaults to starttls.",
            ),
            IMSetupField(
                key="ca_cert_path",
                label="CA certificate path",
                advanced=True,
                helper=(
                    "Trust anchor for this connection only. A private CA "
                    "belongs here rather than in the host trust store."
                ),
            ),
            IMSetupField(
                key="username",
                label="Username",
                required=True,
                secret=True,
            ),
            IMSetupField(
                key="password",
                label="Password",
                required=True,
                secret=True,
                helper="Create an app password when the provider requires one.",
            ),
            IMSetupField(key="sign_in_kind", label="Sign-in kind", system_written=True),
            IMSetupField(
                key=MICROSOFT_SIGN_IN_FIELD,
                label="Microsoft sign-in",
                secret=True,
                system_written=True,
            ),
            IMSetupField(
                key=MICROSOFT_REFRESH_FIELD,
                label="Microsoft connection material",
                secret=True,
                system_written=True,
            ),
        ),
        required_user_inputs=("Email address",),
        secret_inputs=(),
        user_instructions=(
            "Common password-based providers get server settings from the email address.",
            "Other mailboxes use a password or app password. Supply server settings and a username for unrecognized providers.",
        ),
        agent_actions=(
            "After setup reports completed, bind connect_handle = await comms.email.connect(name='main'), then account = await connect_handle.get() for the EmailHandle, and use methods such as await account.list(), await account.send(...), or await message.reply(...).",
        ),
        post_connect_discovery=(
            "After the get method returns the account, list folders or messages before replying to inbound mail."
        ),
    )
