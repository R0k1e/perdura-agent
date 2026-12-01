"""MCP OAuth protocol value objects and request validation."""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DEFAULT_REDIRECT_URI = "http://127.0.0.1:8765/mcp/oauth/callback"
_AUTH_PARAM_PATTERN = re.compile(
    r"(?P<name>[A-Za-z][A-Za-z0-9_-]*)=(?:\"(?P<quoted>[^\"]*)\"|(?P<plain>[^,\s]+))"
)


class MetadataDiscoveryMethod(StrEnum):
    RFC8414 = "rfc8414"
    OPENID_CONFIGURATION = "openid-configuration"


class OAuthTokenType(StrEnum):
    BEARER = "Bearer"


class ProtectedResourceMetadata(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    resource: str
    resource_metadata: str
    authorization_servers: tuple[str, ...] = ()

    @field_validator("resource", "resource_metadata")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        normalized = value.strip()
        parsed = urlsplit(normalized)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(
                "ProtectedResourceMetadata URLs must be absolute HTTP(S) URLs; "
                f"value={value!r}"
            )
        return normalized

    @field_validator("authorization_servers", mode="before")
    @classmethod
    def _normalize_issuers(cls, value: object) -> tuple[str, ...]:
        if value is None:
            return ()
        if not isinstance(value, list | tuple):
            raise TypeError("authorization_servers must be a string list")
        issuers: list[str] = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("authorization_servers must contain non-empty URLs")
            issuers.append(item.strip())
        return tuple(issuers)


class AuthorizationServerMetadata(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    scopes_supported: tuple[str, ...] = ()

    @field_validator("issuer", "authorization_endpoint", "token_endpoint")
    @classmethod
    def _validate_endpoint(cls, value: str) -> str:
        normalized = value.strip()
        parsed = urlsplit(normalized)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(
                "AuthorizationServerMetadata endpoints must be absolute HTTP(S) URLs; "
                f"value={value!r}"
            )
        return normalized

    @field_validator("scopes_supported", mode="before")
    @classmethod
    def _normalize_scopes(cls, value: object) -> tuple[str, ...]:
        if value is None:
            return ()
        if not isinstance(value, list | tuple):
            raise TypeError("scopes_supported must be a string list")
        return union_scopes(tuple(value))


class ClientRegistration(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    client_id: str = Field(min_length=1)
    client_id_metadata_document: str | None = None

    @field_validator("client_id", "client_id_metadata_document")
    @classmethod
    def _strip_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("OAuth client identity must be non-empty")
        return normalized


class AuthorizationRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    url: str
    state: str
    code_challenge: str
    issuer: str
    resource: str
    scopes: tuple[str, ...]


class TokenRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    url: str
    form: Mapping[str, str]

    @model_validator(mode="after")
    def _freeze_form(self) -> TokenRequest:
        object.__setattr__(self, "form", MappingProxyType(dict(self.form)))
        return self


class OAuthTokenSet(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    access_token: str = Field(min_length=1)
    refresh_token: str | None = None
    token_type: OAuthTokenType = OAuthTokenType.BEARER
    expires_in: int | None = Field(default=None, gt=0)
    scope: tuple[str, ...] = ()

    @field_validator("token_type")
    @classmethod
    def _validate_bearer(cls, value: OAuthTokenType) -> OAuthTokenType:
        if value is not OAuthTokenType.BEARER:
            raise ValueError(f"MCP OAuth token_type must be Bearer; actual={value!r}")
        return OAuthTokenType.BEARER


class McpOAuthProtocolClient:
    """HTTP protocol client for MCP protected resources."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def discover(
        self,
        *,
        resource_url: str,
    ) -> tuple[ProtectedResourceMetadata, AuthorizationServerMetadata]:
        response = await self._client.get(resource_url)
        if response.status_code != httpx.codes.UNAUTHORIZED:
            raise ValueError(
                "MCP OAuth discovery requires a 401 challenge; "
                f"resource={resource_url!r} status={response.status_code}"
            )
        challenge = response.headers.get("WWW-Authenticate")
        if challenge is None:
            raise ValueError(
                "MCP OAuth discovery received a 401 without WWW-Authenticate; "
                f"resource={resource_url!r}"
            )
        challenge_metadata = parse_protected_resource_metadata_challenge(challenge)
        resource_metadata_response = await self._client.get(
            challenge_metadata.resource_metadata
        )
        resource_metadata_response.raise_for_status()
        resource_metadata = parse_protected_resource_metadata(
            _response_json_mapping(resource_metadata_response),
            resource_metadata_url=challenge_metadata.resource_metadata,
        )
        issuers = resource_metadata.authorization_servers
        if not issuers:
            raise ValueError(
                "MCP Protected Resource Metadata did not advertise an authorization "
                f"server; resource={resource_metadata.resource!r}"
            )
        authorization_metadata = await self._discover_authorization_server(
            issuer=issuers[0]
        )
        return resource_metadata, authorization_metadata

    async def exchange_code(
        self,
        request: TokenRequest,
    ) -> OAuthTokenSet:
        return await self._post_token_request(request)

    async def refresh(
        self,
        *,
        metadata: AuthorizationServerMetadata,
        client: ClientRegistration,
        resource: str,
        refresh_token: str,
    ) -> OAuthTokenSet:
        return await self._post_token_request(
            build_refresh_request(
                metadata=metadata,
                client=client,
                resource=resource,
                refresh_token=refresh_token,
            )
        )

    async def _discover_authorization_server(
        self,
        *,
        issuer: str,
    ) -> AuthorizationServerMetadata:
        last_status: int | None = None
        for _method, candidate in metadata_discovery_candidates(issuer):
            response = await self._client.get(candidate)
            last_status = response.status_code
            if response.status_code == httpx.codes.NOT_FOUND:
                continue
            response.raise_for_status()
            metadata = AuthorizationServerMetadata.model_validate(
                _response_json_mapping(response)
            )
            return validate_authorization_server_metadata(
                metadata,
                expected_issuer=issuer,
            )
        raise ValueError(
            "MCP OAuth authorization-server metadata was not found; "
            f"issuer={issuer!r} last_status={last_status!r}"
        )

    async def _post_token_request(self, request: TokenRequest) -> OAuthTokenSet:
        response = await self._client.post(request.url, data=dict(request.form))
        response.raise_for_status()
        return parse_token_response(_response_json_mapping(response))


def parse_token_response(payload: Mapping[str, object]) -> OAuthTokenSet:
    access_token = payload.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        raise ValueError("MCP OAuth token response requires access_token")
    token_type = payload.get("token_type", OAuthTokenType.BEARER.value)
    refresh_token = payload.get("refresh_token")
    expires_in = payload.get("expires_in")
    scope = payload.get("scope", ())
    if not isinstance(token_type, str):
        raise ValueError("MCP OAuth token response token_type must be text")
    if refresh_token is not None and not isinstance(refresh_token, str):
        raise ValueError("MCP OAuth token response refresh_token must be text")
    if expires_in is not None and not isinstance(expires_in, int):
        raise ValueError("MCP OAuth token response expires_in must be an integer")
    if isinstance(scope, str):
        scopes = tuple(scope.split())
    elif isinstance(scope, list | tuple) and all(
        isinstance(item, str) for item in scope
    ):
        scopes = tuple(scope)
    else:
        raise ValueError("MCP OAuth token response scope must be text")
    return OAuthTokenSet(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type=token_type,
        expires_in=expires_in,
        scope=union_scopes(scopes),
    )


def _response_json_mapping(response: httpx.Response) -> Mapping[str, object]:
    # Type-boundary rationale: httpx decodes a network response as an untyped
    # JSON value; this boundary validates the object shape before protocol use.
    raw: object = response.json()
    if not isinstance(raw, Mapping):
        raise ValueError(
            "MCP OAuth HTTP JSON response must be an object; "
            f"status={response.status_code} actual_type={type(raw).__name__}"
        )
    normalized: dict[str, object] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            raise ValueError(
                "MCP OAuth HTTP JSON response keys must be strings; "
                f"status={response.status_code} key={key!r}"
            )
        normalized[key] = value
    return normalized


def parse_insufficient_scope_challenge(challenge: str) -> tuple[str, ...]:
    scheme, separator, parameters = challenge.strip().partition(" ")
    if separator == "" or scheme.lower() != "bearer":
        raise ValueError("MCP insufficient_scope challenge must be Bearer")
    values: dict[str, str] = {}
    for match in _AUTH_PARAM_PATTERN.finditer(parameters):
        value = match.group("quoted") or match.group("plain")
        if value is not None:
            values[match.group("name")] = value
    if values.get("error") != "insufficient_scope":
        raise ValueError("MCP response is not an insufficient_scope challenge")
    return union_scopes((tuple(values.get("scope", "").split()),))


def parse_protected_resource_metadata_challenge(
    challenge: str,
) -> ProtectedResourceMetadata:
    """Parse the MCP 401 Bearer challenge without selecting an issuer."""

    normalized = challenge.strip()
    scheme, separator, parameters = normalized.partition(" ")
    if separator == "" or scheme.lower() != "bearer":
        raise ValueError(
            "MCP OAuth protected-resource challenge must be a Bearer challenge; "
            f"challenge={challenge!r}"
        )
    values: dict[str, str] = {}
    for match in _AUTH_PARAM_PATTERN.finditer(parameters):
        raw_value = match.group("quoted")
        if raw_value is None:
            raw_value = match.group("plain")
        if raw_value is not None:
            values[match.group("name")] = raw_value
    metadata_url = values.get("resource_metadata")
    if metadata_url is None:
        raise ValueError(
            "MCP OAuth protected-resource challenge requires resource_metadata; "
            f"challenge={challenge!r}"
        )
    resource = values.get("resource", metadata_url)
    return ProtectedResourceMetadata(
        resource=resource,
        resource_metadata=metadata_url,
    )


def parse_protected_resource_metadata(
    payload: Mapping[str, object], *, resource_metadata_url: str
) -> ProtectedResourceMetadata:
    resource = payload.get("resource")
    authorization_servers = payload.get("authorization_servers", ())
    if not isinstance(resource, str):
        raise ValueError("Protected Resource Metadata requires a string resource")
    if not isinstance(authorization_servers, list | tuple):
        raise ValueError(
            "Protected Resource Metadata authorization_servers must be a string list"
        )
    server_values: list[str] = []
    for item in authorization_servers:
        if not isinstance(item, str):
            raise ValueError(
                "Protected Resource Metadata authorization_servers must be a string list"
            )
        server_values.append(item)
    return ProtectedResourceMetadata(
        resource=resource,
        resource_metadata=resource_metadata_url,
        authorization_servers=tuple(server_values),
    )


def metadata_discovery_candidates(
    issuer: str,
) -> tuple[tuple[MetadataDiscoveryMethod, str], ...]:
    normalized = issuer.strip().rstrip("/")
    parsed = urlsplit(normalized)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(
            f"OAuth issuer must be an absolute HTTP(S) URL; issuer={issuer!r}"
        )
    origin = urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
    path = parsed.path
    rfc8414_path = "/.well-known/oauth-authorization-server" + path
    oidc_path = path + "/.well-known/openid-configuration"
    return (
        (
            MetadataDiscoveryMethod.RFC8414,
            origin + rfc8414_path,
        ),
        (
            MetadataDiscoveryMethod.OPENID_CONFIGURATION,
            origin + oidc_path,
        ),
    )


def validate_authorization_server_metadata(
    metadata: AuthorizationServerMetadata,
    *,
    expected_issuer: str,
) -> AuthorizationServerMetadata:
    if metadata.issuer != expected_issuer:
        raise ValueError(
            "MCP OAuth authorization-server issuer mismatch; "
            f"expected={expected_issuer!r} actual={metadata.issuer!r}"
        )
    return metadata


def build_authorization_request(
    *,
    metadata: AuthorizationServerMetadata,
    client: ClientRegistration,
    resource: str,
    state: str,
    code_challenge: str,
    scopes: tuple[str, ...],
    redirect_uri: str = DEFAULT_REDIRECT_URI,
) -> AuthorizationRequest:
    normalized_scopes = union_scopes(scopes)
    _require_nonempty("resource", resource)
    _require_nonempty("state", state)
    _require_nonempty("code_challenge", code_challenge)
    _require_nonempty("redirect_uri", redirect_uri)
    query = urlencode(
        {
            "response_type": "code",
            "client_id": client.client_id,
            "redirect_uri": redirect_uri,
            "resource": resource,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "scope": " ".join(normalized_scopes),
        }
    )
    separator = "&" if "?" in metadata.authorization_endpoint else "?"
    return AuthorizationRequest(
        url=f"{metadata.authorization_endpoint}{separator}{query}",
        state=state,
        code_challenge=code_challenge,
        issuer=metadata.issuer,
        resource=resource,
        scopes=normalized_scopes,
    )


def build_token_request(
    *,
    metadata: AuthorizationServerMetadata,
    client: ClientRegistration,
    resource: str,
    code: str,
    code_verifier: str,
    redirect_uri: str = DEFAULT_REDIRECT_URI,
) -> TokenRequest:
    for name, value in (
        ("resource", resource),
        ("code", code),
        ("code_verifier", code_verifier),
        ("redirect_uri", redirect_uri),
    ):
        _require_nonempty(name, value)
    return TokenRequest(
        url=metadata.token_endpoint,
        form={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client.client_id,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
            "resource": resource,
        },
    )


def build_refresh_request(
    *,
    metadata: AuthorizationServerMetadata,
    client: ClientRegistration,
    resource: str,
    refresh_token: str,
) -> TokenRequest:
    for name, value in (("resource", resource), ("refresh_token", refresh_token)):
        _require_nonempty(name, value)
    return TokenRequest(
        url=metadata.token_endpoint,
        form={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client.client_id,
            "resource": resource,
        },
    )


def validate_callback_issuer(
    *, expected_issuer: str, callback_issuer: str | None
) -> None:
    if callback_issuer is None or callback_issuer != expected_issuer:
        raise ValueError(
            "MCP OAuth callback issuer mismatch or missing; "
            f"expected={expected_issuer!r} actual={callback_issuer!r}"
        )


def union_scopes(*scope_sets: tuple[object, ...]) -> tuple[str, ...]:
    normalized: set[str] = set()
    for scope_set in scope_sets:
        for scope in scope_set:
            if not isinstance(scope, str):
                raise TypeError(f"OAuth scope must be text; actual={scope!r}")
            value = scope.strip()
            if value:
                normalized.add(value)
    return tuple(sorted(normalized))


def reject_dynamic_client_registration() -> None:
    raise ValueError(
        "MCP OAuth Dynamic Client Registration is unsupported; "
        "configure a Client ID Metadata Document or a pre-registered client"
    )


def _require_nonempty(name: str, value: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"OAuth {name} must be non-empty")
    return normalized


__all__ = [
    "DEFAULT_REDIRECT_URI",
    "AuthorizationRequest",
    "AuthorizationServerMetadata",
    "ClientRegistration",
    "McpOAuthProtocolClient",
    "MetadataDiscoveryMethod",
    "OAuthTokenSet",
    "OAuthTokenType",
    "ProtectedResourceMetadata",
    "TokenRequest",
    "build_authorization_request",
    "build_refresh_request",
    "build_token_request",
    "metadata_discovery_candidates",
    "parse_insufficient_scope_challenge",
    "parse_protected_resource_metadata",
    "parse_protected_resource_metadata_challenge",
    "parse_token_response",
    "reject_dynamic_client_registration",
    "union_scopes",
    "validate_authorization_server_metadata",
    "validate_callback_issuer",
]
