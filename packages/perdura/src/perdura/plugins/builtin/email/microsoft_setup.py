"""Sign in to Microsoft and prove access to the requested mailbox."""

import ssl
from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from functools import partial
from time import time

import anyio
from perdura.abi.plugin.email import EmailSecurity
from perdura.abi.plugin.email_credentials import (
    MICROSOFT_REFRESH_FIELD,
    MICROSOFT_SIGN_IN_FIELD,
    MICROSOFT_SIGN_IN_KIND,
)
from perdura.abi.plugin.gateway import (
    IMAccountPermissionIdentity,
    IMBrowserSignInChallenge,
    IMInteractiveLoginEvent,
    IMInteractiveLoginEventKind,
    IMProviderSpec,
)
from perdura.abi.plugin.host_egress import (
    HostConfiguredEgressFactory,
    HostConfiguredEgressPort,
)
from perdura.abi.plugin.im_profile import IMPluginProfileConfig
from perdura.abi.plugin.messaging_identity import email_service_identity
from perdura.plugins.builtin.email.mail_worker import (
    MailConnectAttempt,
    finish_mail_cleanup,
    run_mail_command,
)
from perdura.plugins.builtin.email.microsoft_oauth import (
    MicrosoftDeviceChallenge,
    MicrosoftMailConfig,
    MicrosoftMailResource,
    MicrosoftOAuth,
    MicrosoftSignInError,
    MicrosoftSignInStatus,
)
from perdura.plugins.builtin.email.provider import build_provider_declaration
from perdura.plugins.builtin.email.setup_defaults import is_microsoft_mailbox
from perdura.plugins.builtin.email.transport import (
    close_mail_socket,
    identify_imap_client,
    mail_connect_timeout_seconds,
    mail_egress,
    open_imap_client,
)
from perdura.primitive.email_identity import canonical_email_mailbox


def _permission_identity(
    profile: IMPluginProfileConfig, _secrets: Mapping[str, str]
) -> IMAccountPermissionIdentity:
    return IMAccountPermissionIdentity(
        principal=canonical_email_mailbox(profile.fields.get("email_address", "")),
        service=email_service_identity(profile.fields).model_dump_json(),
    )


def _verify_mailbox(
    endpoint: HostConfiguredEgressPort,
    username: str,
    access: str,
    attempt: MailConnectAttempt,
) -> None:
    client = open_imap_client(
        endpoint,
        security=EmailSecurity.TLS,
        ssl_context=ssl.create_default_context(),
        read_timeout_seconds=attempt.remaining_seconds(),
    )
    attempt.opened(partial(close_mail_socket, client))
    try:
        client.authenticate_oauth(username, access)
        identify_imap_client(client)
    finally:
        finish_mail_cleanup(client.shutdown, phase="Microsoft setup IMAP release")


def _browser_step(
    challenge: MicrosoftDeviceChallenge, resource: MicrosoftMailResource
) -> IMInteractiveLoginEvent:
    sending = resource is MicrosoftMailResource.GRAPH
    purpose = (
        "confirm permission to send mail"
        if sending
        else "sign in to the Microsoft mailbox"
    )
    return IMInteractiveLoginEvent(
        kind=IMInteractiveLoginEventKind.WAITING_FOR_BROWSER,
        browser_challenge=IMBrowserSignInChallenge(
            verification_uri=challenge.verification_uri,
            user_code=challenge.user_code,
            is_follow_up=sending,
        ),
        expire_at=int((time() + challenge.expires_in) * 1000),
        message=f"Open {challenge.verification_uri} and enter {challenge.user_code} to {purpose}.",
        recovery_code="microsoft_mail_send_consent"
        if sending
        else "microsoft_browser_sign_in",
    )


async def _setup_session(
    config: MicrosoftMailConfig,
    egress: HostConfiguredEgressFactory,
    name: str,
    args: dict[str, object],
    _checkpoint_dir: str,
) -> AsyncIterator[IMInteractiveLoginEvent]:
    try:
        address = canonical_email_mailbox(str(args.get("email_address") or ""))
    except ValueError:
        yield IMInteractiveLoginEvent(
            kind=IMInteractiveLoginEventKind.FAILED,
            message="Enter the email address of the Microsoft mailbox.",
            recovery_code="email_address_required",
        )
        return
    imap_host = (
        str(args.get("imap_host") or "").strip().lower().rstrip(".") or config.imap_host
    )
    if not config.allows_imap_host(imap_host):
        yield IMInteractiveLoginEvent(
            kind=IMInteractiveLoginEventKind.FAILED,
            message="Microsoft sign-in requires a Microsoft IMAP host.",
            recovery_code="microsoft_mail_host_required",
        )
        return
    oauth = MicrosoftOAuth(config, egress)
    outlook = MicrosoftMailResource.OUTLOOK
    graph = MicrosoftMailResource.GRAPH
    endpoint = mail_egress(
        egress, host=imap_host, port=config.imap_port, location="Microsoft IMAP"
    )
    timeout = mail_connect_timeout_seconds(endpoint.policy)
    try:
        challenge = await oauth.begin(outlook)
        yield _browser_step(challenge, outlook)
        tokens = await oauth.wait(challenge, outlook)
        sign_in = oauth.sign_in_record(tokens)
        refresh = tokens.refresh_token or ""
        try:
            with anyio.fail_after(timeout):
                graph_tokens = await oauth.refresh(refresh, graph)
        except MicrosoftSignInError as error:
            if not error.requires_interaction:
                raise
            challenge = await oauth.begin(graph)
            yield _browser_step(challenge, graph)
            await oauth.wait(challenge, graph)
            # Redeem the Outlook account's grant again to prove that this
            # account received consent, even if a different account used the code.
            with anyio.fail_after(timeout):
                graph_tokens = await oauth.refresh(refresh, graph)
        if not graph_tokens.allows_mail_send:
            raise MicrosoftSignInError(
                MicrosoftSignInStatus.MAIL_SEND_MISSING,
                detail="Microsoft returned a Graph token without Mail.Send",
            )
        graph_refresh = graph_tokens.refresh_token or refresh
        with anyio.fail_after(timeout):
            imap_tokens = await oauth.refresh(graph_refresh, outlook)
    except MicrosoftSignInError as error:
        yield IMInteractiveLoginEvent(
            kind=(
                IMInteractiveLoginEventKind.EXPIRED
                if error.status is MicrosoftSignInStatus.EXPIRED
                else IMInteractiveLoginEventKind.FAILED
            ),
            recovery_code=error.status.value,
            message=(
                "Microsoft sign-in ended. Start a new sign-in to continue."
                + (f" {error.detail}" if error.detail else "")
            ),
        )
        return
    except TimeoutError:
        yield IMInteractiveLoginEvent(
            kind=IMInteractiveLoginEventKind.FAILED,
            message="Microsoft did not answer the token request in time.",
            recovery_code="microsoft_token_request_timed_out",
        )
        return
    attempt = MailConnectAttempt(deadline_seconds=timeout)
    try:
        with anyio.fail_after(timeout):
            await run_mail_command(
                partial(
                    _verify_mailbox,
                    endpoint,
                    sign_in.sign_in_name or address,
                    imap_tokens.access_token,
                    attempt,
                ),
                unblock=attempt.cancel,
                reset=lambda: None,
            )
    except Exception:
        yield IMInteractiveLoginEvent(
            kind=IMInteractiveLoginEventKind.FAILED,
            message="The Microsoft sign-in could not open the requested mailbox.",
            recovery_code="microsoft_mailbox_unavailable",
        )
        return
    finally:
        attempt.cancel()
    fields = {
        "email_address": address,
        "imap_host": imap_host,
        "imap_port": str(config.imap_port),
        "imap_security": EmailSecurity.TLS.value,
        "sign_in_kind": MICROSOFT_SIGN_IN_KIND,
        MICROSOFT_SIGN_IN_FIELD: sign_in.model_dump_json(),
        MICROSOFT_REFRESH_FIELD: imap_tokens.refresh_token or graph_refresh,
    }
    yield IMInteractiveLoginEvent(
        kind=IMInteractiveLoginEventKind.CREDENTIALS_READY,
        fields=fields,
        account_identity=_permission_identity(
            IMPluginProfileConfig(name=name, fields=fields), {}
        ),
        authenticated_credential_fields=(MICROSOFT_SIGN_IN_FIELD,),
        message="Microsoft sign-in completed.",
    )


def build_email_gateway(egress: HostConfiguredEgressFactory) -> IMProviderSpec:
    return replace(
        build_provider_declaration(),
        permission_identity=_permission_identity,
        needs_interactive_login=is_microsoft_mailbox,
        run_setup_session=partial(_setup_session, MicrosoftMailConfig(), egress),
    )
