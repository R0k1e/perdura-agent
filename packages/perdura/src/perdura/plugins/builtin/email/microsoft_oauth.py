"""Microsoft device authorization over the configured Host egress owner."""

from base64 import b64decode
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.errors import HeaderParseError
from email.headerregistry import Address
from enum import StrEnum
from json import loads
from re import fullmatch
from time import monotonic, time
from urllib.parse import urlencode, urlsplit
from uuid import UUID

import anyio
from perdura.abi.execution.network import NetworkHttpRequestHead
from perdura.abi.plugin.email_credentials import (
    MICROSOFT_MAIL_SEND_PERMISSION,
    EmailRefreshGrant,
    MicrosoftSignInRecord,
    MicrosoftSignInRequired,
)
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory, http_destination
from perdura.abi.plugin.security import secret_mask
from perdura.plugins.builtin.email.setup_defaults import is_microsoft_mail_host
from pydantic import BaseModel, ConfigDict, Field

_RESPONSE_LIMIT = 64 * 1024


class MicrosoftMailResource(StrEnum):
    OUTLOOK = "https://outlook.office.com/IMAP.AccessAsUser.All"
    GRAPH = f"https://graph.microsoft.com/{MICROSOFT_MAIL_SEND_PERMISSION}"

    @property
    def device_scope(self) -> str:
        if self is MicrosoftMailResource.OUTLOOK:
            return f"{self} offline_access openid profile"
        return f"{self} offline_access"


def _decode_jwt_segment(segment: str) -> bytes:
    return b64decode(segment + "=" * (-len(segment) % 4), altchars=b"-_", validate=True)


class MicrosoftMailConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    login_origin: str = "https://login.microsoftonline.com"
    tenant: str = Field(default="common", pattern=r"^[A-Za-z0-9.-]+$")
    client_id: str = "03aed8f0-1ca9-49f2-bd41-e27f270da405"
    imap_host: str = "outlook.office365.com"
    imap_port: int = Field(default=993, ge=1, le=65535)

    def allows_imap_host(self, host: str) -> bool:
        return host == self.imap_host or is_microsoft_mail_host(host)


class MicrosoftDeviceChallenge(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, hide_input_in_errors=True)

    device_code: str = Field(min_length=1, repr=False)
    user_code: str = Field(pattern=r"^[A-Za-z0-9-]{1,32}$")
    verification_uri: str
    expires_in: int = Field(gt=0)
    interval: int = Field(gt=0)


class MicrosoftMailTokens(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, hide_input_in_errors=True)

    access_token: str = Field(min_length=1, repr=False)
    refresh_token: str | None = Field(default=None, min_length=1, repr=False)
    id_token: str | None = Field(default=None, min_length=1, repr=False)
    expires_in: int = Field(gt=0)
    scope: str | None = None

    @property
    def allows_mail_send(self) -> bool:
        return any(
            scope in {MICROSOFT_MAIL_SEND_PERMISSION, MicrosoftMailResource.GRAPH}
            for scope in (self.scope or "").split()
        )


class MicrosoftSignInStatus(StrEnum):
    PENDING = "authorization_pending"
    SLOW_DOWN = "slow_down"
    DECLINED = "authorization_declined"
    EXPIRED = "expired_token"
    BAD_CODE = "bad_verification_code"
    GRANT_REVOKED = "invalid_grant"
    INVALID_SCOPE = "invalid_scope"
    CONSENT_REQUIRED = "consent_required"
    INTERACTION_REQUIRED = "interaction_required"
    MAIL_SEND_MISSING = "microsoft_mail_send_missing"
    FAILED = "microsoft_sign_in_failed"


class MicrosoftSignInError(Exception):
    def __init__(
        self,
        status: MicrosoftSignInStatus,
        *,
        refused: bool = False,
        requires_interaction: bool = False,
        detail: str | None = None,
    ) -> None:
        self.status = status
        self.refused = refused
        self.requires_interaction = requires_interaction
        # What Microsoft or the check said, for the person who must act on it.
        self.detail = detail
        super().__init__(status.value)


class _ErrorResponse(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    error: str
    error_description: str | None = None
    suberror: str | None = None
    error_codes: list[int] = Field(default_factory=list)

    @property
    def requires_interaction(self) -> bool:
        interactive = {
            MicrosoftSignInStatus.CONSENT_REQUIRED,
            MicrosoftSignInStatus.INTERACTION_REQUIRED,
        }
        return self.error in interactive or (
            self.error == MicrosoftSignInStatus.GRANT_REVOKED
            and (
                self.suberror in interactive
                or 65001 in self.error_codes
                or (self.error_description or "").lstrip().startswith("AADSTS65001:")
            )
        )


class _MicrosoftAccountClaims(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, hide_input_in_errors=True)

    aud: str
    iss: str
    tid: str = Field(pattern=r"^[0-9a-fA-F-]{36}$")
    sub: str = Field(min_length=1)
    exp: int
    preferred_username: object = None


def _sign_in_name(claim: object) -> str | None:
    if not isinstance(claim, str) or not claim.isprintable():
        return None
    try:
        address = Address(addr_spec=claim)
    except (ValueError, HeaderParseError, IndexError, RecursionError):
        return None
    return address.addr_spec if address.username and address.domain else None


class MicrosoftOAuth:
    def __init__(
        self, config: MicrosoftMailConfig, egress: HostConfiguredEgressFactory
    ) -> None:
        origin = urlsplit(config.login_origin)
        if (
            origin.scheme != "https"
            or origin.username is not None
            or origin.path not in ("", "/")
            or origin.query
            or origin.fragment
            or config.tenant in (".", "..")
        ):
            raise ValueError("Microsoft login requires an HTTPS origin and tenant")
        self._origin = config.login_origin.rstrip("/")
        self._base = f"{self._origin}/{config.tenant}/oauth2/v2.0"
        self._client_id = config.client_id
        self._egress = egress(http_destination(self._base))

    async def begin(self, resource: MicrosoftMailResource) -> MicrosoftDeviceChallenge:
        challenge = await self._post(
            "devicecode", {"scope": resource.device_scope}, MicrosoftDeviceChallenge
        )
        page = urlsplit(challenge.verification_uri)
        if (
            page.scheme != "https"
            or page.hostname
            not in {
                "microsoft.com",
                "www.microsoft.com",
                "login.microsoft.com",
                "login.microsoftonline.com",
            }
            or page.username is not None
            or page.query
            or page.fragment
        ):
            raise MicrosoftSignInError(
                MicrosoftSignInStatus.FAILED,
                detail="Microsoft named a sign-in page that is not Microsoft's",
            )
        return challenge

    def sign_in_record(self, tokens: MicrosoftMailTokens) -> MicrosoftSignInRecord:
        # The identity assertion is read only from the direct TLS token exchange.
        try:
            token = tokens.id_token or ""
            if not fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*", token):
                raise ValueError("Invalid JWT segments")
            header, payload, signature = token.split(".")
            if not isinstance(loads(_decode_jwt_segment(header)), dict):
                raise ValueError("Invalid JWT header")
            _decode_jwt_segment(signature)
            claims = _MicrosoftAccountClaims.model_validate(
                loads(_decode_jwt_segment(payload))
            )
            tenant_id = UUID(claims.tid)
        except (ValueError, RecursionError):
            raise MicrosoftSignInError(
                MicrosoftSignInStatus.FAILED,
                detail="The identity Microsoft returned could not be read",
            ) from None
        if (
            claims.aud != self._client_id
            or claims.iss != f"{self._origin}/{claims.tid}/v2.0"
            or claims.exp <= time()
        ):
            raise MicrosoftSignInError(
                MicrosoftSignInStatus.FAILED,
                detail="The identity Microsoft returned is not for this application or has expired",
            )
        return MicrosoftSignInRecord(
            account=f"{claims.iss}#{claims.sub}",
            signed_in_at=datetime.now(UTC),
            tenant_id=tenant_id,
            sign_in_name=_sign_in_name(claims.preferred_username),
            requested_mail_send=True,
        )

    async def wait(
        self, challenge: MicrosoftDeviceChallenge, resource: MicrosoftMailResource
    ) -> MicrosoftMailTokens:
        interval = challenge.interval
        deadline = monotonic() + challenge.expires_in
        while True:
            remaining = deadline - monotonic()
            if remaining <= interval:
                await anyio.sleep(max(0, remaining))
                raise MicrosoftSignInError(MicrosoftSignInStatus.EXPIRED)
            await anyio.sleep(interval)
            try:
                with anyio.fail_after(max(0, deadline - monotonic())):
                    tokens = await self._post(
                        "token",
                        {
                            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                            "device_code": challenge.device_code,
                            "scope": resource.device_scope,
                        },
                        MicrosoftMailTokens,
                    )
            except TimeoutError:
                raise MicrosoftSignInError(MicrosoftSignInStatus.EXPIRED) from None
            except MicrosoftSignInError as error:
                if error.status is MicrosoftSignInStatus.SLOW_DOWN:
                    interval += 5
                elif error.status is not MicrosoftSignInStatus.PENDING:
                    raise
            else:
                if tokens.refresh_token is None:
                    raise MicrosoftSignInError(
                        MicrosoftSignInStatus.FAILED,
                        detail="Microsoft returned no refresh grant",
                    )
                return tokens

    async def refresh(
        self, refresh_token: str, resource: MicrosoftMailResource
    ) -> MicrosoftMailTokens:
        return await self._post(
            "token",
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "scope": resource.value,
            },
            MicrosoftMailTokens,
        )

    async def _post[Response: BaseModel](
        self, route: str, fields: dict[str, str], response: type[Response]
    ) -> Response:
        async def body() -> AsyncIterator[bytes]:
            yield urlencode({"client_id": self._client_id, **fields}).encode("ascii")

        head = NetworkHttpRequestHead(
            method="POST",
            url=f"{self._base}/{route}",
            headers=(("content-type", "application/x-www-form-urlencoded"),),
        )
        payload = bytearray()
        try:
            async with self._egress.open_http(head, body()) as exchange:
                async for chunk in exchange.body:
                    if len(payload) + len(chunk) > _RESPONSE_LIMIT:
                        raise MicrosoftSignInError(MicrosoftSignInStatus.FAILED)
                    payload.extend(chunk)
                status = exchange.head.status_code
        except MicrosoftSignInError:
            raise
        except Exception:
            raise MicrosoftSignInError(MicrosoftSignInStatus.FAILED) from None
        refused = 400 <= status < 500 and status != 429
        try:
            if status == 200:
                return response.model_validate_json(payload)
            error = _ErrorResponse.model_validate_json(payload)
        except ValueError:
            raise MicrosoftSignInError(
                MicrosoftSignInStatus.FAILED,
                refused=refused,
                detail=f"Microsoft answered HTTP {status} in a form that was not understood",
            ) from None
        mask = secret_mask(
            value
            for name, value in fields.items()
            if name in {"device_code", "refresh_token"}
        )
        said = mask.text(error.error_description or "").strip().splitlines()
        detail = f"Microsoft answered {mask.text(error.error)}" + (
            f": {said[0][:300]}" if said else ""
        )
        try:
            kind = MicrosoftSignInStatus(error.error)
        except ValueError:
            kind = MicrosoftSignInStatus.FAILED
        raise MicrosoftSignInError(
            kind,
            refused=refused,
            requires_interaction=refused and error.requires_interaction,
            detail=detail,
        )


@dataclass(frozen=True, repr=False)
class _CachedAccess:
    token: str
    scope: str | None
    refresh_at: float


class MicrosoftTokenSource:
    def __init__(
        self,
        oauth: MicrosoftOAuth,
        grant: EmailRefreshGrant,
        *,
        timeout_seconds: float,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._oauth = oauth
        self._grant = grant
        self._timeout_seconds = timeout_seconds
        self._clock = clock
        self._lock = anyio.Lock()
        self._cache: dict[MicrosoftMailResource, _CachedAccess] = {}

    def granted_scope(self, resource: MicrosoftMailResource) -> str | None:
        cached = self._cache.get(resource)
        return None if cached is None else cached.scope

    async def access(
        self, resource: MicrosoftMailResource, rejected: str | None = None
    ) -> str:
        async with self._lock:
            with anyio.fail_after(self._timeout_seconds):
                refresh = await self._grant.load()
                cached = self._cache.get(resource)
                if (
                    cached is not None
                    and self._clock() < cached.refresh_at
                    and cached.token != rejected
                ):
                    return cached.token
                started = self._clock()
                try:
                    tokens = await self._oauth.refresh(refresh, resource)
                except MicrosoftSignInError as error:
                    if resource is MicrosoftMailResource.GRAPH and error.refused:
                        raise MicrosoftSignInRequired(
                            missing_permission=MICROSOFT_MAIL_SEND_PERMISSION
                        ) from None
                    if (
                        resource is MicrosoftMailResource.OUTLOOK
                        and error.status is MicrosoftSignInStatus.GRANT_REVOKED
                    ):
                        self._cache.clear()
                        await self._grant.invalidate(refresh)
                    raise
                if tokens.refresh_token is not None and tokens.refresh_token != refresh:
                    await self._grant.rotate(refresh, tokens.refresh_token)
            if resource is MicrosoftMailResource.GRAPH and not tokens.allows_mail_send:
                raise MicrosoftSignInRequired(
                    missing_permission=MICROSOFT_MAIL_SEND_PERMISSION
                )
            self._cache[resource] = _CachedAccess(
                tokens.access_token,
                tokens.scope,
                started + tokens.expires_in - min(60, tokens.expires_in / 10),
            )
            return tokens.access_token
