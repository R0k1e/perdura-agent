"""Feishu/Lark app-registration device flow (httpx-native, railway-style).

Feishu exposes a semi-public *app registration* device flow at
``/oauth/v1/app/registration`` that auto-provisions a ``PersonalAgent`` app from
the scanning user's identity and returns its ``client_id`` / ``client_secret``.
This is the "scan a QR → a bot is created, no key entry" path; it is the same
endpoint the official ``@larksuite/openclaw-lark-tools`` package drives.

Flow (all requests are ``application/x-www-form-urlencoded``):

    action=init   → supported_auth_methods            (capability probe)
    action=begin  archetype=PersonalAgent
                  auth_method=client_secret
                  request_user_info=open_id           → device_code,
                                                         verification_uri_complete,
                                                         interval, expire_in
    [user scans verification_uri_complete with Feishu and confirms]
    action=poll   device_code=<...>                   → authorization_pending
                                                       | client_id + client_secret
                                                         + user_info.open_id
                                                       | access_denied | expired_token

Domain note: a poll response may carry ``user_info.tenant_brand``. A ``lark``
tenant must be polled against ``accounts.larksuite.com`` rather than
``accounts.feishu.cn``; the client switches domain once on detection and re-polls,
mirroring the official tool.

This module must not import ``lark_oapi`` at top level — that dependency belongs
to the WebSocket adapter at the composition root. Every request here is opened
by the Host egress owner of one registration domain, so the transfer policy is
the shared one and this module declares no timeout of its own.
"""

import json
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.tool.results import KernelError
from perdura.plugins.network_httpx import host_configured_client
from returns.result import Failure, Result, Success

_REGISTRATION_PATH = "/oauth/v1/app/registration"
_DEFAULT_INTERVAL_S = 5
_DEFAULT_EXPIRE_S = 600
_PENDING_ERRORS = frozenset({"authorization_pending", "slow_down", ""})


class FeishuBrand(StrEnum):
    FEISHU = "feishu"  # accounts.feishu.cn
    LARK = "lark"  # accounts.larksuite.com


_HOSTS: dict[FeishuBrand, str] = {
    FeishuBrand.FEISHU: "https://accounts.feishu.cn",
    FeishuBrand.LARK: "https://accounts.larksuite.com",
}


class FeishuRegError(KernelError):
    """App-registration failure carrying location + reason + context.

    Three-element error per project convention: *where* it failed, *why* (the
    concrete endpoint/action/code), and the relevant *state* at the time.
    """

    def __init__(self, *, location: str, reason: str, context: str = "") -> None:
        self.location = location
        self.reason = reason
        self.context = context
        message = f"[{location}] {reason}"
        if context:
            message = f"{message} (context: {context})"
        super().__init__(message)


@dataclass(frozen=True)
class RegisterChallenge:
    device_code: str
    verification_uri_complete: str  # QR content the user scans
    interval_s: int
    expires_in_s: int


@dataclass(frozen=True)
class RegisteredApp:
    app_id: str  # = client_id
    app_secret: str  # = client_secret
    open_id: str  # = user_info.open_id


class RegisterPollState(StrEnum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    EXPIRED = "expired"
    DENIED = "denied"


@dataclass(frozen=True)
class RegisterPoll:
    state: RegisterPollState
    app: RegisteredApp | None = None


class FeishuAppRegistration:
    """Drives the Feishu/Lark app-registration device flow over one egress owner."""

    def __init__(
        self,
        *,
        egress: HostConfiguredEgressFactory,
        brand: FeishuBrand = FeishuBrand.FEISHU,
    ) -> None:
        self._egress = egress
        self._brand = brand
        self._base_url = _HOSTS[brand]
        self._domain_switched = False

    @property
    def brand(self) -> FeishuBrand:
        return self._brand

    async def begin(self) -> Result[RegisterChallenge, FeishuRegError]:
        """Probe capability, then request a device-code challenge."""
        init_result = await self._request({"action": "init"})
        if isinstance(init_result, Failure):
            return Failure(init_result.failure())
        init_payload = init_result.unwrap()
        methods = init_payload.get("supported_auth_methods")
        supported = [str(item) for item in methods] if isinstance(methods, list) else []
        if "client_secret" not in supported:
            return Failure(
                FeishuRegError(
                    location="FeishuAppRegistration.begin",
                    reason=(
                        "registration endpoint does not advertise "
                        "client_secret auth; cannot auto-provision a bot"
                    ),
                    context=(
                        f"supported_auth_methods={supported!r} "
                        f"brand={self._brand.value}"
                    ),
                )
            )
        begin_result = await self._request(
            {
                "action": "begin",
                "archetype": "PersonalAgent",
                "auth_method": "client_secret",
                "request_user_info": "open_id",
            }
        )
        if isinstance(begin_result, Failure):
            return Failure(begin_result.failure())
        return _build_challenge(begin_result.unwrap(), brand=self._brand)

    async def poll(
        self,
        challenge: RegisterChallenge,
    ) -> Result[RegisterPoll, FeishuRegError]:
        """Poll once for confirmation, switching domain on a Lark tenant."""
        first = await self._request(
            {"action": "poll", "device_code": challenge.device_code}
        )
        if isinstance(first, Failure):
            return Failure(first.failure())
        switched = await self._maybe_switch_domain(first.unwrap(), challenge)
        if isinstance(switched, Failure):
            return Failure(switched.failure())
        return _interpret_poll(switched.unwrap(), brand=self._brand)

    async def _maybe_switch_domain(
        self,
        payload: dict[str, object],
        challenge: RegisterChallenge,
    ) -> Result[dict[str, object], FeishuRegError]:
        if self._domain_switched:
            return Success(payload)
        tenant_brand = _user_info(payload).get("tenant_brand")
        target = _brand_from_tenant(str(tenant_brand or ""))
        if target is None or target is self._brand:
            return Success(payload)
        self._brand = target
        self._base_url = _HOSTS[target]
        self._domain_switched = True
        return await self._request(
            {"action": "poll", "device_code": challenge.device_code}
        )

    async def _request(
        self,
        data: dict[str, str],
    ) -> Result[dict[str, object], FeishuRegError]:
        url = f"{self._base_url}{_REGISTRATION_PATH}"
        action = data.get("action", "")
        try:
            # One owner per registration domain, rebuilt when a Lark tenant
            # switches this flow to the other domain.
            async with host_configured_client(self._egress, self._base_url) as client:
                response = await client.post(url, data=data)
        except httpx.HTTPError as exc:
            return Failure(
                FeishuRegError(
                    location="FeishuAppRegistration._request",
                    reason=f"transport error contacting {url}: {type(exc).__name__}: {exc}",
                    context=f"action={action!r} brand={self._brand.value}",
                )
            )
        # The endpoint returns its error envelope as a non-2xx JSON body during
        # polling (authorization_pending, access_denied, ...). Parse the body
        # regardless of status; only an unparsable body is a transport failure.
        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError):
            return Failure(
                FeishuRegError(
                    location="FeishuAppRegistration._request",
                    reason=f"non-JSON response status={response.status_code}",
                    context=f"action={action!r} body={response.text[:200]!r}",
                )
            )
        if not isinstance(payload, dict):
            return Failure(
                FeishuRegError(
                    location="FeishuAppRegistration._request",
                    reason="expected a JSON object response",
                    context=f"action={action!r} type={type(payload).__name__}",
                )
            )
        return Success({str(key): value for key, value in payload.items()})


def _build_challenge(
    payload: dict[str, object],
    *,
    brand: FeishuBrand,
) -> Result[RegisterChallenge, FeishuRegError]:
    device_code = str(payload.get("device_code") or "")
    verification = str(payload.get("verification_uri_complete") or "")
    if not device_code or not verification:
        return Failure(
            FeishuRegError(
                location="FeishuAppRegistration.begin",
                reason="begin response missing device_code/verification_uri_complete",
                context=f"keys={sorted(payload)} brand={brand.value}",
            )
        )
    return Success(
        RegisterChallenge(
            device_code=device_code,
            verification_uri_complete=_with_onboard_source(verification),
            interval_s=_coerce_int(payload.get("interval"), _DEFAULT_INTERVAL_S),
            expires_in_s=_coerce_int(payload.get("expire_in"), _DEFAULT_EXPIRE_S),
        )
    )


def _interpret_poll(
    payload: dict[str, object],
    *,
    brand: FeishuBrand,
) -> Result[RegisterPoll, FeishuRegError]:
    app_id = str(payload.get("client_id") or "")
    app_secret = str(payload.get("client_secret") or "")
    if app_id and app_secret:
        open_id = str(_user_info(payload).get("open_id") or "")
        return Success(
            RegisterPoll(
                state=RegisterPollState.CONFIRMED,
                app=RegisteredApp(
                    app_id=app_id,
                    app_secret=app_secret,
                    open_id=open_id,
                ),
            )
        )
    error = str(payload.get("error") or "")
    if error in _PENDING_ERRORS:
        return Success(RegisterPoll(state=RegisterPollState.PENDING))
    if error == "access_denied":
        return Success(RegisterPoll(state=RegisterPollState.DENIED))
    if error == "expired_token":
        return Success(RegisterPoll(state=RegisterPollState.EXPIRED))
    description = str(payload.get("error_description") or "")
    return Failure(
        FeishuRegError(
            location="FeishuAppRegistration.poll",
            reason=f"registration endpoint returned error={error!r}",
            context=f"description={description!r} brand={brand.value}",
        )
    )


def _user_info(payload: dict[str, object]) -> dict[str, object]:
    raw = payload.get("user_info")
    if isinstance(raw, dict):
        return {str(key): value for key, value in raw.items()}
    return {}


def _brand_from_tenant(tenant_brand: str) -> FeishuBrand | None:
    if tenant_brand == FeishuBrand.LARK.value:
        return FeishuBrand.LARK
    if tenant_brand == FeishuBrand.FEISHU.value:
        return FeishuBrand.FEISHU
    return None


def _coerce_int(value: object, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str | float):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default
    return default


def _with_onboard_source(url: str) -> str:
    parts = urlparse(url)
    query = dict(parse_qsl(parts.query))
    query["from"] = "onboard"
    return urlunparse(parts._replace(query=urlencode(query)))
